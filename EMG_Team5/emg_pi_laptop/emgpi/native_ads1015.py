"""Independent native ADS1015 sampler for GPIO RDY or guarded I2C."""
import errno
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time

from .ads1115 import RANGES, Sample
from .ads1x15 import ADS1015_RATES, MODELS, NATIVE_MODES, configured_i2c_hz, ADS1x15

# The helper writes this format only, in bounded binary bursts.
_NATIVE_RECORD = struct.Struct('<QQQIIIIIH2x')


class RateWindows:
    """Streaming count of accepted reads in complete seconds of sample time."""
    def __init__(self):
        self.next_boundary_us = None
        self.samples = self.seconds = self.above_target = 0
        self.minimum = None

    def observe(self, t_us):
        if self.next_boundary_us is None:
            self.next_boundary_us = t_us + 1_000_000
        elif t_us >= self.next_boundary_us:
            elapsed_windows = 1 + (t_us - self.next_boundary_us) // 1_000_000
            self.seconds += elapsed_windows
            self.above_target += self.samples > 3000
            count = 0 if elapsed_windows > 1 else self.samples
            self.minimum = count if self.minimum is None else min(count, self.minimum)
            self.next_boundary_us += elapsed_windows * 1_000_000
            self.samples = 0
        self.samples += 1

    def summary(self, stats):
        loss = any(stats.get(key, 0) for key in (
            'missed_conversions_estimate', 'late_read_discards', 'i2c_read_errors',
            'rdy_edges_above_spec'))
        return dict(full_seconds_checked=self.seconds,
                    minimum_full_second_samples=self.minimum,
                    full_seconds_above_3000=self.above_target,
                    above_3000_in_every_full_second_with_no_detected_loss=(
                        self.minimum is not None and self.minimum > 3000 and not loss))


def native_binary():
    source = Path(__file__).with_name('native') / 'ads1015_rdy.c'
    directory = source.parents[2] / '.native'
    destination = directory / 'ads1015_native'
    if destination.is_file() and destination.stat().st_mtime_ns >= source.stat().st_mtime_ns:
        return destination
    directory.mkdir(exist_ok=True)
    fd, name = tempfile.mkstemp(dir=directory)
    os.close(fd)
    temp = Path(name)
    try:
        try:
            subprocess.run(
                ['cc', '-std=c11', '-O3', '-Wall', '-Wextra', str(source), '-o', str(temp)],
                check=True, capture_output=True, text=True,
            )
        except FileNotFoundError as exc:
            raise RuntimeError('Install sudo apt install gcc libc6-dev linux-libc-dev on the Pi') from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f'Cannot build native ADS1015 sampler: {exc.stderr.strip()}') from exc
        temp.chmod(0o755)
        os.replace(temp, destination)
        return destination
    finally:
        temp.unlink(missing_ok=True)


