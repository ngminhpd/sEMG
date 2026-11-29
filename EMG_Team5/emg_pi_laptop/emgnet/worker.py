"""Laptop-only acquisition receiver, causal DSP, measurement and independent storage."""
from collections import deque
import copy
import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import queue
import threading
import time
import uuid

import numpy as np

from emgpi.ads1115 import Sample
from emgpi.ads1x15 import PACED_MODES
from emgpi.config import Config
from emgpi.dsp import measure_timing, resolve_dsp
from emgpi.pipeline import Processor
from emgpi.activity import LiveActivity
from emgpi.rehab import MeasurementEngine, assessment, comparison, load_comparison, save_report, validate_context
from emgpi.replay import load_replay
from .archive import Archive, write_json
from .network import NetworkReceiver
from .pi import DemoADC
from .protocol import validate_meta, verify_message
from .protocol import integer, adc_denominator


class Ring:
    def __init__(self, columns, time_col=0, time_scale=1, capacity=131072, seconds=120):
        self.data=np.empty((capacity,columns),dtype=np.float64)
        self.start=0;self.count=0;self.capacity=capacity;self.time_col=time_col;self.scale=time_scale;self.seconds=seconds
        self.lock=threading.RLock();self.revision=0
    def sections(self):
        n=min(self.count,self.capacity-self.start)
        return [self.data[self.start:self.start+n],self.data[:self.count-n]] if self.count>n else [self.data[self.start:self.start+n]]
    def append(self, rows):
        if not len(rows):return
        a=np.asarray(rows,dtype=float)
        with self.lock:
            if len(a)>self.capacity:a=a[-self.capacity:]
            for row in a:
                where=(self.start+self.count)%self.capacity
                self.data[where]=row
                if self.count==self.capacity:self.start=(self.start+1)%self.capacity
                else:self.count+=1
            cutoff=a[-1,self.time_col]-self.seconds*self.scale
            drop=0
            for section in self.sections():
                n=int(np.searchsorted(section[:,self.time_col],cutoff,side='left'))
                drop+=n
                if n<len(section):break
            self.start=(self.start+drop)%self.capacity;self.count-=drop;self.revision+=1
    def query(self, lo, hi):
        with self.lock:
            out=[]
            for s in self.sections():
                if not len(s):continue
                a=max(0,int(np.searchsorted(s[:,self.time_col],lo*self.scale))-1)
                b=min(len(s),int(np.searchsorted(s[:,self.time_col],hi*self.scale,side='right'))+1)
                if b>a:out.append(s[a:b].copy())
            return np.concatenate(out) if out else np.empty((0,self.data.shape[1]))
    def nearest(self,t):
        a=self.query(t-.1,t+.1)
        if not len(a):return None
        return a[np.argmin(abs(a[:,self.time_col]/self.scale-t))].copy()


class DSPLog:
    def __init__(self,path):
        self.queue=queue.Queue(maxsize=256);self.error=None;self.path=Path(path)
        self.thread=threading.Thread(target=self._run,name='dsp-csv',daemon=True);self.thread.start()
    def append(self,rows):
        if self.error:raise RuntimeError('DSP CSV: '+str(self.error))
        try:self.queue.put_nowait(list(rows))
        except queue.Full as exc:raise RuntimeError('DSP CSV queue full') from exc
    def _run(self):
        try:
            with self.path.open('w',newline='',encoding='utf-8') as f:
                w=csv.writer(f);w.writerow(['t_s','segment','input_v','filtered_v','rms_v','valid'])
                while True:
                    rows=self.queue.get()
                    if rows is None:break
                    w.writerows(rows)
        except BaseException as exc:self.error=exc
    def close(self):
        if self.thread.is_alive():self.queue.put(None,timeout=5);self.thread.join(10)
        if self.thread.is_alive() or self.error:raise RuntimeError('DSP CSV did not finish: '+str(self.error))


