"""Read-only AppleSMC and IOHID temperature transports and verified sensor maps."""

from __future__ import annotations

import ctypes
import math
import platform
import struct
import subprocess
import threading
from dataclasses import dataclass

from .asmond_models import HIDTemperatureSample
from .asmond_ports import battery_temperature_from_hid_readings
from .asmond_powermetrics import average


IOKIT_PATH = "/System/Library/Frameworks/IOKit.framework/IOKit"
LIBSYSTEM_PATH = "/usr/lib/libSystem.B.dylib"
SYSCTL_PATH = "/usr/sbin/sysctl"

KERN_SUCCESS = 0
SMC_SELECTOR = 2
SMC_READ_BYTES = 5
SMC_READ_KEY_INFO = 9
SMC_KEY_NOT_FOUND = 0x84

# Verified on the base Apple M4 (4 P + 6 E cores). The CPU keys were matched
# against the ten per-core readings shown by Macs Fan Control and checked under
# CPU load. Macs Fan Control's corresponding display labels are one-based and
# group-local. Asmond instead uses the global CPU identifiers exposed by
# powermetrics on this topology: E0-E5 followed by P6-P9. The legacy GPU set
# below is retained for other M4 chassis; the exact Mac16,12 comparison group
# supersedes it on that model. Other SoCs need their own groups. GPU and
# auxiliary sensors need no CPU/core mapping.
M4_BASE_CPU_KEYS = (
    "Te05",
    "Te09",
    "Te0H",
    "Te0S",
    "Te0U",
    "Te0X",
    "Tp01",
    "Tp05",
    "Tp09",
    "Tp0D",
)
M4_BASE_CPU_LABELS = (
    "E0",
    "E1",
    "E2",
    "E3",
    "E4",
    "E5",
    "P6",
    "P7",
    "P8",
    "P9",
)
M4_BASE_GPU_KEYS = (
    "Tg0G",
    "Tg0H",
    "Tg0K",
    "Tg0L",
    "Tg0d",
    "Tg0e",
    "Tg0j",
    "Tg0k",
)
M4_BASE_AUX_KEYS = {
    "airport_proximity_c": "TW0P",
    "power_supply_proximity_c": "TPSP",
    "trackpad_c": "Ts0P",
    "trackpad_actuator_c": "Ts1P",
}

# Mac16,12 / base M4: five distinct named GPU clusters, not a mean of
# base/adjusted aliases. Each base must remain live across its group read.
M4_MAC16_12_GPU_KEYS = ("Tg0H", "Tg0L", "Tg0Y", "Tg0e", "Tg0k")
M4_MAC16_12_GPU_BASE_KEYS = ("Tg0G", "Tg0K", "Tg0X", "Tg0d", "Tg0j")
M4_MAC16_12_PMU_KEYS = tuple(f"TPD{index}" for index in range(8))
M4_MAC16_12_AUX_KEYS = {**M4_BASE_AUX_KEYS, "power_supply_proximity_c": "TPMP"}

# Exact Mac14,5 / 8P+4E group matched to MFC 1.5.23 during a controlled
# CPU load and rechecked against a separate mixed-workload capture. The first
# four readings are the named efficiency sensors, followed by eight performance
# sensors. Their names do not establish global powermetrics CPU identifiers.
# Base aliases must be valid before and after the group read: adjusted keys
# can otherwise return fixed positive offsets when their base reports zero.
M2_MAX_MAC14_5_CPU_KEYS = (
    "Tp05", "Tp0b", "Tp0D", "Tp0j",
    "Tp01", "Tp09", "Tp0X", "Tp0f", "Tp1B", "Tp1J", "Tp1h", "Tp1p",
)
M2_MAX_MAC14_5_CPU_BASE_KEYS = (
    "Tp04", "Tp0a", "Tp0C", "Tp0i",
    "Tp00", "Tp08", "Tp0W", "Tp0e", "Tp1A", "Tp1I", "Tp1g", "Tp1o",
)

