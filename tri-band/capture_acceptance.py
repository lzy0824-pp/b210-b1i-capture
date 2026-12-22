"""Single-channel UHD acceptance capture with sample-timestamp accounting."""

import argparse
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import ctypes as c
from datetime import datetime
import json
import os
import shutil
import signal
import sys
import threading
from pathlib import Path
import time


class StreamArgs(c.Structure):
    _fields_ = [
        ("cpu", c.c_char_p), ("wire", c.c_char_p), ("args", c.c_char_p),
        ("channels", c.POINTER(c.c_size_t)), ("channel_count", c.c_int),
    ]


class StreamCommand(c.Structure):
    _fields_ = [
        ("mode", c.c_int), ("count", c.c_size_t), ("now", c.c_bool),
        ("seconds", c.c_int64), ("fraction", c.c_double),
    ]


class TuneRequest(c.Structure):
    _fields_ = [
        ("target", c.c_double), ("rf_policy", c.c_int), ("rf", c.c_double),
        ("dsp_policy", c.c_int), ("dsp", c.c_double), ("args", c.c_char_p),
    ]


class TuneResult(c.Structure):
    _fields_ = [(name, c.c_double) for name in
                ("clipped_rf", "target_rf", "actual_rf", "target_dsp", "actual_dsp")]


class Uhd:
    def __init__(self, directory):
        self.dll = c.CDLL(str(directory / "uhd.dll"))
        self.functions = {}

    def call(self, name, types, *values):
        if name not in self.functions:
            function = getattr(self.dll, "uhd_" + name)
            function.argtypes = types
            function.restype = c.c_int
            self.functions[name] = function
        result = self.functions[name](*values)
        if result:
            message = c.create_string_buffer(1024)
            self.dll.uhd_get_last_error(message, c.c_size_t(len(message)))
            raise RuntimeError(f"{name}: UHD error {result}: {message.value.decode(errors='replace')}")

    def handle(self, stack, name, types=(), *values):
        handle = c.c_void_p()
        self.call(name + "_make", (c.POINTER(c.c_void_p), *types), c.byref(handle), *values)
        stack.callback(self.call, name + "_free", (c.POINTER(c.c_void_p),), c.byref(handle))
        return handle


