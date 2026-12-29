"""Normalized observations, identities, freshness and bounded history models."""

from __future__ import annotations

import argparse
import copy
import math
import threading
import time
from dataclasses import dataclass, field, replace
from collections import deque
from itertools import islice
from typing import Iterable

from .asmond_layout import Rect


PROCESS_GPU_UNAVAILABLE_BACKOFF = 60.0


def observation_is_fresh(started_at: float | None, now: float, max_age_s: float) -> bool:
    """Receipt and retries never renew an observation's acquisition age."""
    return started_at is not None and 0 <= now - started_at <= max_age_s


def observation_max_age_s(interval_s: float) -> float:
    return max(5.0, 3 * interval_s)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass
class CoreMetric:
    label: str
    usage_pct: float | None = None
    freq_mhz: float | None = None


@dataclass(frozen=True)
class SSDStats:
    model: str | None = None
    serial_number: str | None = None
    temperature_c: float | None = None
    critical_warning: int | None = None
    available_spare_pct: int | None = None
    spare_threshold_pct: int | None = None
    percentage_used: int | None = None
    data_units_read: int | None = None
    data_units_written: int | None = None
    power_on_hours: int | None = None
    unsafe_shutdowns: int | None = None
    media_errors: int | None = None
    power_cycles: int | None = None
    error_log_entries: int | None = None
    sampled_at: float | None = None

    @property
    def read_bytes(self) -> int | None:
        return self.data_units_read * 512000 if self.data_units_read is not None else None

    @property
    def written_bytes(self) -> int | None:
        return self.data_units_written * 512000 if self.data_units_written is not None else None


@dataclass
class MemoryStats:
    total_bytes: int = 0
    available_bytes: int = 0
    cached_bytes: int = 0
    free_bytes: int = 0
    active_bytes: int = 0
    wired_bytes: int = 0
    compressed_bytes: int = 0
    swap_total_bytes: int = 0
    swap_used_bytes: int = 0
    swap_free_bytes: int = 0
    system_free_pct: float | None = None
    # Live readers record which counters were acquired. Legacy callers and
    # demo samples can still provide the calculated fields directly.
    vm_page_size_bytes: int | None = None
    vm_pages: dict[str, int] = field(default_factory=dict)
    vm_sampled_at: float | None = None
    read_status: dict[str, str] = field(default_factory=dict)
    pressure_level: int | None = None
    file_backed_bytes: int | None = None
    speculative_bytes: int | None = None

    @property
    def pressure_state(self) -> str | None:
        if type(self.pressure_level) is not int:
            return None
        return {1: "Normal", 2: "Warn", 4: "Critical"}.get(self.pressure_level)

    def vm_value(self, value: int | None, *keys: str) -> int | None:
        if "vm_stat" not in self.read_status:
            return value
        if self.read_status["vm_stat"] == "ok" and all(key in self.vm_pages for key in keys):
            return value
        return None

    @property
    def reclaimable_bytes(self) -> int | None:
        return self.vm_value(self.available_bytes, "pages free", "file-backed pages", "pages purgeable")

    @property
    def swap_usage_bytes(self) -> int | None:
        return self.swap_used_bytes if self.read_status.get("swap", "ok") == "ok" else None

    @property
    def used_bytes(self) -> int | None:
        # Use the same snapshot's raw free/file-backed counters. Purgeable
        # pages are not subtracted again; Cache is a different, overlapping view.
        if self.total_bytes <= 0 or self.read_status.get("total", "ok") != "ok" or self.file_backed_bytes is None:
            return None
        free = self.vm_value(self.free_bytes, "pages free")
        file_backed = self.vm_value(self.file_backed_bytes, "file-backed pages")
        if free is None or file_backed is None:
            return None
        used = self.total_bytes - free - file_backed
        return used if 0 <= used <= self.total_bytes else None

    @property
    def used_pct(self) -> float | None:
        used = self.used_bytes
        if self.total_bytes <= 0 or used is None:
            return None
        return _clamp(used / self.total_bytes * 100.0, 0.0, 100.0)

    @property
    def pressure_pct(self) -> float | None:
        if self.system_free_pct is None or self.read_status.get("pressure", "ok") != "ok":
            return None
        return _clamp(100.0 - self.system_free_pct, 0.0, 100.0)

    @property
    def physical_used_bytes(self) -> int | None:
        free = self.vm_value(self.free_bytes, "pages free")
        speculative = self.vm_value(self.speculative_bytes, "pages speculative")
        if self.total_bytes <= 0 or free is None or speculative is None:
            return None
        return max(0, self.total_bytes - min(self.total_bytes, free + speculative))

    @property
    def physical_used_pct(self) -> float | None:
        used = self.physical_used_bytes
        if self.total_bytes <= 0 or used is None:
            return None
        return _clamp(used / self.total_bytes * 100.0, 0.0, 100.0)


