"""Process-isolated ADC, bounded queues, causal DSP and a slow status view."""
from datetime import datetime, timezone
from pathlib import Path
import platform
import queue
import signal
import sys
import threading
import time
import uuid
import traceback
import numpy as np

from . import __version__
from .acquisition import Acquisition
from .dsp import (CausalFilter, Envelope, UniformResampler, SourceAntiAlias, features,
                  measure_timing, resolve_dsp)
from .profiles import Activity, LinearModel, load_profile, validate_profile
from .storage import CSVWriter, write_json


class Processor:
    def __init__(self, config, resolved, timing, calibration=None, model=None):
        self.config, self.resolved = config, resolved
        fs = resolved["fs_hz"]
        self.gap_limit_s = max(4 * timing["p90_interval_s"], 3 / fs)
        self.resampler = UniformResampler(fs, self.gap_limit_s)
        self.raw_resampler = UniformResampler(fs, self.gap_limit_s)
        self.source_filter = SourceAntiAlias(timing["median_hz"], fs, resolved["highcut_hz"])
        self.last_input_time = None
        self.filter = CausalFilter(resolved)
        self.envelope = Envelope(fs, config.rms_ms, config.feature_ms, config.hop_ms)
        self.activity = Activity(calibration)
        self.model = LinearModel(model) if model else None
        self.prediction = ""
        self.segment = -1
        self.segment_start = None
        self.valid_count = 0
        self.last_source_label = config.label

    def feed(self, samples):
        if not samples:
            return []
        rows = []
        ts = np.asarray([s.estimated_s for s in samples])
        vs = np.asarray([s.volts for s in samples])
        has_labels = any(s.label is not None for s in samples)
        labels = [s.label or self.config.label for s in samples] if has_labels else None
        cuts = np.flatnonzero(np.diff(ts) > self.gap_limit_s) + 1
        chunks, raw_chunks = [], []
        lo = 0
        for hi in list(cuts) + [len(ts)]:
            if self.last_input_time is None or ts[lo] - self.last_input_time > self.gap_limit_s:
                self.source_filter.reset()
            source_filtered = self.source_filter.process(vs[lo:hi])
            chunks.extend(self.resampler.feed(ts[lo:hi], source_filtered))
            raw_chunks.extend(self.raw_resampler.feed(ts[lo:hi], vs[lo:hi]))
            self.last_input_time = float(ts[hi - 1])
            lo = hi
        if len(chunks) != len(raw_chunks):
            raise RuntimeError("Internal resampling chunk count diverged")
        for (times, volts, fresh), (raw_times, raw_volts, _) in zip(chunks, raw_chunks):
            if not np.array_equal(times, raw_times):
                raise RuntimeError("Internal resampling grids diverged")
            if fresh:
                self.segment += 1
                self.segment_start = float(times[0])
                self.filter.reset()
                self.envelope.reset()
                self.activity.reset()
                self.prediction = ""
                self.valid_count = 0
            filtered = self.filter.process(volts)
            for t, v, y in zip(times, raw_volts, filtered):
                rms, rms_ready, feature_ready = self.envelope.update(y)
                valid = rms_ready and float(t) - self.segment_start >= self.config.settle_s
                state = self.activity.update(rms, valid)
                self.valid_count = self.valid_count + 1 if valid else 0
                if not valid:
                    self.prediction = ""
                elif self.model and feature_ready and self.valid_count >= self.envelope.feature_n:
                    fv = features(self.envelope.window, self.resolved["fs_hz"], self.config.crossing_threshold_v)
                    self.prediction = self.model.predict(fv)
                label = self.config.label
                if labels is not None:
                    index = int(np.searchsorted(ts, t, side="right"))-1
                    label = labels[index] if index >= 0 else self.last_source_label
                rows.append((float(t), self.segment, float(v), float(y), rms,
                             int(valid), state, self.prediction, label))
        if labels is not None:
            self.last_source_label = labels[-1]
        return rows


class Terminal:
    def __init__(self, stop, stats, lock, hz, enabled=True):
        self.stop, self.stats, self.lock = stop, stats, lock
        self.hz, self.enabled = hz, enabled
        self.thread = None

    def start(self):
        if self.enabled:
            self.thread = threading.Thread(target=self._run, name="ssh-status", daemon=True)
            self.thread.start()

    def _run(self):
        tty = sys.stdout.isatty()
        interval = 1 / self.hz if tty else max(1, 1 / self.hz)
        try:
            while not self.stop.wait(interval):
                with self.lock:
                    s = dict(self.stats)
                msg = ("t={t:.1f}s read={reads} rate={rate:.1f}/s DSP={dsp:.0f}Hz "
                       "Vin={vin:.4f}V RMS={rms:.2f}mV state={state} "
                       "class={prediction} gaps={gaps} qdrop={drops} queue={queue_ms:.1f}ms").format(**s)
                print(("\r" if tty else "") + msg.ljust(150), end="" if tty else "\n", flush=True)
        except (BrokenPipeError, OSError):
            # Logging/capture continue if a display pipe closes. SSH lifetime
            # still depends on the shell; use tmux as described in the guide.
            return

    def close(self):
        if self.thread:
            self.thread.join(2)
            if sys.stdout.isatty():
                print()


