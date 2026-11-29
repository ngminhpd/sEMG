"""Research-only, explainable single-channel measurement; no healing diagnosis.

All amplitude values are at ADC input (not electrode voltage or muscle force).
The TCP stream is best effort: sequence loss invalidates the affected attempt.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import csv
import json
import math
from pathlib import Path
import uuid

import numpy as np

RULES = {
    "version": "demo-2", "minimum_valid_s": 3.0, "maximum_invalid_fraction": .05,
    "on_mad_multiplier": 6.0, "off_mad_multiplier": 3.0,
    "transition_discard_s": .5,
    "meaning": "Engineering demo thresholds; not clinical recovery cutoffs",
}


def optional_number(value, minimum, maximum, name):
    if value is None or str(value).strip() == "":
        return None
    result = float(value)
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise ValueError(f"{name}: nhập số từ {minimum:g} đến {maximum:g}")
    return result


def validate_context(values):
    result = {k: str(values.get(k, "")).strip() for k in ("task", "muscle", "posture", "note")}
    if not all(result[k] for k in ("task", "muscle", "posture")):
        raise ValueError("Điền nhiệm vụ, cơ đo và tư thế trước khi đo.")
    if any(len(s) > 500 for s in result.values()):
        raise ValueError("Mỗi mô tả tối đa 500 ký tự.")
    for key, low, high, title in (("pain_before", 0, 10, "Đau trước"),
                                  ("pain_after", 0, 10, "Đau sau"),
                                  ("rom_deg", 0, 180, "Góc đo"),
                                  ("target_deg", 0, 180, "Góc mục tiêu do KTV đặt")):
        result[key] = optional_number(values.get(key), low, high, title)
    return result


@dataclass
class Attempt:
    kind: str
    target_s: float
    context: dict
    settings: dict
    source: str
    gate_t: float
    rest: dict = None
    reference: dict = None
    elapsed_s: float = 0.0
    valid_s: float = 0.0
    samples: int = 0
    valid_samples: int = 0
    rms_sum: float = 0.0
    rms_sq_sum: float = 0.0
    peak_rms_v: float = 0.0
    filtered_sq_sum: float = 0.0
    values: list = field(default_factory=list)
    issues: set = field(default_factory=set)
    last_t: float = None
    last_segment: int = None
    start_t: float = None
    end_t: float = None
    active: bool = False
    activity_pending_since: float = None
    active_s: float = 0.0
    current_hold_s: float = 0.0
    longest_hold_s: float = 0.0
    bouts: int = 0
    paused: bool = False
    pause_count: int = 0
    finish_reason: str = ""

    def add(self, row):
        t, segment, raw, filtered, rms, valid = row
        if t < self.gate_t or self.paused:
            return
        fs = self.settings["fs_hz"]
        step = 1/fs
        if self.last_t is not None:
            if t <= self.last_t:
                return
            dt = t-self.last_t
            if segment != self.last_segment or dt > 1.8*step:
                self.issues.add("gap_in_attempt")
                self.active = False
                self.activity_pending_since = None
                self.current_hold_s = 0
            # Missing time never becomes valid measurement/holding time.
            step = min(dt, step*1.5)
        if self.start_t is None:
            self.start_t = t
        self.last_t, self.last_segment, self.end_t = t, segment, t
        self.elapsed_s += step
        self.samples += 1
        if self.source != "replay":
            supply = self.settings.get("supply_v", 5)
            if raw <= .05 or raw >= supply-.05:
                self.issues.add("near_supply_rail")
        if not valid:
            self.active = False
            self.activity_pending_since = None
            self.current_hold_s = 0
            return
        self.valid_samples += 1
        self.valid_s += step
        self.rms_sum += rms
        self.rms_sq_sum += rms*rms
        self.filtered_sq_sum += filtered*filtered
        self.peak_rms_v = max(self.peak_rms_v, rms)
        if self.kind != "measure":
            self.values.append(rms)
        if self.rest:
            on, off = self.rest["on_v"], self.rest["off_v"]
            target = rms >= (off if self.active else on)
            if target != self.active:
                if self.activity_pending_since is None:self.activity_pending_since=t
                if t-self.activity_pending_since >= (.10 if target else .15):
                    self.active=target;self.activity_pending_since=None
                    if target:self.bouts+=1
            else:self.activity_pending_since=None
            if self.active:
                self.active_s += step
                self.current_hold_s += step
                self.longest_hold_s = max(self.longest_hold_s, self.current_hold_s)
            else:
                self.current_hold_s = 0

    def result(self, reason="completed"):
        reasons = set(self.issues)
        if self.valid_s < RULES["minimum_valid_s"]:
            reasons.add("too_short")
        if self.samples and 1-self.valid_samples/self.samples > RULES["maximum_invalid_fraction"]:
            reasons.add("too_many_invalid_samples")
        if reason != "completed":
            reasons.add(reason)
        n = self.valid_samples
        mean = self.rms_sum/n if n else None
        sd = math.sqrt(max(0, self.rms_sq_sum/n-mean*mean)) if n else None
        # Scalar median/MAD calibration is bounded by the phase duration.
        baseline = None
        if self.kind == "rest" and self.values and not reasons:
            med = float(np.median(self.values))
            mad = float(np.median(np.abs(np.asarray(self.values)-med)))
            lsb = self.settings.get("lsb_v", 1e-8)
            sigma = max(1.4826*mad, lsb/math.sqrt(12), .02*med)
            baseline = dict(median_v=med, sigma_v=sigma,
                            on_v=med+max(6*sigma,2*lsb), off_v=med+max(3*sigma,lsb),
                            rule='median + max(k*max(1.4826*MAD, LSB/sqrt(12), .02*median), minimum_LSB); engineering thresholds')
        if self.kind == "reference" and mean is not None and self.rest and mean <= self.rest["on_v"]:
            reasons.add("reference_not_above_rest")
        return dict(id=uuid.uuid4().hex[:12], kind=self.kind, source=self.source,
                    context=dict(self.context), settings=dict(self.settings),
                    start_t_s=self.start_t, end_t_s=self.end_t,
                    elapsed_s=self.elapsed_s, valid_s=self.valid_s,
                    valid_samples=n, samples=self.samples, pause_count=self.pause_count,
                    rms_mean_v=mean, rms_peak_v=self.peak_rms_v if n else None,
                    rms_cv_percent=100*sd/mean if mean else None,
                    signal_rms_v=math.sqrt(self.filtered_sq_sum/n) if n else None,
                    active_s=self.active_s if self.rest else None,
                    longest_active_s=self.longest_hold_s if self.rest else None,
                    activation_bouts=self.bouts if self.rest else None,
                    normalized_percent=(100*mean/self.reference["rms_mean_v"]
                                        if mean is not None and self.reference else None),
                    quality_ok=not reasons, quality_reasons=sorted(reasons),
                    finish_reason=reason, baseline=baseline,
                    rest_used=self.rest, reference_used=self.reference)


class MeasurementEngine:
    def __init__(self):
        self.source = ""
        self.settings = None
        self.stats = {}
        self.session = None
        self.last_seq = -1
        self.stream_missing = 0
        self.last_t = None
        self.current = None
        self.rest = None
        self.reference = None
        self.attempts = []
        self.last_result = None
        self.last_stop = None
        self.raw_quality_start = {}

    def ingest(self, frame):
        if self.session is not None and frame.get("session") != self.session:
            self.stop("source_changed")
            self.rest = self.reference = None
            self.last_seq = -1
            self.stream_missing = 0
            self.last_t = None
        self.session = frame.get("session")
        if frame.get("type") == "end":
            self.stop("source_ended")
            return []
        self.source = frame.get("source", "")
        if frame.get("settings"):
            self.settings = dict(frame["settings"])
        self.stats = frame.get("stats", {})
        rows = frame.get("rows", [])
        first = frame.get("first_seq", 0)
        new = rows[max(0, self.last_seq-first+1):]
        if new:
            self.stream_missing += max(0, first-self.last_seq-1)
            if self.current and first > self.last_seq+1:
                self.current.issues.add("stream_samples_missing")
            for row in new:
                if len(row) != 6 or not all(isinstance(x, (int, float)) and math.isfinite(x) for x in row):
                    raise ValueError("Invalid measurement stream")
                self.last_t = row[0]
                if self.current:
                    if self.stats.get("queue_ms", 0) > 200:
                        self.current.issues.add("processing_backlog")
                    if self.stats.get("drops", 0) > self.raw_quality_start.get("drops", 0):
                        self.current.issues.add("acquisition_drops")
                    if row[0] >= self.current.gate_t:
                        if self.stats.get("near_rail", 0) > self.raw_quality_start.get("near_rail", 0):
                            self.current.issues.add("near_supply_rail")
                        if self.stats.get("adc_saturated", 0) > self.raw_quality_start.get("adc_saturated", 0):
                            self.current.issues.add("adc_saturated")
                    self.current.add(row)
                    if self.current.elapsed_s >= self.current.target_s:
                        self.stop("completed")
            self.last_seq = max(self.last_seq, frame["last_seq"])
        return new

    @staticmethod
    def setup_key(context):
        return tuple(context[k] for k in ("task", "muscle", "posture"))

    def begin(self, kind, seconds, values):
        if self.current:
            raise ValueError("Dừng phép đo hiện tại trước.")
        if kind not in ("rest", "reference", "measure"):
            raise ValueError("Unknown measurement phase")
        seconds = optional_number(seconds, 3, 120, "Thời gian đo")
        if seconds is None:
            raise ValueError("Nhập thời gian đo.")
        context = validate_context(values)
        if self.last_t is None or not self.settings or self.settings.get("fs_hz", 0) <= 0:
            raise ValueError("Chờ nguồn có tín hiệu DSP trước khi đo.")
        if self.stats.get("queue_ms", 0) > 200:
            raise ValueError("Nguồn đang trễ trên 200 ms; chạy cấu hình nhẹ và chờ tín hiệu bắt kịp trước khi đo.")
        key = self.setup_key(context)
        if self.rest and key != self.rest["setup_key"]:
            self.rest = self.reference = None
        if kind == "rest":
            # Old calibration cannot survive a failed recapture.
            self.rest = self.reference = None
        if kind == "reference":
            self.reference = None
        if kind != "rest" and not self.rest:
            raise ValueError("Lấy mức nghỉ hợp lệ trước, cùng nhiệm vụ/cơ/tư thế.")
        self.current = Attempt(kind, seconds, context, dict(self.settings), self.source,
                               self.last_t+RULES["transition_discard_s"],
                               rest=dict(self.rest) if self.rest else None,
                               reference=dict(self.reference) if self.reference else None)
        self.last_stop = None
        self.raw_quality_start = dict(self.stats)

    def pause(self):
        if not self.current:
            return
        item = self.current
        item.paused = not item.paused
        item.last_t = None
        item.active = False
        item.activity_pending_since = None
        item.current_hold_s = 0
        if item.paused:
            item.pause_count += 1
        elif self.last_t is not None:
            item.gate_t = self.last_t+RULES["transition_discard_s"]

    def stop(self, reason="user_stopped"):
        if not self.current:
            return None
        result = self.current.result(reason)
        key = self.setup_key(self.current.context)
        if result["quality_ok"]:
            if self.current.kind == "rest":
                self.rest = dict(result["baseline"], setup_key=key,
                                 calibration_id=result["id"])
            elif self.current.kind == "reference":
                self.reference = dict(rms_mean_v=result["rms_mean_v"],
                                      setup_key=key, reference_id=result["id"])
        self.current = None
        self.attempts.append(result)
        self.last_result = result
        self.last_stop = reason
        return result


ISSUES = {
    "mains_interference": "Nhiễu 50/60 Hz chiếm ưu thế; cần kiểm tra điện cực và tham chiếu.",
    "flat_signal": "Tín hiệu gần như cố định; cần kiểm tra dây thử, jack và tiếp xúc điện cực.",
    "recording_error": "Phiên thu/ghi gặp lỗi; cần kiểm tra bản ghi trước khi dùng số đo.",
    "phase_ack_timeout": "Pi chưa xác nhận thời điểm bắt đầu pha đo.",
    "too_short": "Dữ liệu hợp lệ dưới 3 giây.",
    "too_many_invalid_samples": "Hơn 5% mẫu DSP chưa hợp lệ.",
    "adc_saturated": "Mã ADC chạm giới hạn chuyển đổi.",
    "near_supply_rail": "Điện áp gần giới hạn nguồn ADC.",
    "gap_in_attempt": "Có khoảng mất dữ liệu hoặc đổi đoạn tín hiệu.",
    "stream_samples_missing": "Luồng tới giao diện thiếu mẫu; xem CSV gốc.",
    "processing_backlog": "Xử lý chậm hơn nguồn trên 200 ms trong phép đo.",
    "acquisition_drops": "Nguồn báo mất mẫu lấy dữ liệu.",
    "reference_not_above_rest": "Mức tham chiếu chưa vượt nền nghỉ đủ rõ.",
    "source_ended": "Nguồn kết thúc khi phép đo chưa hoàn tất.",
    "stream_stalled": "Mất luồng tín hiệu quá 2 giây.",
    "source_changed": "Nguồn dữ liệu đã thay đổi.",
    "user_stopped": "Phép đo bị dừng trước thời lượng đặt.",
    "window_closed": "Đóng cửa sổ khi đang đo.",
}


def assessment(result):
    """Describe observations and uncertainty; deliberately no clinical score."""
    if not result:
        return dict(title="Chưa có phép đo", observations=["Lấy mức nghỉ, sau đó đo nhiệm vụ được KTV cho phép."],
                    advice=["Giữ nhất quán cơ đo, tư thế và vị trí điện cực."],
                    recovery="Chưa đủ dữ liệu xác định tiến triển phục hồi.")
    obs, advice = [], []
    source = result["source"]
    if source not in ("ads1115", "ads1015"):
        obs.append("Dữ liệu mô phỏng." if source == "simulated" else
                   "Dữ liệu phát lại từ file; không phải phép đo trực tiếp hiện tại.")
    if not result["quality_ok"]:
        obs.extend(ISSUES.get(x, x) for x in result["quality_reasons"])
        advice.append("Kiểm tra nguồn, dây nối và điện cực; lấy lại phép đo đủ chất lượng.")
        title = "Chưa đủ chất lượng để nhận định"
    else:
        kind = result["kind"]
        title = {"rest": "Đã lấy mức nghỉ", "reference": "Đã lấy mức tham chiếu",
                 "measure": "Đã đo hoạt động cơ"}[kind]
        if kind == "measure":
            obs.append(f"RMS TB {result['rms_mean_v']*1000:.3f} mV; đỉnh RMS {result['rms_peak_v']*1000:.3f} mV (đầu ADC).")
            cv = "không xác định" if result["rms_cv_percent"] is None else f"{result['rms_cv_percent']:.1f}%"
            obs.append(f"CV của RMS {cv}; duy trì dài nhất {result['longest_active_s']:.1f} s; {result['activation_bouts']} đợt EMG.")
            obs.append("Phát hiện đợt hoạt động vượt nền nghỉ." if result["activation_bouts"] else
                       "Chưa phát hiện đợt hoạt động vượt ngưỡng nền nghỉ của phép đo.")
            obs.append("Đợt EMG không tương đương số lần nâng tay hay lực cơ.")
        if result["normalized_percent"] is not None:
            obs.append(f"RMS bằng {result['normalized_percent']:.1f}% tham chiếu; không phải % hồi phục.")
        advice.append("KTV đối chiếu tín hiệu với nhiệm vụ quan sát được; giữ cùng điều kiện khi đo lại.")
    if result["kind"] != "measure":
        return dict(title=title, observations=obs,
                    advice=["Chuyển sang bước tiếp theo khi điều kiện đo đã ổn định."] if result["quality_ok"] else advice,
                    recovery="Đây là bước thiết lập tín hiệu; chưa phải phép đo chức năng.")
    c = result["context"]
    before, after, angle, target = (c.get(k) for k in ("pain_before", "pain_after", "rom_deg", "target_deg"))
    if before is not None and after is not None:
        if after > before:
            obs.append(f"Đau tự báo cáo tăng từ {before:g} lên {after:g}/10.")
            advice.insert(0, "Tạm dừng nhiệm vụ gây đau và trao đổi với KTV/bác sĩ trước khi tiếp tục; không tự tăng tải.")
        else:
            obs.append(f"Đau tự báo cáo: {before:g} → {after:g}/10; chưa đủ để kết luận phục hồi.")
    else:
        obs.append("Chưa có đủ mức đau trước/sau phép đo.")
    if angle is not None:
        obs.append(f"Góc nhập thủ công: {angle:g}°" +
                   (f"; mục tiêu do KTV đặt: {target:g}°." if target is not None else "."))
        if target is not None and angle < target:
            advice.append("Trao đổi với KTV về giới hạn vận động; không cố đạt góc mục tiêu bằng mọi giá.")
    else:
        obs.append("Chưa nhập tầm vận động đo bằng dụng cụ.")
    findings = []
    if result["quality_ok"]:
        findings.append("ghi nhận hoạt động vượt nền nghỉ" if result["activation_bouts"] else "chưa thấy hoạt động vượt ngưỡng nền nghỉ")
        if before is not None and after is not None:
            findings.append("đau tăng sau nhiệm vụ" if after > before else "đau tự báo cáo không tăng")
        if angle is not None and target is not None:
            findings.append("góc nhập chưa đạt mục tiêu KTV đặt" if angle < target else "góc nhập đạt mục tiêu KTV đặt")
    current_state = ("Trong nhiệm vụ này: "+"; ".join(findings)+". ") if findings else "Chưa đủ chất lượng để nhận định hoạt động cơ. "
    recovery = current_state + ("Chế độ thử phần mềm — không đánh giá phục hồi của người bệnh." if source not in ("ads1115", "ads1015") else
                                "Một buổi đo chưa xác định được tiến triển hoặc tình trạng liền xương.")
    return dict(title=title, observations=obs, advice=list(dict.fromkeys(advice)), recovery=recovery)


def save_report(directory, engine, capture_directory=None, previous=None):
    """Unique local artifacts only; full acquisition stays in the recorder's CSV."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = directory/(stamp+"_"+uuid.uuid4().hex[:8])
    path.mkdir()
    report = dict(format="emg-rehab-demo-1", created_utc=datetime.now(timezone.utc).isoformat(),
                  rules=RULES, clinical_validated=False,
                  capture_directory=str(capture_directory) if capture_directory else None,
                  attempts=engine.attempts, assessment=assessment(engine.last_result),
                  comparison_reference=previous, comparison=comparison(engine.last_result, previous))
    (path/"ket_qua.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    fields = ["id", "kind", "source", "quality_ok", "finish_reason", "elapsed_s", "valid_s", "rms_mean_v",
              "rms_peak_v", "rms_cv_percent", "active_s", "longest_active_s", "activation_bouts", "normalized_percent"]
    with (path/"chi_so.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(engine.attempts)
    a = report["assessment"]
    text = ("EMG VAI | DEMO NGHIÊN CỨU\nKhông phải kết luận liền xương hoặc chỉ định điều trị.\n\n" +
            a["title"]+"\n"+"\n".join(a["observations"])+"\n\n"+a["recovery"]+
            "\n\nGỢI Ý\n"+"\n".join(a["advice"])+"\n\n")
    text += "\n".join(report["comparison"])+"\n\n"
    for r in engine.attempts:
        text += json.dumps(r, ensure_ascii=False, indent=2)+"\n"
    (path/"nhan_dinh.txt").write_text(text, encoding="utf-8")
    return path


def load_comparison(path):
    path = Path(path)
    if path.stat().st_size > 5*1024*1024:
        raise ValueError("File tham chiếu quá lớn (tối đa 5 MB).")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("format") != "emg-rehab-demo-1":
        raise ValueError("Chọn ket_qua.json đã xuất từ ứng dụng này.")
    candidates = [r for r in data.get("attempts", []) if r.get("kind") == "measure" and r.get("quality_ok")]
    if not candidates:
        raise ValueError("File chưa có phép đo nhiệm vụ đủ chất lượng.")
    result = candidates[-1]
    if result.get("source") not in ("ads1115", "ads1015", "simulated", "replay") or not isinstance(result.get("settings"), dict):
        raise ValueError("File có nguồn hoặc cấu hình không hợp lệ.")
    result["context"] = validate_context(result["context"])
    for name in ("elapsed_s", "pause_count"):
        value = result.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError("File có thời lượng/số lần tạm dừng không hợp lệ.")
    for name in ("rms_mean_v", "rms_peak_v", "normalized_percent", "longest_active_s", "valid_s"):
        value = result.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0):
            raise ValueError("File có chỉ số không hợp lệ: "+name)
    return result


