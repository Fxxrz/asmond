"""OS resources, native caches and explicitly composed dashboard lifecycle."""

from __future__ import annotations

import ctypes as c
import math
import queue
import os
import platform
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Protocol

from .asmond_models import (
    BatteryStats,
    ChargeObservation,
    History,
    IoStats,
    MemoryBandwidthStats,
    MemoryStats,
    MetricSample,
    ProcessIdentity,
    ProcessInfo,
    SamplerRetryState,
    SideMetricsPollState,
    SideMetricsUpdate,
    SSDStats,
    UsbCStats,
    gpu_process_identity,
    merge_side_updates,
    observation_is_fresh,
    observation_max_age_s,
    side_metric_source,
)
from .asmond_powermetrics import keep_last_nonzero_frequencies, powermetrics_sample_is_usable


SUDO_PATH = "/usr/bin/sudo"
POWERMETRICS_PATH = "/usr/bin/powermetrics"
IOREG_PATH = "/usr/sbin/ioreg"
SYSCTL_PATH = "/usr/sbin/sysctl"
VM_STAT_PATH = "/usr/bin/vm_stat"
MEMORY_PRESSURE_PATH = "/usr/bin/memory_pressure"
NETSTAT_PATH = "/usr/sbin/netstat"
PS_PATH = "/bin/ps"

SYSTEM_COMMANDS = {
    "sudo": SUDO_PATH,
    "powermetrics": POWERMETRICS_PATH,
    "ioreg": IOREG_PATH,
    "sysctl": SYSCTL_PATH,
    "vm_stat": VM_STAT_PATH,
    "memory_pressure": MEMORY_PRESSURE_PATH,
    "ps": PS_PATH,
    "netstat": NETSTAT_PATH,
}

RunCommand = Callable[..., subprocess.CompletedProcess]


def system_environment() -> dict[str, str]:
    """Return a small environment for trusted macOS command-line tools."""
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C"}
    for name in ("HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR"):
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


class DeferredReader:
    """Initialize a shared native reader once, only when actually requested."""

    def __init__(self, factory):
        self._factory = factory
        self._instance = None
        self._init_lock = threading.RLock()

    def get(self):
        with self._init_lock:
            if self._instance is None:
                self._instance = self._factory()
            return self._instance

    def __getattr__(self, name):
        return getattr(self.get(), name)


def physical_machine(
    machine: str | None = None,
    run: RunCommand | None = None,
) -> tuple[str, bool]:
    """Return the physical Mac architecture and whether Python runs via Rosetta."""
    run = subprocess.run if run is None else run
    process_machine = (machine or platform.machine() or "unknown").lower()
    if process_machine not in {"x86_64", "amd64"}:
        return process_machine, False
    try:
        proc = run(
            [SYSCTL_PATH, "-n", "sysctl.proc_translated"],
            check=False,
            capture_output=True,
            timeout=1.0,
            env=system_environment(),
        )
    except Exception:
        return process_machine, False
    translated = proc.returncode == 0 and proc.stdout.decode("utf-8", "ignore").strip() == "1"
    return ("arm64", True) if translated else (process_machine, False)


# Read-only internal NVMe SMART via Apple NVMeSMARTLibExternal.h/IOCFPlugIn.h.
# This stays in the existing system module so installed 0.9.x updaters can
# accept future archives with their original, strict runtime-file allowlist.
V = c.c_void_p
U = c.c_uint32


class _UUIDBytes(c.Structure):
    _fields_ = [("bytes", c.c_ubyte * 16)]


class _SMARTInterface(c.Structure):
    # IUNKNOWN_C_GUTS followed by Apple's version/revision and SMARTReadData.
    _fields_ = [("reserved", V), ("query", V), ("add_ref", V), ("release", V),
                ("version", c.c_uint16), ("revision", c.c_uint16), ("smart_read_data", V)]


def nvme_temperature_c(data: bytes) -> float | None:
    if len(data) != 512:
        return None
    kelvin = int.from_bytes(data[1:3], "little")
    value = kelvin - 273.15
    return value if 0 < value < 150 else None


