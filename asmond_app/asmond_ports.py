"""Pure battery, charging, cable and port normalization; no native I/O.

Never infer physical identity from array order. Registry reads and caches are
composed by the application, separately from these raw-data decoders.
"""

from __future__ import annotations

import math
import time
import re
import unicodedata
from collections import deque
from dataclasses import replace
from typing import Any, Iterable

from .asmond_models import (
    BatteryStats,
    CableInfo,
    HpmPortInfo,
    PortDiagnostic,
    UsbCPortStats,
    UsbCStats,
    UsbDeviceInfo,
)
from .asmond_powermetrics import average, clamp, dict_number, first_non_none, max_present


COUNTER_KEYS = {
    "Attach": "PortControllerAttachCount",
    "Detach": "PortControllerDetachCount",
    "Hard reset": "PortControllerHardResetCount",
    "Short detect": "PortControllerShortDetectCount",
    "I2C error": "PortControllerI2cErrCount",
    "Data swap": "PortControllerDataRoleSwapCount",
    "Data swap fail": "PortControllerDataRoleSwapFailCount",
    "Power swap": "PortControllerPwrRoleSwapCount",
    "Power swap fail": "PortControllerPwrRoleSwapFailCount",
    "VDO fail": "PortControllerVdoFailCount",
    "Input FET fail": "PortControllerInpFetEnFailCount",
    "HV recovery": "PortControllerHvEnRecoveryCount",
    "Sleep cmd fail": "PortControllerSleepCmdFailCount",
    "Stuck cmd": "PortControllerStuckCmdCount",
    "Surprise ACK": "PortControllerSurpriseAckCount",
    "Surprise NACK": "PortControllerSurpriseNackCount",
    "Wake cmd fail": "PortControllerWakeCmdFailCount",
    "Wake fail": "PortControllerWakeFailCount",
    "Wake timeout": "PortControllerWakeTimeoutCount",
    "Overcurrent": "Overcurrent Count",
    "Plug event": "Plug Event Count",
}


def reported_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    return None


def reported_counter(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**64 - 1 else None


# IOUSBHost's USBSpeed and the legacy Device Speed use different enums.
HOST_SPEEDS = {1: 12_000_000, 2: 1_500_000, 3: 480_000_000,
               4: 5_000_000_000, 5: 10_000_000_000, 6: 20_000_000_000}
LEGACY_SPEEDS = {0: 1_500_000, 1: 12_000_000, 2: 480_000_000,
                 3: 5_000_000_000, 4: 10_000_000_000, 5: 20_000_000_000}
XHCI_COUNTER_KEYS = {
    "Connect": "kPortStatConnectCount",
    "Enumeration fail": "kPortStatEnumerationFailureCount",
    "Overcurrent": "kPortStatOverCurrentCount",
    "Remote wake": "kPortStatRemoteWakeCount",
    "EOF2 violation": "kPortStatEOF2ViolationCount",
}


def device_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(char if unicodedata.category(char) not in {"Cc", "Cf", "Zl", "Zp"} else " " for char in value).split())[:160]
    return "" if text.casefold() in {"n/a", "unknown", "none", "unavailable"} else text