# Five named GPU clusters matched across a time-aligned Mac14,5 comparison.
# Other Tg keys are not proven members of this average.
M2_MAX_MAC14_5_GPU_KEYS = ("Tg0f", "Tg0j", "Tg1h", "Tg1l", "Tg2f")

# Model-specific comparisons confirm these auxiliaries, including TPMP for
# supply proximity. Do not extend to another chassis by key-name similarity.
M2_MAX_MAC14_5_AUX_KEYS = {
    "airport_proximity_c": "TW0P",
    "power_supply_proximity_c": "TPMP",
    "trackpad_c": "Ts0P",
    "trackpad_actuator_c": "Ts1P",
}

# Macmini8,1 with i5-8500B: four simultaneous Macs Fan Control comparisons
# matched every TC1C..TC6C reading, their mean, TCGC and these auxiliaries.
# MFC's 1-based sensor names do not establish powermetrics CPU IDs, so retain
# no per-core hotspot label. TC7C/TC8C are absent-core sentinels on this CPU.
INTEL_MINI_CPU_KEYS = ("TC1C", "TC2C", "TC3C", "TC4C", "TC5C", "TC6C")
INTEL_MINI_AUX_KEYS = {
    "gpu_die_c": "TCGC",
    "cpu_peci_c": "TCXC",
    "cpu_proximity_c": "TC0P",
    "airport_proximity_c": "TW0P",
    "memory_proximity_c": "TM0P",
    "pch_die_c": "TPCD",
}

# Observed on the user's M2 Max 8P+4E. These are comparison readings only,
# including zero/offset/sentinel-like values. Their hardware assignment is
# unverified; do not use them in CPU/GPU summaries, alerts or the hotspot.
# Independently mapped keys are omitted from the unassigned raw result.
M2_MAX_RAW_TEMPERATURE_KEYS = (
    "TCMb", "TCMz", "TPSP", "TW0P", "Te04", "Te05", "Te06", "Tg0W",
    "Tg0X", "Tg0e", "Tg0f", "Tg0i", "Tg0j", "Tg1g", "Tg1h", "Tg1k",
    "Tg1l", "Tg2W", "Tg2X", "Tg2e", "Tg2f", "Tg3Y", "Tg3Z", "Tp00",
    "Tp01", "Tp02", "Tp04", "Tp05", "Tp06", "Tp08", "Tp09", "Tp0A",
    "Tp0C", "Tp0D", "Tp0E", "Tp0W", "Tp0X", "Tp0Y", "Tp0a", "Tp0b",
    "Tp0c", "Tp0e", "Tp0f", "Tp0g", "Tp0i", "Tp0j", "Tp0k", "Tp16",
    "Tp17", "Tp18", "Tp1A", "Tp1B", "Tp1C", "Tp1E", "Tp1F", "Tp1G",
    "Tp1I", "Tp1J", "Tp1K", "Tp1M", "Tp1N", "Tp1O", "Tp1g", "Tp1h",
    "Tp1i", "Tp1k", "Tp1l", "Tp1m", "Tp1o", "Tp1p", "Tp1q", "Tp1s",
    "Tp1t", "Tp1u", "Tp2G", "Tp2H", "Tp2I", "Ts0P", "Ts1P",
)


@dataclass(frozen=True)
class TemperatureKeyGroups:
    cpu: tuple[str, ...] = ()
    cpu_labels: tuple[str, ...] = ()
    gpu: tuple[str, ...] = ()
    auxiliary: tuple[tuple[str, str], ...] = ()
    cpu_base: tuple[str, ...] = ()
    gpu_base: tuple[str, ...] = ()
    pmu: tuple[str, ...] = ()