@dataclass
class MemoryBandwidthStats:
    read_bps: float | None = None
    write_bps: float | None = None
    sampled_at: float | None = None
    source: str | None = None
    status: str | None = None

    @property
    def total_bps(self) -> float | None:
        if self.read_bps is None or self.write_bps is None:
            return None
        return self.read_bps + self.write_bps


@dataclass
class BatteryStats:
    power_mw: float | None = None
    temperature_c: float | None = None
    charge_pct: float | None = None
    health_pct: float | None = None
    cycle_count: int | None = None
    time_remaining_min: int | None = None
    charging: bool | None = None
    external_connected: bool | None = None
    design_capacity: int | None = None
    max_capacity: int | None = None
    raw_max_capacity: int | None = None


@dataclass
class CableInfo:
    cable_type: str = ""
    current_label: str = ""
    max_voltage_v: float | None = None
    max_power_w: float | None = None
    speed_label: str = ""
    vendor_id: int | None = None
    product_id: int | None = None
    pd_revision: str = ""


@dataclass
class UsbDeviceInfo:
    manufacturer: str = ""
    product: str = ""
    storage_manufacturer: str = ""
    storage_model: str = ""
    capacity_bytes: int | None = None
    medium_type: str = ""


@dataclass
class PortDiagnostic:
    key: str
    label: str
    mapped: bool = True
    connected: bool | None = None
    liquid_detected: bool | None = None
    liquid_state: str = ""
    measurement_status: str = ""
    counters: dict[str, int] = field(default_factory=dict)
    deltas: dict[str, int] = field(default_factory=dict)
    events: list[tuple[float, str]] = field(default_factory=list)
    raw_trace: bytes = b""
    source: str = ""
    overcurrent_active: bool | None = None
    counter_sources: dict[str, str] = field(default_factory=dict)


@dataclass
class UsbCPortStats:
    label: str
    connected: bool = False
    role: str = "unknown"
    voltage_v: float | None = None
    current_a: float | None = None
    power_w: float | None = None
    max_power_w: float | None = None
    pdo_labels: list[str] = field(default_factory=list)
    cable_info: CableInfo | None = None
    cable_query_supported: bool = False
    active_transports: list[str] = field(default_factory=list)
    data_link_speed_bps: int | None = None
    data_link_query_supported: bool = False
    device_info: UsbDeviceInfo | None = None
    charge_query_supported: bool = True
    # Explicit connection evidence for telemetry; the UI retains its fallback.
    observed_connected: bool | None = None
    transports_reported: bool = False

    @property
    def dp_alt_mode(self) -> bool | None:
        if not self.connected or self.label == "MagSafe" or not self.transports_reported:
            return None
        return "DisplayPort" in self.active_transports

    @property
    def dp_alt_label(self) -> str:
        value = self.dp_alt_mode
        return "unavailable" if value is None else "active" if value else "not active"


@dataclass
class HpmPortInfo:
    label: str
    connected: bool = False
    port_type: str = ""
    port_type_code: int | None = None
    port_number: int | None = None
    active_transports: list[str] = field(default_factory=list)
    label_is_explicit: bool = False
    identity_invalid: bool = False
    observed_connected: bool | None = None
    transports_reported: bool = False


