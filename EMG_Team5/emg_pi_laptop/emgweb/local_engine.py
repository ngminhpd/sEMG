"""Install and run a pinned, CPU-only local model on the laptop."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import tempfile
from threading import Event, Lock, Thread
from urllib.request import Request, urlopen
from zipfile import ZipFile

RELEASE = 'b12803'
RELEASE_URL = f'https://github.com/ggml-org/llama.cpp/releases/download/{RELEASE}/'
MODEL_NAME = 'Qwen3-1.7B-Q4_K_M.gguf'


@dataclass(frozen=True)
class Asset:
    url: str
    size: int
    digest: str


MODEL = Asset(
    'https://huggingface.co/ggml-org/Qwen3-1.7B-GGUF/resolve/'
    'daeb8e2d528a760970442092f6bf1e55c3b659eb/' + MODEL_NAME,
    1282439264, 'd2387ca2dbfee2ffabce7120d3770dadca0b293052bc2f0e138fdc940d9bc7b5')


def runtime_asset():
    if platform.machine().lower() not in ('amd64', 'x86_64'):
        return None
    if platform.system() == 'Windows':
        return Asset(RELEASE_URL + f'llama-{RELEASE}-bin-win-cpu-x64.zip',
                     25324696, 'c9d69aef51a6a66dd39036c62adfa5f857b4e0181ef3dd29972f6672e99fd63b')
    if platform.system() == 'Linux':
        return Asset(RELEASE_URL + f'llama-{RELEASE}-bin-ubuntu-x64.tar.gz',
                     23467873, '9b02ff88d397662064a83e727d899c5f807e378e6b4f79034bc29ccedf31b37f')
    return None


class EngineError(RuntimeError):
    pass


class LocalEngine:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.model = self.folder / MODEL_NAME
        self.runtime = self.folder / RELEASE
        self.binary_name = 'llama-completion.exe' if os.name == 'nt' else 'llama-completion'
        self.asset = runtime_asset()
        self.installing = False
        self.error = None
        self.stage = ''
        self.done = 0
        self.total = 0
        self.lock = Lock()
        self.stop = Event()

    @property
    def binary(self):
        return self.runtime / self.binary_name

    @property
    def ready(self):
        try:
            return self.binary.is_file() and self.model.stat().st_size == MODEL.size
        except OSError:
            return False

    def state(self):
        with self.lock:
            return dict(ready=self.ready, installing=self.installing, stage=self.stage, error=self.error,
                        done=self.done, total=self.total, supported=self.asset is not None)

    def start(self):
        with self.lock:
            if self.asset is None:
                raise EngineError('AI local hỗ trợ Windows và Linux x64.')
            if self.ready or self.installing:
                return
            self.installing = True
            self.error = None
            self.stage = 'Đang chuẩn bị tải'
            self.done = self.total = 0
        Thread(target=self._install, name='emg-ai-install', daemon=True).start()

    def _fetch(self, asset, target, stage):
        partial = target.with_name(target.name + '.part')
        offset = partial.stat().st_size if partial.exists() else 0
        if offset > asset.size:
            partial.unlink()
            offset = 0
        with self.lock:
            self.stage, self.done, self.total = stage, offset, asset.size
        if offset < asset.size:
            headers = {'Range': f'bytes={offset}-'} if offset else {}
            with urlopen(Request(asset.url, headers=headers), timeout=30) as remote:
                if remote.status == 200:
                    offset = 0
                elif remote.status != 206 or remote.headers.get('Content-Range') != (
                        f'bytes {offset}-{asset.size-1}/{asset.size}'):
                    raise EngineError('Máy chủ gửi sai phạm vi tải. Thử tải lại.')
                with partial.open('ab' if offset else 'wb') as local:
                    while not self.stop.is_set():
                        chunk = remote.read(1024 * 1024)
                        if not chunk:
                            break
                        if offset + len(chunk) > asset.size:
                            raise EngineError('Dung lượng tệp tải về sai.')
                        local.write(chunk)
                        offset += len(chunk)
                        with self.lock:
                            self.done = offset
        if self.stop.is_set():
            return False
        if offset != asset.size:
            raise EngineError('Tải chưa đủ. Bấm tải lại để tiếp tục.')
        with self.lock:
            self.stage = 'Đang xác minh tệp'
        with partial.open('rb') as local:
            checksum = hashlib.file_digest(local, 'sha256').hexdigest()
        if checksum != asset.digest:
            partial.unlink()
            raise EngineError('Tệp tải về không khớp SHA-256. Hãy tải lại.')
        partial.replace(target)
        return True

    def _unpack_runtime(self, archive):
        with tempfile.TemporaryDirectory(prefix='runtime-', dir=self.folder) as directory:
            stage = Path(directory)
            if os.name == 'nt':
                with ZipFile(archive) as bundle:
                    bundle.extractall(stage)
            else:
                with tarfile.open(archive) as bundle:
                    bundle.extractall(stage, filter='data')
            candidates = list(stage.rglob(self.binary_name))
            if len(candidates) != 1:
                raise EngineError('Gói chạy AI thiếu tệp chương trình.')
            if self.runtime.exists():
                shutil.rmtree(self.runtime)
            candidates[0].parent.replace(self.runtime)

    def _install(self):
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            archive = self.folder / self.asset.url.rsplit('/', 1)[-1]
            if not self.binary.is_file():
                if not self._fetch(self.asset, archive, 'Đang tải bộ chạy CPU'):
                    return
                self._unpack_runtime(archive)
                archive.unlink(missing_ok=True)
            if not self.ready:
                self._fetch(MODEL, self.model, 'Đang tải Qwen3 1.7B')
        except (OSError, RuntimeError, ValueError, tarfile.TarError) as exc:
            with self.lock:
                self.error = f'Cài AI local chưa xong. {exc}' if isinstance(exc, EngineError) else (
                    'Tải AI local bị gián đoạn. Kiểm tra Internet và dung lượng rồi bấm tải lại.')
        finally:
            with self.lock:
                self.installing = False

    def choose(self, facts, choices):
        if not self.ready:
            raise EngineError('Bấm Tải AI local trước khi tạo nhận định.')
        grammar = 'root ::= ' + ' | '.join(json.dumps(key) for key in choices) + '\n'
        prompt = ('<|im_start|>system\nBạn sắp xếp nhận định đo cơ. Chỉ chọn mã của thông tin '
                  'cần đọc trước. Ưu tiên nguồn công khai nếu public có số liệu phù hợp. '
                  'Nếu chất lượng không đạt hãy ưu tiên chất lượng. Nếu có mốc và '
                  'có thay đổi lực hoặc góc hãy ưu tiên mốc. Nếu thiếu mốc hãy ưu tiên kết quả hôm nay. '
                  'Chọn một mã có sẵn.<|im_end|>\n<|im_start|>user\n'
                  + json.dumps(facts, ensure_ascii=True)
                  + '\nMã cho phép: ' + ', '.join(choices)
                  + '<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n')
        args = [str(self.binary), '--model', str(self.model), '--prompt', prompt,
                '--grammar', grammar, '--no-conversation', '--no-display-prompt',
                '--no-warmup', '--threads', '2', '--threads-batch', '2',
                '--ctx-size', '1024', '--n-predict', '4', '--temp', '0']
        try:
            result = subprocess.run(args, cwd=self.runtime, stdin=subprocess.DEVNULL,
                                    capture_output=True, encoding='utf-8', errors='replace',
                                    timeout=90, check=True,
                                    creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
                                    if os.name == 'nt' else 0)
        except subprocess.TimeoutExpired as exc:
            raise EngineError('AI local xử lý quá lâu. Có thể đóng bớt ứng dụng và thử lại.') from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            raise EngineError('Không mở được bộ chạy AI local trên laptop này.') from exc
        selected = result.stdout.strip().removesuffix(' [end of text]').strip()
        if selected not in choices:
            raise EngineError('AI local chưa trả về lựa chọn hợp lệ.')
        return selected