class NativeADS1015:
    def __init__(self, bus, address, channel, rate, full_scale, ready_line, gpiochip,
                 mode='native-rdy'):
        if sys.platform != 'linux' or sys.byteorder != 'little':
            raise ValueError('Native ADS1015 requires Raspberry Pi Linux')
        if (mode not in NATIVE_MODES or bus < 0 or not 0x48 <= address <= 0x4b
                or channel not in range(4) or rate not in ADS1015_RATES or full_scale not in RANGES):
            raise ValueError('Invalid native ADS1015 configuration')
        self.mode = mode
        self.paced = mode == 'native-paced'
        if self.paced and ready_line is not None:
            raise ValueError('native-paced uses only I2C')
        if not self.paced and (ready_line is None or not 0 <= ready_line <= 53):
            raise ValueError('native-rdy needs an isolated --ready-line')
        self.read_guard_ns = 1_200_000_000 // rate if self.paced else None
        self.previous_finish_ns = None
        self.bits, self.rate, self.full_scale = 12, rate, full_scale
        self.configured_i2c_hz = configured_i2c_hz(bus)
        self.period_ns = 1e9 / rate
        self.previous_edge = None
        self.first_edge_ns = None
        self.gpio_edges = self.early_edges = 0
        self.seq = 0
        self.missed = self.sequence_gaps = self.late = self.errors = self.recovered = 0
        self.max_interval_ms = self.max_read_ms = 0.
        self.config = ((4 + channel) << 12) | (RANGES[full_scale] << 9) | (ADS1015_RATES[rate] << 5)
        if self.paced:
            self.config |= 3  # Continuous conversion, comparator disabled.
        executable = native_binary()
        self.t0_ns = time.monotonic_ns()
        self.t0 = self.t0_ns / 1e9
        self.process = subprocess.Popen(
            [executable, f'/dev/i2c-{bus}', hex(address), gpiochip,
             'none' if self.paced else str(ready_line), str(rate), hex(self.config)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )

    def read_config(self):
        # The helper verifies the actual register before it emits any samples.
        return self.config

    def read(self):
        packet = self.process.stdout.read(_NATIVE_RECORD.size)
        if len(packet) != _NATIVE_RECORD.size:
            error = self.process.stderr.read().decode('utf-8', 'replace').strip()
            status = self.process.wait()
            if packet:
                raise OSError('Incomplete native ADS1015 sample')
            raise OSError(error or f'Native ADS1015 reader stopped (exit {status})')

        ready, start, finish, gpio_seq, late, errors, recovered, early_edges, word = _NATIVE_RECORD.unpack(packet)
        if self.paced:
            timing_ok = self.t0_ns <= start <= ready <= finish and not (gpio_seq or late or early_edges)
            if self.previous_finish_ns is not None:
                timing_ok = timing_ok and start - self.previous_finish_ns >= self.read_guard_ns
        else:
            timing_ok = self.t0_ns <= ready <= start <= finish
        if not timing_ok or word & 15:
            raise OSError(errno.EPROTO, 'Invalid native ADS1015 timestamp, read window or raw word')
        if self.previous_edge is not None:
            previous_ns, previous_seq = self.previous_edge
            interval = ready - previous_ns
            if interval <= 0:
                raise OSError(errno.EPROTO, 'Native ADS1015 sample timestamps not increasing')
            self.max_interval_ms = max(self.max_interval_ms, interval / 1e6)
            if not self.paced:
                edges = (gpio_seq - previous_seq) & 0xFFFFFFFF
                if not 0 < edges < 0x80000000:
                    raise OSError(errno.EPROTO, 'Native ADS1015 RDY events not increasing')
                # GPIO can see electrical noise. Do not count extra edges as conversions.
                self.gpio_edges += edges
                self.missed += max(0, round(interval / self.period_ns) - 1)
                self.sequence_gaps += edges - 1
                if edges == 1 and .85e9 / self.rate <= interval <= 1.2e9 / self.rate:
                    self.period_ns += .025 * (interval - self.period_ns)
        elif not self.paced:
            self.first_edge_ns = ready
            self.gpio_edges = 1
        self.previous_finish_ns = finish
        self.previous_edge = ready, gpio_seq
        self.early_edges = early_edges
        self.late, self.errors, self.recovered = late, errors, recovered
        self.max_read_ms = max(self.max_read_ms, (finish - start) / 1e6)
        raw = (word - 65536 if word & 32768 else word) >> 4
        s = Sample(self.seq, (start-self.t0_ns)/1e9, (finish-self.t0_ns)/1e9,
                   (ready-self.t0_ns)/1e9, raw, raw*self.full_scale/2048)
        self.seq += 1
        return s

    def stats(self):
        stats = dict(model='ads1015', adc_bits=self.bits, rate_setting=self.rate,
                     acquisition_mode=self.mode, paced_transfer='native-direct',
                     i2c_configured_hz=self.configured_i2c_hz, samples_returned=self.seq,
                     i2c_read_errors=self.errors, i2c_recovered_errors=self.recovered,
                     maximum_read_ms=self.max_read_ms, maximum_sample_interval_ms=self.max_interval_ms)
        if self.paced:
            stats.update(conversion_counting='no_rdy', read_guard_us=self.read_guard_ns/1000,
                         count_note='Guarded native I2C reads. Conversion counts require RDY.')
            return stats
        elapsed = (self.previous_edge[0] - self.first_edge_ns) / 1e9 if self.previous_edge else 0
        edge_rate = (self.gpio_edges - 1) / elapsed if elapsed else None
        stats.update(learned_period_us=self.period_ns/1000, missed_conversions_estimate=self.missed,
                     late_read_discards=self.late, ready_sequence_gaps=self.sequence_gaps,
                     gpio_falling_edges=self.gpio_edges, gpio_edge_rate_hz=edge_rate,
                     rdy_early_edges_ignored=self.early_edges,
                     rdy_edges_above_spec=elapsed >= 1 and edge_rate > self.rate * 1.10 + 20,
                     count_note=('Missed conversions estimated from accepted timestamp intervals. GPIO counts '
                                 'include excess edges and cannot establish the number of conversions.'))
        return stats

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            except ProcessLookupError:
                self.process.wait()
        self.process.stdout.close()
        self.process.stderr.close()


def open_adc(model, bus, address, channel, rate, full_scale, mode, ready_line, gpiochip):
    if mode in NATIVE_MODES:
        if model != 'ads1015':
            raise ValueError(f'{mode} requires ADS1015')
        return NativeADS1015(bus, address, channel, rate or max(MODELS[model][1]),
                             full_scale, ready_line, gpiochip, mode=mode)
    return ADS1x15(model, bus, address, channel, rate, full_scale, mode, ready_line, gpiochip)
