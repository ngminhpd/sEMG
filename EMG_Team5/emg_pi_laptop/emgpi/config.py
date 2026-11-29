"""Validated run configuration; all DSP amplitudes are volts at ADC input."""
from dataclasses import asdict, dataclass
from typing import Optional
import math


@dataclass
class Config:
    bus: int = 1
    address: int = 0x48
    channel: int = 0
    adc_rate: int = 860
    adc_model: str = 'ads1115'
    full_scale: float = 6.144
    supply_v: float = 5.0
    bias_v: float = 2.5
    warmup_s: float = 2.0
    dsp_rate: Optional[float] = None
    lowcut_hz: float = 20.0
    highcut_hz: Optional[float] = None
    notch_hz: Optional[float] = None
    notch_q: float = 30.0
    filter_order: int = 4
    rms_ms: float = 100.0
    feature_ms: float = 200.0
    hop_ms: float = 50.0
    crossing_threshold_v: float = 0.001
    settle_s: float = 0.5
    batch_size: int = 8
    queue_batches: int = 256
    display_hz: float = 5.0
    duration_s: Optional[float] = None
    label: str = "unlabelled"
    analog_bandlimit_hz: Optional[float] = None

    def validate(self):
        from .ads1x15 import MODELS, RANGES
        if self.bus < 0 or self.address not in range(0x48, 0x4C):
            raise ValueError("I2C bus >= 0; ADS1115 address must be 0x48..0x4b")
        if self.adc_model not in MODELS or self.channel not in range(4) or self.adc_rate not in MODELS[self.adc_model][1]:
            raise ValueError("Channel must be A0..A3; unsupported ADC model/data rate")
        if self.full_scale not in RANGES:
            raise ValueError("Unsupported full-scale range")
        for key in ("supply_v", "bias_v", "warmup_s", "lowcut_hz", "notch_q",
                    "rms_ms", "feature_ms", "hop_ms", "settle_s", "display_hz"):
            v = getattr(self, key)
            if not math.isfinite(v) or v <= 0:
                raise ValueError(key + " must be finite and positive")
        for key in ("dsp_rate", "highcut_hz", "notch_hz", "duration_s", "analog_bandlimit_hz"):
            v = getattr(self, key)
            if v is not None and (not math.isfinite(v) or v <= 0):
                raise ValueError(key + " must be finite and positive")
        if self.warmup_s < 0.2 or not 0 < self.bias_v < self.supply_v:
            raise ValueError("Warmup >= 0.2 s; bias must lie inside the ADC supply")
        if not 1 <= self.filter_order <= 8 or not 1 <= self.display_hz <= 10:
            raise ValueError("Filter order 1..8; terminal display 1..10 Hz")
        if not 1 <= self.batch_size <= 128 or not 2 <= self.queue_batches <= 4096:
            raise ValueError("Invalid queue/batch size")
        if not math.isfinite(self.crossing_threshold_v) or self.crossing_threshold_v < 0:
            raise ValueError("Crossing threshold must be nonnegative")
        if self.hop_ms > self.feature_ms:
            raise ValueError("Feature hop must not exceed its window")
        if self.duration_s is not None and self.duration_s <= self.warmup_s + self.settle_s:
            raise ValueError("Duration must exceed warmup + filter settling")
        if not self.label or len(self.label) > 80 or any(c in self.label for c in "\r\n\x00"):
            raise ValueError("Use a short, single-line label")
        return self

    def to_dict(self):
        return asdict(self)
