"""ADS1115 single-shot driver. No GPIO/ALERT wire and no assumed-new reads.

The OS bit is meaningful for completion in single-shot mode. A new conversion
is explicitly requested before every returned reading. Actual rate depends on
Linux scheduling and I2C overhead; the 860 SPS register is not the capture rate.
"""
from dataclasses import dataclass
import math
import time
from typing import Optional

RATES = {8: 0, 16: 1, 32: 2, 64: 3, 128: 4, 250: 5, 475: 6, 860: 7}
RANGES = {6.144: 0, 4.096: 1, 2.048: 2, 1.024: 3, 0.512: 4, 0.256: 5}


@dataclass(frozen=True)
class Sample:
    seq: int
    start_s: float
    read_s: float
    estimated_s: float
    raw: Optional[int]
    volts: float
    label: Optional[str] = None


class ADS1115:
    def __init__(self, bus=1, address=0x48, channel=0, rate=860,
                 full_scale=6.144, transport=None, clock=time.monotonic,
                 sleep=time.sleep):
        if channel not in range(4) or rate not in RATES or full_scale not in RANGES:
            raise ValueError("Invalid ADS1115 configuration")
        self.bus = bus
        self.address, self.rate, self.full_scale = address, rate, full_scale
        self.clock, self.sleep = clock, sleep
        self.word = (0x8000 | ((4 + channel) << 12) | (RANGES[full_scale] << 9)
                     | 0x0100 | (RATES[rate] << 5) | 0x0003)
        if transport is None:
            try:
                from smbus2 import SMBus
            except ImportError as exc:
                raise RuntimeError("Install smbus2 on the Pi (see install_pi.sh)") from exc
            transport = SMBus(bus)
        self.io = transport
        self.t0 = self.clock()
        self.seq = 0

    def _read(self, register):
        try:
            data = self.io.read_i2c_block_data(self.address, register, 2)
        except OSError as exc:
            raise OSError(exc.errno, "I2C read bus={} address=0x{:02x} register=0x{:02x}: {}".format(
                self.bus, self.address, register, exc.strerror or str(exc))) from exc
        if len(data) != 2:
            raise IOError("ADS1115 returned a short register read")
        return (data[0] << 8) | data[1]

    def read_config(self):
        return self._read(1)

    def read(self):
        try:
            self.io.write_i2c_block_data(self.address, 1, [self.word >> 8, self.word & 255])
        except OSError as exc:
            raise OSError(exc.errno, "I2C conversion-start write bus={} address=0x{:02x}: {}".format(
                self.bus, self.address, exc.strerror or str(exc))) from exc
        start = self.clock()
        self.sleep(0.9 / self.rate)
        deadline = start + max(0.05, 5.0 / self.rate)
        while True:
            status = self._read(1)
            if (status & 0x7FFF) != (self.word & 0x7FFF):
                raise IOError("ADS1115 config changed: another process/device may be using it")
            if status & 0x8000:
                break
            if self.clock() >= deadline:
                raise TimeoutError("ADS1115 conversion timed out")
            self.sleep(min(0.00015, 0.1 / self.rate))
        raw = self._read(0)
        if raw & 0x8000:
            raw -= 0x10000
        end = self.clock()
        sample = Sample(self.seq, start - self.t0, end - self.t0,
                        (start + end) * 0.5 - self.t0,
                        raw, raw * self.full_scale / 32768.0)
        self.seq += 1
        return sample

    def close(self):
        self.io.close()


class SimulatedADS1115:
    """Deterministic synthetic data, not a recording or trained model."""
    def __init__(self, rate=860, full_scale=6.144, bias_v=2.5, seed=7,
                 realtime=False, duration_s=15.0, pattern="bursts", amplitude=1.0,
                 gap_at=None, gap_s=0.1):
        import numpy as np
        self.rate, self.full_scale, self.bias_v = rate, full_scale, bias_v
        self.rng = np.random.default_rng(seed)
        self.realtime, self.duration_s = realtime, duration_s
        self.pattern, self.amplitude = pattern, amplitude
        self.gap_at, self.gap_s = gap_at, gap_s
        self.seq = 0
        self.elapsed = 0.0
        self.wall_start = time.monotonic()

    def read(self):
        if self.seq >= round(self.duration_s * self.rate):
            raise StopIteration
        if self.seq:
            self.elapsed += (1.0 / self.rate) * (1 + float(self.rng.uniform(-0.02, 0.02)))
        if self.gap_at is not None and self.seq == self.gap_at:
            self.elapsed += self.gap_s
        t = self.elapsed
        if self.realtime:
            time.sleep(max(0.0, self.wall_start + t - time.monotonic()))
        active = self.pattern == "active" or (self.pattern == "bursts" and int(t / 3) % 2 == 1)
        amp = (0.025 if active else 0.0008) * self.amplitude
        v = (self.bias_v + amp * (math.sin(2 * math.pi * 83 * t)
             + 0.55 * math.sin(2 * math.pi * 137 * t))
             + 0.003 * math.sin(2 * math.pi * 50 * t)
             + 0.01 * math.sin(2 * math.pi * 3 * t)
             + float(self.rng.normal(0, 0.0003)))
        raw = max(-32768, min(32767, round(v * 32768 / self.full_scale)))
        result = Sample(self.seq, t - 0.00055, t + 0.00055, t, raw,
                        raw * self.full_scale / 32768)
        self.seq += 1
        return result

    def close(self):
        pass
