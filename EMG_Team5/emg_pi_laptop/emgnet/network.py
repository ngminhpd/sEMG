"""Raw TCP client. Qt and DSP never run in the socket thread."""
from collections import deque
import queue
import socket
import threading
import time

from .protocol import PROTOCOL, Decoder, encode, validate_meta


class NetworkReceiver:
    def __init__(self, host, port, expected_source, callback, resume, history_rate=None):
        self.host, self.port, self.expected = host, port, expected_source
        self.callback, self.resume = callback, resume
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.outgoing = deque()
        self.sample_ack = None
        self.socket = None
        self.connected = False
        self.connection_id = 0
        self.meta = None
        self.history_window = 2048
        self.history_rate = history_rate
        self.thread = threading.Thread(target=self._run, name='raw-receiver', daemon=True)
        self.thread.start()

    def send(self, value, connection_id=None):
        with self.lock:
            if (not self.connected or self.stop.is_set()
                    or (connection_id is not None and connection_id != self.connection_id)):
                raise ConnectionError('Pi chưa kết nối hoặc đường truyền đã đổi.')
            command = dict(value, session=self.meta['session'])
            if command['type'] == 'ack':
                if self.sample_ack is None or command['seq'] > self.sample_ack['seq']:
                    self.sample_ack = command
                return
            if len(self.outgoing) >= 128:
                raise queue.Full
            self.outgoing.append(command)

    def _next_commands(self):
        with self.lock:
            commands = list(self.outgoing)
            self.outgoing.clear()
            if self.sample_ack is not None:
                commands.append(self.sample_ack)
                self.sample_ack = None
        return commands

    def _disconnected(self):
        with self.lock:
            self.connected = False
            self.socket = None
            self.outgoing.clear()
            self.sample_ack = None

    def _receive(self, conn):
        with self.lock:
            self.socket = conn
        conn.settimeout(.1)
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        decoder = Decoder()
        last_message = time.monotonic()
        hello = False
        while not self.stop.is_set():
            if hello:
                for command in self._next_commands():
                    conn.sendall(encode(command))
            try:
                data = conn.recv(65536)
            except socket.timeout:
                if time.monotonic()-last_message > 4:
                    raise TimeoutError('Pi không gửi dữ liệu hoặc heartbeat trong 4 giây.')
                continue
            if not data:
                raise ConnectionError('Pi hoặc SSH tunnel đã đóng kết nối.')
            last_message = time.monotonic()
            for message in decoder.feed(data):
                if not hello:
                    if message.get('type') != 'hello' or message.get('protocol') != PROTOCOL:
                        raise ValueError('Unsupported Pi protocol')
                    meta = validate_meta(message.get('meta'))
                    if meta['source'] != self.expected:
                        raise ValueError('Pi đang phát '+meta['source']+'; chế độ laptop yêu cầu '+self.expected)
                    if meta.get('history_flow') != 'committed-v1':
                        raise ValueError('Bộ thu Pi chưa hỗ trợ lấy bù raw. Cần v2.1.1 trở lên.')
                    after = self.resume(meta['session'])
                    subscribe = dict(type='subscribe', session=meta['session'],
                                     after_seq=after, history_window=self.history_window)
                    if self.history_rate is not None:
                        subscribe['history_rate_sps'] = self.history_rate
                    conn.sendall(encode(subscribe))
                    with self.lock:
                        self.meta = meta
                        self.connection_id += 1
                        connection_id = self.connection_id
                        self.connected = True
                    hello = True
                    self.callback(dict(message, _connection_id=connection_id))
                    self.callback(dict(type='connection', state='connected', _connection_id=connection_id))
                else:
                    self.callback(dict(message, _connection_id=connection_id))
                    if message.get('type') == 'end':
                        try:
                            conn.sendall(encode(dict(type='end_ack', session=self.meta['session'],
                                                     latest_seq=message.get('latest_seq'))))
                        except OSError:
                            pass  # END still reached the worker.
                        self.stop.set()
                        return

    def _run(self):
        retry_delay = .5
        while not self.stop.is_set():
            fatal = False
            error = None
            previous_id = self.connection_id
            try:
                self.callback(dict(type='connection', state='connecting'))
                with socket.create_connection((self.host, self.port), timeout=2) as conn:
                    self._receive(conn)
            except ValueError as exc:
                fatal, error = True, str(exc)
            except (OSError, RuntimeError, queue.Full) as exc:
                error = str(exc)
            finally:
                self._disconnected()
            if error and not self.stop.is_set():
                self.callback(dict(type='network_error', fatal=fatal, error=error))
            if fatal:
                return
            retry_delay = .5 if self.connection_id != previous_id else min(2, retry_delay*1.5)
            self.stop.wait(retry_delay)

    def close(self):
        self.stop.set()
        with self.lock:
            sock = self.socket
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if threading.current_thread() is not self.thread:
            self.thread.join(3)
