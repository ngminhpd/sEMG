"""Explainable live EMG activity indication, not a gesture/clinical classifier."""
from collections import deque
import math

import numpy as np


class LiveActivity:
    def __init__(self, fs, lsb_v, supply_v=5, physical=False, notch_hz=None):
        self.fs, self.lsb_v, self.supply_v = fs, lsb_v, supply_v
        self.physical = physical
        self.notch_hz = notch_hz
        self.raw_mains_ratio = 0.
        self.window = deque(maxlen=max(32, round(2*fs)))
        self.rest = None
        self.calibration_id = None
        self.active = False
        self.pending_since = None
        self.last_t = None
        self.segment = None
        self.last_spectrum = -math.inf
        self.mains_ratio = 0.
        self.flat = False
        self.block_until = -math.inf
        self.bouts = 0
        self.state = dict(code='needs_rest', label='CHƯA LẤY MỨC NGHỈ', reason='Lấy mức nghỉ hợp lệ trước khi nhận biết hoạt động')

    def block(self, reason, until=None):
        self.active = False
        self.pending_since = None
        if until is not None:
            self.block_until = max(self.block_until, until)
        self.state = dict(code='invalid', label='TÍN HIỆU KHÔNG ĐẠT', reason=reason)

    def _spectrum(self, t):
        values = np.asarray(self.window)
        raw = values[:, 0]
        self.last_spectrum = t
        self.flat = bool(len(raw) >= round(1.9*self.fs) and np.ptp(raw) < self.lsb_v*.5)
        taper = np.hanning(len(raw))
        power = np.abs(np.fft.rfft((values-values.mean(axis=0))*taper[:, None], axis=0))**2
        freq = np.fft.rfftfreq(len(raw), 1/self.fs)
        band = (freq >= 20) & (freq <= min(450, self.fs*.45))
        mains = ((abs(freq-50) <= 2) | (abs(freq-60) <= 2)) & band
        total = power[band].sum(axis=0)
        raw_power, filtered_power = power[mains].sum(axis=0)
        self.raw_mains_ratio = float(raw_power/total[0]) if total[0] > 1e-24 else 0.
        if self.notch_hz is None:
            self.mains_ratio = self.raw_mains_ratio
        else:
            self.mains_ratio = float(filtered_power/total[1]) if total[1] > 1e-24 else 0.

    def ingest(self, rows, rest, calibrating=False, external_issue=None):
        identity = rest.get('calibration_id') if rest else None
        if identity != self.calibration_id or bool(rest) != bool(self.rest):
            self.rest = dict(rest) if rest else None
            self.calibration_id = identity
            self.active = False
            self.pending_since = None
            self.bouts = 0
        for row in rows:
            t, segment, raw, filtered, rms, valid = row
            if self.last_t is not None and (segment != self.segment or t-self.last_t > 1.8/self.fs):
                self.window.clear()
                self.last_spectrum = -math.inf
                self.raw_mains_ratio = self.mains_ratio = 0.
                self.flat = False
                self.block('Mất đoạn dữ liệu; đang chờ ổn định lại', t+.5)
            self.last_t, self.segment = t, segment
            if valid:
                self.window.append((raw, filtered))
            if not self.physical and (raw <= .05 or raw >= self.supply_v-.05):
                self.block('Điện áp gần giới hạn nguồn; kiểm tra điện cực và mạch', t+.5)
            if t-self.last_spectrum >= .5 and len(self.window) >= round(self.fs):
                self._spectrum(t)
            reason = external_issue or ('Đang ổn định bộ lọc' if not valid else None)
            if not reason and t < self.block_until:
                reason = self.state.get('reason', 'Đang ổn định tín hiệu')
            if not reason and self.flat:
                reason = 'Tín hiệu gần như cố định; kiểm tra dây thử, jack và điện cực'
            if not reason and self.mains_ratio > .70:
                if self.notch_hz is None:
                    reason = 'Nhiễu 50/60 Hz chiếm ưu thế ở đầu ADC; kiểm tra tiếp xúc và tham chiếu'
                else:
                    reason = 'Nhiễu 50/60 Hz còn chiếm ưu thế sau lọc; kiểm tra tiếp xúc và tham chiếu'
            if reason:
                self.block(reason)
                continue
            if calibrating:
                self.active = False
                self.pending_since = None
                self.state = dict(code='calibrating', label='ĐANG LẤY MỨC NGHỈ', reason='Thả lỏng và giữ điều kiện đo ổn định')
                continue
            if not self.rest:
                self.state = dict(code='needs_rest', label='CHƯA LẤY MỨC NGHỈ', reason='Bấm 1 · Lấy mức nghỉ; trạng thái không phải chẩn đoán')
                continue
            target = bool(rms >= (self.rest['off_v'] if self.active else self.rest['on_v']))
            if target != self.active:
                if self.pending_since is None:
                    self.pending_since = t
                hold = .10 if target else .15
                if t-self.pending_since >= hold:
                    self.active = target
                    self.pending_since = None
                    if target:
                        self.bouts += 1
            else:
                self.pending_since = None
            self.state = dict(code='active' if self.active else 'rest',
                              label='CÓ HOẠT ĐỘNG CƠ' if self.active else 'DƯỚI NGƯỠNG HOẠT ĐỘNG',
                              reason='RMS vượt ngưỡng nền; nhiễu chuyển động vẫn có thể gây báo giả' if self.active else 'Không đồng nghĩa không có EMG; chỉ chưa vượt ngưỡng đã hiệu chuẩn',
                              rms_v=float(rms), on_v=self.rest['on_v'], off_v=self.rest['off_v'],
                              baseline_v=self.rest['median_v'], bouts=self.bouts)
        self.state.update(mains_ratio=self.mains_ratio, raw_mains_ratio=self.raw_mains_ratio, flat=self.flat)
        return dict(self.state)