def parse_nvme_smart(data: bytes, *, model: str | None = None, serial_number: str | None = None) -> SSDStats | None:
    """Apple NVMeSMARTData: packed 512-byte log, unsigned little-endian fields."""
    if len(data) != 512 or data in (bytes(512), b"\xff" * 512):
        return None

    def counter(offset: int) -> int:
        return int.from_bytes(data[offset:offset + 16], "little")

    return SSDStats(
        model=model, serial_number=serial_number, temperature_c=nvme_temperature_c(data),
        critical_warning=data[0], available_spare_pct=data[3] if data[3] <= 100 else None,
        spare_threshold_pct=data[4] if data[4] <= 100 else None, percentage_used=data[5],
        data_units_read=counter(32) or None, data_units_written=counter(48) or None,
        power_cycles=counter(112), power_on_hours=counter(128), unsafe_shutdowns=counter(144),
        media_errors=counter(160), error_log_entries=counter(176),
    )


class InternalNVMeReader:
    def __init__(self) -> None:
        self.cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.io = c.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        for lib, name, args, result in (
            (self.cf, "CFStringCreateWithCString", [V, c.c_char_p, U], V),
            (self.cf, "CFStringGetCString", [V, V, c.c_long, U], c.c_bool),
            (self.cf, "CFUUIDCreateFromString", [V, V], V),
            (self.cf, "CFGetTypeID", [V], c.c_ulong),
            (self.cf, "CFBooleanGetTypeID", [], c.c_ulong),
            (self.cf, "CFDictionaryGetTypeID", [], c.c_ulong),
            (self.cf, "CFStringGetTypeID", [], c.c_ulong),
            (self.cf, "CFDictionaryGetValue", [V, V], V),
            (self.cf, "CFBooleanGetValue", [V], c.c_bool),
            (self.cf, "CFRelease", [V], None),
            (self.io, "IOServiceMatching", [c.c_char_p], V),
            (self.io, "IOServiceGetMatchingServices", [U, V, c.POINTER(U)], c.c_int),
            (self.io, "IOIteratorNext", [U], U),
            (self.io, "IOObjectRelease", [U], c.c_int),
            (self.io, "IORegistryEntryCreateCFProperty", [U, V, V, U], V),
            (self.io, "IOCreatePlugInInterfaceForService", [U, V, V, c.POINTER(V), c.POINTER(c.c_int32)], c.c_int),
            (self.io, "IODestroyPlugInInterface", [V], c.c_int),
        ):
            function = getattr(lib, name)
            function.argtypes, function.restype = args, result

    def _string(self, text: str):
        return self.cf.CFStringCreateWithCString(None, text.encode("utf-8"), 0x08000100)

    def _uuid(self, text: str):
        string = self._string(text)
        try:
            return self.cf.CFUUIDCreateFromString(None, string) if string else None
        finally:
            if string:
                self.cf.CFRelease(string)

    def _property(self, device: int, name: str):
        key = self._string(name)
        try:
            return self.io.IORegistryEntryCreateCFProperty(device, key, None, 0) if key else None
        finally:
            if key:
                self.cf.CFRelease(key)

    def _internal(self, device: int) -> bool:
        prop = self._property(device, "Protocol Characteristics")
        key = self._string("Physical Interconnect Location")
        try:
            if not prop or not key or self.cf.CFGetTypeID(prop) != self.cf.CFDictionaryGetTypeID():
                return False
            location = self.cf.CFDictionaryGetValue(prop, key)
            if not location or self.cf.CFGetTypeID(location) != self.cf.CFStringGetTypeID():
                return False
            text = c.create_string_buffer(128)
            return bool(self.cf.CFStringGetCString(location, text, len(text), 0x08000100)) and text.value == b"Internal"
        finally:
            for obj in (key, prop):
                if obj:
                    self.cf.CFRelease(obj)

    def _capable(self, device: int) -> bool:
        prop = self._property(device, "NVMe SMART Capable")
        try:
            return bool(prop and self.cf.CFGetTypeID(prop) == self.cf.CFBooleanGetTypeID()
                        and self.cf.CFBooleanGetValue(prop))
        finally:
            if prop:
                self.cf.CFRelease(prop)

    def _identity(self, device: int) -> tuple[str | None, str | None]:
        prop = self._property(device, "Device Characteristics")
        try:
            if not prop or self.cf.CFGetTypeID(prop) != self.cf.CFDictionaryGetTypeID():
                return None, None
            values = []
            for name in ("Product Name", "Serial Number"):
                key = self._string(name)
                try:
                    value = self.cf.CFDictionaryGetValue(prop, key) if key else None
                    text = c.create_string_buffer(256)
                    valid = value and self.cf.CFGetTypeID(value) == self.cf.CFStringGetTypeID()
                    decoded = (text.value.decode("utf-8", "replace").strip()
                               if valid and self.cf.CFStringGetCString(value, text, len(text), 0x08000100) else "")
                    values.append(decoded if decoded and decoded.isprintable() else None)
                finally:
                    if key:
                        self.cf.CFRelease(key)
            return values[0], values[1]
        finally:
            if prop:
                self.cf.CFRelease(prop)

    def _read_device(self, device: int) -> SSDStats | None:
        plugin, smart = V(), V()
        client = self._uuid("AA0FA6F9-C2D6-457F-B10B-59A13253292F")
        interface = self._uuid("C244E858-109C-11D4-91D4-0050E4C6426F")
        try:
            if not client or not interface:
                return None
            score = c.c_int32()
            if self.io.IOCreatePlugInInterfaceForService(device, client, interface, c.byref(plugin), c.byref(score)) or not plugin.value:
                return None
            table = c.cast(plugin, c.POINTER(c.POINTER(_SMARTInterface))).contents.contents
            if not table.query:
                return None
            identity = _UUIDBytes((c.c_ubyte * 16).from_buffer_copy(uuid.UUID("CCD1DB19-FD9A-4DAF-BF95-12454B230AB6").bytes))
            if c.CFUNCTYPE(c.c_int32, V, _UUIDBytes, c.POINTER(V))(table.query)(plugin, identity, c.byref(smart)) or not smart.value:
                return None
            table = c.cast(smart, c.POINTER(c.POINTER(_SMARTInterface))).contents.contents
            if table.version != 1 or not table.smart_read_data:
                return None
            data = (c.c_ubyte * 512)()
            if c.CFUNCTYPE(c.c_int, V, V)(table.smart_read_data)(smart, c.byref(data)):
                return None
            model, serial_number = self._identity(device)
            return parse_nvme_smart(bytes(data), model=model, serial_number=serial_number)
        finally:
            if smart.value:
                table = c.cast(smart, c.POINTER(c.POINTER(_SMARTInterface))).contents.contents
                if table.release:
                    c.CFUNCTYPE(U, V)(table.release)(smart)
            if plugin.value:
                self.io.IODestroyPlugInInterface(plugin)
            for obj in (client, interface):
                if obj:
                    self.cf.CFRelease(obj)

    def read(self) -> SSDStats | None:
        iterator = U()
        devices = []
        try:
            matching = self.io.IOServiceMatching(b"IOBlockStorageDevice")
            if not matching or self.io.IOServiceGetMatchingServices(0, matching, c.byref(iterator)):
                return None
            # Bound enumeration and reject ambiguity, including truncated lists.
            for _ in range(64):
                device = self.io.IOIteratorNext(iterator)
                if not device:
                    return self._read_device(devices[0]) if len(devices) == 1 else None
                try:
                    if self._internal(device) and self._capable(device):
                        devices.append(device)
                        device = 0
                finally:
                    if device:
                        self.io.IOObjectRelease(device)
            return None
        finally:
            for device in devices:
                self.io.IOObjectRelease(device)
            if iterator.value:
                self.io.IOObjectRelease(iterator)