def comparison(current, previous):
    if not current or not previous:
        return []
    if current.get("kind") != "measure" or not current.get("quality_ok") or not previous.get("quality_ok"):
        return ["Chỉ so sánh phép đo nhiệm vụ đủ chất lượng."]
    keys = ("fs_hz", "lowcut_hz", "highcut_hz", "notch_hz", "notch_q", "order", "rms_ms", "bias_v", "supply_v", "lsb_v", "adc_address", "adc_channel")
    same = (current["source"] == previous["source"] and
            MeasurementEngine.setup_key(current["context"]) == MeasurementEngine.setup_key(previous["context"]) and
            all(current["settings"].get(k) == previous["settings"].get(k) for k in keys) and
            abs(current["elapsed_s"]-previous["elapsed_s"]) <= .1 and
            current.get("pause_count", 0) == previous.get("pause_count", 0) == 0)
    if not same:
        return ["Không so sánh trực tiếp: khác nguồn, nhiệm vụ, cơ, tư thế, thời lượng, tạm dừng hoặc thiết lập DSP."]
    c, p = current["context"], previous["context"]
    out = ["So sánh số đo với file tham chiếu; chưa xác nhận khác biệt có ý nghĩa lâm sàng."]
    for key, title, unit in (("pain_after", "Đau sau nhiệm vụ", "điểm /10"), ("rom_deg", "Góc đo", "°")):
        if c.get(key) is not None and p.get(key) is not None:
            delta = c[key]-p[key]
            out.append(f"{title}: {p[key]:g} → {c[key]:g} ({delta:+g} {unit}).")
    if current.get("normalized_percent") is not None and previous.get("normalized_percent") is not None:
        delta = current["normalized_percent"]-previous["normalized_percent"]
        out.append(f"Hoạt động / tham chiếu: chênh {delta:+.1f} điểm phần trăm; không suy ra lực hoặc % phục hồi.")
    out.append("Cần KTV xác nhận điều kiện đo tương đương; các chênh lệch nhỏ có thể do sai số đo.")
    return out