@dataclass
class UsbCStats:
    ports: list[UsbCPortStats] = field(default_factory=list)
    active_index: int | None = None
    external_connected: bool | None = None
    charging: bool | None = None
    system_voltage_v: float | None = None
    system_current_a: float | None = None
    system_power_w: float | None = None
    adapter_voltage_v: float | None = None
    adapter_current_a: float | None = None
    adapter_contract_power_w: float | None = None
    adapter_power_w: float | None = None
    adapter_name: str = ""
    input_kind: str = ""
    diagnostics: list[PortDiagnostic] = field(default_factory=list)
    sampled_at: float | None = None

    @property
    def active_port(self) -> UsbCPortStats | None:
        if self.active_index is None:
            return None
        if 0 <= self.active_index < len(self.ports):
            return self.ports[self.active_index]
        return None


@dataclass
class ChargeObservation:
    battery: BatteryStats = field(default_factory=BatteryStats)
    usb_c: UsbCStats = field(default_factory=UsbCStats)
    received_at: float | None = None
    resume_port: str | None = None
    liquid_reports: dict[str, str] = field(default_factory=dict)

    def selected_port(self, index: int) -> str | None:
        ports = self.usb_c.diagnostics
        return ports[index % len(ports)].key if ports else self.resume_port

    def receive_battery(self, battery: BatteryStats, now: float) -> None:
        self.battery = battery
        self.received_at = now

    def receive_usb(self, usb_c: UsbCStats, index: int, now: float) -> str | None:
        selected = self.selected_port(index)
        self.usb_c = usb_c
        self.received_at = usb_c.sampled_at if usb_c.sampled_at is not None else now
        self.resume_port = None if usb_c.diagnostics else selected
        for port in usb_c.diagnostics:
            if port.liquid_detected is True:
                self.liquid_reports[port.key] = port.label
            elif port.liquid_detected is False:
                self.liquid_reports.pop(port.key, None)
        return selected

    def invalidate(self, index: int) -> None:
        self.resume_port = self.selected_port(index)
        self.battery, self.usb_c = BatteryStats(), UsbCStats()
        self.received_at = None

    def expired(self, now: float, max_age: float) -> bool:
        return self.received_at is not None and not observation_is_fresh(self.received_at, now, max_age)


@dataclass
class IoSnapshot:
    timestamp: float = field(default_factory=time.monotonic)
    disk_read_bytes: int = 0
    disk_write_bytes: int = 0
    net_in_bytes: int = 0
    net_out_bytes: int = 0
    # None denotes a legacy totals-only snapshot; an empty map has no verified identities.
    disk_counters: dict[int, tuple[int, int]] | None = None
    net_counters: dict[tuple[str, str, str], tuple[int, int]] | None = None
    disk_sampled_at: float | None = None
    net_sampled_at: float | None = None
    failed_readers: tuple[str, ...] = ()


@dataclass
class IoStats:
    disk_read_bps: float | None = None
    disk_write_bps: float | None = None
    net_in_bps: float | None = None
    net_out_bps: float | None = None

    @property
    def disk_bps(self) -> float | None:
        if self.disk_read_bps is None and self.disk_write_bps is None:
            return None
        return (self.disk_read_bps or 0.0) + (self.disk_write_bps or 0.0)


@dataclass
class ProcessInfo:
    pid: int
    cpu_pct: float
    mem_pct: float  # Raw ps RSS percentage, retained for recording compatibility.
    rss_kib: int
    command: str
    ppid: int | None = None
    etime: str = ""
    full_command: str = ""
    user: str = ""
    gpu_pct: float | None = None
    start_time: str = ""
    cpu_time_s: float | None = None
    cpu_power_mw: float | None = None
    memory_bytes: int | None = None  # Kernel physical footprint; never an RSS fallback.
    memory_pct: float | None = None


ProcessIdentity = tuple[int, str, int | None, str, str]


def sampling_gap_limit_s(interval_s: float) -> float:
    return max(5.0, interval_s * 2.5)


