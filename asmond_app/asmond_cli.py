#!/usr/bin/env python3
"""
Small macOS power/thermal monitor.

The tool intentionally stays dependency-free. It reads Apple's powermetrics
plist stream and renders a compact curses dashboard.
"""

from __future__ import annotations

import argparse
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
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .asmond_layout import (
    OverlayCategory as OverlayCategory,
    CategoryNavigation as CategoryNavigation,
    category_overlay_geometry as category_overlay_geometry,
    load_panel_rows as load_panel_rows,
    CUSTOM_GRIDS as CUSTOM_GRIDS,
    CUSTOM_GRID_SPECS as CUSTOM_GRID_SPECS,
    custom_grid_slot_ids as custom_grid_slot_ids,
    custom_grid_dimensions as custom_grid_dimensions,
    custom_slot_label as custom_slot_label,
    normalize_custom_grid as normalize_custom_grid,
    sanitize_custom_layouts as sanitize_custom_layouts,
    switch_custom_grid as switch_custom_grid,
    sanitize_custom_profiles as sanitize_custom_profiles,
    sync_custom_profile as sync_custom_profile,
    activate_custom_profile as activate_custom_profile,
    duplicate_custom_profile as duplicate_custom_profile,
    delete_custom_profile as delete_custom_profile,
    transfer_custom_slot as transfer_custom_slot,
    FIXED_CHARGE_PANEL_MODES as FIXED_CHARGE_PANEL_MODES,
    diagnostic_dashboard_layout as diagnostic_dashboard_layout,
    update_custom_slot as update_custom_slot,
    panel_size_hint as panel_size_hint,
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
    combined_io_visible as combined_io_visible,
    layout_io_visible as layout_io_visible,
)
from .asmond_formatting import (
    fmt_bytes as fmt_bytes,
    fmt_bytes_zero as fmt_bytes_zero,
    fmt_current as fmt_current,
    fmt_freq as fmt_freq,
    fmt_gb_s as fmt_gb_s,
    fmt_minutes as fmt_minutes,
    fmt_pct as fmt_pct,
    fmt_power as fmt_power,
    fmt_rate as fmt_rate,
    fmt_storage_capacity as fmt_storage_capacity,
    fmt_temp as fmt_temp,
    fmt_voltage as fmt_voltage,
    fmt_watts as fmt_watts,
    interval_step as interval_step,
    interval_text as interval_text,
)
from .asmond_cpu import (
    CpuLoadSnapshot as CpuLoadSnapshot,
    cpu_usage_from_snapshots as cpu_usage_from_snapshots,
    read_cpu_load_snapshot as read_cpu_load_snapshot,
)
from .asmond_metrics_memory import (
    MemoryBandwidthSampler as MemoryBandwidthSampler,
    io_stats_from_snapshots as io_stats_from_snapshots,
    parse_number_text as parse_number_text,
    parse_swapusage as parse_swapusage,
    parse_sysctl_size as parse_sysctl_size,
    read_disk_counters as _read_disk_counters,
    read_io_snapshot as _read_io_snapshot,
    read_memory_stats as _read_memory_stats,
    read_network_bytes as _read_network_bytes,
    read_swap_stats as _read_swap_stats,
)
from .asmond_models import (
    BatteryStats as BatteryStats,
    CableInfo as CableInfo,
    ChargeObservation as ChargeObservation,
    CoreMetric as CoreMetric,
    HpmPortInfo as HpmPortInfo,
    IoSnapshot as IoSnapshot,
    IoStats as IoStats,
    MemoryStats as MemoryStats,
    MemoryBandwidthStats as MemoryBandwidthStats,
    MetricSample as MetricSample,
    PendingKill as PendingKill,
    ProcessGpuProbeState as ProcessGpuProbeState,
    ProcessIdentity as ProcessIdentity,
    ProcessInfo as ProcessInfo,
    SamplerRetryState as SamplerRetryState,
    SSDStats as SSDStats,
    SideMetricsPollState as SideMetricsPollState,
    SideMetricsUpdate as SideMetricsUpdate,
    merge_side_updates as merge_side_updates,
    side_metric_source as side_metric_source,
    observation_is_fresh as observation_is_fresh,
    observation_max_age_s as observation_max_age_s,
    UsbCPortStats as UsbCPortStats,
    UsbDeviceInfo as UsbDeviceInfo,
    UsbCStats as UsbCStats,
    HIDTemperatureSample as HIDTemperatureSample,
    GraphPoint as GraphPoint,
    GraphRegion as GraphRegion,
    GraphSelection as GraphSelection,
    History as History,
    HeldGraphs as HeldGraphs,
    graph_history as graph_history,
    effective_total_power_mw as effective_total_power_mw,
    recent_values as recent_values,
    GRAPH_HISTORY_MINUTES as GRAPH_HISTORY_MINUTES,
    MIN_INTERVAL as MIN_INTERVAL,
    MAX_HISTORY_CORES as MAX_HISTORY_CORES,
)
from .asmond_process import (
    ProcessMemorySampler as ProcessMemorySampler,
    ProcessPowerSampler as ProcessPowerSampler,
    filter_processes as filter_processes,
    gpu_duration_pct as gpu_duration_pct,
    gpu_process_identity as gpu_process_identity,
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
    sorted_processes as sorted_processes,
    process_gpu_command as _process_gpu_command,
)
from .asmond_powermetrics import (
    INVALID_SAMPLE_WARNING as INVALID_SAMPLE_WARNING,
    any_present as any_present,
    as_mhz as as_mhz,
    as_mw as as_mw,
    as_pct as as_pct,
    as_temp_c as as_temp_c,
    bandwidth_counters_from_plist as bandwidth_counters_from_plist,
    dict_number as dict_number,
    find_best as find_best,
    first_non_none as first_non_none,
    flatten as flatten,
    max_present as max_present,
    normalize_key as normalize_key,
    parse_value as parse_value,
    sample_from_plist as sample_from_plist,
    string_contains as string_contains,
    is_intel_sample as _is_intel_sample,
    keep_last_nonzero_frequencies as keep_last_nonzero_frequencies,
    metric_sample_has_telemetry as metric_sample_has_telemetry,
    powermetrics_sample_is_usable as powermetrics_sample_is_usable,
    apply_system_cpu_usage as _apply_system_cpu_usage,
)
from .asmond_ports import (
    PortDiagnosticTracker as PortDiagnosticTracker,
    liquid_label as liquid_label,
    port_diagnostics as port_diagnostics,
    xhci_usb_c_connections as xhci_usb_c_connections,
    usb_direct_devices_by_port as usb_direct_devices_by_port,
    usb_devices_by_port as usb_devices_by_port,
    usb_device_info as usb_device_info,
    battery_power_from_item as battery_power_from_item,
    normalize_battery_temp_c as normalize_battery_temp_c,
    nested_dict_number as nested_dict_number,
    signed_u64_number as signed_u64_number,
    unsigned32 as unsigned32,
    bounded_decimal as bounded_decimal,
    battery_temperature_from_item as battery_temperature_from_item,
    battery_temperature_from_hid_readings as battery_temperature_from_hid_readings,
    format_pd_value as format_pd_value,
    decode_fixed_pdo as decode_fixed_pdo,
    decode_active_contract as decode_active_contract,
    pdo_list_from_port as pdo_list_from_port,
    truthy_iokit_value as truthy_iokit_value,
    clean_hpm_port_label as clean_hpm_port_label,
    iokit_integer as iokit_integer,
    iokit_vdo as iokit_vdo,
    iokit_string_list as iokit_string_list,
    usb_data_link_speeds_by_port as usb_data_link_speeds_by_port,
    usb_data_link_label as usb_data_link_label,
    cable_info_from_item as cable_info_from_item,
    cable_info_by_port as cable_info_by_port,
    hpm_ports_from_items as hpm_ports_from_items,
    hpm_port_physical_label as hpm_port_physical_label,
    hpm_port_identity_conflicts as hpm_port_identity_conflicts,
    hpm_identity_counts as hpm_identity_counts,
    controller_port_identities as controller_port_identities,
    iokit_children_of_class as iokit_children_of_class,
    hpm_power_source_parent_matches as hpm_power_source_parent_matches,
    hpm_has_winning_power_source as hpm_has_winning_power_source,
    usb_c_stats_from_item as usb_c_stats_from_item,
    valid_percentage as valid_percentage,
    legacy_battery_capacity as legacy_battery_capacity,
    battery_charge_percentage as battery_charge_percentage,
    usable_battery_capacity as usable_battery_capacity,
    battery_health_percentage as battery_health_percentage,
    normalized_charging_flag as normalized_charging_flag,
    battery_stats_from_item as battery_stats_from_item,
    MAX_HPM_PORT_NUMBER as MAX_HPM_PORT_NUMBER,
)
from .asmond_settings import (
    SettingsSchema as SettingsSchema,
    default_settings_path_for as _default_settings_path_for,
    load_settings as _load_settings,
    real_user_home as _real_user_home,
    remove_settings as _remove_settings,
    save_settings as _save_settings,
)
from .asmond_smc import (
    AppleSMCTemperatureReader as AppleSMCTemperatureReader,
    SMCTemperatureSample as SMCTemperatureSample,
    HIDTemperatureReader as HIDTemperatureReader,
    IOHID_TEMP_TYPE as IOHID_TEMP_TYPE,
    IOHID_TEMP_FIELD as IOHID_TEMP_FIELD,
)
from .asmond_system import (
    IOREG_PATH as IOREG_PATH,
    POWERMETRICS_PATH as POWERMETRICS_PATH,
    SUDO_PATH as SUDO_PATH,
    SYSTEM_COMMANDS as SYSTEM_COMMANDS,
    StorageTemperatureCache as StorageTemperatureCache,
    DeferredReader as DeferredReader,
    physical_machine as physical_machine,
    system_environment as system_environment,
    LatestQueue as LatestQueue,
    SampleQueue as SampleQueue,
    SideMetricsQueue as SideMetricsQueue,
    side_metric_max_age as side_metric_max_age,
    join_owned_thread as join_owned_thread,
    DashboardSampler as DashboardSampler,
    SideMetricsState as SideMetricsState,
    DashboardSession as DashboardSession,
    DashboardServices as DashboardServices,
    MEMORY_BATTERY_INTERVAL as MEMORY_BATTERY_INTERVAL,
    CHARGE_DATA_MAX_AGE as CHARGE_DATA_MAX_AGE,
    CPU_LOAD_POLL_INTERVAL as CPU_LOAD_POLL_INTERVAL,
    IO_POLL_INTERVAL as IO_POLL_INTERVAL,
    PROCESS_POLL_INTERVAL as PROCESS_POLL_INTERVAL,
    SUDO_COMMAND_TIMEOUT as SUDO_COMMAND_TIMEOUT,
)


