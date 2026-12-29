from __future__ import annotations

import math
from collections import Counter
import re
from typing import Any, Iterable

from .asmond_models import CoreMetric, MetricSample, thermal_pressure_state


INVALID_SAMPLE_WARNING = "powermetrics marked the sample invalid"
POWER_FALLBACK_EXCLUDES = (
    "target",
    "temperature",
    "thermal",
    "threshold",
    "limit",
    "cap",
    "state",
    "mode",
    "level",
    "index",
    "count",
    "ratio",
    "residency",
    "idle",
    "active",
)
SOC_POWER_FALLBACK_EXCLUDES = (
    *POWER_FALLBACK_EXCLUDES,
    "battery",
    "cpu",
    "gpu",
    "igpu",
    "ane",
    "neural",
    "media",
    "decoder",
    "encoder",
    "video",
    "dram",
)
USAGE_FALLBACK_EXCLUDES = (
    "frequency",
    "freq",
    "count",
    "per s",
    "samples",
    "ticks",
    "time",
)

def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def normalize_key(path: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", path.lower()).strip()


def flatten(obj: Any, prefix: str = "") -> Iterable[tuple[str, Any]]:
    if isinstance(obj, dict):
        for key, value in obj.items():
            next_prefix = f"{prefix}.{key}" if prefix else str(key)
            yield from flatten(value, next_prefix)
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            next_prefix = f"{prefix}[{index}]"
            yield from flatten(value, next_prefix)
    else:
        yield prefix, obj


def numeric_token(value: Any) -> tuple[float | None, str | None]:
    """Accept a complete numeric token, preserving case for SI energy prefixes."""
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None, None
    if isinstance(value, str):
        match = re.fullmatch(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([a-zA-Zµμ%/]*)\s*", value)
        if not match:
            return None, None
        value, unit = match[1], match[2] or None
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        unit = None
    else:
        return None, None
    try:
        number = float(value)
    except OverflowError:
        return None, None
    return (number, unit) if math.isfinite(number) else (None, None)


def parse_value(value: Any) -> tuple[float | None, str | None]:
    number, unit = numeric_token(value)
    return number, unit.lower().replace("µ", "u").replace("μ", "u") if unit else None


def truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return math.isfinite(float(value)) and float(value) != 0.0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "active", "invalid"}
    return False


def without_invalid_blocks(obj: Any) -> tuple[Any | None, int]:
    """Remove plist mappings explicitly marked invalid by powermetrics."""
    if isinstance(obj, dict):
        if truthy_flag(obj.get("invalid")):
            return None, 1
        cleaned: dict[str, Any] = {}
        invalid_count = 0
        for key, value in obj.items():
            if key == "invalid":
                continue
            next_value, next_count = without_invalid_blocks(value)
            invalid_count += next_count
            if next_value is not None:
                cleaned[key] = next_value
        return cleaned, invalid_count
    if isinstance(obj, list):
        cleaned_list: list[Any] = []
        invalid_count = 0
        for value in obj:
            next_value, next_count = without_invalid_blocks(value)
            invalid_count += next_count
            if next_value is not None:
                cleaned_list.append(next_value)
        return cleaned_list, invalid_count
    return obj, 0


def as_mw(path: str, value: Any) -> float | None:
    number, unit = parse_value(value)
    if number is None:
        return None
    if number < 0:
        return None
    key = normalize_key(path)
    raw_key = path.lower()
    if unit is not None:
        factor = {"w": 1000.0, "mw": 1.0, "uw": 0.001}.get(unit)
        if factor is None:
            return None
    elif " watts" in key or re.search(r"(?:^|[._\s-])w$", raw_key):
        factor = 1000.0
    elif re.search(r"(?:^|[._\s-])uw$", raw_key):
        factor = 0.001
    else:
        # Native plist *_power fields, including combined_power, are mW.
        factor = 1.0
    result = number * factor
    return result if math.isfinite(result) else None


def as_pct(value: Any) -> float | None:
    number, unit = parse_value(value)
    if number is None:
        return None
    if number < 0:
        return None
    if unit not in (None, "%") or number > 100:
        return None
    if unit == "%" or number > 1.0:
        return number
    return number * 100.0


def as_mhz(path: str, value: Any) -> float | None:
    number, unit = parse_value(value)
    if number is None:
        return None
    if number < 0:
        return None
    key = normalize_key(path)
    factors = {"ghz": 1000.0, "mhz": 1.0, "khz": 0.001, "hz": 0.000001}
    if unit is not None:
        factor = factors.get(unit)
        result = number * factor if factor is not None else None
        return result if result is not None and math.isfinite(result) else None
    field_unit = key.split()[-1] if key else ""
    if field_unit in factors:
        result = number * factors[field_unit]
        return result if math.isfinite(result) else None
    # Unqualified native frequency readings use MHz; magnitude is not a unit.
    return number


def apple_gpu_frequency_mhz(gpu: dict[str, Any]) -> float | None:
    # Apple's native DVFM/SW-state GPU plist reports MHz in `freq_hz`.
    # Text output confirms the unit. Other schemas keep literal Hz semantics.
    if "dvfm_states" not in gpu and "sw_requested_state" not in gpu:
        return as_mhz("freq_hz", gpu.get("freq_hz"))
    states = gpu.get("dvfm_states")
    if not isinstance(states, list) or not states or not isinstance(gpu.get("sw_requested_state"), list):
        return None
    frequencies = [as_mhz("freq_mhz", state.get("freq")) if isinstance(state, dict) else None for state in states]
    if any(value is None or value <= 0 for value in frequencies):
        return None
    frequency = as_mhz("freq_mhz", gpu.get("freq_hz"))
    # Reject a changed/inconsistent schema instead of guessing another scale.
    if frequency == 0 or frequency is not None and min(frequencies) <= frequency <= max(frequencies):
        return frequency
    return None


def as_temp_c(path: str, value: Any) -> float | None:
    if isinstance(value, str):
        value = value.replace("°", "")
    number, unit = parse_value(value)
    if number is None:
        return None
    key = normalize_key(path)
    field_unit = key.split()[-1] if key else ""
    if unit is None and field_unit in {"f", "fahrenheit", "k", "kelvin", "mk", "mc", "c", "celsius"}:
        unit = field_unit
    if unit in {"f", "fahrenheit"}:
        number = (number - 32.0) * 5.0 / 9.0
    elif unit in {"k", "kelvin"}:
        number = number - 273.15
    elif unit == "mk":
        number = number / 1000.0 - 273.15
    elif unit == "mc" or (unit is None and "millidegree" in key):
        number = number / 1000.0
    elif unit not in {None, "c", "celsius"}:
        return None
    if -20.0 <= number <= 140.0:
        return number
    return None


def throttle_state(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "yes", "active"}:
            return True
        if text in {"false", "no", "inactive"}:
            return False
        try:
            value = float(text)
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    try:
        valid = math.isfinite(value) and value >= 0
    except OverflowError:
        return None
    if not valid:
        return None
    return value > 0


def find_best(
    flat: list[tuple[str, Any]],
    include: tuple[str, ...],
    *,
    any_of: tuple[str, ...] = (),
    exclude: tuple[str, ...] = (),
    converter=parse_value,
) -> float | None:
    best_score = -1
    best_value: float | None = None
    for path, value in flat:
        key = normalize_key(path)
        if converter is as_pct and "active" in include and "active" not in key.split():
            continue
        if any(part not in key for part in include):
            continue
        if any_of and not any(part in key for part in any_of):
            continue
        if any(part in key for part in exclude):
            continue
        converted = converter(path, value) if converter in {as_mw, as_mhz, as_temp_c} else converter(value)
        if isinstance(converted, tuple):
            converted = converted[0]
        if converted is None:
            continue
        score = len(include) * 10
        score += sum(8 for part in any_of if part in key)
        score -= len(key) / 200.0
        if score > best_score:
            best_score = score
            best_value = float(converted)
    return best_value


def string_contains(flat: list[tuple[str, Any]], *needles: str) -> str | None:
    for path, value in flat:
        key = normalize_key(path)
        text = str(value).strip()
        haystack = f"{key} {text.lower()}"
        if all(needle in haystack for needle in needles) and text:
            return text
    return None


def dict_number(mapping: dict[str, Any], key: str) -> float | None:
    value = mapping.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float) and math.isfinite(float(value)):
        return float(value)
    return None