def usb_device_info(device: dict[str, Any]) -> UsbDeviceInfo | None:
    """USB identity and one physical disk below this exact device, no hub sums.

    Whole=True also occurs on RAID/APFS virtual media. Only direct IOMedia
    children of IOBlockStorageDriver qualify, and traversal stops there.
    Multiple LUNs/drivers remain ambiguous instead of picking the first.
    """
    info = UsbDeviceInfo(
        manufacturer=device_text(device.get("USB Vendor Name")) or device_text(device.get("kUSBVendorString")),
        product=device_text(device.get("USB Product Name")) or device_text(device.get("kUSBProductString")),
    )
    stack = [(device, {}, 0)]
    disks = []
    visited = 0
    while stack:
        node, characteristics, depth = stack.pop()
        visited += 1
        if visited > 4096 or depth > 32:
            disks = []
            break
        if not isinstance(node, dict):
            continue
        if depth and node.get("IOObjectClass") == "IOUSBHostDevice":
            continue  # This is another device behind a hub, not the hub itself.
        props = node.get("Device Characteristics")
        if isinstance(props, dict):
            characteristics = props
        children = node.get("IORegistryEntryChildren")
        children = children if isinstance(children, list) else []
        if node.get("IOObjectClass") == "IOBlockStorageDriver":
            media = [child for child in children if isinstance(child, dict)
                     and child.get("IOObjectClass") == "IOMedia" and child.get("Whole") is True]
            size = media[0].get("Size") if len(media) == 1 else None
            capacity = size if type(size) is int and 0 < size < 2**64 else None
            disks.append((characteristics if len(media) <= 1 else {}, capacity))
            continue
        stack.extend((child, characteristics, depth + 1) for child in children)
    if len(disks) == 1:
        props, info.capacity_bytes = disks[0]
        info.storage_manufacturer = device_text(props.get("Vendor Name"))
        info.storage_model = device_text(props.get("Product Name"))
        info.medium_type = device_text(props.get("Medium Type"))
    return info if any((info.manufacturer, info.product, info.storage_manufacturer,
                        info.storage_model, info.capacity_bytes)) else None


def unique_port_locations(entries: list[tuple[int, int]]) -> list[tuple[int, int]]:
    ports_by_location: dict[int, set[int]] = {}
    for number, location in entries:
        ports_by_location.setdefault(location, set()).add(number)
    return [(number, location) for number, location in entries if len(ports_by_location[location]) == 1]


def apple_usb_c_locations(ports: list[dict[str, Any]]) -> list[tuple[int, int]]:
    entries = []
    for port in ports:
        if not isinstance(port, dict):
            continue
        path, location = port.get("UsbIOPort"), port.get("locationID")
        match = re.search(r"/Port-USB-C@([0-9]{1,2})(?:/|$)", path) if isinstance(path, str) else None
        if match is None or not 1 <= (number := int(match[1])) <= 16 or type(location) is not int or location <= 0:
            continue
        entries.append((number, location))
    return unique_port_locations(entries)


def usb_direct_devices_by_port(
    ports: list[dict[str, Any]], devices: list[dict[str, Any]],
) -> dict[tuple[int, int], dict[str, Any]]:
    """Join Apple's explicit physical USB-C path to one direct device location."""
    by_location: dict[int, list[dict[str, Any]]] = {}
    for device in devices:
        if isinstance(device, dict) and type(location := device.get("locationID")) is int and location > 0:
            by_location.setdefault(location, []).append(device)
    by_port: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for number, location in apple_usb_c_locations(ports):
        by_port.setdefault((2, number), []).extend(by_location.get(location, ()))
    return {key: values[0] for key, values in by_port.items() if len(values) == 1}


def usb_devices_by_port(
    ports: list[dict[str, Any]], devices: list[dict[str, Any]],
    details: dict[int, UsbDeviceInfo] | None = None,
) -> dict[tuple[int, int], UsbDeviceInfo]:
    return {port: info for port, device in usb_direct_devices_by_port(ports, devices).items()
            if (info := device_info_with_details(device, details)) is not None}


def device_info_with_details(device: dict[str, Any], details: dict[int, UsbDeviceInfo] | None) -> UsbDeviceInfo | None:
    identity = device.get("IORegistryEntryID")
    cached = details.get(identity) if details is not None and type(identity) is int else None
    return cached if cached is not None else usb_device_info(device)