@dataclass(frozen=True)
class SMCTemperatureSample:
    cpu_avg_c: float | None = None
    cpu_max_c: float | None = None
    gpu_avg_c: float | None = None
    gpu_max_c: float | None = None
    airport_proximity_c: float | None = None
    power_supply_proximity_c: float | None = None
    trackpad_c: float | None = None
    trackpad_actuator_c: float | None = None
    cpu_max_label: str | None = None
    fan_rpms: tuple[tuple[str, float], ...] = ()
    raw_temperatures_c: tuple[tuple[str, float], ...] = ()
    gpu_die_c: float | None = None
    cpu_peci_c: float | None = None
    cpu_proximity_c: float | None = None
    memory_proximity_c: float | None = None
    pch_die_c: float | None = None
    pmu_avg_c: float | None = None
    pmu_max_c: float | None = None
    pmu_keys: tuple[str, ...] = ()


def temperature_key_groups(
    brand: str, performance_cores: int, efficiency_cores: int, *, model: str = "",
) -> TemperatureKeyGroups:
    if brand.strip() == "Apple M4" and (performance_cores, efficiency_cores) == (4, 6):
        if model.strip() == "Mac16,12":
            return TemperatureKeyGroups(
                cpu=M4_BASE_CPU_KEYS,
                cpu_labels=M4_BASE_CPU_LABELS,
                gpu=M4_MAC16_12_GPU_KEYS,
                gpu_base=M4_MAC16_12_GPU_BASE_KEYS,
                pmu=M4_MAC16_12_PMU_KEYS,
                auxiliary=tuple(M4_MAC16_12_AUX_KEYS.items()),
            )
        return TemperatureKeyGroups(
            cpu=M4_BASE_CPU_KEYS,
            cpu_labels=M4_BASE_CPU_LABELS,
            gpu=M4_BASE_GPU_KEYS,
            auxiliary=tuple(M4_BASE_AUX_KEYS.items()),
        )
    if brand.strip() == "Apple M2 Max" and (performance_cores, efficiency_cores) == (8, 4) and model.strip() == "Mac14,5":
        return TemperatureKeyGroups(
            cpu=M2_MAX_MAC14_5_CPU_KEYS,
            cpu_base=M2_MAX_MAC14_5_CPU_BASE_KEYS,
            gpu=M2_MAX_MAC14_5_GPU_KEYS,
            auxiliary=tuple(M2_MAX_MAC14_5_AUX_KEYS.items()),
        )
    if model.strip() == "Macmini8,1" and brand.strip().startswith("Intel") and "i5-8500B" in brand:
        return TemperatureKeyGroups(cpu=INTEL_MINI_CPU_KEYS, auxiliary=tuple(INTEL_MINI_AUX_KEYS.items()))
    return TemperatureKeyGroups()


def valid_temperature(value: float | None) -> bool:
    return value is not None and math.isfinite(value) and 0.0 < value < 150.0


def summarize_temperatures(values: list[float | None], expected_count: int) -> tuple[float | None, float | None]:
    if expected_count <= 0:
        return None, None
    valid = [value for value in values if valid_temperature(value)]
    if len(valid) != expected_count:
        return None, None
    return sum(valid) / len(valid), max(valid)


class _SMCVersion(ctypes.Structure):
    _fields_ = [
        ("major", ctypes.c_ubyte),
        ("minor", ctypes.c_ubyte),
        ("build", ctypes.c_ubyte),
        ("reserved", ctypes.c_ubyte),
        ("release", ctypes.c_ushort),
    ]


class _SMCLimitData(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_ushort),
        ("length", ctypes.c_ushort),
        ("cpu_limit", ctypes.c_uint32),
        ("gpu_limit", ctypes.c_uint32),
        ("memory_limit", ctypes.c_uint32),
    ]


class _SMCKeyInfo(ctypes.Structure):
    _fields_ = [
        ("data_size", ctypes.c_uint32),
        ("data_type", ctypes.c_uint32),
        ("data_attributes", ctypes.c_ubyte),
    ]


class _SMCKeyData(ctypes.Structure):
    _fields_ = [
        ("key", ctypes.c_uint32),
        ("version", _SMCVersion),
        ("limit_data", _SMCLimitData),
        ("key_info", _SMCKeyInfo),
        ("result", ctypes.c_ubyte),
        ("status", ctypes.c_ubyte),
        ("data8", ctypes.c_ubyte),
        ("data32", ctypes.c_uint32),
        ("bytes", ctypes.c_ubyte * 32),
    ]


