"""Explicit local recording, live reading, summaries and CSV export."""
from __future__ import annotations

import argparse
from collections import Counter
import copy
import csv
import ctypes
from datetime import datetime, timedelta, timezone
import errno
from functools import cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import stat
import sys
import threading
import time
import uuid

from .asmond_models import SamplerRetryState, sampling_clock_gap, observation_is_fresh, observation_max_age_s, thermal_pressure_state
from .asmond_models import sampling_gap_limit_s as recording_gap_limit_s
from .asmond_process import read_processes
from .asmond_ports import COUNTER_KEYS as PORT_DIAGNOSTIC_KEYS, XHCI_COUNTER_KEYS


DEFAULT_RECORD_GROUPS = ("cpu", "power", "temperatures", "memory", "processes", "io", "battery")
OPTIONAL_GROUPS = ("memory_bandwidth", "ssd", "ports", "process_count")
GROUPS = DEFAULT_RECORD_GROUPS + OPTIONAL_GROUPS
COUNTERS = ("swapins", "swapouts", "compressions", "decompressions")
SCHEMA = 1
LOG_NAME = re.compile(r"records-\d{4}-\d{2}-\d{2}-(\d{6})\.jsonl")
MAX_LINE = 2 * 1024 * 1024
FOLLOW_SCHEMA = 1
FOLLOW_BATCH_BYTES = 8 * MAX_LINE
FOLLOW_MAX_FILES = 10000
STREAM_FORMAT = "recording_snapshot-v1"
MAX_STREAM_LINE = MAX_LINE + 8192
STREAM_STOP_SECONDS = 10.0


def groups_arg(text):
    selected = text.split(",")
    if not selected or any(item not in GROUPS for item in selected) or len(set(selected)) != len(selected):
        raise argparse.ArgumentTypeError("choose distinct comma-separated groups: " + ",".join(GROUPS))
    return tuple(selected)


def interval_arg(text):
    value = float(text)
    if not math.isfinite(value) or not 1 <= value <= 3600:
        raise argparse.ArgumentTypeError("record interval must be 1..3600 seconds")
    return value


def duration_arg(text):
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("duration must be positive finite seconds")
    return value


def follow_poll_arg(text):
    value = float(text)
    if not math.isfinite(value) or not 0.1 <= value <= 60:
        raise argparse.ArgumentTypeError("poll interval must be 0.1..60 seconds")
    return value


def follow_stale_arg(text):
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("stale-after must be positive finite seconds")
    return value


def add_parsers(subparsers):
    record = subparsers.add_parser("record", help="explicit local headless monitoring; no automatic restart")
    record.add_argument("--mock", action="store_true", default=argparse.SUPPRESS)
    record.add_argument("-i", "--interval", type=interval_arg, default=10.0, help="record interval in seconds (1..3600; default 10)")
    record.add_argument("--groups", type=groups_arg, default=DEFAULT_RECORD_GROUPS, help="comma-separated measurement groups")
    record.add_argument("--output-dir", type=Path, default=Path.home() / "Library/Logs/Asmond", help="parent of a new private session folder")
    record.add_argument("--duration", type=duration_arg, help="optional recording duration in seconds; otherwise stop with Ctrl+C")
    record.add_argument("--max-size-mib", type=int, default=256, help="total JSONL limit in MiB; stop, never delete (default 256)")
    follow = subparsers.add_parser("follow", help="read a local recording live as JSONL; no live sampling or network service")
    follow.add_argument("session", type=Path, help="existing recording session directory")
    follow.add_argument("--once", action="store_true", help="print the latest validated snapshot/status and exit")
    follow.add_argument("--poll-interval", type=follow_poll_arg, default=0.5, help="file polling interval in seconds (0.1..60)")
    follow.add_argument("--stale-after", type=follow_stale_arg, help="override freshness limit; default max(5 s, 2.5 x recorded interval), or 30 s without a header")
    stream = subparsers.add_parser("stream", help="stream group-selected snapshots to stdout; no recording files")
    stream.add_argument("--mock", action="store_true", default=argparse.SUPPRESS)
    stream.add_argument("--groups", type=groups_arg, default=("cpu", "memory"), help="measurement groups; default cpu,memory, no process list")
    stream.add_argument("-i", "--interval", type=interval_arg, default=2.0, help="acquisition interval in seconds (1..3600; default 2)")
    stream.add_argument("--duration", type=duration_arg, help="optional positive duration; otherwise runs until stopped")
    stream.add_argument("--format", choices=(STREAM_FORMAT,), default=STREAM_FORMAT)
    stream.add_argument("--capabilities", action="store_true", help="print the versioned stream contract without starting capture")
    summary = subparsers.add_parser("summary", help="summarize an existing recording session")
    summary.add_argument("session", type=Path)
    export = subparsers.add_parser("export", help="export a recording session into a new CSV folder")
    export.add_argument("session", type=Path)
    export.add_argument("--output-dir", type=Path, required=True, help="new directory; existing output is never overwritten")


def finite(value):
    try:
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None
    except OverflowError:
        return None


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def entry(kind, **values):
    return dict(schema=SCHEMA, type=kind, timestamp=timestamp(), monotonic_s=time.monotonic(), **values)


class SizeLimit(Exception):
    pass


class OutputPrivacyError(ValueError):
    pass


# Darwin sys/acl.h; check the opened item so the check and write refer to the same file.
ACL_TYPE_EXTENDED = 0x100
ACL_FIRST_ENTRY, ACL_NEXT_ENTRY = 0, -1
ACL_EXTENDED_DENY = 2


@cache
def output_acl_api():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    pointer = ctypes.c_void_p
    for name, result, arguments in (
        ("acl_get_fd_np", pointer, (ctypes.c_int, ctypes.c_int)),
        ("acl_get_entry", ctypes.c_int, (pointer, ctypes.c_int, ctypes.POINTER(pointer))),
        ("acl_get_tag_type", ctypes.c_int, (pointer, ctypes.POINTER(ctypes.c_int))),
        ("acl_free", ctypes.c_int, (pointer,)),
    ):
        function = getattr(lib, name)
        function.restype = result
        function.argtypes = arguments
    return lib


def require_private_output(fd):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise OutputPrivacyError("Output must be owned by you with no group or other permissions.")
    if sys.platform != "darwin":
        return
    error = "Could not verify macOS output permissions. Choose a private output directory."
    try:
        lib = output_acl_api()
    except (AttributeError, OSError):
        raise OutputPrivacyError(error) from None
    acl = lib.acl_get_fd_np(fd, ACL_TYPE_EXTENDED)
    if not acl:
        if ctypes.get_errno() == errno.ENOENT:  # Darwin returns ENOENT for an item with no ACL.
            return
        raise OutputPrivacyError(error)
    try:
        entry, tag = ctypes.c_void_p(), ctypes.c_int()
        index = ACL_FIRST_ENTRY
        while lib.acl_get_entry(acl, index, ctypes.byref(entry)) == 0:
            index = ACL_NEXT_ENTRY
            if lib.acl_get_tag_type(entry, ctypes.byref(tag)) != 0:
                raise OutputPrivacyError(error)
            if tag.value != ACL_EXTENDED_DENY:
                raise OutputPrivacyError("A macOS ACL grants access to the output. Choose a private output directory.")
        if ctypes.get_errno() != errno.EINVAL:  # End of a Darwin ACL.
            raise OutputPrivacyError(error)
    finally:
        lib.acl_free(acl)