class StorageTemperatureCache:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.value: float | None = None
        self.stats: SSDStats | None = None
        self.started_at = 0.0
        self.value_started_at = 0.0
        self.refreshing = False
        self.thread: threading.Thread | None = None
        self.generation = 0

    def invalidate(self) -> None:
        with self.lock:
            self.generation += 1
            self.value = None
            self.stats = None
            self.started_at = self.value_started_at = 0.0
            # A running native call keeps its worker slot, but its old result
            # cannot repopulate the cache after a clock gap.

    def _refresh(self, generation: int, started_at: float) -> None:
        try:
            stats = InternalNVMeReader().read()
        except Exception:
            stats = None
        stats = replace(stats, sampled_at=started_at) if isinstance(stats, SSDStats) else None
        with self.lock:
            if generation == self.generation:
                self.stats = stats
                self.value = stats.temperature_c if stats else None
                self.value_started_at = started_at
            self.refreshing = False

    def snapshot(self, *, wait_s: float = 0.0, now: float | None = None) -> float | None:
        if platform.system() != "Darwin":
            return None
        current = time.monotonic() if now is None else now
        with self.lock:
            if not self.refreshing and (self.started_at == 0.0 or current - self.started_at >= 10.0):
                thread = threading.Thread(target=self._refresh, args=(self.generation, current), daemon=True)
                try:
                    thread.start()
                except RuntimeError:
                    pass  # Keep the previous snapshot and allow the next request to retry.
                else:
                    self.started_at = current
                    self.refreshing = True
                    self.thread = thread
            thread = self.thread
        if thread is not None and wait_s > 0:
            thread.join(timeout=min(wait_s, 1.0))
        with self.lock:
            current = time.monotonic() if now is None else now
            # A stuck native call cannot create more workers or keep old data.
            return self.value if self.value_started_at > 0 and observation_is_fresh(self.value_started_at, current, 30.0) else None

    def close(self) -> bool:
        """Retire a headless owner; a blocked native call keeps its slot."""
        self.invalidate()
        with self.lock:
            thread = self.thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        return thread is None or not thread.is_alive()

    def health_observation(self) -> tuple[SSDStats | None, float | None, str]:
        """Return the original observation clock even when its cache expires."""
        now = time.monotonic()
        with self.lock:
            stamp = self.value_started_at or None
            if self.stats is None:
                return None, stamp, "starting" if self.refreshing and stamp is None else "unavailable"
            if not observation_is_fresh(self.stats.sampled_at, now, 30.0):
                return None, self.stats.sampled_at, "stale"
            return self.stats, self.stats.sampled_at, "ok"

    def health_snapshot(self, *, now: float | None = None) -> SSDStats | None:
        """Inspect the existing cache only; never start another native read."""
        current = time.monotonic() if now is None else now
        with self.lock:
            return self.stats if self.stats and observation_is_fresh(self.stats.sampled_at, current, 30.0) else None