from .asmond_input import (
    DashboardUI,
    UIActions,
    UIViews,
    GRAPH_VIEWS as GRAPH_VIEWS,
    GraphMouse as GraphMouse,
    IO_MODES as IO_MODES,
    KILL_CONFIRM_SECONDS as KILL_CONFIRM_SECONDS,
    LOAD_VIEWS as LOAD_VIEWS,
    MAX_INTERVAL as MAX_INTERVAL,
    MENU_HELP_ITEMS as MENU_HELP_ITEMS,
    PORT_DIAGNOSTIC_PLACEMENTS as PORT_DIAGNOSTIC_PLACEMENTS,
    PROCESS_PANEL_MODES as PROCESS_PANEL_MODES,
    ProcessFilterEditor as ProcessFilterEditor,
    custom_name_error as custom_name_error,
    cycle_cable_port as cycle_cable_port,
    cycle_index as cycle_index,
    cycle_process_sort as cycle_process_sort,
    help_scroll_count as help_scroll_count,
    menu_help_navigation as menu_help_navigation,
    process_identity_matches as process_identity_matches,
    reconcile_charge_selection as reconcile_charge_selection,
    scroll_category_overlay as scroll_category_overlay,
    update_text_input as update_text_input,
)
from . import asmond_rendering as _rendering
from functools import wraps as _wraps
from .asmond_rendering import (
    BRAILLE_LEFT_DOTS as BRAILLE_LEFT_DOTS,
    BRAILLE_RIGHT_DOTS as BRAILLE_RIGHT_DOTS,
    CHARGE_PANEL_MODES as CHARGE_PANEL_MODES,
    CHARGE_POLL_INTERVAL as CHARGE_POLL_INTERVAL,
    DEFAULT_ALERT_BATTERY_DRAIN_W as DEFAULT_ALERT_BATTERY_DRAIN_W,
    DEFAULT_ALERT_SWAP_GIB as DEFAULT_ALERT_SWAP_GIB,
    GRAPH_GRADIENT_COLORS as GRAPH_GRADIENT_COLORS,
    GRAPH_HOVER_MARGIN_ROWS as GRAPH_HOVER_MARGIN_ROWS,
    HELP_CATEGORIES as HELP_CATEGORIES,
    HELP_ITEMS as HELP_ITEMS,
    HIGH_BATTERY_DRAIN_MW as HIGH_BATTERY_DRAIN_MW,
    HIGH_SWAP_BYTES as HIGH_SWAP_BYTES,
    HIGH_TEMP_C as HIGH_TEMP_C,
    IO_MODE_LABELS as IO_MODE_LABELS,
    LOGO_LINES as LOGO_LINES,
    LOGO_SPLIT as LOGO_SPLIT,
    MENU_ITEMS as MENU_ITEMS,
    NAVIGATION_LABELS as NAVIGATION_LABELS,
    POWER_MODES as POWER_MODES,
    PROCESS_SORTS as PROCESS_SORTS,
    ROUNDED_BOX_GLYPHS as ROUNDED_BOX_GLYPHS,
    SMALL_LOGO_LINES as SMALL_LOGO_LINES,
    SMALL_LOGO_SPLIT as SMALL_LOGO_SPLIT,
    THEMES as THEMES,
    THEME_256_COLORS as THEME_256_COLORS,
    THEME_GRAPH_GRADIENTS as THEME_GRAPH_GRADIENTS,
    WARM_GRAPH_GRADIENT_COLORS as WARM_GRAPH_GRADIENT_COLORS,
    alert_thresholds as alert_thresholds,
    avg_power_window as avg_power_window,
    bar_row_spans as bar_row_spans,
    battery_state_text as battery_state_text,
    battery_supported as battery_supported,
    build_alerts as build_alerts,
    cable_navigation_visible as cable_navigation_visible,
    cable_panel_supported as cable_panel_supported,
    cable_rating_rows as cable_rating_rows,
    charge_input_active as charge_input_active,
    charge_input_label as charge_input_label,
    charge_input_readings as charge_input_readings,
    charge_panel_modes as charge_panel_modes,
    clamp as clamp,
    clean_custom_name as clean_custom_name,
    clip_terminal_cells as clip_terminal_cells,
    color_for_thermal as color_for_thermal,
    connected_cable_ports as connected_cable_ports,
    current_cpu_usage as current_cpu_usage,
    current_ssd_stats as current_ssd_stats,
    current_ssd_temperature,
    cpu_usage_label,
    custom_layout_label as custom_layout_label,
    cycle_charge_panel as cycle_charge_panel,
    cycle_value as cycle_value,
    dashboard_fits as dashboard_fits,
    dashboard_navigation_targets as dashboard_navigation_targets,
    device_model_shows_capacity as device_model_shows_capacity,
    diagnostics_placement as diagnostics_placement,
    draw_acs_box_border as draw_acs_box_border,
    draw_avg_load_graph as draw_avg_load_graph,
    draw_bandwidth_rows as draw_bandwidth_rows,
    draw_battery_section as draw_battery_section,
    draw_box as draw_box,
    draw_box_hotkey_title as draw_box_hotkey_title,
    draw_cable_section as draw_cable_section,
    draw_charge_box as draw_charge_box,
    draw_charge_panel as draw_charge_panel,
    draw_charging_graph as draw_charging_graph,
    draw_data_sources_overlay as draw_data_sources_overlay,
    draw_dense_columns as draw_dense_columns,
    draw_graph_hover as draw_graph_hover,
    draw_hotkey_box as draw_hotkey_box,
    draw_hotkey_text as draw_hotkey_text,
    draw_io_columns as draw_io_columns,
    draw_io_mini_graph as draw_io_mini_graph,
    draw_io_panel as draw_io_panel,
    draw_io_section as draw_io_section,
    draw_label_hotkey as draw_label_hotkey,
    draw_load_panel as draw_load_panel,
    draw_memory_bandwidth as draw_memory_bandwidth,
    draw_memory_bar as draw_memory_bar,
    draw_memory_detail_rows as draw_memory_detail_rows,
    draw_memory_pressure_meter as draw_memory_pressure_meter,
    draw_memory_section as draw_memory_section,
    draw_navigation_hint as draw_navigation_hint,
    draw_port_diagnostic_section as draw_port_diagnostic_section,
    draw_port_diagnostic_view as draw_port_diagnostic_view,
    draw_process_filter_editor as draw_process_filter_editor,
    draw_process_filter_heading as draw_process_filter_heading,
    draw_process_panel as draw_process_panel,
    draw_process_section as draw_process_section,
    draw_ram_panel as draw_ram_panel,
    draw_ssd_summary as draw_ssd_summary,
    draw_tailor_overlay as draw_tailor_overlay,
    draw_thermal_rows as draw_thermal_rows,
    draw_unicode_box_border as draw_unicode_box_border,
    draw_usage_matrix as draw_usage_matrix,
    draw_usage_row as draw_usage_row,
    draw_usage_sparkline as draw_usage_sparkline,
    draw_usb_c_section as draw_usb_c_section,
    effective_charge_panel as effective_charge_panel,
    effective_navigation_focus as effective_navigation_focus,
    effective_process_sort as effective_process_sort,
    encoding_safe_text as encoding_safe_text,
    fill_rect as fill_rect,
    finite_tail as finite_tail,
    fit_terminal_text as fit_terminal_text,
    fmt_ssd_total as fmt_ssd_total,
    focus_diagnostics_enabled as focus_diagnostics_enabled,
    graph_gradient_attr as graph_gradient_attr,
    graph_hover_at as graph_hover_at,
    graph_hover_lines as graph_hover_lines,
    graph_value_text as graph_value_text,
    help_entry_lines as help_entry_lines,
    help_lines as help_lines,
    hottest_named_temperature as hottest_named_temperature,
    init_colors as init_colors,
    io_graph_attr as io_graph_attr,
    io_history as io_history,
    io_value as io_value,
    is_nightly_version as is_nightly_version,
    layout_uses_io as layout_uses_io,
    layout_uses_process as layout_uses_process,
    liquid_warning_text as liquid_warning_text,
    load_graph_attr as load_graph_attr,
    memory_bandwidth_rows as memory_bandwidth_rows,
    memory_detail_value_rows as memory_detail_value_rows,
    memory_pressure_attr as memory_pressure_attr,
    memory_swap_text as memory_swap_text,
    menu_categories as menu_categories,
    menu_setting_note as menu_setting_note,
    navigation_border_attr as navigation_border_attr,
    next_charge_panel as next_charge_panel,
    overlay_geometry as overlay_geometry,
    peak_power as peak_power,
    physical_temperature_candidates as physical_temperature_candidates,
    port_diagnostic_rows as port_diagnostic_rows,
    port_diagnostic_view_rows as port_diagnostic_view_rows,
    power_graph_attr as power_graph_attr,
    power_history_for_row as power_history_for_row,
    power_row_supported as power_row_supported,
    power_row_temperature as power_row_temperature,
    process_sort_modes as process_sort_modes,
    process_table_fits as process_table_fits,
    resolve_dashboard_layout as resolve_dashboard_layout,
    safe_addstr as safe_addstr,
    sanitize_terminal_text as sanitize_terminal_text,
    scaled_columns as scaled_columns,
    selected_cable_port as selected_cable_port,
    selected_power_history as selected_power_history,
    selected_power_value as selected_power_value,
    selected_text_attr as selected_text_attr,
    source_status as source_status,
    ssd_summary_fits as ssd_summary_fits,
    supported_power_modes as supported_power_modes,
    tail_values as tail_values,
    tailor_menu_value_text as tailor_menu_value_text,
    terminal_cell_groups as terminal_cell_groups,
    terminal_text_tail as terminal_text_tail,
    thermal_hotspot as thermal_hotspot,
    thermal_value_offset as thermal_value_offset,
    usb_c_state_text as usb_c_state_text,
    usb_c_supported as usb_c_supported,
    usb_device_summary as usb_device_summary,
    wrap_terminal_cells as wrap_terminal_cells,
)


