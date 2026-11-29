"""Versioned raw-sample protocol over a loopback socket/SSH tunnel."""
import json
import math
import re
import struct
import zlib

PROTOCOL = 2
MAX_LINE = 512*1024


def integer(value, lo, hi, name):
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError('Invalid '+name)
    return value


def validate_samples(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2048:
        raise ValueError('Invalid sample batch size')
    previous = None
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 3:
            raise ValueError('Sample must be [seq,t_us,raw_adc]')
        s = integer(row[0], 0, 2**53-1, 'seq')
        t = integer(row[1], 0, 2**53-1, 't_us')
        integer(row[2], -32768, 32767, 'raw ADC')
        if previous and (s != previous[0]+1 or t <= previous[1]):
            raise ValueError('Noncontiguous or nonmonotonic batch')
        previous = s,t
    return rows


def checksum(rows):
    return format(zlib.crc32(b''.join(struct.pack('<QQh',r[0],r[1],r[2]) for r in rows)) & 0xffffffff,'08x')


def sample_message(session, rows, history=False):
    validate_samples(rows)
    return dict(type='history' if history else 'samples', protocol=PROTOCOL,
                session=session, samples=rows, crc32=checksum(rows))


def verify_message(message, session):
    if message.get('protocol') != PROTOCOL or message.get('session') != session:
        raise ValueError('Wrong protocol/session')
    if message.get('type') not in ('samples','history'):
        raise ValueError('Not a sample message')
    rows = validate_samples(message.get('samples'))
    if checksum(rows) != message.get('crc32'):
        raise ValueError('Sample CRC mismatch')
    return rows


def validate_meta(meta):
    if not isinstance(meta,dict) or meta.get('source') not in ('ads1015','ads1115','simulated','replay'):
        raise ValueError('Unsupported source')
    if not isinstance(meta.get('session'),str) or not re.fullmatch(r'[a-f0-9]{32}',meta['session']):
        raise ValueError('Missing session ID')
    for key in ('full_scale_v','supply_v','bias_v','adc_rate_setting'):
        v = meta.get(key)
        if isinstance(v,bool) or not isinstance(v,(float,int)) or not math.isfinite(v) or v <= 0:
            raise ValueError('Invalid metadata '+key)
    if not 0 < meta['bias_v'] < meta['supply_v']:
        raise ValueError('Bias outside supply')
    integer(meta.get('channel'),0,3,'channel')
    if meta.get('source') == 'ads1015' and (meta.get('adc_bits') != 12 or meta.get('adc_code_denominator') != 2048):
        raise ValueError('ADS1015 requires native 12-bit code metadata')
    bits = meta.get('adc_bits', 16)
    integer(bits, 12, 16, 'ADC bits')
    if bits not in (12, 16) or meta.get('adc_code_denominator', 1 << (bits-1)) != 1 << (bits-1):
        raise ValueError('Invalid ADC code scale')
    return meta


def adc_denominator(meta):
    return meta.get('adc_code_denominator', 1 << (meta.get('adc_bits', 16)-1))


def encode(message):
    payload = json.dumps(message,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')+b'\n'
    if len(payload) > MAX_LINE:raise ValueError('Protocol message too large')
    return payload


class Decoder:
    def __init__(self):self.pending=bytearray()
    def feed(self, data):
        self.pending.extend(data)
        if len(self.pending)>MAX_LINE:raise ValueError('Protocol frame overflow')
        result=[]
        while b'\n' in self.pending:
            line,_,tail=self.pending.partition(b'\n');self.pending=bytearray(tail)
            value=json.loads(line)
            if not isinstance(value,dict):raise ValueError('Message must be an object')
            result.append(value)
        return result
