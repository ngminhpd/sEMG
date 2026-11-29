"""Single-operator localhost web service. Run with python -m emgweb.server."""
import argparse
import asyncio
from collections import OrderedDict
import csv
import gzip
import hashlib
import io
import json
import math
from pathlib import Path
import secrets
import shutil
import tempfile
import time
import zipfile
from urllib.parse import urlsplit

from aiohttp import web
from emgnet.worker import load_file
from emgpi.ads1115 import Sample
from emgpi.config import Config
from emgpi.dsp import measure_timing, resolve_dsp
from emgpi.pipeline import Processor
import numpy as np

from .capture import Capture, RAIL_ISSUE, partial_rail_result, sha256
from .cloud import CloudError, FILES, HISTORY_PAGE_SIZE, ID, MAX_BYTES, Supabase, Sync, load_manifest
from .review import review_record, session_assessment
from .local_engine import EngineError, LocalEngine
from .local_report import report_facts, save_baseline, selection, snapshot, track_session
from .public_reference import clinical_block, compare_public, reference_options
from .signal_report import adc_review, fatigue_block, fatigue_rounds

HERE = Path(__file__).resolve().parent
DATASET = HERE.parent/'datasets'/'grabmyo_hand_demo.csv'
SWIFTIES = DATASET.parent/'swifties'
ASSETS = {'app.js': 'text/javascript', 'scope.js': 'text/javascript', 'style.css': 'text/css',
          'progress.js': 'text/javascript', 'progress.css': 'text/css'}


def series(raw, dsp):
    raw_list = [[float(row[1]/1e6), None if np.isnan(row[2]) else int(row[2]), float(row[3]), int(row[0])]
                for row in raw]
    dsp_list = dsp[:, [0, 3, 4, 1, 5]].tolist()
    return {'raw': raw_list, 'dsp': dsp_list}


def recording(directory):
    manifest = load_manifest(directory)
    for name, expected in manifest['files'].items():
        file = directory/name
        if file.stat().st_size != expected['size'] or sha256(file) != expected['sha256']:
            raise ValueError('File không khớp manifest: '+name)
    summary = json.loads((directory/'summary.json').read_text(encoding='utf-8'))
    meta = json.loads((directory/'metadata.json').read_text(encoding='utf-8'))
    if summary.get('id') != directory.name:
        raise ValueError('Mã phiên không khớp.')
    return read_traces(directory, summary, meta, compressed=True)


def read_traces(directory, summary, meta, compressed):
    def rows(name):
        suffix = '.gz' if compressed else ''
        opener = gzip.open if compressed else open
        with opener(directory/(name+'.csv'+suffix), 'rb') as binary:
            data = binary.read(MAX_BYTES+1)
        if len(data)>MAX_BYTES:
            raise ValueError('Bản ghi quá lớn để phát trong trình duyệt.')
        return csv.DictReader(io.StringIO(data.decode('utf-8-sig')))

    def strictly_increasing(table):
        last = -math.inf
        for row in table:
            if not math.isfinite(row[0]) or row[0]<=last or any(v is not None and not math.isfinite(v) for v in row[1:]):
                raise ValueError('Bản ghi có thời gian không tăng hoặc mẫu không hữu hạn.')
            last = row[0]
        return table

    def integer(value):
        number = float(value)
        result = int(number)
        if result != number:
            raise ValueError('Cột số nguyên có giá trị lẻ.')
        return result

    raw = strictly_increasing([[(float(r['t_us'])/1e6 if 't_us' in r else float(r['t_est_s'])),
                                int(r['raw_adc']) if r['raw_adc'] else None, float(r['input_v']), int(r['seq'])]
                               for r in rows('raw')])
    dsp_full = strictly_increasing([[float(r['t_s']), float(r['filtered_v']), float(r['rms_v']),
                                     integer(r['segment']), integer(r['valid']),
                                     float(r.get('input_v', r['filtered_v']))]
                                    for r in rows('dsp')])
    dsp = [row[:5] for row in dsp_full]
    if (summary and summary.get('status') == 'completed' and summary.get('quality') == 'invalid'
            and not summary.get('partial') and summary.get('issues') == [RAIL_ISSUE]
            and summary.get('raw_samples') == len(raw) and raw and meta.get('dsp')
            and raw[-1][3]-raw[0][3]+1 == len(raw)
            and all(b[3] == a[3]+1 for a, b in zip(raw, raw[1:]))):
        settings = meta['dsp']
        high_limit = settings['supply_v']-.05
        candidates = [(seq, stamp, voltage) for stamp, _, voltage, seq in raw
                      if voltage <= .05 or voltage >= high_limit]
        if len(candidates) == 1:
            rows = [(t, part, 0, filt, rms, valid) for t, filt, rms, part, valid in dsp]
            summary = partial_rail_result(summary, rows, settings, candidates)
    last = max((table[-1][0] for table in (raw,dsp) if table), default=0)
    first = min((table[0][0] for table in (raw,dsp) if table), default=0)
    review = review_record(summary, raw, dsp_full, meta, first)
    return dict(raw=raw, dsp=dsp, summary=summary, meta=meta, first=first, last=last, review=review,
                adc_review=adc_review(summary, raw, meta, first),
                reference_options=reference_options(meta) if summary else None)


