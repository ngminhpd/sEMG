"""Pi collector: stdlib+smbus2 only. No DSP, NumPy, Qt or plot rendering."""
import argparse
import errno
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import queue
import random
import signal
import socket
import sys
import threading
import time
import uuid

from emgpi.ads1115 import ADS1115, Sample, RANGES, RATES
from emgpi.ads1x15 import ACQUISITION_MODES, MODELS, NATIVE_MODES, PACED_MODES, configured_i2c_hz
from emgpi.native_ads1015 import RateWindows, open_adc
from .archive import Archive
from .protocol import PROTOCOL, Decoder, encode, sample_message, integer
from . import __version__


RETRYABLE_I2C = {getattr(errno, name) for name in
                 ('EIO', 'EREMOTEIO', 'ENXIO', 'EAGAIN', 'ETIMEDOUT', 'EBUSY')
                 if hasattr(errno, name)}
I2C_RETRY_DELAYS = (.025, .05, .10)


class DemoADC:
    def __init__(self, rate=325, full_scale=6.144, bias_v=2.5):
        self.rate,self.full_scale,self.bias_v=rate,full_scale,bias_v
        self.phase='rest';self.rng=random.Random(7);self.seq=0
        self.started=time.monotonic();self.next=self.started
    def read(self):
        self.next+=1/self.rate
        time.sleep(max(0,self.next-time.monotonic()))
        now=time.monotonic()
        if now-self.next>2/self.rate:self.next=now
        # Synthetic samples use their declared uniform model clock. Wall pacing
        # is separate and is not presented as a physical ADC conversion time.
        t=self.seq/self.rate
        active=self.phase=='reference' or (self.phase=='measure' and int(t/3)%2==1)
        amp=.025 if active else .0008
        v=self.bias_v+amp*(math.sin(2*math.pi*83*t)+.55*math.sin(2*math.pi*137*t))+.0003*math.sin(2*math.pi*50*t)+.01*math.sin(2*math.pi*3*t)+self.rng.gauss(0,.0003)
        raw=max(-32768,min(32767,round(v*32768/self.full_scale)))
        sample=Sample(self.seq,t,t,t,raw,raw*self.full_scale/32768)
        self.seq+=1
        return sample
    def close(self):pass


@dataclass
class SenderOptions:
    source:str='demo'
    bus:int=1
    address:int=0x48
    channel:int=0
    rate:int=None
    acquisition_mode:str='single'
    ready_line:int=None
    gpiochip:str='/dev/gpiochip0'
    demo_rate:float=325
    full_scale:float=6.144
    supply_v:float=5
    bias_v:float=2.5
    duration:float=None
    port:int=8766
    output:str='pi_data'
    quiet:bool=False
    display:str='table'

    def validate(self):
        if self.source not in ('demo','ads1115','ads1015'):raise ValueError('Source must be demo, ads1115 or ads1015')
        if self.display not in ('table','status'):raise ValueError('Display must be table or status')
        rates=MODELS.get(self.source,MODELS['ads1115'])[1]
        if self.rate is None:self.rate=max(rates)
        if self.rate not in rates or self.full_scale not in RANGES:raise ValueError('Invalid '+self.source+' rate/range')
        if self.acquisition_mode not in ACQUISITION_MODES:raise ValueError('Invalid acquisition mode')
        if self.acquisition_mode in ('fast-single', 'i2c-paced', *NATIVE_MODES) and self.source != 'ads1015':
            raise ValueError(f'{self.acquisition_mode} requires --source ads1015')
        if self.acquisition_mode in PACED_MODES and self.ready_line is not None:
            raise ValueError('Paced modes use only I2C, without --ready-line')
        if self.ready_line is not None and (isinstance(self.ready_line,bool) or not 0<=self.ready_line<=53):raise ValueError('Invalid RDY GPIO line')
        if self.source != 'demo' and self.acquisition_mode in ('continuous', 'native-rdy') and self.ready_line is None:
            raise ValueError('This acquisition mode requires isolated ALERT/RDY and --ready-line')
        if self.address not in range(0x48,0x4c) or self.channel not in range(4) or self.bus<0:raise ValueError('Invalid I2C configuration')
        for name in ('supply_v','bias_v','demo_rate'):
            value=getattr(self,name)
            if not math.isfinite(value) or value<=0:raise ValueError('Invalid '+name)
        if self.bias_v>=self.supply_v or not 300<=self.demo_rate<=3300:raise ValueError('Bias/source rate invalid')
        if self.duration is not None and (not math.isfinite(self.duration) or self.duration<=0):raise ValueError('Duration must be positive')
        if not 0<=self.port<=65535:raise ValueError('Invalid port')
        return self


