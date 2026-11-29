"""Keep measurement facts and longitudinal comparisons independent of AI wording."""
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from emgnet.archive import write_json

REGIONS = {'shoulder': 'Nâng vai', 'elbow': 'Gập khuỷu', 'grip': 'Nắm tay'}
SIDES = {'left': 'trái', 'right': 'phải'}
REAL_SOURCES = {'ads1115', 'ads1015'}


def number(value, lo, hi):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value) if lo <= value <= hi else None
    return None


def selection(body):
    region, side = body.get('region'), body.get('side')
    if region not in REGIONS or side not in SIDES:
        raise ValueError('Chọn bài đo và bên tay.')
    person = str(body.get('person', '')).strip().casefold()
    protocol = str(body.get('protocol', '')).strip().casefold()
    if person and not re.fullmatch(r'[a-z0-9_-]{1,28}', person):
        raise ValueError('Mã theo dõi gồm chữ cái, số, dấu gạch ngang hoặc gạch dưới.')
    if len(protocol) > 100:
        raise ValueError('Mô tả thiết lập tối đa 100 ký tự.')
    force = number(body.get('force'), 0, 2500)
    if body.get('force') is not None and force is None:
        raise ValueError('Lực đo phải từ 0 đến 2500 N.')
    return region, side, person, protocol, force


def snapshot(record):
    summary, meta = record['summary'], record['meta']
    review = record.get('review') or {}
    metrics = review.get('metrics', summary.get('metrics', {}))
    phases = summary['phases']
    settings = meta.get('dsp', {})
    context = meta.get('context', {})
    rounds = len(metrics.get('rounds', []))
    intended_rounds = summary.get('planned_rounds', sum(p['kind'] == 'active' for p in phases))
    source = summary.get('source')
    simulated = source not in REAL_SOURCES or bool(meta.get('synthetic_fixture'))
    reference_grade = (not simulated and summary['quality'] == 'valid'
                       and summary['status'] == 'completed' and not review.get('flagged')
                       and intended_rounds > 0 and rounds == intended_rounds)
    protocol = [[phase['kind'], phase['seconds']] for phase in phases]
    signature = [source, meta.get('channel'), meta.get('full_scale_v'),
                 settings.get('lowcut_hz'), settings.get('highcut_hz'),
                 settings.get('notch_hz'), settings.get('rms_ms'), protocol,
                 *[context.get(field, '').strip().casefold() for field in ('task', 'muscle', 'posture')]]
    holds = [r['hold_s'] for r in metrics.get('rounds', []) if isinstance(r.get('hold_s'), (float, int))]
    actual = dict(
        responses=int(metrics.get('responses', 0)), usable=rounds, intended=intended_rounds,
        ratio=number(metrics.get('ratio'), 0, 100000),
        rms=number(metrics.get('active_mv'), 0, 100000),
        rest=number(metrics.get('rest_mv'), 0, 100000),
        hold=(sum(holds)/len(holds) if holds else None),
        rom=number(context.get('rom_deg'), 0, 180),
        pain=number(context.get('pain_after'), 0, 10),
    )
    return dict(id=summary['id'], created_at=summary['created_at'],
                simulated=simulated, reference_grade=reference_grade,
                signature=signature, actual=actual, quality=(
                    'Phiên đạt chất lượng.' if reference_grade else
                    'Chỉ dùng những lượt đủ chất lượng.' if rounds else
                    'Cần xem cảnh báo chất lượng trước khi đánh giá hoạt hóa cơ.'))


def baseline_path(folder, key):
    region, side, person, protocol, _ = key
    if not person or not protocol:
        return None
    digest = sha256(json.dumps([person, region, side, protocol], ensure_ascii=False).encode()).hexdigest()
    return Path(folder) / (digest + '.json')


def save_baseline(folder, current, key, confirmed):
    path = baseline_path(folder, key)
    if not path or not confirmed:
        raise ValueError('Nhập mã theo dõi, thiết lập và xác nhận điều kiện đo trước khi lưu mốc.')
    if not current['reference_grade']:
        raise ValueError('Lưu mốc cần một phiên đo thật hoàn tất, đạt chất lượng ở đủ các lượt.')
    if path.exists():
        raise ValueError('Thiết lập này đã có phiên mốc. Dùng một tên thiết lập khác để tạo mốc mới.')
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, dict(current, actual=dict(current['actual'], force=key[-1])))
    return current['id']