def _render_entry(name):
    """Bind current app metadata; all view-internal calls remain explicit."""
    @_wraps(getattr(_rendering, name))
    def render(*args, **kwargs):
        kwargs.setdefault("context", _rendering.RenderContext(APP_NAME, VERSION, HOST_MACHINE))
        return getattr(_rendering, name)(*args, **kwargs)
    return render

clock_panel_rows = _render_entry("clock_panel_rows")
draw_app_name = _render_entry("draw_app_name")
draw_category_frame = _render_entry("draw_category_frame")
draw_clocks_panel = _render_entry("draw_clocks_panel")
draw_dashboard = _render_entry("draw_dashboard")
draw_dashboard_panel = _render_entry("draw_dashboard_panel")
draw_header = _render_entry("draw_header")
draw_help_overlay = _render_entry("draw_help_overlay")
draw_logo = _render_entry("draw_logo")
draw_menu_overlay = _render_entry("draw_menu_overlay")
draw_modal_overlays = _render_entry("draw_modal_overlays")
draw_overlay_brand = _render_entry("draw_overlay_brand")
draw_power_mode_legend = _render_entry("draw_power_mode_legend")
draw_power_panel = _render_entry("draw_power_panel")
draw_power_section = _render_entry("draw_power_section")
draw_split_power_graph = _render_entry("draw_split_power_graph")
draw_thermals_panel = _render_entry("draw_thermals_panel")
logo_variant = _render_entry("logo_variant")
menu_value_text = _render_entry("menu_value_text")
power_graph_live_label = _render_entry("power_graph_live_label")
selected_power_label = _render_entry("selected_power_label")
total_power_label = _render_entry("total_power_label")