class Sender:
    def __init__(self, options, adc_factory=None):
        self.options=options.validate();self.stop=threading.Event();self.finished=threading.Event()
        self.end_delivered=threading.Event();self.finished_at=None
        self.lock=threading.Lock();self.commands=queue.Queue(maxsize=32)
        self.events=deque(maxlen=256);self.event_id=0
        self.latest=None;self.sent=-1;self.ack=-1;self.pinned=None
        self.error=None;self.read_count=0;self.measured_rate=0;self.wall_rate=0
        self.adc_stats={}
        self.rate_windows = RateWindows() if options.acquisition_mode == 'native-rdy' else None
        self.i2c_read_errors=0;self.i2c_recovered_errors=0
        self.console_rows=0;self.console_error=None
        self.session=uuid.uuid4().hex
        bits=MODELS.get(options.source,MODELS['ads1115'])[0]
        self.i2c_clock = configured_i2c_hz(options.bus) if options.source != 'demo' else None
        self.meta=dict(protocol=PROTOCOL,session=self.session,source='simulated' if options.source=='demo' else options.source,
                       sender_version=__version__,history_flow='committed-v1',
                       origin='pi',created_utc=datetime.now(timezone.utc).isoformat(),channel=options.channel,
                       bus=options.bus,address=options.address,full_scale_v=options.full_scale,
                       i2c_configured_hz=self.i2c_clock,
                       supply_v=options.supply_v,bias_v=options.bias_v,
                       adc_rate_setting=options.demo_rate if options.source=='demo' else options.rate,
                       adc_bits=bits,adc_code_denominator=1 << (bits-1),
                       acquisition_mode=options.acquisition_mode,ready_line=options.ready_line,
                       timestamp=('Synthetic uniform seq/rate; wall cadence reported separately'
                                  if options.source == 'demo' else
                                  'Pi monotonic read midpoint, no RDY or conversion-event count'
                                  if options.acquisition_mode in PACED_MODES else
                                  'Pi monotonic RDY completion event; conversion aperture is not measured'
                                  if options.acquisition_mode in ('continuous', 'native-rdy') else
                                  'Pi monotonic relative; conversion midpoint estimate, microseconds'),
                       raw_unit='signed ADC code',storage='SQLite WAL synchronous=NORMAL; not power-loss guaranteed')
        self.directory=Path(options.output).resolve()/self.session
        self.archive=Archive(self.directory,self.meta)
        self.adc_factory=adc_factory
        self.listener=socket.socket();self.listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        try:
            self.listener.bind(('127.0.0.1',options.port));self.listener.listen(1);self.listener.settimeout(.2)
        except BaseException:
            self.archive.close('failed','Listener startup failed');raise
        self.port=self.listener.getsockname()[1]
        self.server_thread=threading.Thread(target=self._serve,name='raw-server',daemon=True)
        self.reader_thread=threading.Thread(target=self._read,name='adc-reader',daemon=True)

    def start(self):self.server_thread.start();self.reader_thread.start()

    def _event(self, event):
        with self.lock:
            self.event_id+=1;event=dict(event,event_id=self.event_id,session=self.session,protocol=PROTOCOL)
            self.events.append(event)
        self.archive.event(event)

    def _update_adc_stats(self, adc):
        stats = adc.stats() if hasattr(adc, 'stats') else {}
        self.adc_stats = stats
        self.i2c_read_errors = max(self.i2c_read_errors, stats.get('i2c_read_errors', 0))
        self.i2c_recovered_errors = max(self.i2c_recovered_errors, stats.get('i2c_recovered_errors', 0))
        self.adc_stats.update(i2c_read_errors=self.i2c_read_errors,
                              i2c_recovered_errors=self.i2c_recovered_errors)

    def _read_sample(self, adc):
        options = self.options
        if options.source == 'demo' or options.acquisition_mode in ('continuous', *NATIVE_MODES):
            return adc.read()
        attempts = 0
        last_error = None
        while not self.stop.is_set():
            try:
                sample = adc.read()
            except OSError as exc:
                if not isinstance(exc, TimeoutError) and exc.errno not in RETRYABLE_I2C:
                    raise
                last_error = str(exc)
                self.i2c_read_errors += 1
                self._update_adc_stats(adc)
                if attempts == len(I2C_RETRY_DELAYS):
                    self._event(dict(type='i2c_read_failed', failed_reads=attempts+1, error=str(exc)))
                    raise
                self.stop.wait(I2C_RETRY_DELAYS[attempts])
                attempts += 1
            else:
                if attempts:
                    self.i2c_recovered_errors += attempts
                    self._event(dict(type='i2c_read_recovered', failed_reads=attempts, seq=sample.seq,
                                     t_us=round(sample.estimated_s*1e6), error=last_error))
                return sample
        return None

    def _read(self):
        adc=None;batch=[];last_publish=time.monotonic();pending=[]
        try:
            o=self.options
            adc=self.adc_factory() if self.adc_factory else DemoADC(o.demo_rate,o.full_scale,o.bias_v) if o.source=='demo' else open_adc(o.source,o.bus,o.address,o.channel,o.rate,o.full_scale,o.acquisition_mode,o.ready_line,o.gpiochip)
            buffered = o.acquisition_mode in NATIVE_MODES and not self.adc_factory
            batch_target = 128 if buffered else max(8, min(128, round(o.rate*.02))) if o.rate>1000 else 8
            publish_interval = .045 if buffered else .025
            first_t=None;first_wall=None;previous_t=-1
            while not self.stop.is_set():
                while True:
                    try:command=self.commands.get_nowait()
                    except queue.Empty:break
                    if isinstance(adc,DemoADC):adc.phase=command['phase']
                    pending.append(command)
                sample=self._read_sample(adc)
                if sample is None:break
                t_us=round(sample.estimated_s*1e6)
                if t_us<=previous_t:raise ValueError('ADC timestamps not increasing')
                previous_t=t_us
                if self.rate_windows is not None:
                    self.rate_windows.observe(t_us)
                row=(sample.seq,t_us,sample.raw,sample.volts,'')
                self.read_count+=1
                if first_t is None:first_t=t_us;first_wall=time.monotonic()
                self.wall_rate=(self.read_count-1)/max(1e-9,time.monotonic()-first_wall)
                self.measured_rate=(self.read_count-1)*1e6/max(1,t_us-first_t)
                self.latest=row
                while pending and (not buffered or adc.t0 + sample.estimated_s >= pending[0]['received_at']):
                    command = pending.pop(0)
                    self._event(dict(type='phase_ack',request_id=command['request_id'],phase=command['phase'],seq=sample.seq,t_us=t_us))
                batch.append(row)
                if len(batch)>=batch_target or time.monotonic()-last_publish>=publish_interval:
                    self._update_adc_stats(adc)
                    self.archive.append(batch);batch=[];last_publish=time.monotonic()
                self.archive.check()
                # Include the conversion already read at the duration boundary.
                if o.duration is not None and sample.estimated_s>=o.duration:break
        except BaseException as exc:self.error=f'{type(exc).__name__}: {exc}'
        finally:
            try:
                if batch:self.archive.append(batch)
                self.archive.flush()
            except Exception as exc:self.error=self.error or str(exc)
            if adc:
                self._update_adc_stats(adc)
                try:adc.close()
                except Exception as exc:self.error=self.error or str(exc)
            self.finished_at=time.monotonic();self.finished.set()

    def _serve(self):
        try:
            while not self.end_delivered.is_set():
                # A collector stopping between disconnect and reconnect still
                # gives the laptop a short chance to drain raw and receive END.
                if self.finished.is_set() and time.monotonic()-self.finished_at>=1.5:break
                try:conn,_=self.listener.accept()
                except socket.timeout:
                    continue
                except OSError:break
                try:self._client(conn)
                except (OSError,ValueError,RuntimeError,queue.Full) as exc:
                    # Disconnects must not stop capture, but retain the reason
                    # in the independent journal for diagnosis.
                    try:self.archive.event(dict(type='client_disconnect',error=f'{type(exc).__name__}: {exc}'))
                    except RuntimeError:pass
                finally:conn.close()
        finally:
            try:self.listener.close()
            except OSError:pass

    def _client(self, conn):
        conn.settimeout(.5);conn.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
        def send(value):conn.sendall(encode(value))
        send(dict(type='hello',protocol=PROTOCOL,meta=self.meta))
        decoder=Decoder();deadline=time.monotonic()+5;subscribe=None;initial_commands=[]
        while subscribe is None:
            if time.monotonic()>deadline:raise TimeoutError('Subscribe timeout')
            data=conn.recv(65536)
            if not data:return
            for m in decoder.feed(data):
                if subscribe is None:
                    if m.get('type')!='subscribe':raise ValueError('Expected subscribe')
                    subscribe=m
                else:initial_commands.append(m)
        same=subscribe.get('session')==self.session
        after=integer(subscribe.get('after_seq',-1),-1,2**53-1,'resume sequence') if same else -1
        if after>self.archive.latest:after=-1
        window=subscribe.get('history_window')
        if window is not None:window=integer(window,128,8192,'history window')
        history_rate = subscribe.get('history_rate_sps')
        if history_rate is not None:
            history_rate = integer(history_rate, 512, 20000, 'history rate')
        committed=after;next_history=0.
        native = self.options.acquisition_mode in NATIVE_MODES
        live_batch = 256 if native else 64
        if native and history_rate is not None:
            history_rate = min(history_rate, 512)
        self.ack=-1;self.sent=-1
        recent=max(650,round(self.meta['adc_rate_setting']*2))
        live_start=max(after+1,self.archive.latest-recent+1)
        live_cursor=live_start-1;history_cursor=after;history_end=live_cursor
        send(dict(type='resume',protocol=PROTOCOL,session=self.session,live_start=live_start,history_start=after+1,history_end=history_end,history_window=window))
        reader=self.archive.reader();event_cursor=self.event_id;heartbeat=0
        last_command_at=time.monotonic()
        try:
            while True:
                # Read commands without ever delaying ADC ownership.
                conn.settimeout(.001)
                try:
                    data=conn.recv(65536)
                    if not data:return
                    commands=initial_commands+decoder.feed(data);initial_commands=[]
                except socket.timeout:commands=initial_commands;initial_commands=[]
                conn.settimeout(.5)
                if commands:
                    last_command_at=time.monotonic()
                elif window is not None and not self.finished.is_set() and time.monotonic()-last_command_at>6:
                    raise TimeoutError('Laptop đã ngừng xác nhận mẫu; giải phóng kết nối cũ.')
                for m in commands:
                    if m.get('session')!=self.session:raise ValueError('Command session mismatch')
                    kind=m.get('type')
                    if kind=='ack':self.ack=max(self.ack,integer(m.get('seq'),-1,self.archive.latest,'ACK'))
                    elif kind=='history_ack':
                        if window is None:raise ValueError('History flow control was not negotiated')
                        value=integer(m.get('seq'),-1,self.archive.latest,'committed history ACK')
                        committed=max(committed,min(value,history_end))
                    elif kind=='phase':
                        if m.get('phase') not in ('rest','reference','measure'):raise ValueError('Unknown phase')
                        rid=m.get('request_id')
                        if not isinstance(rid,str) or not 1<=len(rid)<=80:raise ValueError('Invalid request ID')
                        self.commands.put_nowait({'phase':m['phase'],'request_id':rid,'received_at':time.monotonic()})
                    elif kind=='pin':
                        seq=integer(m.get('seq'),0,2**53-1,'pin sequence');row=self.archive.get(seq,reader)
                        self.pinned=row
                        send(dict(type='pin',protocol=PROTOCOL,session=self.session,request_id=m.get('request_id'),sample=list(row[:3]) if row else None,input_v=row[3] if row else None))
                    else:raise ValueError('Unknown command')
                with self.lock:events=[e for e in self.events if e['event_id']>event_cursor]
                for event in events:send(event);event_cursor=event['event_id']
                # A SQLite reader may see rows immediately after commit,
                # before the writer publishes Archive.latest. Use the same
                # published boundary here and when validating acknowledgments.
                live_rows=self.archive.fetch(live_cursor,live_batch,upto=self.archive.latest,connection=reader)
                if live_rows:
                    message=sample_message(self.session,[list(r[:3]) for r in live_rows]);message['adc_stats']=self.adc_stats
                    send(message);live_cursor=live_rows[-1][0];self.sent=live_cursor
                live_pending = self.archive.latest - live_cursor
                if history_cursor<history_end and (not native or live_pending <= live_batch or self.finished.is_set()):
                    upto=min(history_end,committed+window) if window is not None else history_end
                    allowed=history_cursor<upto and (self.finished.is_set() or time.monotonic()>=next_history)
                    if allowed:
                        old=self.archive.fetch(history_cursor,128,upto=upto,connection=reader)
                        if old:
                            send(sample_message(self.session,[list(r[:3]) for r in old],True));history_cursor=old[-1][0]
                            if not self.finished.is_set() and (window is None or history_rate):
                                next_history=time.monotonic()+len(old)/(history_rate or 512)
                        else:history_cursor=upto
                if time.monotonic()-heartbeat>=1:
                    send(dict(type='status',protocol=PROTOCOL,session=self.session,latest_seq=self.archive.latest,
                              measured_rate=self.measured_rate,wall_rate=self.wall_rate,adc_stats=self.adc_stats,ack_seq=self.ack,error=self.error))
                    heartbeat=time.monotonic()
                if self.finished.is_set() and live_cursor>=self.archive.latest and history_cursor>=history_end:
                    send(dict(type='end',protocol=PROTOCOL,session=self.session,error=self.error,latest_seq=self.archive.latest,adc_stats=self.adc_stats))
                    # Keep the read half open for final received/committed ACKs.
                    # Closing with unread client commands can otherwise reset TCP
                    # and discard an END already sent alongside the last sample.
                    try:conn.shutdown(socket.SHUT_WR)
                    except OSError:break
                    deadline=time.monotonic()+.75;confirmed=False
                    while time.monotonic()<deadline:
                        conn.settimeout(.05)
                        try:tail=conn.recv(65536)
                        except socket.timeout:continue
                        except OSError:break
                        if not tail:
                            if window is None:confirmed=True  # legacy client
                            break
                        for message in decoder.feed(tail):
                            if message.get('session')==self.session and message.get('type')=='end_ack' and message.get('latest_seq')==self.archive.latest:confirmed=True
                        if confirmed:break
                    if confirmed:self.end_delivered.set()
                    break
                time.sleep(.015 if native and live_pending <= live_batch else .01)
        finally:reader.close()

    def console(self):
        if self.options.quiet:
            self.finished.wait();return
        if self.options.display=='status':
            self._status_console();return
        self._table_console()

    def _table_console(self):
        """Print every committed sample once, in batches, without owning ADC I/O.

        The raw journal buffers a slow terminal; the ADC thread never waits for
        stdout. Terminal rendering speed can still affect OS scheduling.
        """
        print(f'# EMG PI | {self.meta["source"]} | session={self.session}',flush=True)
        print('# One row per recorded sample. AC_mV = (input_v - bias_v)*1000; not a filtered signal.',flush=True)
        print('#    seq         t_us         t_s   dt_ms raw_adc       input_V       AC_mV',flush=True)
        cursor=-1;previous_t=None;last_status=time.monotonic();last_pin=None
        reader=self.archive.reader()
        try:
            while True:
                rows=self.archive.fetch(cursor,512,connection=reader)
                if rows:
                    lines=[]
                    for seq,t_us,raw,volts,label in rows:
                        interval='--' if previous_t is None else f'{(t_us-previous_t)/1000:.3f}'
                        lines.append(f'{seq:8d} {t_us:12d} {t_us/1e6:11.6f} {interval:>7} {raw:7d} {volts:13.9f} {(volts-self.options.bias_v)*1000:11.6f}')
                        previous_t=t_us
                    sys.stdout.write('\n'.join(lines)+'\n');sys.stdout.flush()
                    cursor=rows[-1][0];self.console_rows+=len(rows)
                if time.monotonic()-last_status>=1:
                    print(f'# read={self.read_count} journal={self.archive.count} table={self.console_rows} Fs(t)={self.measured_rate:.1f}/s wall={self.wall_rate:.1f}/s sent={self.sent} ACK(received)={self.ack} I2C errors={self.i2c_read_errors}',flush=True)
                    last_status=time.monotonic()
                if self.pinned and self.pinned[0]!=last_pin:
                    r=self.pinned;last_pin=r[0]
                    print(f'# PIN seq={r[0]} t_us={r[1]} ADC={r[2]} input_V={r[3]:.9f} (independent Pi journal)',flush=True)
                if self.finished.is_set() and cursor>=self.archive.latest:break
                self.archive.check()
                if not rows:self.finished.wait(.05)
        except (BrokenPipeError,OSError) as exc:
            self.console_error=f'{type(exc).__name__}: {exc}'
            # Losing the output pipe must not cancel acquisition.
            self.finished.wait()
        finally:reader.close()

    def _status_console(self):
        o=self.options;tty=sys.stdout.isatty();started=time.monotonic();last=0
        if tty and not o.quiet:print('\033[2J',end='')
        while not self.finished.wait(.2):
            if o.quiet:continue
            if not tty and time.monotonic()-last<1:continue
            last=time.monotonic();r=self.latest
            if not r:continue
            clock_label = f'{self.i2c_clock/1000:g} kHz (DT)' if self.i2c_clock else '-- (DT)'
            missed = ('n/a (no RDY)' if o.acquisition_mode in PACED_MODES
                      else self.adc_stats.get('missed_conversions_estimate',0))
            lines=[f'EMG PI | {self.meta["source"]} | session {self.session[:12]}',
                   f'RAW seq={r[0]}  t_us={r[1]}  ADC={r[2]}  V_ADC={r[3]:.6f} V',
                   f'Read={self.read_count}  committed={self.archive.count}  Fs(t)~{self.measured_rate:.1f}/s wall~{self.wall_rate:.1f}/s',
                   f'ADC={self.meta["adc_bits"]}-bit | setting={self.meta["adc_rate_setting"]}/s | mode={o.acquisition_mode} | I2C={clock_label} | transfer={self.adc_stats.get("paced_transfer","addressed")} | max dt={self.adc_stats.get("maximum_sample_interval_ms",0):.2f} ms | missed estimate={missed} | late rejected={self.adc_stats.get("late_read_discards",0)}',
                   f'Sent={self.sent}  laptop ACK(received)={self.ack}  I2C errors={self.i2c_read_errors} (recovered={self.i2c_recovered_errors})',
                   'Pinned (independent Pi journal): '+(f'seq={self.pinned[0]} t_us={self.pinned[1]} ADC={self.pinned[2]} V={self.pinned[3]:.6f}' if self.pinned else '--'),
                   f'Loopback port={self.port} | recording={self.directory}',
                   'Ctrl+C stops capture and exports raw.csv.']
            edge_rate = self.adc_stats.get('gpio_edge_rate_hz')
            if edge_rate is not None:
                warning = ' | ALRT edges above ADC specification' if self.adc_stats['rdy_edges_above_spec'] else ''
                lines.insert(4, f'ALRT falling edges ~{edge_rate:.1f}/s | early ignored={self.adc_stats["rdy_early_edges_ignored"]}{warning}')
            if tty:print('\033[H'+'\n'.join(line+'\033[K' for line in lines)+'\033[J',end='',flush=True)
            else:print(' | '.join(lines[1:6] if edge_rate is not None else lines[1:5]),flush=True)

    def close(self):
        natural=self.finished.is_set() and not self.stop.is_set()
        self.stop.set();self.reader_thread.join(5)
        if self.reader_thread.is_alive():self.error=self.error or 'ADC did not stop within 5 seconds'
        self.server_thread.join(2)
        try:self.listener.close()
        except OSError:pass
        result=self.archive.close('completed' if natural else 'interrupted',self.error)
        result.update(samples_read=self.read_count,numpy_loaded='numpy' in sys.modules,qt_loaded='PySide6' in sys.modules)
        result.update(measured_rate_hz=self.measured_rate,wall_rate_hz=self.wall_rate,adc_stats=self.adc_stats)
        if self.rate_windows is not None:
            result['throughput'] = self.rate_windows.summary(self.adc_stats)
        result.update(console_mode='quiet' if self.options.quiet else self.options.display,console_rows=self.console_rows,console_error=self.console_error)
        result['end_delivered']=self.end_delivered.is_set()
        from .archive import write_json
        write_json(self.directory/'summary.json',result)
        return result


