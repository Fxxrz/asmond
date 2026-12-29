"""Terminal rendering of supplied observations; no acquisition or process actions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
import argparse
import curses
import math
import os
import re
import sys
import textwrap
import time
import unicodedata
from collections import deque
from typing import Any, Iterable
from .asmond_layout import (
    OverlayCategory,
    CategoryNavigation,
    category_overlay_geometry,
    load_panel_rows,
    CUSTOM_GRID_SPECS,
    custom_grid_slot_ids,
    custom_grid_dimensions,
    custom_slot_label,
    normalize_custom_grid,
    FIXED_CHARGE_PANEL_MODES,
    diagnostic_dashboard_layout,
    panel_size_hint,
    TAILOR_MENU_ITEMS as TAILOR_MENU_ITEMS,
    detail_levels_for_panel as detail_levels_for_panel,
    custom_slot_config as custom_slot_config,
    custom_layout_effective_has_panel as custom_layout_effective_has_panel,
    normalize_layout as normalize_layout,
    Rect as Rect,
    PANEL_SPECS as PANEL_SPECS,
    PanelPlacement as PanelPlacement,
    DashboardLayout as DashboardLayout,
    tailor_slot_number as tailor_slot_number,
    tailor_menu_rect as tailor_menu_rect,
    dashboard_layout as dashboard_layout,
    combined_io_visible as combined_io_visible,
)
from .asmond_formatting import (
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
    interval_text,
)
from .asmond_models import (
    BatteryStats,
    CableInfo,
    CoreMetric,
    IoStats,
    MemoryStats,
    MetricSample,
    ProcessInfo,
    SSDStats,
    UsbCPortStats,
    UsbDeviceInfo,
    UsbCStats,
    GraphPoint as GraphPoint,
    GraphRegion as GraphRegion,
    GraphSelection as GraphSelection,
    History as History,
    HeldGraphs as HeldGraphs,
    graph_history as graph_history,
    effective_total_power_mw as effective_total_power_mw,
    recent_values as recent_values,
)
from .asmond_process import sorted_processes
from .asmond_powermetrics import any_present, first_non_none, is_intel_sample as _is_intel_sample
from .asmond_ports import liquid_label, usb_data_link_label as usb_data_link_label
from .asmond_settings import clean_custom_name as _clean_custom_name
from .asmond_system import CHARGE_DATA_MAX_AGE as CHARGE_DATA_MAX_AGE

from .asmond_powermetrics import hottest_named_temperature as hottest_named_temperature, physical_temperature_candidates as physical_temperature_candidates, thermal_hotspot as thermal_hotspot
from .asmond_models import current_ssd_stats as current_ssd_stats, current_ssd_temperature, current_cpu_usage, cpu_usage_label
from .asmond_system import CHARGE_POLL_INTERVAL as CHARGE_POLL_INTERVAL

@dataclass(frozen=True)
class RenderContext:
    """Application identity supplied at composition, never detected by a view."""

    app_name: str
    version: str
    host_machine: str


class FilterEditorView(Protocol):
    """Only filter text and table geometry are needed by the renderer."""

    text: str
    inline: bool
    column_modes: tuple[str, ...]

POWER_MODES = ("soc", "cpu", "gpu", "ane")


PROCESS_SORTS = ("pid", "cpu", "gpu", "ram", "mem", "power", "name")


CHARGE_PANEL_MODES = ("battery", "usb", "cable", "diagnostics")


GRAPH_HOVER_MARGIN_ROWS = 2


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


LOGO_SPLIT = 22


SMALL_LOGO_LINES = (
    ' /$$$                              /$$',
    '|$  $$ /$$$$ /$$/$$$ /$$$  /$$$  /$$$$',
    '|$$$$$|$$__ |$  $  $|$  $$|$  $$|$  $$',
    '|$  $$ \\_$$$|$  $  $|$  $$|$  $$|$  $$',
    '|_/|_/|$$$$/|_/|_/|/ \\$$$/|_/|_/ \\$$$/',
)


SMALL_LOGO_SPLIT = 12


BRAILLE_LEFT_DOTS = (0x40, 0x04, 0x02, 0x01)


BRAILLE_RIGHT_DOTS = (0x80, 0x20, 0x10, 0x08)


HIGH_TEMP_C = 85.0


HIGH_SWAP_BYTES = 1024**3


HIGH_BATTERY_DRAIN_MW = 15000.0


DEFAULT_ALERT_SWAP_GIB = HIGH_SWAP_BYTES / 1024**3


DEFAULT_ALERT_BATTERY_DRAIN_W = HIGH_BATTERY_DRAIN_MW / 1000.0


GRAPH_GRADIENT_COLORS = (46, 82, 118, 154, 190, 226, 220, 214, 208, 202, 196)


ROUNDED_BOX_GLYPHS = ("─", "│", "╭", "╮", "╰", "╯")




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


THEME_256_COLORS = {
    "amber": {"fg": 214, "muted": 222, "good": 215, "warn": 220, "accent": 172},
    "solar-amber": {"fg": 214, "good": 215, "warn": 220},
}


WARM_GRAPH_GRADIENT_COLORS = (229, 228, 227, 226, 220, 214, 208, 202, 196, 160, 124)


THEME_GRAPH_GRADIENTS = {
    "amber": WARM_GRAPH_GRADIENT_COLORS,
    "solar-amber": WARM_GRAPH_GRADIENT_COLORS,
}


NAVIGATION_LABELS = {"process": "Processes", "cable": "Cable", "diagnostics": "Ports"}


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
    "term": ("k, k", "Process TERM", "The second press within 3s confirms TERM. Esc, moving selection or changing focus cancels confirmation."),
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


def clean_custom_name(value: Any) -> str:
    return _clean_custom_name(value)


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


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def cycle_value(values: tuple[str, ...], current: str, delta: int) -> str:
    if current not in values:
        return values[0]
    return values[(values.index(current) + delta) % len(values)]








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


def total_power_label(sample: MetricSample | None = None, *, context: RenderContext) -> str:
    return "Package" if is_intel_sample(sample, context=context) else "SoC"


def selected_power_label(mode: str, sample: MetricSample | None = None, *, context: RenderContext) -> str:
    return {"soc": total_power_label(sample, context=context), "cpu": "CPU", "gpu": "GPU", "ane": "ANE/NPU"}.get(mode, "CPU")


def finite_tail(values: Iterable[float | None], count: int | None = None) -> list[float]:
    raw = list(values)
    if count is not None:
        raw = raw[-max(1, count):]
    return [float(value) for value in raw if value is not None and math.isfinite(float(value))]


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


def power_graph_live_label(sample: MetricSample, history: History, *, context: RenderContext) -> str:
    parts: list[str] = []
    for mode in supported_power_modes(sample, history):
        label = selected_power_label(mode, sample, context=context)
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


def logo_variant(width: int, height: int, *, compact: bool = False, context: RenderContext) -> tuple[tuple[str, ...], int]:
    """Select complete artwork, or a wordmark when space is limited."""
    artwork, split = (SMALL_LOGO_LINES, SMALL_LOGO_SPLIT) if compact else (LOGO_LINES, LOGO_SPLIT)
    if len(artwork) <= height and max(map(len, artwork)) + 2 <= width:
        return artwork, split
    return (context.app_name[:max(0, width)],), min(2, max(0, width))


def draw_logo(win: curses.window, y: int, x: int, w: int, colors: dict[str, int], *, subtle: bool = False, max_height: int | None = None, compact: bool = False, context: RenderContext) -> int:
    rows, _columns = win.getmaxyx()
    height = max(0, rows - y)
    if max_height is not None:
        height = min(height, max_height)
    if w < 1 or height < 1:
        return 0
    artwork, split = logo_variant(w, height, compact=compact, context=context)
    xx = x + max(0, (w - max(map(len, artwork))) // 2)
    left_attr = colors["accent"] if subtle else colors["accent"] | curses.A_BOLD
    right_attr = colors["muted"] if subtle else colors["muted"] | curses.A_BOLD
    for idx, line in enumerate(artwork):
        safe_addstr(win, y + idx, xx, line[:split], left_attr)
        safe_addstr(win, y + idx, xx + split, line[split:], right_attr)
    return len(artwork)


def draw_app_name(win: curses.window, y: int, x: int, colors: dict[str, int], *, context: RenderContext) -> int:
    safe_addstr(win, y, x, context.app_name[:2], colors["accent"] | curses.A_BOLD)
    safe_addstr(win, y, x + 2, context.app_name[2:], colors["muted"] | curses.A_BOLD)
    return x + len(context.app_name)


def is_nightly_version(version: str) -> bool:
    return re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-dev\.[0-9]{14}\.g[a-f0-9]{12}", version) is not None


def draw_header(win: curses.window, args: argparse.Namespace, colors: dict[str, int], *, context: RenderContext) -> None:
    _, max_x = win.getmaxyx()
    x = draw_app_name(win, 0, 1, colors, context=context)
    selected = selected_text_attr(colors)
    hints = (("h resume" if getattr(args, "held_graphs", None) else "h hold", "h"),
             ("q quit", "q"), ("m menu", "m"), ("? help", "?"))
    editing = getattr(args, "process_filter_editor", None) is not None
    if editing:
        hints = (("Enter keep", ""), ("Esc undo", ""))
    hint_width = sum(len(text) for text, _ in hints) + 2 * (len(hints) - 1)
    version = context.version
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
                continue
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
        safe_addstr(win, y, x + idx, chr(0x2800 + mask) if mask else " ", attr)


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
 *, context: RenderContext) -> None:
    total_label = total_power_label(sample, context=context)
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
 *, context: RenderContext) -> None:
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
    history.register_graph(Rect(graph_y, inner_x, upper_h, inner_w), selected_power_label(upper_mode, sample, context=context), upper_values, history.power_times, "power",
                           row_spans=bar_row_spans(upper_cols, baseline, -1))
    history.register_graph(Rect(baseline + 1, inner_x, lower_h, inner_w), selected_power_label(lower_mode, sample, context=context), lower_values, history.power_times, "power",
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
    live_label = power_graph_live_label(sample, history, context=context)
    if len(live_label) < w - 18:
        safe_addstr(win, y, x + w - len(live_label) - 3, f" {live_label} ", colors["fg"])
    else:
        top_label = f"Upper {selected_power_label(upper_mode, sample, context=context)} {fmt_power(upper_value)}"
        bottom_label = f"Lower {selected_power_label(lower_mode, sample, context=context)} {fmt_power(lower_value)}"
        safe_addstr(win, y, x + w - len(top_label) - len(bottom_label) - 8, f" {top_label} ", colors["good"])
        safe_addstr(win, y, x + w - len(bottom_label) - 3, f" {bottom_label} ", colors["accent"])
    scale_label = f"scale {fmt_power(shared_scale)}"
    safe_addstr(win, y + h - 1, x + max(2, w - len(scale_label) - 3), f" {scale_label} ", colors["muted"])
    draw_power_mode_legend(win, baseline, x + w // 2, upper_mode, lower_mode, supported_power_modes(sample, history), sample, colors, context=context)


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
    cpu_label = cpu_usage_label(sample)
    history.register_graph(Rect(y + 1, x, upper_h - 1, w), cpu_label, history.cpu_usage, history.cpu_times, "percent",
                           row_spans=bar_row_spans(upper_cols, baseline, -1))
    history.register_graph(Rect(baseline + 1, x, lower_h, w), "GPU avg", history.gpu_usage, history.sample_times, "percent",
                           row_spans=bar_row_spans(lower_cols, baseline, 1))

    cpu_value = current_cpu_usage(sample)
    gpu_value = sample.gpu_usage_pct
    live_label = f"{cpu_label} {fmt_pct(cpu_value).strip()}  GPU avg {fmt_pct(gpu_value).strip()}"
    if len(live_label) < w:
        safe_addstr(win, y, x + max(0, w - len(live_label)), live_label, colors["fg"])
    legend = f"{cpu_label} / GPU avg"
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


def clock_panel_rows(sample: MetricSample, *, context: RenderContext) -> list[tuple[str, str]]:
    has_intel_core_rows = bool(sample.cores) and all(core.label.startswith("C") for core in sample.cores)
    if is_intel_sample(sample, context=context) or (has_intel_core_rows and sample.e_freq_mhz is None):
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
 *, context: RenderContext) -> None:
    draw_box(win, y, x, h, w, "POWER", colors["accent"], rounded=colors.get("rounded_borders", True))
    if h < 5 or w < 34:
        return
    candidate_rows = [
        (total_power_label(sample, context=context), "soc", effective_total_power_mw(sample)),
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
    dp_alt = port.dp_alt_label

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
    editor: FilterEditorView | None = None,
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
    actions = colors.get("process_actions_enabled", True)
    hint = f" sort {sort_key}  arrows move/sort" + ("  k kill " if actions else " ") if focused else f" sort {sort_key} "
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
        action_hint = ("press k again within 3s to TERM" if selected.pid == pending_kill_pid else "k marks for TERM") if actions else "demo · process actions disabled"
        kill_hint = action_hint + f"  ·  RSS {fmt_bytes_zero(selected.rss_kib * 1024)}"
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
        draw_usage_row(win, footer_y, x + 2, w - 4, cpu_usage_label(sample), history.cpu_usage, cpu_avg, colors, history=history, times=history.cpu_times)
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


def overlay_geometry(rows: int, columns: int, navigation: CategoryNavigation, *, help_page: bool = False) -> tuple[Rect, Rect, Rect]:
    # Help height is capped; every document line remains reachable by scrolling.
    count = 21 if help_page else max(6, len(navigation.current.items))
    return category_overlay_geometry(rows, columns, count, help_page=help_page)


def draw_overlay_brand(win: curses.window, frame: Rect, colors: dict[str, int], *, context: RenderContext) -> None:
    """Use compact ASCII artwork with clear margins without taking menu rows."""
    # Leave the dashboard header and one clear row on both sides of the artwork.
    height = max(0, frame.y - 4)
    artwork, _split = logo_variant(frame.w, height, compact=True, context=context)
    if height >= len(artwork) and len(artwork) > 1:
        y = frame.y - len(artwork) - 1
        fill_rect(win, y - 1, frame.x, len(artwork) + 2, frame.w, colors["fg"])
        draw_logo(win, y, frame.x, frame.w, colors, subtle=True, max_height=height, compact=True, context=context)
    else:
        # Short/narrow terminals retain the same menu/help content geometry.
        text = f" {context.app_name} "
        x = frame.x + frame.w - len(text) - 2
        safe_addstr(win, frame.y, x, " ", colors["muted"])
        draw_logo(win, frame.y, x + 1, len(context.app_name), colors, subtle=True, max_height=1, context=context)
        safe_addstr(win, frame.y, x + len(text) - 1, " ", colors["muted"])


def draw_category_frame(win: curses.window, colors: dict[str, int], navigation: CategoryNavigation, *, help_page: bool = False, return_to_menu: bool = False, context: RenderContext) -> tuple[Rect, Rect] | None:
    frame, sidebar, content = overlay_geometry(*win.getmaxyx(), navigation, help_page=help_page)
    title = "HELP" if help_page else "MENU"
    fill_rect(win, frame.y, frame.x, frame.h, frame.w, colors["fg"])
    draw_box(win, frame.y, frame.x, frame.h, frame.w, title, colors["accent"], rounded=colors.get("rounded_borders", True))
    if frame.h < 8 or frame.w < 36:
        safe_addstr(win, frame.y, frame.x, fit_terminal_text(win, title + " · enlarge terminal", frame.w), colors["muted"])
        return None
    draw_overlay_brand(win, frame, colors, context=context)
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


def draw_help_overlay(win: curses.window, colors: dict[str, int], navigation: CategoryNavigation | None = None, *, return_to_menu: bool = False, context: RenderContext) -> None:
    navigation = navigation or CategoryNavigation(HELP_CATEGORIES)
    geometry = draw_category_frame(win, colors, navigation, help_page=True, return_to_menu=return_to_menu, context=context)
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
 *, context: RenderContext) -> str:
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
        return selected_power_label(upper_power_mode, sample, context=context)
    if item_id == "lower_power":
        return selected_power_label(lower_power_mode, sample, context=context)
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
 context: RenderContext) -> None:
    navigation = getattr(args, "menu_navigation", None)
    if navigation is None:
        navigation = CategoryNavigation(menu_categories(root=os.geteuid() == 0))
        navigation.select_item(MENU_ITEMS[selected][0])
    palette = dict(colors, rounded_borders=getattr(args, "rounded_borders", True))
    geometry = draw_category_frame(win, palette, navigation, context=context)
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
                                lower_io_mode, load_view, process_panel, process_sort, charge_panel, sample, context=context)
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
 context: RenderContext) -> None:
    if help_visible:
        draw_help_overlay(win, colors, getattr(args, "help_navigation", None), return_to_menu=getattr(args, "help_return_menu", False), context=context)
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
         context=context)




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
 *, context: RenderContext) -> None:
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
        is_intel_sample(sample, context=context)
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
        ("SSD", fmt_temp(current_ssd_temperature(sample))),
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
 *, context: RenderContext) -> None:
    rect = placement.rect
    draw_power_section(win, rect.y, rect.x, rect.h, rect.w, sample, history, battery, interval_s, colors, placement.detail, context=context)


def draw_clocks_panel(
    win: curses.window,
    placement: PanelPlacement,
    sample: MetricSample,
    colors: dict[str, int],
 *, context: RenderContext) -> None:
    rect = placement.rect
    draw_box(win, rect.y, rect.x, rect.h, rect.w, "CLOCKS", colors["accent"], rounded=colors.get("rounded_borders", True))
    right_rows = clock_panel_rows(sample, context=context)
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
    editor: FilterEditorView | None = None,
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
 *, context: RenderContext) -> None:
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
         context=context)
    elif placement.panel_id == "power":
        draw_power_panel(win, placement, sample, history, battery, args.interval, colors, context=context)
    elif placement.panel_id == "thermals":
        draw_thermals_panel(win, placement, sample, battery, colors, context=context)
    elif placement.panel_id == "load":
        draw_load_panel(win, placement, sample, plotted, colors, load_view, left_io_panel, io_stats, upper_io_mode, lower_io_mode, held=held, show_ssd=getattr(args, "show_ssd", True))
    elif placement.panel_id == "clocks":
        draw_clocks_panel(win, placement, sample, colors, context=context)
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
 *, context: RenderContext) -> None:
    # Frame-local presentation preferences travel with the existing render palette.
    # Do not mutate the shared theme or introduce process-global drawing state.
    sample_ready = sample is not None
    modal_visible = help_visible or menu_visible or tailor_visible or colors.get("navigation_suspended", False)
    charge_next = effective_charge_panel(next_charge_panel(charge_panel, 1, battery, usb_c, getattr(args, "diagnostics_in_cycle", True)), battery, usb_c)
    colors = dict(colors, rounded_borders=getattr(args, "rounded_borders", True),
                  diagnostics_in_cycle=getattr(args, "diagnostics_in_cycle", True),
                  charge_cycle_hint=args.layout != "focus" and charge_next != effective_charge_panel(charge_panel, battery, usb_c),
                  charge_next_mode=charge_next,
                  diagnostic_focus=not (help_visible or menu_visible or tailor_visible),
                  process_actions_enabled=not args.mock)
    history.graph_regions.clear()
    plotted = graph_history(args, history)
    plotted.graph_regions.clear()
    plotted.hover_enabled = getattr(args, "graph_hover", True) and not modal_visible
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    if not dashboard_fits(max_y, max_x):
        safe_addstr(stdscr, 0, 0, f"{context.app_name}: terminal too small; try at least 72x24", colors["warn"])
        # Settings/help have their own smaller minimum and retain input ownership.
        draw_modal_overlays(stdscr, colors, args, help_visible, menu_visible, menu_selected,
                            upper_power_mode, lower_power_mode, upper_io_mode, lower_io_mode,
                            load_view, process_panel, process_sort, charge_panel, sample,
                            layout=resolved_layout, context=context)
        stdscr.refresh()
        return

    draw_header(stdscr, args, colors, context=context)
    liquid_warning = liquid_warning_text(usb_c, liquid_reports)
    diagnostic_active = charge_panel == "diagnostics" and not tailor_visible
    if sample is None and not diagnostic_active:
        if liquid_warning:
            safe_addstr(stdscr, 1, 1, liquid_warning[:max_x - 2], colors["bad"] | curses.A_BOLD)
        logo_y = max(3, (max_y - len(LOGO_LINES)) // 2 - 2)
        drawn_h = draw_logo(stdscr, logo_y, 0, max_x, colors, context=context)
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
         context=context)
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
        alert_text = f"ALERT {' | '.join(alerts)}"
        if len(status_text) + len(alert_text) + 2 <= max_x - 2:
            status_text += "  " + alert_text
        else:
            # Keep every warning category visible even at minimum width.
            short = " ".join(alert.split()[0] for alert in alerts)
            prefix = ""
            if liquid_warning:
                prefix = "LIQUID " if "LIQUID REPORTED:" in liquid_warning else "LIQUID LAST "
                status_text = status_text[len(liquid_warning) + 3:]
            status_text = f"{prefix}ALERT {short} · {status_text}"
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
                combined_io_visible(layout, placement),
             context=context)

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
         context=context)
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
     context=context)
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


def draw_process_filter_heading(
    win: curses.window, y: int, x: int, width: int, placeholder: str, query: str,
    editor: FilterEditorView | None, colors: dict[str, int], *, ready: bool,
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


def draw_process_filter_editor(win: curses.window, editor: FilterEditorView, colors: dict[str, int]) -> None:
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


def is_intel_sample(sample: MetricSample | None = None, *, context: RenderContext) -> bool:
    return _is_intel_sample(sample, host_machine=context.host_machine)


def battery_state_text(battery: BatteryStats) -> str:
    if not battery_supported(battery):
        return "unsupported"
    if battery.charging is True:
        return "charging"
    if battery.external_connected is True:
        return "plugged"
    if battery.external_connected is False or battery.power_mw is not None and battery.power_mw < 0:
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