APP_NAME = "Asmond"
VERSION = "1.5.0"
HOST_MACHINE, _HOST_TRANSLATED = physical_machine()
POWER_SAMPLERS = "cpu_power,gpu_power,ane_power,thermal,battery"
INTEL_POWER_SAMPLERS = "cpu_power,gpu_power,thermal,smc,gpu_agpm_stats"
LOGO_WIDTH = max(len(line) for line in LOGO_LINES)
# Hand-drawn compact dollar-letter artwork; keep the startup original intact.
SETTINGS_DIR_ENV = "ASMOND_SETTINGS_DIR"
SETTINGS_FILENAME = "settings.json"
CABLE_IDENTITY_REFRESH_INTERVAL = 5.0
AUX_TEMPERATURE_REFRESH_INTERVAL = 0.75
PROCESS_GPU_SAMPLE_MS = 1000
PROCESS_GPU_UNAVAILABLE_BACKOFF = 60.0
SUDO_REFRESH_INTERVAL = 60.0
PROCESS_GPU_PROBE_STATE = ProcessGpuProbeState()


@dataclass
class CableIdentityCache:
    port_signature: tuple[tuple[int, int], ...] = ()
    items: tuple[dict[str, Any], ...] = ()
    refreshed_at: float = 0.0


# Fixed xterm-256 entries; the terminal's palette and background stay intact.