def load_file(path):
    path=Path(path).resolve()
    if path.stat().st_size>64*1024*1024:raise ValueError('Replay giới hạn 64 MiB; chọn đoạn ghi ngắn hơn')
    side=path.with_suffix('.json')
    if side.exists():
        info=json.loads(side.read_text(encoding='utf-8'))
        if info.get('kind')=='public_emg_replay':
            rows,info=load_replay(path)
            result=[(i,round(t*1e6),None,v+2.5,label) for i,(t,v,label) in enumerate(rows)]
            return result,dict(source='replay',origin='file',session=uuid.uuid4().hex,channel=0,full_scale_v=6.144,
                              supply_v=5,bias_v=2.5,adc_rate_setting=info['replay_fs_hz'],
                              dataset='GRABMyo · EMG cẳng tay',replay_info=info,physical_signal=True,bias_is_virtual=True)
    meta_path=path.parent/'metadata.json'
    if not meta_path.exists():raise ValueError('CSV cần metadata.json cùng thư mục để biết đơn vị, gain và bias')
    original=json.loads(meta_path.read_text(encoding='utf-8'))
    with path.open(encoding='utf-8-sig',newline='') as f:
        reader=csv.DictReader(f);columns=set(reader.fieldnames or [])
        rows=[]
        for record in reader:
            if {'seq','t_us','raw_adc','input_v'}<=columns:
                r=(int(record['seq']),int(record['t_us']),int(record['raw_adc']) if record['raw_adc'] else None,float(record['input_v']),record.get('label',''))
            elif {'seq','t_est_s','raw_adc','input_v'}<=columns:
                r=(int(record['seq']),round(float(record['t_est_s'])*1e6),int(record['raw_adc']) if record['raw_adc'] else None,float(record['input_v']),record.get('label',''))
            else:raise ValueError('CSV không phải raw.csv đã xuất; không tự đoán cột/đơn vị')
            if not math.isfinite(r[3]) or (rows and (r[0]<=rows[-1][0] or r[1]<=rows[-1][1])):raise ValueError('CSV có thời gian/seq không tăng hoặc giá trị không hữu hạn')
            rows.append(r)
            if len(rows)>1000000:raise ValueError('Replay tối đa một triệu mẫu')
    if len(rows)<21:raise ValueError('CSV cần ít nhất 21 mẫu')
    start_t=rows[0][1]
    rows=[(r[0],r[1]-start_t,*r[2:]) for r in rows]
    cfg=original.get('requested',original)
    meta=dict(source='replay',origin='file',session=uuid.uuid4().hex,channel=int(cfg.get('channel',0)),
              full_scale_v=float(cfg.get('full_scale_v',cfg.get('full_scale',6.144))),
              supply_v=float(cfg.get('supply_v',5)),bias_v=float(cfg.get('bias_v',2.5)),
              adc_rate_setting=float(cfg.get('adc_rate_setting',cfg.get('adc_rate',860))),
              dataset=original.get('dataset','Bản ghi '+path.name),original_source=original.get('source'),input_file=str(path),physical_signal=bool(original.get('physical_signal',False)),bias_is_virtual=bool(original.get('bias_is_virtual',False)))
    for key in ('adc_bits','adc_code_denominator','acquisition_mode'):
        if key in cfg:meta[key]=cfg[key]
    return rows,meta


