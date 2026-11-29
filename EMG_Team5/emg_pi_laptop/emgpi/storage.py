"""Buffered CSV writes on a separate worker; errors are propagated, not hidden."""
import csv
from contextlib import ExitStack
import json
import os
from pathlib import Path
import queue
import threading
import time

RAW_FIELDS = ("seq", "conversion_start_s", "read_end_s", "t_est_s", "raw_adc",
              "input_v", "adc_saturated", "near_supply_rail", "label")
DSP_FIELDS = ("t_s", "segment", "input_v_interpolated", "filtered_v", "rms_v",
              "valid", "state", "prediction", "label")


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


class CSVWriter:
    def __init__(self, directory, capacity=128):
        self.directory = Path(directory)
        self.queue = queue.Queue(maxsize=capacity)
        self.error = None
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, name="csv-writer", daemon=True)
        self.thread.start()
        if not self.ready.wait(5):
            raise IOError("CSV writer did not start")
        self.check()

    def check(self):
        if self.error is not None:
            raise IOError("CSV write failed: " + str(self.error)) from self.error

    def submit(self, kind, rows):
        self.check()
        if not rows:
            return
        try:
            self.queue.put((kind, rows), timeout=1)
        except queue.Full as exc:
            raise IOError("Storage queue full: stopping capture rather than silently losing data") from exc
        self.check()

    def close(self):
        if self.thread.is_alive():
            try:
                self.queue.put(None, timeout=3)
            except queue.Full:
                self.check()
                raise IOError("CSV writer could not drain")
            self.thread.join(8)
            if self.thread.is_alive():
                raise IOError("CSV writer shutdown timed out")
        self.check()

    def _run(self):
        try:
            with ExitStack() as stack:
                files = {name: stack.enter_context((self.directory / (name + ".csv")).open("w", newline="", encoding="utf-8"))
                         for name in ("raw", "dsp")}
                writers = {name: csv.writer(f) for name, f in files.items()}
                writers["raw"].writerow(RAW_FIELDS)
                writers["dsp"].writerow(DSP_FIELDS)
                self.ready.set()
                last_flush = time.monotonic()
                while True:
                    try:
                        item = self.queue.get(timeout=0.25)
                    except queue.Empty:
                        item = "idle"
                    if item is None:
                        break
                    if item != "idle":
                        kind, rows = item
                        writers[kind].writerows(rows)
                    if time.monotonic() - last_flush >= 1:
                        for f in files.values():
                            f.flush()
                        last_flush = time.monotonic()
                for f in files.values():
                    f.flush()
                    os.fsync(f.fileno())
        except BaseException as exc:
            self.error = exc
        finally:
            self.ready.set()