MEMORY_BATTERY_INTERVAL = 2.0
CHARGE_DATA_MAX_AGE = 3.0
CPU_LOAD_POLL_INTERVAL = 0.5
IO_POLL_INTERVAL = 1.0
PROCESS_POLL_INTERVAL = 2.0
SUDO_COMMAND_TIMEOUT = 8.0


class SampleStream(Protocol):
    def samples(self) -> Iterable[MetricSample]: ...
    def stop(self) -> None: ...


class Keepalive(Protocol):
    def start(self) -> None: ...
    def stop(self, timeout: float = SUDO_COMMAND_TIMEOUT + 1.0) -> bool: ...


StreamFactory = Callable[[bool, int], SampleStream]
SideWorker = Callable[[queue.Queue[SideMetricsUpdate], threading.Event, SideMetricsPollState, bool], None]


@dataclass(frozen=True)
class DashboardServices:
    """Explicit application boundary; sessions never import UI/native readers."""

    stream_factory: StreamFactory
    apply_cpu_usage: Callable[[MetricSample, float | None], bool]
    keepalive_factory: Callable[[], Keepalive]
    side_worker: SideWorker
    gpu_worker: SideWorker
    invalidate_storage: Callable[[], None]
    revoke_sudo: Callable[[], str | None]


class LatestQueue(queue.Queue):
    """Bounded, nonblocking handoff: discard the oldest pending observation."""

    def __init__(self, *, maxsize: int) -> None:
        if maxsize < 1:
            raise ValueError("telemetry buffer capacity must be positive")
        super().__init__(maxsize=maxsize)

    def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:
        with self.not_full:
            if self._qsize() >= self.maxsize:
                dropped = self._get()
                self.unfinished_tasks -= 1
                self.on_drop(dropped, self.queue[0] if self.queue else item)
            self._put(item)
            self.unfinished_tasks += 1
            self.not_empty.notify()

    def on_drop(self, dropped: Any, first: Any) -> None:
        pass


class SampleQueue(LatestQueue):
    def __init__(self) -> None:
        super().__init__(maxsize=32)

    def on_drop(self, dropped: MetricSample, first: MetricSample) -> None:
        if first.history_gap_at is None:
            first.history_gap_at = dropped.history_gap_at
            if first.history_gap_at is None:
                first.history_gap_at = dropped.received_at


class SideMetricsQueue(queue.Queue):
    """One pending snapshot, coalesced independently for each reader."""

    def __init__(self) -> None:
        super().__init__(maxsize=1)

    def put(self, item: SideMetricsUpdate, block: bool = True, timeout: float | None = None) -> None:
        with self.not_full:
            if self._qsize():
                item = merge_side_updates(self._get(), item)
                self.unfinished_tasks -= 1
            self._put(item)
            self.unfinished_tasks += 1
            self.not_empty.notify()


def side_metric_max_age(source: str, interval: float) -> float:
    if source == "ioreg":
        return CHARGE_DATA_MAX_AGE
    minimum = {"vm": MEMORY_BATTERY_INTERVAL, "bandwidth": 1.0, "cpu": CPU_LOAD_POLL_INTERVAL,
               "io": IO_POLL_INTERVAL, "ps": PROCESS_POLL_INTERVAL}.get(source, PROCESS_POLL_INTERVAL)
    return observation_max_age_s(max(minimum, interval))


