"""Paced public-data replay with explicit units/provenance; never opens I2C."""
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import time

from .ads1115 import Sample


def load_replay(path):
    path = Path(path).resolve()
    if path.stat().st_size > 16*1024*1024:
        raise ValueError("Replay CSV must be <=16 MiB; select a short recording first")
    content = path.read_bytes()
    meta = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    if meta.get("schema") != 1 or meta.get("kind") != "public_emg_replay" or meta.get("signal_unit") != "V":
        raise ValueError("Replay needs a metadata JSON with schema=1, kind=public_emg_replay, signal_unit=V")
    if hashlib.sha256(content).hexdigest() != meta.get("csv_sha256"):
        raise ValueError("Replay CSV checksum does not match its metadata")
    fs = meta.get("replay_fs_hz")
    if not isinstance(fs, (int, float)) or not math.isfinite(fs) or fs <= 0:
        raise ValueError("Replay sampling frequency is missing/invalid")
    reader = csv.DictReader(io.StringIO(content.decode("utf-8")))
    if reader.fieldnames != ["time_s", "signal_v", "reference_label"]:
        raise ValueError("Replay CSV columns must be time_s,signal_v,reference_label")
    rows = []
    previous = -1.0
    for record in reader:
        t, v = float(record["time_s"]), float(record["signal_v"])
        label = record["reference_label"]
        if not math.isfinite(t) or not math.isfinite(v) or t < 0 or t <= previous:
            raise ValueError("Replay timestamps must be finite, increasing and nonnegative; signal must be finite")
        if not label or len(label) > 80 or any(c in label for c in "\r\n\x00"):
            raise ValueError("Invalid dataset reference label")
        rows.append((t, v, label));previous = t
        if len(rows) > 250000:
            raise ValueError("Select <=250000 replay samples for the Pi")
    if len(rows) < 21 or abs(rows[0][0]) > 1e-9 or len(rows) != meta.get("samples"):
        raise ValueError("Replay needs >=21 samples starting at t=0; sample count must match metadata")
    meta = dict(meta, input_csv=str(path))
    return rows, meta


class ReplaySource:
    def __init__(self, path, bias_v=2.5, realtime=True, clock=time.monotonic, sleep=time.sleep):
        self.rows, self.metadata = load_replay(path)
        self.bias, self.realtime = bias_v, realtime
        self.clock, self.sleep = clock, sleep
        self.seq = 0
        self.t0 = self.clock()

    def read(self):
        if self.seq >= len(self.rows):
            raise StopIteration
        t, physical_v, label = self.rows[self.seq]
        if self.realtime:
            remaining = self.t0+t-self.clock()
            if remaining > 0:
                self.sleep(remaining)
        # Bias is a virtual DC offset for compatibility with the same DSP;
        # gain=1, no quantization and no invented ADS1115 code.
        sample = Sample(self.seq, t, t, t, None, physical_v+self.bias, label)
        self.seq += 1
        return sample

    def close(self):
        pass