def sampling_clock_gap(
    previous: tuple[float, float], current: tuple[float, float], interval_s: float,
) -> tuple[float, float] | None:
    wall_delta = current[0] - previous[0]
    monotonic_delta = current[1] - previous[1]
    if (
        monotonic_delta <= 0
        or monotonic_delta > sampling_gap_limit_s(interval_s)
        or abs(wall_delta - monotonic_delta) > max(2.0, interval_s * 0.5)
    ):
        return wall_delta, monotonic_delta
    return None


SIDE_METRIC_FIELDS = {
    "vm": ("memory",),
    "bandwidth": ("memory_bandwidth",),
    "ioreg": ("battery", "usb_c"),
    "cpu": ("cpu_usage_pct", "cpu_sampled_at"),
    "io": ("io_stats", "io_sampled_at"),
    "ps": ("processes",),
    "process-gpu": ("process_gpu_pcts",),
}


def side_metric_source(status: str) -> str:
    source = status.split(":", 1)[0]
    return "io" if source in {"io-disk", "io-network"} else source


@dataclass
class SideMetricsUpdate:
    memory: MemoryStats | None = None
    memory_bandwidth: MemoryBandwidthStats | None = None
    battery: BatteryStats | None = None
    usb_c: UsbCStats | None = None
    cpu_usage_pct: float | None = None
    io_stats: IoStats | None = None
    processes: list[ProcessInfo] | None = None
    process_gpu_pcts: dict[ProcessIdentity, float] | None = None
    process_gpu_expires_at: float = 0.0
    warnings: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    observation_epoch: int = 0
    cpu_sampled_at: float | None = None
    io_sampled_at: float | None = None
    source_times: dict[str, float] = field(default_factory=dict)
    history_gaps: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        sources = {source for source, names in SIDE_METRIC_FIELDS.items()
                   if any(getattr(self, name) is not None for name in names)}
        sources.update(side_metric_source(status) for status in (*self.warnings, *self.recovered))
        for source in sources:
            self.source_times.setdefault(source, time.monotonic())


def merge_side_updates(previous: SideMetricsUpdate, current: SideMetricsUpdate) -> SideMetricsUpdate:
    """Keep the latest observation of every source, including failures and gaps."""
    if previous.observation_epoch != current.observation_epoch:
        return current if current.observation_epoch > previous.observation_epoch else previous
    changed = current.source_times.keys()
    fields = {name: getattr(current, name) for source in changed
              for name in SIDE_METRIC_FIELDS.get(source, ())}
    if "process-gpu" in changed:
        fields["process_gpu_expires_at"] = current.process_gpu_expires_at
    gaps = {**previous.history_gaps, **current.history_gaps}
    for source in {"cpu", "io", "ioreg", "bandwidth"}.intersection(changed, previous.source_times):
        if source == "ioreg":
            stamp = previous.usb_c.sampled_at if previous.usb_c is not None else None
        elif source == "bandwidth":
            stamp = previous.memory_bandwidth.sampled_at if previous.memory_bandwidth is not None else None
        else:
            stamp = getattr(previous, f"{source}_sampled_at")
        gaps.setdefault(source, previous.source_times[source] if stamp is None else stamp)
    return replace(
        previous, **fields,
        source_times={**previous.source_times, **current.source_times}, history_gaps=gaps,
        warnings=[s for s in previous.warnings if side_metric_source(s) not in changed] + current.warnings,
        recovered=[s for s in previous.recovered if side_metric_source(s) not in changed] + current.recovered,
    )


@dataclass
class SideMetricsPollState:
    poll_io: bool = False
    poll_processes: bool = False
    sample_interval_s: float = 1.0
    revision: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    _observation_epoch: int = field(default=0, init=False, repr=False)
    _last_clock: tuple[float, float] | None = field(default=None, init=False, repr=False)

    def observe_clock(self) -> int:
        # All dashboard readers share the gap, whichever thread wakes first.
        with self.lock:
            clock = (time.time(), time.monotonic())
            previous = self._last_clock
            if previous is not None and clock != previous and sampling_clock_gap(previous, clock, self.sample_interval_s):
                self._observation_epoch += 1
            self._last_clock = clock
            return self._observation_epoch

    def update(self, poll_io: bool, poll_processes: bool, sample_interval_s: float | None = None) -> None:
        with self.lock:
            old_state = (self.poll_io, self.poll_processes, self.sample_interval_s)
            self.poll_io = poll_io
            self.poll_processes = poll_processes
            if sample_interval_s is not None:
                self.sample_interval_s = max(0.1, float(sample_interval_s))
            if (self.poll_io, self.poll_processes, self.sample_interval_s) != old_state:
                self.revision += 1

    def snapshot(self) -> tuple[bool, bool, float, int]:
        with self.lock:
            return self.poll_io, self.poll_processes, self.sample_interval_s, self.revision

    def request_refresh(self) -> None:
        """Wake the existing polling schedule without reading from the UI."""
        with self.lock:
            self.revision += 1