def public_record(path=DATASET, description=None):
    raw, meta = load_file(path)
    if description:
        meta['dataset'] = description
    samples = [Sample(seq, t/1e6, t/1e6, t/1e6, code, volts, label)
               for seq, t, code, volts, label in raw]
    cfg = Config()
    timing = measure_timing(samples)
    settings = resolve_dsp(cfg, timing)
    processor = Processor(cfg, settings, timing)
    dsp = np.asarray([row[:6] for row in processor.feed(samples)])
    data = series(np.asarray([r[:4] for r in raw], dtype=float), dsp)
    return dict(data, summary=None, meta=dict(meta, timing=timing, dsp=settings),
                first=raw[0][1]/1e6, last=raw[-1][1]/1e6)


def imported(path):
    canonical = {'raw.csv', 'dsp.csv', 'metadata.json'}
    with tempfile.TemporaryDirectory(prefix='emg-import-') as work, zipfile.ZipFile(path) as bundle:
        tmp = Path(work)
        selected = {Path(item.filename).name: item for item in bundle.infolist()
                    if Path(item.filename).name in canonical}
        if set(selected) != canonical or any(i.file_size>MAX_BYTES for i in selected.values()):
            raise ValueError('ZIP cần raw.csv, dsp.csv và metadata.json (mỗi file tối đa 32 MiB).')
        for name, item in selected.items():
            with bundle.open(item) as source, (tmp/name).open('wb') as output:
                shutil.copyfileobj(source, output)
        meta = json.loads((tmp/'metadata.json').read_text(encoding='utf-8'))
        return read_traces(tmp, None, meta, compressed=False)


def site_origin(value):
    url = urlsplit(value)
    if (url.scheme != 'https' or not url.hostname or url.netloc != url.hostname
            or url.path not in ('', '/') or url.query or url.fragment):
        raise ValueError('--site-url cần URL HTTPS gốc của trang EMG.')
    return f'https://{url.hostname}'


