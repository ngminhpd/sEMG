"""Build an explainable review of a completed recording from its raw and DSP traces."""
import numpy as np

from .capture import RAIL_ISSUE, measurement_metrics, valid_phase_rows
from .signal_report import activation_finding, fatigue_block

MAINS_LIMIT_PCT = 70.0


def session_assessment(record, current):
    """Summarize the evidence available from this recording alone."""
    review = record.get('review') or {}
    summary, meta = record['summary'], record['meta']
    actual = current['actual']
    used, planned, responses = (actual[key] for key in ('usable', 'intended', 'responses'))
    if used and responses:
        headline = f'Ghi nhận hoạt hóa cơ trong {responses}/{used} lượt đủ dữ liệu.'
    elif used:
        headline = f'Chưa ghi nhận hoạt hóa vượt ngưỡng nghỉ trong {used} lượt đủ dữ liệu.'
    else:
        headline = 'Cần đo lại để đánh giá hoạt hóa cơ.'
    if used < planned:
        headline += f' Phân tích được {used}/{planned} lượt dự kiến.'

    findings = []
    adc = record.get('adc_review')
    if adc is not None:
        text = f"Điện áp {adc['voltage_min']:.3f}–{adc['voltage_max']:.3f} V."
        if adc['rate_hz'] is not None:
            text = f"{adc['rate_hz']:.1f} mẫu/s. " + text
        warnings = []
        if adc['near_rail']:
            warnings.append(f"{adc['near_rail']} mẫu gần giới hạn nguồn")
        if adc['saturated']:
            warnings.append(f"{adc['saturated']} mẫu chạm giới hạn mã ADC")
        if adc['gap_count']:
            warnings.append(f"{adc['gap_count']} khoảng ngắt")
        if warnings:
            text += ' Cảnh báo gồm ' + ', '.join(warnings) + '.'
        findings.append(dict(label='ADC', text=text, warning=bool(warnings)))
    elif current['simulated']:
        findings.append(dict(label='Nguồn', text='Tín hiệu mô phỏng. Kết quả minh họa cách phần mềm phân tích.'))
    else:
        findings.append(dict(label='ADC', text='Chưa có mẫu ADC để kiểm tra.', warning=True))

    line = max((phase['mains_pct'] for phase in review.get('phases', [])
                if not phase['discarded'] and phase['mains_pct'] is not None), default=None)
    limit = review.get('mains_limit_pct', MAINS_LIMIT_PCT)
    issue = next(iter(summary.get('issues', [])), None)
    noisy = line is not None and line > limit
    if noisy:
        wave = f'Nhiễu quanh 50/60 Hz chiếm {line:.1f}% công suất ở đoạn nhiễu nhất, vượt {line-limit:.1f} điểm phần trăm.'
    elif issue:
        wave = issue
    elif used:
        wave = 'Có các lượt với mẫu EMG sau lọc đủ để tính chỉ số hoạt hóa.'
    else:
        wave = 'Chưa có đoạn gồng đủ mẫu hợp lệ.'
    findings.append(dict(label='Sóng sau lọc', text=wave, warning=bool(noisy or issue or not used)))

    if used:
        values = []
        if actual['rest'] is not None:
            values.append(f"RMS nghỉ {actual['rest']:.2f} mV")
        if actual['rms'] is not None:
            values.append(f"RMS gồng {actual['rms']:.2f} mV")
        if actual['hold'] is not None:
            values.append(f"Duy trì trên ngưỡng trung bình {actual['hold']:.2f} giây")
        if values:
            findings.append(dict(label='Nghỉ và gồng', text=' · '.join(values) + '.'))

    context = meta.get('context', {})
    reported = []
    if actual['rom'] is not None:
        reported.append(f"Góc đo {actual['rom']:g}°")
    if actual['pain'] is not None:
        reported.append(f"Đau sau bài {actual['pain']:g}/10")
    if reported:
        findings.append(dict(label='Thông tin nhập', text=' · '.join(reported) + '.'))

    side = context.get('bmfd_side')
    reference = fatigue_block(current, side, True) if side in ('left', 'right') and not current['simulated'] else None
    metrics = review.get('metrics', summary.get('metrics', {}))
    reliable = (summary.get('status') == 'completed' and summary.get('quality') == 'valid'
                and not review.get('flagged'))
    if metrics:
        findings.append(activation_finding(metrics, planned, reliable, current['simulated']))
    return dict(headline=headline, findings=findings, reference=reference,
                warning=not used or used < planned or summary.get('quality') != 'valid' or bool(review.get('flagged')))


