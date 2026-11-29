"""Descriptive post-measurement review. Acquisition and live DSP are independent."""
from functools import lru_cache
import json
from pathlib import Path

import numpy as np
from scipy.signal import welch


BMFD = Path(__file__).resolve().parents[1] / 'datasets' / 'bmfd' / 'reference.json'
SPECTRUM_WINDOWS = ((1., 3.), (7., 9.))
SPECTRUM_BAND = (30., 180.)
PACED_REFERENCE_DSP = dict(fs_hz=250., lowcut_hz=20., highcut_hz=100.,
                           order=4, notch_q=30.)
PACED_SPECTRUM_BAND = (30., 90.)
REFERENCE_NOTCHES = (None, 50, 60)


def activation_finding(metrics, planned, reliable, simulated):
    used = len(metrics.get('rounds', []))
    responses = metrics.get('responses', 0)
    if not reliable or not used or used != planned:
        label = 'Cần kiểm tra chất lượng tín hiệu'
    elif responses == used:
        label = 'Ghi nhận hoạt hóa cơ khi gồng'
    elif responses == 0:
        label = 'Chưa duy trì hoạt hóa vượt ngưỡng nghỉ'
    else:
        label = 'Hoạt hóa khác nhau giữa các lượt'
    if simulated:
        label = 'Mô phỏng · ' + label
    if used:
        text = f'RMS duy trì vượt ngưỡng nghỉ trong {responses}/{used} lượt đủ dữ liệu.'
        if used < planned:
            text += f' Phiên có {planned} lượt dự kiến.'
    else:
        text = 'Chưa có lượt đủ dữ liệu để so RMS gồng với ngưỡng nghỉ.'
    ratio = metrics.get('ratio')
    if ratio is not None:
        text += f' RMS gồng trung bình gấp {ratio:.2f} lần mức nghỉ.'
    if simulated:
        text += ' Đây là dữ liệu minh họa.'
    else:
        text += ' Cần số đo lực để đánh giá sức cơ và theo dõi thay đổi qua các phiên.'
    return dict(label=label, text=text, warning=not reliable or not used or responses < used)


def saved_signal_assessment(summary, meta, rows):
    """Keep the first-session finding with the recording used by the hosted web app."""
    simulated = summary.get('source') not in ('ads1015', 'ads1115') or bool(meta.get('synthetic_fixture'))
    complete = summary['status'] == 'completed' and summary['quality'] == 'valid'
    metrics = summary['metrics']
    activation = activation_finding(metrics, summary['planned_rounds'], complete, simulated)
    side = meta.get('context', {}).get('bmfd_side')
    if side not in ('left', 'right') or simulated:
        return dict(activation=activation)
    wave = np.asarray(rows, dtype=float).reshape(-1, 6)[:, [0, 3, 4, 1, 5]]
    record = dict(summary=summary, meta=meta, dsp=wave)
    eligible = complete and len(metrics.get('rounds', [])) == summary['planned_rounds']
    rounds = fatigue_rounds(record, eligible)
    return dict(activation=activation, reference=fatigue_block(dict(fatigue_rounds=rounds), side, True))