@dataclass
class ProcessGpuProbeState:
    unavailable_until: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def can_probe(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        with self.lock:
            return current >= self.unavailable_until

    def mark_unavailable(self, now: float | None = None, backoff_s: float = PROCESS_GPU_UNAVAILABLE_BACKOFF) -> None:
        current = time.monotonic() if now is None else now
        with self.lock:
            self.unavailable_until = current + backoff_s

    def mark_available(self) -> None:
        with self.lock:
            self.unavailable_until = 0.0


@dataclass
class SamplerRetryState:
    base_delay_s: float = 0.5
    max_delay_s: float = 30.0
    failures: int = 0
    retry_at: float = 0.0

    def schedule(self, now: float | None = None) -> float:
        current = time.monotonic() if now is None else now
        delay = min(self.max_delay_s, self.base_delay_s * (2 ** min(self.failures, 10)))
        self.failures += 1
        self.retry_at = current + delay
        return delay

    def ready(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return self.retry_at > 0.0 and current >= self.retry_at

    def reset(self) -> None:
        self.failures = 0
        self.retry_at = 0.0


@dataclass
class PendingKill:
    pid: int
    ppid: int | None
    user: str
    full_command: str
    command: str
    start_time: str
    until: float

    @classmethod
    def from_process(cls, process: ProcessInfo, until: float) -> "PendingKill":
        return cls(process.pid, process.ppid, process.user, process.full_command, process.command, process.start_time, until)

    def matches(self, process: ProcessInfo) -> bool:
        return (
            self.pid == process.pid
            and self.ppid == process.ppid
            and self.user == process.user
            and self.full_command == process.full_command
            and self.start_time == process.start_time
        )


@dataclass
class MetricSample:
    timestamp: float = field(default_factory=time.time)
    telemetry_source: str | None = None
    cpu_power_mw: float | None = None
    gpu_power_mw: float | None = None
    ane_power_mw: float | None = None
    ram_power_mw: float | None = None
    media_power_mw: float | None = None
    soc_power_mw: float | None = None
    battery_power_mw: float | None = None
    p_usage_pct: float | None = None
    e_usage_pct: float | None = None
    cpu_usage_pct: float | None = None
    cpu_usage_source: str | None = None
    gpu_usage_pct: float | None = None
    ane_usage_pct: float | None = None
    media_usage_pct: float | None = None
    p_freq_mhz: float | None = None
    e_freq_mhz: float | None = None
    gpu_freq_mhz: float | None = None
    cpu_temp_avg_c: float | None = None
    cpu_temp_max_c: float | None = None
    cpu_temp_max_label: str | None = None
    gpu_temp_avg_c: float | None = None
    gpu_temp_max_c: float | None = None
    pmu_temp_avg_c: float | None = None
    pmu_temp_max_c: float | None = None
    airport_temp_c: float | None = None
    power_supply_temp_c: float | None = None
    trackpad_temp_c: float | None = None
    trackpad_actuator_temp_c: float | None = None
    gpu_die_temp_c: float | None = None
    cpu_peci_temp_c: float | None = None
    cpu_proximity_temp_c: float | None = None
    memory_proximity_temp_c: float | None = None
    pch_die_temp_c: float | None = None
    ssd_temp_c: float | None = None
    ssd: SSDStats | None = None
    temperature_source: str | None = None
    soc_temp_c: float | None = None
    temp_max_c: float | None = None
    temp_max_source: str | None = None
    fan_rpm: float | None = None
    fan_rpms: dict[str, float] = field(default_factory=dict)
    raw_smc_temperatures_c: dict[str, float] = field(default_factory=dict)
    cores: list[CoreMetric] = field(default_factory=list)
    thermal_pressure: str | None = None
    throttled: bool | None = None
    throttle_reasons: list[str] = field(default_factory=list)
    performance_limit_reasons: list[str] = field(default_factory=list)
    memory_bandwidth_gbps: dict[str, float] = field(default_factory=dict)
    raw_keys: int = 0
    warning: str | None = None
    received_at: float | None = None
    history_gap_at: float | None = None
    pmu_temp_source: str | None = None


GRAPH_HISTORY_MINUTES = (5, 10, 30)
MIN_INTERVAL = 0.1
MAX_HISTORY_CORES = 256

@dataclass(frozen=True)
class GraphPoint:
    received_at: float
    values: tuple[float | None, ...]
    before_clock_gap: bool = False
    row_spans: tuple[tuple[int, int] | None, ...] = ()


@dataclass
class GraphRegion:
    rect: Rect
    labels: tuple[str, ...]
    unit: str
    columns: list[list[GraphPoint]]


@dataclass(frozen=True)
class GraphSelection:
    label: str
    unit: str
    received_at: float
    value: float
    before_clock_gap: bool


class History:
    def __init__(self, length: int, retention_s: float | None = None) -> None:
        self.length = length
        self.retention_s = retention_s
        self.point_limit: int | None = None
        self.power_window_start = -math.inf
        self.clock_gap_at = -math.inf
        self.charge_waiting_for_sample = False
        for name in (
            "soc_power", "cpu_power", "gpu_power", "ane_power", "ram_power", "power_times",
            "sample_times", "cpu_times", "io_times", "cpu_usage", "gpu_usage", "ane_usage",
            "temp", "disk_read_io", "disk_write_io", "net_in_io", "net_out_io", "charge_samples",
            "bandwidth_times", "bandwidth_read", "bandwidth_write", "bandwidth_total",
        ):
            setattr(self, name, deque(maxlen=length))
        self.core_usage: dict[str, deque] = {}
        # Hit regions belong to the current rendered frame, never to the readers.
        self.hover_enabled = False
        self.graph_regions: list[GraphRegion] = []

    def timestamp_groups(self) -> list[tuple[deque, list[deque]]]:
        return [
            (self.power_times, [self.soc_power, self.cpu_power, self.gpu_power, self.ane_power, self.ram_power]),
            (self.sample_times, [self.gpu_usage, self.ane_usage, self.temp, *self.core_usage.values()]),
            (self.cpu_times, [self.cpu_usage]),
            (self.io_times, [self.disk_read_io, self.disk_write_io, self.net_in_io, self.net_out_io]),
            (self.bandwidth_times, [self.bandwidth_read, self.bandwidth_write, self.bandwidth_total]),
        ]

    def prune(self, now: float) -> None:
        if self.retention_s is None:
            return
        cutoff = now - self.retention_s
        for timestamps, series in self.timestamp_groups():
            while timestamps and timestamps[0] < cutoff:
                timestamps.popleft()
                for values in series:
                    values.popleft()
        while self.charge_samples and self.charge_samples[0][0] < cutoff:
            self.charge_samples.popleft()

    def configure_retention(self, minutes: int, now: float) -> None:
        minutes = minutes if minutes in GRAPH_HISTORY_MINUTES else 10
        self.retention_s = minutes * 60.0
        # Even the fastest supported sampler fits, with a bounded extra gap slot.
        capacity = int(self.retention_s / MIN_INTERVAL) + 2
        self._resize(min(capacity, self.point_limit) if self.point_limit is not None else capacity)
        self.prune(now)

    def add_charge(self, battery: BatteryStats, usb_c: UsbCStats, now: float | None = None) -> None:
        timestamp = now if now is not None else usb_c.sampled_at
        timestamp = time.monotonic() if timestamp is None else timestamp
        if self.charge_samples and timestamp <= self.charge_samples[-1][0]:
            return
        input_w = usb_c.system_power_w if usb_c.external_connected is not False else None
        battery_w = battery.power_mw / 1000 if battery.power_mw is not None else None
        input_w = input_w if input_w is not None and math.isfinite(input_w) and input_w >= 0 else None
        battery_w = battery_w if battery_w is not None and math.isfinite(battery_w) else None
        self.charge_samples.append((timestamp, input_w, battery_w))
        if input_w is not None or battery_w is not None:
            self.charge_waiting_for_sample = False
        self.prune(timestamp)

    def add_cpu_usage(self, value: float | None, now: float) -> None:
        if self.cpu_times and now <= self.cpu_times[-1]:
            return
        self.cpu_times.append(now)
        self.cpu_usage.append(value)

    def add(self, sample: MetricSample, now: float | None = None) -> None:
        timestamp = time.monotonic() if now is None else now
        if self.sample_times and timestamp <= self.sample_times[-1]:
            return
        self.soc_power.append(effective_total_power_mw(sample))
        self.cpu_power.append(sample.cpu_power_mw)
        self.gpu_power.append(sample.gpu_power_mw)
        self.ane_power.append(sample.ane_power_mw)
        self.ram_power.append(sample.ram_power_mw)
        self.power_times.append(timestamp)
        self.sample_times.append(timestamp)
        if sample.cpu_usage_source != "mach":
            self.add_cpu_usage(current_cpu_usage(sample), timestamp)
        self.gpu_usage.append(sample.gpu_usage_pct)
        self.ane_usage.append(sample.ane_usage_pct)
        current_cores = {core.label: core.usage_pct for core in sample.cores}
        for label in current_cores:
            if label not in self.core_usage and len(self.core_usage) < MAX_HISTORY_CORES:
                self.core_usage[label] = deque([None] * (len(self.sample_times) - 1), maxlen=self.length)
        for label, values in self.core_usage.items():
            values.append(current_cores.get(label))
        self.temp.append(sample.soc_temp_c)
        self.prune(timestamp)

    def update_latest_cpu_usage(self, cpu_usage: float | None) -> None:
        if self.cpu_usage:
            self.cpu_usage[-1] = cpu_usage

    def add_io(self, io_stats: IoStats, now: float | None = None) -> None:
        timestamp = time.monotonic() if now is None else now
        if self.io_times and timestamp <= self.io_times[-1]:
            return
        self.io_times.append(timestamp)
        self.disk_read_io.append(io_stats.disk_read_bps)
        self.disk_write_io.append(io_stats.disk_write_bps)
        self.net_in_io.append(io_stats.net_in_bps)
        self.net_out_io.append(io_stats.net_out_bps)
        self.prune(timestamp)

    def add_memory_bandwidth(self, stats: MemoryBandwidthStats, now: float | None = None) -> None:
        stamp = stats.sampled_at if now is None else now
        stamp = time.monotonic() if stamp is None else stamp
        if self.bandwidth_times and stamp <= self.bandwidth_times[-1]:
            return
        self.bandwidth_times.append(stamp)
        self.bandwidth_read.append(stats.read_bps)
        self.bandwidth_write.append(stats.write_bps)
        self.bandwidth_total.append(stats.total_bps)
        self.prune(stamp)

    def add_gap(self, now: float) -> None:
        self.clock_gap_at = now
        self.power_window_start = now
        self.charge_waiting_for_sample = True
        self.add(MetricSample(), now)
        self.add_io(IoStats(), now)
        self.add_memory_bandwidth(MemoryBandwidthStats(), now)

    def clear_power(self) -> None:
        self.power_window_start = -math.inf
        for values in self.timestamp_groups()[0][1]:
            values.clear()
        self.power_times.clear()
        self.charge_samples.clear()
        self.charge_waiting_for_sample = False
        self.graph_regions.clear()

    def _resize(self, length: int) -> None:
        if length == self.length:
            return
        self.length = length
        for name, values in vars(self).copy().items():
            if isinstance(values, deque):
                setattr(self, name, deque(values, maxlen=length))
        self.core_usage = {label: deque(values, maxlen=length) for label, values in self.core_usage.items()}

    def resize(self, length: int) -> None:
        if length > self.length:
            self._resize(length)

    def snapshot(self) -> History:
        """Copy bounded containers, sharing immutable numeric observations only."""
        frozen = copy.copy(self)
        for name, values in vars(self).items():
            if isinstance(values, deque):
                setattr(frozen, name, values.copy())
        frozen.core_usage = {label: values.copy() for label, values in self.core_usage.items()}
        frozen.graph_regions = []
        frozen.hover_enabled = False
        return frozen

    def register_graph(
        self, rect: Rect, label: str, values: Iterable[float | None], times: Iterable[float], unit: str,
        *, row_spans: Iterable[tuple[int, int] | None] | None = None,
    ) -> None:
        if not self.hover_enabled or rect.h <= 0 or rect.w <= 0:
            return
        values_tail = recent_values(values, rect.w * 2)
        times_tail = recent_values(times, rect.w * 2)
        if len(values_tail) != len(times_tail):
            return
        # Sparklines occupy one row. Bar plots provide their actual painted spans.
        spans = recent_values(row_spans, len(values_tail)) if row_spans is not None else [(rect.y, rect.y)] * len(values_tail)
        if len(spans) != len(values_tail):
            return
        points = [GraphPoint(stamp, (value,), stamp < self.clock_gap_at, (span,))
                  for stamp, value, span in zip(times_tail, values_tail, spans)]
        padded = [None] * (rect.w * 2 - len(points)) + points
        columns = [[point for point in padded[i:i + 2] if point is not None] for i in range(0, len(padded), 2)]
        self.graph_regions.append(GraphRegion(rect, (label,), unit, columns))


@dataclass
class HeldGraphs:
    history: History
    sample: MetricSample
    io_stats: IoStats
    held_at: float


def graph_history(args: argparse.Namespace, live: History) -> History:
    held = getattr(args, "held_graphs", None)
    return held.history if held is not None else live


def effective_total_power_mw(sample: MetricSample) -> float | None:
    if sample.soc_power_mw is not None:
        return sample.soc_power_mw
    parts = [sample.cpu_power_mw, sample.gpu_power_mw, sample.ane_power_mw, sample.media_power_mw]
    if any(part is not None for part in parts):
        return sum(part or 0 for part in parts)
    return None


def recent_values(values: Iterable, width: int) -> list:
    if width <= 0:
        return []
    if isinstance(values, (deque, list, tuple)):
        return list(islice(reversed(values), width))[::-1]
    return list(values)[-width:]


def gpu_process_identity(process: ProcessInfo) -> ProcessIdentity:
    return process.pid, process.start_time, process.ppid, process.user, process.full_command


@dataclass(frozen=True)
class HIDTemperatureSample:
    average_c: float | None = None
    maximum_c: float | None = None
    battery_c: float | None = None
    pmu_average_c: float | None = None
    pmu_maximum_c: float | None = None


def thermal_pressure_state(value: str | None) -> str | None:
    state = value.strip().casefold() if isinstance(value, str) else None
    return state if state in {"nominal", "fair", "moderate", "heavy", "serious", "critical"} else None


def cpu_usage_label(sample: MetricSample) -> str:
    if sample.cpu_usage_pct is None and sample.p_usage_pct is not None and sample.e_usage_pct is not None:
        return "P/E mean"
    return "CPU avg"


def current_cpu_usage(sample: MetricSample) -> float | None:
    if sample.cpu_usage_pct is not None:
        return sample.cpu_usage_pct
    if sample.p_usage_pct is not None and sample.e_usage_pct is not None:
        return (sample.p_usage_pct + sample.e_usage_pct) / 2.0
    return None


def current_ssd_temperature(sample: MetricSample) -> float | None:
    stats = current_ssd_stats(sample)
    return stats.temperature_c if stats else None


def current_ssd_stats(sample: MetricSample, *, now: float | None = None) -> SSDStats | None:
    stats = sample.ssd
    current = time.monotonic() if now is None else now
    return stats if stats and observation_is_fresh(stats.sampled_at, current, 30.0) else None