def xhci_usb_c_connections(
    ports: list[dict[str, Any]], devices: list[dict[str, Any]],
    details: dict[int, UsbDeviceInfo] | None = None,
) -> tuple[list[UsbCPortStats], list[PortDiagnostic]]:
    """Published Type-C identities and direct USB3 links, not PD or E-markers.

    A missing USB3 child cannot prove disconnection: a USB2 companion may be
    active. Keep that state unknown, without inventing companion joins.
    """
    roots = [item for item in ports if isinstance(item, dict)
             and item.get("IOObjectClass") == "AppleUSB30XHCITypeCPort"
             and type(item.get("UsbCPortNumber")) is int
             and 1 <= item["UsbCPortNumber"] <= 16]
    numbers = [item["UsbCPortNumber"] for item in roots]
    unique_locations = set(unique_port_locations([
        (item["UsbCPortNumber"], location) for item in roots
        if type(location := item.get("locationID")) is int and 0 < location <= 0xFFFFFFFF
    ]))
    output, diagnostics = [], []
    for item in roots:
        number = item["UsbCPortNumber"]
        location = item.get("locationID")
        if numbers.count(number) != 1 or type(location) is not int or not 0 < location <= 0xFFFFFFFF:
            continue
        label = f"USB-C {number}"
        direct = [device for device in devices if isinstance(device, dict)
                  and type(device.get("locationID")) is int and device["locationID"] == location]
        # More than one distinct device at the same location is ambiguous.
        connected = (number, location) in unique_locations and len(direct) == 1
        if connected:
            device = direct[0]
            speeds = []
            for key, enum in (("USBSpeed", HOST_SPEEDS), ("Device Speed", LEGACY_SPEEDS)):
                if key in device:
                    code = device[key]
                    speeds.append(enum.get(code) if type(code) is int else None)
            speed = speeds[0] if speeds and None not in speeds and len(set(speeds)) == 1 else None
            output.append(UsbCPortStats(label, connected=True, active_transports=["USB3"],
                                        data_link_speed_bps=speed, data_link_query_supported=True,
                                        device_info=device_info_with_details(device, details), charge_query_supported=False,
                                        observed_connected=True))
        stats = item.get("port-statistics")
        counters = {name: count for name, key in XHCI_COUNTER_KEYS.items()
                    if isinstance(stats, dict) and (count := reported_counter(stats.get(key))) is not None}
        errors = reported_counter(item.get("link-error-count"))
        if errors is not None:
            counters["Link error"] = errors
        status = reported_counter(item.get("port-status"))
        # IOUSBHostFamilyDefinitions.h tIOUSBHostPortStatus, not xHCI PORTSC.
        diagnostics.append(PortDiagnostic(
            f"xhci:{number}:{location:08x}", label, connected=True if connected else None,
            source="XHCI USB3 path; published UsbCPortNumber and exact device location; no PD/liquid telemetry",
            counters=counters, overcurrent_active=bool(status & (1 << 14)) if status is not None and status <= 0xFFFF else None,
        ))
    return sorted(output, key=lambda port: port.label), sorted(diagnostics, key=lambda port: port.label)


def diagnostic_snapshot(key: str, label: str, item: dict[str, Any], *, mapped: bool = True) -> PortDiagnostic:
    counters = {
        name: count for name, source in COUNTER_KEYS.items()
        if (count := reported_counter(item.get(source))) is not None
    }
    trace = item.get("PortControllerEvtBuffer")
    state = item.get("LDCM_StateDescription")
    measurement = item.get("LDCM_MeasurementStatusDescription")
    return PortDiagnostic(
        key, label, mapped=mapped,
        connected=reported_bool(item.get("ConnectionActive")),
        liquid_detected=reported_bool(item.get("LDCM_LiquidDetected")),
        liquid_state=state[:160] if isinstance(state, str) else "",
        measurement_status=measurement[:160] if isinstance(measurement, str) else "",
        counters=counters,
        raw_trace=trace[:256] if isinstance(trace, bytes) else b"",
    )