class Service:
    def __init__(self, root, config, port, hosted_origin=None):
        self.root = Path(root).resolve()
        self.client = Supabase(config)
        self.sync = Sync(self.root, self.client)
        self.capture = Capture(self.root, self.sync.enqueue)
        self.token = secrets.token_urlsafe(32)
        self.hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
        self.origins = {'http://'+host for host in self.hosts}
        self.hosted_origin = site_origin(hosted_origin) if hosted_origin else None
        self.pairing_code = secrets.token_urlsafe(24) if self.hosted_origin else None
        self.socket = None
        self.download_lock = asyncio.Lock()
        self.engine = LocalEngine(self.root/'ai_local'/'model')
        self.ai_baselines = self.root/'ai_local'/'baselines'
        self.ai_records = OrderedDict()
        self.ai_busy = False

    @web.middleware
    async def guard(self, request, handler):
        if request.host not in self.hosts:
            raise web.HTTPForbidden()
        path = request.path
        origin = request.headers.get('Origin')
        hosted = self.hosted_origin is not None and origin == self.hosted_origin
        if hosted and not path.startswith('/api/'):
            raise web.HTTPForbidden()
        if origin and origin not in self.origins and not hosted:
            raise web.HTTPForbidden()
        if hosted and request.method == 'OPTIONS':
            if request.headers.get('Access-Control-Request-Method') not in ('GET', 'POST'):
                raise web.HTTPForbidden()
            return web.Response(status=204, headers={
                'Access-Control-Allow-Origin': self.hosted_origin,
                'Access-Control-Allow-Methods': 'GET, POST',
                'Access-Control-Allow-Headers': 'Content-Type, X-EMG-Token, X-EMG-Control',
                'Vary': 'Origin',
                'Cache-Control': 'no-store',
            })
        try:
            if path.startswith('/api/') and path != '/api/live':
                expected = self.pairing_code if hosted else self.token
                provided = request.headers.get('X-EMG-Token', '')
                if not secrets.compare_digest(provided.encode('utf-8'), expected.encode('ascii')):
                    raise web.HTTPForbidden(text='Mã kết nối EMG không đúng.')
            response = await handler(request)
        except web.HTTPException as exc:
            if not hosted:
                raise
            response = web.Response(status=exc.status, body=exc.body, headers=exc.headers)
        except EngineError as exc:
            response = web.json_response({'error': str(exc)}, status=503)
        except CloudError as exc:
            response = web.json_response({'error':str(exc)}, status=502)
        except (ValueError, KeyError, TypeError, zipfile.BadZipFile, EOFError, gzip.BadGzipFile) as exc:
            response = web.json_response({'error':f'Dữ liệu không hợp lệ. {exc}'}, status=400)
        except FileNotFoundError:
            response = web.json_response({'error':'Không tìm thấy file bản ghi.'}, status=404)
        except (OSError, OverflowError):
            response = web.json_response({'error':'Không đọc/ghi được file trên laptop.'}, status=500)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        if hosted and path != '/api/live':
            response.headers['Access-Control-Allow-Origin'] = self.hosted_origin
            response.headers['Vary'] = 'Origin'
        return response

    async def index(self, request):
        html = (HERE/'static'/'index.html').read_text(encoding='utf-8').replace('__NONCE__', self.token)
        return web.Response(text=html, content_type='text/html', headers={
            'Content-Security-Policy': "default-src 'self'; connect-src 'self' ws://localhost:* ws://127.0.0.1:*; "
                                       "script-src 'self'; style-src 'self'; img-src 'self' data:; "
                                       "frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
            'Referrer-Policy': 'no-referrer',
        })

    async def static(self, request):
        file = request.match_info['file']
        if file not in ASSETS:
            raise web.HTTPNotFound()
        return web.Response(body=(HERE/'static'/file).read_bytes(), content_type=ASSETS[file])

    async def action(self, request):
        action = request.match_info['action']
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError('Lệnh không hợp lệ.')
        if action == 'connect':
            mode = body.get('mode')
            notch = body.get('notch')
            if mode not in ('demo','file','pi_demo','ads1115','ads1015') or notch not in (None, 50, 60):
                raise ValueError('Nguồn hoặc bộ lọc không hợp lệ.')
            self.capture.connect(mode, DATASET, notch)
        elif action == 'disconnect':
            self.capture.disconnect()
        elif action == 'start':
            if self.ai_busy:
                raise EngineError('Chờ AI local viết xong phiếu rồi bắt đầu bài đo.')
            self.capture.start(body, owner=self.client.owner())
        elif action == 'pause':
            self.capture.pause()
        elif action == 'stop':
            self.capture.finish()
        elif action == 'login':
            email, password = body['email'], body['password']
            if not isinstance(email, str) or not isinstance(password, str) or not 1<=len(email)<=320 or not 1<=len(password)<=256:
                raise ValueError('Email hoặc mật khẩu không hợp lệ.')
            await asyncio.to_thread(self.client.login, email, password)
            await asyncio.to_thread(self.sync.schedule)
        elif action == 'logout':
            await asyncio.to_thread(self.client.logout)
        elif action == 'retry':
            await asyncio.to_thread(self.sync.schedule)
        else:
            raise web.HTTPNotFound()
        return web.json_response({'ok':True})

    async def live(self, request):
        origin = request.headers.get('Origin')
        if origin in self.origins:
            token = self.token
        elif self.hosted_origin is not None and origin == self.hosted_origin:
            token = self.pairing_code
        else:
            raise web.HTTPForbidden()
        protocol = f'emg.{token}'
        if protocol not in request.headers.get('Sec-WebSocket-Protocol', '').split(', '):
            raise web.HTTPForbidden()
        if self.socket is not None and not self.socket.closed:
            raise web.HTTPConflict(text='Giao diện điều khiển đang mở ở tab khác.')
        ws = web.WebSocketResponse(protocols=[protocol], heartbeat=15, max_msg_size=1024)
        await ws.prepare(request)
        self.socket = ws
        self.control_origin = origin
        self.control_id = secrets.token_urlsafe(24)
        await ws.send_json({'control':self.control_id})

        show_samples = True
        fps = 25
        view_revision = 0

        async def output():
            raw_ring = dsp_ring = None
            raw_revision = dsp_revision = -1
            raw_last = dsp_last = -1.
            last_state = 0.
            last_view_revision = -1
            while not ws.closed:
                worker = self.capture.worker
                packet = {}
                if worker and show_samples:
                    reset = (last_view_revision != view_revision or raw_ring is not worker.raw
                             or dsp_ring is not worker.dsp)
                    last_view_revision = view_revision
                    if reset:
                        raw_ring, dsp_ring = worker.raw, worker.dsp
                        raw_revision = dsp_revision = -1
                        now = worker.latest_raw[1]/1e6 if worker.latest_raw else 0
                        raw_last = dsp_last = max(-1, now-30.)
                    if raw_revision != raw_ring.revision or dsp_revision != dsp_ring.revision:
                        raw_revision, dsp_revision = raw_ring.revision, dsp_ring.revision
                        raw = raw_ring.query(raw_last, math.inf)
                        dsp = dsp_ring.query(dsp_last, math.inf)
                        raw = raw[raw[:,1]/1e6>raw_last]
                        dsp = dsp[dsp[:,0]>dsp_last]
                        if len(raw):
                            raw_last = raw[-1,1]/1e6
                        if len(dsp):
                            dsp_last = dsp[-1,0]
                        packet = dict(series(raw,dsp), reset=reset)
                now = time.monotonic()
                if now-last_state >= (.10 if self.capture.active else .20):
                    packet['state'] = self.capture.state()
                    last_state = now
                if packet:
                    await ws.send_json(packet, dumps=lambda data: json.dumps(data, allow_nan=False, separators=(',',':')))
                await asyncio.sleep(1/fps if show_samples else .10)

        task = asyncio.create_task(output())
        task.add_done_callback(lambda _: asyncio.create_task(ws.close()) if not ws.closed else None)
        try:
            async for message in ws:
                if message.type != web.WSMsgType.TEXT:
                    continue
                try:
                    value = message.json()
                except ValueError:
                    continue
                if not isinstance(value, dict) or value.get('type') != 'plot':
                    continue
                enabled = value.get('enabled')
                rate = value.get('fps')
                if type(enabled) is bool and rate in (25, 45):
                    if enabled != show_samples:
                        view_revision += 1
                    show_samples, fps = enabled, rate
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, ConnectionError):
                pass
            finally:
                if self.socket is ws:
                    self.socket = None
                    self.capture.pause_on_disconnect()
        return ws

    def require_controller(self, request):
        if (not self.socket or self.socket.closed or request.headers.get('X-EMG-Control') != self.control_id
                or (request.headers.get('Origin') or self.control_origin) != self.control_origin):
            raise web.HTTPConflict(text='Cần kết nối tab điều khiển trước.')

    async def companion(self, request):
        return web.json_response({'ready': True})

    async def control(self, request):
        self.require_controller(request)
        return await self.action(request)

    def listing(self, owner):
        states = self.sync.states()
        summaries = []
        for session, sync in states.items():
            if sync['owner'] and sync['owner'] != owner:
                continue
            path = self.root/'sessions'/session/'summary.json'
            if not path.is_file():
                continue
            summary = json.loads(path.read_text(encoding='utf-8'))
            partial = bool(summary.get('partial'))
            summary = {k:summary[k] for k in ('id','created_at','source','quality','duration','status')}
            summaries.append(dict(summary, sync=sync, partial=partial))
        return sorted(summaries, key=lambda item:item['created_at'], reverse=True)

    async def sessions(self, request):
        owner = await asyncio.to_thread(self.client.owner)
        local = await asyncio.to_thread(self.listing, owner)
        offset = int(request.query.get('offset', '0'))
        if offset < 0:
            raise ValueError('Trang lịch sử không hợp lệ.')
        cloud = await asyncio.to_thread(self.client.list, owner, offset) if owner and request.query.get('online')=='1' else []
        return web.json_response(dict(local=local, online=cloud, signed_in=bool(owner),
                                      online_next=offset+len(cloud) if len(cloud)==HISTORY_PAGE_SIZE else None))

    async def locate(self, session, online=False):
        if not ID.fullmatch(session):
            raise ValueError('Mã phiên không hợp lệ.')
        path = self.root/'sessions'/session
        if path.is_dir() and not online:
            job = await asyncio.to_thread(self.sync.job, session)
            if job.get('owner') and job['owner'] != self.client.owner():
                raise CloudError('Hãy đăng nhập tài khoản đã ghi phiên này.', 401)
            return path
        owner = await asyncio.to_thread(self.client.owner)
        if not owner:
            raise CloudError('Hãy đăng nhập để mở bản ghi online.', 401)
        async with self.download_lock:
            return await asyncio.to_thread(self.client.download, owner, session, self.root/'online'/owner)

    async def record(self, request):
        online = request.query.get('online')=='1'
        path = await self.locate(request.match_info['id'], online)
        summary = json.loads((path/'summary.json').read_text(encoding='utf-8'))
        progress = summary.get('progress_report')
        owner = self.client.owner()
        job = await asyncio.to_thread(self.sync.job, path.name)
        committed = online or job.get('state') == 'committed'
        if owner and committed and (summary.get('report') or {}).get('profile') and not progress:
            try:
                progress = await asyncio.to_thread(self.client.session_progress, owner, path.name,
                                                   sha256(path/'manifest.json'))
            except CloudError:
                pass  # A locally saved report remains readable while Supabase is unreachable.
        if request.match_info['kind']=='download':
            archive = io.BytesIO()
            overrides = {}
            if progress:
                payload = json.dumps(dict(summary, progress_report=progress), ensure_ascii=False,
                                     allow_nan=False).encode('utf-8')
                manifest = load_manifest(path)
                manifest['files']['summary.json'] = dict(size=len(payload), sha256=hashlib.sha256(payload).hexdigest())
                overrides = {'summary.json': payload, 'manifest.json': json.dumps(manifest).encode('utf-8')}
            with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as out:
                for name in FILES:
                    if name in overrides:
                        out.writestr(name, overrides[name])
                    else:
                        out.write(path/name, name)
            return web.Response(body=archive.getvalue(), content_type='application/zip',
                                headers={'Content-Disposition':f'attachment; filename="EMG-{path.name}.zip"'})
        record = await asyncio.to_thread(recording, path)
        record['progress_report'] = progress
        record['progress_committed'] = committed
        self.remember_ai_record(record)
        response = web.json_response(record)
        response.enable_compression()
        return response

    async def public_replay(self, request):
        response = web.json_response(await asyncio.to_thread(public_record))
        response.enable_compression()
        return response

    async def swifties(self, request):
        return web.FileResponse(SWIFTIES/'reference.json', headers={'Content-Type': 'application/json'})

    async def swifties_replay(self, request):
        task = request.match_info['task']
        reference = json.loads((SWIFTIES/'reference.json').read_text(encoding='utf-8'))
        item = reference.get(task, {})
        if not item.get('sample'):
            raise web.HTTPNotFound(text='Bài này chưa có sóng mẫu trong gói.')
        description = f"SWIFTIES v5 · {item['label']} · {item['muscle']} · 20 giây đầu"
        response = web.json_response(await asyncio.to_thread(public_record, SWIFTIES/(task+'.csv'), description))
        response.enable_compression()
        return response

    async def import_file(self, request):
        self.require_controller(request)
        data = await request.read()
        def load():
            with zipfile.ZipFile(io.BytesIO(data)) as bundle:
                names = bundle.namelist()
                if 'manifest.json' not in names:
                    return imported(io.BytesIO(data))
                if (set(names) != set(FILES) or len(names) != len(FILES)
                        or any(bundle.getinfo(name).file_size > MAX_BYTES for name in FILES)):
                    raise ValueError('ZIP phiên EMG có file ngoài định dạng hoặc quá lớn.')
                manifest = json.loads(bundle.read('manifest.json'))
                session = manifest.get('id','')
                if not ID.fullmatch(session):
                    raise ValueError('Mã phiên không hợp lệ.')
                with tempfile.TemporaryDirectory(prefix='emg-bundle-') as work:
                    path = Path(work)/session
                    path.mkdir()
                    for name in FILES:
                        (path/name).write_bytes(bundle.read(name))
                    return recording(path)
        record = await asyncio.to_thread(load)
        self.remember_ai_record(record)
        response = web.json_response(record)
        response.enable_compression()
        return response

    def remember_ai_record(self, record):
        if not record.get('summary'):
            return
        current = snapshot(record)
        current['fatigue_rounds'] = fatigue_rounds(record, current['reference_grade'])
        record['session_assessment'] = session_assessment(record, current)
        identity = current['id']
        self.ai_records[identity] = current
        self.ai_records.move_to_end(identity)
        if len(self.ai_records) > 4:
            self.ai_records.popitem(last=False)

    async def ai_status(self, request):
        return web.json_response(self.engine.state())

    async def ai_action(self, request):
        self.require_controller(request)
        action = request.match_info['action']
        if action == 'install':
            self.engine.start()
            return web.json_response(self.engine.state())
        if request.content_length is not None and request.content_length > 4096:
            raise ValueError('Yêu cầu AI quá dài.')
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError('Thông tin nhận định không hợp lệ.')
        current = self.ai_records.get(body.get('id'))
        if current is None:
            raise ValueError('Mở lại kết quả trước khi dùng AI local.')
        key = selection(body)
        confirmed = body.get('confirmed') is True
        if action == 'baseline':
            identity = save_baseline(self.ai_baselines, current, key, confirmed)
            return web.json_response({'id': identity})
        if action == 'track':
            count = track_session(self.ai_baselines, current, key, confirmed)
            return web.json_response({'sessions': count})
        if action != 'report':
            raise web.HTTPNotFound()
        if self.capture.active or self.capture.saving:
            raise EngineError('Đợi hoàn tất phiên đo trước khi tạo nhận định.')
        title, blocks, facts = report_facts(self.ai_baselines, current, key, confirmed)
        public, evidence = compare_public(key[0], key[1], body)
        blocks = {'public': public, **blocks}
        facts['public'] = evidence
        lead = 'current'
        if body.get('use_model') is True:
            if self.ai_busy:
                raise EngineError('Model local đang tạo một phiếu nhận định.')
            self.ai_busy = True
            try:
                lead = await asyncio.to_thread(self.engine.choose, facts, tuple(blocks))
            finally:
                self.ai_busy = False
        sections = [blocks[lead], *(value for name, value in blocks.items() if name != lead)]
        if key[0] == 'elbow':
            sections.append(fatigue_block(current, key[1], body.get('fatigue_confirmed') is True))
        sections.append(clinical_block(key[0]))
        return web.json_response(dict(title=title, sections=sections))

    async def maintain(self, app):
        async def tick():
            while True:
                self.capture.check()
                await asyncio.sleep(.10)
        task = asyncio.create_task(tick())
        yield
        task.cancel()
        self.engine.stop.set()
        self.capture.finish('interrupted', 'Đã đóng chương trình.')
        finalizer = self.capture.finalizer
        if finalizer:
            await asyncio.to_thread(finalizer.join, 10)
        if self.capture.worker:
            self.capture.worker.terminate()
            await asyncio.to_thread(self.capture.worker.thread.join, 12)
        self.sync.stop.set()
        self.sync.wake.set()

    def app(self):
        app = web.Application(middlewares=[self.guard], client_max_size=40*1024*1024)
        app.cleanup_ctx.append(self.maintain)
        app.add_routes([
            web.get('/', self.index), web.get('/static/{file}',self.static), web.get('/api/live',self.live),
            web.get('/api/companion',self.companion),
            web.post('/api/c/{action}',self.control), web.get('/api/sessions',self.sessions),
            web.get('/api/public-replay',self.public_replay),
            web.get('/api/ai',self.ai_status), web.post('/api/ai/{action}',self.ai_action),
            web.get('/api/swifties',self.swifties), web.get('/api/swifties/{task}',self.swifties_replay),
            web.get('/api/{kind:record|download}/{id}',self.record), web.post('/api/import',self.import_file),
        ])
        return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--data', type=Path, default=Path('web_data'))
    parser.add_argument('--config', type=Path, default=HERE/'supabase_config.json')
    parser.add_argument('--site-url', help='URL HTTPS của bản EMG đã triển khai trên Vercel')
    parser.add_argument('--station', help='Chạy trạm đo từ xa theo tên đã đăng ký')
    args = parser.parse_args()
    if args.station:
        from .station import main as run_station
        run_station(args.station, args.data, json.loads(args.config.read_text(encoding='utf-8')))
        return
    try:
        origin = site_origin(args.site_url) if args.site_url else None
    except ValueError as exc:
        parser.error(str(exc))
    service = Service(args.data, json.loads(args.config.read_text(encoding='utf-8')), args.port, origin)
    if origin:
        print(f'Trang EMG: {origin}\nMã kết nối máy đo: {service.pairing_code}', flush=True)
    web.run_app(service.app(), host='127.0.0.1', port=args.port, access_log=None)


if __name__ == '__main__':
    main()
