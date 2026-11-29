"""Streaming resampling, causal SOS filters, RMS and time-domain features."""
from collections import deque
import math
import numpy as np
from scipy import signal

FEATURE_NAMES = ("rms_v", "mav_v", "wl_v_per_s", "zc_per_s", "ssc_per_s")


def measure_timing(samples):
    times = np.asarray([s.estimated_s for s in samples])
    dt = np.diff(times)
    if len(dt) < 20 or not np.all(np.isfinite(dt)) or np.any(dt <= 0):
        raise ValueError("Need at least 21 monotonically timed conversion samples")
    return {"median_hz": float(1 / np.median(dt)),
            "mean_hz": float((len(times) - 1) / (times[-1] - times[0])),
            "p90_interval_s": float(np.percentile(dt, 90)),
            "p99_interval_s": float(np.percentile(dt, 99)),
            "interval_cv": float(np.std(dt) / np.mean(dt))}


def resolve_dsp(config, timing):
    safe_rate = min(config.adc_rate, 0.9 / timing["p90_interval_s"])
    if config.dsp_rate is None:
        display_safe_rate=min(safe_rate,1200) if config.adc_model=='ads1015' else safe_rate
        fs = float(max(1, math.floor(display_safe_rate / 5) * 5))
    else:
        fs = float(config.dsp_rate)
        if fs > safe_rate * 1.02:
            raise ValueError("Requested DSP rate exceeds measured acquisition headroom; "
                             "use --dsp-rate auto or lower the DSP rate")
    high = float(config.highcut_hz if config.highcut_hz is not None else min(450 if config.adc_model=='ads1015' else 300, 0.4 * fs))
    if not 0 < config.lowcut_hz < high < fs * 0.5:
        raise ValueError("Invalid bandpass for measured rate; lower cutoffs or use a faster ADC")
    if high > .45 * fs:
        raise ValueError("Highcut must be <= 0.45 * DSP rate to leave an anti-alias transition band")
    if config.notch_hz is not None and not config.lowcut_hz < config.notch_hz < high:
        raise ValueError("Notch must lie inside the configured bandpass")
    return {"fs_hz": fs, "lowcut_hz": float(config.lowcut_hz), "highcut_hz": high,
            "notch_hz": config.notch_hz, "notch_q": float(config.notch_q),
            "order": config.filter_order, "bias_v": config.bias_v,
            "rms_ms": config.rms_ms, "feature_ms": config.feature_ms,
            "hop_ms": config.hop_ms, "crossing_threshold_v": config.crossing_threshold_v,
            "settle_s": config.settle_s}


class UniformResampler:
    """Linear interpolation on a uniform grid, never across a detected large gap.

    Resampling is not an anti-alias filter and cannot restore missing bandwidth.
    Each returned segment is (times, volts, new_segment). No samples are invented
    inside gaps larger than gap_limit_s.
    """
    def __init__(self, fs, gap_limit_s):
        self.fs = fs
        self.step = 1 / fs
        self.gap_limit_s = gap_limit_s
        self.last = None
        self.next_time = None
        self.gaps = 0

    def feed(self, times, volts):
        times = np.asarray(times, dtype=float)
        volts = np.asarray(volts, dtype=float)
        if not len(times):
            return []
        if times.shape != volts.shape or not np.all(np.isfinite(times)) or not np.all(np.isfinite(volts)):
            raise ValueError("Invalid resampler input")
        if np.any(np.diff(times) <= 0) or (self.last is not None and times[0] <= self.last[0]):
            raise ValueError("Sample times must be strictly increasing")
        if self.last is not None:
            times = np.r_[self.last[0], times]
            volts = np.r_[self.last[1], volts]
        cuts = np.flatnonzero(np.diff(times) > self.gap_limit_s) + 1
        result = []
        lo = 0
        fresh = self.next_time is None
        for hi in list(cuts) + [len(times)]:
            ts, vs = times[lo:hi], volts[lo:hi]
            if fresh:
                self.next_time = float(ts[0])
            if self.next_time <= ts[-1] + 1e-12:
                count = int(math.floor((ts[-1] - self.next_time) * self.fs + 1e-9)) + 1
                grid = self.next_time + np.arange(count) / self.fs
                result.append((grid, np.interp(grid, ts, vs), fresh))
                self.next_time += count / self.fs
            if hi < len(times):
                self.gaps += 1
                fresh = True
            else:
                fresh = False
            lo = hi
        self.last = (float(times[-1]), float(volts[-1]))
        return result