def save_excerpt(output, name, chunks, start, end):
    index = []
    total = 0
    partial = output / f"{name}.sc16.partial"
    with partial.open("xb") as stream:
        for offset, iq in chunks:
            first = max(start, offset)
            last = min(end, offset + len(iq) // 4)
            if first < last:
                stream.write(memoryview(iq)[4 * (first - offset):4 * (last - offset)])
                if index and index[-1]["window_sample"] + index[-1]["samples"] == first:
                    index[-1]["samples"] += last - first
                else:
                    index.append({"window_sample": first, "file_sample": total, "samples": last - first})
                total += last - first
    partial.rename(output / f"{name}.sc16")
    (output / f"{name}.json").write_text(json.dumps({
        "requested_start_sample": start, "requested_end_sample": end,
        "samples": total, "segments": index,
    }, indent=2), encoding="utf-8")


class RawWriter:
    """A single FIFO disk worker; bound outstanding 256 KiB receive blocks."""
    def __init__(self, stream, executor, limit=512):
        self.stream = stream
        self.executor = executor
        self.limit = limit
        self.pending = deque()
        self.peak = 0

    def write(self, data):
        while self.pending and self.pending[0].done():
            self.pending.popleft().result()
        if len(self.pending) >= self.limit:
            raise RuntimeError("IQ write queue full: disk did not keep up; retake")
        self.pending.append(self.executor.submit(self._write, data))
        self.peak = max(self.peak, len(self.pending))

    def _write(self, data):
        if self.stream.write(data) != len(data):
            raise OSError("Short write in raw IQ file")

    def finish(self):
        while self.pending:
            self.pending.popleft().result()
        self.stream.flush()
        os.fsync(self.stream.fileno())


def excerpt_blocks(stream, segments, begin, end):
    for sample, file_sample, length in segments:
        pos = max(begin, sample)
        stop = min(end, sample + length)
        if pos >= stop:
            continue
        stream.seek(4 * (file_sample + pos - sample))
        while pos < stop:
            count = min(stop - pos, 65536)
            data = stream.read(4 * count)
            if len(data) != 4 * count:
                raise OSError("Incomplete raw IQ during excerpt verification")
            yield pos, data
            pos += count


def disk_reserve(rate, duration=0, event_clips=0):
    # Leave room for a pending queue, the next check, logs and deferred excerpts.
    clips = duration // 10 + 1 if duration else event_clips
    return 1_000_000_000 + round(4 * rate * (duration + 3 + 2 * clips))


def stop_reader(pipe):
    """Only the parent reads the keyboard and distributes event/stop keys."""
    reason = []
    if pipe:
        def receive():
            try:
                key = os.read(sys.stdin.fileno(), 1)
            except OSError:
                key = b''
            reason.append('manual' if key == b'S' else 'controller_closed')
        threading.Thread(target=receive, daemon=True).start()
    else:
        import msvcrt
        signal.signal(signal.SIGINT, lambda *_: reason.append('manual'))

    def poll():
        if not pipe and sys.stdin.isatty() and msvcrt.kbhit() and msvcrt.getwch().lower() == 's':
            return 'manual'
        return reason[0] if reason else None
    return poll


def collect(args, uhd, stack, report, event, poll_stop=None):
    manual = args.seconds == 0
    if args.seconds < 0 or (manual and (args.buffer_full or not args.full_file)):
        raise ValueError("Manual capture requires a streaming raw IQ file")
    report.update(recording_mode='manual' if manual else 'timed',
                  requested_seconds=args.seconds or None, stop_reason='error')
    handle, size, real = c.c_void_p, c.c_size_t, c.c_double
    call = uhd.call
    device = uhd.handle(stack, "usrp", (c.c_char_p,),
                        f"type=b200,serial={args.serial},num_recv_frames=512,recv_frame_size=16360".encode("ascii"))
    subdevice = uhd.handle(stack, "subdev_spec", (c.c_char_p,), args.subdevice.encode())
    call("usrp_set_rx_subdev_spec", (handle, handle, size), device, subdevice, 0)
    call("usrp_set_rx_antenna", (handle, c.c_char_p, size), device, args.antenna.encode(), 0)
    for setting, value in (("rate", args.rate), ("bandwidth", args.bandwidth)):
        call("usrp_set_rx_" + setting, (handle, real, size), device, value, 0)
    request = TuneRequest(args.frequency, 65, 0, 65, 0, b"")
    call("usrp_set_rx_freq", (handle, c.POINTER(TuneRequest), size, c.POINTER(TuneResult)),
         device, c.byref(request), 0, c.byref(TuneResult()))
    call("usrp_set_rx_gain", (handle, real, size, c.c_char_p), device, args.gain, 0, b"")
    for setting in ("rate", "freq", "bandwidth", "gain"):
        actual = real()
        if setting == "gain":
            call("usrp_get_rx_gain", (handle, size, c.c_char_p, c.POINTER(real)),
                 device, 0, b"", c.byref(actual))
        else:
            call("usrp_get_rx_" + setting, (handle, size, c.POINTER(real)),
                 device, 0, c.byref(actual))
        report["actual_" + setting] = actual.value

    sensor = uhd.handle(stack, "sensor_value")

    def lo_locked():
        locked = c.c_bool()
        call("usrp_get_rx_sensor", (handle, c.c_char_p, size, c.POINTER(handle)),
             device, b"lo_locked", 0, c.byref(sensor))
        call("sensor_value_to_bool", (handle, c.POINTER(c.c_bool)), sensor, c.byref(locked))
        return locked.value

    for _ in range(20):
        if lo_locked():
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("RX LO did not lock before acquisition")

    rx = uhd.handle(stack, "rx_streamer")
    md = uhd.handle(stack, "rx_metadata")
    channel = size(0)
    stream_options = (f'peak={args.peak}' if args.peak is not None else '').encode()
    stream_args = StreamArgs(b"sc16", args.wire_format.encode(), stream_options, c.pointer(channel), 1)
    call("usrp_get_rx_stream", (handle, c.POINTER(StreamArgs), handle),
         device, c.byref(stream_args), rx)
    command_types = (handle, c.POINTER(StreamCommand))
    seconds, fraction = c.c_int64(), real()
    full_memory = bytearray(round(report['actual_rate'] * args.seconds) * 4) if args.buffer_full else None
    full_memory_used = 0
    host_before = time.perf_counter_ns()
    wall_before = time.time_ns()
    call("usrp_get_time_now", (handle, size, c.POINTER(c.c_int64), c.POINTER(real)),
         device, 0, c.byref(seconds), c.byref(fraction))
    start_seconds = seconds.value + 1
    host_after = time.perf_counter_ns()
    until_start = round((start_seconds - seconds.value - fraction.value) * 1e9)
    anchor = dict(device_start_s=start_seconds, pc_tick_zero_ns=(host_before+host_after)//2+until_start,
                  utc_zero_ns_estimate=wall_before+(host_after-host_before)//2+until_start,
                  device_query_span_ms=(host_after-host_before)/1e6)
    (args.output/'time_anchor.json').write_text(json.dumps(anchor, indent=2),encoding='utf-8')
    rate = report["actual_rate"]
    expected = None if manual else round(rate * args.seconds)
    one_second = round(rate)
    report.update(expected_samples=expected, device_start_second=start_seconds)
    chunk_size = 65536
    buffer = c.create_string_buffer(chunk_size * 4)
    buffers = (handle * 1)(c.addressof(buffer))
    received, error, timestamp = size(), c.c_int(), c.c_bool()
    counts = Counter()
    ring = deque()
    def excerpts(total):
        width = min(one_second, total)
        middle = (total - width) // 2
        return [("start", 0, width, []), ("middle", middle, middle + width, []),
                ("end", total - width, total, [])]

    windows = [] if manual or args.buffer_full else excerpts(expected)
    cursor = valid = 0
    full_stream = stack.enter_context((args.output / args.full_file).open('xb')) if args.full_file else None
    deferred = full_stream is not None and full_memory is None
    raw_writer = None
    segments = []
    if deferred:
        raw_writer = RawWriter(full_stream, stack.enter_context(ThreadPoolExecutor(max_workers=1)))
    next_event_clip = 0
    locked = True
    started = time.monotonic()
    next_disk = last_progress = started
    reason = "error"
    next_sensor = started + 2
    next_progress = started + 2
    call("rx_streamer_issue_stream_cmd", command_types, rx,
         c.byref(StreamCommand(97, 0, False, start_seconds, 0.0)))
    writer = stack.enter_context(ThreadPoolExecutor(max_workers=1))
    pending = deque()

    def submit(window):
        name, first, last, chunks = window
        pending.append(writer.submit(save_excerpt, args.output, name, chunks, first, last))

    def record(kind, sample, **details):
        nonlocal next_event_clip
        counts[kind] += 1
        event(kind, sample, **details)
        if not args.buffer_full and sample >= next_event_clip and len(pending) < 3:
            first = max(0, sample - one_second)
            end = sample + one_second
            windows.append((f"event_{sample}", first, end if manual else min(expected, end), list(ring)))
            next_event_clip = sample + 10 * one_second

    try:
        print("RX active. Press S to stop and save." if manual else f"RX timed: {args.seconds}s", flush=True)
        while manual or cursor < expected:
            now = time.monotonic()
            if poll_stop is not None:
                stop = poll_stop()
                if stop:
                    reason = stop
                    break
            if manual:
                if now - last_progress >= 6:
                    reason = "no_samples"
                    break
                if now >= next_disk:
                    free = shutil.disk_usage(args.output).free
                    if free <= disk_reserve(rate, event_clips=len(windows)):
                        reason = "low_disk"
                        break
                    next_disk = now + 1
            elif now >= started + args.seconds + 6:
                reason = "timeout"
                break
            call("rx_streamer_recv", (handle, c.POINTER(handle), size, c.POINTER(handle),
                                     real, c.c_bool, c.POINTER(size)),
                 rx, buffers, chunk_size, c.byref(md), 1.2, False, c.byref(received))
            call("rx_metadata_error_code", (handle, c.POINTER(c.c_int)), md, c.byref(error))
            if error.value:
                kind = {1: "timeout", 8: "overflow"}.get(error.value, "metadata_error")
                details = {"metadata_code": error.value}
                if error.value == 8:
                    sequence = c.c_bool()
                    call("rx_metadata_out_of_sequence", (handle, c.POINTER(c.c_bool)), md, c.byref(sequence))
                    details["out_of_sequence"] = sequence.value
                record(kind, cursor, **details)
            if received.value:
                call("rx_metadata_has_time_spec", (handle, c.POINTER(c.c_bool)), md, c.byref(timestamp))
                if not timestamp.value:
                    raise RuntimeError("Received samples without a device timestamp")
                call("rx_metadata_time_spec", (handle, c.POINTER(c.c_int64), c.POINTER(real)),
                     md, c.byref(seconds), c.byref(fraction))
                offset = round(((seconds.value - start_seconds) + fraction.value) * rate)
                limit = offset + received.value if manual else expected
                if offset > cursor:
                    record("sample_gap", cursor, missing_samples=min(offset, limit) - cursor)
                first = max(cursor, offset)
                last = min(limit, offset + received.value)
                if last > first:
                    iq = buffer[4 * (first - offset):4 * (last - offset)]
                    if full_stream is not None:
                        if full_memory is None:
                            raw_writer.write(iq)
                            if segments and segments[-1][0] + segments[-1][2] == first:
                                segments[-1][2] += last - first
                            else:
                                segments.append([first, valid, last - first])
                        else:
                            full_memory[full_memory_used:full_memory_used+len(iq)] = iq
                            full_memory_used += len(iq)
                    valid += last - first
                    last_progress = time.monotonic()
                    if full_stream is None:
                        ring.append((first, iq))
                        while ring and ring[0][0] + len(ring[0][1]) // 4 <= last - one_second:
                            ring.popleft()
                        for _, begin, end, chunks in windows:
                            if first < end and last > begin:
                                chunks.append((first, iq))
                cursor = max(cursor, last)
                if not deferred:
                    for window in windows[:]:
                        if cursor >= window[2]:
                            submit(window)
                            windows.remove(window)
            while pending and pending[0].done():
                pending.popleft().result()
            now = time.monotonic()
            if now >= next_sensor:
                current_lock = lo_locked()
                if current_lock != locked:
                    record("lo_relocked" if current_lock else "lo_unlocked", cursor)
                    locked = current_lock
                next_sensor = now + 1
            if now >= next_progress:
                peak = raw_writer.peak if raw_writer else 0
                mode = f" s | S = stop | {free/1e9:.1f} GB free" if manual else f"/{args.seconds} s"
                print(f"{cursor / rate:.1f}{mode}, valid={valid}, queue_peak={peak}, events={dict(counts)}", flush=True)
                next_progress = now + 5
        else:
            reason = "timer"
    finally:
        # Only an explicit stop defines a successful open-ended window.
        if manual:
            expected = cursor
            report["seconds"] = cursor / rate
            windows = (excerpts(cursor) if cursor else []) + [
                (name, begin, min(end, cursor), chunks)
                for name, begin, end, chunks in windows if begin < cursor]
        finished = reason == ("manual" if manual else "timer") and cursor == expected and valid > 0
        report.update(stop_reason=reason, actual_seconds=cursor / rate, expected_samples=expected,
                      observed_samples=cursor, valid_samples=valid, missing_samples=expected - valid,
                      completeness_pct=100 * valid / expected if expected else 0, events=dict(counts),
                      window_complete=False)
        try:
            call("rx_streamer_issue_stream_cmd", command_types, rx,
                 c.byref(StreamCommand(111, 0, True, 0, 0.0)))
        finally:
            if deferred:
                report["write_queue_peak_blocks"] = raw_writer.peak
                raw_writer.finish()
                if full_stream.tell() != 4 * valid:
                    raise OSError("Raw IQ byte count does not match accepted samples")
        if full_memory is not None:
            print(f'RX stopped; writing {full_memory_used} buffered bytes', flush=True)
            full_stream.write(memoryview(full_memory)[:full_memory_used])
        if cursor < expected:
            event("unobserved_tail", cursor, missing_samples=expected - cursor)
        if deferred:
            print(f"RX stopped: {reason}; {cursor/rate:.6f}s, {4*valid} bytes flushed. Saving excerpts.", flush=True)
            with (args.output / args.full_file).open('rb') as raw:
                for name, begin, end, _ in windows:
                    save_excerpt(args.output, name, excerpt_blocks(raw, segments, begin, end), begin, end)
        else:
            for window in windows:
                if window[3]:
                    submit(window)
        for future in pending:
            future.result()
        report["window_complete"] = finished


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("uhd-bin", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("frequency", "rate", "bandwidth", "gain", "seconds"):
        parser.add_argument("--" + name, required=True, type=int)
    for name in ("subdevice", "antenna", "wire-format"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument('--full-file', help='Save received IQ; missing samples are not filled. Consult events.jsonl.')
    parser.add_argument('--peak', type=float, help='UHD sc8 scaling fraction, greater than 0 and at most 1')
    parser.add_argument('--buffer-full', action='store_true', help='Buffer full IQ in RAM and write after RX stops; disables excerpts')
    parser.add_argument("--serial", required=True)
    parser.add_argument("--control-stdin", action="store_true",
                        help="Receive S from field console over a private pipe")
    args = parser.parse_args()
    if args.seconds < 0 or (args.seconds == 0 and (not args.full_file or args.buffer_full)):
        parser.error("Use --seconds 0 with --full-file and without --buffer-full for manual stop")
    if args.buffer_full and not args.full_file:
        parser.error('--buffer-full requires --full-file')
    if args.peak is not None and (args.wire_format != 'sc8' or not 0 < args.peak <= 1):
        parser.error('--peak requires sc8 and 0 < peak <= 1')
    args.output.mkdir()
    report = {key: value for key, value in vars(args).items() if not isinstance(value, Path)}
    report.update(iq_format="little-endian int16 I,Q",
                  started_at=datetime.now().astimezone().isoformat(), status="failed")
    try:
        with os.add_dll_directory(str(args.uhd_bin)), ExitStack() as stack:
            stream = stack.enter_context((args.output / "events.jsonl").open("x", encoding="utf-8", buffering=1))

            def event(kind, sample, **details):
                row = {"event": kind, "window_sample": sample,
                       "logged_at": datetime.now().astimezone().isoformat(), **details}
                print(json.dumps(row), file=stream)

            poll = stop_reader(args.control_stdin) if args.control_stdin or not args.seconds else None
            collect(args, Uhd(args.uhd_bin), stack, report, event, poll)
        report["status"] = "complete" if report["window_complete"] else "incomplete"
    except (Exception, KeyboardInterrupt) as exc:
        report.update(window_complete=False, status="failed")
        report["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        report["ended_at"] = datetime.now().astimezone().isoformat()
        result = json.dumps(report, indent=2)
        (args.output / "summary.json").write_text(result, encoding="utf-8")
        print(result, flush=True)
    return int(report["status"] != "complete")


if __name__ == "__main__":
    raise SystemExit(main())