def open_private_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require_private_output(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_private_file(path, mode, **options):
    parent_fd = open_private_directory(path.parent)
    try:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        require_private_output(fd)
        return os.fdopen(fd, mode, **options)
    except BaseException:
        os.close(fd)
        raise


class DailyWriter:
    """Private exclusive files, bounded total bytes, flushed complete JSONL rows."""
    def __init__(self, parent, limit):
        parent = Path(parent).expanduser().absolute()
        if parent.is_symlink():
            raise ValueError("output directory must not be a symlink")
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = parent.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("output directory must be owned by you and not group/world writable")
        self.directory = parent / ("asmond-record-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:12])
        self.directory.mkdir(mode=0o700)
        os.close(open_private_directory(self.directory))
        self.limit, self.total = limit, 0
        self.handle, self.day, self.sequence = None, None, 0

    def write(self, record, *, final=False):
        raw = (json.dumps(record, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(raw) > MAX_LINE or self.total + len(raw) > self.limit - (0 if final else 8192):
            raise SizeLimit("recording size limit reached")
        day = record["timestamp"][:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError("invalid record timestamp")
        if day != self.day and self.sequence >= FOLLOW_MAX_FILES:
            if not final:
                raise SizeLimit("recording file limit reached")
            # Use the reserved space in the last file for the terminal marker.
            day = self.day
        if self.handle is None or day != self.day:
            self.close()
            self.sequence += 1
            path = self.directory / f"records-{day}-{self.sequence:06d}.jsonl"
            self.handle = open_private_file(path, "wb")
            self.day = day
        self.handle.write(raw)
        self.handle.flush()
        self.total += len(raw)

    def close(self):
        if self.handle is not None:
            try:
                self.handle.close()
            finally:
                self.handle = None


class CounterRates:
    def __init__(self, interval):
        self.previous, self.interval = None, interval

    def read(self, memory):
        now, size = memory.vm_sampled_at, memory.vm_page_size_bytes
        counters = {key: memory.vm_pages.get(key) for key in COUNTERS}
        result = {"page_size_bytes": size, "sampled_at_monotonic_s": now}
        usable = memory.read_status.get("vm_stat") == "ok" and finite(now) is not None and isinstance(size, int) and size > 0
        before = self.previous
        elapsed = now - before[0] if usable and before is not None else None
        contiguous = elapsed is not None and 0 < elapsed <= recording_gap_limit_s(self.interval) and size == before[1]
        result["interval_s"] = elapsed if contiguous else None
        for key, value in counters.items():
            old = before[2].get(key) if before is not None else None
            valid = usable and isinstance(value, int) and not isinstance(value, bool) and value >= 0
            status = "unavailable" if not valid else "baseline" if before is None else "gap" if not contiguous else "baseline" if old is None else "reset" if value < old else "ok"
            delta = value - old if status == "ok" else None
            result[key] = {"pages_total": value if valid else None, "status": status,
                           "pages_delta": delta,
                           "pages_per_s": delta / elapsed if delta is not None else None,
                           "mib_equivalent_per_s": delta * size / elapsed / 1024**2 if delta is not None else None}
        self.previous = (now, size, {k: v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None for k, v in counters.items()}) if usable else None
        return result


class ProcessRanks:
    def __init__(self, interval):
        self.previous, self.interval = None, interval

    def reset(self):
        self.previous = None

    @staticmethod
    def valid_process(process):
        cpu_time = finite(process.cpu_time_s)
        return process.pid > 0 and bool(process.start_time) and cpu_time is not None and cpu_time >= 0

    def read(self, processes, now):
        before = self.previous
        elapsed = now - before[0] if before is not None else None
        contiguous = elapsed is not None and 0 < elapsed <= recording_gap_limit_s(self.interval)
        rows, current = [], {}
        for process in processes:
            cpu_time = finite(process.cpu_time_s)
            key = (process.pid, process.start_time)
            if not self.valid_process(process):
                continue
            current[key] = cpu_time
            old = before[1].get(key) if contiguous else None
            delta = cpu_time - old if old is not None and cpu_time >= old else None
            name = os.path.basename(process.command)
            name = "".join(char if char.isprintable() else "?" for char in name)[:256]
            rows.append({"pid": process.pid, "start_time": process.start_time, "name": name,
                         "cpu_pct": 100.0 * delta / elapsed if delta is not None else None,
                         "cpu_time_s": cpu_time, "cpu_status": "ok" if delta is not None else "baseline_or_reset",
                         "ram_pct": finite(process.mem_pct), "rss_bytes": process.rss_kib * 1024 if process.rss_kib >= 0 else None})
        self.previous = now, current
        return {"interval_s": elapsed if contiguous else None, "process_count": len(rows),
                "cpu_source": "delta of accumulated process CPU time / actual elapsed time; 100% per logical CPU",
                "memory_source": "ps RSS; shared pages can appear in multiple processes",
                "top_cpu": sorted((row for row in rows if row["cpu_pct"] is not None), key=lambda row: (-row["cpu_pct"], row["pid"]))[:10],
                "top_memory": sorted(rows, key=lambda row: (-(row["rss_bytes"] or 0), row["pid"]))[:10]}


class StreamFeed:
    """Reuse the existing parser/native stream with a bounded latest snapshot."""
    def __init__(self, backend, interval, mock, *, include_temperatures=True):
        self.backend, self.interval, self.mock = backend, interval, mock
        self.include_temperatures = include_temperatures
        self.cleanup_failed, self.failed_stream = False, None
        self.stop_event, self.lock = threading.Event(), threading.Lock()
        self.retry_wake = threading.Event()
        self.stream, self.latest = None, None
        self.generation = 0
        self.started = time.monotonic()
        self.status = "starting"
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        if not self.mock:
            self.thread.start()

    def _run(self):
        retry = SamplerRetryState()
        while not self.stop_event.is_set():
            with self.lock:
                generation = self.generation
            stream = None
            try:
                options = {} if self.include_temperatures else {"include_temperatures": False}
                stream = self.backend.PowerMetricsStream(int(self.interval * 1000), **options)
                with self.lock:
                    if generation != self.generation:
                        retry.reset()
                        continue
                    self.stream, self.started = stream, time.monotonic()
                if self.stop_event.is_set():
                    break
                for sample in stream.samples():
                    with self.lock:
                        if generation != self.generation or self.stop_event.is_set():
                            break
                        if self.backend.powermetrics_sample_is_usable(sample):
                            self.latest, self.status = (sample, time.monotonic()), "partial" if sample.warning else "ok"
                            retry.reset()
                        else:
                            self.latest, self.status = None, "unavailable"
                    if self.stop_event.is_set():
                        break
            except Exception:
                with self.lock:
                    if generation == self.generation:
                        self.latest, self.status = None, "unavailable"
            finally:
                stopped = stream is None
                if stream is not None:
                    stopped = False
                    try:
                        result = stream.stop()
                        stopped = result is not False and bool(getattr(stream, "shutdown_complete", True))
                    except Exception:
                        pass
                    if not stopped:
                        with self.lock:
                            self.cleanup_failed, self.failed_stream = True, stream
                        self.stop_event.set()
                with self.lock:
                    if self.stream is stream and stopped:
                        self.stream = None
                    if generation == self.generation:
                        self.latest, self.status = None, "unavailable"
            with self.lock:
                invalidated = generation != self.generation
                if self.stop_event.is_set():
                    break
                if not invalidated:
                    self.retry_wake.clear()
            if invalidated:
                retry.reset()
                continue
            if self.retry_wake.wait(retry.schedule()):
                retry.reset()

    def snapshot(self):
        if self.mock:
            # Take one generated sample without sleeping in a mock stream's
            # generator. No real readers or lingering mock worker on shutdown.
            stream = self.backend.MockStream(int(self.interval * 1000))
            try:
                return next(stream.samples()), {"status": "ok", "received_age_s": 0.0, "received_at_monotonic_s": time.monotonic()}
            finally:
                stream.stop()
        with self.lock:
            now = time.monotonic()
            last, status, stream, started = self.latest, self.status, self.stream, self.started
        age = now - last[1] if last is not None else None
        stale = not observation_is_fresh(last[1] if last is not None else started, now, observation_max_age_s(self.interval))
        if stale and stream is not None:
            self.invalidate(status="stale", expected_stream=stream)
        return (copy.deepcopy(last[0]) if last is not None and not stale else None,
                {"status": "stale" if stale else status, "received_age_s": age,
                 "received_at_monotonic_s": last[1] if last else None})

    def stop(self):
        """Retain an unresolved owner and report both thread and child status."""
        self.stop_event.set()
        with self.lock:
            self.retry_wake.set()
            stream = self.stream if self.stream is not None else self.failed_stream
        stopped = True
        if stream is not None:
            try:
                result = stream.stop()
                stopped = result is not False and bool(getattr(stream, "shutdown_complete", True))
            except Exception:
                stopped = False
        if self.thread.is_alive():
            self.thread.join(timeout=3)
        running = self.thread.is_alive()
        with self.lock:
            # A worker may have published its first owner while stop was joining.
            active = self.stream if self.stream is not None else self.failed_stream
        if active is not None and active is not stream:
            try:
                stopped = active.stop() is not False and bool(getattr(active, "shutdown_complete", True))
            except Exception:
                stopped = False
            stream = active
        complete = stopped and not running
        with self.lock:
            self.cleanup_failed = not complete
            if complete:
                if self.stream is stream:
                    self.stream = None
                if self.failed_stream is stream:
                    self.failed_stream = None
            elif stream is not None:
                self.failed_stream = stream
        return complete

    def invalidate(self, *, status="clock_gap", expected_stream=None):
        with self.lock:
            if expected_stream is not None and self.stream is not expected_stream:
                return
            stream = self.stream
            self.generation += 1
            self.retry_wake.set()
            self.latest, self.status, self.started = None, status, time.monotonic()
        if stream is not None:
            stream.stop()


def numeric_fields(obj, names):
    return {name: finite(getattr(obj, name)) for name in names}


# Stable physical identifiers are bounded by the native readers, not enumeration order.
MAX_CORES = 256
MAX_FANS = 16
MAX_PORTS = 17
MAX_PORT_DIAGNOSTICS = 33
CORE_ID = re.compile(r"[PEC](?:0|[1-9][0-9]{0,2})")
FAN_ID = re.compile(r"F[0-9A-F]Ac")
PORT_ID = re.compile(r"usb_c_(?:[1-9]|1[0-6])|magsafe")
SSD_COUNTERS = ("data_units_read", "data_units_written", "power_on_hours", "unsafe_shutdowns",
                "media_errors", "power_cycles", "error_log_entries")
TEMPERATURE_FIELDS = ("cpu_temp_avg_c", "cpu_temp_max_c", "gpu_temp_avg_c", "gpu_temp_max_c",
                      "gpu_die_temp_c", "cpu_peci_temp_c", "cpu_proximity_temp_c", "memory_proximity_temp_c",
                      "pch_die_temp_c", "ssd_temp_c", "pmu_temp_avg_c", "pmu_temp_max_c", "airport_temp_c",
                      "power_supply_temp_c", "trackpad_temp_c", "trackpad_actuator_temp_c", "temp_max_c", "fan_rpm")


def uint(value, bits):
    return value if type(value) is int and 0 <= value < 2**bits else None


def counter_text(value, bits):
    number = uint(value, bits)
    return str(number) if number is not None else None


def nonnegative(value):
    number = finite(value)
    return number if number is not None and number >= 0 else None


def percentage(value):
    number = nonnegative(value)
    return number if number is not None and number <= 100 else None


def explicit_bool(value):
    return value if type(value) is bool else None


def unique_named(rows, identity):
    """An ambiguous physical key publishes neither competing observation."""
    result, duplicate = {}, set()
    for row in rows:
        key = identity(row)
        if key is None:
            continue
        if key in result:
            duplicate.add(key)
        result[key] = row
    return {key: value for key, value in result.items() if key not in duplicate}


def core_identity(core):
    label = core.label
    return label if isinstance(label, str) and CORE_ID.fullmatch(label) and int(label[1:]) < MAX_CORES else None


def core_values(sample):
    if sample is None:
        return {}
    cores = unique_named(sample.cores, core_identity)
    if len(cores) > MAX_CORES:
        return {}
    return {key: {"usage_pct": percentage(core.usage_pct), "freq_mhz": nonnegative(core.freq_mhz)}
            for key, core in sorted(cores.items())}


def observed_source(record, stamp, origin, status, max_age):
    stamp = nonnegative(stamp)
    clock = time.monotonic()
    age = max(0.0, record["monotonic_s"] - stamp) if stamp is not None and stamp <= clock else None
    if status in {"ok", "partial"} and (age is None or not observation_is_fresh(stamp, clock, max_age)):
        status = "stale" if age is not None else "unavailable"
    return {"status": status, "source": origin, "sampled_at_monotonic_s": stamp if age is not None else None,
            "age_s": age, "max_age_s": max_age}


def storage_values(stats):
    result = {name: None for name in ("temperature_c", "critical_warning", "available_spare_pct",
                                      "spare_threshold_pct", "percentage_used", *SSD_COUNTERS)}
    if stats is not None:
        result["temperature_c"] = finite(stats.temperature_c)
        for name in ("critical_warning", "available_spare_pct", "spare_threshold_pct", "percentage_used"):
            number = uint(getattr(stats, name), 8)
            result[name] = number if name not in {"available_spare_pct", "spare_threshold_pct"} or number is None or number <= 100 else None
        result.update({name: counter_text(getattr(stats, name), 128) for name in SSD_COUNTERS})
    return result


def battery_values(stats, usb):
    values = numeric_fields(stats, ("power_mw", "temperature_c", "charge_pct", "health_pct", "cycle_count"))
    values.update(charging=explicit_bool(stats.charging), external_connected=explicit_bool(stats.external_connected),
                  input_source="AppleSmartBattery SystemPowerIn; no adapter-rating fallback")
    minutes = uint(stats.time_remaining_min, 16)
    values["time_remaining_min"] = minutes if minutes != 65535 else None
    for name in ("design_capacity", "max_capacity", "raw_max_capacity"):
        capacity = uint(getattr(stats, name), 53)
        values[name + "_mah"] = capacity if capacity is not None and capacity > 100 else None
    values["cycle_count"] = uint(stats.cycle_count, 53)
    values["input_kind"] = usb.input_kind if usb.external_connected is not False and usb.input_kind in {"magsafe", "usb-c", "ac"} else None
    input_fields = {"measured_input_v": "system_voltage_v", "measured_input_a": "system_current_a",
                    "measured_input_w": "system_power_w", "adapter_voltage_v": "adapter_voltage_v",
                    "adapter_current_a": "adapter_current_a", "adapter_contract_power_w": "adapter_contract_power_w",
                    "adapter_rated_power_w": "adapter_power_w"}
    values.update({name: nonnegative(getattr(usb, attr)) if usb.external_connected is not False else None
                   for name, attr in input_fields.items()})
    return values


def physical_port_id(label):
    if label == "MagSafe":
        return "magsafe"
    if isinstance(label, str) and re.fullmatch(r"USB-C (?:[1-9]|1[0-6])", label):
        return "usb_c_" + label.split()[-1]
    return None


def port_values(port):
    connected = explicit_bool(port.observed_connected)
    usb_port = physical_port_id(port.label) != "magsafe"
    data_query = usb_port and (port.data_link_query_supported or port.data_link_speed_bps is not None
                  or connected is True and port.transports_reported and port.cable_query_supported
                  and any(flag in port.active_transports for flag in ("USB2", "USB3")))
    values = {"connected": connected, "role": ("sink" if port.role == "sink" else "connected_other")
              if connected is True else "disconnected" if connected is False else None,
              "charge_query_supported": explicit_bool(port.charge_query_supported),
              "cable_query_supported": explicit_bool(port.cable_query_supported),
              "data_link_query_supported": True if data_query else None}
    for name in ("voltage_v", "current_a", "power_w", "max_power_w"):
        values[name] = nonnegative(getattr(port, name)) if connected is True else None
    speed = uint(port.data_link_speed_bps, 53)
    values["data_link_speed_bps"] = speed if usb_port and connected is True and speed else None
    for name, flag in (("usb2_active", "USB2"), ("usb3_active", "USB3"),
                       ("usb4_active", "USB4"), ("thunderbolt_active", "CIO"), ("dp_alt_mode_active", "DisplayPort")):
        # XHCI confirms an observed active USB3 path; absence of another
        # protocol there does not establish that it is inactive.
        if flag == "DisplayPort":
            values[name] = port.dp_alt_mode if connected is True else None
            continue
        values[name] = (flag in port.active_transports if usb_port and port.transports_reported and connected is True
                        else True if usb_port and connected is True and flag in port.active_transports else None)
    cable = port.cable_info if usb_port and connected is True else None
    values.update(cable_max_voltage_v=nonnegative(cable.max_voltage_v) if cable else None,
                  cable_max_power_w=nonnegative(cable.max_power_w) if cable else None,
                  cable_current_a={"3 A": 3, "5 A": 5}.get(cable.current_label) if cable else None,
                  cable_type=cable.cable_type if cable and cable.cable_type in {"active", "passive"} else None,
                  cable_pd_revision=cable.pd_revision if cable and cable.pd_revision in {"PD 2.0", "PD 3.0"} else None,
                  cable_speed_rating=cable.speed_label if cable and cable.speed_label in {"USB 2.0 / 480 Mb/s", "USB 3.2 / 5 Gb/s", "USB 3.2 / 10 Gb/s", "USB4 Gen 3", "USB4 Gen 4"} else None)
    return values


# Explicit allowlists: arbitrary IORegistry dictionary keys and raw trace data
# never become dynamic consumer field identities.
PORT_COUNTER_NAMES = frozenset(PORT_DIAGNOSTIC_KEYS) | frozenset(XHCI_COUNTER_KEYS) | {"Link error"}
PORT_COUNTER_IDS = {name: name.lower().replace(" ", "_") for name in PORT_COUNTER_NAMES}


def diagnostic_identity(port):
    physical = physical_port_id(port.label) if port.mapped else None
    if physical is None:
        return None
    if port.key == port.label:
        return "hpm_" + physical
    match = re.fullmatch(r"xhci:([0-9]+):[0-9a-f]{8}", port.key) if isinstance(port.key, str) else None
    if match and physical == "usb_c_" + match.group(1):
        return "xhci_" + physical
    return None


def diagnostic_values(identity, port):
    origin = "xhci" if identity.startswith("xhci_") else "hpm"
    counters = {}
    for name, value in port.counters.items():
        if name not in PORT_COUNTER_IDS:
            continue
        provider = "controller" if origin == "hpm" and port.counter_sources.get(name) == "controller" else origin
        counters[provider + "_" + PORT_COUNTER_IDS[name]] = counter_text(value, 64)
    return {"connected": explicit_bool(port.connected), "liquid_detected": explicit_bool(port.liquid_detected),
            "overcurrent_active": explicit_bool(port.overcurrent_active), "counters": counters}


def usb_values(usb):
    ports = unique_named(usb.ports, lambda port: physical_port_id(port.label))
    diagnostics = unique_named(usb.diagnostics, diagnostic_identity)
    active = usb.active_port
    active_id = physical_port_id(active.label) if active is not None else None
    if active_id not in ports or ports[active_id].observed_connected is not True or ports[active_id].role != "sink":
        active_id = None
    return {"active_port_id": active_id, "ports": {key: port_values(port) for key, port in sorted(ports.items())},
            "diagnostics": {key: diagnostic_values(key, port) for key, port in sorted(diagnostics.items())}}


def memory_values(memory, rates):
    page_size = memory.vm_page_size_bytes
    def page_bytes(key):
        value = memory.vm_pages.get(key)
        if memory.read_status.get("vm_stat") != "ok" or uint(page_size, 53) is None or not page_size or uint(value, 64) is None:
            return None
        return uint(value * page_size, 53)
    total = memory.total_bytes if memory.read_status.get("total") == "ok" else None
    active, wired = page_bytes("pages active"), page_bytes("pages wired down")
    used = memory.used_bytes if total is not None and memory.read_status.get("vm_stat") == "ok" else None
    pressure = 100.0 - memory.system_free_pct if memory.read_status.get("pressure") == "ok" and memory.system_free_pct is not None else None
    vm_ok = memory.read_status.get("vm_stat") == "ok"
    cached = uint(memory.vm_value(memory.cached_bytes, "file-backed pages", "pages purgeable"), 53) if vm_ok else None
    reclaimable = uint(memory.reclaimable_bytes, 53) if vm_ok else None
    free, speculative = page_bytes("pages free"), page_bytes("pages speculative")
    physical = (uint(memory.physical_used_bytes, 53) if total is not None and free is not None
                and speculative is not None and free + speculative <= total else None)
    level = memory.pressure_level if memory.pressure_state is not None else None
    return {"total_bytes": total, "used_bytes": used, "used_pct": 100 * used / total if used is not None and total else None,
            "active_bytes": active, "wired_bytes": wired, "compressed_bytes": page_bytes("pages occupied by compressor"),
            "free_bytes": page_bytes("pages free"), "file_backed_bytes": page_bytes("file-backed pages"),
            "speculative_bytes": page_bytes("pages speculative"), "cached_bytes": cached, "reclaimable_bytes": reclaimable,
            "physical_used_bytes": physical, "physical_used_pct": 100 * physical / total if physical is not None and total else None,
            "pressure_level": level, "pressure_state": memory.pressure_state,
            "swap_free_bytes": uint(memory.swap_free_bytes, 53) if memory.read_status.get("swap") == "ok" else None,
            "uncompressed_bytes_in_compressor": page_bytes("pages stored in compressor"),
            "swap_used_bytes": memory.swap_used_bytes if memory.read_status.get("swap") == "ok" else None,
            "swap_total_bytes": memory.swap_total_bytes if memory.read_status.get("swap") == "ok" else None,
            "pressure_pct": pressure, "pressure_source": "100 - memory_pressure reported system free %; not native pressure level",
            "used_source": "sysctl hw.memsize - vm_stat free - file-backed pages",
            "read_status": dict(memory.read_status), "activity": rates.read(memory)}


class Capture:
    def __init__(self, backend, args, feed):
        self.backend, self.args, self.feed = backend, args, feed
        self.cpu_before, self.io_before = None, None
        self.cpu_at = None
        self.last_clock = None
        self.mock_process_at, self.mock_process_cpu_times = None, {}
        self.rates, self.ranks = CounterRates(args.interval), ProcessRanks(args.interval)
        self.bandwidth = (backend.MemoryBandwidthSampler(enabled=backend.HOST_MACHINE == "arm64")
                          if not args.mock and "memory_bandwidth" in args.groups else None)
        wants_storage = "ssd" in args.groups or "temperatures" in args.groups and (
            backend.HOST_MACHINE == "x86_64" or "power" in args.groups)
        self.storage = backend.StorageTemperatureCache() if not args.mock and wants_storage else None
    def close(self):
        try:
            if self.bandwidth is not None:
                self.bandwidth.close()
        finally:
            # Independently owned readers must still be retired when one
            # native release fails.
            storage_closed = self.storage is None or self.storage.close()
        return storage_closed

    def wait_for_next(self, remaining, wait, next_capture):
        # A long interval can outlive the 30 s SMART cache. Start one refresh
        # shortly before the next capture, without polling during the interval.
        if self.storage is not None and next_capture and self.args.interval >= 20 and remaining > 5:
            if wait(remaining - 5):
                return
            self.storage.snapshot()
            remaining = 5
        wait(remaining)

    def read_storage(self, record):
        status, stamp = "unavailable", None
        if self.args.mock:
            stats = self.backend.mock_metric_sample(time.monotonic()).ssd
            stamp, status = (stats.sampled_at, "ok") if stats else (None, "unavailable")
        elif self.storage is not None:
            self.storage.snapshot(wait_s=0.5 if self.args.interval >= 20 else 0.0)
            stats, stamp, status = self.storage.health_observation()
        else:
            stats = None
        values = storage_values(stats)
        if status == "ok" and not any(value is not None for value in values.values()):
            status = "unavailable"
        source = observed_source(record, stamp, "generated mock" if self.args.mock else "internal NVMe SMART", status, 30.0)
        if source["status"] != "ok":
            values = storage_values(None)
        return values, source

    def read_bandwidth(self, record):
        stats = (self.backend.mock_memory_bandwidth(time.monotonic()) if self.args.mock
                 else self.bandwidth.read(self.args.interval))
        values = {name: nonnegative(getattr(stats, name)) for name in ("read_bps", "write_bps")}
        status = stats.status or ("ok" if all(value is not None for value in values.values()) else "unavailable")
        source = observed_source(record, stats.sampled_at, stats.source, status, observation_max_age_s(self.args.interval))
        if source["status"] != "ok":
            values = dict.fromkeys(values)
        return values, source

    def read_temperatures(self, sample, pm_source, record, storage_values_pair):
        b, args = self.backend, self.args
        current = sample if sample is not None else b.mock_metric_sample(time.monotonic()) if args.mock else b.MetricSample()
        stamp = time.monotonic() if args.mock else pm_source.get("received_at_monotonic_s")
        source_name = "generated mock" if args.mock else "powermetrics"
        observations = {name: (source_name, stamp) for name in (*TEMPERATURE_FIELDS, "soc_temp_c", "thermal_pressure", "throttled")
                        if getattr(current, name) is not None and stamp is not None}
        if current.fan_rpms and stamp is not None:
            observations["fan_rpms"] = (source_name, stamp)
        if not args.mock:
            b.apply_hid_temperatures(current, include_storage=False, observations=observations,
                                     smc_only=b.is_intel_sample(current) and current.soc_temp_c is not None and current.temp_max_c is not None)
        if storage_values_pair is not None:
            storage, storage_source = storage_values_pair
            current.ssd_temp_c = storage["temperature_c"]
            record["sources"]["temperatures.ssd_temp_c"] = dict(storage_source)
            if current.ssd_temp_c is None:
                record["sources"]["temperatures.ssd_temp_c"]["status"] = "unavailable"
            observations.pop("ssd_temp_c", None)
        values = numeric_fields(current, TEMPERATURE_FIELDS)
        if current.ssd_temp_c is not None:
            values["ssd_source"] = "NVMe SMART; one explicitly internal device; cache up to 30s"
        if current.pmu_temp_source:
            values["pmu_source"] = current.pmu_temp_source
        values.update(source=current.temperature_source, hotspot_source=current.temp_max_source,
                      cpu_max_label=current.cpu_temp_max_label,
                      thermal_pressure=current.thermal_pressure if isinstance(current.thermal_pressure, str)
                      and len(current.thermal_pressure) <= 40 and current.thermal_pressure.isprintable() else None,
                      throttled=explicit_bool(current.throttled),
                      thermal_pressure_state=thermal_pressure_state(current.thermal_pressure),
                      throttle_reason_reported=True if current.throttle_reasons else None,
                      performance_limit_reason_reported=True if current.performance_limit_reasons else None,
                      fan_rpms={key: nonnegative(value) for key, value in current.fan_rpms.items()
                                if isinstance(key, str) and FAN_ID.fullmatch(key)})
        for name in ("thermal_pressure_state", "throttle_reason_reported", "performance_limit_reason_reported"):
            if values[name] is not None and stamp is not None:
                observations[name] = (source_name, stamp)
        for name, (origin, acquired) in observations.items():
            if name in values and values[name] is not None:
                record["sources"][f"temperatures.{name}"] = observed_source(
                    record, acquired, origin, "ok", observation_max_age_s(args.interval))
        return values

    def finish_source_ages(self, record):
        # A long subsequent read may consume the remaining cache lifetime.
        # Keep the original timestamps, but never export expired new values.
        now = time.monotonic()
        for name, source in record["sources"].items():
            if "max_age_s" not in source:
                continue
            stamp = source.get("sampled_at_monotonic_s")
            if source["status"] in {"ok", "partial"}:
                if observation_is_fresh(stamp, now, source["max_age_s"]):
                    continue
                source["status"] = "stale"
            elif source["status"] not in {"stale", "unavailable"}:
                continue
            group, _, field = name.partition(".")
            values = record["groups"].get(group)
            if values is None:
                continue
            if group in {"ssd", "memory_bandwidth"} or not field and group == "ports":
                record["groups"][group] = None
            elif group == "temperatures" and field in values:
                values[field] = {} if field == "fan_rpms" else None
        temperatures = record["groups"].get("temperatures")
        if temperatures is not None:
            if temperatures.get("ssd_temp_c") is None:
                temperatures.pop("ssd_source", None)
            if temperatures.get("temp_max_c") is None:
                temperatures["hotspot_source"] = None
            if temperatures.get("cpu_temp_max_c") is None:
                temperatures["cpu_max_label"] = None
            if temperatures.get("pmu_temp_avg_c") is None and temperatures.get("pmu_temp_max_c") is None:
                temperatures.pop("pmu_source", None)
            has_value = any(temperatures.get(name) is not None for name in (*TEMPERATURE_FIELDS, "throttled", "thermal_pressure", "performance_limit_reason_reported")) or bool(temperatures["fan_rpms"])
            if not has_value:
                record["sources"]["temperatures"]["status"] = "unavailable"



    def read(self):
        b, args = self.backend, self.args
        result = entry("sample", groups={}, sources={})
        groups, sources = result["groups"], result["sources"]
        clock = (time.time(), time.monotonic())
        result["observation_gap"] = None
        gap = sampling_clock_gap(self.last_clock, clock, args.interval) if self.last_clock is not None else None
        if gap is not None:
            wall_delta, monotonic_delta = gap
            result["observation_gap"] = {"wall_elapsed_s": wall_delta, "monotonic_elapsed_s": monotonic_delta,
                                         "source": "observed clock discontinuity or long sampling pause; cause not inferred"}
            self.cpu_before, self.io_before = None, None
            self.rates.previous = None
            self.ranks.reset()
            if self.storage is not None:
                self.storage.invalidate()
            if self.bandwidth is not None:
                self.bandwidth.reset()
            if self.feed is not None:
                self.feed.invalidate()
        self.last_clock = clock
        sample, pm_source = self.feed.snapshot() if self.feed else (None, {"status": "not_requested"})
        def acquire(name, action):
            start = time.monotonic()
            try:
                groups[name] = action()
                sources[name] = {"status": "ok"}
            except Exception as exc:
                groups[name] = None
                sources[name] = {"status": "unavailable", "error": type(exc).__name__}
            sources[name].update(start_monotonic_s=start, end_monotonic_s=time.monotonic())

        if "power" in args.groups:
            groups["power"] = numeric_fields(sample, ("soc_power_mw", "cpu_power_mw", "gpu_power_mw", "ane_power_mw", "ram_power_mw", "media_power_mw")) if sample else None
            if groups["power"] is not None:
                groups["power"]["total_label"] = b.total_power_label(sample)
                groups["power"]["telemetry_source"] = sample.telemetry_source
            sources["power"] = dict(pm_source)
            if sample is not None and all(value is None for key, value in groups["power"].items() if key.endswith("_mw")):
                sources["power"]["status"] = "no_data"
        if "cpu" in args.groups:
            def cpu():
                current = b.read_cpu_load_snapshot() if not args.mock else None
                now = time.monotonic()
                cpu_sample = (sample if sample is not None else b.mock_metric_sample(now)) if args.mock else sample
                if self.cpu_at is not None and now - self.cpu_at > recording_gap_limit_s(args.interval):
                    self.cpu_before = None
                value = b.cpu_usage_from_snapshots(self.cpu_before, current) if not args.mock else (
                    b.current_cpu_usage(cpu_sample))
                self.cpu_before, self.cpu_at = current, now
                return {"host_usage_pct": value, "source": "generated mock" if args.mock else "Mach host CPU-time deltas; 0..100% host average",
                        "gpu_usage_pct": finite(cpu_sample.gpu_usage_pct) if cpu_sample else None,
                        "ane_usage_pct": percentage(cpu_sample.ane_usage_pct) if cpu_sample else None,
                        "media_usage_pct": percentage(cpu_sample.media_usage_pct) if cpu_sample else None,
                        "p_usage_pct": finite(cpu_sample.p_usage_pct) if cpu_sample else None,
                        "e_usage_pct": finite(cpu_sample.e_usage_pct) if cpu_sample else None,
                        "p_freq_mhz": finite(cpu_sample.p_freq_mhz) if cpu_sample else None,
                        "e_freq_mhz": finite(cpu_sample.e_freq_mhz) if cpu_sample else None,
                        "gpu_freq_mhz": finite(cpu_sample.gpu_freq_mhz) if cpu_sample else None,
                        "gpu_source": "generated mock" if args.mock else pm_source["status"],
                        "cores": core_values(cpu_sample)}
            acquire("cpu", cpu)
            sources["cpu"]["powermetrics"] = pm_source
            if groups["cpu"] is None:
                self.cpu_before = None
        storage = None
        if "ssd" in args.groups or self.storage is not None:
            try:
                storage = self.read_storage(result)
            except Exception as exc:
                storage = storage_values(None), {"status": "unavailable", "error": type(exc).__name__}
        if "ssd" in args.groups:
            groups["ssd"], sources["ssd"] = storage
        if "temperatures" in args.groups:
            acquire("temperatures", lambda: self.read_temperatures(sample, pm_source, result, storage))
            sources["temperatures"]["powermetrics"] = pm_source
            if groups["temperatures"] is not None and not any(value is not None for key, value in groups["temperatures"].items()
                    if key in TEMPERATURE_FIELDS or key in {"thermal_pressure", "throttled", "performance_limit_reason_reported"}) and not groups["temperatures"]["fan_rpms"]:
                sources["temperatures"]["status"] = "unavailable"
        if "memory" in args.groups:
            def memory():
                stats = b.mock_memory_stats(time.monotonic()) if args.mock else b.read_memory_stats()
                if args.mock:
                    stats.vm_page_size_bytes, stats.vm_sampled_at = 4096, time.monotonic()
                    stats.vm_pages = {"pages active": stats.active_bytes // 4096, "pages wired down": stats.wired_bytes // 4096,
                                      "pages free": stats.free_bytes // 4096, "pages speculative": 0,
                                      "file-backed pages": stats.file_backed_bytes // 4096, "pages purgeable": 0,
                                      "pages occupied by compressor": stats.compressed_bytes // 4096,
                                      "pages stored in compressor": stats.compressed_bytes // 2048, **dict.fromkeys(COUNTERS, 0)}
                    stats.read_status = dict.fromkeys(("total", "vm_stat", "pressure", "swap"), "ok")
                return memory_values(stats, self.rates)
            acquire("memory", memory)
            if groups["memory"] is None:
                self.rates.previous = None
            else:
                statuses = list(groups["memory"]["read_status"].values())
                sources["memory"]["status"] = "ok" if statuses and all(value == "ok" for value in statuses) else "partial" if "ok" in statuses else "unavailable"
                for name, status in groups["memory"]["read_status"].items():
                    sources[f"memory.{name}"] = {"status": status}
                level_available = groups["memory"]["pressure_level"] is not None
                sources["memory.pressure_level"] = {"status": "ok" if level_available else "unavailable"}
                if level_available and sources["memory"]["status"] == "unavailable":
                    sources["memory"]["status"] = "partial"
                for name in (*groups["memory"]["read_status"], "pressure_level"):
                    sources[f"memory.{name}"]["start_monotonic_s"] = sources["memory"]["start_monotonic_s"]
        if "memory_bandwidth" in args.groups:
            try:
                groups["memory_bandwidth"], sources["memory_bandwidth"] = self.read_bandwidth(result)
            except Exception as exc:
                if self.bandwidth is not None:
                    self.bandwidth.reset()
                groups["memory_bandwidth"] = None
                sources["memory_bandwidth"] = {"status": "unavailable", "error": type(exc).__name__}
        if "processes" in args.groups or "process_count" in args.groups:
            def processes():
                if args.mock:
                    now = time.monotonic()
                    processes = b.mock_processes(now)
                    elapsed = max(0.0, now - self.mock_process_at) if self.mock_process_at is not None else 0.0
                    accumulated = {}
                    for process in processes:
                        process.start_time = "generated-mock-start"
                        key = process.pid, process.start_time
                        # Integrate the demo rate; uptime * current rate is not
                        # an accumulated counter when the workload changes.
                        process.cpu_time_s = self.mock_process_cpu_times.get(key, 0.0) + elapsed * process.cpu_pct / 100
                        accumulated[key] = process.cpu_time_s
                    self.mock_process_at, self.mock_process_cpu_times = now, accumulated
                else:
                    processes = read_processes(include_cpu_time=True, strict=True)
                    now = time.monotonic()
                return processes, now
            # One snapshot even when both groups are selected. Count-only
            # mode never serializes a process identity or calculates rankings.
            start = time.monotonic()
            try:
                rows, now = processes()
                if "processes" in args.groups:
                    groups["processes"] = self.ranks.read(rows, now)
                if "process_count" in args.groups:
                    groups["process_count"] = {"process_count": sum(self.ranks.valid_process(row) for row in rows)}
                source = {"status": "ok", "start_monotonic_s": start, "end_monotonic_s": time.monotonic()}
            except Exception as exc:
                self.ranks.reset()
                source = {"status": "unavailable", "error": type(exc).__name__}
                for name in ("processes", "process_count"):
                    if name in args.groups:
                        groups[name] = None
            for name in ("processes", "process_count"):
                if name in args.groups:
                    sources[name] = dict(source)
        if "io" in args.groups:
            def io():
                if args.mock:
                    stats = b.mock_io_stats(time.monotonic())
                else:
                    current = b.read_io_snapshot()
                    stats = b.io_stats_from_snapshots(self.io_before, current, max_gap_s=recording_gap_limit_s(args.interval))
                    self.io_before = current
                return numeric_fields(stats, ("disk_read_bps", "disk_write_bps", "net_in_bps", "net_out_bps"))
            acquire("io", io)
            if groups["io"] is None:
                self.io_before = None
            elif not args.mock and self.io_before.failed_readers:
                failed = self.io_before.failed_readers
                sources["io"]["status"] = "unavailable" if len(failed) == 2 else "partial"
                sources["io"]["error"] = ", ".join(failed)
                if len(failed) == 2:
                    groups["io"] = None
            elif all(value is None for value in groups["io"].values()):
                sources["io"]["status"] = "baseline_or_reset"
            if groups["io"] is None:
                for name in ("disk", "network"):
                    sources[f"io.{name}"] = {"status": "unavailable"}
            else:
                for name, fields in (("disk", ("disk_read_bps", "disk_write_bps")),
                                     ("network", ("net_in_bps", "net_out_bps"))):
                    failed = not args.mock and name in self.io_before.failed_readers
                    status = "unavailable" if failed else "ok" if all(groups["io"][key] is not None for key in fields) else "baseline_or_reset"
                    observed = (sources["io"]["start_monotonic_s"] if args.mock else
                                self.io_before.disk_sampled_at if name == "disk" else self.io_before.net_sampled_at)
                    sources[f"io.{name}"] = {"status": status, "sampled_at_monotonic_s": observed}
        if "battery" in args.groups or "ports" in args.groups:
            start = time.monotonic()
            try:
                if args.mock:
                    stats, usb = b.mock_battery_stats(start), b.mock_usb_c_stats(start)
                elif "ports" in args.groups:
                    stats, usb = b.read_charge_stats(include_usb_details=True, include_device_details=False,
                                                    include_battery_temperature="battery" in args.groups)
                else:
                    stats, usb = b.read_charge_stats(include_usb_details=False)
            except Exception as exc:
                for name in ("battery", "ports"):
                    if name in args.groups:
                        groups[name] = None
                        sources[name] = {"status": "unavailable", "error": type(exc).__name__}
            else:
                if "battery" in args.groups:
                    acquire("battery", lambda: battery_values(stats, usb))
                    sources["battery"]["start_monotonic_s"] = start
                    if groups["battery"] is not None and not any(value is not None for key, value in groups["battery"].items() if key != "input_source"):
                        sources["battery"]["status"] = "no_data"
                if "ports" in args.groups:
                    acquire("ports", lambda: usb_values(usb))
                    if groups["ports"] is not None:
                        present = bool(groups["ports"]["ports"] or groups["ports"]["diagnostics"])
                        sources["ports"] = observed_source(result, start, "generated mock" if args.mock else "IORegistry port observation",
                                                           "ok" if present else "unavailable", observation_max_age_s(args.interval))
        self.finish_source_ages(result)
        result["completed_at_monotonic_s"] = time.monotonic()
        result["collection_seconds"] = result["completed_at_monotonic_s"] - result["monotonic_s"]
        return result


class Events:
    def __init__(self, thresholds):
        self.previous, self.thresholds = {}, thresholds

    def read(self, record):
        states = {"source." + key: source["status"] for key, source in record["sources"].items()}
        # Report a missing source once, without retaining its key indefinitely.
        for key in self.previous:
            if key.startswith("source.") and key not in states:
                states[key] = "unavailable"
        groups = record["groups"]
        temp, memory, battery = (groups.get(name) or {} for name in ("temperatures", "memory", "battery"))
        def threshold(key, value, limit, enabled, *, inclusive=True):
            if enabled:
                if value is None:
                    states[key] = "unavailable"
                else:
                    active = value >= limit if inclusive else value > limit
                    states[key] = "active" if active else "clear"
        threshold("temperature_high", temp.get("temp_max_c"), self.thresholds[0], "temperatures" in groups and self.thresholds[0] > 0)
        threshold("swap_used_high", memory.get("swap_used_bytes"), self.thresholds[1], "memory" in groups and self.thresholds[1] > 0)
        drain = battery.get("power_mw")
        threshold("battery_drain_high", -drain if drain is not None else None, self.thresholds[2], "battery" in groups, inclusive=False)
        if "temperatures" in groups:
            throttled = temp.get("throttled")
            states["throttled"] = "unavailable" if throttled is None else "active" if throttled else "clear"
        events = []
        for key, state in states.items():
            old = self.previous.get(key)
            if old != state:
                events.append(entry("event", event=key, state=state, previous_state=old,
                                    observed_sample_timestamp=record["timestamp"]))
        self.previous = {key: state for key, state in states.items()
                         if not key.startswith("source.") or key[7:] in record["sources"]}
        if record.get("observation_gap") is not None:
            events.append(entry("event", event="observation_gap", state="observed", details=record["observation_gap"], observed_sample_timestamp=record["timestamp"]))
        return events


def run_record(args, backend):
    if not 1 <= args.max_size_mib <= 1024 * 1024:
        backend.print_console("max-size-mib must be 1..1048576", file=backend.sys.stderr)
        return 2
    if not args.mock and (backend.platform.system() != "Darwin" or os.geteuid() == 0):
        backend.print_console("Run recording as a normal macOS user; only powermetrics may use sudo.", file=backend.sys.stderr)
        return 2
    writer, feed, keeper, capture = None, None, None, None
    header_written = False
    handlers = {}
    stopped_by = None
    interruptible = False
    reason, code, count = "completed", 0, 0

    def request_stop(signum, _frame):
        nonlocal stopped_by
        if stopped_by is None:
            stopped_by = signum
        if interruptible:
            raise KeyboardInterrupt

    def interruptible_call(function, *parameters):
        nonlocal interruptible
        try:
            interruptible = True
            if stopped_by is not None:
                raise KeyboardInterrupt
            return function(*parameters)
        finally:
            interruptible = False

    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                handlers[signum] = signal.signal(signum, request_stop)
        writer = DailyWriter(args.output_dir, args.max_size_mib * 1024**2)
        thresholds = backend.alert_thresholds(args)
        writer.write(entry("session_start", version=backend.VERSION, mock=args.mock, groups=args.groups,
                           system={"source": "generated mock"} if args.mock else {"macos": backend.platform.mac_ver()[0], "machine": backend.HOST_MACHINE, "python": backend.platform.python_version()},
                           interval_s=args.interval, max_jsonl_bytes=writer.limit,
                           thresholds={"temperature_high_c": thresholds[0], "swap_used_high_bytes": thresholds[1], "battery_drain_high_mw": thresholds[2]},
                           notes={"units": "bytes, seconds, mW, degrees C, percent; field suffixes are authoritative",
                                  "swap_activity": "reported compressed-swap page equivalents, includes maintenance; not physical SSD throughput",
                                  "compression_activity": "uncompressed-page equivalents, not compressed byte volume",
                                  "processes": "two independent top-10 rankings; names/PID/start time, no argv/user/full paths",
                                  "timestamps": "UTC wall clock and monotonic; sequential acquisition; receive age; events mark observations, not hardware occurrence times",
                                  "privacy": "local sensitive recording, not an anonymized public support report"}))
        header_written = True
        backend.print_console(f"Recording to {writer.directory} (Ctrl+C stops; no automatic restart)")
        if "power" in args.groups and stopped_by is None:
            if not args.mock:
                interruptible_call(backend.ensure_powermetrics_access, args)
                if stopped_by is None:
                    keeper = backend.SudoKeeper()
                    keeper.start()
            if stopped_by is None:
                feed = StreamFeed(backend, args.interval, args.mock, include_temperatures=False)
                feed.start()
        capture = Capture(backend, args, feed)
        events = Events(thresholds)
        start = time.monotonic()
        while stopped_by is None:
            begin = time.monotonic()
            if args.duration is not None and begin - start >= args.duration:
                break
            record = capture.read()
            if feed is not None and feed.cleanup_failed:
                reason, code = "cleanup_error", 1
                break
            validate_record(record)
            writer.write(record)
            count += 1
            for event in events.read(record):
                writer.write(event)
            remaining = args.interval - (time.monotonic() - begin)
            next_capture = args.duration is None or begin - start + args.interval < args.duration
            if args.duration is not None:
                remaining = min(remaining, args.duration - (time.monotonic() - start))
            interruptible_call(capture.wait_for_next, max(0, remaining), time.sleep, next_capture)
    except KeyboardInterrupt:
        if stopped_by is None:
            stopped_by = signal.SIGINT
    except SizeLimit:
        reason, code = "size_limit", 0
    except SystemExit:
        reason, code = "authorization_failed", 1
    except (OSError, ValueError) as exc:
        reason, code = "write_or_configuration_error", 1
        detail = str(exc) if isinstance(exc, OutputPrivacyError) else type(exc).__name__
        backend.print_console(f"Recording stopped: {detail}", file=backend.sys.stderr)
    except Exception as exc:
        reason, code = "recording_error", 1
        backend.print_console(f"Recording stopped: {type(exc).__name__}", file=backend.sys.stderr)
    finally:
        try:
            if capture is not None:
                try:
                    if capture.close() is False:
                        reason, code = "cleanup_error", 1
                except Exception:
                    reason, code = "cleanup_error", 1
            for resource in (feed, keeper):
                if resource is not None:
                    try:
                        if resource.stop() is False:
                            reason, code = "cleanup_error", 1
                    except Exception:
                        reason, code = "cleanup_error", 1
            if stopped_by is not None and reason in {"completed", "authorization_failed"}:
                reason, code = ("interrupted", 130) if stopped_by == signal.SIGINT else ("terminated", 0)
            if writer is not None:
                try:
                    if header_written:
                        writer.write(entry("session_end", reason=reason, samples=count, jsonl_bytes_before_end=writer.total), final=True)
                except (OSError, ValueError, SizeLimit):
                    reason, code = "finalization_error", 1
                finally:
                    try:
                        writer.close()
                    except OSError:
                        reason, code = "finalization_error", 1
                if reason == "finalization_error":
                    backend.print_console("Recording finalization failed.", file=backend.sys.stderr)
                backend.print_console(f"Recording stopped: {reason}; {count} samples; {writer.directory}")
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
    return code


def csv_value(value):
    if value is None:
        return ""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def flatten(value, prefix=""):
    if not isinstance(value, dict):
        if not isinstance(value, (list, tuple)):
            yield prefix, value
        return
    for key, item in value.items():
        name = f"{prefix}.{key}" if prefix else key
        yield from flatten(item, name)


def validate_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value):
        raise ValueError("invalid recording timestamp")
    datetime.fromisoformat(value.replace("Z", "+00:00"))


def validate_record(record):
    def tree(value, depth=0):
        if depth > 16:
            raise ValueError("recording nesting limit exceeded")
        if isinstance(value, dict):
            if len(value) > 2048:
                raise ValueError("too many recording fields")
            for key, item in value.items():
                if len(key) > 256:
                    raise ValueError("recording key too long")
                tree(item, depth + 1)
        elif isinstance(value, list):
            if len(value) > 256:
                raise ValueError("recording list too long")
            for item in value:
                tree(item, depth + 1)
        elif isinstance(value, (int, float)) and not isinstance(value, bool) and finite(value) is None:
            raise ValueError("nonfinite recording number")

    tree(record)
    if not isinstance(record, dict) or type(record.get("schema")) is not int or record["schema"] != SCHEMA or record.get("type") not in {"session_start", "sample", "event", "session_end"}:
        raise ValueError("unsupported recording schema")
    validate_timestamp(record.get("timestamp"))
    if finite(record.get("monotonic_s")) is None:
        raise ValueError("invalid recording clock")
    if record["type"] != "sample":
        if record["type"] == "session_start":
            if not isinstance(record.get("version"), str) or not isinstance(record.get("groups"), list) or any(group not in GROUPS for group in record["groups"]):
                raise ValueError("invalid recording header")
            if finite(record.get("interval_s")) is None or type(record.get("max_jsonl_bytes")) is not int:
                raise ValueError("invalid recording limits")
        if record["type"] == "session_end" and not isinstance(record.get("reason"), str):
            raise ValueError("invalid recording end")
        if record["type"] == "event":
            if not isinstance(record.get("event"), str) or not isinstance(record.get("state"), str):
                raise ValueError("invalid recording event")
            if record.get("observed_sample_timestamp") is not None:
                validate_timestamp(record["observed_sample_timestamp"])
        return
    groups = record.get("groups")
    if not isinstance(groups, dict) or any(key not in GROUPS or value is not None and not isinstance(value, dict) for key, value in groups.items()):
        raise ValueError("malformed recording groups")
    if not isinstance(record.get("sources", {}), dict):
        raise ValueError("invalid recording sources")
    strings = {"source", "ssd_source", "pmu_source", "pressure_source", "used_source", "cpu_source", "gpu_source", "input_source", "memory_source", "total_label", "telemetry_source", "hotspot_source", "cpu_max_label", "thermal_pressure", "status", "error", "start_time", "name", "cpu_status", "state"}
    maps = {("cpu", "cores"), ("temperatures", "fan_rpms"), ("memory", "activity"), ("memory", "read_status")}
    port_maps = {("ports", "ports"), ("ports", "diagnostics")}
    port_bools = {"connected", "liquid_detected", "overcurrent_active", "charge_query_supported",
                  "cable_query_supported", "data_link_query_supported", "usb2_active", "usb3_active",
                  "usb4_active", "thunderbolt_active", "dp_alt_mode_active"}
    new_bools = {"throttle_reason_reported", "performance_limit_reason_reported"}
    enum_fields = {("memory", "pressure_state"), ("temperatures", "thermal_pressure_state"), ("ports", "active_port_id"), ("battery", "input_kind")}

    def bounded_counter(value, bits):
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,38}", value) or int(value) >= 2**bits):
            raise ValueError("invalid exact counter")

    def checked_port_map(value, path):
        ports = path == ("ports", "ports")
        maximum = MAX_PORTS if ports else MAX_PORT_DIAGNOSTICS
        if len(value) > maximum:
            raise ValueError("too many physical port entries")
        for identity, item in value.items():
            physical = identity if ports else identity.partition("_")[2]
            match = PORT_ID.fullmatch(physical)
            if not match or not ports and (not identity.startswith(("hpm_", "xhci_")) or identity == "xhci_magsafe") or not isinstance(item, dict):
                raise ValueError("invalid physical port entry")
            metrics(item, (*path, identity))


    def metrics(value, path):
        for key, item in value.items():
            location = (*path, key)
            expected_map = location in maps or path == ("cpu", "cores") or path == ("memory", "activity") and key in COUNTERS
            if location in port_maps:
                if not isinstance(item, dict):
                    raise ValueError("recording port map required")
                checked_port_map(item, location)
            elif len(path) == 3 and path[:2] == ("ports", "diagnostics") and key == "counters":
                if not isinstance(item, dict) or len(item) > len(PORT_COUNTER_IDS) * 3:
                    raise ValueError("invalid port counters")
                for name, count in item.items():
                    provider, _, counter = name.partition("_")
                    if provider not in {"hpm", "controller", "xhci"} or counter not in PORT_COUNTER_IDS.values():
                        raise ValueError("invalid port counter identifier")
                    bounded_counter(count, 64)
            elif path == ("ssd",) and key in SSD_COUNTERS:
                bounded_counter(item, 128)
            elif path == ("ssd",) and key in {"critical_warning", "available_spare_pct", "spare_threshold_pct", "percentage_used"}:
                if item is not None and (uint(item, 8) is None or key in {"available_spare_pct", "spare_threshold_pct"} and item > 100):
                    raise ValueError("invalid SMART scalar")
            elif (path == ("memory",) and key in {"free_bytes", "cached_bytes", "file_backed_bytes", "speculative_bytes", "reclaimable_bytes", "physical_used_bytes", "swap_free_bytes"}
                  or path == ("battery",) and key in {"time_remaining_min", "design_capacity_mah", "max_capacity_mah", "raw_max_capacity_mah"}
                  or path == ("process_count",) and key == "process_count"
                  or path[:2] == ("ports", "ports") and key == "data_link_speed_bps"):
                if item is not None and uint(item, 53) is None:
                    raise ValueError("invalid exact telemetry integer")
            elif location in enum_fields or len(path) == 3 and path[:2] == ("ports", "ports") and key in {"role", "cable_type", "cable_pd_revision", "cable_speed_rating"}:
                # A future enum is not a numeric value; keep bounded text for
                # forward-compatible readers to classify as unknown.
                if item is not None and (not isinstance(item, str) or len(item) > 40 or not item.isprintable()):
                    raise ValueError("invalid recording enum")
            elif expected_map:
                if isinstance(item, dict) and location in {("cpu", "cores"), ("temperatures", "fan_rpms")}:
                    limit = MAX_CORES if key == "cores" else MAX_FANS
                    if len(item) > limit:
                        raise ValueError("too many recording sensors")
                if not isinstance(item, dict):
                    raise ValueError("recording object required")
                metrics(item, location)
            elif isinstance(item, dict):
                raise ValueError("unexpected recording object")
            elif key in strings or path == ("memory", "read_status"):
                if item is not None and not isinstance(item, str):
                    raise ValueError("invalid recording text")
            elif key in {"throttled", "charging", "external_connected"} or path[0] == "temperatures" and key in new_bools or path[0] == "ports" and key in port_bools:
                if item is not None and type(item) is not bool:
                    raise ValueError("invalid recording state")
            elif item is not None and finite(item) is None:
                raise ValueError("invalid recording metric")
            elif item is not None and location in {("cpu", "host_usage_pct"), ("memory", "pressure_pct")} and not 0 <= item <= 100:
                raise ValueError("recording percentage outside 0..100")

    for group, values in groups.items():
        if values is None:
            continue
        if group != "processes":
            metrics(values, (group,))
            continue
        metrics({key: value for key, value in values.items() if key not in {"top_cpu", "top_memory"}}, (group,))
        for ranking in ("top_cpu", "top_memory"):
            processes = values.get(ranking, [])
            if not isinstance(processes, list) or len(processes) > 10:
                raise ValueError("invalid process ranking")
            for process in processes:
                if not isinstance(process, dict) or type(process.get("pid")) is not int or process["pid"] <= 0 or not isinstance(process.get("name"), str):
                    raise ValueError("invalid ranked process")
                if set(process) - {"pid", "start_time", "name", "cpu_pct", "cpu_time_s", "cpu_status", "ram_pct", "rss_bytes"}:
                    raise ValueError("unexpected process field")
                metrics(process, (group, ranking))
    for key in ("collection_seconds",):
        if record.get(key) is not None and finite(record[key]) is None:
            raise ValueError("invalid collection duration")
    def source_values(value):
        if not isinstance(value, dict) or not isinstance(value.get("status"), str):
            raise ValueError("source status object required")
        for key, item in value.items():
            if key == "powermetrics":
                source_values(item)
            elif key in {"status", "error", "source"}:
                if item is not None and not isinstance(item, str):
                    raise ValueError("invalid source text")
            elif item is not None and finite(item) is None:
                raise ValueError("invalid source metadata")
        for name in ("age_s", "sampled_at_monotonic_s", "max_age_s"):
            if value.get(name) is not None and nonnegative(value[name]) is None:
                raise ValueError("invalid source observation age")
    for value in record.get("sources", {}).values():
        source_values(value)
    gap = record.get("observation_gap")
    if gap is not None:
        if not isinstance(gap, dict):
            raise ValueError("invalid observation gap")
        metrics(gap, ("observation_gap",))


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key in recording")
        result[key] = value
    return result


def decode_record(raw):
    if len(raw) > MAX_LINE or not raw.endswith(b"\n"):
        raise ValueError("oversized or incomplete JSONL row; input left unchanged")
    def invalid_constant(_value):
        raise ValueError("nonfinite JSON number")
    record = json.loads(raw.decode("utf-8"), parse_constant=invalid_constant, object_pairs_hook=unique_json_object)
    validate_record(record)
    return record


class RecordingChanged(ValueError):
    """The input was modified while it was being read."""


def recording_files(directory):
    """One bounded, unambiguous numeric rotation index for every reader."""
    files = {}
    with os.scandir(directory) as entries:
        for item in entries:
            match = LOG_NAME.fullmatch(item.name)
            if match is None:
                continue
            sequence = int(match[1])
            if sequence <= 0 or sequence in files:
                raise ValueError("ambiguous recording file sequence")
            files[sequence] = item.name
            if len(files) > FOLLOW_MAX_FILES:
                raise ValueError("too many recording files")
    return sorted(files.items())


class RecordingSessionState:
    """Reject mixed sessions; retain headerless legacy CSV input and open ends."""
    def __init__(self):
        self.seen_record = False
        self.samples = 0
        self.ended = False

    def accept(self, record):
        kind = record["type"]
        if self.ended or kind == "session_start" and self.seen_record:
            raise ValueError("unexpected recording session header or record after session end")
        if kind == "session_start":
            if not 1 <= record["interval_s"] <= 3600:
                raise ValueError("expected a recording header with a valid sampling interval")
            if record.get("mock") is not None and type(record["mock"]) is not bool:
                raise ValueError("invalid recording mock flag")
            if len(set(record["groups"])) != len(record["groups"]):
                raise ValueError("duplicate measurement group in recording header")
        elif kind == "sample":
            self.samples += 1
        elif kind == "session_end":
            count = record.get("samples")
            if count is not None and (type(count) is not int or count != self.samples):
                raise ValueError("recording end sample count does not match the session")
            self.ended = True
        self.seen_record = True


def read_records(session, *, fingerprint=None):
    if session.is_symlink() or not session.is_dir():
        raise ValueError("session must be a recording directory, not a symlink")
    directory = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    state = RecordingSessionState()
    try:
        files = recording_files(directory)
        if not files:
            raise ValueError("no recording files found")
        for _sequence, name in files:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as handle:
                before = os.fstat(handle.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise ValueError("recording input must be a regular file")
                if fingerprint is not None:
                    fingerprint.update(name.encode() + b"\0")
                while raw := handle.readline(MAX_LINE + 1):
                    record = decode_record(raw)
                    state.accept(record)
                    if fingerprint is not None:
                        fingerprint.update(raw)
                    yield record
                after = os.fstat(handle.fileno())
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    raise RecordingChanged("recording changed while reading")
    finally:
        os.close(directory)


class LiveRecordingReader:
    """Read only append-only files; hold one row plus a bounded input chunk."""

    def __init__(self, session):
        self.session = session
        self.directory = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.identity = os.fstat(self.directory)
        except BaseException:
            os.close(self.directory)
            raise
        self.fd, self.name, self.file_identity = None, None, None
        self.sequence, self.offset = 0, 0
        self.pending = b""
        self.caught_up = False

    def close(self):
        try:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
        finally:
            if self.directory is not None:
                os.close(self.directory)
                self.directory = None

    def files(self):
        current = os.stat(self.session, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (self.identity.st_dev, self.identity.st_ino):
            raise RecordingChanged("recording directory was replaced")
        return recording_files(self.directory)

    def check_file(self):
        current = os.stat(self.name, dir_fd=self.directory, follow_symlinks=False)
        opened = os.fstat(self.fd)
        if ((current.st_dev, current.st_ino) != self.file_identity
                or (opened.st_dev, opened.st_ino) != self.file_identity):
            raise RecordingChanged("recording file was replaced")
        if opened.st_size < self.offset:
            raise RecordingChanged("recording file was truncated")
        return opened.st_size

    def open_file(self, sequence, name):
        if self.fd is not None:
            previous, self.fd = self.fd, None
            os.close(previous)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("recording input must be a regular file")
        except BaseException:
            os.close(fd)
            raise
        self.fd, self.name, self.sequence = fd, name, sequence
        self.file_identity = (info.st_dev, info.st_ino)
        self.offset = 0

    def read_available(self):
        self.caught_up = False
        files = self.files()
        budget = FOLLOW_BATCH_BYTES
        while budget > 0:
            if self.fd is None:
                if not files:
                    self.caught_up = True
                    return
                self.open_file(*files[0])
            size = self.check_file()
            if self.offset < size:
                raw = os.read(self.fd, min(65536, budget, size - self.offset))
                if not raw:
                    raise RecordingChanged("recording changed while reading")
                self.offset += len(raw)
                budget -= len(raw)
                self.pending += raw
                while b"\n" in self.pending:
                    line, self.pending = self.pending.split(b"\n", 1)
                    yield decode_record(line + b"\n")
                if len(self.pending) >= MAX_LINE:
                    raise ValueError("oversized JSONL row")
                continue
            next_file = next((item for item in files if item[0] > self.sequence), None)
            if next_file is None:
                self.caught_up = True
                return
            if self.pending:
                raise ValueError("incomplete JSONL row before file rotation")
            self.open_file(*next_file)


class FollowState:
    """Latest full sample and reader-local freshness, never a reconstructed delta."""

    def __init__(self, stale_after=None):
        self.override = stale_after
        self.header, self.sample, self.end = None, None, None
        self.sample_age, self.received_at = None, None
        self.revision = 0
        self.session = RecordingSessionState()

    @property
    def stale_after(self):
        if self.override is not None:
            return self.override
        return recording_gap_limit_s(self.header["interval_s"]) if self.header else 30.0

    def accept(self, record, wall_now, monotonic_now):
        self.session.accept(record)
        kind = record["type"]
        if kind == "session_start":
            self.header = record
        elif kind == "sample":
            self.sample = record
            observed = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
            age = wall_now - observed
            self.sample_age = age if age >= 0 else None
            self.received_at = monotonic_now
        elif kind == "session_end":
            self.end = record
        else:
            return
        self.revision += 1

    def snapshot(self, monotonic_now, *, state=None, reason=None):
        age = None if self.sample_age is None else self.sample_age + max(0, monotonic_now - self.received_at)
        if state is None:
            if self.end is not None:
                state, reason = "ended", self.end["reason"]
            elif self.sample is None:
                state = "waiting"
            elif age is None:
                state, reason = "stale", "sample_clock_ahead"
            elif age > self.stale_after:
                state, reason = "stale", "sample_timeout"
            else:
                state = "fresh"
        return dict(schema=FOLLOW_SCHEMA, type="recording_snapshot", timestamp=timestamp(),
                    recording_schema=SCHEMA, mock=self.header.get("mock") if self.header else None,
                    state=state, available=state == "fresh", reason=reason,
                    interval_s=self.header["interval_s"] if self.header else None,
                    stale_after_s=self.stale_after, sample_age_s=round(age, 3) if age is not None else None,
                    sample=self.sample)


def emit_follow_snapshot(snapshot, stream):
    """Compatibility helper; long-lived consumers retain their own writer."""
    output = SnapshotOutput(stream, max_line=MAX_LINE * 3 + 8192)
    try:
        output.write(snapshot)
        return True
    except BrokenPipeError:
        try:
            stream.close()
        except OSError:
            pass
        return False
    finally:
        output.close()


def run_follow(args, backend):
    reader = output = None
    state = FollowState(args.stale_after)
    handlers, stopped_by, tearing_down = {}, None, False
    last, code = None, 0

    def request_stop(signum, _frame):
        nonlocal stopped_by
        if stopped_by is None:
            stopped_by = signum
            if not tearing_down:
                raise KeyboardInterrupt

    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                handlers[signum] = signal.signal(signum, request_stop)
        output = SnapshotOutput(backend.sys.stdout, max_line=MAX_LINE * 3 + 8192)
        reader = LiveRecordingReader(args.session.expanduser().absolute())
        while True:
            for record in reader.read_available():
                state.accept(record, time.time(), time.monotonic())
            if not reader.caught_up:
                continue
            if state.end is not None and reader.pending:
                raise ValueError("incomplete data after session end")
            snapshot = state.snapshot(time.monotonic())
            key = state.revision, snapshot["state"]
            if key != last:
                output.write(snapshot)
                last = key
            if args.once or state.end is not None:
                break
            time.sleep(args.poll_interval)
    except BrokenPipeError:
        code = 0
    except KeyboardInterrupt:
        tearing_down = True
        if output is not None:
            output.finish(state.snapshot(time.monotonic(), state="stopped", reason="reader_stopped"))
        code = 0 if stopped_by == signal.SIGTERM else 130
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError) as exc:
        tearing_down = True
        reason = (os.strerror(exc.errno) if exc.errno else type(exc).__name__) if isinstance(exc, OSError) else str(exc)
        backend.print_console(f"Recording follow failed: {reason}", file=backend.sys.stderr)
        if output is not None:
            output.finish(FollowState(args.stale_after).snapshot(time.monotonic(), state="error", reason=reason))
        code = 1
    finally:
        tearing_down = True
        try:
            for resource in (reader, output):
                if resource is not None:
                    try:
                        resource.close()
                    except OSError:
                        code = 1
                        backend.print_console("Recording follow cleanup failed.", file=backend.sys.stderr)
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
    return code


def stream_capabilities(version):
    return dict(schema=1, type="asmond_stream_capabilities", version=version,
                formats=[STREAM_FORMAT], recording_schema=SCHEMA, envelope_schema=FOLLOW_SCHEMA,
                groups=list(GROUPS), default_groups=["cpu", "memory"],
                optional_groups=list(OPTIONAL_GROUPS), default_record_groups=list(DEFAULT_RECORD_GROUPS),
                field_contract_revision=2,
                group_authorization={group: "cached_noninteractive_sudo_only" if group == "power" else "none" for group in GROUPS},
                bounds={"cores": MAX_CORES, "fans": MAX_FANS, "physical_ports": MAX_PORTS,
                        "port_diagnostic_sources": MAX_PORT_DIAGNOSTICS, "ssd_counter_bits": 128, "port_counter_bits": 64},
                default_interval_s=2.0, min_interval_s=1.0, max_interval_s=3600.0,
                max_line_bytes=MAX_STREAM_LINE, file_output=False, network=False,
                native_platforms=["Darwin"], mock=True,
                power_authorization="cached_noninteractive_sudo_only",
                states=["waiting", "fresh", "stale", "ended", "stopped", "error"],
                sigkill_cleanup_guaranteed=False)


class StreamDeadline(Exception):
    """Finite duration or a best-effort terminal-write budget expired."""


class StreamStartupError(Exception):
    """A selected native source cannot start under the stream privilege policy."""


class SnapshotOutput:
    """One frame in flight; never replace the tail of a partially written row."""

    def __init__(self, stream, deadline=None, *, max_line=None):
        self.stream, self.max_line = stream, max_line
        self.fd = None
        self.deadline, self.partial, self.closed_pipe = deadline, False, False
        try:
            descriptor = stream.fileno()
        except (AttributeError, OSError):
            return
        self.fd = os.dup(descriptor)
        try:
            self.was_blocking = os.get_blocking(self.fd)
            os.set_blocking(self.fd, False)
        except BaseException:
            os.close(self.fd)
            raise
        self.deadline = deadline
        self.partial = False
        self.closed_pipe = False

    def write(self, snapshot, *, deadline=None):
        if self.partial:
            raise ValueError("previous JSONL frame is incomplete")
        if self.closed_pipe:
            raise BrokenPipeError("consumer closed")
        raw = (json.dumps(snapshot, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(raw) > (MAX_STREAM_LINE if self.max_line is None else self.max_line):
            raise ValueError("stream envelope exceeds row limit")
        limit = self.deadline if deadline is None else deadline
        if self.fd is None:
            if limit is not None and time.monotonic() >= limit:
                raise StreamDeadline
            self.partial = True
            try:
                text = raw.decode("ascii")
                offset = 0
                while offset < len(text):
                    written = self.stream.write(text[offset:])
                    if type(written) is not int or written <= 0 or written > len(text) - offset:
                        raise OSError("stream output made no progress")
                    offset += written
                self.stream.flush()
                self.partial = False
            except BrokenPipeError:
                self.closed_pipe = True
                raise
            return
        offset = 0
        while offset < len(raw):
            if limit is not None and time.monotonic() >= limit:
                raise StreamDeadline
            try:
                # Conservative before the syscall: a signal may arrive after
                # bytes reached the pipe but before Python receives the count.
                self.partial = True
                written = os.write(self.fd, raw[offset:offset + 65536])
            except BlockingIOError:
                self.partial = offset > 0
                wait = 0.1 if limit is None else max(0, min(0.1, limit - time.monotonic()))
                select.select([], [self.fd], [], wait)
                continue
            except BrokenPipeError:
                self.closed_pipe = True
                raise
            if written <= 0:
                raise OSError("stream output made no progress")
            offset += written
            self.partial = offset < len(raw)

    def finish(self, snapshot):
        # If cancellation interrupts a row, another JSON object cannot be
        # appended. The receiver must treat its final incomplete row as loss.
        if self.partial or self.closed_pipe:
            return
        try:
            self.write(snapshot, deadline=time.monotonic() + 0.2)
        except (OSError, ValueError, StreamDeadline):
            pass

    def close(self):
        if self.fd is not None:
            try:
                os.set_blocking(self.fd, self.was_blocking)
            finally:
                os.close(self.fd)
                self.fd = None


class CapturePump:
    """Own capture and its helpers; retain only the latest full observation."""

    def __init__(self, backend, args, deadline):
        self.backend, self.args, self.deadline = backend, args, deadline
        self.stop_event, self.changed = threading.Event(), threading.Event()
        self.lock = threading.Lock()
        self.latest, self.revision, self.error = None, 0, None
        self.finished = False
        self.feed, self.keeper, self.thread = None, None, None
        self.capture, self.capture_cleanup_failed = None, False

    def start(self):
        if "power" in self.args.groups:
            if not self.args.mock:
                ok, _detail = self.backend.refresh_sudo_credentials(prompt=False)
                if not ok:
                    raise StreamStartupError("power_authorization_required")
                self.keeper = self.backend.SudoKeeper()
                self.keeper.start()
            self.feed = StreamFeed(self.backend, self.args.interval, self.args.mock,
                                   include_temperatures=False)
            self.feed.start()
        # Register before start so cancellation cannot lose a started worker.
        self.thread = threading.Thread(target=self._run, name="asmond-stream-capture", daemon=True)
        self.thread.start()

    def _run(self):
        capture = None
        try:
            capture = Capture(self.backend, self.args, self.feed)
            self.capture = capture
            while not self.stop_event.is_set():
                begin = time.monotonic()
                if self.deadline is not None and begin >= self.deadline:
                    break
                record = capture.read()
                if self.feed is not None and self.feed.cleanup_failed:
                    raise RuntimeError("sampler_cleanup_failed")
                validate_record(record)
                with self.lock:
                    self.latest = record
                    self.revision += 1
                self.changed.set()
                delay = max(0, self.args.interval - (time.monotonic() - begin))
                if self.deadline is not None:
                    delay = max(0, min(delay, self.deadline - time.monotonic()))
                next_capture = self.deadline is None or begin + self.args.interval < self.deadline
                capture.wait_for_next(delay, self.stop_event.wait, next_capture)
        except BaseException as exc:
            # Worker-local termination cannot bypass the owner's error state.
            with self.lock:
                self.error = type(exc).__name__
        finally:
            if capture is not None:
                try:
                    if capture.close() is False:
                        raise RuntimeError("capture_cleanup_failed")
                except Exception as exc:
                    with self.lock:
                        self.capture_cleanup_failed = True
                        self.error = self.error or type(exc).__name__
                else:
                    self.capture = None
            with self.lock:
                self.finished = True
            self.changed.set()

    def snapshot(self):
        with self.lock:
            return self.latest, self.revision, self.finished, self.error

    def stop(self):
        self.stop_event.set()
        errors = []
        for helper in (self.feed, self.keeper):
            if helper is not None:
                try:
                    if helper.stop() is False:
                        errors.append("helper_cleanup_failed")
                except Exception:
                    errors.append("helper_cleanup_failed")
        # A thread can be registered but not started after an interrupted start.
        if self.thread is not None and self.thread.ident is not None:
            self.thread.join(timeout=STREAM_STOP_SECONDS)
            if self.thread.is_alive():
                errors.append("capture_cleanup_timeout")
        if self.capture_cleanup_failed:
            errors.append("capture_cleanup_failed")
            if self.capture is not None and (self.thread is None or not self.thread.is_alive()):
                try:
                    if self.capture.close() is not False:
                        self.capture, self.capture_cleanup_failed = None, False
                except Exception:
                    pass
        if self.feed is not None:
            with self.feed.lock:
                active = self.feed.stream if self.feed.stream is not None else self.feed.failed_stream
            if self.feed.thread.is_alive() or active is not None and not active.shutdown_complete:
                errors.append("sampler_cleanup_incomplete")
        return errors


class StreamState(FollowState):
    """Use local capture age and reject observations started before a clock gap."""

    def __init__(self):
        super().__init__()
        self.capture_revision = 0
        self.invalid_before = None
        self.last_clock = None

    def poll(self, record, revision, wall_now, monotonic_now):
        clock = wall_now, monotonic_now
        if self.last_clock is not None and sampling_clock_gap(self.last_clock, clock, self.header["interval_s"]) is not None:
            # Applies to unseen revisions too. Only a capture begun after this
            # observed boundary can establish the new clock epoch.
            self.invalid_before = monotonic_now
        self.last_clock = clock
        if revision != self.capture_revision:
            self.accept(record, wall_now, monotonic_now)
            self.capture_revision = revision
            started = finite(record.get("monotonic_s"))
            self.sample_age = monotonic_now - started if started is not None and 0 <= started <= monotonic_now else None
            self.received_at = monotonic_now
        return self.snapshot(monotonic_now)

    def snapshot(self, monotonic_now, *, state=None, reason=None):
        value = super().snapshot(monotonic_now, state=state, reason=reason)
        started = finite(self.sample.get("monotonic_s")) if self.sample is not None else None
        before_gap = self.invalid_before is not None and (started is None or started < self.invalid_before)
        if self.sample is not None and before_gap:
            value["sample_age_s"] = None
            if state is None:
                value.update(state="stale", available=False, reason="clock_gap")
        return value


def run_stream(args, backend):
    if args.capabilities:
        output = SnapshotOutput(backend.sys.stdout)
        try:
            output.write(stream_capabilities(backend.VERSION))
        except BrokenPipeError:
            pass
        finally:
            output.close()
        return 0
    state = StreamState()
    state.accept(entry("session_start", version=backend.VERSION, mock=args.mock, groups=list(args.groups),
                       interval_s=args.interval, max_jsonl_bytes=0), time.time(), time.monotonic())
    handlers, stopped_by, tearing_down = {}, None, False
    pump, output = None, None
    deadline = None if args.duration is None else time.monotonic() + args.duration
    terminal, reason, code = "ended", "completed", 0
    last_output = None

    def request_stop(signum, _frame):
        nonlocal stopped_by
        # During teardown a second signal records intent without interrupting
        # cleanup of the sampler the session still owns.
        if stopped_by is None:
            stopped_by = signum
            if not tearing_down:
                raise KeyboardInterrupt

    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                handlers[signum] = signal.signal(signum, request_stop)
        output = SnapshotOutput(backend.sys.stdout, deadline)
        if not args.mock and (backend.platform.system() != "Darwin" or os.geteuid() == 0):
            raise StreamStartupError("normal_macos_user_required")
        pump = CapturePump(backend, args, deadline)
        pump.start()
        while True:
            pump.changed.clear()
            record, revision, finished, error = pump.snapshot()
            if error is not None:
                raise RuntimeError("capture_failed")
            snapshot = state.poll(record, revision, time.time(), time.monotonic())
            current = revision, snapshot["state"]
            if current != last_output:
                output.write(snapshot)
                last_output = current
            if finished:
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
            wait = 0.5
            if snapshot["state"] == "fresh" and snapshot["sample_age_s"] is not None:
                wait = min(wait, max(0.001, snapshot["stale_after_s"] - snapshot["sample_age_s"] + 0.001))
            if deadline is not None:
                wait = max(0, min(wait, deadline - time.monotonic()))
            # New observations wake immediately; idle status checks need not
            # poll ten times a second or postpone an approaching age deadline.
            pump.changed.wait(wait)
    except StreamDeadline:
        pass
    except BrokenPipeError:
        terminal, reason = "stopped", "consumer_closed"
    except KeyboardInterrupt:
        terminal, reason = "stopped", "signal"
        code = 0 if stopped_by == signal.SIGTERM else 130
    except StreamStartupError as exc:
        terminal, reason, code = "error", str(exc), 2
        backend.print_console(f"Stream cannot start: {reason}", file=backend.sys.stderr)
    except Exception as exc:
        terminal, reason, code = "error", "stream_failed", 1
        backend.print_console(f"Stream failed: {type(exc).__name__}", file=backend.sys.stderr)
    finally:
        tearing_down = True
        try:
            cleanup_errors = []
            if pump is not None:
                try:
                    cleanup_errors = pump.stop()
                except Exception:
                    cleanup_errors = ["cleanup_failed"]
            if not cleanup_errors and pump is not None and terminal == "ended" and pump.snapshot()[-1] is not None:
                # The writer can reach its deadline while the producer fails.
                terminal, reason, code = "error", "stream_failed", 1
                backend.print_console("Stream failed during completion.", file=backend.sys.stderr)
            if cleanup_errors:
                terminal, reason, code = "error", "cleanup_incomplete", 1
                backend.print_console("Stream cleanup incomplete.", file=backend.sys.stderr)
            if stopped_by is not None and terminal == "ended":
                terminal, reason = "stopped", "signal"
                code = 0 if stopped_by == signal.SIGTERM else 130
            if output is not None:
                final = state.snapshot(time.monotonic(), state=terminal, reason=reason)
                if terminal == "error":
                    final["sample"], final["sample_age_s"] = None, None
                output.finish(final)
        finally:
            try:
                if output is not None:
                    try:
                        output.close()
                    except OSError:
                        code = 1
                        backend.print_console("Stream output cleanup failed.", file=backend.sys.stderr)
            finally:
                for signum, handler in handlers.items():
                    signal.signal(signum, handler)
    return code


def sample_csv_row(record):
    fields = {key: value for key, value in record["groups"].items() if key != "processes"}
    fields.update(sources=record.get("sources", {}), observation_gap=record.get("observation_gap"),
                  timestamp=record["timestamp"], monotonic_s=record["monotonic_s"],
                  collection_seconds=record.get("collection_seconds"))
    row = {}
    for key, value in flatten(fields):
        if key in row:
            raise ValueError("colliding CSV column paths in recording")
        row[key] = value
    return row


def summary_lines(records):
    header = end = last = previous_sample = longest_spacing = None
    samples = gaps = temperature_samples = 0
    non_ok_sources = Counter()
    peaks = {}
    for record in records:
        kind = record["type"]
        last = record
        if header is None:
            if kind != "session_start" or not 1 <= record["interval_s"] <= 3600:
                raise ValueError("expected a recording header with a valid sampling interval")
            if len(set(record["groups"])) != len(record["groups"]):
                raise ValueError("duplicate measurement group in recording header")
            header = record
            continue
        if kind == "session_start" or end is not None:
            raise ValueError("expected a single recording session")
        if kind == "session_end":
            end = record
        if kind != "sample":
            continue

        samples += 1
        now = record["monotonic_s"]
        gap = record.get("observation_gap") is not None
        if previous_sample is not None:
            spacing = finite(now - previous_sample)
            if spacing is None or spacing <= 0:
                gap = True
            else:
                if longest_spacing is None or spacing > longest_spacing[0]:
                    longest_spacing = spacing, record["timestamp"]
                gap |= spacing > recording_gap_limit_s(header["interval_s"])
        previous_sample = now
        gaps += gap

        groups, sources = record["groups"], record.get("sources", {})
        for name in header["groups"]:
            if sources.get(name, {}).get("status") != "ok":
                non_ok_sources[name] += 1
        temperatures = groups.get("temperatures") or {}
        temperature_samples += any(key.endswith("_c") and finite(value) is not None
                                   for key, value in temperatures.items())
        memory = groups.get("memory") or {}
        activity = memory.get("activity") or {}
        swap_in, swap_out = (activity.get(name, {}) for name in ("swapins", "swapouts"))
        for label, value, scale, unit in (
            ("Peak host CPU", (groups.get("cpu") or {}).get("host_usage_pct"), 1, "%"),
            ("Peak memory pressure", memory.get("pressure_pct"), 1, "%"),
            ("Peak swap occupied", memory.get("swap_used_bytes"), 1024**3, "GiB"),
            ("Peak swap-in", swap_in.get("mib_equivalent_per_s") if swap_in.get("status") == "ok" else None, 1, "MiB-equivalent/s"),
            ("Peak swap-out", swap_out.get("mib_equivalent_per_s") if swap_out.get("status") == "ok" else None, 1, "MiB-equivalent/s"),
        ):
            if finite(value) is not None and (label not in peaks or value > peaks[label][0]):
                peaks[label] = value, scale, unit, record

    if header is None:
        raise ValueError("session contains no records")
    if end is not None and "samples" in end and (type(end["samples"]) is not int or end["samples"] != samples):
        raise ValueError("end marker sample count does not match the session")
    elapsed = finite(last["monotonic_s"] - header["monotonic_s"])
    duration = str(timedelta(seconds=round(elapsed))) if elapsed is not None and elapsed >= 0 else "n/a"
    lines = [
        "Asmond recording summary" + (" (generated mock)" if header.get("mock") is True else ""),
        f"Started (UTC): {header['timestamp']}",
        f"{'Ended' if end is not None else 'Last record'} (UTC): {last['timestamp']}",
        f"Elapsed (monotonic): {duration}",
        f"Stop reason: {end['reason'] if end is not None else 'unknown (no end marker)'}",
        f"Samples: {samples:,} (target interval {header['interval_s']:g} s)",
        f"Sampling gaps / clock changes: {gaps:,}",
    ]
    if longest_spacing is not None:
        seconds, stamp = longest_spacing
        lines.append(f"Longest sample spacing: {seconds:.3f} s at {stamp}")
    if samples and "temperatures" in header["groups"]:
        lines.append(f"Samples with numeric temperatures: {temperature_samples:,}/{samples:,}")
    if non_ok_sources:
        statuses = ", ".join(f"{name} {count:,}/{samples:,}" for name, count in sorted(non_ok_sources.items()))
        lines.append(f"Source samples with status other than ok: {statuses}")
    for label, (value, scale, unit, record) in peaks.items():
        lines.append(f"{label}: {value / scale:.2f} {unit} at {record['timestamp']}")
        if label not in {"Peak swap-in", "Peak swap-out"} or value <= 0:
            continue
        processes = record["groups"].get("processes") or {}
        for rank, field, name, divisor, suffix in (
            ("top_cpu", "cpu_pct", "CPU leader", 1, "%"),
            ("top_memory", "rss_bytes", "RSS leader", 1024**2, "MiB"),
        ):
            leader = next((process for process in processes.get(rank, []) if finite(process.get(field)) is not None), None)
            if leader is not None:
                lines.append(f"  Same sample {name}: {leader['name'][:80]} (PID {leader['pid']}), {leader[field] / divisor:.2f} {suffix}")
    return lines


def run_summary(args, backend):
    try:
        lines = summary_lines(read_records(args.session.expanduser().absolute()))
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError) as exc:
        backend.print_console(f"Recording summary failed: {exc}", file=backend.sys.stderr)
        return 1
    for line in lines:
        backend.print_console(line)
    return 0


def private_csv(path):
    return open_private_file(path, "w", newline="", encoding="utf-8")


def csv_export_error_reason(exc):
    if isinstance(exc, OutputPrivacyError):
        return str(exc)
    if isinstance(exc, RecordingChanged):
        return "the recording changed during export. Stop the recorder before retrying."
    if isinstance(exc, json.JSONDecodeError):
        return "the recording contains invalid JSON."
    if isinstance(exc, OSError):
        return os.strerror(exc.errno) if exc.errno is not None else "could not read the recording or write the CSV files."
    return "the recording is incomplete, malformed or uses an unsupported schema."


def run_export(args, backend):
    session, output = args.session.expanduser().absolute(), args.output_dir.expanduser().absolute()
    output_created = False
    try:
        columns, found = {"timestamp", "monotonic_s"}, False
        first_digest, second_digest = hashlib.sha256(), hashlib.sha256()
        for record in read_records(session, fingerprint=first_digest):
            if record["type"] == "sample":
                found = True
                columns.update(sample_csv_row(record))
                if len(columns) > 2048:
                    raise ValueError("too many CSV columns")
        if not found:
            raise ValueError("session contains no samples")
        try:
            output.mkdir(mode=0o700)
        except FileExistsError:
            backend.print_console(f"CSV export failed: output path already exists: {output}. Choose a new --output-dir.",
                                  file=backend.sys.stderr)
            return 1
        output_created = True
        with private_csv(output / "metrics.csv") as metrics, private_csv(output / "processes.csv") as processes, private_csv(output / "events.csv") as events:
            fields = ["timestamp", "monotonic_s", *sorted(columns - {"timestamp", "monotonic_s"})]
            metric_writer = csv.DictWriter(metrics, fieldnames=fields)
            process_fields = ["timestamp", "ranking", "rank", "pid", "start_time", "name", "cpu_pct", "cpu_time_s", "cpu_status", "ram_pct", "rss_bytes"]
            process_writer = csv.DictWriter(processes, fieldnames=process_fields)
            event_writer = csv.DictWriter(events, fieldnames=["timestamp", "event", "state", "previous_state", "observed_sample_timestamp"])
            for writer in (metric_writer, process_writer, event_writer):
                writer.writerow({field: csv_value(field) for field in writer.fieldnames})
            for record in read_records(session, fingerprint=second_digest):
                if record["type"] == "sample":
                    row = sample_csv_row(record)
                    metric_writer.writerow({key: csv_value(value) for key, value in row.items()})
                    for ranking in ("top_cpu", "top_memory"):
                        for rank, process in enumerate((record["groups"].get("processes") or {}).get(ranking, [])[:10], 1):
                            row = {key: process.get(key) for key in process_fields if key not in {"timestamp", "ranking", "rank"}}
                            row.update(timestamp=record["timestamp"], ranking=ranking, rank=rank)
                            process_writer.writerow({key: csv_value(value) for key, value in row.items()})
                elif record["type"] == "event":
                    event_writer.writerow({key: csv_value(record.get(key)) for key in event_writer.fieldnames})
                elif record["type"] in {"session_start", "session_end"}:
                    event_writer.writerow({"timestamp": csv_value(record.get("timestamp")), "event": record["type"], "state": csv_value(record.get("reason", "started"))})
        if first_digest.digest() != second_digest.digest():
            raise RecordingChanged("recording changed between export passes")
        backend.print_console(f"CSV export: {output}")
        return 0
    except KeyboardInterrupt:
        message, status = "CSV export interrupted.", 130
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError) as exc:
        message, status = f"CSV export failed: {csv_export_error_reason(exc)}", 1
    backend.print_console(message, file=backend.sys.stderr)
    if output_created:
        backend.print_console(f"Incomplete CSV files may remain in {output}. Choose a new --output-dir to retry.",
                              file=backend.sys.stderr)
    return status