class CausalFilter:
    def __init__(self, resolved):
        self.settings = dict(resolved)
        fs = resolved["fs_hz"]
        self.sos = signal.butter(resolved["order"],
                                 [resolved["lowcut_hz"], resolved["highcut_hz"]],
                                 btype="bandpass", fs=fs, output="sos")
        if resolved["notch_hz"] is not None:
            bn, an = signal.iirnotch(resolved["notch_hz"], resolved["notch_q"], fs=fs)
            self.sos = np.vstack((self.sos, signal.tf2sos(bn, an)))
        self.initial_zi = signal.sosfilt_zi(self.sos)
        self.zi = None

    def reset(self):
        self.zi = None

    def process(self, volts):
        x = np.asarray(volts, dtype=float) - self.settings["bias_v"]
        if not len(x):
            return x
        if self.zi is None:
            self.zi = self.initial_zi * x[0]
        y, self.zi = signal.sosfilt(self.sos, x, zi=self.zi)
        return y


class SourceAntiAlias:
    """Causal lowpass BEFORE lowering the DSP rate.

    Sampling intervals are not perfectly regular; this digital filter uses the
    measured median input rate. It reduces aliases introduced by resampling,
    but is not a replacement for the analog front-end anti-alias filter.
    """
    def __init__(self, source_fs, dsp_fs, highcut):
        self.settings = {"approximate_source_fs_hz": source_fs,
                         "pass_hz": highcut, "stop_hz": dsp_fs / 2,
                         "pass_ripple_db": .2, "stop_attenuation_db": 60,
                         "method": "causal elliptic SOS at measured median source rate"}
        if not 0 < highcut < dsp_fs / 2 < source_fs / 2:
            raise ValueError("Anti-alias filter needs source Fs > DSP Fs and a transition band")
        self.sos = signal.iirdesign(highcut, dsp_fs / 2, .2, 60,
                                    fs=source_fs, ftype="ellip", output="sos")
        self.initial_zi = signal.sosfilt_zi(self.sos)
        self.zi = None

    def reset(self):
        self.zi = None

    def process(self, x):
        x = np.asarray(x, dtype=float)
        if self.zi is None:
            self.zi = self.initial_zi * x[0]
        y, self.zi = signal.sosfilt(self.sos, x, zi=self.zi)
        return y


def features(values, fs, threshold_v=0.001):
    x = np.asarray(values, dtype=float)
    if x.ndim != 1 or len(x) < 3 or not np.all(np.isfinite(x)):
        raise ValueError("Feature window must contain at least 3 finite samples")
    d = np.diff(x)
    zc = (x[:-1] * x[1:] < 0) & (np.abs(d) >= threshold_v)
    ssc = (d[:-1] * d[1:] < 0) & (np.abs(d[:-1]) >= threshold_v) & (np.abs(d[1:]) >= threshold_v)
    duration = (len(x) - 1) / fs
    return np.array([np.sqrt(np.mean(x * x)), np.mean(np.abs(x)),
                     np.sum(np.abs(d)) / duration, np.sum(zc) / duration,
                     np.sum(ssc) / duration], dtype=float)


class Envelope:
    def __init__(self, fs, rms_ms, feature_ms, hop_ms):
        self.rms_n = max(1, round(fs * rms_ms / 1000))
        self.feature_n = max(3, round(fs * feature_ms / 1000))
        self.hop_n = max(1, round(fs * hop_ms / 1000))
        self.squares = deque()
        self.total = 0.0
        self.window = deque(maxlen=self.feature_n)
        self.counter = 0

    def reset(self):
        self.squares.clear()
        self.window.clear()
        self.total = 0.0
        self.counter = 0

    def update(self, value):
        sq = float(value * value)
        self.squares.append(sq)
        self.total += sq
        if len(self.squares) > self.rms_n:
            self.total -= self.squares.popleft()
        self.window.append(float(value))
        self.counter += 1
        rms = math.sqrt(max(0, self.total) / len(self.squares))
        ready = len(self.squares) == self.rms_n
        feature_ready = len(self.window) == self.feature_n and (self.counter - self.feature_n) % self.hop_n == 0
        return rms, ready, feature_ready
