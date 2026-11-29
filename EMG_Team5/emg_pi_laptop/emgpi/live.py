"""Bounded, best-effort graph stream on localhost; capture never waits on TCP.

Forward this localhost port with SSH. CSV remains the complete recording;
graph clients may skip display samples to catch up after a slow connection.
"""
from collections import deque
import json
import socket
import threading
import time
import uuid


class LiveServer:
    def __init__(self, port, source, hz=5.0, capacity=8192):
        if not 0 <= port <= 65535:
            raise ValueError("Live port must be 0..65535")
        self.source, self.hz = source, hz
        self.session = uuid.uuid4().hex
        self.rows = deque(maxlen=capacity)
        self.next_seq = 0
        self.stats, self.settings = {}, None
        self.lock = threading.Lock()
        self.closing = threading.Event()
        self.final = None
        self.error = None
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.listener.bind(("127.0.0.1", port))
            self.listener.listen(1)
            self.listener.settimeout(.1)
        except BaseException:
            self.listener.close()
            raise
        self.port = self.listener.getsockname()[1]
        self.client = None
        self.thread = threading.Thread(target=self._run, name="live-graph", daemon=True)
        self.thread.start()

    def publish(self, rows, stats, settings=None):
        # Only small copies under the lock; JSON/network work happens outside.
        with self.lock:
            for row in rows:
                self.rows.append((self.next_seq, tuple(row[:6])))
                self.next_seq += 1
            self.stats = dict(stats)
            if settings is not None:
                self.settings = dict(settings)

    def snapshot(self, cursor):
        with self.lock:
            available = [item for item in self.rows if item[0] > cursor]
            # Reconnecting clients start with a recent tail, never an unlimited
            # replay that could leave their graph seconds behind live capture.
            available = available[-4096:]
            first = available[0][0] if available else self.next_seq
            last = available[-1][0] if available else cursor
            result = dict(type="frame", protocol=1, session=self.session,
                          source=self.source, first_seq=first, last_seq=last,
                          display_skipped=max(0, first-cursor-1) if available else 0,
                          rows=[row for _, row in available],
                          stats=dict(self.stats), settings=self.settings)
        return result

    @staticmethod
    def _send(client, message):
        payload = json.dumps(message, allow_nan=False, separators=(",", ":")).encode("utf-8") + b"\n"
        client.sendall(payload)

    def _run(self):
        try:
            while not self.closing.is_set():
                try:
                    client, _ = self.listener.accept()
                except socket.timeout:
                    continue
                self.client = client
                client.settimeout(.3)
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                cursor = -1
                try:
                    while True:
                        frame = self.snapshot(cursor)
                        self._send(client, frame)
                        cursor = frame["last_seq"]
                        if self.closing.is_set():
                            self._send(client, dict(type="end", protocol=1, session=self.session,
                                                    **(self.final or {})))
                            break
                        self.closing.wait(1/self.hz)
                except (OSError, ValueError):
                    # A viewer can disconnect or stall without failing capture.
                    pass
                finally:
                    client.close()
                    self.client = None
        except OSError as exc:
            if not self.closing.is_set():
                self.error = str(exc)
        finally:
            self.listener.close()

    def close(self, status="completed", error=None):
        self.final = dict(status=status, error=error)
        self.closing.set()
        self.thread.join(1)
        if self.thread.is_alive():
            client = self.client
            if client is not None:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.thread.join(.5)
