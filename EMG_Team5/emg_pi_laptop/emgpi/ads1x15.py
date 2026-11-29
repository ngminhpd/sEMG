"""Native-code ADS1015/ADS1115 acquisition. No NumPy or GUI on the Pi.

Single-shot explicitly starts and completes each conversion. Continuous mode
offers a conversion-ready GPIO path and a separate guarded register-reading
mode for ADS1015. Linux is not a real-time operating system.
"""
from dataclasses import dataclass
from datetime import timedelta
import errno
from pathlib import Path
import time

from .ads1115 import ADS1115, RANGES, RATES, Sample

ADS1015_RATES = {128: 0, 250: 1, 490: 2, 920: 3, 1600: 4, 2400: 5, 3300: 6}
MODELS = {'ads1115': (16, RATES), 'ads1015': (12, ADS1015_RATES)}
PYTHON_ACQUISITION_MODES = ('single', 'fast-single', 'continuous', 'i2c-paced')
NATIVE_MODES = ('native-rdy', 'native-paced')
PACED_MODES = ('i2c-paced', 'native-paced')
ACQUISITION_MODES = PYTHON_ACQUISITION_MODES + NATIVE_MODES


def configured_i2c_hz(bus, sysfs=Path('/sys')):
    for folder in ('bus/i2c/devices', 'class/i2c-adapter'):
        try:
            data = (sysfs/folder/f'i2c-{bus}'/'of_node'/'clock-frequency').read_bytes()
            if len(data) == 4:
                return int.from_bytes(data, 'big') or None
        except OSError:
            continue
    return None


@dataclass(frozen=True)
class ReadyEvent:
    monotonic_s: float
    sequence: int = None


class GPIOReady:
    """libgpiod v1/v2 falling edges, CLOCK_MONOTONIC, latest queued event.

    BCM GPIO number is a gpiochip line offset on Pi 3B+. The isolated Pi-side
    output must be 3.3 V logic. No internal pull-up replaces an isolator.
    """
    def __init__(self, chip='/dev/gpiochip0', line=17):
        try:
            import gpiod
        except ImportError as exc:
            raise RuntimeError('Continuous mode needs python3-libgpiod and an isolated ALERT/RDY wire') from exc
        self.v2 = hasattr(gpiod, 'request_lines')
        self.line_number = line
        if self.v2:
            from gpiod.line import Direction, Edge, Clock
            settings = gpiod.LineSettings(direction=Direction.INPUT,
                                         edge_detection=Edge.FALLING,
                                         event_clock=Clock.MONOTONIC)
            self.request = gpiod.request_lines(chip, consumer='emg-adc-ready',
                                              config={line: settings}, event_buffer_size=1024)
        else:
            self.chip = gpiod.Chip(chip)
            self.line = self.chip.get_line(line)
            self.line.request(consumer='emg-adc-ready', type=gpiod.LINE_REQ_EV_FALLING_EDGE)

    def wait_latest(self, timeout):
        if self.v2:
            if not self.request.wait_edge_events(timeout=timedelta(seconds=timeout)):
                raise TimeoutError('No ALERT/RDY edges: check isolated RDY wiring and ADC power')
            events = self.request.read_edge_events(max_events=1024)
            # Drain queued edges, without waiting for an additional conversion.
            for _ in range(8):
                if not self.request.wait_edge_events(timeout=timedelta(0)):
                    break
                events.extend(self.request.read_edge_events(max_events=1024))
            e = events[-1]
            return ReadyEvent(e.timestamp_ns / 1e9, e.line_seqno)
        sec = int(timeout)
        nsec = int((timeout-sec)*1e9)
        if not self.line.event_wait(sec=sec, nsec=nsec):
            raise TimeoutError('No ALERT/RDY edges: check isolated RDY wiring and ADC power')
        e = self.line.event_read()
        for _ in range(1024):
            if not self.line.event_wait(sec=0, nsec=0):
                break
            e = self.line.event_read()
        return ReadyEvent(e.sec + e.nsec / 1e9)

    def close(self):
        if self.v2:
            self.request.release()
        else:
            self.line.release()
            self.chip.close()


