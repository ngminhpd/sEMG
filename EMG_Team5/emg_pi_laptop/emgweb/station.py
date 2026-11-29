"""Outbound EMG station for authenticated remote measurement sessions."""
import argparse
import asyncio
from getpass import getpass
import json
import math
import os
from pathlib import Path
import time
from uuid import uuid4

from .capture import Capture, write_json
from .cloud import CloudError, Supabase
from .server import DATASET, series

FRAME_INTERVAL_S = .10


class StationCloud(Supabase):
    """Use the station's own access token with the database's exact-record delegation."""

    def token(self, owner):
        return super().token(self.owner())

    def rpc(self, name, **args):
        data = self.authorized(self.owner(), 'POST', '/rest/v1/rpc/emg_remote_'+name,
                               args, limit=65536)
        return json.loads(data) if data else None


class Station:
    def __init__(self, root, cloud, name):
        self.root, self.cloud, self.name = Path(root).resolve(), cloud, name
        self.jobs = self.root/'remote_uploads'
        self.jobs.mkdir(parents=True, exist_ok=True)
        self.worker = str(uuid4())
        self.capture = Capture(self.root, lambda _: None)
        self.lease = None
        self.job = None
        self.last_ack = None
        self.source_started = False
        self.last_contact = time.monotonic()
        self.raw_last = self.dsp_last = -math.inf
        self.uploading = None
        self.retry_at = {}
        self.last_error = None

    async def rpc(self, name, **args):
        return await asyncio.to_thread(self.cloud.rpc, name, **args)

    def clear_lease(self):
        if self.capture.active:
            self.capture.finish('interrupted', 'Kết nối điều khiển từ xa đã kết thúc.')
        self.capture.disconnect()
        self.lease = self.job = self.last_ack = None
        self.source_started = False
        self.raw_last = self.dsp_last = -math.inf

    async def command(self, current):
        serial = current['command_id']
        if serial == current['acknowledged']:
            return
        if self.last_ack is None or self.last_ack[0] != serial:
            detail = None
            try:
                action, options = current['command'], current['payload']
                if action == 'connect':
                    mode, notch = options.get('mode'), options.get('notch')
                    if mode not in ('ads1015', 'ads1115', 'demo') or notch not in (None, 50, 60):
                        raise ValueError('Nguồn hoặc notch không hợp lệ.')
                    if self.job:
                        raise ValueError('Lượt đã bắt đầu.')
                    await asyncio.to_thread(self.capture.connect, mode, DATASET, notch)
                    self.source_started = True
                    self.raw_last = self.dsp_last = -math.inf
                elif action == 'start':
                    if not self.source_started or self.job:
                        raise ValueError('Kết nối nguồn trước khi bắt đầu một phép đo.')
                    self.capture.start(options, owner=current['owner_id'])
                    recording = self.capture.active['id']
                    try:
                        if not await self.rpc('bind', lease=self.lease, worker=self.worker, recording=recording):
                            raise RuntimeError('Lượt đo không còn hiệu lực.')
                        job = dict(lease=self.lease, recording=recording, owner=current['owner_id'])
                        write_json(self.jobs/(recording+'.json'), job)
                        self.job = job
                    except (RuntimeError, OSError):
                        self.capture.finish('interrupted', 'Chưa xác nhận được chủ phiên đo.')
                        raise
                elif action == 'pause':
                    self.capture.pause()
                elif action == 'stop':
                    self.capture.finish()
                else:
                    raise ValueError('Lệnh không hợp lệ.')
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
                detail = str(exc)
            self.last_ack = serial, detail
        await self.rpc('ack', lease=self.lease, worker=self.worker, serial=serial, detail=self.last_ack[1])

    def frame(self):
        state = self.capture.state()
        source = state['source'] if self.source_started else {}
        packet = dict(state=dict(
            source={k: source.get(k) for k in ('status','connected','raw_rate','mode','error','activity')},
            guided=state['guided'], saving=state['saving'], error=state['error']))
        worker = self.capture.worker if self.source_started else None
        if worker:
            raw = worker.raw.query(self.raw_last, math.inf)
            dsp = worker.dsp.query(self.dsp_last, math.inf)
            raw = raw[raw[:, 1]/1e6 > self.raw_last]
            dsp = dsp[dsp[:, 0] > self.dsp_last]
            if len(raw):
                self.raw_last = float(raw[-1, 1]/1e6)
            if len(dsp):
                self.dsp_last = float(dsp[-1, 0])
            # Reduce live display bandwidth only. Capture writes native samples to disk.
            raw = raw[-800:][::max(1, math.ceil(min(len(raw),800)/160))]
            dsp = dsp[-240:][::max(1, math.ceil(min(len(dsp),240)/140))]
            packet.update(series(raw, dsp))
        return packet

    async def tick(self):
        current = await self.rpc('tick', station=self.name, worker=self.worker)
        self.last_contact = time.monotonic()
        if not current:
            if self.lease:
                self.clear_lease()
            return
        if self.lease != current['id']:
            self.clear_lease()
            self.lease = current['id']
        if current['expired'] and self.capture.active:
            self.capture.finish('interrupted', 'Hết thời hạn kết nối từ xa.')
        if not self.capture.saving:
            saved = bool(self.job and self.capture.result)
            if saved or current['expired'] or (self.job and self.capture.error):
                await self.rpc('close', lease=self.lease, worker=self.worker, saved=saved,
                               detail=self.capture.error or ('Lượt đo đã hết.' if current['expired'] and not saved else None))
                self.clear_lease()
                return
        if not current['expired']:
            await self.command(current)

    async def send_frames(self):
        while True:
            started = time.monotonic()
            if self.lease and self.source_started:
                try:
                    await self.rpc('frame', lease=self.lease, worker=self.worker, frame=self.frame())
                except (CloudError, OSError, ValueError):
                    pass
            await asyncio.sleep(max(.025, FRAME_INTERVAL_S-(time.monotonic()-started)))

    async def watchdog(self):
        while True:
            self.capture.check()
            if self.capture.active and time.monotonic()-self.last_contact > 8:
                self.capture.finish('interrupted', 'Mất liên lạc với bộ điều khiển từ xa.')
            await asyncio.sleep(.15)

    async def upload(self, path, job):
        if not await self.rpc('complete', lease=job['lease'], recording=job['recording']):
            await asyncio.to_thread(self.cloud.upload, job['owner'],
                                    self.root/'sessions'/job['recording'], lambda *_: None)
            if not await self.rpc('complete', lease=job['lease'], recording=job['recording']):
                raise CloudError('Supabase chưa xác nhận lưu phiên.')
        path.unlink()
        self.retry_at.pop(path, None)
        print('Đã lưu online một phiên EMG.', flush=True)

    async def run(self):
        try:
            await self.rpc('attach', station=self.name, worker=self.worker)
        except CloudError as exc:
            if exc.provider_message == 'Tài khoản chưa được gắn với trạm.':
                detail = f'Tài khoản này chưa gắn với trạm {self.name}. Kiểm tra đăng ký trạm trong Supabase.'
            elif exc.provider_message == 'Trạm đang có chương trình chạy.':
                detail = 'Trạm đã có một chương trình chạy. Đóng bản cũ và thử lại sau 10 giây.'
            elif exc.code == 'PGRST202':
                detail = 'Chưa tìm thấy hàm đăng ký trạm. Chạy SUPABASE_REMOTE.sql trong đúng dự án.'
            else:
                detail = str(exc)
            raise CloudError(f'Gắn trạm thất bại. {detail}', exc.status) from None
        print(f'Trạm {self.name} đang trực tuyến. Giữ cửa sổ này mở.', flush=True)
        frame_task = asyncio.create_task(self.send_frames())
        watchdog = asyncio.create_task(self.watchdog())
        try:
            while True:
                try:
                    await self.tick()
                    self.last_error = None
                    if self.uploading and self.uploading[1].done():
                        path, task = self.uploading
                        try:
                            task.result()
                        except (CloudError, OSError, ValueError) as exc:
                            print(f'Phiên còn trên laptop. Đang chờ tải lại. {exc}', flush=True)
                            self.retry_at[path] = time.monotonic()+8
                        self.uploading = None
                    if not self.uploading:
                        for path in sorted(self.jobs.glob('*.json')):
                            if time.monotonic() < self.retry_at.get(path, 0):
                                continue
                            job = json.loads(path.read_text(encoding='utf-8'))
                            if not (self.root/'sessions'/job['recording']).is_dir():
                                continue
                            if self.lease == job['lease']:
                                continue
                            self.uploading = (path, asyncio.create_task(self.upload(path, job)))
                            break
                except (CloudError, OSError, ValueError) as exc:
                    if self.last_error != str(exc):
                        self.last_error = str(exc)
                        print(self.last_error, flush=True)
                await asyncio.sleep(.55)
        finally:
            tasks = [frame_task, watchdog]
            if self.uploading:
                tasks.append(self.uploading[1])
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.capture.finish('interrupted', 'Trạm đo đã dừng.')
            if self.capture.finalizer:
                await asyncio.to_thread(self.capture.finalizer.join, 10)
            if self.capture.worker:
                self.capture.worker.terminate()
                await asyncio.to_thread(self.capture.worker.thread.join, 10)


