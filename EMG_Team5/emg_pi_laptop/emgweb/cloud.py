"""Supabase Auth and private artifact synchronization."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .capture import sha256

BUCKET = 'emg-recordings'
CANONICAL = ('raw.csv.gz', 'dsp.csv.gz', 'metadata.json', 'summary.json', 'events.jsonl')
FILES = (*CANONICAL, 'manifest.json')
MAX_BYTES = 32*1024*1024
HISTORY_PAGE_SIZE = 100
ID = re.compile(r'[a-f0-9]{32}')
HASH = re.compile(r'[a-f0-9]{64}')


class CloudError(RuntimeError):
    def __init__(self, message, status=0, *, code=None, provider_message=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.provider_message = provider_message


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Supabase:
    def __init__(self, config):
        self.url = config['url'].rstrip('/')
        parsed = urlsplit(self.url)
        if parsed.scheme != 'https' or not re.fullmatch(r'[a-z0-9]+\.supabase\.co', parsed.netloc) or parsed.path or parsed.query or parsed.fragment:
            raise ValueError('Project URL phải có dạng https://<project>.supabase.co')
        self.key = config['publishable_key']
        if not self.key.startswith('sb_publishable_'):
            raise ValueError('Cần publishable key Supabase.')
        self.opener = build_opener(NoRedirect())
        self.auth_lock = threading.RLock()
        self.auth = None

    def request(self, method, path, body=None, content_type='application/json', headers=None, token=None, limit=MAX_BYTES):
        merged = {'apikey': self.key, 'content-type': content_type, **(headers or {})}
        if token:
            merged['authorization'] = 'Bearer '+token
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body, allow_nan=False).encode()
        req = Request(self.url+path, data=body, headers=merged, method=method)
        try:
            with self.opener.open(req, timeout=15) as response:
                data = response.read(limit+1)
        except HTTPError as exc:
            status = exc.code
            try:
                detail = json.loads(exc.read(4096))
            except (OSError, ValueError):
                detail = {}
            finally:
                exc.close()
            if not isinstance(detail, dict):
                detail = {}
            raise CloudError(
                f'Supabase trả HTTP {status}. Kiểm tra đăng nhập, SQL thiết lập và dung lượng.',
                status, code=detail.get('error_code') or detail.get('code'),
                provider_message=detail.get('message') or detail.get('msg'),
            ) from None
        except (URLError, OSError, TimeoutError) as exc:
            raise CloudError(f'Không liên lạc được Supabase ({type(exc).__name__}).') from None
        if len(data)>limit:
            raise CloudError('File vượt giới hạn tải cho một hiện vật.')
        return data

    def login(self, email, password):
        with self.auth_lock:
            data = self.request('POST', '/auth/v1/token?grant_type=password',
                                dict(email=email, password=password), limit=65536)
            self.set_auth(data)
            return self.owner()

    def set_auth(self, response):
        parsed = json.loads(response)
        owner = str(parsed['user']['id'])
        if not re.fullmatch(r'[a-f0-9-]{36}', owner):
            raise CloudError('Supabase trả tài khoản không hợp lệ.')
        self.auth = dict(owner=owner, access=parsed['access_token'], refresh=parsed['refresh_token'],
                         expiry=time.monotonic()+int(parsed.get('expires_in', 3600)))

    def owner(self):
        with self.auth_lock:
            return self.auth['owner'] if self.auth else None

    def logout(self):
        with self.auth_lock:
            self.auth = None

    def token(self, owner):
        with self.auth_lock:
            if not self.auth or self.auth['owner'] != owner:
                raise CloudError('Hãy đăng nhập đúng tài khoản đã gắn với bản ghi.', 401)
            if time.monotonic()+45 >= self.auth['expiry']:
                try:
                    self.set_auth(self.request('POST', '/auth/v1/token?grant_type=refresh_token',
                                               dict(refresh_token=self.auth['refresh']), limit=65536))
                except CloudError as exc:
                    if exc.status in (400, 401, 403):
                        self.auth = None
                    raise
                if self.auth['owner'] != owner:
                    self.auth = None
                    raise CloudError('Tài khoản đồng bộ đã thay đổi.', 401)
            return self.auth['access']

    def authorized(self, owner, method, path, body=None, **kwargs):
        return self.request(method, path, body, token=self.token(owner), **kwargs)

    def table(self, owner, method, table, query, body=None, **kwargs):
        data = self.authorized(owner, method, f'/rest/v1/{table}?'+urlencode(query), body, **kwargs)
        return json.loads(data) if data else None

    @staticmethod
    def object_path(owner, session, filename, authenticated=False):
        kind = 'authenticated/' if authenticated else ''
        return f'/storage/v1/object/{kind}{BUCKET}/{owner}/{session}/{quote(filename)}'

    def get_object(self, owner, session, name, limit):
        return self.authorized(owner, 'GET', self.object_path(owner, session, name, True), limit=limit)

    def upload(self, owner, directory, progress):
        session = directory.name
        manifest = load_manifest(directory)
        files = {**manifest['files'], 'manifest.json': {'size': (directory/'manifest.json').stat().st_size,
                                                       'sha256': sha256(directory/'manifest.json')}}
        summary = json.loads((directory/'summary.json').read_text(encoding='utf-8'))
        meta = json.loads((directory/'metadata.json').read_text(encoding='utf-8'))
        public_summary = {k: summary[k] for k in ('id','source','status','quality','duration','created_at',
                                                  'metrics','assessment','raw_samples','missing_samples')}
        if summary.get('partial'):
            public_summary['partial'] = True
        if summary.get('report'):
            public_summary['report'] = summary['report']
        record = dict(id=session, owner_id=owner, capture_session=meta['session'], seq_start=meta['seq_start'],
                      seq_end=meta['seq_end'], source=summary['source'], created_at=summary['created_at'],
                      duration=summary['duration'], quality=summary['quality'], summary=public_summary,
                      format_version=1, manifest_sha256=files['manifest.json']['sha256'], commit_state='uploading')
        key = {'id': 'eq.'+session}
        existing = self.table(owner, 'GET', 'emg_sessions', {**key, 'select': 'manifest_sha256,commit_state'})
        if existing and existing[0]['manifest_sha256'] != record['manifest_sha256']:
            raise CloudError('UUID đã có trên Supabase với nội dung khác.')
        if not existing:
            self.table(owner, 'POST', 'emg_sessions', {}, record, headers={'Prefer':'return=minimal'})
        for index, name in enumerate(FILES, 1):
            expected = files[name]
            data = (directory/name).read_bytes()
            if len(data) != expected['size'] or hashlib.sha256(data).hexdigest() != expected['sha256']:
                raise CloudError('File local không khớp manifest: '+name)
            content_type = {'gz': 'application/gzip', 'json': 'application/json', 'jsonl': 'text/plain'}[name.rsplit('.',1)[1]]
            if not existing or existing[0]['commit_state'] != 'committed':
                try:
                    self.authorized(owner, 'POST', self.object_path(owner, session, name), data,
                                    content_type=content_type, headers={'x-upsert': 'false'}, limit=65536)
                except CloudError as exc:
                    if exc.status not in (400, 409):
                        raise
                    # Storage may report a duplicate as HTTP 400 or 409.
                    # Accept only when the authenticated read below matches the byte hash.
            remote = self.get_object(owner, session, name, expected['size'])
            if len(remote) != expected['size'] or hashlib.sha256(remote).hexdigest() != expected['sha256']:
                raise CloudError('File online không khớp SHA-256: '+name)
            if not existing or existing[0]['commit_state'] != 'committed':
                self.table(owner, 'POST', 'emg_artifacts', {'on_conflict':'session_id,relative_path'},
                           dict(session_id=session, owner_id=owner, relative_path=name, size_bytes=expected['size'],
                                sha256=expected['sha256'], content_type=content_type),
                           headers={'Prefer':'resolution=merge-duplicates,return=minimal'})
            progress(index, len(FILES))
        updated = self.table(owner, 'PATCH', 'emg_sessions', {**key, 'select': 'id,commit_state'},
                             {'commit_state':'committed'}, headers={'Prefer':'return=representation'})
        if not updated or updated[0]['commit_state'] != 'committed':
            raise CloudError('Chưa xác nhận được phiên trên database.')

    def list(self, owner, offset=0):
        records = self.table(owner, 'GET', 'emg_sessions',
                             {'commit_state':'eq.committed', 'select':'summary', 'order':'created_at.desc,id.desc',
                              'limit':HISTORY_PAGE_SIZE, 'offset':offset})
        return [record['summary'] for record in records]

    def session_progress(self, owner, session, manifest_hash):
        records = self.table(owner, 'GET', 'emg_sessions',
                             {'id':'eq.'+session, 'commit_state':'eq.committed',
                              'manifest_sha256':'eq.'+manifest_hash, 'select':'summary'})
        return records[0]['summary'].get('progress_report') if records else None

    def download(self, owner, session, base):
        records = self.table(owner, 'GET', 'emg_sessions',
                             {'id':'eq.'+session, 'commit_state':'eq.committed', 'select':'manifest_sha256'})
        if not records:
            raise CloudError('Không có bản ghi online thuộc tài khoản này.', 404)
        payload = self.get_object(owner, session, 'manifest.json', 65536)
        if hashlib.sha256(payload).hexdigest() != records[0]['manifest_sha256']:
            raise CloudError('Manifest online không khớp SHA-256.')
        manifest = validate_manifest(json.loads(payload), session)
        base.mkdir(parents=True, exist_ok=True)
        final = base/session
        temporary = base/('.'+session)
        shutil.rmtree(temporary, ignore_errors=True)
        temporary.mkdir()
        try:
            for name, expected in manifest['files'].items():
                data = self.get_object(owner, session, name, expected['size'])
                if len(data) != expected['size'] or hashlib.sha256(data).hexdigest() != expected['sha256']:
                    raise CloudError('Bản tải về không khớp SHA-256: '+name)
                (temporary/name).write_bytes(data)
            (temporary/'manifest.json').write_bytes(payload)
            if final.exists():
                shutil.rmtree(final)
            temporary.replace(final)
            return final
        finally:
            shutil.rmtree(temporary, ignore_errors=True)


def validate_manifest(manifest, session):
    if (manifest.get('id') != session or not ID.fullmatch(session) or manifest.get('format_version') != 1
            or set(manifest.get('files', {})) != set(CANONICAL)):
        raise ValueError('Manifest bản ghi không hợp lệ.')
    for verified in manifest['files'].values():
        if (type(verified['size']) is not int or not 0 <= verified['size'] <= MAX_BYTES
                or not HASH.fullmatch(verified['sha256'])):
            raise ValueError('Mục trong manifest không hợp lệ.')
    return manifest


def load_manifest(directory):
    return validate_manifest(json.loads((directory/'manifest.json').read_text(encoding='utf-8')), directory.name)


class Sync:
    def __init__(self, root, client):
        self.root, self.client = Path(root), client
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root/'sync.sqlite'
        self.stop = threading.Event()
        self.wake = threading.Event()
        with closing(self.open()) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, owner TEXT, state TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
                done INTEGER DEFAULT 0, next REAL DEFAULT 0, error TEXT)''')
            db.execute("UPDATE jobs SET state='pending', next=0 WHERE state='uploading'")
        base = self.root/'sessions'
        for path in base.iterdir() if base.exists() else []:
            if ID.fullmatch(path.name) and (path/'manifest.json').is_file():
                self.enqueue(path)
        self.thread = threading.Thread(target=self.run, name='supabase-sync', daemon=True)
        self.thread.start()

    def open(self):
        db = sqlite3.connect(self.db, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def enqueue(self, directory):
        metadata_path = directory/'metadata.json'
        try:
            recorded_owner = json.loads(metadata_path.read_text(encoding='utf-8')).get('account_id')
        except (OSError, ValueError, AttributeError):
            recorded_owner = None
        with closing(self.open()) as db, db:
            db.execute('INSERT OR IGNORE INTO jobs(id,owner) VALUES (?,?)',
                       (directory.name, recorded_owner or self.client.owner()))
        self.wake.set()

    def update(self, session, **fields):
        sql = ','.join(f'{column}=?' for column in fields)
        with closing(self.open()) as db, db:
            db.execute(f'UPDATE jobs SET {sql} WHERE id=?', (*fields.values(), session))

    def schedule(self):
        with closing(self.open()) as db, db:
            db.execute("UPDATE jobs SET next=0,state='pending' WHERE state='retry'")
        self.wake.set()

    def states(self):
        with closing(self.open()) as db:
            return {r['id']: dict(r) for r in db.execute('SELECT id,state,done,error FROM jobs')}

    def job(self, session):
        with closing(self.open()) as db:
            row = db.execute('SELECT owner,state FROM jobs WHERE id=?', (session,)).fetchone()
            return dict(row) if row else {}

    def run(self):
        while not self.stop.is_set():
            owner = self.client.owner()
            job = None
            if owner:
                with closing(self.open()) as db:
                    job = db.execute("SELECT * FROM jobs WHERE (owner=? OR owner IS NULL) "
                                     "AND state IN ('pending','retry') AND next<=? ORDER BY rowid LIMIT 1",
                                     (owner,time.time())).fetchone()
            if not job:
                self.wake.wait(1)
                self.wake.clear()
                continue
            session = job['id']
            self.update(session, owner=owner, state='uploading', error=None, done=0)
            try:
                self.client.upload(owner, self.root/'sessions'/session,
                                   lambda count, total: self.update(session, done=count))
                self.update(session, state='committed', done=len(FILES))
            except (CloudError, OSError, ValueError, KeyError, TypeError) as exc:
                attempts = job['attempts']+1
                self.update(session, state='retry', attempts=attempts,
                            next=time.time()+min(300, 2**min(attempts, 9)), error=str(exc))