class ADS1x15(ADS1115):
    def __init__(self, model='ads1015', bus=1, address=0x48, channel=0, rate=None,
                 full_scale=6.144, mode='single', ready_line=None,
                 gpiochip='/dev/gpiochip0', transport=None, ready=None,
                 clock=time.monotonic, sleep=time.sleep):
        if model not in MODELS:
            raise ValueError('ADC model must be ads1015 or ads1115')
        self.model = model
        self.bits, rates = MODELS[model]
        self.rate = rate if rate is not None else max(rates)
        if channel not in range(4) or self.rate not in rates or full_scale not in RANGES:
            raise ValueError('Unsupported '+model+' channel, rate or range')
        if mode not in PYTHON_ACQUISITION_MODES:
            raise ValueError('Unsupported acquisition mode')
        if mode in ('fast-single', 'i2c-paced') and model != 'ads1015':
            raise ValueError(f'{mode} requires ADS1015')
        if mode == 'i2c-paced' and (ready is not None or ready_line is not None):
            raise ValueError('i2c-paced uses only I2C and cannot take --ready-line')
        if mode == 'continuous' and ready is None and ready_line is None:
            raise ValueError('Continuous mode requires --ready-line and an isolated ALERT/RDY signal; no timed duplicate reads')
        self.bus, self.address, self.full_scale = bus, address, full_scale
        self.clock, self.sleep, self.mode = clock, sleep, mode
        self.denominator = 1 << (self.bits-1)
        self.word = ((4+channel) << 12) | (RANGES[full_scale] << 9) | (rates[self.rate] << 5)
        if mode in ('single', 'fast-single'):
            self.word |= 0x8103
        elif mode == 'i2c-paced':
            self.word |= 0x0003  # Disable the comparator when no RDY line is connected.
        self.ready = None
        self.io = transport
        self.seq = 0
        self.last_event = None
        self.last_returned_event = None
        self.period = 1/self.rate
        self.poll_delay = .75/self.rate
        self.first_poll_hits = 0
        # TI specifies +/-10% conversion rate. Leave slightly more than a
        # worst-case period between this read's end and the next read's start.
        self.read_guard = 1.2/self.rate
        self.next_read_at = None
        self.conversion_msg = None
        self.previous_sample_time = None
        self.configured_i2c_hz = configured_i2c_hz(bus)
        self.t0 = self.clock()
        self.last_config_check = self.t0
        self._stats = dict(samples_returned=0, missed_conversions_estimate=0,
                           late_read_discards=0, ready_sequence_gaps=0,
                           startup_ready_discards=0,
                           ready_events_observed=0, maximum_read_ms=0.,
                           maximum_sample_interval_ms=0.,
                           count_note='Missed-conversion estimate is separate from recorded seq; no ADC FIFO or hardware validation')
        try:
            if self.io is None:
                from smbus2 import SMBus
                self.io = SMBus(bus)
            # A prior process may have left continuous conversion running.
            # Enter single-shot idle (OS=0), let the old conversion finish,
            # then start the selected channel/rate with an empty GPIO queue.
            self._write_register(1, (self.word & 0x7fff) | 0x0103)
            idle_deadline=self.clock()+.3
            while not self._read(1)&0x8000:
                if self.clock()>=idle_deadline:
                    raise TimeoutError('ADC could not enter idle before acquisition')
                self.sleep(.00015)
            if mode == 'continuous':
                self.ready = ready if ready is not None else GPIOReady(gpiochip, ready_line)
                self._write_register(2, 0x0000)
                self._write_register(3, 0x8000)
                self._write_register(1, self.word)
                self.conversion_started_at=self.clock()
            elif mode == 'i2c-paced':
                self._write_register(1, self.word)
                self.last_config_check = self.clock()
                self.next_read_at = self.last_config_check + 2*self.read_guard
                self._stats.pop('missed_conversions_estimate')
                if getattr(self.io, 'funcs', 0) & 0x01:  # I2C_FUNC_I2C
                    from smbus2 import i2c_msg
                    self.conversion_msg = i2c_msg.read(self.address, 2)
                    self._select_conversion_register()
                self._stats.update(
                    conversion_counting='no_rdy',
                    paced_transfer='direct' if self.conversion_msg is not None else 'addressed',
                    read_guard_us=round(self.read_guard*1e6, 2),
                    count_note='Guarded reads of the newest available conversion. Exact missed conversions require RDY.')
        except BaseException:
            self.close()
            raise

    def _write_register(self, register, value):
        try:
            self.io.write_i2c_block_data(self.address, register, [value >> 8, value & 255])
        except OSError as exc:
            raise OSError(exc.errno, f'I2C write bus={self.bus} address=0x{self.address:02x} register=0x{register:02x}: {exc}') from exc

    def _decode(self, word):
        if self.bits == 12 and word & 15:
            raise IOError('ADS1015 reserved low bits are nonzero: verify actual IC (possibly ADS1115); no silent reinterpretation')
        signed = word-65536 if word & 32768 else word
        raw = signed >> (16-self.bits)
        return raw, raw*self.full_scale/self.denominator

    def _sample(self, raw_word, start, end, estimated):
        raw, volts = self._decode(raw_word)
        s = Sample(self.seq, start-self.t0, end-self.t0, estimated-self.t0, raw, volts)
        self.seq += 1
        if self.previous_sample_time is not None:
            interval_ms = (estimated-self.previous_sample_time)*1000
            self._stats['maximum_sample_interval_ms'] = max(self._stats['maximum_sample_interval_ms'], interval_ms)
        self.previous_sample_time = estimated
        self._stats['samples_returned'] = self.seq
        return s

    def _wait_until(self, target):
        # Keep the short paced-read interval independent of Linux sleep
        # wake-up jitter. Limit spinning to 400 us on this opt-in path.
        # Injected clocks use their supplied sleep function.
        left = target-self.clock()
        if self.clock is not time.monotonic or self.sleep is not time.sleep:
            if left > 0:
                self.sleep(left)
            return
        spin_time = .0004 if self.mode == 'i2c-paced' else .00008
        if left > spin_time:
            self.sleep(left-spin_time)
        while self.clock() < target:
            pass

    def _select_conversion_register(self):
        if self.conversion_msg is not None:
            try:
                self.io.write_byte(self.address, 0)
            except OSError as exc:
                raise OSError(exc.errno, f'I2C select conversion register at 0x{self.address:02x}: {exc}') from exc

    def _paced_word(self):
        if self.conversion_msg is not None:
            try:
                self.io.i2c_rdwr(self.conversion_msg)
            except OSError as exc:
                if exc.errno not in (errno.ENOTTY, errno.EOPNOTSUPP):
                    raise OSError(exc.errno, f'I2C direct read at 0x{self.address:02x}: {exc}') from exc
                self.conversion_msg = None
                self._stats['paced_transfer'] = 'addressed'
            else:
                return int.from_bytes(bytes(self.conversion_msg), 'big')
        return self._read(0)

    def _read_paced(self):
        if self.clock()-self.last_config_check >= 1:
            if self._read(1) & 0x7fff != self.word & 0x7fff:
                raise IOError('ADC continuous config changed: another process may be using it')
            self._select_conversion_register()
            self.last_config_check = self.clock()
        self._wait_until(self.next_read_at)
        start = self.clock()
        word = self._paced_word()
        end = self.clock()
        # Set the next deadline from the actual end, with no catch-up burst.
        self.next_read_at = end + self.read_guard
        self._stats['maximum_read_ms'] = max(self._stats['maximum_read_ms'], (end-start)*1000)
        return self._sample(word, start, end, (start+end)/2)

    def read(self):
        if self.mode == 'i2c-paced':
            return self._read_paced()
        if self.mode in ('single', 'fast-single'):
            self._write_register(1, self.word)
            start = self.clock()
            fast = self.mode == 'fast-single'
            if fast:
                self._wait_until(start+self.poll_delay)
            else:
                self.sleep(self.poll_delay)
            first_poll = True
            deadline = start + max(.05, 5/self.rate)
            while True:
                status = self._read(1)
                if status & 0x7fff != self.word & 0x7fff:
                    raise IOError('ADC config changed: another process may be using it')
                if status & 0x8000:
                    break
                if self.clock() >= deadline:
                    raise TimeoutError('ADC conversion timed out')
                first_poll = False
                self.sleep(min(.0001, .1/self.rate))
            if fast:
                if not first_poll:
                    self.first_poll_hits = 0
                    self.poll_delay = min(self.period, self.poll_delay+.00003)
                else:
                    self.first_poll_hits += 1
                    if self.first_poll_hits == 16:
                        self.first_poll_hits = 0
                        self.poll_delay = max(0.0, self.poll_delay-.00001)
            word = self._read(0)
            end = self.clock()
            return self._sample(word, start, end, (start+end)/2)
        deadline = self.clock() + max(.5, 5/self.rate)
        while self.clock() < deadline:
            if self.clock()-self.last_config_check>=1:
                status=self._read(1)
                if status & 0x7fff != self.word & 0x7fff:
                    raise IOError('ADC continuous config changed: another process may be using it')
                self.last_config_check=self.clock()
            e = self.ready.wait_latest(max(.05, 4/self.rate))
            if e.monotonic_s<self.conversion_started_at:
                self._stats['startup_ready_discards']+=1
                continue
            if self.last_event and e.monotonic_s <= self.last_event.monotonic_s:
                raise IOError('RDY timestamps not increasing; duplicate/invalid GPIO event')
            if e.monotonic_s < self.t0 or e.monotonic_s > self.clock()+.00001:
                raise IOError('RDY clock must be CLOCK_MONOTONIC')
            self._stats['ready_events_observed'] += 1
            if self.last_event:
                delta = e.monotonic_s-self.last_event.monotonic_s
                if .7/self.rate <= delta <= 1.3/self.rate:
                    self.period = .95*self.period + .05*delta
            self.last_event = e
            start = self.clock()
            if start-e.monotonic_s > .65*self.period:
                self._stats['late_read_discards'] += 1
                continue
            word = self._read(0)
            end = self.clock()
            self._stats['maximum_read_ms'] = max(self._stats['maximum_read_ms'], (end-start)*1000)
            # Reject ambiguous reads spanning the next nominal conversion. This
            # is conservative, not proof of hard real-time sampling on Linux.
            if end-e.monotonic_s >= .9*self.period:
                self._stats['late_read_discards'] += 1
                continue
            if self.last_returned_event:
                prev = self.last_returned_event
                timed = max(0, round((e.monotonic_s-prev.monotonic_s)/self.period)-1)
                numbered = max(0, e.sequence-prev.sequence-1) if e.sequence is not None and prev.sequence is not None else 0
                self._stats['ready_sequence_gaps'] += numbered
                self._stats['missed_conversions_estimate'] += max(timed, numbered)
            elif e.sequence is not None:
                self._stats['missed_conversions_estimate'] += max(0, e.sequence-1-self._stats['startup_ready_discards'])
            self.last_returned_event = e
            return self._sample(word, start, end, e.monotonic_s)
        raise TimeoutError('Cannot read a fresh conversion within its RDY interval; check I2C speed/CPU load, or lower ADC rate')

    def stats(self):
        return dict(self._stats, model=self.model, adc_bits=self.bits,
                    rate_setting=self.rate, acquisition_mode=self.mode,
                    learned_period_us=self.period*1e6, i2c_configured_hz=self.configured_i2c_hz)

    def close(self):
        if self.io is not None:
            if self.mode in ('continuous', 'i2c-paced'):
                try:
                    self._write_register(1, self.word | 0x0103)
                except Exception:
                    pass
            try:
                self.io.close()
            finally:
                self.io = None
        if self.ready is not None:
            self.ready.close()
            self.ready = None