def main(name, root, config):
    email = os.environ.get('EMG_STATION_EMAIL') or input('Email tài khoản trạm Supabase: ').strip()
    password = os.environ.get('EMG_STATION_PASSWORD') or getpass('Mật khẩu tài khoản trạm: ')
    cloud = StationCloud(config)
    try:
        try:
            cloud.login(email, password)
        except CloudError as exc:
            if exc.code == 'invalid_credentials':
                detail = 'Email hoặc mật khẩu không đúng. Dùng tài khoản ở Supabase Authentication → Users.'
            elif exc.code == 'email_not_confirmed':
                detail = 'Email chưa xác nhận. Xác nhận trong Supabase Authentication → Users rồi thử lại.'
            else:
                detail = str(exc)
            raise CloudError(f'Đăng nhập Supabase thất bại. {detail}', exc.status) from None
        print('Đã đăng nhập Supabase. Đang kiểm tra đăng ký trạm.', flush=True)
        asyncio.run(Station(root/'remote_station', cloud, name).run())
    except KeyboardInterrupt:
        return
    except (CloudError, ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--name', default='emg')
    parser.add_argument('--data', type=Path, default=Path('web_data'))
    args = parser.parse_args()
    config = json.loads(Path(__file__).with_name('supabase_config.json').read_text())
    main(args.name, args.data, config)