class Worker:
    def __init__(self, mode='demo', output='laptop_data',host='127.0.0.1',port=8766,input_file=None,
                 lowcut=20,highcut=None,dsp_rate=None,notch=None,warmup=2,file_realtime=True,history_rate=None):
        if mode not in ('demo','pi_demo','ads1115','ads1015','file'):raise ValueError('Unknown mode')
        self.mode=mode;self.root=Path(output).resolve();self.host=host;self.port=port;self.input_file=input_file
        self.lowcut,self.highcut,self.dsp_rate,self.notch,self.warmup=lowcut,highcut,dsp_rate,notch,warmup
        self.file_realtime=file_realtime
        self.history_rate=history_rate
        self.incoming=queue.Queue(maxsize=512);self.commands=queue.Queue(maxsize=64);self.stop=threading.Event()
        self.service_stop=threading.Event();self.recording_done=threading.Event()
        self.receiver=None;self.archive=None;self.archives=[];self.logger=None;self.processor=None;self.engine=MeasurementEngine()
        self.meta=None;self.settings=None;self.warm=[];self.last_live_seq=None;self.last_live_at=None;self.last_t=None
        self.phase_pending=None;self.pin_pending={};self.previous=None;self.pin_result=None;self.inspection=None;self.last_report=None
        self.raw=Ring(4,time_col=1,time_scale=1e6);self.dsp=Ring(6);self.raw_live_missing=0;self.near_rail=0;self.saturated=0
        self.dsp_seq=0;self.queue_ms=0;self.source_rate=0;self.source_wall_rate=0;self.pi_latest=-1;self.status='starting';self.error=None;self.ended=False;self.connection='local'
        self.connection_id=None;self.link_error=None;self.link_interruptions=0;self.adc_io_errors=0
        self.public={};self.public_lock=threading.Lock();self.last_publish=0;self.latest_raw=None
        self.local_source=None;self.local_rows=None;self.file_index=0;self.file_wall=None
        self.history_end=-1;self.history_start=0;self._history_ack_seq=-2;self._history_ack_at=0.;self.history_resumed=False
        self.activity=None;self.activity_state={};self.adc_stats={};self.adc_missed=0;self.activity_block_until=-1;self.activity_block_reason=None;self._activity_code=None
        self.thread=threading.Thread(target=self._run,name='laptop-dsp',daemon=True)
    def start(self):self.thread.start()
    def push(self,message):
        try:self.incoming.put((time.monotonic(),message),timeout=.25)
        except queue.Full:
            self.error='Hàng đợi nhận đầy; dữ liệu vẫn có thể còn trên Pi. Dừng và kiểm tra bản ghi.';self.request_stop()
    def resume(self,session):return self.archive.contiguous if self.archive and self.meta['session']==session else -1
    def command(self,kind,**kwargs):self.commands.put_nowait((kind,kwargs))
    def request_stop(self):
        self.stop.set()
        if self.receiver:
            self.receiver.stop.set()
            sock=self.receiver.socket
            if sock:
                try:sock.shutdown(2)
                except OSError:pass
    def terminate(self):
        self.service_stop.set();self.request_stop()
    def state(self):
        with self.public_lock:return copy.deepcopy(self.public)
    def _publish(self,force=False):
        if not force and time.monotonic()-self.last_publish<.1:return
        self.last_publish=time.monotonic();current=self.engine.current
        state=dict(mode=self.mode,meta=self.meta,status=self.status,error=self.error,ended=self.ended,
                   connected=(self.connection=='connected' and self.receiver.connected) if self.receiver else self.mode in ('demo','file'),
                   connection=self.connection,link_error=self.link_error,link_interruptions=self.link_interruptions,
                   settings=self.settings,last_t=self.last_t,last_live_at=self.last_live_at,
                   latest_raw=self.latest_raw,raw_rate=self.source_rate,raw_wall_rate=self.source_wall_rate,pi_latest=self.pi_latest,queue_ms=self.queue_ms,live_missing=self.raw_live_missing,
                   archive_count=self.archive.count if self.archive else 0,archive_contiguous=self.archive.contiguous if self.archive else -1,
                   archive_latest=self.archive.latest if self.archive else -1,
                   history_remaining=max(0,self.history_end-self.archive.contiguous) if self.archive else 0,
                   raw_write_queue=self.archive.queue.qsize() if self.archive else 0,
                   raw_commit_ms=self.archive.last_commit_ms if self.archive else 0,
                   near_rail=self.near_rail,saturated=self.saturated,
                   activity=self.activity_state,adc_stats=self.adc_stats,
                   progress=dict(kind=current.kind,elapsed=current.elapsed_s,target=current.target_s,paused=current.paused,longest_active=current.longest_hold_s) if current else None,
                   phase_pending=bool(self.phase_pending),has_rest=bool(self.engine.rest),has_reference=bool(self.engine.reference),
                   rest=self.engine.rest,reference=self.engine.reference,
                   result=self.engine.last_result,assessment=assessment(self.engine.last_result),
                   comparison=comparison(self.engine.last_result,self.previous),pin=self.pin_result,
                   inspection=self.inspection,report=str(self.last_report) if self.last_report else None,
                   directory=str(self.archive.path) if self.archive else None)
        with self.public_lock:self.public=copy.deepcopy(state)
    def _new_session(self,meta):
        validate_meta(meta)
        if self.meta and meta['session']==self.meta['session']:return
        if self.archive:self._finish_archive('source_changed')
        self.meta=dict(meta);self.engine=MeasurementEngine();self.processor=None;self.settings=None
        self.warm=[];self.last_live_seq=None;self.dsp_seq=0;self.near_rail=self.saturated=0;self.raw_live_missing=0
        self.raw=Ring(4,time_col=1,time_scale=1e6);self.dsp=Ring(6);self.last_t=None
        self.latest_raw=None;self.last_live_at=None;self.inspection=None;self.pin_result=None;self.pin_pending={};self.last_report=None
        self.source_rate=0;self.source_wall_rate=0;self.pi_latest=-1;self.queue_ms=0;self.ended=False;self.adc_io_errors=0
        self.activity=None;self.activity_state={};self.adc_stats={};self.adc_missed=0;self.activity_block_until=-1;self.activity_block_reason=None;self._activity_code=None
        self.history_end=-1;self.history_start=0;self._history_ack_seq=-2;self._history_ack_at=0.;self.history_resumed=False
        self.root.mkdir(parents=True,exist_ok=True)
        folder=self.root/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'_'+meta['session'][:12]+'_'+uuid.uuid4().hex[:4])
        self.archive=Archive(folder,meta);self.archives.append(self.archive)
        self.logger=DSPLog(folder/'dsp.csv');self.status='warming';self.phase_pending=None
    def _reset_gap(self):
        if not self.processor:
            self.warm.clear()
            return
        p=self.processor
        for r in (p.resampler,p.raw_resampler):r.last=None;r.next_time=None
        p.resampler.gaps+=1;p.last_input_time=None;p.source_filter.reset()
        if self.engine.current:self.engine.current.issues.add('gap_in_attempt')
    def _feed(self,raw_rows,arrived):
        if not raw_rows:return
        fresh=[r for r in raw_rows if self.last_live_seq is None or r[0]>self.last_live_seq]
        if not fresh:return
        self.queue_ms=max(0,(time.monotonic()-arrived)*1000)
        if self.last_live_seq is not None and fresh[0][0]>self.last_live_seq+1:
            self.raw_live_missing+=fresh[0][0]-self.last_live_seq-1;self._reset_gap()
        self.last_live_seq=fresh[-1][0];self.latest_raw=tuple(fresh[-1]);self.last_live_at=time.monotonic()
        if self.processor and (self.status in ('warming','disconnected','stalled') or self.status.startswith('Mất kết nối')):self.status='running'
        self.raw.append([[r[0],r[1],np.nan if r[2] is None else r[2],r[3]] for r in fresh])
        if self.meta['source']!='replay':
            self.near_rail+=sum(r[3]<=.05 or r[3]>=self.meta['supply_v']-.05 for r in fresh)
            denom=adc_denominator(self.meta)
            self.saturated+=sum(r[2] in (-denom,denom-1) for r in fresh)
            if any(r[3]<=.05 or r[3]>=self.meta['supply_v']-.05 or r[2] in (-denom,denom-1) for r in fresh):
                self.activity_block_until=fresh[-1][1]/1e6+.5
                self.activity_block_reason='Điện áp/mã ADC chạm giới hạn; kiểm tra đầu vào và mạch'
        samples=[Sample(int(r[0]),r[1]/1e6,r[1]/1e6,r[1]/1e6,r[2],r[3],r[4] or None) for r in fresh]
        if not self.processor:
            self.warm.extend(samples)
            if len(self.warm)<21 or self.warm[-1].estimated_s-self.warm[0].estimated_s<self.warmup:return
            timing=measure_timing(self.warm);self.source_rate=timing['mean_hz']
            candidate=self.meta.get('original_source',self.meta['source'])
            model=candidate if candidate in ('ads1015','ads1115') else 'ads1115'
            cfg=Config(adc_model=model,adc_rate=int(self.meta['adc_rate_setting']) if model=='ads1015' else 860,
                       bias_v=self.meta['bias_v'],supply_v=self.meta['supply_v'],full_scale=self.meta['full_scale_v'],
                       lowcut_hz=self.lowcut,highcut_hz=self.highcut,dsp_rate=self.dsp_rate,notch_hz=self.notch)
            cfg.validate()
            resolved = resolve_dsp(cfg, timing)
            # Guarded four-wire capture uses host read timings. Keep the DSP
            # grid near the legacy 250 Hz profile so short read delays do not
            # repeatedly reset the filter. Raw ADC storage remains independent.
            if (self.mode == 'ads1015' and self.meta.get('acquisition_mode') in PACED_MODES
                    and self.dsp_rate is None and self.highcut is None and resolved['fs_hz'] > 250):
                cfg.dsp_rate = 250
                resolved = resolve_dsp(cfg, timing)
            self.processor=Processor(cfg,resolved,timing)
            lsb=1e-12 if self.meta.get('physical_signal') else self.meta['full_scale_v']/adc_denominator(self.meta)
            self.settings=dict(resolved,gap_limit_s=self.processor.gap_limit_s,supply_v=self.meta['supply_v'],lsb_v=lsb,lsb_source='numerical floor, public physical data without ADC' if self.meta.get('physical_signal') else 'selected ADC native resolution',adc_bits=self.meta.get('adc_bits',16),
                               adc_address=self.meta.get('address'),adc_channel=self.meta['channel'])
            self.archive.meta['dsp']=self.settings;self.archive.meta['timing']=timing
            self.archive.meta['source_antialias']=self.processor.source_filter.settings
            self.activity=LiveActivity(resolved['fs_hz'],self.settings['lsb_v'],self.meta['supply_v'],self.meta.get('physical_signal',False), notch_hz=resolved['notch_hz'])
            self.archive.meta['warnings']=[
                'Physical analog anti-alias protection is unverified; digital filtering cannot undo acquisition aliasing.',
                'Resampling does not create independent ADC conversions. Actual conversion time is estimated, not hardware timestamped.',
                'Research prototype; EMG/reference activity is not a recovery percentage or a bone healing assessment.']
            write_json(self.archive.path/'metadata.json',self.archive.meta)
            samples=self.warm;self.warm=[];self.status='running'
        # Split on sequence holes inside recorded CSV batches as well.
        cuts=[0]+[i for i in range(1,len(samples)) if samples[i].seq!=samples[i-1].seq+1]+[len(samples)]
        for a,b in zip(cuts,cuts[1:]):
            if a:self._reset_gap()
            rows=self.processor.feed(samples[a:b]);small=[r[:6] for r in rows]
            self.logger.append(small);self.dsp.append(small)
            if small:self.last_t=small[-1][0]
            calibrating=bool(self.engine.current and self.engine.current.kind=='rest')
            frame=dict(type='frame',session=self.meta['session'],source=self.meta['source'],settings=self.settings,
                       first_seq=self.dsp_seq,last_seq=self.dsp_seq+len(small)-1,rows=small,
                       stats=dict(queue_ms=self.queue_ms,near_rail=self.near_rail,adc_saturated=self.saturated,
                                  gaps=self.processor.resampler.gaps,drops=self.adc_missed))
            if self.activity:
                issue='Xử lý chậm hơn nguồn' if self.queue_ms>200 else self.activity_block_reason if small and small[-1][0]<self.activity_block_until else None
                self.activity_state=self.activity.ingest(small,self.engine.rest,calibrating,issue)
                if self.activity_state.get('code')!=self._activity_code:
                    self._activity_code=self.activity_state.get('code')
                    self.archive.event(dict(type='live_activity',t_s=self.last_t,state=self.activity_state,
                                            calibration_id=(self.engine.rest or {}).get('calibration_id')))
                current=self.engine.current
                if current and small and small[-1][0]>=current.gate_t:
                    if self.activity.mains_ratio>.70:current.issues.add('mains_interference')
                    if self.activity.flat:current.issues.add('flat_signal')
            before=self.engine.last_result;self.engine.ingest(frame);self.dsp_seq+=len(small)
            if self.engine.last_result is not before and self.engine.current is None:
                try:
                    self._phase('rest')
                except (ConnectionError,queue.Full):
                    pass  # The result is already recorded. A stale notification cannot stop capture.
    def _phase(self,kind,rid=None):
        if self.local_source:self.local_source.phase=kind;return
        if self.receiver:
            self.receiver.send(dict(type='phase',phase=kind,request_id=rid or uuid.uuid4().hex),
                               connection_id=self.connection_id)
    def _event(self,m,arrived):
        kind=m.get('type')
        if kind=='hello':
            self.connection_id=m.get('_connection_id')
            self._new_session(m['meta'])
        elif kind in ('samples','history'):
            triples=verify_message(m,self.meta['session'])
            denom=adc_denominator(self.meta);lsb=self.meta['full_scale_v']/denom
            if any(not -denom<=r[2]<denom for r in triples):raise ValueError('Raw ADC code exceeds selected ADC resolution')
            rows=[(s,t,q,q*lsb,'') for s,t,q in triples]
            self.archive.append(rows,block=True)
            if kind=='samples':
                self._adc_status(m.get('adc_stats',self.adc_stats))
                self._feed(rows,arrived)
                if self.receiver:
                    try:
                        self.receiver.send(dict(type='ack',seq=triples[-1][0]),
                                           connection_id=m.get('_connection_id'))
                    except (ConnectionError,queue.Full):
                        pass  # A delivery ACK is optional. Resume uses the committed raw prefix.
        elif kind=='resume':
            if m.get('session')!=self.meta['session']:raise ValueError('Resume session mismatch')
            self.history_end=integer(m.get('history_end'),-1,2**53-1,'history end')
            self.history_start=integer(m.get('history_start',0),0,2**53-1,'history start')
            self.history_resumed=True
            self.archive.event(m)
        elif kind=='connection':
            self.connection=m['state']
            if m['state']=='connected':
                self._history_ack_seq=-2;self._history_ack_at=0.;self.history_resumed=False
                self.link_error=None
        elif kind=='network_error':
            self.link_error=m['error']
            if self.connection=='connected':
                self.link_interruptions+=1
                if self.archive:self.archive.event(dict(m,observed_monotonic=time.monotonic()))
            self.connection='disconnected'
            self.status='Mất kết nối: '+m['error'];self.engine.stop('source_ended');self.phase_pending=None
            if m.get('fatal'):self.error=m['error'];self.stop.set()
        elif kind in ('i2c_read_recovered','i2c_read_failed'):
            self.archive.event(m)
        elif kind=='phase_ack':
            if self.phase_pending and m['request_id']==self.phase_pending['id']:
                if self.engine.current:
                    self.engine.current.paused=False;self.engine.current.gate_t=max(self.engine.current.gate_t,m['t_us']/1e6+.5)
                    self.engine.current.last_t=None
                self.phase_pending=None
            self.archive.event(m)
        elif kind=='pin':
            local=self.pin_pending.pop(m.get('request_id'),None)
            remote=m.get('sample')
            self.pin_result=dict(local=list(local) if local else None,remote=remote,
                                 remote_v=m.get('input_v'),match=bool(local and remote and list(local[:3])==remote and isinstance(m.get('input_v'),(int,float)) and math.isclose(local[3],m['input_v'],rel_tol=0,abs_tol=1e-12)),
                                 status='match' if local and remote and list(local[:3])==remote and isinstance(m.get('input_v'),(int,float)) and math.isclose(local[3],m['input_v'],rel_tol=0,abs_tol=1e-12) else 'missing' if not remote else 'mismatch')
        elif kind=='end':
            self.ended=True;self.status='ended';self.engine.stop('source_ended');self.phase_pending=None
            self._adc_status(m.get('adc_stats',{}))
            if m.get('error'):self.error=m['error']
        elif kind=='status':
            self.source_rate=m.get('measured_rate',self.source_rate);self.pi_latest=m.get('latest_seq',self.pi_latest)
            self.source_wall_rate=m.get('wall_rate',self.source_wall_rate)
            self._adc_status(m.get('adc_stats',{}))
            if m.get('error'):self.error=m['error']
    def _adc_status(self,stats):
        self.adc_stats=dict(stats)
        missed=int(stats.get('missed_conversions_estimate',0))
        io_errors=int(stats.get('i2c_read_errors',0))
        if missed>self.adc_missed or io_errors>self.adc_io_errors:
            self.activity_block_until=(self.last_t or 0)+.5
            self.activity_block_reason=('Pi báo lỗi đọc I²C' if io_errors>self.adc_io_errors
                                        else 'Nguồn báo bỏ lỡ chuyển đổi ADC')
            # Native RDY timestamps locate the discontinuity in the raw
            # stream. A cumulative status can be ahead of the live batch.
            # Keep the quality flag but let timed gaps reset DSP in place.
            if not self.meta or self.meta.get('acquisition_mode') != 'native-rdy':
                self._reset_gap()
            if self.engine.current:self.engine.current.issues.add('acquisition_drops')
        if stats.get('rdy_edges_above_spec'):
            self.activity_block_until=(self.last_t or 0)+.5
            self.activity_block_reason='GPIO nhận nhiều cạnh ALRT hơn tốc độ tối đa của ADC'
            if self.engine.current:self.engine.current.issues.add('acquisition_drops')
        self.adc_missed=missed
        self.adc_io_errors=io_errors
        if self.archive:self.archive.meta['adc_acquisition_stats']=self.adc_stats
    def _commands(self):
        while True:
            try:kind,args=self.commands.get_nowait()
            except queue.Empty:return
            try:
                if kind=='begin':
                    if self.stop.is_set() or self.ended:raise ValueError('Nguồn đã dừng; bắt đầu phiên mới để đo')
                    if not self.last_live_at or time.monotonic()-self.last_live_at>2:raise ValueError('Chờ tín hiệu mới trước khi đo')
                    self.engine.begin(args['phase'],args['seconds'],args['context'])
                    if self.receiver:
                        rid=uuid.uuid4().hex;self.engine.current.paused=True
                        self.phase_pending=dict(id=rid,deadline=time.monotonic()+2)
                        self._phase(args['phase'],rid)
                    else:self._phase(args['phase'])
                elif kind=='pause':
                    self.engine.pause();cur=self.engine.current
                    if cur:
                        if not cur.paused and self.receiver:
                            rid=uuid.uuid4().hex;cur.paused=True;self.phase_pending=dict(id=rid,deadline=time.monotonic()+2);self._phase(cur.kind,rid)
                        else:self._phase('rest' if cur.paused else cur.kind)
                elif kind=='stop_measure':self.engine.stop('user_stopped');self.phase_pending=None;self._phase('rest')
                elif kind=='context':
                    if self.engine.current:raise ValueError('Chờ kết thúc phép đo trước khi cập nhật')
                    if not self.engine.last_result:raise ValueError('Chưa có kết quả')
                    c=validate_context(args['context'])
                    for key in ('pain_before','pain_after','rom_deg','target_deg','note'):self.engine.last_result['context'][key]=c[key]
                elif kind=='save':
                    if self.engine.current:raise ValueError('Chờ kết thúc hoặc dừng phép đo rồi lưu')
                    self._save()
                elif kind=='compare':self.previous=load_comparison(args['path'])
                elif kind=='inspect':self._inspect(args['a'],args['b'],args.get('field','emg'),args.get('displayed'))
                elif kind=='pin':
                    local=self.archive.get(int(args['seq']))
                    if not local:raise ValueError('Laptop chưa có mẫu này')
                    if not self.receiver:
                        self.pin_result=dict(local=list(local),remote=None,match=False,status='local_only')
                    else:
                        rid=uuid.uuid4().hex;self.pin_pending[rid]=local
                        self.receiver.send(dict(type='pin',seq=int(args['seq']),request_id=rid),connection_id=self.connection_id)
                        self.pin_result=dict(local=list(local),remote=None,match=False,status='waiting')
            except Exception as exc:
                self.status='Thông báo: '+str(exc)
                if kind=='begin' and self.engine.current and self.phase_pending:
                    self.engine.stop('source_ended');self.phase_pending=None
            self._publish(True)
    def _ack_history(self):
        if not self.archive or not self.receiver or not self.receiver.connected or not self.history_resumed:return
        now=time.monotonic()
        if now-self._history_ack_at<.05:return
        seq=self.archive.contiguous
        if seq<=self._history_ack_seq:return
        try:self.receiver.send(dict(type='history_ack',seq=seq),connection_id=self.connection_id)
        except (ConnectionError,queue.Full):return
        self._history_ack_seq=seq;self._history_ack_at=now
    def _inspect(self,a,b,field,displayed=None):
        values=[]
        for i,t in enumerate((a,b)):
            raw=self.archive.nearest(round(t*1e6));dsp=np.asarray(displayed[i],dtype=float) if displayed and displayed[i] is not None else self.dsp.nearest(t)
            tolerance=2/(self.settings or {}).get('fs_hz',100)
            # A held viewport only contains its own visible samples. A cursor
            # outside it may still refer to a valid sample in the live ring.
            if dsp is not None and abs(dsp[0]-t)>tolerance:
                dsp=self.dsp.nearest(t)
            if field in ('raw','adc','ac'):
                valid=bool(raw and abs(raw[1]/1e6-t)<=tolerance)
                if field=='adc':
                    valid=valid and raw[2] is not None
                    value=raw[2] if valid else None
                else:
                    value=((raw[3]-self.meta['bias_v'])*1000 if field=='ac' or self.meta.get('physical_signal') else raw[3]) if valid else None
                sample_t=raw[1]/1e6 if valid else t
            else:
                valid=bool(dsp is not None and dsp[5] and abs(dsp[0]-t)<=tolerance)
                value=float(dsp[3 if field=='emg' else 4])*1000 if valid else None
                sample_t=float(dsp[0]) if valid else t
            values.append(dict(t=sample_t,y=value,raw=list(raw) if raw else None,valid=valid))
        self.inspection=dict(a=values[0],b=values[1],dt_ms=(values[1]['t']-values[0]['t'])*1000,
                             dy=values[1]['y']-values[0]['y'] if all(v['y'] is not None for v in values) else None,
                             unit='counts' if field=='adc' else 'V' if field=='raw' and not self.meta.get('physical_signal') else 'mV',field=field)
    def _save(self):
        if not self.engine.attempts:raise ValueError('Chưa có phép đo để lưu báo cáo; raw vẫn được ghi riêng')
        self.last_report=save_report(self.root/'results',self.engine,self.archive.path,self.previous)
        self.status='Đã lưu '+str(self.last_report)
    def _invalidate_recording(self):
        if self.engine.current:self.engine.stop('recording_error')
        for result in self.engine.attempts:
            result['quality_ok']=False
            result['quality_reasons']=sorted(set(result['quality_reasons'])|{'recording_error'})
        self.engine.rest=None;self.engine.reference=None
    def _finish_archive(self,reason='completed'):
        if self.engine.current:self.engine.stop('window_closed' if reason=='stopped' else 'source_ended')
        if self.logger:
            try:self.logger.close()
            except Exception as exc:self.error=self.error or str(exc)
            self.logger=None
        if self.archive:
            try:
                self.archive.meta['adc_acquisition_stats']=self.adc_stats
                self.archive.meta['last_live_activity']=self.activity_state
                write_json(self.archive.path/'metadata.json',self.archive.meta)
            except Exception as exc:self.error=self.error or 'Metadata write failed: '+str(exc)
            summary=self.archive.close('failed' if self.error else 'completed',self.error)
            if summary['status']=='failed':self.error=self.error or str(summary)
        if self.error:self._invalidate_recording()
        if self.engine.attempts:
            try:self._save()
            except Exception as exc:self.error=self.error or str(exc)
    def _run(self):
        try:
            if self.mode in ('pi_demo','ads1115','ads1015'):
                self.receiver=NetworkReceiver(self.host,self.port,'simulated' if self.mode=='pi_demo' else self.mode,self.push,self.resume,self.history_rate)
            elif self.mode=='demo':
                self.local_source=DemoADC()
                self._new_session(dict(source='simulated',origin='laptop',session=uuid.uuid4().hex,channel=0,
                                       full_scale_v=6.144,supply_v=5,bias_v=2.5,adc_rate_setting=325,timestamp='Synthetic uniform seq/rate; paced playback'))
            else:
                self.local_rows,meta=load_file(self.input_file);self._new_session(meta);self.file_wall=time.monotonic()
                if not self.file_realtime:
                    n=len(self.local_rows)+16;duration=self.local_rows[-1][1]/1e6+1
                    self.raw=Ring(4,time_col=1,time_scale=1e6,capacity=n,seconds=duration)
                    self.dsp=Ring(6,capacity=n,seconds=duration)
            while not self.stop.is_set() or not self.incoming.empty():
                self._commands()
                if self.phase_pending and time.monotonic()>self.phase_pending['deadline']:
                    if self.engine.current:self.engine.current.issues.add('phase_ack_timeout');self.engine.stop('phase_ack_timeout')
                    self.phase_pending=None;self.status='Pi chưa xác nhận pha đo; thử lại'
                if self.receiver:
                    try:arrived,m=self.incoming.get(timeout=.015);self._event(m,arrived)
                    except queue.Empty:pass
                elif not self.stop.is_set() and not self.ended:
                    if self.local_source:
                        sample=self.local_source.read();rows=[(sample.seq,round(sample.estimated_s*1e6),sample.raw,sample.volts,'')]
                    else:
                        end=self.file_index
                        elapsed=(time.monotonic()-self.file_wall)*1e6 if self.file_realtime else float('inf')
                        while end<len(self.local_rows) and self.local_rows[end][1]<=elapsed and end-self.file_index<64:end+=1
                        rows=self.local_rows[self.file_index:end];self.file_index=end
                        if end==len(self.local_rows):self.ended=True;self.status='ended'
                        if not rows:time.sleep(.005)
                    if rows:
                        self.archive.append(rows,block=self.mode=='file' and not self.file_realtime);self._feed(rows,time.monotonic())
                if self.receiver and self.last_live_at and time.monotonic()-self.last_live_at>1.5:
                    if self.status=='running':
                        self.status='stalled'
                    if self.engine.current:
                        self.engine.stop('stream_stalled');self.phase_pending=None
                if self.archive:self.archive.check()
                self._ack_history()
                if self.ended and self.incoming.empty():
                    self._finish_archive('completed');self.recording_done.set();self._publish(True)
                    # Keep result/plots accessible until the operator closes.
                    while not self.stop.wait(.02):self._commands();self._publish()
                    break
                self._publish()
        except BaseException as exc:
            self.error=f'{type(exc).__name__}: {exc}';self.status='failed';self._invalidate_recording();self._publish(True)
        finally:
            if self.receiver:self.receiver.close()
            if self.local_source:self.local_source.close()
            try:
                if self.logger:self._finish_archive('stopped')
            except Exception as exc:self.error=self.error or str(exc)
            self.status='failed' if self.error else 'stopped';self.recording_done.set();self._publish(True)
            while not self.service_stop.wait(.02):
                self._commands();self._publish()
