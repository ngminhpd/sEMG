"""Create immutable, evidence-based findings and personal comparison inputs."""
from hashlib import sha256
import json
from statistics import mean, median, quantiles

from .local_report import SIDES, fmt, number
from .public_reference import compare_public, read_reference
from .signal_report import PACED_REFERENCE_DSP


VERSION = '1'
REAL_SOURCES = ('ads1015', 'ads1115')
TASKS = ('Gập khuỷu', 'Nắm tay', 'Nâng vai')
MUSCLES = ('Nhị đầu', 'Tam đầu', 'Cẳng tay', 'Cơ delta')


def measurement_context(options, context):
    """Accept the same capture inputs from the laptop and the hosted station."""
    muscle, _, side = context['muscle'].rpartition(' · ')
    if muscle in MUSCLES and side in SIDES.values():
        context['side'] = next(key for key, name in SIDES.items() if name == side)
    if context['task'] != 'Nắm tay' or 'side' not in context:
        return context
    if muscle == 'Cẳng tay' and options.get('grabmyo_confirmed') is True:
        context['grabmyo_confirmed'] = True
    if options.get('public_confirmed') is True:
        value = number(options.get('public_grip_kg'), .1, 250)
        age = number(options.get('public_age'), 20, 120)
        sex = options.get('public_sex')
        if value is None or age is None or not age.is_integer() or sex not in ('male', 'female'):
            raise ValueError('Nhập lực bóp (kgf), tuổi từ 20 trở lên và giới tính để đối chiếu NHANES.')
        context['force'] = dict(public_confirmed=True, public_grip_kg=value,
                                public_age=int(age), public_sex=sex)
    return context


def activation_reference(context, protocol, dsp, metrics, eligible):
    if context.get('task') != 'Nắm tay' or not context.get('muscle', '').startswith('Cẳng tay · '):
        return dict(label='Hoạt hóa cơ', finding='Chưa có mốc cùng bài', text='GRABMyo dùng cho bài nắm tay đo ở cẳng tay.')
    reference = read_reference('grabmyo_grip_reference.json')
    block = dict(label='Hoạt hóa cơ', source=reference['source'], url=reference['url'],
                 reference_version=reference['version'])
    if not eligible:
        return dict(block, finding='Chưa đủ dữ liệu', text='Cần phiên đo thật đạt chất lượng để đối chiếu GRABMyo.')
    matches = all(dsp.get(name) == value for name, value in PACED_REFERENCE_DSP.items()) and dsp.get('notch_hz') == 50
    if not context.get('grabmyo_confirmed') or context.get('posture') != 'Ngồi' or not matches or protocol[:2] != [3, 5]:
        return dict(block, finding='Chưa đủ điều kiện đối chiếu', text='GRABMyo cần bài cẳng tay ở tư thế ngồi đã xác nhận, nghỉ 3 giây, nắm 5 giây, DSP 250 Hz · 20–100 Hz · notch 50 Hz.')
    rest = metrics.get('rest_mv')
    if rest is None or rest <= 0 or metrics.get('ratio') is None or not metrics.get('rounds'):
        return dict(block, finding='Chưa đủ dữ liệu', text='Mức nghỉ chưa đủ để tính tỷ lệ RMS lượt đầu.')
    ratio = metrics['rounds'][0]['rms_mv']/rest
    values = reference['ratios']
    low, _, high = quantiles(values, n=4, method='inclusive')
    middle = median(values)
    below = sum(value <= ratio for value in values)
    position = 'dưới' if ratio < low else 'trên' if ratio > high else 'trong'
    text = (f'RMS nắm/nghỉ lượt đầu {fmt(ratio)} lần. Trung vị nhóm khỏe mạnh 24–35 tuổi là {fmt(middle)} lần, '
            f'khoảng giữa 50% {fmt(low)}–{fmt(high)} lần. Có {below}/{len(values)} người bằng hoặc thấp hơn. '
            'So sánh này mô tả hoạt hóa EMG và phụ thuộc vị trí điện cực, mức gồng và thiết bị.')
    return dict(block, finding=f'Hoạt hóa {position} khoảng giữa 50% mẫu nghiên cứu', text=text,
                ratio=ratio, median=middle, q1=low, q3=high, samples=len(values))