def join_owned_thread(worker: threading.Thread, timeout: float) -> bool:
    """Confirm completion without losing an interrupted, unacknowledged start."""
    if worker.ident is None:
        return False
    try:
        worker.join(timeout=timeout)
    except RuntimeError:
        # An ID can be published before Thread.join accepts the start. A live
        # thread's join error is a real cleanup failure and must propagate.
        if worker.is_alive():
            raise
        return False
    return not worker.is_alive()


class DashboardSampler:
    """Own the main reader's generation, retries, observations and idle clocks.

    Only pump writes from a worker. All other transitions run on the UI thread.
    Restarting never changes the acquisition time of the last good sample.
    """

    def __init__(self, interval: float, mock: bool, history: History, *, stream_factory: StreamFactory, apply_cpu_usage: Callable[[MetricSample, float | None], bool]) -> None:
        self.interval, self.mock, self.history = interval, mock, history
        self.stream_factory, self.apply_cpu_usage = stream_factory, apply_cpu_usage
        self.sample_queue = SampleQueue()
        self.events = LatestQueue(maxsize=8)
        self.generation = 0
        self.stream: SampleStream | None = None
        self.worker: threading.Thread | None = None
        self.retry = SamplerRetryState()
        self.restart_pending = False
        self.stopped = False
        self.retiring = False
        self.closed = False
        self.started_at = time.monotonic()
        self.last_good_sample_at = 0.0
        self.latest: MetricSample | None = None
        self.latest_stale = False
        self.freq_cache: dict[str, float] = {}
        self.cpu_usage_pct: float | None = None
        self.native_cpu_load: tuple[float | None, str | None] = (None, None)

    def pump(self, stream: SampleStream, generation: int, destination: queue.Queue[MetricSample]) -> None:
        try:
            for sample in stream.samples():
                if not self.closed and generation == self.generation:
                    sample.received_at = time.monotonic()
                    destination.put(sample)
        except Exception as exc:
            if not self.closed and generation == self.generation:
                destination.put(MetricSample(warning=f"sampler stopped: {exc}"))
        finally:
            self.events.put((generation, "stopped"))

    def start(self) -> None:
        if self.closed or self.stream is not None:
            raise RuntimeError("sampler already started or closed")
        self.stream = self.stream_factory(self.mock, int(self.interval * 1000))
        self.worker = threading.Thread(target=self.pump, args=(self.stream, self.generation, self.sample_queue), daemon=True)
        self.worker.start()
        self.started_at = time.monotonic()

    def _retire_stream(self) -> None:
        # Retire before stop/join: late publications cannot enter the new queue.
        self.generation += 1
        failure: BaseException | None = None
        try:
            if self.stream is not None:
                self.stream.stop()
        except BaseException as exc:
            failure = exc
        joined = self.worker is None
        try:
            if self.worker is not None:
                joined = join_owned_thread(self.worker, 2.0)
            if joined and self.stream is not None:
                joined = bool(getattr(self.stream, "shutdown_complete", True))
        except BaseException as exc:
            if failure is None:
                failure = exc
        self.retiring = not joined or failure is not None
        if not self.retiring:
            self.stream = self.worker = None
        if failure is not None:
            raise failure

    def restart(self, interval: float, *, manual: bool = True) -> None:
        if self.closed:
            raise RuntimeError("sampler closed")
        if not manual or self.restart_pending or self.latest_stale:
            self.freq_cache.clear()
        if not self.retiring:
            self._retire_stream()
        self.interval = interval
        self.sample_queue = SampleQueue()
        self.restart_pending = self.retiring
        self.stopped = False
        if manual:
            self.retry.reset()
        if not self.retiring:
            self.start()

    def stop(self) -> None:
        self.closed = True
        if self.stream is not None or self.worker is not None:
            self._retire_stream()

    def set_cpu_usage(self, value: float | None, sampled_at: float | None = None) -> None:
        if self.closed:
            return
        self.cpu_usage_pct = value
        if self.latest is None or self.latest_stale:
            return
        stamp = time.monotonic() if sampled_at is None else sampled_at
        if self.apply_cpu_usage(self.latest, value):
            self.history.add_cpu_usage(value, stamp)
        elif value is None and self.latest.cpu_usage_source == "mach":
            self.latest.cpu_usage_pct, self.latest.cpu_usage_source = self.native_cpu_load
            self.history.add_cpu_usage(None, stamp)

    def invalidate_for_gap(self) -> None:
        if self.latest is not None:
            self.latest = MetricSample(telemetry_source=self.latest.telemetry_source, warning="waiting for fresh sample after clock gap")
        self.latest_stale = True
        self.last_good_sample_at = 0.0
        self.cpu_usage_pct = None
        self.freq_cache.clear()

    def _receive(self, sample: MetricSample) -> str:
        if sample.history_gap_at is not None:
            self.history.add(MetricSample(), now=sample.history_gap_at)
            self.freq_cache.clear()
        if not powermetrics_sample_is_usable(sample):
            self.freq_cache.clear()
            detail = sample.warning or "powermetrics sample contained no usable telemetry"
            return f"sampler warning: {detail.splitlines()[0]}"
        self.latest, self.latest_stale = sample, False
        self.native_cpu_load = sample.cpu_usage_pct, sample.cpu_usage_source
        self.apply_cpu_usage(sample, self.cpu_usage_pct)
        keep_last_nonzero_frequencies(sample, self.freq_cache)
        self.last_good_sample_at = sample.received_at if sample.received_at is not None else time.monotonic()
        if not self.stopped:
            # Known EOF still requires restart after its final queued sample.
            self.restart_pending = False
            self.retry.reset()
        self.history.add(sample, now=self.last_good_sample_at)
        age = time.strftime("%H:%M:%S", time.localtime(sample.timestamp))
        return f"last sample {age}" + ("; partial data" if sample.warning else "")

    def poll(self) -> str | None:
        if self.closed or self.stream is None:
            return None
        status = None
        while True:
            try:
                status = self._receive(self.sample_queue.get_nowait())
            except queue.Empty:
                break
        while True:
            try:
                generation, event = self.events.get_nowait()
                if generation == self.generation and event == "stopped":
                    self.stopped = True
                    if not self.restart_pending:
                        delay = self.retry.schedule()
                        self.restart_pending = True
                        status = f"sampler stopped; restarting in {delay:.1f}s"
            except queue.Empty:
                break
        now = time.monotonic()
        max_age = observation_max_age_s(self.interval)
        if self.latest is not None and not self.latest_stale and not observation_is_fresh(self.last_good_sample_at, now, max_age):
            self.latest = MetricSample(telemetry_source=self.latest.telemetry_source, warning="last measurement stale")
            self.latest_stale = True
            self.freq_cache.clear()
        if self.retiring:
            if self.worker is not None and not join_owned_thread(self.worker, 0.0):
                return "sampler stopping; waiting for previous worker"
            self._retire_stream()
            if self.retiring:
                return "sampler stopping; waiting for previous process"
            self.retiring = self.restart_pending = self.stopped = False
            self.start()
            return "restarting sampler"
        stale_age = now - max(self.last_good_sample_at, self.started_at)
        if not self.restart_pending and stale_age > max_age:
            delay = self.retry.schedule(now)
            self.restart_pending = True
            status = f"sampler stale; restarting in {delay:.1f}s"
        if self.restart_pending and self.retry.ready(now):
            self.restart(self.interval, manual=False)
            status = "restarting sampler"
        return status