# Match the existing eleven graph levels with a warm yellow-to-red ramp.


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
    include_device_details: bool = True, include_battery_temperature: bool = True,
) -> tuple[BatteryStats, UsbCStats]:
    battery = read_battery_items()
    battery_stats = battery_stats_from_item(battery) if battery is not None else BatteryStats()
    if include_battery_temperature and battery is not None and battery_stats.temperature_c is None:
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
    details = (USB_DEVICE_DETAILS.snapshot(usb_device_items, wait_s=1.0 if cable_cache is None else 0.0)
               if usb_device_items and include_device_details else {})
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
                target.observed_connected = True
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


def side_metric_warning(source: str, exc: Exception) -> str:
    return f"{source}:{type(exc).__name__}"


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


HID_TEMPS = DeferredReader(HIDTemperatureReader)
SMC_TEMPS = DeferredReader(AppleSMCTemperatureReader)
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
            stdin=None if prompt else subprocess.DEVNULL,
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
            proc = subprocess.Popen(
                [SUDO_PATH, "-n", "-v"], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=system_environment(),
            )
            self.process = proc
            try:
                _, stderr = proc.communicate(timeout=SUDO_COMMAND_TIMEOUT)
            except (subprocess.TimeoutExpired, OSError) as exc:
                # A Popen context manager would wait indefinitely at this point.
                # Retain an unconfirmed child and never launch a replacement.
                if proc.stderr is not None:
                    proc.stderr.close()
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
                return False, "sudo credential refresh timed out" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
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
    SSD_TEMPS.snapshot(wait_s=wait_s)
    sample.ssd = SSD_TEMPS.health_snapshot()
    sample.ssd_temp_c = sample.ssd.temperature_c if sample.ssd is not None else None


