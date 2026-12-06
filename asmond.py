#!/usr/bin/env python3
"""
Small macOS power/thermal monitor.

The tool intentionally stays dependency-free. It reads Apple's powermetrics
plist stream and renders a compact curses dashboard.
"""

from __future__ import annotations

import argparse
import codecs
import copy
import ctypes
import curses
import json
import math
import os
import platform
import plistlib
import queue
import random
import re
import signal
import subprocess
import sys
import threading
import textwrap
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, Iterable

from asmond_layout import (
    OverlayCategory, CategoryNavigation, category_overlay_geometry, load_panel_rows,
    CUSTOM_GRIDS,
    CUSTOM_GRID_SPECS,
    custom_grid_slot_ids,
    custom_grid_dimensions,
    custom_slot_label,
    normalize_custom_grid,
    sanitize_custom_layouts,
    switch_custom_grid,
    sanitize_custom_profiles,
    sync_custom_profile,
    activate_custom_profile,
    duplicate_custom_profile,
    delete_custom_profile,
    transfer_custom_slot,
    FIXED_CHARGE_PANEL_MODES,
    diagnostic_dashboard_layout,
    update_custom_slot,
    panel_size_hint,
    LAYOUTS as LAYOUTS,
    LEGACY_LAYOUTS as LEGACY_LAYOUTS,
    DETAIL_LEVELS as DETAIL_LEVELS,
    CUSTOM_PANEL_IDS as CUSTOM_PANEL_IDS,
    CUSTOM_SLOT_IDS as CUSTOM_SLOT_IDS,
    CUSTOM_SLOT_LABELS as CUSTOM_SLOT_LABELS,
    TAILOR_MENU_ITEMS as TAILOR_MENU_ITEMS,
    RESERVED_CUSTOM_NAMES as RESERVED_CUSTOM_NAMES,
    MIN_RAM_PANEL_H as MIN_RAM_PANEL_H,
    BATTERY_PANEL_H as BATTERY_PANEL_H,
    CHARGE_PANEL_H as CHARGE_PANEL_H,
    IO_PANEL_H as IO_PANEL_H,
    default_panel_for_slot as default_panel_for_slot,
    default_detail_for_panel as default_detail_for_panel,
    detail_levels_for_panel as detail_levels_for_panel,
    sanitize_custom_layout as sanitize_custom_layout,
    custom_slot_config as custom_slot_config,
    custom_layout_effective_has_panel as custom_layout_effective_has_panel,
    normalize_layout as normalize_layout,
    Rect as Rect,
    PanelSpec as PanelSpec,
    LayoutSlot as LayoutSlot,
    LayoutTemplate as LayoutTemplate,
    PANEL_SPECS as PANEL_SPECS,
    LAYOUT_TEMPLATES as LAYOUT_TEMPLATES,
    PanelPlacement as PanelPlacement,
    DashboardLayout as DashboardLayout,
    tailor_slot_number as tailor_slot_number,
    tailor_slot_for_key as tailor_slot_for_key,
    tailor_menu_rect as tailor_menu_rect,
    power_graph_height as power_graph_height,
    panel_detail as panel_detail,
    panel_placement as panel_placement,
    layout_panel as layout_panel,
    panel_id_for_slot as panel_id_for_slot,
    panel_placements_from_template as panel_placements_from_template,
    dashboard_layout as dashboard_layout,
)
from asmond_formatting import (
    fmt_bytes,
    fmt_bytes_zero,
    fmt_current,
    fmt_freq,
    fmt_gb_s,
    fmt_minutes,
    fmt_pct,
    fmt_power,
    fmt_rate,
    fmt_storage_capacity,
    fmt_temp,
    fmt_voltage,
    fmt_watts,
    interval_step,
    interval_text,
)
from asmond_cpu import (
    CpuLoadSnapshot,
    cpu_usage_from_snapshots,
    read_cpu_load_snapshot,
)
from asmond_metrics_memory import (
    MemoryBandwidthSampler,
    io_stats_from_snapshots,
    parse_number_text as parse_number_text,
    parse_swapusage as parse_swapusage,
    parse_sysctl_size as parse_sysctl_size,
    read_disk_counters as _read_disk_counters,
    read_io_snapshot as _read_io_snapshot,
    read_memory_stats as _read_memory_stats,
    read_network_bytes as _read_network_bytes,
    read_swap_stats as _read_swap_stats,
)
from asmond_models import (
    BatteryStats,
    CableInfo,
    ChargeObservation,
    CoreMetric,
    HpmPortInfo,
    IoSnapshot,
    IoStats,
    MemoryStats,
    MemoryBandwidthStats,
    MetricSample,
    PendingKill,
    ProcessGpuProbeState,
    ProcessIdentity,
    ProcessInfo,
    SamplerRetryState,
    SSDStats,
    SideMetricsPollState,
    SideMetricsUpdate,
    merge_side_updates,
    side_metric_source,
    observation_is_fresh,
    observation_max_age_s,
    UsbCPortStats,
    UsbDeviceInfo,
    UsbCStats,
)
from asmond_process import (
    ProcessMemorySampler,
    ProcessPowerSampler,
    filter_processes,
    gpu_duration_pct as gpu_duration_pct,
    gpu_process_identity,
    gpu_pct_from_process_mapping as gpu_pct_from_process_mapping,
    iter_dicts as iter_dicts,
    merge_process_gpu_pcts as merge_process_gpu_pcts,
    parse_process_gpu_text_line as parse_process_gpu_text_line,
    parse_process_line as parse_process_line,
    pid_from_mapping as pid_from_mapping,
    process_gpu_pcts_from_plist as process_gpu_pcts_from_plist,
    process_gpu_pcts_from_text as process_gpu_pcts_from_text,
    read_process_gpu_pcts as _read_process_gpu_pcts,
    read_processes as _read_processes,
    sorted_processes,
)
from asmond_process import process_gpu_command as _process_gpu_command
from asmond_powermetrics import (
    INVALID_SAMPLE_WARNING,
    any_present,
    as_mhz as as_mhz,
    as_mw as as_mw,
    as_pct as as_pct,
    as_temp_c as as_temp_c,
    average,
    bandwidth_counters_from_plist as bandwidth_counters_from_plist,
    dict_number,
    find_best as find_best,
    first_non_none,
    flatten,
    max_present,
    normalize_key as normalize_key,
    parse_value as parse_value,
    sample_from_plist,
    string_contains as string_contains,
)
from asmond_ports import PortDiagnosticTracker, liquid_label, port_diagnostics, xhci_usb_c_connections, usb_direct_devices_by_port, usb_devices_by_port, usb_device_info
from asmond_settings import SettingsSchema
from asmond_settings import clean_custom_name as _clean_custom_name
from asmond_settings import custom_name_error as _custom_name_error
from asmond_settings import default_settings_path_for as _default_settings_path_for
from asmond_settings import load_settings as _load_settings
from asmond_settings import real_user_home as _real_user_home
from asmond_settings import remove_settings as _remove_settings
from asmond_settings import save_settings as _save_settings
from asmond_smc import AppleSMCTemperatureReader, SMCTemperatureSample
from asmond_system import (
    IOREG_PATH,
    POWERMETRICS_PATH,
    SUDO_PATH,
    SYSTEM_COMMANDS,
    StorageTemperatureCache,
    physical_machine,
    system_environment,
)


APP_NAME = "Asmond"
VERSION = "1.3.1"
HOST_MACHINE, _HOST_TRANSLATED = physical_machine()
POWER_SAMPLERS = "cpu_power,gpu_power,ane_power,thermal,battery"
INTEL_POWER_SAMPLERS = "cpu_power,gpu_power,thermal,smc,gpu_agpm_stats"
IOHID_TEMP_TYPE = 15
IOHID_TEMP_FIELD = IOHID_TEMP_TYPE << 16
POWER_MODES = ("soc", "cpu", "gpu", "ane")
LOAD_VIEWS = ("rows", "graph")
PROCESS_PANEL_MODES = ("hidden", "left", "right")
PROCESS_SORTS = ("pid", "cpu", "gpu", "ram", "mem", "power", "name")
CHARGE_PANEL_MODES = ("battery", "usb", "cable", "diagnostics")
GRAPH_VIEWS = ("power", "charging")
GRAPH_HISTORY_MINUTES = (5, 10, 30)
MAX_HISTORY_CORES = 256
GRAPH_HOVER_MARGIN_ROWS = 2
IO_MODES = ("disk_read", "disk_write", "net_in", "net_out")
IO_MODE_LABELS = {
    "disk_read": "disk read",
    "disk_write": "disk write",
    "net_in": "net in",
    "net_out": "net out",
}
MENU_ITEMS = (
    ("theme", "Theme", "Color palette"),
    ("rounded_borders", "Rounded borders", "Round corners; off uses square borders"),
    ("layout", "Layout", "Dashboard preset"),
    ("interval", "Interval", "Sampler interval"),
    ("show_io", "Disk/Net", "Show compact I/O graph"),
    ("graph_view", "Graph view", "Power or charging history"),
    ("graph_hold", "Graph hold", "Hold graphs with h; measurements stay live"),
    ("graph_hover", "Graph hover", "Mouse values in graphs; terminal support required"),
    ("graph_history_minutes", "Graph history", "Retained minutes, independent of window size"),
    ("upper_power", "Upper power", "Top power graph source"),
    ("lower_power", "Lower power", "Bottom power graph source"),
    ("upper_io", "Upper I/O", "Top Disk/Net graph source"),
    ("lower_io", "Lower I/O", "Bottom Disk/Net graph source"),
    ("load_view", "Load view", "Small rows or Large graph for CPU/GPU averages"),
    ("process_panel", "Process panel", "Built-in full layout process panel"),
    ("process_sort", "Process sort", "Process sort key"),
    ("process_filter", "Process filter", "Enter a name or exact PID; empty shows all"),
    ("charge_panel", "Charge panel", "Battery, power-input, cable or port diagnostics"),
    ("diagnostics_in_cycle", "Port diag in b/Focus", "Placement: off, Focus only, in b only, or both"),
    ("port_diagnostics", "Port diagnostics", "Read-only port status, counters and observed events"),
    ("revoke_sudo_on_exit", "Revoke sudo on exit", "Clear this session's sudo timestamp after TUI shutdown"),
    ("allow_root_kill", "Root kill", "Allow process kill when running as root"),
    ("alert_temp", "Temp alert", "High temperature threshold"),
    ("alert_swap", "Swap alert", "Swap-used threshold"),
    ("alert_battery", "Battery alert", "Battery drain threshold"),
    ("sources", "Data sources", "Read-only values and source metadata"),
    ("show_ssd", "SSD details", "Internal SSD summary above Disk/Net; temperature stays available"),
    ("tailor", "Tailor", "Open the existing profiles and layout editor"),
)
LOGO_LINES = (
    "  /$$$$$$                                                   /$$",
    " /$$__  $$                                                 | $$",
    "| $$  \\ $$  /$$$$$$$ /$$$$$$/$$$$   /$$$$$$  /$$$$$$$  /$$$$$$$",
    "| $$$$$$$$ /$$_____/| $$_  $$_  $$ /$$__  $$| $$__  $$ /$$__  $$",
    "| $$__  $$|  $$$$$$ | $$ \\ $$ \\ $$| $$  \\ $$| $$  \\ $$| $$  | $$",
    "| $$  | $$ \\____  $$| $$ | $$ | $$| $$  | $$| $$  | $$| $$  | $$",
    "| $$  | $$ /$$$$$$$/| $$ | $$ | $$|  $$$$$$/| $$  | $$|  $$$$$$$",
    "|__/  |__/|_______/ |__/ |__/ |__/ \\______/ |__/  |__/ \\_______/",
)
LOGO_WIDTH = max(len(line) for line in LOGO_LINES)
LOGO_SPLIT = 22
SETTINGS_DIR_ENV = "ASMOND_SETTINGS_DIR"
SETTINGS_FILENAME = "settings.json"
BRAILLE_LEFT_DOTS = (0x40, 0x04, 0x02, 0x01)
BRAILLE_RIGHT_DOTS = (0x80, 0x20, 0x10, 0x08)
HIGH_TEMP_C = 85.0
HIGH_SWAP_BYTES = 1024**3
HIGH_BATTERY_DRAIN_MW = 15000.0
DEFAULT_ALERT_SWAP_GIB = HIGH_SWAP_BYTES / 1024**3
DEFAULT_ALERT_BATTERY_DRAIN_W = HIGH_BATTERY_DRAIN_MW / 1000.0
GRAPH_GRADIENT_COLORS = (46, 82, 118, 154, 190, 226, 220, 214, 208, 202, 196)
ROUNDED_BOX_GLYPHS = ("─", "│", "╭", "╮", "╰", "╯")
KILL_CONFIRM_SECONDS = 3.0
MIN_INTERVAL = 0.1
MAX_INTERVAL = 10.0
MEMORY_BATTERY_INTERVAL = 2.0
CHARGE_POLL_INTERVAL = 0.75
CHARGE_DATA_MAX_AGE = 3.0
CABLE_IDENTITY_REFRESH_INTERVAL = 5.0
AUX_TEMPERATURE_REFRESH_INTERVAL = 0.75
MAX_HPM_PORT_NUMBER = 16
CPU_LOAD_POLL_INTERVAL = 0.5
IO_POLL_INTERVAL = 1.0
PROCESS_POLL_INTERVAL = 2.0
PROCESS_GPU_SAMPLE_MS = 1000
PROCESS_GPU_UNAVAILABLE_BACKOFF = 60.0
SUDO_REFRESH_INTERVAL = 60.0
SUDO_COMMAND_TIMEOUT = 8.0
PROCESS_GPU_PROBE_STATE = ProcessGpuProbeState()


@dataclass
class CableIdentityCache:
    port_signature: tuple[tuple[int, int], ...] = ()
    items: tuple[dict[str, Any], ...] = ()
    refreshed_at: float = 0.0


THEMES = {
    "classic": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_WHITE,
        "muted": curses.COLOR_CYAN,
        "good": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "bad": curses.COLOR_RED,
        "accent": curses.COLOR_MAGENTA,
    },
    "mono": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_WHITE,
        "muted": curses.COLOR_WHITE,
        "good": curses.COLOR_WHITE,
        "warn": curses.COLOR_WHITE,
        "bad": curses.COLOR_WHITE,
        "accent": curses.COLOR_WHITE,
    },
    "matrix": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_GREEN,
        "muted": curses.COLOR_CYAN,
        "good": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "bad": curses.COLOR_RED,
        "accent": curses.COLOR_GREEN,
    },
    "nord": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_WHITE,
        "muted": curses.COLOR_BLUE,
        "good": curses.COLOR_CYAN,
        "warn": curses.COLOR_YELLOW,
        "bad": curses.COLOR_RED,
        "accent": curses.COLOR_MAGENTA,
    },
    "dracula": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_WHITE,
        "muted": curses.COLOR_MAGENTA,
        "good": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "bad": curses.COLOR_RED,
        "accent": curses.COLOR_CYAN,
    },
    "ocean": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_WHITE,
        "muted": curses.COLOR_CYAN,
        "good": curses.COLOR_BLUE,
        "warn": curses.COLOR_YELLOW,
        "bad": curses.COLOR_RED,
        "accent": curses.COLOR_GREEN,
    },
    "ember": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_WHITE,
        "muted": curses.COLOR_YELLOW,
        "good": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "bad": curses.COLOR_RED,
        "accent": curses.COLOR_RED,
    },
    "amber": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_YELLOW,
        "muted": curses.COLOR_WHITE,
        "good": curses.COLOR_YELLOW,
        "warn": curses.COLOR_YELLOW,
        "bad": curses.COLOR_RED,
        "accent": curses.COLOR_YELLOW,
    },
    "solar-amber": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_YELLOW,
        "muted": curses.COLOR_CYAN,
        "good": curses.COLOR_YELLOW,
        "warn": curses.COLOR_YELLOW,
        "bad": curses.COLOR_RED,
        "accent": curses.COLOR_BLUE,
    },
    "solar": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_YELLOW,
        "muted": curses.COLOR_CYAN,
        "good": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "bad": curses.COLOR_RED,
        "accent": curses.COLOR_BLUE,
    },
}

# Fixed xterm-256 entries; the terminal's palette and background stay intact.
THEME_256_COLORS = {
    "amber": {"fg": 214, "muted": 222, "good": 215, "warn": 220, "accent": 172},
    "solar-amber": {"fg": 214, "good": 215, "warn": 220},
}

# Match the existing eleven graph levels with a warm yellow-to-red ramp.
WARM_GRAPH_GRADIENT_COLORS = (229, 228, 227, 226, 220, 214, 208, 202, 196, 160, 124)
THEME_GRAPH_GRADIENTS = {
    "amber": WARM_GRAPH_GRADIENT_COLORS,
    "solar-amber": WARM_GRAPH_GRADIENT_COLORS,
}


def settings_schema() -> SettingsSchema:
    return SettingsSchema(
        app_name=APP_NAME,
        settings_dir_env=SETTINGS_DIR_ENV,
        settings_filename=SETTINGS_FILENAME,
        themes=tuple(THEMES),
        layouts=LAYOUTS,
        power_modes=POWER_MODES,
        io_modes=IO_MODES,
        load_views=LOAD_VIEWS,
        process_panel_modes=PROCESS_PANEL_MODES,
        process_sorts=PROCESS_SORTS,
        charge_panel_modes=CHARGE_PANEL_MODES,
        custom_slot_ids=CUSTOM_SLOT_IDS,
        reserved_custom_names=RESERVED_CUSTOM_NAMES,
        min_interval=MIN_INTERVAL,
        max_interval=MAX_INTERVAL,
        high_temp_c=HIGH_TEMP_C,
        default_alert_swap_gib=DEFAULT_ALERT_SWAP_GIB,
        default_alert_battery_drain_w=DEFAULT_ALERT_BATTERY_DRAIN_W,
        normalize_layout=normalize_layout,
        sanitize_custom_layout=sanitize_custom_layout,
        custom_grids=CUSTOM_GRIDS,
        custom_grid_slot_ids=custom_grid_slot_ids,
        sanitize_custom_layouts=sanitize_custom_layouts,
        sanitize_custom_profiles=sanitize_custom_profiles,
        sync_custom_profile=sync_custom_profile,
    )


def real_user_home() -> Path:
    return _real_user_home()


def default_settings_path() -> Path:
    return _default_settings_path_for(APP_NAME, SETTINGS_DIR_ENV, SETTINGS_FILENAME)


SETTINGS_PATH = default_settings_path()


def load_settings() -> dict[str, Any]:
    return _load_settings(SETTINGS_PATH, settings_schema())


def clean_custom_name(value: Any) -> str:
    return _clean_custom_name(value)


def custom_name_error(value: str) -> str | None:
    return _custom_name_error(value, RESERVED_CUSTOM_NAMES)


def custom_layout_label(args: argparse.Namespace) -> str:
    layout = normalize_layout(getattr(args, "layout", "full"))
    if layout != "custom":
        return layout
    name = clean_custom_name(getattr(args, "custom_name", ""))
    label = f"custom:{name}" if name else "custom"
    grid = normalize_custom_grid(getattr(args, "custom_grid", "classic"))
    return label if grid == "classic" else f"{label}/{CUSTOM_GRID_SPECS[grid].title}"


def layout_uses_io(args: argparse.Namespace) -> bool:
    layout = normalize_layout(getattr(args, "layout", "full"))
    if layout == "custom":
        grid = normalize_custom_grid(getattr(args, "custom_grid", "classic"))
        return bool((grid == "classic" and getattr(args, "show_io", False)) or custom_layout_effective_has_panel(getattr(args, "custom_layout", {}), "io", grid))
    return bool(getattr(args, "show_io", False) and layout != "focus")


def layout_uses_process(args: argparse.Namespace, process_panel: str) -> bool:
    layout = normalize_layout(getattr(args, "layout", "full"))
    if layout == "custom":
        return custom_layout_effective_has_panel(getattr(args, "custom_layout", {}), "process", getattr(args, "custom_grid", "classic"))
    return bool(layout == "full" and process_panel != "hidden")


def layout_arg(value: str) -> str:
    layout = normalize_layout(value)
    if layout not in LAYOUTS:
        raise argparse.ArgumentTypeError(f"choose one of: {', '.join(LAYOUTS)}")
    return layout


def finite_float_arg(value: str) -> float:
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise argparse.ArgumentTypeError("must be a finite number") from exc
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError("must be a finite number")
    return number


def save_settings(args: argparse.Namespace) -> str | None:
    if is_root_process():
        return "settings are not saved while Asmond runs as root"
    return _save_settings(SETTINGS_PATH, args, settings_schema())


def remove_settings() -> str | None:
    return _remove_settings(SETTINGS_PATH)


def bytes_from_pages(pages: int | float, page_size: int) -> int:
    return max(0, int(pages) * page_size)



def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))



def read_ioreg_class_items(class_name: str, *, include_child_properties: bool = False) -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            [IOREG_PATH, "-a", "-r", *(["-l"] if include_child_properties else []), "-c", class_name],
            check=False,
            capture_output=True,
            timeout=3.0 if include_child_properties else 1.0,
            env=system_environment(),
        )
    except Exception:
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    try:
        items = plistlib.loads(proc.stdout)
    except Exception:
        return []
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def read_battery_items() -> dict[str, Any] | None:
    items = read_ioreg_class_items("AppleSmartBattery")
    return items[0] if items else None


def read_hpm_port_items() -> list[dict[str, Any]]:
    # M2 Max exposes the same identity/transport properties through the older
    # AppleTCController class. Query only the fallback when the primary is
    # empty; do not merge duplicate physical ports or map by registry order.
    # Include the per-port chosen Power In source, not just root properties.
    return read_ioreg_class_items("AppleHPMInterface", include_child_properties=True) or read_ioreg_class_items("AppleTCController", include_child_properties=True)


def read_cable_identity_items() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for class_name in (
        "IOPortTransportComponentCCUSBPDSOPp",
        "IOPortTransportComponentCCUSBPDSOPpp",
    ):
        items.extend(read_ioreg_class_items(class_name))
    return items


def read_usb_port_items() -> list[dict[str, Any]]:
    return read_ioreg_class_items("AppleUSBXHCIPort")


def read_usb_device_items() -> list[dict[str, Any]]:
    return read_ioreg_class_items("IOUSBHostDevice")


def read_usb_device_metadata_items() -> list[dict[str, Any]]:
    return read_ioreg_class_items("IOUSBHostDevice", include_child_properties=True)


def battery_power_from_item(battery: dict[str, Any]) -> float | None:
    telemetry = battery.get("PowerTelemetryData")
    if isinstance(telemetry, dict):
        direct_mw = dict_number(telemetry, "BatteryPower")
        if direct_mw is not None:
            return direct_mw
    amps_ma = dict_number(battery, "InstantAmperage")
    if amps_ma is None:
        amps_ma = dict_number(battery, "Amperage")
    volts_mv = dict_number(battery, "Voltage")
    if volts_mv is None:
        volts_mv = dict_number(battery, "AppleRawBatteryVoltage")
    if amps_ma is None or volts_mv is None:
        return None
    # mA * mV / 1000 = mW. Keep the sign: negative means discharging.
    return amps_ma * volts_mv / 1000.0


def normalize_battery_temp_c(value: float | None) -> float | None:
    if value is None:
        return None
    if value > 1000:
        temp = value / 100.0
    elif value > 150:
        temp = value / 10.0
    else:
        temp = value
    if -40.0 <= temp <= 125.0:
        return temp
    return None


def nested_dict_number(mapping: dict[str, Any], *path: str) -> float | None:
    current: Any = mapping
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    if isinstance(current, bool):
        return None
    if isinstance(current, int | float) and math.isfinite(float(current)):
        return float(current)
    return None


def signed_u64_number(value: float | None) -> float | None:
    if value is None:
        return None
    if value >= 2**63:
        return value - 2**64
    return value


def unsigned32(value: float | None) -> int | None:
    if value is None:
        return None
    return int(value) & 0xFFFFFFFF


def bounded_decimal(value: Any, maximum: int) -> int | None:
    text = str(value)
    if (
        not text
        or len(text) > len(str(maximum))
        or re.fullmatch(r"[0-9]+", text) is None
    ):
        return None
    number = int(text)
    return number if 1 <= number <= maximum else None


def battery_temperature_from_item(battery: dict[str, Any]) -> float | None:
    for value in (
        dict_number(battery, "Temperature"),
        dict_number(battery, "VirtualTemperature"),
        nested_dict_number(battery, "AdapterDetails", "AverageBattSkinTemp"),
        nested_dict_number(battery, "AdapterDetails", "AverageBattVirtualTemp"),
        nested_dict_number(battery, "PowerTelemetryData", "AverageTemperature"),
    ):
        temp = normalize_battery_temp_c(value)
        if temp is not None:
            return temp
    return None


def battery_temperature_from_hid_readings(readings: Iterable[tuple[str, float]]) -> float | None:
    temperatures = [
        temperature
        for name, temperature in readings
        if name.casefold().startswith("gas gauge battery")
        and math.isfinite(temperature)
        and 0.0 < temperature < 150.0
    ]
    return average(temperatures) if temperatures else None


def format_pd_value(value: float, unit: str) -> str:
    if abs(value - round(value)) < 0.01:
        return f"{value:.0f}{unit}"
    return f"{value:.1f}{unit}"


def decode_fixed_pdo(raw_value: Any) -> tuple[str, float | None, float | None, float | None]:
    raw = unsigned32(raw_value if isinstance(raw_value, int | float) else None)
    if raw is None or raw == 0:
        return "", None, None, None
    pdo_type = (raw >> 30) & 0x3
    if pdo_type == 0:
        voltage_v = ((raw >> 10) & 0x3FF) * 0.05
        current_a = (raw & 0x3FF) * 0.01
        power_w = voltage_v * current_a
        return f"{format_pd_value(voltage_v, 'V')} {format_pd_value(current_a, 'A')}", voltage_v, current_a, power_w
    if pdo_type == 1:
        min_v = ((raw >> 10) & 0x3FF) * 0.05
        max_v = ((raw >> 20) & 0x3FF) * 0.05
        power_w = (raw & 0x3FF) * 0.25
        return f"{format_pd_value(min_v, 'V')}-{format_pd_value(max_v, 'V')} {format_pd_value(power_w, 'W')}", None, None, power_w
    if pdo_type == 2:
        min_v = ((raw >> 10) & 0x3FF) * 0.05
        max_v = ((raw >> 20) & 0x3FF) * 0.05
        current_a = (raw & 0x3FF) * 0.01
        return f"{format_pd_value(min_v, 'V')}-{format_pd_value(max_v, 'V')} {format_pd_value(current_a, 'A')}", None, current_a, max_v * current_a
    subtype = (raw >> 28) & 0x3
    if subtype == 0:
        max_v = ((raw >> 17) & 0xFF) * 0.1
        min_v = ((raw >> 8) & 0xFF) * 0.1
        current_a = (raw & 0x7F) * 0.05
        power_w = max_v * current_a if max_v and current_a else None
        return f"PPS {format_pd_value(min_v, 'V')}-{format_pd_value(max_v, 'V')} {format_pd_value(current_a, 'A')}", None, current_a, power_w
    return "APDO", None, None, None


def decode_active_contract(rdo_value: Any, pdo_value: Any) -> tuple[float | None, float | None, float | None]:
    rdo = unsigned32(rdo_value if isinstance(rdo_value, int | float) else None)
    pdo = unsigned32(pdo_value if isinstance(pdo_value, int | float) else None)
    if not rdo or not pdo:
        return None, None, None
    pdo_type = (pdo >> 30) & 0x3
    if pdo_type == 0:
        voltage_v = ((pdo >> 10) & 0x3FF) * 0.05
        current_a = ((rdo >> 10) & 0x3FF) * 0.01
        return voltage_v, current_a, voltage_v * current_a
    if pdo_type == 1:
        power_w = ((rdo >> 10) & 0x3FF) * 0.25
        return None, None, power_w
    if pdo_type == 2:
        current_a = ((rdo >> 10) & 0x3FF) * 0.01
        return None, current_a, None
    apdo_subtype = (pdo >> 28) & 0x3
    if apdo_subtype == 0:
        voltage_v = ((rdo >> 9) & 0x7FF) * 0.02
        current_a = (rdo & 0x7F) * 0.05
        return voltage_v, current_a, voltage_v * current_a
    return None, None, None


def pdo_list_from_port(port: dict[str, Any]) -> list[int | None]:
    values = port.get("PortControllerPortPDO")
    pdos: list[int | None] = []
    if isinstance(values, list):
        count = min(7, int(dict_number(port, "PortControllerNPDOs") or len(values)))
        for value in values[: max(0, count)]:
            raw = unsigned32(value if isinstance(value, int | float) else None)
            pdos.append(raw if raw else None)
    if any(pdo is not None for pdo in pdos):
        return pdos
    count = min(7, int(dict_number(port, "PortControllerSrcPdoCount") or 0))
    indexes: Iterable[int] = range(1, max(0, count) + 1)
    if count <= 0:
        found = []
        for key in port:
            match = re.fullmatch(r"PortControllerSrcPdo(\d+)", str(key))
            if match and (index := bounded_decimal(match.group(1), 7)) is not None:
                found.append(index)
        indexes = range(1, max(found, default=0) + 1)
    pdos = []
    for index in indexes:
        raw = unsigned32(dict_number(port, f"PortControllerSrcPdo{index}"))
        pdos.append(raw if raw else None)
    return pdos


def truthy_iokit_value(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "active"}
    return False


def clean_hpm_port_label(value: Any, fallback_index: int) -> str:
    text = str(value).strip() if value is not None else ""
    if text.startswith("Port-"):
        text = text[5:]
    if text.startswith("USB-C@"):
        suffix = text.split("@", 1)[1].strip()
        port_number = bounded_decimal(suffix, MAX_HPM_PORT_NUMBER)
        return f"USB-C {port_number}" if port_number is not None else f"Port {fallback_index + 1}"
    if text.startswith("MagSafe"):
        return "MagSafe"
    return text or f"Port {fallback_index + 1}"


def iokit_integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def iokit_vdo(value: Any) -> int | None:
    if isinstance(value, bytes | bytearray) and len(value) >= 4:
        return int.from_bytes(value[:4], "little")
    integer = iokit_integer(value)
    return integer & 0xFFFFFFFF if integer is not None else None


def iokit_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [text for item in value if (text := str(item).strip())]


def usb_data_link_speeds_by_port(
    usb_port_items: list[dict[str, Any]],
    usb_device_items: list[dict[str, Any]],
) -> dict[tuple[int, int], int]:
    return {port: speed for port, item in usb_direct_devices_by_port(usb_port_items, usb_device_items).items()
            if (speed := iokit_integer(item.get("UsbLinkSpeed"))) is not None and speed > 0}


def usb_data_link_label(active_transports: list[str], speed_bps: int | None) -> str:
    if "CIO" in active_transports:
        return "Thunderbolt"
    if speed_bps is not None and any(name in active_transports for name in ("USB2", "USB3")):
        known_speeds = {
            1_500_000: "USB 1.x · 1.5 Mb/s",
            12_000_000: "USB 1.1 · 12 Mb/s",
            480_000_000: "USB 2.0 · 480 Mb/s",
            5_000_000_000: "USB 3.2 Gen 1 · 5 Gb/s",
            10_000_000_000: "USB 3.2 Gen 2 · 10 Gb/s",
            20_000_000_000: "USB 3.2 Gen 2x2 · 20 Gb/s",
        }
        if speed_bps in known_speeds:
            return known_speeds[speed_bps]
        if speed_bps >= 1_000_000_000:
            return f"USB · {speed_bps / 1_000_000_000:g} Gb/s"
        return f"USB · {speed_bps / 1_000_000:g} Mb/s"
    labels = {"USB2": "USB2", "USB3": "USB3", "USB4": "USB4"}
    active_links = [labels[name] for name in active_transports if name in labels]
    return " + ".join(active_links) if active_links else "none active"


def cable_info_from_item(item: dict[str, Any]) -> CableInfo | None:
    metadata = item.get("Metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    raw_vdos = metadata.get("VDOs")
    if not isinstance(raw_vdos, list):
        return None
    vdos = [iokit_vdo(value) for value in raw_vdos]
    if len(vdos) <= 3 or any(value is None for value in vdos[:4]):
        return None

    id_header = vdos[0]
    cable_vdo = vdos[3]
    assert id_header is not None and cable_vdo is not None
    product_type = (id_header >> 27) & 0b111
    if product_type not in (3, 4):
        return None
    speed_bits = cable_vdo & 0b111
    current_bits = (cable_vdo >> 5) & 0b11
    max_voltage_bits = (cable_vdo >> 9) & 0b11
    revision = iokit_integer(item.get("Specification Revision"))
    speed_labels = {
        0: "USB 2.0 / 480 Mb/s",
        1: "USB 3.2 / 5 Gb/s",
        2: "USB 3.2 / 10 Gb/s",
    }
    if revision == 3:
        speed_labels.update({3: "USB4 Gen 3", 4: "USB4 Gen 4"})
    speed_label = speed_labels.get(speed_bits, "")
    current_label = {0: "USB default", 1: "3 A", 2: "5 A"}.get(current_bits, "")
    if revision == 2:
        max_voltage_v = 20.0
        maximum_fixed_voltage_v = 20.0
    elif revision == 3:
        max_voltage_v = {0: 20.0, 1: 30.0, 2: 40.0, 3: 50.0}[max_voltage_bits]
        maximum_fixed_voltage_v = {0: 20.0, 1: 28.0, 2: 36.0, 3: 48.0}[max_voltage_bits]
    else:
        max_voltage_v = None
        maximum_fixed_voltage_v = None
    rated_current_a = {1: 3.0, 2: 5.0}.get(current_bits)
    max_power_w = (
        maximum_fixed_voltage_v * rated_current_a
        if maximum_fixed_voltage_v is not None and rated_current_a is not None
        else None
    )
    vendor_id = first_non_none(
        iokit_integer(metadata.get("Vendor ID")),
        iokit_integer(metadata.get("Vendor ID (SOP1)")),
        iokit_integer(item.get("Vendor ID (SOP1)")),
        iokit_integer(item.get("Vendor ID")),
    )
    product_id = first_non_none(
        iokit_integer(metadata.get("Product ID")),
        iokit_integer(metadata.get("Product ID (SOP1)")),
        iokit_integer(item.get("Product ID (SOP1)")),
        iokit_integer(item.get("Product ID")),
    )
    return CableInfo(
        cable_type="active" if product_type == 4 else "passive",
        current_label=current_label,
        max_voltage_v=max_voltage_v,
        max_power_w=max_power_w,
        speed_label=speed_label,
        vendor_id=int(vendor_id) if vendor_id is not None else None,
        product_id=int(product_id) if product_id is not None else None,
        pd_revision={2: "PD 2.0", 3: "PD 3.0"}.get(revision, ""),
    )


def cable_info_by_port(items: list[dict[str, Any]]) -> dict[tuple[int, int], CableInfo]:
    result: dict[tuple[int, int], CableInfo] = {}
    for item in items:
        port_type = first_non_none(
            iokit_integer(item.get("ParentBuiltInPortType")),
            iokit_integer(item.get("ParentPortType")),
        )
        port_number = first_non_none(
            iokit_integer(item.get("ParentBuiltInPortNumber")),
            iokit_integer(item.get("ParentPortNumber")),
            (priority & 0xFF) if (priority := iokit_integer(item.get("Priority"))) is not None else None,
        )
        info = cable_info_from_item(item)
        if port_type is None or port_number is None or info is None:
            continue
        result.setdefault((int(port_type), int(port_number)), info)
    return result


def hpm_ports_from_items(items: list[dict[str, Any]]) -> list[HpmPortInfo]:
    ports: list[HpmPortInfo] = []
    for index, item in enumerate(items):
        raw_label = first_non_none(item.get("PortDescription"), item.get("IORegistryEntryName"))
        label = clean_hpm_port_label(
            raw_label,
            index,
        )
        port_type = str(first_non_none(item.get("PortTypeDescription"), item.get("IOClass")) or "")
        port_type_code = iokit_integer(item.get("PortType"))
        raw_port_number = iokit_integer(item.get("PortNumber"))
        port_number = (
            raw_port_number
            if raw_port_number is not None and 1 <= raw_port_number <= MAX_HPM_PORT_NUMBER
            else None
        )
        label_match = re.fullmatch(r"USB-C ([0-9]+)", label)
        label_number = (
            bounded_decimal(label_match.group(1), MAX_HPM_PORT_NUMBER)
            if label_match
            else None
        )
        raw_label_text = str(raw_label).strip() if raw_label is not None else ""
        raw_usb_match = re.fullmatch(r"(?:Port-)?USB-C@([0-9]+)", raw_label_text)
        identity_invalid = bool(
            (raw_port_number is not None and port_number is None)
            or (label_match is not None and label_number is None)
            or (
                raw_usb_match is not None
                and bounded_decimal(raw_usb_match.group(1), MAX_HPM_PORT_NUMBER) is None
            )
        )
        ports.append(
            HpmPortInfo(
                label=label,
                label_is_explicit=isinstance(raw_label, str) and bool(raw_label.strip()),
                connected=truthy_iokit_value(item.get("ConnectionActive")),
                port_type=port_type,
                port_type_code=port_type_code,
                port_number=port_number,
                active_transports=iokit_string_list(item.get("TransportsActive")),
                identity_invalid=identity_invalid,
            )
        )
    return ports


def hpm_port_physical_label(port: HpmPortInfo) -> str | None:
    if port.identity_invalid:
        return None
    identities: set[str] = set()
    label_match = re.fullmatch(r"USB-C ([0-9]+)", port.label)
    label_number = (
        bounded_decimal(label_match.group(1), MAX_HPM_PORT_NUMBER)
        if label_match
        else None
    )
    if (
        port.label_is_explicit
        and label_number is not None
    ):
        identities.add(f"USB-C {label_number}")
    if (port.label_is_explicit and port.label == "MagSafe") or "magsafe" in port.port_type.casefold():
        identities.add("MagSafe")
    if port.port_type_code == 2 and port.port_number is not None and port.port_number > 0:
        identities.add(f"USB-C {port.port_number}")
    return next(iter(identities)) if len(identities) == 1 else None


def hpm_port_identity_conflicts(port: HpmPortInfo) -> bool:
    if port.identity_invalid:
        return True
    identities: set[str] = set()
    label_match = re.fullmatch(r"USB-C ([0-9]+)", port.label)
    label_number = (
        bounded_decimal(label_match.group(1), MAX_HPM_PORT_NUMBER)
        if label_match
        else None
    )
    if (
        port.label_is_explicit
        and label_number is not None
    ):
        identities.add(f"USB-C {label_number}")
    if (port.label_is_explicit and port.label == "MagSafe") or "magsafe" in port.port_type.casefold():
        identities.add("MagSafe")
    if port.port_type_code == 2 and port.port_number is not None and port.port_number > 0:
        identities.add(f"USB-C {port.port_number}")
    return len(identities) > 1


def hpm_identity_counts(ports: Iterable[HpmPortInfo]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for port in ports:
        if hpm_port_identity_conflicts(port):
            continue
        identity = hpm_port_physical_label(port)
        if identity is not None:
            counts[identity] = counts.get(identity, 0) + 1
    return counts


def controller_port_identities(items: list[Any]) -> list[str | None]:
    identities = []
    for item in items:
        port = hpm_ports_from_items([item])[0] if isinstance(item, dict) else None
        identities.append(hpm_port_physical_label(port) if port is not None and not hpm_port_identity_conflicts(port) else None)
    # A duplicate explicit identity is not an authoritative match either.
    return [identity if identity is not None and identities.count(identity) == 1 else None for identity in identities]


def iokit_children_of_class(item: dict[str, Any], class_name: str) -> list[dict[str, Any]]:
    children = item.get("IORegistryEntryChildren")
    if not isinstance(children, list):
        return []
    return [child for child in children if isinstance(child, dict) and child.get("IOObjectClass") == class_name]


def hpm_power_source_parent_matches(item: dict[str, Any], port: HpmPortInfo) -> bool:
    if port.port_type_code is None or port.port_number is None:
        return False
    return all(
        iokit_integer(item.get(f"{prefix}{field}")) == expected
        for prefix in ("Parent", "ParentBuiltIn")
        for field, expected in (("PortType", port.port_type_code), ("PortNumber", port.port_number))
    )


def hpm_has_winning_power_source(item: dict[str, Any], port: HpmPortInfo) -> bool:
    """Use Apple's chosen input option under its explicitly identified port."""
    if not port.connected:
        return False
    for feature in iokit_children_of_class(item, "IOPortFeaturePowerIn"):
        if not hpm_power_source_parent_matches(feature, port):
            continue
        for source in iokit_children_of_class(feature, "IOPortFeaturePowerSource"):
            if iokit_integer(source.get("ParentFeatureType")) != 3 or not hpm_power_source_parent_matches(source, port):
                continue
            option = source.get("WinningPowerSourceOption")
            if isinstance(option, dict) and all(
                (value := dict_number(option, key)) is not None and value > 0
                for key in ("Voltage (mV)", "Max Current (mA)")
            ):
                return True
    return False


def usb_c_stats_from_item(
    battery: dict[str, Any],
    hpm_items: list[dict[str, Any]] | None = None,
    cable_items: list[dict[str, Any]] | None = None,
    usb_port_items: list[dict[str, Any]] | None = None,
    usb_device_items: list[dict[str, Any]] | None = None,
    usb_device_details: dict[int, UsbDeviceInfo] | None = None,
) -> UsbCStats:
    telemetry = battery.get("PowerTelemetryData")
    telemetry = telemetry if isinstance(telemetry, dict) else {}
    adapter = battery.get("AdapterDetails")
    adapter = adapter if isinstance(adapter, dict) else {}
    port_infos = battery.get("PortControllerInfo")
    port_infos = port_infos if isinstance(port_infos, list) else []
    fed_details = battery.get("FedDetails")
    fed_details = fed_details if isinstance(fed_details, list) else []
    raw_hpm_ports = hpm_ports_from_items(hpm_items or [])
    raw_hpm_identity_counts = hpm_identity_counts(raw_hpm_ports)
    power_source_identities = {
        identity
        for item, port in zip(hpm_items or [], raw_hpm_ports)
        if not hpm_port_identity_conflicts(port)
        and (identity := hpm_port_physical_label(port)) is not None
        and raw_hpm_identity_counts.get(identity) == 1
        and hpm_has_winning_power_source(item, port)
    }
    controller_ids = controller_port_identities(port_infos)
    fed_ids = controller_port_identities(fed_details)
    controllers = {identity: item for identity, item in zip(controller_ids, port_infos) if identity is not None}
    feeds = {identity: item for identity, item in zip(fed_ids, fed_details) if identity is not None}
    rows: list[tuple[HpmPortInfo | None, dict[str, Any], dict[str, Any], str]] = []
    for port in raw_hpm_ports:
        identity = hpm_port_physical_label(port) if not hpm_port_identity_conflicts(port) else None
        ambiguous = hpm_port_identity_conflicts(port) or identity is not None and raw_hpm_identity_counts.get(identity, 0) != 1
        if raw_hpm_identity_counts.get(identity, 0) != 1:
            identity = None
        if ambiguous:
            port = HpmPortInfo(f"Port {len(rows) + 1}", identity_invalid=True)
        rows.append((port, controllers.get(identity, {}), feeds.get(identity, {}), identity or f"Port {len(rows) + 1}"))
    if raw_hpm_ports:
        rows.sort(key=lambda row: (0, int(row[3].split()[-1])) if row[3].startswith("USB-C ") else (1, 0) if row[3] == "MagSafe" else (2, 0))
    else:
        for index, item in enumerate(port_infos):
            identity = controller_ids[index]
            rows.append((None, item if isinstance(item, dict) else {}, feeds.get(identity, {}), identity or f"Controller {index + 1} (port unknown)"))
        for index, item in enumerate(fed_details):
            if fed_ids[index] is not None and fed_ids[index] in controllers:
                continue
            if isinstance(item, dict) and truthy_iokit_value(item.get("FedExternalConnected")):
                rows.append((None, {}, item, fed_ids[index] or f"Input {index + 1} (port unknown)"))
    cable_by_port = cable_info_by_port(cable_items or [])
    link_speed_by_port = usb_data_link_speeds_by_port(usb_port_items or [], usb_device_items or [])
    device_by_port = usb_devices_by_port(usb_port_items or [], usb_device_items or [], usb_device_details)
    has_hpm_ports = bool(raw_hpm_ports)
    external_connected = bool(battery.get("ExternalConnected")) if "ExternalConnected" in battery else None
    charging = bool(battery.get("IsCharging")) if "IsCharging" in battery else None

    system_voltage_mv = signed_u64_number(dict_number(telemetry, "SystemVoltageIn"))
    system_current_ma = signed_u64_number(dict_number(telemetry, "SystemCurrentIn"))
    system_power_mw = signed_u64_number(dict_number(telemetry, "SystemPowerIn"))
    # Older AppleSmartBattery drivers use Voltage for the same adapter field.
    adapter_voltage_mv = first_non_none(dict_number(adapter, "AdapterVoltage"), dict_number(adapter, "Voltage"))
    adapter_current_ma = first_non_none(dict_number(adapter, "Current"), dict_number(adapter, "PMUConfiguration"))
    adapter_voltage_v = adapter_voltage_mv / 1000.0 if adapter_voltage_mv and adapter_voltage_mv > 0 else None
    adapter_current_a = adapter_current_ma / 1000.0 if adapter_current_ma and adapter_current_ma > 0 else None
    adapter_contract_power_w = (
        adapter_voltage_v * adapter_current_a
        if adapter_voltage_v is not None and adapter_current_a is not None
        else None
    )
    adapter_power_w = first_non_none(
        dict_number(adapter, "Watts"),
        dict_number(adapter, "AdapterPower"),
        dict_number(adapter, "Power"),
    )
    if adapter_power_w is not None and adapter_power_w > 1000:
        adapter_power_w /= 1000.0
    adapter_evidence = any(
        value is not None and value > 0
        for value in (
            adapter_voltage_v,
            adapter_current_a,
            adapter_power_w,
            dict_number(adapter, "AdapterID"),
        )
    )
    adapter_name = ""
    for key in ("Description", "Name", "Manufacturer", "SerialString"):
        value = adapter.get(key)
        if isinstance(value, str) and value.strip():
            adapter_name = value.strip()
            break

    hpm_connected_indices = [
        index for index, (port, _, _, _) in enumerate(rows) if port is not None and port.connected
    ]
    fed_active_indices: list[int] = []
    rdo_active_indices: list[int] = []
    source_active_indices: list[int] = []
    ports: list[UsbCPortStats] = []
    for index, (hpm_port, raw_port, fed, label) in enumerate(rows):
        pdos = pdo_list_from_port(raw_port)
        decoded = [decode_fixed_pdo(value) for value in pdos]
        pdo_labels = [label for label, _, _, _ in decoded if label]
        max_power_w = max_present(power for _, _, _, power in decoded)
        rdo = unsigned32(dict_number(raw_port, "PortControllerActiveContractRdo")) or 0
        object_position = (rdo >> 28) & 0x7 if rdo else 0
        selected = pdos[object_position - 1] if 1 <= object_position <= len(pdos) else None
        voltage_v, current_a, power_w = decode_active_contract(rdo, selected)
        fed_connected = bool(fed.get("FedExternalConnected")) if isinstance(fed, dict) and "FedExternalConnected" in fed else False
        connected = bool(
            hpm_port.connected
            if hpm_port is not None
            else external_connected is not False and (fed_connected or rdo)
        )
        if not connected:
            voltage_v = None
            current_a = None
            power_w = None
        role = "source/data" if connected else "idle"
        hpm_identity_conflict = bool(
            hpm_port is not None and hpm_port_identity_conflicts(hpm_port)
        )
        hpm_identity = (
            hpm_port_physical_label(hpm_port)
            if hpm_port is not None and not hpm_identity_conflict
            else None
        )
        hpm_identity_ambiguous = bool(
            hpm_identity is not None
            and raw_hpm_identity_counts.get(hpm_identity, 0) != 1
        )
        hpm_identity_conflict = hpm_identity_conflict or hpm_identity_ambiguous
        if hpm_identity_conflict:
            hpm_identity = None
        cable_key = (
            (hpm_port.port_type_code, hpm_port.port_number)
            if hpm_port is not None
            and hpm_port.port_type_code is not None
            and hpm_port.port_number is not None
            and hpm_identity == f"USB-C {hpm_port.port_number}"
            else None
        )
        direct_usb_active = bool(
            connected
            and hpm_port is not None
            and any(name in {"USB2", "USB3"} for name in hpm_port.active_transports)
        )
        port = UsbCPortStats(
            label=label,
            connected=connected,
            role=role,
            voltage_v=voltage_v,
            current_a=current_a,
            power_w=power_w,
            max_power_w=max_power_w,
            pdo_labels=pdo_labels,
            cable_info=cable_by_port.get(cable_key) if connected and cable_key is not None else None,
            cable_query_supported=cable_key is not None,
            active_transports=list(hpm_port.active_transports) if hpm_port is not None else [],
            data_link_speed_bps=(
                link_speed_by_port.get(cable_key)
                if direct_usb_active and cable_key is not None
                else None
            ),
            device_info=device_by_port.get(cable_key) if direct_usb_active and cable_key is not None else None,
        )
        if fed_connected:
            fed_active_indices.append(len(ports))
        if rdo:
            rdo_active_indices.append(len(ports))
        if label in power_source_identities:
            source_active_indices.append(len(ports))
        ports.append(port)
    port_input_evidence = set(fed_active_indices) | set(rdo_active_indices) | set(source_active_indices)
    if has_hpm_ports:
        port_input_evidence.intersection_update(hpm_connected_indices)
    input_present = bool(external_connected) or (
        external_connected is not False
        and (bool(port_input_evidence) or adapter_evidence)
    )
    charging = normalized_charging_flag(
        charging,
        external_connected if input_present else False,
    )
    active_index = None
    if input_present:
        connected_indices = [index for index, port in enumerate(ports) if port.connected]
        contract_indices = [
            index
            for index in connected_indices
            if index in port_input_evidence
        ]
        if len(contract_indices) == 1:
            active_index = contract_indices[0]
        elif not has_hpm_ports:
            unique_evidence = list(dict.fromkeys([*fed_active_indices, *rdo_active_indices]))
            if len(unique_evidence) == 1:
                active_index = unique_evidence[0]

    if active_index is not None and 0 <= active_index < len(ports):
        ports[active_index].role = "sink"

    input_kind = ""
    selected_port = ports[active_index] if active_index is not None and 0 <= active_index < len(ports) else None
    if selected_port is not None:
        input_kind = "magsafe" if selected_port.label == "MagSafe" else "usb-c" if selected_port.label.startswith("USB-C ") else "ac"
    elif input_present and (adapter_evidence or external_connected is True and any(value is not None and value > 0 for value in (system_voltage_mv, system_current_ma, system_power_mw))):
        # Adapter voltage/current do not identify the physical connector.
        # Intel USB-C Macs can expose exactly this adapter-only shape too.
        input_kind = "ac"

    return UsbCStats(
        ports=ports,
        active_index=active_index,
        external_connected=external_connected,
        charging=charging,
        system_voltage_v=system_voltage_mv / 1000.0 if input_present and system_voltage_mv and system_voltage_mv > 0 else None,
        system_current_a=system_current_ma / 1000.0 if input_present and system_current_ma is not None and system_current_ma >= 0 else None,
        system_power_w=system_power_mw / 1000.0 if input_present and system_power_mw is not None and system_power_mw >= 0 else None,
        adapter_voltage_v=adapter_voltage_v if input_present else None,
        adapter_current_a=adapter_current_a if input_present else None,
        adapter_contract_power_w=adapter_contract_power_w if input_present else None,
        adapter_power_w=adapter_power_w if input_present else None,
        adapter_name=adapter_name if input_present else "",
        input_kind=input_kind,
        diagnostics=port_diagnostics(
            [
                (identity, item)
                for port, item in zip(raw_hpm_ports, hpm_items or [])
                if not hpm_port_identity_conflicts(port)
                and (identity := hpm_port_physical_label(port)) is not None
                and raw_hpm_identity_counts.get(identity) == 1
            ],
            port_infos,
        ),
    )


def valid_percentage(value: float | None) -> float | None:
    if value is None or not 0.0 <= value <= 100.0:
        return None
    return value


def legacy_battery_capacity(battery: dict[str, Any]) -> bool:
    maximum = dict_number(battery, "MaxCapacity")
    if maximum is not None:
        return maximum != 100
    current = first_non_none(dict_number(battery, "CurrentCapacity"), dict_number(battery, "AppleRawCurrentCapacity"))
    raw_current_value = dict_number(battery, "AppleRawCurrentCapacity")
    raw_maximum = dict_number(battery, "AppleRawMaxCapacity")
    # A legacy mAh capacity can also fall below 100 near empty. The matching
    # maximum identifies its units; normalized modern capacities use 100.
    return current is not None and (current > 100 or current == raw_current_value and raw_maximum is not None and raw_maximum > 100)


def battery_charge_percentage(battery: dict[str, Any]) -> float | None:
    current = dict_number(battery, "CurrentCapacity")
    direct = valid_percentage(current) if not legacy_battery_capacity(battery) else None
    if direct is not None:
        return direct

    battery_data = battery.get("BatteryData")
    battery_data = battery_data if isinstance(battery_data, dict) else {}
    state_of_charge = valid_percentage(dict_number(battery_data, "StateOfCharge"))
    if state_of_charge is not None:
        return state_of_charge

    raw_current = first_non_none(dict_number(battery, "AppleRawCurrentCapacity"), current)
    raw_max = first_non_none(dict_number(battery, "AppleRawMaxCapacity"), dict_number(battery, "MaxCapacity"))
    if raw_current is not None and raw_current >= 0 and raw_max is not None and raw_max > 0:
        return clamp(raw_current / raw_max * 100.0, 0.0, 100.0)
    return None


def usable_battery_capacity(value: float | None) -> float | None:
    return value if value is not None and value > 100 else None


def battery_health_percentage(design_capacity: float | None, full_charge_capacity: float | None) -> float | None:
    if design_capacity is None or design_capacity <= 0 or full_charge_capacity is None:
        return None
    return clamp(full_charge_capacity / design_capacity * 100.0, 0.0, 150.0)


def normalized_charging_flag(
    charging: bool | None,
    external_connected: bool | None,
    *,
    power_mw: float | None = None,
) -> bool | None:
    if power_mw is not None and power_mw < 0:
        return False
    if external_connected is False:
        return False
    return charging


def battery_stats_from_item(battery: dict[str, Any]) -> BatteryStats:
    battery_data = battery.get("BatteryData")
    battery_data = battery_data if isinstance(battery_data, dict) else {}
    raw_max_capacity = dict_number(battery, "AppleRawMaxCapacity")
    design_capacity = first_non_none(
        usable_battery_capacity(dict_number(battery, "DesignCapacity")),
        usable_battery_capacity(dict_number(battery_data, "DesignCapacity")),
    )
    legacy_capacity = legacy_battery_capacity(battery)
    nominal_capacity = first_non_none(
        usable_battery_capacity(dict_number(battery_data, "NominalChargeCapacity")),
        usable_battery_capacity(dict_number(battery, "NominalChargeCapacity")),
    )
    full_charge_capacity = first_non_none(
        usable_battery_capacity(dict_number(battery_data, "FullChargeCapacity")),
        usable_battery_capacity(dict_number(battery, "FullChargeCapacity")),
    )
    reported_max_capacity = usable_battery_capacity(dict_number(battery, "MaxCapacity"))
    if legacy_capacity:
        max_capacity = first_non_none(
            usable_battery_capacity(raw_max_capacity),
            nominal_capacity,
            full_charge_capacity,
            reported_max_capacity,
        )
    else:
        max_capacity = first_non_none(
            nominal_capacity,
            full_charge_capacity,
            usable_battery_capacity(raw_max_capacity),
            reported_max_capacity,
        )
    health_pct = battery_health_percentage(design_capacity, max_capacity)
    power_mw = battery_power_from_item(battery)
    external_connected = bool(battery.get("ExternalConnected")) if "ExternalConnected" in battery else None
    is_charging = normalized_charging_flag(
        bool(battery.get("IsCharging")) if "IsCharging" in battery else None,
        external_connected,
        power_mw=power_mw,
    )
    time_remaining = dict_number(battery, "TimeRemaining")
    if time_remaining is None:
        time_remaining = dict_number(battery, "AvgTimeToFull" if is_charging else "AvgTimeToEmpty")
    if time_remaining is not None and time_remaining >= 65535:
        time_remaining = None
    return BatteryStats(
        power_mw=power_mw,
        temperature_c=battery_temperature_from_item(battery),
        charge_pct=battery_charge_percentage(battery),
        health_pct=health_pct,
        cycle_count=int(dict_number(battery, "CycleCount") or 0) if dict_number(battery, "CycleCount") is not None else None,
        time_remaining_min=int(time_remaining) if time_remaining is not None else None,
        charging=is_charging,
        external_connected=external_connected,
        design_capacity=int(design_capacity) if design_capacity is not None else None,
        max_capacity=int(max_capacity) if max_capacity is not None else None,
        raw_max_capacity=int(raw_max_capacity) if raw_max_capacity is not None else None,
    )


def cable_identity_items_for_hpm(
    hpm_items: list[dict[str, Any]],
    cache: CableIdentityCache | None = None,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    port_signature = tuple(
        sorted(
            (
                2,
                int(first_non_none(iokit_integer(item.get("PortNumber")), -1)),
            )
            for item in hpm_items
            if iokit_integer(item.get("PortType")) == 2
            and truthy_iokit_value(item.get("ConnectionActive"))
        )
    )
    if not port_signature:
        if cache is not None:
            cache.port_signature = ()
            cache.items = ()
            cache.refreshed_at = 0.0
        return []
    if cache is None:
        return read_cable_identity_items()

    current = time.monotonic() if now is None else now
    if (
        port_signature != cache.port_signature
        or current - cache.refreshed_at >= CABLE_IDENTITY_REFRESH_INTERVAL
    ):
        cache.port_signature = port_signature
        cache.items = tuple(read_cable_identity_items())
        cache.refreshed_at = current
    return list(cache.items)


def read_charge_stats(
    cable_cache: CableIdentityCache | None = None, *, include_usb_details: bool = True,
    battery_temperature_cache: AuxiliaryTemperatureCache | None = None,
) -> tuple[BatteryStats, UsbCStats]:
    battery = read_battery_items()
    battery_stats = battery_stats_from_item(battery) if battery is not None else BatteryStats()
    if battery is not None and battery_stats.temperature_c is None:
        battery_stats.temperature_c = (HID_TEMPS.read_battery_temperature() if battery_temperature_cache is None
                                       else battery_temperature_cache.snapshot()[1].battery_c)
    hpm_items = read_hpm_port_items()
    cable_items = cable_identity_items_for_hpm(hpm_items, cable_cache) if include_usb_details else []
    has_active_usb_data = include_usb_details and any(
        truthy_iokit_value(item.get("ConnectionActive"))
        and any(name in {"USB2", "USB3"} for name in iokit_string_list(item.get("TransportsActive")))
        for item in hpm_items
    )
    intel_xhci = include_usb_details and HOST_MACHINE == "x86_64" and not hpm_items
    usb_port_items = read_usb_port_items() if has_active_usb_data or intel_xhci else []
    usb_device_items = read_usb_device_items() if has_active_usb_data or intel_xhci else []
    details = USB_DEVICE_DETAILS.snapshot(usb_device_items, wait_s=1.0 if cable_cache is None else 0.0) if usb_device_items else {}
    usb_c = usb_c_stats_from_item(
        battery or {},
        hpm_items,
        cable_items,
        usb_port_items,
        usb_device_items,
        details,
    )
    if intel_xhci:
        ports, diagnostics = xhci_usb_c_connections(usb_port_items, usb_device_items, details)
        for data_port in ports:
            matches = [port for port in usb_c.ports if port.label == data_port.label]
            if not matches:
                usb_c.ports.append(data_port)
            elif len(matches) == 1:
                # Both labels carry an explicit physical port number. Enrich
                # data telemetry without replacing the independent PD source
                # or its index/charge capability. USB data does not imply sink.
                target = matches[0]
                target.connected = True
                if target.role in {"idle", "unknown"}:
                    target.role = "source/data"
                target.active_transports = list(dict.fromkeys([*target.active_transports, *data_port.active_transports]))
                target.data_link_query_supported = True
                target.data_link_speed_bps = data_port.data_link_speed_bps
                target.device_info = data_port.device_info
        # Same-port providers retain separate counter/reset scopes; their
        # physical label alone must not discard an independent XHCI snapshot.
        existing_diagnostics = {port.key for port in usb_c.diagnostics}
        usb_c.diagnostics.extend(port for port in diagnostics if port.key not in existing_diagnostics)
    usb_c.sampled_at = time.monotonic()
    return battery_stats, usb_c


def read_swap_stats(stats: MemoryStats) -> None:
    _read_swap_stats(stats, run=subprocess.run)


def read_memory_stats() -> MemoryStats:
    return _read_memory_stats(run=subprocess.run)


def read_disk_counters() -> tuple[int, int]:
    return _read_disk_counters(run=subprocess.run)


def read_network_bytes() -> tuple[int, int]:
    return _read_network_bytes(run=subprocess.run)


def read_io_snapshot() -> IoSnapshot:
    return _read_io_snapshot(run=subprocess.run)


def process_gpu_command(sample_ms: int, output_format: str = "plist") -> list[str]:
    return _process_gpu_command(sample_ms, output_format, needs_sudo=powermetrics_needs_sudo)


def read_process_gpu_pcts(
    sample_ms: int = PROCESS_GPU_SAMPLE_MS,
    probe_state: ProcessGpuProbeState = PROCESS_GPU_PROBE_STATE,
) -> dict[int, float]:
    return _read_process_gpu_pcts(
        sample_ms=sample_ms,
        probe_state=probe_state,
        run=subprocess.run,
        refresh_sudo=refresh_sudo_credentials,
        needs_sudo=powermetrics_needs_sudo,
    )


def read_processes(include_gpu: bool = False, full_command: bool = False) -> list[ProcessInfo]:
    return _read_processes(include_gpu=include_gpu, run=subprocess.run, read_gpu=read_process_gpu_pcts, full_command=full_command)


def read_process_for_kill(pid: int) -> ProcessInfo | None:
    return next((process for process in read_processes(full_command=True) if process.pid == pid), None)


def process_identity_matches(left: ProcessInfo, right: ProcessInfo) -> bool:
    same_executable = (
        left.full_command == right.full_command
        or bool(left.full_command and right.full_command.startswith(f"{left.full_command} "))
        or left.command == right.command
    )
    return (
        left.pid == right.pid
        and left.ppid == right.ppid
        and left.user == right.user
        and same_executable
        and left.start_time == right.start_time
    )


def side_metric_warning(source: str, exc: Exception) -> str:
    return f"{source}:{type(exc).__name__}"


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


def side_metrics_worker(
    updates: queue.Queue[SideMetricsUpdate],
    stop_event: threading.Event,
    poll_state: SideMetricsPollState,
    mock: bool = False,
) -> None:
    bandwidth = MemoryBandwidthSampler(enabled=not mock and HOST_MACHINE == "arm64")
    try:
        _poll_side_metrics(updates, stop_event, poll_state, mock, bandwidth)
    finally:
        bandwidth.close()


def _poll_side_metrics(
    updates: queue.Queue[SideMetricsUpdate], stop_event: threading.Event,
    poll_state: SideMetricsPollState, mock: bool, bandwidth: MemoryBandwidthSampler,
) -> None:
    previous_io: IoSnapshot | None = None
    previous_cpu: CpuLoadSnapshot | None = None
    previous_process_at: float | None = None
    process_power = ProcessPowerSampler()
    process_memory = ProcessMemorySampler()
    total_memory_bytes = 0
    cable_cache = CableIdentityCache()
    diagnostic_tracker = PortDiagnosticTracker()
    battery_temperatures = AuxiliaryTemperatureCache(battery_only=True)
    next_memory = 0.0
    next_bandwidth = 0.0
    next_charge = 0.0
    next_cpu = 0.0
    next_io = 0.0
    next_process = 0.0
    last_poll_revision = -1
    epoch = 0

    def publish(update: SideMetricsUpdate, started_at: float) -> None:
        update.observation_epoch = epoch
        update.source_times = dict.fromkeys(update.source_times, started_at)
        updates.put(update)

    while not stop_event.is_set():
        current_epoch = poll_state.observe_clock()
        if current_epoch != epoch:
            epoch = current_epoch
            previous_cpu = previous_io = None
            previous_process_at = None
            process_power.reset()
            bandwidth.reset()
            cable_cache = CableIdentityCache()
            diagnostic_tracker.invalidate_baselines()
            battery_temperatures = AuxiliaryTemperatureCache(battery_only=True)
            next_memory = next_bandwidth = next_charge = next_cpu = next_io = next_process = 0.0
        now = time.monotonic()
        poll_io, poll_processes, sample_interval, poll_revision = poll_state.snapshot()
        memory_interval = max(MEMORY_BATTERY_INTERVAL, sample_interval)
        cpu_interval = max(CPU_LOAD_POLL_INTERVAL, sample_interval)
        io_interval = max(IO_POLL_INTERVAL, sample_interval)
        process_interval = max(PROCESS_POLL_INTERVAL, sample_interval)
        if poll_revision != last_poll_revision:
            last_poll_revision = poll_revision
            next_memory = min(next_memory, now)
            next_bandwidth = min(next_bandwidth, now + max(1.0, sample_interval))
            next_cpu = min(next_cpu, now)
            if poll_io:
                next_io = min(next_io, now)
            if poll_processes:
                next_process = min(next_process, now)
        if now >= next_bandwidth:
            started_at = time.monotonic()
            try:
                stats = mock_memory_bandwidth(started_at) if mock else bandwidth.read(max(1.0, sample_interval))
                publish(SideMetricsUpdate(memory_bandwidth=stats, recovered=["bandwidth"]), started_at)
            except Exception as exc:
                bandwidth.close()
                publish(SideMetricsUpdate(warnings=[side_metric_warning("bandwidth", exc)]), started_at)
            next_bandwidth = time.monotonic() + max(1.0, sample_interval)
        if mock:
            if now >= next_memory:
                publish(SideMetricsUpdate(memory=mock_memory_stats(now), recovered=["vm"]), now)
                next_memory = now + memory_interval
            if now >= next_charge:
                mock_usb = mock_usb_c_stats(now)
                mock_usb.diagnostics = diagnostic_tracker.update(mock_usb.diagnostics)
                publish(SideMetricsUpdate(battery=mock_battery_stats(now), usb_c=mock_usb, recovered=["ioreg"]), now)
                next_charge = now + CHARGE_POLL_INTERVAL
            if now >= next_cpu:
                publish(SideMetricsUpdate(cpu_usage_pct=mock_metric_sample(now).cpu_usage_pct, cpu_sampled_at=now, recovered=["cpu"]), now)
                next_cpu = now + cpu_interval
            if poll_io and now >= next_io:
                publish(SideMetricsUpdate(io_stats=mock_io_stats(now), io_sampled_at=now, recovered=["io"]), now)
                next_io = now + io_interval
            if poll_processes and now >= next_process:
                publish(SideMetricsUpdate(processes=mock_processes(now), recovered=["ps"]), now)
                next_process = now + process_interval
            wait_for = [next_memory, next_bandwidth, next_charge, next_cpu]
            if poll_io:
                wait_for.append(next_io)
            if poll_processes:
                wait_for.append(next_process)
            stop_event.wait(max(0.05, min(wait_for) - time.monotonic()))
            continue
        if now >= next_memory:
            started_at = time.monotonic()
            try:
                memory = read_memory_stats()
                if memory.total_bytes > 0:
                    total_memory_bytes = memory.total_bytes
                publish(SideMetricsUpdate(memory=memory, recovered=["vm"]), started_at)
            except Exception as exc:
                publish(SideMetricsUpdate(warnings=[side_metric_warning("vm", exc)]), started_at)
            next_memory = time.monotonic() + memory_interval
        if now >= next_charge:
            started_at = time.monotonic()
            try:
                battery, usb_c = read_charge_stats(cable_cache, battery_temperature_cache=battery_temperatures)
                usb_c.diagnostics = diagnostic_tracker.update(usb_c.diagnostics)
                publish(SideMetricsUpdate(battery=battery, usb_c=usb_c, recovered=["ioreg"]), started_at)
            except Exception as exc:
                cable_cache = CableIdentityCache()
                diagnostic_tracker.invalidate_baselines()
                publish(SideMetricsUpdate(warnings=[side_metric_warning("ioreg", exc)]), started_at)
            next_charge = time.monotonic() + CHARGE_POLL_INTERVAL

        now = time.monotonic()
        if now >= next_cpu:
            started_at = time.monotonic()
            try:
                current_cpu = read_cpu_load_snapshot()
                if previous_cpu is not None and current_cpu.timestamp - previous_cpu.timestamp > side_metric_max_age("cpu", sample_interval):
                    previous_cpu = None
                cpu_usage = cpu_usage_from_snapshots(previous_cpu, current_cpu)
                previous_cpu = current_cpu
                if cpu_usage is not None:
                    publish(SideMetricsUpdate(cpu_usage_pct=cpu_usage, cpu_sampled_at=current_cpu.timestamp, recovered=["cpu"]), started_at)
                else:
                    publish(SideMetricsUpdate(cpu_sampled_at=current_cpu.timestamp, recovered=["cpu"]), started_at)
            except Exception as exc:
                previous_cpu = None
                publish(SideMetricsUpdate(cpu_sampled_at=time.monotonic(), warnings=[side_metric_warning("cpu", exc)]), started_at)
            next_cpu = time.monotonic() + cpu_interval

        now = time.monotonic()
        if poll_io and now >= next_io:
            started_at = time.monotonic()
            try:
                current_io = read_io_snapshot()
                if previous_io is not None and current_io.timestamp - previous_io.timestamp > side_metric_max_age("io", sample_interval):
                    previous_io = None
                publish(SideMetricsUpdate(
                    io_stats=io_stats_from_snapshots(previous_io, current_io),
                    io_sampled_at=current_io.timestamp,
                    recovered=["io", "io-disk", "io-network"],
                    warnings=[f"io-{reader}:unavailable" for reader in current_io.failed_readers],
                ), started_at)
                previous_io = current_io
            except Exception as exc:
                previous_io = None
                publish(SideMetricsUpdate(
                    io_stats=IoStats(), io_sampled_at=time.monotonic(),
                    recovered=["io-disk", "io-network"], warnings=[side_metric_warning("io", exc)],
                ), started_at)
            next_io = time.monotonic() + io_interval
        elif not poll_io:
            previous_io = None
            next_io = now + io_interval

        now = time.monotonic()
        if poll_processes and now >= next_process:
            started_at = time.monotonic()
            try:
                if previous_process_at is not None and started_at - previous_process_at > side_metric_max_age("ps", sample_interval):
                    process_power.reset()
                process_rows = read_processes(include_gpu=False)
                if not process_rows:
                    raise OSError("process snapshot unavailable or empty")
                process_memory.update(process_rows, total_memory_bytes)
                publish(SideMetricsUpdate(processes=process_power.update(process_rows), recovered=["ps"]), started_at)
                previous_process_at = started_at
            except Exception as exc:
                previous_process_at = None
                process_power.reset()
                publish(SideMetricsUpdate(warnings=[side_metric_warning("ps", exc)]), started_at)
            next_process = time.monotonic() + process_interval
        elif not poll_processes:
            previous_process_at = None
            process_power.reset()
            next_process = now + process_interval

        due_times = [next_memory, next_bandwidth, next_charge, next_cpu]
        if poll_io:
            due_times.append(next_io)
        if poll_processes:
            due_times.append(next_process)
        next_due = min(due_times)
        timeout = max(0.05, min(0.5, next_due - time.monotonic()))
        if stop_event.wait(timeout):
            break


def read_identified_process_gpu_pcts() -> dict[ProcessIdentity, float]:
    if not PROCESS_GPU_PROBE_STATE.can_probe():
        return {}
    # The sampler provides only PIDs. Join a value only when the same
    # process identity exists on both sides of the sampling window.
    # ps reports start times to whole seconds. Skip just-started rows so
    # two short-lived processes started in one second cannot share a key.
    before = {gpu_process_identity(row) for row in read_processes()
              if row.start_time and re.search(r"[1-9]", row.etime)}
    if not before:
        return {}
    values = read_process_gpu_pcts()
    if not values:
        return {}
    return {identity: values[row.pid] for row in read_processes() if row.pid in values
            and (identity := gpu_process_identity(row)) in before}


def process_gpu_metrics_worker(
    updates: queue.Queue[SideMetricsUpdate],
    stop_event: threading.Event,
    poll_state: SideMetricsPollState,
    mock: bool = False,
) -> None:
    next_poll = 0.0
    last_poll_state = (-1, 0)
    while not stop_event.is_set():
        epoch = poll_state.observe_clock()
        _, poll_processes, sample_interval, revision = poll_state.snapshot()
        now = time.monotonic()
        if (revision, epoch) != last_poll_state:
            last_poll_state = (revision, epoch)
            if poll_processes:
                next_poll = min(next_poll, now)
        if not poll_processes:
            next_poll = now + max(PROCESS_POLL_INTERVAL, sample_interval)
            stop_event.wait(0.25)
            continue
        if now < next_poll:
            stop_event.wait(min(0.25, next_poll - now))
            continue
        try:
            values = ({gpu_process_identity(row): row.gpu_pct for row in mock_processes(now) if row.gpu_pct is not None}
                      if mock else read_identified_process_gpu_pcts())
            if poll_state.snapshot()[3] == revision:
                expires = time.monotonic() + max(PROCESS_POLL_INTERVAL, sample_interval) + PROCESS_GPU_SAMPLE_MS / 1000
                updates.put(SideMetricsUpdate(
                    process_gpu_pcts=values, process_gpu_expires_at=expires,
                    recovered=["process-gpu"], observation_epoch=epoch, source_times={"process-gpu": now},
                ))
        except Exception as exc:
            updates.put(SideMetricsUpdate(
                process_gpu_pcts={}, warnings=[side_metric_warning("process-gpu", exc)], observation_epoch=epoch,
                source_times={"process-gpu": now},
            ))
        next_poll = time.monotonic() + max(PROCESS_POLL_INTERVAL, sample_interval)


def cycle_index(current: int, delta: int, count: int) -> int:
    """Wrap keyboard selection safely, including empty and single-row lists."""
    return (current + delta) % count if count > 0 else 0


def cycle_value(values: tuple[str, ...], current: str, delta: int) -> str:
    if current not in values:
        return values[0]
    return values[(values.index(current) + delta) % len(values)]


@dataclass(frozen=True)
class HIDTemperatureSample:
    average_c: float | None = None
    maximum_c: float | None = None
    battery_c: float | None = None
    pmu_average_c: float | None = None
    pmu_maximum_c: float | None = None


class UsbDeviceMetadataCache:
    """Slow descendant properties stay off the fast charge/port worker.

    Device registry IDs bind cached metadata to the current attachment, never
    to a reused port or location. A stuck query cannot create more workers.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.signature: tuple[int, ...] = ()
        self.started_at = 0.0
        self.value_started_at = 0.0
        self.values: dict[int, UsbDeviceInfo] = {}
        self.refreshing = False
        self.thread: threading.Thread | None = None

    def _refresh(self) -> None:
        values = {}
        try:
            for device in read_usb_device_metadata_items():
                identity = device.get("IORegistryEntryID")
                if type(identity) is int and identity > 0 and (info := usb_device_info(device)) is not None:
                    values[identity] = info
        except Exception:
            pass
        with self.lock:
            self.values = values
            self.value_started_at = self.started_at
            self.refreshing = False

    def snapshot(self, devices: list[dict[str, Any]], *, wait_s: float = 0.0, now: float | None = None) -> dict[int, UsbDeviceInfo]:
        current = time.monotonic() if now is None else now
        signature = tuple(sorted(identity for device in devices
                                 if type(identity := device.get("IORegistryEntryID")) is int and identity > 0))
        if not signature:
            return {}
        with self.lock:
            if not self.refreshing and (signature != self.signature or self.started_at == 0 or current - self.started_at >= 5.0):
                thread = threading.Thread(target=self._refresh, daemon=True)
                try:
                    thread.start()
                except RuntimeError:
                    pass  # Keep the previous snapshot and allow the next request to retry.
                else:
                    self.signature = signature
                    self.started_at = current
                    self.refreshing = True
                    self.thread = thread
            fresh = self.value_started_at > 0 and observation_is_fresh(self.value_started_at, current, 15.0)
            missing = not fresh or any(identity not in self.values for identity in signature)
            thread = self.thread
        if missing and wait_s > 0 and thread is not None:
            thread.join(timeout=min(wait_s, 1.0))
        with self.lock:
            current = time.monotonic() if now is None else now
            if not self.value_started_at > 0 or not observation_is_fresh(self.value_started_at, current, 15.0):
                return {}
            return {identity: self.values[identity] for identity in signature if identity in self.values}


class AuxiliaryTemperatureCache:
    # Acquire before creating a worker, not inside it. A blocked native call
    # therefore cannot accumulate waiting threads across sampler restarts.
    native_gate = threading.BoundedSemaphore(1)

    def __init__(self, *, sample_interval_s: float = AUX_TEMPERATURE_REFRESH_INTERVAL, battery_only: bool = False) -> None:
        self.unavailable_smc = SMCTemperatureSample(pmu_keys=() if battery_only else SMC_TEMPS.groups.pmu)
        self.smc = self.unavailable_smc
        self.hid = HIDTemperatureSample()
        self.refreshed_at = 0.0
        self.max_age_s = observation_max_age_s(sample_interval_s)
        self.refreshing = False
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.battery_only = battery_only

    def _refresh(self) -> None:
        started_at = time.monotonic()
        try:
            try:
                smc = self.unavailable_smc if self.battery_only else SMC_TEMPS.read()
            except Exception:
                smc = self.unavailable_smc
            try:
                hid = (HIDTemperatureSample(battery_c=HID_TEMPS.read_battery_temperature()) if self.battery_only
                       else HID_TEMPS.read_metrics())
            except Exception:
                hid = HIDTemperatureSample()
            with self.lock:
                self.smc = smc
                self.hid = hid
                self.refreshed_at = started_at
        finally:
            with self.lock:
                self.refreshing = False
            self.native_gate.release()

    def refresh_async(self, *, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        with self.lock:
            if self.refreshing or (
                self.refreshed_at > 0.0
                and current - self.refreshed_at < AUX_TEMPERATURE_REFRESH_INTERVAL
            ):
                return
            if not self.native_gate.acquire(blocking=False):
                return
            try:
                thread = threading.Thread(target=self._refresh, daemon=True)
                thread.start()
            except RuntimeError:
                self.native_gate.release()
                return
            self.refreshing = True
            self.thread = thread

    def snapshot(
        self,
        *,
        now: float | None = None,
    ) -> tuple[SMCTemperatureSample, HIDTemperatureSample]:
        current = time.monotonic() if now is None else now
        self.refresh_async(now=current)
        with self.lock:
            if now is None:
                current = time.monotonic()
            if self.refreshed_at <= 0 or not observation_is_fresh(self.refreshed_at, current, self.max_age_s):
                return self.unavailable_smc, HIDTemperatureSample()
            return self.smc, self.hid


class HIDTemperatureReader:
    def __init__(self) -> None:
        self.available = False
        self.client: ctypes.c_void_p | None = None
        self.match: ctypes.c_void_p | None = None
        self.product_key: ctypes.c_void_p | None = None
        self._keepalive: list[ctypes.c_void_p] = []
        self._read_lock = threading.Lock()
        try:
            self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            self.iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
            self._bind()
            self._init_client()
            self.available = bool(self.client and self.product_key)
        except Exception:
            self.available = False

    def _bind(self) -> None:
        c_void_p = ctypes.c_void_p
        self.cf.CFStringCreateWithCString.argtypes = [c_void_p, ctypes.c_char_p, ctypes.c_int]
        self.cf.CFStringCreateWithCString.restype = c_void_p
        self.cf.CFNumberCreate.argtypes = [c_void_p, ctypes.c_int, c_void_p]
        self.cf.CFNumberCreate.restype = c_void_p
        self.cf.CFDictionaryCreate.argtypes = [
            c_void_p,
            ctypes.POINTER(c_void_p),
            ctypes.POINTER(c_void_p),
            ctypes.c_long,
            c_void_p,
            c_void_p,
        ]
        self.cf.CFDictionaryCreate.restype = c_void_p
        self.cf.CFArrayGetCount.argtypes = [c_void_p]
        self.cf.CFArrayGetCount.restype = ctypes.c_long
        self.cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, ctypes.c_long]
        self.cf.CFArrayGetValueAtIndex.restype = c_void_p
        self.cf.CFStringGetCString.argtypes = [c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_int]
        self.cf.CFStringGetCString.restype = ctypes.c_int
        self.cf.CFRelease.argtypes = [c_void_p]
        self.cf.CFRelease.restype = None

        self.iokit.IOHIDEventSystemClientCreate.argtypes = [c_void_p]
        self.iokit.IOHIDEventSystemClientCreate.restype = c_void_p
        self.iokit.IOHIDEventSystemClientSetMatching.argtypes = [c_void_p, c_void_p]
        self.iokit.IOHIDEventSystemClientSetMatching.restype = ctypes.c_int
        self.iokit.IOHIDEventSystemClientCopyServices.argtypes = [c_void_p]
        self.iokit.IOHIDEventSystemClientCopyServices.restype = c_void_p
        self.iokit.IOHIDServiceClientCopyProperty.argtypes = [c_void_p, c_void_p]
        self.iokit.IOHIDServiceClientCopyProperty.restype = c_void_p
        self.iokit.IOHIDServiceClientCopyEvent.argtypes = [
            c_void_p,
            ctypes.c_int64,
            ctypes.c_int32,
            ctypes.c_int64,
        ]
        self.iokit.IOHIDServiceClientCopyEvent.restype = c_void_p
        self.iokit.IOHIDEventGetFloatValue.argtypes = [c_void_p, ctypes.c_int32]
        self.iokit.IOHIDEventGetFloatValue.restype = ctypes.c_double

    def _cfstr(self, value: str) -> ctypes.c_void_p:
        return self.cf.CFStringCreateWithCString(None, value.encode("utf-8"), 0x08000100)

    def _matching(self) -> ctypes.c_void_p:
        keys = (ctypes.c_void_p * 2)()
        values = (ctypes.c_void_p * 2)()
        page = ctypes.c_int32(0xFF00)
        usage = ctypes.c_int32(5)
        keys[0] = self._cfstr("PrimaryUsagePage")
        keys[1] = self._cfstr("PrimaryUsage")
        values[0] = self.cf.CFNumberCreate(None, 3, ctypes.byref(page))
        values[1] = self.cf.CFNumberCreate(None, 3, ctypes.byref(usage))
        match = self.cf.CFDictionaryCreate(None, keys, values, 2, None, None)
        # The dictionary is created without CoreFoundation retain callbacks.
        # Keep keys/values alive for the lifetime of the process; freeing them
        # can later crash inside IOHIDEventSystem.
        self._keepalive.extend(ptr for ptr in (*keys, *values) if ptr)
        return match

    def _init_client(self) -> None:
        self.match = self._matching()
        self.product_key = self._cfstr("Product")
        self.client = self.iokit.IOHIDEventSystemClientCreate(None)
        if self.client and self.match:
            self.iokit.IOHIDEventSystemClientSetMatching(self.client, self.match)

    def read(self) -> tuple[float | None, float | None]:
        sample = self.read_metrics()
        return sample.average_c, sample.maximum_c

    def read_battery_temperature(self) -> float | None:
        return self.read_metrics().battery_c

    def read_all(self) -> tuple[float | None, float | None, float | None]:
        sample = self.read_metrics()
        return sample.average_c, sample.maximum_c, sample.battery_c

    def read_metrics(self) -> HIDTemperatureSample:
        with self._read_lock:
            return self._read_all()

    def _read_all(self) -> HIDTemperatureSample:
        if not self.available:
            return HIDTemperatureSample()
        services = None
        acc_temps: list[float] = []
        die_temps: list[float] = []
        soc_temps: list[float] = []
        readings: list[tuple[str, float]] = []
        try:
            if not self.client or not self.product_key:
                return HIDTemperatureSample()
            services = self.iokit.IOHIDEventSystemClientCopyServices(self.client)
            if not services:
                return HIDTemperatureSample()
            count = int(self.cf.CFArrayGetCount(services))
            for index in range(count):
                service = self.cf.CFArrayGetValueAtIndex(services, index)
                if not service:
                    continue
                name = self._service_name(service, self.product_key)
                event = self.iokit.IOHIDServiceClientCopyEvent(service, IOHID_TEMP_TYPE, 0, 0)
                if not event:
                    continue
                try:
                    temp = float(self.iokit.IOHIDEventGetFloatValue(event, IOHID_TEMP_FIELD))
                finally:
                    self.cf.CFRelease(event)
                if not (0.0 < temp < 150.0):
                    continue
                readings.append((name, temp))
                if name.startswith(("eACC", "pACC")):
                    acc_temps.append(temp)
                elif name.startswith("PMU tdie") or name.startswith("PMU2 tdie"):
                    die_temps.append(temp)
                elif name.startswith("SOC MTR Temp Sensor"):
                    soc_temps.append(temp)
            temps = acc_temps or die_temps or soc_temps
            battery_temp = battery_temperature_from_hid_readings(readings)
            return HIDTemperatureSample(
                average_c=average(temps) if temps else None,
                maximum_c=max(temps) if temps else None,
                battery_c=battery_temp,
                pmu_average_c=average(die_temps) if die_temps else None,
                pmu_maximum_c=max(die_temps) if die_temps else None,
            )
        except Exception:
            return HIDTemperatureSample()
        finally:
            if services:
                try:
                    self.cf.CFRelease(services)
                except Exception:
                    pass

    def _service_name(self, service: ctypes.c_void_p, product_key: ctypes.c_void_p) -> str:
        name_ref = self.iokit.IOHIDServiceClientCopyProperty(service, product_key)
        if not name_ref:
            return ""
        try:
            buf = ctypes.create_string_buffer(256)
            if self.cf.CFStringGetCString(name_ref, buf, len(buf), 0x08000100):
                return buf.value.decode("utf-8", "ignore")
            return ""
        finally:
            self.cf.CFRelease(name_ref)


HID_TEMPS = HIDTemperatureReader()
SMC_TEMPS = AppleSMCTemperatureReader()
SSD_TEMPS = StorageTemperatureCache()
USB_DEVICE_DETAILS = UsbDeviceMetadataCache()


def is_root_process() -> bool:
    return os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0


def powermetrics_needs_sudo() -> bool:
    return os.name == "posix" and not is_root_process()


def refresh_sudo_credentials(prompt: bool) -> tuple[bool, str]:
    if not powermetrics_needs_sudo():
        return True, ""
    if not os.access(SUDO_PATH, os.X_OK):
        return False, f"trusted sudo was not found at {SUDO_PATH}"
    command = [SUDO_PATH, "-v"] if prompt else [SUDO_PATH, "-n", "-v"]
    try:
        proc = subprocess.run(
            command,
            check=False,
            capture_output=not prompt,
            timeout=None if prompt else SUDO_COMMAND_TIMEOUT,
            env=system_environment(),
        )
    except subprocess.TimeoutExpired:
        return False, "sudo credential refresh timed out"
    except Exception as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, ""
    if prompt:
        return False, f"sudo exited with {proc.returncode}"
    stderr = proc.stderr.decode("utf-8", "ignore").strip() if proc.stderr else ""
    return False, stderr or f"sudo exited with {proc.returncode}"


def revoke_sudo_credentials() -> str | None:
    """Invalidate the current sudo timestamp with -k, never -K."""
    try:
        proc = subprocess.run(
            [SUDO_PATH, "-k"], stdin=subprocess.DEVNULL, capture_output=True,
            check=False, timeout=SUDO_COMMAND_TIMEOUT, env=system_environment(),
        )
    except subprocess.TimeoutExpired:
        return "sudo timestamp revocation timed out; cached authorization may remain valid"
    except Exception as exc:
        return f"could not revoke sudo timestamp: {exc}"
    if proc.returncode:
        stderr = proc.stderr.decode("utf-8", "replace").strip() if proc.stderr else ""
        return f"could not revoke sudo timestamp: {stderr or f'sudo exited with {proc.returncode}'}"
    return None


def powermetrics_command(interval_ms: int, sample_count: int | str) -> list[str]:
    machine, _ = physical_machine()
    samplers = INTEL_POWER_SAMPLERS if machine in {"x86_64", "amd64"} else POWER_SAMPLERS
    command = [
        POWERMETRICS_PATH,
        "--samplers",
        samplers,
        "--sample-rate",
        str(interval_ms),
        "--sample-count",
        str(sample_count),
        "--format",
        "plist",
        "--buffer-size",
        "1",
        "--poweravg",
        "1",
        "--show-plimits",
        "--show-extra-power-info",
        "--handle-invalid-values",
    ]
    if powermetrics_needs_sudo():
        return [SUDO_PATH, "-n", *command]
    return command


def ensure_powermetrics_access(args: argparse.Namespace) -> None:
    if args.mock or os.name != "posix" or is_root_process():
        return
    print_console(f"{APP_NAME} keeps the UI unprivileged and asks sudo only for powermetrics.", file=sys.stderr)
    ok, error = refresh_sudo_credentials(prompt=True)
    if not ok:
        print_console(f"{APP_NAME} could not get sudo access for powermetrics: {error}", file=sys.stderr)
        sys.exit(1)


def ensure_ui_not_root(args: argparse.Namespace) -> None:
    if args.mock or args.command in {"probe", "doctor", "report"} or not is_root_process() or getattr(args, "allow_root_ui", False):
        return
    print_console(
        f"{APP_NAME} refuses to run the full terminal UI as root.\n"
        "Run `asmond` normally; only powermetrics will be started with sudo.\n"
        f"If you really want the whole UI as root, pass --allow-root-ui.",
        file=sys.stderr,
    )
    sys.exit(1)


class SudoKeeper:
    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.process: subprocess.Popen | None = None
        self.last_error = ""

    def start(self) -> None:
        if not powermetrics_needs_sudo():
            return
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.stop_event.is_set():
            ok, error = self._refresh()
            self.last_error = "" if ok else error
            if self.process is not None:
                break  # An unconfirmed child must not lose ownership to a new refresh.
            if self.stop_event.wait(SUDO_REFRESH_INTERVAL):
                break

    def _refresh(self) -> tuple[bool, str]:
        try:
            # Keep ownership until sudo exits, including after a timeout. A late
            # refresh must never run after a subsequently confirmed revocation.
            with subprocess.Popen(
                [SUDO_PATH, "-n", "-v"], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=system_environment(),
            ) as proc:
                self.process = proc
                try:
                    _, stderr = proc.communicate(timeout=SUDO_COMMAND_TIMEOUT)
                except subprocess.TimeoutExpired:
                    self.last_error = "sudo credential refresh timed out"
                    return False, self.last_error  # Popen.__exit__ still waits for this child.
                if proc.returncode == 0:
                    return True, ""
                error = stderr.decode("utf-8", "replace").strip() if stderr else ""
                return False, error or f"sudo exited with {proc.returncode}"
        except Exception as exc:
            return False, str(exc)
        finally:
            if self.process is not None and self.process.returncode is not None:
                self.process = None

    def stop(self, timeout: float = 0.2) -> bool:
        self.stop_event.set()
        if self.thread is not None and not join_owned_thread(self.thread, timeout):
            return False
        return self.process is None or self.process.poll() is not None


def physical_temperature_candidates(sample: MetricSample) -> list[tuple[float | None, str]]:
    cpu_source = f"CPU@{sample.cpu_temp_max_label}" if sample.cpu_temp_max_label else "CPU"
    return [
        (sample.cpu_temp_max_c, cpu_source),
        (sample.gpu_temp_max_c, "GPU"),
        (sample.gpu_die_temp_c, "iGPU die"),
        (sample.cpu_peci_temp_c, "CPU PECI"),
        (sample.cpu_proximity_temp_c, "CPU proximity"),
        (sample.memory_proximity_temp_c, "RAM proximity"),
        (sample.pch_die_temp_c, "PCH"),
        (sample.pmu_temp_max_c, "PMU"),
        (sample.power_supply_temp_c, "power supply"),
        (sample.airport_temp_c, "airport"),
        (sample.trackpad_temp_c, "trackpad"),
        (sample.trackpad_actuator_temp_c, "actuator"),
    ]


def hottest_named_temperature(candidates: Iterable[tuple[float | None, str]]) -> tuple[float | None, str | None]:
    present = [(value, source) for value, source in candidates if value is not None and math.isfinite(value)]
    if not present:
        return None, None
    return max(present, key=lambda item: item[0])


def auxiliary_temperature_samples(
    cache: AuxiliaryTemperatureCache | None = None,
    *,
    now: float | None = None,
) -> tuple[SMCTemperatureSample, HIDTemperatureSample]:
    if cache is None:
        return SMC_TEMPS.read(), HID_TEMPS.read_metrics()
    return cache.snapshot(now=now)


def apply_indexed_fans(sample: MetricSample, cache: AuxiliaryTemperatureCache | None = None) -> None:
    """Enrich Intel readings with actual fans and independently mapped sensors."""
    apply_hid_temperatures(sample, cache, smc_only=True)


def apply_storage_health(sample: MetricSample, *, wait_s: float = 0.0) -> None:
    sample.ssd_temp_c = SSD_TEMPS.snapshot(wait_s=wait_s)
    sample.ssd = SSD_TEMPS.health_snapshot()


def current_ssd_stats(sample: MetricSample, *, now: float | None = None) -> SSDStats | None:
    stats = sample.ssd
    current = time.monotonic() if now is None else now
    return stats if stats and observation_is_fresh(stats.sampled_at, current, 30.0) else None


def apply_hid_temperatures(
    sample: MetricSample,
    cache: AuxiliaryTemperatureCache | None = None,
    *,
    now: float | None = None,
    smc_only: bool = False,
) -> None:
    if HOST_MACHINE == "x86_64":
        sample.ssd_temp_c = SSD_TEMPS.snapshot(wait_s=0.5 if cache is None else 0.0)
    existing_temp_max = sample.temp_max_c
    existing_soc_temp = sample.soc_temp_c
    existing_temp_source = sample.temp_max_source or sample.temperature_source
    existing_pmu_avg = sample.pmu_temp_avg_c
    existing_pmu_max = sample.pmu_temp_max_c
    if existing_temp_source is None and (existing_temp_max is not None or existing_soc_temp is not None):
        existing_temp_source = "powermetrics"
    if smc_only:
        try:
            smc = SMC_TEMPS.read() if cache is None else (cache.snapshot() if now is None else cache.snapshot(now=now))[0]
        except Exception:
            sample.fan_rpms = {}
            return
        hid = HIDTemperatureSample()
    else:
        smc, hid = auxiliary_temperature_samples(cache, now=now)
    sample.fan_rpms = dict(smc.fan_rpms)
    sample.raw_smc_temperatures_c = dict(smc.raw_temperatures_c)
    sample.cpu_temp_avg_c = first_non_none(sample.cpu_temp_avg_c, smc.cpu_avg_c)
    sample.cpu_temp_max_c = first_non_none(sample.cpu_temp_max_c, smc.cpu_max_c)
    sample.cpu_temp_max_label = sample.cpu_temp_max_label or smc.cpu_max_label
    sample.gpu_temp_avg_c = first_non_none(sample.gpu_temp_avg_c, smc.gpu_avg_c)
    sample.gpu_temp_max_c = first_non_none(sample.gpu_temp_max_c, smc.gpu_max_c)
    sample.airport_temp_c = first_non_none(sample.airport_temp_c, smc.airport_proximity_c)
    sample.power_supply_temp_c = first_non_none(sample.power_supply_temp_c, smc.power_supply_proximity_c)
    sample.trackpad_temp_c = first_non_none(sample.trackpad_temp_c, smc.trackpad_c)
    sample.trackpad_actuator_temp_c = first_non_none(sample.trackpad_actuator_temp_c, smc.trackpad_actuator_c)
    for name in ("gpu_die", "cpu_peci", "cpu_proximity", "memory_proximity", "pch_die"):
        attr = f"{name}_temp_c"
        setattr(sample, attr, first_non_none(getattr(sample, attr), getattr(smc, f"{name}_c")))
    if smc.pmu_keys:
        sample.pmu_temp_avg_c, sample.pmu_temp_max_c = smc.pmu_avg_c, smc.pmu_max_c
        sample.pmu_temp_source = f"AppleSMC {', '.join(smc.pmu_keys)}" if smc.pmu_avg_c is not None else None
    else:
        sample.pmu_temp_avg_c = first_non_none(sample.pmu_temp_avg_c, hid.pmu_average_c)
        sample.pmu_temp_max_c = first_non_none(sample.pmu_temp_max_c, hid.pmu_maximum_c)
    hid_pmu_used = not smc.pmu_keys and (
        (existing_pmu_avg is None and hid.pmu_average_c is not None)
        or (existing_pmu_max is None and hid.pmu_maximum_c is not None)
    )
    if hid_pmu_used and existing_pmu_avg is None and existing_pmu_max is None:
        sample.pmu_temp_source = "IOHID PMU/PMU2 tdie"
    smc_present = any(
        value is not None
        for value in (
            smc.cpu_avg_c,
            smc.cpu_max_c,
            smc.gpu_avg_c,
            smc.gpu_max_c,
            smc.pmu_avg_c,
            smc.pmu_max_c,
            smc.airport_proximity_c,
            smc.power_supply_proximity_c,
            smc.trackpad_c,
            smc.trackpad_actuator_c,
            smc.gpu_die_c,
            smc.cpu_peci_c,
            smc.cpu_proximity_c,
            smc.memory_proximity_c,
            smc.pch_die_c,
        )
    )
    hid_present = (
        hid.average_c is not None
        or hid.maximum_c is not None
        or hid_pmu_used
    )
    if smc_only and not smc_present:
        # Native fan-only enrichment must preserve legacy Intel cpu_die and
        # its existing provenance; an absent map is not an IOHID fallback.
        return
    if smc.cpu_avg_c is not None:
        sample.temperature_source = "AppleSMC + IOHID" if hid_pmu_used else "AppleSMC"
        # Keep the legacy aggregate field aligned with the verified CPU group.
        # It is retained for history/alert compatibility and is not labelled SoC.
        sample.soc_temp_c = sample.cpu_temp_avg_c
    else:
        sample.soc_temp_c = first_non_none(sample.soc_temp_c, hid.average_c)
        source_parts: list[str] = []
        if smc_present:
            source_parts.append("AppleSMC")
        if hid_present:
            source_parts.append("IOHID")
        if existing_temp_source and existing_temp_source not in source_parts:
            source_parts.append(existing_temp_source)
        if source_parts:
            sample.temperature_source = " + ".join(source_parts)
    physical_candidates = physical_temperature_candidates(sample)
    if smc.cpu_avg_c is not None:
        sample.temp_max_c, sample.temp_max_source = hottest_named_temperature(
            [*physical_candidates, (sample.cpu_temp_avg_c, "CPU")]
        )
    else:
        maximum_candidates = [
            *physical_candidates,
            (hid.maximum_c, "IOHID"),
            (existing_temp_max, existing_temp_source or "powermetrics"),
            (
                sample.soc_temp_c,
                existing_temp_source if existing_soc_temp is not None else "IOHID",
            ),
        ]
        sample.temp_max_c, sample.temp_max_source = hottest_named_temperature(
            maximum_candidates
        )


class PowerMetricsStream:
    def __init__(self, interval_ms: int, *, include_temperatures: bool = True) -> None:
        self.interval_ms = interval_ms
        self.proc: subprocess.Popen[bytes] | None = None
        self.stop_event = threading.Event()
        self.stderr_chunks: deque[str] = deque(maxlen=8)
        self.stderr_thread: threading.Thread | None = None
        self.temperature_cache = AuxiliaryTemperatureCache(sample_interval_s=interval_ms / 1000.0)
        self.include_temperatures = include_temperatures
        self.process_lock = threading.Lock()

    def command(self) -> list[str]:
        return powermetrics_command(self.interval_ms, "-1")

    @property
    def shutdown_complete(self) -> bool:
        return self.proc is None or self.proc.poll() is not None

    def drain_stderr(self) -> None:
        if self.proc is None or self.proc.stderr is None:
            return
        try:
            for chunk in iter(lambda: self.proc.stderr.readline(), b""):
                text = chunk.decode("utf-8", "ignore").strip()
                if text:
                    self.stderr_chunks.append(text)
                if self.stop_event.is_set():
                    break
        except Exception:
            return

    def signal_owned_sampler(self, proc: subprocess.Popen[bytes], signal_name: str) -> bool:
        # process_lock also protects EOF reaping, so this child's PID cannot
        # be reused while the noninteractive cleanup command is running.
        if (proc is not self.proc or proc.returncode is not None
                or type(proc.pid) is not int or proc.pid <= 1
                or signal_name not in {"TERM", "KILL"}
                or not isinstance(proc.args, (list, tuple))
                or list(proc.args[:3]) != [SUDO_PATH, "-n", POWERMETRICS_PATH]):
            return False
        try:
            result = subprocess.run(
                [SUDO_PATH, "-n", "/bin/kill", f"-{signal_name}", str(proc.pid)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=1, env=system_environment(), check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def close_process_pipes(self, proc: subprocess.Popen[bytes]) -> None:
        # Older sudo can exec a root-owned sampler that we cannot signal.
        # Closing our read ends lets it exit on its next periodic write.
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass
        try:
            proc.wait(timeout=min(1.5, self.interval_ms / 1000.0 + 0.5))
            return
        except subprocess.TimeoutExpired:
            pass
        # Long recorder intervals must not leave a privileged sampler waiting
        # for its next write. Never signal an arbitrary or already reaped PID.
        for signal_name in ("TERM", "KILL"):
            if not self.signal_owned_sampler(proc, signal_name):
                break
            try:
                proc.wait(timeout=1)
                return
            except subprocess.TimeoutExpired:
                continue
        if proc.poll() is None:
            print_console(f"{APP_NAME}: sampler cleanup delayed; its output pipes are closed.", file=sys.stderr)

    def terminate_process(self, proc: subprocess.Popen[bytes]) -> None:
        with self.process_lock:
            if proc.poll() is not None:
                return
            try:
                proc.terminate()
            except PermissionError:
                self.close_process_pipes(proc)
                return
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except PermissionError:
                    self.close_process_pipes(proc)
                    return
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass

    def samples(self) -> Iterable[MetricSample]:
        ok, error = refresh_sudo_credentials(prompt=False)
        if self.stop_event.is_set():
            return
        if not ok:
            yield MetricSample(warning=f"sudo credential unavailable for powermetrics: {error}")
            return
        if self.include_temperatures:
            self.temperature_cache.refresh_async()
        proc = subprocess.Popen(
            self.command(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=system_environment(),
        )
        with self.process_lock:
            self.proc = proc
        if self.stop_event.is_set():
            self.terminate_process(proc)
            return
        self.stderr_thread = threading.Thread(target=self.drain_stderr, daemon=True)
        self.stderr_thread.start()
        assert self.proc.stdout is not None
        buffer = b""
        while not self.stop_event.is_set():
            try:
                chunk = self.proc.stdout.read(4096)
            except (OSError, ValueError):
                if self.stop_event.is_set():
                    break
                raise
            if not chunk:
                break
            buffer += chunk
            while b"\0" in buffer and not self.stop_event.is_set():
                raw, buffer = buffer.split(b"\0", 1)
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = plistlib.loads(raw)
                    if isinstance(obj, dict):
                        sample = sample_from_plist(obj, interval_s=self.interval_ms / 1000.0)
                        if self.include_temperatures and powermetrics_sample_is_usable(sample) and (
                            not is_intel_sample(sample)
                            or sample.soc_temp_c is None
                            or sample.temp_max_c is None
                        ):
                            apply_hid_temperatures(sample, self.temperature_cache)
                        elif self.include_temperatures and powermetrics_sample_is_usable(sample):
                            apply_indexed_fans(sample, self.temperature_cache)
                        if self.include_temperatures and powermetrics_sample_is_usable(sample):
                            apply_storage_health(sample)
                        if self.stop_event.is_set():
                            return
                        yield sample
                except Exception as exc:
                    if self.stop_event.is_set():
                        return
                    yield MetricSample(warning=f"plist parse failed: {exc}")
        if not self.stop_event.is_set():
            with self.process_lock:
                if self.stop_event.is_set():
                    return
                return_code = self.proc.poll() if self.proc is not None else None
            detail = "\n".join(self.stderr_chunks) if self.stderr_chunks else f"powermetrics stream ended (exit {return_code})"
            yield MetricSample(warning=detail)

    def stop(self) -> None:
        self.stop_event.set()
        if self.proc:
            self.terminate_process(self.proc)
        if self.stderr_thread and self.stderr_thread.is_alive():
            self.stderr_thread.join(timeout=0.2)


def mock_activity(t: float, channel: int = 0) -> float:
    """Deterministic demo tasks with unequal durations, jitter and short bursts.

    All mock readers use the same monotonic time. Explicit times also allow
    repeatable previews without changing the process-wide random generator.
    """
    durations = (9, 17, 6, 23, 11, 14, 5, 19)
    cycle, position = divmod(t + channel * 11, sum(durations))
    phase = int(cycle) * len(durations)
    for duration in durations:
        if position < duration:
            break
        position -= duration
        phase += 1

    def level(index: int) -> float:
        rng = random.Random(27183 + channel * 100003 + index * 101)
        return rng.uniform(0.025, 0.10) if rng.random() < 0.35 else rng.uniform(0.25, 0.90)

    blend = min(1.0, position / 1.8)
    activity = level(phase - 1) * (1.0 - blend) + level(phase) * blend
    noise = random.Random(1979 + channel * 100003 + math.floor(t * 2) * 131)
    activity += noise.uniform(-0.025, 0.025)
    if noise.random() < 0.04:
        activity += noise.uniform(0.05, 0.17)
    return clamp(activity, 0.01, 0.98)


def mock_power_components(t: float) -> tuple[float, float, float]:
    return (650 + 6500 * mock_activity(t), 70 + 4200 * mock_activity(t, 1),
            10 + 600 * max(0.0, mock_activity(t, 2) - 0.55))


def mock_metric_sample(t: float) -> MetricSample:
    cpu, gpu, ane = (mock_activity(t, channel) for channel in range(3))
    p_freq, e_freq = 1200 + cpu * 2600, 800 + cpu * 1400
    cores = [CoreMetric(f"P{idx}", clamp(cpu * 100 + 15 * (mock_activity(t, idx + 4) - 0.5), 0, 100), p_freq)
             for idx in range(6, 10)]
    cores += [CoreMetric(f"E{idx}", clamp(3 + cpu * 45 + 8 * (mock_activity(t, idx + 14) - 0.5), 0, 100), e_freq)
              for idx in range(6)]
    # A weighted recent workload gives synthetic temperatures thermal lag.
    # These values never enter the real sensor readers or hardware maps.
    lag_cpu, lag_gpu = (sum(weight * mock_activity(t - delay, channel)
                           for delay, weight in ((0, 0.06), (3, 0.18), (8, 0.31), (15, 0.45)))
                        for channel in range(2))
    cpu_temp, gpu_temp = 38 + 36 * lag_cpu, 34 + 32 * lag_gpu
    cpu_max, gpu_max = cpu_temp + 3.5, gpu_temp + 2.3
    cpu_power, gpu_power, ane_power = mock_power_components(t)
    return MetricSample(
        telemetry_source="mock", cpu_usage_source="mock", temperature_source="mock",
        cpu_power_mw=cpu_power, gpu_power_mw=gpu_power, ane_power_mw=ane_power,
        soc_power_mw=cpu_power + gpu_power + ane_power,
        cpu_usage_pct=sum(core.usage_pct for core in cores) / len(cores),
        p_usage_pct=sum(core.usage_pct for core in cores[:4]) / 4,
        e_usage_pct=sum(core.usage_pct for core in cores[4:]) / 6,
        gpu_usage_pct=gpu * 100, ane_usage_pct=max(0.0, ane - 0.55) * 12,
        p_freq_mhz=p_freq, e_freq_mhz=e_freq, gpu_freq_mhz=250 + gpu * 1050,
        cpu_temp_avg_c=cpu_temp, cpu_temp_max_c=cpu_max, cpu_temp_max_label="P8",
        gpu_temp_avg_c=gpu_temp, gpu_temp_max_c=gpu_max,
        soc_temp_c=cpu_temp, temp_max_c=max(cpu_max, gpu_max),
        temp_max_source="CPU@P8" if cpu_max >= gpu_max else "GPU",
        pmu_temp_avg_c=30 + 4 * lag_cpu, power_supply_temp_c=33 + 2 * lag_gpu,
        airport_temp_c=32 + lag_cpu, trackpad_temp_c=27 + lag_cpu,
        trackpad_actuator_temp_c=26 + lag_cpu,
        ssd_temp_c=32 + 3 * lag_cpu,
        ssd=SSDStats(model="Demo internal NVMe", serial_number="DEMO", temperature_c=32 + 3 * lag_cpu,
                     critical_warning=0, available_spare_pct=100, spare_threshold_pct=10, percentage_used=2,
                     data_units_read=31250000, data_units_written=15625000, power_on_hours=2400,
                     unsafe_shutdowns=3, media_errors=0, power_cycles=320, error_log_entries=0, sampled_at=t),
        cores=cores, thermal_pressure="Nominal", throttled=False,
        memory_bandwidth_gbps={"CPU": 2 + 26 * cpu, "GPU": 1 + 26 * gpu,
                               "ANE": 0.2 + 3 * ane, "DRAM": 6 + 26 * cpu + 26 * gpu + 3 * ane},
        raw_keys=42,
    )


class MockStream:
    def __init__(self, interval_ms: int) -> None:
        self.interval_ms = interval_ms
        self.stop_event = threading.Event()
        self.t = 0.0

    def samples(self) -> Iterable[MetricSample]:
        while not self.stop_event.is_set():
            self.t = time.monotonic()
            yield mock_metric_sample(self.t)
            time.sleep(self.interval_ms / 1000.0)

    def stop(self) -> None:
        self.stop_event.set()


def mock_memory_stats(t: float) -> MemoryStats:
    total = 24 * 1024**3
    activity = mock_activity(t - 9)
    pressure_pct = 18.0 + 18.0 * activity
    active = int(total * (0.26 + 0.16 * activity))
    wired = int(total * 0.11)
    compressed = int(total * (0.05 + 0.03 * activity))
    cached = int(total * 0.24)
    free = max(0, total - active - wired - compressed - cached)
    return MemoryStats(
        total_bytes=total,
        available_bytes=free + cached,
        cached_bytes=cached,
        free_bytes=free,
        file_backed_bytes=cached,
        speculative_bytes=0,
        active_bytes=active,
        wired_bytes=wired,
        compressed_bytes=compressed,
        swap_total_bytes=2 * 1024**3,
        swap_used_bytes=0,
        swap_free_bytes=2 * 1024**3,
        system_free_pct=100.0 - pressure_pct,
        pressure_level=1,
    )


def mock_battery_stats(t: float) -> BatteryStats:
    return BatteryStats(
        power_mw=mock_input_power(t) * 1000 - sum(mock_power_components(t)) - 4200,
        temperature_c=29.5 + 1.5 * mock_activity(t - 12, 4),
        charge_pct=64.0,
        health_pct=96.0,
        cycle_count=31,
        time_remaining_min=72,
        charging=True,
        external_connected=True,
        design_capacity=4382,
        max_capacity=4208,
        raw_max_capacity=4208,
    )


def mock_input_power(t: float) -> float:
    return 30.5 + 2.0 * mock_activity(t, 4)


def mock_usb_c_stats(t: float) -> UsbCStats:
    power = mock_input_power(t)
    port = UsbCPortStats(
        label="MagSafe",
        connected=True,
        role="sink",
        voltage_v=19.7,
        current_a=power / 19.7,
        power_w=power,
        max_power_w=35.0,
        pdo_labels=["5V 3A", "9V 3A", "15V 2.3A", "20V 1.7A"],
    )
    return UsbCStats(
        ports=[
            UsbCPortStats(
                label="USB-C 1",
                connected=True,
                role="source/data",
                cable_query_supported=True,
                active_transports=["CC", "USB3"],
                data_link_speed_bps=10_000_000_000,
                cable_info=CableInfo(
                    cable_type="passive",
                    current_label="5 A",
                    max_voltage_v=50.0,
                    max_power_w=240.0,
                    speed_label="USB4 Gen 3",
                    vendor_id=0x05AC,
                    product_id=0x1234,
                    pd_revision="PD 3.0",
                ),
            ),
            UsbCPortStats(label="USB-C 2", cable_query_supported=True),
            port,
        ],
        active_index=2,
        external_connected=True,
        charging=True,
        system_voltage_v=19.7,
        system_current_a=power / 19.7,
        system_power_w=power,
        adapter_voltage_v=20.0,
        adapter_current_a=1.7,
        adapter_contract_power_w=34.0,
        adapter_power_w=35.0,
        adapter_name="Demo MagSafe Power Adapter",
        input_kind="magsafe",
        sampled_at=time.monotonic(),
        diagnostics=port_diagnostics([
            ("USB-C 1", {"ConnectionActive": True, "LDCM_LiquidDetected": False, "LDCM_StateDescription": "Idle", "LDCM_MeasurementStatusDescription": "No Error", "Plug Event Count": 4}),
            ("USB-C 2", {"ConnectionActive": False, "LDCM_LiquidDetected": False, "LDCM_StateDescription": "Idle", "LDCM_MeasurementStatusDescription": "No Error", "Plug Event Count": 1}),
        ], [{"PortControllerAttachCount": 4, "PortControllerDetachCount": 3, "PortControllerHardResetCount": 0, "PortControllerVdoFailCount": 0}]),
    )


def mock_memory_bandwidth(t: float) -> MemoryBandwidthStats:
    total = mock_metric_sample(t).memory_bandwidth_gbps["DRAM"] * 1e9
    read = total * (0.65 + 0.15 * mock_activity(t, 4))
    return MemoryBandwidthStats(read, total - read, t, "generated mock")


def mock_io_stats(t: float) -> IoStats:
    return IoStats(
        disk_read_bps=40_000 + 8_000_000 * mock_activity(t, 3) ** 5,
        disk_write_bps=200_000 + 14_000_000 * mock_activity(t - 2, 3) ** 4,
        net_in_bps=80_000 + 3_000_000 * mock_activity(t, 4) ** 4,
        net_out_bps=35_000 + 800_000 * mock_activity(t, 5) ** 5,
    )


def mock_processes(t: float) -> list[ProcessInfo]:
    names = ("python3", "WindowServer", "Safari", "kernel_task", "llama-runner")
    sample = mock_metric_sample(t)
    weights = (0.45, 0.10, 0.10, 0.07, 0.28)
    processes: list[ProcessInfo] = []
    for idx, name in enumerate(names, start=1):
        cpu = sample.cpu_usage_pct * len(sample.cores) * weights[idx - 1]
        rss_kib = int((160 + idx * 120 + 250 * mock_activity(t - 9, idx + 5)) * 1024)
        processes.append(
            ProcessInfo(
                pid=1000 + idx,
                cpu_pct=cpu,
                mem_pct=rss_kib / (24 * 1024**2) * 100,
                rss_kib=rss_kib,
                memory_bytes=rss_kib * 1024,
                memory_pct=rss_kib / (24 * 1024**2) * 100,
                command=name,
                ppid=1,
                etime=f"0{idx}:2{idx}",
                full_command=f"/usr/bin/{name}",
                user="demo",
                gpu_pct=sample.gpu_usage_pct * weights[idx - 1],
                cpu_power_mw=sample.cpu_power_mw * weights[idx - 1],
            )
        )
    return processes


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
            cpu_usage = sample.cpu_usage_pct
            if cpu_usage is None and sample.p_usage_pct is not None and sample.e_usage_pct is not None:
                cpu_usage = (sample.p_usage_pct + sample.e_usage_pct) / 2.0
            self.add_cpu_usage(cpu_usage, timestamp)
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


def selected_power_history(history: History, mode: str) -> deque:
    if mode == "soc":
        return history.soc_power
    if mode == "gpu":
        return history.gpu_power
    if mode == "ane":
        return history.ane_power
    return history.cpu_power


def selected_power_value(sample: MetricSample, mode: str) -> float | None:
    if mode == "soc":
        return effective_total_power_mw(sample)
    if mode == "gpu":
        return sample.gpu_power_mw
    if mode == "ane":
        return sample.ane_power_mw
    return sample.cpu_power_mw


def is_intel_sample(sample: MetricSample | None = None) -> bool:
    if sample is not None and sample.telemetry_source is not None:
        return sample.telemetry_source == "intel"
    return HOST_MACHINE in {"x86_64", "amd64"}


def total_power_label(sample: MetricSample | None = None) -> str:
    return "Package" if is_intel_sample(sample) else "SoC"


def selected_power_label(mode: str, sample: MetricSample | None = None) -> str:
    return {"soc": total_power_label(sample), "cpu": "CPU", "gpu": "GPU", "ane": "ANE/NPU"}.get(mode, "CPU")


def finite_tail(values: Iterable[float | None], count: int | None = None) -> list[float]:
    raw = list(values)
    if count is not None:
        raw = raw[-max(1, count):]
    return [float(value) for value in raw if value is not None and math.isfinite(float(value))]


def avg_power(values: Iterable[float | None], count: int) -> float | None:
    present = finite_tail(values, count)
    if not present:
        return None
    return sum(present) / len(present)


def avg_power_window(
    history: History,
    values: Iterable[float | None],
    window_s: float = 30.0,
    now: float | None = None,
) -> float | None:
    current = time.monotonic() if now is None else now
    cutoff = max(history.power_window_start, current - max(0.0, window_s))
    present = [
        float(value)
        for timestamp, value in zip(history.power_times, values)
        if timestamp >= cutoff and value is not None and math.isfinite(float(value))
    ]
    return sum(present) / len(present) if present else None


def peak_power(values: Iterable[float | None]) -> float | None:
    present = finite_tail(values)
    if not present:
        return None
    return max(present)


def power_history_for_row(history: History, mode: str) -> deque:
    if mode == "ram":
        return history.ram_power
    return selected_power_history(history, mode)


def power_row_supported(sample: MetricSample, history: History, mode: str) -> bool:
    value = sample.ram_power_mw if mode == "ram" else selected_power_value(sample, mode)
    if value is not None:
        return True
    return any(value is not None for value in power_history_for_row(history, mode))


def supported_power_modes(sample: MetricSample, history: History) -> tuple[str, ...]:
    return tuple(mode for mode in POWER_MODES if power_row_supported(sample, history, mode))


def power_graph_live_label(sample: MetricSample, history: History) -> str:
    parts: list[str] = []
    for mode in supported_power_modes(sample, history):
        label = selected_power_label(mode, sample)
        parts.append(f"{label} {fmt_power(selected_power_value(sample, mode))}")
    return "  ".join(parts)


def battery_supported(battery: BatteryStats) -> bool:
    return any_present(
        battery.power_mw,
        battery.temperature_c,
        battery.charge_pct,
        battery.health_pct,
        battery.cycle_count,
        battery.time_remaining_min,
        battery.charging,
        battery.external_connected,
        battery.design_capacity,
        battery.max_capacity,
        battery.raw_max_capacity,
    )


def usb_c_supported(usb_c: UsbCStats) -> bool:
    # Data-only XHCI ports do not establish a charge-input capability.
    return any(port.charge_query_supported for port in usb_c.ports) or any_present(
        usb_c.active_index,
        usb_c.system_voltage_v,
        usb_c.system_current_a,
        usb_c.system_power_w,
        usb_c.adapter_voltage_v,
        usb_c.adapter_current_a,
        usb_c.adapter_contract_power_w,
        usb_c.adapter_power_w,
    ) or bool(usb_c.adapter_name or usb_c.input_kind)


def charge_input_label(usb_c: UsbCStats) -> str:
    if usb_c.input_kind == "magsafe":
        return "MagSafe"
    if usb_c.input_kind == "ac":
        return "AC Input"
    return "USB-C"


def charge_input_active(usb_c: UsbCStats) -> bool:
    if usb_c.external_connected is False:
        return False
    active = usb_c.active_port
    if active and active.connected:
        return True
    return usb_c.external_connected is True and bool(usb_c.input_kind)


def charge_input_readings(usb_c: UsbCStats) -> dict[str, tuple[float | None, str]]:
    """Choose the displayed value and provenance together for each input field."""
    missing = (None, "unavailable")
    if not charge_input_active(usb_c):
        return dict.fromkeys(("voltage", "current", "power", "adapter_rating"), missing)
    port = usb_c.active_port

    def choose(measured: float | None, adapter: float | None, pd: float | None) -> tuple[float | None, str]:
        return next(((value, source) for value, source in (
            (measured, "measured"), (adapter, "adapter_details"), (pd, "pd_contract"),
        ) if value is not None), missing)

    return {
        "voltage": choose(usb_c.system_voltage_v, usb_c.adapter_voltage_v, port.voltage_v if port else None),
        "current": choose(usb_c.system_current_a, usb_c.adapter_current_a, port.current_a if port else None),
        "power": choose(usb_c.system_power_w, usb_c.adapter_contract_power_w, port.power_w if port else None),
        "adapter_rating": (usb_c.adapter_power_w, "adapter_rating") if usb_c.adapter_power_w is not None else missing,
    }


def cable_panel_supported(usb_c: UsbCStats) -> bool:
    return any(port.cable_query_supported or port.data_link_query_supported for port in usb_c.ports)


def connected_cable_ports(usb_c: UsbCStats) -> list[UsbCPortStats]:
    candidates = [port for port in usb_c.ports if (port.cable_query_supported or port.data_link_query_supported) and port.connected]
    # Do not follow an ambiguous physical label or depend on registry order.
    counts: dict[str, int] = {}
    for port in candidates:
        counts[port.label] = counts.get(port.label, 0) + 1
    return sorted((port for port in candidates if counts[port.label] == 1), key=lambda port: port.label)


def selected_cable_port(usb_c: UsbCStats, selected_label: str | None = None) -> UsbCPortStats | None:
    if selected_label is not None:
        selected = next((port for port in connected_cable_ports(usb_c) if port.label == selected_label), None)
        if selected is not None:
            return selected
    candidates = [port for port in usb_c.ports if port.cable_query_supported or port.data_link_query_supported]
    if not candidates:
        return None
    active = usb_c.active_port
    if active is not None and active in candidates and active.connected:
        return active
    return (
        next((port for port in candidates if port.connected and port.cable_info is not None), None)
        or next((port for port in candidates if port.connected), None)
        or candidates[0]
    )


def cycle_cable_port(usb_c: UsbCStats, selected_label: str | None, step: int) -> str | None:
    candidates = connected_cable_ports(usb_c)
    current = selected_cable_port(usb_c, selected_label)
    if not candidates or current not in candidates:
        return None
    index = candidates.index(current)
    return candidates[cycle_index(index, step, len(candidates))].label


def cable_navigation_visible(
    layout: DashboardLayout, layout_name: str, active_charge_panel: str,
    usb_c: UsbCStats, terminal_width: int,
) -> bool:
    if len(connected_cable_ports(usb_c)) < 2:
        return False
    if layout_name == "focus":
        main = layout.slot("main")
        if main is not None:
            return bool(main.rect.h >= 5 and (terminal_width >= 150 or active_charge_panel == "cable"))
    return any(
        (placement.panel_id == "cable" or placement.panel_id == "charge" and active_charge_panel == "cable")
        and placement.rect.h >= 5 and placement.rect.w >= 28
        for placement in layout.panels
    )


NAVIGATION_LABELS = {"process": "Processes", "cable": "Cable", "diagnostics": "Ports"}


def dashboard_navigation_targets(
    layout: DashboardLayout, layout_name: str, active_charge_panel: str,
    usb_c: UsbCStats, processes: list[ProcessInfo], terminal_width: int, *, sample_ready: bool = True,
) -> tuple[str, ...]:
    targets = []
    if sample_ready and any(p.panel_id == "process" and process_table_fits(p.rect, processes) for p in layout.panels):
        targets.append("process")
    if sample_ready and cable_navigation_visible(layout, layout_name, active_charge_panel, usb_c, terminal_width):
        targets.append("cable")
    diagnostic = layout.slot("diagnostics")
    if active_charge_panel == "diagnostics" and diagnostic is not None and diagnostic.rect.h >= 5 and diagnostic.rect.w >= 30:
        targets.append("diagnostics")
    return tuple(targets)


def effective_navigation_focus(requested: str | None, targets: tuple[str, ...]) -> str | None:
    if requested in targets:
        return requested
    return "process" if "process" in targets else targets[0] if targets else None


def navigation_border_attr(colors: dict[str, int], target: str) -> int:
    if len(colors.get("navigation_targets", ())) > 1 and colors.get("navigation_focus") == target:
        return colors.get("selection", colors["accent"]) & ~(curses.A_BOLD | curses.A_REVERSE | curses.A_UNDERLINE)
    return colors["accent"]


def draw_navigation_hint(
    win: curses.window, rect: Rect, target: str, colors: dict[str, int], *, occupied: int = 0,
) -> None:
    targets = colors.get("navigation_targets", ())
    if len(targets) < 2 or colors.get("navigation_focus") != target or target not in targets:
        return
    next_target = targets[(targets.index(target) + 1) % len(targets)]
    for hint in (f" Tab › {NAVIGATION_LABELS[next_target]} ", " Tab "):
        xx = rect.x + rect.w - len(hint) - 2
        if rect.h >= 3 and xx >= rect.x + 2 + occupied + bool(occupied):
            safe_addstr(win, rect.y + rect.h - 1, xx, hint, colors["muted"])
            return


PORT_DIAGNOSTIC_PLACEMENTS = ("off", "focus", "cycle", "both")


def focus_diagnostics_enabled(args: argparse.Namespace) -> bool:
    # Old settings had one switch for both placements. Missing focus preference
    # keeps that exact behavior; new saves persist the two choices separately.
    return bool(getattr(args, "diagnostics_in_focus", getattr(args, "diagnostics_in_cycle", True)))


def diagnostics_placement(args: argparse.Namespace) -> str:
    in_cycle = bool(getattr(args, "diagnostics_in_cycle", True))
    in_focus = focus_diagnostics_enabled(args)
    return "both" if in_cycle and in_focus else "cycle" if in_cycle else "focus" if in_focus else "off"


def charge_panel_modes(diagnostics_in_cycle: bool = True) -> tuple[str, ...]:
    return tuple(mode for mode in CHARGE_PANEL_MODES if diagnostics_in_cycle or mode != "diagnostics")


def cycle_charge_panel(current: str, delta: int, diagnostics_in_cycle: bool = True) -> str:
    modes = charge_panel_modes(diagnostics_in_cycle)
    if current == "diagnostics" and not diagnostics_in_cycle:
        # Explicit menu access remains possible outside the ordinary b cycle.
        return modes[0] if delta >= 0 else modes[-1]
    return cycle_value(modes, current, delta)


def effective_charge_panel(requested: str, battery: BatteryStats, usb_c: UsbCStats) -> str:
    if requested in {"battery", "usb"} and not battery_supported(battery) and not usb_c_supported(usb_c) and cable_panel_supported(usb_c):
        return "cable"
    if requested == "battery" and not battery_supported(battery) and usb_c_supported(usb_c):
        return "usb"
    if requested == "usb" and not usb_c_supported(usb_c) and battery_supported(battery):
        return "battery"
    if requested == "cable" and not cable_panel_supported(usb_c):
        if usb_c_supported(usb_c):
            return "usb"
        if battery_supported(battery):
            return "battery"
    return requested if requested in CHARGE_PANEL_MODES else "battery"


def next_charge_panel(current: str, delta: int, battery: BatteryStats, usb_c: UsbCStats, diagnostics_in_cycle: bool = True) -> str:
    """Skip requested modes that resolve to the very same visible card."""
    visible = effective_charge_panel(current, battery, usb_c)
    candidate = current
    for _ in charge_panel_modes(diagnostics_in_cycle):
        candidate = cycle_charge_panel(candidate, delta, diagnostics_in_cycle)
        if effective_charge_panel(candidate, battery, usb_c) != visible:
            return candidate
    return current


def keep_last_nonzero_frequencies(sample: MetricSample, cache: dict[str, float]) -> None:
    for attr in ("p_freq_mhz", "e_freq_mhz", "gpu_freq_mhz"):
        value = getattr(sample, attr)
        if value is None or not math.isfinite(value) or value < 0:
            # Missing/invalid data is distinct from a reported idle 0 Hz.
            cache.pop(attr, None)
            setattr(sample, attr, None)
        elif value > 0:
            cache[attr] = value
        elif attr in cache:
            setattr(sample, attr, cache[attr])


def metric_sample_has_telemetry(sample: MetricSample) -> bool:
    numeric_values = (
        sample.cpu_power_mw,
        sample.gpu_power_mw,
        sample.ane_power_mw,
        sample.ram_power_mw,
        sample.media_power_mw,
        sample.soc_power_mw,
        sample.battery_power_mw,
        sample.p_usage_pct,
        sample.e_usage_pct,
        sample.cpu_usage_pct,
        sample.gpu_usage_pct,
        sample.ane_usage_pct,
        sample.media_usage_pct,
        sample.p_freq_mhz,
        sample.e_freq_mhz,
        sample.gpu_freq_mhz,
        sample.cpu_temp_avg_c,
        sample.cpu_temp_max_c,
        sample.gpu_temp_avg_c,
        sample.gpu_temp_max_c,
        sample.pmu_temp_avg_c,
        sample.pmu_temp_max_c,
        sample.airport_temp_c,
        sample.power_supply_temp_c,
        sample.trackpad_temp_c,
        sample.trackpad_actuator_temp_c,
        sample.gpu_die_temp_c,
        sample.cpu_peci_temp_c,
        sample.cpu_proximity_temp_c,
        sample.memory_proximity_temp_c,
        sample.pch_die_temp_c,
        sample.ssd_temp_c,
        sample.soc_temp_c,
        sample.temp_max_c,
        sample.fan_rpm,
    )
    return (
        any_present(*numeric_values)
        or bool(sample.cores)
        or bool(sample.memory_bandwidth_gbps)
        or bool(sample.fan_rpms)
        or bool(sample.raw_smc_temperatures_c)
        or sample.thermal_pressure is not None
        or sample.throttled is not None
        or bool(sample.throttle_reasons)
        or bool(sample.performance_limit_reasons)
    )


def powermetrics_sample_is_usable(sample: MetricSample) -> bool:
    return sample.warning != INVALID_SAMPLE_WARNING and metric_sample_has_telemetry(sample)



def safe_addstr(win: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
    try:
        encoding = getattr(win, "encoding", None) or getattr(sys.stdout, "encoding", None)
        text = encoding_safe_text(text, encoding)
        max_y, max_x = win.getmaxyx()
        if y < 0 or y >= max_y or x >= max_x:
            return
        if x < 0:
            text = text[-x:]
            x = 0
        text = clip_terminal_cells(text, max(0, max_x - x - 1))
        if text:
            win.addstr(y, x, text, attr)
    except (curses.error, UnicodeError):
        pass


def sanitize_terminal_text(value: Any) -> str:
    return "".join(
        char if unicodedata.category(char) not in {"Cc", "Cf", "Zl", "Zp"} else "?"
        for char in str(value)
    )


def terminal_cell_groups(text: str) -> Iterable[tuple[str, int]]:
    """Yield base characters with their accents and selectors as a unit."""
    index = 0
    while index < len(text):
        char = text[index]
        if unicodedata.combining(char) or unicodedata.category(char) in {"Mn", "Me"}:
            index += 1
            continue
        end = index + 1
        while end < len(text) and (unicodedata.combining(text[end]) or unicodedata.category(text[end]) in {"Mn", "Me"}):
            end += 1
        group = text[index:end]
        width = 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
        # VS16 and keycaps can widen a narrow base in the terminal, even
        # when ncurses itself still accounts for only the base's one cell.
        if "\ufe0f" in group or "\u20e3" in group:
            width = max(width, 2)
        yield group, width
        index = end


def clip_terminal_cells(text: str, max_cells: int, *, pad: bool = False) -> str:
    """Clip encoding-safe text, retaining accents and whole emoji selectors."""
    if max_cells <= 0:
        return ""
    if text.isascii():
        return text[:max_cells].ljust(max_cells) if pad else text[:max_cells]
    output = []
    used = 0
    for group, width in terminal_cell_groups(text):
        if used + width > max_cells:
            break
        output.append(group)
        used += width
    return "".join(output) + (" " * (max_cells - used) if pad else "")


def wrap_terminal_cells(value: str, max_cells: int) -> list[str]:
    lines = []
    current = []
    used = 0
    for group, width in terminal_cell_groups(sanitize_terminal_text(value)):
        if used + width > max_cells and current:
            lines.append("".join(current))
            current, used = [], 0
        current.append(group)
        used += width
    lines.append("".join(current))
    return lines


def terminal_text_tail(win: curses.window, value: str, max_cells: int) -> str:
    """Keep the input cursor visible without splitting terminal cell groups."""
    encoding = getattr(win, "encoding", None) or getattr(sys.stdout, "encoding", None)
    groups = list(terminal_cell_groups(encoding_safe_text(value, encoding)))
    tail = []
    used = 0
    for group, cells in reversed(groups):
        if used + cells > max_cells:
            break
        tail.append(group)
        used += cells
    return "".join(reversed(tail))


def update_text_input(text: str, key: int, decoder: Any, limit: int) -> str:
    """Bound printable UTF-8 input; leave Enter/Esc actions with the caller."""
    if key in (curses.KEY_BACKSPACE, 8, 127):
        decoder.reset()
        return text[:-1]
    if 32 <= key <= 255:
        addition = decoder.decode(bytes((key,)))
        return (text + "".join(char for char in addition if char.isprintable()))[:limit]
    if key != -1:
        decoder.reset()
    return text


def fit_terminal_text(win: curses.window, value: Any, max_cells: int, *, pad: bool = False) -> str:
    encoding = getattr(win, "encoding", None) or getattr(sys.stdout, "encoding", None)
    return clip_terminal_cells(encoding_safe_text(value, encoding), max_cells, pad=pad)


def encoding_safe_text(value: Any, encoding: str | None) -> str:
    text = sanitize_terminal_text(value)
    if not encoding:
        return text
    try:
        text.encode(encoding)
        return text
    except (LookupError, UnicodeEncodeError):
        ascii_fallback = (
            text.replace("°C", " C")
            .replace("°", "")
            .replace("·", "-")
            .replace("–", "-")
            .replace("—", "-")
            .replace("›", ">")
            .replace("‹", "<")
            .replace("←", "<").replace("→", ">")
            .replace("↑", "^").replace("↓", "v")
        )
        try:
            return ascii_fallback.encode(encoding, errors="replace").decode(encoding)
        except LookupError:
            return ascii_fallback.encode("ascii", errors="replace").decode("ascii")


def print_console(value: Any = "", *, file: Any = None) -> None:
    stream = sys.stdout if file is None else file
    print(encoding_safe_text(value, getattr(stream, "encoding", None)), file=stream)


def draw_unicode_box_border(win: curses.window, y: int, x: int, h: int, w: int, attr: int) -> bool:
    encoding = getattr(win, "encoding", None)
    if isinstance(encoding, str):
        try:
            "".join(ROUNDED_BOX_GLYPHS).encode(encoding)
        except (LookupError, UnicodeError):
            return False
    try:
        win.attron(attr)
        win.addstr(y, x, f"╭{'─' * (w - 2)}╮", attr)
        for row in range(y + 1, y + h - 1):
            win.addstr(row, x, "│", attr)
            win.addstr(row, x + w - 1, "│", attr)
        win.addstr(y + h - 1, x, f"╰{'─' * (w - 2)}╯", attr)
        win.attroff(attr)
    except (curses.error, UnicodeError):
        try:
            win.attroff(attr)
        except curses.error:
            pass
        return False
    return True


def draw_acs_box_border(win: curses.window, y: int, x: int, h: int, w: int, attr: int) -> None:
    try:
        win.attron(attr)
        win.hline(y, x + 1, curses.ACS_HLINE, w - 2)
        win.hline(y + h - 1, x + 1, curses.ACS_HLINE, w - 2)
        win.vline(y + 1, x, curses.ACS_VLINE, h - 2)
        win.vline(y + 1, x + w - 1, curses.ACS_VLINE, h - 2)
        win.addch(y, x, curses.ACS_ULCORNER)
        win.addch(y, x + w - 1, curses.ACS_URCORNER)
        win.addch(y + h - 1, x, curses.ACS_LLCORNER)
        win.addch(y + h - 1, x + w - 1, curses.ACS_LRCORNER)
        win.attroff(attr)
    except curses.error:
        pass


def draw_box(win: curses.window, y: int, x: int, h: int, w: int, title: str, attr: int, *, rounded: bool = True) -> None:
    if h < 3 or w < 8:
        return
    if not rounded or not draw_unicode_box_border(win, y, x, h, w, attr):
        draw_acs_box_border(win, y, x, h, w, attr)
    safe_addstr(win, y, x + 2, fit_terminal_text(win, f" {title} ", w - 4), attr)


def draw_hotkey_text(
    win: curses.window,
    y: int,
    x: int,
    text: str,
    hotkey: str,
    base_attr: int,
    hotkey_attr: int,
) -> int:
    idx = text.lower().find(hotkey.lower())
    if idx < 0:
        safe_addstr(win, y, x, text, base_attr)
        return x + len(text)
    safe_addstr(win, y, x, text[:idx], base_attr)
    safe_addstr(win, y, x + idx, text[idx : idx + 1], hotkey_attr)
    safe_addstr(win, y, x + idx + 1, text[idx + 1 :], base_attr)
    return x + len(text)


def selected_text_attr(colors: dict[str, int]) -> int:
    """Use one theme-aware focus role; warnings keep their separate meaning."""
    return colors.get("selection", colors.get("good", colors["fg"])) | curses.A_BOLD


def draw_label_hotkey(
    win: curses.window,
    y: int,
    x: int,
    text: str,
    hotkey: str,
    colors: dict[str, int],
    *,
    selected: bool = False,
) -> int:
    if selected:
        attr = selected_text_attr(colors)
        safe_addstr(win, y, x, text, attr)
        return x + len(text)
    base_attr = colors["muted"]
    key_attr = colors["warn"] | curses.A_BOLD
    return draw_hotkey_text(win, y, x, text, hotkey, base_attr, key_attr)


def draw_box_hotkey_title(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    title: str,
    attr: int,
    colors: dict[str, int],
    hotkey: str,
) -> None:
    draw_box(win, y, x, h, w, title, attr, rounded=colors.get("rounded_borders", True))
    draw_hotkey_text(win, y, x + 3, title, hotkey, attr, colors["warn"] | curses.A_BOLD)


def fill_rect(win: curses.window, y: int, x: int, h: int, w: int, attr: int = 0) -> None:
    for row in range(max(0, h)):
        safe_addstr(win, y + row, x, " " * max(0, w), attr)


def draw_logo(win: curses.window, y: int, x: int, w: int, colors: dict[str, int]) -> int:
    if w < LOGO_WIDTH + 2:
        safe_addstr(win, y, x + max(0, (w - len(APP_NAME)) // 2), APP_NAME, colors["accent"] | curses.A_BOLD)
        return 1
    left_attr = colors["accent"] | curses.A_BOLD
    right_attr = colors["muted"] | curses.A_BOLD
    for idx, line in enumerate(LOGO_LINES):
        xx = x + max(0, (w - len(line)) // 2)
        safe_addstr(win, y + idx, xx, line[:LOGO_SPLIT], left_attr)
        safe_addstr(win, y + idx, xx + LOGO_SPLIT, line[LOGO_SPLIT:], right_attr)
    return len(LOGO_LINES)


def draw_app_name(win: curses.window, y: int, x: int, colors: dict[str, int]) -> int:
    safe_addstr(win, y, x, APP_NAME[:2], colors["accent"] | curses.A_BOLD)
    safe_addstr(win, y, x + 2, APP_NAME[2:], colors["muted"] | curses.A_BOLD)
    return x + len(APP_NAME)


def is_nightly_version(version: str) -> bool:
    return re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-dev\.[0-9]{14}\.g[a-f0-9]{12}", version) is not None


def draw_header(win: curses.window, args: argparse.Namespace, colors: dict[str, int]) -> None:
    _, max_x = win.getmaxyx()
    x = draw_app_name(win, 0, 1, colors)
    selected = selected_text_attr(colors)
    hints = (("h resume" if getattr(args, "held_graphs", None) else "h hold", "h"),
             ("q quit", "q"), ("m menu", "m"), ("? help", "?"))
    editing = getattr(args, "process_filter_editor", None) is not None
    if editing:
        hints = (("Enter keep", ""), ("Esc undo", ""))
    hint_width = sum(len(text) for text, _ in hints) + 2 * (len(hints) - 1)
    version = VERSION
    reserved = (3 + len(interval_text(args.interval)) + len("  Theme: ") + len(args.theme)
                + len("  Layout: ") + len(args.layout) + 2 + hint_width)
    if len(version) > max_x - 2 - x - reserved:
        if is_nightly_version(version):
            version = "nightly"
        elif re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-dev\.[1-9][0-9]*", version):
            version = "dev." + version.rsplit(".", 1)[1]
        # Full build identity remains in --version/reports.
    for text, attr in (
        (f" {version}  ", colors["dim"]),
        (interval_text(args.interval), colors["accent"] | curses.A_BOLD),
        ("  Theme: ", colors["muted"]),
        (args.theme, selected),
        ("  Layout: ", colors["muted"]),
    ):
        safe_addstr(win, 0, x, text, attr)
        x += len(text)

    # Reserve the active layout before the longer descriptions of its controls.
    if max_x - 2 - hint_width - x - 2 < len(args.layout):
        hints = (("Enter", ""), ("Esc", "")) if editing else (("q", "q"), ("m", "m"), ("?", "?"))
        hint_width = sum(len(text) for text, _ in hints) + 2 * (len(hints) - 1)
    hint_x = max(1, max_x - 2 - hint_width)
    layout_text = fit_terminal_text(win, custom_layout_label(args), max(0, hint_x - x - 2))
    safe_addstr(win, 0, x, layout_text, selected)
    for text, key in hints:
        if key:
            hint_x = draw_label_hotkey(win, 0, hint_x, text, key, colors) + 2
        else:
            safe_addstr(win, 0, hint_x, text, colors["muted"])
            hint_x += len(text) + 2


def draw_hotkey_box(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    title: str,
    attr: int,
    colors: dict[str, int],
    hotkey: str,
) -> None:
    draw_box_hotkey_title(win, y, x, h, w, title, attr, colors, hotkey)


def draw_usage_sparkline(
    win: curses.window,
    y: int,
    x: int,
    w: int,
    values: Iterable[float | None],
    colors: dict[str, int],
) -> None:
    vals = recent_values(values, w * 2)
    if len(vals) < w * 2:
        vals = [None] * (w * 2 - len(vals)) + vals
    for idx in range(w):
        pair = vals[idx * 2 : idx * 2 + 2]
        mask = 0
        strongest = 0.0
        for value, dot_masks in zip(pair, (BRAILLE_LEFT_DOTS, BRAILLE_RIGHT_DOTS), strict=False):
            if value is None:
                level = 0
            else:
                strongest = max(strongest, value)
                if value >= 90:
                    level = 4
                elif value >= 60:
                    level = 3
                elif value >= 30:
                    level = 2
                elif value > 0:
                    level = 1
                else:
                    level = 0
            if level <= 0:
                mask |= dot_masks[0]
            else:
                for dot in dot_masks[:level]:
                    mask |= dot
        attr = graph_gradient_attr(
            strongest / 100.0 if strongest > 0 else None,
            colors,
            warn_at=0.60,
            bad_at=0.90,
        )
        safe_addstr(win, y, x + idx, chr(0x2800 + mask), attr)


def recent_values(values: Iterable, width: int) -> list:
    if width <= 0:
        return []
    if isinstance(values, (deque, list, tuple)):
        return list(islice(reversed(values), width))[::-1]
    return list(values)[-width:]


def tail_values(values: Iterable[float | None], width: int) -> list[float | None]:
    vals = recent_values(values, width)
    if len(vals) < width:
        vals = [None] * (width - len(vals)) + vals
    return vals


def scaled_columns(
    values: Iterable[float | None],
    width: int,
    height: int,
    max_value: float | None = None,
) -> list[int | None]:
    vals = tail_values(values, width)
    present = [value for value in vals if value is not None]
    if not present or height <= 0:
        return [None] * width
    scale = max(max_value or max(present), 1.0)
    cols: list[int | None] = []
    for value in vals:
        if value is None:
            cols.append(None)
        elif value <= 0:
            cols.append(0)
        else:
            cols.append(max(1, int(round(clamp(value, 0.0, scale) / scale * height))))
    return cols


def bar_row_spans(heights: Iterable[int | None], baseline: int, direction: int) -> list[tuple[int, int] | None]:
    spans = []
    for height in heights:
        if height is None:
            spans.append(None)
        elif height == 0:
            spans.append((baseline, baseline))
        else:
            first, last = baseline + direction, baseline + direction * height
            spans.append((min(first, last), max(first, last)))
    return spans


def draw_power_mode_legend(
    win: curses.window,
    y: int,
    center_x: int,
    upper_mode: str,
    lower_mode: str,
    modes: tuple[str, ...],
    sample: MetricSample,
    colors: dict[str, int],
) -> None:
    total_label = total_power_label(sample)
    total_upper_label = total_label if "s" in total_label.casefold() else f"S {total_label}"
    total_lower_label = total_label.casefold() if "s" in total_label.casefold() else f"s {total_label}"
    all_labels = (
        (total_upper_label, total_lower_label, "S", "s", "soc"),
        ("CPU", "cpu", "C", "c", "cpu"),
        ("GPU", "gpu", "G", "g", "gpu"),
        ("ANE", "ane", "A", "a", "ane"),
    )
    labels = tuple(label for label in all_labels if label[4] in modes)
    if not labels:
        return
    total_width = len("upper ") + sum(len(label) + 1 for label, _, _, _, _ in labels) + len("u cycle  /  lower ")
    total_width += sum(len(label) + 1 for _, label, _, _, _ in labels) + len("n cycle")
    x = max(1, center_x - total_width // 2)
    safe_addstr(win, y, x, "upper ", colors["fg"])
    x += len("upper ")
    for upper_label, _, upper_key, _, mode in labels:
        x = draw_label_hotkey(win, y, x, upper_label, upper_key, colors, selected=mode == upper_mode)
        safe_addstr(win, y, x, " ", colors["fg"])
        x += 1
    safe_addstr(win, y, x, "u cycle  /  lower ", colors["fg"])
    x += len("u cycle  /  lower ")
    for _, lower_label, _, lower_key, mode in labels:
        x = draw_label_hotkey(win, y, x, lower_label, lower_key, colors, selected=mode == lower_mode)
        safe_addstr(win, y, x, " ", colors["fg"])
        x += 1
    safe_addstr(win, y, x, "n cycle", colors["fg"])


def graph_gradient_attr(
    ratio: float | None,
    colors: dict[str, int],
    *,
    warn_at: float,
    bad_at: float,
) -> int:
    if ratio is None or ratio <= 0:
        return colors["dim"]
    normalized = clamp(ratio, 0.0, 1.0)
    gradient_index = int(round(normalized * (len(GRAPH_GRADIENT_COLORS) - 1)))
    gradient_attr = colors.get(f"graph_{gradient_index}")
    if gradient_attr is not None:
        return gradient_attr
    if normalized >= bad_at:
        return colors["bad"]
    if normalized >= warn_at:
        return colors["warn"]
    return colors["good"]


def power_graph_attr(value: float | None, scale: float, colors: dict[str, int]) -> int:
    ratio = value / scale if value is not None and value > 0 and scale > 0 else None
    return graph_gradient_attr(ratio, colors, warn_at=0.55, bad_at=0.85)


def draw_split_power_graph(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    history: History,
    sample: MetricSample,
    upper_mode: str,
    lower_mode: str,
    colors: dict[str, int],
) -> None:
    if h < 7 or w < 30:
        return
    draw_box(win, y, x, h, w, "POWER GRAPH", colors["accent"], rounded=colors.get("rounded_borders", True))
    inner_x = x + 2
    inner_w = max(1, w - 4)
    graph_y = y + 1
    graph_h = h - 2
    baseline = graph_y + graph_h // 2
    upper_h = max(1, baseline - graph_y)
    lower_h = max(1, graph_y + graph_h - baseline - 1)

    upper_values = recent_values(selected_power_history(history, upper_mode), inner_w * 2)
    lower_values = recent_values(selected_power_history(history, lower_mode), inner_w * 2)
    present = [value for value in (*upper_values, *lower_values) if value is not None]
    shared_scale = max(max(present), 1.0) if present else 1.0

    safe_addstr(win, baseline, inner_x, "─" * inner_w, colors["dim"])
    dense_w = inner_w * 2
    upper_tail = tail_values(upper_values, dense_w)
    lower_tail = tail_values(lower_values, dense_w)
    upper_cols = scaled_columns(upper_values, dense_w, upper_h, shared_scale)
    lower_cols = scaled_columns(lower_values, dense_w, lower_h, shared_scale)
    history.register_graph(Rect(graph_y, inner_x, upper_h, inner_w), selected_power_label(upper_mode, sample), upper_values, history.power_times, "power",
                           row_spans=bar_row_spans(upper_cols, baseline, -1))
    history.register_graph(Rect(baseline + 1, inner_x, lower_h, inner_w), selected_power_label(lower_mode, sample), lower_values, history.power_times, "power",
                           row_spans=bar_row_spans(lower_cols, baseline, 1))

    for col in range(inner_w):
        left_idx = col * 2
        right_idx = left_idx + 1
        pair_values = [upper_tail[left_idx], upper_tail[right_idx]]
        attr_value = max((value or 0.0) for value in pair_values)
        attr = power_graph_attr(attr_value, shared_scale, colors)
        for step in range(upper_h):
            mask = 0
            left_amount = upper_cols[left_idx]
            right_amount = upper_cols[right_idx]
            if left_amount is not None and left_amount > step:
                mask |= sum(BRAILLE_LEFT_DOTS)
            if right_amount is not None and right_amount > step:
                mask |= sum(BRAILLE_RIGHT_DOTS)
            if mask:
                safe_addstr(win, baseline - 1 - step, inner_x + col, chr(0x2800 + mask), attr)
    for col in range(inner_w):
        left_idx = col * 2
        right_idx = left_idx + 1
        pair_values = [lower_tail[left_idx], lower_tail[right_idx]]
        attr_value = max((value or 0.0) for value in pair_values)
        attr = power_graph_attr(attr_value, shared_scale, colors)
        for step in range(lower_h):
            mask = 0
            left_amount = lower_cols[left_idx]
            right_amount = lower_cols[right_idx]
            if left_amount is not None and left_amount > step:
                mask |= sum(BRAILLE_LEFT_DOTS)
            if right_amount is not None and right_amount > step:
                mask |= sum(BRAILLE_RIGHT_DOTS)
            if mask:
                safe_addstr(win, baseline + 1 + step, inner_x + col, chr(0x2800 + mask), attr)

    upper_value = selected_power_value(sample, upper_mode)
    lower_value = selected_power_value(sample, lower_mode)
    live_label = power_graph_live_label(sample, history)
    if len(live_label) < w - 18:
        safe_addstr(win, y, x + w - len(live_label) - 3, f" {live_label} ", colors["fg"])
    else:
        top_label = f"Upper {selected_power_label(upper_mode, sample)} {fmt_power(upper_value)}"
        bottom_label = f"Lower {selected_power_label(lower_mode, sample)} {fmt_power(lower_value)}"
        safe_addstr(win, y, x + w - len(top_label) - len(bottom_label) - 8, f" {top_label} ", colors["good"])
        safe_addstr(win, y, x + w - len(bottom_label) - 3, f" {bottom_label} ", colors["accent"])
    scale_label = f"scale {fmt_power(shared_scale)}"
    safe_addstr(win, y + h - 1, x + max(2, w - len(scale_label) - 3), f" {scale_label} ", colors["muted"])
    draw_power_mode_legend(win, baseline, x + w // 2, upper_mode, lower_mode, supported_power_modes(sample, history), sample, colors)


def draw_charging_graph(win: curses.window, rect: Rect, history: History, colors: dict[str, int], *, now: float | None = None) -> None:
    if rect.h < 7 or rect.w < 30:
        return
    draw_box(win, rect.y, rect.x, rect.h, rect.w, "CHARGING GRAPH", colors["accent"], rounded=colors.get("rounded_borders", True))
    points = list(history.charge_samples)
    inner_w, inner_h = rect.w - 4, rect.h - 4
    xx, yy = rect.x + 2, rect.y + 2
    latest = points[-1] if points else (0, None, None)
    age = max(0, (time.monotonic() if now is None else now) - latest[0]) if points else 0
    stale = history.charge_waiting_for_sample or not points or age > CHARGE_DATA_MAX_AGE
    input_w, battery_w = (None, None) if stale else latest[1:]
    input_heading = f"Input {fmt_watts(input_w)}"
    battery_heading = f" · Battery {fmt_watts(battery_w)} (+charge / -drain)"
    safe_addstr(win, rect.y + 1, xx, input_heading[:inner_w], colors["good"])
    safe_addstr(win, rect.y + 1, xx + min(len(input_heading), inner_w), battery_heading[:max(0, inner_w - len(input_heading))], colors["accent"])
    values = [v for _, a, b in points for v in (a, b) if v is not None]
    low, high = min([0.0, *values]), max([1.0, *values])
    pixel_h = inner_h * 4

    def row(value: float) -> int:
        return max(0, min(pixel_h - 1, round((high - value) / (high - low) * (pixel_h - 1))))

    zero_row = row(0.0) // 4
    safe_addstr(win, yy + zero_row, xx, "─" * inner_w, colors["dim"])
    start, end = (points[0][0], points[-1][0]) if points else (0, 0)
    span = max(end - start, CHARGE_POLL_INTERVAL)
    if history.hover_enabled:
        columns: list[list[GraphPoint]] = [[] for _ in range(inner_w)]
        for stamp, input_value, battery_value in points:
            column = min(inner_w * 2 - 1, round((stamp - start) / span * (inner_w * 2 - 1)))
            spans = tuple((yy + row(value) // 4, yy + row(value) // 4) if value is not None else None
                          for value in (input_value, battery_value))
            columns[column // 2].append(GraphPoint(stamp, (input_value, battery_value), stamp < history.clock_gap_at, spans))
        history.graph_regions.append(GraphRegion(Rect(yy, xx, inner_h, inner_w), ("Input", "Battery"), "watts", columns))
    # Plot only received samples at their real time positions. No interpolation
    # across source failures, no contract/rating fallback, no fabricated zeros.
    cells: dict[tuple[int, int], tuple[int, int]] = {}
    for source, color in ((1, colors["good"]), (2, colors["accent"])):
        for point in points:
            value = point[source]
            if value is None:
                continue
            column = min(inner_w * 2 - 1, round((point[0] - start) / span * (inner_w * 2 - 1)))
            pixel_row = row(value)
            dots = BRAILLE_LEFT_DOTS if column % 2 == 0 else BRAILLE_RIGHT_DOTS
            key = (pixel_row // 4, column // 2)
            old_mask, old_color = cells.get(key, (0, color))
            cells[key] = (old_mask | dots[3 - pixel_row % 4], color if old_color == color else colors["fg"])
    for (cell_y, cell_x), (mask, color) in cells.items():
        safe_addstr(win, yy + cell_y, xx + cell_x, chr(0x2800 + mask), color)
    duration = f"{end - start:.0f}s received" if points else "waiting for charge samples"
    footer = f"{fmt_watts(low)}..{fmt_watts(high)} · {duration}"
    if history.charge_waiting_for_sample:
        footer = "waiting for fresh charge data · " + footer
    elif stale and points:
        footer = f"last charge sample {age:.0f}s ago · " + footer
    safe_addstr(win, rect.y + rect.h - 1, xx, f" {footer} "[:inner_w], colors["muted"])


def color_for_thermal(sample: MetricSample, colors: dict[str, int]) -> int:
    if sample.throttled:
        return colors["bad"]
    pressure = (sample.thermal_pressure or "").lower()
    if any(word in pressure for word in ("serious", "critical", "heavy")):
        return colors["bad"]
    if any(word in pressure for word in ("fair", "moderate", "warn")):
        return colors["warn"]
    return colors["good"]


def draw_usage_row(
    win: curses.window,
    y: int,
    x: int,
    w: int,
    label: str,
    values: Iterable[float | None],
    current: float | None,
    colors: dict[str, int],
    *,
    history: History | None = None,
    times: Iterable[float] = (),
) -> None:
    if w < 14:
        return
    pct_text = fmt_pct(current).strip()
    label_w = min(7, max(3, len(label)))
    pct_w = 5
    gap = 2
    spark_w = w - label_w - pct_w - (gap * 3)
    if spark_w < 3:
        spark_w = max(1, w - label_w - pct_w - 2)
    label_text = label[:label_w]
    pct_x = x + w - pct_w
    spark_x = x + label_w + gap
    spark_w = max(1, pct_x - spark_x - gap)
    safe_addstr(win, y, x, label_text, colors["muted"])
    draw_usage_sparkline(win, y, spark_x, spark_w, values, colors)
    if history is not None:
        history.register_graph(Rect(y, spark_x, 1, spark_w), label, values, times, "percent")
    safe_addstr(
        win,
        y,
        pct_x + max(0, pct_w - len(pct_text)),
        pct_text,
        colors["good"] if current is not None else colors["muted"],
    )


def current_cpu_usage(sample: MetricSample) -> float | None:
    if sample.cpu_usage_pct is not None:
        return sample.cpu_usage_pct
    if sample.p_usage_pct is not None and sample.e_usage_pct is not None:
        return (sample.p_usage_pct + sample.e_usage_pct) / 2.0
    if sample.p_usage_pct is not None:
        return sample.p_usage_pct
    return sample.e_usage_pct


def apply_system_cpu_usage(sample: MetricSample, cpu_usage_pct: float | None) -> bool:
    if cpu_usage_pct is None:
        return False
    if is_intel_sample(sample):
        sample.cpu_usage_pct = cpu_usage_pct
        sample.cpu_usage_source = "mach"
        return True
    return False


def load_graph_attr(value: float | None, colors: dict[str, int]) -> int:
    ratio = value / 100.0 if value is not None and value > 0 else None
    return graph_gradient_attr(ratio, colors, warn_at=0.60, bad_at=0.90)


def draw_dense_columns(
    win: curses.window,
    baseline: int,
    x: int,
    h: int,
    values: Iterable[float | None],
    width: int,
    scale: float,
    colors: dict[str, int],
    *,
    direction: int,
) -> list[int | None]:
    dense_w = width * 2
    tails = tail_values(values, dense_w)
    cols = scaled_columns(values, dense_w, h, scale)
    for col in range(width):
        left_idx = col * 2
        right_idx = left_idx + 1
        attr_value = max((tails[left_idx] or 0.0), (tails[right_idx] or 0.0))
        attr = load_graph_attr(attr_value, colors)
        for step in range(h):
            mask = 0
            left_amount = cols[left_idx]
            right_amount = cols[right_idx]
            if left_amount is not None and left_amount > step:
                mask |= sum(BRAILLE_LEFT_DOTS)
            if right_amount is not None and right_amount > step:
                mask |= sum(BRAILLE_RIGHT_DOTS)
            if not mask:
                continue
            yy = baseline - 1 - step if direction < 0 else baseline + 1 + step
            safe_addstr(win, yy, x + col, chr(0x2800 + mask), attr)
    return cols


def draw_avg_load_graph(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    sample: MetricSample,
    history: History,
    colors: dict[str, int],
) -> None:
    if h < 5 or w < 24:
        return
    baseline = y + h // 2
    upper_h = max(1, baseline - y)
    lower_h = max(1, y + h - baseline - 1)
    safe_addstr(win, baseline, x, "─" * w, colors["dim"])
    upper_cols = draw_dense_columns(win, baseline, x, upper_h, history.cpu_usage, w, 100.0, colors, direction=-1)
    lower_cols = draw_dense_columns(win, baseline, x, lower_h, history.gpu_usage, w, 100.0, colors, direction=1)
    history.register_graph(Rect(y + 1, x, upper_h - 1, w), "CPU avg", history.cpu_usage, history.cpu_times, "percent",
                           row_spans=bar_row_spans(upper_cols, baseline, -1))
    history.register_graph(Rect(baseline + 1, x, lower_h, w), "GPU avg", history.gpu_usage, history.sample_times, "percent",
                           row_spans=bar_row_spans(lower_cols, baseline, 1))

    cpu_value = current_cpu_usage(sample)
    gpu_value = sample.gpu_usage_pct
    live_label = f"CPU avg {fmt_pct(cpu_value).strip()}  GPU avg {fmt_pct(gpu_value).strip()}"
    if len(live_label) < w:
        safe_addstr(win, y, x + max(0, w - len(live_label)), live_label, colors["fg"])
    legend = "CPU avg / GPU avg"
    if len(legend) < w:
        safe_addstr(win, baseline, x + max(0, w // 2 - len(legend) // 2), f" {legend} ", colors["fg"])


def draw_memory_bar(
    win: curses.window,
    y: int,
    x: int,
    w: int,
    value: float | None,
    colors: dict[str, int],
    severity: float | None = None,
) -> None:
    if w <= 0:
        return
    if value is None:
        safe_addstr(win, y, x, "." * w, colors["dim"])
        return
    filled = int(round(clamp(value, 0, 100) / 100.0 * w))
    color_value = value if severity is None else severity
    attr = colors["good"]
    if color_value >= 90:
        attr = colors["bad"]
    elif color_value >= 70:
        attr = colors["warn"]
    safe_addstr(win, y, x, "#" * filled, attr)
    safe_addstr(win, y, x + filled, "." * (w - filled), colors["dim"])


def memory_pressure_attr(value: float | None, colors: dict[str, int]) -> int:
    if value is None:
        return colors["dim"]
    if value >= 85:
        return colors["bad"]
    if value >= 65:
        return colors["warn"]
    return colors["good"]


def memory_bandwidth_rows(sample: MetricSample | None) -> list[tuple[str, str]]:
    if sample is None or not sample.memory_bandwidth_gbps:
        return []
    priority = ("DRAM", "CPU", "GPU", "ANE", "Media", "DCS")
    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    for label in priority:
        if label in sample.memory_bandwidth_gbps:
            rows.append((f"BW {label}", fmt_gb_s(sample.memory_bandwidth_gbps[label])))
            seen.add(label)
    for label, value in sorted(sample.memory_bandwidth_gbps.items()):
        if label not in seen:
            rows.append((f"BW {label}", fmt_gb_s(value)))
    return rows


def draw_memory_bandwidth(
    win: curses.window, y: int, x: int, w: int, history: History, colors: dict[str, int],
    *, graph: bool,
) -> bool:
    """Two rows when space permits, otherwise one complete compact summary."""
    if not history.bandwidth_total or not any(value is not None for value in history.bandwidth_total):
        return False
    total = history.bandwidth_total[-1]
    read, write = history.bandwidth_read[-1], history.bandwidth_write[-1]
    def text(value: float | None) -> str:
        return "n/a" if value is None else f"{value / 1e9:.2f}"

    summary = f"BW {text(total)}  R {text(read)}  W {text(write)} GB/s"
    if len(summary) > w:
        summary = "Bandwidth " + fmt_gb_s(total / 1e9 if total is not None else None)
    value_text = fmt_gb_s(total / 1e9 if total is not None else None)
    spark_x, spark_w = x + 11, w - 13 - len(value_text)
    # The exact painted range, like the other throughput plots, sets the scale.
    values = recent_values(history.bandwidth_total, max(1, spark_w * 2))
    peak = max((value for value in values if value is not None), default=0.0)
    base = 10.0 ** math.floor(math.log10(max(peak, 1e9)))
    scale = next(step * base for step in (1, 2, 5, 10) if step * base >= peak)
    details = f"Read {text(read)}  Write {text(write)} GB/s"
    scale_text = "scale " + fmt_gb_s(scale / 1e9)
    if len(details) + len(scale_text) + 2 > w:
        details = f"R {text(read)}  W {text(write)} GB/s"
    if not graph or spark_w < 3 or len(details) + len(scale_text) + 2 > w:
        safe_addstr(win, y, x, summary if len(summary) <= w else "..."[:w], colors["fg"])
        return False
    safe_addstr(win, y, x, "Bandwidth", colors["muted"])
    draw_usage_sparkline(win, y, spark_x, spark_w,
                         [None if value is None else value / scale * 100 for value in values], colors)
    history.register_graph(Rect(y, spark_x, 1, spark_w), "DRAM bandwidth", values, history.bandwidth_times, "bandwidth")
    safe_addstr(win, y, x + w - len(value_text), value_text, colors["fg"])
    safe_addstr(win, y + 1, x, details, colors["fg"])
    safe_addstr(win, y + 1, x + w - len(scale_text), scale_text, colors["muted"])
    return True


def clock_panel_rows(sample: MetricSample) -> list[tuple[str, str]]:
    has_intel_core_rows = bool(sample.cores) and all(core.label.startswith("C") for core in sample.cores)
    if is_intel_sample(sample) or (has_intel_core_rows and sample.e_freq_mhz is None):
        core_freqs = [core.freq_mhz for core in sample.cores if core.freq_mhz is not None]
        cpu_freq_mhz = sample.p_freq_mhz
        if cpu_freq_mhz is None and core_freqs:
            cpu_freq_mhz = sum(core_freqs) / len(core_freqs)
        rows = [("CPU", fmt_freq(cpu_freq_mhz))]
    else:
        rows = [
            ("P cores", fmt_freq(sample.p_freq_mhz)),
            ("E cores", fmt_freq(sample.e_freq_mhz)),
        ]
    rows.append(("GPU", fmt_freq(sample.gpu_freq_mhz)))
    return rows


def draw_memory_detail_rows(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    rows: list[tuple[str, str, int | None, bool]],
    colors: dict[str, int],
) -> None:
    if h <= 0 or w <= 0:
        return
    for idx, (name, text, value, good_when_present) in enumerate(rows[:h]):
        yy = y + idx
        safe_addstr(win, yy, x, fit_terminal_text(win, name, min(8, w)), colors["muted"])
        available = max(0, w - 8)
        if not available:
            continue
        # Never turn a clipped numeric value into a different-looking amount.
        text = text if len(text) <= available else "..."[:available]
        value_w = min(available, max(7, len(text)))
        safe_addstr(
            win,
            yy,
            x + w - value_w,
            f"{text:>{value_w}}",
            colors["good"] if value and good_when_present else colors["warn"] if value else colors["muted"],
        )


def draw_bandwidth_rows(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    rows: list[tuple[str, str]],
    colors: dict[str, int],
) -> int:
    if h <= 0 or w <= 0:
        return 0
    drawn = 0
    for idx, (name, text) in enumerate(rows[:h]):
        yy = y + idx
        safe_addstr(win, yy, x, fit_terminal_text(win, name, min(8, w)), colors["muted"])
        available = max(0, w - 9)
        if available:
            text = text if len(text) <= available else "..."[:available]
            value_w = min(available, max(7, len(text)))
            safe_addstr(win, yy, x + w - value_w, f"{text:>{value_w}}", colors["fg"])
        drawn += 1
    return drawn


def draw_memory_pressure_meter(
    win: curses.window,
    y: int,
    x: int,
    w: int,
    value: float | None,
    colors: dict[str, int],
) -> None:
    if w <= 0:
        return
    if value is None:
        safe_addstr(win, y, x, "·" * w, colors["dim"])
        return
    filled = int(round(clamp(value, 0.0, 100.0) / 100.0 * w))
    for col in range(w):
        pct_at_col = (col + 1) / max(1, w) * 100.0
        if col < filled:
            char = "━"
            if pct_at_col >= 85:
                attr = colors["bad"]
            elif pct_at_col >= 65:
                attr = colors["warn"]
            else:
                attr = colors["good"]
        else:
            char = "·"
            attr = colors["dim"]
        safe_addstr(win, y, x + col, char, attr)


def memory_swap_text(memory: MemoryStats) -> str:
    used = memory.swap_usage_bytes
    if used is not None and memory.swap_total_bytes > 0:
        return f"{fmt_bytes_zero(used)}/{fmt_bytes_zero(memory.swap_total_bytes)}"
    return fmt_bytes_zero(used)


def memory_detail_value_rows(memory: MemoryStats) -> list[tuple[str, str, int | None, bool]]:
    return [
        ("Phys", fmt_bytes(memory.physical_used_bytes), memory.physical_used_bytes, True),
        ("Free", fmt_bytes(memory.vm_value(memory.free_bytes, "pages free")), memory.vm_value(memory.free_bytes, "pages free"), True),
        ("Swap", memory_swap_text(memory), memory.swap_usage_bytes, False),
        *[(label, fmt_bytes(value), value, True) for label, value in (
            ("Cache", memory.vm_value(memory.cached_bytes, "file-backed pages", "pages purgeable")),
            ("Wired", memory.vm_value(memory.wired_bytes, "pages wired down")),
            ("Compr", memory.vm_value(memory.compressed_bytes, "pages occupied by compressor")),
            ("Reclaim", memory.reclaimable_bytes),
            ("Active", memory.vm_value(memory.active_bytes, "pages active")),
        )],
    ]


def draw_memory_section(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    memory: MemoryStats,
    sample: MetricSample | None,
    colors: dict[str, int],
    detail: str = "detail",
    history: History | None = None,
) -> None:
    if h < 7 or w < 30:
        return
    safe_addstr(win, y, x, "RAM phys", colors["accent"] | curses.A_BOLD)
    total_text = fmt_bytes(memory.total_bytes if memory.total_bytes > 0 else None)
    value_w = min(12, max(8, len(total_text)))
    safe_addstr(win, y, x + max(4, w - value_w), f"{total_text:>{value_w}}", colors["fg"])

    usage_y = y + 1
    used_pct = memory.used_pct
    pressure_pct = memory.pressure_pct
    pct_text = "n/a" if used_pct is None else f"{used_pct:.0f}%"
    safe_addstr(win, usage_y, x, "Used", colors["muted"])
    safe_addstr(win, usage_y, x + 5, pct_text, colors["good"] if used_pct is not None else colors["muted"])
    used_text = fmt_bytes(memory.used_bytes)
    value_w = min(12, max(8, len(used_text)))
    bar_x = x + 10
    bar_w = max(4, w - 11 - value_w)
    draw_memory_bar(win, usage_y, bar_x, bar_w, used_pct, colors, pressure_pct)
    safe_addstr(win, usage_y, x + w - value_w, f"{used_text:>{value_w}}", colors["fg"])

    pressure_text = "n/a" if pressure_pct is None else f"{pressure_pct:.0f}%"
    pressure_state = memory.pressure_state or "n/a"
    if h >= 11:
        safe_addstr(win, y + 2, x, "Pressure", colors["muted"])
        safe_addstr(win, y + 2, x + 10, pressure_text, memory_pressure_attr(pressure_pct, colors))
        safe_addstr(win, y + 2, x + 16, f" {pressure_state}", colors["fg"] if memory.pressure_state else colors["muted"])
        draw_memory_pressure_meter(win, y + 3, x, w, pressure_pct, colors)
        rows_start = y + 5
    elif h >= 9:
        safe_addstr(win, y + 2, x, "Pressure", colors["muted"])
        safe_addstr(win, y + 2, x + 10, pressure_text, memory_pressure_attr(pressure_pct, colors))
        safe_addstr(win, y + 2, x + 16, f" {pressure_state}", colors["fg"] if memory.pressure_state else colors["muted"])
        draw_memory_pressure_meter(win, y + 3, x, w, pressure_pct, colors)
        rows_start = y + 5
    else:
        rows_start = y + 3

    has_bandwidth = history is not None and any(value is not None for value in history.bandwidth_total)
    if has_bandwidth:
        spare_rows = h - (rows_start - y) - len(memory_detail_value_rows(memory))
        if draw_memory_bandwidth(win, rows_start - 1, x, w, history, colors,
                                 graph=detail != "compact" and spare_rows >= 2):
            rows_start += 2
    if detail == "compact":
        if h >= 5:
            swap_text = memory_swap_text(memory)
            available = max(0, w - 11)
            if len(swap_text) > available:
                swap_text = "..."[:available]
            safe_addstr(win, y + h - 2, x, "Swap", colors["muted"])
            safe_addstr(win, y + h - 2, x + 10, swap_text, colors["fg"])
        return
    rows = memory_detail_value_rows(memory)
    row_space = max(0, h - (rows_start - y))
    bw_rows = [] if has_bandwidth else memory_bandwidth_rows(sample)
    if bw_rows and row_space > 0:
        if w >= 58:
            left_w = min(28, max(20, w // 2 - 2))
            right_x = x + left_w + 2
            draw_bandwidth_rows(win, rows_start, x, row_space, left_w, bw_rows, colors)
            draw_memory_detail_rows(win, rows_start, right_x, row_space, max(0, x + w - right_x), rows, colors)
            return
        drawn = draw_bandwidth_rows(win, rows_start, x, min(row_space, len(bw_rows), 4), w, bw_rows, colors)
        draw_memory_detail_rows(win, rows_start + drawn, x, max(0, row_space - drawn), w, rows, colors)
        return
    draw_memory_detail_rows(win, rows_start, x, row_space, w, rows, colors)


def power_row_temperature(sample: MetricSample, mode: str) -> float | None:
    if mode == "cpu":
        return sample.cpu_temp_avg_c
    if mode == "gpu":
        return first_non_none(sample.gpu_temp_avg_c, sample.gpu_die_temp_c)
    return None


def draw_power_section(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    sample: MetricSample,
    history: History,
    battery: BatteryStats,
    interval_s: float,
    colors: dict[str, int],
    detail: str = "normal",
) -> None:
    draw_box(win, y, x, h, w, "POWER", colors["accent"], rounded=colors.get("rounded_borders", True))
    if h < 5 or w < 34:
        return
    candidate_rows = [
        (total_power_label(sample), "soc", effective_total_power_mw(sample)),
        ("CPU", "cpu", sample.cpu_power_mw),
        ("GPU", "gpu", sample.gpu_power_mw),
        ("ANE", "ane", sample.ane_power_mw),
        ("RAM", "ram", sample.ram_power_mw),
    ]
    rows = [row for row in candidate_rows if power_row_supported(sample, history, row[1])]
    if not rows:
        safe_addstr(win, y + 1, x + 2, "no power telemetry", colors["muted"])
        return
    if detail == "compact" or h < max(7, len(rows) + 3):
        compact_cols = 2 if w >= 38 else 1
        col_w = max(12, (w - 4) // compact_cols)
        value_offset = max(5, max(len(name) for name, _, _ in rows) + 1)
        for idx, (name, _, current) in enumerate(rows[: max(0, (h - 2) * compact_cols)]):
            row = idx // compact_cols
            col = idx % compact_cols
            yy = y + 1 + row
            xx = x + 2 + col * col_w
            safe_addstr(win, yy, xx, name, colors["muted"])
            safe_addstr(win, yy, xx + value_offset, fmt_power(current)[: max(1, col_w - value_offset - 1)], colors["fg"])
        return
    value_w = 9 if w >= 48 else 8
    summary_gap = min(12, max(3, w // 10 - 2))
    value_x = x + 2 + max(6, max(len(name) for name, _, _ in rows) + 2)
    current_width = max(len(fmt_power(current)) for _, _, current in rows)
    temp_w = 8
    has_temperature = any(power_row_temperature(sample, mode) is not None for _, mode, _ in rows)
    content_right = x + w - 2
    max_x = content_right - value_w
    avg_x = max_x - value_w - summary_gap
    show_summaries = avg_x >= value_x + current_width + 1
    temp_x = content_right - temp_w
    temperature_max_x = temp_x - value_w - summary_gap
    temperature_avg_x = temperature_max_x - value_w - summary_gap
    show_temperature = (
        show_summaries
        and has_temperature
        and temperature_avg_x >= value_x + current_width + 1
    )
    if show_temperature:
        avg_x = temperature_avg_x
        max_x = temperature_max_x
    if show_summaries:
        safe_addstr(win, y + 1, avg_x, "30s avg"[:value_w], colors["muted"])
        safe_addstr(win, y + 1, max_x, "peak"[:value_w], colors["muted"])
        if show_temperature:
            temp_heading = "temp" if sample.gpu_die_temp_c is not None else "temp avg"
            safe_addstr(win, y + 1, temp_x, temp_heading[:temp_w], colors["muted"])
    current_limit = (avg_x - value_x - 1) if show_summaries else (x + w - value_x - 1)
    for idx, (name, mode, current) in enumerate(rows[: max(0, h - 3)]):
        yy = y + 2 + idx
        values = power_history_for_row(history, mode)
        avg = avg_power_window(history, values)
        peak = peak_power(values)
        safe_addstr(win, yy, x + 2, name, colors["muted"])
        safe_addstr(win, yy, value_x, fmt_power(current)[: max(1, current_limit)], colors["fg"])
        if show_summaries:
            if show_temperature:
                temperature = fmt_temp(power_row_temperature(sample, mode))
                safe_addstr(win, yy, temp_x, f"{temperature:>{temp_w}}"[-temp_w:], colors["fg"])
            safe_addstr(win, yy, avg_x, f"{fmt_power(avg):>{value_w}}"[-value_w:], colors["fg"])
            safe_addstr(win, yy, max_x, f"{fmt_power(peak):>{value_w}}"[-value_w:], colors["warn"] if peak else colors["muted"])


def draw_battery_section(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    battery: BatteryStats,
    colors: dict[str, int],
    detail: str = "normal",
) -> None:
    if h < 3 or w < 24:
        return
    if not battery_supported(battery):
        safe_addstr(win, y, x, "no battery telemetry", colors["muted"])
        return
    state = battery_state_text(battery)
    left_rows = [
        ("Charge", fmt_pct(battery.charge_pct).strip()),
        ("State", state),
        ("Power", fmt_power(battery.power_mw)),
        ("Time", fmt_minutes(battery.time_remaining_min)),
    ]
    right_rows = [
        ("Health", fmt_pct(battery.health_pct).strip()),
        ("Cycles", str(battery.cycle_count) if battery.cycle_count is not None else "n/a"),
        ("Temp", fmt_temp(battery.temperature_c)),
        (
            "Design",
            f"{battery.max_capacity or battery.raw_max_capacity}/{battery.design_capacity} mAh"
            if battery.design_capacity and (battery.max_capacity or battery.raw_max_capacity)
            else "n/a",
        ),
    ]
    if detail == "compact":
        left_rows = left_rows[:3]
        right_rows = right_rows[:3]

    def draw_rows(start_x: int, width: int, rows: list[tuple[str, str]]) -> None:
        value_offset = min(10, max(7, width // 3))
        for idx, (name, value) in enumerate(rows[:h]):
            safe_addstr(win, y + idx, start_x, name[: max(1, value_offset - 1)], colors["muted"])
            attr = colors["fg"]
            if name == "Power" and battery.power_mw is not None and battery.power_mw < -HIGH_BATTERY_DRAIN_MW:
                attr = colors["warn"]
            elif name == "Health" and battery.health_pct is not None:
                attr = colors["good"] if battery.health_pct >= 80 else colors["warn"]
            safe_addstr(win, y + idx, start_x + value_offset, fit_terminal_text(win, value, max(1, width - value_offset)), attr)

    if w >= 44:
        column_w = max(20, (w - 2) // 2)
        draw_rows(x, column_w, left_rows)
        right_x = x + column_w + 2
        draw_rows(right_x, max(1, x + w - right_x), right_rows)
        return

    narrow_rows = [
        left_rows[0],
        left_rows[1],
        left_rows[2],
        right_rows[2],
        *left_rows[3:],
        *right_rows[:2],
        *right_rows[3:],
    ]
    for idx, (name, value) in enumerate(narrow_rows[:h]):
        safe_addstr(win, y + idx, x, name, colors["muted"])
        attr = colors["fg"]
        if name == "Power" and battery.power_mw is not None and battery.power_mw < -HIGH_BATTERY_DRAIN_MW:
            attr = colors["warn"]
        elif name == "Health" and battery.health_pct is not None:
            attr = colors["good"] if battery.health_pct >= 80 else colors["warn"]
        value_offset = min(12, max(8, w // 3))
        safe_addstr(win, y + idx, x + value_offset, fit_terminal_text(win, value, max(1, w - value_offset)), attr)


def draw_usb_c_section(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    usb_c: UsbCStats,
    colors: dict[str, int],
    detail: str = "normal",
) -> None:
    if h < 3 or w < 24:
        return
    if not usb_c_supported(usb_c):
        safe_addstr(win, y, x, "no charge-input telemetry", colors["muted"])
        return
    input_active = charge_input_active(usb_c)
    active = usb_c.active_port if input_active else None
    input_label = active.label if active else charge_input_label(usb_c) if input_active else "n/a"
    readings = charge_input_readings(usb_c)
    power, source = readings["power"]
    rating, _ = readings["adapter_rating"]
    value_offset = min(12, max(8, w // 3))
    value_width = w - value_offset - 1
    power_text = fmt_watts(power)
    if power is not None and source != "measured":
        long_label, short_label = {
            "adapter_details": ("adapter VxA", "VxA"),
            "pd_contract": ("PD contract", "PD"),
        }[source]
        suffix = f" · {long_label}"
        power_text += suffix if len(power_text + suffix) <= value_width else f" · {short_label}"
    power_row = ("Power", power_text, colors["warn"] if power is not None and power >= 60 else colors["fg"])
    adapter_name = usb_c.adapter_name if input_active else ""
    adapter_row = ("Rating", fmt_watts(rating), colors["fg"]) if rating is not None else ("Adapter", adapter_name or "n/a", colors["fg"])
    voltage_row = ("Voltage", fmt_voltage(readings["voltage"][0]), colors["fg"])
    rows: list[tuple[str, str, int]] = [
        ("State", usb_c_state_text(usb_c), colors["good"] if input_active else colors["muted"]),
        ("Input", input_label, colors["fg"]),
        adapter_row if h == 3 and power is None and rating is not None else power_row,
    ]
    if detail == "compact":
        rows.append(adapter_row if rating is not None else voltage_row)
    else:
        rows.extend((voltage_row, ("Current", fmt_current(readings["current"][0]), colors["fg"]), adapter_row))
    if active and active.max_power_w is not None:
        rows.append(("PD max", fmt_watts(active.max_power_w), colors["fg"]))
    if active and active.pdo_labels:
        rows.append(("PDOs", " | ".join(active.pdo_labels[:4]), colors["fg"]))
    elif usb_c.ports:
        rows.append(("Ports", str(len(usb_c.ports)), colors["fg"]))
    if detail == "compact":
        rows = rows[:4]
    elif detail == "normal":
        rows = rows[:7]
    for idx, (name, value, attr) in enumerate(rows[:h]):
        safe_addstr(win, y + idx, x, name, colors["muted"])
        safe_addstr(win, y + idx, x + value_offset, fit_terminal_text(win, value, value_width), attr)


def device_model_shows_capacity(info: UsbDeviceInfo) -> bool:
    """Hide only a duplicate display value; retain measured/report bytes.

    Model numbers, endurance TBW and transfer rates are not capacity labels.
    Compare the same decimal formatting the Capacity row would use, rather
    than guessing a marketing size or silently accepting a conflicting label.
    """
    capacity = fmt_storage_capacity(info.capacity_bytes)
    if capacity == "n/a":
        return False
    model = info.storage_model or info.product
    for match in re.finditer(r"(?<![\w.,])([0-9]+(?:[.,][0-9]+)?)\s*(KB|MB|GB|TB)\b(?!\s*/)", model, re.IGNORECASE):
        size = float(match[1].replace(",", ".")) * {"KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12}[match[2].upper()]
        if math.isfinite(size) and fmt_storage_capacity(int(size)) == capacity:
            return True
    return False


def usb_device_summary(info: UsbDeviceInfo | None) -> str:
    if info is None:
        return ""
    drive = " ".join(value for value in (info.storage_manufacturer, info.storage_model) if value)
    name = drive or info.product or info.manufacturer
    if info.manufacturer and info.manufacturer.casefold() not in name.casefold():
        name = f"{info.manufacturer} · {name}"
    if info.capacity_bytes is not None and not device_model_shows_capacity(info):
        capacity = fmt_storage_capacity(info.capacity_bytes)
        name = f"{name} · {capacity}" if name else capacity
    return name


def cable_rating_rows(info: CableInfo, value_width: int) -> list[tuple[str, str]]:
    parts = [fmt_watts(info.max_power_w)] if info.max_power_w is not None else []
    overflow = []
    for label, value in (
        ("Max V", f"{info.max_voltage_v:.0f} V max" if info.max_voltage_v is not None else ""),
        ("Current", info.current_label),
        ("PD", info.pd_revision if info.pd_revision.upper().startswith("PD") else f"PD {info.pd_revision}" if info.pd_revision else ""),
    ):
        if value:
            if not parts or len(" · ".join([*parts, value])) <= value_width:
                parts.append(value)
            else:
                overflow.append((label, value))
    return [("Rating", " · ".join(parts) or "n/a"), *overflow]


def draw_cable_section(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    usb_c: UsbCStats,
    colors: dict[str, int],
    detail: str = "normal",
    *,
    selected_label: str | None = None,
) -> None:
    if h < 3 or w < 24:
        return
    port = selected_cable_port(usb_c, selected_label)
    if port is None:
        safe_addstr(win, y, x, "no public cable telemetry", colors["muted"])
        return
    info = port.cable_info if port.connected else None
    device = usb_device_summary(port.device_info) if port.connected else ""
    candidates = connected_cable_ports(usb_c)
    port_text = (
        f"‹ {port.label} › {candidates.index(port) + 1}/{len(candidates)}"
        if len(candidates) > 1 and port in candidates else port.label
    )
    data_link = (
        usb_data_link_label(port.active_transports, port.data_link_speed_bps)
        if port.connected
        else "unavailable"
    )
    dp_alt = (
        "unavailable"
        if not port.connected or port.data_link_query_supported
        else "active"
        if "DisplayPort" in port.active_transports
        else "not active"
    )

    def draw_rows(start_x: int, width: int, rows: list[tuple[str, str]]) -> None:
        value_offset = min(10, max(7, width // 3))
        for idx, (name, value) in enumerate(rows[:h]):
            safe_addstr(win, y + idx, start_x, fit_terminal_text(win, name, max(1, value_offset - 1)), colors["muted"])
            attr = colors.get("selection", colors["fg"]) if name == "Port" and len(candidates) > 1 and colors.get("navigation_focus", "cable") == "cable" else colors["fg"]
            safe_addstr(win, y + idx, start_x + value_offset, fit_terminal_text(win, value, max(0, width - value_offset)), attr)

    if info is None:
        rows = [
            ("Port", port_text),
            ("Status", "no E-marker data"),
            ("Link", "connected" if port.connected else "idle"),
            ("Data link", data_link),
            *(([("DP Alt", dp_alt)]) if dp_alt != "unavailable" else []),
        ]
        if device:
            if w >= 58:
                column_w = max(26, (w - 2) // 2)
                draw_rows(x, column_w, rows)
                right_x = x + column_w + 2
                product = port.device_info.product or port.device_info.manufacturer
                details = [("Device", product)] if product else []
                drive = " ".join(value for value in (port.device_info.storage_manufacturer, port.device_info.storage_model) if value)
                if drive and drive.casefold() != product.casefold():
                    details.append(("Drive", drive))
                if port.device_info.capacity_bytes is not None and not device_model_shows_capacity(port.device_info):
                    details.append(("Capacity", fmt_storage_capacity(port.device_info.capacity_bytes)))
                draw_rows(right_x, max(1, x + w - right_x), details)
                return
            rows.insert(2, ("Device", device))
        draw_rows(x, w, rows)
        return

    column_w = max(26, (w - 2) // 2) if w >= 58 else w
    right_w = max(1, w - column_w - 2) if w >= 58 else w
    rating_width = right_w - min(10, max(7, right_w // 3))
    left_rows = [
        ("Port", port_text),
        ("Status", "E-marker"),
        ("Type", info.cable_type or "n/a"),
        ("DP Alt", dp_alt),
    ]
    right_rows = [
        *cable_rating_rows(info, rating_width),
        ("Speed", info.speed_label or "n/a"),
    ]
    if info.vendor_id is not None or info.product_id is not None:
        vid = f"0x{info.vendor_id:04X}" if info.vendor_id is not None else "n/a"
        pid = f"0x{info.product_id:04X}" if info.product_id is not None else "n/a"
        right_rows.append(("VID/PID", f"{vid} / {pid}"))
    if detail == "compact":
        left_rows = left_rows[:3]
        right_rows = right_rows[:3]
    if device:
        right_rows.append(("Device", device))

    if w >= 58:
        column_w = max(26, (w - 2) // 2)
        draw_rows(x, column_w, left_rows)
        right_x = x + column_w + 2
        draw_rows(right_x, max(1, x + w - right_x), right_rows)
        link_row = len(left_rows) if device else max(len(left_rows), len(right_rows))
        if link_row < h:
            safe_addstr(win, y + link_row, x, "Data link", colors["muted"])
            link_width = column_w if device else w
            link_value = data_link.rsplit(" · ", 1)[-1] if device and len(data_link) > link_width - 10 else data_link
            safe_addstr(win, y + link_row, x + 10, link_value[: max(1, link_width - 10)], colors["fg"])
        return
    if device:
        left_rows.insert(2, ("Device", device))
        right_rows = [row for row in right_rows if row[0] != "Device"]
    draw_rows(x, w, [*left_rows, ("Data link", data_link), *right_rows])


def draw_io_section(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    io_stats: IoStats,
    colors: dict[str, int],
) -> None:
    if h < 3 or w < 24:
        return
    rows = [
        ("Disk rd", fmt_rate(io_stats.disk_read_bps)),
        ("Disk wr", fmt_rate(io_stats.disk_write_bps)),
        ("Net in", fmt_rate(io_stats.net_in_bps)),
        ("Net out", fmt_rate(io_stats.net_out_bps)),
    ]
    for idx, (name, value) in enumerate(rows[:h]):
        safe_addstr(win, y + idx, x, name, colors["muted"])
        safe_addstr(win, y + idx, x + 10, fit_terminal_text(win, value, max(1, w - 11)), colors["fg"])


def process_sort_modes(processes: list[ProcessInfo]) -> tuple[str, ...]:
    show_gpu = any(process.gpu_pct is not None for process in processes)
    show_power = any(process.cpu_power_mw is not None for process in processes)
    return tuple(mode for mode in PROCESS_SORTS if (mode != "gpu" or show_gpu) and (mode != "power" or show_power))


def effective_process_sort(processes: list[ProcessInfo], preferred: str) -> str:
    # A delayed/temporarily missing GPU snapshot must not overwrite the saved
    # preference. Rendering and process actions must use the same visible order.
    return preferred if preferred in process_sort_modes(processes) else "cpu"


def process_table_fits(
    rect: Rect, processes: list[ProcessInfo] | None = None, *, column_modes: tuple[str, ...] | None = None,
) -> bool:
    # Polling can start at the CPU-only width; actions require all live columns
    # to be visible, including the optional GPU column.
    modes = process_sort_modes(processes or []) if column_modes is None else column_modes
    min_width = 54 if "gpu" in modes else 47
    if "power" in modes:
        # Keep five command characters even with the additional 11-cell field.
        min_width += 6
    return rect.h >= 5 and rect.w >= min_width


def cycle_process_sort(processes: list[ProcessInfo], current: str, step: int) -> str:
    step = 1 if step >= 0 else -1
    available = process_sort_modes(processes)
    candidate = cycle_value(PROCESS_SORTS, current, step)
    while candidate not in available:
        candidate = cycle_value(PROCESS_SORTS, candidate, step)
    return candidate


def draw_process_section(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    processes: list[ProcessInfo],
    sort_key: str,
    selected_index: int,
    pending_kill_pid: int | None,
    colors: dict[str, int],
    *,
    focused: bool = True,
    filter_query: str = "",
    total_processes: int = 0,
    editor: ProcessFilterEditor | None = None,
) -> None:
    editing = editor is not None and editor.inline
    sort_modes = editor.column_modes if editing else process_sort_modes(processes)
    sort_key = effective_process_sort(processes, sort_key)
    title = f"PROCESSES · FILTER {len(processes)}/{total_processes}" if filter_query or editing else "PROCESSES"
    if focused:
        draw_box_hotkey_title(win, y, x, h, w, title, navigation_border_attr(colors, "process"), colors, "p")
    else:
        draw_box(win, y, x, h, w, title, colors["accent"], rounded=colors.get("rounded_borders", True))
        pending_kill_pid = None
    hint = f" sort {sort_key}  arrows move/sort  k kill " if focused else f" sort {sort_key} "
    if editing:
        hint = " Enter keep · Esc undo "
    if w > len(hint) + len(title) + 7:
        safe_addstr(win, y, x + w - len(hint) - 2, hint, colors["muted"])
    draw_navigation_hint(win, Rect(y, x, h, w), "process", colors)
    ordered = sorted_processes(processes, sort_key)
    show_gpu = "gpu" in sort_modes
    show_power = "power" in sort_modes
    if not process_table_fits(Rect(y, x, h, w), processes, column_modes=sort_modes):
        if h >= 3 and w >= 24:
            safe_addstr(win, y + 1, x + 2, "enlarge panel to show rows"[:w - 4], colors["muted"])
        return
    details_h = 4 if h >= 12 else 0
    rows_h = h - 3 - details_h
    offset = max(0, min(selected_index - rows_h // 2, max(0, len(ordered) - rows_h)))
    header_y = y + 1
    sort_attr = colors["warn"] | curses.A_BOLD
    ram_x = 24 if show_gpu else 17
    memory_x = 31 if show_gpu else 24
    command_x = 42 if show_gpu else 35
    power_x = command_x
    if show_power:
        command_x += 11
    safe_addstr(win, header_y, x + 2, "PID", sort_attr if sort_key == "pid" else colors["muted"])
    safe_addstr(win, header_y, x + 10, "CPU%", sort_attr if sort_key == "cpu" else colors["muted"])
    if show_gpu:
        safe_addstr(win, header_y, x + 17, "GPU%", sort_attr if sort_key == "gpu" else colors["muted"])
    safe_addstr(win, header_y, x + ram_x, "RAM%", sort_attr if sort_key == "ram" else colors["muted"])
    safe_addstr(win, header_y, x + memory_x, "MEM", sort_attr if sort_key == "mem" else colors["muted"])
    if show_power:
        safe_addstr(win, header_y, x + power_x, "CPU power", sort_attr if sort_key == "power" else colors["muted"])
    command_heading = "COMMAND" if w - command_x - 2 >= 7 else "CMD"
    draw_process_filter_heading(win, header_y, x + command_x, w - command_x - 2,
                                command_heading, filter_query, editor if editing else None, colors,
                                ready=focused and sort_key == "name")
    if not ordered:
        message = "no matching processes" if filter_query and total_processes else "no process data"
        safe_addstr(win, header_y + 1, x + 2, message[:max(0, w - 4)], colors["muted"])
        return
    selected_index = int(clamp(selected_index, 0, len(ordered) - 1))
    for row, proc in enumerate(ordered[offset : offset + rows_h]):
        yy = header_y + 1 + row
        absolute_index = offset + row
        attr = colors["bold"] if focused and absolute_index == selected_index else colors["fg"]
        if proc.pid == pending_kill_pid:
            attr = colors["bad"] | curses.A_BOLD
        if focused and absolute_index == selected_index:
            safe_addstr(win, yy, x + 1, ">", selected_text_attr(colors))
        safe_addstr(win, yy, x + 2, f"{proc.pid:>6}", attr)
        safe_addstr(win, yy, x + 10, f"{proc.cpu_pct:5.1f}", colors["good"] if proc.cpu_pct < 60 else colors["warn"])
        if show_gpu:
            gpu_text = f"{proc.gpu_pct:5.1f}" if proc.gpu_pct is not None else "  n/a"
            gpu_attr = colors["muted"] if proc.gpu_pct is None else (colors["good"] if proc.gpu_pct < 60 else colors["warn"])
            safe_addstr(win, yy, x + 17, gpu_text, gpu_attr)
        safe_addstr(win, yy, x + ram_x, f"{proc.memory_pct:5.1f}" if proc.memory_pct is not None else "  n/a", colors["muted"] if proc.memory_pct is None else colors["fg"])
        memory_text = fmt_bytes_zero(proc.memory_bytes)
        if len(memory_text) > 10:
            memory_text = "..."
        safe_addstr(win, yy, x + memory_x, f"{memory_text:>10}", colors["muted"] if proc.memory_bytes is None else colors["fg"])
        if show_power:
            power_text = fmt_power(proc.cpu_power_mw)
            if len(power_text) > 9:
                power_text = "..."
            safe_addstr(win, yy, x + power_x, f"{power_text:>9}", colors["muted"] if proc.cpu_power_mw is None else colors["fg"])
        safe_addstr(win, yy, x + command_x, fit_terminal_text(win, proc.command, max(0, w - command_x - 2)), attr)
    if details_h:
        selected = ordered[selected_index]
        detail_y = y + h - details_h - 1
        safe_addstr(win, detail_y, x + 2, "─" * max(1, w - 4), colors["dim"])
        detail = (
            f"PID {selected.pid}"
            + (f"  user {selected.user}" if selected.user else "")
            + (f"  PPID {selected.ppid}" if selected.ppid is not None else "")
            + (f"  time {selected.etime}" if selected.etime else "")
            + f"  CPU {selected.cpu_pct:.1f}%"
            + (f"  GPU {fmt_pct(selected.gpu_pct).strip()}" if show_gpu else "")
            + f"  RAM {fmt_pct(selected.memory_pct).strip()}"
            + (f"  CPU power {fmt_power(selected.cpu_power_mw)}" if show_power else "")
        )
        safe_addstr(win, detail_y + 1, x + 2, fit_terminal_text(win, detail, max(0, w - 4)), colors["fg"])
        kill_hint = ("press k again to TERM" if selected.pid == pending_kill_pid else "k marks for TERM") + f"  ·  RSS {fmt_bytes_zero(selected.rss_kib * 1024)}"
        if focused:
            safe_addstr(win, detail_y + 2, x + 2, kill_hint[: max(1, w - 4)], colors["bad"] if selected.pid == pending_kill_pid else colors["muted"])
        else:
            safe_addstr(win, detail_y + 2, x + 2, f"RSS {fmt_bytes_zero(selected.rss_kib * 1024)}"[:max(1, w - 4)], colors["muted"])
        full_command = selected.full_command or selected.command
        safe_addstr(win, detail_y + 3, x + 2, fit_terminal_text(win, full_command, max(0, w - 4)), colors["muted"])


def io_value(io_stats: IoStats, mode: str) -> float | None:
    if mode == "disk_read":
        return io_stats.disk_read_bps
    if mode == "disk_write":
        return io_stats.disk_write_bps
    if mode == "net_in":
        return io_stats.net_in_bps
    if mode == "net_out":
        return io_stats.net_out_bps
    return None


def io_history(history: History, mode: str) -> deque:
    if mode == "disk_read":
        return history.disk_read_io
    if mode == "disk_write":
        return history.disk_write_io
    if mode == "net_in":
        return history.net_in_io
    if mode == "net_out":
        return history.net_out_io
    return deque(maxlen=history.length)


def io_graph_attr(value: float | None, scale: float, colors: dict[str, int]) -> int:
    ratio = value / scale if value is not None and value > 0 and scale > 0 else None
    return graph_gradient_attr(ratio, colors, warn_at=0.55, bad_at=0.85)


def draw_io_columns(
    win: curses.window,
    baseline: int,
    x: int,
    h: int,
    values: Iterable[float | None],
    width: int,
    scale: float,
    colors: dict[str, int],
    *,
    direction: int,
) -> list[int | None]:
    dense_w = width * 2
    tails = tail_values(values, dense_w)
    cols = scaled_columns(values, dense_w, h, scale)
    for col in range(width):
        left_idx = col * 2
        right_idx = left_idx + 1
        attr_value = max((tails[left_idx] or 0.0), (tails[right_idx] or 0.0))
        attr = io_graph_attr(attr_value, scale, colors)
        for step in range(h):
            mask = 0
            left_amount = cols[left_idx]
            right_amount = cols[right_idx]
            if left_amount is not None and left_amount > step:
                mask |= sum(BRAILLE_LEFT_DOTS)
            if right_amount is not None and right_amount > step:
                mask |= sum(BRAILLE_RIGHT_DOTS)
            if not mask:
                continue
            yy = baseline - 1 - step if direction < 0 else baseline + 1 + step
            safe_addstr(win, yy, x + col, chr(0x2800 + mask), attr)
    return cols


def draw_io_mini_graph(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    io_stats: IoStats,
    history: History,
    colors: dict[str, int],
    upper_io_mode: str,
    lower_io_mode: str,
    *,
    heading: bool = True,
) -> None:
    if h < 5 or w < 28:
        draw_io_section(win, y, x, h, w, io_stats, colors)
        return
    upper_label = IO_MODE_LABELS.get(upper_io_mode, upper_io_mode)
    lower_label = IO_MODE_LABELS.get(lower_io_mode, lower_io_mode)
    labels = f"{upper_label} {fmt_rate(io_value(io_stats, upper_io_mode))}  {lower_label} {fmt_rate(io_value(io_stats, lower_io_mode))}"
    if heading:
        safe_addstr(win, y, x, "Disk / Net", colors["accent"] | curses.A_BOLD)
    if len(labels) < w:
        safe_addstr(win, y, x + w - len(labels), labels, colors["fg"])
    else:
        safe_addstr(win, y, x, labels[:w], colors["fg"])
    graph_y = y + 1
    graph_h = h - 1
    baseline = graph_y + graph_h // 2
    upper_h = max(1, baseline - graph_y)
    lower_h = max(1, graph_y + graph_h - baseline - 1)
    safe_addstr(win, baseline, x, "─" * w, colors["dim"])
    upper_history = recent_values(io_history(history, upper_io_mode), w * 2)
    lower_history = recent_values(io_history(history, lower_io_mode), w * 2)
    present = [value for value in (*upper_history, *lower_history) if value is not None]
    scale = max(present, default=1.0)
    upper_cols = draw_io_columns(win, baseline, x, upper_h, upper_history, w, scale, colors, direction=-1)
    lower_cols = draw_io_columns(win, baseline, x, lower_h, lower_history, w, scale, colors, direction=1)
    history.register_graph(Rect(graph_y, x, upper_h, w), upper_label, upper_history, history.io_times, "rate",
                           row_spans=bar_row_spans(upper_cols, baseline, -1))
    history.register_graph(Rect(baseline + 1, x, lower_h, w), lower_label, lower_history, history.io_times, "rate",
                           row_spans=bar_row_spans(lower_cols, baseline, 1))
    legend_width = len(f"I {upper_label} / O {lower_label}")
    if legend_width + 2 < w:
        xx = x + max(0, w // 2 - legend_width // 2)
        safe_addstr(win, baseline, xx, " ", colors["fg"])
        xx += 1
        xx = draw_label_hotkey(win, baseline, xx, f"I {upper_label}", "i", colors)
        safe_addstr(win, baseline, xx, " / ", colors["fg"])
        xx += 3
        xx = draw_label_hotkey(win, baseline, xx, f"O {lower_label}", "o", colors)
        safe_addstr(win, baseline, xx, " ", colors["fg"])


def alert_thresholds(args: argparse.Namespace | None = None) -> tuple[float, int, float]:
    temp_c = float(getattr(args, "alert_temp_c", HIGH_TEMP_C)) if args is not None else HIGH_TEMP_C
    swap_gib = float(getattr(args, "alert_swap_gib", DEFAULT_ALERT_SWAP_GIB)) if args is not None else DEFAULT_ALERT_SWAP_GIB
    battery_drain_w = (
        float(getattr(args, "alert_battery_drain_w", DEFAULT_ALERT_BATTERY_DRAIN_W))
        if args is not None
        else DEFAULT_ALERT_BATTERY_DRAIN_W
    )
    return (
        clamp(temp_c, 40.0, 125.0),
        int(clamp(swap_gib, 0.0, 1024.0) * 1024**3),
        clamp(battery_drain_w, 0.0, 250.0) * 1000.0,
    )


def build_alerts(sample: MetricSample, memory: MemoryStats, battery: BatteryStats, args: argparse.Namespace | None = None) -> list[str]:
    alerts: list[str] = []
    high_temp_c, high_swap_bytes, high_battery_drain_mw = alert_thresholds(args)
    if sample.throttled:
        alerts.append("THROTTLE")
    if sample.temp_max_c is not None and sample.temp_max_c >= high_temp_c:
        alerts.append(f"TEMP {sample.temp_max_c:.0f}°C")
    swap_used = memory.swap_usage_bytes
    if high_swap_bytes > 0 and swap_used is not None and swap_used >= high_swap_bytes:
        alerts.append(f"SWAP {fmt_bytes_zero(swap_used)}")
    battery_power = first_non_none(battery.power_mw, sample.battery_power_mw)
    if battery_power is not None and battery_power < -high_battery_drain_mw:
        alerts.append(f"BAT {fmt_power(battery_power)}")
    return alerts


def fmt_ssd_total(units: int | None) -> str:
    if units is None:
        return "n/a"
    if units == 0:
        return "0 B"
    value = units * 512000
    return fmt_storage_capacity(value) if value < 2**64 else f"{value / 1e12:.3g} TB"


def ssd_summary_fits(width: int) -> bool:
    return (width - 3) // 2 >= 24


def draw_ssd_summary(win: curses.window, y: int, x: int, w: int, stats: SSDStats, colors: dict[str, int]) -> None:
    col_w = (w - 3) // 2
    if not ssd_summary_fits(w):
        return
    heading = "SSD · " + (stats.model or "Internal NVMe")
    temperature = fmt_temp(stats.temperature_c)
    safe_addstr(win, y, x, fit_terminal_text(win, heading, w - len(temperature) - 2), colors["accent"] | curses.A_BOLD)
    safe_addstr(win, y, x + w - len(temperature), temperature, colors["fg"])

    def count(value: int | None) -> str:
        return "n/a" if value is None else str(value) if len(str(value)) <= 10 else f"{value:.3g}"

    rows = [
        (("Spare", fmt_pct(stats.available_spare_pct).strip()), ("Used", fmt_pct(stats.percentage_used).strip())),
        (("Read total", fmt_ssd_total(stats.data_units_read)), ("Write total", fmt_ssd_total(stats.data_units_written))),
        (("Power-on", count(stats.power_on_hours) + (" h" if stats.power_on_hours is not None else "")), ("Unsafe", count(stats.unsafe_shutdowns))),
        (("Warning", f"0x{stats.critical_warning:02X}" if stats.critical_warning is not None else "n/a"), ("Errors", count(stats.media_errors))),
    ]
    for row, columns in enumerate(rows, 1):
        for column, (label, value) in enumerate(columns):
            xx = x + column * (col_w + 3)
            safe_addstr(win, y + row, xx, label, colors["muted"])
            attr = colors["bad"] if label == "Warning" and stats.critical_warning else colors["fg"]
            safe_addstr(win, y + row, xx + 12, value, attr)


def draw_usage_matrix(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    sample: MetricSample,
    history: History,
    colors: dict[str, int],
    load_view: str,
    show_io: bool,
    io_stats: IoStats,
    upper_io_mode: str,
    lower_io_mode: str,
    *,
    held: HeldGraphs | None = None,
    show_ssd: bool = True,
) -> None:
    title = "CPU / GPU LOAD"
    draw_box(win, y, x, h, w, title, colors["accent"], rounded=colors.get("rounded_borders", True))
    target = "Small rows" if load_view == "graph" else "Large graph"
    hints = (f"[L] CPU/GPU avg → {target}", f"[L] avg → {target}", f"[L] → {target}")
    hint = next((text for text in hints if w >= len(title) + len(text) + 9), "")
    if hint:
        xx = x + w - len(hint) - 2
        safe_addstr(win, y, xx - 1, " ", colors["muted"])
        draw_label_hotkey(win, y, xx, hint, "L", colors)
        safe_addstr(win, y, xx + len(hint), " ", colors["muted"])
    if h < 5 or w < 34:
        return
    cores = sample.cores
    if held is not None:
        live_usage = {core.label: core.usage_pct for core in sample.cores}
        cores = [CoreMetric(core.label, live_usage.get(core.label)) for core in held.sample.cores]
    if not cores:
        cores = [
            CoreMetric("P avg", sample.p_usage_pct),
            CoreMetric("E avg", sample.e_usage_pct),
        ]
    half = (len(cores) + 1) // 2
    left = cores[:half]
    right = cores[half:]
    col_gap = 3
    col_w = max(18, (w - 4 - col_gap) // 2)
    right_x = x + 2 + col_w + col_gap
    right_w = max(12, w - 4 - col_w - col_gap)
    rows = load_panel_rows(h, len(cores), load_view, show_io)
    io_h = rows.io_h
    visible_left = left[:rows.core_rows]
    visible_right = right[:rows.core_rows]
    for idx, core in enumerate(visible_left):
        draw_usage_row(
            win,
            y + 1 + idx,
            x + 2,
            col_w - 1,
            core.label,
            history.core_usage.get(core.label, deque(maxlen=history.length)),
            core.usage_pct,
            colors,
            history=history,
            times=history.sample_times,
        )
    for idx, core in enumerate(visible_right):
        draw_usage_row(
            win,
            y + 1 + idx,
            right_x,
            right_w,
            core.label,
            history.core_usage.get(core.label, deque(maxlen=history.length)),
            core.usage_pct,
            colors,
            history=history,
            times=history.sample_times,
        )

    footer_y = y + rows.footer_y
    footer_limit = y + h - 1 - io_h
    footer_h = rows.footer_h
    cpu_avg = current_cpu_usage(sample)
    if load_view == "graph" and footer_h >= 5:
        draw_avg_load_graph(win, footer_y, x + 2, footer_h, w - 4, held.sample if held else sample, history, colors)
    else:
        draw_usage_row(win, footer_y, x + 2, w - 4, "CPU avg", history.cpu_usage, cpu_avg, colors, history=history, times=history.cpu_times)
        if footer_y + 1 < footer_limit:
            draw_usage_row(win, footer_y + 1, x + 2, w - 4, "GPU avg", history.gpu_usage, sample.gpu_usage_pct, colors, history=history, times=history.sample_times)
        stats = current_ssd_stats(sample)
        if show_ssd and load_view == "rows" and io_h and footer_h >= 10 and stats is not None:
            draw_ssd_summary(win, footer_limit - 7, x + 2, w - 4, stats, colors)
    if io_h:
        io_y = y + h - 1 - io_h
        draw_io_mini_graph(win, io_y, x + 2, io_h, w - 4, held.io_stats if held else io_stats, history, colors, upper_io_mode, lower_io_mode)


def init_colors(theme_name: str) -> dict[str, int]:
    pairs = {"fg": 0, "muted": 0, "good": 0, "warn": 0, "bad": 0, "accent": 0, "selection": curses.A_UNDERLINE, "dim": curses.A_DIM, "bold": curses.A_BOLD}
    if not curses.has_colors():
        return pairs
    try:
        curses.start_color()
        curses.use_default_colors()
    except curses.error:
        return pairs
    theme = THEMES.get(theme_name, THEMES["classic"])
    extended = THEME_256_COLORS.get(theme_name, {}) if getattr(curses, "COLORS", 0) >= 256 else {}
    for index, name in enumerate(("fg", "muted", "good", "warn", "bad", "accent"), start=1):
        # Retry the basic role if an advertised extended color is rejected.
        foregrounds = (extended[name], theme[name]) if name in extended else (theme[name],)
        for foreground in foregrounds:
            try:
                curses.init_pair(index, foreground, -1)
                pairs[name] = curses.color_pair(index)
                break
            except curses.error:
                continue
    # Reuse a theme role independently of warning-colored shortcuts. Most
    # themes select green/magenta; warm themes keep an underlined warm role.
    selection_role = "accent" if theme["accent"] in (curses.COLOR_GREEN, curses.COLOR_MAGENTA) and theme["accent"] != theme["muted"] else "good"
    pairs["selection"] = pairs[selection_role]
    if theme_name in ("mono", "amber", "solar-amber"):
        pairs["selection"] |= curses.A_UNDERLINE
    try:
        curses.init_pair(7, curses.COLOR_WHITE, -1)
        pairs["dim"] = curses.color_pair(7) | curses.A_DIM
    except curses.error:
        pairs["dim"] = pairs["fg"] | curses.A_DIM
    gradient_colors = THEME_GRAPH_GRADIENTS.get(theme_name, GRAPH_GRADIENT_COLORS)
    supports_gradient = (
        theme_name != "mono"
        and getattr(curses, "COLORS", 0) >= 256
        and getattr(curses, "COLOR_PAIRS", 0) >= 8 + len(gradient_colors)
    )
    if supports_gradient:
        gradient_pairs: dict[str, int] = {}
        try:
            for offset, color in enumerate(gradient_colors):
                pair_index = 8 + offset
                curses.init_pair(pair_index, color, -1)
                gradient_pairs[f"graph_{offset}"] = curses.color_pair(pair_index)
        except curses.error:
            gradient_pairs.clear()
        pairs.update(gradient_pairs)
    pairs["bold"] = pairs["fg"] | curses.A_BOLD
    return pairs


def source_status(
    args: argparse.Namespace,
    sample: MetricSample,
    memory: MemoryStats,
    battery: BatteryStats,
    usb_c: UsbCStats,
    io_stats: IoStats,
    processes: list[ProcessInfo],
    process_panel: str,
    side_warnings: Iterable[str] = (),
) -> str:
    sources = ["mock" if args.mock else "pm"]
    missing: list[str] = []
    if sample.warning:
        missing.append("pm")
    if sample.soc_temp_c is not None or sample.temp_max_c is not None:
        sources.append("temp")
    else:
        missing.append("temp")
    if memory.read_status.get("vm_stat", "ok" if memory.total_bytes > 0 else "unavailable") == "ok":
        sources.append("vm")
    else:
        missing.append("vm")
    if battery_supported(battery) or usb_c_supported(usb_c) or cable_panel_supported(usb_c):
        sources.append("ioreg")
    else:
        missing.append("ioreg")
    if layout_uses_io(args):
        if any(value is not None for value in (io_stats.disk_read_bps, io_stats.disk_write_bps, io_stats.net_in_bps, io_stats.net_out_bps)):
            sources.append("io")
        elif args.layout != "focus":
            missing.append("io")
    if layout_uses_process(args, process_panel):
        if processes or getattr(args, "process_filter_total", 0):
            sources.append("ps")
        else:
            missing.append("ps")
    elif processes or getattr(args, "process_filter_total", 0):
        sources.append("ps")
    text = "src " + ",".join(sources)
    if missing:
        text += "  miss " + ",".join(dict.fromkeys(missing))
    warnings = list(dict.fromkeys(str(warning) for warning in side_warnings if warning))
    if warnings:
        text += "  warn " + ",".join(warnings[-2:])
    return text


def data_source_rows(
    args: argparse.Namespace, sample: MetricSample | None, memory: MemoryStats,
    battery: BatteryStats, usb_c: UsbCStats, io_stats: IoStats,
    processes: list[ProcessInfo], side_warnings: Iterable[str] = (),
    bandwidth: MemoryBandwidthStats | None = None,
) -> list[tuple[str, str, str]]:
    """Inspect received state only: no commands, probes or invented provenance."""
    rows: list[tuple[str, str, str]] = []

    def add(label: str, value: str, source: str) -> None:
        rows.append((label, value, "mock (generated data)" if args.mock else source))

    if sample is None:
        add("Main sampler", "awaiting first sample", "powermetrics")
    else:
        pm = "powermetrics (parsed values, not raw plist)"
        power_source = "powermetrics (Apple subsystem power estimate; parsed values, not raw plist)"
        add("CPU power", fmt_power(sample.cpu_power_mw), power_source)
        add("GPU power", fmt_power(sample.gpu_power_mw), power_source)
        add("ANE power", fmt_power(sample.ane_power_mw), power_source)
        add("RAM power", fmt_power(sample.ram_power_mw), "powermetrics processor.dram_watts (Intel DRAM estimate; no held value or zero-only fallback)")
        add("Media power", fmt_power(sample.media_power_mw), power_source)
        total_source = power_source if sample.soc_power_mw is not None else "sum of available component powers (Apple estimates, not a measured package counter)"
        add(total_power_label(sample), fmt_power(effective_total_power_mw(sample)), total_source)
        cpu_source = sample.cpu_usage_source or pm
        if sample.cpu_usage_pct is None:
            cpu_source = "P/E cluster mean or available-cluster fallback (not a measured package CPU average)"
        add("CPU avg load", fmt_pct(current_cpu_usage(sample)).strip(), cpu_source)
        add("P cluster load", fmt_pct(sample.p_usage_pct).strip(), pm)
        add("E cluster load", fmt_pct(sample.e_usage_pct).strip(), pm)
        add("GPU load", fmt_pct(sample.gpu_usage_pct).strip(), pm)
        add("ANE load", fmt_pct(sample.ane_usage_pct).strip(), pm)
        add("Media load", fmt_pct(sample.media_usage_pct).strip(), pm)
        for label, value in (("P / CPU clock", sample.p_freq_mhz), ("E clock", sample.e_freq_mhz), ("GPU clock", sample.gpu_freq_mhz)):
            add(label, fmt_freq(value), "powermetrics / idle-clock cache")
        for core in sample.cores:
            add(f"{core.label} load", fmt_pct(core.usage_pct).strip(), "powermetrics per-core busy/state-ratio parser")
            add(f"{core.label} clock", fmt_freq(core.freq_mhz), "powermetrics / idle-clock cache")
        add("Thermal pressure", sample.thermal_pressure or "n/a", pm)
        add("Throttled", "unknown" if sample.throttled is None else "yes" if sample.throttled else "no", "parsed explicit throttle/Plimit/pressure signals; not a temperature estimate")
        add("Throttle reasons", ", ".join(sample.throttle_reasons) or "n/a", "parsed active throttle signals")
        add("Perf reasons", ", ".join(sample.performance_limit_reasons) or "n/a", "raw performance-limit reasons; not proof of thermal throttling")
        # This metadata describes the reader group. The model does not retain
        # most per-value source keys; only the explicitly retained PMU group
        # has a dedicated provenance row below.
        add("Temp readers", sample.temperature_source or "not recorded", "recorded reader-group metadata, not per-sensor provenance")
        if sample.ssd_temp_c is not None:
            add("Internal SSD temp", fmt_temp(sample.ssd_temp_c), "NVMe SMART composite temperature (Kelvin), one explicitly internal device; separate cache up to 30s")
        ssd = current_ssd_stats(sample)
        if ssd is not None:
            source = "Apple NVMe SMART; one explicitly internal capable device; acquisition age limited to 30s"
            add("SSD model", ssd.model or "n/a", "IORegistry Device Characteristics; same selected internal device")
            add("SSD serial", ssd.serial_number or "n/a", "IORegistry Device Characteristics; not included in anonymized reports")
            add("SSD warnings", f"0x{ssd.critical_warning:02X}" if ssd.critical_warning is not None else "n/a", source + "; reported warning bits, not an overall health guarantee")
            add("SSD spare", fmt_pct(ssd.available_spare_pct).strip(), source + "; reserved spare capacity, not free filesystem space")
            add("SSD spare threshold", fmt_pct(ssd.spare_threshold_pct).strip(), source)
            add("SSD used", fmt_pct(ssd.percentage_used).strip(), source + "; vendor wear estimate, may exceed 100%; not remaining life")
            add("SSD read total", fmt_ssd_total(ssd.data_units_read), source + "; lifetime host reads in rounded 512000-byte units, decimal TB")
            add("SSD write total", fmt_ssd_total(ssd.data_units_written), source + "; lifetime host writes, not NAND writes or session throughput")
            add("SSD read units", str(ssd.data_units_read) if ssd.data_units_read is not None else "n/a", source + "; unsigned 128-bit counter, units of 512000 bytes")
            add("SSD write units", str(ssd.data_units_written) if ssd.data_units_written is not None else "n/a", source + "; unsigned 128-bit counter, units of 512000 bytes")
            for label, value in (("SSD hours", ssd.power_on_hours), ("SSD unsafe stops", ssd.unsafe_shutdowns),
                                 ("SSD media errors", ssd.media_errors), ("SSD power cycles", ssd.power_cycles),
                                 ("SSD error log", ssd.error_log_entries)):
                add(label, str(value) if value is not None else "n/a", source)
        temp_source = "temperature reader group; exact per-value source not recorded"
        if sample.pmu_temp_source:
            add("PMU sensors", sample.pmu_temp_source, "source of this PMU group; not a system-wide temperature")
        for label, value in (
            ("CPU temp avg", sample.cpu_temp_avg_c), ("CPU temp max", sample.cpu_temp_max_c),
            ("GPU temp avg", sample.gpu_temp_avg_c), ("GPU temp max", sample.gpu_temp_max_c),
            ("PMU temp avg", sample.pmu_temp_avg_c), ("PMU temp max", sample.pmu_temp_max_c),
            ("General temp avg", sample.soc_temp_c), ("General temp max", sample.temp_max_c),
            ("Power supply temp", sample.power_supply_temp_c), ("Airport temp", sample.airport_temp_c),
            ("Trackpad temp", sample.trackpad_temp_c), ("Trackpad act temp", sample.trackpad_actuator_temp_c),
            ("iGPU die temp", sample.gpu_die_temp_c), ("CPU PECI temp", sample.cpu_peci_temp_c),
            ("CPU proximity temp", sample.cpu_proximity_temp_c), ("RAM proximity temp", sample.memory_proximity_temp_c),
            ("PCH die temp", sample.pch_die_temp_c),
        ):
            add(label, fmt_temp(value), temp_source)
        add("Hotspot label", sample.temp_max_source or "n/a", "recorded sensor label, not a reader/source name")
        if sample.fan_rpms:
            for key, rpm in sample.fan_rpms.items():
                add(f"Fan {key[1]}", f"{rpm:.0f} rpm", f"AppleSMC {key}: actual RPM; no left/right assignment")
        else:
            add("Fan", f"{sample.fan_rpm:.0f} rpm" if sample.fan_rpm is not None else "n/a", "powermetrics; exact per-value source not recorded")
        for key, value in sample.raw_smc_temperatures_c.items():
            add(f"SMC {key}", fmt_temp(value), "AppleSMC raw key; hardware assignment unverified; excluded from CPU/GPU summaries and hotspot")
        add("Raw keys", str(sample.raw_keys), "flattened plist leaf fields, not sensor count")
        for name, value in memory_bandwidth_rows(sample):
            add(f"Bandwidth {name.removeprefix('BW ')}", value, "powermetrics bandwidth_counters")
        if sample.warning:
            add("Sampler warning", anonymize_text_paths(sample.warning), "main sampler status")
    add("RAM total", fmt_bytes(memory.total_bytes) if memory.total_bytes > 0 else "n/a", "sysctl hw.memsize")
    add("RAM used", fmt_bytes(memory.used_bytes), "sysctl hw.memsize - vm_stat free - file-backed pages; includes compressor and non-file-backed memory; unavailable counters stay n/a")
    if bandwidth is not None:
        for label, value in (("read", bandwidth.read_bps), ("write", bandwidth.write_bps), ("total", bandwidth.total_bps)):
            add(f"RAM bandwidth {label}", fmt_gb_s(value / 1e9 if value is not None else None),
                bandwidth.source or "IOReport controller byte counters unavailable or awaiting a valid interval")
    add("RAM Free", fmt_bytes(memory.vm_value(memory.free_bytes, "pages free")), "vm_stat: unused free pages only; excludes speculative file data; not memory_pressure free %")
    add("RAM Cache", fmt_bytes(memory.vm_value(memory.cached_bytes, "file-backed pages", "pages purgeable")), "vm_stat: file-backed + purgeable pages; includes speculative pages")
    add("RAM Reclaim", fmt_bytes(memory.reclaimable_bytes), "vm_stat: free (excluding speculative) + file-backed + purgeable; potential reclaimability, not an OS allocation guarantee")
    pressure_pct = memory.pressure_pct
    pressure_source = "100 - memory_pressure system free %" if pressure_pct is not None else "memory_pressure percentage unavailable; no derived fallback"
    add("RAM pressure", fmt_pct(pressure_pct).strip(), pressure_source)
    add("RAM pressure state", memory.pressure_state or "n/a", "generated mock" if getattr(args, "mock", False) else "sysctl kern.memorystatus_vm_pressure_level: 1=Normal, 2=Warn, 4=Critical; independent of the CLI percentage")
    add("RAM system free %", fmt_pct(memory.system_free_pct if pressure_pct is not None else None).strip(), "memory_pressure reported percentage; not the physically unused RAM fraction")
    add("Swap used", fmt_bytes(memory.swap_usage_bytes), "sysctl vm.swapusage")
    add("Battery state", battery_state_text(battery), "IOKit AppleSmartBattery; unsupported means no usable battery state")
    add("Battery charge", fmt_pct(battery.charge_pct).strip(), "IOKit AppleSmartBattery / battery parser")
    add("Battery health", fmt_pct(battery.health_pct).strip(), "IOKit capacity ratio: parsed full capacity / design capacity")
    add("Battery cycles", str(battery.cycle_count) if battery.cycle_count is not None else "n/a", "IOKit AppleSmartBattery")
    add("Battery power", fmt_power(battery.power_mw), "IOKit AppleSmartBattery / voltage-current calculation")
    add("Battery temp", fmt_temp(battery.temperature_c), "IOKit or IOHID fallback; exact per-value source not recorded")
    add("Battery time", fmt_minutes(battery.time_remaining_min), "IOKit time-remaining / average-time fallback")
    for label, value in (("Battery full", battery.max_capacity), ("Battery design", battery.design_capacity)):
        add(label, f"{value} mAh" if value is not None else "n/a", "IOKit AppleSmartBattery / usable-capacity parser")
    usb = usb_to_report_dict(usb_c, include_device_names=True)
    add("Input state", usb["state"], "IOKit AppleSmartBattery + AppleHPMInterface")
    for label, key, measured_key, adapter_detail in (
        ("Input voltage", "voltage", "SystemVoltageIn", "AdapterDetails.AdapterVoltage or Voltage"),
        ("Input current", "current", "SystemCurrentIn", "AdapterDetails.Current or PMUConfiguration"),
        ("Input power", "power", "SystemPowerIn", "reported adapter voltage × current"),
        ("Adapter rating", "adapter_rating", "", ""),
    ):
        sources = {
            "measured": f"PowerTelemetryData.{measured_key}",
            "adapter_details": adapter_detail,
            "pd_contract": "decoded active USB-PD contract",
            "adapter_rating": "reported adapter rating",
            "unavailable": "no usable reading",
        }
        add(label, usb[key], sources[usb[f"{key}_source"]])
    for port in usb["ports"]:
        add(f"{port['label']} link", port["data_link"], "matching HPM active transports or explicit XHCI USB-C identity / unambiguous device location and speed")
        add(f"{port['label']} DP Alt", port["dp_alt_mode"], "matching HPM TransportsActive; not a cable capability test")
        add(f"{port['label']} marker", port.get("cable_type", "no E-marker data"), "public SOP'/SOP'' identity VDOs; missing data does not prove no marker")
        for key, label, source in (
            ("device_product", "device", "USB product descriptor of the uniquely matched direct device"),
            ("device_manufacturer", "maker", "USB manufacturer descriptor; not the cable E-marker vendor"),
            ("device_storage_model", "drive", "Device Characteristics below the same USB device; no hub-child assignment"),
            ("device_capacity", "capacity", "IOMedia.Size of one physical whole device directly below IOBlockStorageDriver; decimal units, not free space or RAID volume size"),
        ):
            if key in port:
                add(f"{port['label']} {label}", str(port[key]), source)
    graph_input_w = usb_c.system_power_w if usb_c.external_connected is not False else None
    add("Graph input power", fmt_watts(graph_input_w), "PowerTelemetryData.SystemPowerIn only; no negotiated/rated-power fallback")
    for port in usb_c.diagnostics:
        add(f"{port.label} liquid", liquid_label(port), port.source or "HPM LDCM reported state; not a physical inspection")
        add(f"{port.label} counters", str(len(port.counters)), "available reported counter fields; unknown controller mapping is explicit in Port diagnostics")
    io_polled, ps_polled = getattr(args, "inspector_polling", (False, False))
    add("I/O polling", "enabled" if io_polled else "not requested by layout", "existing background worker; inspector does not start extra probes")
    for label, value, source in (
        ("Disk read", io_stats.disk_read_bps, "IOBlockStorageDriver byte-counter delta / elapsed time"),
        ("Disk write", io_stats.disk_write_bps, "IOBlockStorageDriver byte-counter delta / elapsed time"),
        ("Network in", io_stats.net_in_bps, "netstat interface-counter delta / elapsed time"),
        ("Network out", io_stats.net_out_bps, "netstat interface-counter delta / elapsed time"),
    ):
        add(label, fmt_rate(value), source)
    add("Process polling", "enabled" if ps_polled else "not requested by layout", "existing process workers; inspector does not start extra probes")
    received = bool(processes) or (ps_polled and getattr(args, "inspector_process_received", False))
    add("Process rows", str(len(processes)) if received else "n/a", "/bin/ps snapshot; no process identities are shown here")
    add("Process GPU rows", str(sum(p.gpu_pct is not None for p in processes)) if received else "n/a", "powermetrics process-GPU counters matched by PID; availability count, not load")
    add("Process CPU power rows", str(sum(p.cpu_power_mw is not None for p in processes)) if received else "n/a", "libproc ri_energy_nj delta / monotonic interval; Apple's attributed CPU-energy estimate, excludes GPU/RAM/ANE; readable processes only")
    add("Process MEM rows", str(sum(p.memory_bytes is not None for p in processes)) if received else "n/a", "generated mock" if getattr(args, "mock", False) else "libproc RUSAGE_INFO_V0 ri_phys_footprint, bytes; PID/start identity checked; unavailable is not RSS")
    add("Process RAM%", "MEM / RAM total" if any(p.memory_pct is not None for p in processes) else "n/a", "kernel physical footprint / sysctl hw.memsize; RSS is retained in process details and recording")
    for warning in side_warnings:
        add("Worker warning", anonymize_text_paths(str(warning)), "background worker status")
    return rows


def draw_data_sources_overlay(win: curses.window, colors: dict[str, int], rows: list[tuple[str, str, str]], selected: int, *, title: str = "DATA SOURCES · read-only", hint: str = "Last received values; n/a does not prove unsupported", navigation: str = "Up/Down scroll · Esc back to menu") -> None:
    max_y, max_x = win.getmaxyx()
    h, w = min(max_y - 4, 28), min(max_x - 4, 110)
    if h < 10 or w < 44:
        return
    y, x = max(1, (max_y - h) // 2), max(1, (max_x - w) // 2)
    fill_rect(win, y, x, h, w, colors["fg"])
    draw_box(win, y, x, h, w, title[:w - 6], colors["accent"], rounded=colors.get("rounded_borders", True))
    safe_addstr(win, y + 1, x + 2, fit_terminal_text(win, hint, w - 4), colors["muted"])
    safe_addstr(win, y + 2, x + 2, f"{'Value':<20} {'Reading':<22} Source"[:w - 4], colors["bold"])
    selected = int(clamp(selected, 0, max(0, len(rows) - 1)))
    count = h - 7
    offset = max(0, min(selected - count // 2, len(rows) - count))
    for index, (label, value, source) in enumerate(rows[offset:offset + count], offset):
        attr = selected_text_attr(colors) if index == selected else colors["fg"]
        if index == selected:
            safe_addstr(win, y + 3 + index - offset, x + 1, ">", attr)
        # Keep field positions independent of Unicode character count.
        row_text = f"{fit_terminal_text(win, label, 20, pad=True)} {fit_terminal_text(win, value, 22, pad=True)} {source}"
        safe_addstr(win, y + 3 + index - offset, x + 2, fit_terminal_text(win, row_text, w - 4), attr)
    if rows:
        encoding = getattr(win, "encoding", None) or getattr(sys.stdout, "encoding", None)
        source = encoding_safe_text(rows[selected][2], encoding)
        safe_addstr(win, y + h - 4, x + 2, fit_terminal_text(win, f"{selected + 1}/{len(rows)} {rows[selected][0]}", w - 4), colors["muted"])
        for line in range(2):
            while source and (unicodedata.combining(source[0]) or unicodedata.category(source[0]) in {"Mn", "Me"}):
                source = source[1:]
            chunk = fit_terminal_text(win, source, w - 4)
            safe_addstr(win, y + h - 3 + line, x + 2, chunk, colors["fg"])
            source = source[len(chunk):]
    safe_addstr(win, y + h - 1, x + 2, fit_terminal_text(win, navigation, w - 4), colors["muted"])


def menu_categories(*, root: bool = False) -> tuple[OverlayCategory, ...]:
    return tuple(OverlayCategory(key, title, tuple(item for item in items if root or item != "allow_root_kill"))
                 for key, title, items in (
        ("appearance", "Appearance & layout", ("theme", "layout", "rounded_borders", "show_ssd", "tailor")),
        ("graphs", "Graphs", ("graph_view", "upper_power", "lower_power", "load_view", "show_io", "upper_io", "lower_io", "graph_hold", "graph_hover", "graph_history_minutes")),
        ("processes", "Processes", ("process_panel", "process_sort", "process_filter")),
        ("ports", "Battery & ports", ("charge_panel", "diagnostics_in_cycle", "port_diagnostics")),
        ("alerts", "Alerts", ("alert_temp", "alert_swap", "alert_battery")),
        ("system", "System & data", ("interval", "sources", "revoke_sudo_on_exit", "allow_root_kill")),
    ))


HELP_ITEMS = {
    "quit": ("q", "Quit", "On the dashboard: close Asmond. In an overlay: return first."),
    "help": ("? / Esc", "Help", "Close help; Esc from a topic returns to the category list first."),
    "menu": ("m", "Settings", "Open categorized settings; changes are saved automatically. A visible Not saved notice means changes are active only for this session; s retries saving."),
    "pages": ("PgUp/PgDn", "Menu & help pages", "Move one visible page in the active pane, stopping at its ends. Up/Down still wraps. Wheel over a visible pane selects or scrolls without changing settings; Graph hover must be enabled."),
    "focus": ("Tab / Shift-Tab", "Focus", "Cycle visible interactive panels. Arrows act on the focused panel."),
    "interval": ("+ / -", "Interval", "Change the sampler interval. The header shows the current value."),
    "theme": ("t", "Theme", "Cycle color themes."),
    "layout": ("v", "Layout", "Cycle Full, Compact, Focus and Tailor layouts."),
    "borders": ("m > Appearance & layout", "Rounded borders", "Choose rounded or square corners to suit your terminal font. This does not change the layout."),
    "ssd": ("m > Appearance & layout", "SSD details", "Show the internal SSD summary above Disk/Net. It needs Small rows, enough load-panel space and fresh SSD data. Thermals keeps SSD temperature when the summary is off."),
    "graph_view": ("m > Graphs", "Graph view", "Choose Power history or Charging history for the existing wide graph. Charging uses reported input and signed battery power, not the charger rating."),
    "history": ("m > Graphs", "Graph history", "Retain 5, 10 or 30 minutes in bounded RAM. Default: 10. Reducing the limit discards older samples; no history file is created."),
    "hold": ("h", "Graph hold", "Hold/resume graphs; other values stay live."),
    "upper": ("S/C/G/A", "Upper power", "Select SoC/package, CPU, GPU or ANE for the upper graph."),
    "lower": ("s/c/g/a", "Lower power", "Select SoC/package, CPU, GPU or ANE for the lower graph."),
    "cycle": ("u / n", "Power cycle", "Cycle upper/lower power graph sources."),
    "load": ("L", "Load view", "Choose Small rows or Large graph for CPU/GPU averages. The SSD summary needs Small rows and sufficient space."),
    "io": ("d", "Disk/Net", "Show or hide the compact I/O graph."),
    "io_sources": ("i / o", "I/O source", "Cycle upper/lower Disk/Net graph sources."),
    "reset": ("r", "Reset peaks", "Clear power history and peaks; other graph histories remain."),
    "panel": ("p", "Process panel", "Cycle hidden, left and right where the layout allows. Tailor uses its assigned fields."),
    "select": ("Up/Down", "Select process", "Move through processes; selection wraps at both ends."),
    "sort": ("Left/Right", "Sort", "Change sort column while the process table has focus."),
    "filter": ("Enter on COMMAND", "Live filter", "Type a name or exact PID. Enter keeps, Esc undoes. Shortcut letters are text while editing."),
    "term": ("k, k", "Process TERM", "The second press confirms TERM. Esc, moving selection or changing focus cancels confirmation."),
    "root_kill": ("m > System & data", "Root kill", "Only shown in an explicitly elevated dashboard; off by default. Normal process actions use the current user permissions and confirmed TERM."),
    "memory": ("MEM / RSS", "Process memory", "MEM is the native physical footprint; RAM% uses MEM. Resident pages (RSS) stay in the details."),
    "tailor": ("T", "Tailor", "Open profiles, layout grids and panel assignments directly."),
    "tailor_move": ("Up/Down", "Select field", "Select an editor row; navigation wraps at both ends."),
    "tailor_change": ("Left/Right", "Change value", "Cycle profiles, grids, fields, panel types and detail levels."),
    "tailor_apply": ("Enter", "Apply action", "Rename, duplicate, delete, copy, swap or reset. Destructive edits ask for confirmation."),
    "tailor_numbers": ("1-7", "Field shortcut", "Select an existing field of the current grid."),
    "tailor_back": ("Esc / T", "Return", "Close Tailor. While editing a name or confirming an action, Esc cancels that step first."),
    "charge": ("b", "Charge panel", "cycle Battery/Input/Cable"),
    "port_focus": ("Tab / Shift-Tab", "Panel focus", "Switch to a visible multi-port Cable card or opened Port diagnostics."),
    "ports": ("Left/Right", "Switch port", "Select a connection in the focused Cable or Port diagnostics card."),
    "port_scroll": ("Up/Down", "Port details", "Scroll the focused Port diagnostics card."),
    "port_open": ("m", "Port diagnostics", "Battery & ports opens the detailed read-only card and controls its b/Focus placement."),
    "port_back": ("Esc", "Close details", "Return from an opened Port diagnostics card."),
    "hover": ("Pointer", "Graph values", "Hover near plotted dots/bars for one stored reading. Enable Graph hover under Graphs."),
    "wheel": ("Mouse wheel", "Pane scroll", "Select/scroll the visible process table or menu/help pane under the pointer; stop at the ends. Scrolling never changes a setting. Graph hover must be enabled."),
    "terminal": ("Cmd+R (Terminal)", "Select / copy", "Apple Terminal function: toggle Allow Mouse Reporting, select text and copy with Cmd+C; toggle back for hover."),
    "iterm": ("Option-drag", "iTerm2 selection", "Terminal function: select text while mouse reporting is enabled."),
    "mouse_off": ("m", "Mouse reporting", "Graphs > Graph hover off releases mouse reporting to the terminal."),
    "sources": ("m > System & data", "Data sources", "Inspect received values and their source descriptions. Up/Down scrolls; Esc returns. The inspector starts no extra probe or privilege request."),
    "alerts": ("m > Alerts", "Alert thresholds", "Set the high-temperature, swap-used and battery-drain thresholds. These control status warnings; they do not control fans or charging."),
    "sudo_exit": ("m > System & data", "Revoke sudo on exit", "Optional and off by default. After live dashboard cleanup, sudo -k invalidates the current sudo timestamp. Its scope follows sudo policy. Forced termination cannot run cleanup; mock and root UI ignore the option."),
}
HELP_CATEGORIES = (
    OverlayCategory("basics", "Getting started", ("quit", "help", "menu", "pages", "focus", "interval", "theme", "layout", "borders", "ssd")),
    OverlayCategory("graphs", "Graphs", ("graph_view", "hold", "upper", "lower", "cycle", "load", "io", "io_sources", "history", "reset")),
    OverlayCategory("processes", "Processes", ("panel", "select", "sort", "filter", "term", "memory", "root_kill")),
    OverlayCategory("tailor", "Tailor", ("tailor", "tailor_move", "tailor_change", "tailor_apply", "tailor_numbers", "tailor_back")),
    OverlayCategory("ports", "Battery & ports", ("charge", "port_focus", "ports", "port_scroll", "port_open", "port_back")),
    OverlayCategory("mouse", "Mouse & copying", ("hover", "wheel", "terminal", "iterm", "mouse_off")),
    OverlayCategory("system", "System & alerts", ("sources", "alerts", "sudo_exit")),
)
MENU_HELP_ITEMS = {
    "theme": "theme", "layout": "layout", "rounded_borders": "borders", "show_ssd": "ssd", "tailor": "tailor",
    "graph_view": "graph_view", "upper_power": "upper", "lower_power": "lower", "load_view": "load",
    "show_io": "io", "upper_io": "io_sources", "lower_io": "io_sources", "graph_hold": "hold",
    "graph_hover": "hover", "graph_history_minutes": "history", "process_panel": "panel",
    "process_sort": "sort", "process_filter": "filter", "charge_panel": "charge",
    "diagnostics_in_cycle": "port_open", "port_diagnostics": "port_open",
    "alert_temp": "alerts", "alert_swap": "alerts", "alert_battery": "alerts",
    "interval": "interval", "sources": "sources", "revoke_sudo_on_exit": "sudo_exit", "allow_root_kill": "root_kill",
}


def help_entry_lines(item: str, width: int, diagnostics: bool) -> list[tuple[str, bool]]:
    key, action, note = HELP_ITEMS[item]
    if item == "charge" and diagnostics:
        note += "/Port diagnostics"
    return ([(line, True) for line in textwrap.wrap(f"{key}  {action}", max(1, width), break_on_hyphens=False)]
            + [(line, False) for line in textwrap.wrap(note, max(1, width), break_on_hyphens=False)])


def help_lines(navigation: CategoryNavigation, width: int, diagnostics: bool) -> list[tuple[str, bool]]:
    lines = []
    for item in navigation.current.items:
        lines.extend(help_entry_lines(item, width, diagnostics))
        lines.append(("", False))
    return lines[:-1]


def menu_help_navigation(item_id: str, rows: int, columns: int, diagnostics: bool) -> CategoryNavigation:
    """Open the matching article without touching the settings selection."""
    item = MENU_HELP_ITEMS[item_id]
    category = next(i for i, group in enumerate(HELP_CATEGORIES) if item in group.items)
    navigation = CategoryNavigation(HELP_CATEGORIES, category=category, in_content=True)
    _frame, _side, content = overlay_geometry(rows, columns, navigation, help_page=True)
    offset = 0
    for preceding in navigation.current.items:
        if preceding == item:
            break
        offset += len(help_entry_lines(preceding, content.w, diagnostics)) + 1
    navigation.positions[navigation.current.key] = offset
    return navigation


def overlay_geometry(rows: int, columns: int, navigation: CategoryNavigation, *, help_page: bool = False) -> tuple[Rect, Rect, Rect]:
    # Help height is capped; every document line remains reachable by scrolling.
    count = 21 if help_page else max(6, len(navigation.current.items))
    return category_overlay_geometry(rows, columns, count, help_page=help_page)


def help_scroll_count(rows: int, columns: int, navigation: CategoryNavigation, diagnostics: bool, *, contextual: bool = False) -> int:
    _frame, _sidebar, content = overlay_geometry(rows, columns, navigation, help_page=True)
    # Contextual articles start at the top even near the document's end.
    visible_rows = 1 if contextual else content.h
    return max(1, len(help_lines(navigation, content.w, diagnostics)) - visible_rows + 1)


def scroll_category_overlay(rows: int, columns: int, navigation: CategoryNavigation,
                            events: list[tuple[int, int, int]], *, help_page: bool = False,
                            diagnostics: bool = True, contextual: bool = False) -> None:
    """Wheel input belongs only to the visible pane under the pointer."""
    frame, sidebar, content = overlay_geometry(rows, columns, navigation, help_page=help_page)
    if frame.h < 8 or frame.w < 36 or not content.h:
        return
    split = sidebar.x != content.x
    for x, y, step in events:
        if not step:
            continue
        pane = next((rect for rect in (sidebar, content)
                     if rect.x <= x < rect.x + rect.w and rect.y <= y < rect.y + rect.h), None)
        if pane is None:
            continue
        if split:
            navigation.in_content = pane == content
        count = help_scroll_count(rows, columns, navigation, diagnostics, contextual=contextual) if help_page else None
        navigation.move(step, content_count=count, wrap=False)


def draw_category_frame(win: curses.window, colors: dict[str, int], navigation: CategoryNavigation, *, help_page: bool = False, return_to_menu: bool = False) -> tuple[Rect, Rect] | None:
    frame, sidebar, content = overlay_geometry(*win.getmaxyx(), navigation, help_page=help_page)
    title = "HELP" if help_page else "MENU"
    fill_rect(win, frame.y, frame.x, frame.h, frame.w, colors["fg"])
    draw_box(win, frame.y, frame.x, frame.h, frame.w, title, colors["accent"], rounded=colors.get("rounded_borders", True))
    if frame.h < 8 or frame.w < 36:
        safe_addstr(win, frame.y, frame.x, fit_terminal_text(win, title + " · enlarge terminal", frame.w), colors["muted"])
        return None
    split = sidebar.x != content.x
    selection = selected_text_attr(colors)
    if split or not navigation.in_content:
        safe_addstr(win, frame.y + 1, sidebar.x, "Categories", selection if not navigation.in_content else colors["muted"])
        offset = max(0, min(navigation.category - sidebar.h // 2, len(navigation.categories) - sidebar.h))
        for row, category in enumerate(navigation.categories[offset:offset + sidebar.h], offset):
            active = row == navigation.category
            attr = selection if active and not navigation.in_content else colors["fg"] if active else colors["muted"]
            text = ("> " if active else "  ") + category.title
            safe_addstr(win, sidebar.y + row - offset, sidebar.x, fit_terminal_text(win, text, sidebar.w), attr)
    if split or navigation.in_content:
        safe_addstr(win, frame.y + 1, content.x, fit_terminal_text(win, navigation.current.title, content.w), selection if navigation.in_content else colors["muted"])
    footer = "Up/Down select · Enter open · Tab content · Esc close"
    if navigation.in_content:
        footer = "Up/Down scroll · Tab categories · Esc back · ? close" if help_page else "Up/Down select · Left/Right change · Esc back · m close"
    if help_page and return_to_menu:
        footer = "Up/Down scroll · Tab categories · Esc / ? settings" if navigation.in_content else "Up/Down select · Enter open · Esc / ? settings"
    elif not help_page:
        footer += " · ? help"
    footer += " · PgUp/PgDn page"
    if len(footer) > frame.w - 4:
        footer = "Up/Down · PgUp/PgDn · Enter open · Esc close"
        if navigation.in_content:
            footer = "Up/Down / PgUp/PgDn · Esc back" if help_page else "Left/Right change · PgUp/PgDn · Esc back · ? help"
        if help_page and return_to_menu:
            footer = "Up/Down / PgUp/PgDn · Esc / ? settings"
    if len(footer) > frame.w - 4:
        footer = "PgUp/PgDn · Enter · Esc close"
        if navigation.in_content:
            footer = "PgUp/PgDn · Esc back · ? close" if help_page else "PgUp/PgDn · Esc back · ? help"
        if help_page and return_to_menu:
            footer = "PgUp/PgDn · Esc / ? settings"
    safe_addstr(win, frame.y + frame.h - 2, frame.x + 2, fit_terminal_text(win, footer, frame.w - 4), colors["muted"])
    return frame, content


def draw_help_overlay(win: curses.window, colors: dict[str, int], navigation: CategoryNavigation | None = None, *, return_to_menu: bool = False) -> None:
    navigation = navigation or CategoryNavigation(HELP_CATEGORIES)
    geometry = draw_category_frame(win, colors, navigation, help_page=True, return_to_menu=return_to_menu)
    if geometry is None:
        return
    frame, content = geometry
    if frame.w < 92 and not navigation.in_content:
        return
    lines = help_lines(navigation, content.w, colors.get("diagnostics_in_cycle", True))
    offset = min(navigation.position, max(0, len(lines) - (1 if return_to_menu else content.h)))
    for row, (line, heading) in enumerate(lines[offset:offset + content.h]):
        attr = colors["accent"] | curses.A_BOLD if heading else colors["fg"]
        safe_addstr(win, content.y + row, content.x, fit_terminal_text(win, line, content.w), attr)
    if len(lines) > content.h:
        hint = f"Lines {offset + 1}-{min(len(lines), offset + content.h)}/{len(lines)}"
        safe_addstr(win, frame.y + frame.h - 3, content.x, fit_terminal_text(win, hint, content.w), colors["muted"])


def menu_value_text(
    item_id: str,
    args: argparse.Namespace,
    upper_power_mode: str,
    lower_power_mode: str,
    upper_io_mode: str,
    lower_io_mode: str,
    load_view: str,
    process_panel: str,
    process_sort: str,
    charge_panel: str,
    sample: MetricSample | None = None,
) -> str:
    if item_id == "theme":
        return args.theme
    if item_id == "layout":
        return args.layout
    if item_id == "interval":
        return interval_text(args.interval)
    if item_id == "show_io":
        return "on" if args.show_io else "off"
    if item_id in ("rounded_borders", "graph_hover", "show_ssd"):
        return "on" if getattr(args, item_id, True) else "off"
    if item_id == "revoke_sudo_on_exit":
        return "on" if getattr(args, item_id, False) else "off"
    if item_id == "graph_history_minutes":
        return f"{getattr(args, item_id, 10)} min"
    if item_id == "diagnostics_in_cycle":
        return {"off": "off", "focus": "Focus", "cycle": "in b", "both": "both"}[diagnostics_placement(args)]
    if item_id == "graph_view":
        return "Charging history" if getattr(args, "graph_view", "power") == "charging" else "Power history"
    if item_id == "graph_hold":
        return "held" if getattr(args, "held_graphs", None) is not None else "live"
    if item_id == "process_filter":
        return getattr(args, "process_filter", "") or "all processes"
    if item_id in ("port_diagnostics", "tailor"):
        return "open >"
    if item_id == "upper_power":
        return selected_power_label(upper_power_mode, sample)
    if item_id == "lower_power":
        return selected_power_label(lower_power_mode, sample)
    if item_id == "upper_io":
        return IO_MODE_LABELS.get(upper_io_mode, upper_io_mode)
    if item_id == "lower_io":
        return IO_MODE_LABELS.get(lower_io_mode, lower_io_mode)
    if item_id == "load_view":
        return "Large graph" if load_view == "graph" else "Small rows"
    if item_id == "process_panel":
        return process_panel
    if item_id == "process_sort":
        return process_sort
    if item_id == "charge_panel":
        return "power input" if charge_panel == "usb" else charge_panel
    if item_id == "allow_root_kill":
        return "on" if bool(getattr(args, "allow_root_kill", False)) else "off"
    if item_id == "alert_temp":
        return fmt_temp(float(args.alert_temp_c))
    if item_id == "alert_swap":
        return f"{float(args.alert_swap_gib):.2f} GiB"
    if item_id == "alert_battery":
        return f"{float(args.alert_battery_drain_w):.1f} W"
    if item_id == "sources":
        return "open >"
    return ""


def menu_setting_note(
    item_id: str, args: argparse.Namespace, load_view: str,
    layout: DashboardLayout, sample: MetricSample | None,
) -> str:
    """Explain visibility from the rendered placement, never by probing sensors."""
    loads = [placement for placement in layout.panels if placement.panel_id == "load"]
    graph = any(placement.panel_id == "power_graph" for placement in layout.panels)
    if item_id == "process_panel" and args.layout != "full":
        return "Tailor uses assigned fields; edit them with T." if args.layout == "custom" else "Process placement applies to the Full layout."
    if item_id == "show_io" and args.layout in ("custom", "focus"):
        return "Tailor uses its assigned Disk/Net fields." if args.layout == "custom" else "Disk/Net is available in Full, Compact or a Tailor field."
    if item_id in ("graph_view", "upper_power", "lower_power"):
        if not graph:
            return "Hidden: this layout has no Power graph."
        if item_id != "graph_view" and getattr(args, "graph_view", "power") == "charging":
            return "Applies to Power history; Graph view is currently Charging history."
    if item_id not in ("show_ssd", "load_view"):
        return ""
    if item_id == "show_ssd" and not getattr(args, "show_ssd", True):
        return "Summary off; SSD temperature remains available in Thermals."
    if sample is None:
        return "Waiting for the first sample."
    if not loads:
        return "Hidden: this layout has no CPU/GPU load panel."
    held = getattr(args, "held_graphs", None)
    core_count = len((held.sample if held else sample).cores) or 2
    usable = [p for p in loads if p.rect.h >= 5 and p.rect.w >= 34]
    if item_id == "load_view":
        if not usable:
            return "Hidden: the load panel needs more space."
        if load_view == "graph" and not any(load_panel_rows(p.rect.h, core_count, load_view,
                layout.left_io_panel and p.slot == "lower_left").footer_h >= 5 for p in usable):
            return "Large graph needs more space; showing Small rows."
        return ""
    if load_view != "rows":
        return "Hidden: choose Small rows under Load view."
    if not args.show_io:
        return "Hidden: Disk/Net is off."
    combined = [p for p in usable if layout.left_io_panel and p.slot == "lower_left"]
    if not combined:
        return "Hidden: the summary needs a combined load/Disk/Net panel in Full or Compact."
    if not any(ssd_summary_fits(p.rect.w - 4) and (budget := load_panel_rows(p.rect.h, core_count, load_view, True)).io_h
               and budget.footer_h >= 10 for p in combined):
        return "Hidden: the load panel needs more space for SSD details."
    if current_ssd_stats(sample) is None:
        return "Waiting for fresh internal SSD data; temperature may still be available."
    return "Visible above Disk/Net. SSD temperature also stays in Thermals."


def draw_menu_overlay(
    win: curses.window,
    colors: dict[str, int],
    args: argparse.Namespace,
    selected: int,
    upper_power_mode: str,
    lower_power_mode: str,
    upper_io_mode: str,
    lower_io_mode: str,
    load_view: str,
    process_panel: str,
    process_sort: str,
    charge_panel: str,
    sample: MetricSample | None = None,
    *,
    layout: DashboardLayout | None = None,
) -> None:
    navigation = getattr(args, "menu_navigation", None)
    if navigation is None:
        navigation = CategoryNavigation(menu_categories(root=os.geteuid() == 0))
        navigation.select_item(MENU_ITEMS[selected][0])
    palette = dict(colors, rounded_borders=getattr(args, "rounded_borders", True))
    geometry = draw_category_frame(win, palette, navigation)
    if geometry is None:
        return
    frame, content = geometry
    error = getattr(args, "settings_save_error", "")
    if error:
        safe_addstr(win, frame.y + frame.h - 4, frame.x + 2,
                    fit_terminal_text(win, "Not saved · s retry", frame.w - 4), colors["bad"])
        safe_addstr(win, frame.y + frame.h - 3, frame.x + 2, fit_terminal_text(win, error, frame.w - 4), colors["muted"])
    if frame.w < 92 and not navigation.in_content:
        return
    entries = {item_id: (label, desc) for item_id, label, desc in MENU_ITEMS}
    index = min(navigation.position, len(navigation.current.items) - 1)
    offset = max(0, min(index - content.h // 2, len(navigation.current.items) - content.h))
    value_w = min(22, max(10, content.w // 3))
    label_w = max(1, content.w - value_w - 3)
    selection = selected_text_attr(colors)
    for row, item_id in enumerate(navigation.current.items[offset:offset + content.h], offset):
        active = row == index and navigation.in_content
        label, _description = entries[item_id]
        value = menu_value_text(item_id, args, upper_power_mode, lower_power_mode, upper_io_mode,
                                lower_io_mode, load_view, process_panel, process_sort, charge_panel, sample)
        line = f"{'>' if active else ' '} {fit_terminal_text(win, label, label_w, pad=True)} {fit_terminal_text(win, value, value_w)}"
        safe_addstr(win, content.y + row - offset, content.x, line, selection if active else colors["fg"])
    if layout is None:
        layout = dashboard_layout(*win.getmaxyx(), args.layout, args.show_io, process_panel,
                                  getattr(args, "custom_layout", {}), charge_panel,
                                  getattr(args, "custom_grid", "classic"), getattr(args, "custom_show_graph", True))
    description = menu_setting_note(navigation.item_id, args, load_view, layout, sample) or entries[navigation.item_id][1]
    if not error:
        for row, line in enumerate(textwrap.wrap(description, frame.w - 4, break_on_hyphens=False)[:2]):
            safe_addstr(win, frame.y + frame.h - 4 + row, frame.x + 2, fit_terminal_text(win, line, frame.w - 4), colors["muted"])


def tailor_menu_value_text(item_id: str, args: argparse.Namespace) -> str:
    grid = normalize_custom_grid(getattr(args, "custom_grid", "classic"))
    slot_id = getattr(args, "custom_slot", custom_grid_slot_ids(grid)[0])
    config = custom_slot_config(getattr(args, "custom_layout", {}), slot_id, grid)
    if item_id == "profile":
        profiles = getattr(args, "custom_profiles", {})
        keys = tuple(profiles)
        active = getattr(args, "custom_profile", "default")
        index = keys.index(active) + 1 if active in keys else 1
        name = clean_custom_name(getattr(args, "custom_name", "")) or "Default"
        return f"{name} ({index}/{max(1, len(keys))})"
    if item_id == "grid":
        return CUSTOM_GRID_SPECS[grid].title
    if item_id == "graph":
        return "shown" if getattr(args, "custom_show_graph", True) else "hidden"
    if item_id == "slot":
        return f"{tailor_slot_number(slot_id, grid)} {custom_slot_label(slot_id, grid)}"
    if item_id == "panel":
        return PANEL_SPECS[config["panel"]].title
    if item_id == "detail":
        levels = detail_levels_for_panel(config["panel"])
        return config["detail"] + (" (fixed)" if len(levels) == 1 else "")
    if item_id == "name":
        return "Enter to rename"
    if item_id == "duplicate":
        return "Enter to create a copy"
    if item_id == "delete":
        return "last profile (protected)" if len(getattr(args, "custom_profiles", {})) <= 1 else "Enter to delete this profile"
    if item_id in ("swap", "copy"):
        target = getattr(args, "tailor_target", custom_grid_slot_ids(grid)[1])
        return f"{tailor_slot_number(target, grid)} {custom_slot_label(target, grid)}"
    if item_id == "reset":
        return "Enter to reset this grid"
    return ""


def draw_tailor_overlay(
    win: curses.window,
    layout: DashboardLayout,
    colors: dict[str, int],
    args: argparse.Namespace,
    menu_visible: bool,
    menu_selected: int,
    name_buffer: str,
    name_editing: bool,
    grid_menu_visible: bool = False,
) -> None:
    # One directly opened editor; the legacy visibility arguments are retained
    # for renderer callers, not as additional navigation layers.
    grid = normalize_custom_grid(getattr(args, "custom_grid", "classic"))
    slots = custom_grid_slot_ids(grid)
    selected_slot = getattr(args, "custom_slot", slots[0])
    for slot_id in slots:
        placement = layout.slot(slot_id)
        if placement is not None:
            attr = colors["warn"] if slot_id == selected_slot else colors["accent"]
            safe_addstr(win, placement.rect.y, placement.rect.x + 1, str(tailor_slot_number(slot_id, grid)), attr | curses.A_BOLD)
    max_y, max_x = win.getmaxyx()
    placement = layout.slot(selected_slot)
    anchor = placement.rect if placement is not None else None
    rect = tailor_menu_rect(max_y, max_x, anchor)
    fill_rect(win, rect.y, rect.x, rect.h, rect.w, colors["fg"])
    draw_box(win, rect.y, rect.x, rect.h, rect.w, "TAILOR", colors["accent"], rounded=colors.get("rounded_borders", True))
    size = f"{anchor.w}x{anchor.h}" if anchor else "hidden at this size"
    safe_addstr(win, rect.y + 1, rect.x + 2, f"Field {tailor_slot_number(selected_slot, grid)} · {size}"[:rect.w - 4], colors["muted"])
    columns, rows = custom_grid_dimensions(grid, max_x)
    shape = "Full dashboard · 7 slots" if grid == "classic" else f"{columns} columns · {rows} rows · {len(slots)} slots"
    safe_addstr(win, rect.y + 2, rect.x + 2, shape[:rect.w - 4], colors["muted"])
    labels = (
        "Profile", "Layout grid", "Power graph", "Field", "Custom panel", "Custom detail",
        "Rename profile", "Duplicate profile", "Delete profile", "Swap with field", "Copy to field", "Reset grid",
    )
    visible_rows = max(0, rect.h - 7)
    selected = int(clamp(menu_selected, 0, len(TAILOR_MENU_ITEMS) - 1))
    offset = max(0, min(selected - visible_rows // 2, len(TAILOR_MENU_ITEMS) - visible_rows))
    label_w = 17
    for row, idx in enumerate(range(offset, min(offset + visible_rows, len(TAILOR_MENU_ITEMS)))):
        item_id = TAILOR_MENU_ITEMS[idx]
        active = idx == selected
        attr = selected_text_attr(colors) if active else colors["fg"]
        value = tailor_menu_value_text(item_id, args)
        if item_id == "name" and name_editing:
            value = terminal_text_tail(win, name_buffer, max(0, rect.w - label_w - 8)) + "_"
        text = f"{'>' if active else ' '} {labels[idx]:<{label_w}} {value}"
        safe_addstr(win, rect.y + 3 + row, rect.x + 2, fit_terminal_text(win, text, rect.w - 4), attr)
    config = custom_slot_config(getattr(args, "custom_layout", {}), selected_slot, grid)
    hint_w, hint_h = panel_size_hint(config["panel"], config["detail"], anchor.w if anchor else 0)
    message = "Profiles keep separate assignments"
    attr = colors["muted"]
    if anchor is None:
        message, attr = "Slot hidden; enlarge terminal", colors["warn"]
    elif anchor.w < hint_w:
        message, attr = f"Small slot; needs at least {hint_w} columns", colors["warn"]
    elif anchor.h < hint_h:
        message, attr = f"Small slot; needs {hint_h} rows at this width", colors["warn"]
    if TAILOR_MENU_ITEMS[selected] == "profile" and len(getattr(args, "custom_profiles", {})) <= 1:
        safe_addstr(win, rect.y + rect.h - 4, rect.x + 2, "One profile; use 'Duplicate profile' to add one"[:rect.w - 4], colors["muted"])
    safe_addstr(win, rect.y + rect.h - 3, rect.x + 2, message[:rect.w - 4], attr)
    confirm = getattr(args, "tailor_confirm", "")
    if confirm:
        question = {"reset": "Reset this grid?", "delete": "Delete this profile?"}.get(confirm, "Overwrite field?")
        safe_addstr(win, rect.y + rect.h - 2, rect.x + 2, f"{question} Enter yes · Esc cancel"[:rect.w - 4], colors["warn"])
    else:
        safe_addstr(win, rect.y + rect.h - 2, rect.x + 2, "Up/Down select · Left/Right change"[:rect.w - 4], colors["muted"])
    footer = "Enter apply · Esc close"
    if name_editing:
        footer = "Type name · Enter save · Esc cancel"
    safe_addstr(win, rect.y + rect.h - 1, rect.x + 2, footer[:rect.w - 4], colors["muted"])


def draw_modal_overlays(
    win: curses.window,
    colors: dict[str, int],
    args: argparse.Namespace,
    help_visible: bool,
    menu_visible: bool,
    menu_selected: int,
    upper_power_mode: str,
    lower_power_mode: str,
    upper_io_mode: str,
    lower_io_mode: str,
    load_view: str,
    process_panel: str,
    process_sort: str,
    charge_panel: str,
    sample: MetricSample | None = None,
    *,
    layout: DashboardLayout | None = None,
) -> None:
    if help_visible:
        draw_help_overlay(win, colors, getattr(args, "help_navigation", None), return_to_menu=getattr(args, "help_return_menu", False))
    if menu_visible:
        draw_menu_overlay(
            win,
            colors,
            args,
            menu_selected,
            upper_power_mode,
            lower_power_mode,
            upper_io_mode,
            lower_io_mode,
            load_view,
            process_panel,
            process_sort,
            charge_panel,
            sample,
            layout=layout,
        )


def thermal_hotspot(sample: MetricSample) -> tuple[float | None, str | None]:
    candidates = physical_temperature_candidates(sample)
    if sample.temp_max_source:
        candidates.append((sample.temp_max_c, sample.temp_max_source))
    return hottest_named_temperature(candidates)


def thermal_value_offset(rows: list[tuple[str, str]], width: int) -> int:
    longest_label = max((len(name) for name, _value in rows), default=0)
    gap = max(2, min(10, max(7, width // 3)) - 6)
    return min(max(1, width - 1), longest_label + gap)


def draw_thermal_rows(
    win: curses.window,
    y: int,
    x: int,
    h: int,
    w: int,
    rows: list[tuple[str, str]],
    sample: MetricSample,
    colors: dict[str, int],
) -> None:
    value_offset = thermal_value_offset(rows, w)
    for idx, (name, value) in enumerate(rows[: max(0, h)]):
        label_attr = colors["muted"]
        if name == "Throttle":
            value_attr = colors["bad"]
        elif name == "Perf reason":
            value_attr = colors["muted"]
        else:
            value_attr = color_for_thermal(sample, colors)
        safe_addstr(win, y + idx, x, name[: max(1, value_offset - 1)], label_attr)
        safe_addstr(win, y + idx, x + value_offset, fit_terminal_text(win, value, max(1, w - value_offset)), value_attr)


def draw_thermals_panel(
    win: curses.window,
    placement: PanelPlacement,
    sample: MetricSample,
    battery: BatteryStats,
    colors: dict[str, int],
) -> None:
    del battery
    rect = placement.rect
    draw_box(win, rect.y, rect.x, rect.h, rect.w, "THERMALS", color_for_thermal(sample, colors), rounded=colors.get("rounded_borders", True))
    throttle_text = "yes" if sample.throttled else "no" if sample.throttled is False else "unknown"
    state_rows: list[tuple[str, str]] = [
        ("Pressure", sample.thermal_pressure or "n/a"),
        ("Throttled", throttle_text),
    ]
    hot_value, hot_source = thermal_hotspot(sample)
    if hot_value is not None and hot_source is not None:
        if hot_source == "AppleSMC + IOHID":
            hot_source_text = "SMC/IOHID"
        elif rect.w < 57 and hot_source.startswith("CPU@"):
            hot_source_text = hot_source.removeprefix("CPU@")
        else:
            hot_source_text = hot_source
        state_rows.append(("Hot", f"{fmt_temp(hot_value)} · {hot_source_text}"))
    elif (
        is_intel_sample(sample)
        and sample.soc_temp_c is not None
        and sample.temp_max_c is not None
        and math.isclose(sample.soc_temp_c, sample.temp_max_c, abs_tol=0.05)
    ):
        state_rows.append(("CPU temp", fmt_temp(sample.soc_temp_c)))
    else:
        state_rows.extend((("Temp avg", fmt_temp(sample.soc_temp_c)), ("Temp max", fmt_temp(sample.temp_max_c))))
    if sample.fan_rpm is not None and not sample.fan_rpms:
        state_rows.append(("Fan", f"{sample.fan_rpm:.0f} rpm"))
    if sample.throttle_reasons:
        state_rows.append(("Throttle", ", ".join(sample.throttle_reasons)))
    if sample.performance_limit_reasons:
        state_rows.append(("Perf reason", ", ".join(sample.performance_limit_reasons)))
    sensor_rows = [
        *((f"Fan {key[1]}", f"{rpm:.0f} rpm") for key, rpm in sample.fan_rpms.items()),
        ("SSD", fmt_temp(sample.ssd_temp_c)),
        ("CPU PECI", fmt_temp(sample.cpu_peci_temp_c)),
        ("CPU proximity", fmt_temp(sample.cpu_proximity_temp_c)),
        ("RAM proximity", fmt_temp(sample.memory_proximity_temp_c)),
        ("PCH die", fmt_temp(sample.pch_die_temp_c)),
        ("PMU avg", fmt_temp(sample.pmu_temp_avg_c)),
        ("Power supply", fmt_temp(sample.power_supply_temp_c)),
        ("Airport", fmt_temp(sample.airport_temp_c)),
        ("Trackpad", fmt_temp(sample.trackpad_temp_c)),
        ("Trackpad act", fmt_temp(sample.trackpad_actuator_temp_c)),
        ("iGPU die", fmt_temp(sample.gpu_die_temp_c)),
    ]
    sensor_rows = [row for row in sensor_rows if row[1] != "n/a"]
    content_h = max(0, rect.h - 2)
    if sensor_rows and rect.w >= 48:
        if sample.cpu_peci_temp_c is not None:
            # Use the free state-column rows on the verified Intel map. The
            # iGPU temperature is also shown in Power and remains in Sources
            # if a small Thermals card cannot hold every sensor.
            spare = max(0, content_h - len(state_rows))
            move = min(spare, max(0, len(sensor_rows) - content_h))
            state_rows.extend(sensor_rows[:move])
            sensor_rows = sensor_rows[move:]
        columns_w = rect.w - 6
        left_w = max((columns_w + 1) // 2, min(24, columns_w - 20))
        right_x = rect.x + 4 + left_w
        right_w = max(1, rect.x + rect.w - 2 - right_x)
        fits_columns = all(
            name in {"Throttle", "Perf reason"} or len(value) <= width - thermal_value_offset(rows, width)
            for rows, width in ((state_rows, left_w), (sensor_rows, right_w))
            for name, value in rows[:content_h]
        )
        if fits_columns:
            draw_thermal_rows(win, rect.y + 1, rect.x + 2, content_h, left_w, state_rows, sample, colors)
            draw_thermal_rows(win, rect.y + 1, right_x, content_h, right_w, sensor_rows, sample, colors)
            return
    draw_thermal_rows(
        win,
        rect.y + 1,
        rect.x + 2,
        content_h,
        rect.w - 4,
        [row for row in state_rows if row[0] not in {"Throttle", "Perf reason"}]
        + [row for row in sensor_rows if row[0].startswith("Fan ")]
        + [row for row in state_rows if row[0] in {"Throttle", "Perf reason"}]
        + [row for row in sensor_rows if not row[0].startswith("Fan ")],
        sample,
        colors,
    )


def draw_power_panel(
    win: curses.window,
    placement: PanelPlacement,
    sample: MetricSample,
    history: History,
    battery: BatteryStats,
    interval_s: float,
    colors: dict[str, int],
) -> None:
    rect = placement.rect
    draw_power_section(win, rect.y, rect.x, rect.h, rect.w, sample, history, battery, interval_s, colors, placement.detail)


def draw_clocks_panel(
    win: curses.window,
    placement: PanelPlacement,
    sample: MetricSample,
    colors: dict[str, int],
) -> None:
    rect = placement.rect
    draw_box(win, rect.y, rect.x, rect.h, rect.w, "CLOCKS", colors["accent"], rounded=colors.get("rounded_borders", True))
    right_rows = clock_panel_rows(sample)
    max_freq_rows = min(len(right_rows), max(0, rect.h - 2))
    for idx, (name, value) in enumerate(right_rows[:max_freq_rows]):
        yy = rect.y + 1 + idx
        safe_addstr(win, yy, rect.x + 2, name, colors["muted"])
        safe_addstr(win, yy, rect.x + 13, value, colors["fg"])


def draw_charge_panel(
    win: curses.window,
    placement: PanelPlacement,
    charge_panel: str,
    battery: BatteryStats,
    usb_c: UsbCStats,
    colors: dict[str, int],
    diagnostic_index: int = 0,
    cable_label: str | None = None,
) -> None:
    rect = placement.rect
    fixed_panel = FIXED_CHARGE_PANEL_MODES.get(placement.panel_id)
    effective_panel = fixed_panel or effective_charge_panel(charge_panel, battery, usb_c)
    next_mode = effective_charge_panel(next_charge_panel(charge_panel, 1, battery, usb_c, colors.get("diagnostics_in_cycle", True)), battery, usb_c)
    if effective_panel == "diagnostics":
        if fixed_panel is None:
            draw_charge_box(win, rect, "PORT DIAGNOSTICS", charge_panel, colors, next_mode=next_mode)
        else:
            draw_box(win, rect.y, rect.x, rect.h, rect.w, "PORT DIAGNOSTICS", colors["accent"], rounded=colors.get("rounded_borders", True))
        draw_port_diagnostic_section(win, rect, usb_c, diagnostic_index, colors)
        return
    if effective_panel == "usb":
        title, draw_section = "POWER INPUT", draw_usb_c_section
        stats = usb_c
    elif effective_panel == "cable":
        title, draw_section = "CABLE", draw_cable_section
        stats = usb_c
    else:
        title, draw_section = "BATTERY", draw_battery_section
        stats = battery
    if fixed_panel is None:
        draw_charge_box(win, rect, title, charge_panel, colors, next_mode=next_mode)
    else:
        attr = navigation_border_attr(colors, "cable") if effective_panel == "cable" else colors["accent"]
        draw_box(win, rect.y, rect.x, rect.h, rect.w, title, attr, rounded=colors.get("rounded_borders", True))
        if effective_panel == "cable":
            draw_navigation_hint(win, rect, "cable", colors)
    if effective_panel == "cable":
        draw_section(win, rect.y + 1, rect.x + 2, rect.h - 2, rect.w - 4, stats, colors, placement.detail, selected_label=cable_label)
    else:
        draw_section(win, rect.y + 1, rect.x + 2, rect.h - 2, rect.w - 4, stats, colors, placement.detail)


def draw_charge_box(win: curses.window, rect: Rect, title: str, requested: str, colors: dict[str, int], *, next_mode: str | None = None) -> None:
    """A separate navigation chip works even when the title has no letter B."""
    target = "cable" if title == "CABLE" else "diagnostics" if title == "PORT DIAGNOSTICS" else None
    attr = navigation_border_attr(colors, target) if target is not None else colors["accent"]
    draw_box(win, rect.y, rect.x, rect.h, rect.w, title, attr, rounded=colors.get("rounded_borders", True))
    if target == "cable":
        draw_navigation_hint(win, rect, target, colors)
    if not colors.get("charge_cycle_hint", True):
        return
    next_mode = next_mode or colors.get("charge_next_mode") or cycle_charge_panel(requested, 1, colors.get("diagnostics_in_cycle", True))
    next_title = {"battery": "Battery", "usb": "Power Input", "cable": "Cable", "diagnostics": "Port diag"}[next_mode]
    hint = f" b › {next_title} "
    if rect.w - len(hint) - 2 < len(title) + 6:
        hint = " b › "
    hint_x = rect.x + rect.w - len(hint) - 2
    if rect.h >= 3 and hint_x >= rect.x + len(title) + 6:
        draw_hotkey_text(win, rect.y, hint_x, hint, "b", colors["muted"], colors["warn"] | curses.A_BOLD)


def port_diagnostic_rows(usb_c: UsbCStats, index: int) -> list[tuple[str, str, str]]:
    if not usb_c.diagnostics:
        return []
    port = usb_c.diagnostics[index % len(usb_c.diagnostics)]
    source = port.source or ("HPM controller; reported state, not a physical inspection" if port.mapped else "AppleSmartBattery controller snapshot; port identity unknown")
    rows: list[tuple[str, str, str]] = []
    if port.connected is not None:
        rows.append(("Connection", "connected" if port.connected else "disconnected", source))
    if port.overcurrent_active is not None:
        rows.append(("Overcurrent now", "reported" if port.overcurrent_active else "not reported", source))
    if port.liquid_detected is not None:
        rows.append(("Liquid", liquid_label(port), source + "; not reported does not guarantee a dry port"))
    for label, text in (("Liquid state", port.liquid_state), ("Measurement", port.measurement_status)):
        if text.strip() and text.strip().casefold() not in {"unavailable", "n/a", "unknown", "none"}:
            rows.append((label, text.strip(), source))
    for name, value in port.counters.items():
        delta = f" · +{port.deltas[name]} observed" if name in port.deltas else ""
        rows.append((name, f"{value}{delta}", "Reported counter; lifetime/reset scope unspecified; not proof of port/cable damage"))
    for timestamp, event in reversed(port.events):
        if event.strip():
            rows.append((time.strftime("%H:%M:%S", time.localtime(timestamp)), event, "Observed during this Asmond session; read time, not hardware event time; polling may miss transitions"))
    if port.raw_trace:
        for start in range(0, len(port.raw_trace), 16):
            chunk = port.raw_trace[start:start + 16]
            if any(chunk):
                rows.append((f"PD raw +{start:03d}", chunk.hex(" "), "Reported firmware event buffer (hex), not decoded; ordering/timestamps unknown; all-zero sections hidden"))
    if rows:
        if usb_c.sampled_at is not None:
            rows.append(("Received", f"{max(0, time.monotonic() - usb_c.sampled_at):.1f}s ago", "Age of last completed charge read; counters may be batched by macOS"))
        if port.mapped:
            rows.append(("Mapping", "verified", "Physical port verified"))
    return rows


def draw_port_diagnostic_section(win: curses.window, rect: Rect, usb_c: UsbCStats, index: int, colors: dict[str, int]) -> None:
    rows = port_diagnostic_rows(usb_c, index)
    brief = [("Port", usb_c.diagnostics[index % len(usb_c.diagnostics)].label, "")] if usb_c.diagnostics else []
    brief.extend(row for row in rows if row[0] in ("Connection", "Liquid"))
    if usb_c.diagnostics:
        port = usb_c.diagnostics[index % len(usb_c.diagnostics)]
        if port.counters:
            brief.append(("Counters", " · ".join(f"{k} {v}" for k, v in port.counters.items()), ""))
        if port.events and port.events[-1][1].strip():
            brief.append(("Latest", port.events[-1][1], ""))
    for row, (name, value, _source) in enumerate(brief[:max(0, rect.h - 2)]):
        offset = min(12, max(8, (rect.w - 4) // 3))
        attr = colors["bad"] if "LIQUID REPORTED" in value else colors["fg"]
        safe_addstr(win, rect.y + 1 + row, rect.x + 2, name[:offset - 1], colors["muted"])
        safe_addstr(win, rect.y + 1 + row, rect.x + 2 + offset, fit_terminal_text(win, value, max(0, rect.w - 4 - offset)), attr)
    if rect.h >= 5 and rect.w >= 30:
        hint = " Details: m → Battery & ports "
        if len(hint) > rect.w - 4:
            hint = " Details via menu (m) "
        safe_addstr(win, rect.y + rect.h - 1, rect.x + 2, hint[:rect.w - 4], colors["muted"])


def port_diagnostic_view_rows(usb_c: UsbCStats, index: int, width: int) -> list[tuple[str, str, str]]:
    """Wrap scrollable detail rows; retain every byte and its original offset."""
    label_w = min(20, max(12, (width - 6) // 3))
    value_w = max(1, width - 7 - label_w)
    result = []
    for name, value, source in port_diagnostic_rows(usb_c, index):
        if name.startswith("PD raw +"):
            start = int(name.removeprefix("PD raw +"))
            raw = bytes.fromhex(value)
            chunk_size = max(1, (value_w + 1) // 3)
            for offset in range(0, len(raw), chunk_size):
                result.append((f"PD raw +{start + offset:03d}", raw[offset:offset + chunk_size].hex(" "), source))
            continue
        names = wrap_terminal_cells(name, label_w)
        values = wrap_terminal_cells(value, value_w)
        for row in range(max(len(names), len(values))):
            result.append((names[row] if row < len(names) else "", values[row] if row < len(values) else "", source))
    return result


def draw_port_diagnostic_view(win: curses.window, rect: Rect, usb_c: UsbCStats, args: argparse.Namespace, colors: dict[str, int]) -> None:
    if rect.h < 5 or rect.w < 30:
        return
    draw_charge_box(win, rect, "PORT DIAGNOSTICS", "diagnostics", colors)
    index = getattr(args, "diagnostic_index", 0)
    rows = port_diagnostic_view_rows(usb_c, index, rect.w)
    label = usb_c.diagnostics[index % len(usb_c.diagnostics)].label if usb_c.diagnostics else "Waiting for port data"
    position = f"{index % len(usb_c.diagnostics) + 1}/{len(usb_c.diagnostics)}" if usb_c.diagnostics else "0/0"
    suffix = " · MOCK" if args.mock else ""
    focused = colors.get("diagnostic_focus", True)
    header_attr = colors.get("selection", colors["fg"]) if focused else colors["fg"]
    safe_addstr(win, rect.y + 1, rect.x + 2, fit_terminal_text(win, f"‹ {label} › · {position}{suffix}", rect.w - 4), header_attr)
    hint = " ←→ port · ↑↓ scroll · Esc: back " if focused else " Esc: back "
    if len(hint) > rect.w - 4:
        hint = " ←→ ↑↓ · Esc: back "
    safe_addstr(win, rect.y + rect.h - 1, rect.x + 2, hint, colors["muted"])
    draw_navigation_hint(win, rect, "diagnostics", colors, occupied=len(hint))
    if not rows:
        safe_addstr(win, rect.y + 2, rect.x + 2, "Waiting for readings"[:rect.w - 4], colors["muted"])
        return
    selected = int(clamp(getattr(args, "diagnostic_scroll", 0), 0, len(rows) - 1))
    count = max(1, rect.h - 4)
    offset = max(0, min(selected - count // 2, len(rows) - count))
    label_w = min(20, max(12, (rect.w - 6) // 3))
    for number, (name, value, _source) in enumerate(rows[offset:offset + count], offset):
        attr = selected_text_attr(colors) if focused and number == selected else colors["fg"]
        if "LIQUID REPORTED" in value:
            attr = colors["bad"] | curses.A_BOLD
        label_text = fit_terminal_text(win, name, label_w, pad=True)
        line = f"{'›' if focused and number == selected else ' '} {label_text} {value}"
        safe_addstr(win, rect.y + 2 + number - offset, rect.x + 2, fit_terminal_text(win, line, rect.w - 4), attr)
    source = rows[selected][2]
    footer = fit_terminal_text(win, f"{selected + 1}/{len(rows)} · {source}", rect.w - 4)
    safe_addstr(win, rect.y + rect.h - 2, rect.x + 2, footer, colors["muted"])


def draw_io_panel(
    win: curses.window,
    placement: PanelPlacement,
    io_stats: IoStats,
    history: History,
    colors: dict[str, int],
    upper_io_mode: str,
    lower_io_mode: str,
) -> None:
    rect = placement.rect
    draw_box(win, rect.y, rect.x, rect.h, rect.w, "DISK / NET", colors["accent"], rounded=colors.get("rounded_borders", True))
    if rect.w > 20:
        title_x = rect.x + 13
        safe_addstr(win, rect.y, title_x, "I", colors["warn"] | curses.A_BOLD)
        safe_addstr(win, rect.y, title_x + 1, "/", colors["muted"])
        safe_addstr(win, rect.y, title_x + 2, "O", colors["warn"] | curses.A_BOLD)
    draw_io_mini_graph(
        win,
        rect.y + 1,
        rect.x + 2,
        rect.h - 2,
        rect.w - 4,
        io_stats,
        history,
        colors,
        upper_io_mode,
        lower_io_mode,
        heading=False,
    )


def draw_load_panel(
    win: curses.window,
    placement: PanelPlacement,
    sample: MetricSample,
    history: History,
    colors: dict[str, int],
    load_view: str,
    left_io_panel: bool,
    io_stats: IoStats,
    upper_io_mode: str,
    lower_io_mode: str,
    *,
    held: HeldGraphs | None = None,
    show_ssd: bool = True,
) -> None:
    rect = placement.rect
    draw_usage_matrix(
        win,
        rect.y,
        rect.x,
        rect.h,
        rect.w,
        sample,
        history,
        colors,
        load_view,
        left_io_panel,
        io_stats,
        upper_io_mode,
        lower_io_mode,
        held=held, show_ssd=show_ssd,
    )


def draw_ram_panel(
    win: curses.window,
    placement: PanelPlacement,
    memory: MemoryStats,
    sample: MetricSample,
    colors: dict[str, int],
    history: History | None = None,
) -> None:
    rect = placement.rect
    draw_box(win, rect.y, rect.x, rect.h, rect.w, "RAM", colors["accent"], rounded=colors.get("rounded_borders", True))
    if rect.h < 9 or rect.w < 34:
        if rect.h >= 3 and rect.w >= 12:
            safe_addstr(win, rect.y + 1, rect.x + 2, "enlarge panel (min 34x9)"[:rect.w - 4], colors["muted"])
        return
    draw_memory_section(win, rect.y + 1, rect.x + 2, rect.h - 2, rect.w - 4, memory, sample, colors, placement.detail, history)


def draw_process_panel(
    win: curses.window,
    placement: PanelPlacement,
    processes: list[ProcessInfo],
    process_sort: str,
    process_selected: int,
    pending_kill_pid: int | None,
    colors: dict[str, int],
    *,
    focused: bool = True,
    filter_query: str = "",
    total_processes: int = 0,
    editor: ProcessFilterEditor | None = None,
) -> None:
    rect = placement.rect
    draw_process_section(win, rect.y, rect.x, rect.h, rect.w, processes, process_sort, process_selected, pending_kill_pid, colors,
                         focused=focused, filter_query=filter_query, total_processes=total_processes, editor=editor)


def draw_dashboard_panel(
    win: curses.window,
    placement: PanelPlacement,
    sample: MetricSample,
    history: History,
    memory: MemoryStats,
    battery: BatteryStats,
    usb_c: UsbCStats,
    io_stats: IoStats,
    processes: list[ProcessInfo],
    colors: dict[str, int],
    args: argparse.Namespace,
    upper_power_mode: str,
    lower_power_mode: str,
    upper_io_mode: str,
    lower_io_mode: str,
    load_view: str,
    process_sort: str,
    charge_panel: str,
    process_selected: int,
    pending_kill_pid: int | None,
    left_io_panel: bool,
) -> None:
    if placement.rect.h < 3 or placement.rect.w < 8:
        return
    held = getattr(args, "held_graphs", None)
    plotted = graph_history(args, history)
    if placement.panel_id == "power_graph":
        if getattr(args, "graph_view", "power") == "charging":
            draw_charging_graph(win, placement.rect, plotted, colors, now=held.held_at if held else None)
            return
        draw_split_power_graph(
            win,
            placement.rect.y,
            placement.rect.x,
            placement.rect.h,
            placement.rect.w,
            plotted,
            held.sample if held else sample,
            upper_power_mode,
            lower_power_mode,
            colors,
        )
    elif placement.panel_id == "power":
        draw_power_panel(win, placement, sample, history, battery, args.interval, colors)
    elif placement.panel_id == "thermals":
        draw_thermals_panel(win, placement, sample, battery, colors)
    elif placement.panel_id == "load":
        draw_load_panel(win, placement, sample, plotted, colors, load_view, left_io_panel, io_stats, upper_io_mode, lower_io_mode, held=held, show_ssd=getattr(args, "show_ssd", True))
    elif placement.panel_id == "clocks":
        draw_clocks_panel(win, placement, sample, colors)
    elif placement.panel_id == "ram":
        draw_ram_panel(win, placement, memory, sample, colors, plotted)
    elif placement.panel_id == "charge" or placement.panel_id in FIXED_CHARGE_PANEL_MODES:
        draw_charge_panel(win, placement, charge_panel, battery, usb_c, colors, getattr(args, "diagnostic_index", 0), getattr(args, "cable_port_label", None))
    elif placement.panel_id == "io":
        draw_io_panel(win, placement, held.io_stats if held else io_stats, plotted, colors, upper_io_mode, lower_io_mode)
    elif placement.panel_id == "process":
        draw_process_panel(win, placement, processes, process_sort, process_selected, pending_kill_pid, colors,
                           filter_query=getattr(args, "process_filter", ""), total_processes=getattr(args, "process_filter_total", len(processes)),
                           editor=getattr(args, "process_filter_editor", None),
                           focused=colors.get("navigation_focus", "diagnostics" if charge_panel == "diagnostics" else "process") == "process")


def resolve_dashboard_layout(
    max_y: int,
    max_x: int,
    args: argparse.Namespace,
    process_panel: str,
    charge_panel: str,
    *,
    diagnostic_active: bool,
) -> DashboardLayout:
    custom_layout = getattr(args, "custom_layout", {})
    custom_grid = getattr(args, "custom_grid", "classic")
    show_graph = getattr(args, "custom_show_graph", True)
    if diagnostic_active:
        return diagnostic_dashboard_layout(
            max_y, max_x, args.layout, show_graph, show_io=args.show_io,
            process_panel=process_panel, custom_layout=custom_layout, custom_grid=custom_grid,
        )
    return dashboard_layout(
        max_y, max_x, args.layout, args.show_io, process_panel, custom_layout,
        charge_panel, custom_grid, show_graph, focus_diagnostics=focus_diagnostics_enabled(args),
    )


def dashboard_fits(rows: int, columns: int) -> bool:
    return rows >= 24 and columns >= 72


def reconcile_charge_selection(
    charge: ChargeObservation, args: argparse.Namespace, selected_key: str | None,
) -> None:
    if not any(port.label == args.cable_port_label for port in connected_cable_ports(charge.usb_c)):
        args.cable_port_label = None
    args.diagnostic_index = next(
        (i for i, port in enumerate(charge.usb_c.diagnostics) if port.key == selected_key), 0,
    )
    if not any(port.key == selected_key for port in charge.usb_c.diagnostics):
        args.diagnostic_scroll = 0

def liquid_warning_text(usb_c: UsbCStats, reports: tuple[tuple[str, str], ...] = ()) -> str:
    current = {port.key: port.liquid_detected for port in usb_c.diagnostics if port.liquid_detected is not None}
    active = " | ".join(port.label for port in usb_c.diagnostics if port.liquid_detected is True)
    unresolved = " | ".join(label for key, label in reports if key not in current)
    return " · ".join(text for text in (
        f"LIQUID REPORTED: {active}" if active else "",
        f"LIQUID LAST REPORTED: {unresolved}" if unresolved else "",
    ) if text)


def draw_dashboard(
    stdscr: curses.window,
    sample: MetricSample | None,
    history: History,
    memory: MemoryStats,
    battery: BatteryStats,
    usb_c: UsbCStats,
    io_stats: IoStats,
    processes: list[ProcessInfo],
    colors: dict[str, int],
    args: argparse.Namespace,
    status: str,
    upper_power_mode: str,
    lower_power_mode: str,
    upper_io_mode: str,
    lower_io_mode: str,
    load_view: str,
    process_panel: str,
    process_sort: str,
    charge_panel: str,
    process_selected: int,
    pending_kill_pid: int | None,
    side_warnings: Iterable[str],
    help_visible: bool,
    menu_visible: bool,
    menu_selected: int,
    tailor_visible: bool,
    tailor_menu_visible: bool,
    tailor_menu_selected: int,
    tailor_name_buffer: str,
    tailor_name_editing: bool,
    tailor_grid_visible: bool = False,
    resolved_layout: DashboardLayout | None = None,
    liquid_reports: tuple[tuple[str, str], ...] = (),
) -> None:
    # Frame-local presentation preferences travel with the existing render palette.
    # Do not mutate the shared theme or introduce process-global drawing state.
    sample_ready = sample is not None
    modal_visible = help_visible or menu_visible or tailor_visible or colors.get("navigation_suspended", False)
    charge_next = effective_charge_panel(next_charge_panel(charge_panel, 1, battery, usb_c, getattr(args, "diagnostics_in_cycle", True)), battery, usb_c)
    colors = dict(colors, rounded_borders=getattr(args, "rounded_borders", True),
                  diagnostics_in_cycle=getattr(args, "diagnostics_in_cycle", True),
                  charge_cycle_hint=args.layout != "focus" and charge_next != effective_charge_panel(charge_panel, battery, usb_c),
                  charge_next_mode=charge_next,
                  diagnostic_focus=not (help_visible or menu_visible or tailor_visible))
    history.graph_regions.clear()
    plotted = graph_history(args, history)
    plotted.graph_regions.clear()
    plotted.hover_enabled = getattr(args, "graph_hover", True) and not modal_visible
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    if not dashboard_fits(max_y, max_x):
        safe_addstr(stdscr, 0, 0, f"{APP_NAME}: terminal too small; try at least 72x24", colors["warn"])
        # Settings/help have their own smaller minimum and retain input ownership.
        draw_modal_overlays(stdscr, colors, args, help_visible, menu_visible, menu_selected,
                            upper_power_mode, lower_power_mode, upper_io_mode, lower_io_mode,
                            load_view, process_panel, process_sort, charge_panel, sample,
                            layout=resolved_layout)
        stdscr.refresh()
        return

    draw_header(stdscr, args, colors)
    liquid_warning = liquid_warning_text(usb_c, liquid_reports)
    diagnostic_active = charge_panel == "diagnostics" and not tailor_visible
    if sample is None and not diagnostic_active:
        if liquid_warning:
            safe_addstr(stdscr, 1, 1, liquid_warning[:max_x - 2], colors["bad"] | curses.A_BOLD)
        logo_y = max(3, (max_y - len(LOGO_LINES)) // 2 - 2)
        drawn_h = draw_logo(stdscr, logo_y, 0, max_x, colors)
        wait_text = "waiting for first powermetrics sample"
        safe_addstr(stdscr, logo_y + drawn_h + 2, max(1, (max_x - len(wait_text)) // 2), wait_text, colors["muted"])
        if tailor_visible and args.layout == "custom":
            waiting_layout = dashboard_layout(
                max_y, max_x, args.layout, args.show_io, process_panel,
                getattr(args, "custom_layout", {}), charge_panel,
                getattr(args, "custom_grid", "classic"),
                getattr(args, "custom_show_graph", True),
            )
            draw_tailor_overlay(
                stdscr, waiting_layout, colors, args, True, tailor_menu_selected,
                tailor_name_buffer, tailor_name_editing,
            )
        draw_modal_overlays(
            stdscr,
            colors,
            args,
            help_visible,
            menu_visible,
            menu_selected,
            upper_power_mode,
            lower_power_mode,
            upper_io_mode,
            lower_io_mode,
            load_view,
            process_panel,
            process_sort,
            charge_panel,
            sample,
            layout=resolved_layout,
        )
        stdscr.refresh()
        return

    sample = sample or MetricSample(warning="waiting for powermetrics sample")
    alerts = build_alerts(sample, memory, battery, args)
    status_attr = colors["bad"] | curses.A_BOLD if any(alert in ("THROTTLE",) for alert in alerts) else colors["warn"] if alerts else colors["muted"]
    source_text = source_status(args, sample, memory, battery, usb_c, io_stats, processes, process_panel, side_warnings)
    status_text = f"{status}  {source_text}"
    held = getattr(args, "held_graphs", None)
    if held is not None:
        status_text = f"HOLD graphs | {status_text}"
    if liquid_warning:
        status_text = f"{liquid_warning} · {status_text}"
        status_attr = colors["bad"] | curses.A_BOLD
    if alerts:
        status_text += f"  ALERT {' | '.join(alerts)}"
    if status_text:
        safe_addstr(stdscr, 1, 1, status_text[: max_x - 2], status_attr)

    active_charge_panel = effective_charge_panel(charge_panel, battery, usb_c)
    layout = resolved_layout or resolve_dashboard_layout(
        max_y, max_x, args, process_panel, active_charge_panel, diagnostic_active=diagnostic_active,
    )
    targets = dashboard_navigation_targets(layout, args.layout, active_charge_panel, usb_c, processes, max_x,
                                           sample_ready=sample_ready)
    requested_focus = getattr(args, "navigation_focus", "diagnostics" if charge_panel == "diagnostics" else "process")
    focus = effective_navigation_focus(requested_focus, targets)
    colors = dict(colors, navigation_targets=targets, navigation_focus=None if modal_visible else focus,
                  diagnostic_focus=not modal_visible and focus == "diagnostics")
    for placement in layout.panels:
        if placement.slot == "diagnostics":
            draw_port_diagnostic_view(stdscr, placement.rect, usb_c, args, colors)
            continue
        if placement.slot != "main":
            draw_dashboard_panel(
                stdscr,
                placement,
                sample,
                history,
                memory,
                battery,
                usb_c,
                io_stats,
                processes,
                colors,
                args,
                upper_power_mode,
                lower_power_mode,
                upper_io_mode,
                lower_io_mode,
                load_view,
                process_sort,
                charge_panel,
                process_selected,
                pending_kill_pid,
                layout.left_io_panel and placement.slot == "lower_left" and placement.panel_id == "load",
            )

    if args.layout == "focus" and not diagnostic_active and layout.slot("main") is not None:
        focus_charge = layout.slot("main")
        assert focus_charge is not None
        battery_y = focus_charge.rect.y
        battery_h = focus_charge.rect.h
        if battery_h >= 5:
            if active_charge_panel == "diagnostics":
                draw_charge_panel(stdscr, PanelPlacement("charge", focus_charge.rect, "normal"), charge_panel, battery, usb_c, colors, getattr(args, "diagnostic_index", 0))
            elif max_x >= 150:
                first_w = max_x // 3
                second_w = max_x // 3
                third_x = first_w + second_w
                draw_box(stdscr, battery_y, 0, battery_h, first_w, "BATTERY", colors["accent"], rounded=colors.get("rounded_borders", True))
                draw_box(stdscr, battery_y, first_w, battery_h, second_w, "POWER INPUT", colors["accent"], rounded=colors.get("rounded_borders", True))
                draw_charge_box(stdscr, Rect(battery_y, third_x, battery_h, max_x - third_x), "CABLE", charge_panel, colors)
                draw_battery_section(stdscr, battery_y + 1, 2, battery_h - 2, first_w - 4, battery, colors)
                draw_usb_c_section(stdscr, battery_y + 1, first_w + 2, battery_h - 2, second_w - 4, usb_c, colors)
                draw_cable_section(stdscr, battery_y + 1, third_x + 2, battery_h - 2, max_x - third_x - 4, usb_c, colors, selected_label=getattr(args, "cable_port_label", None))
            elif max_x >= 100:
                half = max_x // 2
                draw_box(stdscr, battery_y, 0, battery_h, half, "BATTERY", colors["accent"], rounded=colors.get("rounded_borders", True))
                draw_battery_section(stdscr, battery_y + 1, 2, battery_h - 2, half - 4, battery, colors)
                if active_charge_panel == "cable":
                    draw_charge_box(stdscr, Rect(battery_y, half, battery_h, max_x - half), "CABLE", charge_panel, colors)
                    draw_cable_section(stdscr, battery_y + 1, half + 2, battery_h - 2, max_x - half - 4, usb_c, colors, selected_label=getattr(args, "cable_port_label", None))
                else:
                    draw_charge_box(stdscr, Rect(battery_y, half, battery_h, max_x - half), "POWER INPUT", charge_panel, colors)
                    draw_usb_c_section(stdscr, battery_y + 1, half + 2, battery_h - 2, max_x - half - 4, usb_c, colors)
            elif battery_h >= 10:
                upper_h = max(3, battery_h // 2)
                lower_h = battery_h - upper_h
                draw_box(stdscr, battery_y, 0, upper_h, max_x, "BATTERY", colors["accent"], rounded=colors.get("rounded_borders", True))
                draw_battery_section(stdscr, battery_y + 1, 2, upper_h - 2, max_x - 4, battery, colors)
                if active_charge_panel == "cable":
                    draw_charge_box(stdscr, Rect(battery_y + upper_h, 0, lower_h, max_x), "CABLE", charge_panel, colors)
                    draw_cable_section(stdscr, battery_y + upper_h + 1, 2, lower_h - 2, max_x - 4, usb_c, colors, selected_label=getattr(args, "cable_port_label", None))
                else:
                    draw_charge_box(stdscr, Rect(battery_y + upper_h, 0, lower_h, max_x), "POWER INPUT", charge_panel, colors)
                    draw_usb_c_section(stdscr, battery_y + upper_h + 1, 2, lower_h - 2, max_x - 4, usb_c, colors)
            else:
                if active_charge_panel == "usb":
                    draw_charge_box(stdscr, Rect(battery_y, 0, battery_h, max_x), "POWER INPUT", charge_panel, colors)
                    draw_usb_c_section(stdscr, battery_y + 1, 2, battery_h - 2, max_x - 4, usb_c, colors)
                elif active_charge_panel == "cable":
                    draw_charge_box(stdscr, Rect(battery_y, 0, battery_h, max_x), "CABLE", charge_panel, colors)
                    draw_cable_section(stdscr, battery_y + 1, 2, battery_h - 2, max_x - 4, usb_c, colors, selected_label=getattr(args, "cable_port_label", None))
                else:
                    draw_charge_box(stdscr, Rect(battery_y, 0, battery_h, max_x), "BATTERY", charge_panel, colors)
                    draw_battery_section(stdscr, battery_y + 1, 2, battery_h - 2, max_x - 4, battery, colors)
        if sample.warning:
            safe_addstr(stdscr, max_y - 1, 1, sample.warning[: max_x - 2], colors["warn"])
        draw_modal_overlays(
            stdscr,
            colors,
            args,
            help_visible,
            menu_visible,
            menu_selected,
            upper_power_mode,
            lower_power_mode,
            upper_io_mode,
            lower_io_mode,
            load_view,
            process_panel,
            process_sort,
            charge_panel,
            sample,
            layout=layout,
        )
        stdscr.refresh()
        return

    if sample.warning:
        safe_addstr(stdscr, max_y - 1, 1, sample.warning[: max_x - 2], colors["warn"])
    if tailor_visible and args.layout == "custom":
        draw_tailor_overlay(
            stdscr,
            layout,
            colors,
            args,
            tailor_menu_visible,
            tailor_menu_selected,
            tailor_name_buffer,
            tailor_name_editing,
            tailor_grid_visible,
        )
    draw_modal_overlays(
        stdscr,
        colors,
        args,
        help_visible,
        menu_visible,
        menu_selected,
        upper_power_mode,
        lower_power_mode,
        upper_io_mode,
        lower_io_mode,
        load_view,
        process_panel,
        process_sort,
        charge_panel,
        sample,
        layout=layout,
    )
    stdscr.refresh()



def graph_hover_at(history: History, x: int, y: int) -> GraphSelection | None:
    for region in reversed(history.graph_regions):
        rect = region.rect
        if not (rect.x <= x < rect.x + rect.w and rect.y <= y < rect.y + rect.h):
            continue
        best = None
        best_key = None
        for point in region.columns[x - rect.x]:
            for label, value, span in zip(region.labels, point.values, point.row_spans):
                if value is None or span is None:
                    continue
                distance = max(span[0] - y, 0, y - span[1])
                if distance > GRAPH_HOVER_MARGIN_ROWS:
                    continue
                key = (distance, -point.received_at)
                if best_key is None or key < best_key:
                    best_key = key
                    best = GraphSelection(label, region.unit, point.received_at, value, point.before_clock_gap)
        if best is not None:
            return best
    return None


def graph_value_text(value: float | None, unit: str) -> str:
    if value is None:
        return "n/a"
    if unit == "power":
        return fmt_power(value)
    if unit == "watts":
        return fmt_watts(value)
    if unit == "rate":
        return fmt_rate(value)
    if unit == "bandwidth":
        return fmt_gb_s(value / 1e9)
    return f"{value:.1f}%"


def graph_hover_lines(selection: GraphSelection, now: float) -> list[str]:
    age = "before clock gap" if selection.before_clock_gap else f"{max(0.0, now - selection.received_at):.1f}s"
    return [f"{age}: {graph_value_text(selection.value, selection.unit)}"]


def draw_graph_hover(
    win: curses.window, history: History, position: tuple[int, int] | None, colors: dict[str, int],
) -> None:
    if position is None or not history.hover_enabled:
        return
    x, y = position
    hit = graph_hover_at(history, x, y)
    if hit is None:
        return
    lines = graph_hover_lines(hit, time.monotonic())
    max_y, max_x = win.getmaxyx()
    title = "HISTORY · " + hit.label
    width = min(max_x - 2, max(len(title) + 6, max(map(len, lines), default=0) + 4))
    height = len(lines) + 2
    if width < 12 or height > max_y - 2:
        return
    xx = max(1, min(x - width // 2, max_x - width - 1))
    yy = y - height - 1
    if yy < 1:
        yy = min(y + 2, max_y - height - 1)
    safe_addstr(win, y, x, "│", colors["accent"] | curses.A_BOLD)
    fill_rect(win, yy, xx, height, width, colors["fg"])
    draw_box(win, yy, xx, height, width, title[:width - 6], colors["accent"], rounded=colors.get("rounded_borders", True))
    for offset, line in enumerate(lines):
        safe_addstr(win, yy + 1 + offset, xx + 2, line[:width - 4], colors["fg"])


class ProcessFilterEditor:
    """Bounded UTF-8 text input; dashboard shortcuts are literal while editing."""

    def __init__(self, text: str, *, inline: bool = False, column_modes: tuple[str, ...] = (),
                 selection: ProcessIdentity | None = None) -> None:
        self.original_query = text
        self.text = text[:64]
        self.inline = inline
        self.column_modes = column_modes
        self.selection = selection
        self.decoder = codecs.getincrementaldecoder("utf-8")("ignore")

    def feed(self, key: int) -> str | None:
        if key in (27, curses.KEY_ENTER, 10, 13):
            return "cancel" if key == 27 else "apply"
        self.text = update_text_input(self.text, key, self.decoder, 64)
        return None


def draw_process_filter_heading(
    win: curses.window, y: int, x: int, width: int, placeholder: str, query: str,
    editor: ProcessFilterEditor | None, colors: dict[str, int], *, ready: bool,
) -> None:
    if width <= 0:
        return
    if editor is not None:
        tail = terminal_text_tail(win, editor.text, width - 1)
        used = sum(cells for _group, cells in terminal_cell_groups(tail))
        if editor.text:
            safe_addstr(win, y, x, tail, colors["fg"])
        else:
            safe_addstr(win, y, x + 1, fit_terminal_text(win, placeholder, width - 1), colors["muted"] | curses.A_DIM)
        cursor = "|" if int(time.monotonic() * 2) % 2 == 0 else " "
        safe_addstr(win, y, x + used, cursor, colors["accent"] | curses.A_BOLD)
        return
    if query:
        text, attr = query, colors["fg"]
    else:
        text = placeholder
        attr = colors["warn"] | curses.A_BOLD if ready else colors["muted"]
    if ready:
        if not query and len(text) + 2 > width:
            text = "CMD"
        hint = fit_terminal_text(win, " ↵", 2).replace("?", ">")
        text = fit_terminal_text(win, text, width - 2) + hint
        attr |= curses.A_UNDERLINE
    safe_addstr(win, y, x, fit_terminal_text(win, text, width), attr)


def draw_process_filter_editor(win: curses.window, editor: ProcessFilterEditor, colors: dict[str, int]) -> None:
    rows, columns = win.getmaxyx()
    width, height = min(68, columns - 4), 6
    if width < 24 or rows < height + 2:
        safe_addstr(win, 0, 0, "FILTER: Enter keep / Esc undo"[:max(0, columns - 1)], colors["muted"])
        return
    y, x = (rows - height) // 2, (columns - width) // 2
    fill_rect(win, y, x, height, width, colors["fg"])
    draw_box(win, y, x, height, width, "PROCESS FILTER", colors["accent"], rounded=colors.get("rounded_borders", True))
    safe_addstr(win, y + 1, x + 2, "Name contains text, or exact PID"[:width - 4], colors["muted"])
    text = terminal_text_tail(win, editor.text, width - 5)
    safe_addstr(win, y + 2, x + 2, text + "▏", colors["fg"])
    safe_addstr(win, y + 4, x + 2, "Enter keep · Esc undo · empty = all"[:width - 4], colors["muted"])


class GraphMouse:
    def __init__(self) -> None:
        self.position: tuple[int, int] | None = None
        self.wheel_events: list[tuple[int, int, int]] = []
        self.enabled = False
        self.original_mask: int | None = None
        self.unavailable = False
        self.sgr_protocol = False
        self.native_sgr = False
        self.report = ""
        self.discard_report = False
        self.report_deadline = 0.0
        self.pending_keys: deque[int] = deque()

    @staticmethod
    def write_tracking(enabled: bool) -> None:
        # curses.putp uses buffered C stdout on macOS and can defer these
        # controls until exit. Write/flush now, after mousemask's own controls.
        suffix = "h" if enabled else "l"
        sys.stdout.write(f"\x1b[?1003{suffix}\x1b[?1006{suffix}")
        sys.stdout.flush()

    def configure(self, enabled: bool) -> None:
        if enabled == self.enabled or self.unavailable:
            return
        self.position = None
        self.wheel_events.clear()
        try:
            requested = (curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION) if enabled else 0
            available, previous = curses.mousemask(requested)
            if self.original_mask is None:
                self.original_mask = previous
            self.enabled = enabled and bool(available)
            if self.enabled:
                # Apple's old terminfo often advertises X10 even when the
                # terminal supports SGR. X10 coordinates stop at column 223.
                # Request SGR explicitly and decode its bounded reports below
                # when curses does not recognize them as KEY_MOUSE itself.
                mouse_prefix = curses.tigetstr("kmous")
                self.native_sgr = mouse_prefix == b"\x1b[<"
                self.sgr_protocol = mouse_prefix in (b"\x1b[M", b"\x1b[<")
                if self.sgr_protocol:
                    self.write_tracking(True)
            elif self.sgr_protocol:
                self.write_tracking(False)
            if enabled and not self.enabled:
                self.unavailable = True
        except (AttributeError, curses.error, OSError, ValueError):
            self.unavailable = True
            self.enabled = False

    def consume_report_byte(self, key: int) -> int:
        if key == -1:
            # Only a lone Esc is ambiguous. A recognized report prefix is
            # retained (bounded) until completion, even over a slow connection.
            if self.report == "\x1b" and time.monotonic() >= self.report_deadline:
                self.report = ""
                self.discard_report = False
                self.position = None
                return 27
            return -1
        if self.report == "\x1b" and key != ord("["):
            # A second Esc or arrow proves the first Esc was a key, not a
            # mouse prefix. Dispatch both in order instead of merging them.
            self.report = ""
            self.discard_report = False
            self.position = None
            self.pending_keys.append(key)
            return 27
        if key == 27:
            self.report = "\x1b"
            self.discard_report = False
            self.report_deadline = time.monotonic() + 0.1
            return -1
        if not 0 <= key < 128:
            self.report = ""
            self.discard_report = False
            self.pending_keys.append(key)
            return -1
        if chr(key) not in "0123456789;<Mm" and self.report.startswith("\x1b[<"):
            # A keyboard command cannot be a numeric SGR field. Let it cancel
            # an incomplete report instead of swallowing, for example, q.
            self.report = ""
            self.discard_report = False
            self.position = None
            return key
        if self.discard_report:
            if chr(key) in "Mm":
                self.report = ""
                self.discard_report = False
                return curses.KEY_MOUSE
            return -1
        self.report += chr(key)
        if self.report == "\x1b[":
            return -1
        if not self.report.startswith("\x1b[<"):
            self.pending_keys.extend(ord(char) for char in self.report[1:])
            self.report = ""
            self.position = None
            return 27
        if self.report[-1] in "Mm":
            match = re.fullmatch(r"\x1b\[<([0-9]{1,3});([0-9]{1,6});([0-9]{1,6})[Mm]", self.report)
            if match is not None:
                button, x, y = map(int, match.groups())
                if self.enabled and x > 0 and y > 0:
                    if button & 64:
                        if self.report[-1] == "M" and not button & 32 and (button & 3) in (0, 1):
                            self.record_wheel(x - 1, y - 1, -1 if (button & 3) == 0 else 1)
                    else:
                        self.position = (x - 1, y - 1)
            self.report = ""
            return curses.KEY_MOUSE
        if len(self.report) >= 64 or self.report[-1] not in "0123456789;<":
            self.discard_report = True
        return -1

    def start_report(self, win: curses.window) -> bool:
        # Called only while draining nonblockingly. A short grace period lets
        # a split mouse prefix arrive without turning its Esc into quit.
        following = win.getch()
        if following == ord("["):
            self.report = "\x1b["
            self.report_deadline = time.monotonic() + 0.1
            return True
        if following == -1:
            self.report = "\x1b"
            self.report_deadline = time.monotonic() + 0.1
            return True
        if following != -1:
            self.pending_keys.append(following)
        return False

    def read_key(self, win: curses.window) -> int:
        self.wheel_events.clear()
        if self.report == "\x1b":
            remaining = max(0, math.ceil((self.report_deadline - time.monotonic()) * 1000))
            win.timeout(min(200, remaining))
        try:
            first_key = self.pending_keys.popleft() if self.pending_keys else win.getch()
            # Blocking again between queued events can hold a whole frame for
            # seconds under steady motion. Only the first read may wait.
            win.timeout(0)
            return self.drain_keys(win, first_key)
        finally:
            win.timeout(200)

    def record_wheel(self, x: int, y: int, step: int) -> None:
        # Keep event order/position without letting an input flood grow memory.
        if len(self.wheel_events) < 64:
            self.wheel_events.append((x, y, step))

    def drain_keys(self, win: curses.window, first_key: int) -> int:
        # Coalesce motion, but never discard a following keyboard event. Bound
        # both reports and bytes so continuous input cannot starve rendering.
        events = 0
        for index in range(4096):
            key = first_key if index == 0 else self.pending_keys.popleft() if self.pending_keys else win.getch()
            if self.report:
                result = self.consume_report_byte(key)
                if (result >= 0 and result != curses.KEY_MOUSE) or key == -1:
                    return result
                if result == curses.KEY_MOUSE:
                    events += 1
                    if events >= 64:
                        return -1
                continue
            if key == 27 and self.sgr_protocol:
                if self.start_report(win):
                    continue
                self.position = None
                return key
            if key != getattr(curses, "KEY_MOUSE", -999):
                if key != -1:
                    self.position = None
                return key
            try:
                _, x, y, _, state = curses.getmouse()
                wheel_up = bool(state & getattr(curses, "BUTTON4_PRESSED", 0))
                wheel_down = bool(state & getattr(curses, "BUTTON5_PRESSED", 0))
                if self.enabled and wheel_up != wheel_down:
                    if x >= 0 and y >= 0 and (self.native_sgr or x < 222 and y < 222):
                        self.record_wheel(x, y, -1 if wheel_up else 1)
                elif self.enabled and not (wheel_up or wheel_down):
                    # A terminal ignoring SGR may still send legacy clicks.
                    # Their maximum coordinate may be clipped, not the cursor.
                    self.position = None if not self.native_sgr and (x >= 222 or y >= 222) else (x, y)
            except curses.error:
                self.position = None
            events += 1
            if events >= 64:
                return -1
        return -1

    def restore(self) -> None:
        if self.sgr_protocol:
            try:
                self.write_tracking(False)
            except (OSError, ValueError):
                pass
        if self.original_mask is not None:
            try:
                curses.mousemask(self.original_mask)
            except curses.error:
                pass
        self.enabled = False
        self.position = None
        self.wheel_events.clear()
        self.report = ""
        self.discard_report = False
        self.pending_keys.clear()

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

    def __init__(self, interval: float, mock: bool, history: History) -> None:
        self.interval, self.mock, self.history = interval, mock, history
        self.sample_queue = SampleQueue()
        self.events = LatestQueue(maxsize=8)
        self.generation = 0
        self.stream: MockStream | PowerMetricsStream | None = None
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

    def pump(self, stream: MockStream | PowerMetricsStream, generation: int, destination: queue.Queue[MetricSample]) -> None:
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
        factory = MockStream if self.mock else PowerMetricsStream
        self.stream = factory(int(self.interval * 1000))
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
        if apply_system_cpu_usage(self.latest, value):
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
        apply_system_cpu_usage(sample, self.cpu_usage_pct)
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

    def __init__(self, interval: float, mock: bool, history: History) -> None:
        self.mock = mock
        self.sampler = DashboardSampler(interval, mock, history)
        self.metrics = SideMetricsState(self.sampler)
        self.side_queue = SideMetricsQueue()
        self.side_stop = threading.Event()
        self.poll_state = SideMetricsPollState()
        self.sudo_keeper = SudoKeeper()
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
            for target in (side_metrics_worker, process_gpu_metrics_worker):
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
        SSD_TEMPS.invalidate()
        self.sampler.invalidate_for_gap()
        self.metrics.invalidate_for_gap(epoch, diagnostic_index)
        self.sampler.history.add_gap(time.monotonic())
        self.sampler.restart(self.sampler.interval)
        return True

    def request_process_refresh(self) -> None:
        if not self.side_stop.is_set():
            self.metrics.invalidate_process_identity()
            self.poll_state.request_refresh()

    def stop(self) -> None:
        self.side_stop.set()
        failure: BaseException | None = None
        for stop in (self.sampler.stop, self.sudo_keeper.stop):
            try:
                stop()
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
        return revoke_sudo_credentials()


def run_curses(stdscr: curses.window, args: argparse.Namespace, session: DashboardSession | None = None) -> None:
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    try:
        curses.set_escdelay(25)
    except (AttributeError, curses.error):
        pass
    stdscr.nodelay(True)
    stdscr.timeout(200)
    colors = init_colors(args.theme)
    if session is None:
        session = DashboardSession(args.interval, args.mock, History(args.history or 1))
    history = session.sampler.history
    history.point_limit = args.history
    history.configure_retention(getattr(args, "graph_history_minutes", 10), time.monotonic())
    graph_mouse = GraphMouse()
    sampler, metrics = session.sampler, session.metrics
    process_revision = metrics.process_revision
    upper_power_mode = args.upper_power_mode if args.upper_power_mode in POWER_MODES else "soc"
    lower_power_mode = args.lower_power_mode if args.lower_power_mode in POWER_MODES else "cpu"
    upper_io_mode = args.upper_io_mode if args.upper_io_mode in IO_MODES else "disk_read"
    lower_io_mode = args.lower_io_mode if args.lower_io_mode in IO_MODES else "net_in"
    load_view = args.load_view if args.load_view in LOAD_VIEWS else "rows"
    process_panel = args.process_panel if args.process_panel in PROCESS_PANEL_MODES else "hidden"
    process_sort = args.process_sort if args.process_sort in PROCESS_SORTS else "cpu"
    active_process_sort = effective_process_sort(metrics.processes, process_sort)
    charge_panel = args.charge_panel if args.charge_panel in charge_panel_modes(getattr(args, "diagnostics_in_cycle", True)) else "battery"
    diagnostic_return_panel = charge_panel if charge_panel != "diagnostics" else "cable"
    args.navigation_focus = "diagnostics" if charge_panel == "diagnostics" else "process"
    args.navigation_targets = ()
    args.custom_grid = normalize_custom_grid(getattr(args, "custom_grid", "classic"))
    slots = custom_grid_slot_ids(args.custom_grid)
    args.custom_slot = args.custom_slot if getattr(args, "custom_slot", None) in slots else slots[0]
    args.custom_layout = sanitize_custom_layout(getattr(args, "custom_layout", {}), args.custom_grid)
    args.custom_layouts = sanitize_custom_layouts(getattr(args, "custom_layouts", {}))
    args.custom_layouts[args.custom_grid] = args.custom_layout
    args.custom_name = clean_custom_name(getattr(args, "custom_name", ""))
    sync_custom_profile(args)
    args.tailor_target = slots[1]
    args.tailor_confirm = ""
    process_selected = 0
    pending_kill: PendingKill | None = None
    help_visible = False
    menu_visible = False
    menu_selected = 0
    args.menu_navigation = CategoryNavigation(menu_categories(root=os.geteuid() == 0))
    args.help_navigation = CategoryNavigation(HELP_CATEGORIES)
    args.help_return_menu = False
    args.settings_save_error = ""
    tailor_return_menu = False
    inspector_visible = False
    inspector_selected = 0
    args.inspector_kind = "sources"
    args.diagnostic_index = 0
    args.cable_port_label = None
    args.diagnostic_scroll = 0
    args.graph_view = getattr(args, "graph_view", "power")
    args.held_graphs = None
    args.process_filter = ""
    args.process_filter_total = 0
    args.process_filter_editor = None
    process_filter_editor: ProcessFilterEditor | None = None
    args.inspector_polling = (False, False)
    args.inspector_process_received = False
    tailor_visible = False
    tailor_menu_visible = False
    tailor_grid_visible = False
    tailor_menu_selected = 0
    tailor_name_editing = False
    tailor_name_buffer = ""
    tailor_name_decoder = codecs.getincrementaldecoder("utf-8")("ignore")
    status = "starting sampler"
    terminal_size = (0, 0)

    def save_ui_settings() -> bool:
        nonlocal status
        args.process_panel = process_panel
        args.process_sort = process_sort
        args.upper_power_mode = upper_power_mode
        args.lower_power_mode = lower_power_mode
        args.upper_io_mode = upper_io_mode
        args.lower_io_mode = lower_io_mode
        args.load_view = load_view
        args.charge_panel = charge_panel
        sync_custom_profile(args)
        error = save_settings(args)
        recovering = bool(args.settings_save_error)
        args.settings_save_error = str(error) if error else ""
        if error:
            status = f"settings not saved: {error}"
            return False
        if recovering:
            status = "settings saved"
        return True

    def current_layout() -> DashboardLayout:
        active_charge_panel = effective_charge_panel(charge_panel, metrics.charge.battery, metrics.charge.usb_c)
        return resolve_dashboard_layout(
            *terminal_size, args, process_panel, active_charge_panel,
            diagnostic_active=charge_panel == "diagnostics" and not tailor_visible,
        )

    def io_poll_visible(layout: DashboardLayout | None = None) -> bool:
        max_y, max_x = terminal_size
        if max_y <= 0 or max_x <= 0:
            return layout_uses_io(args)
        if not dashboard_fits(max_y, max_x):
            return False
        layout = layout or current_layout()
        return layout.left_io_panel or any(
            placement.panel_id == "io" and placement.rect.h >= 5 and placement.rect.w >= 20 for placement in layout.panels
        )

    def process_poll_visible(*, for_actions: bool = False, layout: DashboardLayout | None = None) -> bool:
        if for_actions and args.navigation_focus != "process":
            return False
        max_y, max_x = terminal_size
        if for_actions and (
            sampler.latest is None or help_visible or menu_visible or tailor_visible or inspector_visible or process_filter_editor is not None
        ):
            return False
        if max_y <= 0 or max_x <= 0:
            return not for_actions and layout_uses_process(args, process_panel)
        if not dashboard_fits(max_y, max_x):
            return False
        layout = layout or current_layout()
        return any(
            placement.panel_id == "process" and process_table_fits(
                placement.rect, filter_processes(metrics.processes, args.process_filter) if for_actions else None,
            )
            for placement in layout.panels
        )

    def update_side_polling(layout: DashboardLayout | None = None) -> None:
        if layout is None and min(terminal_size) > 0:
            layout = current_layout()
        session.poll_state.update(io_poll_visible(layout), process_poll_visible(layout=layout), args.interval)
        args.inspector_polling = session.poll_state.snapshot()[:2]

    def diagnostic_view_rows(layout: DashboardLayout | None = None) -> list[tuple[str, str, str]]:
        placement = (layout or current_layout()).slot("diagnostics")
        return port_diagnostic_view_rows(metrics.charge.usb_c, args.diagnostic_index, placement.rect.w) if placement else []

    def cable_arrows_active() -> bool:
        max_y, max_x = terminal_size
        if sampler.latest is None or not dashboard_fits(max_y, max_x) or args.navigation_focus != "cable":
            return False
        active_charge_panel = effective_charge_panel(charge_panel, metrics.charge.battery, metrics.charge.usb_c)
        return cable_navigation_visible(current_layout(), args.layout, active_charge_panel, metrics.charge.usb_c, max_x)

    def scroll_processes(layout: DashboardLayout) -> None:
        nonlocal process_selected, pending_kill
        if (not graph_mouse.wheel_events or not visible_processes
                or sampler.latest is None or not dashboard_fits(*terminal_size)
                or help_visible or menu_visible or tailor_visible or inspector_visible or process_filter_editor is not None):
            return
        for x, y, step in graph_mouse.wheel_events:
            if any(p.panel_id == "process" and process_table_fits(p.rect, visible_processes)
                   and p.rect.x < x < p.rect.x + p.rect.w - 1
                   and p.rect.y < y < p.rect.y + p.rect.h - 1 for p in layout.panels):
                args.navigation_focus = "process"
                process_selected = int(clamp(process_selected + step, 0, max(0, len(visible_processes) - 1)))
                pending_kill = None

    def select_charge_panel(next_panel: str) -> None:
        nonlocal charge_panel, diagnostic_return_panel, process_selected, pending_kill
        if next_panel == "diagnostics" and charge_panel != "diagnostics":
            diagnostic_return_panel = charge_panel
        charge_panel = next_panel
        visible = effective_charge_panel(next_panel, metrics.charge.battery, metrics.charge.usb_c)
        args.navigation_focus = visible if visible in ("cable", "diagnostics") else "process"
        args.diagnostic_scroll = 0
        process_selected = 0
        pending_kill = None

    def set_custom_slot_config(panel_id: str | None = None, detail: str | None = None) -> None:
        slots = custom_grid_slot_ids(args.custom_grid)
        slot_id = args.custom_slot if args.custom_slot in slots else slots[0]
        args.custom_layout = update_custom_slot(getattr(args, "custom_layout", {}), slot_id, panel_id, detail, args.custom_grid)
        args.custom_layouts[args.custom_grid] = args.custom_layout
        args.layout = "custom"

    def tailor_layout_changed() -> None:
        nonlocal process_selected, pending_kill, status
        args.layout = "custom"
        slots = custom_grid_slot_ids(args.custom_grid)
        if args.custom_slot not in slots:
            args.custom_slot = slots[0]
        if args.tailor_target not in slots or args.tailor_target == args.custom_slot:
            args.tailor_target = next(slot for slot in slots if slot != args.custom_slot)
        process_selected = 0
        pending_kill = None
        if not process_poll_visible():
            metrics.clear_process_rows()
        if not io_poll_visible():
            metrics.clear_io()
        update_side_polling()
        save_ui_settings()

    def apply_grid_change(delta: int) -> None:
        next_grid = cycle_value(CUSTOM_GRIDS, args.custom_grid, delta)
        args.custom_layouts, args.custom_layout = switch_custom_grid(
            args.custom_grid, args.custom_layout, args.custom_layouts, next_grid,
        )
        args.custom_grid = next_grid
        args.custom_slot = custom_grid_slot_ids(next_grid)[0]
        tailor_layout_changed()

    def apply_tailor_change(delta: int, *, activate: bool = False) -> None:
        nonlocal status, tailor_name_editing, tailor_name_buffer
        item_id = TAILOR_MENU_ITEMS[tailor_menu_selected]
        status = f"tailor {item_id}"
        step = 1 if delta >= 0 else -1
        if item_id == "profile":
            sync_custom_profile(args)
            if len(args.custom_profiles) == 1:
                status = "one profile; choose Duplicate profile to create another"
                return
            profile_id = cycle_value(tuple(args.custom_profiles), args.custom_profile, step)
            activate_custom_profile(args, profile_id)
            tailor_layout_changed()
        elif item_id == "grid":
            apply_grid_change(step)
        elif item_id == "graph":
            args.custom_show_graph = not args.custom_show_graph
            tailor_layout_changed()
        elif item_id == "slot":
            args.custom_slot = cycle_value(custom_grid_slot_ids(args.custom_grid), args.custom_slot, step)
            args.tailor_target = next(slot for slot in custom_grid_slot_ids(args.custom_grid) if slot != args.custom_slot)
            save_ui_settings()
        elif item_id == "panel":
            current = custom_slot_config(args.custom_layout, args.custom_slot, args.custom_grid)["panel"]
            set_custom_slot_config(panel_id=cycle_value(CUSTOM_PANEL_IDS, current, step))
            tailor_layout_changed()
        elif item_id == "detail":
            config = custom_slot_config(args.custom_layout, args.custom_slot, args.custom_grid)
            set_custom_slot_config(detail=cycle_value(detail_levels_for_panel(config["panel"]), config["detail"], step))
            save_ui_settings()
        elif item_id == "name" and activate:
            tailor_name_buffer = args.custom_name
            tailor_name_decoder.reset()
            tailor_name_editing = True
        elif item_id == "duplicate" and activate:
            if not duplicate_custom_profile(args):
                status = "profile limit reached (16); rename or reuse an existing profile"
                return
            tailor_layout_changed()
        elif item_id == "delete" and activate:
            if len(args.custom_profiles) <= 1:
                status = "the last profile cannot be deleted"
                return
            args.tailor_confirm = "delete"
        elif item_id in ("swap", "copy"):
            if activate:
                if item_id == "copy":
                    args.tailor_confirm = "copy"
                else:
                    args.custom_layout = transfer_custom_slot(args.custom_layout, args.custom_slot, args.tailor_target, args.custom_grid, swap=True)
                    tailor_layout_changed()
            else:
                targets = tuple(slot for slot in custom_grid_slot_ids(args.custom_grid) if slot != args.custom_slot)
                args.tailor_target = cycle_value(targets, args.tailor_target, step)
        elif item_id == "reset" and activate:
            args.tailor_confirm = "reset"
        if not status.startswith("settings not saved:"):
            status = f"tailor {item_id} {tailor_menu_value_text(item_id, args)}"

    def toggle_graph_hold() -> None:
        nonlocal status, pending_kill
        pending_kill = None
        if args.held_graphs is not None:
            args.held_graphs = None
            status = "graphs live"
        elif sampler.latest is None or sampler.latest_stale:
            status = "graph hold waiting for fresh sample"
        else:
            args.held_graphs = HeldGraphs(history.snapshot(), copy.deepcopy(sampler.latest), copy.copy(metrics.io), time.monotonic())
            status = "graphs held; measurements continue"

    def begin_process_filter(*, inline: bool) -> None:
        nonlocal process_filter_editor, pending_kill
        shown = filter_processes(metrics.processes, args.process_filter)
        ordered = sorted_processes(shown, active_process_sort)
        selected = gpu_process_identity(ordered[process_selected]) if 0 <= process_selected < len(ordered) else None
        process_filter_editor = ProcessFilterEditor(
            args.process_filter, inline=inline, column_modes=process_sort_modes(shown), selection=selected,
        )
        args.process_filter_editor = process_filter_editor
        pending_kill = None

    def close_help() -> None:
        nonlocal help_visible, menu_visible
        help_visible = False
        if args.help_return_menu:
            menu_visible = True
        args.help_return_menu = False

    def apply_menu_change(delta: int) -> None:
        nonlocal upper_power_mode, lower_power_mode, upper_io_mode, lower_io_mode, load_view
        nonlocal process_panel, process_sort, charge_panel, colors, status
        nonlocal process_selected, pending_kill
        nonlocal inspector_visible, inspector_selected, menu_visible
        nonlocal tailor_visible, tailor_menu_visible, tailor_menu_selected, tailor_return_menu
        item_id = args.menu_navigation.item_id
        step = 1 if delta >= 0 else -1
        if item_id == "tailor":
            if delta > 0:
                args.layout = "custom"
                tailor_visible = tailor_menu_visible = True
                tailor_menu_selected = 0
                tailor_return_menu = True
                menu_visible = False
                tailor_layout_changed()
            return
        if item_id == "graph_hold":
            toggle_graph_hold()
            return
        if item_id == "process_filter":
            if delta > 0:
                begin_process_filter(inline=False)
            return
        if item_id == "port_diagnostics":
            if delta > 0:
                select_charge_panel("diagnostics")
                menu_visible = False
                update_side_polling()
                save_ui_settings()
            return
        if item_id == "sources":
            if delta > 0:
                inspector_visible = True
                args.inspector_kind = item_id
                inspector_selected = 0
                pending_kill = None
            return
        if item_id == "theme":
            names = tuple(THEMES)
            args.theme = cycle_value(names, args.theme, step)
            colors = init_colors(args.theme)
        elif item_id in ("rounded_borders", "show_ssd"):
            setattr(args, item_id, not getattr(args, item_id, True))
        elif item_id == "revoke_sudo_on_exit":
            args.revoke_sudo_on_exit = not getattr(args, "revoke_sudo_on_exit", False)
        elif item_id == "graph_hover":
            args.graph_hover = not getattr(args, "graph_hover", True)
        elif item_id == "graph_history_minutes":
            args.graph_history_minutes = cycle_value(GRAPH_HISTORY_MINUTES, getattr(args, "graph_history_minutes", 10), step)
            history.configure_retention(args.graph_history_minutes, time.monotonic())
            if args.held_graphs is not None:
                args.held_graphs.history.configure_retention(args.graph_history_minutes, args.held_graphs.held_at)
        elif item_id == "diagnostics_in_cycle":
            placement = cycle_value(PORT_DIAGNOSTIC_PLACEMENTS, diagnostics_placement(args), step)
            args.diagnostics_in_cycle = placement in ("cycle", "both")
            args.diagnostics_in_focus = placement in ("focus", "both")
            if not args.diagnostics_in_cycle and charge_panel == "diagnostics":
                select_charge_panel(diagnostic_return_panel)
        elif item_id == "layout":
            args.layout = cycle_value(LAYOUTS, args.layout, step)
            if not process_poll_visible():
                metrics.clear_process_rows()
            if not io_poll_visible():
                metrics.clear_io()
        elif item_id == "interval":
            if step > 0:
                args.interval = round(min(MAX_INTERVAL, args.interval + interval_step(args.interval)), 1)
            else:
                args.interval = round(max(MIN_INTERVAL, args.interval - interval_step(args.interval)), 1)
            restart_stream()
        elif item_id == "show_io":
            args.show_io = not args.show_io
            if not args.show_io:
                metrics.clear_io()
        elif item_id == "graph_view":
            args.graph_view = cycle_value(GRAPH_VIEWS, args.graph_view, step)
        elif item_id == "upper_power":
            upper_power_mode = cycle_value(POWER_MODES, upper_power_mode, step)
        elif item_id == "lower_power":
            lower_power_mode = cycle_value(POWER_MODES, lower_power_mode, step)
        elif item_id == "upper_io":
            upper_io_mode = cycle_value(IO_MODES, upper_io_mode, step)
        elif item_id == "lower_io":
            lower_io_mode = cycle_value(IO_MODES, lower_io_mode, step)
        elif item_id == "load_view":
            load_view = cycle_value(LOAD_VIEWS, load_view, step)
        elif item_id == "process_panel":
            process_panel = cycle_value(PROCESS_PANEL_MODES, process_panel, step)
            if not process_poll_visible():
                metrics.clear_process_rows()
        elif item_id == "process_sort":
            shown = filter_processes(metrics.processes, args.process_filter)
            process_sort = cycle_process_sort(shown, effective_process_sort(shown, process_sort), step)
            process_selected = 0
            pending_kill = None
        elif item_id == "charge_panel":
            select_charge_panel(next_charge_panel(charge_panel, step, metrics.charge.battery, metrics.charge.usb_c, getattr(args, "diagnostics_in_cycle", True)))
        elif item_id == "allow_root_kill":
            args.allow_root_kill = not bool(getattr(args, "allow_root_kill", False))
        elif item_id == "alert_temp":
            args.alert_temp_c = round(clamp(float(args.alert_temp_c) + step * 1.0, 40.0, 125.0), 1)
        elif item_id == "alert_swap":
            args.alert_swap_gib = round(clamp(float(args.alert_swap_gib) + step * 0.25, 0.0, 1024.0), 2)
        elif item_id == "alert_battery":
            args.alert_battery_drain_w = round(clamp(float(args.alert_battery_drain_w) + step * 1.0, 0.0, 250.0), 1)
        status = (
            f"menu {next(label for key, label, _desc in MENU_ITEMS if key == item_id)} "
            f"{menu_value_text(item_id, args, upper_power_mode, lower_power_mode, upper_io_mode, lower_io_mode, load_view, process_panel, process_sort, charge_panel, sampler.latest)}"
        )
        update_side_polling()
        save_ui_settings()

    def restart_stream(manual: bool = True) -> None:
        sampler.restart(args.interval, manual=manual)

    update_side_polling()
    session.poll_state.observe_clock()
    themes = list(THEMES)
    layouts = list(LAYOUTS)

    try:
        session.start()
        while True:
            max_y, max_x = stdscr.getmaxyx()
            if terminal_size != (max_y, max_x):
                graph_mouse.position = None
            terminal_size = (max_y, max_x)
            if session.sudo_keeper.last_error:
                status = f"sudo refresh failed: {session.sudo_keeper.last_error}"
            history.prune(time.monotonic())
            graph_mouse.configure(getattr(args, "graph_hover", True) and not (tailor_visible or inspector_visible or process_filter_editor is not None))
            if session.handle_clock_gap(args.diagnostic_index):
                args.held_graphs = None
                status = "clock gap; waiting for fresh samples"
            poll_io, poll_processes, _, _ = session.poll_state.snapshot()
            metrics.expire(args.interval, poll_io, poll_processes, args.diagnostic_index)
            sampler_status = sampler.poll()
            if sampler_status is not None:
                status = sampler_status
            while True:
                try:
                    update = session.side_queue.get_nowait()
                except queue.Empty:
                    break
                charge_updated, selected_key = metrics.apply(update, args.interval, args.diagnostic_index)
                if charge_updated:
                    reconcile_charge_selection(metrics.charge, args, selected_key)
            if process_revision != metrics.process_revision:
                process_revision = metrics.process_revision
                process_selected = 0
                pending_kill = None
            args.inspector_process_received = metrics.processes_received
            frame_layout = current_layout()
            update_side_polling(frame_layout)
            metrics.refresh_process_gpu(process_poll_visible(layout=frame_layout))
            visible_processes = filter_processes(metrics.processes, args.process_filter)
            args.process_filter_total = len(metrics.processes)
            process_selected = min(process_selected, max(0, len(visible_processes) - 1))
            active_charge_panel = effective_charge_panel(charge_panel, metrics.charge.battery, metrics.charge.usb_c)
            args.navigation_targets = dashboard_navigation_targets(
                frame_layout, args.layout, active_charge_panel, metrics.charge.usb_c, visible_processes, max_x,
                sample_ready=sampler.latest is not None,
            ) if dashboard_fits(max_y, max_x) else ()
            if not (help_visible or menu_visible or tailor_visible or inspector_visible or process_filter_editor is not None):
                focus = effective_navigation_focus(args.navigation_focus, args.navigation_targets)
                if focus != args.navigation_focus:
                    pending_kill = None
                    args.navigation_focus = focus
            next_process_sort = effective_process_sort(visible_processes, process_sort)
            if next_process_sort != active_process_sort:
                active_process_sort = next_process_sort
                process_selected = 0
                pending_kill = None
            if "process" not in args.navigation_targets:
                process_selected = 0
                pending_kill = None
            elif not process_poll_visible(for_actions=True, layout=frame_layout):
                pending_kill = None
            if charge_panel == "diagnostics":
                args.diagnostic_scroll = int(clamp(args.diagnostic_scroll, 0, max(0, len(diagnostic_view_rows(frame_layout)) - 1)))

            if session.poll_state.observe_clock() != metrics.observation_epoch:
                continue
            draw_dashboard(
                stdscr,
                sampler.latest,
                history,
                metrics.memory,
                metrics.charge.battery,
                metrics.charge.usb_c,
                metrics.io,
                visible_processes,
                dict(colors, navigation_suspended=inspector_visible or process_filter_editor is not None),
                args,
                status,
                upper_power_mode,
                lower_power_mode,
                upper_io_mode,
                lower_io_mode,
                load_view,
                process_panel,
                active_process_sort,
                charge_panel,
                process_selected,
                pending_kill.pid if pending_kill else None,
                tuple(metrics.warnings.values()),
                help_visible,
                menu_visible,
                menu_selected,
                tailor_visible,
                tailor_menu_visible,
                tailor_menu_selected,
                tailor_name_buffer,
                tailor_name_editing,
                tailor_grid_visible,
                frame_layout,
                tuple(metrics.charge.liquid_reports.items()),
            )
            if not (help_visible or menu_visible or tailor_visible or inspector_visible or process_filter_editor is not None):
                draw_graph_hover(stdscr, graph_history(args, history), graph_mouse.position, dict(colors, rounded_borders=getattr(args, "rounded_borders", True)))
                stdscr.refresh()
            if inspector_visible:
                inspector_rows = data_source_rows(
                    args, sampler.latest, metrics.memory, metrics.charge.battery, metrics.charge.usb_c,
                    metrics.io, metrics.processes, metrics.warnings.values(),
                    bandwidth=metrics.memory_bandwidth,
                )
                inspector_selected = int(clamp(inspector_selected, 0, max(0, len(inspector_rows) - 1)))
                draw_data_sources_overlay(stdscr, dict(colors, rounded_borders=getattr(args, "rounded_borders", True)), inspector_rows, inspector_selected)
                stdscr.refresh()
            if process_filter_editor is not None:
                inline_visible = process_filter_editor.inline and sampler.latest is not None and dashboard_fits(max_y, max_x) and any(
                    p.panel_id == "process" and process_table_fits(p.rect, column_modes=process_filter_editor.column_modes)
                    for p in frame_layout.panels
                )
                if not inline_visible:
                    draw_process_filter_editor(stdscr, process_filter_editor, dict(colors, rounded_borders=getattr(args, "rounded_borders", True)))
                stdscr.refresh()
            key = graph_mouse.read_key(stdscr)
            if not (tailor_visible or inspector_visible or process_filter_editor is not None) and (help_visible or menu_visible):
                scroll_category_overlay(max_y, max_x, args.help_navigation if help_visible else args.menu_navigation,
                                        graph_mouse.wheel_events, help_page=help_visible,
                                        diagnostics=getattr(args, "diagnostics_in_cycle", True), contextual=args.help_return_menu)
            scroll_processes(frame_layout)
            if process_filter_editor is not None:
                action = process_filter_editor.feed(key)
                query = process_filter_editor.original_query if action == "cancel" else process_filter_editor.text.strip()
                if query != args.process_filter or action is not None:
                    args.process_filter = query
                    visible_processes = filter_processes(metrics.processes, args.process_filter)
                    active_process_sort = effective_process_sort(visible_processes, process_sort)
                    ordered = sorted_processes(visible_processes, active_process_sort)
                    restore_selection = action == "cancel" or query == process_filter_editor.original_query
                    selected = process_filter_editor.selection if restore_selection else None
                    process_selected = next((i for i, process in enumerate(ordered) if gpu_process_identity(process) == selected), 0)
                if action == "apply":
                    status = "process filter applied" if args.process_filter else "all processes shown"
                elif action == "cancel":
                    status = "process filter restored"
                if action is not None:
                    process_filter_editor = None
                    args.process_filter_editor = None
                pending_kill = None
                continue
            if inspector_visible:
                if key in (27, ord("q"), ord("Q")):
                    inspector_visible = False
                elif key in (curses.KEY_UP, curses.KEY_DOWN):
                    inspector_selected = cycle_index(inspector_selected, -1 if key == curses.KEY_UP else 1, len(inspector_rows))
                continue
            if tailor_name_editing:
                if key == -1:
                    continue
                if key in (27,):
                    tailor_name_editing = False
                    tailor_name_buffer = ""
                    status = "tailor name cancelled"
                    continue
                if key in (curses.KEY_ENTER, 10, 13):
                    cleaned = clean_custom_name(tailor_name_buffer)
                    error = custom_name_error(cleaned)
                    if any(
                        key != args.custom_profile and record["name"].casefold() == cleaned.casefold()
                        for key, record in args.custom_profiles.items()
                    ):
                        error = "profile name already exists"
                    if error is not None:
                        status = f"tailor name rejected: {error}"
                        continue
                    else:
                        args.custom_name = cleaned
                        status = f"tailor name {args.custom_name}"
                        save_ui_settings()
                    tailor_name_editing = False
                    tailor_name_buffer = ""
                    continue
                tailor_name_buffer = update_text_input(tailor_name_buffer, key, tailor_name_decoder, 32)
                continue
            if tailor_visible and args.tailor_confirm:
                if key == 27:
                    args.tailor_confirm = ""
                elif key in (curses.KEY_ENTER, 10, 13):
                    if args.tailor_confirm == "reset":
                        args.custom_layout = {}
                    elif args.tailor_confirm == "delete":
                        delete_custom_profile(args)
                    else:
                        args.custom_layout = transfer_custom_slot(
                            args.custom_layout, args.custom_slot, args.tailor_target, args.custom_grid,
                        )
                    args.tailor_confirm = ""
                    status = {"reset": "grid reset", "delete": "profile deleted"}.get(TAILOR_MENU_ITEMS[tailor_menu_selected], "field copied")
                    tailor_layout_changed()
                elif key in (ord("T"), ord("q"), ord("Q")):
                    args.tailor_confirm = ""
                    tailor_visible = False
                    tailor_menu_visible = False
                    menu_visible = tailor_return_menu
                    tailor_return_menu = False
                continue
            if key in (ord("q"), ord("Q"), 27):
                if tailor_visible:
                    tailor_menu_visible = False
                    tailor_visible = False
                    menu_visible = tailor_return_menu
                    tailor_return_menu = False
                    continue
                if key == 27 and menu_visible and args.menu_navigation.back():
                    continue
                if help_visible:
                    if key == 27 and not args.help_return_menu and args.help_navigation.back():
                        continue
                    close_help()
                    continue
                if menu_visible:
                    menu_visible = False
                    continue
                if key == 27 and charge_panel == "diagnostics":
                    select_charge_panel(diagnostic_return_panel)
                    args.navigation_focus = "process"
                    status = "port diagnostics closed"
                    update_side_polling()
                    save_ui_settings()
                    continue
                if key == 27:
                    if pending_kill is not None:
                        status = "process TERM cancelled"
                    pending_kill = None
                    continue
                break
            if tailor_visible:
                if key == ord("T"):
                    tailor_visible = False
                    tailor_menu_visible = False
                    menu_visible = tailor_return_menu
                    tailor_return_menu = False
                    status = "tailor closed"
                elif (slot_id := tailor_slot_for_key(key, args.custom_grid)) is not None:
                    args.custom_slot = slot_id
                    args.tailor_target = next(slot for slot in custom_grid_slot_ids(args.custom_grid) if slot != slot_id)
                    tailor_menu_selected = TAILOR_MENU_ITEMS.index("panel")
                    status = f"tailor field {tailor_slot_number(slot_id, args.custom_grid)}"
                    save_ui_settings()
                elif key in (curses.KEY_UP, curses.KEY_DOWN, ord("\t")):
                    step = -1 if key == curses.KEY_UP else 1
                    tailor_menu_selected = cycle_index(tailor_menu_selected, step, len(TAILOR_MENU_ITEMS))
                elif key == curses.KEY_LEFT:
                    apply_tailor_change(-1)
                elif key == curses.KEY_RIGHT:
                    apply_tailor_change(1)
                elif key in (curses.KEY_ENTER, 10, 13):
                    apply_tailor_change(1, activate=True)
                continue
            if help_visible:
                navigation = args.help_navigation
                if key == ord("?"):
                    close_help()
                elif key in (ord("m"), ord("M")):
                    returning = args.help_return_menu
                    close_help()
                    menu_visible = True
                    if not returning:
                        args.menu_navigation.in_content = False
                elif key in (ord("\t"), curses.KEY_BTAB):
                    navigation.in_content = not navigation.in_content
                elif key in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT):
                    navigation.in_content = True
                elif key == curses.KEY_LEFT:
                    navigation.in_content = False
                elif key in (curses.KEY_HOME, curses.KEY_END):
                    if navigation.in_content:
                        count = help_scroll_count(max_y, max_x, navigation, getattr(args, "diagnostics_in_cycle", True), contextual=args.help_return_menu)
                        navigation.positions[navigation.current.key] = count - 1 if key == curses.KEY_END else 0
                    else:
                        navigation.category = len(navigation.categories) - 1 if key == curses.KEY_END else 0
                elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
                    frame, sidebar, content = overlay_geometry(max_y, max_x, navigation, help_page=True)
                    if frame.h >= 8 and frame.w >= 36 and content.h:
                        count = help_scroll_count(max_y, max_x, navigation, getattr(args, "diagnostics_in_cycle", True), contextual=args.help_return_menu)
                        page = key in (curses.KEY_PPAGE, curses.KEY_NPAGE)
                        step = (content.h if navigation.in_content else sidebar.h) if page else 1
                        navigation.move(-step if key in (curses.KEY_UP, curses.KEY_PPAGE) else step, content_count=count, wrap=not page)
                continue
            if menu_visible:
                navigation = args.menu_navigation
                frame, _sidebar, content = overlay_geometry(max_y, max_x, navigation)
                if key in (ord("m"), ord("M")):
                    menu_visible = False
                elif key == ord("?"):
                    args.help_navigation = menu_help_navigation(navigation.item_id, max_y, max_x, getattr(args, "diagnostics_in_cycle", True))
                    args.help_return_menu = True
                    help_visible, menu_visible = True, False
                elif key in (ord("\t"), curses.KEY_BTAB):
                    navigation.in_content = not navigation.in_content
                elif frame.h >= 8 and frame.w >= 36 and content.h:
                    if key in (curses.KEY_HOME, curses.KEY_END):
                        if navigation.in_content:
                            navigation.positions[navigation.current.key] = len(navigation.current.items) - 1 if key == curses.KEY_END else 0
                        else:
                            navigation.category = len(navigation.categories) - 1 if key == curses.KEY_END else 0
                    elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
                        page = key in (curses.KEY_PPAGE, curses.KEY_NPAGE)
                        step = content.h if page else 1
                        navigation.move(-step if key in (curses.KEY_UP, curses.KEY_PPAGE) else step, wrap=not page)
                    elif key in (ord("s"), ord("S")):
                        if save_ui_settings():
                            status = "settings saved"
                    elif not navigation.in_content and key in (curses.KEY_RIGHT, curses.KEY_ENTER, 10, 13, ord(" ")):
                        navigation.in_content = True
                    elif navigation.in_content:
                        if key == curses.KEY_LEFT:
                            apply_menu_change(-1)
                        elif key in (curses.KEY_RIGHT, curses.KEY_ENTER, 10, 13, ord(" ")):
                            apply_menu_change(1)
                menu_selected = next(i for i, item in enumerate(MENU_ITEMS) if item[0] == navigation.item_id)
                continue
            if not help_visible and key in (ord("\t"), curses.KEY_BTAB):
                if len(args.navigation_targets) > 1:
                    args.navigation_focus = cycle_value(args.navigation_targets, args.navigation_focus,
                                                        -1 if key == curses.KEY_BTAB else 1)
                    pending_kill = None
                continue
            if charge_panel == "diagnostics" and (args.navigation_focus == "diagnostics" or help_visible):
                if key in (curses.KEY_LEFT, curses.KEY_RIGHT, curses.KEY_UP, curses.KEY_DOWN):
                    if not help_visible:
                        if key in (curses.KEY_LEFT, curses.KEY_RIGHT):
                            args.diagnostic_index = cycle_index(args.diagnostic_index, -1 if key == curses.KEY_LEFT else 1, len(metrics.charge.usb_c.diagnostics))
                            args.diagnostic_scroll = 0
                        else:
                            rows = diagnostic_view_rows()
                            args.diagnostic_scroll = cycle_index(args.diagnostic_scroll, -1 if key == curses.KEY_UP else 1, len(rows))
                    continue
                if key in (ord("k"), ord("K")) or help_visible and key in (ord("b"), ord("B"), ord("p"), ord("P")):
                    continue
            if pending_kill is not None and time.monotonic() > pending_kill.until:
                pending_kill = None
            if not help_visible and key in (curses.KEY_LEFT, curses.KEY_RIGHT) and cable_arrows_active():
                args.cable_port_label = cycle_cable_port(metrics.charge.usb_c, args.cable_port_label, -1 if key == curses.KEY_LEFT else 1)
                pending_kill = None
                status = f"cable {args.cable_port_label}"
                continue
            if key in (ord("+"), ord("=")):
                args.interval = round(max(MIN_INTERVAL, args.interval - interval_step(args.interval)), 1)
                status = f"interval {interval_text(args.interval)} applied"
                restart_stream()
                save_ui_settings()
            elif key == ord("?"):
                args.help_return_menu = False
                help_visible = not help_visible
            elif key in (ord("h"), ord("H")):
                if not help_visible:
                    toggle_graph_hold()
            elif key in (ord("m"), ord("M")):
                menu_visible = not menu_visible
                args.menu_navigation.in_content = False
                help_visible = False
            elif key in (ord("-"), ord("_")):
                args.interval = round(min(MAX_INTERVAL, args.interval + interval_step(args.interval)), 1)
                status = f"interval {interval_text(args.interval)} applied"
                restart_stream()
                save_ui_settings()
            elif key in (ord("r"), ord("R")):
                args.held_graphs = None
                history.clear_power()
                status = "power peaks/history reset"
            elif key == ord("t"):
                index = (themes.index(args.theme) + 1) % len(themes)
                args.theme = themes[index]
                colors = init_colors(args.theme)
                save_ui_settings()
            elif key == ord("T"):
                tailor_return_menu = False
                args.layout = "custom"
                tailor_visible = True
                tailor_menu_visible = True
                tailor_grid_visible = False
                tailor_menu_selected = 0
                help_visible = False
                menu_visible = False
                status = "tailor open"
                tailor_layout_changed()
            elif key in (ord("v"), ord("V")):
                index = (layouts.index(args.layout) + 1) % len(layouts)
                args.layout = layouts[index]
                if args.layout != "custom":
                    tailor_visible = False
                    tailor_menu_visible = False
                    tailor_grid_visible = False
                status = f"layout {args.layout}"
                if not process_poll_visible():
                    metrics.clear_process_rows()
                if not io_poll_visible():
                    metrics.clear_io()
                update_side_polling()
                save_ui_settings()
            elif key in (ord("d"), ord("D")):
                args.show_io = not args.show_io
                status = "disk/net shown" if args.show_io else "disk/net hidden"
                metrics.clear_io()
                update_side_polling()
                save_ui_settings()
            elif key in (ord("l"), ord("L")):
                load_view = "graph" if load_view == "rows" else "rows"
                save_ui_settings()
            elif key in (ord("b"), ord("B")):
                select_charge_panel(next_charge_panel(charge_panel, 1, metrics.charge.battery, metrics.charge.usb_c, getattr(args, "diagnostics_in_cycle", True)))
                status = f"charge panel {'power input' if charge_panel == 'usb' else charge_panel}"
                update_side_polling()
                save_ui_settings()
            elif key in (ord("i"), ord("I")):
                index = (IO_MODES.index(upper_io_mode) + 1) % len(IO_MODES)
                upper_io_mode = IO_MODES[index]
                status = f"io upper {IO_MODE_LABELS[upper_io_mode]}"
                save_ui_settings()
            elif key in (ord("o"), ord("O")):
                index = (IO_MODES.index(lower_io_mode) + 1) % len(IO_MODES)
                lower_io_mode = IO_MODES[index]
                status = f"io lower {IO_MODE_LABELS[lower_io_mode]}"
                save_ui_settings()
            elif key in (curses.KEY_ENTER, 10, 13):
                if active_process_sort == "name" and process_poll_visible(for_actions=True):
                    begin_process_filter(inline=True)
            elif key == curses.KEY_UP:
                if process_poll_visible(for_actions=True):
                    process_selected = cycle_index(process_selected, -1, len(visible_processes))
                    pending_kill = None
            elif key == curses.KEY_DOWN:
                if process_poll_visible(for_actions=True):
                    process_selected = cycle_index(process_selected, 1, len(visible_processes))
                    pending_kill = None
            elif key == curses.KEY_LEFT:
                if process_poll_visible(for_actions=True):
                    process_sort = cycle_process_sort(visible_processes, active_process_sort, -1)
                    process_selected = 0
                    pending_kill = None
                    status = f"process sort {process_sort}"
                    save_ui_settings()
            elif key == curses.KEY_RIGHT:
                if process_poll_visible(for_actions=True):
                    process_sort = cycle_process_sort(visible_processes, active_process_sort, 1)
                    process_selected = 0
                    pending_kill = None
                    status = f"process sort {process_sort}"
                    save_ui_settings()
            elif key in (ord("k"), ord("K")):
                if process_poll_visible(for_actions=True):
                    ordered = sorted_processes(visible_processes, active_process_sort)
                    if 0 <= process_selected < len(ordered):
                        target = ordered[process_selected]
                        now = time.monotonic()
                        root_kill_blocked = is_root_process() and not bool(getattr(args, "allow_root_kill", False))
                        protected_pid = target.pid in {1, os.getpid()}
                        if protected_pid:
                            status = f"process {target.pid} is protected"
                            pending_kill = None
                        elif root_kill_blocked:
                            status = "root process kill disabled in settings"
                            pending_kill = None
                        elif pending_kill is not None and pending_kill.pid == target.pid and now <= pending_kill.until:
                            fresh = read_process_for_kill(target.pid)
                            if fresh is None:
                                status = f"process {target.pid} already exited"
                                pending_kill = None
                                session.request_process_refresh()
                                continue
                            if not pending_kill.matches(fresh):
                                status = f"process {target.pid} changed; kill cancelled"
                                pending_kill = None
                                session.request_process_refresh()
                                continue
                            try:
                                os.kill(target.pid, signal.SIGTERM)
                                status = f"sent TERM to {target.pid} {target.command}"
                            except PermissionError:
                                status = f"cannot kill {target.pid}: permission denied"
                            except ProcessLookupError:
                                status = f"process {target.pid} already exited"
                            except Exception as exc:
                                status = f"kill failed: {exc}"
                            pending_kill = None
                        else:
                            fresh = read_process_for_kill(target.pid)
                            if fresh is None:
                                status = f"process {target.pid} already exited"
                                pending_kill = None
                                session.request_process_refresh()
                                continue
                            if not process_identity_matches(target, fresh):
                                status = f"process {target.pid} changed; kill cancelled"
                                pending_kill = None
                                session.request_process_refresh()
                                continue
                            pending_kill = PendingKill.from_process(fresh, now + KILL_CONFIRM_SECONDS)
                            status = f"press k again to TERM {fresh.pid} {fresh.command}"
            elif key == ord("s"):
                lower_power_mode = "soc"
                save_ui_settings()
            elif key == ord("c"):
                lower_power_mode = "cpu"
                save_ui_settings()
            elif key == ord("g"):
                lower_power_mode = "gpu"
                save_ui_settings()
            elif key == ord("a"):
                lower_power_mode = "ane"
                save_ui_settings()
            elif key == ord("S"):
                upper_power_mode = "soc"
                save_ui_settings()
            elif key == ord("C"):
                upper_power_mode = "cpu"
                save_ui_settings()
            elif key == ord("G"):
                upper_power_mode = "gpu"
                save_ui_settings()
            elif key == ord("A"):
                upper_power_mode = "ane"
                save_ui_settings()
            elif key in (ord("p"), ord("P")):
                process_panel = cycle_value(PROCESS_PANEL_MODES, process_panel, 1)
                args.navigation_focus = "process"
                process_selected = min(process_selected, max(0, len(metrics.processes) - 1))
                pending_kill = None
                status = f"process panel {process_panel}"
                if not process_poll_visible():
                    metrics.clear_process_rows()
                update_side_polling()
                save_ui_settings()
            elif key == ord("n"):
                index = (POWER_MODES.index(lower_power_mode) + 1) % len(POWER_MODES)
                lower_power_mode = POWER_MODES[index]
                save_ui_settings()
            elif key == ord("u"):
                index = (POWER_MODES.index(upper_power_mode) + 1) % len(POWER_MODES)
                upper_power_mode = POWER_MODES[index]
                save_ui_settings()
    finally:
        args.held_graphs = None
        args.process_filter_editor = None
        try:
            graph_mouse.restore()
            save_ui_settings()
        finally:
            session.stop()


def run_probe(args: argparse.Namespace) -> int:
    ensure_powermetrics_access(args)
    if args.mock:
        sample = next(MockStream(int(args.interval * 1000)).samples())
        print_sample(sample)
        return 0

    previous_cpu: CpuLoadSnapshot | None = None
    try:
        previous_cpu = read_cpu_load_snapshot()
    except Exception:
        previous_cpu = None
    cmd = powermetrics_command(int(args.interval * 1000), "1")
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            timeout=max(5.0, args.interval + 4.0),
            env=system_environment(),
        )
    except subprocess.TimeoutExpired:
        print_console("powermetrics timed out while collecting a probe sample", file=sys.stderr)
        return 1
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "ignore") or proc.stdout.decode("utf-8", "ignore")
        print_console(detail, file=sys.stderr)
        return proc.returncode
    raw = proc.stdout.split(b"\0", 1)[0].strip()
    if not raw:
        print_console("powermetrics returned an empty probe sample", file=sys.stderr)
        return 1
    try:
        obj = plistlib.loads(raw)
    except Exception as exc:
        print_console(f"powermetrics plist parse failed: {exc}", file=sys.stderr)
        return 1
    if not isinstance(obj, dict):
        print_console("powermetrics did not return a plist dictionary", file=sys.stderr)
        return 1
    sample = sample_from_plist(obj, interval_s=args.interval)
    if not powermetrics_sample_is_usable(sample):
        print_console(sample.warning or "powermetrics sample contained no usable telemetry", file=sys.stderr)
        return 1
    if is_intel_sample(sample):
        try:
            apply_system_cpu_usage(sample, cpu_usage_from_snapshots(previous_cpu, read_cpu_load_snapshot()))
        except Exception:
            pass
    if not is_intel_sample(sample) or sample.soc_temp_c is None or sample.temp_max_c is None:
        apply_hid_temperatures(sample)
    else:
        apply_indexed_fans(sample)
    apply_storage_health(sample, wait_s=0.5)
    print_sample(sample)
    if args.raw:
        print_console("\nFlattened powermetrics keys and values (not anonymized):")
        for path, value in sorted(flatten(obj), key=lambda item: item[0].lower()):
            if isinstance(value, bytes):
                value = value.decode("utf-8", "ignore")
            print_console(f"{path}: {value}")
    return 0


def print_sample(sample: MetricSample) -> None:
    print_console(f"CPU power:    {fmt_power(sample.cpu_power_mw)}")
    print_console(f"GPU power:    {fmt_power(sample.gpu_power_mw)}")
    print_console(f"ANE/NPU power:{fmt_power(sample.ane_power_mw):>10}")
    if sample.ram_power_mw is not None:
        print_console(f"RAM power:    {fmt_power(sample.ram_power_mw)}")
    print_console(f"Media power:  {fmt_power(sample.media_power_mw)}")
    if is_intel_sample(sample):
        print_console(f"Package:      {fmt_power(effective_total_power_mw(sample))}")
        print_console(f"CPU usage:    {fmt_pct(current_cpu_usage(sample))}  {fmt_freq(sample.p_freq_mhz)}")
    else:
        print_console(f"SoC/Total:    {fmt_power(effective_total_power_mw(sample))}")
        print_console(f"P usage:      {fmt_pct(sample.p_usage_pct)}  {fmt_freq(sample.p_freq_mhz)}")
        print_console(f"E usage:      {fmt_pct(sample.e_usage_pct)}  {fmt_freq(sample.e_freq_mhz)}")
    print_console(f"GPU usage:    {fmt_pct(sample.gpu_usage_pct)}  {fmt_freq(sample.gpu_freq_mhz)}")
    print_console(f"ANE usage:    {fmt_pct(sample.ane_usage_pct)}")
    print_console(f"Media usage:  {fmt_pct(sample.media_usage_pct)}")
    has_detailed_temperatures = any(
        value is not None
        for value in (
            sample.cpu_temp_avg_c,
            sample.cpu_temp_max_c,
            sample.gpu_temp_avg_c,
            sample.gpu_temp_max_c,
        )
    )
    if has_detailed_temperatures:
        print_console(f"CPU temp avg: {fmt_temp(sample.cpu_temp_avg_c)}")
        print_console(f"CPU temp max: {fmt_temp(sample.cpu_temp_max_c)}")
        print_console(f"GPU temp avg: {fmt_temp(sample.gpu_temp_avg_c)}")
        print_console(f"GPU temp max: {fmt_temp(sample.gpu_temp_max_c)}")
        print_console(f"Temp max:     {fmt_temp(sample.temp_max_c)}")
    else:
        print_console(f"Temp avg:     {fmt_temp(sample.soc_temp_c)}")
        print_console(f"Temp max:     {fmt_temp(sample.temp_max_c)}")
    if sample.temp_max_source:
        print_console(f"Max source:   {sample.temp_max_source}")
    if sample.temperature_source or has_detailed_temperatures:
        print_console(f"Temp source:  {sample.temperature_source or 'n/a'}")
    for label, value in (
        ("iGPU die", sample.gpu_die_temp_c), ("CPU PECI", sample.cpu_peci_temp_c),
        ("CPU proximity", sample.cpu_proximity_temp_c), ("RAM proximity", sample.memory_proximity_temp_c),
        ("PCH die", sample.pch_die_temp_c),
        ("SSD (SMART)", sample.ssd_temp_c),
    ):
        if value is not None:
            print_console(f"{label}: {fmt_temp(value)}")
    for key, rpm in sample.fan_rpms.items():
        print_console(f"Fan {key[1]} ({key}): {rpm:.0f} rpm")
    if sample.fan_rpm is not None and not sample.fan_rpms:
        print_console(f"Fan:          {sample.fan_rpm:.0f} rpm")
    if sample.raw_smc_temperatures_c:
        print_console("Raw SMC temperatures (unassigned; excluded from summaries/hotspot):")
        for key, value in sample.raw_smc_temperatures_c.items():
            print_console(f"  {key}: {fmt_temp(value)}")
    print_console(f"Battery:      {fmt_power(sample.battery_power_mw)}")
    if sample.memory_bandwidth_gbps:
        bandwidth = ", ".join(f"{name} {value}" for name, value in memory_bandwidth_rows(sample))
        print_console(f"Mem BW:       {bandwidth}")
    print_console(f"Thermal:      {sample.thermal_pressure or 'n/a'}")
    print_console(f"Throttled:    {sample.throttled if sample.throttled is not None else 'unknown'}")
    if sample.throttle_reasons:
        print_console(f"Throttle:     {', '.join(sample.throttle_reasons)}")
    if sample.performance_limit_reasons:
        print_console(f"Perf reasons: {', '.join(sample.performance_limit_reasons)}")
    print_console(f"Raw keys:     {sample.raw_keys or 'n/a'}")


def display_path(path: Path) -> str:
    try:
        resolved = path.expanduser().resolve(strict=False)
        home = real_user_home().expanduser().resolve(strict=False)
        try:
            relative = resolved.relative_to(home)
        except ValueError:
            return str(path)
        return "~" if str(relative) == "." else str(Path("~") / relative)
    except Exception:
        return str(path)


def anonymize_text_paths(value: Any) -> str:
    text = str(value)
    try:
        home = str(real_user_home().expanduser().resolve(strict=False))
        if home:
            text = re.sub(rf"{re.escape(home)}(?=$|/)", "~", text)
    except Exception:
        pass
    return sanitize_terminal_text(text)


def nearest_existing_parent(path: Path) -> Path:
    current = path.parent
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def can_write_settings() -> bool:
    parent = nearest_existing_parent(SETTINGS_PATH)
    return os.access(parent, os.W_OK)


def check_command(name: str) -> tuple[str, str]:
    path = SYSTEM_COMMANDS.get(name)
    if path is None:
        return "fail", "no trusted path configured"
    return ("ok", path) if os.access(path, os.X_OK) else ("fail", f"missing at {path}")


def diagnostic_rows(args: argparse.Namespace | None = None) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []

    def add(name: str, status: str, note: str) -> None:
        rows.append((name, status, note))

    add("macOS", "ok" if sys.platform == "darwin" else "fail", platform.platform())
    process_machine = platform.machine() or "unknown"
    machine, translated = physical_machine(process_machine)
    if translated:
        add("platform", "warn", f"Apple Silicon {machine}; Python runs through Rosetta ({process_machine})")
    elif machine in {"arm64", "aarch64"}:
        add("platform", "ok", f"Apple Silicon {machine}")
    elif machine in {"x86_64", "amd64"}:
        add("platform", "ok", f"Intel {machine}; available metrics depend on hardware/macOS")
    else:
        add("platform", "fail", machine)
    py_ok = sys.version_info >= (3, 10)
    add("Python", "ok" if py_ok else "fail", platform.python_version())
    add("settings", "ok" if can_write_settings() else "warn", display_path(SETTINGS_PATH))

    for command in ("powermetrics", "ioreg", "vm_stat", "memory_pressure", "sysctl", "ps", "netstat"):
        status, note = check_command(command)
        add(command, status, note)

    if args is not None and getattr(args, "mock", False):
        add("sudo cached", "ok", "not needed in mock mode")
    elif powermetrics_needs_sudo():
        status, note = check_command("sudo")
        add("sudo", status, note)
        if status == "ok":
            ok, error = refresh_sudo_credentials(prompt=False)
            add("sudo cached", "ok" if ok else "warn", "ready" if ok else (error or "will prompt when dashboard starts"))
    else:
        add("sudo cached", "ok", "not needed; running as root")

    if args is not None and getattr(args, "live", False):
        ok, error = refresh_sudo_credentials(prompt=False)
        if ok or is_root_process():
            cmd = powermetrics_command(int(args.interval * 1000), "1")
            try:
                proc = subprocess.run(
                    cmd,
                    check=False,
                    capture_output=True,
                    timeout=max(5.0, args.interval + 4.0),
                    env=system_environment(),
                )
                raw = proc.stdout.split(b"\0", 1)[0].strip() if proc.stdout else b""
                valid_plist = False
                if proc.returncode == 0 and raw:
                    try:
                        parsed = plistlib.loads(raw)
                        valid_plist = (
                            isinstance(parsed, dict)
                            and powermetrics_sample_is_usable(
                                sample_from_plist(parsed, interval_s=args.interval)
                            )
                        )
                    except Exception:
                        valid_plist = False
                add("powermetrics sample", "ok" if valid_plist else "fail", f"exit {proc.returncode}; plist {'ok' if valid_plist else 'invalid'}")
            except Exception as exc:
                add("powermetrics sample", "fail", str(exc))
        else:
            add("powermetrics sample", "warn", "skip; sudo credential is not cached")
    return rows


def diagnostics_exit_code(rows: list[tuple[str, str, str]]) -> int:
    return 1 if any(status == "fail" for _, status, _ in rows) else 0


def run_doctor(args: argparse.Namespace) -> int:
    rows = diagnostic_rows(args)
    if args.json:
        print(json.dumps({"app": APP_NAME, "version": VERSION, "checks": [{"name": n, "status": s, "note": note} for n, s, note in rows]}, indent=2))
        return diagnostics_exit_code(rows)
    print_console(f"{APP_NAME} doctor {VERSION}")
    width = max(len(name) for name, _, _ in rows)
    for name, status, note in rows:
        marker = {"ok": "OK", "warn": "WARN", "fail": "FAIL"}.get(status, status.upper())
        print_console(f"{marker:<4} {name:<{width}}  {note}")
    return diagnostics_exit_code(rows)


def sample_to_report_dict(sample: MetricSample | None) -> dict[str, Any] | None:
    if sample is None:
        return None
    return {
        "soc_power": fmt_power(effective_total_power_mw(sample)),
        "cpu_power": fmt_power(sample.cpu_power_mw),
        "gpu_power": fmt_power(sample.gpu_power_mw),
        "ane_power": fmt_power(sample.ane_power_mw),
        "ram_power": fmt_power(sample.ram_power_mw),
        "cpu_usage": fmt_pct(current_cpu_usage(sample)).strip(),
        "cpu_usage_source": sample.cpu_usage_source or ("powermetrics" if current_cpu_usage(sample) is not None else "n/a"),
        "gpu_usage": fmt_pct(sample.gpu_usage_pct).strip(),
        "thermal_pressure": sample.thermal_pressure or "n/a",
        "throttled": sample.throttled if sample.throttled is not None else "unknown",
        "throttle_reasons": list(sample.throttle_reasons),
        "performance_limit_reasons": list(sample.performance_limit_reasons),
        "cpu_temp_avg": fmt_temp(sample.cpu_temp_avg_c),
        "gpu_die_temp": fmt_temp(sample.gpu_die_temp_c),
        "cpu_peci_temp": fmt_temp(sample.cpu_peci_temp_c),
        "cpu_proximity_temp": fmt_temp(sample.cpu_proximity_temp_c),
        "memory_proximity_temp": fmt_temp(sample.memory_proximity_temp_c),
        "pch_die_temp": fmt_temp(sample.pch_die_temp_c),
        "ssd_temp": fmt_temp(sample.ssd_temp_c),
        "ssd": ssd_to_report_dict(current_ssd_stats(sample)),
        "cpu_temp_max": fmt_temp(sample.cpu_temp_max_c),
        "cpu_temp_max_source": sample.cpu_temp_max_label or "n/a",
        "gpu_temp_avg": fmt_temp(sample.gpu_temp_avg_c),
        "gpu_temp_max": fmt_temp(sample.gpu_temp_max_c),
        "pmu_temp_avg": fmt_temp(sample.pmu_temp_avg_c),
        "pmu_temp_max": fmt_temp(sample.pmu_temp_max_c),
        "pmu_temp_source": sample.pmu_temp_source or "n/a",
        "airport_temp": fmt_temp(sample.airport_temp_c),
        "power_supply_temp": fmt_temp(sample.power_supply_temp_c),
        "trackpad_temp": fmt_temp(sample.trackpad_temp_c),
        "trackpad_actuator_temp": fmt_temp(sample.trackpad_actuator_temp_c),
        "temperature_source": sample.temperature_source or "n/a",
        "temp_avg": fmt_temp(sample.soc_temp_c),
        "temp_max": fmt_temp(sample.temp_max_c),
        "temp_max_source": sample.temp_max_source or "n/a",
        "fan": f"{sample.fan_rpm:.0f} rpm" if sample.fan_rpm is not None else "n/a",
        "fan_rpms": dict(sample.fan_rpms),
        "raw_smc_temperatures_c": dict(sample.raw_smc_temperatures_c),
        "raw_keys": sample.raw_keys,
        "memory_bandwidth": dict(memory_bandwidth_rows(sample)),
        "warning": anonymize_text_paths(sample.warning) if sample.warning else None,
    }


def ssd_to_report_dict(stats: SSDStats | None) -> dict[str, Any] | None:
    if stats is None:
        return None
    # Serial numbers remain in the local inspector, never the shareable report.
    return {name: getattr(stats, name) for name in (
        "model", "temperature_c", "critical_warning", "available_spare_pct", "spare_threshold_pct",
        "percentage_used", "data_units_read", "data_units_written", "power_on_hours",
        "unsafe_shutdowns", "media_errors", "power_cycles", "error_log_entries",
    )}


def memory_to_report_dict(memory: MemoryStats) -> dict[str, Any]:
    return {
        "total": fmt_bytes_zero(memory.total_bytes if memory.total_bytes > 0 else None),
        "used": fmt_bytes_zero(memory.used_bytes),
        "used_pct": fmt_pct(memory.used_pct).strip(),
        "pressure": fmt_pct(memory.pressure_pct).strip(),
        "swap_used": fmt_bytes_zero(memory.swap_usage_bytes),
    }


def battery_state_text(battery: BatteryStats) -> str:
    if not battery_supported(battery):
        return "unsupported"
    if battery.charging is True:
        return "charging"
    if battery.external_connected is True:
        return "plugged"
    if battery.external_connected is False or battery.charging is False:
        return "discharging"
    return "unknown"


def usb_c_state_text(usb_c: UsbCStats) -> str:
    if not usb_c_supported(usb_c):
        return "unsupported"
    active = usb_c.active_port
    if usb_c.charging is True:
        return "charging"
    if usb_c.external_connected is True:
        return "plugged"
    if active and active.connected:
        return "PD active"
    if usb_c.external_connected is False:
        return "no input"
    return "unknown"


def battery_to_report_dict(battery: BatteryStats) -> dict[str, Any]:
    return {
        "supported": battery_supported(battery),
        "charge": fmt_pct(battery.charge_pct).strip(),
        "state": battery_state_text(battery),
        "power": fmt_power(battery.power_mw),
        "temperature": fmt_temp(battery.temperature_c),
        "health": fmt_pct(battery.health_pct).strip(),
        "cycles": battery.cycle_count if battery.cycle_count is not None else "n/a",
    }


def usb_to_report_dict(usb_c: UsbCStats, *, include_device_names: bool = False) -> dict[str, Any]:
    input_active = charge_input_active(usb_c)
    active = usb_c.active_port if input_active else None
    readings = charge_input_readings(usb_c)
    ports: list[dict[str, Any]] = []
    for port in usb_c.ports:
        item: dict[str, Any] = {
            "label": port.label,
            "connected": port.connected,
            "role": port.role,
            "cable_telemetry": "supported" if port.cable_query_supported else "unavailable",
            "active_transports": list(port.active_transports) if port.connected else [],
            "data_link": (
                usb_data_link_label(port.active_transports, port.data_link_speed_bps)
                if port.connected
                else "unavailable"
            ),
            "data_link_speed_bps": port.data_link_speed_bps if port.data_link_speed_bps is not None else "n/a",
            "dp_alt_mode": (
                "unavailable"
                if not port.connected or port.data_link_query_supported
                else "active"
                if "DisplayPort" in port.active_transports
                else "not active"
            ),
        }
        info = port.cable_info if port.connected else None
        device = port.device_info if port.connected else None
        if device is not None:
            if include_device_names:
                # USB and storage descriptors are free-form, including on
                # user-configurable devices. Only the local inspector needs them.
                item.update({key: value for key, value in (
                    ("device", usb_device_summary(device)),
                    ("device_manufacturer", device.manufacturer),
                    ("device_product", device.product),
                    ("device_storage_model", " ".join(value for value in (device.storage_manufacturer, device.storage_model) if value)),
                    ("device_medium_type", device.medium_type),
                ) if value})
            if device.capacity_bytes is not None:
                item.update(device_capacity=fmt_storage_capacity(device.capacity_bytes), device_capacity_bytes=device.capacity_bytes)
        if info is not None:
            item.update(
                {
                    "cable_type": info.cable_type or "n/a",
                    "cable_current": info.current_label or "n/a",
                    "cable_max_voltage": fmt_voltage(info.max_voltage_v),
                    "cable_max_power": fmt_watts(info.max_power_w),
                    "cable_speed": info.speed_label or "n/a",
                    "cable_vendor_id": f"0x{info.vendor_id:04X}" if info.vendor_id is not None else "n/a",
                    "cable_product_id": f"0x{info.product_id:04X}" if info.product_id is not None else "n/a",
                    "cable_pd_revision": info.pd_revision or "n/a",
                }
            )
        ports.append(item)
    return {
        "supported": usb_c_supported(usb_c),
        "state": usb_c_state_text(usb_c),
        "input_type": charge_input_label(usb_c) if input_active else "n/a",
        "active_port": active.label if active else charge_input_label(usb_c) if input_active else "n/a",
        "voltage": fmt_voltage(readings["voltage"][0]),
        "current": fmt_current(readings["current"][0]),
        "power": fmt_watts(readings["power"][0]),
        "adapter_rating": fmt_watts(readings["adapter_rating"][0]),
        **{f"{key}_source": source for key, (_, source) in readings.items()},
        "ports": ports,
    }


def collect_report_sample(args: argparse.Namespace) -> MetricSample | None:
    if args.mock:
        return next(MockStream(int(args.interval * 1000)).samples())
    if not args.live:
        return None
    ensure_powermetrics_access(args)
    previous_cpu: CpuLoadSnapshot | None = None
    try:
        previous_cpu = read_cpu_load_snapshot()
    except Exception:
        previous_cpu = None
    cmd = powermetrics_command(int(args.interval * 1000), "1")
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            timeout=max(5.0, args.interval + 4.0),
            env=system_environment(),
        )
    except subprocess.TimeoutExpired:
        return MetricSample(warning="powermetrics timed out while collecting a report sample")
    except Exception as exc:
        return MetricSample(warning=f"powermetrics sample failed: {exc}")
    if proc.returncode != 0 or not proc.stdout:
        return MetricSample(warning=(proc.stderr.decode("utf-8", "ignore").strip() or f"powermetrics exited {proc.returncode}"))
    raw = proc.stdout.split(b"\0", 1)[0].strip()
    try:
        obj = plistlib.loads(raw)
    except Exception as exc:
        return MetricSample(warning=f"powermetrics plist parse failed: {exc}")
    if not isinstance(obj, dict):
        return MetricSample(warning="powermetrics did not return a plist dictionary")
    sample = sample_from_plist(obj, interval_s=args.interval)
    if not powermetrics_sample_is_usable(sample):
        if sample.warning is None:
            sample.warning = "powermetrics sample contained no usable telemetry"
        return sample
    if is_intel_sample(sample):
        try:
            apply_system_cpu_usage(sample, cpu_usage_from_snapshots(previous_cpu, read_cpu_load_snapshot()))
        except Exception:
            pass
    if not is_intel_sample(sample) or sample.soc_temp_c is None or sample.temp_max_c is None:
        apply_hid_temperatures(sample)
    else:
        apply_indexed_fans(sample)
    apply_storage_health(sample, wait_s=0.5)
    return sample


def diagnostic_rows_for_report(args: argparse.Namespace, sample: MetricSample | None) -> list[tuple[str, str, str]]:
    diag_args = argparse.Namespace(**vars(args))
    diag_args.live = False
    rows = anonymize_diagnostic_rows(diagnostic_rows(diag_args))
    if getattr(args, "live", False):
        if getattr(args, "mock", False):
            rows.append(("mock sample", "ok", "generated demo snapshot"))
        elif sample is None:
            rows.append(("powermetrics sample", "warn", "not requested"))
        elif sample.warning:
            status = "warn" if powermetrics_sample_is_usable(sample) else "fail"
            rows.append(("powermetrics sample", status, anonymize_text_paths(sample.warning)))
        else:
            rows.append(("powermetrics sample", "ok", "snapshot collected"))
    return rows


def anonymize_diagnostic_rows(rows: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    anonymized: list[tuple[str, str, str]] = []
    for name, status, note in rows:
        note = anonymize_text_paths(note)
        if note.startswith("/"):
            note = display_path(Path(note))
        anonymized.append((name, status, note))
    return anonymized


def report_data(args: argparse.Namespace) -> dict[str, Any]:
    if args.mock:
        demo_time = time.monotonic()
        memory = mock_memory_stats(demo_time)
        battery = mock_battery_stats(demo_time)
        usb_c = mock_usb_c_stats(demo_time)
    else:
        memory = read_memory_stats()
        battery, usb_c = read_charge_stats()
    sample = collect_report_sample(args)
    rows = diagnostic_rows_for_report(args, sample)
    process_machine = platform.machine() or "unknown"
    physical_arch, translated = physical_machine(process_machine)
    machine_text = f"{physical_arch} (Rosetta {process_machine})" if translated else physical_arch
    return {
        "app": APP_NAME,
        "version": VERSION,
        "system": {
            "macos": platform.mac_ver()[0] or platform.platform(),
            "machine": machine_text,
            "python": platform.python_version(),
        },
        "settings_path": display_path(SETTINGS_PATH),
        "diagnostics": [{"name": name, "status": status, "note": note} for name, status, note in rows],
        "snapshot": {
            "powermetrics": sample_to_report_dict(sample),
            "memory": memory_to_report_dict(memory),
            "battery": battery_to_report_dict(battery),
            "usb_c": usb_to_report_dict(usb_c),
        },
    }


def print_markdown_report(data: dict[str, Any]) -> None:
    def safe_print(value: Any = "") -> None:
        print_console(value)

    def print_value(key: str, value: Any, indent: int = 0) -> None:
        prefix = "  " * indent
        if isinstance(value, dict):
            safe_print(f"{prefix}- {key}:")
            for child_key, child_value in value.items():
                print_value(str(child_key), child_value, indent + 1)
        elif isinstance(value, list):
            safe_print(f"{prefix}- {key}:")
            if not value:
                safe_print(f"{prefix}  - n/a")
            for item in value:
                if isinstance(item, dict):
                    text = ", ".join(f"{child_key}={child_value}" for child_key, child_value in item.items())
                    safe_print(f"{prefix}  - {text}")
                else:
                    safe_print(f"{prefix}  - {item}")
        else:
            safe_print(f"{prefix}- {key}: {value}")

    safe_print(f"# {data['app']} report")
    safe_print()
    safe_print(f"- Version: {data['version']}")
    safe_print(f"- macOS: {data['system']['macos']}")
    safe_print(f"- Machine: {data['system']['machine']}")
    safe_print(f"- Python: {data['system']['python']}")
    safe_print(f"- Settings: {data['settings_path']}")
    safe_print()
    safe_print("## Diagnostics")
    for row in data["diagnostics"]:
        safe_print(f"- {row['status'].upper()}: {row['name']} - {row['note']}")
    safe_print()
    safe_print("## Snapshot")
    for section, values in data["snapshot"].items():
        safe_print(f"### {section}")
        if values is None:
            safe_print("- n/a")
            continue
        for key, value in values.items():
            print_value(str(key), value)
        safe_print()


def run_report(args: argparse.Namespace) -> int:
    data = report_data(args)
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print_markdown_report(data)
    return 0


def build_parser() -> argparse.ArgumentParser:
    settings = load_settings()
    parser = argparse.ArgumentParser(
        description=(
            "Asmond monitors macOS power, thermal pressure, CPU/GPU load, memory, "
            "battery, USB-C/MagSafe charging, disk/network I/O and processes from a compact terminal UI."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    parser.add_argument("--update", action="store_true", help="update a direct installation; Homebrew installations stay managed by brew")
    parser.add_argument("-i", "--interval", type=finite_float_arg, default=settings.get("interval", 1.0), help="sample interval in seconds")
    parser.add_argument("--history", type=int, default=None, help="optional lower sample-count cap for graph history")
    parser.add_argument("--history-minutes", dest="graph_history_minutes", type=int, choices=GRAPH_HISTORY_MINUTES, default=settings.get("graph_history_minutes", 10), help="maximum graph history duration in minutes")
    parser.add_argument("-t", "--theme", choices=sorted(THEMES), default=settings.get("theme", "classic"), help="color theme")
    parser.add_argument(
        "--layout",
        type=layout_arg,
        default=settings.get("layout", "full"),
        metavar="{full,compact,focus,custom}",
        help="dashboard layout preset",
    )
    parser.add_argument("--show-io", action="store_true", default=settings.get("show_io", False), help="show compact disk/network panel")
    parser.add_argument("--mock", action="store_true", help="run with generated demo data")
    parser.add_argument("--remove-settings", action="store_true", help="remove the saved user settings file and exit")
    parser.add_argument("--config-path", action="store_true", help="print the settings file path and exit")
    parser.add_argument("--allow-root-ui", action="store_true", help="allow the full terminal UI to run as root")
    parser.set_defaults(
        upper_power_mode=settings.get("upper_power_mode", "soc"),
        lower_power_mode=settings.get("lower_power_mode", "cpu"),
        upper_io_mode=settings.get("upper_io_mode", "disk_read"),
        lower_io_mode=settings.get("lower_io_mode", "net_in"),
        load_view=settings.get("load_view", "rows"),
        process_panel=settings.get("process_panel", "hidden"),
        process_sort=settings.get("process_sort", "cpu"),
        charge_panel=settings.get("charge_panel", "battery"),
        rounded_borders=settings.get("rounded_borders", True),
        show_ssd=settings.get("show_ssd", True),
        revoke_sudo_on_exit=settings.get("revoke_sudo_on_exit", False),
        diagnostics_in_cycle=settings.get("diagnostics_in_cycle", True),
        diagnostics_in_focus=settings.get("diagnostics_in_focus", settings.get("diagnostics_in_cycle", True)),
        graph_view=settings.get("graph_view", "power"),
        graph_hover=settings.get("graph_hover", True),
        allow_root_kill=False if is_root_process() else settings.get("allow_root_kill", False),
        settings_warning=settings.get("__warning__", ""),
        alert_temp_c=settings.get("alert_temp_c", HIGH_TEMP_C),
        alert_swap_gib=settings.get("alert_swap_gib", DEFAULT_ALERT_SWAP_GIB),
        alert_battery_drain_w=settings.get("alert_battery_drain_w", DEFAULT_ALERT_BATTERY_DRAIN_W),
        custom_slot=settings.get("custom_slot", CUSTOM_SLOT_IDS[0]),
        custom_layout=settings.get("custom_layout", {}),
        custom_name=settings.get("custom_name", ""),
        custom_grid=settings.get("custom_grid", "classic"),
        custom_layouts=settings.get("custom_layouts", {}),
        custom_profiles=settings.get("custom_profiles", {}),
        custom_profile=settings.get("custom_profile", "default"),
        custom_show_graph=settings.get("custom_show_graph", True),
    )

    subparsers = parser.add_subparsers(dest="command")
    probe = subparsers.add_parser("probe", help="print one parsed powermetrics sample")
    probe.add_argument("--mock", action="store_true", default=argparse.SUPPRESS, help="run with generated demo data")
    probe.add_argument("--raw", action="store_true", help="also print flattened plist keys and values; not anonymized")
    doctor = subparsers.add_parser("doctor", help="check local Asmond data sources")
    doctor.add_argument("--mock", action="store_true", default=argparse.SUPPRESS, help="run with generated demo data")
    doctor.add_argument("--json", action="store_true", help="print machine-readable diagnostics")
    doctor.add_argument("--live", action="store_true", help="also try one live powermetrics sample without prompting for sudo")
    report = subparsers.add_parser("report", help="print an anonymized support report")
    report.add_argument("--mock", action="store_true", default=argparse.SUPPRESS, help="run with generated demo data")
    report.add_argument("--json", action="store_true", help="print the report as JSON")
    report.add_argument("--live", action="store_true", help="include one live powermetrics sample; may prompt for sudo")
    from asmond_record import add_parsers
    add_parsers(subparsers)
    return parser


def run_self_update() -> int:
    release = Path(__file__).resolve().parent
    prefix = release.parent.parent
    installer = release / "install.sh"
    if release.parent.name != "releases" or not (prefix / ".asmond-install.json").is_file() or not installer.is_file():
        formula = "asmond-nightly" if is_nightly_version(VERSION) else "asmond"
        print_console(f"Self-update is only available for direct installations. Use brew upgrade {formula} for Homebrew, or update your source checkout.", file=sys.stderr)
        return 1
    try:
        return subprocess.call(["/bin/bash", str(installer), "--update", "--prefix", str(prefix), "--python", sys.executable])
    except OSError as exc:
        print_console(f"Could not start the updater: {exc}", file=sys.stderr)
        return 1


def run_dashboard(args: argparse.Namespace) -> int:
    # Own cleanup outside curses too: authorization and screen setup can fail
    # before run_curses reaches its own cleanup block.
    session = DashboardSession(args.interval, args.mock, History(args.history or 1))
    revoke_error = None
    try:
        ensure_powermetrics_access(args)
        curses.wrapper(run_curses, args, session)
    finally:
        try:
            session.stop()
        finally:
            if getattr(args, "revoke_sudo_on_exit", False) and not args.mock and powermetrics_needs_sudo():
                revoke_error = session.revoke_sudo()
                if revoke_error:
                    print_console(f"{APP_NAME}: {revoke_error}", file=sys.stderr)
    return 1 if revoke_error else 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.update:
        if args.command or args.remove_settings or args.config_path:
            parser.error("--update cannot be combined with another command or settings action")
        return run_self_update()
    if getattr(args, "settings_warning", ""):
        print_console(f"{APP_NAME}: {args.settings_warning}", file=sys.stderr)
    if args.command in {"record", "summary", "export"}:
        if args.remove_settings or args.config_path or args.allow_root_ui:
            parser.error(f"{args.command} cannot be combined with settings actions or --allow-root-ui")
        from asmond_record import run_export, run_record, run_summary
        return {"record": run_record, "summary": run_summary, "export": run_export}[args.command](args, sys.modules[__name__])
    args.interval = round(clamp(args.interval, MIN_INTERVAL, MAX_INTERVAL), 1)
    if args.history is not None:
        args.history = int(clamp(args.history, 20, 18002))
    args.layout = normalize_layout(args.layout)

    if args.remove_settings:
        error = remove_settings()
        if error:
            print_console(f"Could not remove settings at {SETTINGS_PATH}: {error}", file=sys.stderr)
            return 1
        print_console(f"Removed settings at {SETTINGS_PATH}")
        return 0
    if args.config_path:
        print_console(SETTINGS_PATH)
        return 0

    if args.command == "probe":
        return run_probe(args)
    if args.command == "doctor":
        return run_doctor(args)
    if args.command == "report":
        return run_report(args)

    ensure_ui_not_root(args)
    return run_dashboard(args)


if __name__ == "__main__":
    raise SystemExit(main())