class SideMetricsState:
    """Own side observations and validity; never retain UI arguments or focus.

    Charge updates return a selection key for the UI to reconcile. Process
    invalidation advances a revision so the UI can cancel its pending action.
    """

    def __init__(self, sampler: DashboardSampler) -> None:
        self.sampler, self.history = sampler, sampler.history
        self.unavailable_memory = MemoryStats(read_status=dict.fromkeys(("total", "vm_stat", "pressure", "swap"), "unavailable"))
        self.memory = self.unavailable_memory
        self.memory_bandwidth = MemoryBandwidthStats()
        self.io = IoStats()
        self.charge = ChargeObservation()
        self.processes: list[ProcessInfo] = []
        self.processes_received = False
        self.process_revision = 0
        self.process_not_before = -math.inf
        self.process_gpu_pcts: dict[ProcessIdentity, float] = {}
        self.process_gpu_expires_at = 0.0
        self.warnings: dict[str, str] = {}
        self.observed_at: dict[str, float] = {}
        self.observation_epoch = 0

    def clear_process_rows(self) -> None:
        self.processes = []

    def clear_io(self) -> None:
        self.io = IoStats()

    def invalidate_processes(self) -> None:
        self.clear_process_rows()
        self.process_gpu_pcts = {}
        self.process_gpu_expires_at = 0.0
        self.processes_received = False
        self.process_revision += 1

    def invalidate_process_identity(self) -> None:
        self.process_not_before = time.monotonic()
        self.invalidate_processes()

    def invalidate_charge(self, diagnostic_index: int) -> None:
        self.charge.invalidate(diagnostic_index)
        self.history.charge_waiting_for_sample = True

    def record_warning(self, warning: str, diagnostic_index: int, sampled_at: float | None = None) -> None:
        source = warning.split(":", 1)[0]
        self.warnings[source] = warning
        if source == "ioreg":
            self.invalidate_charge(diagnostic_index)
        elif source == "vm":
            self.memory = self.unavailable_memory
        elif source == "bandwidth":
            self.memory_bandwidth = MemoryBandwidthStats()
            self.history.add_memory_bandwidth(self.memory_bandwidth, time.monotonic() if sampled_at is None else sampled_at)
        elif source == "cpu":
            self.sampler.set_cpu_usage(None, sampled_at)
        elif source == "ps":
            self.invalidate_processes()
        elif source == "io":
            self.clear_io()
            self.history.add_io(self.io, time.monotonic() if sampled_at is None else sampled_at)
        elif source == "process-gpu":
            self.process_gpu_pcts = {}
            self.process_gpu_expires_at = 0.0

    def invalidate_for_gap(self, epoch: int, diagnostic_index: int) -> None:
        self.observation_epoch = epoch
        self.process_not_before = -math.inf
        self.observed_at.clear()
        self.memory = self.unavailable_memory
        self.memory_bandwidth = MemoryBandwidthStats()
        self.clear_io()
        self.invalidate_processes()
        self.invalidate_charge(diagnostic_index)

    def expire(self, interval: float, poll_io: bool, poll_processes: bool, diagnostic_index: int) -> None:
        if self.sampler.closed:
            return
        now = time.monotonic()
        for source, sampled_at in tuple(self.observed_at.items()):
            max_age = side_metric_max_age(source, interval)
            if not observation_is_fresh(sampled_at, now, max_age):
                del self.observed_at[source]
                self.record_warning(f"{source}:stale", diagnostic_index, sampled_at + max_age)
                if (source == "io" and not poll_io) or (source in {"ps", "process-gpu"} and not poll_processes):
                    self.warnings.pop(source, None)
        self.expire_charge(diagnostic_index, now)

    def expire_charge(self, diagnostic_index: int, now: float) -> None:
        if self.charge.expired(now, CHARGE_DATA_MAX_AGE):
            self.invalidate_charge(diagnostic_index)
            self.warnings["ioreg"] = "ioreg:stale"

    def apply(self, update: SideMetricsUpdate, interval: float, diagnostic_index: int) -> tuple[bool, str | None]:
        if self.sampler.closed or update.observation_epoch != self.observation_epoch:
            return False, None
        now = time.monotonic()
        charge_updated, selected_key = False, None
        for source, started_at in update.source_times.items():
            if source in {"ps", "process-gpu"} and started_at < self.process_not_before:
                continue
            if not observation_is_fresh(started_at, now, side_metric_max_age(source, interval)):
                self.observed_at.pop(source, None)
                self.record_warning(f"{source}:stale", diagnostic_index, now)
                continue
            self.observed_at[source] = started_at
            if source in update.history_gaps:
                stamp = update.history_gaps[source]
                if source == "cpu":
                    self.history.add_cpu_usage(None, stamp)
                elif source == "io":
                    self.history.add_io(IoStats(), stamp)
                elif source == "bandwidth":
                    self.history.add_memory_bandwidth(MemoryBandwidthStats(), stamp)
                elif source == "ioreg":
                    self.history.add_charge(BatteryStats(), UsbCStats(), stamp)
            if source == "vm" and update.memory is not None:
                self.memory = update.memory
            elif source == "bandwidth" and update.memory_bandwidth is not None:
                self.memory_bandwidth = update.memory_bandwidth
                self.history.add_memory_bandwidth(self.memory_bandwidth)
            elif source == "ioreg":
                if update.battery is not None:
                    self.charge.receive_battery(update.battery, now)
                if update.usb_c is not None:
                    selected_key = self.charge.receive_usb(update.usb_c, diagnostic_index, now)
                    self.history.add_charge(self.charge.battery, self.charge.usb_c)
                    charge_updated = True
            elif source == "cpu":
                self.sampler.set_cpu_usage(update.cpu_usage_pct, update.cpu_sampled_at)
            elif source == "io" and update.io_stats is not None:
                self.io = update.io_stats
                self.history.add_io(self.io, update.io_sampled_at)
            elif source == "ps" and update.processes is not None:
                self.processes = update.processes
                self.processes_received = True
            elif source == "process-gpu":
                self.process_gpu_pcts = update.process_gpu_pcts or {}
                self.process_gpu_expires_at = update.process_gpu_expires_at
            for recovered in update.recovered:
                if side_metric_source(recovered) == source:
                    self.warnings.pop(recovered, None)
            for warning in update.warnings:
                if side_metric_source(warning) == source:
                    stamp = {"cpu": update.cpu_sampled_at, "io": update.io_sampled_at}.get(source)
                    self.record_warning(warning, diagnostic_index, stamp)
        selected_index = diagnostic_index
        if charge_updated:
            selected_index = next((i for i, port in enumerate(self.charge.usb_c.diagnostics) if port.key == selected_key), 0)
        self.expire_charge(selected_index, now)
        return charge_updated, selected_key

    def refresh_process_gpu(self, visible: bool) -> None:
        if not visible or time.monotonic() >= self.process_gpu_expires_at:
            self.process_gpu_pcts = {}
        for process in self.processes:
            process.gpu_pct = self.process_gpu_pcts.get(gpu_process_identity(process))