def apply_hid_temperatures(
    sample: MetricSample,
    cache: AuxiliaryTemperatureCache | None = None,
    *,
    now: float | None = None,
    smc_only: bool = False,
    include_storage: bool = True,
    observations: dict[str, tuple[str, float]] | None = None,
) -> None:
    if include_storage and HOST_MACHINE == "x86_64":
        apply_storage_health(sample, wait_s=0.5 if cache is None else 0.0)
    existing_temp_max = sample.temp_max_c
    existing_soc_temp = sample.soc_temp_c
    existing_temp_source = sample.temp_max_source or sample.temperature_source
    existing_pmu_avg = sample.pmu_temp_avg_c
    existing_pmu_max = sample.pmu_temp_max_c
    if existing_temp_source is None and (existing_temp_max is not None or existing_soc_temp is not None):
        existing_temp_source = "powermetrics"
    source_times = {}
    if observations is not None and cache is None:
        # The recorder owns fresh, individually timed native reads. Their
        # results are never rejuvenated by the PowerMetrics receive clock.
        source_times["AppleSMC"] = time.monotonic()
        try:
            smc = SMC_TEMPS.read()
        except Exception:
            # A failed read must not turn a verified SMC PMU bank into an
            # unrelated HID average. Retain the expected bank identity.
            try:
                expected_pmu = SMC_TEMPS.groups.pmu
            except Exception:
                expected_pmu = ()
            smc = SMCTemperatureSample(pmu_keys=expected_pmu)
        source_times["IOHID"] = time.monotonic()
        try:
            hid = HIDTemperatureSample() if smc_only else HID_TEMPS.read_metrics()
        except Exception:
            hid = HIDTemperatureSample()
    elif smc_only:
        try:
            smc = SMC_TEMPS.read() if cache is None else (cache.snapshot() if now is None else cache.snapshot(now=now))[0]
        except Exception:
            sample.fan_rpms = {}
            return
        hid = HIDTemperatureSample()
    else:
        smc, hid = auxiliary_temperature_samples(cache, now=now)
    def mark(name: str, origin: str) -> None:
        if observations is not None and origin in source_times:
            observations[name] = (origin, source_times[origin])

    def fill(name: str, value: float | None, origin: str = "AppleSMC") -> None:
        if getattr(sample, name) is None and value is not None:
            setattr(sample, name, value)
            mark(name, origin)

    sample.fan_rpms = dict(smc.fan_rpms)
    if sample.fan_rpms:
        mark("fan_rpms", "AppleSMC")
    sample.raw_smc_temperatures_c = dict(smc.raw_temperatures_c)
    smc_cpu_max_selected = sample.cpu_temp_max_c is None and smc.cpu_max_c is not None
    for name, value in (
        ("cpu_temp_avg_c", smc.cpu_avg_c), ("cpu_temp_max_c", smc.cpu_max_c),
        ("gpu_temp_avg_c", smc.gpu_avg_c), ("gpu_temp_max_c", smc.gpu_max_c),
        ("airport_temp_c", smc.airport_proximity_c), ("power_supply_temp_c", smc.power_supply_proximity_c),
        ("trackpad_temp_c", smc.trackpad_c), ("trackpad_actuator_temp_c", smc.trackpad_actuator_c),
    ):
        fill(name, value)
    if smc_cpu_max_selected:
        sample.cpu_temp_max_label = smc.cpu_max_label
    for name in ("gpu_die", "cpu_peci", "cpu_proximity", "memory_proximity", "pch_die"):
        fill(f"{name}_temp_c", getattr(smc, f"{name}_c"))
    if smc.pmu_keys:
        sample.pmu_temp_avg_c, sample.pmu_temp_max_c = smc.pmu_avg_c, smc.pmu_max_c
        for name in ("pmu_temp_avg_c", "pmu_temp_max_c"):
            if observations is not None:
                observations.pop(name, None)
            if getattr(sample, name) is not None:
                mark(name, "AppleSMC")
        sample.pmu_temp_source = f"AppleSMC {', '.join(smc.pmu_keys)}" if smc.pmu_avg_c is not None else None
    else:
        fill("pmu_temp_avg_c", hid.pmu_average_c, "IOHID")
        fill("pmu_temp_max_c", hid.pmu_maximum_c, "IOHID")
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

    if observations is not None and sample.temp_max_c is not None:
        candidates = [stamp for name, (_origin, stamp) in observations.items() if name.endswith("_c")]
        if hid.maximum_c is not None and "IOHID" in source_times:
            candidates.append(source_times["IOHID"])
        if smc.cpu_avg_c is not None and "AppleSMC" in source_times:
            candidates.append(source_times["AppleSMC"])
        if candidates:
            observations["temp_max_c"] = ("derived_hotspot", min(candidates))


