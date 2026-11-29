"""Guided acquisition on top of the v2.2 Worker."""
from contextlib import closing
import copy
import csv
from datetime import datetime, timezone
import gzip
import json
import hashlib
import math
from pathlib import Path
import shutil
import queue
import sqlite3
import threading
import time
import uuid

import numpy as np

from emgnet.archive import write_json
from emgnet.worker import Worker
from emgpi.rehab import validate_context

from .signal_report import saved_signal_assessment
from .progress_report import build_report, measurement_context


RAIL_ISSUE = "Điện áp gần giới hạn nguồn."


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sha256(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def calibration(rows, lsb):
    baseline = rows[:, 4]
    med = float(np.median(baseline))
    sigma = max(float(1.4826*np.median(np.abs(baseline-med))), lsb/math.sqrt(12), .02*med)
    return dict(median_v=med, on_v=med+max(6*sigma, 2*lsb), off_v=med+max(3*sigma, lsb))


def valid_phase_rows(data, phase, fs):
    start, end = phase['start'], phase['end']
    valid = data[(data[:, 0] >= start+.35) & (data[:, 0] < end) & (data[:, 5] == 1)]
    if len(valid) < max(10, fs*max(0, end-start-.35)*.85) or len(set(valid[:, 1])) > 1:
        return None
    if np.any(np.diff(valid[:, 0]) > 1.8/fs):
        return None
    return valid


def measurement_metrics(rows, phases, settings):
    data = np.asarray(rows, dtype=float).reshape(-1, 6)
    fs = settings['fs_hz']
    issues = []
    baseline = None
    reference = None
    lsb = settings['lsb_v']
    bouts = []
    for phase in phases:
        if not phase['complete']:
            continue
        chunk = valid_phase_rows(data, phase, fs)
        if chunk is None:
            issues.append('Thiếu mẫu DSP hợp lệ trong một bước.')
            continue
        if phase['kind'] == 'prepare' or (phase['kind'] == 'rest' and reference is None):
            baseline = calibration(chunk, lsb)
            if reference is None:
                reference = baseline, float(np.sqrt(np.mean(chunk[:, 3]**2)))
            continue
        if phase['kind'] != 'active' or baseline is None:
            continue
        on, off = baseline['on_v'], baseline['off_v']
        active = False
        pending = None
        previous = None
        hold_start = None
        longest = 0.
        for t, _, _, _, rms, _ in chunk:
            if previous is not None and t-previous > 1.8/fs:
                active, pending, hold_start = False, None, None
            previous = t
            target = rms >= (off if active else on)
            if target == active:
                pending = None
            else:
                if pending is None:
                    pending = t
                if t-pending >= (.10 if target else .15):
                    active = target
                    if active:
                        hold_start = pending
                    else:
                        hold_start = None
                    pending = None
            if active:
                longest = max(longest, t-hold_start)
        peak = chunk[int(np.argmax(chunk[:, 4]))]
        bouts.append({'round': phase['round'], 'rms_mv': float(1000*np.sqrt(np.mean(chunk[:, 3]**2))),
                      'threshold_mv': float(on*1000), 'peak_mv': float(peak[4]*1000), 'peak_t': float(peak[0]),
                      'hold_s': float(longest), 'response': bool(longest >= .10-1e-9)})
    if reference is None:
        return {}, issues + ['Chưa có mức nghỉ hợp lệ.']
    initial, rest_rms = reference
    averaged = float(np.mean([b['rms_mv'] for b in bouts])) if bouts else None
    spread = float(np.std([b['rms_mv'] for b in bouts])/averaged) if len(bouts)>1 and averaged else None
    return dict(rest_mv=rest_rms*1000, active_mv=averaged,
                ratio=averaged/(1000*rest_rms) if averaged is not None and rest_rms>max(lsb/2, 1e-12) else None,
                threshold_mv=initial['on_v']*1000, repeatability_cv=spread,
                responses=sum(b['response'] for b in bouts), rounds=bouts), issues


def partial_rail_result(summary, rows, settings, excursions):
    """Show unaffected rounds after one isolated event; keep the session flagged."""
    if (summary['status'] != 'completed' or summary['quality'] != 'invalid'
            or summary['issues'] != [RAIL_ISSUE] or summary['missing_samples']
            or len(excursions) != 1):
        return summary
    seq, stamp, voltage = excursions[0]
    # Exclude the phase containing the original sample and any analyzed
    # window reached by its causal filter/RMS settling guard.
    tail = settings['settle_s'] + settings['rms_ms']/1000
    phases = []
    excluded = []
    for phase in summary['phases']:
        if not phase['complete']:
            phases.append(phase)
            continue
        contains = phase['start'] <= stamp < phase['end']
        overlaps = stamp < phase['end'] and stamp+tail >= phase['start']+.35
        if not (contains or overlaps):
            phases.append(phase)
        elif phase['kind'] == 'active':
            excluded.append(phase['round'])
        else:
            # Affected rest/calibration could invalidate the comparison.
            return summary
    if not excluded:
        return summary
    metrics, issues = measurement_metrics(rows, phases, settings)
    if issues or not metrics.get('rounds'):
        return summary
    return dict(summary, metrics=metrics,
                assessment='Các chỉ số bên dưới chỉ tính từ những lượt đủ dữ liệu để phân tích.',
                partial=dict(excluded_rounds=excluded, at_s=stamp, seq=seq, input_v=voltage))


class GuidedWorker(Worker):
    def __init__(self, controller, **kwargs):
        super().__init__(**kwargs)
        self.controller = controller

    def _feed(self, raw_rows, arrived):
        previous_ring = self.dsp
        previous_revision = previous_ring.revision
        previous = self.last_t
        super()._feed(raw_rows, arrived)
        if self.dsp is not previous_ring:
            previous = None
            previous_revision = -1
        if self.last_t is not None and self.dsp.revision != previous_revision:
            self.controller.feed(self, previous)

    def _event(self, event, arrived):
        super()._event(event, arrived)
        if event.get('type') in ('phase_ack', 'network_error', 'end', 'hello', 'i2c_read_recovered', 'i2c_read_failed'):
            self.controller.source_event(self, event)


class Capture:
    def __init__(self, root, on_saved):
        self.root = Path(root)
        self.on_saved = on_saved
        self.lock = threading.RLock()
        self.worker = None
        self.active = None
        self.saving = False
        self.result = None
        self.error = None
        self.finalizer = None

    def connect(self, mode, dataset, notch=None):
        with self.lock:
            if self.active or self.saving:
                raise ValueError('Hãy dừng và chờ lưu phép đo trước khi đổi nguồn.')
            old = self.worker
            if old:
                old.terminate()
            args = dict(mode=mode, output=self.root/'captures', notch=notch, history_rate=2000)
            if mode == 'file':
                args['input_file'] = dataset
            self.worker = GuidedWorker(self, **args)
            self.error = None
            self.result = None
            self.worker.start()

    def disconnect(self):
        with self.lock:
            if self.active:
                self.finish('interrupted', 'Nguồn bị ngắt.')
            if self.worker:
                self.worker.request_stop()

    def start(self, options, owner=None):
        with self.lock:
            if self.active or self.saving:
                raise ValueError('Đang đo hoặc đang lưu.')
            w = self.worker
            state = w.state() if w else {}
            if (state.get('mode') == 'file' or state.get('status') != 'running'
                    or not state.get('connected') or state.get('ended')
                    or time.monotonic()-(state.get('last_live_at') or 0) > .7
                    or state.get('activity', {}).get('code') == 'invalid'):
                raise ValueError('Cần nguồn trực tiếp có tín hiệu ổn định. GRABMyo xem ở Phát lại.')
            values = {}
            for name, low, high, default in (('rest', 2, 20, 3), ('active', 1, 15, 5), ('rounds', 1, 8, 3)):
                value = options.get(name, default)
                if type(value) is not int or not low <= value <= high:
                    raise ValueError(f'{name} phải là số nguyên từ {low} đến {high}.')
                values[name] = value
            total = values['rest']*(values['rounds']+1)+values['active']*values['rounds']
            if total > 90:
                raise ValueError('Tổng thời lượng phép đo tối đa 90 giây.')
            context = validate_context({
                'task': options.get('task') or 'Đo nghỉ và gồng',
                'muscle': options.get('muscle') or 'Chưa ghi cơ đo',
                'posture': options.get('posture') or 'Chưa ghi tư thế',
                **{k: options.get(k) for k in ('pain_before', 'pain_after', 'rom_deg', 'target_deg')},
            })
            measurement_context(options, context)
            if (options.get('bmfd_confirmed') is True and w.meta['source'] in ('ads1015', 'ads1115')
                    and context['task'] == 'Gập khuỷu' and values['active'] >= 10):
                side = {'Nhị đầu · trái': 'left', 'Nhị đầu · phải': 'right'}.get(context['muscle'])
                if side:
                    context['bmfd_side'] = side
            self.result, self.error = None, None
            w.engine.rest = None
            phases = [('rest', 0, values['rest'])]
            for i in range(1, values['rounds']+1):
                phases.extend([('active', i, values['active']), ('rest', i, values['rest'])])
            self.active = dict(id=uuid.uuid4().hex, created_at=utc_now(), options=values,
                               context=context, owner=owner, source=w.meta['source'], metadata=copy.deepcopy(w.archive.meta),
                               archive=w.archive, settings=copy.deepcopy(w.settings), phases=phases,
                               index=0, stage=None, start=w.last_t, end=w.last_t, rows=[], events=[],
                               stages=[], paused=False, resumed=False, issues=set(), seq_start=w.latest_raw[0]+1,
                               seq_end=w.latest_raw[0], counters=self.counters(w), deadline=time.monotonic()+120,
                               pending_acks=set(), baseline_retries=0, start_counters=self.counters(w))
            self.sample_phase(w, w.last_t)

    @staticmethod
    def counters(w):
        return (w.raw_live_missing, w.near_rail, w.saturated, w.adc_missed, w.adc_io_errors,
                w.processor.resampler.gaps if w.processor else 0,
                int(bool(w.adc_stats.get('rdy_edges_above_spec'))))

    def sample_phase(self, w, t):
        a = self.active
        kind, number, seconds = a['phases'][a['index']]
        if a['resumed']:
            kind, seconds = 'prepare', a['options']['rest']
        stage = dict(index=a['index'], kind=kind, round=number, start=t, end=t+seconds,
                     seconds=seconds, complete=False)
        a['stage'] = stage
        a['stages'].append(stage)
        rid = uuid.uuid4().hex
        a['events'].append(dict(type='prompt', t_s=t, stage=kind, round=number, duration_s=seconds,
                                request_id=rid, utc=utc_now()))
        self.send_phase(w, kind, rid)

    def send_phase(self, w, kind, rid=None):
        try:
            if rid and w.receiver:
                self.active['pending_acks'].add(rid)
            w._phase('reference' if kind == 'active' else 'rest', rid)
        except (OSError, RuntimeError, ValueError, queue.Full):
            if self.active:
                self.active['issues'].add('Không gửi được mốc sang Pi.')

    def source_event(self, worker, event):
        with self.lock:
            a = self.active
            if worker is not self.worker or not a:
                return
            kind = event['type']
            if kind == 'phase_ack' and event.get('request_id') in a['pending_acks']:
                a['pending_acks'].remove(event['request_id'])
                a['events'].append(dict(event))
            elif kind in ('i2c_read_recovered', 'i2c_read_failed'):
                a['events'].append(dict(event))
                a['issues'].add('Pi báo lỗi đọc I²C trong phiên.')
            elif kind in ('end', 'network_error') or (kind == 'hello' and worker.archive is not a['archive']):
                self.finish('interrupted', event.get('error') or 'Nguồn ADC đã dừng hoặc mất kết nối.')

    def feed(self, worker, previous):
        with self.lock:
            a = self.active
            if worker is not self.worker or not a:
                return
            if worker.archive is not a['archive']:
                self.finish('interrupted', 'Nguồn đã đổi phiên.')
                return
            now = worker.last_t
            before = a['end'] if previous is None else max(a['end'], previous)
            fresh = worker.dsp.query(before, now)
            a['rows'].extend(fresh[(fresh[:, 0] > before) & (fresh[:, 0] <= now)].tolist())
            a['end'] = now
            a['seq_end'] = worker.latest_raw[0]
            labels = ('Mất mẫu trong luồng đo.', RAIL_ISSUE,
                      'Mã ADC chạm giới hạn.', 'ADC báo bỏ lỡ chuyển đổi.',
                      'Pi báo lỗi đọc I²C trong phiên.', 'DSP phát hiện mất đoạn.',
                      'GPIO nhận nhiều cạnh ALRT hơn tốc độ tối đa của ADC.')
            for old, new, label in zip(a['counters'], self.counters(worker), labels):
                if new > old:
                    a['issues'].add(label)
            if worker.queue_ms > 200:
                a['issues'].add('Xử lý mẫu chậm hơn nguồn.')
            if worker.activity.mains_ratio > .70:
                suffix = 'sau lọc' if worker.activity.notch_hz is not None else 'ở đầu ADC'
                a['issues'].add(f'Nhiễu 50/60 Hz chiếm ưu thế {suffix}.')
            if worker.activity.flat:
                a['issues'].add('Tín hiệu gần như cố định.')
            if a['paused']:
                return
            stage = a['stage']
            if now < stage['end']:
                return
            if stage['kind'] == 'prepare' or (stage['kind'] == 'rest' and worker.engine.rest is None):
                # A reset just before or during the window can hide DSP output while raw ADC continues.
                samples = worker.dsp.query(stage['start'], stage['end'])
                chunk = valid_phase_rows(samples, stage, worker.settings['fs_hz'])
                if chunk is not None and not a['issues']:
                    worker.engine.rest = dict(calibration(chunk, worker.settings['lsb_v']),
                                              calibration_id=uuid.uuid4().hex)
                else:
                    timing = {'DSP phát hiện mất đoạn.', 'Xử lý mẫu chậm hơn nguồn.'}
                    if (a['index'] == 0 and not a['baseline_retries']
                            and a['issues'] <= timing and (chunk is None or a['issues'])):
                        reasons = sorted(a['issues']) or ['Thiếu mẫu DSP hợp lệ trong mức nghỉ.']
                        stage['discard_reason'] = reasons
                        a['events'].append(dict(type='baseline_retry', t_s=now, reasons=reasons, utc=utc_now()))
                        a['baseline_retries'] += 1
                        a['issues'].clear()
                        a['counters'] = self.counters(worker)
                        self.sample_phase(worker, now)
                        return
                    stage['complete'] = True
                    self.finish('interrupted', 'Mức nghỉ không đủ tin cậy để tiếp tục.')
                    return
            stage['complete'] = True
            if a['resumed']:
                a['resumed'] = False
            else:
                a['index'] += 1
            if a['index'] == len(a['phases']):
                self.finish('completed')
            else:
                self.sample_phase(worker, now)

    def pause(self):
        with self.lock:
            if not self.active:
                raise ValueError('Chưa bắt đầu phép đo.')
            a, w = self.active, self.worker
            if a['paused']:
                a['paused'] = False
                a['resumed'] = True
                self.sample_phase(w, a['end'])
            else:
                a['paused'] = True
                a['stage']['end'] = a['end']
                self.send_phase(w, 'rest')
            a['events'].append(dict(type='pause' if a['paused'] else 'resume', t_s=a['end'], utc=utc_now()))

    def pause_on_disconnect(self):
        with self.lock:
            if self.active and not self.active['paused']:
                self.pause()

    def check(self):
        with self.lock:
            if not self.active:
                return
            w = self.worker
            if w.stop.is_set() or w.ended or w.error or time.monotonic()-(w.last_live_at or 0) > 1.5:
                self.finish('interrupted', w.error or w.link_error or 'Không còn mẫu mới từ nguồn.')
            elif time.monotonic() > self.active['deadline']:
                self.finish('stopped', 'Đã hết thời gian tối đa của phiên, kể cả tạm dừng.')

    def finish(self, status='stopped', reason=None):
        with self.lock:
            if not self.active:
                return
            a = self.active
            if reason:
                a['issues'].add(reason)
            if a['stage'] and not a['stage']['complete'] and not a['paused']:
                a['stage']['end'] = a['end']
            if a['pending_acks']:
                a['events'].append(dict(type='phase_ack_pending', count=len(a['pending_acks'])))
            if self.worker and self.worker.archive is a['archive']:
                start, end = a['start_counters'], self.counters(self.worker)
                a['adc_counters'] = {'i2c_read_errors': max(0, end[4]-start[4])}
                if self.worker.meta.get('acquisition_mode') in ('native-rdy', 'continuous'):
                    a['adc_counters']['missed_conversions_estimate'] = max(0, end[3]-start[3])
                if self.worker.meta.get('acquisition_mode') == 'native-rdy':
                    a['adc_counters'].update(
                        gpio_edge_rate_hz=self.worker.adc_stats.get('gpio_edge_rate_hz'),
                        rdy_edges_above_spec=bool(end[6]))
            self.active = None
            self.send_phase(self.worker, 'rest')
            self.saving = True
            self.finalizer = threading.Thread(target=self._save, args=(a, status), name='measurement-export')
            self.finalizer.start()

    def _save(self, a, status):
        tmp = self.root/'sessions'/('.'+a['id'])
        final = tmp.with_name(a['id'])
        try:
            archive = a['archive']
            if archive.thread.is_alive():
                try:
                    archive.flush(timeout=3)
                except (RuntimeError, TimeoutError, queue.Full):
                    a['issues'].add('Không xác nhận được hàng đợi ghi ADC.')
            tmp.mkdir(parents=True)
            last, count = a['seq_start']-1, 0
            excursions = []
            high_limit = a['settings']['supply_v']-.05
            with closing(archive.reader()) as db, gzip.open(tmp/'raw.csv.gz', 'wt', encoding='utf-8', newline='') as handle:
                writer = csv.writer(handle)
                writer.writerow(('seq', 't_us', 'raw_adc', 'input_v', 'label'))
                while True:
                    chunk = archive.fetch(last, 4096, a['seq_end'], db)
                    if not chunk:
                        break
                    writer.writerows(chunk)
                    if len(excursions) < 2:
                        for seq, t_us, _, voltage, _ in chunk:
                            if voltage <= .05 or voltage >= high_limit:
                                excursions.append((seq, t_us/1e6, voltage))
                                if len(excursions) == 2:
                                    break
                    last = chunk[-1][0]
                    count += len(chunk)
            missing = max(0, a['seq_end']-a['seq_start']+1-count)
            if missing:
                a['issues'].add(f'Thiếu {missing} mẫu trong file ADC.')
            if not count:
                a['issues'].add('Phiên chưa có mẫu ADC.')
            with gzip.open(tmp/'dsp.csv.gz', 'wt', encoding='utf-8', newline='') as handle:
                writer = csv.writer(handle)
                writer.writerow(('t_s', 'segment', 'input_v', 'filtered_v', 'rms_v', 'valid'))
                writer.writerows((t, int(segment), raw, filtered, rms, int(valid))
                                 for t, segment, raw, filtered, rms, valid in a['rows'])
            metrics, issues = measurement_metrics(a['rows'], a['stages'], a['settings'])
            a['issues'].update(issues)
            valid = status == 'completed' and not a['issues'] and len(metrics.get('rounds', [])) == a['options']['rounds']
            assessment = 'Chưa đủ dữ liệu tin cậy để nhận định.'
            if valid:
                assessment = f"RMS vượt ngưỡng mức nghỉ trong {metrics['responses']}/{a['options']['rounds']} lượt."
                if a['source'] == 'simulated':
                    assessment += ' Nguồn mô phỏng.'
            result = dict(id=a['id'], created_at=a['created_at'], source=a['source'], status=status,
                          quality='valid' if valid else 'invalid', issues=sorted(a['issues']),
                          planned_rounds=a['options']['rounds'],
                          baseline_retries=a['baseline_retries'],
                          duration=max(0, a['end']-a['start']), start=a['start'], end=a['end'],
                          phases=a['stages'], metrics=metrics if valid else {},
                          assessment=assessment, raw_samples=count, missing_samples=missing,
                          adc_counters=a.get('adc_counters'))
            result = partial_rail_result(result, a['rows'], a['settings'], excursions)
            metadata = dict(a['metadata'], measurement_id=a['id'], context=a['context'],
                            seq_start=a['seq_start'], seq_end=a['seq_end'], format_version=1, metrics_version='guided-3')
            if a.get('owner'):
                metadata['account_id'] = a['owner']
            result['signal_assessment'] = saved_signal_assessment(result, metadata, a['rows'])
            protocol = [a['options'][key] for key in ('rest', 'active', 'rounds')]
            result['report'] = build_report(result, metadata, protocol, result['signal_assessment'])
            write_json(tmp/'summary.json', result)
            write_json(tmp/'metadata.json', metadata)
            with (tmp/'events.jsonl').open('w', encoding='utf-8') as handle:
                for event in a['events']:
                    handle.write(json.dumps(event, ensure_ascii=False)+'\n')
            files = {p.name: dict(size=p.stat().st_size, sha256=sha256(p)) for p in sorted(tmp.iterdir())}
            write_json(tmp/'manifest.json', dict(format_version=1, id=a['id'], files=files))
            tmp.replace(final)
            self.on_saved(final)
            with self.lock:
                self.result = result
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            with self.lock:
                self.error = f'Lỗi xuất hoặc xếp hàng bản ghi: {exc}'
        finally:
            with self.lock:
                self.saving = False

    def state(self):
        with self.lock:
            live = self.worker.state() if self.worker else {}
            a = self.active
            guided = None
            if a:
                stage = a['stage']
                following = a['phases'][a['index']+1:a['index']+2]
                next_kind, next_duration = (following[0][0], following[0][2]) if following else (None, None)
                if a['resumed']:
                    next_kind, _, next_duration = a['phases'][a['index']]
                guided = dict(id=a['id'], stage=stage['kind'], round=stage['round'], rounds=a['options']['rounds'],
                              left=max(0, stage['end']-a['end']), seconds=stage['seconds'],
                              paused=a['paused'], next=next_kind, next_seconds=next_duration,
                              baseline_retries=a['baseline_retries'],
                              issues=sorted(a['issues']))
            keep = ('status', 'mode', 'meta', 'settings', 'error', 'connected', 'ended', 'latest_raw',
                    'last_t', 'raw_rate', 'queue_ms', 'live_missing', 'activity', 'saturated', 'near_rail',
                    'connection', 'link_error', 'link_interruptions', 'adc_stats', 'history_remaining')
            return dict(source={key: live.get(key) for key in keep}, guided=guided, saving=self.saving,
                        result=self.result, error=self.error)