class DashboardSession:
    """Own sampler, side workers and keepalive, including partial startup."""

    def __init__(self, interval: float, mock: bool, history: History, *, services: DashboardServices) -> None:
        self.mock, self.services = mock, services
        self.sampler = DashboardSampler(interval, mock, history, stream_factory=services.stream_factory, apply_cpu_usage=services.apply_cpu_usage)
        self.metrics = SideMetricsState(self.sampler)
        self.side_queue = SideMetricsQueue()
        self.side_stop = threading.Event()
        self.poll_state = SideMetricsPollState()
        self.sudo_keeper = services.keepalive_factory()
        self.side_workers: list[threading.Thread] = []
        self.started = False

    def start(self) -> None:
        if self.started or self.side_stop.is_set():
            raise RuntimeError("dashboard session already started or closed")
        self.started = True
        try:
            self.sampler.start()
            if not self.mock:
                self.sudo_keeper.start()
            for target in (self.services.side_worker, self.services.gpu_worker):
                worker = threading.Thread(target=target, args=(self.side_queue, self.side_stop, self.poll_state, self.mock), daemon=True)
                self.side_workers.append(worker)
                worker.start()
        except BaseException:
            self.stop()
            raise

    def handle_clock_gap(self, diagnostic_index: int) -> bool:
        if self.side_stop.is_set():
            return False
        epoch = self.poll_state.observe_clock()
        if epoch == self.metrics.observation_epoch:
            return False
        self.services.invalidate_storage()
        self.sampler.invalidate_for_gap()
        self.metrics.invalidate_for_gap(epoch, diagnostic_index)
        self.sampler.history.add_gap(time.monotonic())
        self.sampler.restart(self.sampler.interval)
        return True

    def request_process_refresh(self) -> None:
        if not self.side_stop.is_set():
            self.metrics.invalidate_process_identity()
            self.poll_state.request_refresh()

    def stop(self) -> bool:
        self.side_stop.set()
        keeper_stopped = True
        failure: BaseException | None = None
        for stop in (self.sampler.stop, self.sudo_keeper.stop):
            try:
                if stop() is False:
                    keeper_stopped = False
            except BaseException as exc:
                if failure is None:
                    failure = exc
        remaining = []
        for worker in self.side_workers:
            try:
                if not join_owned_thread(worker, 2.5):
                    remaining.append(worker)
            except BaseException as exc:
                remaining.append(worker)
                if failure is None:
                    failure = exc
        # Keep ownership when a join fails or times out; another stop can retry.
        self.side_workers = remaining
        if failure is not None:
            raise failure
        return (keeper_stopped and not remaining and self.sampler.stream is None
                and self.sampler.worker is None)

    def revoke_sudo(self) -> str | None:
        """Revoke only after all owned credential users have stopped."""
        try:
            if not self.sudo_keeper.stop(timeout=SUDO_COMMAND_TIMEOUT + 1.0):
                return "sudo keepalive did not stop; timestamp not revoked and cached authorization may remain valid"
        except Exception as exc:
            return f"sudo keepalive shutdown failed; timestamp not revoked: {exc}"
        if self.sampler.stream is not None or self.sampler.worker is not None:
            return "sampler shutdown was not confirmed; sudo timestamp not revoked"
        if self.side_workers:
            return "side worker shutdown was not confirmed; sudo timestamp not revoked"
        return self.services.revoke_sudo()


CHARGE_POLL_INTERVAL = 0.75
