"""Terminal input and dashboard control, with explicit native actions and view callbacks."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Callable
import argparse
import codecs
import copy
import curses
import math
import os
import queue
import re
import sys
import time
from collections import deque
from typing import Any
from .asmond_layout import (
    CategoryNavigation,
    CUSTOM_GRIDS,
    custom_grid_slot_ids,
    normalize_custom_grid,
    sanitize_custom_layouts,
    switch_custom_grid,
    sync_custom_profile,
    activate_custom_profile,
    duplicate_custom_profile,
    delete_custom_profile,
    transfer_custom_slot,
    update_custom_slot,
    LAYOUTS as LAYOUTS,
    CUSTOM_PANEL_IDS as CUSTOM_PANEL_IDS,
    TAILOR_MENU_ITEMS as TAILOR_MENU_ITEMS,
    RESERVED_CUSTOM_NAMES as RESERVED_CUSTOM_NAMES,
    detail_levels_for_panel as detail_levels_for_panel,
    sanitize_custom_layout as sanitize_custom_layout,
    custom_slot_config as custom_slot_config,
    DashboardLayout as DashboardLayout,
    tailor_slot_number as tailor_slot_number,
    tailor_slot_for_key as tailor_slot_for_key,
    layout_io_visible as layout_io_visible,
)
from .asmond_formatting import interval_step, interval_text
from .asmond_models import (
    ChargeObservation,
    PendingKill,
    ProcessIdentity,
    ProcessInfo,
    UsbCStats,
    HeldGraphs as HeldGraphs,
    graph_history as graph_history,
    GRAPH_HISTORY_MINUTES as GRAPH_HISTORY_MINUTES,
    MIN_INTERVAL as MIN_INTERVAL,
)
from .asmond_process import filter_processes, gpu_process_identity, sorted_processes
from .asmond_settings import custom_name_error as _custom_name_error
from .asmond_system import DashboardSession as DashboardSession
from .asmond_rendering import (
    HELP_CATEGORIES,
    IO_MODE_LABELS,
    MENU_ITEMS,
    POWER_MODES,
    PROCESS_SORTS,
    RenderContext,
    THEMES,
    cable_navigation_visible,
    charge_panel_modes,
    clamp,
    clean_custom_name,
    connected_cable_ports,
    dashboard_fits,
    dashboard_navigation_targets,
    diagnostics_placement,
    effective_charge_panel,
    effective_navigation_focus,
    effective_process_sort,
    help_entry_lines,
    help_lines,
    layout_uses_io,
    layout_uses_process,
    menu_categories,
    menu_value_text,
    next_charge_panel,
    overlay_geometry,
    port_diagnostic_view_rows,
    process_sort_modes,
    process_table_fits,
    resolve_dashboard_layout,
    selected_cable_port,
    tailor_menu_value_text,
)


@dataclass(frozen=True)
class UIActions:
    """Side effects composed by the entrypoint, never inferred by the UI."""

    save_settings: Callable[[argparse.Namespace], str | None]
    read_process_for_kill: Callable[[int], ProcessInfo | None]
    is_root_process: Callable[[], bool]
    send_term: Callable[[int], None]
    data_source_rows: Callable[..., list[tuple[str, str, str]]]


@dataclass(frozen=True)
class UIViews:
    """Bound view entry points; internal rendering stays in its own module."""

    init_colors: Callable[[str], dict[str, int]]
    draw_dashboard: Callable[..., None]
    draw_graph_hover: Callable[..., None]
    draw_data_sources_overlay: Callable[..., None]
    draw_process_filter_editor: Callable[..., None]

LOAD_VIEWS = ("rows", "graph")


PROCESS_PANEL_MODES = ("hidden", "left", "right")


GRAPH_VIEWS = ("power", "charging")


IO_MODES = ("disk_read", "disk_write", "net_in", "net_out")


KILL_CONFIRM_SECONDS = 3.0


MAX_INTERVAL = 10.0


PORT_DIAGNOSTIC_PLACEMENTS = ("off", "focus", "cycle", "both")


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


def custom_name_error(value: str) -> str | None:
    return _custom_name_error(value, RESERVED_CUSTOM_NAMES)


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


def cycle_index(current: int, delta: int, count: int) -> int:
    """Wrap keyboard selection safely, including empty and single-row lists."""
    return (current + delta) % count if count > 0 else 0


def cycle_value(values: tuple[str, ...], current: str, delta: int) -> str:
    if current not in values:
        return values[0]
    return values[(values.index(current) + delta) % len(values)]


def cycle_cable_port(usb_c: UsbCStats, selected_label: str | None, step: int) -> str | None:
    candidates = connected_cable_ports(usb_c)
    current = selected_cable_port(usb_c, selected_label)
    if not candidates or current not in candidates:
        return None
    index = candidates.index(current)
    return candidates[cycle_index(index, step, len(candidates))].label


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


def cycle_process_sort(processes: list[ProcessInfo], current: str, step: int) -> str:
    step = 1 if step >= 0 else -1
    available = process_sort_modes(processes)
    candidate = cycle_value(PROCESS_SORTS, current, step)
    while candidate not in available:
        candidate = cycle_value(PROCESS_SORTS, candidate, step)
    return candidate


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


class DashboardUI:
    """Own interactive state; session owns workers, views only draw supplied data."""

    def __init__(self, stdscr: curses.window, args: argparse.Namespace, session: DashboardSession,
                 actions: UIActions, views: UIViews, context: RenderContext) -> None:
        self.stdscr, self.args, self.session = stdscr, args, session
        self.actions, self.views, self.context = actions, views, context
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        try:
            curses.set_escdelay(25)
        except (AttributeError, curses.error):
            pass
        self.stdscr.nodelay(True)
        self.stdscr.timeout(200)
        self.colors = self.views.init_colors(self.args.theme)
        self.history = self.session.sampler.history
        self.history.point_limit = self.args.history
        self.history.configure_retention(getattr(self.args, "graph_history_minutes", 10), time.monotonic())
        self.graph_mouse = GraphMouse()
        self.sampler, self.metrics = self.session.sampler, self.session.metrics
        self.process_revision = self.metrics.process_revision
        self.upper_power_mode = self.args.upper_power_mode if self.args.upper_power_mode in POWER_MODES else "soc"
        self.lower_power_mode = self.args.lower_power_mode if self.args.lower_power_mode in POWER_MODES else "cpu"
        self.upper_io_mode = self.args.upper_io_mode if self.args.upper_io_mode in IO_MODES else "disk_read"
        self.lower_io_mode = self.args.lower_io_mode if self.args.lower_io_mode in IO_MODES else "net_in"
        self.load_view = self.args.load_view if self.args.load_view in LOAD_VIEWS else "rows"
        self.process_panel = self.args.process_panel if self.args.process_panel in PROCESS_PANEL_MODES else "hidden"
        self.process_sort = self.args.process_sort if self.args.process_sort in PROCESS_SORTS else "cpu"
        self.active_process_sort = effective_process_sort(self.metrics.processes, self.process_sort)
        self.charge_panel = self.args.charge_panel if self.args.charge_panel in charge_panel_modes(getattr(self.args, "diagnostics_in_cycle", True)) else "battery"
        self.diagnostic_return_panel = self.charge_panel if self.charge_panel != "diagnostics" else "cable"
        self.args.navigation_focus = "diagnostics" if self.charge_panel == "diagnostics" else "process"
        self.args.navigation_targets = ()
        self.args.custom_grid = normalize_custom_grid(getattr(self.args, "custom_grid", "classic"))
        self.slots = custom_grid_slot_ids(self.args.custom_grid)
        self.args.custom_slot = self.args.custom_slot if getattr(self.args, "custom_slot", None) in self.slots else self.slots[0]
        self.args.custom_layout = sanitize_custom_layout(getattr(self.args, "custom_layout", {}), self.args.custom_grid)
        self.args.custom_layouts = sanitize_custom_layouts(getattr(self.args, "custom_layouts", {}))
        self.args.custom_layouts[self.args.custom_grid] = self.args.custom_layout
        self.args.custom_name = clean_custom_name(getattr(self.args, "custom_name", ""))
        sync_custom_profile(self.args)
        self.args.tailor_target = self.slots[1]
        self.args.tailor_confirm = ""
        self.process_selected = 0
        self.pending_kill: PendingKill | None = None
        self.help_visible = False
        self.menu_visible = False
        self.menu_selected = 0
        self.args.menu_navigation = CategoryNavigation(menu_categories(root=os.geteuid() == 0))
        self.args.help_navigation = CategoryNavigation(HELP_CATEGORIES)
        self.args.help_return_menu = False
        self.args.settings_save_error = ""
        self.tailor_return_menu = False
        self.inspector_visible = False
        self.inspector_selected = 0
        self.args.inspector_kind = "sources"
        self.args.diagnostic_index = 0
        self.args.cable_port_label = None
        self.args.diagnostic_scroll = 0
        self.args.graph_view = getattr(self.args, "graph_view", "power")
        self.args.held_graphs = None
        self.args.process_filter = ""
        self.args.process_filter_total = 0
        self.args.process_filter_editor = None
        self.process_filter_editor: ProcessFilterEditor | None = None
        self.args.inspector_polling = (False, False)
        self.args.inspector_process_received = False
        self.tailor_visible = False
        self.tailor_menu_visible = False
        self.tailor_grid_visible = False
        self.tailor_menu_selected = 0
        self.tailor_name_editing = False
        self.tailor_name_buffer = ""
        self.tailor_name_decoder = codecs.getincrementaldecoder("utf-8")("ignore")
        self.status = "starting sampler"
        self.terminal_size = (0, 0)
        self.update_side_polling()
        self.session.poll_state.observe_clock()
        self.themes = list(THEMES)
        self.layouts = list(LAYOUTS)

    def save_ui_settings(self) -> bool:
        self.args.process_panel = self.process_panel
        self.args.process_sort = self.process_sort
        self.args.upper_power_mode = self.upper_power_mode
        self.args.lower_power_mode = self.lower_power_mode
        self.args.upper_io_mode = self.upper_io_mode
        self.args.lower_io_mode = self.lower_io_mode
        self.args.load_view = self.load_view
        self.args.charge_panel = self.charge_panel
        sync_custom_profile(self.args)
        error = self.actions.save_settings(self.args)
        recovering = bool(self.args.settings_save_error)
        self.args.settings_save_error = str(error) if error else ""
        if error:
            self.status = f"settings not saved: {error}"
            return False
        if recovering:
            self.status = "settings saved"
        return True


    def current_layout(self) -> DashboardLayout:
        active_charge_panel = effective_charge_panel(self.charge_panel, self.metrics.charge.battery, self.metrics.charge.usb_c)
        return resolve_dashboard_layout(
            *self.terminal_size, self.args, self.process_panel, active_charge_panel,
            diagnostic_active=self.charge_panel == "diagnostics" and not self.tailor_visible,
        )


    def io_poll_visible(self, layout: DashboardLayout | None = None) -> bool:
        max_y, max_x = self.terminal_size
        if max_y <= 0 or max_x <= 0:
            return layout_uses_io(self.args)
        if not dashboard_fits(max_y, max_x):
            return False
        layout = layout or self.current_layout()
        return layout_io_visible(layout)


    def process_poll_visible(self, *, for_actions: bool = False, layout: DashboardLayout | None = None) -> bool:
        if for_actions and self.args.navigation_focus != "process":
            return False
        max_y, max_x = self.terminal_size
        if for_actions and (
            self.sampler.latest is None or self.help_visible or self.menu_visible or self.tailor_visible or self.inspector_visible or self.process_filter_editor is not None
        ):
            return False
        if max_y <= 0 or max_x <= 0:
            return not for_actions and layout_uses_process(self.args, self.process_panel)
        if not dashboard_fits(max_y, max_x):
            return False
        layout = layout or self.current_layout()
        return any(
            placement.panel_id == "process" and process_table_fits(
                placement.rect, filter_processes(self.metrics.processes, self.args.process_filter) if for_actions else None,
            )
            for placement in layout.panels
        )


    def update_side_polling(self, layout: DashboardLayout | None = None) -> None:
        if layout is None and min(self.terminal_size) > 0:
            layout = self.current_layout()
        self.session.poll_state.update(self.io_poll_visible(layout), self.process_poll_visible(layout=layout), self.args.interval)
        self.args.inspector_polling = self.session.poll_state.snapshot()[:2]


    def diagnostic_view_rows(self, layout: DashboardLayout | None = None) -> list[tuple[str, str, str]]:
        placement = (layout or self.current_layout()).slot("diagnostics")
        return port_diagnostic_view_rows(self.metrics.charge.usb_c, self.args.diagnostic_index, placement.rect.w) if placement else []


    def cable_arrows_active(self) -> bool:
        max_y, max_x = self.terminal_size
        if self.sampler.latest is None or not dashboard_fits(max_y, max_x) or self.args.navigation_focus != "cable":
            return False
        active_charge_panel = effective_charge_panel(self.charge_panel, self.metrics.charge.battery, self.metrics.charge.usb_c)
        return cable_navigation_visible(self.current_layout(), self.args.layout, active_charge_panel, self.metrics.charge.usb_c, max_x)


    def scroll_processes(self, layout: DashboardLayout) -> None:
        if (not self.graph_mouse.wheel_events or not self.visible_processes
                or self.sampler.latest is None or not dashboard_fits(*self.terminal_size)
                or self.help_visible or self.menu_visible or self.tailor_visible or self.inspector_visible or self.process_filter_editor is not None):
            return
        for x, y, step in self.graph_mouse.wheel_events:
            if any(p.panel_id == "process" and process_table_fits(p.rect, self.visible_processes)
                   and p.rect.x < x < p.rect.x + p.rect.w - 1
                   and p.rect.y < y < p.rect.y + p.rect.h - 1 for p in layout.panels):
                self.args.navigation_focus = "process"
                self.process_selected = int(clamp(self.process_selected + step, 0, max(0, len(self.visible_processes) - 1)))
                self.pending_kill = None


    def select_charge_panel(self, next_panel: str) -> None:
        if next_panel == "diagnostics" and self.charge_panel != "diagnostics":
            self.diagnostic_return_panel = self.charge_panel
        self.charge_panel = next_panel
        visible = effective_charge_panel(next_panel, self.metrics.charge.battery, self.metrics.charge.usb_c)
        self.args.navigation_focus = visible if visible in ("cable", "diagnostics") else "process"
        self.args.diagnostic_scroll = 0
        self.process_selected = 0
        self.pending_kill = None


    def set_custom_slot_config(self, panel_id: str | None = None, detail: str | None = None) -> None:
        self.slots = custom_grid_slot_ids(self.args.custom_grid)
        slot_id = self.args.custom_slot if self.args.custom_slot in self.slots else self.slots[0]
        self.args.custom_layout = update_custom_slot(getattr(self.args, "custom_layout", {}), slot_id, panel_id, detail, self.args.custom_grid)
        self.args.custom_layouts[self.args.custom_grid] = self.args.custom_layout
        self.args.layout = "custom"


    def open_tailor(self, *, from_menu: bool) -> None:
        if not dashboard_fits(*self.terminal_size):
            self.status = "Tailor needs at least 72x24"
            return
        self.tailor_return_menu = from_menu
        self.tailor_visible = self.tailor_menu_visible = True
        self.tailor_grid_visible = False
        self.tailor_menu_selected = 0
        self.help_visible = self.menu_visible = False
        self.status = "tailor open"
        self.tailor_layout_changed()

    def tailor_layout_changed(self) -> None:
        self.args.layout = "custom"
        self.slots = custom_grid_slot_ids(self.args.custom_grid)
        if self.args.custom_slot not in self.slots:
            self.args.custom_slot = self.slots[0]
        if self.args.tailor_target not in self.slots or self.args.tailor_target == self.args.custom_slot:
            self.args.tailor_target = next(slot for slot in self.slots if slot != self.args.custom_slot)
        self.process_selected = 0
        self.pending_kill = None
        if not self.process_poll_visible():
            self.metrics.clear_process_rows()
        if not self.io_poll_visible():
            self.metrics.clear_io()
        self.update_side_polling()
        self.save_ui_settings()


    def apply_grid_change(self, delta: int) -> None:
        next_grid = cycle_value(CUSTOM_GRIDS, self.args.custom_grid, delta)
        self.args.custom_layouts, self.args.custom_layout = switch_custom_grid(
            self.args.custom_grid, self.args.custom_layout, self.args.custom_layouts, next_grid,
        )
        self.args.custom_grid = next_grid
        self.args.custom_slot = custom_grid_slot_ids(next_grid)[0]
        self.tailor_layout_changed()


    def apply_tailor_change(self, delta: int, *, activate: bool = False) -> None:
        item_id = TAILOR_MENU_ITEMS[self.tailor_menu_selected]
        self.status = f"tailor {item_id}"
        step = 1 if delta >= 0 else -1
        if item_id == "profile":
            sync_custom_profile(self.args)
            if len(self.args.custom_profiles) == 1:
                self.status = "one profile; choose Duplicate profile to create another"
                return
            profile_id = cycle_value(tuple(self.args.custom_profiles), self.args.custom_profile, step)
            activate_custom_profile(self.args, profile_id)
            self.tailor_layout_changed()
        elif item_id == "grid":
            self.apply_grid_change(step)
        elif item_id == "graph":
            self.args.custom_show_graph = not self.args.custom_show_graph
            self.tailor_layout_changed()
        elif item_id == "slot":
            self.args.custom_slot = cycle_value(custom_grid_slot_ids(self.args.custom_grid), self.args.custom_slot, step)
            self.args.tailor_target = next(slot for slot in custom_grid_slot_ids(self.args.custom_grid) if slot != self.args.custom_slot)
            self.save_ui_settings()
        elif item_id == "panel":
            current = custom_slot_config(self.args.custom_layout, self.args.custom_slot, self.args.custom_grid)["panel"]
            self.set_custom_slot_config(panel_id=cycle_value(CUSTOM_PANEL_IDS, current, step))
            self.tailor_layout_changed()
        elif item_id == "detail":
            config = custom_slot_config(self.args.custom_layout, self.args.custom_slot, self.args.custom_grid)
            self.set_custom_slot_config(detail=cycle_value(detail_levels_for_panel(config["panel"]), config["detail"], step))
            self.save_ui_settings()
        elif item_id == "name" and activate:
            self.tailor_name_buffer = self.args.custom_name
            self.tailor_name_decoder.reset()
            self.tailor_name_editing = True
        elif item_id == "duplicate" and activate:
            if not duplicate_custom_profile(self.args):
                self.status = "profile limit reached (16); rename or reuse an existing profile"
                return
            self.tailor_layout_changed()
        elif item_id == "delete" and activate:
            if len(self.args.custom_profiles) <= 1:
                self.status = "the last profile cannot be deleted"
                return
            self.args.tailor_confirm = "delete"
        elif item_id in ("swap", "copy"):
            if activate:
                if item_id == "copy":
                    self.args.tailor_confirm = "copy"
                else:
                    self.args.custom_layout = transfer_custom_slot(self.args.custom_layout, self.args.custom_slot, self.args.tailor_target, self.args.custom_grid, swap=True)
                    self.tailor_layout_changed()
            else:
                targets = tuple(slot for slot in custom_grid_slot_ids(self.args.custom_grid) if slot != self.args.custom_slot)
                self.args.tailor_target = cycle_value(targets, self.args.tailor_target, step)
        elif item_id == "reset" and activate:
            self.args.tailor_confirm = "reset"
        if not self.status.startswith("settings not saved:"):
            self.status = f"tailor {item_id} {tailor_menu_value_text(item_id, self.args)}"


    def toggle_graph_hold(self) -> None:
        self.pending_kill = None
        if self.args.held_graphs is not None:
            self.args.held_graphs = None
            self.status = "graphs live"
        elif self.sampler.latest is None or self.sampler.latest_stale:
            self.status = "graph hold waiting for fresh sample"
        else:
            self.args.held_graphs = HeldGraphs(self.history.snapshot(), copy.deepcopy(self.sampler.latest), copy.copy(self.metrics.io), time.monotonic())
            self.status = "graphs held; measurements continue"


    def begin_process_filter(self, *, inline: bool) -> None:
        shown = filter_processes(self.metrics.processes, self.args.process_filter)
        ordered = sorted_processes(shown, self.active_process_sort)
        selected = gpu_process_identity(ordered[self.process_selected]) if 0 <= self.process_selected < len(ordered) else None
        self.process_filter_editor = ProcessFilterEditor(
            self.args.process_filter, inline=inline, column_modes=process_sort_modes(shown), selection=selected,
        )
        self.args.process_filter_editor = self.process_filter_editor
        self.pending_kill = None


    def close_help(self) -> None:
        self.help_visible = False
        if self.args.help_return_menu:
            self.menu_visible = True
        self.args.help_return_menu = False


    def apply_menu_change(self, delta: int) -> None:
        item_id = self.args.menu_navigation.item_id
        step = 1 if delta >= 0 else -1
        if item_id == "tailor":
            if delta > 0:
                self.open_tailor(from_menu=True)
            return
        if item_id == "graph_hold":
            self.toggle_graph_hold()
            return
        if item_id == "process_filter":
            if delta > 0:
                self.begin_process_filter(inline=False)
            return
        if item_id == "port_diagnostics":
            if delta > 0:
                self.select_charge_panel("diagnostics")
                self.menu_visible = False
                self.update_side_polling()
                self.save_ui_settings()
            return
        if item_id == "sources":
            if delta > 0:
                self.inspector_visible = True
                self.args.inspector_kind = item_id
                self.inspector_selected = 0
                self.pending_kill = None
            return
        if item_id == "theme":
            names = tuple(THEMES)
            self.args.theme = cycle_value(names, self.args.theme, step)
            self.colors = self.views.init_colors(self.args.theme)
        elif item_id in ("rounded_borders", "show_ssd"):
            setattr(self.args, item_id, not getattr(self.args, item_id, True))
        elif item_id == "revoke_sudo_on_exit":
            self.args.revoke_sudo_on_exit = not getattr(self.args, "revoke_sudo_on_exit", False)
        elif item_id == "graph_hover":
            self.args.graph_hover = not getattr(self.args, "graph_hover", True)
        elif item_id == "graph_history_minutes":
            self.args.graph_history_minutes = cycle_value(GRAPH_HISTORY_MINUTES, getattr(self.args, "graph_history_minutes", 10), step)
            self.history.configure_retention(self.args.graph_history_minutes, time.monotonic())
            if self.args.held_graphs is not None:
                self.args.held_graphs.history.configure_retention(self.args.graph_history_minutes, self.args.held_graphs.held_at)
        elif item_id == "diagnostics_in_cycle":
            placement = cycle_value(PORT_DIAGNOSTIC_PLACEMENTS, diagnostics_placement(self.args), step)
            self.args.diagnostics_in_cycle = placement in ("cycle", "both")
            self.args.diagnostics_in_focus = placement in ("focus", "both")
            if not self.args.diagnostics_in_cycle and self.charge_panel == "diagnostics":
                self.select_charge_panel(self.diagnostic_return_panel)
        elif item_id == "layout":
            self.args.layout = cycle_value(LAYOUTS, self.args.layout, step)
            if not self.process_poll_visible():
                self.metrics.clear_process_rows()
            if not self.io_poll_visible():
                self.metrics.clear_io()
        elif item_id == "interval":
            if step > 0:
                self.args.interval = round(min(MAX_INTERVAL, self.args.interval + interval_step(self.args.interval)), 1)
            else:
                self.args.interval = round(max(MIN_INTERVAL, self.args.interval - interval_step(self.args.interval)), 1)
            self.restart_stream()
        elif item_id == "show_io":
            self.args.show_io = not self.args.show_io
            if not self.args.show_io:
                self.metrics.clear_io()
        elif item_id == "graph_view":
            self.args.graph_view = cycle_value(GRAPH_VIEWS, self.args.graph_view, step)
        elif item_id == "upper_power":
            self.upper_power_mode = cycle_value(POWER_MODES, self.upper_power_mode, step)
        elif item_id == "lower_power":
            self.lower_power_mode = cycle_value(POWER_MODES, self.lower_power_mode, step)
        elif item_id == "upper_io":
            self.upper_io_mode = cycle_value(IO_MODES, self.upper_io_mode, step)
        elif item_id == "lower_io":
            self.lower_io_mode = cycle_value(IO_MODES, self.lower_io_mode, step)
        elif item_id == "load_view":
            self.load_view = cycle_value(LOAD_VIEWS, self.load_view, step)
        elif item_id == "process_panel":
            self.process_panel = cycle_value(PROCESS_PANEL_MODES, self.process_panel, step)
            if not self.process_poll_visible():
                self.metrics.clear_process_rows()
        elif item_id == "process_sort":
            shown = filter_processes(self.metrics.processes, self.args.process_filter)
            self.process_sort = cycle_process_sort(shown, effective_process_sort(shown, self.process_sort), step)
            self.process_selected = 0
            self.pending_kill = None
        elif item_id == "charge_panel":
            self.select_charge_panel(next_charge_panel(self.charge_panel, step, self.metrics.charge.battery, self.metrics.charge.usb_c, getattr(self.args, "diagnostics_in_cycle", True)))
        elif item_id == "allow_root_kill":
            self.args.allow_root_kill = not bool(getattr(self.args, "allow_root_kill", False))
        elif item_id == "alert_temp":
            self.args.alert_temp_c = round(clamp(float(self.args.alert_temp_c) + step * 1.0, 40.0, 125.0), 1)
        elif item_id == "alert_swap":
            self.args.alert_swap_gib = round(clamp(float(self.args.alert_swap_gib) + step * 0.25, 0.0, 1024.0), 2)
        elif item_id == "alert_battery":
            self.args.alert_battery_drain_w = round(clamp(float(self.args.alert_battery_drain_w) + step * 1.0, 0.0, 250.0), 1)
        self.status = (
            f"menu {next(label for key, label, _desc in MENU_ITEMS if key == item_id)} "
            f"{menu_value_text(item_id, self.args, self.upper_power_mode, self.lower_power_mode, self.upper_io_mode, self.lower_io_mode, self.load_view, self.process_panel, self.process_sort, self.charge_panel, self.sampler.latest, context=self.context)}"
        )
        self.update_side_polling()
        self.save_ui_settings()


    def restart_stream(self, manual: bool = True) -> None:
        self.sampler.restart(self.args.interval, manual=manual)

    def run(self) -> None:
        try:
            self.session.start()
            while True:
                max_y, max_x = self.stdscr.getmaxyx()
                if self.terminal_size != (max_y, max_x):
                    self.graph_mouse.position = None
                self.terminal_size = (max_y, max_x)
                fits = dashboard_fits(max_y, max_x)
                if self.tailor_visible and not fits:
                    self.args.tailor_confirm = ""
                    self.tailor_name_editing = False
                    self.tailor_name_buffer = ""
                if self.session.sudo_keeper.last_error:
                    self.status = f"sudo refresh failed: {self.session.sudo_keeper.last_error}"
                self.history.prune(time.monotonic())
                self.graph_mouse.configure(getattr(self.args, "graph_hover", True) and not (self.tailor_visible or self.inspector_visible or self.process_filter_editor is not None))
                if self.session.handle_clock_gap(self.args.diagnostic_index):
                    self.args.held_graphs = None
                    self.status = "clock gap; waiting for fresh samples"
                poll_io, poll_processes, _, _ = self.session.poll_state.snapshot()
                self.metrics.expire(self.args.interval, poll_io, poll_processes, self.args.diagnostic_index)
                sampler_status = self.sampler.poll()
                if sampler_status is not None:
                    self.status = sampler_status
                while True:
                    try:
                        update = self.session.side_queue.get_nowait()
                    except queue.Empty:
                        break
                    charge_updated, selected_key = self.metrics.apply(update, self.args.interval, self.args.diagnostic_index)
                    if charge_updated:
                        reconcile_charge_selection(self.metrics.charge, self.args, selected_key)
                if self.process_revision != self.metrics.process_revision:
                    self.process_revision = self.metrics.process_revision
                    self.process_selected = 0
                    self.pending_kill = None
                self.args.inspector_process_received = self.metrics.processes_received
                frame_layout = self.current_layout()
                self.update_side_polling(frame_layout)
                self.metrics.refresh_process_gpu(self.process_poll_visible(layout=frame_layout))
                self.visible_processes = filter_processes(self.metrics.processes, self.args.process_filter)
                self.args.process_filter_total = len(self.metrics.processes)
                self.process_selected = min(self.process_selected, max(0, len(self.visible_processes) - 1))
                active_charge_panel = effective_charge_panel(self.charge_panel, self.metrics.charge.battery, self.metrics.charge.usb_c)
                self.args.navigation_targets = dashboard_navigation_targets(
                    frame_layout, self.args.layout, active_charge_panel, self.metrics.charge.usb_c, self.visible_processes, max_x,
                    sample_ready=self.sampler.latest is not None,
                ) if fits else ()
                if not (self.help_visible or self.menu_visible or self.tailor_visible or self.inspector_visible or self.process_filter_editor is not None):
                    focus = effective_navigation_focus(self.args.navigation_focus, self.args.navigation_targets)
                    if focus != self.args.navigation_focus:
                        self.pending_kill = None
                        self.args.navigation_focus = focus
                next_process_sort = effective_process_sort(self.visible_processes, self.process_sort)
                if next_process_sort != self.active_process_sort:
                    self.active_process_sort = next_process_sort
                    self.process_selected = 0
                    self.pending_kill = None
                if "process" not in self.args.navigation_targets:
                    self.process_selected = 0
                    self.pending_kill = None
                elif not self.process_poll_visible(for_actions=True, layout=frame_layout):
                    self.pending_kill = None
                if self.charge_panel == "diagnostics":
                    self.args.diagnostic_scroll = int(clamp(self.args.diagnostic_scroll, 0, max(0, len(self.diagnostic_view_rows(frame_layout)) - 1)))

                if self.session.poll_state.observe_clock() != self.metrics.observation_epoch:
                    continue
                if self.pending_kill is not None and time.monotonic() > self.pending_kill.until:
                    self.pending_kill = None
                status = self.status
                if self.pending_kill is not None:
                    status = f"press k again within {KILL_CONFIRM_SECONDS:g}s to TERM {self.pending_kill.pid}"
                self.views.draw_dashboard(
                    self.stdscr,
                    self.sampler.latest,
                    self.history,
                    self.metrics.memory,
                    self.metrics.charge.battery,
                    self.metrics.charge.usb_c,
                    self.metrics.io,
                    self.visible_processes,
                    dict(self.colors, navigation_suspended=self.inspector_visible or self.process_filter_editor is not None),
                    self.args,
                    status,
                    self.upper_power_mode,
                    self.lower_power_mode,
                    self.upper_io_mode,
                    self.lower_io_mode,
                    self.load_view,
                    self.process_panel,
                    self.active_process_sort,
                    self.charge_panel,
                    self.process_selected,
                    self.pending_kill.pid if self.pending_kill else None,
                    tuple(self.metrics.warnings.values()),
                    help_visible=self.help_visible,
                    menu_visible=self.menu_visible,
                    menu_selected=self.menu_selected,
                    tailor_visible=self.tailor_visible,
                    tailor_menu_visible=self.tailor_menu_visible,
                    tailor_menu_selected=self.tailor_menu_selected,
                    tailor_name_buffer=self.tailor_name_buffer,
                    tailor_name_editing=self.tailor_name_editing,
                    tailor_grid_visible=self.tailor_grid_visible,
                    resolved_layout=frame_layout,
                    liquid_reports=tuple(self.metrics.charge.liquid_reports.items()),
                )
                if not (self.help_visible or self.menu_visible or self.tailor_visible or self.inspector_visible or self.process_filter_editor is not None):
                    self.views.draw_graph_hover(self.stdscr, graph_history(self.args, self.history), self.graph_mouse.position, dict(self.colors, rounded_borders=getattr(self.args, "rounded_borders", True)))
                    self.stdscr.refresh()
                if self.inspector_visible:
                    inspector_rows = self.actions.data_source_rows(
                        self.args, self.sampler.latest, self.metrics.memory, self.metrics.charge.battery, self.metrics.charge.usb_c,
                        self.metrics.io, self.metrics.processes, self.metrics.warnings.values(),
                        bandwidth=self.metrics.memory_bandwidth,
                    )
                    self.inspector_selected = int(clamp(self.inspector_selected, 0, max(0, len(inspector_rows) - 1)))
                    self.views.draw_data_sources_overlay(self.stdscr, dict(self.colors, rounded_borders=getattr(self.args, "rounded_borders", True)), inspector_rows, self.inspector_selected)
                    self.stdscr.refresh()
                if self.process_filter_editor is not None:
                    inline_visible = self.process_filter_editor.inline and self.sampler.latest is not None and dashboard_fits(max_y, max_x) and any(
                        p.panel_id == "process" and process_table_fits(p.rect, column_modes=self.process_filter_editor.column_modes)
                        for p in frame_layout.panels
                    )
                    if not inline_visible:
                        self.views.draw_process_filter_editor(self.stdscr, self.process_filter_editor, dict(self.colors, rounded_borders=getattr(self.args, "rounded_borders", True)))
                    self.stdscr.refresh()
                key = self.graph_mouse.read_key(self.stdscr)
                if not (self.tailor_visible or self.inspector_visible or self.process_filter_editor is not None) and (self.help_visible or self.menu_visible):
                    scroll_category_overlay(max_y, max_x, self.args.help_navigation if self.help_visible else self.args.menu_navigation,
                                            self.graph_mouse.wheel_events, help_page=self.help_visible,
                                            diagnostics=getattr(self.args, "diagnostics_in_cycle", True), contextual=self.args.help_return_menu)
                self.scroll_processes(frame_layout)
                if self.process_filter_editor is not None:
                    action = self.process_filter_editor.feed(key)
                    query = self.process_filter_editor.original_query if action == "cancel" else self.process_filter_editor.text.strip()
                    if query != self.args.process_filter or action is not None:
                        self.args.process_filter = query
                        self.visible_processes = filter_processes(self.metrics.processes, self.args.process_filter)
                        self.active_process_sort = effective_process_sort(self.visible_processes, self.process_sort)
                        ordered = sorted_processes(self.visible_processes, self.active_process_sort)
                        restore_selection = action == "cancel" or query == self.process_filter_editor.original_query
                        selected = self.process_filter_editor.selection if restore_selection else None
                        self.process_selected = next((i for i, process in enumerate(ordered) if gpu_process_identity(process) == selected), 0)
                    if action == "apply":
                        self.status = "process filter applied" if self.args.process_filter else "all processes shown"
                    elif action == "cancel":
                        self.status = "process filter restored"
                    if action is not None:
                        self.process_filter_editor = None
                        self.args.process_filter_editor = None
                    self.pending_kill = None
                    continue
                if self.inspector_visible:
                    if key in (27, ord("q"), ord("Q")):
                        self.inspector_visible = False
                    elif key in (curses.KEY_UP, curses.KEY_DOWN):
                        self.inspector_selected = cycle_index(self.inspector_selected, -1 if key == curses.KEY_UP else 1, len(inspector_rows))
                    continue
                if self.tailor_visible and not fits and key not in (27, ord("q"), ord("Q"), ord("T")):
                    continue
                if self.tailor_name_editing:
                    if key == -1:
                        continue
                    if key in (27,):
                        self.tailor_name_editing = False
                        self.tailor_name_buffer = ""
                        self.status = "tailor name cancelled"
                        continue
                    if key in (curses.KEY_ENTER, 10, 13):
                        cleaned = clean_custom_name(self.tailor_name_buffer)
                        error = custom_name_error(cleaned)
                        if any(
                            key != self.args.custom_profile and record["name"].casefold() == cleaned.casefold()
                            for key, record in self.args.custom_profiles.items()
                        ):
                            error = "profile name already exists"
                        if error is not None:
                            self.status = f"tailor name rejected: {error}"
                            continue
                        else:
                            self.args.custom_name = cleaned
                            self.status = f"tailor name {self.args.custom_name}"
                            self.save_ui_settings()
                        self.tailor_name_editing = False
                        self.tailor_name_buffer = ""
                        continue
                    self.tailor_name_buffer = update_text_input(self.tailor_name_buffer, key, self.tailor_name_decoder, 32)
                    continue
                if self.tailor_visible and self.args.tailor_confirm:
                    if key == 27:
                        self.args.tailor_confirm = ""
                    elif key in (curses.KEY_ENTER, 10, 13):
                        if self.args.tailor_confirm == "reset":
                            self.args.custom_layout = {}
                        elif self.args.tailor_confirm == "delete":
                            delete_custom_profile(self.args)
                        else:
                            self.args.custom_layout = transfer_custom_slot(
                                self.args.custom_layout, self.args.custom_slot, self.args.tailor_target, self.args.custom_grid,
                            )
                        self.args.tailor_confirm = ""
                        self.status = {"reset": "grid reset", "delete": "profile deleted"}.get(TAILOR_MENU_ITEMS[self.tailor_menu_selected], "field copied")
                        self.tailor_layout_changed()
                    elif key in (ord("T"), ord("q"), ord("Q")):
                        self.args.tailor_confirm = ""
                        self.tailor_visible = False
                        self.tailor_menu_visible = False
                        self.menu_visible = self.tailor_return_menu
                        self.tailor_return_menu = False
                    continue
                if key in (ord("q"), ord("Q"), 27):
                    if self.tailor_visible:
                        self.tailor_menu_visible = False
                        self.tailor_visible = False
                        self.menu_visible = self.tailor_return_menu
                        self.tailor_return_menu = False
                        continue
                    if key == 27 and self.menu_visible and self.args.menu_navigation.back():
                        continue
                    if self.help_visible:
                        if key == 27 and not self.args.help_return_menu and self.args.help_navigation.back():
                            continue
                        self.close_help()
                        continue
                    if self.menu_visible:
                        self.menu_visible = False
                        continue
                    if key == 27 and self.charge_panel == "diagnostics":
                        self.select_charge_panel(self.diagnostic_return_panel)
                        self.args.navigation_focus = "process"
                        self.status = "port diagnostics closed"
                        self.update_side_polling()
                        self.save_ui_settings()
                        continue
                    if key == 27:
                        if self.pending_kill is not None:
                            self.status = "process TERM cancelled"
                        self.pending_kill = None
                        continue
                    break
                if self.tailor_visible:
                    if key == ord("T"):
                        self.tailor_visible = False
                        self.tailor_menu_visible = False
                        self.menu_visible = self.tailor_return_menu
                        self.tailor_return_menu = False
                        self.status = "tailor closed"
                    elif (slot_id := tailor_slot_for_key(key, self.args.custom_grid)) is not None:
                        self.args.custom_slot = slot_id
                        self.args.tailor_target = next(slot for slot in custom_grid_slot_ids(self.args.custom_grid) if slot != slot_id)
                        self.tailor_menu_selected = TAILOR_MENU_ITEMS.index("panel")
                        self.status = f"tailor field {tailor_slot_number(slot_id, self.args.custom_grid)}"
                        self.save_ui_settings()
                    elif key in (curses.KEY_UP, curses.KEY_DOWN, ord("\t")):
                        step = -1 if key == curses.KEY_UP else 1
                        self.tailor_menu_selected = cycle_index(self.tailor_menu_selected, step, len(TAILOR_MENU_ITEMS))
                    elif key == curses.KEY_LEFT:
                        self.apply_tailor_change(-1)
                    elif key == curses.KEY_RIGHT:
                        self.apply_tailor_change(1)
                    elif key in (curses.KEY_ENTER, 10, 13):
                        self.apply_tailor_change(1, activate=True)
                    continue
                if self.help_visible:
                    navigation = self.args.help_navigation
                    if key == ord("?"):
                        self.close_help()
                    elif key in (ord("m"), ord("M")):
                        returning = self.args.help_return_menu
                        self.close_help()
                        self.menu_visible = True
                        if not returning:
                            self.args.menu_navigation.in_content = False
                    elif key in (ord("\t"), curses.KEY_BTAB):
                        navigation.in_content = not navigation.in_content
                    elif key in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT):
                        navigation.in_content = True
                    elif key == curses.KEY_LEFT:
                        navigation.in_content = False
                    elif key in (curses.KEY_HOME, curses.KEY_END):
                        if navigation.in_content:
                            count = help_scroll_count(max_y, max_x, navigation, getattr(self.args, "diagnostics_in_cycle", True), contextual=self.args.help_return_menu)
                            navigation.positions[navigation.current.key] = count - 1 if key == curses.KEY_END else 0
                        else:
                            navigation.category = len(navigation.categories) - 1 if key == curses.KEY_END else 0
                    elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
                        frame, sidebar, content = overlay_geometry(max_y, max_x, navigation, help_page=True)
                        if frame.h >= 8 and frame.w >= 36 and content.h:
                            count = help_scroll_count(max_y, max_x, navigation, getattr(self.args, "diagnostics_in_cycle", True), contextual=self.args.help_return_menu)
                            page = key in (curses.KEY_PPAGE, curses.KEY_NPAGE)
                            step = (content.h if navigation.in_content else sidebar.h) if page else 1
                            navigation.move(-step if key in (curses.KEY_UP, curses.KEY_PPAGE) else step, content_count=count, wrap=not page)
                    continue
                if self.menu_visible:
                    navigation = self.args.menu_navigation
                    frame, _sidebar, content = overlay_geometry(max_y, max_x, navigation)
                    if key in (ord("m"), ord("M")):
                        self.menu_visible = False
                    elif key == ord("?"):
                        self.args.help_navigation = menu_help_navigation(navigation.item_id, max_y, max_x, getattr(self.args, "diagnostics_in_cycle", True))
                        self.args.help_return_menu = True
                        self.help_visible, self.menu_visible = True, False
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
                            if self.save_ui_settings():
                                self.status = "settings saved"
                        elif not navigation.in_content and key in (curses.KEY_RIGHT, curses.KEY_ENTER, 10, 13, ord(" ")):
                            navigation.in_content = True
                        elif navigation.in_content:
                            if key == curses.KEY_LEFT:
                                self.apply_menu_change(-1)
                            elif key in (curses.KEY_RIGHT, curses.KEY_ENTER, 10, 13, ord(" ")):
                                self.apply_menu_change(1)
                    self.menu_selected = next(i for i, item in enumerate(MENU_ITEMS) if item[0] == navigation.item_id)
                    continue
                if not self.help_visible and key in (ord("\t"), curses.KEY_BTAB):
                    if len(self.args.navigation_targets) > 1:
                        self.args.navigation_focus = cycle_value(self.args.navigation_targets, self.args.navigation_focus,
                                                            -1 if key == curses.KEY_BTAB else 1)
                        self.pending_kill = None
                    continue
                if self.charge_panel == "diagnostics" and (self.args.navigation_focus == "diagnostics" or self.help_visible):
                    if key in (curses.KEY_LEFT, curses.KEY_RIGHT, curses.KEY_UP, curses.KEY_DOWN):
                        if not self.help_visible:
                            if key in (curses.KEY_LEFT, curses.KEY_RIGHT):
                                self.args.diagnostic_index = cycle_index(self.args.diagnostic_index, -1 if key == curses.KEY_LEFT else 1, len(self.metrics.charge.usb_c.diagnostics))
                                self.args.diagnostic_scroll = 0
                            else:
                                rows = self.diagnostic_view_rows()
                                self.args.diagnostic_scroll = cycle_index(self.args.diagnostic_scroll, -1 if key == curses.KEY_UP else 1, len(rows))
                        continue
                    if key in (ord("k"), ord("K")) or self.help_visible and key in (ord("b"), ord("B"), ord("p"), ord("P")):
                        continue
                if not self.help_visible and key in (curses.KEY_LEFT, curses.KEY_RIGHT) and self.cable_arrows_active():
                    self.args.cable_port_label = cycle_cable_port(self.metrics.charge.usb_c, self.args.cable_port_label, -1 if key == curses.KEY_LEFT else 1)
                    self.pending_kill = None
                    self.status = f"cable {self.args.cable_port_label}"
                    continue
                if key in (ord("+"), ord("=")):
                    self.args.interval = round(max(MIN_INTERVAL, self.args.interval - interval_step(self.args.interval)), 1)
                    self.status = f"interval {interval_text(self.args.interval)} applied"
                    self.restart_stream()
                    self.save_ui_settings()
                elif key == ord("?"):
                    self.args.help_return_menu = False
                    self.help_visible = not self.help_visible
                elif key in (ord("h"), ord("H")):
                    if not self.help_visible:
                        self.toggle_graph_hold()
                elif key in (ord("m"), ord("M")):
                    self.menu_visible = not self.menu_visible
                    self.args.menu_navigation.in_content = False
                    self.help_visible = False
                elif key in (ord("-"), ord("_")):
                    self.args.interval = round(min(MAX_INTERVAL, self.args.interval + interval_step(self.args.interval)), 1)
                    self.status = f"interval {interval_text(self.args.interval)} applied"
                    self.restart_stream()
                    self.save_ui_settings()
                elif key in (ord("r"), ord("R")):
                    self.args.held_graphs = None
                    self.history.clear_power()
                    self.status = "power peaks/history reset"
                elif key == ord("t"):
                    index = (self.themes.index(self.args.theme) + 1) % len(self.themes)
                    self.args.theme = self.themes[index]
                    self.colors = self.views.init_colors(self.args.theme)
                    self.save_ui_settings()
                elif key == ord("T"):
                    self.open_tailor(from_menu=False)
                elif key in (ord("v"), ord("V")):
                    index = (self.layouts.index(self.args.layout) + 1) % len(self.layouts)
                    self.args.layout = self.layouts[index]
                    if self.args.layout != "custom":
                        self.tailor_visible = False
                        self.tailor_menu_visible = False
                        self.tailor_grid_visible = False
                    self.status = f"layout {self.args.layout}"
                    if not self.process_poll_visible():
                        self.metrics.clear_process_rows()
                    if not self.io_poll_visible():
                        self.metrics.clear_io()
                    self.update_side_polling()
                    self.save_ui_settings()
                elif key in (ord("d"), ord("D")):
                    self.args.show_io = not self.args.show_io
                    self.status = "disk/net shown" if self.args.show_io else "disk/net hidden"
                    self.metrics.clear_io()
                    self.update_side_polling()
                    self.save_ui_settings()
                elif key in (ord("l"), ord("L")):
                    self.load_view = "graph" if self.load_view == "rows" else "rows"
                    self.save_ui_settings()
                elif key in (ord("b"), ord("B")):
                    self.select_charge_panel(next_charge_panel(self.charge_panel, 1, self.metrics.charge.battery, self.metrics.charge.usb_c, getattr(self.args, "diagnostics_in_cycle", True)))
                    self.status = f"charge panel {'power input' if self.charge_panel == 'usb' else self.charge_panel}"
                    self.update_side_polling()
                    self.save_ui_settings()
                elif key in (ord("i"), ord("I")):
                    index = (IO_MODES.index(self.upper_io_mode) + 1) % len(IO_MODES)
                    self.upper_io_mode = IO_MODES[index]
                    self.status = f"io upper {IO_MODE_LABELS[self.upper_io_mode]}"
                    self.save_ui_settings()
                elif key in (ord("o"), ord("O")):
                    index = (IO_MODES.index(self.lower_io_mode) + 1) % len(IO_MODES)
                    self.lower_io_mode = IO_MODES[index]
                    self.status = f"io lower {IO_MODE_LABELS[self.lower_io_mode]}"
                    self.save_ui_settings()
                elif key in (curses.KEY_ENTER, 10, 13):
                    if self.active_process_sort == "name" and self.process_poll_visible(for_actions=True):
                        self.begin_process_filter(inline=True)
                elif key == curses.KEY_UP:
                    if self.process_poll_visible(for_actions=True):
                        self.process_selected = cycle_index(self.process_selected, -1, len(self.visible_processes))
                        self.pending_kill = None
                elif key == curses.KEY_DOWN:
                    if self.process_poll_visible(for_actions=True):
                        self.process_selected = cycle_index(self.process_selected, 1, len(self.visible_processes))
                        self.pending_kill = None
                elif key == curses.KEY_LEFT:
                    if self.process_poll_visible(for_actions=True):
                        self.process_sort = cycle_process_sort(self.visible_processes, self.active_process_sort, -1)
                        self.process_selected = 0
                        self.pending_kill = None
                        self.status = f"process sort {self.process_sort}"
                        self.save_ui_settings()
                elif key == curses.KEY_RIGHT:
                    if self.process_poll_visible(for_actions=True):
                        self.process_sort = cycle_process_sort(self.visible_processes, self.active_process_sort, 1)
                        self.process_selected = 0
                        self.pending_kill = None
                        self.status = f"process sort {self.process_sort}"
                        self.save_ui_settings()
                elif key in (ord("k"), ord("K")):
                    if self.args.mock:
                        self.pending_kill = None
                        self.status = "process actions unavailable in mock mode"
                        continue
                    if self.process_poll_visible(for_actions=True):
                        ordered = sorted_processes(self.visible_processes, self.active_process_sort)
                        if 0 <= self.process_selected < len(ordered):
                            target = ordered[self.process_selected]
                            now = time.monotonic()
                            root_kill_blocked = self.actions.is_root_process() and not bool(getattr(self.args, "allow_root_kill", False))
                            protected_pid = target.pid in {1, os.getpid()}
                            if protected_pid:
                                self.status = f"process {target.pid} is protected"
                                self.pending_kill = None
                            elif root_kill_blocked:
                                self.status = "root process kill disabled in settings"
                                self.pending_kill = None
                            elif self.pending_kill is not None and self.pending_kill.pid == target.pid and now <= self.pending_kill.until:
                                fresh = self.actions.read_process_for_kill(target.pid)
                                if fresh is None:
                                    self.status = f"process {target.pid} already exited"
                                    self.pending_kill = None
                                    self.session.request_process_refresh()
                                    continue
                                if not self.pending_kill.matches(fresh):
                                    self.status = f"process {target.pid} changed; kill cancelled"
                                    self.pending_kill = None
                                    self.session.request_process_refresh()
                                    continue
                                try:
                                    self.actions.send_term(target.pid)
                                    self.status = f"sent TERM to {target.pid} {target.command}"
                                except PermissionError:
                                    self.status = f"cannot kill {target.pid}: permission denied"
                                except ProcessLookupError:
                                    self.status = f"process {target.pid} already exited"
                                except Exception as exc:
                                    self.status = f"kill failed: {exc}"
                                self.pending_kill = None
                            else:
                                fresh = self.actions.read_process_for_kill(target.pid)
                                if fresh is None:
                                    self.status = f"process {target.pid} already exited"
                                    self.pending_kill = None
                                    self.session.request_process_refresh()
                                    continue
                                if not process_identity_matches(target, fresh):
                                    self.status = f"process {target.pid} changed; kill cancelled"
                                    self.pending_kill = None
                                    self.session.request_process_refresh()
                                    continue
                                self.pending_kill = PendingKill.from_process(fresh, now + KILL_CONFIRM_SECONDS)
                                self.status = f"process {fresh.pid} selected"
                elif key == ord("s"):
                    self.lower_power_mode = "soc"
                    self.save_ui_settings()
                elif key == ord("c"):
                    self.lower_power_mode = "cpu"
                    self.save_ui_settings()
                elif key == ord("g"):
                    self.lower_power_mode = "gpu"
                    self.save_ui_settings()
                elif key == ord("a"):
                    self.lower_power_mode = "ane"
                    self.save_ui_settings()
                elif key == ord("S"):
                    self.upper_power_mode = "soc"
                    self.save_ui_settings()
                elif key == ord("C"):
                    self.upper_power_mode = "cpu"
                    self.save_ui_settings()
                elif key == ord("G"):
                    self.upper_power_mode = "gpu"
                    self.save_ui_settings()
                elif key == ord("A"):
                    self.upper_power_mode = "ane"
                    self.save_ui_settings()
                elif key in (ord("p"), ord("P")):
                    self.process_panel = cycle_value(PROCESS_PANEL_MODES, self.process_panel, 1)
                    self.args.navigation_focus = "process"
                    self.process_selected = min(self.process_selected, max(0, len(self.metrics.processes) - 1))
                    self.pending_kill = None
                    self.status = f"process panel {self.process_panel}"
                    if not self.process_poll_visible():
                        self.metrics.clear_process_rows()
                    self.update_side_polling()
                    self.save_ui_settings()
                elif key == ord("n"):
                    index = (POWER_MODES.index(self.lower_power_mode) + 1) % len(POWER_MODES)
                    self.lower_power_mode = POWER_MODES[index]
                    self.save_ui_settings()
                elif key == ord("u"):
                    index = (POWER_MODES.index(self.upper_power_mode) + 1) % len(POWER_MODES)
                    self.upper_power_mode = POWER_MODES[index]
                    self.save_ui_settings()
        finally:
            self.args.held_graphs = None
            self.args.process_filter_editor = None
            try:
                self.graph_mouse.restore()
                self.save_ui_settings()
            finally:
                self.session.stop()