def spectrum_change(times, volts, fs, band=SPECTRUM_BAND):
    """Median spectral frequency change over two fixed sustained-hold windows."""
    medians = []
    for start, end in SPECTRUM_WINDOWS:
        window = (times >= start - 1e-8) & (times < end - 1e-8)
        t, y = times[window], volts[window]
        if len(t) < round((end - start) * fs) - 1 or np.any(np.diff(t) > 1.5/fs):
            return None
        f, power = welch(y, fs=fs, nperseg=round(fs), noverlap=round(fs)//2)
        use = ((f >= band[0]) & (f <= band[1])
               & (abs(f-50) > 2) & (abs(f-60) > 2))
        bins = power[use].cumsum()
        if not len(bins) or bins[-1] <= 0:
            return None
        medians.append(float(np.interp(bins[-1]/2, bins, f[use])))
    early, late = medians
    return dict(early_hz=early, late_hz=late, percent=100*(late-early)/early)


def adc_review(summary, raw, meta, first):
    if not raw or meta.get('source') not in ('ads1015', 'ads1115'):
        return None
    times, voltage, codes = (np.array(values, dtype=float)
                             for values in ([r[0] for r in raw], [r[2] for r in raw], [r[1] for r in raw]))
    dt = np.diff(times)
    complete = int(times[-1]-times[0])
    windows = np.searchsorted(times, times[0]+np.arange(complete+1))
    counts = np.diff(windows)
    bias, supply = meta.get('bias_v'), meta.get('supply_v')
    at_rail = (voltage <= .05) | (voltage >= supply-.05) if supply else np.zeros(len(voltage), dtype=bool)
    code_limit = meta.get('adc_code_denominator')
    saturated = ((codes == -code_limit) | (codes == code_limit-1)) if code_limit else np.zeros(len(codes), dtype=bool)
    limit = meta.get('dsp', {}).get('gap_limit_s')
    gaps = np.flatnonzero(dt > limit) if limit else []
    counters = (summary or {}).get('adc_counters') or {}
    return dict(
        bits=meta.get('adc_bits'), rate_setting=meta.get('adc_rate_setting'),
        rate_hz=(len(times)-1)/(times[-1]-times[0]) if len(dt) else None,
        minimum_full_second=int(counts.min()) if len(counts) else None,
        full_seconds_above_3000=int(np.count_nonzero(counts > 3000)),
        full_seconds=complete, maximum_interval_ms=float(dt.max()*1000) if len(dt) else None,
        voltage_min=float(voltage.min()), voltage_max=float(voltage.max()),
        voltage_median=float(np.median(voltage)), bias_v=bias,
        near_rail=int(np.count_nonzero(at_rail)), saturated=int(np.count_nonzero(saturated)),
        missed=counters.get('missed_conversions_estimate'), i2c_errors=counters.get('i2c_read_errors'),
        gpio_edge_rate_hz=counters.get('gpio_edge_rate_hz'), rdy_edges_above_spec=counters.get('rdy_edges_above_spec'),
        gap_count=len(gaps), gaps=[dict(at_s=float(times[i]-first), interval_ms=float(dt[i]*1000))
                                  for i in sorted(gaps, key=lambda i: -dt[i])[:5]],
    )


def fatigue_rounds(record, reference_grade):
    if not reference_grade:
        return []
    settings = record['meta']['dsp']
    fs = settings['fs_hz']
    notch = settings.get('notch_hz')
    if fs >= 500 and settings['lowcut_hz'] <= 25 and settings['highcut_hz'] >= 200:
        band = SPECTRUM_BAND
    elif (notch in REFERENCE_NOTCHES and all(settings.get(key) == value
                                          for key, value in PACED_REFERENCE_DSP.items())):
        band = PACED_SPECTRUM_BAND
    else:
        return []
    wave = np.asarray(record['dsp'], dtype=float)
    if not wave.size:
        return []
    metrics = (record.get('review') or {}).get('metrics', record['summary']['metrics'])
    accepted = {r['round']: r for r in metrics['rounds'] if r['response']}
    findings = []
    for phase in record['summary']['phases']:
        result = accepted.get(phase['round'], {})
        threshold_mv = result.get('threshold_mv', metrics.get('threshold_mv'))
        if (phase['kind'] != 'active' or phase['end']-phase['start'] < 10-1e-8
                or result.get('hold_s', 0) < 8 or not threshold_mv or threshold_mv <= 0):
            continue
        t = wave[:, 0]-phase['start']
        use = ((t >= 1-1e-8) & (t < 9-1e-8))
        chunk = wave[use]
        if not len(chunk) or np.any(chunk[:, 4] != 1) or chunk[0, 3] != chunk[-1, 3]:
            continue
        active_windows = []
        for start, end in SPECTRUM_WINDOWS:
            check = wave[(t >= start-1e-8) & (t < end-1e-8), 2]
            active_windows.append(len(check) and np.mean(check*1000 >= threshold_mv) >= .8)
        if not all(active_windows):
            continue
        change = spectrum_change(t[use], chunk[:, 1], fs, band)
        if change:
            findings.append(dict(change, round=phase['round'], band_hz=band, notch_hz=notch))
    return findings


@lru_cache(maxsize=1)
def bmfd_reference():
    return json.loads(BMFD.read_text(encoding='utf-8'))


def fatigue_block(current, side, confirmed):
    data = bmfd_reference()
    block = dict(label='Dấu hiệu mỏi · cơ nhị đầu', source='BMFD · Mendeley Data', url=data['doi_url'])
    if not confirmed:
        block['text'] = 'Chọn cùng bài giữ tĩnh cơ nhị đầu để đối chiếu thay đổi phổ trong 10 giây đầu.'
    elif not current.get('fatigue_rounds'):
        block['text'] = ('Cần phiên đo thật đạt chất lượng, bài gồng từ 10 giây với ít nhất 8 giây '
                         'duy trì, và DSP 250 mẫu/s ở 20–100 Hz hoặc dải rộng đến ít nhất 200 Hz.')
    else:
        numbers = current['fatigue_rounds']
        band = numbers[0]['band_hz']
        observed = float(np.median([r['percent'] for r in numbers]))
        reference = data['sides']
        if band == PACED_SPECTRUM_BAND:
            notch = numbers[0]['notch_hz']
            reference = data['paced_reference']['notch'][str(int(notch)) if notch else 'off']
        baseline = reference[side]
        block['spectrum'] = dict(rounds=len(numbers), band_hz=band, change_pct=observed,
                                 reference_median_pct=baseline['median_pct'],
                                 reference_q1_pct=baseline['q1_pct'], reference_q3_pct=baseline['q3_pct'],
                                 participants=baseline['participants'])
        text = (f"Trong {len(numbers)} lượt đủ điều kiện, tần số trung vị ở dải "
                f"{band[0]:g}–{band[1]:g} Hz đổi "
                f"{observed:+.1f}%. Mẫu BMFD cùng bên có trung vị {baseline['median_pct']:+.1f}% "
                f"và khoảng giữa 50% {baseline['q1_pct']:+.1f}% đến {baseline['q3_pct']:+.1f}% "
                f"({baseline['participants']} người tập kháng lực).")
        if observed < 0:
            text += ' Phổ dịch xuống trong đoạn giữ, một dấu hiệu có thể đi cùng mỏi khi lực được giữ ổn định.'
        else:
            text += ' Không quan sát thấy phổ dịch xuống ở hai cửa sổ đã chọn.'
        text += ' Kết quả mô tả đoạn giữ và phụ thuộc lực, vị trí điện cực và đáp tuyến mạch.'
        block['text'] = text
    return block