MAX_POWERMETRICS_FRAME = 16 * 1024 * 1024


class PowerMetricsStream:
    def __init__(self, interval_ms: int, *, include_temperatures: bool = True) -> None:
        self.interval_ms = interval_ms
        self.proc: subprocess.Popen[bytes] | None = None
        self.stop_event = threading.Event()
        self.stderr_chunks: deque[str] = deque(maxlen=8)
        self.stderr_thread: threading.Thread | None = None
        self.temperature_cache = (AuxiliaryTemperatureCache(sample_interval_s=interval_ms / 1000.0)
                                  if include_temperatures else None)
        self.include_temperatures = include_temperatures
        self.process_lock = threading.Lock()

    def command(self) -> list[str]:
        return powermetrics_command(self.interval_ms, "-1")

    @property
    def shutdown_complete(self) -> bool:
        # poll() can reap: it shares exclusive PID ownership with cleanup.
        with self.process_lock:
            return self.proc is None or self.proc.poll() is not None

    def drain_stderr(self) -> None:
        if self.proc is None or self.proc.stderr is None:
            return
        try:
            for chunk in iter(lambda: self.proc.stderr.readline(4096), b""):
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
            stdin=subprocess.DEVNULL,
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
            # A broken producer must not grow an unterminated frame indefinitely.
            while b"\0" in buffer and not self.stop_event.is_set():
                raw, buffer = buffer.split(b"\0", 1)
                if len(raw) > MAX_POWERMETRICS_FRAME:
                    raise ValueError("powermetrics frame too large")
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
            if len(buffer) > MAX_POWERMETRICS_FRAME:
                raise ValueError("powermetrics frame too large")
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
            self.stop_event.wait(self.interval_ms / 1000.0)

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
        connected=True, observed_connected=True,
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
                connected=True, observed_connected=True, transports_reported=True,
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
            UsbCPortStats(label="USB-C 2", cable_query_supported=True, observed_connected=False, transports_reported=True),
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


def avg_power(values: Iterable[float | None], count: int) -> float | None:
    present = finite_tail(values, count)
    if not present:
        return None
    return sum(present) / len(present)


def print_console(value: Any = "", *, file: Any = None) -> None:
    stream = sys.stdout if file is None else file
    print(encoding_safe_text(value, getattr(stream, "encoding", None)), file=stream)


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
            cpu_source = "unweighted P/E cluster mean" if current_cpu_usage(sample) is not None else "unavailable"
        add(f"{cpu_usage_label(sample)} load", fmt_pct(current_cpu_usage(sample)).strip(), cpu_source)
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
        if (ssd_temp := current_ssd_temperature(sample)) is not None:
            add("Internal SSD temp", fmt_temp(ssd_temp), "NVMe SMART composite temperature (Kelvin), one explicitly internal device; separate cache up to 30s")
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