def run(config, source="ads1115", output=None, calibration_path=None, model_path=None,
        display=True, realtime=False, seed=7, pattern="bursts", amplitude=1.0,
        source_factory=None, live_port=None, replay_info=None):
    config.validate()
    if source == "replay" and source_factory is None:
        raise ValueError("Replay needs an explicit file source; I2C will not be opened")
    if source == "replay" and (calibration_path or model_path):
        raise ValueError("Public replay is for DSP/viewer validation; ADC calibration/models are not applied to it")
    calibration = load_profile(calibration_path, "activity") if calibration_path else None
    model = load_profile(model_path, "lda") if model_path else None
    # Auto settings reuse a selected profile's rate/cutoff; explicit mismatches
    # are rejected after warmup instead of silently changing a trained pipeline.
    for profile in [calibration, model]:
        if profile:
            if profile["source"] != source:
                raise ValueError("Do not apply a simulated profile to real hardware")
            if config.dsp_rate is None:
                config.dsp_rate = profile["dsp"]["fs_hz"]
            if config.highcut_hz is None:
                config.highcut_hz = profile["dsp"]["highcut_hz"]
    if output is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        output = Path("data") / (stamp + "_" + uuid.uuid4().hex[:6])
    directory = Path(output)
    directory.mkdir(parents=True, exist_ok=False)
    metadata = {"schema": 1, "version": __version__, "source": source,
                "started_utc": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(), "python": platform.python_version(),
                "acquisition": ("public recording replay; no I2C" if source == "replay" else
                                "single-shot, OS-poll, AINx versus local GND" if source == "ads1115" else "synthetic, not a recording"),
                "timestamp_policy": ("dataset timeline paced at 1x; not hardware acquisition timestamps" if source == "replay" else
                                     "midpoint of conversion-start and register-read completion; estimated, not hardware timestamp"),
                "requested": config.to_dict(), "dsp": None, "timing": None,
                "calibration": calibration, "model": model,
                "units": "volts at amplified ADC input, not electrode voltage or force",
                "warnings": []}
    if source == "replay":
        metadata["replay"] = dict(replay_info or {}, virtual_bias_v=config.bias_v,
                                  ads1115_requantization_applied=False, gain_applied_during_playback=1)
        metadata["units"] = "replay physical volts plus virtual DC bias; filtered/RMS are physical volts, not PCB output or force"
    write_json(directory / "metadata.json", metadata)
    metadata["execution"] = {"acquisition": "spawned process", "dsp": "parent process",
                             "storage": "buffered writer thread", "start_method": "spawn"}
    stop = threading.Event()
    lock = threading.Lock()
    stats = dict(t=0.0, reads=0, rate=0.0, dsp=0.0, vin=0.0, rms=0.0,
                 state="warmup", prediction="", gaps=0, drops=0, queue_ms=0.0)
    writer = capture = processor = None
    live = None
    status, error, error_detail = "completed", None, None
    cleanup_errors = []
    warmup = []
    raw_count = dsp_count = valid_count = adc_saturated = near_rail = 0
    first_t = last_t = None
    processing_batches = 0
    processing_total_s = processing_max_s = 0.0
    stage = "initialization"
    monitor = Terminal(stop, stats, lock, config.display_hz, display)
    signal_handlers = {}
    if threading.current_thread() is threading.main_thread():
        def request_stop(signum, frame):
            stop.set()
            if capture is not None:
                capture.stop.set()
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            sig = getattr(signal, name, None)
            if sig is not None:
                signal_handlers[sig] = signal.signal(sig, request_stop)

    def save_raw(batch):
        nonlocal raw_count, first_t, last_t, adc_saturated, near_rail
        rows = []
        for sample in batch:
            saturated = int(sample.raw in (-32768, 32767)) if source != "replay" else None
            rail = int(sample.volts <= .05 or sample.volts >= config.supply_v - .05) if source != "replay" else None
            rows.append((sample.seq, sample.start_s, sample.read_s, sample.estimated_s,
                         sample.raw, sample.volts, saturated, rail, sample.label or config.label))
            adc_saturated += saturated or 0
            near_rail += rail or 0
        writer.submit("raw", rows)
        raw_count += len(batch)
        if batch:
            if first_t is None:
                first_t = batch[0].estimated_s
            last_t = batch[-1].estimated_s

    try:
        if live_port is not None:
            stage = "live_server_open"
            from .live import LiveServer
            live = LiveServer(live_port, source)
            metadata["execution"]["live_stream"] = dict(host="127.0.0.1", port=live.port,
                                                        display_hz=live.hz, protocol=1)
        stage = "storage_open"
        writer = CSVWriter(directory)
        stage = "acquisition_start"
        capture = Acquisition(config, source,
                              dict(seed=seed, realtime=realtime, pattern=pattern, amplitude=amplitude),
                              source_factory)
        metadata["execution"]["acquisition_pid"] = capture.process.pid
        write_json(directory / "metadata.json", metadata)
        monitor.start()
        print("Session:", directory, flush=True)
        print("Acquisition: separate process; DSP cannot hold its Python GIL.", flush=True)
        if live is not None:
            print("Live graph stream ready (local viewer).", flush=True)
        if source == "simulated":
            print("SIMULATION: synthetic data only; not a hardware measurement.", flush=True)
        elif source == "replay":
            print("PUBLIC DATA REPLAY: dataset timestamps, physical units; ADC/I2C is not used.", flush=True)
        while True:
            if stop.is_set():
                capture.stop.set()
            stage = "storage"
            writer.check()
            stage = "acquisition_receive"
            try:
                batch = capture.get()
            except queue.Empty:
                continue
            except StopIteration:
                break
            stage = "storage"
            save_raw(batch)
            # On cancellation, save the remaining real conversions without
            # spending time on DSP or inventing a valid settled output.
            if stop.is_set():
                continue
            to_process = batch
            if processor is None:
                warmup.extend(batch)
                if len(warmup) < 21 or warmup[-1].estimated_s - warmup[0].estimated_s < config.warmup_s:
                    with lock:
                        stats.update(t=last_t, reads=raw_count, vin=batch[-1].volts,
                                     queue_ms=capture.last_queue_delay_s*1000)
                        if live is not None:
                            live.publish([], stats)
                    continue
                stage = "dsp_initialization"
                timing = measure_timing(warmup)
                resolved = resolve_dsp(config, timing)
                for profile in [calibration, model]:
                    if profile:
                        validate_profile(profile, resolved, source)
                processor = Processor(config, resolved, timing, calibration, model)
                metadata["timing"], metadata["dsp"] = timing, resolved
                if source == "replay":
                    metadata["warnings"].append("Public replay validates DSP/viewer only; source preprocessing and timestamps are not ADC performance measurements")
                elif config.analog_bandlimit_hz is None:
                    metadata["warnings"].append("Analog anti-alias protection is unverified; digital filtering/resampling cannot fix prior aliasing")
                elif config.analog_bandlimit_hz >= resolved["fs_hz"] / 2:
                    metadata["warnings"].append("Declared analog band limit reaches/exceeds DSP Nyquist; anti-alias filtering is insufficient or unverified")
                if timing["interval_cv"] > .05:
                    metadata["warnings"].append("Acquisition intervals have >5% relative jitter; inspect raw timestamps")
                metadata["warnings"].append("Interpolation makes a regular DSP grid, not additional real ADC samples; gaps reset filters")
                metadata["source_antialias"] = processor.source_filter.settings
                stage = "metadata_write"
                write_json(directory / "metadata.json", metadata)
                print("DSP: Fs={:.1f}Hz, band={:.1f}..{:.1f}Hz, notch={}; measured capture {:.1f}/s".format(
                    resolved["fs_hz"], resolved["lowcut_hz"], resolved["highcut_hz"],
                    resolved["notch_hz"], timing["mean_hz"]), flush=True)
                for warning in metadata["warnings"]:
                    print("NOTE:", warning, flush=True)
                to_process = [warmup[-1]]
                warmup.clear()
            stage = "dsp"
            tick = time.monotonic()
            rows = processor.feed(to_process)
            elapsed = time.monotonic() - tick
            processing_total_s += elapsed
            processing_max_s = max(processing_max_s, elapsed)
            processing_batches += 1
            stage = "storage"
            writer.submit("dsp", rows)
            dsp_count += len(rows)
            valid_count += sum(row[5] for row in rows)
            if rows:
                r = rows[-1]
                with lock:
                    stats.update(t=last_t, reads=raw_count,
                                 rate=(raw_count - 1) / max(1e-9, last_t - first_t),
                                 dsp=processor.resolved["fs_hz"], vin=batch[-1].volts,
                                 rms=r[4] * 1000, state=r[6], prediction=r[7],
                                 near_rail=near_rail, adc_saturated=adc_saturated,
                                 gaps=processor.resampler.gaps,
                                 queue_ms=capture.last_queue_delay_s*1000)
                    if source == "replay":
                        stats["reference_label"] = r[8]
                    if live is not None:
                        live.publish(rows, stats, processor.resolved)
        report = capture.report
        stats["drops"] = report["dropped_samples"]
        if report["error"] is not None:
            error_detail = report["error"]
            stage = error_detail["stage"]
            raise RuntimeError("{}: {}: {}".format(stage, error_detail["type"], error_detail["message"]))
        stage = "acquisition_integrity"
        if report["samples_read"] != raw_count + report["dropped_samples"]:
            raise RuntimeError("Acquisition sample count differs from saved/explicitly dropped samples")
        if processor is None and not stop.is_set():
            raise RuntimeError("Not enough timed data to initialize DSP; raw.csv is still saved")
        if stop.is_set():
            status = "interrupted"
    except KeyboardInterrupt:
        status = "interrupted"
        stop.set()
    except BaseException as exc:
        status, error = "failed", str(exc)
        if error_detail is None:
            error_detail = dict(stage=stage, type=type(exc).__name__, message=str(exc),
                                errno=getattr(exc, "errno", None), traceback=traceback.format_exc())
        stop.set()
    finally:
        stop.set()
        if capture is not None:
            capture.stop.set()
            # Drain before joining: a child with queued batches must be able to
            # flush its feeder and report its exact final packet count.
            deadline = time.monotonic() + 4
            try:
                while time.monotonic() < deadline:
                    try:
                        batch = capture.get(timeout=.1)
                    except queue.Empty:
                        continue
                    except StopIteration:
                        break
                    if writer is not None:
                        save_raw(batch)
            except BaseException as exc:
                cleanup_errors.append("drain: " + str(exc))
            if capture.report is not None:
                stats["drops"] = capture.report["dropped_samples"]
                if capture.report["error"] is not None and error is None:
                    error_detail = capture.report["error"]
                    error = error_detail["stage"] + ": " + error_detail["message"]
                    status = "failed"
            try:
                capture.close()
            except Exception as exc:
                cleanup_errors.append("acquisition close: " + str(exc))
        monitor.close()
        if writer is not None:
            try:
                writer.close()
            except Exception as exc:
                cleanup_errors.append("storage close: " + str(exc))
                if error_detail is None:
                    error_detail = dict(stage="storage_close", type=type(exc).__name__,
                                        message=str(exc), errno=getattr(exc, "errno", None),
                                        traceback=traceback.format_exc())
        if cleanup_errors:
            status = "failed"
            if error is None:
                error = "; ".join(cleanup_errors)
        if live is not None:
            live.close(status, error)
        for sig, previous in signal_handlers.items():
            signal.signal(sig, previous)
        summary = dict(status=status, error=error, error_detail=error_detail, cleanup_errors=cleanup_errors,
                       source=source, raw_samples=raw_count, dsp_samples=dsp_count,
                       dsp_valid_samples=valid_count,
                       dsp_valid_fraction=valid_count / dsp_count if dsp_count else 0,
                       software_queue_dropped_samples=stats["drops"],
                       detected_time_gaps=processor.resampler.gaps if processor else 0,
                       adc_code_saturated_samples=adc_saturated, near_supply_rail_samples=near_rail,
                       adc_checks_applicable=source != "replay",
                       captured_span_s=(last_t - first_t) if last_t is not None and first_t is not None else 0,
                       effective_capture_hz=(raw_count - 1) / (last_t - first_t)
                       if raw_count > 1 and last_t > first_t else 0,
                       processing=dict(batches=processing_batches, total_s=processing_total_s,
                                       max_batch_s=processing_max_s,
                                       mean_batch_s=processing_total_s / processing_batches if processing_batches else 0),
                       acquisition_queue_max_delay_s=capture.max_queue_delay_s if capture else 0,
                       live_stream_error=live.error if live else None,
                       acquisition_report=capture.report if capture is not None else None,
                       ended_utc=datetime.now(timezone.utc).isoformat(),
                       hardware_missing_conversion_count="not measured; no hardware sample counter/DRDY input")
        try:
            write_json(directory / "summary.json", summary)
        except Exception as exc:
            status, error = "failed", "Could not write summary: " + str(exc)
        print("Result:", status, "| raw:", raw_count, "| DSP:", dsp_count, "|", directory, flush=True)
    if error:
        raise RuntimeError(error)
    return directory