def main(argv=None):
    p=argparse.ArgumentParser(description='Pi raw ADS1015/ADS1115 sender; use an SSH tunnel to localhost port 8766')
    p.add_argument('--source',choices=['demo','ads1115','ads1015'],default='demo')
    p.add_argument('--check',action='store_true',help='Check the selected ADC; no demo fallback')
    p.add_argument('--bus',type=int,default=1);p.add_argument('--address',type=lambda s:int(s,0),default=0x48)
    p.add_argument('--channel',type=int,default=0);p.add_argument('--rate',type=int)
    p.add_argument('--acquisition-mode',choices=ACQUISITION_MODES,default='single')
    p.add_argument('--ready-line',type=int,help='BCM GPIO line for isolated Pi-side ALERT/RDY; NEVER connect the 5V analog side directly')
    p.add_argument('--gpiochip',default='/dev/gpiochip0')
    p.add_argument('--demo-rate',type=float,default=325);p.add_argument('--full-scale',type=float,default=6.144)
    p.add_argument('--supply-v',type=float,default=5);p.add_argument('--bias-v',type=float,default=2.5)
    p.add_argument('--duration',type=float);p.add_argument('--port',type=int,default=8766)
    p.add_argument('--output',default='pi_data');p.add_argument('--quiet',action='store_true')
    p.add_argument('--display', choices=['table', 'status'],
                   help='Append every raw row or show compact status (native modes by default)')
    args=vars(p.parse_args(argv));check=args.pop('check')
    if args['display'] is None:
        args['display'] = 'status' if args['acquisition_mode'] in NATIVE_MODES else 'table'
    sender=None
    try:
        options=SenderOptions(**args).validate()
        if check:
            if options.source=='demo':raise ValueError('--check needs --source ads1015 or --source ads1115; no automatic chip identification')
            adc=open_adc(options.source,options.bus,options.address,options.channel,options.rate,options.full_scale,options.acquisition_mode,options.ready_line,options.gpiochip)
            try:
                cfg=adc.read_config();readings=[adc.read() for _ in range(10)]
                print(json.dumps({'responds_to_selected_protocol':True,'selected_model':options.source,'adc_bits':adc.bits,'raw_adc':readings[-1].raw,'config_hex':hex(cfg),'channel':options.channel,'input_v':readings[-1].volts,'samples':len(readings),'i2c_configured_hz':adc.configured_i2c_hz,'note':'No unique chip-ID register; low-bit check can reject some wrong models, not prove IC identity'},indent=2));return 0
            finally:adc.close()
        sender=Sender(options);sender.start()
        print('READY '+json.dumps({'port':sender.port,'session':sender.session,
                                  'directory':str(sender.directory),'mode':options.acquisition_mode,
                                  'i2c_configured_hz':sender.i2c_clock}),flush=True)
        for sig in (signal.SIGINT,signal.SIGTERM):signal.signal(sig,lambda a,b:sender.stop.set())
        sender.console()
        summary=sender.close();print('SAVED '+json.dumps(summary),flush=True)
        return 2 if summary['status']=='failed' else 0
    except KeyboardInterrupt:
        if sender:sender.close()
        return 0
    except Exception as exc:
        print('ERROR: '+str(exc),file=sys.stderr)
        if sender:
            try:sender.close()
            except Exception:pass
        return 2

if __name__=='__main__':raise SystemExit(main())