def idle_to_active_pct(value: Any) -> float | None:
    number, unit = parse_value(value)
    if unit is not None or number is None or not 0.0 <= number <= 1.0:
        return None
    return clamp((1.0 - number) * 100.0, 0.0, 100.0)


def average(values: Iterable[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return sum(present) / len(present)


def max_present(values: Iterable[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return max(present)


def bandwidth_label(name: str) -> str:
    key = normalize_key(name)
    if "cpu" in key:
        return "CPU"
    if "gpu" in key:
        return "GPU"
    if "ane" in key or "neural" in key:
        return "ANE"
    if any(word in key for word in ("media", "video", "decoder", "encoder")):
        return "Media"
    if "dram" in key:
        return "DRAM"
    if "dcs" in key:
        return "DCS"
    cleaned = re.sub(r"[^A-Za-z0-9]+", " ", name).strip()
    return (cleaned or "BW")[:10]


def bytes_per_s_to_gb_s(value: float | None) -> float | None:
    if value is None or value < 0:
        return None
    return value / 1_000_000_000.0


def bandwidth_counters_from_plist(obj: dict[str, Any]) -> dict[str, float]:
    counters = obj.get("bandwidth_counters")
    if not isinstance(counters, list):
        return {}
    values: dict[str, float] = {}
    for item in counters:
        if not isinstance(item, dict):
            continue
        if truthy_flag(item.get("invalid")):
            continue
        raw_name = item.get("name")
        raw_value = item.get("value")
        if not isinstance(raw_name, str):
            continue
        value = dict_number(item, "value") if raw_value is not None else None
        gb_s = bytes_per_s_to_gb_s(value)
        if gb_s is None:
            continue
        label = bandwidth_label(raw_name)
        values[label] = values.get(label, 0.0) + gb_s
    return values


def temp_stats_from_flat(flat: list[tuple[str, Any]]) -> tuple[float | None, float | None]:
    temps: list[float] = []
    seen_paths: set[str] = set()
    include_words = {"temp", "temperature", "tdie"}
    exclude_words = (
        "pressure",
        "target",
        "limit",
        "threshold",
        "battery",
        "adapter",
        "charger",
        "virtual",
        "minimum",
        "maximum",
        "lifetime",
    )
    for path, value in flat:
        key = normalize_key(path)
        tokens = set(key.split())
        if not tokens.intersection(include_words):
            continue
        if any(word in key for word in exclude_words):
            continue
        temp = as_temp_c(path, value)
        sensor_path = re.sub(r"\s+(temperature|current value|value|temp)$", "", key)
        if temp is not None and sensor_path not in seen_paths:
            seen_paths.add(sensor_path)
            temps.append(temp)
    if not temps:
        return None, None
    return average(temps), max(temps)


def first_non_none(*values: float | None) -> float | None:
    for value in values:
        if value is not None:
            return value
    return None


def any_present(*values: Any) -> bool:
    return any(value is not None for value in values)


def energy_counter_to_mw(value: Any, interval_s: float) -> float | None:
    # Only the qualified unitless Apple schema defaults to mJ. An explicit
    # but unrecognised suffix must never silently become millijoules.
    number, unit = numeric_token(value)
    factors = {None: 1.0, "mJ": 1.0, "J": 1000.0, "kJ": 1000000.0, "MJ": 1000000000.0,
               "uJ": 0.001, "µJ": 0.001, "μJ": 0.001, "nJ": 0.000001,
               "mj": 1.0, "j": 1000.0, "kj": 1000000.0, "uj": 0.001, "µj": 0.001, "μj": 0.001, "nj": 0.000001}
    if number is None or not math.isfinite(number) or number < 0 or unit not in factors or not math.isfinite(interval_s) or interval_s <= 0:
        return None
    power = number * factors[unit] / interval_s
    return power if math.isfinite(power) else None


def power_value_to_mw(value: Any) -> float | None:
    # processor.combined_power in the captured Apple plist schema is mW,
    # consistent with its component *_power fields. Magnitude is not a unit.
    # Explicit unit strings use the same conversion as other power fields.
    return as_mw("processor.combined_power", value)


def watts_value_to_mw(value: Any) -> float | None:
    return as_mw("power watts", value)


def sample_duration_seconds(obj: dict[str, Any], requested_interval_s: float) -> float:
    elapsed_ns = dict_number(obj, "elapsed_ns")
    if elapsed_ns is None:
        elapsed_ns = find_best(list(flatten(obj)), ("elapsed ns",))
    if elapsed_ns is not None:
        elapsed_s = elapsed_ns / 1_000_000_000.0
        if math.isfinite(elapsed_s) and elapsed_s > 0:
            return elapsed_s
    return max(0.001, requested_interval_s)


def cluster_type(name: str) -> str | None:
    lower = name.lower()
    if lower.startswith("e") or "efficiency" in lower:
        return "e"
    if lower.startswith("p") or "performance" in lower:
        return "p"
    return None


def core_sort_key(core: CoreMetric) -> tuple[int, int, str]:
    match = re.match(r"([A-Z]+)(\d+)", core.label)
    if not match:
        return (9, 999, core.label)
    prefix, index = match.groups()
    group = {"P": 0, "E": 1, "S": 2}.get(prefix, 8)
    return (group, int(index), core.label)


def active_from_cluster(cluster: dict[str, Any]) -> float | None:
    direct = idle_to_active_pct(cluster.get("idle_ratio"))
    if direct is not None:
        return direct
    cpus = cluster.get("cpus")
    if isinstance(cpus, list):
        return average(idle_to_active_pct(cpu.get("idle_ratio")) for cpu in cpus if isinstance(cpu, dict))
    return None


def freq_from_cluster(cluster: dict[str, Any]) -> float | None:
    freq = as_mhz("freq_hz", cluster.get("freq_hz"))
    if freq is not None:
        return freq
    cpus = cluster.get("cpus")
    if isinstance(cpus, list):
        return max_present(as_mhz("freq_hz", cpu.get("freq_hz")) for cpu in cpus if isinstance(cpu, dict))
    return None


def intel_package_dict(processor: dict[str, Any]) -> dict[str, Any] | None:
    packages = processor.get("packages")
    if isinstance(packages, list):
        for package in packages:
            if isinstance(package, dict):
                return package
    return None


def has_intel_processor_fields(processor: dict[str, Any]) -> bool:
    if any(key in processor for key in ("package_watts", "cpu_watts", "igpu_watts", "dram_watts")):
        return True
    package = intel_package_dict(processor)
    if not isinstance(package, dict):
        return False
    return any(key in package for key in ("average_num_cores", "cores_active_ratio", "gpu_active_ratio", "gpu_freq_hz", "igpu_freq_hz"))


def intel_cpu_usage_from_package(package: dict[str, Any] | None) -> float | None:
    if not isinstance(package, dict):
        return None
    active = as_pct(package.get("cores_active_ratio"))
    if active is not None:
        return active
    average_cores = dict_number(package, "average_num_cores")
    cores = package.get("cores")
    if not isinstance(cores, list):
        cores = package.get("cpus")
    if average_cores is not None and isinstance(cores, list) and cores:
        return clamp(average_cores / len(cores) * 100.0, 0.0, 100.0)
    return None


def core_index(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 256 and int(value) == value:
        return int(value)
    return None


def unique_cores(cores: list[CoreMetric]) -> list[CoreMetric]:
    counts = Counter(core.label for core in cores)
    return [core for core in cores if counts[core.label] == 1]


def intel_core_metrics_from_package(package: dict[str, Any] | None) -> list[CoreMetric]:
    if not isinstance(package, dict):
        return []
    cpus = package.get("cores")
    key_name = "core"
    if not isinstance(cpus, list):
        cpus = package.get("cpus")
        key_name = "cpu"
    if not isinstance(cpus, list):
        return []
    cores: list[CoreMetric] = []
    for cpu in cpus:
        if not isinstance(cpu, dict):
            continue
        cpu_id = core_index(cpu.get(key_name, cpu.get("cpu", cpu.get("cpu_id"))))
        if cpu_id is None:
            continue
        active = first_non_none(
            as_pct(cpu.get("active_ratio")),
            idle_to_active_pct(cpu.get("idle_ratio")),
            idle_to_active_pct(cpu.get("c_state_ratio")),
        )
        freq = as_mhz("freq_hz", cpu.get("freq_hz"))
        logical_cpus = cpu.get("cpus")
        if freq is None and isinstance(logical_cpus, list):
            freq = max_present(as_mhz("freq_hz", logical.get("freq_hz")) for logical in logical_cpus if isinstance(logical, dict))
        cores.append(CoreMetric(label=f"C{cpu_id}", usage_pct=active, freq_mhz=freq))
    return unique_cores(cores)


def intel_core_usage_average(cores: list[CoreMetric]) -> float | None:
    return average(core.usage_pct for core in cores if core.label.startswith("C"))


def intel_integrated_gpu(obj: dict[str, Any], *, allow_unnamed_gpu: bool = True) -> dict[str, Any] | None:
    """Select one identifiable iGPU, never another GPU's first array entry.

    The old Air capture has one unnamed GPU block. Retain that documented
    legacy shape only when there is exactly one block and no vendor evidence
    contradicts Intel. Multiple unnamed/duplicate iGPUs remain ambiguous.
    """
    gpus = obj.get("GPU")
    if not isinstance(gpus, list):
        return None
    if any(not isinstance(gpu, dict) for gpu in gpus):
        return None
    entries = gpus
    intel = []
    unnamed = []
    for gpu in entries:
        names = [value.strip().casefold() for key in ("name", "vendor", "model")
                 if isinstance(value := gpu.get(key), str) and value.strip()]
        name = " ".join(names)
        vendor = gpu.get("vendor_id")
        # Intel's vendor alone is not proof of integration (e.g. Arc/eGPU).
        # IntelIG is the identity actually published in the Mini capture.
        identified = gpu.get("name", "").strip().casefold() == "intelig" if isinstance(gpu.get("name"), str) else False
        contradicts = any(other in name for other in ("amd", "radeon", "nvidia")) or (vendor is not None and vendor != 0x8086)
        if identified and not contradicts:
            intel.append(gpu)
        elif not name and vendor is None and set(gpu) <= {"freq_hz", "freq_mhz", "misc_counters", "GPU number", "p_states"}:
            unnamed.append(gpu)
    if len(intel) == 1:
        return intel[0]
    if allow_unnamed_gpu and len(entries) == 1 and len(unnamed) == 1:
        return unnamed[0]
    return None


def intel_gpu_usage_from_misc(obj: dict[str, Any], *, allow_unnamed_gpu: bool = True) -> float | None:
    gpu = intel_integrated_gpu(obj, allow_unnamed_gpu=allow_unnamed_gpu)
    counters = gpu.get("misc_counters") if gpu is not None else None
    if not isinstance(counters, dict):
        return None
    for name, value in counters.items():
        if "gpu busy" in normalize_key(str(name)):
            busy = as_pct(value)
            if busy is not None:
                return busy
    return None


def intel_gpu_freq_from_gpu_list(obj: dict[str, Any], *, allow_unnamed_gpu: bool = True) -> float | None:
    gpu = intel_integrated_gpu(obj, allow_unnamed_gpu=allow_unnamed_gpu)
    return first_non_none(
        as_mhz("freq_hz", gpu.get("freq_hz")),
        as_mhz("freq_mhz", gpu.get("freq_mhz")),
    ) if gpu is not None else None


def apply_intel_powermetrics(sample: MetricSample, obj: dict[str, Any], *, allow_unnamed_gpu: bool = True) -> None:
    if sample.telemetry_source != "intel":
        return
    sample.gpu_usage_pct = intel_gpu_usage_from_misc(obj, allow_unnamed_gpu=allow_unnamed_gpu)
    sample.gpu_freq_mhz = intel_gpu_freq_from_gpu_list(obj, allow_unnamed_gpu=allow_unnamed_gpu)
    processor = obj.get("processor")
    if not isinstance(processor, dict) or not has_intel_processor_fields(processor):
        return
    sample.soc_power_mw = first_non_none(watts_value_to_mw(processor.get("package_watts")), sample.soc_power_mw)
    sample.cpu_power_mw = first_non_none(watts_value_to_mw(processor.get("cpu_watts")), sample.cpu_power_mw)
    sample.gpu_power_mw = first_non_none(watts_value_to_mw(processor.get("igpu_watts")), sample.gpu_power_mw)
    # Verified Intel schema only. Do not mistake bandwidth or a stalled
    # Apple Silicon IOReport DRAM channel for a RAM power measurement.
    dram_power = watts_value_to_mw(processor.get("dram_watts"))
    sample.ram_power_mw = dram_power if dram_power is not None and dram_power > 0 else None
    sample.p_freq_mhz = first_non_none(as_mhz("freq_hz", processor.get("freq_hz")), sample.p_freq_mhz)

    package = intel_package_dict(processor)
    if isinstance(package, dict):
        if not sample.cores:
            sample.cores.extend(intel_core_metrics_from_package(package))
        rows = package.get("cores", package.get("cpus"))
        complete = (isinstance(rows, list) and len(rows) == len(sample.cores)
                    and all(core.usage_pct is not None for core in sample.cores))
        sample.cpu_usage_pct = first_non_none(
            intel_core_usage_average(sample.cores) if complete else None,
            intel_cpu_usage_from_package(package),
            sample.cpu_usage_pct,
        )
        if sample.cpu_usage_pct is not None and sample.cpu_usage_source is None:
            sample.cpu_usage_source = "powermetrics"
        sample.gpu_usage_pct = first_non_none(sample.gpu_usage_pct, as_pct(package.get("gpu_active_ratio")))
        sample.gpu_freq_mhz = first_non_none(
            sample.gpu_freq_mhz,
            as_mhz("gpu_freq_hz", package.get("gpu_freq_hz")),
            as_mhz("igpu_freq_hz", package.get("igpu_freq_hz")),
        )


def apply_structured_powermetrics(sample: MetricSample, obj: dict[str, Any], interval_s: float, *, allow_unnamed_gpu: bool = True) -> None:
    pressure = obj.get("thermal_pressure")
    if isinstance(pressure, str) and pressure.strip():
        sample.thermal_pressure = pressure.strip()

    smc = obj.get("smc")
    if isinstance(smc, dict):
        cpu_die = as_temp_c("cpu_die", smc.get("cpu_die"))
        sample.soc_temp_c = first_non_none(cpu_die, sample.soc_temp_c)
        sample.temp_max_c = first_non_none(cpu_die, sample.temp_max_c)
        fan_rpm, _ = parse_value(smc.get("fan"))
        if fan_rpm is not None and fan_rpm >= 0:
            sample.fan_rpm = fan_rpm

    apply_intel_powermetrics(sample, obj, allow_unnamed_gpu=allow_unnamed_gpu)
    processor = obj.get("processor")
    if isinstance(processor, dict):
        sample.cpu_power_mw = first_non_none(energy_counter_to_mw(processor.get("cpu_energy"), interval_s), sample.cpu_power_mw)
        sample.gpu_power_mw = first_non_none(energy_counter_to_mw(processor.get("gpu_energy"), interval_s), sample.gpu_power_mw)
        sample.ane_power_mw = first_non_none(energy_counter_to_mw(processor.get("ane_energy"), interval_s), sample.ane_power_mw)
        sample.soc_power_mw = first_non_none(power_value_to_mw(processor.get("combined_power")), sample.soc_power_mw)

        e_active: list[float | None] = []
        p_active: list[float | None] = []
        e_freqs: list[float | None] = []
        p_freqs: list[float | None] = []
        all_core_active: list[float | None] = []
        complete_cores = True
        clusters = processor.get("clusters")
        if isinstance(clusters, list):
            for cluster in clusters:
                if not isinstance(cluster, dict):
                    complete_cores = False
                    continue
                name = str(cluster.get("name", ""))
                active = active_from_cluster(cluster)
                freq = freq_from_cluster(cluster)
                kind = cluster_type(name)
                if kind == "e":
                    e_active.append(active)
                    e_freqs.append(freq)
                elif kind == "p":
                    p_active.append(active)
                    p_freqs.append(freq)

                cpus = cluster.get("cpus")
                if not isinstance(cpus, list) or not cpus:
                    complete_cores = False
                    continue
                for cpu in cpus:
                    if not isinstance(cpu, dict):
                        complete_cores = False
                        continue
                    core_active = idle_to_active_pct(cpu.get("idle_ratio"))
                    all_core_active.append(core_active)
                    if kind in {"e", "p"}:
                        cpu_id = core_index(cpu.get("cpu"))
                        if cpu_id is not None:
                            sample.cores.append(CoreMetric(
                                label=f"{kind.upper()}{cpu_id}",
                                usage_pct=core_active,
                                freq_mhz=as_mhz("freq_hz", cpu.get("freq_hz")),
                            ))

        sample.e_usage_pct = first_non_none(average(e_active), sample.e_usage_pct)
        sample.p_usage_pct = first_non_none(average(p_active), sample.p_usage_pct)
        sample.e_freq_mhz = first_non_none(max_present(e_freqs), sample.e_freq_mhz)
        sample.p_freq_mhz = first_non_none(max_present(p_freqs), sample.p_freq_mhz)
        if complete_cores and all(value is not None for value in all_core_active):
            sample.cpu_usage_pct = first_non_none(average(all_core_active), sample.cpu_usage_pct)
        sample.cores = unique_cores(sample.cores)
        sample.cores.sort(key=core_sort_key)

    gpu = obj.get("gpu")
    if isinstance(gpu, dict) and sample.telemetry_source != "intel":
        sample.gpu_usage_pct = first_non_none(idle_to_active_pct(gpu.get("idle_ratio")), sample.gpu_usage_pct)
        sample.gpu_freq_mhz = first_non_none(apple_gpu_frequency_mhz(gpu), sample.gpu_freq_mhz)

    thermal_sensors = obj.get("thermal_sensors")
    if isinstance(thermal_sensors, list):
        temps = []
        for sensor in thermal_sensors:
            if not isinstance(sensor, dict):
                continue
            name = str(sensor.get("name", ""))
            for key in ("temperature", "current_value", "value", "temp"):
                temp = as_temp_c(f"{name} {key}", sensor.get(key))
                if temp is not None:
                    temps.append(temp)
                    break
        sample.soc_temp_c = first_non_none(average(temps), sample.soc_temp_c)
        sample.temp_max_c = first_non_none(max_present(temps), sample.temp_max_c)


def sample_from_plist(obj: dict[str, Any], interval_s: float = 1.0) -> MetricSample:
    raw_flat = list(flatten(obj))
    cleaned_obj, invalid_count = without_invalid_blocks(obj)
    if cleaned_obj is None or not isinstance(cleaned_obj, dict):
        return MetricSample(raw_keys=len(raw_flat), warning=INVALID_SAMPLE_WARNING)
    # Invalid-block cleanup must not make a multi-GPU sample look like the
    # verified single, unnamed legacy Air GPU. Keep its original cardinality.
    raw_gpus = obj.get("GPU")
    allow_unnamed_gpu = isinstance(raw_gpus, list) and len(raw_gpus) == 1
    flat = list(flatten(cleaned_obj))
    sample = MetricSample(raw_keys=len(raw_flat))
    raw_processor = obj.get("processor")
    if (isinstance(raw_processor, dict) and has_intel_processor_fields(raw_processor)
            or intel_integrated_gpu(cleaned_obj, allow_unnamed_gpu=False) is not None):
        sample.telemetry_source = "intel"
    actual_interval_s = sample_duration_seconds(cleaned_obj, interval_s)
    apply_structured_powermetrics(sample, cleaned_obj, actual_interval_s, allow_unnamed_gpu=allow_unnamed_gpu)
    sample.memory_bandwidth_gbps = bandwidth_counters_from_plist(cleaned_obj)

    sample.cpu_power_mw = first_non_none(sample.cpu_power_mw, find_best(
        flat, ("cpu", "power"), exclude=(*POWER_FALLBACK_EXCLUDES, "battery"), converter=as_mw
    ))
    if sample.telemetry_source != "intel":
        sample.gpu_power_mw = first_non_none(sample.gpu_power_mw, find_best(
            flat, ("gpu", "power"), exclude=(*POWER_FALLBACK_EXCLUDES, "battery"), converter=as_mw
        ))
    sample.ane_power_mw = first_non_none(sample.ane_power_mw, find_best(
        flat,
        ("power",),
        any_of=("ane", "neural"),
        exclude=(*POWER_FALLBACK_EXCLUDES, "battery"),
        converter=as_mw,
    ))
    sample.media_power_mw = first_non_none(sample.media_power_mw, find_best(
        flat,
        ("power",),
        any_of=("media", "decoder", "encoder", "video"),
        exclude=(*POWER_FALLBACK_EXCLUDES, "battery"),
        converter=as_mw,
    ))
    sample.soc_power_mw = first_non_none(sample.soc_power_mw, find_best(
        flat,
        ("power",),
        any_of=("soc", "package", "combined", "total"),
        exclude=SOC_POWER_FALLBACK_EXCLUDES,
        converter=as_mw,
    ))
    sample.battery_power_mw = first_non_none(sample.battery_power_mw, find_best(
        flat, ("battery", "power"), exclude=(*POWER_FALLBACK_EXCLUDES, "accumulated"), converter=as_mw
    ))

    sample.p_usage_pct = first_non_none(sample.p_usage_pct, find_best(
        flat,
        ("active",),
        any_of=("p cluster", "performance"),
        exclude=USAGE_FALLBACK_EXCLUDES,
        converter=as_pct,
    ))
    sample.e_usage_pct = first_non_none(sample.e_usage_pct, find_best(
        flat,
        ("active",),
        any_of=("e cluster", "efficiency"),
        exclude=USAGE_FALLBACK_EXCLUDES,
        converter=as_pct,
    ))
    sample.cpu_usage_pct = first_non_none(sample.cpu_usage_pct, find_best(
        flat,
        ("cpu", "active"),
        any_of=("residency", "duty", "usage", "utilization"),
        exclude=USAGE_FALLBACK_EXCLUDES,
        converter=as_pct,
    ))
    if sample.telemetry_source != "intel":
        sample.gpu_usage_pct = first_non_none(sample.gpu_usage_pct, find_best(
            flat,
            ("gpu", "active"),
            any_of=("residency", "duty", "usage", "utilization"),
            exclude=USAGE_FALLBACK_EXCLUDES,
            converter=as_pct,
        ))
    sample.ane_usage_pct = first_non_none(sample.ane_usage_pct, find_best(
        flat,
        ("active",),
        any_of=("ane", "neural"),
        exclude=USAGE_FALLBACK_EXCLUDES,
        converter=as_pct,
    ))
    sample.media_usage_pct = first_non_none(sample.media_usage_pct, find_best(
        flat,
        ("active",),
        any_of=("media", "decoder", "encoder", "video"),
        exclude=USAGE_FALLBACK_EXCLUDES,
        converter=as_pct,
    ))
    sample.p_freq_mhz = first_non_none(sample.p_freq_mhz, find_best(
        flat,
        ("frequency",),
        any_of=("p cluster", "performance"),
        converter=as_mhz,
    ))
    sample.e_freq_mhz = first_non_none(sample.e_freq_mhz, find_best(
        flat,
        ("frequency",),
        any_of=("e cluster", "efficiency"),
        converter=as_mhz,
    ))
    if sample.telemetry_source != "intel":
        sample.gpu_freq_mhz = first_non_none(sample.gpu_freq_mhz, find_best(flat, ("gpu", "frequency"), exclude=("p states",), converter=as_mhz))

    temp_avg, temp_max = temp_stats_from_flat(flat)
    sample.soc_temp_c = first_non_none(sample.soc_temp_c, temp_avg, find_best(
        flat,
        tuple(),
        any_of=("soc temp", "die temp", "temperature", "thermal temperature"),
        exclude=("target", "limit"),
        converter=as_temp_c,
    ))
    sample.temp_max_c = first_non_none(sample.temp_max_c, temp_max, sample.soc_temp_c)

    pressure = string_contains(flat, "thermal", "pressure")
    if pressure and sample.thermal_pressure is None:
        sample.thermal_pressure = pressure

    throttle_reasons: list[str] = []
    performance_limit_reasons: list[str] = []
    throttle_signal_seen = False
    static_limit_words = {
        "target",
        "threshold",
        "temperature",
        "temp",
        "maximum",
        "minimum",
        "max",
        "min",
        "watts",
        "watt",
        "mhz",
        "hz",
    }
    for path, value in flat:
        key = normalize_key(path)
        text = str(value).strip()
        low_text = text.lower()
        tokens = set(key.split())
        if "perf limit reasons" in key and isinstance(value, str) and low_text not in {"", "none", "n/a", "0"}:
            # Intel exposes these strings as raw frequency-clipping reasons.
            # The plist does not distinguish a current status from a latched
            # history bit, and normal turbo reasons occur at Nominal pressure,
            # so preserve them verbatim without inferring thermal throttling.
            normalized_reason = re.sub(r"\s+", " ", text).strip()
            if normalized_reason not in performance_limit_reasons:
                performance_limit_reasons.append(normalized_reason[:42])
            reason = ""
        elif tokens.intersection({"throttle", "throttled", "prochot"}) or (
            tokens.intersection({"plimit", "limit"}) and not tokens.intersection(static_limit_words)
        ):
            active = throttle_state(value)
            throttle_signal_seen |= active is not None
            reason = key if active is True else ""
        else:
            reason = ""
        if reason and reason not in throttle_reasons:
            throttle_reasons.append(reason[:42])
    sample.performance_limit_reasons = performance_limit_reasons[:4]
    sample.throttle_reasons = throttle_reasons[:4]
    if throttle_reasons:
        sample.throttled = True
    elif (pressure := thermal_pressure_state(sample.thermal_pressure)) is not None:
        sample.throttled = pressure in {"serious", "critical", "heavy"}
    elif throttle_signal_seen:
        sample.throttled = False
    else:
        sample.throttled = None

    if invalid_count:
        noun = "block" if invalid_count == 1 else "blocks"
        sample.warning = f"powermetrics ignored {invalid_count} invalid {noun}"

    return sample


def is_intel_sample(sample: MetricSample | None = None, *, host_machine: str) -> bool:
    if sample is not None and sample.telemetry_source is not None:
        return sample.telemetry_source == "intel"
    return host_machine in {"x86_64", "amd64"}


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


def apply_system_cpu_usage(sample: MetricSample, cpu_usage_pct: float | None, *, host_machine: str) -> bool:
    if cpu_usage_pct is None:
        return False
    if is_intel_sample(sample, host_machine=host_machine):
        sample.cpu_usage_pct = cpu_usage_pct
        sample.cpu_usage_source = "mach"
        return True
    return False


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


def thermal_hotspot(sample: MetricSample) -> tuple[float | None, str | None]:
    candidates = physical_temperature_candidates(sample)
    if sample.temp_max_source:
        candidates.append((sample.temp_max_c, sample.temp_max_source))
    return hottest_named_temperature(candidates)