def strength_reference(context, eligible):
    block = dict(label='Sức cơ', finding='Chưa có số đo lực phù hợp',
                 text='Bài nắm tay có thể đối chiếu lực bóp từ lực kế theo tuổi, giới tính và bên tay.')
    if not context.get('force'):
        return block, None
    if not eligible:
        return dict(block, finding='Cần phiên đo đạt chất lượng', text='Số nhập được giữ trong bản ghi.'), None
    evidence, result = compare_public('grip', context['side'], context['force'])
    low, high = result['q1'], result['q3']
    force = result['value']
    position = 'dưới' if force < low else 'trên' if force > high else 'trong'
    return (dict(block, finding=f'Lực {position} khoảng giữa 50% nhóm NHANES', text=evidence['text'],
                 source=evidence['source'], url=evidence['url'], reference_version='nhanes-2013-2014-grip',
                 value=force, median=result['median'], q1=low, q3=high, samples=result['n']), force)


def fatigue_reference(signal):
    evidence = signal.get('reference')
    if not evidence:
        return dict(label='Mỏi cơ', finding='Chưa đủ điều kiện đánh giá',
                    text='Dùng bài giữ tĩnh cơ nhị đầu với mức lực đã đo và xác nhận cùng giao thức BMFD.')
    spectrum = evidence.get('spectrum')
    finding = 'Chưa đủ điều kiện đánh giá'
    if spectrum:
        change = spectrum['change_pct']
        if change >= 0:
            finding = 'Chưa thấy phổ dịch xuống trong bài'
        elif change < spectrum['reference_q1_pct']:
            finding = 'Dấu hiệu phổ có thể đi cùng mỏi trong bài'
        else:
            finding = 'Phổ có giảm, mức mỏi chưa rõ'
    return dict(evidence, label='Mỏi cơ', finding=finding, reference_version='bmfd-v1')


def personal_profile(summary, meta, protocol, eligible, force, fatigue):
    context = meta['context']
    if not eligible or context.get('task') not in TASKS or context.get('side') not in SIDES:
        return None
    if context['posture'] not in ('Ngồi', 'Đứng'):
        return None
    dsp = meta.get('dsp', {})
    conditions = {
        'bài đo': context['task'], 'cơ và bên đo': context['muscle'], 'tư thế': context['posture'],
        'thời lượng và số lượt': protocol, 'giao thức giữ tĩnh BMFD': bool(context.get('bmfd_side')),
        'thiết lập ADC': [summary['source'], *[meta.get(key) for key in
            ('channel', 'full_scale_v', 'supply_v', 'bias_v', 'adc_rate_setting', 'acquisition_mode')]],
        'bộ lọc và RMS': [dsp.get(key) for key in ('fs_hz', 'lowcut_hz', 'highcut_hz', 'order', 'notch_hz', 'notch_q', 'rms_ms')],
        'trình tự nghỉ và gồng': [(phase['kind'], phase['seconds']) for phase in summary['phases']
                                 if phase['complete'] and not phase.get('discard_reason')],
    }
    metrics = summary['metrics']
    rounds = metrics.get('rounds', [])
    observed = dict(grip_kgf=force, activation_ratio=metrics.get('ratio'),
                    hold_s=mean(row['hold_s'] for row in rounds) if rounds else None,
                    spectral_change_pct=(fatigue.get('spectrum') or {}).get('change_pct'))
    values = {name: round(value, 5) for name, value in observed.items() if value is not None}
    if not values:
        return None
    key = sha256(json.dumps([VERSION, conditions], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    muscle = context['muscle'].rpartition(' · ')[0]
    group = sha256(json.dumps([VERSION, context['task'], muscle], ensure_ascii=False).encode()).hexdigest()
    return dict(key=key, group=group, conditions=conditions, values=values)


def build_report(summary, meta, protocol, signal):
    context = meta['context']
    eligible = (summary['source'] in REAL_SOURCES and not meta.get('synthetic_fixture')
                and summary['quality'] == 'valid' and summary['status'] == 'completed')
    activation = activation_reference(context, protocol, meta.get('dsp', {}), summary['metrics'], eligible)
    strength, force = strength_reference(context, eligible)
    fatigue = fatigue_reference(signal)
    profile = personal_profile(summary, meta, protocol, eligible, force, fatigue)
    return dict(version=VERSION, references=[activation, fatigue, strength], profile=profile)
