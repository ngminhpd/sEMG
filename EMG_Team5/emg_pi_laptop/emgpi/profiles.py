"""Portable JSON profiles; no pickle or unverified synthetic trained models."""
import json
from pathlib import Path
import numpy as np
from .dsp import FEATURE_NAMES


def load_profile(path, kind):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema") != 1 or data.get("kind") != kind:
        raise ValueError("Unsupported " + kind + " profile")
    if data.get("source") not in ("ads1115", "simulated"):
        raise ValueError("Profile source is missing")
    return data


def validate_profile(profile, resolved, source):
    if profile["source"] != source:
        raise ValueError("Synthetic profiles cannot be used on real EMG (and vice versa)")
    old = profile["dsp"]
    for key in ("fs_hz", "lowcut_hz", "highcut_hz", "notch_hz", "notch_q", "order",
                "bias_v", "rms_ms", "feature_ms", "hop_ms", "crossing_threshold_v"):
        a, b = old.get(key), resolved.get(key)
        if a is None or b is None:
            same = a is b
        else:
            same = abs(float(a) - float(b)) <= 1e-6 * max(1, abs(float(a)))
        if not same:
            raise ValueError("Profile DSP mismatch: " + key + "; reuse the same configuration")


class Activity:
    def __init__(self, profile=None):
        self.profile = profile
        self.active = False
        if profile is not None:
            self.on = float(profile["on_rms_v"])
            self.off = float(profile["off_rms_v"])
            if not np.isfinite([self.on, self.off]).all() or not 0 <= self.off < self.on:
                raise ValueError("Invalid hysteresis thresholds")

    def reset(self):
        self.active = False

    def update(self, rms, valid):
        if not valid:
            self.active = False
            return "settling"
        if self.profile is None:
            return "uncalibrated"
        if not self.active and rms >= self.on:
            self.active = True
        elif self.active and rms <= self.off:
            self.active = False
        return "active" if self.active else "rest"


class LinearModel:
    def __init__(self, profile):
        if tuple(profile.get("features", [])) != FEATURE_NAMES:
            raise ValueError("Model feature order does not match")
        self.classes = profile["classes"]
        if not 2 <= len(self.classes) <= 32 or len(set(self.classes)) != len(self.classes):
            raise ValueError("Invalid class list")
        self.mean = np.asarray(profile["mean"], dtype=float)
        self.scale = np.asarray(profile["scale"], dtype=float)
        self.weights = np.asarray(profile["weights"], dtype=float)
        self.bias = np.asarray(profile["intercept"], dtype=float)
        n = len(FEATURE_NAMES)
        if self.mean.shape != (n,) or self.scale.shape != (n,) or self.weights.shape != (len(self.classes), n) or self.bias.shape != (len(self.classes),):
            raise ValueError("Invalid model dimensions")
        if not all(np.isfinite(a).all() for a in [self.mean, self.scale, self.weights, self.bias]) or np.any(self.scale <= 0):
            raise ValueError("Invalid model parameters")

    def predict(self, feature_vector):
        scores = self.weights @ ((feature_vector - self.mean) / self.scale) + self.bias
        return str(self.classes[int(np.argmax(scores))])