def port_diagnostics(
    physical: list[tuple[str, dict[str, Any]]], controllers: Any,
) -> list[PortDiagnostic]:
    # Only unique, verified HPM identities are passed by the caller. Controller
    # dictionaries without explicit matching identity remain separate snapshots.
    result = [diagnostic_snapshot(key, key, item) for key, item in physical]
    by_key = {port.key: port for port in result}
    entries = controllers[:32] if isinstance(controllers, list) else []
    identities = []
    for item in entries:
        number = item.get("PortNumber") if isinstance(item, dict) else None
        kind = item.get("PortType") if isinstance(item, dict) else None
        identities.append(
            f"USB-C {number}" if type(kind) is int and kind == 2
            and type(number) is int and 1 <= number <= 16 else None
        )
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            continue
        identity = identities[index]
        mapped = identity in by_key and identities.count(identity) == 1
        snapshot = diagnostic_snapshot(
            identity if mapped else f"controller:{index}",
            identity if mapped else f"Controller {index + 1} (port unknown)",
            item, mapped=mapped,
        )
        if mapped:
            target = by_key[identity]
            target.counters.update(snapshot.counters)
            target.counter_sources.update(dict.fromkeys(snapshot.counters, "controller"))
            target.raw_trace = snapshot.raw_trace
        elif snapshot.counters or snapshot.raw_trace:
            result.append(snapshot)
    return result


class PortDiagnosticTracker:
    """Bounded, session-only observations; timestamps are when Asmond read them."""

    def __init__(self) -> None:
        self.previous: dict[str, PortDiagnostic] = {}
        self.logs: dict[str, deque] = {}
        self.totals: dict[str, dict[str, int]] = {}

    def invalidate_baselines(self) -> None:
        self.previous.clear()
        self.totals.clear()

    def update(self, ports: list[PortDiagnostic], now: float | None = None) -> list[PortDiagnostic]:
        timestamp = time.time() if now is None else now
        output = []
        active = {port.key for port in ports if port.mapped}
        for key in set(self.logs) - active:
            self.previous.pop(key, None)
            self.logs.pop(key, None)
            self.totals.pop(key, None)
        for port in ports:
            if not port.mapped:
                output.append(port)
                continue
            previous = self.previous.get(port.key)
            log = self.logs.setdefault(port.key, deque(maxlen=64))
            totals = self.totals.setdefault(port.key, {})
            if previous is None:
                log.append((timestamp, "Observation started (not lifetime history)"))
            else:
                for attr, title in (("connected", "Connection"), ("liquid_detected", "Liquid reported")):
                    old, new = getattr(previous, attr), getattr(port, attr)
                    if old is not None and new is not None and old != new:
                        state = ("connected" if new else "disconnected") if attr == "connected" else ("yes" if new else "no")
                        log.append((timestamp, f"{title}: {state}"))
                for name in totals.keys() - port.counters.keys():
                    totals.pop(name)
                for name, count in port.counters.items():
                    old = previous.counters.get(name)
                    if previous.counter_sources.get(name) != port.counter_sources.get(name):
                        totals.pop(name, None)
                        continue
                    if old is not None and count < old:
                        totals.pop(name, None)
                        log.append((timestamp, f"{name}: counter reset; new baseline"))
                    elif old is not None and count > old:
                        totals[name] = totals.get(name, 0) + count - old
                        log.append((timestamp, f"{name}: +{count - old} (reported counter)"))
            self.previous[port.key] = port
            output.append(replace(port, deltas=dict(totals), events=list(log)))
        return output


def liquid_label(port: PortDiagnostic) -> str:
    if port.liquid_detected is True:
        return "LIQUID REPORTED"
    if port.liquid_detected is False:
        return "not reported"
    return "unavailable"


MAX_HPM_PORT_NUMBER = 16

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
    if not -2**31 <= amps_ma < 2**31 or not 0 < volts_mv < 2**32:
        return None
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