def is_intel_sample(sample: MetricSample | None = None) -> bool:
    return _is_intel_sample(sample, host_machine=HOST_MACHINE)


def apply_system_cpu_usage(sample: MetricSample, cpu_usage_pct: float | None) -> bool:
    return _apply_system_cpu_usage(sample, cpu_usage_pct, host_machine=HOST_MACHINE)


def dashboard_services() -> DashboardServices:
    """Compose native readers at the entry point; runtime owns their lifecycle."""
    return DashboardServices(
        stream_factory=lambda mock, interval_ms: (MockStream if mock else PowerMetricsStream)(interval_ms),
        apply_cpu_usage=lambda sample, value: apply_system_cpu_usage(sample, value),
        keepalive_factory=lambda: SudoKeeper(),
        side_worker=side_metrics_worker,
        gpu_worker=process_gpu_metrics_worker,
        invalidate_storage=lambda: SSD_TEMPS.invalidate(),
        revoke_sudo=lambda: revoke_sudo_credentials(),
    )


def run_curses(stdscr: curses.window, args: argparse.Namespace, session: DashboardSession | None = None) -> None:
    if session is None:
        session = DashboardSession(args.interval, args.mock, History(args.history or 1), services=dashboard_services())
    actions = UIActions(save_settings, read_process_for_kill, is_root_process,
                        lambda pid: os.kill(pid, signal.SIGTERM), data_source_rows)
    views = UIViews(init_colors, draw_dashboard, draw_graph_hover,
                    draw_data_sources_overlay, draw_process_filter_editor)
    DashboardUI(stdscr, args, session, actions, views,
                _rendering.RenderContext(APP_NAME, VERSION, HOST_MACHINE)).run()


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
        ("SSD (SMART)", current_ssd_temperature(sample)),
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

    if args is not None and getattr(args, "live", False) and not getattr(args, "mock", False):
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
    if args.mock and args.live:
        print_console("doctor: --mock and --live cannot be combined", file=sys.stderr)
        return 2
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
        "cpu_usage_source": (sample.cpu_usage_source or "powermetrics" if sample.cpu_usage_pct is not None
                             else "P/E cluster mean" if current_cpu_usage(sample) is not None else "n/a"),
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
        "ssd_temp": fmt_temp(current_ssd_temperature(sample)),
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
            "dp_alt_mode": port.dp_alt_label,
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


def build_parser(settings: dict[str, Any] | None = None) -> argparse.ArgumentParser:
    if settings is None:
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
    from .asmond_record import add_parsers
    add_parsers(subparsers)
    return parser


def run_self_update() -> int:
    release = Path(__file__).resolve().parents[1]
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
    session = DashboardSession(args.interval, args.mock, History(args.history or 1), services=dashboard_services())
    revoke_error = None
    stopped = False
    try:
        ensure_powermetrics_access(args)
        curses.wrapper(run_curses, args, session)
    finally:
        try:
            stopped = session.stop()
            if stopped is False:
                print_console(f"{APP_NAME}: dashboard shutdown incomplete.", file=sys.stderr)
        finally:
            if getattr(args, "revoke_sudo_on_exit", False) and not args.mock and powermetrics_needs_sudo():
                revoke_error = session.revoke_sudo()
                if revoke_error:
                    print_console(f"{APP_NAME}: {revoke_error}", file=sys.stderr)
    return 1 if stopped is False or revoke_error else 0


def main(argv: list[str] | None = None) -> int:
    # Detect the command before touching personal settings. Only the dashboard,
    # diagnostics and recorder need the saved defaults (including thresholds).
    parser = build_parser({})
    args = parser.parse_args(argv)
    if args.command not in {"stream", "follow", "summary", "export"} and not args.update:
        settings = load_settings()
        if settings:
            parser = build_parser(settings)
            args = parser.parse_args(argv)
    if args.update:
        if args.command or args.remove_settings or args.config_path:
            parser.error("--update cannot be combined with another command or settings action")
        return run_self_update()
    if getattr(args, "settings_warning", ""):
        print_console(f"{APP_NAME}: {args.settings_warning}", file=sys.stderr)
    if args.command in {"record", "follow", "stream", "summary", "export"}:
        if args.remove_settings or args.config_path or args.allow_root_ui:
            parser.error(f"{args.command} cannot be combined with settings actions or --allow-root-ui")
        from .asmond_record import run_export, run_follow, run_record, run_stream, run_summary
        return {"record": run_record, "follow": run_follow, "stream": run_stream, "summary": run_summary, "export": run_export}[args.command](args, sys.modules[__name__])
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