def mains_in_phase(rows, settings):
    fs = settings['fs_hz']
    width = round(2 * fs)
    if len(rows) < width:
        return None
    freq = np.fft.rfftfreq(width, 1/fs)
    band = (freq >= 20) & (freq <= min(450, .45*fs))
    near_line = ((abs(freq-50) <= 2) | (abs(freq-60) <= 2)) & band
    taper = np.hanning(width)
    step = max(1, round(fs/8))
    ends = list(range(width, len(rows), step)) + [len(rows)]
    worst = None
    column = 3 if settings.get('notch_hz') else 2
    for end in ends:
        chunk = rows[end-width:end]
        if (not np.all(chunk[:, 5] == 1) or chunk[0, 1] != chunk[-1, 1]
                or np.any(np.diff(chunk[:, 0]) > 1.8/fs)):
            continue
        trace = chunk[:, column]
        power = abs(np.fft.rfft((trace-trace.mean())*taper))**2
        total = power[band].sum()
        if total > 1e-24:
            ratio = float(power[near_line].sum()/total)
            if worst is None or ratio > worst['ratio']:
                worst = dict(ratio=ratio, start=float(chunk[0, 0]), end=float(chunk[-1, 0]))
    return worst


def review_record(summary, raw, dsp, meta, first):
    settings = meta.get('dsp')
    if not summary or not settings or not raw or not dsp:
        return None
    voltages = np.array([r[2] for r in raw])
    timestamps = np.array([r[0] for r in raw])
    rail = ((voltages <= .05) | (voltages >= settings['supply_v']-.05)
            if not meta.get('physical_signal') else np.zeros(len(raw), dtype=bool))
    near = timestamps[rail]
    values = np.asarray(dsp)
    rows = values[:, [0, 3, 5, 1, 2, 4]]
    tail = settings['settle_s'] + settings['rms_ms']/1000
    fs = settings['fs_hz']
    phases = summary['phases']
    entries = []
    included = []
    baseline_seen = False
    baseline_ok = False
    prior_rest_ok = False
    for index, phase in enumerate(phases):
        start, end = phase['start'], phase['end']
        within = near[(near >= start) & (near < end)]
        settling = np.any((near < start) & (near+tail >= start+.35))
        chunk = rows[(rows[:, 0] >= start) & (rows[:, 0] < end)]
        line = mains_in_phase(chunk, settings)
        mains_pct = 100*line['ratio'] if line else None
        line_event = line if mains_pct is not None and mains_pct > MAINS_LIMIT_PCT else None
        observed = chunk[chunk[:, 5] == 1]
        peak = observed[int(np.argmax(observed[:, 4]))] if len(observed) else None
        local_issues = []
        if len(within):
            local_issues.append(f'{len(within)} mẫu ADC gần giới hạn')
        if settling:
            local_issues.append('Còn ảnh hưởng của đoạn ADC chạm giới hạn trước đó')
        if line_event:
            local_issues.append(f"Nhiễu quanh 50/60 Hz chiếm {line_event['ratio']:.0%} công suất trong cửa sổ 2 giây")
        if not phase['complete'] or valid_phase_rows(rows, phase, fs) is None:
            local_issues.append('Đoạn chưa đủ mẫu xử lý liên tục')
        clean = not local_issues
        if phase.get('discard_reason'):
            local_issues.append('Mức nghỉ này đã được bỏ và đo lại')
        elif phase['kind'] != 'active':
            if not baseline_seen:
                baseline_seen = True
                baseline_ok = clean
                if clean:
                    included.append(phase)
            elif phase['kind'] == 'prepare' and baseline_ok and clean:
                included.append(phase)
            prior_rest_ok = clean
        elif clean and baseline_ok and prior_rest_ok:
            included.append(phase)
        elif clean:
            local_issues.append('Mức nghỉ tham chiếu hoặc đoạn nghỉ liền trước chưa đạt')
        entries.append(dict(index=index, kind=phase['kind'], round=phase['round'], start=start-first,
                            end=end-first, rail_count=int(len(within)), mains=line_event, mains_pct=mains_pct,
                            observed_peak_mv=float(peak[4]*1000) if peak is not None else None,
                            observed_peak_t=float(peak[0]) if peak is not None else None,
                            discarded=bool(phase.get('discard_reason')),
                            issues=local_issues))

    available, issues = measurement_metrics(rows, included, settings)
    has_line = any(entry['mains'] for entry in entries)
    known_issues = {RAIL_ISSUE}
    if has_line:
        known_issues.update(issue for issue in summary['issues'] if issue.startswith('Nhiễu 50/60 Hz'))
    complete_raw = (len(raw) == summary['raw_samples']
                    and all(b[3] == a[3]+1 for a, b in zip(raw, raw[1:])))
    recheck = (summary['status'] == 'completed' and not summary['missing_samples'] and complete_raw
               and not set(summary['issues'])-known_issues
               and any(entry['issues'] for entry in entries if not entry['discarded']))
    metrics = (available if not issues else {}) if recheck else summary['metrics']
    rounds = metrics.get('rounds', [])
    by_round = {round_result['round']: round_result for round_result in rounds}
    source_phases = {id(phase) for phase in included}
    for entry, phase in zip(entries, phases):
        result = by_round.get(entry['round']) if entry['kind'] == 'active' else None
        if not result or entry['issues']:
            continue
        threshold, peak_mv, peak_t = (result.get(key) for key in ('threshold_mv', 'peak_mv', 'peak_t'))
        if threshold is None and id(phase) in source_phases and not any(p['kind']=='prepare' for p in phases):
            threshold = metrics.get('threshold_mv')
        if peak_mv is None and threshold is not None:
            chunk = valid_phase_rows(rows, phase, fs)
            if chunk is not None:
                peak = chunk[int(np.argmax(chunk[:, 4]))]
                peak_mv, peak_t = float(peak[4]*1000), float(peak[0])
        if threshold is not None and threshold > 0 and peak_mv is not None and peak_t is not None:
            excess = peak_mv-threshold
            entry['contraction'] = dict(threshold_mv=threshold, peak_mv=peak_mv, peak_t=peak_t,
                                        difference_mv=excess, difference_pct=100*excess/threshold,
                                        response=result['response'], hold_s=result['hold_s'])
    total = sum(phase['kind'] == 'active' for phase in phases)
    if rounds:
        responses = metrics['responses']
        if responses:
            assessment = f'Ghi nhận hoạt hóa cơ khi gồng trong {responses}/{len(rounds)} lượt phân tích được.'
        else:
            assessment = f'Chưa ghi nhận RMS vượt ngưỡng nghỉ trong {len(rounds)} lượt phân tích được.'
        if len(rounds) < total:
            assessment += f' Kết quả dùng {len(rounds)}/{total} lượt đã ghi.'
    elif len(near):
        assessment = 'Tín hiệu ADC nhiều lần gần giới hạn điện áp.' if len(near) > 1 else 'Có mẫu ADC gần giới hạn điện áp.'
        assessment += ' Cần lấy lại tín hiệu để đánh giá hoạt động cơ.'
    elif summary['issues']:
        assessment = summary['issues'][0]
        assessment += ' Cần xem thông tin theo đoạn trước khi đo lại.'
    else:
        assessment = summary['assessment']
    if summary.get('source') in ('simulated', 'demo', 'pi_demo'):
        assessment += ' Nguồn mô phỏng.'
    if len(near):
        rail_text = f'{len(near)} mẫu gần giới hạn ADC, bắt đầu ở giây {near[0]-first:.2f}.'
        if any(entry['rail_count'] and entry['kind'] != 'active' for entry in entries):
            guidance = 'Tín hiệu chạm giới hạn cả khi nghỉ. Kiểm tra điện cực tham chiếu và giắc cắm trước khi đo lại.'
        else:
            guidance = 'Kiểm tra tiếp xúc và biên độ đầu ra mạch khi gồng.'
    else:
        rail_text = None
        guidance = ('Kiểm tra tiếp xúc và điện cực tham chiếu, rồi lấy lại mức nghỉ.' if has_line
                    else 'Ghi cùng cơ, vị trí điện cực, tư thế và mức lực để đối chiếu lần sau.' if rounds
                    else 'Kiểm tra nguồn dữ liệu và đo lại mức nghỉ.')
    return dict(assessment=assessment, guidance=guidance, rail_text=rail_text,
                phases=entries, metrics=metrics, mains_limit_pct=MAINS_LIMIT_PCT,
                partial=bool(recheck and rounds), flagged=bool(recheck))