def _sysctl_text(name: str) -> str:
    try:
        proc = subprocess.run(
            [SYSCTL_PATH, "-n", name],
            check=False,
            capture_output=True,
            timeout=1.0,
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C"},
        )
    except Exception:
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", "ignore").strip()


def _sysctl_int(name: str) -> int:
    try:
        return int(_sysctl_text(name))
    except ValueError:
        return 0


class AppleSMCTemperatureReader:
    """Read verified temperatures, actual fans and isolated comparison keys.

    This class exposes no write operation. Unsupported temperature maps and
    incomplete groups never produce a guessed CPU/GPU temperature. M2 Max raw
    comparison values are returned separately and carry no hardware labels.
    """

    def __init__(
        self,
        brand: str | None = None,
        performance_cores: int | None = None,
        efficiency_cores: int | None = None,
        *,
        model: str | None = None,
    ) -> None:
        self.available = False
        self.connection = ctypes.c_uint32(0)
        self._key_info: dict[int, tuple[int, int]] = {}
        self._lock = threading.Lock()
        self.groups = TemperatureKeyGroups()
        self.read_fans = False
        self.raw_temperature_keys: tuple[str, ...] = ()
        if platform.system() != "Darwin":
            return
        brand = brand if brand is not None else _sysctl_text("machdep.cpu.brand_string")
        performance_cores = performance_cores if performance_cores is not None else _sysctl_int("hw.perflevel0.logicalcpu")
        efficiency_cores = efficiency_cores if efficiency_cores is not None else _sysctl_int("hw.perflevel1.logicalcpu")
        if model is None and (brand.strip() in {"Apple M4", "Apple M2 Max"} or brand.strip().startswith("Intel")):
            model = _sysctl_text("hw.model")
        self.groups = temperature_key_groups(brand, performance_cores, efficiency_cores, model=model or "")
        # The fan protocol uses a directly reported count and F#Ac actual RPM.
        # Also verified on native Intel MacBookPro14,3. A missing AppleSMC
        # client/count leaves the existing powermetrics scalar as fallback.
        self.read_fans = brand.strip().startswith("Apple ") or platform.machine().lower() in {"x86_64", "amd64"}
        if brand.strip() == "Apple M2 Max" and (performance_cores, efficiency_cores) == (8, 4):
            self.raw_temperature_keys = M2_MAX_RAW_TEMPERATURE_KEYS
        if not self.groups.cpu and not self.groups.gpu and not self.read_fans:
            return
        if ctypes.sizeof(_SMCKeyData) != 80:
            return
        try:
            self.iokit = ctypes.CDLL(IOKIT_PATH)
            self.libsystem = ctypes.CDLL(LIBSYSTEM_PATH)
            self._bind()
            self._open()
            self.available = bool(self.connection.value)
        except Exception:
            self.close()

    def _bind(self) -> None:
        self.iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
        self.iokit.IOServiceMatching.restype = ctypes.c_void_p
        self.iokit.IOServiceGetMatchingServices.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self.iokit.IOServiceGetMatchingServices.restype = ctypes.c_int
        self.iokit.IOIteratorNext.argtypes = [ctypes.c_uint32]
        self.iokit.IOIteratorNext.restype = ctypes.c_uint32
        self.iokit.IOObjectRelease.argtypes = [ctypes.c_uint32]
        self.iokit.IOObjectRelease.restype = ctypes.c_int
        self.iokit.IOServiceOpen.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self.iokit.IOServiceOpen.restype = ctypes.c_int
        self.iokit.IOServiceClose.argtypes = [ctypes.c_uint32]
        self.iokit.IOServiceClose.restype = ctypes.c_int
        self.iokit.IOConnectCallStructMethod.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        self.iokit.IOConnectCallStructMethod.restype = ctypes.c_int

    def _open(self) -> None:
        iterator = ctypes.c_uint32(0)
        matching = self.iokit.IOServiceMatching(b"AppleSMC")
        if not matching:
            return
        if self.iokit.IOServiceGetMatchingServices(0, matching, ctypes.byref(iterator)) != KERN_SUCCESS:
            return
        device = self.iokit.IOIteratorNext(iterator)
        self.iokit.IOObjectRelease(iterator)
        if not device:
            return
        try:
            task = ctypes.c_uint32.in_dll(self.libsystem, "mach_task_self_").value
            result = self.iokit.IOServiceOpen(device, task, 0, ctypes.byref(self.connection))
            if result != KERN_SUCCESS:
                self.connection = ctypes.c_uint32(0)
        finally:
            self.iokit.IOObjectRelease(device)

    def close(self) -> None:
        connection = getattr(self, "connection", ctypes.c_uint32(0))
        iokit = getattr(self, "iokit", None)
        if connection.value and iokit is not None:
            try:
                iokit.IOServiceClose(connection)
            except Exception:
                pass
        self.connection = ctypes.c_uint32(0)
        self.available = False

    def _call(self, input_data: _SMCKeyData) -> tuple[int, _SMCKeyData]:
        output_data = _SMCKeyData()
        output_size = ctypes.c_size_t(ctypes.sizeof(output_data))
        result = self.iokit.IOConnectCallStructMethod(
            self.connection,
            SMC_SELECTOR,
            ctypes.byref(input_data),
            ctypes.sizeof(input_data),
            ctypes.byref(output_data),
            ctypes.byref(output_size),
        )
        if result == KERN_SUCCESS and output_size.value != ctypes.sizeof(output_data):
            return -1, output_data
        return result, output_data

    def _read_value(self, key: str) -> float | None:
        if len(key.encode("ascii", "strict")) != 4:
            return None
        key_code = int.from_bytes(key.encode("ascii"), "big")
        key_info = self._key_info.get(key_code)
        if key_info is None:
            input_data = _SMCKeyData()
            input_data.key = key_code
            input_data.data8 = SMC_READ_KEY_INFO
            result, output_data = self._call(input_data)
            if result != KERN_SUCCESS or output_data.result in {SMC_KEY_NOT_FOUND} or output_data.result != 0:
                return None
            data_size = int(output_data.key_info.data_size)
            data_type = int(output_data.key_info.data_type)
            if not (0 < data_size <= 32) or data_type == 0:
                return None
            key_info = (data_size, data_type)

        data_size, data_type = key_info
        input_data = _SMCKeyData()
        input_data.key = key_code
        input_data.key_info.data_size = data_size
        input_data.data8 = SMC_READ_BYTES
        result, output_data = self._call(input_data)
        if result != KERN_SUCCESS or output_data.result != 0:
            self._key_info.pop(key_code, None)
            return None
        self._key_info[key_code] = key_info
        raw = bytes(output_data.bytes[:data_size])
        type_name = data_type.to_bytes(4, "big").decode("ascii", "ignore")
        if type_name == "flt " and len(raw) == 4:
            return float(struct.unpack("<f", raw[:4])[0])
        if type_name == "sp78" and len(raw) == 2:
            return float(int.from_bytes(raw[:2], "big", signed=True) / 256.0)
        if type_name == "fpe2" and len(raw) == 2:
            return float(int.from_bytes(raw, "big") / 4.0)
        if (type_name, len(raw)) in {("ui8 ", 1), ("ui16", 2), ("ui32", 4)}:
            return float(int.from_bytes(raw, "big"))
        return None

    def _read_fans(self) -> tuple[tuple[str, float], ...]:
        if not getattr(self, "read_fans", False):
            return ()
        count = self._read_value("FNum")
        # Bound the native fan protocol, never use a target/min/max as RPM.
        if count is None or not math.isfinite(count) or int(count) != count or not 0 <= count <= 16:
            return ()
        readings = []
        for index in range(int(count)):
            key = f"F{index:X}Ac"
            try:
                rpm = self._read_value(key)
            except Exception:
                continue
            if rpm is not None and math.isfinite(rpm) and rpm >= 0:
                readings.append((key, rpm))
        return tuple(readings)

    def _read_temperature_group(self, keys: tuple[str, ...], bases: tuple[str, ...] = ()) -> list[float | None]:
        if bases and len(bases) != len(keys):
            return []
        try:
            before = [self._read_value(key) for key in bases]
            if not all(valid_temperature(value) for value in before):
                return []
            values = [self._read_value(key) for key in keys]
            after = [self._read_value(key) for key in bases]
        except Exception:
            # A failed group cannot erase independently readable sensors.
            return []
        return values if all(valid_temperature(value) for value in after) else []

    def read(self) -> SMCTemperatureSample:
        # Preserve the expected PMU identity even on a failed connection/read;
        # it must not silently turn into the broader HID PMU/PMU2 average.
        unavailable = SMCTemperatureSample(pmu_keys=self.groups.pmu)
        if not self.available:
            return unavailable
        with self._lock:
            try:
                cpu_values = self._read_temperature_group(self.groups.cpu, self.groups.cpu_base)
                gpu_values = self._read_temperature_group(self.groups.gpu, self.groups.gpu_base)
                pmu_values = self._read_temperature_group(self.groups.pmu)
                auxiliary = {name: self._read_value(key) for name, key in self.groups.auxiliary}
            except Exception:
                return unavailable
            try:
                fans = self._read_fans()
            except Exception:
                fans = ()
            raw_temperatures = []
            mapped_keys = set(self.groups.cpu + self.groups.cpu_base + self.groups.gpu + self.groups.gpu_base + self.groups.pmu) | {key for _name, key in self.groups.auxiliary}
            for key in getattr(self, "raw_temperature_keys", ()):
                if key in mapped_keys:
                    continue
                try:
                    value = self._read_value(key)
                except Exception:
                    continue
                if value is not None and math.isfinite(value):
                    raw_temperatures.append((key, value))
        cpu_avg, cpu_max = summarize_temperatures(cpu_values, len(self.groups.cpu))
        gpu_avg, gpu_max = summarize_temperatures(gpu_values, len(self.groups.gpu))
        pmu_avg, pmu_max = summarize_temperatures(pmu_values, len(self.groups.pmu))
        cpu_max_label = None
        if cpu_max is not None and len(self.groups.cpu_labels) == len(cpu_values):
            cpu_max_label = self.groups.cpu_labels[cpu_values.index(cpu_max)]
        return SMCTemperatureSample(
            cpu_avg_c=cpu_avg,
            cpu_max_c=cpu_max,
            gpu_avg_c=gpu_avg,
            gpu_max_c=gpu_max,
            pmu_avg_c=pmu_avg,
            pmu_max_c=pmu_max,
            pmu_keys=self.groups.pmu,
            cpu_max_label=cpu_max_label,
            fan_rpms=fans,
            raw_temperatures_c=tuple(raw_temperatures),
            **{
                name: value if valid_temperature(value) else None
                for name, value in auxiliary.items()
            },
        )


IOHID_TEMP_TYPE = 15
IOHID_TEMP_FIELD = IOHID_TEMP_TYPE << 16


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
        self.cf.CFGetTypeID.argtypes = [c_void_p]
        self.cf.CFGetTypeID.restype = ctypes.c_ulong
        self.cf.CFStringGetTypeID.argtypes = []
        self.cf.CFStringGetTypeID.restype = ctypes.c_ulong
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
            if self.cf.CFGetTypeID(name_ref) != self.cf.CFStringGetTypeID():
                return ""
            buf = ctypes.create_string_buffer(256)
            if self.cf.CFStringGetCString(name_ref, buf, len(buf), 0x08000100):
                return buf.value.decode("utf-8", "ignore")
            return ""
        finally:
            self.cf.CFRelease(name_ref)
