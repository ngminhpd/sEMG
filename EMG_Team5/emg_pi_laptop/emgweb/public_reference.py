"""Compute descriptive comparisons against packaged public reference data."""
from functools import lru_cache
import json
from pathlib import Path
from statistics import median
import unicodedata

from .local_report import SIDES, fmt, number

DATA = Path(__file__).resolve().parent.parent / 'datasets'
SWIFTIES_URL = 'https://doi.org/10.5281/zenodo.15172815'
NHANES_URL = 'https://wwwn.cdc.gov/Nchs/Data/Nhanes/Public/2013/DataFiles/MGX_H.htm'

CLINICAL = {
    'shoulder': (
        'Chức năng vai sau gãy xương đòn',
        'Trong nghiên cứu 14 người từng gãy xương đòn ít nhất một năm, nhóm tác giả báo cáo '
        'khác biệt ở một chỉ số chuyển động bả vai. Các cơ bả vai được đo bằng EMG '
        'chưa cho thấy chênh lệch có ý nghĩa giữa hai bên. Kết quả gắn với nhóm và bài đo của nghiên cứu.',
        'https://libstore.ugent.be/fulltxt/RUG01/002/790/473/RUG01-002790473_2019_0001_AC.pdf',
    ),
    'elbow': (
        'EMG sau phẫu thuật khuỷu',
        'Trong nghiên cứu sau phẫu thuật, 17/19 khuỷu có đồng co cơ nhị đầu và tam đầu '
        'gần cuối tầm gập hoặc duỗi thụ động. Đối chiếu đồng co cần hai kênh EMG cùng ghi và '
        'dữ liệu góc trong bài tương ứng.',
        'https://pmc.ncbi.nlm.nih.gov/articles/PMC10314983/',
    ),
    'grip': (
        'Lực bóp sau gãy xương cẳng tay ở trẻ em',
        'Hai tháng sau mổ, nghiên cứu ghi nhận lực bóp trung bình 9,28 kg bên chấn thương '
        'và 12,36 kg bên đối diện. Hai giá trị mô tả nhóm trẻ em được nghiên cứu.',
        'https://pmc.ncbi.nlm.nih.gov/articles/PMC10175601/',
    ),
}


@lru_cache(maxsize=2)
def read_reference(filename):
    return json.loads((DATA / filename).read_text(encoding='utf-8'))


def clinical_block(region):
    label, text, url = CLINICAL[region]
    return dict(label='Tham chiếu sau chấn thương', text=text, source=label, url=url)


def reference_options(meta):
    context = meta.get('context', {})
    task = str(context.get('task', '')).casefold()
    normalized = unicodedata.normalize('NFD', task)
    normalized = ''.join(ch for ch in normalized if unicodedata.category(ch) != 'Mn')
    region = next((name for token, name in (('khuyu', 'elbow'), ('nam tay', 'grip'), ('vai', 'shoulder'))
                   if token in normalized), None)
    if region == 'grip':
        healthy = dict(source='CDC · NHANES 2013–2014', url=NHANES_URL,
                       text='Đối chiếu lực bóp đo bằng lực kế theo nhóm tuổi, giới tính và bên tay.')
    elif region in ('elbow', 'shoulder'):
        healthy = dict(source='SWIFTIES v5 · Zenodo', url=SWIFTIES_URL,
                       text='Đối chiếu thời gian duy trì khi cùng động tác, mức tải và tiêu chí dừng.')
    else:
        healthy = dict(text='Chọn bài vai, khuỷu hoặc nắm tay để có bộ tham chiếu phù hợp.')
    clinical = clinical_block(region) if region in CLINICAL else None
    return dict(region=region, healthy=healthy, clinical=clinical)


def compare_public(region, side, body):
    is_grip = region == 'grip'
    source = 'CDC · NHANES 2013–2014' if is_grip else 'SWIFTIES v5 · Zenodo'
    block = dict(label='Đối chiếu dữ liệu công khai', source=source,
                 url=NHANES_URL if is_grip else SWIFTIES_URL)
    if body.get('public_confirmed') is not True:
        block['text'] = ('Để đối chiếu với NHANES, nhập lực bóp đã đo bằng lực kế '
                         'cùng nhóm tuổi, giới tính và bên tay.' if is_grip else
                         'Để đối chiếu với SWIFTIES, nhập thời gian của bài đã đo cùng động tác, '
                         'mức tải và tiêu chí dừng. Thời gian đếm ngược trong bài gồng EMG là thời lượng đặt trước.')
        return block, None

    if is_grip:
        force = number(body.get('public_grip_kg'), 0.1, 250)
        age = number(body.get('public_age'), 20, 120)
        sex = body.get('public_sex')
        if force is None or age is None or not age.is_integer() or sex not in ('male', 'female'):
            raise ValueError('Đối chiếu NHANES cần tuổi từ 20 trở lên, giới tính và lực bóp tính bằng kgf.')
        age_start = min(80, int(age)//10*10)
        group = read_reference('nhanes/grip_reference.json')[f'{side}:{sex}:{age_start}']
        q1, middle, q3 = group['quartiles']
        age_band = '80+' if age_start == 80 else f'{age_start}–{age_start+9}'
        name = 'nam' if sex == 'male' else 'nữ'
        block['text'] = (f"Lực bóp nhập {fmt(force, 1)} kgf. NHANES, nhóm {name} {age_band} tuổi, "
                         f"tay {SIDES[side]} (n = {group['n']}), có trung vị {fmt(middle, 1)} kgf. "
                         f"Khoảng giữa 50% mẫu là {fmt(q1, 1)}–{fmt(q3, 1)} kgf theo trọng số khảo sát.")
        difference = force - middle
        block['text'] += f" Chênh trung vị {fmt(difference, 1)} kgf."
        return block, dict(measure='grip_kgf', value=force, median=middle,
                           q1=q1, q3=q3, difference=difference, n=group['n'])

    code = body.get('public_task')
    duration = number(body.get('public_hold_s'), 0.1, 3600)
    reference = read_reference('swifties/reference.json')
    marker = 'Sh' if region == 'shoulder' else 'El'
    if not isinstance(code, str) or code not in reference or code[2:4] != marker or duration is None:
        raise ValueError('Chọn đúng bài SWIFTIES và nhập số giây duy trì đã đo.')
    task = reference[code]
    values = task['seconds']
    middle = median(values)
    at_or_below = sum(row <= duration for row in values)
    block['text'] = (f"{task['label']}. Kết quả nhập {fmt(duration, 1)} giây, trung vị SWIFTIES "
                     f"{fmt(middle, 1)} giây. Trong mẫu nghiên cứu, {at_or_below}/{len(values)} người "
                     'có thời gian duy trì bằng hoặc ngắn hơn số nhập.')
    difference = duration - middle
    block['text'] += f" Chênh trung vị {fmt(difference, 1)} giây."
    return block, dict(measure='hold_s', value=duration, median=middle, difference=difference, n=len(values),
                       at_or_below=at_or_below)