def signed_u64_number(value: Any) -> int | None:
    """Decode an exact S64/U64 registry integer before any float conversion."""
    if type(value) is not int or not -(2**63) <= value < 2**64:
        return None
    return value - 2**64 if value >= 2**63 else value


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
        count = port.get("PortControllerNPDOs", len(values))
        if type(count) is not int or count <= 0:
            return []
        count = min(7, count)
        for value in values[: max(0, count)]:
            raw = unsigned32(value if isinstance(value, int | float) else None)
            pdos.append(raw if raw else None)
    if any(pdo is not None for pdo in pdos):
        return pdos
    count = port.get("PortControllerSrcPdoCount")
    if "PortControllerSrcPdoCount" in port and (type(count) is not int or count <= 0):
        return []
    count = min(7, count or 0)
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
    conflicts: set[tuple[int, int]] = set()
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
        key = (port_type, port_number)
        if key in conflicts:
            continue
        if key in result and result[key] != info:
            conflicts.add(key)
            del result[key]
        else:
            result[key] = info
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
                observed_connected=reported_bool(item.get("ConnectionActive")),
                transports_reported=isinstance(item.get("TransportsActive"), list)
                and all(isinstance(value, str) and value.strip() for value in item["TransportsActive"]),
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
    external_connected = reported_bool(battery.get("ExternalConnected"))
    charging = reported_bool(battery.get("IsCharging"))

    system_voltage_mv = signed_u64_number(telemetry.get("SystemVoltageIn"))
    system_current_ma = signed_u64_number(telemetry.get("SystemCurrentIn"))
    system_power_mw = signed_u64_number(telemetry.get("SystemPowerIn"))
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
        fed_connected = isinstance(fed, dict) and reported_bool(fed.get("FedExternalConnected")) is True
        valid_contract = selected is not None and any(value is not None for value in (voltage_v, current_a, power_w))
        connected = bool(
            hpm_port.connected
            if hpm_port is not None
            else external_connected is not False and (fed_connected or valid_contract)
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
            observed_connected=(hpm_port.observed_connected if hpm_port is not None else True if connected else None),
            transports_reported=hpm_port.transports_reported if hpm_port is not None else False,
            data_link_speed_bps=(
                link_speed_by_port.get(cable_key)
                if direct_usb_active and cable_key is not None
                else None
            ),
            device_info=device_by_port.get(cable_key) if direct_usb_active and cable_key is not None else None,
        )
        if fed_connected:
            fed_active_indices.append(len(ports))
        if valid_contract:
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
    return value if value is not None and 100 < value < 2**53 and int(value) == value else None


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
    external_connected = reported_bool(battery.get("ExternalConnected"))
    is_charging = normalized_charging_flag(
        reported_bool(battery.get("IsCharging")),
        external_connected,
        power_mw=power_mw,
    )
    time_remaining = dict_number(battery, "TimeRemaining")
    if time_remaining is None and is_charging is not None:
        time_remaining = dict_number(battery, "AvgTimeToFull" if is_charging else "AvgTimeToEmpty")
    if time_remaining is not None and (not 0 <= time_remaining < 65535 or not time_remaining.is_integer()):
        time_remaining = None
    cycles = dict_number(battery, "CycleCount")
    raw_max_capacity = usable_battery_capacity(raw_max_capacity)
    return BatteryStats(
        power_mw=power_mw,
        temperature_c=battery_temperature_from_item(battery),
        charge_pct=battery_charge_percentage(battery),
        health_pct=health_pct,
        cycle_count=int(cycles) if cycles is not None and 0 <= cycles < 2**53 and int(cycles) == cycles else None,
        time_remaining_min=int(time_remaining) if time_remaining is not None else None,
        charging=is_charging,
        external_connected=external_connected,
        design_capacity=int(design_capacity) if design_capacity is not None else None,
        max_capacity=int(max_capacity) if max_capacity is not None else None,
        raw_max_capacity=int(raw_max_capacity) if raw_max_capacity is not None else None,
    )