def track_session(folder, current, key, confirmed):
    path = baseline_path(folder, key)
    if not confirmed or not path or not path.is_file():
        raise ValueError('Cần một mốc đã lưu và xác nhận cùng thiết lập đo.')
    baseline = json.loads(path.read_text(encoding='utf-8'))
    if not current['reference_grade'] or baseline['signature'] != current['signature']:
        raise ValueError('Phiên cần đạt chất lượng và dùng cùng bài, ADC và bộ lọc với mốc.')
    if current['created_at'] <= baseline['created_at']:
        raise ValueError('Chọn một phiên sau ngày đo mốc.')
    history = baseline.setdefault('history', {})
    history[current['id']] = dict(created_at=current['created_at'],
                                  actual=dict(current['actual'], force=key[-1]))
    write_json(path, baseline)
    return len(history) + 1


def fmt(value, places=2):
    return f'{value:.{places}f}'.replace('.', ',')


def report_facts(folder, current, key, confirmed):
    region, side, _, _, force = key
    actual = dict(current['actual'], force=force)
    path = baseline_path(folder, key) if confirmed else None
    baseline = json.loads(path.read_text(encoding='utf-8')) if path and path.is_file() else None
    title = f'{REGIONS[region]} · tay {SIDES[side]}'
    observed = 'Phiên mô phỏng. ' if current['simulated'] else ''
    observed += current['quality']
    if actual['usable']:
        observed += (f" Có hoạt hóa cơ trong {actual['responses']}/{actual['usable']} lượt phân tích được."
                     if actual['responses'] else
                     f" Chưa ghi nhận vượt ngưỡng nghỉ trong {actual['usable']} lượt phân tích được.")
        if actual['ratio'] is not None:
            observed += f" RMS gồng trung bình gấp {fmt(actual['ratio'])} lần mức nghỉ của phiên."
    for name, label, unit in (('force', 'Lực đo', 'N'), ('rom', 'Góc đo', '°'),
                              ('pain', 'Đau sau bài', '/10')):
        if actual[name] is not None:
            observed += f" {label} {fmt(actual[name], 1)} {unit}."
    blocks = {'current': dict(label='Phiên hôm nay', text=observed)}
    changes = {}
    if baseline and baseline['id'] == current['id']:
        comparison = 'Phiên này là mốc đã lưu của bài đo.'
    elif baseline and not current['reference_grade']:
        comparison = 'Đã có mốc. Cần phiên đo thật đạt đủ các lượt để đối chiếu.'
    elif baseline and baseline['signature'] != current['signature']:
        comparison = 'Phiên mốc dùng cấu hình ADC, bộ lọc hoặc cấu trúc bài đo khác. Cần đo lại cùng cấu hình để đối chiếu.'
    elif baseline:
        for name in ('hold', 'ratio', 'force', 'rom', 'pain'):
            then, now = baseline['actual'].get(name), actual[name]
            if then is not None and now is not None:
                changes[name] = round(now - then, 3)
        labels = {'hold': ('Thời gian duy trì trung bình', 's'), 'ratio': ('Tỷ lệ gồng/nghỉ', 'lần'), 'force': ('Lực', 'N'),
                  'rom': ('Tầm vận động', '°'), 'pain': ('Điểm đau sau bài', '/10')}
        comparison = ' '.join(
            f'{labels[name][0]} {fmt(baseline["actual"][name])} → {fmt(actual[name])} {labels[name][1]}.'
            for name in changes) or 'Chưa có chỉ số chung giữa hai phiên.'
    else:
        comparison = 'Chưa có mốc cá nhân cùng bài cho phép đối chiếu.'
    blocks['reference'] = dict(label='So với mốc cá nhân', text=comparison)
    if baseline and current['reference_grade'] and baseline['signature'] == current['signature']:
        points = [baseline, *sorted(baseline.get('history', {}).values(), key=lambda item: item['created_at'])]
        points = [p for p in points if p['created_at'] <= current['created_at']]
        recorded = [p['actual'].get('hold') for p in points if p['actual'].get('hold') is not None]
        if len(recorded) >= 3:
            series = ' → '.join(fmt(value, 1) for value in recorded[-6:])
            blocks['history'] = dict(label='Diễn tiến cá nhân',
                text=f'Thời gian giữ trên ngưỡng EMG qua {min(6, len(recorded))} phiên đã ghi vào theo dõi: {series} s.')
    actions = {'shoulder': 'Ghi góc nâng vai, mức tải và điểm đau ở lần đo sau.',
               'elbow': 'Ghi góc khuỷu và lực ở cùng tư thế khi đo lại.',
               'grip': 'Ghi lực bóp từ lực kế, tay đo và tư thế cổ tay.'}
    next_step = ('Xem cảnh báo chất lượng và các lượt đạt trước khi dùng kết quả.'
                 if not current['reference_grade'] and not current['simulated'] else actions[region])
    blocks['quality'] = dict(label='Điểm cần kiểm tra', text=next_step)
    model_inputs = dict(region=region, actual=actual, passed=current['reference_grade'],
                        simulated=current['simulated'], changes=changes)
    return title, blocks, model_inputs
