"""ADC ownership in a spawned process, isolated from DSP's Python GIL.

Only bounded batches cross the process boundary. A separate control pipe carries
the final report AFTER the queue feeder has flushed, so shutdown never relies on
Queue.empty() (which is not reliable across processes).
"""
import multiprocessing as mp
import os
import queue
import signal
import time
import traceback

from .ads1115 import ADS1115, SimulatedADS1115


def _failure(exc, stage):
    return {"stage": stage, "type": type(exc).__name__,
            "message": str(exc), "errno": getattr(exc, "errno", None),
            "traceback": traceback.format_exc()}


def _acquire(config, source, options, factory, batches, control, stop):
    # The parent handles terminal signals and requests a cooperative shutdown.
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, signal.SIG_IGN)
    adc, packet = None, []
    report = {"pid": os.getpid(), "samples_read": 0, "batches_enqueued": 0,
              "dropped_samples": 0, "error": None, "max_batch_publish_s": 0.0}

    def publish(final=False):
        nonlocal packet
        if not packet:
            return
        start = time.monotonic()
        message = (packet, start)
        try:
            if final:
                batches.put(message, timeout=1)
            elif source == "simulated" or (source == "replay" and not getattr(adc, "realtime", True)):
                # Fast offline simulation may wait; real ADC capture must not.
                while True:
                    try:
                        batches.put(message, timeout=.05)
                        break
                    except queue.Full:
                        if stop.is_set():
                            raise
            else:
                batches.put_nowait(message)
        except queue.Full as exc:
            report["dropped_samples"] += len(packet)
            packet = []
            raise RuntimeError("Acquisition queue full; data integrity failed") from exc
        report["max_batch_publish_s"] = max(report["max_batch_publish_s"], time.monotonic() - start)
        report["batches_enqueued"] += 1
        packet = []

    stage = "adc_open"
    try:
        if factory is not None:
            adc = factory()
        elif source == "simulated":
            adc = SimulatedADS1115(config.adc_rate, config.full_scale, config.bias_v,
                                   options["seed"], options["realtime"],
                                   config.duration_s or 15, options["pattern"], options["amplitude"])
        elif source == "replay":
            raise ValueError("Replay must supply a file source; refusing to open ADC")
        else:
            adc = ADS1115(config.bus, config.address, config.channel,
                          config.adc_rate, config.full_scale)
        while not stop.is_set():
            stage = "adc_read"
            try:
                sample = adc.read()
            except StopIteration:
                break
            if config.duration_s is not None and sample.estimated_s > config.duration_s:
                break
            report["samples_read"] += 1
            packet.append(sample)
            if len(packet) >= config.batch_size:
                stage = "acquisition_queue"
                publish()
    except BaseException as exc:
        report["error"] = _failure(exc, stage)
    finally:
        try:
            publish(final=True)
        except BaseException as exc:
            if report["error"] is None:
                report["error"] = _failure(exc, "acquisition_queue")
        if adc is not None:
            try:
                adc.close()
            except BaseException as exc:
                if report["error"] is None:
                    report["error"] = _failure(exc, "adc_close")
        # Parent keeps draining even during cancellation. Flush before reporting
        # the batch count, avoiding a last-packet race with the control pipe.
        batches.close()
        batches.join_thread()
        control.send(report)
        control.close()


class Acquisition:
    """A single ADC reader. Test factories must be importable (spawn-picklable)."""
    def __init__(self, config, source, options, factory=None):
        self.context = mp.get_context("spawn")
        self.queue = self.context.Queue(maxsize=config.queue_batches)
        self.control, child_control = self.context.Pipe(duplex=False)
        self.stop = self.context.Event()
        self.report = None
        self.received = 0
        self.last_queue_delay_s = 0.0
        self.max_queue_delay_s = 0.0
        self.process = self.context.Process(
            target=_acquire, args=(config, source, options, factory,
                                   self.queue, child_control, self.stop),
            name="adc-acquisition", daemon=True)
        self.process.start()
        child_control.close()

    def _poll_report(self):
        if self.report is None and self.control.poll():
            try:
                self.report = self.control.recv()
            except EOFError:
                raise RuntimeError("ADC process exited without a final report") from None

    def get(self, timeout=.2):
        self._poll_report()
        if self.report is not None and self.received == self.report["batches_enqueued"]:
            raise StopIteration
        try:
            batch, published = self.queue.get(timeout=timeout)
        except queue.Empty:
            self._poll_report()
            if self.report is not None and self.received == self.report["batches_enqueued"]:
                raise StopIteration
            if self.report is None and not self.process.is_alive():
                raise RuntimeError("ADC process stopped unexpectedly (exit {})".format(self.process.exitcode))
            raise
        self.received += 1
        self.last_queue_delay_s = max(0, time.monotonic() - published)
        self.max_queue_delay_s = max(self.max_queue_delay_s, self.last_queue_delay_s)
        return batch

    def close(self):
        self.stop.set()
        self.process.join(2)
        forced = self.process.is_alive()
        if forced:
            # Child deliberately ignores SIGTERM to finish its last packet.
            self.process.kill()
            self.process.join(2)
        self.queue.cancel_join_thread()
        self.queue.close()
        self.control.close()
        if forced:
            raise RuntimeError("ADC worker did not stop; check I2C bus/kernel log")
