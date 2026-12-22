"""No-radio B2a acceptance rehearsal. Uses a temporary folder on the selected disk."""
import argparse
import ctypes as ct
import hashlib
import json
import shutil
import struct
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import capture_acceptance as capture
import field


class SimulatedRadio:
    def __init__(self, args, gap=0, realtime=True):
        self.args = args
        self.gap = gap
        self.realtime = realtime
        self.sample = 0
        self.digest = hashlib.sha256()
        self.max_late = 0
        self.block = bytearray(struct.pack("<hhhh", 41, -89, -73, 29) * 32768)

    def handle(self, *args):
        return ct.c_void_p()

    def call(self, name, types, *a):
        if name.startswith("usrp_get_rx_") and name[12:] in ("rate", "gain", "bandwidth", "freq"):
            setting = name[12:]
            a[-1]._obj.value = getattr(self.args, "frequency" if setting == "freq" else setting)
        elif name == "sensor_value_to_bool":
            a[-1]._obj.value = True
        elif name == "rx_streamer_issue_stream_cmd" and a[1]._obj.mode == 97:
            self.start = time.perf_counter()
            self.device_start = a[1]._obj.seconds
        elif name == "rx_streamer_recv":
            total = self.args.rate * self.args.seconds
            if self.gap and self.sample == 65536:
                self.sample += self.gap
            self.offset = self.sample
            count = min(a[2], total - self.sample) if total else a[2]
            self.sample += count
            if self.realtime:
                due = self.start + self.sample / self.args.rate
                delay = due - time.perf_counter()
                if delay > 0.002:
                    time.sleep(delay - 0.001)
                self.max_late = max(self.max_late, time.perf_counter() - due)
            struct.pack_into("<hhhh", self.block, 0, *(self.offset.to_bytes(8, "little")[:4]))
            data = bytes(self.block[:count*4])
            ct.memmove(a[1][0], data, len(data))
            self.digest.update(data)
            a[-1]._obj.value = count
        elif name == "rx_metadata_has_time_spec":
            a[-1]._obj.value = True
        elif name == "rx_metadata_time_spec":
            seconds, remain = divmod(self.offset, self.args.rate)
            a[-2]._obj.value = self.device_start + seconds
            a[-1]._obj.value = remain / self.args.rate


def run(folder, seconds, gap=0, realtime=True):
    rx = folder / "rx"
    rx.mkdir(parents=True)
    freq, rate, bw, _ = field.BANDS["B2a"]
    args = SimpleNamespace(serial="SIMULATED", subdevice="A:A", antenna="RX2",
                           frequency=freq, rate=rate, bandwidth=bw, gain=60, seconds=seconds,
                           wire_format="sc16", peak=None, buffer_full=False, full_file="raw.sc16", output=rx)
    radio = SimulatedRadio(args, gap, realtime)
    report = {}
    start = time.perf_counter()
    with ExitStack() as stack:
        log = stack.enter_context((rx / "events.jsonl").open("w", encoding="utf-8"))
        def event(kind, sample, **details):
            print(json.dumps(dict(event=kind, window_sample=sample, **details)), file=log)
        capture.collect(args, radio, stack, report, event)
    elapsed = time.perf_counter() - start
    report["status"] = "complete" if report["window_complete"] else "incomplete"
    field.save(rx / "summary.json", report)
    field.save(folder / "field.json", dict(band="B2a", gain_db=60, seconds=seconds))
    result = field.check(folder)
    digest = hashlib.sha256()
    with (rx / "raw.sc16").open("rb") as stream:
        for block in iter(lambda: stream.read(4 << 20), b""):
            digest.update(block)
    if digest.digest() != radio.digest.digest() or report["missing_samples"] != gap:
        raise ValueError("Raw data digest or timestamp accounting mismatch")
    if result["result"] != ("RETAKE" if gap else "PASS"):
        raise ValueError(result)
    if gap:
        index = field.read(rx / "start.json")["segments"]
        if len(index) != 2 or index[1]["window_sample"] != 65536 + gap:
            raise ValueError("Timestamp gap lost from excerpt")
    print(f"SIM seconds={seconds} bytes={result['bytes']} missing={gap} field={result['result']} "
          f"sha256=OK queue_peak={report['write_queue_peak_blocks']}/512 "
          f"max_producer_lag_ms={radio.max_late*1000:.1f} elapsed_with_excerpts_s={elapsed:.1f}", flush=True)
    if realtime and radio.max_late > 1:
        raise RuntimeError("Synthetic producer fell more than 1 s behind; throughput rehearsal inconclusive")


def faults():
    class SlowExecutor:
        def submit(self, *args):
            return Future()

    writer = capture.RawWriter(None, SlowExecutor(), limit=1)
    writer.write(b"first")
    try:
        writer.write(b"next")
    except RuntimeError as exc:
        print("Overload correctly rejected:", exc, flush=True)
    else:
        raise AssertionError("Silent queue overflow")
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = capture.RawWriter(None, pool)
        with patch.object(writer, "_write", side_effect=OSError("injected disk failure")):
            writer.write(b"disk")
            try:
                writer.finish()
            except OSError as exc:
                print("Write failure correctly propagated:", exc, flush=True)
            else:
                raise AssertionError("Silent writer failure")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Existing destination on the recording disk")
    parser.add_argument("--seconds", type=int, default=120)
    args = parser.parse_args()
    if args.seconds < 1 or not args.data.is_dir():
        parser.error("Choose an existing directory and a positive duration")
    if shutil.disk_usage(args.data).free < (args.seconds + 6) * 100_000_000 + 1_000_000_000:
        parser.error("Insufficient free space for the temporary raw IQ and excerpts")
    faults()
    with tempfile.TemporaryDirectory(prefix="SIM_B2a_", dir=args.data) as work:
        run(Path(work) / "gap", 2, gap=1_000_000, realtime=False)
        print("Starting paced B2a disk rehearsal at 100 MB/s", flush=True)
        run(Path(work) / "paced", args.seconds)
    print("PASS: offline software and disk rehearsal; hardware not exercised", flush=True)
