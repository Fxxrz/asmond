import argparse
import contextlib
import ctypes
import ctypes.util
import io
import itertools
import importlib.util
import gzip
import hashlib
import json
import shutil
import signal
import sys
import os
import plistlib
import queue
import subprocess
import tempfile
import threading
import tarfile
import time
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

# Reader singletons are initialized by the application import. Synthetic test
# imports must not open native sensor frameworks or query host topology.
with (mock.patch.object(ctypes, "CDLL", side_effect=OSError("fixture: native initialization disabled")),
      mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b""))):
    import asmond
import asmond_powermetrics
import asmond_cpu
import asmond_layout
import asmond_ports
import asmond_metrics_memory
import asmond_process
import asmond_settings
import asmond_smc
import asmond_system


@contextlib.contextmanager
def forbid_live_readers():
    """Synthetic state/UI tests fail even if production catches an unsafe call."""
    boundaries = (
        (asmond.subprocess, "run"), (asmond.subprocess, "Popen"), (asmond.os, "kill"),
        (asmond, "read_cpu_load_snapshot"), (asmond, "read_memory_stats"),
        (asmond, "read_charge_stats"), (asmond, "read_io_snapshot"),
        (asmond, "read_processes"), (asmond, "read_identified_process_gpu_pcts"),
        (asmond, "refresh_sudo_credentials"), (asmond, "revoke_sudo_credentials"),
        (asmond.SMC_TEMPS, "read"), (asmond.HID_TEMPS, "read_metrics"),
        (asmond.HID_TEMPS, "read_battery_temperature"), (asmond.SSD_TEMPS, "snapshot"),
        (asmond_metrics_memory, "_IOReportBandwidthReader"),
    )
    with contextlib.ExitStack() as stack:
        guards = []
        for target, name in boundaries:
            guards.append(stack.enter_context(mock.patch.object(
                target, name, side_effect=AssertionError(f"unexpected live boundary: {name}"),
            )))
        try:
            yield
        finally:
            for guard in guards:
                guard.assert_not_called()


# Only the explicitly marked local integration cases may launch real children.
# Native process-resource exceptions measure this Python process, never sensors.
_REAL_RUN, _REAL_POPEN, _REAL_KILL = subprocess.run, subprocess.Popen, os.kill
_REAL_CDLL = ctypes.CDLL


def local_process_test(method):
    method.local_processes = True
    return method


def native_process_counter_test(method):
    method.native_process_counter = True
    return method


@contextlib.contextmanager
def guard_test_boundaries(*, local_processes=False, native_process_counter=False):
    """Deny native acquisition by default, including caught/background errors."""
    blocked, children = [], []

    def denied(name):
        def call(*args, **kwargs):
            blocked.append(name)
            raise AssertionError(f"unexpected live boundary: {name}")
        return call

    def local_command(command, kwargs):
        if not isinstance(command, (list, tuple)) or not command or kwargs.get("shell"):
            return False
        executable = Path(command[0]).resolve()
        if executable in {Path(sys.executable).resolve(), Path("/bin/bash"), Path("/bin/chmod"), Path("/bin/ls")}:
            return True
        # Installer smoke tests launch only their temporary --version command.
        return (list(command[1:]) == ["--version"] and executable.name == "asmond"
                and executable.is_relative_to(Path(tempfile.gettempdir()).resolve()))

    def popen(command, *args, **kwargs):
        if not local_processes or not local_command(command, kwargs):
            return denied("Popen")(command)
        child = _REAL_POPEN(command, *args, **kwargs)
        children.append(child)
        return child

    def run(command, *args, **kwargs):
        if not local_processes or not local_command(command, kwargs):
            return denied("run")(command)
        return _REAL_RUN(command, *args, **kwargs)

    def kill(pid, sig):
        if local_processes and sig in {0, signal.SIGINT, signal.SIGTERM, signal.SIGKILL, signal.SIGWINCH}:
            for child in children:
                if child.pid == pid:
                    if child.poll() is not None:
                        raise ProcessLookupError(pid)
                    return _REAL_KILL(pid, sig)
        return denied("kill")(pid, sig)

    def native_library(name, *args, **kwargs):
        # Filesystem ACL checks legitimately use libc; Mach has its own guard.
        if name in (None, "/usr/lib/libSystem.B.dylib"):
            return _REAL_CDLL(name, *args, **kwargs)
        return denied("native sensor library")(name)

    boundaries = [
        (subprocess, "run", run), (subprocess, "Popen", popen), (os, "kill", kill),
        (asmond.platform, "platform", lambda: "macOS fixture"),
        (asmond.platform, "mac_ver", lambda: ("27.2", ("", "", ""), "arm64")),
        (asmond_cpu, "system_library", denied("Mach CPU library")),
        (asmond.SMC_TEMPS, "read", denied("SMC read")),
        (asmond.SSD_TEMPS, "snapshot", denied("SSD snapshot")),
        (asmond.HID_TEMPS, "read_metrics", denied("HID metrics")),
        (asmond.HID_TEMPS, "read_battery_temperature", denied("HID battery temperature")),
    ]
    if not native_process_counter:
        boundaries.append((ctypes, "CDLL", native_library))
    with contextlib.ExitStack() as stack:
        for target, name, replacement in boundaries:
            stack.enter_context(mock.patch.object(target, name, side_effect=replacement))
        try:
            yield
        finally:
            if blocked:
                raise AssertionError(f"unexpected live boundaries (including caught calls): {blocked}")


class IsolatedTestCase(unittest.TestCase):
    fixture_machine = None

    def _callSetUp(self):
        # Install before any subclass setUp; cleanup runs after fixture cleanups.
        method = getattr(self, self._testMethodName)
        guard = guard_test_boundaries(
            local_processes=getattr(method, "local_processes", getattr(self, "local_processes", False)),
            native_process_counter=getattr(method, "native_process_counter", False),
        )
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        if self.fixture_machine is not None:
            identity = mock.patch.object(asmond, "HOST_MACHINE", self.fixture_machine)
            identity.start()
            self.addCleanup(identity.stop)
        super()._callSetUp()


class TestIsolationTests(IsolatedTestCase):
    def test_every_test_module_uses_the_shared_default_guard(self):
        for path in Path(__file__).parent.glob("test_asmond*.py"):
            module = importlib.import_module(path.stem)
            for case in vars(module).values():
                if (isinstance(case, type) and issubclass(case, unittest.TestCase)
                        and case.__module__ == module.__name__):
                    with self.subTest(case=f"{module.__name__}.{case.__name__}"):
                        self.assertTrue(issubclass(case, IsolatedTestCase))

    @local_process_test
    def test_each_test_module_imports_without_native_acquisition(self):
        code = """
import ctypes, ctypes.util, importlib, subprocess, sys
from unittest import mock
# ctypes.util initializes its own libc support; sensor imports remain guarded.
blocked = []
def deny(name):
    def call(*args, **kwargs):
        blocked.append(name)
        raise OSError('blocked live import boundary: ' + name)
    return call
with (mock.patch.object(ctypes, 'CDLL', side_effect=deny('CDLL')),
      mock.patch.object(subprocess, 'run', side_effect=deny('run')),
      mock.patch.object(subprocess, 'Popen', side_effect=deny('Popen'))):
    importlib.import_module(sys.argv[1])
assert not blocked, blocked
"""
        for path in sorted(Path(__file__).parent.glob("test_asmond*.py")):
            with self.subTest(module=path.stem):
                result = subprocess.run(
                    [sys.executable, "-B", "-c", code, path.stem],
                    cwd=path.parent, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_caught_background_sensor_call_still_fails_the_test(self):
        class CaughtCall(IsolatedTestCase):
            def runTest(self):
                def worker():
                    try:
                        asmond.SMC_TEMPS.read()
                    except AssertionError:
                        pass
                thread = threading.Thread(target=worker)
                thread.start()
                thread.join(timeout=1)
                self.assertFalse(thread.is_alive())

        result = unittest.TestResult()
        CaughtCall().run(result)
        self.assertFalse(result.wasSuccessful())
        self.assertIn("SMC read", result.failures[0][1])

    def test_guard_covers_overridden_setup_and_fixture_cleanup(self):
        for phase in ("setup", "cleanup"):
            class CaughtCall(IsolatedTestCase):
                def setUp(self):
                    def call():
                        try:
                            asmond_cpu.system_library()
                        except AssertionError:
                            pass
                    if phase == "setup":
                        call()
                    else:
                        self.addCleanup(call)

                def runTest(self):
                    pass

            result = unittest.TestResult()
            CaughtCall().run(result)
            with self.subTest(phase=phase):
                self.assertFalse(result.wasSuccessful())
                self.assertIn("Mach CPU library", result.failures[0][1])

    def test_local_process_exception_cannot_run_sudo_or_hardware_tools(self):
        for command in ([asmond.SUDO_PATH, "-n", "-v"], [asmond.IOREG_PATH, "-a"]):
            class RejectedCommand(IsolatedTestCase):
                @local_process_test
                def runTest(self):
                    try:
                        subprocess.run(command)
                    except AssertionError:
                        pass

            result = unittest.TestResult()
            RejectedCommand().run(result)
            with self.subTest(command=command[0]):
                self.assertFalse(result.wasSuccessful())
                self.assertIn("unexpected live boundaries", result.failures[0][1])


class SwapParsingTests(IsolatedTestCase):
    def test_parse_swapusage_megabytes(self) -> None:
        total, used, free = asmond.parse_swapusage(
            "total = 2048.00M  used = 1024.00M  free = 1024.00M  (encrypted)"
        )
        self.assertEqual(total, 2 * 1024**3)
        self.assertEqual(used, 1024**3)
        self.assertEqual(free, 1024**3)

    def test_parse_swapusage_gigabytes(self) -> None:
        total, used, free = asmond.parse_swapusage(
            "vm.swapusage: total = 4.00G  used = 1.30G  free = 2.70G  (encrypted)"
        )
        self.assertEqual(total, 4 * 1024**3)
        self.assertEqual(used, int(1.30 * 1024**3))
        self.assertEqual(free, int(2.70 * 1024**3))

    def test_parse_swapusage_decimal_comma(self) -> None:
        total, used, free = asmond.parse_swapusage(
            "total = 4,00G  used = 1,30G  free = 2,70G  (encrypted)"
        )
        self.assertEqual(total, 4 * 1024**3)
        self.assertEqual(used, int(1.30 * 1024**3))
        self.assertEqual(free, int(2.70 * 1024**3))


class AppleSMCTemperatureTests(IsolatedTestCase):
    fixture_machine = "arm64"

    def test_verified_base_m4_mapping_requires_exact_topology(self) -> None:
        groups = asmond_smc.temperature_key_groups("Apple M4", 4, 6)

        self.assertEqual(len(groups.cpu), 10)
        self.assertEqual(groups.cpu_labels, ("E0", "E1", "E2", "E3", "E4", "E5", "P6", "P7", "P8", "P9"))
        self.assertEqual(len(groups.gpu), 8)
        self.assertIn("Te0X", groups.cpu)
        self.assertIn("Tg0k", groups.gpu)
        self.assertEqual(
            dict(groups.auxiliary),
            {
                "airport_proximity_c": "TW0P",
                "power_supply_proximity_c": "TPSP",
                "trackpad_c": "Ts0P",
                "trackpad_actuator_c": "Ts1P",
            },
        )
        self.assertEqual(asmond_smc.temperature_key_groups("Apple M4 Pro", 8, 4), asmond_smc.TemperatureKeyGroups())
        self.assertEqual(asmond_smc.temperature_key_groups("Apple M4", 8, 4), asmond_smc.TemperatureKeyGroups())

    def test_temperature_summary_requires_complete_real_group(self) -> None:
        self.assertEqual(asmond_smc.summarize_temperatures([40.0, 44.0], 2), (42.0, 44.0))
        self.assertEqual(asmond_smc.summarize_temperatures([40.0, None], 2), (None, None))
        self.assertEqual(asmond_smc.summarize_temperatures([40.0, 0.0], 2), (None, None))
        self.assertEqual(asmond_smc.summarize_temperatures([], 0), (None, None))

    def test_smc_temperatures_take_priority_over_generic_hid_fallback(self) -> None:
        class FakeSMC:
            def read(self):
                return asmond_smc.SMCTemperatureSample(
                    41.5,
                    45.5,
                    38.2,
                    42.0,
                    airport_proximity_c=31.6,
                    power_supply_proximity_c=31.5,
                    trackpad_c=27.0,
                    trackpad_actuator_c=25.8,
                    cpu_max_label="E5",
                )

        class FakeHID:
            def read_metrics(self):
                return asmond.HIDTemperatureSample(
                    average_c=80.0,
                    maximum_c=90.0,
                    pmu_average_c=31.8,
                    pmu_maximum_c=35.3,
                )

            def read(self):
                raise AssertionError("generic HID fallback must not replace verified SMC groups")

        old_smc = asmond.SMC_TEMPS
        old_hid = asmond.HID_TEMPS
        try:
            asmond.SMC_TEMPS = FakeSMC()
            asmond.HID_TEMPS = FakeHID()
            sample = asmond.MetricSample(temp_max_c=44.0, temperature_source="IOHID")
            asmond.apply_hid_temperatures(sample)
        finally:
            asmond.SMC_TEMPS = old_smc
            asmond.HID_TEMPS = old_hid

        self.assertEqual(sample.cpu_temp_avg_c, 41.5)
        self.assertEqual(sample.cpu_temp_max_c, 45.5)
        self.assertEqual(sample.cpu_temp_max_label, "E5")
        self.assertEqual(sample.gpu_temp_avg_c, 38.2)
        self.assertEqual(sample.gpu_temp_max_c, 42.0)
        self.assertEqual(sample.pmu_temp_avg_c, 31.8)
        self.assertEqual(sample.pmu_temp_max_c, 35.3)
        self.assertEqual(sample.airport_temp_c, 31.6)
        self.assertEqual(sample.power_supply_temp_c, 31.5)
        self.assertEqual(sample.trackpad_temp_c, 27.0)
        self.assertEqual(sample.trackpad_actuator_temp_c, 25.8)
        self.assertEqual(sample.temperature_source, "AppleSMC + IOHID")
        self.assertEqual(sample.soc_temp_c, 41.5)
        self.assertEqual(sample.temp_max_c, 45.5)
        self.assertEqual(sample.temp_max_source, "CPU@E5")
        self.assertEqual(asmond.thermal_hotspot(sample), (45.5, "CPU@E5"))

        report = asmond.sample_to_report_dict(sample)
        assert report is not None
        self.assertEqual(report["pmu_temp_avg"], "31.8°C")
        self.assertEqual(report["pmu_temp_max"], "35.3°C")
        self.assertEqual(report["airport_temp"], "31.6°C")
        self.assertEqual(report["power_supply_temp"], "31.5°C")
        self.assertEqual(report["trackpad_temp"], "27.0°C")
        self.assertEqual(report["trackpad_actuator_temp"], "25.8°C")
        self.assertEqual(report["cpu_temp_max_source"], "E5")
        self.assertEqual(report["temp_max_source"], "CPU@E5")

    def test_pmu_hotspot_keeps_iohid_in_complete_smc_provenance(self) -> None:
        class FakeSMC:
            def read(self):
                return asmond_smc.SMCTemperatureSample(
                    cpu_avg_c=40.0,
                    cpu_max_c=41.0,
                    cpu_max_label="P6",
                )

        class FakeHID:
            def read_metrics(self):
                return asmond.HIDTemperatureSample(
                    pmu_average_c=42.0,
                    pmu_maximum_c=43.0,
                )

        old_smc = asmond.SMC_TEMPS
        old_hid = asmond.HID_TEMPS
        try:
            asmond.SMC_TEMPS = FakeSMC()
            asmond.HID_TEMPS = FakeHID()
            sample = asmond.MetricSample()
            asmond.apply_hid_temperatures(sample)
        finally:
            asmond.SMC_TEMPS = old_smc
            asmond.HID_TEMPS = old_hid

        self.assertEqual(sample.temp_max_c, 43.0)
        self.assertEqual(sample.temp_max_source, "PMU")
        self.assertEqual(sample.temperature_source, "AppleSMC + IOHID")

    def test_partial_smc_gpu_still_drives_hotspot_alert_and_provenance(self) -> None:
        class FakeSMC:
            def read(self):
                return asmond_smc.SMCTemperatureSample(
                    gpu_avg_c=80.0,
                    gpu_max_c=100.0,
                    airport_proximity_c=31.0,
                )

        class FakeHID:
            def read_metrics(self):
                return asmond.HIDTemperatureSample(
                    average_c=30.0,
                    maximum_c=48.0,
                    pmu_average_c=31.0,
                    pmu_maximum_c=35.0,
                )

        old_smc = asmond.SMC_TEMPS
        old_hid = asmond.HID_TEMPS
        try:
            asmond.SMC_TEMPS = FakeSMC()
            asmond.HID_TEMPS = FakeHID()
            sample = asmond.MetricSample()
            asmond.apply_hid_temperatures(sample)
        finally:
            asmond.SMC_TEMPS = old_smc
            asmond.HID_TEMPS = old_hid

        self.assertIsNone(sample.cpu_temp_avg_c)
        self.assertEqual(sample.gpu_temp_max_c, 100.0)
        self.assertEqual(sample.temp_max_c, 100.0)
        self.assertEqual(sample.temp_max_source, "GPU")
        self.assertEqual(sample.temperature_source, "AppleSMC + IOHID")
        self.assertEqual(asmond.thermal_hotspot(sample), (100.0, "GPU"))
        self.assertIn("TEMP 100°C", asmond.build_alerts(sample, asmond.MemoryStats(), asmond.BatteryStats()))
        self.assertEqual(asmond.sample_to_report_dict(sample)["temperature_source"], "AppleSMC + IOHID")

    def test_partial_smc_aux_sensor_does_not_hide_higher_hid_hotspot(self) -> None:
        ssd = mock.patch.object(asmond.SSD_TEMPS, "snapshot", return_value=None)
        ssd.start()
        self.addCleanup(ssd.stop)
        class FakeSMC:
            def read(self):
                return asmond_smc.SMCTemperatureSample(airport_proximity_c=31.0)

        class FakeHID:
            def read_metrics(self):
                return asmond.HIDTemperatureSample(average_c=30.0, maximum_c=48.0)

        old_smc = asmond.SMC_TEMPS
        old_hid = asmond.HID_TEMPS
        try:
            asmond.SMC_TEMPS = FakeSMC()
            asmond.HID_TEMPS = FakeHID()
            sample = asmond.MetricSample()
            asmond.apply_hid_temperatures(sample)
        finally:
            asmond.SMC_TEMPS = old_smc
            asmond.HID_TEMPS = old_hid

        self.assertEqual(sample.temp_max_c, 48.0)
        self.assertEqual(sample.temp_max_source, "IOHID")
        self.assertEqual(asmond.thermal_hotspot(sample), (48.0, "IOHID"))

    def test_pure_hid_fallback_keeps_hotspot_alert_and_source_consistent(self) -> None:
        class FakeSMC:
            def read(self):
                return asmond_smc.SMCTemperatureSample()

        class FakeHID:
            def read_metrics(self):
                return asmond.HIDTemperatureSample(
                    average_c=40.0,
                    maximum_c=90.0,
                    pmu_average_c=31.0,
                    pmu_maximum_c=35.0,
                )

        old_smc = asmond.SMC_TEMPS
        old_hid = asmond.HID_TEMPS
        try:
            asmond.SMC_TEMPS = FakeSMC()
            asmond.HID_TEMPS = FakeHID()
            sample = asmond.MetricSample()
            asmond.apply_hid_temperatures(sample)
        finally:
            asmond.SMC_TEMPS = old_smc
            asmond.HID_TEMPS = old_hid

        self.assertEqual(sample.soc_temp_c, 40.0)
        self.assertEqual(sample.temp_max_c, 90.0)
        self.assertEqual(sample.temp_max_source, "IOHID")
        self.assertEqual(sample.temperature_source, "IOHID")
        self.assertEqual(asmond.thermal_hotspot(sample), (90.0, "IOHID"))
        self.assertIn("TEMP 90°C", asmond.build_alerts(sample, asmond.MemoryStats(), asmond.BatteryStats()))

    def test_probe_prints_gpu_temperature_and_source_when_cpu_group_is_missing(self) -> None:
        class FakeSMC:
            def read(self):
                return asmond_smc.SMCTemperatureSample(gpu_avg_c=80.0, gpu_max_c=100.0)

        class FakeHID:
            def read_metrics(self):
                return asmond.HIDTemperatureSample(average_c=30.0, maximum_c=110.0)

        old_smc = asmond.SMC_TEMPS
        old_hid = asmond.HID_TEMPS
        try:
            asmond.SMC_TEMPS = FakeSMC()
            asmond.HID_TEMPS = FakeHID()
            sample = asmond.MetricSample()
            asmond.apply_hid_temperatures(sample)
        finally:
            asmond.SMC_TEMPS = old_smc
            asmond.HID_TEMPS = old_hid
        self.assertEqual(asmond.thermal_hotspot(sample), (110.0, "IOHID"))
        self.assertIn("TEMP 110°C", asmond.build_alerts(sample, asmond.MemoryStats(), asmond.BatteryStats()))
        self.assertEqual(asmond.sample_to_report_dict(sample)["temp_max_source"], "IOHID")
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            asmond.print_sample(sample)

        text = output.getvalue()
        self.assertIn("CPU temp avg: n/a", text)
        self.assertIn("GPU temp avg: 80.0°C", text)
        self.assertIn("GPU temp max: 100.0°C", text)
        self.assertIn("Temp max:     110.0°C", text)
        self.assertIn("Max source:   IOHID", text)
        self.assertIn("Temp source:  AppleSMC + IOHID", text)

    def test_partial_smc_keeps_powermetrics_maximum_visible_without_hid(self) -> None:
        class FakeSMC:
            def read(self):
                return asmond_smc.SMCTemperatureSample(airport_proximity_c=31.0)

        class FakeHID:
            def read_metrics(self):
                return asmond.HIDTemperatureSample()

        old_smc = asmond.SMC_TEMPS
        old_hid = asmond.HID_TEMPS
        try:
            asmond.SMC_TEMPS = FakeSMC()
            asmond.HID_TEMPS = FakeHID()
            sample = asmond.MetricSample(soc_temp_c=40.0, temp_max_c=90.0)
            asmond.apply_hid_temperatures(sample)
        finally:
            asmond.SMC_TEMPS = old_smc
            asmond.HID_TEMPS = old_hid

        self.assertEqual(sample.temperature_source, "AppleSMC + powermetrics")
        self.assertEqual(sample.temp_max_c, 90.0)
        self.assertEqual(sample.temp_max_source, "powermetrics")
        self.assertEqual(asmond.thermal_hotspot(sample), (90.0, "powermetrics"))
        self.assertIn("TEMP 90°C", asmond.build_alerts(sample, asmond.MemoryStats(), asmond.BatteryStats()))

    def test_smc_reader_keeps_the_label_of_the_hottest_cpu_core(self) -> None:
        reader = object.__new__(asmond_smc.AppleSMCTemperatureReader)
        reader.available = True
        reader.groups = asmond_smc.temperature_key_groups("Apple M4", 4, 6)
        reader._lock = threading.Lock()
        values = {key: 40.0 + index for index, key in enumerate(reader.groups.cpu)}
        values.update({key: 35.0 for key in reader.groups.gpu})
        values.update({key: 30.0 for _name, key in reader.groups.auxiliary})
        reader._read_value = values.get

        sample = reader.read()

        self.assertEqual(sample.cpu_max_c, 49.0)
        self.assertEqual(sample.cpu_max_label, "P9")

    def test_aux_temperature_cache_limits_reads_at_fast_sample_intervals(self) -> None:
        class FakeSMC:
            calls = 0

            def read(self):
                self.calls += 1
                return asmond_smc.SMCTemperatureSample(cpu_avg_c=40.0 + self.calls)

        class FakeHID:
            calls = 0

            def read_metrics(self):
                self.calls += 1
                return asmond.HIDTemperatureSample(pmu_average_c=30.0 + self.calls)

        fake_smc = FakeSMC()
        fake_hid = FakeHID()
        cache = asmond.AuxiliaryTemperatureCache()
        old_smc = asmond.SMC_TEMPS
        old_hid = asmond.HID_TEMPS
        try:
            asmond.SMC_TEMPS = fake_smc
            asmond.HID_TEMPS = fake_hid
            cache.refresh_async()
            first_thread = cache.thread
            self.assertIsNotNone(first_thread)
            assert first_thread is not None
            first_thread.join(timeout=1.0)
            self.assertFalse(first_thread.is_alive())

            first = cache.snapshot(now=cache.refreshed_at)
            cached = cache.snapshot(now=cache.refreshed_at + 0.1)
            with cache.lock:
                cache.refreshed_at -= asmond.AUX_TEMPERATURE_REFRESH_INTERVAL
            cache.snapshot()
            second_thread = cache.thread
            self.assertIsNotNone(second_thread)
            assert second_thread is not None
            second_thread.join(timeout=1.0)
            self.assertFalse(second_thread.is_alive())
            refreshed = cache.snapshot(now=cache.refreshed_at)
        finally:
            asmond.SMC_TEMPS = old_smc
            asmond.HID_TEMPS = old_hid

        self.assertIs(first[0], cached[0])
        self.assertIs(first[1], cached[1])
        self.assertIsNot(first[0], refreshed[0])
        self.assertIsNot(first[1], refreshed[1])
        self.assertEqual((fake_smc.calls, fake_hid.calls), (2, 2))

    def test_optional_caches_retry_after_worker_start_failure(self):
        usb = asmond.UsbDeviceMetadataCache()
        aux = asmond.AuxiliaryTemperatureCache()
        # This fixture deliberately never executes its fake thread target.
        aux.native_gate = threading.BoundedSemaphore(1)
        storage = asmond_system.StorageTemperatureCache()
        for cache, request in (
            (usb, lambda: usb.snapshot([{"IORegistryEntryID": 101}], now=100, wait_s=0.1)),
            (aux, lambda: aux.refresh_async(now=100)),
            (storage, lambda: storage.snapshot(now=100, wait_s=0.1)),
        ):
            with self.subTest(cache=type(cache).__name__):
                failed, started = mock.Mock(), mock.Mock()
                failed.start.side_effect = RuntimeError("can't start new thread")
                with mock.patch.object(threading, "Thread", side_effect=[failed, started]) as thread:
                    request()
                    self.assertFalse(cache.refreshing)
                    self.assertIsNone(cache.thread)
                    failed.join.assert_not_called()
                    request()
                    request()
                    self.assertEqual(thread.call_count, 2)
                    started.start.assert_called_once()
                    self.assertTrue(cache.refreshing)

    def test_aux_temperature_cache_snapshot_does_not_wait_for_slow_reader(self) -> None:
        started = threading.Event()
        release = threading.Event()

        class SlowSMC:
            def read(self):
                started.set()
                release.wait(timeout=1.0)
                return asmond_smc.SMCTemperatureSample(cpu_avg_c=42.0)

        class FakeHID:
            def read_metrics(self):
                return asmond.HIDTemperatureSample(pmu_average_c=31.0)

        cache = asmond.AuxiliaryTemperatureCache()
        old_smc = asmond.SMC_TEMPS
        old_hid = asmond.HID_TEMPS
        try:
            asmond.SMC_TEMPS = SlowSMC()
            asmond.HID_TEMPS = FakeHID()
            cache.refresh_async()
            self.assertTrue(started.wait(timeout=1.0))
            began = time.monotonic()
            smc, hid = cache.snapshot()
            elapsed = time.monotonic() - began
            self.assertLess(elapsed, 0.1)
            self.assertIsNone(smc.cpu_avg_c)
            self.assertIsNone(hid.pmu_average_c)
        finally:
            release.set()
            if cache.thread is not None:
                cache.thread.join(timeout=1.0)
            asmond.SMC_TEMPS = old_smc
            asmond.HID_TEMPS = old_hid

        refreshed_smc, refreshed_hid = cache.snapshot(now=cache.refreshed_at)
        self.assertEqual(refreshed_smc.cpu_avg_c, 42.0)
        self.assertEqual(refreshed_hid.pmu_average_c, 31.0)

class BatteryParsingTests(IsolatedTestCase):
    def test_normalize_battery_temp_hundredths_celsius(self) -> None:
        self.assertAlmostEqual(asmond.normalize_battery_temp_c(2970), 29.7)

    def test_normalize_battery_temp_tenths_celsius(self) -> None:
        self.assertAlmostEqual(asmond.normalize_battery_temp_c(202), 20.2)

    def test_hid_battery_temperature_averages_gas_gauge_sensors(self) -> None:
        temperature = asmond.battery_temperature_from_hid_readings(
            [
                ("PMU tdie8", 36.7),
                ("gas gauge battery", 27.7),
                ("Gas Gauge Battery 2", 28.3),
            ]
        )
        self.assertAlmostEqual(temperature or 0.0, 28.0)

    def test_read_battery_items_uses_ioreg_plist(self) -> None:
        old_run = asmond.subprocess.run
        expected_command = [asmond.IOREG_PATH, "-a", "-r", "-c", "AppleSmartBattery"]
        payload = [{"IOObjectClass": "AppleSmartBattery", "CurrentCapacity": 71}]
        calls: list[list[str]] = []

        def fake_run(command, **kwargs):
            calls.append(command)
            self.assertTrue(kwargs.get("capture_output"))
            return subprocess.CompletedProcess(command, 0, plistlib.dumps(payload), b"")

        try:
            asmond.subprocess.run = fake_run
            self.assertEqual(asmond.read_battery_items(), payload[0])
            self.assertEqual(calls, [expected_command])
        finally:
            asmond.subprocess.run = old_run

    def test_direct_percentage_capacity_remains_supported(self) -> None:
        stats = asmond.battery_stats_from_item(
            {"CurrentCapacity": 71, "AppleRawMaxCapacity": 4800, "DesignCapacity": 5000}
        )
        self.assertEqual(stats.charge_pct, 71.0)
        self.assertEqual(stats.health_pct, 96.0)

    def test_intel_mah_capacity_and_adapter_only_fixture(self) -> None:
        fixture = Path(__file__).parent / "tests" / "fixtures" / "intel_macbookair_battery_sample.plist"
        payload = plistlib.loads(fixture.read_bytes())
        battery = payload[0]

        stats = asmond.battery_stats_from_item(battery)
        charge_input = asmond.usb_c_stats_from_item(battery)

        self.assertEqual(stats.charge_pct, 99.0)
        self.assertAlmostEqual(stats.health_pct or 0.0, 84.71, places=2)
        self.assertEqual(stats.max_capacity, 6057)
        self.assertEqual(stats.cycle_count, 346)
        self.assertEqual(charge_input.input_kind, "ac")
        self.assertIsNone(charge_input.active_port)
        self.assertTrue(asmond.charge_input_active(charge_input))
        self.assertAlmostEqual(charge_input.adapter_voltage_v or 0.0, 15.0)
        self.assertAlmostEqual(charge_input.adapter_current_a or 0.0, 3.05)
        report = asmond.usb_to_report_dict(charge_input)
        self.assertEqual(report["input_type"], "AC Input")
        self.assertEqual(report["active_port"], "AC Input")
        self.assertEqual(report["voltage"], "15.0 V")

    def test_intel_mah_capacity_falls_back_to_ratio_without_state_of_charge(self) -> None:
        stats = asmond.battery_stats_from_item(
            {"CurrentCapacity": 3000, "AppleRawCurrentCapacity": 3000, "AppleRawMaxCapacity": 6000}
        )
        self.assertEqual(stats.charge_pct, 50.0)

    def test_unplugged_intel_battery_ignores_stale_charging_flag(self) -> None:
        stats = asmond.battery_stats_from_item(
            {
                "ExternalConnected": False,
                "IsCharging": True,
                "InstantAmperage": -1681,
                "Voltage": 7983,
                "CurrentCapacity": 1522,
                "AppleRawMaxCapacity": 5925,
            }
        )

        self.assertFalse(stats.charging)
        self.assertLess(stats.power_mw or 0.0, 0.0)
        self.assertEqual(asmond.battery_state_text(stats), "discharging")

    def test_intel_charging_prefers_instant_amperage_over_stale_average(self) -> None:
        stats = asmond.battery_stats_from_item(
            {
                "ExternalConnected": True,
                "IsCharging": True,
                "InstantAmperage": 1547,
                "Amperage": -137,
                "Voltage": 7743,
            }
        )

        self.assertTrue(stats.charging)
        self.assertAlmostEqual(stats.power_mw or 0.0, 11_978.421)
        self.assertEqual(asmond.battery_state_text(stats), "charging")

    def test_modern_battery_health_prefers_nominal_capacity(self) -> None:
        stats = asmond.battery_stats_from_item(
            {
                "CurrentCapacity": 71,
                "AppleRawMaxCapacity": 4800,
                "DesignCapacity": 5000,
                "BatteryData": {"NominalChargeCapacity": 4500},
            }
        )
        self.assertEqual(stats.max_capacity, 4500)
        self.assertEqual(stats.health_pct, 90.0)

    def test_macos_27_nested_health_and_hid_temperature_fallback(self) -> None:
        for name in ("read_usb_port_items", "read_usb_device_items"):
            reader = mock.patch.object(asmond, name, return_value=[])
            reader.start()
            self.addCleanup(reader.stop)
        class FakeHidTemperatureReader:
            def __init__(self) -> None:
                self.calls = 0

            def read_battery_temperature(self) -> float:
                self.calls += 1
                return 27.9

        battery = {
            "CurrentCapacity": 38,
            "CycleCount": 66,
            "BatteryData": {
                "DesignCapacity": 4629,
                "FullChargeCapacity": 4299,
                "NominalChargeCapacity": 4426,
            },
        }
        fake_hid = FakeHidTemperatureReader()
        old_read_battery_items = asmond.read_battery_items
        old_read_hpm_port_items = asmond.read_hpm_port_items
        old_hid_temps = asmond.HID_TEMPS
        try:
            asmond.read_battery_items = lambda: battery
            asmond.read_hpm_port_items = lambda: []
            asmond.HID_TEMPS = fake_hid
            stats, _ = asmond.read_charge_stats()
        finally:
            asmond.read_battery_items = old_read_battery_items
            asmond.read_hpm_port_items = old_read_hpm_port_items
            asmond.HID_TEMPS = old_hid_temps

        self.assertEqual(stats.charge_pct, 38.0)
        self.assertAlmostEqual(stats.health_pct or 0.0, 4426 / 4629 * 100.0)
        self.assertEqual(stats.temperature_c, 27.9)
        self.assertEqual(fake_hid.calls, 1)

    def test_existing_ioreg_battery_temperature_stays_preferred(self) -> None:
        for name in ("read_usb_port_items", "read_usb_device_items"):
            reader = mock.patch.object(asmond, name, return_value=[])
            reader.start()
            self.addCleanup(reader.stop)
        class UnexpectedHidTemperatureReader:
            def read_battery_temperature(self) -> float:
                raise AssertionError("HID fallback must not replace an IOKit battery temperature")

        old_read_battery_items = asmond.read_battery_items
        old_read_hpm_port_items = asmond.read_hpm_port_items
        old_hid_temps = asmond.HID_TEMPS
        try:
            asmond.read_battery_items = lambda: {"CurrentCapacity": 71, "Temperature": 2970}
            asmond.read_hpm_port_items = lambda: []
            asmond.HID_TEMPS = UnexpectedHidTemperatureReader()
            stats, _ = asmond.read_charge_stats()
        finally:
            asmond.read_battery_items = old_read_battery_items
            asmond.read_hpm_port_items = old_read_hpm_port_items
            asmond.HID_TEMPS = old_hid_temps

        self.assertEqual(stats.temperature_c, 29.7)

    def test_charge_reader_keeps_hpm_cable_telemetry_without_a_battery(self) -> None:
        id_header = (3 << 27) | 0x1234
        cable_vdo = 1 | (1 << 5)
        old_read_battery_items = asmond.read_battery_items
        old_read_hpm_port_items = asmond.read_hpm_port_items
        old_read_cable_identity_items = asmond.read_cable_identity_items
        old_read_usb_port_items = asmond.read_usb_port_items
        old_read_usb_device_items = asmond.read_usb_device_items
        try:
            asmond.read_battery_items = lambda: None
            asmond.read_hpm_port_items = lambda: [
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortTypeDescription": "USB-C",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": True,
                    "TransportsActive": ["CC", "USB3", "DisplayPort"],
                }
            ]
            asmond.read_cable_identity_items = lambda: [
                {
                    "ParentPortType": 2,
                    "ParentPortNumber": 1,
                    "Metadata": {
                        "VDOs": [
                            id_header.to_bytes(4, "little"),
                            bytes(4),
                            bytes(4),
                            cable_vdo.to_bytes(4, "little"),
                        ]
                    },
                }
            ]
            asmond.read_usb_port_items = lambda: [
                {
                    "UsbIOPort": "IOService:/machine/Port-USB-C@1",
                    "locationID": 0x00200000,
                }
            ]
            asmond.read_usb_device_items = lambda: [
                {"locationID": 0x00200000, "UsbLinkSpeed": 10_000_000_000}
            ]
            battery, usb_c = asmond.read_charge_stats()
        finally:
            asmond.read_battery_items = old_read_battery_items
            asmond.read_hpm_port_items = old_read_hpm_port_items
            asmond.read_cable_identity_items = old_read_cable_identity_items
            asmond.read_usb_port_items = old_read_usb_port_items
            asmond.read_usb_device_items = old_read_usb_device_items

        self.assertFalse(asmond.battery_supported(battery))
        self.assertTrue(asmond.cable_panel_supported(usb_c))
        self.assertIsNotNone(usb_c.ports[0].cable_info)
        self.assertEqual(usb_c.ports[0].data_link_speed_bps, 10_000_000_000)

    def test_charge_reader_skips_emarker_query_without_connected_usb_c_cable(self) -> None:
        old_read_battery_items = asmond.read_battery_items
        old_read_hpm_port_items = asmond.read_hpm_port_items
        old_read_cable_identity_items = asmond.read_cable_identity_items
        try:
            asmond.read_battery_items = lambda: None
            asmond.read_hpm_port_items = lambda: [
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": False,
                    "TransportsActive": ["USB3", "DisplayPort"],
                }
            ]
            asmond.read_cable_identity_items = lambda: self.fail("disconnected ports must not query E-markers")
            _, usb_c = asmond.read_charge_stats()
        finally:
            asmond.read_battery_items = old_read_battery_items
            asmond.read_hpm_port_items = old_read_hpm_port_items
            asmond.read_cable_identity_items = old_read_cable_identity_items

        self.assertIsNone(usb_c.ports[0].cable_info)

    def test_emarker_cache_refreshes_on_interval_and_connection_change(self) -> None:
        active = [{"PortType": 2, "PortNumber": 1, "ConnectionActive": True}]
        disconnected = [{"PortType": 2, "PortNumber": 1, "ConnectionActive": False}]
        cache = asmond.CableIdentityCache()
        calls = 0
        old_read = asmond.read_cable_identity_items

        def fake_read():
            nonlocal calls
            calls += 1
            return [{"read": calls}]

        try:
            asmond.read_cable_identity_items = fake_read
            self.assertEqual(asmond.cable_identity_items_for_hpm(active, cache, now=10.0), [{"read": 1}])
            self.assertEqual(asmond.cable_identity_items_for_hpm(active, cache, now=12.0), [{"read": 1}])
            self.assertEqual(asmond.cable_identity_items_for_hpm(active, cache, now=15.0), [{"read": 2}])
            self.assertEqual(asmond.cable_identity_items_for_hpm(disconnected, cache, now=16.0), [])
            self.assertEqual(asmond.cable_identity_items_for_hpm(active, cache, now=16.5), [{"read": 3}])
        finally:
            asmond.read_cable_identity_items = old_read

        self.assertEqual(calls, 3)

    def test_qmax_is_not_used_as_full_charge_capacity(self) -> None:
        stats = asmond.battery_stats_from_item(
            {
                "CurrentCapacity": 3000,
                "DesignCapacity": 5000,
                "BatteryData": {"Qmax": [4700, 4800]},
            }
        )
        self.assertIsNone(stats.max_capacity)
        self.assertIsNone(stats.health_pct)

    def test_unplugged_legacy_battery_does_not_claim_usb_c_support(self) -> None:
        charge_input = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": False,
                "IsCharging": False,
                "AdapterDetails": {"AdapterID": 0, "AdapterVoltage": 0, "Current": 0, "Watts": 0},
            }
        )
        self.assertFalse(asmond.usb_c_supported(charge_input))
        self.assertEqual(asmond.usb_c_state_text(charge_input), "unsupported")
        self.assertEqual(asmond.usb_to_report_dict(charge_input)["power"], "n/a")


class IoStatsTests(IsolatedTestCase):
    def test_counter_reset_preserves_other_channels_and_recovers(self) -> None:
        before = asmond.IoSnapshot(timestamp=10, disk_read_bytes=100, disk_write_bytes=20, net_in_bytes=5)
        reset = asmond.IoSnapshot(timestamp=12, disk_read_bytes=1, disk_write_bytes=20, net_in_bytes=15)
        stats = asmond.io_stats_from_snapshots(before, reset)
        self.assertIsNone(stats.disk_read_bps)
        self.assertEqual(stats.disk_write_bps, 0)
        self.assertEqual(stats.net_in_bps, 5)
        self.assertIsNone(asmond.io_stats_from_snapshots(reset, reset).net_in_bps)
        next_sample = asmond.IoSnapshot(timestamp=14, disk_read_bytes=5, disk_write_bytes=20, net_in_bytes=15)
        self.assertEqual(asmond.io_stats_from_snapshots(reset, next_sample).disk_read_bps, 2)

    def test_io_stats_keeps_disk_read_and_write_separate(self) -> None:
        previous = asmond.IoSnapshot(timestamp=10.0, disk_read_bytes=1000, disk_write_bytes=2000)
        current = asmond.IoSnapshot(timestamp=12.0, disk_read_bytes=5000, disk_write_bytes=3000)
        stats = asmond.io_stats_from_snapshots(previous, current)
        self.assertEqual(stats.disk_read_bps, 2000)
        self.assertEqual(stats.disk_write_bps, 500)
        self.assertEqual(stats.disk_bps, 2500)

    def test_read_network_bytes_ignores_virtual_and_duplicate_interfaces(self) -> None:
        text = """Name  Mtu   Network     Address            Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll
lo0   16384 <Link#1>    00:00:00:00:00:00  1     0     100    1     0     200    0
en0   1500  <Link#4>    aa:bb:cc:dd:ee:ff  10    0     1000   20    0     2000   0
en0   1500  <Link#4>    aa:bb:cc:dd:ee:ff  10    0     9999   20    0     9999   0
utun0 1380  <Link#9>    00:00:00:00:00:00  1     0     300    1     0     400    0
"""

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, text.encode(), b"")

        self.assertEqual(asmond_metrics_memory.read_network_bytes(run=fake_run), (1000, 2000))

    def test_network_addressless_link_does_not_hide_other_interfaces(self) -> None:
        # Ventura on the third Intel Air omits Address for XHC20, leaving ten
        # fields. Nonzero counters ensure their columns are still read correctly.
        text = """Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll
XHC20* 0 <Link#4> 3 0 123 4 0 456 0
en0 1500 <Link#5> 00:00:00:00:00:01 5 0 1000 6 0 2000 0
"""
        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, text.encode(), b"")
        entries = asmond_metrics_memory.read_network_entries(run)
        self.assertEqual(entries[("XHC20", "<Link#4>", "")], (123, 456))
        self.assertEqual(entries[("en0", "<Link#5>", "00:00:00:00:00:01")], (1000, 2000))
        self.assertEqual(asmond_metrics_memory.read_network_bytes(run), (1123, 2456))

    def test_network_addressless_link_keeps_zero_and_rejects_malformed_counters(self) -> None:
        for row, expected in (
            ("XHC20* 0 <Link#4> 0 0 0 0 0 0 0", (0, 0)),
            ("XHC20* 0 <Link#4> 0 0 - 0 0 0 0", None),
            ("XHC20* 0 <Link#4> 0 0 0 0 0 -1 0", None),
            ("XHC20* 0 <Link#4> 0 0 0 0 0 18446744073709551616 0", None),
            ("XHC20* 0 <Link#4> 0 0 0 0 0 0", None),
            ("en0 1500 <Link#5> 00:00:00:00:00:01 5 0 1000 6 0 2000", None),
        ):
            with self.subTest(row=row):
                data = ("header\n" + row + "\n").encode()
                def run(command, **kwargs):
                    return subprocess.CompletedProcess(command, 0, data, b"")
                if expected is None:
                    with self.assertRaises(RuntimeError):
                        asmond_metrics_memory.read_network_bytes(run)
                else:
                    self.assertEqual(asmond_metrics_memory.read_network_bytes(run), expected)

    def test_read_disk_counters_uses_ioreg_plist_statistics(self) -> None:
        payload = [
            {
                "IOObjectClass": "IOBlockStorageDriver",
                "Statistics": {
                    "Bytes (Read)": 4096,
                    "Bytes (Write)": 8192,
                },
            }
        ]

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, plistlib.dumps(payload), b"")

        self.assertEqual(asmond_metrics_memory.read_disk_counters(run=fake_run), (4096, 8192))

    def test_live_io_rebaselines_changed_source_sets_without_losing_the_other_group(self) -> None:
        def read(now, disks, address, net_bytes):
            items = [
                {"IOObjectClass": "IOBlockStorageDriver", "IORegistryEntryID": key,
                 "Statistics": {"Bytes (Read)": reads, "Bytes (Write)": writes}}
                for key, reads, writes in disks
            ]
            netstat = f"header\nen0 1500 <Link#4> {address} 1 0 {net_bytes} 1 0 {net_bytes} 0\n"
            def run(command, **kwargs):
                payload = plistlib.dumps(items) if command[0] == asmond_system.IOREG_PATH else netstat.encode()
                return subprocess.CompletedProcess(command, 0, payload, b"")
            result = asmond_metrics_memory.read_io_snapshot(run)
            result.timestamp = result.disk_sampled_at = result.net_sampled_at = now
            return result

        first_mac = "00:00:00:00:00:01"
        other_mac = "00:00:00:00:00:02"
        original = read(10, [(1, 400, 150), (2, 160, 80)], first_mac, 10)
        detached = read(12, [(1, 600, 200)], first_mac, 20)
        self.assertEqual(asmond.io_stats_from_snapshots(original, detached), asmond.IoStats(None, None, 5, 5))
        replaced = read(14, [(1, 600, 220)], other_mac, 50)
        self.assertEqual(asmond.io_stats_from_snapshots(detached, replaced), asmond.IoStats(0, 10, None, None))
        attached = read(16, [(1, 700, 240), (3, 800, 180)], other_mac, 50)
        self.assertEqual(asmond.io_stats_from_snapshots(replaced, attached), asmond.IoStats(None, None, 0, 0))
        reset = read(18, [(3, 10, 200), (1, 1600, 280)], other_mac, 60)
        self.assertEqual(asmond.io_stats_from_snapshots(attached, reset), asmond.IoStats(None, 30, 5, 5))
        unidentified = read(20, [(0, 2000, 600)], other_mac, 60)
        still_unidentified = read(22, [(0, 2200, 620)], other_mac, 60)
        self.assertEqual(asmond.io_stats_from_snapshots(reset, unidentified), asmond.IoStats(None, None, 0, 0))
        self.assertEqual(asmond.io_stats_from_snapshots(unidentified, still_unidentified), asmond.IoStats(None, None, 0, 0))

    def test_io_readers_survive_partial_failure_with_independent_timing(self) -> None:
        def snapshot(counter, *, net_at=None, disk_at=None):
            calls = []
            def run(command, **_kwargs):
                calls.append(command[0])
                if command[0] == asmond_system.IOREG_PATH:
                    if disk_at is None:
                        return subprocess.CompletedProcess(command, 1, b"", b"")
                    payload = plistlib.dumps([{
                        "IOObjectClass": "IOBlockStorageDriver", "IORegistryEntryID": 17,
                        "Statistics": {"Bytes (Read)": counter, "Bytes (Write)": counter},
                    }])
                else:
                    if net_at is None:
                        return subprocess.CompletedProcess(command, 1, b"", b"")
                    payload = f"header\nen0 1500 <Link#4> 00:00:00:00:00:01 1 0 {counter} 1 0 {counter} 0\n".encode()
                return subprocess.CompletedProcess(command, 0, payload, b"")

            with mock.patch.object(asmond_metrics_memory.time, "monotonic", side_effect=[
                stamp for stamp in (net_at, disk_at) if stamp is not None
            ]):
                result = asmond_metrics_memory.read_io_snapshot(run)
            self.assertEqual(calls, [asmond_system.NETSTAT_PATH, asmond_system.IOREG_PATH])
            return result

        both = snapshot(100, net_at=10, disk_at=11)
        disk_only = snapshot(160, disk_at=13)
        self.assertEqual(disk_only.failed_readers, ("network",))
        self.assertEqual(asmond.io_stats_from_snapshots(both, disk_only), asmond.IoStats(30, 30, None, None))
        recovered = snapshot(180, net_at=14, disk_at=14.5)
        self.assertEqual(asmond.io_stats_from_snapshots(disk_only, recovered), asmond.IoStats(20 / 1.5, 20 / 1.5, None, None))
        net_only = snapshot(200, net_at=15)
        self.assertEqual(net_only.failed_readers, ("disk",))
        self.assertEqual(asmond.io_stats_from_snapshots(recovered, net_only), asmond.IoStats(None, None, 20, 20))
        missing = snapshot(220)
        self.assertEqual(set(missing.failed_readers), {"disk", "network"})
        self.assertEqual(asmond.io_stats_from_snapshots(net_only, missing), asmond.IoStats())
        delayed = snapshot(240, net_at=16, disk_at=22)
        self.assertEqual(asmond.io_stats_from_snapshots(recovered, delayed, max_gap_s=5), asmond.IoStats(None, None, 30, 30))

    def test_io_failures_raise_instead_of_becoming_zero_counters(self) -> None:
        def failed_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, b"", b"denied")

        with self.assertRaises(RuntimeError):
            asmond_metrics_memory.read_disk_counters(run=failed_run)
        with self.assertRaises(RuntimeError):
            asmond_metrics_memory.read_network_bytes(run=failed_run)

    def test_io_recovery_uses_last_valid_baseline(self) -> None:
        previous = asmond.IoSnapshot(timestamp=10.0, disk_read_bytes=1_000_000)
        recovered = asmond.IoSnapshot(timestamp=12.0, disk_read_bytes=1_001_000)
        stats = asmond.io_stats_from_snapshots(previous, recovered)
        self.assertEqual(stats.disk_read_bps, 500.0)


class SystemMetricsTests(IsolatedTestCase):
    def setUp(self):
        patcher = mock.patch.object(asmond.MemoryBandwidthSampler, "read", return_value=asmond.MemoryBandwidthStats())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cpu_usage_from_mach_snapshots_uses_user_system_and_nice(self) -> None:
        previous = asmond_cpu.CpuLoadSnapshot((100, 200, 300, 400))
        current = asmond_cpu.CpuLoadSnapshot((120, 230, 380, 410))
        self.assertAlmostEqual(asmond_cpu.cpu_usage_from_snapshots(previous, current) or 0.0, 42.85714, places=4)

    def test_cpu_usage_from_mach_snapshots_rejects_empty_or_wrapped_deltas(self) -> None:
        previous = asmond_cpu.CpuLoadSnapshot((100, 200, 300, 400))
        self.assertIsNone(asmond_cpu.cpu_usage_from_snapshots(previous, previous))
        self.assertIsNone(asmond_cpu.cpu_usage_from_snapshots(previous, asmond_cpu.CpuLoadSnapshot((99, 200, 300, 400))))

    def test_system_cpu_usage_overrides_only_intel_global_average(self) -> None:
        intel = asmond.MetricSample(telemetry_source="intel", cpu_usage_pct=90.0)
        apple = asmond.MetricSample(telemetry_source="apple", cpu_usage_pct=90.0)
        self.assertTrue(asmond.apply_system_cpu_usage(intel, 25.0))
        self.assertFalse(asmond.apply_system_cpu_usage(apple, 25.0))
        self.assertEqual(intel.cpu_usage_pct, 25.0)
        self.assertEqual(intel.cpu_usage_source, "mach")
        self.assertEqual(apple.cpu_usage_pct, 90.0)

    def test_history_latest_cpu_usage_can_follow_side_override(self) -> None:
        history = asmond.History(4)
        sample = asmond.MetricSample(telemetry_source="intel", cpu_usage_pct=90.0)
        history.add(sample)
        self.assertEqual(list(history.cpu_usage), [90.0])
        self.assertTrue(asmond.apply_system_cpu_usage(sample, 25.0))
        history.update_latest_cpu_usage(asmond.current_cpu_usage(sample))
        self.assertEqual(list(history.cpu_usage), [25.0])

    def test_side_poll_state_tracks_sampler_interval_and_revision(self) -> None:
        state = asmond.SideMetricsPollState()
        self.assertEqual(state.snapshot(), (False, False, 1.0, 0))
        state.update(True, False, 10.0)
        self.assertEqual(state.snapshot(), (True, False, 10.0, 1))
        state.update(True, False, 10.0)
        self.assertEqual(state.snapshot(), (True, False, 10.0, 1))
        state.update(True, True, 0.01)
        self.assertEqual(state.snapshot(), (True, True, 0.1, 2))

    def test_read_memory_stats_combines_vm_stat_pressure_and_swap(self) -> None:
        vm_stat = """Mach Virtual Memory Statistics: (page size of 4096 bytes)
Pages free:                               100.
Pages active:                             200.
Pages speculative:                         50.
Pages wired down:                          80.
Pages purgeable:                           10.
File-backed pages:                         60.
Pages occupied by compressor:              40.
"""
        pressure = "System-wide memory free percentage: 73%\n"
        swap = "total = 2.00G  used = 512.00M  free = 1.50G  (encrypted)\n"

        def fake_run(command, **kwargs):
            if command[:3] == [asmond_system.SYSCTL_PATH, "-n", "hw.memsize"]:
                return subprocess.CompletedProcess(command, 0, str(4096 * 1000).encode(), b"")
            if command == [asmond_system.SYSCTL_PATH, "-n", "kern.memorystatus_vm_pressure_level"]:
                return subprocess.CompletedProcess(command, 0, b"1\n", b"")
            if command == [asmond_system.VM_STAT_PATH]:
                return subprocess.CompletedProcess(command, 0, vm_stat.encode(), b"")
            if command == [asmond_system.MEMORY_PRESSURE_PATH]:
                return subprocess.CompletedProcess(command, 0, pressure.encode(), b"")
            if command[:3] == [asmond_system.SYSCTL_PATH, "-n", "vm.swapusage"]:
                return subprocess.CompletedProcess(command, 0, swap.encode(), b"")
            return subprocess.CompletedProcess(command, 1, b"", b"")

        stats = asmond_metrics_memory.read_memory_stats(run=fake_run)
        self.assertEqual(stats.total_bytes, 4096 * 1000)
        self.assertEqual(stats.free_bytes, 100 * 4096)
        self.assertEqual(stats.file_backed_bytes, 60 * 4096)
        self.assertEqual(stats.speculative_bytes, 50 * 4096)
        self.assertEqual(stats.used_bytes, 840 * 4096)
        self.assertEqual(stats.cached_bytes, 70 * 4096)
        self.assertEqual(stats.reclaimable_bytes, 170 * 4096)
        self.assertEqual(stats.active_bytes, 200 * 4096)
        self.assertEqual(stats.wired_bytes, 80 * 4096)
        self.assertEqual(stats.compressed_bytes, 40 * 4096)
        self.assertEqual(stats.system_free_pct, 73.0)
        self.assertEqual(stats.pressure_state, "Normal")
        self.assertEqual(stats.swap_used_bytes, 512 * 1024**2)

    def test_reclaim_does_not_count_speculative_file_cache_twice(self) -> None:
        for page_size in (4096, 16384):
            for speculative in (0, 8, 20):
                stats = asmond.MemoryStats(total_bytes=100 * page_size)
                asmond_metrics_memory.apply_vm_stat(stats, f"""Mach Virtual Memory Statistics: (page size of {page_size} bytes)
Pages free: 10.
Pages speculative: {speculative}.
File-backed pages: 20.
Pages purgeable: 3.
""")
                with self.subTest(page_size=page_size, speculative=speculative):
                    self.assertEqual(stats.free_bytes, 10 * page_size)
                    self.assertEqual(stats.cached_bytes, 23 * page_size)
                    # Moving a file-backed page onto the speculative queue
                    # cannot create another reclaimable physical page.
                    self.assertEqual(stats.reclaimable_bytes, 33 * page_size)
                    self.assertEqual(stats.physical_used_bytes, (90 - speculative) * page_size)

    def test_reclaim_can_be_known_without_a_separate_speculative_counter(self) -> None:
        stats = asmond.MemoryStats(total_bytes=100 * 4096)
        asmond_metrics_memory.apply_vm_stat(stats, """Mach Virtual Memory Statistics: (page size of 4096 bytes)
Pages free: 10.
File-backed pages: 20.
Pages purgeable: 3.
""")
        self.assertEqual(stats.reclaimable_bytes, 33 * 4096)
        self.assertIsNone(stats.physical_used_bytes)
        stats.vm_pages.pop("file-backed pages")
        self.assertIsNone(stats.reclaimable_bytes)

    def test_missing_vm_stat_keeps_known_ram_swap_and_pressure_separate(self) -> None:
        def read(vm_stat, pressure):
            def run(command, **kwargs):
                if command == [asmond_system.SYSCTL_PATH, "-n", "kern.memorystatus_vm_pressure_level"]:
                    return subprocess.CompletedProcess(command, 1, b"", b"unavailable")
                if command == [asmond_system.VM_STAT_PATH] and vm_stat is None:
                    raise subprocess.TimeoutExpired(command, 1)
                response = {
                    "hw.memsize": b"17179869184",
                    "vm.swapusage": b"total = 0.00M used = 0.00M free = 0.00M",
                    asmond_system.VM_STAT_PATH: vm_stat,
                    asmond_system.MEMORY_PRESSURE_PATH: pressure,
                }[command[-1]]
                return subprocess.CompletedProcess(command, 0 if response is not None else 1, response or b"", b"")
            return asmond_metrics_memory.read_memory_stats(run=run)

        missing = read(None, None)
        self.assertEqual(asmond.memory_to_report_dict(missing), {
            "total": "16.0 GiB", "used": "n/a", "used_pct": "n/a", "pressure": "n/a", "swap_used": "0 B",
        })
        window = LayoutTests.RecordingWindow(20, 60)
        asmond.draw_memory_section(window, 0, 0, 16, 56, missing, None, LayoutTests.dashboard_colors())
        self.assertIn("n/a", window.rendered())
        self.assertNotIn("100%", window.rendered())
        independent = read(None, b"System-wide memory free percentage: 73%")
        self.assertEqual(asmond.memory_to_report_dict(independent)["pressure"], "27%")
        self.assertIsNone(independent.used_bytes)
        partial = read(b"Mach Virtual Memory Statistics: (page size of 4096 bytes)\nPages active: 0.\nPages wired down: 0.\n", None)
        self.assertEqual(asmond.memory_to_report_dict(partial)["used"], "n/a")
        zero = read(b"Mach Virtual Memory Statistics: (page size of 4096 bytes)\nPages free: 4194304.\nFile-backed pages: 0.\n", None)
        self.assertEqual(asmond.memory_to_report_dict(zero)["used"], "0 B")
        self.assertIsNone(zero.pressure_pct)

    @mock.patch.object(asmond, "read_cpu_load_snapshot", new=lambda: asmond.CpuLoadSnapshot((0, 0, 0, 0)))
    def test_side_worker_skips_hidden_io_and_process_polling(self) -> None:
        calls = {"io": 0, "processes": 0}
        started = threading.Event()
        old_read_io = asmond.read_io_snapshot
        old_read_processes = asmond.read_processes
        old_read_memory = asmond.read_memory_stats
        old_read_charge = asmond.read_charge_stats

        def fake_read_io() -> asmond.IoSnapshot:
            calls["io"] += 1
            return asmond.IoSnapshot(timestamp=time.monotonic())

        def fake_read_processes() -> list[asmond.ProcessInfo]:
            calls["processes"] += 1
            return []

        try:
            asmond.read_io_snapshot = fake_read_io
            asmond.read_processes = fake_read_processes
            asmond.read_memory_stats = lambda: asmond.MemoryStats()
            def charge(*_, **__):
                started.set()
                return asmond.BatteryStats(), asmond.UsbCStats()
            asmond.read_charge_stats = charge
            updates: queue.Queue[asmond.SideMetricsUpdate] = queue.Queue()
            stop = threading.Event()
            poll_state = asmond.SideMetricsPollState(poll_io=False, poll_processes=False)
            worker = threading.Thread(target=asmond.side_metrics_worker, args=(updates, stop, poll_state))
            worker.start()
            self.assertTrue(started.wait(timeout=1.0))
            stop.set()
            worker.join(timeout=1.0)
            self.assertEqual(calls["io"], 0)
            self.assertEqual(calls["processes"], 0)
        finally:
            asmond.read_io_snapshot = old_read_io
            asmond.read_processes = old_read_processes
            asmond.read_memory_stats = old_read_memory
            asmond.read_charge_stats = old_read_charge

    def test_side_worker_restarts_cpu_and_io_baselines_after_wall_clock_gap(self) -> None:
        wall, monotonic, polls = 1000.0, 10.0, 0

        def advance(_timeout):
            nonlocal wall, monotonic, polls
            polls += 1
            monotonic += 2.0
            wall += 22.0 if polls == 2 else 2.0
            return polls == 4

        stop = mock.Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = advance
        updates = queue.Queue()
        poll_state = asmond.SideMetricsPollState(poll_io=True, sample_interval_s=2.0)
        with (
            mock.patch.object(asmond.time, "time", side_effect=lambda: wall),
            mock.patch.object(asmond.time, "monotonic", side_effect=lambda: monotonic),
            mock.patch.object(asmond, "read_memory_stats", return_value=asmond.MemoryStats()),
            mock.patch.object(asmond, "read_charge_stats", return_value=(asmond.BatteryStats(), asmond.UsbCStats())) as charge,
            mock.patch.object(asmond, "read_cpu_load_snapshot", side_effect=lambda: asmond.CpuLoadSnapshot(
                (100 + 10 * polls, 100 + 20 * polls, 100 + 70 * polls, 100), monotonic,
            )),
            mock.patch.object(asmond, "read_io_snapshot", side_effect=lambda: asmond.IoSnapshot(
                timestamp=monotonic, disk_read_bytes=(100, 200, 10000, 10100)[polls],
            )),
        ):
            asmond.side_metrics_worker(updates, stop, poll_state)
        caches = [call.args[0] for call in charge.call_args_list]
        self.assertEqual(len(caches), 4)
        self.assertIs(caches[0], caches[1])
        self.assertIsNot(caches[1], caches[2])
        self.assertIs(caches[2], caches[3])
        seen = list(updates.queue)
        self.assertEqual(
            [(update.observation_epoch, update.cpu_usage_pct) for update in seen if "cpu" in update.recovered],
            [(0, None), (0, 30.0), (1, None), (1, 30.0)],
        )
        self.assertEqual(
            [(update.observation_epoch, update.io_stats.disk_read_bps) for update in seen if update.io_stats is not None],
            [(0, None), (0, 50.0), (1, None), (1, 50.0)],
        )

    def test_sampler_retry_uses_bounded_exponential_backoff(self) -> None:
        retry = asmond.SamplerRetryState(base_delay_s=0.5, max_delay_s=2.0)
        self.assertEqual(retry.schedule(now=10.0), 0.5)
        self.assertFalse(retry.ready(now=10.49))
        self.assertTrue(retry.ready(now=10.5))
        self.assertEqual(retry.schedule(now=20.0), 1.0)
        self.assertEqual(retry.schedule(now=30.0), 2.0)
        self.assertEqual(retry.schedule(now=40.0), 2.0)
        retry.reset()
        self.assertFalse(retry.ready(now=100.0))

    def test_power_average_uses_elapsed_time_not_sample_count(self) -> None:
        history = asmond.History(10)
        history.add(asmond.MetricSample(cpu_power_mw=100.0), now=10.0)
        history.add(asmond.MetricSample(cpu_power_mw=300.0), now=35.0)
        history.add(asmond.MetricSample(cpu_power_mw=500.0), now=45.0)
        self.assertEqual(asmond.avg_power_window(history, history.cpu_power, window_s=30.0, now=45.0), 400.0)


class BandwidthParsingTests(IsolatedTestCase):
    def test_bandwidth_counters_from_plist(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "bandwidth_counters": [
                    {"name": "CPU", "value": 12_500_000_000},
                    {"name": "GPU", "value": 3_250_000_000},
                    {"name": "ANE0", "value": 750_000_000},
                    {"name": "DRAM", "value": 20_000_000_000},
                ]
            }
        )
        self.assertAlmostEqual(sample.memory_bandwidth_gbps["CPU"], 12.5)
        self.assertAlmostEqual(sample.memory_bandwidth_gbps["GPU"], 3.25)
        self.assertAlmostEqual(sample.memory_bandwidth_gbps["ANE"], 0.75)
        self.assertAlmostEqual(sample.memory_bandwidth_gbps["DRAM"], 20.0)

    def test_bandwidth_labels_combine_multiple_ane_counters(self) -> None:
        counters = asmond.bandwidth_counters_from_plist(
            {
                "bandwidth_counters": [
                    {"name": "ANE0", "value": 1_000_000_000},
                    {"name": "ANE1", "value": 2_000_000_000},
                ]
            }
        )
        self.assertEqual(counters, {"ANE": 3.0})


class PowermetricsFixtureTests(IsolatedTestCase):
    def test_explicit_temperature_units_never_trigger_magnitude_reinterpretation(self):
        for value in (150, 255, 300, 3000, "150 C", "300°C", "255 Celsius", "30 invalid"):
            with self.subTest(value=value):
                self.assertIsNone(asmond_powermetrics.as_temp_c("cpu_die", value))
                sample = asmond.sample_from_plist({"smc": {"cpu_die": value}})
                self.assertIsNone(sample.temp_max_c)
        for value, expected in (("32 F", 0), ("273.15 K", 0), ("300000 mK", 26.85), ("30000 mC", 30), ("140 C", 140)):
            with self.subTest(value=value):
                self.assertAlmostEqual(asmond_powermetrics.as_temp_c("cpu_die", value), expected)
        for suffix, value in (("k", 303.15), ("mk", 303150), ("mc", 30000), ("f", 86)):
            self.assertAlmostEqual(asmond_powermetrics.as_temp_c(f"cpu_die_{suffix}", value), 30)

    def test_explicit_frequency_fields_and_units_are_independent_of_magnitude(self):
        for hz in (0, 99999, 100000, 100001, 2500000000):
            with self.subTest(hz=hz):
                sample = asmond.sample_from_plist({"gpu": {"freq_hz": hz}})
                self.assertAlmostEqual(sample.gpu_freq_mhz, hz / 1e6)
        for value, expected in (("1 GHz", 1000), ("100 MHz", 100), ("1000 kHz", 1), ("100 Hz", .0001)):
            self.assertAlmostEqual(asmond_powermetrics.as_mhz("freq_hz", value), expected)
        self.assertIsNone(asmond_powermetrics.as_mhz("freq_mhz", "100 rpm"))
        self.assertIsNone(asmond_powermetrics.as_mhz("freq_hz", -1))

    def test_invalid_thermal_status_is_unknown_without_independent_valid_source(self):
        for key in ("cpu_prochot", "gpu_plimit", "cpu_throttled", "cpu_limit"):
            for value in (-1, float("nan"), float("inf"), "unavailable", "-1", None):
                with self.subTest(key=key, value=value):
                    self.assertIsNone(asmond.sample_from_plist({"smc": {key: value}}).throttled)
                    self.assertFalse(asmond.sample_from_plist({"thermal_pressure": "Nominal", "smc": {key: value}}).throttled)
                    self.assertTrue(asmond.sample_from_plist({"smc": {key: value, "cpu_prochot_active": True}}).throttled)
            for value, expected in ((0, False), (False, False), ("inactive", False), (1, True), (True, True)):
                self.assertEqual(asmond.sample_from_plist({"smc": {key: value}}).throttled, expected)

    def test_combined_power_keeps_milliwatts_across_magnitude_and_interval_boundaries(self):
        for value in (0, 0.125, 5.18, 99, 99.999, 100, 101, 100000):
            for interval in (0.5, 1, 10):
                with self.subTest(value=value, interval=interval):
                    sample = asmond.sample_from_plist({"processor": {"combined_power": value}}, interval_s=interval)
                    self.assertEqual(sample.soc_power_mw, value)
        for raw, expected in (("5.18 W", 5180), ("5.18 mW", 5.18), ("5180 uw", 5.18)):
            with self.subTest(raw=raw):
                sample = asmond.sample_from_plist({"processor": {"combined_power": raw}})
                self.assertAlmostEqual(sample.soc_power_mw, expected)
        for value in (-1, True, float("nan"), float("inf"), "5 joules", "5 mws", "5 unknown"):
            with self.subTest(invalid=value):
                self.assertIsNone(asmond.sample_from_plist({"processor": {"combined_power": value}}).soc_power_mw)

    def test_explicit_power_units_take_precedence_and_watt_fields_keep_their_schema(self):
        import asmond_powermetrics
        for value, expected in ((5, 5000), ("5 W", 5000), ("500 mW", 500), ("500 uw", 0.5)):
            self.assertEqual(asmond_powermetrics.watts_value_to_mw(value), expected)
        self.assertEqual(asmond_powermetrics.as_mw("cpu_power_w", "500 mW"), 500)
        self.assertEqual(asmond_powermetrics.as_mw("cpu_power_mw", "5 W"), 5000)
        for value in ("5 joules", "5 mws", "5 unknown", 1e308):
            self.assertIsNone(asmond_powermetrics.watts_value_to_mw(value))

    def test_real_m2_plist_power_units_match_components_and_elapsed_energy(self):
        rows = json.loads((Path(__file__).parent / "tests/fixtures/apple_silicon_power_units.json").read_text())
        self.assertEqual(len(rows), 5)
        for row in rows:
            p = row["processor"]
            sample = asmond.sample_from_plist(row, interval_s=10)
            self.assertEqual(sample.soc_power_mw, p["combined_power"])
            self.assertAlmostEqual(sample.soc_power_mw, sum(p[name] for name in ("cpu_power", "gpu_power", "ane_power")), delta=0.01)
            self.assertAlmostEqual(sample.soc_power_mw, sample.cpu_power_mw + sample.gpu_power_mw + sample.ane_power_mw, delta=0.01)

    def test_apple_silicon_fixture_parses_structured_sample(self) -> None:
        fixture = Path(__file__).parent / "tests" / "fixtures" / "apple_silicon_sample.plist"
        sample = asmond.sample_from_plist(plistlib.loads(fixture.read_bytes()), interval_s=0.5)

        self.assertAlmostEqual(sample.cpu_power_mw or 0.0, 500.0)
        self.assertAlmostEqual(sample.gpu_power_mw or 0.0, 200.0)
        self.assertEqual(sample.ane_power_mw, 0.0)
        self.assertAlmostEqual(sample.soc_power_mw or 0.0, 700.0)
        self.assertAlmostEqual(sample.e_usage_pct or 0.0, 25.0)
        self.assertAlmostEqual(sample.p_usage_pct or 0.0, 50.0)
        self.assertAlmostEqual(sample.cpu_usage_pct or 0.0, 37.5)
        self.assertAlmostEqual(sample.gpu_usage_pct or 0.0, 10.0)
        self.assertAlmostEqual(sample.e_freq_mhz or 0.0, 1800.0)
        self.assertAlmostEqual(sample.p_freq_mhz or 0.0, 3200.0)
        self.assertAlmostEqual(sample.gpu_freq_mhz or 0.0, 600.0)
        self.assertAlmostEqual(sample.soc_temp_c or 0.0, 37.3)
        self.assertAlmostEqual(sample.temp_max_c or 0.0, 38.4)
        self.assertEqual(sample.thermal_pressure, "Nominal")
        self.assertEqual(
            [(core.label, round(core.usage_pct or 0.0)) for core in sample.cores],
            [("P6", 55), ("P7", 45), ("E0", 20), ("E1", 30)],
        )
        self.assertEqual(sample.memory_bandwidth_gbps, {"CPU": 1.5, "DRAM": 3.0})

    def test_intel_partial_sample_keeps_live_gpu_and_never_uses_state_table(self):
        fixture = Path(__file__).parent / "tests/fixtures/intel_macmini_sample.plist"
        raw = plistlib.loads(fixture.read_bytes())
        raw["processor"]["invalid"] = True
        sample = asmond.sample_from_plist(raw)
        self.assertEqual(sample.telemetry_source, "intel")
        self.assertIsNone(sample.cpu_power_mw)
        self.assertAlmostEqual(sample.gpu_usage_pct, 0.0680779)
        self.assertEqual(sample.gpu_freq_mhz, 750)
        raw["GPU"][0]["name"] = "AMD"
        sample = asmond.sample_from_plist(raw)
        self.assertIsNone(sample.gpu_freq_mhz)
        self.assertIsNone(sample.gpu_usage_pct)
        self.assertIsNone(asmond.sample_from_plist({"gpu": {"p_states": [{"frequency": 1100}]}}).gpu_freq_mhz)

    def test_intel_macmini_fixture_parses_supported_fields(self) -> None:
        fixture = Path(__file__).parent / "tests" / "fixtures" / "intel_macmini_sample.plist"
        sample = asmond.sample_from_plist(plistlib.loads(fixture.read_bytes()), interval_s=1.0)

        self.assertEqual(sample.telemetry_source, "intel")
        self.assertAlmostEqual(sample.soc_power_mw or 0.0, 5417.14, places=2)
        self.assertAlmostEqual(sample.cpu_power_mw or 0.0, 2406.56, places=2)
        self.assertAlmostEqual(sample.gpu_power_mw or 0.0, 4.81177, places=5)
        self.assertAlmostEqual(sample.cpu_usage_pct or 0.0, 16.48368, places=4)
        self.assertAlmostEqual(sample.gpu_usage_pct or 0.0, 0.0680779, places=6)
        self.assertAlmostEqual(sample.p_freq_mhz or 0.0, 2236.85, places=2)
        self.assertAlmostEqual(sample.gpu_freq_mhz or 0.0, 750.0)
        self.assertEqual(sample.thermal_pressure, "Nominal")
        self.assertIsNone(sample.soc_temp_c)
        self.assertFalse(sample.throttled)
        self.assertEqual(sample.throttle_reasons, [])
        self.assertEqual(
            sample.performance_limit_reasons,
            ["CPU LIMIT MAX_TURBO_LIMIT", "CPU LIMIT TURBO_ATTENUATION"],
        )
        self.assertEqual([core.label for core in sample.cores], ["C0", "C1", "C2", "C3", "C4", "C5"])
        self.assertEqual(asmond.clock_panel_rows(sample)[:2], [("CPU", "2.24 GHz"), ("GPU", "750 MHz")])

    def test_intel_macbookair_fixture_parses_smc_without_false_throttling(self) -> None:
        fixture = Path(__file__).parent / "tests" / "fixtures" / "intel_macbookair_charging_sample.plist"
        sample = asmond.sample_from_plist(plistlib.loads(fixture.read_bytes()), interval_s=1.0)

        self.assertEqual(sample.telemetry_source, "intel")
        self.assertAlmostEqual(sample.soc_power_mw or 0.0, 3521.96, places=2)
        self.assertAlmostEqual(sample.cpu_usage_pct or 0.0, 24.09805, places=4)
        self.assertAlmostEqual(sample.gpu_usage_pct or 0.0, 1.2749, places=4)
        self.assertAlmostEqual(sample.soc_temp_c or 0.0, 80.71, places=2)
        self.assertAlmostEqual(sample.temp_max_c or 0.0, 80.71, places=2)
        self.assertEqual(sample.fan_rpm, 1196.0)
        self.assertFalse(sample.throttled)
        self.assertEqual(sample.throttle_reasons, [])
        self.assertEqual(
            sample.performance_limit_reasons,
            ["CPU LIMIT MAX_TURBO_LIMIT", "RING LIMIT VR_ICCMAX"],
        )

    def test_temperature_fallback_ignores_limits_battery_and_adapter(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "soc_die_temperature": "309.15 K",
                "battery_temperature": "99 C",
                "adapter_temperature": "100 C",
                "soc_temp_limit": "110 C",
                "thermal_target_temperature": "85 C",
            }
        )
        self.assertAlmostEqual(sample.soc_temp_c or 0.0, 36.0)
        self.assertAlmostEqual(sample.temp_max_c or 0.0, 36.0)

    def test_throttle_reasons_are_limited_and_mark_sample_throttled(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "thermal_pressure": "Nominal",
                "cpu_throttle": 1,
                "gpu_limit": True,
                "ane_limit": "active",
                "extra_limit": 2,
                "ignored_limit": 0,
            }
        )
        self.assertTrue(sample.throttled)
        self.assertEqual(len(sample.throttle_reasons), 4)
        self.assertTrue(any("cpu throttle" in reason for reason in sample.throttle_reasons))
        self.assertFalse(any("ignored limit" in reason for reason in sample.throttle_reasons))

    def test_invalid_powermetrics_blocks_are_not_reported_as_live_values(self) -> None:
        invalid_sample = asmond.sample_from_plist(
            {"invalid": True, "processor": {"cpu_energy": 1000, "combined_power": 5}},
            interval_s=1.0,
        )
        self.assertIsNone(invalid_sample.cpu_power_mw)
        self.assertIsNone(invalid_sample.soc_power_mw)
        self.assertIn("marked the sample invalid", invalid_sample.warning or "")
        self.assertGreater(invalid_sample.raw_keys, 0)
        self.assertFalse(asmond.metric_sample_has_telemetry(invalid_sample))
        invalid_sample.cpu_temp_avg_c = 42.0
        invalid_sample.temp_max_c = 43.0
        self.assertTrue(asmond.metric_sample_has_telemetry(invalid_sample))
        self.assertFalse(asmond.powermetrics_sample_is_usable(invalid_sample))

        partial = asmond.sample_from_plist(
            {
                "processor": {"cpu_energy": 1000, "gpu_energy": 200},
                "gpu": {"invalid": True, "idle_ratio": 0.0, "freq_hz": 1_000_000_000},
            },
            interval_s=1.0,
        )
        self.assertEqual(partial.cpu_power_mw, 1000.0)
        self.assertEqual(partial.gpu_power_mw, 200.0)
        self.assertIsNone(partial.gpu_usage_pct)
        self.assertIn("1 invalid block", partial.warning or "")
        self.assertTrue(asmond.metric_sample_has_telemetry(partial))
        self.assertTrue(asmond.powermetrics_sample_is_usable(partial))

        self.assertFalse(asmond.powermetrics_sample_is_usable(asmond.sample_from_plist({})))

    def test_ane_power_is_not_presented_as_measured_utilization(self) -> None:
        sample = asmond.sample_from_plist({"ane_power": 4000})

        self.assertEqual(sample.ane_power_mw, 4000.0)
        self.assertIsNone(sample.ane_usage_pct)

    def test_negative_and_nonfinite_telemetry_is_rejected(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {"cpu_energy": -10, "combined_power": -5},
                "gpu": {"idle_ratio": -1, "freq_hz": -1},
                "cpu_power": float("inf"),
            }
        )
        self.assertIsNone(sample.cpu_power_mw)
        self.assertIsNone(sample.soc_power_mw)
        self.assertIsNone(sample.gpu_usage_pct)
        self.assertIsNone(sample.gpu_freq_mhz)

    def test_elapsed_ns_controls_energy_power_conversion(self) -> None:
        sample = asmond.sample_from_plist(
            {"elapsed_ns": 2_000_000_000, "processor": {"cpu_energy": 1000}},
            interval_s=1.0,
        )
        self.assertEqual(sample.cpu_power_mw, 500.0)

    def test_positive_elapsed_windows_are_not_replaced_or_clamped(self) -> None:
        for seconds in (0.0005, 119.999, 120.0, 120.001, 360.0, 3600.0, 5400.0):
            with self.subTest(seconds=seconds):
                sample = asmond.sample_from_plist({
                    "elapsed_ns": seconds * 1_000_000_000,
                    "processor": {"cpu_energy": 1000 * seconds, "gpu_energy": 200 * seconds,
                                  "ane_energy": 50 * seconds, "combined_power": 1250},
                }, interval_s=300)
                self.assertAlmostEqual(sample.cpu_power_mw, 1000)
                self.assertAlmostEqual(sample.gpu_power_mw, 200)
                self.assertAlmostEqual(sample.ane_power_mw, 50)
                self.assertEqual(sample.soc_power_mw, 1250)
        sample = asmond.sample_from_plist({"elapsed_ns": 360_000_000_000,
                                          "processor": {"cpu_power": 1000, "gpu_power": 200, "ane_power": 50}}, interval_s=300)
        self.assertEqual((sample.cpu_power_mw, sample.gpu_power_mw, sample.ane_power_mw), (1000, 200, 50))

    def test_invalid_elapsed_time_uses_requested_interval_without_nonfinite_power(self) -> None:
        for elapsed in (None, 0, -1, float("nan"), float("inf"), False):
            with self.subTest(elapsed=elapsed):
                sample = asmond.sample_from_plist({"elapsed_ns": elapsed, "processor": {"cpu_energy": 30_000}}, interval_s=300)
                self.assertEqual(sample.cpu_power_mw, 100)
        for interval in (0, -1, float("nan"), float("inf")):
            self.assertIsNone(asmond_powermetrics.energy_counter_to_mw(1000, interval))
        self.assertIsNone(asmond_powermetrics.energy_counter_to_mw(1e308, 1e-10))
        self.assertEqual(asmond_powermetrics.energy_counter_to_mw(0, 0.0005), 0)

    def test_static_and_intel_performance_limits_do_not_infer_throttling(self) -> None:
        static = asmond.sample_from_plist(
            {"thermal_pressure": "Nominal", "soc_temp_limit": "110 C", "plimit_hz": 3_000_000_000}
        )
        self.assertFalse(static.throttled)
        self.assertEqual(static.throttle_reasons, [])

        active = asmond.sample_from_plist(
            {
                "thermal_pressure": "Nominal",
                "processor": {
                    "packages": [
                        {"perf_limit_reasons": ["CPU LIMIT THERMAL", "CPU LIMIT TURBO_ATTENUATION"]}
                    ]
                },
            }
        )
        self.assertFalse(active.throttled)
        self.assertEqual(active.throttle_reasons, [])
        self.assertEqual(
            active.performance_limit_reasons,
            ["CPU LIMIT THERMAL", "CPU LIMIT TURBO_ATTENUATION"],
        )

        ordinary_intel_limits = asmond.sample_from_plist(
            {
                "thermal_pressure": "Nominal",
                "processor": {
                    "packages": [
                        {"perf_limit_reasons": ["CPU LIMIT MAX_TURBO_LIMIT", "RING LIMIT VR_ICCMAX"]}
                    ]
                },
            }
        )
        self.assertFalse(ordinary_intel_limits.throttled)
        self.assertEqual(ordinary_intel_limits.throttle_reasons, [])
        self.assertEqual(
            ordinary_intel_limits.performance_limit_reasons,
            ["CPU LIMIT MAX_TURBO_LIMIT", "RING LIMIT VR_ICCMAX"],
        )

    def test_only_real_pressure_or_explicit_throttle_signals_mark_throttling(self) -> None:
        moderate = asmond.sample_from_plist(
            {"thermal_pressure": "Moderate", "smc": {"cpu_thermal_level": 61}}
        )
        serious = asmond.sample_from_plist({"thermal_pressure": "Serious"})
        explicit = asmond.sample_from_plist({"thermal_pressure": "Nominal", "cpu_throttle": 1})

        self.assertFalse(moderate.throttled)
        self.assertEqual(moderate.throttle_reasons, [])
        self.assertTrue(serious.throttled)
        self.assertEqual(serious.throttle_reasons, [])
        self.assertTrue(explicit.throttled)
        self.assertEqual(explicit.throttle_reasons, ["cpu throttle"])

    def test_active_smc_prochot_marks_sample_throttled(self) -> None:
        sample = asmond.sample_from_plist(
            {"thermal_pressure": "Nominal", "smc": {"cpu_prochot": True, "cpu_thermal_level": 1}}
        )
        self.assertTrue(sample.throttled)
        self.assertTrue(any("prochot" in reason for reason in sample.throttle_reasons))

    def test_temperature_fallback_uses_tokens_and_deduplicates_aliases(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "attempt_count": 50,
                "thermal_sensors": [
                    {"name": "CPU die", "temperature": 40, "value": 80},
                ],
            }
        )
        self.assertEqual(sample.soc_temp_c, 40.0)
        self.assertEqual(sample.temp_max_c, 40.0)

    def test_cpu_id_zero_is_not_replaced_by_position(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "clusters": [
                        {"name": "P cluster", "cpus": [{"cpu": 7, "idle_ratio": 0.5}]},
                        {"name": "E cluster", "cpus": [{"cpu": 0, "idle_ratio": 0.8}]},
                    ]
                }
            }
        )
        self.assertEqual([core.label for core in sample.cores], ["P7", "E0"])

    def test_intel_processor_fields_parse_targeted_sample(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "thermal_pressure": "Moderate",
                "processor": {
                    "package_watts": 6.10,
                    "cpu_watts": 2.96,
                    "igpu_watts": 0.057,
                    "dram_watts": 0.738,
                    "freq_hz": 2_170_000_000,
                    "packages": [
                        {
                            "average_num_cores": 1.8,
                            "cores_active_ratio": 0.35,
                            "gpu_active_ratio": 0.12,
                            "cores": [
                                {"core": 0, "c_state_ratio": 0.80, "cpus": [{"cpu": 0, "freq_hz": 2_100_000_000}]},
                                {"core": 1, "c_state_ratio": 0.60, "cpus": [{"cpu": 1, "freq_hz": 2_240_000_000}]},
                            ],
                        }
                    ],
                },
                "GPU": [
                    {
                        "freq_hz": 750_000_000,
                        "misc_counters": {
                            "GPU Busy                      :": "18.5%",
                        }
                    }
                ],
            }
        )
        self.assertAlmostEqual(sample.soc_power_mw or 0.0, 6100.0)
        self.assertAlmostEqual(sample.cpu_power_mw or 0.0, 2960.0)
        self.assertAlmostEqual(sample.gpu_power_mw or 0.0, 57.0)
        self.assertAlmostEqual(sample.cpu_usage_pct or 0.0, 30.0)
        self.assertAlmostEqual(sample.gpu_usage_pct or 0.0, 18.5)
        self.assertAlmostEqual(sample.p_freq_mhz or 0.0, 2170.0)
        self.assertAlmostEqual(sample.gpu_freq_mhz or 0.0, 750.0)
        self.assertEqual([(core.label, round(core.usage_pct or 0.0)) for core in sample.cores], [("C0", 20), ("C1", 40)])
        self.assertEqual(sample.thermal_pressure, "Moderate")

    def test_intel_average_num_cores_can_estimate_cpu_usage(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "packages": [
                        {
                            "average_num_cores": 1.5,
                            "cpus": [{"cpu": 0}, {"cpu": 1}, {"cpu": 2}, {"cpu": 3}, {"cpu": 4}, {"cpu": 5}],
                        }
                    ]
                }
            }
        )
        self.assertAlmostEqual(sample.cpu_usage_pct or 0.0, 25.0)

    def test_intel_package_active_ratio_is_fallback_when_core_rows_are_absent(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "packages": [
                        {
                            "cores_active_ratio": 0.42,
                            "gpu_active_ratio": 0.12,
                        }
                    ]
                }
            }
        )
        self.assertAlmostEqual(sample.cpu_usage_pct or 0.0, 42.0)

    def test_generic_package_list_does_not_trigger_intel_core_rows(self) -> None:
        sample = asmond.sample_from_plist({"processor": {"packages": [{"cpus": [{"cpu": 0, "active_ratio": 0.5}]}]}})
        self.assertEqual(sample.cores, [])
        self.assertIsNone(sample.cpu_usage_pct)

    def test_apple_silicon_energy_fields_take_precedence_over_intel_watt_fields(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "combined_power": 2000.0,
                    "package_watts": 9.9,
                    "cpu_energy": 250,
                    "cpu_watts": 9.9,
                    "gpu_energy": 100,
                    "igpu_watts": 9.9,
                }
            },
            interval_s=0.5,
        )
        self.assertEqual(sample.soc_power_mw, 2000.0)
        self.assertEqual(sample.cpu_power_mw, 500.0)
        self.assertEqual(sample.gpu_power_mw, 200.0)

    def test_intel_gpu_freq_prefers_live_gpu_block_over_p_states(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "package_watts": 5.0,
                    "packages": [{"gpu_active_ratio": 0.01}],
                },
                "GPU": [
                    {
                        "freq_hz": 750_000_000,
                        "p_states": [{"frequency": 1_100_000_000, "used_ratio": 0.0}],
                    }
                ],
            }
        )
        self.assertAlmostEqual(sample.gpu_freq_mhz or 0.0, 750.0)


class UsbCTests(IsolatedTestCase):
    @staticmethod
    def m4_power_source_fixture() -> dict:
        path = Path(__file__).parent / "tests" / "fixtures" / "apple_m4_magsafe_power_source.json"
        return json.loads(path.read_text())

    def test_native_m4_winning_source_identifies_magsafe_without_array_mapping(self) -> None:
        temperature = mock.patch.object(asmond.HID_TEMPS, "read_battery_temperature", return_value=None)
        temperature.start()
        self.addCleanup(temperature.stop)
        fixture = self.m4_power_source_fixture()
        battery, hpm = fixture["battery"], fixture["hpm"]
        self.assertFalse(hpm[2]["IORegistryEntryChildren"][0]["Active"])
        for controllers, ports in ((battery["PortControllerInfo"], hpm), (list(reversed(battery["PortControllerInfo"])), list(reversed(hpm)))):
            with self.subTest(reordered=ports is not hpm):
                stats = asmond.usb_c_stats_from_item(dict(battery, PortControllerInfo=controllers), ports)
                self.assertEqual(asmond.usb_to_report_dict(stats)["active_port"], "MagSafe")
                self.assertEqual(stats.active_port.role, "sink")
                # Anonymous controller telemetry still must not be attributed
                # to a physical port, even when its input identity is known.
                self.assertTrue(all(port.voltage_v is None and not port.pdo_labels for port in stats.ports))
        with mock.patch.object(asmond, "read_battery_items", return_value=battery), mock.patch.object(asmond, "read_ioreg_class_items", return_value=hpm) as read:
            _, stats = asmond.read_charge_stats(include_usb_details=False)
        self.assertEqual(stats.active_port.label, "MagSafe")
        read.assert_called_once_with("AppleHPMInterface", include_child_properties=True)

    def test_winning_source_requires_connection_and_global_input_consistency(self) -> None:
        for state in ("global-disconnected", "port-disconnected", "no-winner", "options-only"):
            with self.subTest(state=state):
                fixture = self.m4_power_source_fixture()
                battery, hpm = fixture["battery"], fixture["hpm"]
                source = hpm[2]["IORegistryEntryChildren"][0]["IORegistryEntryChildren"][0]
                if state == "global-disconnected":
                    battery["ExternalConnected"] = False
                elif state == "port-disconnected":
                    hpm[2]["ConnectionActive"] = False
                else:
                    option = source.pop("WinningPowerSourceOption")
                    if state == "options-only":
                        source["PowerSourceOptions"] = [option]
                stats = asmond.usb_c_stats_from_item(battery, hpm)
                self.assertIsNone(stats.active_port)
        fixture = self.m4_power_source_fixture()
        fixture["battery"].pop("ExternalConnected")
        stats = asmond.usb_c_stats_from_item(fixture["battery"], fixture["hpm"])
        self.assertEqual(stats.active_port.label, "MagSafe")

    def test_winning_source_rejects_conflicting_parent_or_invalid_option(self) -> None:
        changes = (
            ("ParentPortNumber", 2), ("ParentBuiltInPortType", 2),
            ("ParentFeatureType", 2), ("WinningPowerSourceOption", {}),
            ("WinningPowerSourceOption", {"Voltage (mV)": 0, "Max Current (mA)": 2480}),
            ("WinningPowerSourceOption", {"Voltage (mV)": 12000, "Max Current (mA)": -1}),
        )
        for key, value in changes:
            with self.subTest(key=key, value=value):
                fixture = self.m4_power_source_fixture()
                feature = fixture["hpm"][2]["IORegistryEntryChildren"][0]
                feature["IORegistryEntryChildren"][0][key] = value
                stats = asmond.usb_c_stats_from_item(fixture["battery"], fixture["hpm"])
                self.assertIsNone(stats.active_port)
        fixture = self.m4_power_source_fixture()
        fixture["hpm"][2]["IORegistryEntryChildren"][0]["ParentBuiltInPortNumber"] = 2
        stats = asmond.usb_c_stats_from_item(fixture["battery"], fixture["hpm"])
        self.assertIsNone(stats.active_port)

    def test_winning_source_uses_usb_c_parent_and_rejects_ambiguous_inputs(self) -> None:
        fixture = self.m4_power_source_fixture()
        hpm = fixture["hpm"]
        usb_feature = json.loads(json.dumps(hpm[2]["IORegistryEntryChildren"][0]))
        for node in (usb_feature, *usb_feature["IORegistryEntryChildren"]):
            node["ParentPortType"] = node["ParentBuiltInPortType"] = 2
        hpm[0]["IORegistryEntryChildren"] = [usb_feature]
        hpm[0]["ConnectionActive"] = True
        hpm[2]["ConnectionActive"] = False
        stats = asmond.usb_c_stats_from_item(fixture["battery"], hpm)
        self.assertEqual(stats.active_port.label, "USB-C 1")
        self.assertEqual(stats.input_kind, "usb-c")
        # Two published winners, or duplicate physical identities, must not
        # pick a charging port based on enumeration order.
        hpm[2]["ConnectionActive"] = True
        self.assertIsNone(asmond.usb_c_stats_from_item(fixture["battery"], hpm).active_port)
        hpm[0]["ConnectionActive"] = False
        hpm.append(dict(hpm[2]))
        self.assertIsNone(asmond.usb_c_stats_from_item(fixture["battery"], hpm).active_port)

    def test_decode_fixed_pdo(self) -> None:
        label, voltage, current, power = asmond.decode_fixed_pdo(0x0004B12C)
        self.assertEqual(label, "15V 3A")
        self.assertAlmostEqual(voltage or 0.0, 15.0)
        self.assertAlmostEqual(current or 0.0, 3.0)
        self.assertAlmostEqual(power or 0.0, 45.0)

    def test_usb_data_link_speed_requires_an_exact_unambiguous_port_match(self) -> None:
        usb_ports = [
            {
                "UsbIOPort": "IOService:/machine/Port-USB-C@2",
                "locationID": 0x01200000,
            }
        ]
        self.assertEqual(
            asmond.usb_data_link_speeds_by_port(
                usb_ports,
                [{"locationID": 0x01200000, "UsbLinkSpeed": 10_000_000_000}],
            ),
            {(2, 2): 10_000_000_000},
        )
        self.assertEqual(
            asmond.usb_data_link_speeds_by_port(
                usb_ports,
                [
                    {"locationID": 0x01200000, "UsbLinkSpeed": 10_000_000_000},
                    {"locationID": 0x01200000, "UsbLinkSpeed": 5_000_000_000},
                ],
            ),
            {},
        )
        self.assertEqual(
            asmond.usb_data_link_speeds_by_port(
                [
                    *usb_ports,
                    {
                        "UsbIOPort": "IOService:/machine/Port-USB-C@2",
                        "locationID": 0x01100000,
                    },
                ],
                [
                    {"locationID": 0x01200000, "UsbLinkSpeed": 10_000_000_000},
                    {"locationID": 0x01100000, "UsbLinkSpeed": 480_000_000},
                ],
            ),
            {},
        )
        self.assertEqual(
            asmond.usb_data_link_speeds_by_port(
                usb_ports,
                [{"locationID": 0x00200000, "UsbLinkSpeed": 10_000_000_000}],
            ),
            {},
        )

    def test_usb_data_link_label_prefers_verified_rate_and_separates_dp(self) -> None:
        self.assertEqual(
            asmond.usb_data_link_label(["CC", "USB3", "DisplayPort"], 10_000_000_000),
            "USB 3.2 Gen 2 · 10 Gb/s",
        )
        self.assertEqual(asmond.usb_data_link_label(["CC", "USB3"], None), "USB3")
        self.assertEqual(asmond.usb_data_link_label(["CC", "CIO"], 10_000_000_000), "Thunderbolt")

    def test_usb_c_stats_decodes_real_emarker_vdos_for_matching_hpm_port(self) -> None:
        id_header = (3 << 27) | 0x1234
        cable_vdo = 3 | (2 << 5) | (3 << 9) | (1 << 17) | (2 << 18)
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "PortControllerInfo": [{}],
            },
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortTypeDescription": "USB-C",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": True,
                    "TransportsActive": ["CC", "USB3", "DisplayPort"],
                }
            ],
            [
                {
                    "ParentBuiltInPortType": 2,
                    "ParentBuiltInPortNumber": 1,
                    "Specification Revision": 3,
                    "Metadata": {
                        "Vendor ID": 0x1234,
                        "Product ID": 0x5678,
                        "VDOs": [
                            id_header.to_bytes(4, "little"),
                            bytes(4),
                            bytes(4),
                            cable_vdo.to_bytes(4, "little"),
                        ],
                    },
                }
            ],
            [
                {
                    "UsbIOPort": "IOService:/machine/Port-USB-C@1",
                    "locationID": 0x00200000,
                }
            ],
            [
                {"locationID": 0x00200000, "UsbLinkSpeed": 10_000_000_000},
                {"locationID": 0x01200000, "UsbLinkSpeed": 480_000_000},
            ],
        )

        port = stats.ports[0]
        self.assertTrue(port.cable_query_supported)
        self.assertEqual(port.active_transports, ["CC", "USB3", "DisplayPort"])
        self.assertEqual(port.data_link_speed_bps, 10_000_000_000)
        self.assertIsNotNone(port.cable_info)
        assert port.cable_info is not None
        self.assertEqual(port.cable_info.cable_type, "passive")
        self.assertEqual(port.cable_info.current_label, "5 A")
        self.assertEqual(port.cable_info.speed_label, "USB4 Gen 3")
        self.assertEqual(port.cable_info.max_voltage_v, 50.0)
        self.assertEqual(port.cable_info.max_power_w, 240.0)
        self.assertEqual(port.cable_info.vendor_id, 0x1234)
        self.assertEqual(port.cable_info.product_id, 0x5678)
        self.assertEqual(port.cable_info.pd_revision, "PD 3.0")
        report_port = asmond.usb_to_report_dict(stats)["ports"][0]
        self.assertEqual(report_port["active_transports"], ["CC", "USB3", "DisplayPort"])
        self.assertEqual(report_port["data_link"], "USB 3.2 Gen 2 · 10 Gb/s")
        self.assertEqual(report_port["data_link_speed_bps"], 10_000_000_000)
        self.assertEqual(report_port["dp_alt_mode"], "active")

    def test_emarker_voltage_codes_use_all_usb_pd_cable_classes(self) -> None:
        id_header = (3 << 27) | 0x1234
        for voltage_bits, expected_voltage, expected_power in (
            (0, 20.0, 100.0),
            (1, 30.0, 140.0),
            (2, 40.0, 180.0),
            (3, 50.0, 240.0),
        ):
            with self.subTest(voltage_bits=voltage_bits):
                cable_vdo = (voltage_bits << 9) | (2 << 5)
                info = asmond.cable_info_from_item(
                    {
                        "Specification Revision": 3,
                        "Metadata": {
                            "VDOs": [
                                id_header.to_bytes(4, "little"),
                                bytes(4),
                                bytes(4),
                                cable_vdo.to_bytes(4, "little"),
                            ]
                        }
                    }
                )
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info.max_voltage_v, expected_voltage)
                self.assertEqual(info.max_power_w, expected_power)

    def test_pd2_emarker_does_not_decode_pd31_epr_voltage_bits(self) -> None:
        id_header = (3 << 27) | 0x1234
        cable_vdo = (3 << 9) | (2 << 5) | 3
        info = asmond.cable_info_from_item(
            {
                "Specification Revision": 2,
                "Metadata": {
                    "VDOs": [
                        id_header.to_bytes(4, "little"),
                        bytes(4),
                        bytes(4),
                        cable_vdo.to_bytes(4, "little"),
                    ]
                },
            }
        )

        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.pd_revision, "PD 2.0")
        self.assertEqual(info.max_voltage_v, 20.0)
        self.assertEqual(info.max_power_w, 100.0)
        self.assertEqual(info.speed_label, "")

    def test_unknown_emarker_revision_does_not_claim_newer_vdo_fields(self) -> None:
        id_header = (3 << 27) | 0x1234
        cable_vdo = (3 << 9) | (2 << 5) | 3
        info = asmond.cable_info_from_item(
            {
                "Metadata": {
                    "VDOs": [
                        id_header.to_bytes(4, "little"),
                        bytes(4),
                        bytes(4),
                        cable_vdo.to_bytes(4, "little"),
                    ]
                },
            }
        )

        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.pd_revision, "")
        self.assertIsNone(info.max_voltage_v)
        self.assertIsNone(info.max_power_w)
        self.assertEqual(info.speed_label, "")

    def test_emarker_decoder_does_not_shift_malformed_vdo_positions(self) -> None:
        id_header = (3 << 27) | 0x1234
        cable_vdo = (3 << 9) | (2 << 5)
        info = asmond.cable_info_from_item(
            {
                "Metadata": {
                    "VDOs": [
                        id_header.to_bytes(4, "little"),
                        None,
                        bytes(4),
                        cable_vdo.to_bytes(4, "little"),
                        bytes(4),
                    ]
                }
            }
        )

        self.assertIsNone(info)

    def test_usb_c_stats_never_infers_cable_rating_from_contract_current(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "PortControllerInfo": [
                    {
                        "PortControllerActiveContractRdo": 0x100FA000,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x000641F4],
                    }
                ],
            },
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortTypeDescription": "USB-C",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": True,
                }
            ],
        )

        self.assertTrue(stats.ports[0].cable_query_supported)
        self.assertIsNone(stats.ports[0].cable_info)

    def test_cable_panel_distinguishes_emarker_data_from_unavailable_data(self) -> None:
        class Window:
            def __init__(self) -> None:
                self.strings: list[str] = []
                self.writes: list[tuple[int, str]] = []

            def getmaxyx(self) -> tuple[int, int]:
                return 20, 120

            def addstr(self, _y: int, _x: int, text: str, _attr: int = 0) -> None:
                self.strings.append(text)
                self.writes.append((_x, text))

        colors = {"muted": 0, "fg": 0}
        unavailable = Window()
        asmond.draw_cable_section(
            unavailable,
            1,
            2,
            6,
            90,
            asmond.UsbCStats(
                ports=[
                    asmond.UsbCPortStats(
                        "USB-C 1",
                        connected=True,
                        cable_query_supported=True,
                        active_transports=["CC", "USB3"],
                        data_link_speed_bps=10_000_000_000,
                    )
                ]
            ),
            colors,
        )
        self.assertIn("no E-marker data", unavailable.strings)
        self.assertIn("USB 3.2 Gen 2 · 10 Gb/s", unavailable.strings)
        self.assertIn("not active", unavailable.strings)

        narrow_unavailable = Window()
        asmond.draw_cable_section(
            narrow_unavailable,
            1,
            2,
            6,
            24,
            asmond.UsbCStats(
                ports=[
                    asmond.UsbCPortStats(
                        "USB-C 1",
                        connected=True,
                        cable_query_supported=True,
                        active_transports=["CC", "USB3"],
                        data_link_speed_bps=10_000_000_000,
                    )
                ]
            ),
            colors,
        )
        self.assertTrue(all(write_x + len(text) <= 2 + 24 for write_x, text in narrow_unavailable.writes))

        available = Window()
        asmond.draw_cable_section(
            available,
            1,
            2,
            6,
            90,
            asmond.UsbCStats(
                ports=[
                    asmond.UsbCPortStats(
                        "USB-C 1",
                        connected=True,
                        cable_query_supported=True,
                        active_transports=["CC", "USB3"],
                        data_link_speed_bps=10_000_000_000,
                        cable_info=asmond.CableInfo(
                            cable_type="passive",
                            current_label="5 A",
                            max_voltage_v=50.0,
                            max_power_w=240.0,
                            speed_label="USB4 Gen 3",
                            vendor_id=0x1234,
                            product_id=0x5678,
                            pd_revision="PD 3.0",
                        ),
                    )
                ]
            ),
            colors,
        )
        for value in (
            "E-marker",
            "passive",
            "5 A",
            "USB 3.2 Gen 2 · 10 Gb/s",
            "not active",
            "240.0 W · 50 V max",
            "USB4 Gen 3",
            "0x1234",
            "0x5678",
            "PD 3.0",
        ):
            self.assertIn(value, " ".join(available.strings))
        self.assertIn("240.0 W · 50 V max · 5 A · PD 3.0", available.strings)
        self.assertIn("0x1234 / 0x5678", available.strings)
        self.assertIn("VID/PID", available.strings)

        dp_active = Window()
        port = asmond.UsbCPortStats(
            "USB-C 1",
            connected=True,
            cable_query_supported=True,
            active_transports=["CC", "USB3", "DisplayPort"],
            data_link_speed_bps=10_000_000_000,
            cable_info=asmond.CableInfo(cable_type="passive"),
        )
        asmond.draw_cable_section(dp_active, 1, 2, 6, 90, asmond.UsbCStats(ports=[port]), colors)
        self.assertIn("USB 3.2 Gen 2 · 10 Gb/s", dp_active.strings)
        self.assertIn("active", dp_active.strings)

        medium_width = Window()
        asmond.draw_cable_section(
            medium_width,
            1,
            2,
            6,
            58,
            asmond.UsbCStats(ports=[port]),
            colors,
        )
        self.assertIn("USB 3.2 Gen 2 · 10 Gb/s", medium_width.strings)

    def test_cable_panel_prefers_the_connected_port_over_stale_identity(self) -> None:
        stale = asmond.UsbCPortStats(
            "USB-C 1",
            connected=False,
            cable_query_supported=True,
            cable_info=asmond.CableInfo(cable_type="passive"),
        )
        connected = asmond.UsbCPortStats(
            "USB-C 2",
            connected=True,
            cable_query_supported=True,
            active_transports=["CC", "USB3"],
        )
        self.assertIs(asmond.selected_cable_port(asmond.UsbCStats(ports=[stale, connected])), connected)

    def test_cable_panel_prefers_active_charge_port_over_other_connected_cable(self) -> None:
        data_port = asmond.UsbCPortStats(
            "USB-C 1",
            connected=True,
            role="source/data",
            cable_query_supported=True,
            cable_info=asmond.CableInfo(cable_type="passive", vendor_id=0x1111),
        )
        charge_port = asmond.UsbCPortStats(
            "USB-C 2",
            connected=True,
            role="sink",
            cable_query_supported=True,
            cable_info=asmond.CableInfo(cable_type="passive", vendor_id=0x2222),
        )
        stats = asmond.UsbCStats(
            ports=[data_port, charge_port],
            active_index=1,
            external_connected=True,
        )

        self.assertIs(asmond.selected_cable_port(stats), charge_port)

    def test_disconnected_port_does_not_expose_stale_emarker_identity(self) -> None:
        id_header = (3 << 27) | 0x1234
        stats = asmond.usb_c_stats_from_item(
            {"ExternalConnected": False, "PortControllerInfo": [{}]},
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": False,
                }
            ],
            [
                {
                    "ParentPortType": 2,
                    "ParentPortNumber": 1,
                    "Metadata": {"VDOs": [id_header.to_bytes(4, "little")]},
                }
            ],
        )

        self.assertIsNone(stats.ports[0].cable_info)
        report_port = asmond.usb_to_report_dict(stats)["ports"][0]
        self.assertNotIn("cable_type", report_port)
        self.assertEqual(report_port["cable_telemetry"], "supported")
        self.assertEqual(report_port["active_transports"], [])
        self.assertEqual(report_port["data_link"], "unavailable")
        self.assertEqual(report_port["dp_alt_mode"], "unavailable")

    def test_usb_c_stats_decodes_active_contract(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "IsCharging": True,
                "BestAdapterIndex": 0,
                "PortControllerInfo": [
                    {
                        "PortType": 2, "PortNumber": 1,
                        "PortControllerActiveContractRdo": 0x10025896,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0006412C],
                    }
                ],
            }
        )
        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertEqual(stats.active_port.label, "USB-C 1")
        self.assertEqual(stats.active_port.role, "sink")
        self.assertAlmostEqual(stats.active_port.voltage_v or 0.0, 20.0)
        self.assertAlmostEqual(stats.active_port.current_a or 0.0, 1.5)
        self.assertAlmostEqual(stats.active_port.power_w or 0.0, 30.0)

    def test_usb_c_stats_decodes_pps_contract_with_pps_rdo_units(self) -> None:
        pps_pdo = (3 << 30) | (200 << 17) | (50 << 8) | 60
        pps_rdo = (1 << 28) | (450 << 9) | 60
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "PortControllerInfo": [
                    {
                        "PortControllerActiveContractRdo": pps_rdo,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [pps_pdo],
                    }
                ],
            }
        )

        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertAlmostEqual(stats.active_port.voltage_v or 0.0, 9.0)
        self.assertAlmostEqual(stats.active_port.current_a or 0.0, 3.0)
        self.assertAlmostEqual(stats.active_port.power_w or 0.0, 27.0)

    def test_usb_c_stats_reads_numbered_source_pdos(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "PortControllerInfo": [
                    {
                        "PortControllerActiveContractRdo": 0x10025896,
                        "PortControllerSrcPdoCount": 1,
                        "PortControllerSrcPdo1": 0x0006412C,
                    }
                ],
            }
        )
        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertEqual(stats.active_port.pdo_labels, ["20V 3A"])
        self.assertAlmostEqual(stats.active_port.max_power_w or 0.0, 60.0)
        self.assertAlmostEqual(stats.active_port.voltage_v or 0.0, 20.0)

    def test_usb_c_stats_prefers_connected_port_over_best_adapter_index(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "BestAdapterIndex": 0,
                "AdapterDetails": {"UsbHvcHvcIndex": 3, "AdapterVoltage": 20000, "Current": 1740},
                "PortControllerInfo": [
                    {"PortType": 2, "PortNumber": 1, "PortControllerActiveContractRdo": 0, "PortControllerNPDOs": 0, "PortControllerPortPDO": []},
                    {"PortType": 2, "PortNumber": 2, "PortControllerActiveContractRdo": 0, "PortControllerNPDOs": 0, "PortControllerPortPDO": []},
                    {
                        "PortDescription": "MagSafe",
                        "PortControllerActiveContractRdo": 0x10025896,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0006412C],
                    },
                ],
                "FedDetails": [
                    {"PortType": 2, "PortNumber": 1, "FedExternalConnected": 0},
                    {"PortType": 2, "PortNumber": 2, "FedExternalConnected": 0},
                    {"PortDescription": "MagSafe", "FedExternalConnected": 1},
                ],
            }
        )
        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertEqual(stats.active_port.label, "MagSafe")
        self.assertEqual([port.label for port in stats.ports], ["USB-C 1", "USB-C 2", "MagSafe"])
        self.assertEqual(stats.active_port.role, "sink")
        self.assertAlmostEqual(stats.adapter_voltage_v or 0.0, 20.0)
        self.assertAlmostEqual(stats.adapter_current_a or 0.0, 1.74)

    def test_usb_c_stats_uses_hpm_port_activity_for_physical_port(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "BestAdapterIndex": 0,
                "AdapterDetails": {"UsbHvcHvcIndex": 3, "AdapterVoltage": 20000, "Current": 1700},
                "PortControllerInfo": [
                    {
                        "PortType": 2, "PortNumber": 1,
                        "PortControllerActiveContractRdo": 0x478258A8,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0901F42C],
                    },
                    {
                        "PortType": 2, "PortNumber": 2,
                        "PortControllerActiveContractRdo": 0x478258A8,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0901F42C],
                    },
                    {
                        "PortDescription": "MagSafe",
                        "PortControllerActiveContractRdo": 0x2582582C,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0801F428],
                    },
                ],
                "FedDetails": [
                    {"FedExternalConnected": 1},
                    {"FedExternalConnected": 1},
                    {"FedExternalConnected": 1},
                ],
            },
            [
                {"PortDescription": "Port-USB-C@1", "PortTypeDescription": "USB-C", "ConnectionActive": 1},
                {"PortDescription": "Port-USB-C@2", "PortTypeDescription": "USB-C", "ConnectionActive": 0},
                {"PortDescription": "Port-MagSafe 3@1", "PortTypeDescription": "MagSafe 3", "ConnectionActive": 0},
            ],
        )
        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertEqual(stats.active_port.label, "USB-C 1")
        self.assertEqual([port.connected for port in stats.ports], [True, False, False])
        self.assertEqual([port.label for port in stats.ports], ["USB-C 1", "USB-C 2", "MagSafe"])
        self.assertAlmostEqual(stats.adapter_voltage_v or 0.0, 20.0)
        self.assertAlmostEqual(stats.adapter_current_a or 0.0, 1.7)

    def test_usb_c_stats_aligns_reordered_hpm_ports_by_physical_number(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "BestAdapterIndex": 0,
                "PortControllerInfo": [
                    {
                        "PortType": 2, "PortNumber": 1,
                        "PortControllerActiveContractRdo": 0x10025896,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0006412C],
                    },
                    {},
                ],
                "FedDetails": [{"FedExternalConnected": 1}, {"FedExternalConnected": 0}],
            },
            [
                {
                    "PortDescription": "Port-USB-C@2",
                    "PortType": 2,
                    "PortNumber": 2,
                    "ConnectionActive": 0,
                },
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": 1,
                },
            ],
        )

        self.assertEqual([port.label for port in stats.ports], ["USB-C 1", "USB-C 2"])
        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertEqual(stats.active_port.label, "USB-C 1")
        self.assertAlmostEqual(stats.active_port.voltage_v or 0.0, 20.0)
        self.assertAlmostEqual(stats.active_port.current_a or 0.0, 1.5)

    def test_hpm_only_preserves_sparse_physical_port_identities(self) -> None:
        usb_c_2 = asmond.usb_c_stats_from_item(
            {},
            [
                {
                    "PortType": 2,
                    "PortNumber": 2,
                    "ConnectionActive": True,
                    "TransportsActive": ["USB3"],
                }
            ],
        )
        magsafe = asmond.usb_c_stats_from_item(
            {},
            [
                {
                    "PortDescription": "Port-MagSafe 3@1",
                    "ConnectionActive": True,
                }
            ],
        )

        self.assertEqual([port.label for port in usb_c_2.ports], ["USB-C 2"])
        self.assertTrue(usb_c_2.ports[0].connected)
        self.assertEqual([port.label for port in magsafe.ports], ["MagSafe"])
        self.assertTrue(magsafe.ports[0].connected)

    def test_conflicting_hpm_identity_does_not_attach_other_port_cable_data(self) -> None:
        id_header = (3 << 27) | 0x1234
        cable_vdo = (3 << 9) | (2 << 5) | 3
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "PortControllerInfo": [{}],
                "FedDetails": [{"FedExternalConnected": 1}],
            },
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortType": 2,
                    "PortNumber": 2,
                    "ConnectionActive": True,
                    "TransportsActive": ["USB3"],
                }
            ],
            [
                {
                    "ParentPortType": 2,
                    "ParentPortNumber": 2,
                    "Metadata": {
                        "VDOs": [
                            id_header.to_bytes(4, "little"),
                            bytes(4),
                            bytes(4),
                            cable_vdo.to_bytes(4, "little"),
                        ]
                    },
                }
            ],
        )

        self.assertIsNone(stats.active_port)
        self.assertEqual(stats.ports[0].label, "Port 1")
        self.assertIsNone(stats.ports[0].cable_info)
        self.assertFalse(stats.ports[0].cable_query_supported)
        self.assertEqual(stats.ports[0].active_transports, [])

    def test_duplicate_hpm_identity_cannot_choose_connection_by_list_order(self) -> None:
        disconnected = {
            "PortDescription": "Port-USB-C@1",
            "PortType": 2,
            "PortNumber": 1,
            "ConnectionActive": False,
        }
        connected = {
            "PortDescription": "Port-USB-C@1",
            "PortType": 2,
            "PortNumber": 1,
            "ConnectionActive": True,
            "TransportsActive": ["USB3"],
        }
        battery = {"PortControllerInfo": [{}]}

        first = asmond.usb_c_stats_from_item(battery, [disconnected, connected])
        second = asmond.usb_c_stats_from_item(battery, [connected, disconnected])

        self.assertEqual(first, second)
        self.assertIsNone(first.active_port)
        self.assertEqual([port.connected for port in first.ports], [False, False])
        self.assertEqual([port.active_transports for port in first.ports], [[], []])

    def test_invalid_hpm_port_number_cannot_expand_alignment(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {"PortControllerInfo": [{}]},
            [
                {
                    "PortType": 2,
                    "PortNumber": 2**32 - 1,
                    "ConnectionActive": True,
                }
            ],
        )
        direct = asmond.usb_c_stats_from_item(
            {},
            [
                {
                    "PortDescription": f"Port-USB-C@{2**32 - 1}",
                    "PortType": 2,
                    "PortNumber": 2**32 - 1,
                    "ConnectionActive": True,
                }
            ],
        )

        self.assertEqual(len(stats.ports), 1)
        self.assertFalse(stats.ports[0].connected)
        self.assertEqual([port.label for port in direct.ports], ["Port 1"])
        self.assertFalse(direct.ports[0].cable_query_supported)

    def test_overlong_iokit_port_numbers_are_rejected_without_integer_conversion(self) -> None:
        huge = "9" * 5000
        stats = asmond.usb_c_stats_from_item(
            {},
            [
                {
                    "PortDescription": f"Port-USB-C@{huge}",
                    "ConnectionActive": True,
                }
            ],
        )
        speeds = asmond.usb_data_link_speeds_by_port(
            [{"UsbIOPort": f"/Port-USB-C@{huge}", "locationID": 1}],
            [{"locationID": 1, "UsbLinkSpeed": 10_000_000_000}],
        )
        pdos = asmond.pdo_list_from_port(
            {f"PortControllerSrcPdo{huge}": 0x0001912C}
        )

        self.assertEqual([port.label for port in stats.ports], ["Port 1"])
        self.assertEqual(speeds, {})
        self.assertEqual(pdos, [])

    def test_dp_alt_report_uses_connected_hpm_transport_without_emarker_mapping(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {},
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "ConnectionActive": True,
                    "TransportsActive": ["DisplayPort"],
                }
            ],
        )

        report_port = asmond.usb_to_report_dict(stats)["ports"][0]
        self.assertEqual(report_port["cable_telemetry"], "unavailable")
        self.assertEqual(report_port["active_transports"], ["DisplayPort"])
        self.assertEqual(report_port["dp_alt_mode"], "active")

    def test_usb_c_stats_does_not_index_fallback_over_conflicting_hpm_identity(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "BestAdapterIndex": 0,
                "PortControllerInfo": [
                    {
                        "PortControllerActiveContractRdo": 0x10025896,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0006412C],
                    },
                    {},
                ],
                "FedDetails": [{"FedExternalConnected": 1}, {"FedExternalConnected": 0}],
            },
            [
                {
                    "PortDescription": "Port-USB-C@2",
                    "PortType": 2,
                    "PortNumber": 2,
                    "ConnectionActive": 1,
                }
            ],
        )

        self.assertEqual([port.label for port in stats.ports], ["USB-C 2"])
        self.assertIsNone(stats.active_port)
        self.assertIsNone(stats.ports[0].cable_info)
        self.assertIsNone(stats.ports[0].voltage_v)

    def test_usb_c_stats_uses_controller_evidence_when_external_flag_is_absent(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "BestAdapterIndex": 0,
                "PortControllerInfo": [{}],
                "FedDetails": [{"FedExternalConnected": 1}],
            }
        )

        self.assertIsNone(stats.external_connected)
        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertTrue(stats.active_port.connected)
        self.assertEqual(stats.active_port.role, "sink")
        self.assertEqual(stats.active_port.label, "Input 1 (port unknown)")

    def test_usb_c_stats_rejects_charging_without_any_input_evidence(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "IsCharging": True,
                "PortControllerInfo": [{}],
                "FedDetails": [{}],
            },
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": False,
                }
            ],
        )

        self.assertFalse(stats.charging)
        self.assertIsNone(stats.active_port)
        self.assertFalse(asmond.charge_input_active(stats))
        self.assertEqual(asmond.usb_to_report_dict(stats)["input_type"], "n/a")

    def test_report_separates_adapter_rating_from_live_input_power(self) -> None:
        report = asmond.usb_to_report_dict(
            asmond.UsbCStats(
                external_connected=True,
                input_kind="magsafe",
                adapter_power_w=45.0,
            )
        )

        self.assertEqual(report["power"], "n/a")
        self.assertEqual(report["adapter_rating"], "45.0 W")

    def test_usb_c_stats_includes_fed_ports_beyond_controller_info(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "BestAdapterIndex": 1,
                "PortControllerInfo": [{}],
                "FedDetails": [{}, {"FedExternalConnected": 1}],
            }
        )

        self.assertEqual([port.label for port in stats.ports], ["Controller 1 (port unknown)", "Input 2 (port unknown)"])
        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertEqual(stats.active_port.label, "Input 2 (port unknown)")
        self.assertTrue(stats.active_port.connected)
        self.assertEqual(stats.active_port.role, "sink")

    def test_usb_c_stats_preserves_sparse_pdo_positions_for_active_contract(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "PortControllerInfo": [
                    {
                        "PortType": 2, "PortNumber": 1,
                        "PortControllerActiveContractRdo": 0x20025896,
                        "PortControllerNPDOs": 3,
                        "PortControllerPortPDO": [0x0001912C, 0, 0x0006412C],
                    }
                ],
                "FedDetails": [{"PortType": 2, "PortNumber": 1, "FedExternalConnected": 1}],
            }
        )

        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertTrue(stats.active_port.connected)
        self.assertEqual(stats.active_port.pdo_labels, ["5V 3A", "20V 3A"])
        self.assertIsNone(stats.active_port.voltage_v)
        self.assertIsNone(stats.active_port.current_a)
        self.assertIsNone(stats.active_port.power_w)

        self.assertEqual(
            asmond.pdo_list_from_port(
                {
                    "PortControllerSrcPdoCount": 3,
                    "PortControllerSrcPdo1": 0x0001912C,
                    "PortControllerSrcPdo3": 0x0006412C,
                }
            ),
            [0x0001912C, None, 0x0006412C],
        )

    def test_usb_data_port_does_not_beat_unique_charging_port(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "BestAdapterIndex": 1,
                "PortControllerInfo": [
                    {},
                    {
                        "PortType": 2, "PortNumber": 2,
                        "PortControllerActiveContractRdo": 0x10025896,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0006412C],
                    },
                ],
                "FedDetails": [{"FedExternalConnected": 0}, {"FedExternalConnected": 1}],
            },
            [
                {"PortDescription": "Port-USB-C@1", "ConnectionActive": 1, "TransportsActive": ["USB3"]},
                {"PortDescription": "Port-USB-C@2", "ConnectionActive": 1, "TransportsActive": ["CC"]},
            ],
        )

        self.assertIsNotNone(stats.active_port)
        assert stats.active_port is not None
        self.assertEqual(stats.active_port.label, "USB-C 2")
        self.assertEqual([port.role for port in stats.ports], ["source/data", "sink"])

    def test_hpm_data_connection_alone_is_not_a_power_input(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {},
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "ConnectionActive": 1,
                    "TransportsActive": ["USB3"],
                }
            ],
        )

        self.assertIsNone(stats.active_port)
        self.assertFalse(asmond.charge_input_active(stats))
        self.assertEqual(stats.ports[0].role, "source/data")
        self.assertEqual(asmond.usb_to_report_dict(stats)["input_type"], "n/a")

    def test_global_external_power_does_not_turn_unrelated_usb_data_port_into_sink(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {"ExternalConnected": True, "PortControllerInfo": [{}], "FedDetails": [{}]},
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "ConnectionActive": 1,
                    "TransportsActive": ["USB3"],
                }
            ],
        )

        self.assertIsNone(stats.active_port)
        self.assertFalse(asmond.charge_input_active(stats))
        self.assertEqual(stats.ports[0].role, "source/data")
        report = asmond.usb_to_report_dict(stats)
        self.assertEqual(report["active_port"], "n/a")
        self.assertEqual(report["input_type"], "n/a")
        self.assertEqual(report["voltage"], "n/a")

    def test_disconnected_hpm_port_rejects_stale_contract_without_global_state(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "PortControllerInfo": [
                    {
                        "PortControllerActiveContractRdo": 0x10025896,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0006412C],
                    }
                ],
                "FedDetails": [{"FedExternalConnected": 1}],
            },
            [{"PortDescription": "Port-USB-C@1", "ConnectionActive": 0}],
        )

        self.assertIsNone(stats.active_port)
        self.assertFalse(asmond.charge_input_active(stats))
        self.assertEqual(stats.ports[0].role, "idle")
        self.assertEqual(asmond.usb_to_report_dict(stats)["input_type"], "n/a")

    def test_usb_c_stats_ignores_stale_contract_when_disconnected(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": False,
                "AdapterDetails": {"UsbHvcHvcIndex": 2, "AdapterVoltage": 20000, "Current": 3000, "Watts": 60},
                "PowerTelemetryData": {"SystemVoltageIn": 20000, "SystemCurrentIn": 3000, "SystemPowerIn": 60000},
                "PortControllerInfo": [
                    {"PortControllerActiveContractRdo": 0, "PortControllerNPDOs": 0, "PortControllerPortPDO": []},
                    {
                        "PortControllerActiveContractRdo": 0x10025896,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0006412C],
                    },
                ],
                "FedDetails": [{"FedExternalConnected": 0}, {"FedExternalConnected": 0}],
            }
        )
        self.assertIsNone(stats.active_port)
        self.assertEqual([port.connected for port in stats.ports], [False, False])
        self.assertIsNone(stats.adapter_voltage_v)
        self.assertIsNone(stats.adapter_power_w)
        self.assertIsNone(stats.system_voltage_v)
        self.assertIsNone(stats.system_current_a)
        self.assertIsNone(stats.system_power_w)
        report = asmond.usb_to_report_dict(stats)
        self.assertEqual(report["state"], "no input")
        self.assertEqual(report["input_type"], "n/a")
        self.assertEqual(report["voltage"], "n/a")
        self.assertEqual(report["current"], "n/a")
        self.assertEqual(report["power"], "n/a")

    def test_disconnected_hpm_port_ignores_stale_charging_flag(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": False,
                "IsCharging": True,
                "PortControllerInfo": [{}],
            },
            [
                {
                    "PortDescription": "USB-C@1",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": 0,
                    "TransportsActive": ["USB3"],
                }
            ],
            [],
            [{"UsbIOPort": "IOService:/machine/Port-USB-C@1", "locationID": 0x00200000}],
            [{"locationID": 0x00200000, "UsbLinkSpeed": 10_000_000_000}],
        )

        self.assertTrue(asmond.usb_c_supported(stats))
        self.assertFalse(stats.charging)
        self.assertEqual(asmond.usb_c_state_text(stats), "no input")
        report = asmond.usb_to_report_dict(stats)
        self.assertEqual(report["state"], "no input")
        self.assertEqual(report["active_port"], "n/a")
        self.assertEqual(report["ports"][0]["data_link"], "unavailable")
        self.assertEqual(report["ports"][0]["data_link_speed_bps"], "n/a")
        self.assertEqual(report["ports"][0]["dp_alt_mode"], "unavailable")

    def test_connected_data_port_does_not_override_explicitly_disconnected_power(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": False,
                "IsCharging": True,
                "PortControllerInfo": [{}],
            },
            [{"PortDescription": "USB-C@1", "ConnectionActive": 1}],
        )

        self.assertFalse(stats.charging)
        self.assertIsNone(stats.active_port)
        self.assertFalse(asmond.charge_input_active(stats))
        self.assertEqual(asmond.usb_c_state_text(stats), "no input")
        self.assertEqual([(port.connected, port.role) for port in stats.ports], [(True, "source/data")])

    def test_stale_system_telemetry_alone_does_not_claim_charge_input_support(self) -> None:
        stats = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": False,
                "PowerTelemetryData": {
                    "SystemVoltageIn": 20_000,
                    "SystemCurrentIn": 3_000,
                    "SystemPowerIn": 60_000,
                },
            }
        )
        self.assertFalse(asmond.usb_c_supported(stats))
        self.assertEqual(asmond.usb_to_report_dict(stats)["state"], "unsupported")


class AlertTests(IsolatedTestCase):
    def test_alert_thresholds(self) -> None:
        alerts = asmond.build_alerts(
            asmond.MetricSample(throttled=True, temp_max_c=90.0),
            asmond.MemoryStats(swap_used_bytes=2 * 1024**3),
            asmond.BatteryStats(power_mw=-20000.0),
        )
        self.assertIn("THROTTLE", alerts)
        self.assertIn("TEMP 90°C", alerts)
        self.assertIn("SWAP 2.00 GiB", alerts)
        self.assertIn("BAT -20.00 W", alerts)

    def test_alert_thresholds_can_be_configured(self) -> None:
        args = argparse.Namespace(alert_temp_c=95.0, alert_swap_gib=3.0, alert_battery_drain_w=25.0)
        alerts = asmond.build_alerts(
            asmond.MetricSample(temp_max_c=90.0),
            asmond.MemoryStats(swap_used_bytes=2 * 1024**3),
            asmond.BatteryStats(power_mw=-20000.0),
            args,
        )
        self.assertEqual(alerts, [])

    def test_zero_swap_threshold_disables_swap_alert(self) -> None:
        args = argparse.Namespace(alert_temp_c=85.0, alert_swap_gib=0.0, alert_battery_drain_w=15.0)
        alerts = asmond.build_alerts(
            asmond.MetricSample(),
            asmond.MemoryStats(swap_used_bytes=1024**3),
            asmond.BatteryStats(),
            args,
        )
        self.assertNotIn("SWAP", " ".join(alerts))


class CapabilityTests(IsolatedTestCase):
    def test_power_fallback_ignores_state_level_and_count_fields(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "gpu_power_state": 2,
                "cpu_power_level": 1,
                "processor_power_state": 3,
                "ane_power_count": 4,
                "cpu_power": 123,
                "gpu_power_mw": 456,
                "processor_package_power": 789,
            }
        )
        self.assertEqual(sample.cpu_power_mw, 123)
        self.assertEqual(sample.gpu_power_mw, 456)
        self.assertEqual(sample.soc_power_mw, 789)
        self.assertIsNone(sample.ane_power_mw)

    def test_soc_fallback_does_not_treat_component_power_as_total(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "cpu_power": 123,
                    "gpu_power": 50,
                }
            }
        )
        self.assertEqual(sample.cpu_power_mw, 123)
        self.assertEqual(sample.gpu_power_mw, 50)
        self.assertIsNone(sample.soc_power_mw)
        self.assertEqual(asmond.effective_total_power_mw(sample), 173)

    def test_structured_processor_combined_power_still_sets_total(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "combined_power": 5000.0,
                    "cpu_power": 123,
                }
            }
        )
        self.assertEqual(sample.cpu_power_mw, 123)
        self.assertEqual(sample.soc_power_mw, 5000)

    def test_usage_fallback_ignores_active_count_rates(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "duty_cycles": {
                        "cpu0": {
                            "active_count": 1,
                            "active_count_per_s": 100,
                        }
                    }
                }
            }
        )
        self.assertIsNone(sample.cpu_usage_pct)

    def test_power_zero_is_supported_but_missing_none_is_not(self) -> None:
        history = asmond.History(4)
        sample = asmond.MetricSample(cpu_power_mw=0.0)
        self.assertTrue(asmond.power_row_supported(sample, history, "cpu"))
        self.assertFalse(asmond.power_row_supported(sample, history, "gpu"))

    def test_battery_support_distinguishes_empty_from_disconnected(self) -> None:
        self.assertFalse(asmond.battery_supported(asmond.BatteryStats()))
        self.assertTrue(asmond.battery_supported(asmond.BatteryStats(external_connected=False)))
        self.assertTrue(asmond.battery_supported(asmond.BatteryStats(charge_pct=0.0)))

    def test_usb_c_support_keeps_known_ports_when_no_input_is_connected(self) -> None:
        self.assertFalse(asmond.usb_c_supported(asmond.UsbCStats()))
        self.assertTrue(asmond.usb_c_supported(asmond.UsbCStats(ports=[asmond.UsbCPortStats("USB-C 1", connected=False)])))
        self.assertFalse(asmond.usb_c_supported(asmond.UsbCStats(external_connected=False)))
        self.assertFalse(asmond.usb_c_supported(asmond.UsbCStats(charging=False)))
        self.assertTrue(asmond.usb_c_supported(asmond.UsbCStats(system_voltage_v=20.0)))

    def test_usb_c_hpm_active_without_external_connected_keeps_measurements(self) -> None:
        usb_c = asmond.usb_c_stats_from_item(
            {
                "PowerTelemetryData": {
                    "SystemVoltageIn": 20_000,
                    "SystemCurrentIn": 1_500,
                    "SystemPowerIn": 30_000,
                },
                "PortControllerInfo": [
                    {
                        "PortType": 2, "PortNumber": 1,
                        "PortControllerActiveContractRdo": 0x10025800,
                        "PortControllerSrcPdoCount": 1,
                        "PortControllerSrcPdo1": 0x0001912C,
                    }
                ],
            },
            [{"PortDescription": "USB-C@1", "ConnectionActive": True}],
        )
        self.assertTrue(asmond.usb_c_supported(usb_c))
        self.assertEqual(usb_c.active_port.label, "USB-C 1")
        self.assertEqual(usb_c.active_port.role, "sink")
        self.assertAlmostEqual(usb_c.system_voltage_v, 20.0)
        self.assertAlmostEqual(usb_c.system_current_a, 1.5)
        self.assertAlmostEqual(usb_c.system_power_w, 30.0)
        self.assertEqual(asmond.usb_c_state_text(usb_c), "PD active")

    def test_report_marks_unsupported_battery_and_usb_c(self) -> None:
        battery_report = asmond.battery_to_report_dict(asmond.BatteryStats())
        usb_report = asmond.usb_to_report_dict(asmond.UsbCStats())
        self.assertFalse(battery_report["supported"])
        self.assertEqual(battery_report["state"], "unsupported")
        self.assertFalse(usb_report["supported"])
        self.assertEqual(usb_report["state"], "unsupported")
        no_input_report = asmond.usb_to_report_dict(asmond.UsbCStats(ports=[asmond.UsbCPortStats("USB-C 1")], external_connected=False))
        self.assertTrue(no_input_report["supported"])
        self.assertEqual(no_input_report["state"], "no input")

    def test_charge_panel_falls_back_only_when_requested_source_is_unsupported(self) -> None:
        battery = asmond.BatteryStats(charge_pct=50.0)
        usb_c = asmond.UsbCStats(ports=[asmond.UsbCPortStats("USB-C 1", connected=False)])
        cable_usb_c = asmond.UsbCStats(
            ports=[asmond.UsbCPortStats("USB-C 1", connected=False, cable_query_supported=True)]
        )
        self.assertEqual(asmond.effective_charge_panel("battery", battery, usb_c), "battery")
        self.assertEqual(asmond.effective_charge_panel("usb", battery, usb_c), "usb")
        self.assertEqual(asmond.effective_charge_panel("cable", battery, cable_usb_c), "cable")
        self.assertEqual(asmond.effective_charge_panel("cable", battery, usb_c), "usb")
        self.assertEqual(asmond.effective_charge_panel("battery", asmond.BatteryStats(), usb_c), "usb")
        self.assertEqual(asmond.effective_charge_panel("usb", battery, asmond.UsbCStats()), "battery")


class DiagnosticsTests(IsolatedTestCase):
    def setUp(self):
        patcher = mock.patch.object(asmond.MemoryBandwidthSampler, "read", return_value=asmond.MemoryBandwidthStats())
        patcher.start()
        self.addCleanup(patcher.stop)

    def isolate_report_readers(self) -> None:
        for target, name, value in (
            (asmond, "read_cpu_load_snapshot", asmond.CpuLoadSnapshot((0, 0, 0, 0))),
            (asmond, "refresh_sudo_credentials", (True, "")),
            (asmond, "physical_machine", ("arm64", False)),
            (asmond, "can_write_settings", True),
            (asmond.platform, "platform", "macOS fixture"),
            (asmond.platform, "mac_ver", ("27.2", ("", "", ""), "arm64")),
            (asmond.SMC_TEMPS, "read", asmond.SMCTemperatureSample()),
            (asmond.HID_TEMPS, "read_metrics", asmond.HIDTemperatureSample()),
            (asmond.SSD_TEMPS, "snapshot", None),
        ):
            patcher = mock.patch.object(target, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_diagnostics_exit_code_treats_fail_as_error(self) -> None:
        self.assertEqual(asmond.diagnostics_exit_code([("python", "ok", "3"), ("pm", "warn", "cached")]), 0)
        self.assertEqual(asmond.diagnostics_exit_code([("powermetrics", "fail", "missing")]), 1)

    def test_doctor_accepts_native_intel_with_hardware_dependent_metrics(self) -> None:
        old_machine = asmond.platform.machine
        old_physical = asmond.physical_machine
        old_can_write = asmond.can_write_settings
        old_check = asmond.check_command
        old_needs_sudo = asmond.powermetrics_needs_sudo
        old_refresh = asmond.refresh_sudo_credentials
        try:
            asmond.platform.machine = lambda: "x86_64"
            asmond.physical_machine = lambda _machine: ("x86_64", False)
            asmond.can_write_settings = lambda: True
            asmond.check_command = lambda name: ("ok", f"/usr/bin/{name}")
            asmond.powermetrics_needs_sudo = lambda: True
            asmond.refresh_sudo_credentials = lambda prompt=False: (False, "sudo not cached")
            rows = asmond.diagnostic_rows(argparse.Namespace(mock=False, live=False, interval=1.0))
        finally:
            asmond.platform.machine = old_machine
            asmond.physical_machine = old_physical
            asmond.can_write_settings = old_can_write
            asmond.check_command = old_check
            asmond.powermetrics_needs_sudo = old_needs_sudo
            asmond.refresh_sudo_credentials = old_refresh

        platform_row = next(row for row in rows if row[0] == "platform")
        self.assertEqual(platform_row[1], "ok")
        self.assertIn("Intel x86_64", platform_row[2])
        self.assertIn("hardware/macOS", platform_row[2])
        self.assertEqual(asmond.diagnostics_exit_code(rows), 0)

    def test_powermetrics_command_uses_platform_specific_samplers(self) -> None:
        physical = mock.patch.object(asmond, "physical_machine", side_effect=lambda *_: (asmond.platform.machine(), False))
        physical.start()
        self.addCleanup(physical.stop)
        old_machine = asmond.platform.machine
        old_needs_sudo = asmond.powermetrics_needs_sudo
        try:
            asmond.powermetrics_needs_sudo = lambda: False
            asmond.platform.machine = lambda: "arm64"
            self.assertIn(asmond.POWER_SAMPLERS, asmond.powermetrics_command(1000, "1"))
            asmond.platform.machine = lambda: "x86_64"
            command = asmond.powermetrics_command(1000, "1")
            self.assertIn(asmond.INTEL_POWER_SAMPLERS, command)
            samplers = command[command.index("--samplers") + 1].split(",")
            self.assertIn("smc", samplers)
            self.assertNotIn("ane_power", command)
            self.assertNotIn("battery", command)
        finally:
            asmond.platform.machine = old_machine
            asmond.powermetrics_needs_sudo = old_needs_sudo

    def test_physical_machine_detects_rosetta(self) -> None:
        def translated_run(command, **kwargs):
            self.assertEqual(command[0], asmond_system.SYSCTL_PATH)
            return subprocess.CompletedProcess(command, 0, b"1\n", b"")

        self.assertEqual(asmond_system.physical_machine("x86_64", run=translated_run), ("arm64", True))
        self.assertEqual(asmond_system.physical_machine("arm64", run=translated_run), ("arm64", False))

    def test_sudo_refresh_uses_trusted_path_and_environment(self) -> None:
        old_run = asmond.subprocess.run
        old_needs_sudo = asmond.powermetrics_needs_sudo
        calls: list[tuple[list[str], dict]] = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, b"", b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.powermetrics_needs_sudo = lambda: True
            self.assertEqual(asmond.refresh_sudo_credentials(prompt=False), (True, ""))
        finally:
            asmond.subprocess.run = old_run
            asmond.powermetrics_needs_sudo = old_needs_sudo
        self.assertEqual(calls[0][0], [asmond.SUDO_PATH, "-n", "-v"])
        self.assertEqual(calls[0][1]["env"]["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")

    def test_powermetrics_access_message_uses_stderr_only(self) -> None:
        old_refresh = asmond.refresh_sudo_credentials
        old_needs_sudo = asmond.powermetrics_needs_sudo
        stdout = io.StringIO()
        stderr = io.StringIO()
        try:
            asmond.powermetrics_needs_sudo = lambda: True
            asmond.refresh_sudo_credentials = lambda prompt=True: (True, "")
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                asmond.ensure_powermetrics_access(argparse.Namespace(mock=False))
        finally:
            asmond.refresh_sudo_credentials = old_refresh
            asmond.powermetrics_needs_sudo = old_needs_sudo
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("unprivileged", stderr.getvalue())

    def test_doctor_rejects_non_plist_powermetrics_output(self) -> None:
        def fake_run(command, **kwargs):
            self.assertEqual(command[:3], [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH])
            self.assertFalse(kwargs.get("text", False))
            return subprocess.CompletedProcess(command, 0, b"not a plist", b"")

        with mock.patch.object(asmond.platform, "platform", return_value="macOS-test"), mock.patch.object(asmond, "physical_machine", return_value=("arm64", False)), mock.patch.object(asmond, "refresh_sudo_credentials", return_value=(True, "")), mock.patch.object(asmond, "powermetrics_needs_sudo", return_value=True), mock.patch.object(asmond.subprocess, "run", side_effect=fake_run) as run:
            rows = asmond.diagnostic_rows(argparse.Namespace(mock=False, live=True, interval=1.0))
            run.assert_called_once()
        sample_row = next(row for row in rows if row[0] == "powermetrics sample")
        self.assertEqual(sample_row[1], "fail")
        self.assertIn("plist invalid", sample_row[2])

    def test_powermetrics_stream_reports_unexpected_eof(self) -> None:
        cache_refresh = mock.patch.object(asmond.AuxiliaryTemperatureCache, "refresh_async")
        cache_refresh.start()
        self.addCleanup(cache_refresh.stop)
        old_popen = asmond.subprocess.Popen
        old_refresh = asmond.refresh_sudo_credentials

        class EmptyPipe:
            def read(self, _size=-1):
                return b""

            def readline(self):
                return b""

        class EndedProcess:
            stdout = EmptyPipe()
            stderr = EmptyPipe()

            def poll(self):
                return 7

        try:
            asmond.refresh_sudo_credentials = lambda prompt=False: (True, "")
            asmond.subprocess.Popen = lambda *args, **kwargs: EndedProcess()
            samples = list(asmond.PowerMetricsStream(1000).samples())
        finally:
            asmond.subprocess.Popen = old_popen
            asmond.refresh_sudo_credentials = old_refresh

        self.assertEqual(len(samples), 1)
        self.assertIn("exit 7", samples[0].warning or "")

    def test_powermetrics_stream_stop_during_sudo_refresh_prevents_spawn(self) -> None:
        old_popen = asmond.subprocess.Popen
        old_refresh = asmond.refresh_sudo_credentials
        stream = asmond.PowerMetricsStream(1000)
        popen_calls = 0

        def refresh_and_stop(prompt=False):
            stream.stop()
            return True, ""

        def fake_popen(*args, **kwargs):
            nonlocal popen_calls
            popen_calls += 1
            raise AssertionError("powermetrics must not start after stop")

        try:
            asmond.refresh_sudo_credentials = refresh_and_stop
            asmond.subprocess.Popen = fake_popen
            self.assertEqual(list(stream.samples()), [])
        finally:
            asmond.subprocess.Popen = old_popen
            asmond.refresh_sudo_credentials = old_refresh

        self.assertEqual(popen_calls, 0)

    def test_stopped_stream_does_not_yield_decoded_buffered_values_or_warnings(self) -> None:
        for parse_error in (False, True):
            with self.subTest(parse_error=parse_error):
                stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
                proc = types.SimpleNamespace(stdout=io.BytesIO(plistlib.dumps({"sample": 1}) + b"\0" + plistlib.dumps({"sample": 2}) + b"\0"), stderr=io.BytesIO(), poll=lambda: 0)

                def parse(*_args, **_kwargs):
                    stream.stop_event.set()
                    if parse_error:
                        raise ValueError("parse interrupted by stop")
                    return asmond.MetricSample(cpu_power_mw=1234)

                with mock.patch.object(asmond, "refresh_sudo_credentials", return_value=(True, "")), mock.patch.object(asmond.subprocess, "Popen", return_value=proc), mock.patch.object(asmond, "sample_from_plist", side_effect=parse) as parsed:
                    self.assertEqual(list(stream.samples()), [])
                    parsed.assert_called_once()
                stream.stop()

    def test_powermetrics_stream_stop_closes_pipes_when_signalling_is_denied(self) -> None:
        for denied_signal in ("terminate", "kill"):
            with self.subTest(signal=denied_signal):
                stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
                process = mock.Mock()
                process.poll.return_value = None
                getattr(process, denied_signal).side_effect = PermissionError("operation not permitted")
                process.wait.side_effect = (
                    [asmond.subprocess.TimeoutExpired("powermetrics", 1), -13]
                    if denied_signal == "kill" else [-13]
                )
                stream.proc = process
                with mock.patch.object(asmond.subprocess, "run") as run:
                    stream.stop()
                self.assertTrue(stream.stop_event.is_set())
                process.stdout.close.assert_called_once()
                process.stderr.close.assert_called_once()
                self.assertEqual(process.wait.call_args, mock.call(timeout=1.5))
                if denied_signal == "terminate":
                    process.kill.assert_not_called()
                run.assert_not_called()

    def test_delayed_privileged_sampler_cleanup_targets_only_its_unreaped_child(self) -> None:
        stream = asmond.PowerMetricsStream(20000, include_temperatures=False)
        process = mock.Mock()
        process.pid = 12345
        process.args = [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH, "--sample-rate", "20000"]
        process.returncode = None
        process.poll.return_value = None
        process.terminate.side_effect = PermissionError("operation not permitted")
        process.wait.side_effect = [asmond.subprocess.TimeoutExpired("powermetrics", 1.5), -15]
        stream.proc = process
        with mock.patch.object(asmond.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            stream.stop()
        self.assertEqual(run.call_args.args[0], [asmond.SUDO_PATH, "-n", "/bin/kill", "-TERM", "12345"])
        self.assertEqual(run.call_args.kwargs["stdin"], asmond.subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["timeout"], 1)
        self.assertEqual(process.wait.call_count, 2)

    def test_privileged_sampler_cleanup_uses_kill_only_after_term_times_out(self) -> None:
        stream = asmond.PowerMetricsStream(20000, include_temperatures=False)
        process = mock.Mock(pid=12345, returncode=None)
        process.args = [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH]
        process.poll.return_value = None
        process.terminate.side_effect = PermissionError("operation not permitted")
        process.wait.side_effect = [
            asmond.subprocess.TimeoutExpired("powermetrics", 1.5),
            asmond.subprocess.TimeoutExpired("powermetrics", 1), -9,
        ]
        stream.proc = process
        with mock.patch.object(asmond.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            stream.stop()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [asmond.SUDO_PATH, "-n", "/bin/kill", "-TERM", "12345"],
            [asmond.SUDO_PATH, "-n", "/bin/kill", "-KILL", "12345"],
        ])

    def test_privileged_sampler_signal_rejects_foreign_reaped_or_unsafe_targets(self) -> None:
        stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
        for change in ("foreign", "reaped", "pid", "command", "signal"):
            with self.subTest(change=change):
                process = mock.Mock(pid=12345, returncode=None)
                process.args = [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH]
                stream.proc = process if change != "foreign" else None
                if change == "reaped":
                    process.returncode = 0
                if change == "pid":
                    process.pid = 1
                if change == "command":
                    process.args = [asmond.SUDO_PATH, "-n", "/bin/sleep"]
                with mock.patch.object(asmond.subprocess, "run") as run:
                    self.assertFalse(stream.signal_owned_sampler(process, "STOP" if change == "signal" else "TERM"))
                run.assert_not_called()

    def test_privileged_sampler_cleanup_warns_without_prompting_when_sudo_is_denied(self) -> None:
        stream = asmond.PowerMetricsStream(20000, include_temperatures=False)
        process = mock.Mock(pid=12345, returncode=None)
        process.args = [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH]
        process.poll.return_value = None
        process.terminate.side_effect = PermissionError("operation not permitted")
        process.wait.side_effect = asmond.subprocess.TimeoutExpired("powermetrics", 1.5)
        stream.proc = process
        with (
            mock.patch.object(asmond.subprocess, "run", return_value=mock.Mock(returncode=1)) as run,
            mock.patch.object(asmond, "print_console") as console,
        ):
            stream.stop()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1], "-n")
        console.assert_called_once()
        self.assertIn("cleanup delayed", console.call_args.args[0])

    def test_powermetrics_stream_closed_read_during_stop_is_not_a_sampler_error(self) -> None:
        stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
        process = mock.Mock()
        process.poll.return_value = None
        process.terminate.side_effect = PermissionError("operation not permitted")
        process.wait.return_value = -13
        process.stderr.readline.return_value = b""

        def read_and_stop(_size):
            stream.stop()
            raise ValueError("I/O operation on closed file")

        process.stdout.read.side_effect = read_and_stop
        with (
            mock.patch.object(asmond, "refresh_sudo_credentials", return_value=(True, "")),
            mock.patch.object(asmond.subprocess, "Popen", return_value=process),
        ):
            self.assertEqual(list(stream.samples()), [])
        process.stdout.close.assert_called_once()
        process.stderr.close.assert_called_once()

    def test_powermetrics_stream_stop_racing_popen_reaps_new_process(self) -> None:
        cache_refresh = mock.patch.object(asmond.AuxiliaryTemperatureCache, "refresh_async")
        cache_refresh.start()
        self.addCleanup(cache_refresh.stop)
        old_popen = asmond.subprocess.Popen
        old_refresh = asmond.refresh_sudo_credentials
        old_machine = asmond.physical_machine
        stream = asmond.PowerMetricsStream(1000)

        class RunningProcess:
            stdout = None
            stderr = None

            def __init__(self) -> None:
                self.running = True
                self.terminate_calls = 0
                self.wait_calls = 0

            def poll(self):
                return None if self.running else 0

            def terminate(self):
                self.terminate_calls += 1
                self.running = False

            def wait(self, timeout=None):
                self.wait_calls += 1
                return 0

            def kill(self):
                self.running = False

        process = RunningProcess()

        def popen_and_stop(*args, **kwargs):
            stream.stop()
            return process

        try:
            asmond.refresh_sudo_credentials = lambda prompt=False: (True, "")
            asmond.physical_machine = lambda: ("x86_64", False)
            asmond.subprocess.Popen = popen_and_stop
            self.assertEqual(list(stream.samples()), [])
        finally:
            asmond.subprocess.Popen = old_popen
            asmond.refresh_sudo_credentials = old_refresh
            asmond.physical_machine = old_machine

        self.assertIs(stream.proc, process)
        self.assertEqual(process.terminate_calls, 1)
        self.assertEqual(process.wait_calls, 1)
        self.assertFalse(process.running)

    def test_powermetrics_stream_does_not_enrich_top_level_invalid_sample(self) -> None:
        cache_refresh = mock.patch.object(asmond.AuxiliaryTemperatureCache, "refresh_async")
        cache_refresh.start()
        self.addCleanup(cache_refresh.stop)
        old_popen = asmond.subprocess.Popen
        old_refresh = asmond.refresh_sudo_credentials
        old_apply = asmond.apply_hid_temperatures
        payload = plistlib.dumps({"invalid": True, "processor": {"cpu_energy": 1000}}) + b"\0"
        apply_calls = 0

        class PayloadPipe:
            def __init__(self) -> None:
                self.remaining = payload

            def read(self, _size=-1):
                value, self.remaining = self.remaining, b""
                return value

            def readline(self):
                return b""

        class EndedProcess:
            stdout = PayloadPipe()
            stderr = PayloadPipe()

            def poll(self):
                return 0

        def fake_apply(sample):
            nonlocal apply_calls
            apply_calls += 1
            sample.cpu_temp_avg_c = 42.0

        try:
            asmond.refresh_sudo_credentials = lambda prompt=False: (True, "")
            asmond.subprocess.Popen = lambda *args, **kwargs: EndedProcess()
            asmond.apply_hid_temperatures = fake_apply
            samples = list(asmond.PowerMetricsStream(1000).samples())
        finally:
            asmond.subprocess.Popen = old_popen
            asmond.refresh_sudo_credentials = old_refresh
            asmond.apply_hid_temperatures = old_apply

        self.assertEqual(apply_calls, 0)
        self.assertGreaterEqual(len(samples), 1)
        self.assertEqual(samples[0].warning, asmond.INVALID_SAMPLE_WARNING)
        self.assertIsNone(samples[0].cpu_temp_avg_c)
        self.assertFalse(asmond.powermetrics_sample_is_usable(samples[0]))

    def test_mock_report_contains_anonymized_core_sections(self) -> None:
        args = argparse.Namespace(mock=True, live=False, interval=1.0)
        data = asmond.report_data(args)
        self.assertEqual(data["app"], "Asmond")
        self.assertIn("diagnostics", data)
        self.assertIn("snapshot", data)
        self.assertEqual(data["snapshot"]["usb_c"]["active_port"], "MagSafe")
        self.assertEqual(data["snapshot"]["usb_c"]["input_type"], "MagSafe")
        self.assertNotIn(str(Path.home()), data["settings_path"])

    def test_mock_core_labels_match_apple_global_cpu_ids(self) -> None:
        stream = asmond.MockStream(100)
        sample = next(stream.samples())

        self.assertEqual(
            [core.label for core in sample.cores],
            ["P6", "P7", "P8", "P9", "E0", "E1", "E2", "E3", "E4", "E5"],
        )

    def test_report_diagnostics_anonymize_user_local_command_paths(self) -> None:
        self.isolate_report_readers()
        old_home = asmond.real_user_home
        old_check = asmond.check_command
        old_can_write = asmond.can_write_settings
        try:
            asmond.real_user_home = lambda: Path("/Users/alice")
            asmond.check_command = lambda name: ("ok", f"/Users/alice/bin/{name}")
            asmond.can_write_settings = lambda: True
            rows = asmond.diagnostic_rows_for_report(argparse.Namespace(mock=True, live=False, interval=1.0), None)
        finally:
            asmond.real_user_home = old_home
            asmond.check_command = old_check
            asmond.can_write_settings = old_can_write

        powermetrics_row = next(row for row in rows if row[0] == "powermetrics")
        self.assertEqual(powermetrics_row, ("powermetrics", "ok", "~/bin/powermetrics"))

    def test_support_report_omits_free_form_usb_names_in_markdown_and_json(self):
        private = "SYNTHETIC_PRIVATE_DESCRIPTOR"
        device = asmond.UsbDeviceInfo(
            manufacturer=private + "_maker", product=private + "_device",
            storage_manufacturer=private + "_vendor", storage_model=private + "_drive",
            medium_type=private + "_medium", capacity_bytes=500_000_000_000,
        )
        usb = asmond.UsbCStats(ports=[asmond.UsbCPortStats(
            "USB-C 2", connected=True, device_info=device, active_transports=["USB3"],
            data_link_speed_bps=10_000_000_000,
        )])
        battery, memory = asmond.BatteryStats(), asmond.MemoryStats()
        with (mock.patch.object(asmond, "load_settings", return_value={}),
              mock.patch.object(asmond, "read_memory_stats", return_value=memory),
              mock.patch.object(asmond, "read_charge_stats", return_value=(battery, usb)),
              mock.patch.object(asmond, "collect_report_sample", return_value=None),
              mock.patch.object(asmond, "diagnostic_rows_for_report", return_value=[])):
            for flags in ([], ["--json"], ["--live"], ["--live", "--json"]):
                with self.subTest(flags=flags), contextlib.redirect_stdout(io.StringIO()) as stdout:
                    self.assertEqual(asmond.main(["report", *flags]), 0)
                self.assertNotIn(private, stdout.getvalue())
                self.assertIn("10 Gb/s", stdout.getvalue())
                self.assertIn("500 GB", stdout.getvalue())
        rows = asmond.data_source_rows(argparse.Namespace(mock=False), None, memory, battery, usb, asmond.IoStats(), [])
        self.assertIn(("USB-C 2 device", device.product), [(label, value) for label, value, _ in rows])

    def test_live_report_anonymizes_powermetrics_warning_in_snapshot_and_diagnostics(self) -> None:
        self.isolate_report_readers()
        old_home = asmond.real_user_home
        try:
            asmond.real_user_home = lambda: Path("/Users/alice")
            sample = asmond.MetricSample(warning="failed at /Users/alice/Private/job\x1b")
            snapshot = asmond.sample_to_report_dict(sample)
            rows = asmond.diagnostic_rows_for_report(
                argparse.Namespace(mock=False, live=True, interval=1.0),
                sample,
            )
        finally:
            asmond.real_user_home = old_home

        self.assertEqual(snapshot["warning"], "failed at ~/Private/job?")
        sample_row = next(row for row in rows if row[0] == "powermetrics sample")
        self.assertEqual(sample_row, ("powermetrics sample", "fail", "failed at ~/Private/job?"))

    def test_live_report_distinguishes_partial_from_unusable_powermetrics_sample(self) -> None:
        self.isolate_report_readers()
        partial = asmond.sample_from_plist(
            {
                "processor": {"cpu_energy": 1000},
                "gpu": {"invalid": True},
            },
            interval_s=1.0,
        )
        invalid = asmond.sample_from_plist(
            {"invalid": True, "processor": {"cpu_energy": 1000}},
            interval_s=1.0,
        )
        args = argparse.Namespace(mock=False, live=True, interval=1.0)

        partial_row = next(
            row
            for row in asmond.diagnostic_rows_for_report(args, partial)
            if row[0] == "powermetrics sample"
        )
        invalid_row = next(
            row
            for row in asmond.diagnostic_rows_for_report(args, invalid)
            if row[0] == "powermetrics sample"
        )

        self.assertEqual(partial_row[1], "warn")
        self.assertIn("ignored 1 invalid block", partial_row[2])
        self.assertEqual(invalid_row[1], "fail")

    def test_source_status_marks_missing_expected_sources(self) -> None:
        args = argparse.Namespace(mock=False, show_io=True, layout="full")
        text = asmond.source_status(
            args,
            asmond.MetricSample(warning="sampler stopped"),
            asmond.MemoryStats(),
            asmond.BatteryStats(),
            asmond.UsbCStats(),
            asmond.IoStats(),
            [],
            "left",
        )
        self.assertIn("src pm", text)
        self.assertIn("miss", text)
        self.assertIn("ioreg", text)
        self.assertIn("ps", text)

    def test_source_status_includes_side_metric_warnings(self) -> None:
        args = argparse.Namespace(mock=False, show_io=False, layout="focus")
        text = asmond.source_status(
            args,
            asmond.MetricSample(),
            asmond.MemoryStats(total_bytes=1, available_bytes=1),
            asmond.BatteryStats(charge_pct=50.0),
            asmond.UsbCStats(),
            asmond.IoStats(),
            [],
            "hidden",
            ("vm:RuntimeError", "io:TimeoutError"),
        )
        self.assertIn("warn vm:RuntimeError,io:TimeoutError", text)

    @mock.patch.object(asmond, "read_cpu_load_snapshot", new=lambda: asmond.CpuLoadSnapshot((0, 0, 0, 0)))
    def test_side_worker_reports_polling_errors(self) -> None:
        old_memory = asmond.read_memory_stats
        old_charge = asmond.read_charge_stats
        updates: queue.Queue[asmond.SideMetricsUpdate] = queue.Queue()
        stop_event = threading.Event()

        def broken_memory():
            raise RuntimeError("boom")

        try:
            asmond.read_memory_stats = broken_memory
            asmond.read_charge_stats = lambda *_, **__: (asmond.BatteryStats(), asmond.UsbCStats())
            worker = threading.Thread(
                target=asmond.side_metrics_worker,
                args=(updates, stop_event, asmond.SideMetricsPollState(), False),
                daemon=True,
            )
            worker.start()
            deadline = time.monotonic() + 1.0
            warnings: list[str] = []
            while time.monotonic() < deadline and not warnings:
                try:
                    warnings.extend(updates.get(timeout=0.1).warnings)
                except queue.Empty:
                    pass
            self.assertIn("vm:RuntimeError", warnings)
        finally:
            stop_event.set()
            if "worker" in locals():
                worker.join(timeout=1.0)
            asmond.read_memory_stats = old_memory
            asmond.read_charge_stats = old_charge

    def test_display_path_uses_path_relative_to_home(self) -> None:
        old_home = asmond.real_user_home
        try:
            asmond.real_user_home = lambda: Path("/Users/alice")
            self.assertEqual(asmond.display_path(Path("/Users/alice/Library/x")), "~/Library/x")
            self.assertEqual(asmond.display_path(Path("/Users/alice2/Library/x")), "/Users/alice2/Library/x")
        finally:
            asmond.real_user_home = old_home

    def test_anonymize_text_paths_handles_embedded_home_and_controls(self) -> None:
        old_home = asmond.real_user_home
        try:
            asmond.real_user_home = lambda: Path("/Users/alice")
            text = asmond.anonymize_text_paths("failed at /Users/alice/Library/x\nnext")
            self.assertEqual(text, "failed at ~/Library/x?next")
            self.assertEqual(asmond.anonymize_text_paths("/Users/alice2/x"), "/Users/alice2/x")
        finally:
            asmond.real_user_home = old_home

    def test_terminal_text_replaces_control_characters(self) -> None:
        self.assertEqual(asmond.sanitize_terminal_text("ok\x1b[31m\n"), "ok?[31m?")
        self.assertEqual(
            asmond.sanitize_terminal_text("x\u009b31m\u009dtitle\u009c"),
            "x?31m?title?",
        )
        self.assertEqual(asmond.sanitize_terminal_text("a\u2028b\u2029c"), "a?b?c")
        self.assertEqual(asmond.sanitize_terminal_text("left\u202eright"), "left?right")

    def test_probe_text_keeps_degree_in_utf8_and_falls_back_under_ascii(self) -> None:
        sample = asmond.MetricSample(soc_temp_c=40.0, temp_max_c=42.0)
        self.assertEqual(asmond.encoding_safe_text("40.0°C · CPU", "utf-8"), "40.0°C · CPU")

        raw = io.BytesIO()
        ascii_stream = io.TextIOWrapper(raw, encoding="ascii", errors="strict")
        with contextlib.redirect_stdout(ascii_stream):
            asmond.print_sample(sample)
        ascii_stream.flush()
        output = raw.getvalue().decode("ascii")

        self.assertIn("Temp avg:     40.0 C", output)
        self.assertIn("Temp max:     42.0 C", output)
        self.assertNotIn("?C", output)

    def test_live_report_reuses_collected_powermetrics_sample(self) -> None:
        self.isolate_report_readers()
        calls: list[list[str]] = []
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access
        old_memory = asmond.read_memory_stats
        old_charge = asmond.read_charge_stats
        payload = plistlib.dumps({"processor": {"cpu_power": 123}, "thermal_pressure": "Nominal"})

        def fake_run(command, **kwargs):
            if asmond.POWERMETRICS_PATH not in command:
                raise AssertionError(f"unexpected system command in report fixture: {command}")
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, payload, b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            asmond.read_memory_stats = lambda: asmond.MemoryStats()
            asmond.read_charge_stats = lambda *_, **__: (asmond.BatteryStats(), asmond.UsbCStats())
            args = argparse.Namespace(mock=False, live=True, interval=1.0)
            data = asmond.report_data(args)
            self.assertEqual(len(calls), 1)
            self.assertEqual(data["snapshot"]["powermetrics"]["cpu_power"], "123 mW")
            self.assertEqual(data["diagnostics"][-1]["name"], "powermetrics sample")
            self.assertEqual(data["diagnostics"][-1]["status"], "ok")
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure
            asmond.read_memory_stats = old_memory
            asmond.read_charge_stats = old_charge

    def test_live_intel_report_uses_mach_cpu_source(self) -> None:
        self.isolate_report_readers()
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access
        old_memory = asmond.read_memory_stats
        old_charge = asmond.read_charge_stats
        old_cpu = asmond.read_cpu_load_snapshot
        payload = plistlib.dumps(
            {
                "processor": {
                    "package_watts": 6.0,
                    "cpu_watts": 3.0,
                    "packages": [
                        {
                            "cores_active_ratio": 0.90,
                            "cores": [
                                {"core": 0, "c_state_ratio": 0.1},
                                {"core": 1, "c_state_ratio": 0.1},
                            ],
                        }
                    ],
                }
            }
        )
        snapshots = iter(
            [
                asmond.CpuLoadSnapshot((100, 100, 100, 0)),
                asmond.CpuLoadSnapshot((110, 120, 170, 0)),
            ]
        )

        def fake_run(command, **kwargs):
            if asmond.POWERMETRICS_PATH not in command:
                raise AssertionError(f"unexpected system command in report fixture: {command}")
            return subprocess.CompletedProcess(command, 0, payload, b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            asmond.read_memory_stats = lambda: asmond.MemoryStats()
            asmond.read_charge_stats = lambda *_, **__: (asmond.BatteryStats(), asmond.UsbCStats())
            asmond.read_cpu_load_snapshot = lambda: next(snapshots)
            args = argparse.Namespace(mock=False, live=True, interval=1.0)
            data = asmond.report_data(args)
            self.assertEqual(data["snapshot"]["powermetrics"]["cpu_usage"], "30%")
            self.assertEqual(data["snapshot"]["powermetrics"]["cpu_usage_source"], "mach")
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure
            asmond.read_memory_stats = old_memory
            asmond.read_charge_stats = old_charge
            asmond.read_cpu_load_snapshot = old_cpu

    def test_live_report_timeout_returns_warning_sample(self) -> None:
        self.isolate_report_readers()
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access
        old_memory = asmond.read_memory_stats
        old_charge = asmond.read_charge_stats

        def fake_run(command, **kwargs):
            if asmond.POWERMETRICS_PATH not in command:
                raise AssertionError(f"unexpected system command in report fixture: {command}")
            raise subprocess.TimeoutExpired(command, timeout=kwargs.get("timeout"))

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            asmond.read_memory_stats = lambda: asmond.MemoryStats()
            asmond.read_charge_stats = lambda *_, **__: (asmond.BatteryStats(), asmond.UsbCStats())
            args = argparse.Namespace(mock=False, live=True, interval=1.0)
            data = asmond.report_data(args)
            self.assertIn("timed out", data["snapshot"]["powermetrics"]["warning"])
            self.assertEqual(data["diagnostics"][-1]["name"], "powermetrics sample")
            self.assertEqual(data["diagnostics"][-1]["status"], "fail")
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure
            asmond.read_memory_stats = old_memory
            asmond.read_charge_stats = old_charge

    def test_probe_returns_error_for_invalid_plist(self) -> None:
        self.isolate_report_readers()
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, b"not a plist", b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            args = argparse.Namespace(mock=False, interval=1.0, raw=False)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(asmond.run_probe(args), 1)
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure

    def test_intel_probe_uses_mach_cpu_source_and_intel_labels(self) -> None:
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access
        old_cpu = asmond.read_cpu_load_snapshot
        payload = plistlib.dumps(
            {
                "processor": {
                    "package_watts": 6.0,
                    "cpu_watts": 3.0,
                    "igpu_watts": 0.1,
                    "freq_hz": 2_230_000_000,
                    "packages": [{"cores_active_ratio": 0.9}],
                },
                "smc": {"cpu_die": 79.2, "fan": 1200},
            }
        )
        snapshots = iter(
            [
                asmond.CpuLoadSnapshot((100, 100, 100, 0)),
                asmond.CpuLoadSnapshot((110, 120, 170, 0)),
            ]
        )

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, payload, b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            asmond.read_cpu_load_snapshot = lambda: next(snapshots)
            args = argparse.Namespace(mock=False, interval=1.0, raw=False)
            output = io.StringIO()
            with (contextlib.redirect_stdout(output),
                  mock.patch.object(asmond.SMC_TEMPS, "read", return_value=asmond_smc.SMCTemperatureSample()),
                  mock.patch.object(asmond.SSD_TEMPS, "snapshot", return_value=None)):
                self.assertEqual(asmond.run_probe(args), 0)
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure
            asmond.read_cpu_load_snapshot = old_cpu

        text = output.getvalue()
        self.assertIn("Package:      6.00 W", text)
        self.assertIn("CPU usage:    30%  2.23 GHz", text)
        self.assertIn("Temp avg:     79.2°C", text)
        self.assertIn("Fan:          1200 rpm", text)
        self.assertNotIn("\nP usage:", text)
        self.assertNotIn("\nE usage:", text)

    def test_mock_flag_is_accepted_after_subcommands(self) -> None:
        for argv in (["probe", "--mock"], ["doctor", "--mock"], ["report", "--mock"]):
            with self.subTest(argv=argv):
                args = asmond.build_parser().parse_args(argv)
                self.assertTrue(args.mock)

    def test_probe_raw_help_says_values_are_not_anonymized(self) -> None:
        parser = asmond.build_parser()
        probe_action = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
        help_text = probe_action.choices["probe"].format_help()
        normalized_help = " ".join(help_text.split())
        self.assertIn("keys and values", normalized_help)
        self.assertIn("not anonymized", normalized_help)

    def test_mock_live_report_labels_demo_sample(self) -> None:
        self.isolate_report_readers()
        args = argparse.Namespace(mock=True, live=True, interval=1.0)
        data = asmond.report_data(args)
        self.assertEqual(data["diagnostics"][-1], {"name": "mock sample", "status": "ok", "note": "generated demo snapshot"})

    def test_print_sample_uses_effective_total_power(self) -> None:
        sample = asmond.MetricSample(telemetry_source="apple", cpu_power_mw=100, gpu_power_mw=50, fan_rpm=1196)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            asmond.print_sample(sample)
        self.assertIn("SoC/Total:    150 mW", output.getvalue())
        self.assertIn("Fan:          1196 rpm", output.getvalue())

    def test_probe_and_report_keep_performance_limits_separate_from_throttling(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "thermal_pressure": "Nominal",
                "processor": {
                    "package_watts": 5.0,
                    "packages": [
                        {"perf_limit_reasons": ["CPU LIMIT THERMAL", "CPU LIMIT TURBO_ATTENUATION"]}
                    ],
                },
            }
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            asmond.print_sample(sample)

        text = output.getvalue()
        self.assertIn("Thermal:      Nominal", text)
        self.assertIn("Throttled:    False", text)
        self.assertIn("Perf reasons: CPU LIMIT THERMAL, CPU LIMIT TURBO_ATTENUATION", text)
        self.assertNotIn("Throttle:     CPU LIMIT", text)

        report = asmond.sample_to_report_dict(sample)
        self.assertIsNotNone(report)
        assert report is not None
        self.assertFalse(report["throttled"])
        self.assertEqual(report["throttle_reasons"], [])
        self.assertEqual(
            report["performance_limit_reasons"],
            ["CPU LIMIT THERMAL", "CPU LIMIT TURBO_ATTENUATION"],
        )


class PackagingTests(IsolatedTestCase):
    @local_process_test
    def test_intel_collector_redacts_process_task_names_and_pids(self) -> None:
        script_path = Path(__file__).parent / "tools" / "collect-intel-mac-research.sh"
        script = script_path.read_text(encoding="utf-8")
        function = script.split("sanitize_text() {", 1)[1].split("\n}\n\nsanitize_plist()", 1)[0]
        sanitizer = function.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        header = (script_path.parents[1] / "tests/fixtures/process_gpu_zero.txt").read_text().splitlines()[0]
        task_text = (
            f"proc_pidpath 735 failed(0)\n{header}\n"
            f"{'mdsync 123':35}{82135:<7}410.38 11.58 0.00 0.00 11.80 3.93 0.00 15.62\n"
            f"{'ALL_TASKS':35}{-2:<7}500.00 20.00 1.00 2.00 3.00 4.00 5.00 6.00\n"
            f"{'Unexpected 444':35}{8481:<7}1 2 3 4 5 6 7\n"
            f"{'Unknown':35}{8482:<7}1 2 3 4 5 6 n/a 8\n"
            f"{header.removesuffix('  Energy Impact')}\n"
            f"{'Another app':35}{8483:<7}1 2 3 4 5 6 7\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.txt"
            target = Path(tmp) / "target.txt"
            source.write_text(task_text, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-", str(source), str(target), "process-tasks"],
                input=sanitizer,
                text=True,
                check=False,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            redacted = target.read_text(encoding="utf-8")

        self.assertIn("proc_pidpath <pid> failed", redacted)
        self.assertIn("process_002 1002 1 2 3 4 5 6 7", redacted)
        self.assertIn("Omitted 2 unrecognized task lines", redacted)
        for private in ("Unexpected", "Unknown", "Another app", "8481", "8482", "8483"):
            self.assertNotIn(private, redacted)
        self.assertIn("process_001 1001 410.38", redacted)
        self.assertIn("all_tasks -2 500.00", redacted)
        self.assertNotIn("mdsync", redacted)
        self.assertNotIn("82135", redacted)
        self.assertNotIn("735", redacted)

    @local_process_test
    def test_intel_collector_redacts_boot_arguments_in_default_text_mode(self) -> None:
        script_path = Path(__file__).parent / "tools" / "collect-intel-mac-research.sh"
        script = script_path.read_text(encoding="utf-8")
        function = script.split("sanitize_text() {", 1)[1].split("\n}\n\nsanitize_plist()", 1)[0]
        sanitizer = function.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.txt"
            target = Path(tmp) / "target.txt"
            source.write_text(
                "Boot arguments: keepsyms=1 api_token=private-value\n"
                "proc_pidpath 735 failed(0)\n"
                "OS version: 23J30\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-", str(source), str(target), "text"],
                input=sanitizer,
                text=True,
                check=False,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            redacted = target.read_text(encoding="utf-8")

        self.assertEqual(
            redacted,
            "Boot arguments: <redacted>\nproc_pidpath <pid> failed(0)\nOS version: 23J30\n",
        )
        self.assertNotIn("private-value", redacted)
        self.assertNotIn("735", redacted)

    @local_process_test
    def test_intel_collector_tui_harness_supports_timed_soak(self) -> None:
        script_path = Path(__file__).parent / "tools" / "collect-intel-mac-research.sh"
        script = script_path.read_text(encoding="utf-8")
        function = script.split("run_tui_smoke() {", 1)[1].split("\n}\n\ncat >", 1)[0]
        harness = function.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            fake_tui = target / "fake_tui.py"
            status_path = target / "status.txt"
            fake_tui.write_text(
                """
import os
import select
import sys
import time
import tty

assert os.environ.get("TERM") == "xterm-256color"
tty.setcbreak(sys.stdin.fileno())
counter = 0
while True:
    print(f"last sample 12:00:{counter % 60:02d}", flush=True)
    ready, _, _ = select.select([sys.stdin], [], [], 0.05)
    if ready and sys.stdin.read(1) == "q":
        break
    counter += 1
    time.sleep(0.01)
""".lstrip(),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-", str(status_path), "1", sys.executable, str(fake_tui)],
                env={**os.environ, "TERM": "dumb"},
                input=harness,
                text=True,
                check=False,
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            values = dict(
                line.split("=", 1)
                for line in status_path.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )

        self.assertEqual(values["exit_code"], "0")
        self.assertEqual(values["quit_sent"], "1")
        self.assertEqual(values["requested_seconds"], "1")
        self.assertEqual(values["traceback_seen"], "0")
        self.assertEqual(values["sudo_refresh_failed_seen"], "0")
        self.assertEqual(values["sampler_restart_seen"], "0")
        self.assertEqual(values["stale_seen"], "0")
        self.assertEqual(values["activity_windows_expected"], "1")
        self.assertEqual(values["activity_windows_seen"], "1")
        self.assertEqual(values["activity_windows_missed"], "0")
        self.assertGreaterEqual(int(values["sample_timestamps_seen"]), 2)
        self.assertGreater(int(values["bytes_seen"]), 0)

    @local_process_test
    def test_install_layout_runs_with_helper_modules_beside_entrypoint(self) -> None:
        root = Path(__file__).parent
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            for path in root.glob("asmond*.py"):
                shutil.copy2(path, target / path.name)
            proc = subprocess.run(
                [sys.executable, str(target / "asmond.py"), "--version"],
                cwd="/tmp",
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, f"Asmond {asmond.VERSION}\n")

    def test_manual_version_matches_runtime(self) -> None:
        manual_header = (Path(__file__).parent / "man" / "asmond.1").read_text(encoding="utf-8").splitlines()[0]
        self.assertIn(f'"Asmond {asmond.VERSION}"', manual_header)


class SettingsTests(IsolatedTestCase):
    def test_custom_grid_profiles_round_trip_with_classic_legacy_copy(self) -> None:
        classic = {"upper_left": {"panel": "battery", "detail": "normal"}}
        balanced = {"cell_1": {"panel": "cable", "detail": "compact"}}
        columns = {"cell_6": {"panel": "process", "detail": "detail"}}
        args = argparse.Namespace(
            theme="classic", interval=1.0, layout="custom", show_io=False,
            custom_grid="balanced", custom_layout=balanced,
            custom_layouts={"classic": classic, "columns": columns},
            custom_slot="cell_1", custom_name="My desk",
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(settings_path, args, asmond.settings_schema()))
            raw = json.loads(settings_path.read_text())
            self.assertEqual(raw["custom_layout"], classic)
            self.assertEqual(raw["custom_layouts"], {"classic": classic, "balanced": balanced, "columns": columns})
            restored = asmond_settings.load_settings(settings_path, asmond.settings_schema())
            self.assertEqual(restored["custom_grid"], "balanced")
            self.assertEqual(restored["custom_layout"], balanced)
            self.assertEqual(restored["custom_layouts"], raw["custom_layouts"])
            self.assertEqual(restored["custom_slot"], "cell_1")
            with mock.patch.object(asmond, "SETTINGS_PATH", settings_path):
                parsed = asmond.build_parser().parse_args(["--mock", "--layout", "custom"])
            self.assertEqual(parsed.custom_grid, "balanced")
            self.assertEqual(parsed.custom_layout, balanced)
            self.assertEqual(parsed.custom_name, "My desk")

    def test_legacy_custom_layout_migrates_to_classic_without_losing_assignments(self) -> None:
        classic = {"right_middle": {"panel": "process", "detail": "detail"}}
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            settings_path.write_text(json.dumps({"layout": "custom", "custom_layout": classic, "custom_name": "Old desk"}))
            with mock.patch.object(asmond, "SETTINGS_PATH", settings_path):
                args = asmond.build_parser().parse_args(["--mock"])
            self.assertEqual(args.custom_grid, "classic")
            self.assertEqual(args.custom_layout, classic)
            self.assertIsNone(asmond_settings.save_settings(settings_path, args, asmond.settings_schema()))
            restored = asmond_settings.load_settings(settings_path, asmond.settings_schema())
            self.assertEqual(restored["custom_layouts"]["classic"], classic)
            self.assertEqual(restored["custom_name"], "Old desk")

    def test_malformed_grid_profiles_fall_back_without_exposing_invalid_slots(self) -> None:
        legacy = {"upper_left": {"panel": "ram", "detail": "compact"}}
        invalid = {
            "custom_grid": ["columns"], "custom_layout": legacy, "custom_slot": "cell_9",
            "custom_layouts": {
                "classic": [],
                "balanced": {"cell_1": {"panel": "battery", "detail": "invalid"}, "cell_6": {"panel": "process"}},
                "unknown": {"cell_1": {"panel": "ram"}},
            },
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            settings_path.write_text(json.dumps(invalid))
            restored = asmond_settings.load_settings(settings_path, asmond.settings_schema())
        self.assertEqual(restored["custom_grid"], "classic")
        self.assertEqual(restored["custom_layout"], legacy)
        self.assertEqual(restored["custom_layouts"]["balanced"], {"cell_1": {"panel": "battery", "detail": "normal"}})
        self.assertNotIn("custom_slot", restored)
        self.assertNotIn("unknown", restored["custom_layouts"])

    def test_independent_charge_blocks_and_legacy_slots_round_trip(self) -> None:
        custom = {
            "upper_left": {"panel": "battery", "detail": "normal"},
            "upper_right": {"panel": "power_input", "detail": "detail"},
            "right_lower": {"panel": "cable", "detail": "compact"},
            "right_middle": {"panel": "charge", "detail": "normal"},
        }
        args = argparse.Namespace(
            theme="classic", interval=1.0, layout="custom", show_io=False,
            custom_layout=custom, custom_name="Charge desk", custom_slot="upper_right",
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(settings_path, args, asmond.settings_schema()))
            restored = asmond_settings.load_settings(settings_path, asmond.settings_schema())
            self.assertEqual(restored["custom_layout"], custom)
            self.assertEqual(restored["custom_name"], "Charge desk")
            self.assertEqual(restored["custom_slot"], "upper_right")

    def test_rss_process_sort_survives_settings_round_trip(self) -> None:
        args = argparse.Namespace(theme="classic", interval=1.0, layout="full", show_io=False, process_sort="rss")
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(settings_path, args, asmond.settings_schema()))
            self.assertEqual(asmond_settings.load_settings(settings_path, asmond.settings_schema())["process_sort"], "mem")

    def test_save_and_load_all_interactive_settings(self) -> None:
        old_path = asmond.SETTINGS_PATH
        with tempfile.TemporaryDirectory() as tmp_dir:
            asmond.SETTINGS_PATH = Path(tmp_dir) / "settings.json"
            try:
                args = argparse.Namespace(
                    theme="dracula",
                    interval=0.2,
                    layout="compact",
                    show_io=True,
                    upper_power_mode="gpu",
                    lower_power_mode="ane",
                    upper_io_mode="disk_write",
                    lower_io_mode="net_out",
                    load_view="graph",
                    process_panel="right",
                    process_sort="ram",
                    charge_panel="usb",
                    allow_root_kill=True,
                    alert_temp_c=90.0,
                    alert_swap_gib=2.5,
                    alert_battery_drain_w=20.0,
                    custom_slot="right_middle",
                    custom_layout={"right_middle": {"panel": "process", "detail": "detail"}},
                    custom_name="LLM view",
                )
                asmond.save_settings(args)
                self.assertEqual(
                    asmond.load_settings(),
                    {
                        "theme": "dracula",
                        "interval": 0.2,
                        "layout": "compact",
                        "show_io": True,
                        "rounded_borders": True,
                        "show_ssd": True,
                        "revoke_sudo_on_exit": False,
                        "diagnostics_in_cycle": True,
                        "diagnostics_in_focus": True,
                        "upper_power_mode": "gpu",
                        "lower_power_mode": "ane",
                        "upper_io_mode": "disk_write",
                        "lower_io_mode": "net_out",
                        "load_view": "graph",
                        "process_panel": "right",
                        "process_sort": "ram",
                        "charge_panel": "usb",
                        "graph_view": "power",
                        "graph_hover": True,
                        "graph_history_minutes": 10,
                        "allow_root_kill": True,
                        "alert_temp_c": 90.0,
                        "alert_swap_gib": 2.5,
                        "alert_battery_drain_w": 20.0,
                        "custom_slot": "right_middle",
                        "custom_layout": {"right_middle": {"panel": "process", "detail": "detail"}},
                        "custom_name": "LLM view",
                    },
                )
            finally:
                asmond.SETTINGS_PATH = old_path

    def test_menu_value_text_formats_alerts(self) -> None:
        args = argparse.Namespace(
            theme="classic",
            layout="full",
            interval=0.5,
            show_io=False,
            alert_temp_c=88.0,
            alert_swap_gib=1.5,
            alert_battery_drain_w=18.0,
        )
        self.assertEqual(
            asmond.menu_value_text("alert_temp", args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery"),
            "88.0°C",
        )
        self.assertEqual(
            asmond.menu_value_text("alert_swap", args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery"),
            "1.50 GiB",
        )

    def test_legacy_layout_names_map_to_focus(self) -> None:
        old_path = asmond.SETTINGS_PATH
        with tempfile.TemporaryDirectory() as tmp_dir:
            asmond.SETTINGS_PATH = Path(tmp_dir) / "settings.json"
            try:
                asmond.SETTINGS_PATH.write_text('{"layout": "thermals-only"}', encoding="utf-8")
                self.assertEqual(asmond.load_settings()["layout"], "focus")
                args = argparse.Namespace(
                    theme="classic",
                    interval=1.0,
                    layout="power-only",
                    show_io=False,
                    upper_power_mode="soc",
                    lower_power_mode="cpu",
                    upper_io_mode="disk_read",
                    lower_io_mode="net_in",
                    load_view="rows",
                    process_panel="hidden",
                    process_sort="cpu",
                    charge_panel="battery",
                    allow_root_kill=False,
                    alert_temp_c=85.0,
                    alert_swap_gib=1.0,
                    alert_battery_drain_w=15.0,
                    custom_slot="upper_left",
                    custom_layout={},
                    custom_name="full",
                )
                asmond.save_settings(args)
                self.assertEqual(asmond.load_settings()["layout"], "focus")
                self.assertNotIn("custom_name", asmond.load_settings())
            finally:
                asmond.SETTINGS_PATH = old_path

    def test_default_settings_path_uses_application_support(self) -> None:
        old_env = os.environ.get(asmond.SETTINGS_DIR_ENV)
        with tempfile.TemporaryDirectory() as tmp_dir:
            os.environ[asmond.SETTINGS_DIR_ENV] = tmp_dir
            try:
                self.assertEqual(asmond.default_settings_path(), Path(tmp_dir) / "settings.json")
            finally:
                if old_env is None:
                    os.environ.pop(asmond.SETTINGS_DIR_ENV, None)
                else:
                    os.environ[asmond.SETTINGS_DIR_ENV] = old_env

    def test_remove_settings_deletes_file(self) -> None:
        old_path = asmond.SETTINGS_PATH
        with tempfile.TemporaryDirectory() as tmp_dir:
            asmond.SETTINGS_PATH = Path(tmp_dir) / "Asmond" / "settings.json"
            try:
                asmond.SETTINGS_PATH.parent.mkdir()
                asmond.SETTINGS_PATH.write_text("{}", encoding="utf-8")
                self.assertIsNone(asmond.remove_settings())
                self.assertFalse(asmond.SETTINGS_PATH.exists())
            finally:
                asmond.SETTINGS_PATH = old_path

    def test_root_ui_never_writes_settings(self) -> None:
        old_root = asmond.is_root_process
        old_save = asmond._save_settings
        calls: list[Path] = []
        try:
            asmond.is_root_process = lambda: True
            asmond._save_settings = lambda path, args, schema: calls.append(path)
            error = asmond.save_settings(argparse.Namespace())
        finally:
            asmond.is_root_process = old_root
            asmond._save_settings = old_save
        self.assertIn("runs as root", error or "")
        self.assertEqual(calls, [])

    @local_process_test
    def test_fifo_settings_cannot_block_even_through_a_symlink(self):
        program = Path(__file__).with_name("asmond.py")
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / "settings.json"
            env = dict(os.environ, ASMOND_SETTINGS_DIR=directory)
            for target in (settings, Path(directory) / "pipe"):
                os.mkfifo(target)
                if target != settings:
                    settings.symlink_to(target)
                result = subprocess.run([sys.executable, "-B", str(program), "--version"],
                                        env=env, capture_output=True, text=True, timeout=4)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), f"Asmond {asmond.VERSION}")
                settings.unlink()

    def test_extreme_or_nonfinite_settings_are_ignored_without_blocking_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "settings.json"
            path.write_text(
                '{"interval": 9999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999, "alert_temp_c": NaN, "alert_swap_gib": true}',
                encoding="utf-8",
            )
            settings = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertNotIn("interval", settings)
        self.assertNotIn("alert_temp_c", settings)
        self.assertNotIn("alert_swap_gib", settings)
        self.assertIn("interval", settings["__warning__"])

    def test_save_settings_rejects_symlink_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            target = root / "target"
            target.mkdir()
            link = root / "Asmond"
            link.symlink_to(target, target_is_directory=True)
            args = argparse.Namespace(
                theme="classic",
                interval=1.0,
                layout="full",
                show_io=False,
                upper_power_mode="soc",
                lower_power_mode="cpu",
                upper_io_mode="disk_read",
                lower_io_mode="net_in",
                load_view="rows",
                process_panel="hidden",
                process_sort="cpu",
                charge_panel="battery",
                allow_root_kill=False,
                alert_temp_c=85.0,
                alert_swap_gib=1.0,
                alert_battery_drain_w=15.0,
                custom_slot="upper_left",
                custom_layout={},
                custom_name="",
            )
            error = asmond_settings.save_settings(link / "settings.json", args, asmond.settings_schema())
            self.assertIsNotNone(error)
            self.assertFalse((target / "settings.json").exists())

    def test_save_settings_rejects_non_regular_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "settings.json"
            path.mkdir()
            args = argparse.Namespace(
                theme="classic",
                interval=1.0,
                layout="full",
                show_io=False,
                upper_power_mode="soc",
                lower_power_mode="cpu",
                upper_io_mode="disk_read",
                lower_io_mode="net_in",
                load_view="rows",
                process_panel="hidden",
                process_sort="cpu",
                charge_panel="battery",
                allow_root_kill=False,
                alert_temp_c=85.0,
                alert_swap_gib=1.0,
                alert_battery_drain_w=15.0,
                custom_slot="upper_left",
                custom_layout={},
                custom_name="",
            )
            error = asmond_settings.save_settings(path, args, asmond.settings_schema())
            self.assertIn("regular file", error or "")


class ClockCacheTests(IsolatedTestCase):
    def test_main_loop_early_recovery_retries_later_stalls_without_losing_known_eof(self):
        for case in ("early_recovery", "eof_before_final_sample", "eof_after_final_sample", "eof_while_retry_pending"):
            with self.subTest(case=case):
                now, streams, frames, queues = [100.0], [], [], []
                real_queue = asmond.SampleQueue
                class SampleQueue(real_queue):
                    on_empty = None
                    def get_nowait(self):
                        try:
                            return super().get_nowait()
                        except queue.Empty:
                            if self.on_empty is not None:
                                callback, self.on_empty = self.on_empty, None
                                # Reproduce publication after the empty check:
                                # sample is queued before EOF, but the main
                                # loop observes EOF before its next sample poll.
                                callback()
                            raise
                def make_queue(*args, **kwargs):
                    result = SampleQueue(*args, **kwargs) if not queues else real_queue(*args, **kwargs)
                    queues.append(result)
                    return result
                def reading(power):
                    return asmond.MetricSample(telemetry_source="apple", cpu_power_mw=power, p_freq_mhz=3200, e_freq_mhz=1800, gpu_freq_mhz=600)
                class Stream:
                    ending_sample = None
                    def __init__(self, interval):
                        streams.append(self)
                        self.number = len(streams)
                    def samples(self):
                        if self.ending_sample is not None:
                            yield self.ending_sample
                    def finish(self):
                        self.ending_sample = reading(1500)
                        self.pump(*self.pump_args)
                    def stop(self):
                        pass
                class Thread:
                    def __init__(self, target=None, args=(), **kwargs):
                        self.target, self.args = target, args
                        self.ident = None
                    def start(self):
                        self.ident = 1
                        if self.target.__name__ == "pump":
                            stream, _generation, destination = self.args
                            stream.destination = destination
                            stream.pump, stream.pump_args = self.target, self.args
                            destination.put(reading(stream.number * 1000))
                    def is_alive(self):
                        return False
                    def join(self, **kwargs):
                        pass
                class Window(LayoutTests.RecordingWindow):
                    def nodelay(self, *args):
                        pass
                    def timeout(self, *args):
                        pass
                    def getch(self):
                        current = now[0]
                        if case in ("early_recovery", "eof_while_retry_pending"):
                            end = 116 if case == "early_recovery" else 107
                            if current >= end:
                                return ord("q")
                            if current < 106:
                                now[0] += 1
                            elif current == 106:
                                if case == "early_recovery":
                                    streams[0].destination.put(reading(1500))
                                    now[0] = 106.2
                                else:
                                    queues[0].on_empty = streams[0].finish
                                    now[0] = 106.1
                            else:
                                now[0] += 1 if case == "early_recovery" else 0.1
                        else:
                            if current >= 101.2:
                                return ord("q")
                            if current == 100:
                                if case == "eof_before_final_sample":
                                    queues[0].on_empty = streams[0].finish
                                else:
                                    streams[0].finish()
                            now[0] += 0.1
                        return -1
                with mock.patch.object(asmond, "load_settings", return_value={}):
                    args = asmond.build_parser().parse_args(["--mock", "--interval", "1"])
                def draw(*values):
                    sample = values[1]
                    frames.append((now[0], len(streams), sample.cpu_power_mw, sample.warning, values[10]))
                with contextlib.ExitStack() as stack:
                    for target, name, value in ((asmond, "SampleQueue", make_queue), (asmond, "MockStream", Stream),
                        (asmond.threading, "Thread", Thread), (asmond.time, "monotonic", lambda: now[0]),
                        (asmond.time, "time", lambda: 1700000000 + now[0]),
                        (asmond, "init_colors", lambda _: LayoutTests.dashboard_colors()), (asmond, "draw_dashboard", draw),
                        (asmond, "save_settings", lambda _: None), (asmond.curses, "curs_set", lambda _: None),
                        (asmond.curses, "set_escdelay", lambda _: None)):
                        stack.enter_context(mock.patch.object(target, name, value))
                    asmond.run_curses(Window(61, 180), args)
                self.assertFalse(any("clock gap" in frame[4] for frame in frames))
                self.assertEqual(len(streams), 2)
                self.assertEqual(frames[-1][2:4], (2000, None))
                if case == "early_recovery":
                    recovered = next(frame for frame in frames if frame[0] == 106.2)
                    self.assertEqual(recovered[1:4], (1, 1500, None))
                    self.assertTrue(any(frame[0] > 111 and frame[3] == "last measurement stale" for frame in frames))
                else:
                    # EOF recovery must not wait for another five-second
                    # measurement expiry after the final queued sample.
                    self.assertLess(frames[-1][0], 108)

    def test_main_loop_clock_recovery_retires_failed_sources_but_preserves_manual_changes(self):
        for case in ("whole_invalid", "expiry", "automatic_restart", "manual_restart", "manual_after_failure"):
            with self.subTest(case=case):
                now, streams, frames = [100.0], [], []
                with mock.patch.object(asmond, "load_settings", return_value={}):
                    args = asmond.build_parser().parse_args(["--mock", "--interval", "1"])
                def reading(idle=False):
                    return asmond.MetricSample(telemetry_source="apple", cpu_power_mw=1000,
                        p_freq_mhz=0 if idle else 3200, e_freq_mhz=0 if idle else 1800,
                        gpu_freq_mhz=0 if idle else 600)
                class Stream:
                    def __init__(self, interval):
                        streams.append(self)
                        self.number = len(streams)
                    def samples(self):
                        yield reading(self.number > 1)
                        if case == "whole_invalid":
                            yield asmond.sample_from_plist({"invalid": True})
                            yield reading(True)
                    def stop(self):
                        pass
                class Thread:
                    def __init__(self, target=None, args=(), **kwargs):
                        self.target, self.args = target, args
                        self.ident = None
                    def start(self):
                        self.ident = 1
                        if self.target.__name__ != "pump":
                            return
                        if case in ("expiry", "manual_restart"):
                            # Model a continuing reader, with no EOF event.
                            stream, _generation, destination = self.args
                            stream.destination = destination
                            destination.put(reading(stream.number > 1))
                        else:
                            self.target(*self.args)
                    def is_alive(self):
                        return False
                    def join(self, **kwargs):
                        pass
                class Window(LayoutTests.RecordingWindow):
                    frame = 0
                    def nodelay(self, *args):
                        pass
                    def timeout(self, *args):
                        pass
                    def getch(self):
                        self.frame += 1
                        if case == "whole_invalid":
                            return ord("q")
                        if self.frame == 1:
                            now[0] = 106 if case == "expiry" else 101 if case == "automatic_restart" else 100.1
                            return ord("+") if case in ("manual_restart", "manual_after_failure") else -1
                        if self.frame == 2:
                            if case == "expiry":
                                # Recover before the pending automatic retry;
                                # the expired baseline must already be gone.
                                streams[0].destination.put(reading(True))
                                now[0] = 106.5
                            else:
                                now[0] += 0.1
                            return -1
                        return ord("q")
                def draw(*values):
                    sample = values[1]
                    frames.append((sample.warning, tuple(getattr(sample, name) for name in ("p_freq_mhz", "e_freq_mhz", "gpu_freq_mhz"))))
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.object(asmond.SideMetricsPollState, "observe_clock", return_value=0))
                    for target, name, value in ((asmond, "MockStream", Stream), (asmond.threading, "Thread", Thread),
                        (asmond.time, "monotonic", lambda: now[0]), (asmond, "init_colors", lambda _: LayoutTests.dashboard_colors()),
                        (asmond, "draw_dashboard", draw), (asmond, "save_settings", lambda _: None),
                        (asmond.curses, "curs_set", lambda _: None), (asmond.curses, "set_escdelay", lambda _: None)):
                        stack.enter_context(mock.patch.object(target, name, value))
                    asmond.run_curses(Window(61, 180), args)
                if case == "expiry":
                    self.assertEqual(frames[1], ("last measurement stale", (None, None, None)))
                expected = (3200, 1800, 600) if case == "manual_restart" else (0, 0, 0)
                self.assertEqual(frames[-1][1], expected)
                self.assertIsNone(frames[-1][0])

    def test_invalid_or_absent_blocks_cannot_restore_old_clock_readings(self):
        fixture = (Path(__file__).parent / "tests/fixtures/apple_silicon_sample.plist").read_bytes()
        for case in ("invalid", "absent", "negative_nonfinite"):
            with self.subTest(case=case):
                cache = {}
                asmond.keep_last_nonzero_frequencies(asmond.sample_from_plist(plistlib.loads(fixture)), cache)
                self.assertEqual(cache, {"p_freq_mhz": 3200, "e_freq_mhz": 1800, "gpu_freq_mhz": 600})
                raw = plistlib.loads(fixture)
                if case == "invalid":
                    raw["processor"]["invalid"] = raw["gpu"]["invalid"] = True
                elif case == "absent":
                    raw.pop("processor")
                    raw.pop("gpu")
                else:
                    raw["processor"] = {"clusters": [{"name": "P Cluster", "freq_hz": -1}, {"name": "E Cluster", "freq_hz": float("nan")}]}
                    raw["gpu"] = {"freq_hz": float("inf")}
                sample = asmond.sample_from_plist(raw)
                # The fixture describes Apple Silicon, including on Intel hosts.
                sample.telemetry_source = "apple"
                self.assertTrue(asmond.powermetrics_sample_is_usable(sample))
                self.assertIsNone(sample.p_freq_mhz)
                self.assertIsNone(sample.e_freq_mhz)
                self.assertIsNone(sample.gpu_freq_mhz)
                asmond.keep_last_nonzero_frequencies(sample, cache)
                self.assertEqual(cache, {})
                self.assertEqual(asmond.clock_panel_rows(sample), [("P cores", "n/a"), ("E cores", "n/a"), ("GPU", "n/a")])

    def test_real_zero_idle_clocks_hold_until_source_loss_then_recover(self):
        fields = ("p_freq_mhz", "e_freq_mhz", "gpu_freq_mhz")
        for source in ("apple", "intel"):
            with self.subTest(source=source):
                active = dict(zip(fields, (3200, 1800, 600)))
                if source == "intel":
                    active["e_freq_mhz"] = None
                cache = {}
                asmond.keep_last_nonzero_frequencies(asmond.MetricSample(telemetry_source=source, **active), cache)
                zero = {name: 0 if value is not None else None for name, value in active.items()}
                idle = asmond.MetricSample(telemetry_source=source, **zero)
                asmond.keep_last_nonzero_frequencies(idle, cache)
                self.assertEqual({name: getattr(idle, name) for name in fields}, active)
                missing = asmond.MetricSample(telemetry_source=source)
                asmond.keep_last_nonzero_frequencies(missing, cache)
                self.assertEqual(cache, {})
                idle = asmond.MetricSample(telemetry_source=source, **zero)
                asmond.keep_last_nonzero_frequencies(idle, cache)
                self.assertEqual({name: getattr(idle, name) for name in fields}, zero)
                recovered = asmond.MetricSample(telemetry_source=source, **active)
                asmond.keep_last_nonzero_frequencies(recovered, cache)
                asmond.keep_last_nonzero_frequencies(idle, cache)
                self.assertEqual({name: getattr(idle, name) for name in fields}, active)

    def test_partial_clock_loss_preserves_only_other_valid_sources(self):
        cache = {"p_freq_mhz": 3200, "e_freq_mhz": 1800, "gpu_freq_mhz": 600}
        partial = asmond.MetricSample(telemetry_source="apple", e_freq_mhz=0, gpu_freq_mhz=750)
        asmond.keep_last_nonzero_frequencies(partial, cache)
        self.assertIsNone(partial.p_freq_mhz)
        self.assertEqual(cache, {"e_freq_mhz": 1800, "gpu_freq_mhz": 750})
        self.assertEqual(asmond.clock_panel_rows(partial), [("P cores", "n/a"), ("E cores", "1.80 GHz"), ("GPU", "750 MHz")])
        for bad in (-1, float("nan"), float("inf")):
            invalid = asmond.MetricSample(telemetry_source="apple", p_freq_mhz=bad, e_freq_mhz=0, gpu_freq_mhz=bad)
            asmond.keep_last_nonzero_frequencies(invalid, cache)
            self.assertIsNone(invalid.p_freq_mhz)
            self.assertIsNone(invalid.gpu_freq_mhz)
            self.assertEqual(cache, {"e_freq_mhz": 1800})


class LayoutTests(IsolatedTestCase):
    class RecordingWindow:
        def __init__(self, height: int = 100, width: int = 200) -> None:
            self.height = height
            self.width = width
            self.encoding = "utf-8"
            self.entries: list[tuple[int, int, str]] = []
            self.erase_calls = 0
            self.refresh_calls = 0

        def getmaxyx(self) -> tuple[int, int]:
            return self.height, self.width

        def attron(self, _attr: int) -> None:
            pass

        def attroff(self, _attr: int) -> None:
            pass

        def erase(self) -> None:
            self.erase_calls += 1
            self.entries.clear()

        def refresh(self) -> None:
            self.refresh_calls += 1

        def addstr(self, y: int, x: int, text: str, _attr: int = 0) -> None:
            self.entries.append((y, x, text))

        def rendered_row(self, y: int) -> str:
            cells = [" "] * self.width
            for entry_y, x, text in self.entries:
                if entry_y != y:
                    continue
                cells[x : x + len(text)] = text
            return "".join(cells).rstrip()

        def rendered(self) -> str:
            return "\n".join(self.rendered_row(y) for y in range(self.height))

    @staticmethod
    def dashboard_colors() -> dict[str, int]:
        colors = {name: 0 for name in ("accent", "fg", "muted", "good", "warn", "bad", "dim", "bold")}
        colors.update({f"graph_{index}": 0 for index in range(len(asmond.GRAPH_GRADIENT_COLORS))})
        return colors

    @staticmethod
    def dashboard_args(layout: str = "full", *, show_io: bool = True, custom_layout=None) -> argparse.Namespace:
        return argparse.Namespace(
            interval=1.0,
            theme="apple",
            layout=layout,
            show_io=show_io,
            mock=True,
            custom_layout=custom_layout or {},
            custom_name="",
            custom_slot="upper_left",
            alert_temp_c=85.0,
            alert_swap_gib=1.0,
            alert_battery_drain_w=15.0,
            allow_root_kill=False,
        )

    @staticmethod
    def dashboard_data():
        sample = next(asmond.MockStream(100).samples())
        sample.telemetry_source = "apple"
        sample.cpu_temp_avg_c = 43.2
        sample.cpu_temp_max_c = 46.1
        sample.cpu_temp_max_label = "E5"
        sample.gpu_temp_avg_c = 38.4
        sample.gpu_temp_max_c = 40.2
        sample.pmu_temp_avg_c = 31.0
        sample.power_supply_temp_c = 30.5
        sample.airport_temp_c = 31.2
        sample.trackpad_temp_c = 27.2
        sample.trackpad_actuator_temp_c = 26.1
        sample.temperature_source = "AppleSMC"
        sample.temp_max_source = "CPU@E5"
        sample.warning = "partial mock warning"
        history = asmond.History(128)
        for index in range(48):
            history.add(sample, now=float(index))
            history.add_io(asmond.mock_io_stats(float(index)))
        return (
            sample,
            history,
            asmond.mock_memory_stats(4.0),
            asmond.mock_battery_stats(4.0),
            asmond.mock_usb_c_stats(4.0),
            asmond.mock_io_stats(4.0),
            asmond.mock_processes(4.0),
        )

    def draw_test_dashboard(
        self,
        window,
        args,
        *,
        process_panel: str = "hidden",
        charge_panel: str = "battery",
        help_visible: bool = False,
        menu_visible: bool = False,
        tailor_visible: bool = False,
        tailor_menu_visible: bool = False,
    ) -> None:
        sample, history, memory, battery, usb_c, io_stats, processes = self.dashboard_data()
        asmond.draw_dashboard(
            window,
            sample,
            history,
            memory,
            battery,
            usb_c,
            io_stats,
            processes,
            self.dashboard_colors(),
            args,
            "live",
            "soc",
            "cpu",
            "disk_read",
            "net_in",
            "rows",
            process_panel,
            "cpu",
            charge_panel,
            1,
            None,
            ("sensor retry",),
            help_visible,
            menu_visible,
            0,
            tailor_visible,
            tailor_menu_visible,
            0,
            "LLM view",
            False,
        )

    def test_complete_full_dashboard_renders_live_sections(self) -> None:
        window = self.RecordingWindow(61, 181)

        self.draw_test_dashboard(window, self.dashboard_args())

        rendered = window.rendered()
        for text in (
            "POWER GRAPH",
            "POWER",
            "THERMALS",
            "CPU / GPU LOAD",
            "CLOCKS",
            "RAM",
            "BATTERY",
            "CPU@E5",
            "30s avg",
            "partial mock warning",
        ):
            self.assertIn(text, rendered)
        self.assertEqual(window.erase_calls, 1)
        self.assertEqual(window.refresh_calls, 1)

    def test_compact_dashboard_draws_the_reserved_power_graph_and_keeps_lower_panels(self) -> None:
        window = self.RecordingWindow(32, 100)
        self.draw_test_dashboard(window, self.dashboard_args("compact"))
        layout = asmond.dashboard_layout(32, 100, "compact", True, "hidden")
        graph = layout.slot("top").rect
        self.assertEqual(graph.h, 7)
        self.assertIn("POWER GRAPH", window.rendered_row(graph.y))
        self.assertTrue(any(0x2800 <= ord(char) <= 0x28FF for y in range(graph.y + 1, graph.y + graph.h - 1) for char in window.rendered_row(y)))
        self.assertEqual(layout.slot("upper_left").rect.h, 5)
        for text in ("CPU / GPU LOAD", "CLOCKS", "RAM", "BATTERY"):
            self.assertIn(text, window.rendered())
        self.assertEqual(layout.slot("lower_left").rect.y, 14)

    def test_new_custom_grids_render_all_assigned_areas(self) -> None:
        for grid, width, expected in (
            ("balanced", 120, ("POWER", "THERMALS", "CPU / GPU LOAD", "RAM")),
            ("columns", 181, ("POWER", "THERMALS", "RAM", "CPU / GPU LOAD", "CLOCKS", "BATTERY")),
            ("columns", 100, ("POWER", "THERMALS", "RAM", "CPU / GPU LOAD", "CLOCKS", "BATTERY")),
        ):
            with self.subTest(grid=grid, width=width):
                args = self.dashboard_args("custom", show_io=False)
                args.custom_grid = grid
                args.custom_slot = "cell_1"
                window = self.RecordingWindow(61, width)
                self.draw_test_dashboard(window, args)
                layout = asmond.dashboard_layout(61, width, "custom", False, "hidden", custom_grid=grid)
                self.assertEqual(len(layout.panels), len(expected) + 1)
                for index, title in enumerate(expected, 1):
                    rect = layout.slot(f"cell_{index}").rect
                    self.assertIn(title, window.rendered_row(rect.y)[rect.x:rect.x + rect.w])
                self.assertEqual(window.refresh_calls, 1)

    def test_narrow_grid_thermal_blocks_keep_complete_temperatures_and_sources(self) -> None:
        sample = self.dashboard_data()[0]
        for width in (48, 60, 72):
            with self.subTest(width=width):
                window = self.RecordingWindow(24, width)
                placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 24, width), "normal")
                asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), self.dashboard_colors())
                rendered = window.rendered()
                for value in ("31.0°C", "30.5°C", "31.2°C", "27.2°C", "26.1°C"):
                    self.assertIn(value, rendered)
                self.assertIn("E5", rendered)

    def test_global_grid_menu_describes_current_raster_and_narrow_fallback(self) -> None:
        for grid, width, shape in (("classic", 100, "7 slots"), ("balanced", 120, "2 columns · 2 rows"), ("columns", 181, "3 columns · 2 rows"), ("columns", 100, "2 columns · 3 rows")):
            with self.subTest(grid=grid, width=width):
                args = self.dashboard_args("custom")
                args.custom_grid = grid
                window = self.RecordingWindow(40, width)
                layout = asmond.dashboard_layout(40, width, "custom", False, "hidden", custom_grid=grid)
                asmond.draw_tailor_overlay(window, layout, self.dashboard_colors(), args, True, 0, "", False)
                self.assertIn("Layout grid", window.rendered())
                self.assertIn(asmond_layout.CUSTOM_GRID_SPECS[grid].title, window.rendered())
                self.assertIn(shape, window.rendered())

    def test_grid_profiles_restore_separate_slot_assignments(self) -> None:
        classic = {"upper_left": {"panel": "battery", "detail": "normal"}}
        profiles, active = asmond_layout.switch_custom_grid("classic", classic, {}, "balanced")
        self.assertEqual(active, {})
        balanced = asmond_layout.update_custom_slot(active, "cell_1", "cable", "compact", "balanced")
        profiles, active = asmond_layout.switch_custom_grid("balanced", balanced, profiles, "columns")
        columns = asmond_layout.update_custom_slot(active, "cell_1", "process", grid="columns")
        profiles, restored = asmond_layout.switch_custom_grid("columns", columns, profiles, "classic")
        self.assertEqual(restored, classic)
        profiles, restored = asmond_layout.switch_custom_grid("classic", restored, profiles, "balanced")
        self.assertEqual(restored, balanced)
        self.assertEqual(profiles["columns"], columns)
        self.assertEqual(classic, {"upper_left": {"panel": "battery", "detail": "normal"}})

    def test_grid_slot_numbers_and_polling_follow_the_selected_grid(self) -> None:
        self.assertEqual(asmond_layout.custom_grid_slot_ids("classic"), asmond.CUSTOM_SLOT_IDS)
        for grid, count in (("balanced", 4), ("columns", 6)):
            self.assertEqual(asmond.tailor_slot_number("cell_1", grid), 1)
            self.assertEqual(asmond.tailor_slot_for_key(ord(str(count)), grid), f"cell_{count}")
            self.assertIsNone(asmond.tailor_slot_for_key(ord(str(count + 1)), grid))
            args = self.dashboard_args("custom", show_io=True)
            args.custom_grid = grid
            self.assertFalse(asmond.layout_uses_io(args))
            self.assertFalse(asmond.layout_uses_process(args, "hidden"))
            args.custom_layout = {"cell_1": {"panel": "io", "detail": "normal"}, "cell_2": {"panel": "process", "detail": "detail"}}
            self.assertTrue(asmond.layout_uses_io(args))
            self.assertTrue(asmond.layout_uses_process(args, "hidden"))

    def test_new_grid_geometry_keeps_all_cells_bounded_and_non_overlapping(self) -> None:
        for grid, count in (("balanced", 4), ("columns", 6)):
            for height in (24, 32, 48, 61):
                for width in (72, 100, 143, 144, 181):
                    with self.subTest(grid=grid, height=height, width=width):
                        layout = asmond.dashboard_layout(height, width, "custom", False, "hidden", custom_grid=grid)
                        self.assertEqual(len(layout.panels), count + 1)
                        for placement in layout.panels:
                            rect = placement.rect
                            self.assertGreaterEqual(rect.x, 0)
                            self.assertGreaterEqual(rect.y, 2)
                            self.assertGreaterEqual(rect.h, 3)
                            self.assertLessEqual(rect.x + rect.w, width)
                            self.assertLessEqual(rect.y + rect.h, height - 1)
                        for index, placement in enumerate(layout.panels):
                            left = placement.rect
                            for other in layout.panels[index + 1:]:
                                right = other.rect
                                self.assertFalse(left.x < right.x + right.w and right.x < left.x + left.w and left.y < right.y + right.h and right.y < left.y + left.h)

    def test_full_dashboard_process_panel_renders_real_process_rows(self) -> None:
        window = self.RecordingWindow(61, 181)

        self.draw_test_dashboard(
            window,
            self.dashboard_args(show_io=False),
            process_panel="right",
            charge_panel="usb",
        )

        rendered = window.rendered()
        self.assertIn("PROCESSES", rendered)
        self.assertIn("WindowServer", rendered)
        self.assertIn("CPU%", rendered)
        self.assertIn("POWER INPUT", rendered)

    def test_process_sort_highlight_follows_visible_column_and_gpu_fallback(self) -> None:
        class AttributeWindow(self.RecordingWindow):
            def __init__(self) -> None:
                super().__init__()
                self.attributes: dict[tuple[int, str], int] = {}

            def addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
                super().addstr(y, x, text, attr)
                self.attributes[y, text] = attr

        processes = [asmond.ProcessInfo(12, 3.0, 4.0, 500, "demo")]
        colors = self.dashboard_colors()
        colors["warn"] = 1
        for sort_key, expected in (("pid", "PID"), ("cpu", "CPU%"), ("ram", "RAM%"), ("mem", "MEM"), ("name", "COMMAND"), ("gpu", "CPU%")):
            with self.subTest(sort_key=sort_key):
                window = AttributeWindow()
                asmond.draw_process_section(window, 0, 0, 15, 90, processes, sort_key, 0, None, colors)
                self.assertNotIn((1, "GPU%"), window.attributes)
                highlighted = [
                    label
                    for label in ("PID", "CPU%", "RAM%", "MEM")
                    if window.attributes[1, label] == colors["warn"] | asmond.curses.A_BOLD
                ]
                if sort_key == "name":
                    self.assertEqual(highlighted, [])
                    self.assertEqual(window.attributes[1, "COMMAND ↵"], colors["warn"] | asmond.curses.A_BOLD | asmond.curses.A_UNDERLINE)
                else:
                    self.assertEqual(highlighted, [expected])
                    self.assertEqual(window.attributes[1, "COMMAND"], colors["muted"])
                if sort_key == "gpu":
                    self.assertIn("sort cpu", window.rendered_row(0))

        processes[0].gpu_pct = 0.0
        window = AttributeWindow()
        asmond.draw_process_section(window, 0, 0, 15, 90, processes, "gpu", 0, None, colors)
        self.assertEqual(window.attributes[1, "GPU%"], colors["warn"] | asmond.curses.A_BOLD)

    def test_focus_dashboard_renders_three_charge_views_when_wide(self) -> None:
        window = self.RecordingWindow(48, 180)

        self.draw_test_dashboard(window, self.dashboard_args("focus", show_io=False), charge_panel="cable")

        rendered = window.rendered()
        self.assertIn("BATTERY", rendered)
        self.assertIn("POWER INPUT", rendered)
        self.assertIn("CABLE", rendered)
        self.assertIn("USB4 Gen 3", rendered)
        self.assertIn("USB 3.2 Gen 2 · 10 Gb/s", rendered)

    def test_focus_dashboard_renders_narrow_stacked_charge_views(self) -> None:
        for charge_panel, expected in (("usb", "POWER INPUT"), ("cable", "CABLE")):
            with self.subTest(charge_panel=charge_panel):
                window = self.RecordingWindow(48, 90)
                self.draw_test_dashboard(
                    window,
                    self.dashboard_args("focus", show_io=False),
                    charge_panel=charge_panel,
                )
                rendered = window.rendered()
                self.assertIn("BATTERY", rendered)
                self.assertIn(expected, rendered)

    def test_custom_dashboard_renders_tailor_editor_and_menu(self) -> None:
        custom_layout = {"right_middle": {"panel": "process", "detail": "detail"}}
        args = self.dashboard_args("custom", show_io=True, custom_layout=custom_layout)
        args.custom_name = "LLM view"
        window = self.RecordingWindow(61, 181)

        self.draw_test_dashboard(
            window,
            args,
            tailor_visible=True,
            tailor_menu_visible=True,
        )

        rendered = window.rendered()
        self.assertIn("TAILOR", rendered)
        self.assertIn("Custom panel", rendered)
        self.assertIn("LLM view", rendered)
        self.assertIn("PROCESSES", rendered)

    def test_custom_dashboard_keeps_independent_charge_sources(self) -> None:
        custom = {
            "upper_left": {"panel": "battery", "detail": "normal"},
            "upper_right": {"panel": "power_input", "detail": "normal"},
            "right_lower": {"panel": "cable", "detail": "normal"},
        }
        args = self.dashboard_args("custom", show_io=False, custom_layout=custom)
        for charge_mode in ("battery", "usb", "cable"):
            with self.subTest(charge_mode=charge_mode):
                window = self.RecordingWindow(61, 181)
                self.draw_test_dashboard(window, args, charge_panel=charge_mode)
                layout = asmond.dashboard_layout(61, 181, "custom", False, "hidden", custom, charge_mode)
                for slot_id, title, value in (
                    ("upper_left", "BATTERY", "Health"),
                    ("upper_right", "POWER INPUT", "MagSafe"),
                    ("right_lower", "CABLE", "USB4 Gen 3"),
                ):
                    rect = layout.slot(slot_id).rect
                    content = "\n".join(window.rendered_row(y)[rect.x:rect.x + rect.w] for y in range(rect.y, rect.y + rect.h))
                    self.assertIn(title, content)
                    self.assertIn(value, content)

    def test_fixed_charge_blocks_show_missing_source_without_fallback(self) -> None:
        for panel_id, title, message in (
            ("battery", "BATTERY", "no battery telemetry"),
            ("power_input", "POWER INPUT", "no charge-input telemetry"),
            ("cable", "CABLE", "no public cable telemetry"),
        ):
            with self.subTest(panel_id=panel_id):
                window = self.RecordingWindow()
                placement = asmond.PanelPlacement(panel_id, asmond.Rect(0, 0, 8, 90), "normal")
                asmond.draw_charge_panel(
                    window, placement, "usb", asmond.BatteryStats(), asmond.UsbCStats(), self.dashboard_colors(),
                )
                self.assertIn(title, window.rendered_row(0))
                self.assertIn(message, window.rendered_row(1))

    def test_every_selectable_tailor_block_renders_its_registered_content(self) -> None:
        sample, history, memory, battery, usb_c, io_stats, processes = self.dashboard_data()
        for panel_id in asmond.CUSTOM_PANEL_IDS:
            with self.subTest(panel_id=panel_id):
                window = self.RecordingWindow(25, 100)
                spec = asmond.PANEL_SPECS[panel_id]
                placement = asmond.PanelPlacement(panel_id, asmond.Rect(0, 0, 24, 100), spec.default_detail)
                asmond.draw_dashboard_panel(
                    window, placement, sample, history, memory, battery, usb_c, io_stats,
                    processes, self.dashboard_colors(), self.dashboard_args("custom"),
                    "soc", "cpu", "disk_read", "net_in", "rows", "cpu", "battery", 0, None, False,
                )
                title = "BATTERY" if panel_id == "charge" else spec.title.upper()
                self.assertIn(title, window.rendered_row(0))
                content = "\n".join(window.rendered_row(y).strip("│ ") for y in range(1, 23))
                self.assertTrue(content.strip())
        self.assertNotIn("power_graph", asmond.CUSTOM_PANEL_IDS)

    def test_tailor_editor_uses_friendly_names_and_reports_hidden_and_small_slots(self) -> None:
        for slot_id, panel_id, expected in (
            ("right_bottom", "io", ("Disk / Net", "normal (fixed)", "hidden at this size", "Slot hidden")),
            ("upper_left", "process", ("Processes", "detail (fixed)", "40x7", "Small slot")),
        ):
            with self.subTest(slot_id=slot_id):
                # Leave the optional bottom slot unconfigured so it is genuinely hidden.
                custom = {} if slot_id == "right_bottom" else {slot_id: {"panel": panel_id, "detail": "detail"}}
                args = self.dashboard_args("custom", show_io=False, custom_layout=custom)
                args.custom_slot = slot_id
                layout = asmond.dashboard_layout(40, 80, "custom", False, "hidden", custom)
                window = self.RecordingWindow(40, 80)
                asmond.draw_tailor_overlay(window, layout, self.dashboard_colors(), args, True, 0, "", False)
                for text in expected:
                    self.assertIn(text, window.rendered())

    def test_dashboard_waiting_and_small_terminal_paths_refresh(self) -> None:
        sample, history, memory, battery, usb_c, io_stats, processes = self.dashboard_data()
        colors = self.dashboard_colors()
        args = self.dashboard_args()
        small = self.RecordingWindow(20, 70)
        waiting = self.RecordingWindow(40, 100)

        asmond.draw_dashboard(
            small,
            sample,
            history,
            memory,
            battery,
            usb_c,
            io_stats,
            processes,
            colors,
            args,
            "live",
            "soc",
            "cpu",
            "disk_read",
            "net_in",
            "rows",
            "hidden",
            "cpu",
            "battery",
            0,
            None,
            (),
            False,
            False,
            0,
            False,
            False,
            0,
            "",
            False,
        )
        asmond.draw_dashboard(
            waiting,
            None,
            history,
            memory,
            battery,
            usb_c,
            io_stats,
            processes,
            colors,
            args,
            "starting",
            "soc",
            "cpu",
            "disk_read",
            "net_in",
            "rows",
            "hidden",
            "cpu",
            "battery",
            0,
            None,
            (),
            True,
            True,
            0,
            False,
            False,
            0,
            "",
            False,
        )

        self.assertIn("terminal too small", small.rendered())
        self.assertIn("waiting for first powermetrics sample", [text for _y, _x, text in waiting.entries])
        self.assertTrue(any("HELP" in text for _y, _x, text in waiting.entries))
        self.assertIn("MENU", waiting.rendered())
        self.assertEqual(small.refresh_calls, 1)
        self.assertEqual(waiting.refresh_calls, 1)

    def test_power_input_panel_does_not_guess_usb_c_without_correlated_input(self) -> None:
        usb_c = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "PortControllerInfo": [{}],
                "FedDetails": [{}],
            },
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "ConnectionActive": 1,
                    "TransportsActive": ["USB3"],
                }
            ],
        )
        self.assertIsNone(usb_c.active_port)
        self.assertFalse(asmond.charge_input_active(usb_c))

        window = self.RecordingWindow()
        colors = {"good": 0, "muted": 0, "fg": 0, "warn": 0}
        asmond.draw_usb_c_section(window, 0, 0, 8, 50, usb_c, colors)

        self.assertIn("Input", window.rendered_row(1))
        self.assertIn("n/a", window.rendered_row(1))
        self.assertNotIn("USB-C", window.rendered_row(1))

    def test_power_input_provenance_agrees_across_panel_report_and_inspector(self):
        port = asmond.UsbCPortStats("USB-C 1", connected=True, voltage_v=15, current_a=2, power_w=30)
        stats = asmond.UsbCStats(ports=[port], active_index=0, external_connected=True, input_kind="usb-c",
                                 system_voltage_v=19.5, system_power_w=0,
                                 adapter_voltage_v=20, adapter_current_a=2.5, adapter_contract_power_w=50,
                                 adapter_power_w=65)
        adapter = replace(stats, system_power_w=None)
        pd = replace(adapter, adapter_contract_power_w=None)
        rated = asmond.UsbCStats(external_connected=True, input_kind="ac", adapter_power_w=65)
        for usb, power, code, long_label, short_label, provenance in (
            (stats, "0.0 W", "measured", "", "", "PowerTelemetryData.SystemPowerIn"),
            (adapter, "50.0 W", "adapter_details", "adapter VxA", "VxA", "reported adapter voltage × current"),
            (pd, "30.0 W", "pd_contract", "PD contract", "PD", "decoded active USB-PD contract"),
            (rated, "n/a", "unavailable", "", "", "no usable reading"),
            (replace(stats, external_connected=False), "n/a", "unavailable", "", "", "no usable reading"),
        ):
            with self.subTest(code=code, connected=usb.external_connected):
                report = asmond.usb_to_report_dict(usb)
                self.assertEqual((report["power"], report["power_source"]), (power, code))
                sources = asmond.data_source_rows(argparse.Namespace(mock=False), None, asmond.MemoryStats(),
                                                  asmond.BatteryStats(), usb, asmond.IoStats(), [])
                self.assertIn(("Input power", power, provenance), sources)
                colors = {"good": 0, "muted": 0, "fg": 0, "warn": 0}
                full, compact = self.RecordingWindow(), self.RecordingWindow()
                asmond.draw_usb_c_section(full, 0, 0, 8, 54, usb, colors)
                asmond.draw_usb_c_section(compact, 0, 0, 3, 24, usb, colors, detail="compact")
                self.assertIn(f"{power} · {long_label}" if long_label else power, full.rendered_row(2))
                if code == "measured":
                    self.assertIn(power, compact.rendered_row(2))
                    self.assertNotIn("meas", full.rendered_row(2))
                    self.assertNotIn("meas", compact.rendered_row(2))
                elif short_label:
                    self.assertIn(f"{power} · {short_label}", compact.rendered_row(2))
                elif usb is rated:
                    self.assertIn("Rating", compact.rendered_row(2))
                    self.assertIn("65.0 W", compact.rendered_row(2))
                else:
                    self.assertIn("n/a", compact.rendered_row(2))
                    self.assertEqual(report["adapter_rating"], "n/a")
                    self.assertEqual(report["active_port"], "n/a")
                    self.assertTrue(any(label == "Graph input power" and value == "n/a" for label, value, _ in sources))
                if usb.external_connected:
                    self.assertEqual(report["adapter_rating_source"], "adapter_rating")
                    self.assertIn("Rating", full.rendered())
                    self.assertIn("65.0 W", full.rendered())
        measured = asmond.usb_to_report_dict(stats)
        self.assertEqual((measured["voltage"], measured["voltage_source"]), ("19.5 V", "measured"))
        self.assertEqual((measured["current"], measured["current_source"]), ("2.50 A", "adapter_details"))

    def test_power_input_panel_uses_the_same_unknown_state_as_report(self) -> None:
        usb_c = asmond.usb_c_stats_from_item(
            {},
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": False,
                }
            ],
        )
        self.assertEqual(asmond.usb_to_report_dict(usb_c)["state"], "unknown")

        window = self.RecordingWindow()
        colors = {"good": 0, "muted": 0, "fg": 0, "warn": 0}
        asmond.draw_usb_c_section(window, 0, 0, 8, 50, usb_c, colors)

        self.assertIn("State", window.rendered_row(0))
        self.assertIn("unknown", window.rendered_row(0))

    def test_box_uses_one_complete_unicode_border_or_one_complete_acs_fallback(self) -> None:
        class BoxWindow:
            def __init__(self) -> None:
                self.characters: list[tuple[int, int, object]] = []
                self.strings: list[tuple[int, int, str]] = []
                self.encoding = "utf-8"

            def getmaxyx(self) -> tuple[int, int]:
                return 20, 40

            def attron(self, _attr: int) -> None:
                pass

            def attroff(self, _attr: int) -> None:
                pass

            def hline(self, *_args) -> None:
                pass

            def vline(self, *_args) -> None:
                pass

            def addch(self, y: int, x: int, char: object) -> None:
                self.characters.append((y, x, char))

            def addstr(self, y: int, x: int, text: str, _attr: int = 0) -> None:
                self.strings.append((y, x, text))

        window = BoxWindow()
        acs_names = ("ACS_HLINE", "ACS_VLINE", "ACS_ULCORNER", "ACS_URCORNER", "ACS_LLCORNER", "ACS_LRCORNER")
        patches = [mock.patch.object(asmond.curses, name, index, create=True) for index, name in enumerate(acs_names, 1)]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            asmond.draw_box(window, 1, 2, 5, 10, "TEST", 0)

        self.assertEqual(window.characters, [])
        self.assertIn((1, 2, "╭────────╮"), window.strings)
        self.assertIn((5, 2, "╰────────╯"), window.strings)
        self.assertEqual(sum(text == "│" for _y, _x, text in window.strings), 6)

        square = BoxWindow()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            unicode_border = stack.enter_context(mock.patch.object(asmond, "draw_unicode_box_border"))
            asmond.draw_box(square, 1, 2, 5, 10, "TEST", 0, rounded=False)
        unicode_border.assert_not_called()
        self.assertEqual(len(square.characters), 4)
        self.assertEqual(square.strings, [(1, 4, " TEST ")])

        class FallbackBoxWindow(BoxWindow):
            encoding = "ascii"

            def __init__(self) -> None:
                super().__init__()
                self.encoding = "ascii"

            def addstr(self, y: int, x: int, text: str, _attr: int = 0) -> None:
                super().addstr(y, x, text, _attr)

        fallback = FallbackBoxWindow()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            asmond.draw_box(fallback, 1, 2, 5, 10, "TEST", 0)

        self.assertEqual(len(fallback.characters), 4)
        self.assertFalse(any(any(glyph in text for glyph in asmond.ROUNDED_BOX_GLYPHS) for _y, _x, text in fallback.strings))

    def test_clock_panel_rows_keep_apple_silicon_cluster_labels(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="apple",
            p_freq_mhz=3200.0,
            e_freq_mhz=1800.0,
            gpu_freq_mhz=600.0,
            raw_keys=12,
        )

        rows = asmond.clock_panel_rows(sample)
        labels = [label for label, _value in rows]

        self.assertEqual(rows, [("P cores", "3.20 GHz"), ("E cores", "1.80 GHz"), ("GPU", "600 MHz")])
        self.assertNotIn("CPU", labels)
        self.assertNotIn("Cores", labels)
        self.assertNotIn("Temp avg", labels)
        self.assertNotIn("Temp max", labels)

    def test_thermals_panel_displays_raw_performance_limits_without_false_throttling(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "thermal_pressure": "Nominal",
                "processor": {
                    "package_watts": 5.0,
                    "packages": [
                        {"perf_limit_reasons": ["CPU LIMIT THERMAL", "CPU LIMIT TURBO_ATTENUATION"]}
                    ],
                },
            }
        )
        window = self.RecordingWindow()
        placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 7, 100), "normal")
        colors = {"bad": 0, "good": 0, "warn": 0, "muted": 0}
        old_draw_box = asmond.draw_box
        try:
            asmond.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), colors)
        finally:
            asmond.draw_box = old_draw_box

        rendered = "\n".join(window.rendered_row(y) for y in range(7))
        self.assertIn("Pressure", rendered)
        self.assertIn("Nominal", rendered)
        self.assertIn("Throttled", rendered)
        self.assertIn("no", rendered)
        self.assertIn("Perf reason", rendered)
        self.assertIn("CPU LIMIT THERMAL, CPU LIMIT TURBO_ATTENUATION", rendered)
        self.assertNotIn("Throttle    CPU LIMIT", rendered)

    def test_thermals_panel_shows_verified_hotspot_and_physical_sensors(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="apple",
            cpu_temp_avg_c=41.5,
            cpu_temp_max_c=45.5,
            cpu_temp_max_label="E5",
            gpu_temp_avg_c=38.2,
            gpu_temp_max_c=42.0,
            pmu_temp_avg_c=31.8,
            pmu_temp_max_c=35.3,
            airport_temp_c=31.6,
            power_supply_temp_c=31.5,
            trackpad_temp_c=27.0,
            trackpad_actuator_temp_c=25.8,
            soc_temp_c=41.5,
            temp_max_c=45.5,
            thermal_pressure="Nominal",
            throttled=False,
        )
        window = self.RecordingWindow()
        placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 8, 50), "normal")
        colors = {"bad": 0, "good": 0, "warn": 0, "muted": 0}
        old_draw_box = asmond.draw_box
        try:
            asmond.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), colors)
        finally:
            asmond.draw_box = old_draw_box

        rendered = "\n".join(window.rendered_row(y) for y in range(8))
        self.assertIn("Pressure", rendered)
        self.assertIn("Nominal", rendered)
        self.assertIn("Throttled", rendered)
        self.assertIn("Hot", rendered)
        self.assertIn("45.5°C · E5", rendered)
        self.assertIn("PMU avg", rendered)
        self.assertIn("31.8°C", rendered)
        self.assertIn("Power supply", rendered)
        self.assertIn("Airport", rendered)
        self.assertIn("Trackpad", rendered)
        self.assertIn("Trackpad act", rendered)
        self.assertNotIn("Temp avg", rendered)
        self.assertNotIn("Batt temp", rendered)
        sensor_label = next(entry for entry in window.entries if entry[2] == "Power supply")
        sensor_value = next(entry for entry in window.entries if entry[2] == "31.5°C")
        self.assertGreaterEqual(sensor_value[1] - (sensor_label[1] + len(sensor_label[2])), 2)
        hot_label = next(entry for entry in window.entries if entry[2] == "Hot")
        hot_value = next(entry for entry in window.entries if entry[2] == "45.5°C · E5")
        self.assertGreaterEqual(hot_value[1] - (hot_label[1] + len(hot_label[2])), 2)

        wide_window = self.RecordingWindow()
        wide_placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 8, 60), "normal")
        try:
            asmond.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_thermals_panel(wide_window, wide_placement, sample, asmond.BatteryStats(), colors)
        finally:
            asmond.draw_box = old_draw_box
        wide_rendered = "\n".join(wide_window.rendered_row(y) for y in range(8))
        self.assertIn("45.5°C · CPU@E5", wide_rendered)

    def test_hotspot_uses_hottest_verified_sensor_and_source(self) -> None:
        sample = asmond.MetricSample(
            cpu_temp_max_c=45.5,
            gpu_temp_max_c=42.0,
            pmu_temp_max_c=47.2,
            power_supply_temp_c=31.5,
        )

        self.assertEqual(asmond.thermal_hotspot(sample), (47.2, "PMU"))

    def test_hotspot_identifies_a_verified_cpu_core(self) -> None:
        sample = asmond.MetricSample(cpu_temp_max_c=45.5, cpu_temp_max_label="E5")

        self.assertEqual(asmond.thermal_hotspot(sample), (45.5, "CPU@E5"))

    def test_power_panel_places_cpu_and_gpu_average_temperatures_in_own_column(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="apple",
            soc_power_mw=5000.0,
            cpu_power_mw=2500.0,
            gpu_power_mw=800.0,
            ane_power_mw=0.0,
            cpu_temp_avg_c=43.3,
            gpu_temp_avg_c=39.1,
        )
        window = self.RecordingWindow()
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = asmond.draw_box
        try:
            asmond.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_power_section(
                window,
                0,
                0,
                7,
                50,
                sample,
                asmond.History(8),
                asmond.BatteryStats(),
                1.0,
                colors,
            )
        finally:
            asmond.draw_box = old_draw_box

        rendered = "\n".join(window.rendered_row(y) for y in range(7))
        self.assertIn("temp avg", rendered)
        self.assertIn("CPU", rendered)
        self.assertIn("43.3°C", rendered)
        self.assertIn("GPU", rendered)
        self.assertIn("39.1°C", rendered)
        temp_header = next(entry for entry in window.entries if entry[2] == "temp avg")
        average_header = next(entry for entry in window.entries if entry[2] == "30s avg")
        peak_header = next(entry for entry in window.entries if entry[2] == "peak")
        self.assertLess(average_header[1], peak_header[1])
        self.assertLess(peak_header[1], temp_header[1])
        self.assertGreaterEqual(peak_header[1] - (average_header[1] + len(average_header[2])), 3)
        self.assertGreaterEqual(temp_header[1] - (peak_header[1] + len(peak_header[2])), 3)
        self.assertIsNone(asmond.power_row_temperature(sample, "soc"))
        self.assertIsNone(asmond.power_row_temperature(sample, "ane"))
        self.assertIsNone(
            asmond.power_row_temperature(
                asmond.MetricSample(telemetry_source="intel", soc_temp_c=80.0),
                "cpu",
            )
        )

    def test_power_panel_spreads_summary_columns_when_space_is_available(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="apple",
            soc_power_mw=5000.0,
            cpu_power_mw=2500.0,
            gpu_power_mw=800.0,
            cpu_temp_avg_c=43.3,
            gpu_temp_avg_c=39.1,
        )
        window = self.RecordingWindow()
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = asmond.draw_box
        try:
            asmond.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_power_section(
                window,
                0,
                0,
                7,
                90,
                sample,
                asmond.History(8),
                asmond.BatteryStats(),
                1.0,
                colors,
            )
        finally:
            asmond.draw_box = old_draw_box

        headers = {text: x for _, x, text in window.entries if text in {"temp avg", "30s avg", "peak"}}
        average_gap = headers["peak"] - (headers["30s avg"] + len("30s avg"))
        temperature_gap = headers["temp avg"] - (headers["peak"] + len("peak"))
        self.assertGreaterEqual(average_gap, 7)
        self.assertGreaterEqual(temperature_gap, 7)

    def test_graph_gradient_uses_smooth_palette_and_legacy_fallback(self) -> None:
        gradient_colors = {"dim": 1, "good": 2, "warn": 3, "bad": 4}
        gradient_colors.update({f"graph_{index}": 100 + index for index in range(11)})

        self.assertEqual(asmond.graph_gradient_attr(None, gradient_colors, warn_at=0.55, bad_at=0.85), 1)
        self.assertEqual(asmond.graph_gradient_attr(0.01, gradient_colors, warn_at=0.55, bad_at=0.85), 100)
        self.assertEqual(asmond.graph_gradient_attr(0.50, gradient_colors, warn_at=0.55, bad_at=0.85), 105)
        self.assertEqual(asmond.graph_gradient_attr(1.00, gradient_colors, warn_at=0.55, bad_at=0.85), 110)
        self.assertEqual(asmond.power_graph_attr(50.0, 100.0, gradient_colors), 105)
        self.assertEqual(asmond.load_graph_attr(50.0, gradient_colors), 105)
        self.assertEqual(asmond.io_graph_attr(50.0, 100.0, gradient_colors), 105)

        basic_colors = {"dim": 1, "good": 2, "warn": 3, "bad": 4}
        self.assertEqual(asmond.power_graph_attr(54.0, 100.0, basic_colors), 2)
        self.assertEqual(asmond.power_graph_attr(55.0, 100.0, basic_colors), 3)
        self.assertEqual(asmond.power_graph_attr(85.0, 100.0, basic_colors), 4)
        self.assertEqual(asmond.load_graph_attr(59.0, basic_colors), 2)
        self.assertEqual(asmond.load_graph_attr(60.0, basic_colors), 3)
        self.assertEqual(asmond.load_graph_attr(90.0, basic_colors), 4)

    def test_color_initialization_keeps_mono_theme_monochrome(self) -> None:
        initialized: list[tuple[int, int, int]] = []

        def init_pair(pair: int, foreground: int, background: int) -> None:
            initialized.append((pair, foreground, background))

        with (
            mock.patch.object(asmond.curses, "has_colors", return_value=True),
            mock.patch.object(asmond.curses, "start_color"),
            mock.patch.object(asmond.curses, "use_default_colors"),
            mock.patch.object(asmond.curses, "init_pair", side_effect=init_pair),
            mock.patch.object(asmond.curses, "color_pair", side_effect=lambda pair: pair * 100),
            mock.patch.object(asmond.curses, "COLORS", 256, create=True),
            mock.patch.object(asmond.curses, "COLOR_PAIRS", 256, create=True),
        ):
            classic = asmond.init_colors("classic")
            classic_calls = tuple(initialized)
            initialized.clear()
            mono = asmond.init_colors("mono")
            mono_calls = tuple(initialized)

        self.assertEqual(len([key for key in classic if key.startswith("graph_")]), 11)
        self.assertFalse([key for key in mono if key.startswith("graph_")])
        self.assertEqual(len(classic_calls), 7 + 11)
        self.assertEqual(len(mono_calls), 7)

    def test_battery_panel_uses_two_columns_and_owns_battery_temperature(self) -> None:
        battery = asmond.BatteryStats(
            charge_pct=78.0,
            charging=True,
            power_mw=12000.0,
            time_remaining_min=85,
            health_pct=91.0,
            cycle_count=120,
            temperature_c=29.7,
            max_capacity=4500,
            design_capacity=5000,
        )
        window = self.RecordingWindow()
        colors = {"muted": 0, "fg": 0, "warn": 0, "good": 0}

        asmond.draw_battery_section(window, 0, 0, 6, 46, battery, colors)

        rendered = "\n".join(window.rendered_row(y) for y in range(6))
        self.assertIn("Charge 78%", rendered)
        self.assertIn("Health 91%", rendered)
        self.assertIn("Temp   29.7°C", rendered)
        self.assertIn("Design 4500/5000 mAh", rendered)

        narrow_window = self.RecordingWindow()
        asmond.draw_battery_section(narrow_window, 0, 0, 6, 35, battery, colors)
        narrow_rendered = "\n".join(narrow_window.rendered_row(y) for y in range(6))
        self.assertIn("Temp", narrow_rendered)
        self.assertIn("29.7°C", narrow_rendered)
        for row_y in {entry_y for entry_y, _, _ in narrow_window.entries}:
            entries = sorted(
                (entry_x, entry_x + len(text) - 1)
                for entry_y, entry_x, text in narrow_window.entries
                if entry_y == row_y
            )
            self.assertTrue(all(left[1] < right[0] for left, right in zip(entries, entries[1:])))

    def test_clock_panel_rows_use_single_intel_cpu_clock(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="intel",
            p_freq_mhz=2300.0,
            gpu_freq_mhz=750.0,
            raw_keys=12,
            cores=[
                asmond.CoreMetric("C0", freq_mhz=2200.0),
                asmond.CoreMetric("C1", freq_mhz=2400.0),
            ],
        )

        rows = asmond.clock_panel_rows(sample)
        labels = [label for label, _value in rows]

        self.assertEqual(rows, [("CPU", "2.30 GHz"), ("GPU", "750 MHz")])
        self.assertNotIn("P cores", labels)
        self.assertNotIn("E cores", labels)
        self.assertNotIn("Cores", labels)

    def test_clock_panel_rows_use_intel_label_without_core_rows(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "package_watts": 6.1,
                    "cpu_watts": 2.9,
                    "freq_hz": 2_170_000_000,
                }
            }
        )

        rows = asmond.clock_panel_rows(sample)
        labels = [label for label, _value in rows]

        self.assertEqual(rows[0], ("CPU", "2.17 GHz"))
        self.assertNotIn("P cores", labels)
        self.assertNotIn("E cores", labels)

    def test_power_graph_live_label_hides_unsupported_ane(self) -> None:
        history = asmond.History(8)
        sample = asmond.MetricSample(
            telemetry_source="apple",
            soc_power_mw=1200.0,
            cpu_power_mw=800.0,
            gpu_power_mw=200.0,
        )

        label = asmond.power_graph_live_label(sample, history)

        self.assertEqual(label, "SoC 1.20 W  CPU 800 mW  GPU 200 mW")
        self.assertNotIn("ANE", label)

    def test_power_graph_live_label_uses_package_on_intel(self) -> None:
        history = asmond.History(8)
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=6100.0, cpu_power_mw=2900.0)

        label = asmond.power_graph_live_label(sample, history)

        self.assertEqual(label, "Package 6.10 W  CPU 2.90 W")
        self.assertEqual(asmond.selected_power_label("soc", sample), "Package")

    def test_intel_host_keeps_package_label_before_or_between_full_samples(self) -> None:
        partial = asmond.sample_from_plist({"smc": {"cpu_die": 79.2, "fan": 1200}})
        self.assertIsNone(partial.telemetry_source)
        old_host_machine = asmond.HOST_MACHINE
        try:
            asmond.HOST_MACHINE = "x86_64"
            self.assertTrue(asmond.is_intel_sample(partial))
            self.assertEqual(asmond.total_power_label(), "Package")
            self.assertEqual(asmond.total_power_label(partial), "Package")
            self.assertEqual(asmond.selected_power_label("soc", partial), "Package")
            self.assertTrue(asmond.apply_system_cpu_usage(partial, 37.5))
            self.assertEqual(partial.cpu_usage_pct, 37.5)
            self.assertEqual(partial.cpu_usage_source, "mach")
            self.assertEqual(asmond.clock_panel_rows(partial)[0][0], "CPU")

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                asmond.print_sample(partial)
            self.assertIn("Package:", output.getvalue())
            self.assertNotIn("SoC/Total:", output.getvalue())
            self.assertNotIn("P usage:", output.getvalue())

            explicit_apple = asmond.MetricSample(telemetry_source="apple")
            self.assertFalse(asmond.is_intel_sample(explicit_apple))
            self.assertEqual(asmond.total_power_label(explicit_apple), "SoC")
        finally:
            asmond.HOST_MACHINE = old_host_machine

    def test_intel_package_label_propagates_to_menu_and_graph_hotkeys(self) -> None:
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=6100.0)
        self.assertEqual(
            asmond.menu_value_text(
                "upper_power",
                argparse.Namespace(),
                "soc",
                "cpu",
                "disk_read",
                "net_in",
                "rows",
                "hidden",
                "cpu",
                "battery",
                sample,
            ),
            "Package",
        )

        window = self.RecordingWindow()
        colors = {"fg": 0, "muted": 0, "warn": 0}
        asmond.draw_power_mode_legend(window, 0, 100, "soc", "soc", ("soc",), sample, colors)
        legend = window.rendered_row(0)
        self.assertIn("upper S Package", legend)
        self.assertIn("lower s Package", legend)

    def test_intel_package_value_does_not_overlap_power_panel_label(self) -> None:
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=6100.0, cpu_power_mw=2900.0)
        history = asmond.History(8)
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = asmond.draw_box
        try:
            asmond.draw_box = lambda *_args, **_kwargs: None
            for detail, height, width in (("compact", 5, 40), ("normal", 7, 50)):
                with self.subTest(detail=detail):
                    window = self.RecordingWindow()
                    asmond.draw_power_section(
                        window,
                        0,
                        0,
                        height,
                        width,
                        sample,
                        history,
                        asmond.BatteryStats(),
                        1.0,
                        colors,
                        detail,
                    )
                    label_y, label_x, label = next(entry for entry in window.entries if entry[2] == "Package")
                    value_y, value_x, _value = next(entry for entry in window.entries if entry[2] == "6.10 W")
                    self.assertEqual(value_y, label_y)
                    self.assertGreaterEqual(value_x, label_x + len(label) + 1)
        finally:
            asmond.draw_box = old_draw_box

    def test_power_panel_hides_summaries_when_narrow_values_would_overlap(self) -> None:
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=123_450.0, cpu_power_mw=99_990.0)
        window = self.RecordingWindow()
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = asmond.draw_box
        try:
            asmond.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_power_section(
                window,
                0,
                0,
                7,
                34,
                sample,
                asmond.History(8),
                asmond.BatteryStats(),
                1.0,
                colors,
            )
        finally:
            asmond.draw_box = old_draw_box

        self.assertNotIn("30s avg", [text for _, _, text in window.entries])
        self.assertNotIn("peak", [text for _, _, text in window.entries])
        for y in {entry_y for entry_y, _, _ in window.entries}:
            entries = sorted((x, x + len(text) - 1) for entry_y, x, text in window.entries if entry_y == y)
            self.assertTrue(all(left[1] < right[0] for left, right in zip(entries, entries[1:])))

    def test_compact_intel_power_panel_keeps_unit_at_minimum_two_column_width(self) -> None:
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=100_000.0, cpu_power_mw=99_990.0)
        window = self.RecordingWindow()
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = asmond.draw_box
        try:
            asmond.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_power_section(
                window,
                0,
                0,
                5,
                38,
                sample,
                asmond.History(8),
                asmond.BatteryStats(),
                1.0,
                colors,
                "compact",
            )
        finally:
            asmond.draw_box = old_draw_box

        self.assertIn("100.00 W", [text for _, _, text in window.entries])

    def test_power_graph_live_label_keeps_real_zero_ane(self) -> None:
        history = asmond.History(8)
        sample = asmond.MetricSample(soc_power_mw=1200.0, cpu_power_mw=800.0, gpu_power_mw=200.0, ane_power_mw=0.0)

        label = asmond.power_graph_live_label(sample, history)

        self.assertIn("ANE/NPU 0 mW", label)

    def test_power_panel_rows_do_not_include_battery(self) -> None:
        history = asmond.History(8)
        sample = asmond.MetricSample(soc_power_mw=1200.0, cpu_power_mw=800.0, gpu_power_mw=200.0, ane_power_mw=0.0)
        rows = [mode for mode in asmond.supported_power_modes(sample, history)]

        self.assertEqual(rows, ["soc", "cpu", "gpu", "ane"])

    def test_ram_detail_rows_put_free_before_swap(self) -> None:
        memory = asmond.MemoryStats(
            total_bytes=24 * 1024**3,
            free_bytes=512 * 1024**2,
            cached_bytes=4 * 1024**3,
            available_bytes=6 * 1024**3,
            active_bytes=8 * 1024**3,
            wired_bytes=3 * 1024**3,
            compressed_bytes=2 * 1024**3,
            swap_total_bytes=4 * 1024**3,
            swap_used_bytes=1024**3,
        )

        labels = [label for label, _text, _value, _good in asmond.memory_detail_value_rows(memory)]

        self.assertEqual(labels[:4], ["Phys", "Free", "Swap", "Cache"])

    def test_swap_pairs_fit_the_actual_ram_rectangle_without_truncating_amounts(self):
        colors = self.dashboard_colors()
        for used, total in ((1536 * 1024**2, 3 * 1024**3), (1023 * 1024**2, 2 * 1024**3),
                            (1000 * 1024**3, 1023 * 1024**3), (0, 2 * 1024**3)):
            memory = asmond.MemoryStats(swap_used_bytes=used, swap_total_bytes=total)
            text = asmond.memory_swap_text(memory)
            for width in (0, 5, 8, 9, 15, 25, 28, 40, 72):
                win = self.RecordingWindow(20, 120)
                asmond.draw_memory_detail_rows(win, 5, 11, 1, width,
                                              [("Swap", text, used, False)], colors)
                with self.subTest(used=used, total=total, width=width):
                    self.assertTrue(all(11 <= x and x + len(value) <= 11 + width for _y, x, value in win.entries))
                    if width - 8 >= len(text):
                        self.assertIn(text, win.rendered_row(5))
                    elif width > 8:
                        self.assertIn("..."[:min(3, width - 8)], win.rendered_row(5))

    def test_nonzero_swap_stays_inside_ram_when_bandwidth_splits_the_panel(self):
        memory = asmond.mock_memory_stats(0)
        memory.swap_used_bytes, memory.swap_total_bytes = 1536 * 1024**2, 3 * 1024**3
        text = asmond.memory_swap_text(memory)
        for width in (30, 58, 60, 90):
            sample = asmond.MetricSample(memory_bandwidth_gbps={"DRAM": 120.0})
            win = self.RecordingWindow(30, 130)
            asmond.draw_memory_section(win, 3, 11, 20, width, memory, sample, self.dashboard_colors())
            with self.subTest(width=width):
                self.assertIn(text, win.rendered())
                self.assertTrue(all(11 <= x and x + len(value) <= 11 + width for _y, x, value in win.entries))

    def test_bandwidth_amounts_fit_without_losing_units_or_overrunning_rows(self):
        rows = [("BW DRAM", "120.00 GB/s"), ("BW CPU", "400.00 GB/s")]
        for height in (0, 1, 2, 3):
            for width in (0, 5, 8, 9, 10, 15, 24, 28, 30, 58):
                win = self.RecordingWindow(20, 100)
                drawn = asmond.draw_bandwidth_rows(win, 5, 11, height, width, rows, self.dashboard_colors())
                with self.subTest(width=width, height=height):
                    self.assertEqual(drawn, min(height, len(rows)) if width else 0)
                    self.assertTrue(all(11 <= x and x + len(value) <= 11 + width for _y, x, value in win.entries))
                    if width >= 20:
                        for offset, (_name, text) in enumerate(rows[:height]):
                            self.assertIn(text, win.rendered_row(5 + offset))

    def test_compact_swap_never_displays_a_partial_amount(self):
        for used, total in ((0, 2 * 1024**3), (1536 * 1024**2, 3 * 1024**3),
                            (1000 * 1024**3, 1023 * 1024**3)):
            memory = asmond.mock_memory_stats(0)
            memory.swap_used_bytes, memory.swap_total_bytes = used, total
            text = asmond.memory_swap_text(memory)
            for height in (7, 9, 12):
                for width in (30, 31, 32, 40, 60):
                    win = self.RecordingWindow(25, 100)
                    asmond.draw_memory_section(win, 3, 7, height, width, memory, None,
                                               self.dashboard_colors(), detail="compact")
                    expected = text if len(text) <= width - 11 else "..."
                    with self.subTest(used=used, width=width, height=height):
                        value = next(value for y, x, value in win.entries if y == 3 + height - 2 and x == 17)
                        self.assertEqual(value, expected)
                        self.assertTrue(all(7 <= x and x + len(value) <= 7 + width for _y, x, value in win.entries))

    def test_full_layout_geometry_matches_existing_dashboard_grid(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden")
        self.assertEqual(layout.slot("top").rect, asmond.Rect(2, 0, 11, 181))
        self.assertEqual(layout.slot("upper_left").rect, asmond.Rect(13, 0, 7, 90))
        self.assertEqual(layout.slot("upper_right").rect, asmond.Rect(13, 90, 7, 91))
        self.assertEqual(layout.slot("lower_left").rect, asmond.Rect(20, 0, 40, 90))
        self.assertEqual(layout.slot("right_top").rect, asmond.Rect(20, 90, 6, 91))
        self.assertEqual(layout.slot("right_middle").rect, asmond.Rect(26, 90, 26, 91))
        self.assertEqual(layout.slot("right_lower").rect, asmond.Rect(52, 90, 8, 91))
        self.assertIsNone(layout.slot("right_bottom"))
        self.assertTrue(layout.left_io_panel)

    def test_full_layout_gives_unused_battery_height_to_ram(self) -> None:
        battery_layout = asmond.dashboard_layout(
            61,
            181,
            "full",
            True,
            "hidden",
            charge_panel="battery",
        )
        usb_layout = asmond.dashboard_layout(
            61,
            181,
            "full",
            True,
            "hidden",
            charge_panel="usb",
        )

        self.assertEqual(battery_layout.slot("right_middle").rect, asmond.Rect(26, 90, 28, 91))
        self.assertEqual(battery_layout.slot("right_lower").rect, asmond.Rect(54, 90, 6, 91))
        self.assertEqual(battery_layout.slot("right_lower").detail, "normal")
        self.assertEqual(usb_layout.slot("right_middle").rect, asmond.Rect(26, 90, 26, 91))
        self.assertEqual(usb_layout.slot("right_lower").rect, asmond.Rect(52, 90, 8, 91))

    def test_six_line_battery_panel_renders_all_four_rows(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden", charge_panel="battery")
        placement = layout.slot("right_lower")
        battery = asmond.BatteryStats(
            charge_pct=15.0,
            charging=False,
            power_mw=-3790.0,
            time_remaining_min=189,
            health_pct=96.0,
            cycle_count=69,
            temperature_c=23.8,
            max_capacity=4466,
            design_capacity=4629,
        )
        window = self.RecordingWindow()
        colors = {"muted": 0, "fg": 0, "warn": 0, "good": 0}

        asmond.draw_battery_section(
            window,
            placement.rect.y + 1,
            placement.rect.x + 2,
            placement.rect.h - 2,
            placement.rect.w - 4,
            battery,
            colors,
            placement.detail,
        )

        rendered = "\n".join(window.rendered_row(y) for y in range(placement.rect.y, placement.rect.y + placement.rect.h))
        for label in ("Charge", "State", "Power", "Time", "Health", "Cycles", "Temp", "Design"):
            self.assertIn(label, rendered)

    def test_full_layout_keeps_input_panel_tall_after_battery_fallback(self) -> None:
        effective = asmond.effective_charge_panel(
            "battery",
            asmond.BatteryStats(),
            asmond.UsbCStats(system_voltage_v=20.0),
        )

        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden", charge_panel=effective)

        self.assertEqual(effective, "usb")
        self.assertEqual(layout.slot("right_lower").rect.h, asmond.CHARGE_PANEL_H)

    def test_full_layout_process_right_reuses_ram_slot(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", False, "right")
        process_slot = layout.slot("right_middle")
        self.assertIsNotNone(process_slot)
        self.assertEqual(process_slot.panel_id, "process")
        self.assertEqual(process_slot.rect, asmond.Rect(26, 90, 26, 91))

    def test_full_layout_delays_charge_until_ram_has_room(self) -> None:
        compact_height = asmond.dashboard_layout(37, 120, "full", False, "hidden")
        self.assertIsNone(compact_height.slot("right_lower"))
        self.assertGreaterEqual(compact_height.slot("right_middle").rect.h, asmond.MIN_RAM_PANEL_H)

        enough_height = asmond.dashboard_layout(41, 120, "full", False, "hidden")
        self.assertIsNotNone(enough_height.slot("right_lower"))
        self.assertGreaterEqual(enough_height.slot("right_middle").rect.h, asmond.MIN_RAM_PANEL_H)

    def test_focus_layout_keeps_charge_area_below_top_panels(self) -> None:
        layout = asmond.dashboard_layout(40, 120, "focus", False, "hidden")
        self.assertEqual(layout.slot("top").rect, asmond.Rect(2, 0, 10, 120))
        self.assertEqual(layout.slot("upper_left").rect, asmond.Rect(12, 0, 7, 60))
        self.assertEqual(layout.slot("upper_right").rect, asmond.Rect(12, 60, 7, 60))
        self.assertEqual(layout.slot("main").rect, asmond.Rect(19, 0, 20, 120))

    def test_panel_specs_cover_builtin_dashboard_panels(self) -> None:
        self.assertIn("full", asmond.LAYOUT_TEMPLATES)
        for panel_id in ("power_graph", "power", "thermals", "load", "clocks", "ram", "charge", "io", "process"):
            self.assertIn(panel_id, asmond.PANEL_SPECS)

    def test_builtin_layout_templates_define_named_panel_slots(self) -> None:
        full_slots = [(slot.slot_id, slot.default_panel_id, slot.optional) for slot in asmond.LAYOUT_TEMPLATES["full"].slots]
        self.assertEqual(
            full_slots,
            [
                ("top", "power_graph", False),
                ("upper_left", "power", False),
                ("upper_right", "thermals", False),
                ("lower_left", "load", False),
                ("right_top", "clocks", False),
                ("right_middle", "ram", False),
                ("right_lower", "charge", True),
                ("right_bottom", "io", True),
            ],
        )
        focus_slots = [(slot.slot_id, slot.default_panel_id) for slot in asmond.LAYOUT_TEMPLATES["focus"].slots]
        self.assertEqual(focus_slots, [("top", "power_graph"), ("upper_left", "power"), ("upper_right", "thermals"), ("main", "charge")])
        custom_slots = [(slot.slot_id, slot.default_panel_id, slot.optional) for slot in asmond.LAYOUT_TEMPLATES["custom"].slots]
        self.assertEqual(custom_slots, full_slots)

    def test_full_layout_panel_placements_have_detail_levels(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden")
        panels = {(panel.panel_id, panel.slot): panel for panel in layout.panels}
        self.assertEqual(panels[("power_graph", "top")].detail, "detail")
        self.assertEqual(panels[("power", "upper_left")].detail, "normal")
        self.assertEqual(panels[("thermals", "upper_right")].detail, "normal")
        self.assertEqual(panels[("load", "lower_left")].detail, "detail")
        self.assertEqual(panels[("ram", "right_middle")].detail, "detail")
        self.assertEqual(panels[("charge", "right_lower")].detail, "normal")

    def test_compact_layout_uses_compact_panel_details(self) -> None:
        layout = asmond.dashboard_layout(32, 100, "compact", True, "hidden")
        self.assertTrue(layout.panels)
        panels = {(panel.panel_id, panel.slot): panel.detail for panel in layout.panels}
        self.assertEqual(panels[("power", "upper_left")], "compact")
        self.assertEqual(panels[("ram", "right_middle")], "compact")
        self.assertEqual(panels[("charge", "right_lower")], "compact")
        self.assertEqual(panels[("thermals", "upper_right")], "normal")
        self.assertEqual(panels[("load", "lower_left")], "detail")

    def test_panel_specs_only_offer_real_detail_variants(self) -> None:
        self.assertEqual(asmond.detail_levels_for_panel("power"), ("compact", "normal"))
        self.assertEqual(asmond.detail_levels_for_panel("ram"), ("compact", "detail"))
        self.assertEqual(asmond.detail_levels_for_panel("charge"), ("compact", "normal", "detail"))
        self.assertEqual(asmond.detail_levels_for_panel("thermals"), ("normal",))
        self.assertEqual(asmond.detail_levels_for_panel("load"), ("detail",))
        self.assertEqual(asmond.cycle_value(asmond.detail_levels_for_panel("load"), "detail", 1), "detail")

    def test_tailor_slot_key_mapping_is_scoped_to_custom_slots(self) -> None:
        self.assertEqual(asmond.tailor_slot_number("upper_left"), 1)
        self.assertEqual(asmond.tailor_slot_for_key(ord("1")), "upper_left")
        self.assertEqual(asmond.tailor_slot_for_key(ord("7")), "right_bottom")
        self.assertIsNone(asmond.tailor_slot_for_key(ord("8")))
        self.assertEqual(asmond.TAILOR_MENU_ITEMS[:6], ("profile", "grid", "graph", "slot", "panel", "detail"))

    def test_tailor_menu_stays_at_top_and_switches_sides(self) -> None:
        left_anchor = asmond.Rect(20, 0, 10, 80)
        right_anchor = asmond.Rect(20, 100, 10, 80)
        height = len(asmond.TAILOR_MENU_ITEMS) + 7
        self.assertEqual(asmond.tailor_menu_rect(60, 180, left_anchor), asmond.Rect(2, 126, height, 52))
        self.assertEqual(asmond.tailor_menu_rect(60, 180, right_anchor), asmond.Rect(2, 2, height, 52))

    def test_custom_layout_name_is_cleaned_and_rejects_reserved_names(self) -> None:
        self.assertEqual(asmond.clean_custom_name("  LLM   view  "), "LLM view")
        self.assertIsNone(asmond.custom_name_error("LLM view"))
        self.assertEqual(asmond.custom_name_error("custom"), "name is reserved")
        self.assertEqual(asmond.custom_name_error(" "), "name is empty")
        args = argparse.Namespace(layout="custom", custom_name="LLM view")
        self.assertEqual(asmond.custom_layout_label(args), "custom:LLM view")

    def test_process_panel_replaces_the_matching_slot_metadata(self) -> None:
        left = asmond.dashboard_layout(61, 181, "full", False, "left")
        right = asmond.dashboard_layout(61, 181, "full", False, "right")
        self.assertEqual(asmond.layout_panel(left, "process", "lower_left").rect, left.slot("lower_left").rect)
        self.assertEqual(asmond.layout_panel(right, "process", "right_middle").rect, right.slot("right_middle").rect)

    def test_dashboard_layout_can_lookup_panels_by_slot_or_panel_id(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden")
        self.assertEqual(layout.slot("upper_left"), layout.panel("power", "upper_left"))
        self.assertEqual(layout.slot("right_middle"), layout.panel("ram", "right_middle"))
        self.assertIsNone(layout.slot("missing"))

    def test_io_slot_is_only_present_when_layout_allocates_it(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden")
        self.assertIsNone(asmond.layout_panel(layout, "io", "right_bottom"))
        placements = asmond.panel_placements_from_template(
            "full",
            asmond.LAYOUT_TEMPLATES["full"],
            {"right_bottom": asmond.Rect(52, 90, 7, 91)},
        )
        self.assertEqual(placements, (asmond.PanelPlacement("io", asmond.Rect(52, 90, 7, 91), "normal", "right_bottom"),))

    def test_custom_layout_assigns_panel_and_detail_to_slots(self) -> None:
        layout = asmond.dashboard_layout(
            61,
            181,
            "custom",
            False,
            "hidden",
            {
                "upper_left": {"panel": "ram", "detail": "compact"},
                "right_middle": {"panel": "process", "detail": "detail"},
            },
        )
        self.assertEqual(layout.slot("upper_left").panel_id, "ram")
        self.assertEqual(layout.slot("upper_left").detail, "compact")
        self.assertEqual(layout.slot("right_middle").panel_id, "process")
        self.assertEqual(layout.slot("right_middle").detail, "detail")
        self.assertEqual(layout.slot("upper_right").panel_id, "thermals")

    def test_empty_custom_layout_starts_from_full_grid(self) -> None:
        full = asmond.dashboard_layout(61, 181, "full", False, "hidden")
        custom = asmond.dashboard_layout(61, 181, "custom", False, "hidden", {})
        self.assertEqual(
            [(panel.slot, panel.panel_id, panel.rect) for panel in custom.panels],
            [(panel.slot, panel.panel_id, panel.rect) for panel in full.panels],
        )

    def test_custom_layout_sanitizes_invalid_saved_slots(self) -> None:
        cleaned = asmond.sanitize_custom_layout(
            {
                "upper_left": {"panel": "ram", "detail": "tiny"},
                "nope": {"panel": "power", "detail": "normal"},
                "right_top": {"panel": "unknown", "detail": "detail"},
            }
        )
        self.assertEqual(cleaned, {"upper_left": {"panel": "ram", "detail": "detail"}})

    def test_tailor_updates_one_slot_without_mutating_other_saved_assignments(self) -> None:
        custom = {
            "upper_left": {"panel": "ram", "detail": "detail"},
            "right_middle": {"panel": "process", "detail": "detail"},
        }
        updated = asmond_layout.update_custom_slot(custom, "upper_left", panel_id="battery")
        self.assertEqual(updated["upper_left"], {"panel": "battery", "detail": "normal"})
        self.assertEqual(updated["right_middle"], custom["right_middle"])
        self.assertEqual(custom["upper_left"], {"panel": "ram", "detail": "detail"})
        self.assertEqual(asmond_layout.update_custom_slot(custom, "missing", panel_id="cable"), custom)
        self.assertEqual(asmond_layout.update_custom_slot(updated, "upper_left", detail="detail"), updated)
        compact = asmond_layout.update_custom_slot(updated, "upper_left", detail="compact")
        self.assertEqual(compact["upper_left"]["detail"], "compact")
        self.assertEqual(asmond_layout.update_custom_slot(custom, "upper_left", panel_id="missing"), custom)

    def test_custom_battery_height_returns_spare_rows_to_the_panel_above(self) -> None:
        custom = {"right_lower": {"panel": "battery", "detail": "normal"}}
        battery_layout = asmond.dashboard_layout(61, 181, "custom", False, "hidden", custom)
        legacy_layout = asmond.dashboard_layout(61, 181, "custom", False, "hidden")
        self.assertEqual(battery_layout.slot("right_lower").rect.h, 6)
        self.assertEqual(battery_layout.slot("right_middle").rect.h, legacy_layout.slot("right_middle").rect.h + 2)
        self.assertEqual(battery_layout.slot("right_lower").detail, "normal")

    def test_tailor_size_hint_accounts_for_single_column_charge_content(self) -> None:
        self.assertEqual(asmond_layout.panel_size_hint("battery", "normal", 90), (30, 6))
        self.assertEqual(asmond_layout.panel_size_hint("battery", "normal", 40), (30, 10))
        self.assertEqual(asmond_layout.panel_size_hint("battery", "compact", 40), (30, 8))
        self.assertEqual(asmond_layout.panel_size_hint("cable", "normal", 90), (30, 8))
        self.assertEqual(asmond_layout.panel_size_hint("cable", "normal", 40), (30, 13))
        self.assertEqual(asmond_layout.panel_size_hint("cable", "compact", 40), (30, 9))
        self.assertEqual(asmond_layout.panel_size_hint("power_input", "detail", 90), (30, 10))

    def test_custom_panels_stay_within_grid_at_supported_terminal_sizes(self) -> None:
        for height, width in ((24, 72), (35, 100), (48, 120), (61, 181)):
            for slot_id in asmond.CUSTOM_SLOT_IDS:
                for panel_id in asmond.CUSTOM_PANEL_IDS:
                    custom = {slot_id: {"panel": panel_id, "detail": asmond.default_detail_for_panel(panel_id)}}
                    layout = asmond.dashboard_layout(height, width, "custom", False, "hidden", custom)
                    with self.subTest(size=(height, width), slot=slot_id, panel=panel_id):
                        for placement in layout.panels:
                            rect = placement.rect
                            self.assertGreaterEqual(rect.x, 0)
                            self.assertGreaterEqual(rect.y, 0)
                            self.assertGreater(rect.w, 0)
                            self.assertGreater(rect.h, 0)
                            self.assertLessEqual(rect.x + rect.w, width)
                            self.assertLessEqual(rect.y + rect.h, height - 1)
                        rects = [placement.rect for placement in layout.panels]
                        for index, left in enumerate(rects):
                            for right in rects[index + 1:]:
                                self.assertFalse(
                                    left.x < right.x + right.w and right.x < left.x + left.w
                                    and left.y < right.y + right.h and right.y < left.y + left.h
                                )

    def test_custom_layout_visibility_uses_effective_default_slots(self) -> None:
        args = argparse.Namespace(layout="custom", show_io=False, custom_layout={})
        self.assertFalse(asmond.layout_uses_io(args))
        self.assertFalse(asmond.layout_uses_process(args, "hidden"))
        args.show_io = True
        self.assertTrue(asmond.layout_uses_io(args))
        args.show_io = False
        args.custom_layout = {"right_bottom": {"panel": "process", "detail": "detail"}}
        self.assertFalse(asmond.layout_uses_io(args))
        self.assertTrue(asmond.layout_uses_process(args, "hidden"))


class ProcessTests(IsolatedTestCase):
    def test_process_sort_cycle_matches_columns_and_skips_missing_gpu(self) -> None:
        processes = [asmond.ProcessInfo(1, 1.0, 10.0, 100, "a")]
        for gpu, expected in (
            (None, ("pid", "cpu", "ram", "mem", "name")),
            (0.0, ("pid", "cpu", "gpu", "ram", "mem", "name")),
        ):
            with self.subTest(gpu=gpu):
                processes[0].gpu_pct = gpu
                self.assertEqual(asmond.process_sort_modes(processes), expected)
                for index, current in enumerate(expected):
                    self.assertEqual(asmond.cycle_process_sort(processes, current, 1), expected[(index + 1) % len(expected)])
                    self.assertEqual(asmond.cycle_process_sort(processes, current, -1), expected[index - 1])
        self.assertNotIn("gpu", asmond.process_sort_modes([]))
        self.assertEqual(asmond.cycle_process_sort([], "gpu", 1), "ram")
        self.assertEqual(asmond.cycle_process_sort([], "gpu", -1), "cpu")

    def test_rss_sort_uses_resident_bytes_rather_than_rounded_ram_percent(self) -> None:
        processes = [
            asmond.ProcessInfo(1, 90.0, 0.1, 500, "a"),
            asmond.ProcessInfo(2, 1.0, 0.1, 900, "b"),
            asmond.ProcessInfo(3, 2.0, 0.1, 100, "c"),
        ]
        self.assertEqual([item.pid for item in asmond.sorted_processes(processes, "rss")], [2, 1, 3])

    def test_parse_process_line_accepts_decimal_comma(self) -> None:
        process = asmond.parse_process_line("123  12,5  3,4  45678 /Applications/Foo Bar.app/Contents/MacOS/Foo Bar")
        self.assertIsNotNone(process)
        assert process is not None
        self.assertEqual(process.pid, 123)
        self.assertEqual(process.cpu_pct, 12.5)
        self.assertEqual(process.mem_pct, 3.4)
        self.assertEqual(process.rss_kib, 45678)
        self.assertEqual(process.command, "Foo Bar")

    def test_parse_process_line_with_ppid_and_runtime(self) -> None:
        process = asmond.parse_process_line("123  1  02:03  12.5  3.4  45678 /usr/bin/python3")
        self.assertIsNotNone(process)
        assert process is not None
        self.assertEqual(process.ppid, 1)
        self.assertEqual(process.etime, "02:03")
        self.assertEqual(process.full_command, "/usr/bin/python3")

    def test_parse_process_line_with_user(self) -> None:
        process = asmond.parse_process_line("123 user 1 02:03 12.5 3.4 45678 /usr/bin/python3")
        self.assertIsNotNone(process)
        assert process is not None
        self.assertEqual(process.user, "user")
        self.assertEqual(process.ppid, 1)
        self.assertEqual(process.full_command, "/usr/bin/python3")

    def test_parse_process_line_with_stable_start_time(self) -> None:
        process = asmond.parse_process_line(
            "123 alice 1 Fri Jul 17 10:20:30 2026 02:03 12.5 3.4 45678 /usr/bin/python3 worker.py"
        )
        self.assertIsNotNone(process)
        assert process is not None
        self.assertEqual(process.start_time, "Fri Jul 17 10:20:30 2026")
        self.assertEqual(process.full_command, "/usr/bin/python3 worker.py")

    def test_process_parser_rejects_nonfinite_values(self) -> None:
        self.assertIsNone(asmond.parse_process_line("123 nan 1.0 4096 /usr/bin/a"))
        self.assertIsNone(asmond.parse_process_line("123 1.0 inf 4096 /usr/bin/a"))
        self.assertIsNone(asmond.parse_process_line("123 1.0 1.0 nan /usr/bin/a"))

    def test_sort_processes_by_cpu_and_ram(self) -> None:
        processes = [
            asmond.ProcessInfo(1, 1.0, 10.0, 100, "a", memory_pct=10.0),
            asmond.ProcessInfo(2, 9.0, 1.0, 50, "b", gpu_pct=2.0, memory_pct=1.0),
            asmond.ProcessInfo(3, 2.0, 20.0, 200, "c", gpu_pct=25.0, memory_pct=20.0),
        ]
        self.assertEqual([item.pid for item in asmond.sorted_processes(processes, "cpu")], [2, 3, 1])
        self.assertEqual([item.pid for item in asmond.sorted_processes(processes, "ram")], [3, 1, 2])
        self.assertEqual([item.pid for item in asmond.sorted_processes(processes, "gpu")], [3, 2, 1])

    def test_process_gpu_pcts_from_plist(self) -> None:
        values = asmond.process_gpu_pcts_from_plist(
            {
                "tasks": [
                    {"pid": 123, "name": "WindowServer", "gpu_time_ms": 250.0},
                    {"pid": 456, "name": "Safari", "gpu_percent": 12.5},
                    {"pid": 789, "name": "Preview", "gpu": {"time_ns": 100_000_000}},
                    {"pid": 987, "name": "MetalApp", "gpu_time": 50_000_000},
                ]
            },
            interval_s=1.0,
        )
        self.assertAlmostEqual(values[123], 25.0)
        self.assertAlmostEqual(values[456], 12.5)
        self.assertAlmostEqual(values[789], 10.0)
        self.assertAlmostEqual(values[987], 5.0)

    def test_process_gpu_ignores_invalid_samples_and_entries(self) -> None:
        self.assertEqual(
            asmond.process_gpu_pcts_from_plist({"invalid": True, "tasks": [{"pid": 123, "gpu_percent": 99}]}, 1.0),
            {},
        )
        self.assertEqual(
            asmond.process_gpu_pcts_from_plist(
                {"tasks": [{"pid": 123, "invalid": True, "gpu_percent": 99}, {"pid": 456, "gpu_percent": 12}]},
                1.0,
            ),
            {456: 12.0},
        )

    def test_process_gpu_pcts_from_text(self) -> None:
        text = """
Name                               ID     CPU ms/s  User%  Deadlines (<2 ms, 2-5 ms)  Wakeups (Intr, Pkg idle)  GPU ms/s  Energy Impact
WindowServer                       611    188.39    63.79  30.43   5.89               207.14  114.86            125.00    14.98
Code Helper (GPU)                  59691  0.26      77.26  0.00    0.00               0.98    0.00              0.98      0.02
ALL_TASKS                          -2     649.10    59.87  145.06  12.83              1768.40 915.78            0.00      58.89
"""
        values = asmond.process_gpu_pcts_from_text(text)
        self.assertAlmostEqual(values[611], 12.5)
        self.assertAlmostEqual(values[59691], 0.098)
        self.assertNotIn(-2, values)

    def test_process_gpu_text_all_zero_means_unavailable(self) -> None:
        text = (Path(__file__).parent / "tests" / "fixtures" / "process_gpu_zero.txt").read_text()
        self.assertEqual(asmond.process_gpu_pcts_from_text(text), {})

    def test_process_gpu_unavailable_backoff(self) -> None:
        calls: list[list[str]] = []
        old_run = asmond.subprocess.run
        old_refresh = asmond.refresh_sudo_credentials
        state = asmond.ProcessGpuProbeState()

        def fake_run(command, **kwargs):
            calls.append(command)
            if "text" in command:
                return subprocess.CompletedProcess(command, 0, b"WindowServer 611 1.00 50.00 0.00 0.00 0.00 0.00 0.00 1.00\n", b"")
            return subprocess.CompletedProcess(command, 0, plistlib.dumps({"tasks": []}), b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.refresh_sudo_credentials = lambda prompt=False: (True, "")
            self.assertEqual(asmond.read_process_gpu_pcts(probe_state=state), {})
            self.assertEqual(len(calls), 2)
            self.assertEqual(asmond.read_process_gpu_pcts(probe_state=state), {})
            self.assertEqual(len(calls), 2)
            state.unavailable_until = 0.0
            self.assertEqual(asmond.read_process_gpu_pcts(probe_state=state), {})
            self.assertEqual(len(calls), 4)
        finally:
            asmond.subprocess.run = old_run
            asmond.refresh_sudo_credentials = old_refresh

    def test_process_gpu_exception_path_backs_off(self) -> None:
        calls = 0
        state = asmond.ProcessGpuProbeState()

        def fake_run(command, **kwargs):
            nonlocal calls
            calls += 1
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))

        values = asmond_process.read_process_gpu_pcts(
            probe_state=state,
            run=fake_run,
            refresh_sudo=lambda prompt=False: (True, ""),
        )
        self.assertEqual(values, {})
        self.assertFalse(state.can_probe())
        self.assertEqual(calls, 2)

    def test_process_gpu_missing_sudo_ticket_backs_off(self) -> None:
        state = asmond.ProcessGpuProbeState()
        values = asmond_process.read_process_gpu_pcts(
            probe_state=state,
            run=lambda command, **kwargs: self.fail("powermetrics should not run"),
            refresh_sudo=lambda prompt=False: (False, "not cached"),
        )
        self.assertEqual(values, {})
        self.assertFalse(state.can_probe())

    def test_read_processes_can_prefer_full_command_for_validation(self) -> None:
        calls: list[list[str]] = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if "command=" in command[-1]:
                text = "123 alice 1 02:03 12.5 3.4 45678 /usr/bin/python3 worker.py --job a\n"
            else:
                text = "123 alice 1 02:03 12.5 3.4 45678 python3\n"
            return subprocess.CompletedProcess(command, 0, text.encode(), b"")

        process = asmond_process.read_processes(run=fake_run, full_command=True)[0]
        self.assertIn("command=", calls[0][-1])
        self.assertEqual(process.command, "python3 worker.py --job a")
        self.assertEqual(process.full_command, "/usr/bin/python3 worker.py --job a")

    def test_pending_kill_detects_changed_full_command_arguments(self) -> None:
        original = asmond.ProcessInfo(123, 1.0, 1.0, 100, "python3", 1, "02:03", "/usr/bin/python3 a.py", "alice")
        changed = asmond.ProcessInfo(123, 1.0, 1.0, 100, "python3", 1, "02:04", "/usr/bin/python3 b.py", "alice")
        pending = asmond.PendingKill.from_process(original, time.monotonic() + 1.0)
        self.assertFalse(pending.matches(changed))

    def test_process_identity_detects_pid_reuse_by_start_time(self) -> None:
        old = asmond.ProcessInfo(123, 1.0, 1.0, 100, "python3", 1, "02:03", "/usr/bin/python3", "alice", start_time="Fri Jul 17 10:00:00 2026")
        reused = asmond.ProcessInfo(123, 1.0, 1.0, 100, "python3", 1, "00:01", "/usr/bin/python3", "alice", start_time="Fri Jul 17 11:00:00 2026")
        self.assertFalse(asmond.process_identity_matches(old, reused))

    def test_merge_process_gpu_pcts(self) -> None:
        processes = [asmond.ProcessInfo(123, 1.0, 2.0, 4096, "a"), asmond.ProcessInfo(456, 3.0, 4.0, 8192, "b")]
        asmond.merge_process_gpu_pcts(processes, {456: 33.0})
        self.assertIsNone(processes[0].gpu_pct)
        self.assertEqual(processes[1].gpu_pct, 33.0)


class MemoryPressurePresentationTests(IsolatedTestCase):
    def test_cli_failure_keeps_pressure_unknown_but_native_state_and_reclaim_known(self):
        import asmond_record
        memory = asmond.MemoryStats(total_bytes=1000 * 4096, pressure_level=4,
                                    read_status={"total": "ok", "pressure": "unavailable"})
        asmond_metrics_memory.apply_vm_stat(memory, "Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
                                            "Pages free: 100.\nFile-backed pages: 300.\nPages purgeable: 0.\n")
        self.assertEqual(memory.reclaimable_bytes, 400 * 4096)
        self.assertIsNone(memory.pressure_pct)
        for height in (9, 11, 20):
            win = LayoutTests.RecordingWindow(25, 90)
            asmond.draw_memory_section(win, 0, 0, height, 80, memory, None, LayoutTests.dashboard_colors())
            row = win.rendered_row(2)
            self.assertIn("Pressure", row)
            self.assertIn("n/a", row)
            self.assertIn("Critical", row)
            self.assertNotIn("60%", row)
            self.assertNotIn("40%", row)
            self.assertNotIn("Reclaim", row)
        self.assertEqual(asmond.memory_to_report_dict(memory)["pressure"], "n/a")
        self.assertIsNone(asmond_record.memory_values(memory, asmond_record.CounterRates(1))["pressure_pct"])
        rows = asmond.data_source_rows(argparse.Namespace(mock=False), None, memory,
                                      asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        pressure = next(row for row in rows if row[0] == "RAM pressure")
        self.assertEqual(pressure[1], "n/a")
        self.assertIn("unavailable", pressure[2])
        native = next(row for row in rows if row[0] == "RAM pressure state")
        self.assertEqual(native[1], "Critical")

    def test_only_successful_cli_percentages_are_used_including_real_zero(self):
        for reported, expected in ((0, 100), (25, 75), (100, 0)):
            memory = asmond.MemoryStats(system_free_pct=reported, read_status={"pressure": "ok"})
            self.assertEqual(memory.pressure_pct, expected)
            memory.read_status["pressure"] = "unavailable"
            self.assertIsNone(memory.pressure_pct)

    def test_native_pressure_reader_accepts_only_documented_levels(self):
        for raw, expected in ((b"1\n", 1), (b"2", 2), (b"4", 4), (b"0", None),
                              (b"3", None), (b"8", None), (b"-1", None),
                              (b"Normal", None), (b"1.0", None), (b"", None), (None, None)):
            run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, raw, b""))
            with self.subTest(raw=raw):
                self.assertEqual(asmond_metrics_memory.read_memory_pressure_level(run), expected)
            self.assertEqual(run.call_args.args[0], [asmond_system.SYSCTL_PATH, "-n", "kern.memorystatus_vm_pressure_level"])
            self.assertEqual(run.call_args.kwargs["env"]["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
            self.assertEqual(run.call_args.kwargs["timeout"], 1)

    def test_native_source_errors_never_become_normal(self):
        for error in (OSError("denied"), subprocess.TimeoutExpired("sysctl", 1)):
            self.assertIsNone(asmond_metrics_memory.read_memory_pressure_level(mock.Mock(side_effect=error)))
        self.assertIsNone(asmond_metrics_memory.read_memory_pressure_level(
            mock.Mock(return_value=subprocess.CompletedProcess([], 1, b"1", b"denied"))))
        with self.assertRaisesRegex(AssertionError, "unexpected reader"):
            asmond_metrics_memory.read_memory_pressure_level(mock.Mock(side_effect=AssertionError("unexpected reader")))

    def test_state_is_independent_of_the_percentage_and_rejects_invalid_flags(self):
        memory = asmond.MemoryStats(system_free_pct=5)
        for level, expected in ((1, "Normal"), (2, "Warn"), (4, "Critical"),
                                (None, None), (True, None), (0, None), (3, None), (8, None)):
            memory.pressure_level = level
            self.assertEqual(memory.pressure_state, expected)
            self.assertEqual(memory.pressure_pct, 95)

    def test_status_replaces_the_duplicate_free_percentage_without_changing_graph_colors(self):
        colors = LayoutTests.dashboard_colors()
        for height in (9, 11, 18):
            meters = []
            for level, label in ((1, "Normal"), (2, "Warn"), (4, "Critical"), (None, "n/a")):
                memory = asmond.MemoryStats(total_bytes=1024**3, system_free_pct=43, pressure_level=level)
                win = LayoutTests.RecordingWindow(22, 70)
                with mock.patch.object(asmond, "safe_addstr", wraps=asmond.safe_addstr) as draw:
                    asmond.draw_memory_section(win, 0, 0, height, 64, memory, None, colors)
                row = win.rendered_row(2)
                self.assertIn("Pressure", row)
                self.assertIn("57%", row)
                self.assertIn(label, row)
                self.assertNotIn("43%", row)
                meters.append([call.args[1:] for call in draw.call_args_list if call.args[1] == 3])
            self.assertTrue(all(meter == meters[0] for meter in meters[1:]))

    def test_free_displays_only_unused_pages(self):
        memory = asmond.MemoryStats()
        asmond_metrics_memory.apply_vm_stat(memory, """Mach Virtual Memory Statistics: (page size of 4096 bytes)
Pages free: 10.
Pages speculative: 8.
""")
        row = next(row for row in asmond.memory_detail_value_rows(memory) if row[0] == "Free")
        self.assertEqual(row[2], 10 * 4096)
        self.assertNotIn("Free+Spec", [row[0] for row in asmond.memory_detail_value_rows(memory)])

    def test_stale_memory_clears_the_native_pressure_state_with_its_snapshot(self):
        with mock.patch.object(asmond.time, "monotonic", return_value=100):
            sampler = asmond.DashboardSampler(1, True, asmond.History(20))
            metrics = asmond.SideMetricsState(sampler)
            metrics.apply(asmond.SideMetricsUpdate(memory=asmond.MemoryStats(pressure_level=4), source_times={"vm": 100}), 1, 0)
            self.assertEqual(metrics.memory.pressure_state, "Critical")
        with mock.patch.object(asmond.time, "monotonic", return_value=110):
            metrics.expire(1, False, False, 0)
        self.assertIsNone(metrics.memory.pressure_state)


class MemoryAccountingTests(IsolatedTestCase):
    def snapshot(self, page_size=4096):
        memory = asmond.MemoryStats(total_bytes=1000 * page_size, read_status={"total": "ok"})
        asmond_metrics_memory.apply_vm_stat(memory, f"""Mach Virtual Memory Statistics: (page size of {page_size} bytes)
Pages free: 100.
Pages speculative: 30.
File-backed pages: 300.
Pages purgeable: 40.
Pages active: 200.
Pages inactive: 300.
Pages wired down: 150.
Pages occupied by compressor: 120.
""")
        return memory

    def test_used_includes_non_file_backed_memory_without_subtracting_purgeable_twice(self):
        for size in (4096, 16384):
            memory = self.snapshot(size)
            self.assertEqual(memory.used_bytes, 600 * size)
            self.assertEqual(memory.used_pct, 60)
            self.assertEqual(memory.free_bytes, 100 * size)
            self.assertEqual(memory.cached_bytes, 340 * size)
            self.assertEqual(memory.reclaimable_bytes, 440 * size)
            self.assertEqual(memory.physical_used_bytes, 870 * size)
            self.assertNotEqual(memory.used_bytes, memory.active_bytes + memory.wired_bytes)
            self.assertNotEqual(memory.used_bytes, memory.total_bytes - memory.reclaimable_bytes)

    def test_queue_changes_do_not_change_used_until_free_or_file_backed_changes(self):
        memory = self.snapshot()
        before = memory.used_bytes
        memory.active_bytes += 30 * 4096
        memory.wired_bytes -= 30 * 4096
        memory.compressed_bytes += 50 * 4096
        self.assertEqual(memory.used_bytes, before)
        memory.free_bytes -= 50 * 4096
        self.assertEqual(memory.used_bytes, before + 50 * 4096)
        memory.file_backed_bytes += 50 * 4096
        self.assertEqual(memory.used_bytes, before)

    def test_used_requires_measured_free_file_backed_and_total_counters(self):
        for missing in ("pages free", "file-backed pages"):
            memory = self.snapshot()
            memory.vm_pages.pop(missing)
            self.assertIsNone(memory.used_bytes)
            self.assertIsNone(memory.used_pct)
        for source in ("total", "vm_stat"):
            memory = self.snapshot()
            memory.read_status[source] = "unavailable"
            self.assertIsNone(memory.used_bytes)
        memory = self.snapshot()
        memory.file_backed_bytes = None
        self.assertIsNone(memory.used_bytes)
        memory = self.snapshot()
        memory.total_bytes = 0
        self.assertIsNone(memory.used_bytes)
        # Partial old-style objects must not silently use active+wired.
        self.assertIsNone(asmond.MemoryStats(total_bytes=1000, active_bytes=200, wired_bytes=100).used_bytes)

    def test_zero_is_known_but_inconsistent_used_counters_are_unavailable(self):
        memory = self.snapshot()
        memory.free_bytes = memory.total_bytes
        memory.file_backed_bytes = 0
        self.assertEqual(memory.used_bytes, 0)
        self.assertEqual(memory.used_pct, 0)
        memory.file_backed_bytes = 4096
        self.assertIsNone(memory.used_bytes)
        memory.free_bytes = -4096
        memory.file_backed_bytes = 0
        self.assertIsNone(memory.used_bytes)

    def test_speculative_is_not_required_for_used_or_free_but_is_required_for_phys(self):
        memory = self.snapshot()
        memory.vm_pages.pop("pages speculative")
        memory.speculative_bytes = None
        self.assertEqual(memory.used_bytes, 600 * 4096)
        row = next(r for r in asmond.memory_detail_value_rows(memory) if r[0] == "Free")
        self.assertEqual(row[2], 100 * 4096)
        self.assertIsNone(memory.physical_used_bytes)

    def test_report_and_sources_use_the_same_accounting_and_explicit_definitions(self):
        memory = self.snapshot()
        report = asmond.memory_to_report_dict(memory)
        self.assertEqual(report["used_pct"], "60%")
        rows = asmond.data_source_rows(argparse.Namespace(mock=False), None, memory,
                                      asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        used = next(row for row in rows if row[0] == "RAM used")
        free = next(row for row in rows if row[0] == "RAM Free")
        self.assertIn("hw.memsize - vm_stat free - file-backed", used[2])
        self.assertIn("unused free pages only", free[2])

    def test_vm_counter_numbers_require_a_complete_native_integer(self):
        for token, expected in (("0.", 0), ("123", 123), ("1,234.", 1234),
                                ("12345678901234567890.", 12345678901234567890),
                                ("123garbage", None), ("1,2,3", None), ("1,23.", None),
                                ("123.5", None), ("123..", None), ("123.abc", None),
                                ("-1.", None), ("+123.", None), ("1 KiB", None)):
            memory = asmond.MemoryStats(total_bytes=10000 * 4096, read_status={"total": "ok"})
            asmond_metrics_memory.apply_vm_stat(memory, "Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
                                                f"Pages free: {token}\nFile-backed pages: 20.\nPages purgeable: 10.\nPages wired down: 3.\n")
            with self.subTest(token=token):
                self.assertEqual(memory.vm_pages.get("pages free"), expected)
                self.assertEqual(memory.vm_value(memory.wired_bytes, "pages wired down"), 3 * 4096)
                if expected is None:
                    self.assertIsNone(memory.vm_value(memory.free_bytes, "pages free"))
                    self.assertIsNone(memory.used_bytes)
                    self.assertIsNone(memory.reclaimable_bytes)
                else:
                    self.assertEqual(memory.free_bytes, expected * 4096)

    def test_failed_vm_parse_does_not_reuse_prior_counters_or_invent_zero(self):
        memory = self.snapshot()
        memory.system_free_pct, memory.pressure_level = 70, 1
        asmond_metrics_memory.apply_vm_stat(memory, "invalid VM header\nPages free: 10.\n")
        self.assertEqual(memory.read_status["vm_stat"], "unavailable")
        self.assertEqual(memory.vm_pages, {})
        self.assertIsNone(memory.vm_page_size_bytes)
        self.assertIsNone(memory.used_bytes)
        self.assertIsNone(memory.physical_used_bytes)
        self.assertIsNone(memory.reclaimable_bytes)
        self.assertEqual(memory.pressure_pct, 30)
        self.assertEqual(memory.pressure_state, "Normal")
        empty = asmond.MemoryStats()
        asmond_metrics_memory.apply_vm_stat(empty, "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: invalid\n")
        self.assertIsNone(empty.vm_value(empty.free_bytes, "pages free"))


class ProcessMemoryTests(IsolatedTestCase):
    def reader(self):
        c = asmond_process.c
        info = asmond_process._ProcBsdInfo()
        info.pbi_pid, info.pbi_ppid, info.pbi_uid = 123, 7, 501
        info.pbi_start_tvsec, info.pbi_start_tvusec = int(time.time()) - 120, 1234
        state = {"info": info, "bsd_size": c.sizeof(info), "rusage_status": 0,
                 "footprint": 14 * 1024**3, "replace": False}
        calls = []
        def bsd(pid, flavor, argument, buffer, size):
            self.assertEqual((pid, flavor, argument, size), (123, 3, 0, 136))
            calls.append("bsd")
            if state["replace"] and calls.count("bsd") == 2:
                info.pbi_start_tvusec += 1
            c.memmove(buffer, c.byref(info), c.sizeof(info))
            return state["bsd_size"]
        def usage(pid, flavor, buffer):
            self.assertEqual((pid, flavor), (123, 0))
            calls.append("rusage")
            result = c.cast(buffer, c.POINTER(asmond_process._RusageInfoV0)).contents
            result.ri_phys_footprint = state["footprint"]
            result.ri_proc_start_abstime = 99
            return state["rusage_status"]
        lib = types.SimpleNamespace(proc_pidinfo=bsd, proc_pid_rusage=usage)
        with mock.patch.object(asmond_process.sys, "platform", "darwin"), mock.patch.object(c, "CDLL", return_value=lib):
            reader = asmond_process._ProcessMemoryReader()
        row = asmond.ProcessInfo(123, 5, 1, 250 * 1024, "worker", ppid=7, etime="02:00",
                                 start_time=asmond_process._ps_start_time(info.pbi_start_tvsec))
        return reader, row, state, calls

    def test_native_v0_and_bsd_layouts_match_stable_apple_abi(self):
        c = asmond_process.c
        self.assertEqual(c.sizeof(asmond_process._RusageInfoV0), 96)
        self.assertEqual(asmond_process._RusageInfoV0.ri_phys_footprint.offset, 72)
        self.assertEqual(asmond_process._RusageInfoV0.ri_proc_start_abstime.offset, 80)
        self.assertEqual(c.sizeof(asmond_process._ProcBsdInfo), 136)
        self.assertEqual(asmond_process._ProcBsdInfo.pbi_start_tvsec.offset, 120)

    def test_native_footprint_is_read_between_matching_process_identities(self):
        reader, row, state, calls = self.reader()
        self.assertEqual(reader(row), 14 * 1024**3)
        self.assertEqual(calls, ["bsd", "rusage", "bsd"])
        state["footprint"] = 0
        self.assertEqual(reader(row), 0)
        self.assertEqual((row.rss_kib, row.mem_pct), (250 * 1024, 1))

    def test_denied_partial_or_reused_process_does_not_produce_fake_memory(self):
        for condition in ("denied", "partial", "parent", "pid", "start", "microseconds", "reused"):
            reader, row, state, calls = self.reader()
            if condition == "denied":
                state["rusage_status"] = -1
            elif condition == "partial":
                state["bsd_size"] = 135
            elif condition == "parent":
                row.ppid = 8
            elif condition == "pid":
                state["info"].pbi_pid = 124
            elif condition == "start":
                row.start_time = "Thu Jan 1 00:00:00 1970"
            elif condition == "microseconds":
                state["info"].pbi_start_tvusec = 1_000_000
            else:
                state["replace"] = True
            with self.subTest(condition=condition):
                self.assertIsNone(reader(row))

    def test_missing_start_and_first_second_or_invalid_pids_are_not_joined(self):
        for changes in ({"start_time": ""}, {"etime": ""}, {"etime": "00:00"},
                        {"pid": True}, {"pid": 0}, {"pid": 2**31}):
            reader, row, _, calls = self.reader()
            vars(row).update(changes)
            self.assertIsNone(reader(row))
            self.assertEqual(calls, [])

    def test_sampler_replaces_only_display_memory_and_calculates_percentage(self):
        reader, row, _, _ = self.reader()
        rows = [row]
        self.assertIs(asmond_process.ProcessMemorySampler(reader).update(rows, 24 * 1024**3), rows)
        self.assertEqual(row.memory_bytes, 14 * 1024**3)
        self.assertAlmostEqual(row.memory_pct, 14 / 24 * 100)
        self.assertEqual((row.mem_pct, row.rss_kib), (1, 250 * 1024))

    def test_unavailable_reader_is_attempted_once_and_clears_old_display_values(self):
        row = asmond.ProcessInfo(123, 1, 1, 100, "a", memory_bytes=1024, memory_pct=5)
        with mock.patch.object(asmond_process, "_ProcessMemoryReader", side_effect=OSError("unavailable")) as reader:
            sampler = asmond_process.ProcessMemorySampler()
            for _ in range(2):
                sampler.update([row], 1024)
                self.assertIsNone(row.memory_bytes)
                self.assertIsNone(row.memory_pct)
            reader.assert_called_once()
        self.assertEqual(row.rss_kib, 100)

    def test_invalid_failed_missing_zero_and_large_footprints_remain_distinct(self):
        row = asmond.ProcessInfo(123, 1, 1, 100, "a")
        for value in (None, -1, True, 1.5, 2**64, OSError("gone")):
            def read(_row):
                if isinstance(value, Exception):
                    raise value
                return value
            asmond_process.ProcessMemorySampler(read).update([row], 1024)
            self.assertIsNone(row.memory_bytes)
            self.assertIsNone(row.memory_pct)
        for value in (0, 2048):
            asmond_process.ProcessMemorySampler(lambda _: value).update([row], 1024)
            self.assertEqual(row.memory_bytes, value)
            self.assertEqual(row.memory_pct, value / 1024 * 100)
        for total in (0, -1, True):
            asmond_process.ProcessMemorySampler(lambda _: 2048).update([row], total)
            self.assertEqual(row.memory_bytes, 2048)
            self.assertIsNone(row.memory_pct)

    def test_memory_sorts_use_footprint_and_leave_unknown_last(self):
        rows = [asmond.ProcessInfo(1, 0, 90, 9999, "rss-high"),
                asmond.ProcessInfo(2, 0, 1, 1, "footprint-high", memory_bytes=14 * 1024**3, memory_pct=58),
                asmond.ProcessInfo(3, 0, 5, 500, "idle", memory_bytes=0, memory_pct=0)]
        for key in ("ram", "mem"):
            self.assertEqual([p.pid for p in asmond.sorted_processes(rows, key)], [2, 3, 1])
        self.assertEqual([p.pid for p in asmond.sorted_processes(rows, "rss")], [1, 3, 2])

    def test_mem_and_ram_show_footprint_while_details_keep_rss(self):
        row = asmond.ProcessInfo(123, 0, 1, 250 * 1024, "ollama", memory_bytes=14 * 1024**3, memory_pct=58.3)
        colors = LayoutTests.dashboard_colors()
        for focused in (False, True):
            win = LayoutTests.RecordingWindow(20, 100)
            with mock.patch.object(asmond, "draw_box_hotkey_title"):
                asmond.draw_process_section(win, 0, 0, 20, 100, [row], "mem", 0, None, colors, focused=focused)
            self.assertIn("MEM", win.rendered_row(1))
            self.assertNotIn("RSS", win.rendered_row(1))
            self.assertIn("14.0 GiB", win.rendered_row(2))
            self.assertIn("58.3", win.rendered_row(2))
            self.assertIn("RSS 250.0 MiB", win.rendered_row(17))
        row.memory_bytes = row.memory_pct = None
        win = LayoutTests.RecordingWindow(20, 100)
        with mock.patch.object(asmond, "draw_box_hotkey_title"):
            asmond.draw_process_section(win, 0, 0, 20, 100, [row], "mem", 0, None, colors)
        self.assertEqual(win.rendered_row(2).count("n/a"), 2)

    def test_mem_unit_boundaries_keep_significant_digits_with_all_optional_columns(self):
        values = [None, 0, 999 * 1024, 1000 * 1024**2, 1023 * 1024**2,
                  1024**3, 1000 * 1024**3, 1024**4, 2**64 - 1]
        for gpu in (None, 4.0):
            for power in (None, 1250):
                for value in values:
                    row = asmond.ProcessInfo(123, 0, 1, 100, "fixture", gpu_pct=gpu, cpu_power_mw=power,
                                             memory_bytes=value, memory_pct=None if value is None else 4)
                    win = LayoutTests.RecordingWindow(24, 120)
                    asmond.draw_process_section(win, 0, 0, 20, 100, [row], "mem", 0, None,
                                                LayoutTests.dashboard_colors())
                    start = 24 if gpu is None else 31
                    text = asmond.fmt_bytes_zero(value)
                    expected = text if len(text) <= 10 else "..."
                    with self.subTest(gpu=gpu, power=power, value=value):
                        self.assertEqual(win.rendered_row(2)[start:start + 10].strip(), expected)
                        self.assertIn("fixture", win.rendered_row(2))
                        self.assertTrue(all(x + len(text) <= 100 for _y, x, text in win.entries))

    def test_legacy_rss_sort_loads_as_mem_in_the_same_column(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "settings.json"
            for name in ("rss", "mem"):
                path.write_text(json.dumps({"process_sort": name}))
                self.assertEqual(asmond_settings.load_settings(path, asmond.settings_schema())["process_sort"], "mem")

    def test_ps_start_labels_keep_the_callers_timezone_and_c_locale(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, b"123 0 1 100 /usr/bin/a\n", b""))
        with mock.patch.dict(os.environ, {"TZ": "UTC0", "LC_ALL": "de_DE.UTF-8"}):
            asmond_process.read_processes(run=run)
        environment = run.call_args.kwargs["env"]
        self.assertEqual(environment["TZ"], "UTC0")
        self.assertEqual(environment["LC_ALL"], "C")
        self.assertEqual(environment["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")

    def test_native_start_time_format_is_independent_of_locale_names(self):
        local = time.struct_time((2026, 11, 19, 9, 8, 7, 3, 323, 0))
        with mock.patch.object(asmond_process.time, "localtime", return_value=local):
            self.assertEqual(asmond_process._ps_start_time(123), "Thu Nov 19 09:08:07 2026")

    @native_process_counter_test
    def test_native_footprint_of_this_python_process_is_readable(self):
        if sys.platform != "darwin":
            self.skipTest("macOS libproc only")
        reader = asmond_process._ProcessMemoryReader()
        identity = reader._identity(os.getpid())
        self.assertIsNotNone(identity)
        row = asmond.ProcessInfo(os.getpid(), 0, 0, 0, "python", ppid=os.getppid(), etime="00:01",
                                 start_time=asmond_process._ps_start_time(identity[3]))
        value = reader(row)
        self.assertIs(type(value), int)
        self.assertGreater(value, 0)


class ProcessPowerTests(IsolatedTestCase):
    def sampler(self, frames):
        self.frame = 0
        self.calls = []

        def read(pid):
            self.calls.append(pid)
            if pid == os.getpid():
                return 10, b"s" * 16, frames[self.frame].get("own", 100 + self.frame)
            return frames[self.frame].get(pid)

        return asmond_process.ProcessPowerSampler(read, lambda: frames[self.frame].get("at", self.frame * 2_000_000_000))

    def test_native_v6_layout_and_read_only_call_match_apple_sdk(self):
        c = asmond_process.c
        self.assertEqual(c.sizeof(asmond_process._RusageInfoV6), 464)
        self.assertEqual(asmond_process._RusageInfoV6.ri_energy_nj.offset, 336)
        self.assertEqual(asmond_process._RusageInfoV6.ri_proc_start_abstime.offset, 80)

        def native(pid, flavor, buffer):
            self.assertEqual((pid, flavor), (123, 6))
            usage = c.cast(buffer, c.POINTER(asmond_process._RusageInfoV6)).contents
            usage.ri_proc_start_abstime = 456
            usage.ri_energy_nj = 789
            return 0

        lib = types.SimpleNamespace(proc_pid_rusage=native)
        with mock.patch.object(asmond_process.sys, "platform", "darwin"), mock.patch.object(c, "CDLL", return_value=lib):
            reader = asmond_process._ProcessEnergyReader()
            self.assertEqual(reader(123), (456, bytes(16), 789))
            self.assertIsNone(reader(0))
            self.assertIsNone(reader(2**32 + 123))
        lib.proc_pid_rusage = lambda *_: -1
        self.assertIsNone(reader(123))

    def test_energy_delta_uses_elapsed_time_and_keeps_idle_zero_distinct(self):
        def raw(energy):
            return 20, b"p" * 16, energy
        sampler = self.sampler([{123: raw(1_000_000_000), 124: raw(500), 125: None},
                                {123: raw(3_000_000_000), 124: raw(500), 125: None}])
        rows = [asmond.ProcessInfo(pid, 0, 0, 0, "worker") for pid in (123, 124, 125)]
        sampler.update(rows)
        self.assertTrue(all(p.cpu_power_mw is None for p in rows))
        self.frame = 1
        sampler.update(rows)
        self.assertEqual([p.cpu_power_mw for p in rows], [1000.0, 0.0, None])
        self.assertEqual([p.pid for p in asmond.sorted_processes(rows, "power")], [123, 124, 125])

    def test_unsupported_and_stalled_own_source_never_fabricates_zero_watts(self):
        for own in ((0, 0), (100, 100)):
            with self.subTest(own=own):
                sampler = self.sampler([{"own": own[0], 123: (20, b"p" * 16, 500)},
                                        {"own": own[1], 123: (20, b"p" * 16, 900)}])
                rows = [asmond.ProcessInfo(123, 90, 0, 0, "worker", cpu_power_mw=42)]
                sampler.update(rows)
                self.frame = 1
                sampler.update(rows)
                self.assertIsNone(rows[0].cpu_power_mw)
                self.assertNotIn("power", asmond.process_sort_modes(rows))
                if own[0] == 0:
                    self.assertEqual(self.calls, [os.getpid(), os.getpid()])

    def test_native_failure_leaves_other_process_data_intact(self):
        for error in (OSError("missing API"), AttributeError("missing symbol")):
            with self.subTest(error=type(error).__name__), mock.patch.object(asmond_process, "_ProcessEnergyReader", side_effect=error) as reader:
                sampler = asmond_process.ProcessPowerSampler()
                rows = [asmond.ProcessInfo(123, 12, 3, 4096, "worker")]
                for _ in range(2):
                    self.assertIs(sampler.update(rows), rows)
                    self.assertIsNone(rows[0].cpu_power_mw)
                    self.assertEqual(rows[0].cpu_pct, 12)
                reader.assert_called_once()

    def test_pid_reuse_exec_and_ps_identity_changes_reset_baseline(self):
        changes = ((21, b"p" * 16, 900), (20, b"q" * 16, 900), (20, b"p" * 16, 900))
        for index, changed in enumerate(changes):
            with self.subTest(change=index):
                sampler = self.sampler([{123: (20, b"p" * 16, 500)}, {123: changed}, {123: (*changed[:2], 1100)}])
                row = asmond.ProcessInfo(123, 10, 0, 1, "worker", start_time="old", full_command="/bin/worker")
                sampler.update([row])
                self.frame = 1
                if index == 2:
                    row.start_time = "new"
                sampler.update([row])
                self.assertIsNone(row.cpu_power_mw)
                self.frame = 2
                sampler.update([row])
                self.assertAlmostEqual(row.cpu_power_mw, 0.0001)

    def test_reset_missing_counter_and_counter_decrease_require_new_baseline(self):
        for middle in (None, (20, b"p" * 16, 400), (20, b"p" * 16, 0)):
            with self.subTest(middle=middle):
                sampler = self.sampler([{123: (20, b"p" * 16, 500)}, {123: middle},
                                        {123: (20, b"p" * 16, 600)}, {123: (20, b"p" * 16, 800)}])
                row = asmond.ProcessInfo(123, 10, 0, 1, "worker")
                sampler.update([row])
                self.frame = 1
                sampler.update([row])
                self.assertIsNone(row.cpu_power_mw)
                self.frame = 2
                sampler.update([row])
                if middle is None or middle[2] == 0:
                    self.assertIsNone(row.cpu_power_mw)
                self.frame = 3
                sampler.update([row])
                self.assertAlmostEqual(row.cpu_power_mw, 0.0001)
                sampler.reset()
                sampler.update([row])
                self.assertIsNone(row.cpu_power_mw)

    def test_nonadvancing_clock_does_not_divide_by_a_fake_interval(self):
        sampler = self.sampler([{123: (20, b"p" * 16, 500), "at": 20},
                                {123: (20, b"p" * 16, 900), "at": 20}])
        row = asmond.ProcessInfo(123, 10, 0, 1, "worker")
        sampler.update([row])
        self.frame = 1
        sampler.update([row])
        self.assertIsNone(row.cpu_power_mw)

    def test_process_column_and_sort_navigation_follow_mem(self):
        row = asmond.ProcessInfo(123, 10, 2, 1024, "worker", cpu_power_mw=1250)
        expected = ("pid", "cpu", "ram", "mem", "power", "name")
        self.assertEqual(asmond.process_sort_modes([row]), expected)
        self.assertEqual(asmond.cycle_process_sort([row], "mem", 1), "power")
        self.assertEqual(asmond.cycle_process_sort([row], "power", 1), "name")
        self.assertEqual(asmond.cycle_process_sort([row], "name", -1), "power")
        self.assertEqual(asmond.effective_process_sort([], "power"), "cpu")
        colors = dict.fromkeys(("accent", "muted", "warn", "fg", "bold", "bad", "good", "dim"), 0)
        for gpu in (None, 2.0):
            row.gpu_pct = gpu
            for width in (53 if gpu is None else 60, 100):
                with self.subTest(gpu=gpu, width=width), mock.patch.object(asmond, "draw_box_hotkey_title"):
                    win = LayoutTests.RecordingWindow(8, width)
                    asmond.draw_process_section(win, 0, 0, 8, width, [row], "power", 0, None, colors)
                    headers = win.rendered_row(1)
                    self.assertLess(headers.index("MEM"), headers.index("CPU power"))
                    self.assertLess(headers.index("CPU power"), headers.index("CMD" if width < 100 else "COMMAND"))
                    self.assertIn("1.25 W", win.rendered_row(2))
                    self.assertTrue(all(x + len(text) < width for _, x, text in win.entries))

    def test_intel_ram_power_uses_verified_field_and_never_clock_hold(self):
        root = Path(__file__).parent / "tests" / "fixtures"
        for name, expected in (("intel_macmini_sample.plist", 688.997), ("intel_macbookair_charging_sample.plist", 544.9)):
            with self.subTest(name=name):
                sample = asmond.sample_from_plist(plistlib.loads((root / name).read_bytes()))
                self.assertAlmostEqual(sample.ram_power_mw, expected)
                self.assertEqual(asmond.sample_to_report_dict(sample)["ram_power"], asmond.fmt_power(expected))
        for value in (None, 0, -1, True, float("nan"), float("inf"), "3 GB/s"):
            with self.subTest(value=value):
                sample = asmond.sample_from_plist({"processor": {"package_watts": 5, "dram_watts": value}})
                self.assertIsNone(sample.ram_power_mw)
        for obj in ({"processor": {"cpu_energy": 1000, "dram_energy": 500}},
                    {"processor": {"ram_power": 600, "dram_bandwidth": 500}},
                    {"processor": {"invalid": True, "dram_watts": 0.5}}):
            self.assertIsNone(asmond.sample_from_plist(obj).ram_power_mw)

    def test_ram_row_history_is_independent_and_keeps_reported_total(self):
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=5000, cpu_power_mw=2500,
                                     gpu_power_mw=100, ram_power_mw=650)
        history = asmond.History(4)
        history.add(sample, now=10)
        self.assertEqual(asmond.effective_total_power_mw(sample), 5000)
        self.assertEqual(list(asmond.power_history_for_row(history, "ram")), [650])
        self.assertEqual(asmond.avg_power_window(history, history.ram_power, now=11), 650)
        history.resize(8)
        self.assertEqual(history.ram_power.maxlen, 8)
        sample.ram_power_mw = None
        history.add(sample, now=11)
        self.assertIsNone(sample.ram_power_mw)
        colors = dict.fromkeys(("accent", "muted", "warn", "fg"), 0)
        win = LayoutTests.RecordingWindow()
        with mock.patch.object(asmond, "draw_box"):
            asmond.draw_power_section(win, 0, 0, 7, 90, sample, history, asmond.BatteryStats(), 1, colors)
        rendered = "\n".join(win.rendered_row(i) for i in range(7))
        self.assertIn("RAM", rendered)
        self.assertIn("n/a", next(win.rendered_row(y) for y in range(7) if "RAM" in win.rendered_row(y)))
        history.clear_power()
        self.assertFalse(asmond.power_row_supported(sample, history, "ram"))


class ProcessRunLoopSafetyTests(IsolatedTestCase):
    @staticmethod
    def process_rows(*, gpu: bool = False) -> list[asmond.ProcessInfo]:
        return [
            asmond.ProcessInfo(
                12001, 80.0, 1.0, 4096, "cpu-worker", 2, "01:00",
                "/usr/bin/cpu-worker", "demo", 1.0 if gpu else None,
                "Tue Oct 20 10:00:00 2026",
                memory_bytes=4096 * 1024, memory_pct=1.0,
            ),
            asmond.ProcessInfo(
                12002, 10.0, 2.0, 8192, "gpu-worker", 2, "01:00",
                "/usr/bin/gpu-worker", "demo", 90.0 if gpu else None,
                "Tue Oct 20 10:00:00 2026",
                memory_bytes=8192 * 1024, memory_pct=2.0,
            ),
        ]

    def gpu_update(self, *, include_rows=True):
        rows = self.process_rows(gpu=True)
        return asmond.SideMetricsUpdate(
            processes=rows if include_rows else None,
            process_gpu_pcts={asmond.gpu_process_identity(row): row.gpu_pct for row in rows},
            process_gpu_expires_at=time.monotonic() + 60,
        )

    def run_process_loop(self, frames: list[dict], *, preferred: str = "gpu", with_sample: bool = True, initial: dict | None = None, persist_path: Path | None = None, save_errors: tuple[str | None, ...] = ()) -> dict:
        """Drive the real UI loop with deterministic, separately delivered workers."""
        args = asmond.build_parser().parse_args(["--mock", "--layout", "custom"])
        args.process_sort = preferred
        args.process_panel = "hidden"
        args.charge_panel = "battery"
        args.rounded_borders = True
        args.diagnostics_in_cycle = True
        args.diagnostics_in_focus = True
        args.custom_grid = "columns"
        args.custom_layout = {"cell_1": {"panel": "process", "detail": "detail"}}
        args.custom_layouts = {}
        args.custom_slot = "cell_1"
        args.custom_name = "Work"
        args.custom_profiles = {}
        args.custom_profile = "default"
        if initial:
            vars(args).update(initial)
            if "diagnostics_in_cycle" in initial and "diagnostics_in_focus" not in initial:
                args.diagnostics_in_focus = bool(initial["diagnostics_in_cycle"])
        rendered = []
        saved = []
        save_results = iter(save_errors)
        states = []
        inspected = []
        inspector_palettes = []
        channels = {}
        identities = {process.pid: process for process in self.process_rows(gpu=True)}
        sample = next(asmond.MockStream(100).samples())
        wall_offset = 0.0
        wall_time = time.time
        simulate_gap = any("wall_jump" in frame for frame in frames)
        simulated_time = [frames[0].get("at", time.monotonic())]
        telemetry = []
        charge_observations = []
        side_observations = []
        power_observations = []
        view_observations = []

        class SingleSampleStream:
            def __init__(self, _interval):
                pass

            def samples(self):
                if with_sample:
                    yield sample

            def stop(self):
                pass

        class ScriptedWindow:
            def __init__(self):
                self.index = 0
                self.size = (61, 180)

            def nodelay(self, _value):
                pass

            def timeout(self, _value):
                pass

            def refresh(self):
                pass

            def getmaxyx(self):
                nonlocal wall_offset
                frame = frames[self.index]
                simulated_time[0] = frame.get("at", simulated_time[0])
                if "fresh_identity" in frame:
                    fresh = frame["fresh_identity"]
                    identities[fresh.pid] = fresh
                if "remove_identity" in frame:
                    identities.pop(frame["remove_identity"], None)
                self.size = frame.get("size", self.size)
                wall_offset = frame.get("wall_jump", wall_offset)
                if "sample" in frame:
                    channels["samples"].put(frame["sample"])
                if "update" in frame:
                    channels["side_queue"].put(frame["update"])
                return self.size

            def getch(self):
                key = frames[self.index].get("key", -1)
                self.index += 1
                return key

        class ControlledThread:
            def __init__(self, target=None, args=(), **_kwargs):
                self.target = target
                self.args = args
                self.ident = None

            def start(self):
                self.ident = 1
                # No real worker, privilege escalation or asynchronous races.
                if self.target is asmond.side_metrics_worker:
                    channels["side_queue"] = self.args[0]
                    channels["poll_state"] = self.args[2]
                elif self.target.__name__ == "pump":
                    _, channels["generation"], channels["samples"] = self.args
                    if not simulate_gap or channels["generation"] == 0:
                        self.target(*self.args)

            def is_alive(self):
                return False

            def join(self, **_kwargs):
                pass

        def record_dashboard(*values):
            held = getattr(args, "held_graphs", None)
            view_observations.append({
                "held": held is not None,
                "graph_power": list(asmond.graph_history(args, values[2]).cpu_power),
                "live_power": list(values[2].cpu_power),
                "filter": args.process_filter,
                "pids": [p.pid for p in values[7]],
                "editing": args.process_filter_editor is not None,
                "inline": bool(args.process_filter_editor and args.process_filter_editor.inline),
                "input": args.process_filter_editor.text if args.process_filter_editor else None,
                "io_read": values[6].disk_read_bps, "side_warnings": list(values[21]),
            })
            charge_observations.append((
                values[4].power_mw, values[5].system_power_w, asmond.liquid_warning_text(values[5], values[-1]),
            ))
            current = values[1]
            power_observations.append((current.cpu_power_mw if current else None, list(values[2].power_times)))
            side_observations.append((
                asmond.current_cpu_usage(current) if current is not None else None,
                current.cpu_usage_source if current is not None else None,
                values[3].swap_usage_bytes, len(values[7]), values[2].cpu_usage[-1] if values[2].cpu_usage else None,
            ))
            if simulate_gap:
                latest, history, io, processes = values[1], values[2], values[6], values[7]
                telemetry.append((
                    latest.cpu_power_mw, asmond.avg_power_window(history, history.cpu_power),
                    io.disk_read_bps, len(processes), channels["generation"],
                ))
            rendered.append({
                "sort": values[17], "selected": values[19], "pending": values[20],
                "poll_processes": channels["poll_state"].snapshot()[1],
            })
            states.append(json.loads(json.dumps({
                "tailor": values[25], "menu_selected": values[27],
                "settings_selected": values[24],
                "settings_category": args.menu_navigation.current.key,
                "settings_content": args.menu_navigation.in_content,
                "settings_position": args.menu_navigation.position,
                "help_category": args.help_navigation.current.key,
                "help_content": args.help_navigation.in_content,
                "help_return_menu": args.help_return_menu,
                "help_scroll": args.help_navigation.position,
                "show_ssd": args.show_ssd,
                "help_visible": values[22], "settings_visible": values[23],
                "status": values[10], "settings_save_error": args.settings_save_error,
                "layout": args.layout, "profile": args.custom_profile,
                "name": args.custom_name, "grid": args.custom_grid,
                "show_graph": args.custom_show_graph,
                "slot": args.custom_slot, "panels": args.custom_layout,
                "profiles": args.custom_profiles, "confirm": args.tailor_confirm,
                "charge_panel": values[18], "diagnostic_index": args.diagnostic_index,
                "diagnostic_scroll": args.diagnostic_scroll,
                "cable_port_label": args.cable_port_label,
                "navigation_focus": args.navigation_focus,
                "navigation_targets": args.navigation_targets,
                "rounded_borders": args.rounded_borders, "poll_io": channels["poll_state"].snapshot()[0],
                "poll_revision": channels["poll_state"].snapshot()[3],
                "diagnostics_in_cycle": args.diagnostics_in_cycle,
                "diagnostics_in_focus": args.diagnostics_in_focus,
            })))

        def save_for_test(namespace):
            saved.append(namespace.process_sort)
            error = next(save_results, None)
            if error:
                return error
            if persist_path is not None:
                return asmond_settings.save_settings(persist_path, namespace, asmond.settings_schema())
            return None

        def record_inspector(_win, palette, rows, selected, **_kwargs):
            inspected.append((rows, selected))
            inspector_palettes.append(dict(palette))

        with contextlib.ExitStack() as stack:
            if any("at" in frame for frame in frames):
                stack.enter_context(mock.patch.object(asmond.time, "monotonic", side_effect=lambda: simulated_time[0]))
                stack.enter_context(mock.patch.object(asmond.time, "time", side_effect=lambda: 1700000000 + simulated_time[0]))
            stack.enter_context(forbid_live_readers())
            if simulate_gap:
                stack.enter_context(mock.patch.object(asmond.time, "time", side_effect=lambda: wall_time() + wall_offset))
            stack.enter_context(mock.patch.object(asmond.threading, "Thread", ControlledThread))
            stack.enter_context(mock.patch.object(asmond, "MockStream", SingleSampleStream))
            stack.enter_context(mock.patch.object(asmond, "draw_dashboard", side_effect=record_dashboard))
            stack.enter_context(mock.patch.object(asmond, "draw_process_filter_editor"))
            stack.enter_context(mock.patch.object(
                asmond, "draw_data_sources_overlay",
                side_effect=record_inspector,
            ))
            stack.enter_context(mock.patch.object(asmond, "init_colors", return_value={}))
            stack.enter_context(mock.patch.object(asmond.curses, "curs_set"))
            stack.enter_context(mock.patch.object(asmond.curses, "set_escdelay"))
            stack.enter_context(mock.patch.object(asmond, "is_root_process", return_value=False))
            stack.enter_context(mock.patch.object(asmond, "save_settings", side_effect=save_for_test))
            read_process = stack.enter_context(mock.patch.object(
                asmond, "read_process_for_kill", side_effect=identities.get,
            ))
            kill = stack.enter_context(mock.patch.object(asmond.os, "kill"))
            asmond.run_curses(ScriptedWindow(), args)
        return {"rendered": rendered, "saved": saved, "states": states, "args": args, "inspected": inspected, "inspector_palettes": inspector_palettes, "read": read_process, "kill": kill, "telemetry": telemetry, "charge_observations": charge_observations, "side_observations": side_observations, "power_observations": power_observations, "views": view_observations}

    def test_silent_side_reader_expires_without_clock_gap_and_recovers(self):
        def update(at, cpu, swap, disk):
            return asmond.SideMetricsUpdate(
                memory=asmond.MemoryStats(total_bytes=1024, swap_used_bytes=swap),
                cpu_usage_pct=cpu, cpu_sampled_at=at,
                io_stats=asmond.IoStats(disk_read_bps=disk), io_sampled_at=at,
                processes=self.process_rows(), recovered=["vm", "cpu", "io", "ps"],
                source_times=dict.fromkeys(("vm", "cpu", "io", "ps"), at),
            )
        frames = [{"at": at, "sample": asmond.MetricSample(
            telemetry_source="intel", cpu_power_mw=1000, cpu_usage_pct=15,
            cpu_usage_source="powermetrics", received_at=at,
        )} for at in range(100, 113)]
        frames[0]["update"] = update(100, 80, 50, 123)
        frames[9]["update"] = update(100, 99, 999, 999)  # Completed late; never freshen on receipt.
        frames[10]["update"] = update(110, 35, 60, 400)
        frames[-1]["key"] = ord("q")
        result = self.run_process_loop(frames, initial={"interval": 1, "custom_layout": {
            "cell_1": {"panel": "process", "detail": "detail"},
            "cell_2": {"panel": "ram", "detail": "detail"},
            "cell_3": {"panel": "io", "detail": "normal"},
        }})
        self.assertEqual(result["side_observations"][0][:4], (80, "mach", 50, 2))
        for index in (7, 8, 9):
            self.assertEqual(result["side_observations"][index][:4], (15, "powermetrics", None, 0))
            self.assertIsNone(result["views"][index]["io_read"])
            self.assertTrue({"vm:stale", "cpu:stale", "ps:stale", "io:stale"}.issubset(result["views"][index]["side_warnings"]))
        self.assertEqual(result["side_observations"][10][:4], (35, "mach", 60, 2))
        self.assertEqual(result["views"][10]["io_read"], 400)
        self.assertFalse(result["views"][10]["side_warnings"])
        self.assertFalse(any("clock gap" in state["status"] for state in result["states"]))

    def test_clock_gap_discards_previous_stream_and_side_updates(self) -> None:
        old_update = asmond.SideMetricsUpdate(
            io_stats=asmond.IoStats(disk_read_bps=123.0), processes=self.process_rows(),
        )
        with mock.patch.object(asmond.SSD_TEMPS, "invalidate") as invalidate_storage:
            result = self.run_process_loop([
                {"update": old_update},
                {"wall_jump": 20.0, "update": old_update, "sample": asmond.MetricSample(cpu_power_mw=5000.0)},
                {"sample": asmond.MetricSample(cpu_power_mw=700.0),
                 "update": asmond.SideMetricsUpdate(io_stats=asmond.IoStats(), observation_epoch=1)},
                {"key": ord("q"), "update": asmond.SideMetricsUpdate(
                    io_stats=asmond.IoStats(disk_read_bps=50.0), observation_epoch=1,
                )},
            ])
            invalidate_storage.assert_called_once()
        self.assertIsNotNone(result["telemetry"][0][0])
        self.assertEqual(result["telemetry"][0][2:], (123.0, 2, 0))
        self.assertEqual(result["telemetry"][1:], [
            (None, None, None, 0, 1),
            (700.0, 700.0, None, 0, 1),
            (700.0, 700.0, 50.0, 0, 1),
        ])
        self.assertTrue(result["states"][1]["status"].startswith("clock gap"))

    def test_charge_failure_and_gap_mark_liquid_as_last_reported_until_explicit_clear(self) -> None:
        def reading(state, *, epoch=0, port="USB-C 1"):
            return asmond.SideMetricsUpdate(
                battery=asmond.BatteryStats(power_mw=-40000),
                usb_c=asmond.UsbCStats(system_power_w=27, diagnostics=[
                    asmond_ports.diagnostic_snapshot(port, port, {"LDCM_LiquidDetected": state}),
                ]),
                observation_epoch=epoch, recovered=["ioreg"],
            )

        result = self.run_process_loop([
            {"update": reading(True)},
            {"update": asmond.SideMetricsUpdate(warnings=["ioreg:TimeoutExpired"])},
            {"update": reading(None, port="USB-C 2")},
            {"wall_jump": 25, "update": reading(False)},
            {"update": reading(False, epoch=1), "key": ord("q")},
        ])
        self.assertEqual(result["charge_observations"], [
            (-40000, 27, "LIQUID REPORTED: USB-C 1"),
            (None, None, "LIQUID LAST REPORTED: USB-C 1"),
            (-40000, 27, "LIQUID LAST REPORTED: USB-C 1"),
            (None, None, "LIQUID LAST REPORTED: USB-C 1"),
            (-40000, 27, ""),
        ])

    def test_aged_charge_snapshot_never_appears_as_a_live_reading(self) -> None:
        port = asmond_ports.diagnostic_snapshot("USB-C 1", "USB-C 1", {"LDCM_LiquidDetected": True})
        result = self.run_process_loop([{
            "update": asmond.SideMetricsUpdate(
                battery=asmond.BatteryStats(power_mw=-40000),
                usb_c=asmond.UsbCStats(system_power_w=27, diagnostics=[port],
                                       sampled_at=time.monotonic() - asmond.CHARGE_DATA_MAX_AGE - 1),
            ),
            "key": ord("q"),
        }])
        self.assertEqual(result["charge_observations"], [(None, None, "LIQUID LAST REPORTED: USB-C 1")])

    def test_failed_side_readers_clear_live_values_and_keep_native_cpu_fallback(self) -> None:
        native = asmond.MetricSample(telemetry_source="intel", cpu_usage_pct=24, cpu_usage_source="powermetrics")
        result = self.run_process_loop([
            {"sample": native, "update": asmond.SideMetricsUpdate(
                cpu_usage_pct=80, processes=self.process_rows(), memory=asmond.MemoryStats(swap_used_bytes=50),
            )},
            {"sample": replace(native, cpu_usage_pct=24, cpu_usage_source="powermetrics"),
             "update": asmond.SideMetricsUpdate(warnings=["cpu:OSError", "vm:OSError", "ps:OSError"])},
            {"update": asmond.SideMetricsUpdate(recovered=["cpu", "vm", "ps"], processes=self.process_rows(),
                                               memory=asmond.MemoryStats(swap_used_bytes=0))},
            {"update": asmond.SideMetricsUpdate(cpu_usage_pct=0, recovered=["cpu"]), "key": ord("q")},
        ])
        # A retained native fallback stays live, but a failed Mach read is a
        # history gap rather than another measurement of that fallback.
        self.assertEqual(result["side_observations"], [
            (80, "mach", 50, 2, 80), (24, "powermetrics", None, 0, None),
            (24, "powermetrics", 0, 2, None), (0, "mach", 0, 2, 0),
        ])

    def test_gpu_sort_preference_survives_startup_worker_delay_and_temporary_loss(self) -> None:
        result = self.run_process_loop([
            {"key": ord("t")},
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows())},
            {"update": self.gpu_update(include_rows=False)},
            {"update": asmond.SideMetricsUpdate(process_gpu_pcts={})},
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows())},
            {"update": self.gpu_update(include_rows=False)},
            {"key": ord("q")},
        ])
        self.assertEqual([frame["sort"] for frame in result["rendered"]], ["cpu", "cpu", "gpu", "cpu", "cpu", "gpu", "gpu"])
        self.assertEqual(result["saved"], ["gpu", "gpu"])
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_gpu_observation_never_follows_a_reused_pid(self):
        old = self.process_rows(gpu=True)[1]
        replacement = replace(old, start_time="Tue Oct 20 10:03:00 2026", gpu_pct=None)
        with mock.patch.object(asmond.PROCESS_GPU_PROBE_STATE, "can_probe", return_value=True), \
             mock.patch.object(asmond, "read_processes", side_effect=[[old], [replacement]]), \
             mock.patch.object(asmond, "read_process_gpu_pcts", return_value={old.pid: 90.0}):
            self.assertEqual(asmond.read_identified_process_gpu_pcts(), {})
        with mock.patch.object(asmond.PROCESS_GPU_PROBE_STATE, "can_probe", return_value=True), \
             mock.patch.object(asmond, "read_processes", side_effect=[[old], [old]]), \
             mock.patch.object(asmond, "read_process_gpu_pcts", return_value={old.pid: 90.0}):
            self.assertEqual(asmond.read_identified_process_gpu_pcts(), {asmond.gpu_process_identity(old): 90.0})
        result = self.run_process_loop([
            {"update": self.gpu_update()},
            {"update": asmond.SideMetricsUpdate(processes=[replacement]), "key": ord("q")},
        ])
        self.assertEqual([frame["sort"] for frame in result["rendered"]], ["gpu", "cpu"])
        self.assertIsNone(replacement.gpu_pct)

    def test_power_sort_loss_cancels_pending_term_and_preserves_preference(self):
        rows = self.process_rows()
        rows[0].cpu_power_mw, rows[1].cpu_power_mw = 1000, 2000
        result = self.run_process_loop([
            {"update": asmond.SideMetricsUpdate(processes=rows), "key": ord("k")},
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows())},
            {"key": ord("q")},
        ], preferred="power")
        self.assertEqual(result["rendered"][0]["sort"], "power")
        self.assertEqual(result["rendered"][1]["sort"], "cpu")
        self.assertIsNone(result["rendered"][1]["pending"])
        self.assertEqual(result["saved"], ["power"])
        result["kill"].assert_not_called()

    def test_power_column_too_narrow_blocks_term_but_keeps_polling(self):
        rows = self.process_rows()
        rows[0].cpu_power_mw = 1000
        result = self.run_process_loop([
            {"size": (61, 150), "update": asmond.SideMetricsUpdate(processes=rows), "key": ord("k")},
            {"key": ord("k")},
            {"key": ord("q")},
        ], preferred="power")
        self.assertTrue(all(frame["poll_processes"] for frame in result["rendered"]))
        self.assertTrue(all(frame["pending"] is None for frame in result["rendered"]))
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_effective_sort_change_resets_cursor_and_pending_term(self) -> None:
        result = self.run_process_loop([
            {"update": self.gpu_update(), "key": asmond.curses.KEY_DOWN},
            {"key": ord("k")},
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows(), process_gpu_pcts={}), "key": ord("k")},
            {"key": ord("q")},
        ])
        self.assertEqual(result["rendered"][1]["selected"], 1)
        self.assertEqual(result["rendered"][2], {
            "sort": "cpu", "selected": 0, "pending": None, "poll_processes": True,
        })
        self.assertEqual(result["rendered"][3]["pending"], 12001)
        self.assertEqual(result["read"].call_count, 2)
        self.assertEqual(result["saved"], ["gpu"])
        result["kill"].assert_not_called()

    def test_columns_gpu_table_too_narrow_blocks_term_but_keeps_polling(self) -> None:
        result = self.run_process_loop([
            {"size": (61, 150), "update": self.gpu_update(), "key": ord("k")},
            {"key": ord("k")},
            {"key": ord("q")},
        ])
        self.assertTrue(all(frame["poll_processes"] for frame in result["rendered"]))
        self.assertTrue(all(frame["pending"] is None for frame in result["rendered"]))
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_resize_hidden_process_table_cancels_pending_term_before_return(self) -> None:
        result = self.run_process_loop([
            {"update": self.gpu_update(), "key": ord("k")},
            {"size": (61, 150)},
            {"size": (61, 180), "key": ord("k")},
            {"key": ord("q")},
        ])
        self.assertIsNone(result["rendered"][1]["pending"])
        self.assertIsNone(result["rendered"][2]["pending"])
        self.assertEqual(result["rendered"][3]["pending"], 12002)
        self.assertEqual(result["read"].call_count, 2)
        result["kill"].assert_not_called()

    def test_columns_table_below_cpu_width_disables_polling_and_term(self) -> None:
        result = self.run_process_loop([
            {"size": (61, 90), "update": asmond.SideMetricsUpdate(processes=self.process_rows()), "key": ord("k")},
            {"key": ord("k")},
            {"key": ord("q")},
        ])
        self.assertTrue(all(not frame["poll_processes"] for frame in result["rendered"]))
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_term_targets_same_effective_order_as_rendered_gpu_or_cpu_table(self) -> None:
        for gpu, expected_sort, expected_pid in ((True, "gpu", 12002), (False, "cpu", 12001)):
            with self.subTest(gpu=gpu):
                result = self.run_process_loop([
                    {"update": self.gpu_update() if gpu else asmond.SideMetricsUpdate(processes=self.process_rows()), "key": ord("k")},
                    {"key": ord("k")},
                    {"key": ord("q")},
                ])
                self.assertTrue(all(frame["sort"] == expected_sort for frame in result["rendered"]))
                result["kill"].assert_called_once_with(expected_pid, asmond.signal.SIGTERM)
                self.assertEqual(result["saved"], ["gpu"])

    def test_sort_arrow_starts_from_visible_fallback_column(self) -> None:
        result = self.run_process_loop([
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows()), "key": asmond.curses.KEY_RIGHT},
            {"key": ord("q")},
        ])
        self.assertEqual([frame["sort"] for frame in result["rendered"]], ["cpu", "ram"])
        self.assertEqual(result["saved"], ["ram", "ram"])
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_waiting_dashboard_does_not_allow_invisible_process_term(self) -> None:
        result = self.run_process_loop([
            {"update": self.gpu_update(), "key": ord("k")},
            {"key": ord("k")},
            {"key": ord("q")},
        ], with_sample=False)
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_terminal_too_small_pauses_hidden_workers_and_blocks_term(self) -> None:
        result = self.run_process_loop([
            {"size": (23, 180), "update": self.gpu_update(), "key": ord("k")},
            {"key": ord("k")},
            {"size": (24, 180), "key": ord("q")},
        ], initial={"layout": "full", "process_panel": "left", "show_io": True})
        self.assertEqual([frame["poll_processes"] for frame in result["rendered"]], [False, False, True])
        self.assertEqual([frame["poll_io"] for frame in result["states"]], [False, False, True])
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_modal_overlays_cancel_pending_term_and_block_hidden_actions(self) -> None:
        for toggle in ("?", "m", "T"):
            with self.subTest(toggle=toggle):
                result = self.run_process_loop([
                    {"update": self.gpu_update(), "key": ord("k")},
                    {"key": ord(toggle)},
                    {"key": ord("k")},
                    {"key": ord(toggle)},
                    {"key": ord("k")},
                    {"key": ord("q")},
                ])
                self.assertEqual(result["rendered"][1]["pending"], 12002)
                self.assertIsNone(result["rendered"][2]["pending"])
                self.assertIsNone(result["rendered"][4]["pending"])
                self.assertEqual(result["rendered"][5]["pending"], 12002)
                self.assertEqual(result["read"].call_count, 2)
                result["kill"].assert_not_called()


class CustomProfileTests(IsolatedTestCase):
    @staticmethod
    def profile_args():
        return argparse.Namespace(
            theme="classic", interval=1.0, layout="custom", show_io=False,
            custom_grid="balanced", custom_slot="cell_1", custom_name="Work",
            custom_layout={"cell_1": {"panel": "battery", "detail": "normal"}},
            custom_layouts={"classic": {"upper_left": {"panel": "ram", "detail": "detail"}}},
            custom_profiles={}, custom_profile="default",
        )

    def test_profiles_round_trip_multiple_assignments_on_the_same_grid(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        self.assertTrue(asmond_layout.duplicate_custom_profile(args))
        copy_id = args.custom_profile
        args.custom_name = "Gaming"
        args.custom_layout = asmond.update_custom_slot(args.custom_layout, "cell_1", "load", grid="balanced")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
            raw = json.loads(path.read_text())
            self.assertEqual(raw["custom_layout"]["upper_left"]["panel"], "ram")
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                restored = asmond.build_parser().parse_args(["--mock"])
            self.assertEqual(restored.custom_profile, copy_id)
            self.assertEqual(restored.custom_name, "Gaming")
            self.assertEqual(restored.custom_layout["cell_1"]["panel"], "load")
            asmond_layout.activate_custom_profile(restored, "default")
            self.assertEqual(restored.custom_name, "Work")
            self.assertEqual(restored.custom_grid, "balanced")
            self.assertEqual(restored.custom_layout["cell_1"]["panel"], "battery")
            asmond_layout.activate_custom_profile(restored, copy_id)
            self.assertEqual(restored.custom_layout["cell_1"]["panel"], "load")
            self.assertEqual(restored.custom_layouts["classic"], args.custom_layouts["classic"])

    def test_duplicate_is_deep_independent_and_uses_unique_names_and_bounded_ids(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        self.assertTrue(asmond_layout.duplicate_custom_profile(args))
        args.custom_layout["cell_1"]["panel"] = "cable"
        args.custom_layouts["classic"]["upper_left"]["panel"] = "process"
        original = args.custom_profiles["default"]
        self.assertEqual(original["layouts"]["balanced"]["cell_1"]["panel"], "battery")
        self.assertEqual(original["layouts"]["classic"]["upper_left"]["panel"], "ram")
        asmond_layout.activate_custom_profile(args, "default")
        for _ in range(asmond_layout.MAX_CUSTOM_PROFILES - 2):
            self.assertTrue(asmond_layout.duplicate_custom_profile(args))
        before = json.dumps(vars(args), sort_keys=True)
        self.assertFalse(asmond_layout.duplicate_custom_profile(args))
        self.assertEqual(json.dumps(vars(args), sort_keys=True), before)
        self.assertEqual(len({p["name"].casefold() for p in args.custom_profiles.values()}), asmond_layout.MAX_CUSTOM_PROFILES)

    def test_deleting_profile_preserves_other_assignments_and_protects_the_last(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        self.assertFalse(asmond_layout.delete_custom_profile(args))
        self.assertTrue(asmond_layout.duplicate_custom_profile(args))
        copied = args.custom_profile
        args.custom_layout["cell_1"]["panel"] = "cable"
        args.custom_show_graph = False
        self.assertTrue(asmond_layout.delete_custom_profile(args))
        self.assertNotIn(copied, args.custom_profiles)
        self.assertEqual(args.custom_profile, "default")
        self.assertEqual(args.custom_layout["cell_1"]["panel"], "battery")
        self.assertTrue(args.custom_show_graph)
        before = json.dumps(vars(args), sort_keys=True)
        self.assertFalse(asmond_layout.delete_custom_profile(args))
        self.assertEqual(json.dumps(vars(args), sort_keys=True), before)

    def test_graph_visibility_is_independent_per_profile_and_survives_settings(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        asmond_layout.duplicate_custom_profile(args)
        copied = args.custom_profile
        args.custom_show_graph = False
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                restored = asmond.build_parser().parse_args(["--mock"])
            self.assertFalse(restored.custom_show_graph)
            asmond_layout.activate_custom_profile(restored, "default")
            self.assertTrue(restored.custom_show_graph)
            asmond_layout.activate_custom_profile(restored, copied)
            self.assertFalse(restored.custom_show_graph)

    def test_grids_without_graph_reclaim_space_and_leave_builtin_layouts_unchanged(self):
        for grid in asmond.CUSTOM_GRIDS:
            for height, width in ((24, 72), (40, 100), (61, 181)):
                with self.subTest(grid=grid, height=height, width=width):
                    shown = asmond.dashboard_layout(height, width, "custom", False, "hidden", custom_grid=grid)
                    hidden = asmond.dashboard_layout(height, width, "custom", False, "hidden", custom_grid=grid, custom_show_graph=False)
                    self.assertIsNotNone(shown.panel("power_graph"))
                    self.assertIsNone(hidden.panel("power_graph"))
                    first = hidden.slot(asmond.custom_grid_slot_ids(grid)[0])
                    self.assertEqual(first.rect.y, 2)
                    self.assertGreaterEqual(sum(p.rect.h * p.rect.w for p in hidden.panels), sum(p.rect.h * p.rect.w for p in shown.panels if p.slot != "top"))
                    for placement in hidden.panels:
                        self.assertGreaterEqual(placement.rect.y, 2)
                        self.assertLessEqual(placement.rect.y + placement.rect.h, height - 1)
                        self.assertLessEqual(placement.rect.x + placement.rect.w, width)
        for name in ("full", "compact", "focus"):
            shown = asmond.dashboard_layout(61, 181, name, False, "hidden")
            hidden = asmond.dashboard_layout(61, 181, name, False, "hidden", custom_show_graph=False)
            self.assertEqual(shown, hidden)

    def test_profiles_sanitize_malformed_fields_and_choose_valid_active_profile(self):
        value = {
            "bad/key": {"name": "Invalid"}, "bad": [],
            "reserved": {"name": "FULL"},
            "ok": {"name": " Desk\x1b \n work ", "grid": ["columns"], "layouts": {"classic": {"upper_left": {"panel": "battery"}}}},
            "other": {"name": "Other", "grid": "balanced", "layouts": {"balanced": {"cell_9": {"panel": "ram"}}}},
        }
        clean = asmond_layout.sanitize_custom_profiles(value)
        self.assertEqual(tuple(clean), ("ok", "other"))
        self.assertEqual(clean["ok"]["name"], "Desk work")
        self.assertEqual(clean["ok"]["grid"], "classic")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"custom_profiles": value, "custom_profile": ["invalid"], "custom_slot": "cell_6"}))
            restored = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertEqual(restored["custom_profile"], "ok")
        self.assertEqual(restored["custom_slot"], "upper_left")
        self.assertEqual(restored["custom_layout"]["upper_left"]["panel"], "battery")

    def test_invalid_profile_records_keep_legacy_assignments_for_migration(self):
        legacy = {"upper_left": {"panel": "battery", "detail": "compact"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"custom_layout": legacy, "custom_name": "Old desk", "custom_profiles": {"bad": {"name": "full"}}}))
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                args = asmond.build_parser().parse_args(["--mock"])
            self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
            restored = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertEqual(restored["custom_name"], "Old desk")
        self.assertEqual(restored["custom_profiles"]["default"]["layouts"]["classic"], legacy)

    def test_slot_transfer_resolves_defaults_without_mutating_source_or_other_grids(self):
        layout = {"cell_1": {"panel": "battery", "detail": "compact"}}
        original = json.loads(json.dumps(layout))
        copied = asmond_layout.transfer_custom_slot(layout, "cell_1", "cell_2", "balanced")
        self.assertEqual(copied["cell_2"], layout["cell_1"])
        swapped = asmond_layout.transfer_custom_slot(layout, "cell_1", "cell_2", "balanced", swap=True)
        self.assertEqual(swapped["cell_1"], {"panel": "thermals", "detail": "normal"})
        self.assertEqual(swapped["cell_2"], original["cell_1"])
        self.assertEqual(layout, original)
        self.assertEqual(asmond_layout.transfer_custom_slot(layout, "cell_1", "bad", "balanced"), original)

    @staticmethod
    def keys_for(item):
        return [asmond.curses.KEY_DOWN] * asmond.TAILOR_MENU_ITEMS.index(item)

    def run_keys(self, keys, **kwargs):
        return ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys], **kwargs)

    def test_tailor_opens_directly_and_numbers_select_fields_without_a_grid_submenu(self):
        result = self.run_keys(
            [ord("T"), ord("g"), ord("1"), 27, ord("q")],
            initial={"layout": "full"},
        )
        self.assertTrue(result["states"][1]["tailor"])
        self.assertEqual(result["states"][1]["layout"], "custom")
        self.assertEqual([s["menu_selected"] for s in result["states"][1:4]], [0, 0, asmond.TAILOR_MENU_ITEMS.index("panel")])
        self.assertFalse(result["states"][4]["tailor"])
        result["kill"].assert_not_called()

    def test_numeric_shortcuts_select_only_fields_in_the_active_grid(self):
        result = self.run_keys([ord("T"), ord("4"), ord("7"), 27, ord("q")], initial={"custom_grid": "balanced", "custom_layout": {}})
        self.assertEqual(result["states"][2]["slot"], "cell_4")
        self.assertEqual(result["states"][3]["slot"], "cell_4")
        self.assertEqual(result["states"][2]["menu_selected"], asmond.TAILOR_MENU_ITEMS.index("panel"))

    def test_single_profile_row_explains_how_to_create_another_and_graph_row_toggles(self):
        result = self.run_keys([ord("T"), asmond.curses.KEY_RIGHT, 27, ord("q")])
        self.assertIn("Duplicate profile", result["states"][2]["status"])
        self.assertIn("1/1", asmond.tailor_menu_value_text("profile", result["args"]))
        keys = [ord("T")] + self.keys_for("graph") + [10, 27, ord("q")]
        result = self.run_keys(keys)
        self.assertFalse(result["args"].custom_show_graph)
        self.assertFalse(result["args"].custom_profiles["default"]["show_graph"])

    def test_profile_delete_requires_confirmation_and_keeps_an_existing_profile(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        asmond_layout.duplicate_custom_profile(args)
        for confirm in (False, True):
            with self.subTest(confirm=confirm):
                keys = [ord("T")] + self.keys_for("delete") + [10, 10 if confirm else 27, 27, ord("q")]
                result = self.run_keys(keys, initial=json.loads(json.dumps(vars(args))))
                self.assertEqual(len(result["args"].custom_profiles), 1 if confirm else 2)
                self.assertEqual(result["args"].custom_profile, "default" if confirm else "profile_01")
        result = self.run_keys([ord("T")] + self.keys_for("delete") + [10, 27, ord("q")])
        self.assertEqual(len(result["args"].custom_profiles), 1)

    def test_tailor_arrow_menu_duplicates_renames_and_restores_profiles_after_restart(self):
        keys = [ord("T")] + self.keys_for("duplicate") + [10, asmond.curses.KEY_UP, 10]
        keys += [127] * len("Work copy") + list(map(ord, "Gaming")) + [10]
        keys += [asmond.curses.KEY_UP] * asmond.TAILOR_MENU_ITEMS.index("name")
        keys += [asmond.curses.KEY_LEFT, 27, ord("q")]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            result = self.run_keys(keys, persist_path=path)
            restored = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertEqual(restored["custom_profile"], "default")
        self.assertEqual(restored["custom_name"], "Work")
        self.assertEqual(restored["custom_profiles"]["profile_01"]["name"], "Gaming")
        self.assertEqual(result["args"].custom_layout["cell_1"]["panel"], "process")
        result["kill"].assert_not_called()

    def test_tailor_copy_and_reset_require_confirmation_and_only_touch_current_grid(self):
        before = {"cell_1": {"panel": "battery", "detail": "compact"}}
        classic = {"upper_left": {"panel": "cable", "detail": "normal"}}
        for operation in ("copy", "reset"):
            for confirm in (False, True):
                with self.subTest(operation=operation, confirm=confirm):
                    keys = [ord("T")] + self.keys_for(operation) + [10, 10 if confirm else 27, 27, ord("q")]
                    result = self.run_keys(keys, initial={"custom_grid": "balanced", "custom_layout": before, "custom_layouts": {"classic": classic}})
                    self.assertEqual(result["states"][-3]["confirm"], operation)
                    actual = result["args"].custom_layout
                    if not confirm:
                        self.assertEqual(actual, before)
                    elif operation == "reset":
                        self.assertEqual(actual, {})
                    else:
                        self.assertEqual(actual["cell_2"], before["cell_1"])
                    self.assertEqual(result["args"].custom_layouts["classic"], classic)
                    result["kill"].assert_not_called()

    def test_profile_rename_rejects_duplicate_name_and_escape_cancels_edit(self):
        keys = [ord("T")] + self.keys_for("duplicate") + [10, asmond.curses.KEY_UP, 10]
        keys += [127] * len("Work copy") + list(map(ord, "Work")) + [10]
        keys += [27, 27, ord("q")]
        result = self.run_keys(keys)
        self.assertEqual(result["args"].custom_name, "Work copy")
        self.assertEqual(result["args"].custom_profiles["default"]["name"], "Work")

    def test_tailor_does_not_hide_failed_save_for_panel_edits_or_reset(self):
        for item in ("panel", "reset"):
            with self.subTest(item=item), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "settings.json"
                path.mkdir()
                keys = [ord("T")] + self.keys_for(item)
                keys += [asmond.curses.KEY_RIGHT] if item == "panel" else [10, 10]
                keys += [27, ord("q")]
                result = self.run_keys(keys, persist_path=path)
                self.assertTrue(result["states"][-1]["status"].startswith("settings not saved:"))

    def test_tailor_swap_is_keyboard_accessible_and_preserves_details(self):
        result = self.run_keys(
            [ord("T")] + self.keys_for("swap") + [10, 27, ord("q")],
            initial={"custom_grid": "balanced", "custom_layout": {"cell_1": {"panel": "battery", "detail": "compact"}}},
        )
        self.assertEqual(result["args"].custom_layout["cell_1"]["panel"], "thermals")
        self.assertEqual(result["args"].custom_layout["cell_2"], {"panel": "battery", "detail": "compact"})

    @unittest.skipUnless(os.name == "posix" and os.geteuid() != 0, "isolated settings need an unprivileged POSIX PTY")
    @local_process_test
    def test_real_pty_tailor_profiles_restart_and_inspector_without_extra_shortcuts(self):
        import fcntl
        import pty
        import select
        import struct
        import termios

        root = Path(__file__).parent
        with tempfile.TemporaryDirectory(prefix="asmond-tailor-pty-") as tmp:
            settings_path = Path(tmp) / "settings.json"
            child = None
            master = None
            output = bytearray()

            def drain(seconds=0.05):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    ready, _, _ = select.select([master], [], [], min(0.02, max(0, deadline - time.monotonic())))
                    if ready:
                        try:
                            chunk = os.read(master, 65536)
                        except OSError:
                            break
                        if not chunk:
                            break
                        output.extend(chunk)

            def wait_for(predicate):
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    drain()
                    if predicate():
                        return
                    if child.poll() is not None:
                        break
                self.fail("PTY condition timed out: " + output[-1500:].decode("utf-8", "replace"))

            def settings():
                return json.loads(settings_path.read_text()) if settings_path.exists() else {}

            def send(keys):
                os.write(master, keys)
                drain(0.08)

            def start(*options):
                nonlocal master, child
                master, slave = pty.openpty()
                fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 61, 181, 0, 0))
                env = dict(os.environ, TERM="xterm-256color", LANG="en_US.UTF-8", ASMOND_SETTINGS_DIR=tmp)
                child = subprocess.Popen(
                    [sys.executable, str(root / "asmond.py"), "--mock", "-i", "0.1", *options],
                    stdin=slave, stdout=slave, stderr=slave, cwd=root, env=env,
                )
                os.close(slave)
                wait_for(lambda: b"THERMALS" in output)

            def stop():
                send(b"q")
                deadline = time.monotonic() + 5.0
                while child.poll() is None and time.monotonic() < deadline:
                    drain()
                self.assertEqual(child.poll(), 0, output[-1500:].decode("utf-8", "replace"))
                os.close(master)

            down, up, right, left = b"\x1bOB", b"\x1bOA", b"\x1bOC", b"\x1bOD"
            try:
                start("--layout", "full")
                send(b"T")
                wait_for(lambda: b"TAILOR" in output)
                send(down + right)
                wait_for(lambda: settings().get("custom_grid") == "balanced")
                send(down * (asmond.TAILOR_MENU_ITEMS.index("panel") - asmond.TAILOR_MENU_ITEMS.index("grid")) + right)
                wait_for(lambda: settings().get("custom_layouts", {}).get("balanced", {}).get("cell_1", {}).get("panel") == "thermals")
                send(down * (asmond.TAILOR_MENU_ITEMS.index("duplicate") - asmond.TAILOR_MENU_ITEMS.index("panel")) + b"\r")
                wait_for(lambda: settings().get("custom_profile") == "profile_01")
                send(up + b"\r" + b"\x7f" * len("Default copy") + b"PTY profile\r")
                wait_for(lambda: settings().get("custom_name") == "PTY profile")
                send(up * 2 + right)
                wait_for(lambda: settings().get("custom_layouts", {}).get("balanced", {}).get("cell_1", {}).get("panel") == "load")
                send(up * asmond.TAILOR_MENU_ITEMS.index("panel") + left)
                wait_for(lambda: settings().get("custom_profile") == "default")
                self.assertEqual(settings()["custom_layouts"]["balanced"]["cell_1"]["panel"], "thermals")
                send(down * asmond.TAILOR_MENU_ITEMS.index("graph") + right)
                wait_for(lambda: settings().get("custom_show_graph") is False)
                send(b"2")
                wait_for(lambda: settings().get("custom_slot") == "cell_2")
                send(b"1")
                wait_for(lambda: settings().get("custom_slot") == "cell_1")
                send(b"\x1b")
                send(b"m" + down * 5 + b"\r" + down + b"\r")
                wait_for(lambda: b"DATA SOURCES" in output)
                send(down * 35)
                send(b"\x1b")
                send(b"m")
                stop()
                output.clear()
                start()
                send(b"T" + right)
                wait_for(lambda: settings().get("custom_profile") == "profile_01")
                self.assertEqual(settings()["custom_name"], "PTY profile")
                self.assertEqual(settings()["custom_layouts"]["balanced"]["cell_1"]["panel"], "load")
                self.assertTrue(settings()["custom_show_graph"])
                send(down * asmond.TAILOR_MENU_ITEMS.index("delete") + b"\r\r")
                wait_for(lambda: len(settings().get("custom_profiles", {})) == 1)
                self.assertEqual(settings()["custom_profile"], "default")
                self.assertFalse(settings()["custom_show_graph"])
                self.assertEqual(settings()["custom_layouts"]["balanced"]["cell_1"]["panel"], "thermals")
                send(b"\x1b")
                stop()
                self.assertNotIn(b"Traceback", output)
            finally:
                if child is not None and child.poll() is None:
                    child.terminate()
                    drain(0.2)
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=5)
                if master is not None:
                    with contextlib.suppress(OSError):
                        os.close(master)


class DataSourceInspectorTests(IsolatedTestCase):
    def test_inspector_keeps_zero_values_missing_values_and_derived_sources_distinct(self):
        args = argparse.Namespace(mock=False, inspector_polling=(False, False))
        sample = asmond.MetricSample(
            telemetry_source="apple",
            cpu_power_mw=1000.0, gpu_power_mw=0.0, cpu_usage_pct=12.5,
            cpu_usage_source="mach", temperature_source="AppleSMC + IOHID",
            cpu_temp_avg_c=43.2, raw_keys=321, memory_bandwidth_gbps={"dram": 2.5},
        )
        rows = asmond.data_source_rows(args, sample, asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        fields = {label: (value, source) for label, value, source in rows}
        self.assertEqual(fields["GPU power"][0], "0 mW")
        self.assertEqual(fields["ANE power"][0], "n/a")
        self.assertIn("sum of available", fields["SoC"][1])
        self.assertEqual(fields["CPU avg load"][1], "mach")
        self.assertEqual(fields["Temp readers"][0], "AppleSMC + IOHID")
        self.assertIn("not recorded", fields["CPU temp avg"][1])
        self.assertEqual(fields["Process rows"][0], "n/a")
        self.assertEqual(fields["Disk read"][0], "n/a")
        self.assertEqual(fields["Raw keys"][0], "321")
        self.assertIn("not sensor count", fields["Raw keys"][1])
        self.assertTrue(any(label.startswith("Bandwidth") and "2.50" in value for label, value, _ in rows))
        sample.soc_power_mw = 1500.0
        rows = asmond.data_source_rows(args, sample, asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        self.assertIn("powermetrics", next(source for label, _, source in rows if label == "SoC"))

    def test_inspector_uses_the_sample_platform_independently_of_test_host(self):
        args = argparse.Namespace(mock=False)
        for source, label, other in (("apple", "SoC", "Package"), ("intel", "Package", "SoC")):
            with self.subTest(source=source), mock.patch.object(asmond, "HOST_MACHINE", "x86_64" if source == "apple" else "arm64"):
                rows = asmond.data_source_rows(
                    args, asmond.MetricSample(telemetry_source=source, soc_power_mw=1200),
                    asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [],
                )
                labels = [name for name, _, _ in rows]
                self.assertIn(label, labels)
                self.assertNotIn(other, labels)

    def test_inspector_mock_provenance_never_claims_live_hardware_and_does_not_probe(self):
        args = argparse.Namespace(mock=True)
        with mock.patch.object(asmond.subprocess, "run", side_effect=AssertionError("inspector must not probe")):
            rows = asmond.data_source_rows(
                args, next(asmond.MockStream(100).samples()), asmond.mock_memory_stats(4),
                asmond.mock_battery_stats(4), asmond.mock_usb_c_stats(4),
                asmond.mock_io_stats(4), asmond.mock_processes(4), ("ioreg:TimeoutError",),
            )
        self.assertTrue(rows)
        self.assertTrue(all(source == "mock (generated data)" for _, _, source in rows))

    def test_inspector_empty_snapshot_and_real_zero_process_count_are_distinct(self):
        args = argparse.Namespace(mock=False, inspector_polling=(False, True), inspector_process_received=True)
        rows = asmond.data_source_rows(args, None, asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        self.assertIn(("Main sampler", "awaiting first sample", "powermetrics"), rows)
        self.assertEqual(next(value for label, value, _ in rows if label == "Process rows"), "0")
        args.inspector_polling = (False, False)
        rows = asmond.data_source_rows(args, None, asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        self.assertEqual(next(value for label, value, _ in rows if label == "Process rows"), "n/a")

    def test_inspector_renderer_scrolls_all_rows_and_stays_inside_terminal(self):
        fixtures = LayoutTests()
        rows = [(f"Reading {i}", f"{i}.0 W", "Long source description: " + "x" * 90) for i in range(80)]
        for height, width in ((24, 72), (40, 100), (61, 181)):
            for selected in (0, 35, 79):
                with self.subTest(height=height, width=width, selected=selected):
                    window = fixtures.RecordingWindow(height, width)
                    asmond.draw_data_sources_overlay(window, fixtures.dashboard_colors(), rows, selected)
                    rendered = window.rendered()
                    self.assertIn("DATA SOURCES", rendered)
                    self.assertIn(f"{selected + 1}/80 Reading {selected}", rendered)
                    for y, x, text in window.entries:
                        self.assertGreaterEqual(y, 0)
                        self.assertLess(y, height)
                        self.assertGreaterEqual(x, 0)
                        self.assertLessEqual(x + len(text), width)

    def test_menu_inspector_is_read_only_scrollable_and_esc_returns_to_menu(self):
        keys = settings_keys("sources")
        keys += [asmond.curses.KEY_DOWN, ord("k"), ord("k"), 27, ord("m"), ord("q")]
        result = ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys])
        self.assertEqual([selected for _, selected in result["inspected"]], [0, 1, 1, 1])
        result["read"].assert_not_called()
        result["kill"].assert_not_called()
        # Opening/scrolling the inspector does not persist or mutate settings.
        self.assertEqual(result["saved"], ["gpu"])


def settings_keys(item, action=10):
    """Open settings through its real category and row navigation."""
    for number, category in enumerate(asmond.menu_categories()):
        if item in category.items:
            return ([ord("m"), asmond.curses.KEY_HOME]
                    + [asmond.curses.KEY_DOWN] * number + [10, asmond.curses.KEY_HOME]
                    + [asmond.curses.KEY_DOWN] * category.items.index(item) + [action])
    raise ValueError(item)


class CategorizedOverlayTests(IsolatedTestCase):
    def run_keys(self, keys, **kwargs):
        return ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys], **kwargs)

    def test_categories_cover_every_setting_once_and_hide_root_only_action(self):
        normal = [item for category in asmond.menu_categories() for item in category.items]
        root = [item for category in asmond.menu_categories(root=True) for item in category.items]
        self.assertEqual(len(root), len(set(root)))
        self.assertEqual(set(root), {row[0] for row in asmond.MENU_ITEMS})
        self.assertEqual(set(root) - set(normal), {"allow_root_kill"})
        self.assertEqual(asmond.menu_categories()[0].items[-2:], ("show_ssd", "tailor"))
        help_ids = [item for category in asmond.HELP_CATEGORIES for item in category.items]
        self.assertEqual(len(help_ids), len(set(help_ids)))
        self.assertEqual(set(help_ids), set(asmond.HELP_ITEMS))

    def test_category_and_item_navigation_wrap_and_remember_independent_positions(self):
        nav = asmond.CategoryNavigation(asmond.menu_categories())
        nav.move(-1)
        self.assertEqual(nav.current.key, "system")
        nav.move(1)
        self.assertEqual(nav.current.key, "appearance")
        nav.in_content = True
        nav.move(-1)
        self.assertEqual(nav.item_id, "tailor")
        nav.move(1)
        self.assertEqual(nav.item_id, "theme")
        nav.select_item("show_ssd")
        self.assertTrue(nav.back())
        self.assertFalse(nav.back())
        nav.move(1)
        nav.in_content = True
        nav.move(2)
        nav.back()
        nav.move(-1)
        self.assertEqual(nav.item_id, "show_ssd")
        # Resizing a help topic may reduce its scroll range. Move from the
        # displayed, clamped offset instead of applying modulo to stale state.
        nav.in_content = True
        nav.positions[nav.current.key] = 999
        nav.move(1, content_count=2)
        self.assertEqual(nav.position, 0)
        nav.move(-1, content_count=2)
        self.assertEqual(nav.position, 1)
        with self.assertRaises(ValueError):
            nav.select_item("absent")

    def test_enter_opens_category_without_changing_theme_and_escape_steps_back(self):
        result = self.run_keys([ord("m"), 10, 27, ord("q"), ord("q")])
        self.assertEqual([row["settings_content"] for row in result["states"]], [False, False, True, False, False])
        self.assertEqual([row["settings_visible"] for row in result["states"]], [False, True, True, True, False])
        self.assertEqual(result["saved"], ["gpu"])
        result["kill"].assert_not_called()

    def test_keyboard_category_and_row_wrap_and_session_memory(self):
        result = self.run_keys([ord("m"), asmond.curses.KEY_UP, asmond.curses.KEY_DOWN, 10,
                                asmond.curses.KEY_UP, asmond.curses.KEY_DOWN, ord("m"), ord("q")])
        states = result["states"]
        self.assertEqual([row["settings_category"] for row in states[1:4]], ["appearance", "system", "appearance"])
        self.assertEqual([row["settings_position"] for row in states[4:7]], [0, 4, 0])
        keys = settings_keys("show_ssd", -1) + [27, asmond.curses.KEY_DOWN, 10, asmond.curses.KEY_DOWN,
                9, asmond.curses.KEY_UP, 10, ord("m"), ord("m"), 10, ord("m"), ord("q")]
        result = self.run_keys(keys)
        self.assertEqual(result["args"].menu_navigation.current.key, "appearance")
        self.assertEqual(result["args"].menu_navigation.item_id, "show_ssd")
        self.assertEqual(result["saved"], ["gpu"])

    def test_help_consumes_dashboard_shortcuts_in_both_panes(self):
        for enter in ([], [10]):
            with self.subTest(enter=enter):
                blocked = list(b"tTvVhHrRdDbBpPkKSCGAuscganoi+-=")
                keys = [ord("?")] + enter + blocked + [ord("?"), ord("q")]
                result = self.run_keys(keys)
                self.assertEqual(result["saved"], ["gpu"])
                self.assertEqual(result["args"].layout, "custom")
                self.assertTrue(all(row["charge_panel"] == "battery" and not row["tailor"] for row in result["states"]))
                self.assertFalse(any(row["held"] for row in result["views"]))
                result["read"].assert_not_called()
                result["kill"].assert_not_called()

    def test_help_scroll_wrap_resize_and_close_do_not_mutate_settings(self):
        keys = [ord("?"), asmond.curses.KEY_DOWN, 10, asmond.curses.KEY_END,
                asmond.curses.KEY_DOWN, asmond.curses.KEY_UP, 27, 27, ord("q")]
        frames = [{"key": key, "size": (24, 72)} for key in keys]
        frames[5]["size"] = (61, 180)
        result = ProcessRunLoopSafetyTests().run_process_loop(frames)
        states = result["states"]
        self.assertEqual(states[2]["help_category"], "graphs")
        self.assertGreater(states[4]["help_scroll"], 0)
        self.assertEqual(states[5]["help_scroll"], 0)
        self.assertTrue(states[7]["help_visible"])
        self.assertFalse(states[7]["help_content"])
        self.assertFalse(states[8]["help_visible"])
        self.assertEqual(result["saved"], ["gpu"])

    def test_all_help_lines_are_reachable_in_wide_and_narrow_terminals(self):
        colors = LayoutTests.dashboard_colors()
        for height, width in ((12, 72), (24, 72), (24, 100), (61, 180)):
            for category in range(len(asmond.HELP_CATEGORIES)):
                with self.subTest(size=(height, width), category=category):
                    nav = asmond.CategoryNavigation(asmond.HELP_CATEGORIES, category=category, in_content=True)
                    _frame, _side, content = asmond.overlay_geometry(height, width, nav, help_page=True)
                    lines = asmond.help_lines(nav, content.w, True)
                    seen = set()
                    for offset in range(asmond.help_scroll_count(height, width, nav, True)):
                        nav.positions[nav.current.key] = offset
                        window = LayoutTests.RecordingWindow(height, width)
                        asmond.draw_help_overlay(window, colors, nav)
                        for row in range(content.h):
                            line = window.rendered_row(content.y + row)[content.x:content.x + content.w].rstrip()
                            seen.add(line)
                    self.assertTrue({line.rstrip() for line, _heading in lines} <= seen)
                    self.assertEqual(nav.position, max(0, len(lines) - content.h))

    def test_overlay_geometry_and_drawing_fit_without_changing_navigation(self):
        colors = LayoutTests.dashboard_colors()
        args = LayoutTests.dashboard_args()
        for height, width in ((1, 1), (8, 24), (12, 40), (24, 72), (24, 96), (61, 181)):
            for help_page, categories in ((False, asmond.menu_categories()), (True, asmond.HELP_CATEGORIES)):
                for category in range(len(categories)):
                    for content in (False, True):
                        with self.subTest(size=(height, width), category=category, help=help_page, content=content):
                            nav = asmond.CategoryNavigation(categories, category=category, in_content=content)
                            window = LayoutTests.RecordingWindow(height, width)
                            if help_page:
                                asmond.draw_help_overlay(window, colors, nav)
                            else:
                                args.menu_navigation = nav
                                asmond.draw_menu_overlay(window, colors, args, 0, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery")
                            for y, x, text in window.entries:
                                self.assertTrue(0 <= y < height and 0 <= x < width, (y, x, text))
                                self.assertLessEqual(x + sum(cells for _group, cells in asmond.terminal_cell_groups(text)), width)
                            self.assertEqual(nav.positions, {})

    def test_hidden_tiny_menu_cannot_change_unseen_settings(self):
        keys = settings_keys("show_ssd", -1) + [asmond.curses.KEY_RIGHT, 10, ord("m"), ord("q")]
        frames = [{"key": key} for key in keys]
        for frame in frames[-4:]:
            frame["size"] = (8, 24)
        result = ProcessRunLoopSafetyTests().run_process_loop(frames)
        self.assertTrue(result["args"].show_ssd)
        self.assertEqual(result["saved"], ["gpu"])

    def test_tailor_menu_entry_returns_to_settings_and_direct_T_stays_direct(self):
        keys = settings_keys("tailor") + [27, ord("q"), ord("q")]
        result = self.run_keys(keys)
        self.assertTrue(result["states"][-3]["tailor"])
        self.assertTrue(result["states"][-2]["settings_visible"])
        self.assertEqual(result["args"].menu_navigation.item_id, "tailor")
        direct = self.run_keys([ord("T"), 27, ord("q")])
        self.assertFalse(direct["states"][-1]["settings_visible"])
        # Closing Tailor during confirmation must also retain the return path.
        keys = settings_keys("tailor") + [asmond.curses.KEY_DOWN] * asmond.TAILOR_MENU_ITEMS.index("reset")
        keys += [10, ord("q"), ord("q"), ord("q")]
        confirmed = self.run_keys(keys)
        self.assertTrue(confirmed["states"][-2]["settings_visible"])
        self.assertFalse(confirmed["args"].tailor_confirm)

    def test_ssd_toggle_defaults_to_on_validates_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                self.assertTrue(asmond.build_parser().parse_args(["--mock"]).show_ssd)
                for invalid in (None, 0, 1, "false", [], {}):
                    path.write_text(json.dumps({"show_ssd": invalid}))
                    self.assertTrue(asmond.build_parser().parse_args(["--mock"]).show_ssd)
                for enabled in (False, True):
                    keys = settings_keys("show_ssd") + [ord("m"), ord("q")]
                    result = self.run_keys(keys, persist_path=path, initial={"show_ssd": not enabled})
                    self.assertIs(result["args"].show_ssd, enabled)
                    self.assertIs(asmond.build_parser().parse_args(["--mock"]).show_ssd, enabled)
                    saved = json.loads(path.read_text())
                    self.assertNotIn("menu_navigation", saved)
                    self.assertNotIn("help_navigation", saved)


class ContextualMenuTests(IsolatedTestCase):
    def run_keys(self, keys, **kwargs):
        return ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys], **kwargs)

    def test_every_setting_links_to_a_visible_help_article_at_each_supported_width(self):
        self.assertEqual(set(asmond.MENU_HELP_ITEMS), {item for item, _label, _note in asmond.MENU_ITEMS})
        colors = LayoutTests.dashboard_colors()
        for item, target in asmond.MENU_HELP_ITEMS.items():
            for height, width in ((12, 40), (24, 72), (24, 100), (61, 180)):
                with self.subTest(item=item, size=(height, width)):
                    navigation = asmond.menu_help_navigation(item, height, width, True)
                    self.assertIn(target, navigation.current.items)
                    self.assertTrue(navigation.in_content)
                    window = LayoutTests.RecordingWindow(height, width)
                    asmond.draw_help_overlay(window, colors, navigation, return_to_menu=True)
                    _frame, _side, content = asmond.overlay_geometry(height, width, navigation, help_page=True)
                    visible = [window.rendered_row(content.y + row)[content.x:content.x + content.w].rstrip()
                               for row in range(content.h)]
                    title = asmond.help_entry_lines(target, content.w, True)[0][0]
                    self.assertEqual(title, visible[0])
                    self.assertIn("settings", window.rendered())

    def test_context_help_restores_exact_setting_and_pane_for_every_close_key(self):
        fields = ("settings_category", "settings_position", "settings_content", "settings_selected")
        for item in ("show_ssd", "graph_history_minutes", "process_filter", "revoke_sudo_on_exit"):
            for in_content in (False, True):
                for close in (27, ord("?"), ord("q"), ord("Q"), ord("m")):
                    with self.subTest(item=item, content=in_content, close=close):
                        opening = settings_keys(item, -1) + ([] if in_content else [27])
                        keys = opening + [ord("?"), 9, asmond.curses.KEY_DOWN, 10, close, ord("m"), ord("q")]
                        result = self.run_keys(keys)
                        before, returned = result["states"][len(opening)], result["states"][-2]
                        self.assertEqual(tuple(before[key] for key in fields), tuple(returned[key] for key in fields))
                        self.assertTrue(returned["settings_visible"])
                        self.assertFalse(returned["help_visible"])
                        self.assertFalse(returned["help_return_menu"])
                        self.assertTrue(result["states"][-3]["help_return_menu"])
                        self.assertEqual(result["saved"], ["gpu"])
                        result["read"].assert_not_called()
                        result["kill"].assert_not_called()

    def test_context_help_keeps_dashboard_actions_blocked_and_survives_resize(self):
        keys = settings_keys("upper_power", -1) + [ord("?")] + list(b"tTvVhHkKpPbBuUnN+-")
        keys += [27, ord("m"), ord("q")]
        frames = [{"key": key} for key in keys]
        for frame in frames[-8:-5]:
            frame["size"] = (24, 72)
        frames[-5]["size"] = (61, 180)
        result = ProcessRunLoopSafetyTests().run_process_loop(frames)
        self.assertEqual(result["saved"], ["gpu"])
        self.assertTrue(result["states"][-2]["settings_content"])
        self.assertEqual(result["args"].menu_navigation.item_id, "upper_power")
        self.assertTrue(all(not state["tailor"] and state["charge_panel"] == "battery" for state in result["states"]))
        self.assertFalse(any(view["held"] for view in result["views"]))
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_ordinary_help_still_closes_to_dashboard_after_context_help(self):
        keys = settings_keys("show_ssd", -1) + [ord("?"), 27, ord("m"), ord("?"), ord("?"), ord("q")]
        result = self.run_keys(keys)
        self.assertTrue(result["states"][-2]["help_visible"])
        self.assertFalse(result["states"][-2]["help_return_menu"])
        self.assertFalse(result["states"][-1]["settings_visible"])
        self.assertFalse(result["states"][-1]["help_visible"])

    def test_display_labels_are_clear_while_saved_identifiers_remain_compatible(self):
        labels = {item: label for item, label, _note in asmond.MENU_ITEMS}
        self.assertEqual(labels["process_panel"], "Process panel")
        self.assertEqual(labels["process_sort"], "Process sort")
        self.assertEqual(labels["process_filter"], "Process filter")
        args = LayoutTests.dashboard_args()
        args.graph_view = "charging"
        values = (args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery")
        self.assertEqual(asmond.menu_value_text("load_view", *values), "Small rows")
        self.assertEqual(asmond.menu_value_text("graph_view", *values), "Charging history")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            args.load_view, args.graph_view = "graph", "power"
            args.help_return_menu = True
            self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
            saved = json.loads(path.read_text())
            self.assertEqual(saved["load_view"], "graph")
            self.assertEqual(saved["graph_view"], "power")
            self.assertNotIn("help_return_menu", saved)

    def test_visibility_hints_agree_with_actual_ssd_rendering_at_row_and_width_limits(self):
        args = LayoutTests.dashboard_args()
        args.show_ssd = True
        for core_count in (0, 2, 10, 24):
            for height in (18, 20, 21, 24, 35, 60):
                for width in (50, 54, 55, 80):
                    with self.subTest(cores=core_count, size=(height, width)):
                        sample = asmond.MetricSample(cores=[asmond.CoreMetric(str(i), 20) for i in range(core_count)],
                            ssd=asmond.SSDStats(model="Fixture", temperature_c=25, sampled_at=100))
                        placement = asmond.PanelPlacement("load", asmond.Rect(3, 2, height, width), "normal", "lower_left")
                        layout = asmond.DashboardLayout(panels=(placement,), left_io_panel=True)
                        window = LayoutTests.RecordingWindow()
                        with mock.patch.object(asmond.time, "monotonic", return_value=100):
                            asmond.draw_load_panel(window, placement, sample, asmond.History(10), LayoutTests.dashboard_colors(),
                                "rows", True, asmond.IoStats(), "disk_read", "net_in")
                            note = asmond.menu_setting_note("show_ssd", args, "rows", layout, sample)
                        self.assertEqual(note.startswith("Visible"), "SSD · Fixture" in window.rendered(), note)
                        if not note.startswith("Visible"):
                            self.assertIn("more space", note)

    def test_visibility_reasons_distinguish_layout_view_io_space_and_missing_data(self):
        args = LayoutTests.dashboard_args()
        args.show_ssd = True
        placement = asmond.PanelPlacement("load", asmond.Rect(2, 0, 35, 110), "normal", "lower_left")
        layout = asmond.DashboardLayout(panels=(placement,), left_io_panel=True)
        sample = asmond.MetricSample(ssd=asmond.SSDStats(sampled_at=100))
        def note(name, view="rows", frame=layout, data=sample):
            return asmond.menu_setting_note(name, args, view, frame, data)
        self.assertIn("first sample", note("show_ssd", data=None))
        self.assertIn("no CPU/GPU", note("show_ssd", frame=asmond.DashboardLayout()))
        self.assertIn("Small rows", note("show_ssd", "graph"))
        args.show_io = False
        self.assertIn("Disk/Net is off", note("show_ssd"))
        args.show_io = True
        self.assertIn("combined", note("show_ssd", frame=asmond.DashboardLayout(panels=(placement,))))
        with mock.patch.object(asmond.time, "monotonic", return_value=131):
            self.assertIn("fresh internal SSD data", note("show_ssd"))
        args.show_ssd = False
        self.assertIn("Summary off", note("show_ssd"))
        args.layout = "custom"
        self.assertIn("Tailor", note("process_panel"))
        self.assertIn("Tailor", note("show_io"))
        args.layout = "focus"
        self.assertIn("Full", note("process_panel"))
        self.assertIn("Full", note("show_io"))
        self.assertIn("no Power graph", note("upper_power"))
        args.graph_view = "charging"
        graph = asmond.DashboardLayout(panels=(asmond.PanelPlacement("power_graph", asmond.Rect(2, 0, 10, 100), "detail"),))
        self.assertIn("Charging history", note("upper_power", frame=graph))
        self.assertEqual(note("theme"), "")

    def test_visibility_uses_held_core_geometry_but_fresh_live_ssd_data(self):
        args = LayoutTests.dashboard_args()
        args.show_ssd = True
        held_sample = asmond.MetricSample(cores=[asmond.CoreMetric(str(i), 20) for i in range(32)])
        args.held_graphs = asmond.HeldGraphs(asmond.History(10), held_sample, asmond.IoStats(), 50)
        live = asmond.MetricSample(cores=[asmond.CoreMetric("C0", 10)], ssd=asmond.SSDStats(model="Fixture", sampled_at=100))
        placement = asmond.PanelPlacement("load", asmond.Rect(0, 0, 35, 100), "normal", "lower_left")
        layout = asmond.DashboardLayout(panels=(placement,), left_io_panel=True)
        window = LayoutTests.RecordingWindow()
        with mock.patch.object(asmond.time, "monotonic", return_value=100):
            asmond.draw_load_panel(window, placement, live, args.held_graphs.history, LayoutTests.dashboard_colors(),
                "rows", True, asmond.IoStats(), "disk_read", "net_in", held=args.held_graphs)
            note = asmond.menu_setting_note("show_ssd", args, "rows", layout, live)
        self.assertNotIn("SSD ·", window.rendered())
        self.assertIn("more space", note)

    def test_large_average_hint_tracks_the_actual_small_row_fallback(self):
        args = LayoutTests.dashboard_args()
        sample = asmond.MetricSample(cores=[asmond.CoreMetric("C0", 10)])
        for height in (5, 6, 8, 24):
            placement = asmond.PanelPlacement("load", asmond.Rect(0, 0, height, 100), "normal", "lower_left")
            layout = asmond.DashboardLayout(panels=(placement,), left_io_panel=True)
            window = LayoutTests.RecordingWindow()
            with mock.patch.object(asmond, "draw_avg_load_graph") as graph:
                asmond.draw_load_panel(window, placement, sample, asmond.History(10), LayoutTests.dashboard_colors(),
                    "graph", True, asmond.IoStats(), "disk_read", "net_in")
            note = asmond.menu_setting_note("load_view", args, "graph", layout, sample)
            self.assertEqual("showing Small rows" in note, not graph.called)

    def test_menu_draws_current_visibility_reason_and_help_affordance(self):
        args = LayoutTests.dashboard_args()
        args.show_ssd = True
        args.menu_navigation = asmond.CategoryNavigation(asmond.menu_categories())
        args.menu_navigation.select_item("show_ssd")
        sample = asmond.MetricSample()
        for height, width in ((24, 72), (61, 180)):
            window = LayoutTests.RecordingWindow(height, width)
            asmond.draw_menu_overlay(window, LayoutTests.dashboard_colors(), args, 0, "soc", "cpu", "disk_read", "net_in",
                "graph", "hidden", "cpu", "battery", sample,
                layout=asmond.DashboardLayout(panels=(asmond.PanelPlacement("load", asmond.Rect(2, 0, 35, 110), "normal", "lower_left"),), left_io_panel=True))
            self.assertIn("Hidden: choose Small rows", window.rendered())
            self.assertIn("? help", window.rendered())


class GlobalUiReviewTests(IsolatedTestCase):
    def test_tailor_profile_names_accept_printable_utf8_without_shortcut_actions(self):
        for name in ("Büro", "机房", "Müller – GPU"):
            with self.subTest(name=name):
                keys = [ord("T")] + [asmond.curses.KEY_DOWN] * asmond.TAILOR_MENU_ITEMS.index("name")
                keys += [10] + [127] * 4 + list(name.encode("utf-8")) + [10, 27, ord("q")]
                result = ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys])
                self.assertEqual(result["args"].custom_name, name)
                result["read"].assert_not_called()
                result["kill"].assert_not_called()

    def test_inspector_and_tailor_share_theme_selection_and_a_noncolor_marker(self):
        colors = dict(LayoutTests.dashboard_colors(), selection=256, warn=512, good=768, accent=1024)
        selection = 256 | asmond.curses.A_BOLD
        window = LayoutTests.RecordingWindow(61, 180)
        with mock.patch.object(asmond, "safe_addstr", wraps=asmond.safe_addstr) as draw:
            asmond.draw_data_sources_overlay(window, colors, [("Fixture reading", "42", "Fixture source")], 0)
        selected = [call for call in draw.call_args_list if "Fixture reading" in str(call.args[3]) and call.args[-1] == selection]
        self.assertTrue(selected)
        self.assertTrue(any(call.args[3] == ">" and call.args[-1] == selection for call in draw.call_args_list))
        args = LayoutTests.dashboard_args("custom")
        layout = asmond.dashboard_layout(61, 180, "custom", True, "hidden")
        window = LayoutTests.RecordingWindow(61, 180)
        with mock.patch.object(asmond, "safe_addstr", wraps=asmond.safe_addstr) as draw:
            asmond.draw_tailor_overlay(window, layout, colors, args, True, 0, "", False)
        self.assertTrue(any(str(call.args[3]).startswith("> Profile") and call.args[-1] == selection for call in draw.call_args_list))

    def test_dashboard_escape_cancels_pending_term_and_keeps_the_app_open(self):
        harness = ProcessRunLoopSafetyTests()
        result = harness.run_process_loop([
            {"update": harness.gpu_update(), "key": ord("k")},
            {"key": 27}, {"key": ord("q")},
        ])
        self.assertEqual(len(result["rendered"]), 3)
        self.assertIsNotNone(result["rendered"][1]["pending"])
        self.assertIsNone(result["rendered"][2]["pending"])
        result["kill"].assert_not_called()

    def test_utf8_name_input_has_a_limit_cancels_cleanly_and_keeps_shortcuts_literal(self):
        start = [ord("T")] + [asmond.curses.KEY_DOWN] * asmond.TAILOR_MENU_ITEMS.index("name") + [10] + [127] * 4
        # All these shortcut letters remain part of the name, including q/k/T.
        text = "Büro qkTm" + "ä" * 40
        keys = start + list(text.encode("utf-8")) + [10, 27, ord("q")]
        result = ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys])
        self.assertEqual(result["args"].custom_name, text[:32])
        result["kill"].assert_not_called()
        keys = start + list("机".encode("utf-8")) + [27, 10] + [127] * 4 + list("Büro".encode()) + [10, 27, ord("q")]
        result = ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys])
        self.assertEqual(result["args"].custom_name, "Büro")
        result["kill"].assert_not_called()

    def test_profile_names_need_a_visible_character_and_keep_valid_accents(self):
        for name in ("\u0301", " \u0301", "\ufe0f"):
            self.assertIsNotNone(asmond.custom_name_error(name))
        for name in ("Büro", "机房", "e\u0301", "❤\ufe0f"):
            self.assertIsNone(asmond.custom_name_error(name))

    def test_text_inputs_keep_the_cursor_within_the_terminal_cell_budget(self):
        window = LayoutTests.RecordingWindow(12, 72)
        for width in (0, 1, 5, 16):
            value = "Büro机房e\u0301"
            tail = asmond.terminal_text_tail(window, value, width)
            self.assertLessEqual(sum(cells for _group, cells in asmond.terminal_cell_groups(tail)), width)
            if tail:
                self.assertTrue(value.endswith(tail))
        editor = asmond.ProcessFilterEditor("a" * 60 + "结束")
        with mock.patch.object(asmond, "safe_addstr", wraps=asmond.safe_addstr) as draw:
            asmond.draw_process_filter_editor(window, editor, LayoutTests.dashboard_colors())
        value_lines = [call.args[3] for call in draw.call_args_list if call.args[3].endswith("▏")]
        self.assertTrue(value_lines)
        self.assertTrue(value_lines[-1].endswith("结束▏"))
        window.encoding = "ascii"
        self.assertTrue(asmond.terminal_text_tail(window, "Büro机", 5).isascii())

    def test_process_power_never_turns_an_overwide_number_into_a_smaller_suffix(self):
        process = ProcessRunLoopSafetyTests.process_rows()[0]
        process.cpu_power_mw = 10**30
        window = LayoutTests.RecordingWindow(20, 120)
        with mock.patch.object(asmond, "safe_addstr", wraps=asmond.safe_addstr) as draw:
            asmond.draw_process_section(window, 0, 0, 20, 120, [process], "cpu", 0, None, LayoutTests.dashboard_colors())
        # Numerical power cell (row 2, column 35) must signal truncation.
        values = [call.args[3].strip() for call in draw.call_args_list if call.args[1:3] == (2, 35)]
        self.assertEqual(values, ["..."])


class MenuNavigationTests(IsolatedTestCase):
    def test_selection_wraps_both_ends_and_handles_empty_and_single_row_lists(self):
        for count in (0, 1, 2, 17):
            with self.subTest(count=count):
                self.assertEqual(asmond.cycle_index(0, -1, count), max(0, count - 1))
                self.assertEqual(asmond.cycle_index(max(0, count - 1), 1, count), 0)

    def test_settings_menu_and_tailor_wrap_in_both_directions(self):
        for toggle, field, count in (
            ("T", "menu_selected", len(asmond.TAILOR_MENU_ITEMS)),
        ):
            with self.subTest(toggle=toggle):
                keys = [ord(toggle), asmond.curses.KEY_UP, asmond.curses.KEY_DOWN]
                keys += [asmond.curses.KEY_DOWN] * count + [asmond.curses.KEY_UP, 27, ord("q")]
                result = ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys])
                selected = [state[field] for state in result["states"]]
                self.assertEqual(selected[1:4], [0, count - 1, 0])
                self.assertEqual(selected[-4:-2], [count - 1, 0])
                self.assertEqual(selected[-2], count - 1)
                result["read"].assert_not_called()
                result["kill"].assert_not_called()

    def test_inspector_wraps_at_current_last_row_without_changing_settings(self):
        keys = settings_keys("sources")
        keys += [asmond.curses.KEY_UP, asmond.curses.KEY_DOWN, 27, ord("m"), ord("q")]
        result = ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys])
        selected = [index for _, index in result["inspected"]]
        last = len(result["inspected"][0][0]) - 1
        self.assertEqual(selected, [0, last, 0])
        self.assertEqual(result["saved"], ["gpu"])
        result["kill"].assert_not_called()

    def test_process_list_wraps_and_discards_pending_term(self):
        harness = ProcessRunLoopSafetyTests()
        result = harness.run_process_loop([
            {"update": asmond.SideMetricsUpdate(processes=harness.process_rows(gpu=True)), "key": ord("k")},
            {"key": asmond.curses.KEY_UP},
            {"key": asmond.curses.KEY_DOWN},
            {"key": asmond.curses.KEY_DOWN},
            {"key": asmond.curses.KEY_DOWN},
            {"key": ord("q")},
        ])
        self.assertEqual([row["selected"] for row in result["rendered"]], [0, 0, 1, 0, 1, 0])
        self.assertIsNotNone(result["rendered"][1]["pending"])
        self.assertTrue(all(row["pending"] is None for row in result["rendered"][2:]))
        result["kill"].assert_not_called()


class ReleaseUiTests(IsolatedTestCase):
    def test_balanced_small_ram_explains_missing_content_and_warns_in_tailor(self) -> None:
        fixtures = LayoutTests()
        args = fixtures.dashboard_args("custom", show_io=False)
        args.custom_grid = "balanced"
        args.custom_slot = "cell_4"
        layout = asmond.dashboard_layout(
            24, 100, "custom", False, "hidden", custom_grid="balanced"
        )
        placement = layout.slot("cell_4")
        self.assertEqual(placement.rect.h, 7)
        self.assertEqual(asmond.panel_size_hint("ram", "detail", 50), (38, 9))

        window = fixtures.RecordingWindow(24, 100)
        fixtures.draw_test_dashboard(window, args)
        rect = placement.rect
        ram_content = "\n".join(
            window.rendered_row(y)[rect.x:rect.x + rect.w]
            for y in range(rect.y, rect.y + rect.h)
        )
        self.assertIn("enlarge panel (min 34x9)", ram_content)

        editor = fixtures.RecordingWindow(24, 100)
        asmond.draw_tailor_overlay(
            editor, layout, fixtures.dashboard_colors(), args,
            True, 0, "", False,
        )
        self.assertIn("Small slot; needs 9 rows", editor.rendered())

    def test_ram_minimum_renderable_height_keeps_real_content(self) -> None:
        fixtures = LayoutTests()
        memory = asmond.mock_memory_stats(4.0)
        sample = next(asmond.MockStream(100).samples())
        sample.memory_bandwidth_gbps = {}
        for detail in ("compact", "detail"):
            with self.subTest(detail=detail):
                window = fixtures.RecordingWindow(12, 80)
                placement = asmond.PanelPlacement(
                    "ram", asmond.Rect(1, 1, 9, 38), detail
                )
                asmond.draw_ram_panel(
                    window, placement, memory, sample, fixtures.dashboard_colors()
                )
                self.assertIn("RAM phys", window.rendered())
                self.assertIn("Used", window.rendered())
                self.assertIn("Swap", window.rendered())
                self.assertNotIn("enlarge panel", window.rendered())

    def test_process_table_size_boundaries_match_live_column_visibility(self) -> None:
        processes = [asmond.ProcessInfo(12, 3.0, 4.0, 500, "demo")]
        for gpu_pct, minimum_width in ((None, 47), (0.0, 54), (2.5, 54)):
            processes[0].gpu_pct = gpu_pct
            with self.subTest(gpu_pct=gpu_pct):
                self.assertFalse(asmond.process_table_fits(
                    asmond.Rect(1, 2, 5, minimum_width - 1), processes
                ))
                self.assertFalse(asmond.process_table_fits(
                    asmond.Rect(1, 2, 4, minimum_width), processes
                ))
                self.assertTrue(asmond.process_table_fits(
                    asmond.Rect(1, 2, 5, minimum_width), processes
                ))
        self.assertTrue(asmond.process_table_fits(asmond.Rect(1, 2, 5, 47)))

    def test_narrow_process_panel_shows_hint_instead_of_invisible_rows(self) -> None:
        fixtures = LayoutTests()
        processes = [asmond.ProcessInfo(12, 3.0, 4.0, 500, "demo")]
        for gpu_pct, minimum_width in ((None, 47), (0.0, 54)):
            processes[0].gpu_pct = gpu_pct
            for width in (minimum_width - 1, minimum_width):
                with self.subTest(gpu_pct=gpu_pct, width=width):
                    window = fixtures.RecordingWindow(12, 80)
                    asmond.draw_process_section(
                        window, 1, 1, 5, width, processes,
                        "cpu", 0, None, fixtures.dashboard_colors(),
                    )
                    if width < minimum_width:
                        self.assertIn("enlarge panel to show rows", window.rendered())
                        self.assertNotIn("demo", window.rendered())
                        self.assertNotIn("COMMAND", window.rendered())
                    else:
                        self.assertNotIn("enlarge panel", window.rendered())
                        self.assertIn("demo", window.rendered())
                        self.assertIn("COMMAND", window.rendered())


class PortDiagnosticTests(IsolatedTestCase):
    def test_cycle_chip_is_visible_without_a_b_in_title_and_never_overlaps(self):
        colors = LayoutTests.dashboard_colors()
        for mode, title, target in (("battery", "BATTERY", "Power Input"), ("usb", "POWER INPUT", "Cable"), ("cable", "CABLE", "Port diag"), ("diagnostics", "PORT DIAGNOSTICS", "Battery")):
            for width in (30, 40, 90):
                win = LayoutTests.RecordingWindow(8, width)
                asmond.draw_charge_box(win, asmond.Rect(0, 0, 8, width), title, mode, colors)
                rendered = win.rendered_row(0)
                self.assertIn(title, rendered)
                self.assertIn("b ›", rendered)
                self.assertGreater(rendered.index("b ›"), rendered.index(title) + len(title))
                if width >= 40:
                    self.assertIn(target, rendered)
                self.assertTrue(all(x + len(text) <= width for _y, x, text in win.entries))

    @staticmethod
    def hpm(number=1, **extra):
        return {"IORegistryEntryName": "Port-USB-C", "PortType": 2, "PortNumber": number, "ConnectionActive": False, **extra}

    def test_live_shape_separates_ports_and_unmapped_controller_counters(self):
        usb = asmond.usb_c_stats_from_item({"PortControllerInfo": [{"PortControllerAttachCount": 0}]}, [self.hpm(LDCM_LiquidDetected=False, LDCM_StateDescription="Idle")])
        self.assertEqual([p.label for p in usb.diagnostics], ["USB-C 1", "Controller 1 (port unknown)"])
        self.assertIs(usb.diagnostics[0].liquid_detected, False)
        self.assertEqual(usb.diagnostics[0].counters, {})
        self.assertEqual(usb.diagnostics[1].counters, {"Attach": 0})
        self.assertFalse(usb.diagnostics[1].mapped)

    def test_missing_malformed_liquid_is_not_false(self):
        for value in (None, "false", "true", 2, [], {}):
            port = asmond_ports.diagnostic_snapshot("p", "p", {"LDCM_LiquidDetected": value})
            self.assertIsNone(port.liquid_detected)
            self.assertEqual(asmond_ports.liquid_label(port), "unavailable")
        for value, expected in ((True, "LIQUID REPORTED"), (False, "not reported"), (0, "not reported"), (1, "LIQUID REPORTED")):
            self.assertEqual(asmond_ports.liquid_label(asmond_ports.diagnostic_snapshot("p", "p", {"LDCM_LiquidDetected": value})), expected)

    def test_counter_validation_preserves_zero_not_missing(self):
        for value in (-1, True, 1.0, "4", float("inf"), 2**65):
            self.assertEqual(asmond_ports.diagnostic_snapshot("p", "p", {"PortControllerAttachCount": value}).counters, {})
        self.assertEqual(asmond_ports.diagnostic_snapshot("p", "p", {"PortControllerAttachCount": 0}).counters, {"Attach": 0})

    def test_conflicting_and_duplicate_hpm_identities_never_get_diagnostics(self):
        for items in ([self.hpm(), self.hpm()], [self.hpm(PortDescription="USB-C 2")], [self.hpm(number=999)]):
            usb = asmond.usb_c_stats_from_item({}, items)
            self.assertEqual(usb.diagnostics, [])

    def test_explicit_controller_identity_is_required_and_unique(self):
        entries = [{"PortType": 2, "PortNumber": 2, "PortControllerAttachCount": 8}]
        ports = asmond_ports.port_diagnostics([("USB-C 2", self.hpm(2))], entries)
        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0].counters, {"Attach": 8})
        duplicate = asmond_ports.port_diagnostics([("USB-C 2", self.hpm(2))], entries * 2)
        self.assertEqual(duplicate[0].counters, {})
        self.assertTrue(all(not p.mapped for p in duplicate[1:]))

    def test_tracker_logs_observations_deltas_and_counter_reset(self):
        tracker = asmond_ports.PortDiagnosticTracker()
        def read(count, connected, liquid):
            return asmond_ports.diagnostic_snapshot("USB-C 1", "USB-C 1", {"PortControllerAttachCount": count, "ConnectionActive": connected, "LDCM_LiquidDetected": liquid})
        first = tracker.update([read(5, False, False)], 100)[0]
        second = tracker.update([read(7, True, True)], 101)[0]
        self.assertEqual(second.deltas, {"Attach": 2})
        self.assertEqual(len(first.events), 1)  # Published snapshots stay immutable.
        self.assertTrue(any("Connection: connected" in e for _, e in second.events))
        self.assertTrue(any("Liquid reported: yes" in e for _, e in second.events))
        reset = tracker.update([read(0, True, False)], 102)[0]
        self.assertEqual(reset.deltas, {})
        self.assertIn("counter reset", reset.events[-1][1])
        tracker.update([], 103)
        self.assertEqual(len(tracker.update([read(10, True, False)], 104)[0].events), 1)

    def test_counter_source_switch_and_read_gap_start_new_baselines(self):
        tracker = asmond_ports.PortDiagnosticTracker()

        def read(hpm_count, controller_count=None):
            hpm = [("USB-C 2", self.hpm(2, PortControllerAttachCount=hpm_count))]
            controllers = [] if controller_count is None else [
                {"PortType": 2, "PortNumber": 2, "PortControllerAttachCount": controller_count}
            ]
            return tracker.update(asmond_ports.port_diagnostics(hpm, controllers))[0].deltas

        self.assertEqual(read(100, 8), {})
        self.assertEqual(read(100, 9), {"Attach": 1})
        self.assertEqual(read(101), {})
        self.assertEqual(read(103), {"Attach": 2})
        self.assertEqual(read(103, 10), {})
        tracker.invalidate_baselines()
        self.assertEqual(read(107, 15), {})
        self.assertEqual(read(107, 16), {"Attach": 1})

    def test_unmapped_snapshots_never_generate_deltas_or_claim_events(self):
        tracker = asmond_ports.PortDiagnosticTracker()
        for value in (10, 20, 0):
            port = asmond_ports.diagnostic_snapshot("controller:0", "Controller 1", {"PortControllerAttachCount": value}, mapped=False)
            result = tracker.update([port])[0]
            self.assertEqual(result.deltas, {})
            self.assertEqual(result.events, [])

    def test_tracker_memory_is_bounded(self):
        tracker = asmond_ports.PortDiagnosticTracker()
        for value in range(100):
            port = asmond_ports.diagnostic_snapshot("p", "p", {"PortControllerAttachCount": value})
            result = tracker.update([port], value)[0]
        self.assertEqual(len(result.events), 64)
        self.assertEqual(result.deltas["Attach"], 99)
        tracker.update([])
        self.assertFalse(tracker.logs)

    def test_raw_trace_is_bounded_and_not_speculatively_decoded(self):
        port = asmond_ports.diagnostic_snapshot("p", "p", {"PortControllerEvtBuffer": bytes(range(256)) * 2})
        self.assertEqual(len(port.raw_trace), 256)
        rows = asmond.port_diagnostic_rows(asmond.UsbCStats(diagnostics=[port]), 0)
        self.assertTrue(any("not decoded" in source for _, _, source in rows))
        self.assertEqual(asmond.port_diagnostic_rows(asmond.UsbCStats(), 0), [])

    def test_diagnostics_panel_is_selectable_and_does_not_fallback_on_intel(self):
        self.assertIn("diagnostics", asmond.CHARGE_PANEL_MODES)
        self.assertIn("port_diagnostics", asmond.CUSTOM_PANEL_IDS)
        self.assertEqual(asmond.effective_charge_panel("diagnostics", asmond.BatteryStats(charge_pct=90), asmond.UsbCStats()), "diagnostics")
        for width, height in ((30, 5), (50, 8), (90, 20)):
            window = LayoutTests.RecordingWindow(height, width)
            rect = asmond.Rect(0, 0, height, width)
            asmond.draw_charge_panel(window, asmond.PanelPlacement("port_diagnostics", rect, "normal"), "battery", asmond.BatteryStats(), asmond.mock_usb_c_stats(4), LayoutTests.dashboard_colors())
            self.assertIn("PORT DIAGNOSTICS", window.rendered())
            self.assertTrue(all(0 <= y < height and 0 <= x and x + len(text) <= width for y, x, text in window.entries))

    def test_real_loop_direct_diagnostics_arrows_wrap_escape_preserve_process_actions(self):
        runner = ProcessRunLoopSafetyTests()
        ports = asmond.mock_usb_c_stats(4)
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=ports), "key": 10},
            {"key": asmond.curses.KEY_LEFT},
            {"key": asmond.curses.KEY_UP},
            {"key": ord("k")},
            {"key": 27},
            {"key": ord("q")},
        ], initial={"charge_panel": "diagnostics"})
        states = result["states"]
        self.assertFalse(result["inspected"])  # No Enter layer or popup.
        self.assertEqual(states[1]["diagnostic_index"], 0)
        self.assertEqual(states[2]["diagnostic_index"], len(ports.diagnostics) - 1)
        expected_rows = asmond.port_diagnostic_rows(ports, len(ports.diagnostics) - 1)
        self.assertEqual(states[3]["diagnostic_scroll"], len(expected_rows) - 1)
        self.assertEqual(states[5]["charge_panel"], "cable")
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_real_loop_selection_follows_identity_after_ioreg_reorder(self):
        first = asmond.mock_usb_c_stats(4)
        second = asmond.mock_usb_c_stats(4)
        second.diagnostics.reverse()
        result = ProcessRunLoopSafetyTests().run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=first), "key": 10},
            {"key": asmond.curses.KEY_RIGHT},
            {"update": asmond.SideMetricsUpdate(usb_c=second)},
            {"key": 27}, {"key": ord("q")},
        ], initial={"charge_panel": "diagnostics"})
        self.assertEqual(first.diagnostics[result["states"][2]["diagnostic_index"]].key, "USB-C 2")
        self.assertEqual(second.diagnostics[result["states"][3]["diagnostic_index"]].key, "USB-C 2")

    def test_liquid_warning_visible_without_diagnostic_panel_even_while_waiting(self):
        fixtures = LayoutTests()
        sample, history, memory, battery, usb, io, processes = fixtures.dashboard_data()
        usb.diagnostics[0].liquid_detected = True
        for current in (sample, None):
            window = fixtures.RecordingWindow(40, 100)
            asmond.draw_dashboard(
                window, current, history, memory, battery, usb, io, processes,
                fixtures.dashboard_colors(), fixtures.dashboard_args(), "live",
                "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery",
                0, None, (), False, False, 0, False, False, 0, "", False,
            )
            self.assertIn("LIQUID REPORTED: USB-C 1", window.rendered_row(1))

    def test_focus_layout_displays_diagnostics_at_all_supported_widths(self):
        fixtures = LayoutTests()
        for width in (72, 100, 181):
            window = fixtures.RecordingWindow(61, width)
            fixtures.draw_test_dashboard(window, fixtures.dashboard_args("focus"), charge_panel="diagnostics")
            self.assertIn("PORT DIAGNOSTICS", window.rendered())

    def test_focus_optional_overview_renders_four_cards_and_compact_responsive_fallbacks(self):
        fixtures = LayoutTests()
        for height in (24, 27, 32, 40, 61):
            for width in (72, 100, 121, 181):
                with self.subTest(height=height, width=width):
                    args = fixtures.dashboard_args("focus")
                    args.diagnostics_in_cycle = True
                    layout = asmond.dashboard_layout(height, width, "focus", False, "hidden", charge_panel="battery", focus_diagnostics=True)
                    cards = [p for p in layout.panels if p.slot.startswith("focus_")]
                    expected = 4 if height >= 27 or width >= 120 else 2
                    self.assertEqual(len(cards), expected)
                    self.assertIsNotNone(layout.panel("port_diagnostics"))
                    for i, card in enumerate(cards):
                        r = card.rect
                        self.assertGreaterEqual(r.w, 30)
                        self.assertGreaterEqual(r.h, 5)
                        self.assertLessEqual(r.h, asmond.CHARGE_PANEL_H)
                        self.assertLessEqual(r.y + r.h, height - 1)
                        self.assertLessEqual(r.x + r.w, width)
                        for other in cards[i + 1:]:
                            q = other.rect
                            self.assertTrue(r.x + r.w <= q.x or q.x + q.w <= r.x or r.y + r.h <= q.y or q.y + q.h <= r.y)
                    window = fixtures.RecordingWindow(height, width)
                    fixtures.draw_test_dashboard(window, args)
                    self.assertIn("PORT DIAGNOSTICS", window.rendered())
                    if expected == 4:
                        self.assertIn("POWER INPUT", window.rendered())
                        self.assertIn("CABLE", window.rendered())
                    self.assertTrue(all(0 <= y < height and 0 <= x and x + len(text) <= width for y, x, text in window.entries))
        disabled = fixtures.dashboard_args("focus")
        disabled.diagnostics_in_cycle = False
        window = fixtures.RecordingWindow(40, 181)
        fixtures.draw_test_dashboard(window, disabled)
        self.assertNotIn("PORT DIAGNOSTICS", window.rendered())
        for title in ("BATTERY", "POWER INPUT", "CABLE"):
            self.assertIn(title, window.rendered())

    def test_focus_diagnostic_activation_keeps_all_four_card_rectangles(self):
        for height, width in ((27, 72), (32, 100), (40, 181), (61, 181)):
            with self.subTest(height=height, width=width):
                overview = asmond.dashboard_layout(height, width, "focus", False, "hidden", focus_diagnostics=True)
                active = asmond.diagnostic_dashboard_layout(height, width, "focus")
                for name in ("battery", "power_input", "cable", "port_diagnostics"):
                    self.assertEqual(overview.panel(name).rect, active.panel(name).rect)
                self.assertEqual(active.slot("diagnostics").panel_id, "port_diagnostics")
                self.assertIsNone(overview.slot("diagnostics"))

    def test_focus_has_no_redundant_charge_cycle_chip(self):
        fixtures = LayoutTests()
        for enabled in (True, False):
            for selected in ("battery", "cable", "diagnostics"):
                for width in (72, 100, 181):
                    with self.subTest(enabled=enabled, selected=selected, width=width):
                        args = fixtures.dashboard_args("focus")
                        args.diagnostics_in_cycle = enabled
                        window = fixtures.RecordingWindow(40, width)
                        fixtures.draw_test_dashboard(window, args, charge_panel=selected)
                        self.assertNotIn("b ›", window.rendered())

    def test_menu_opens_diagnostics_without_sudo_or_new_probe(self):
        frames = [{"key": key} for key in settings_keys("port_diagnostics") + [27, ord("q")]]
        with mock.patch.object(asmond, "read_charge_stats", side_effect=AssertionError("inspector must not probe")):
            result = ProcessRunLoopSafetyTests().run_process_loop(frames)
        self.assertFalse(result["inspected"])
        self.assertTrue(any(row["charge_panel"] == "diagnostics" for row in result["states"]))

    def test_direct_view_takes_focus_cancels_term_and_restores_previous_panel(self):
        runner = ProcessRunLoopSafetyTests()
        rows = runner.process_rows(gpu=True)
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(processes=rows, usb_c=asmond.mock_usb_c_stats(4)), "key": ord("k")},
            {"key": ord("b")},
            {"key": ord("k")}, {"key": ord("k")}, {"key": ord("p")},
            {"key": ord("m")}, {"key": asmond.curses.KEY_RIGHT}, {"key": 27},
            {"key": ord("?")}, {"key": asmond.curses.KEY_RIGHT}, {"key": 27},
            {"key": ord("T")}, {"key": 27},
            {"key": 27}, {"key": ord("q")},
        ], initial={"charge_panel": "cable"})
        states = result["states"]
        self.assertIsNotNone(result["rendered"][1]["pending"])
        for i in range(2, 14):
            self.assertEqual(states[i]["charge_panel"], "diagnostics")
            self.assertIsNone(result["rendered"][i]["pending"])
            self.assertTrue(result["rendered"][i]["poll_processes"])
            self.assertEqual(states[i]["diagnostic_index"], 0)
        self.assertEqual(states[14]["charge_panel"], "cable")
        self.assertEqual(result["args"].process_panel, "left")
        self.assertEqual(states[5]["navigation_focus"], "process")
        self.assertFalse(result["inspected"])
        result["kill"].assert_not_called()

    def test_b_continues_to_battery_and_q_quits_without_escape_layer(self):
        result = ProcessRunLoopSafetyTests().run_process_loop([
            {"key": ord("b")}, {"key": ord("q")},
        ], initial={"charge_panel": "diagnostics"})
        self.assertEqual(result["states"][1]["charge_panel"], "battery")
        result = ProcessRunLoopSafetyTests().run_process_loop([
            {"key": ord("q")},
        ], initial={"charge_panel": "diagnostics"})
        self.assertEqual(len(result["states"]), 1)

    def test_compact_diagnostics_geometry_and_render_preserve_other_panels(self):
        fixtures = LayoutTests()
        for layout_name in ("full", "compact", "focus", "custom"):
            for height in (24, 32, 61):
                for width in (72, 100, 181):
                    with self.subTest(layout=layout_name, height=height, width=width):
                        layout = asmond.diagnostic_dashboard_layout(height, width, layout_name)
                        diagnostic = layout.slot("diagnostics")
                        self.assertLessEqual(diagnostic.rect.h, asmond.CHARGE_PANEL_H)
                        self.assertLessEqual(diagnostic.rect.w, width if width < 100 else (width + 1) // 2)
                        self.assertLessEqual(diagnostic.rect.y + diagnostic.rect.h, height - 1)
                        self.assertIsNotNone(layout.panel("power"))
                        self.assertIsNotNone(layout.panel("thermals"))
                        base = asmond.dashboard_layout(height, width, layout_name, False, "hidden", charge_panel="usb")
                        charge = base.panel("charge")
                        if charge is not None and layout_name != "focus" and charge.rect.h >= 5:
                            self.assertEqual(diagnostic.rect, charge.rect)
                        for placement in layout.panels:
                            r = placement.rect
                            self.assertGreaterEqual(r.h, 5 if placement.slot == "diagnostics" else 3)
                            self.assertLessEqual(r.y + r.h, height - 1)
                        args = fixtures.dashboard_args(layout_name)
                        window = fixtures.RecordingWindow(height, width)
                        fixtures.draw_test_dashboard(window, args, process_panel="right", charge_panel="diagnostics")
                        rendered = window.rendered()
                        self.assertIn("PORT DIAGNOSTICS", rendered)
                        self.assertNotIn("Enter", rendered)
                        self.assertTrue(all(0 <= y < height and 0 <= x and x + len(text) <= width for y, x, text in window.entries))
        hidden_graph = asmond.diagnostic_dashboard_layout(24, 72, "custom", False)
        self.assertIsNone(hidden_graph.panel("power_graph"))
        self.assertEqual(hidden_graph.slot("upper_left").rect.y, 2)

    def test_compact_panel_port_is_only_in_header_and_all_rows_are_scrollable(self):
        usb = asmond.mock_usb_c_stats(4)
        rows = asmond.port_diagnostic_rows(usb, 0)
        self.assertFalse(any(label == "Port" for label, _value, _source in rows))
        for width in (36, 60, 90):
            for selected in range(len(rows)):
                window = LayoutTests.RecordingWindow(8, width)
                args = argparse.Namespace(mock=True, diagnostic_index=0, diagnostic_scroll=selected)
                asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 0, 8, width), usb, args, LayoutTests.dashboard_colors())
                rendered = window.rendered()
                self.assertEqual(rendered.count("USB-C 1"), 1)
                self.assertTrue(any(text.startswith("› ") for _, _, text in window.entries))
                self.assertTrue(all(0 <= y < 8 and 0 <= x and x + len(text) <= width for y, x, text in window.entries))

    def test_missing_diagnostic_fields_are_hidden_but_zero_and_false_are_data(self):
        port = asmond_ports.diagnostic_snapshot("USB-C 1", "USB-C 1", {"LDCM_StateDescription": " ", "LDCM_MeasurementStatusDescription": "unknown", "PortControllerEvtBuffer": bytes(48)})
        usb = asmond.UsbCStats(diagnostics=[port], sampled_at=time.monotonic())
        self.assertEqual(asmond.port_diagnostic_rows(usb, 0), [])
        port.connected = False
        port.liquid_detected = False
        port.counters = {"Attach": 0}
        rows = {name: value for name, value, _source in asmond.port_diagnostic_rows(usb, 0)}
        self.assertEqual(rows["Connection"], "disconnected")
        self.assertEqual(rows["Liquid"], "not reported")
        self.assertEqual(rows["Attach"], "0")
        self.assertNotIn("Liquid state", rows)
        self.assertNotIn("Measurement", rows)
        self.assertNotIn("Counters", rows)
        self.assertFalse(any(name.startswith("PD raw") for name in rows))
        self.assertEqual(port.raw_trace, bytes(48))  # Presentation only, raw data retained.
        port.liquid_state = "Idle"
        self.assertIn("Liquid state", {name for name, _, _ in asmond.port_diagnostic_rows(usb, 0)})
        port.liquid_state = ""
        self.assertNotIn("Liquid state", {name for name, _, _ in asmond.port_diagnostic_rows(usb, 0)})

    def test_empty_trace_chunks_are_hidden_without_changing_offsets_or_real_zero_bytes(self):
        raw = bytes(20) + b"\x01" + bytes(27)
        port = asmond_ports.diagnostic_snapshot("controller:0", "Controller 1 (port unknown)", {"PortControllerEvtBuffer": raw}, mapped=False)
        rows = asmond.port_diagnostic_rows(asmond.UsbCStats(diagnostics=[port]), 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "PD raw +016")
        self.assertEqual(rows[0][1], raw[16:32].hex(" "))
        self.assertIn("not decoded", rows[0][2])
        self.assertNotIn("Mapping", {name for name, _, _ in rows})

    def test_empty_diagnostics_remain_safe_while_fields_appear_and_disappear(self):
        empty_port = asmond_ports.diagnostic_snapshot("USB-C 1", "USB-C 1", {})
        empty = asmond.UsbCStats(diagnostics=[empty_port])
        filled_port = asmond_ports.diagnostic_snapshot("USB-C 1", "USB-C 1", {"ConnectionActive": False, "LDCM_LiquidDetected": False, "Plug Event Count": 0})
        filled = asmond.UsbCStats(diagnostics=[filled_port])
        result = ProcessRunLoopSafetyTests().run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=empty), "key": asmond.curses.KEY_UP},
            {"key": asmond.curses.KEY_DOWN},
            {"update": asmond.SideMetricsUpdate(usb_c=filled), "key": asmond.curses.KEY_UP},
            {"update": asmond.SideMetricsUpdate(usb_c=empty), "key": asmond.curses.KEY_DOWN},
            {"key": ord("q")},
        ], with_sample=False, initial={"charge_panel": "diagnostics"})
        self.assertEqual(result["states"][1]["diagnostic_scroll"], 0)
        self.assertEqual(result["states"][3]["diagnostic_scroll"], 0)
        self.assertEqual(result["states"][4]["diagnostic_scroll"], 0)
        result["kill"].assert_not_called()
        for usb in (asmond.UsbCStats(), empty, filled):
            window = LayoutTests.RecordingWindow(8, 40)
            args = argparse.Namespace(mock=False, diagnostic_index=0, diagnostic_scroll=100)
            asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 0, 8, 40), usb, args, LayoutTests.dashboard_colors())
            self.assertNotIn("unavailable", window.rendered())
            self.assertTrue(all(0 <= y < 8 and 0 <= x and x + len(text) <= 40 for y, x, text in window.entries))

    def test_visible_process_table_has_no_actions_or_selection_while_diagnostics_focused(self):
        window = LayoutTests.RecordingWindow(20, 100)
        asmond.draw_process_section(window, 0, 0, 20, 100, ProcessRunLoopSafetyTests.process_rows(), "cpu", 0, 12001, LayoutTests.dashboard_colors(), focused=False)
        rendered = window.rendered()
        self.assertIn("COMMAND", rendered)
        self.assertIn("sort cpu", rendered)
        self.assertNotIn("k kill", rendered)
        self.assertNotIn("TERM", rendered)
        self.assertFalse(any(text == ">" for _, _, text in window.entries))

    def test_direct_view_works_before_main_sample_and_does_not_change_tailor(self):
        custom = {"cell_1": {"panel": "process", "detail": "detail"}}
        result = ProcessRunLoopSafetyTests().run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=asmond.mock_usb_c_stats(4)), "key": asmond.curses.KEY_RIGHT},
            {"key": 27}, {"key": ord("q")},
        ], with_sample=False, initial={"charge_panel": "diagnostics", "custom_layout": custom})
        self.assertEqual(result["states"][1]["diagnostic_index"], 1)
        self.assertEqual(result["args"].custom_layout, custom)
        self.assertEqual(result["args"].custom_grid, "columns")
        result["kill"].assert_not_called()
        fixtures = LayoutTests()
        window = fixtures.RecordingWindow(24, 72)
        asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 0, 10, 72), asmond.UsbCStats(), argparse.Namespace(mock=False), fixtures.dashboard_colors())
        self.assertIn("Waiting for readings", window.rendered())

    def test_intel_battery_graph_does_not_invent_input_or_diagnostics(self):
        raw = {"ExternalConnected": True, "IsCharging": True, "InstantAmperage": 1547, "Voltage": 7743}
        battery = asmond.battery_stats_from_item(raw)
        usb = asmond.usb_c_stats_from_item(raw)
        self.assertEqual(usb.diagnostics, [])
        history = asmond.History(8)
        history.add_charge(battery, usb, 1)
        self.assertIsNone(history.charge_samples[-1][1])
        self.assertAlmostEqual(history.charge_samples[-1][2], 11.978421)


class ChargingGraphTests(IsolatedTestCase):
    def test_menu_switches_graph_without_changing_sources_or_layout(self):
        frames = [{"key": key} for key in settings_keys("graph_view", asmond.curses.KEY_RIGHT) + [ord("m"), ord("q")]]
        result = ProcessRunLoopSafetyTests().run_process_loop(frames, initial={"graph_view": "power", "upper_power_mode": "soc"})
        self.assertEqual(result["args"].graph_view, "charging")
        self.assertEqual(result["args"].upper_power_mode, "soc")
        self.assertEqual(result["args"].layout, "custom")

    def test_history_only_accepts_measured_input_keeps_zero_sign_and_missing(self):
        history = asmond.History(8)
        history.add_charge(asmond.BatteryStats(power_mw=-2300), asmond.UsbCStats(adapter_contract_power_w=60), 1)
        history.add_charge(asmond.BatteryStats(power_mw=0), asmond.UsbCStats(system_power_w=0, external_connected=True), 2)
        history.add_charge(asmond.BatteryStats(), asmond.UsbCStats(system_power_w=99, external_connected=False), 3)
        history.add_charge(asmond.BatteryStats(power_mw=float("nan")), asmond.UsbCStats(system_power_w=float("inf")), 4)
        history.add_charge(asmond.BatteryStats(), asmond.UsbCStats(), 4)
        self.assertEqual(list(history.charge_samples), [(1, None, -2.3), (2, 0, 0), (3, None, None), (4, None, None)])
        history.resize(20)
        self.assertEqual(history.charge_samples.maxlen, 20)
        history.clear_power()
        self.assertFalse(history.charge_samples)

    def test_parser_preserves_genuine_zero_input_and_hides_disconnected_stale_data(self):
        for connected in (False, True):
            usb = asmond.usb_c_stats_from_item({"ExternalConnected": connected, "PowerTelemetryData": {"SystemPowerIn": 0, "SystemCurrentIn": 0}})
            self.assertEqual(usb.system_power_w, 0 if connected else None)
            self.assertEqual(usb.system_current_a, 0 if connected else None)

    def test_graph_signed_values_gaps_empty_and_small_geometry(self):
        colors = LayoutTests.dashboard_colors()
        history = asmond.History(64)
        now = time.monotonic()
        for i in range(30):
            history.add_charge(asmond.BatteryStats(power_mw=(i - 15) * 1000), asmond.UsbCStats(system_power_w=None if i == 20 else 25, external_connected=True), now - 30 + i)
        for width, height in ((30, 7), (72, 10), (181, 14), (25, 5)):
            window = LayoutTests.RecordingWindow(height, width)
            asmond.draw_charging_graph(window, asmond.Rect(0, 0, height, width), history, colors)
            if width >= 30:
                self.assertIn("CHARGING GRAPH", window.rendered())
                self.assertTrue(any(any(0x2800 <= ord(c) <= 0x28FF for c in text) for _, _, text in window.entries))
            self.assertTrue(all(0 <= y < height and 0 <= x and x + len(text) <= width for y, x, text in window.entries))
        window = LayoutTests.RecordingWindow(10, 120)
        asmond.draw_charging_graph(window, asmond.Rect(0, 0, 10, 120), asmond.History(8), colors)
        self.assertIn("waiting for charge samples", window.rendered())

    def test_charging_graph_hides_pre_gap_live_values_until_fresh_data(self):
        history = asmond.History(8)
        history.add_charge(asmond.BatteryStats(power_mw=6100), asmond.UsbCStats(system_power_w=27), 100)
        history.add_gap(100.55)
        colors = LayoutTests.dashboard_colors()
        rect = asmond.Rect(0, 0, 15, 100)

        def render(now):
            window = LayoutTests.RecordingWindow(rect.h, rect.w)
            with mock.patch.object(asmond.time, "monotonic", return_value=now):
                asmond.draw_charging_graph(window, rect, history, colors)
            return window

        waiting = render(100.55)
        self.assertIn("Input n/a", waiting.rendered_row(1))
        self.assertIn("Battery n/a", waiting.rendered_row(1))
        self.assertIn("waiting for fresh charge data", waiting.rendered())
        self.assertEqual(list(history.charge_samples), [(100, 27, 6.1)])
        self.assertTrue(any(0x2800 <= ord(c) <= 0x28FF for c in waiting.rendered()))
        history.add_charge(asmond.BatteryStats(), asmond.UsbCStats(), 100.6)
        self.assertIn("waiting for fresh charge data", render(100.6).rendered())
        history.add_charge(asmond.BatteryStats(power_mw=-1500), asmond.UsbCStats(system_power_w=0), 100.7)
        fresh = render(100.7)
        self.assertIn(f"Input {asmond.fmt_watts(0)}", fresh.rendered_row(1))
        self.assertIn(f"Battery {asmond.fmt_watts(-1.5)}", fresh.rendered_row(1))
        self.assertNotIn("waiting for fresh charge data", fresh.rendered())

    def test_graph_view_and_diagnostic_panel_settings_roundtrip(self):
        args = asmond.build_parser().parse_args(["--mock"])
        args.graph_view = "charging"
        args.charge_panel = "diagnostics"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
            restored = asmond_settings.load_settings(path, asmond.settings_schema())
            self.assertEqual(restored["graph_view"], "charging")
            self.assertEqual(restored["charge_panel"], "diagnostics")
            path.write_text('{"graph_view": []}')
            self.assertNotIn("graph_view", asmond_settings.load_settings(path, asmond.settings_schema()))


class GraphSelectionStyleTests(IsolatedTestCase):
    def test_warm_palettes_fall_back_without_losing_status_or_graph_colors(self):
        for theme_name, (color_count, reject_extended) in itertools.product(
            ("amber", "solar-amber"), ((8, False), (16, False), (256, False), (256, True)),
        ):
            with self.subTest(theme=theme_name, colors=color_count, rejected=reject_extended):
                initialized = {}

                def init_pair(pair, foreground, background):
                    if reject_extended and foreground >= 16:
                        raise asmond.curses.error("extended color rejected")
                    initialized[pair] = foreground
                    self.assertEqual(background, -1)

                with (
                    mock.patch.object(asmond.curses, "has_colors", return_value=True),
                    mock.patch.object(asmond.curses, "start_color"),
                    mock.patch.object(asmond.curses, "use_default_colors"),
                    mock.patch.object(asmond.curses, "init_pair", side_effect=init_pair),
                    mock.patch.object(asmond.curses, "color_pair", side_effect=lambda pair: pair),
                    mock.patch.object(asmond.curses, "init_color") as redefine_color,
                    mock.patch.object(asmond.curses, "COLORS", color_count, create=True),
                    mock.patch.object(asmond.curses, "COLOR_PAIRS", 256, create=True),
                ):
                    colors = asmond.init_colors(theme_name)
                extended = color_count >= 256 and not reject_extended
                self.assertEqual(initialized[colors["fg"]], 214 if extended else asmond.curses.COLOR_YELLOW)
                if theme_name == "solar-amber":
                    self.assertEqual(initialized[colors["muted"]], asmond.curses.COLOR_CYAN)
                    self.assertEqual(initialized[colors["accent"]], asmond.curses.COLOR_BLUE)
                else:
                    self.assertEqual(initialized[colors["muted"]], 222 if extended else asmond.curses.COLOR_WHITE)
                    self.assertEqual(initialized[colors["accent"]], 172 if extended else asmond.curses.COLOR_YELLOW)
                self.assertEqual(colors["selection"], colors["good"] | asmond.curses.A_UNDERLINE)
                self.assertEqual(initialized[colors["good"]], 215 if extended else asmond.curses.COLOR_YELLOW)
                self.assertEqual(initialized[colors["bad"]], asmond.curses.COLOR_RED)
                self.assertEqual(initialized[colors["warn"]], 220 if extended else asmond.curses.COLOR_YELLOW)
                self.assertEqual(len([name for name in colors if name.startswith("graph_")]), 11 if extended else 0)
                self.assertNotIn(asmond.curses.COLOR_GREEN, initialized.values())
                if extended:
                    self.assertEqual(initialized[colors["graph_0"]], 229)
                    self.assertEqual(initialized[colors["graph_5"]], 214)
                    self.assertEqual(initialized[colors["graph_10"]], 124)
                redefine_color.assert_not_called()

    def test_selection_remains_distinct_from_shortcuts_per_theme(self):
        for theme_name in asmond.THEMES:
            initialized = {}
            with (
                mock.patch.object(asmond.curses, "has_colors", return_value=True),
                mock.patch.object(asmond.curses, "start_color"),
                mock.patch.object(asmond.curses, "use_default_colors"),
                mock.patch.object(asmond.curses, "init_pair", side_effect=lambda pair, fg, _bg: initialized.update({pair: fg})),
                mock.patch.object(asmond.curses, "color_pair", side_effect=lambda pair: pair),
                mock.patch.object(asmond.curses, "COLORS", 256, create=True),
                mock.patch.object(asmond.curses, "COLOR_PAIRS", 256, create=True),
            ):
                colors = asmond.init_colors(theme_name)
            if theme_name == "mono":
                self.assertTrue(colors["selection"] & asmond.curses.A_UNDERLINE)
            elif theme_name in ("amber", "solar-amber"):
                self.assertEqual(colors["selection"], colors["good"] | asmond.curses.A_UNDERLINE)
                self.assertEqual(initialized[colors["good"]], 215)
                self.assertNotEqual(colors["selection"], colors["warn"])
            else:
                self.assertIn(initialized[colors["selection"]], (asmond.curses.COLOR_GREEN, asmond.curses.COLOR_MAGENTA))
                self.assertNotEqual(colors["selection"], colors["warn"])
            if theme_name == "solar":
                self.assertEqual(initialized[colors["selection"]], asmond.curses.COLOR_GREEN)

    def test_header_highlights_active_theme_and_layout_with_bounded_controls(self):
        class Window(LayoutTests.RecordingWindow):
            def __init__(self, width, encoding):
                super().__init__(3, width)
                self.encoding = encoding
                self.attributes = []

            def addstr(self, y, x, text, attr=0):
                super().addstr(y, x, text, attr)
                self.attributes.append((y, x, text, attr))

        for theme_name, layout, width, encoding, colored in itertools.product(
            asmond.THEMES, ("full", "compact", "focus", "custom"), (72, 100, 181), ("utf-8", "ascii"), (True, False),
        ):
            with self.subTest(theme=theme_name, layout=layout, width=width, encoding=encoding, colored=colored):
                args = argparse.Namespace(
                    interval=0.7, theme=theme_name, layout=layout,
                    custom_name="工作 e\u0301 server", custom_grid="columns",
                )
                colors = {"fg": 256, "muted": 512, "accent": 768, "good": 1024,
                          "selection": 1024, "dim": 1280, "warn": 1536}
                if not colored:
                    colors = dict.fromkeys(colors, 0)
                if not colored or theme_name in ("mono", "amber", "solar-amber"):
                    colors["selection"] = asmond.curses.A_UNDERLINE
                window = Window(width, encoding)
                asmond.draw_header(window, args, colors)
                selected = colors["selection"] | asmond.curses.A_BOLD
                highlights = [(x, text) for _, x, text, attr in window.attributes if attr == selected]
                self.assertTrue(any(text == "0.7s" and attr == colors["accent"] | asmond.curses.A_BOLD
                                    for _, _, text, attr in window.attributes))
                self.assertEqual(highlights[0][1], theme_name)
                self.assertTrue(highlights[1][1].startswith(layout))
                self.assertIn("  Theme: ", [text for _, _, text, _ in window.attributes])
                self.assertIn("  Layout: ", [text for _, _, text, _ in window.attributes])
                for key in ("q", "m", "?"):
                    self.assertTrue(any(text == key and attr == colors["warn"] | asmond.curses.A_BOLD
                                        for _, _, text, attr in window.attributes))
                occupied = set()
                for y, x, text, _ in window.attributes:
                    text.encode(encoding)
                    cells = sum(size for _, size in asmond.terminal_cell_groups(text))
                    positions = {(y, col) for col in range(x, x + cells)}
                    self.assertFalse(positions & occupied, window.attributes)
                    self.assertTrue(all(y == 0 and 0 <= col < width - 1 for y, col in positions))
                    occupied.update(positions)
                if width >= 100:
                    self.assertIn("q quit", window.rendered_row(0))
                    self.assertIn("m menu", window.rendered_row(0))
                    self.assertIn("? help", window.rendered_row(0))

    def test_selected_label_uses_one_color_including_its_shortcut(self):
        class Window(LayoutTests.RecordingWindow):
            def __init__(self):
                super().__init__(5, 90)
                self.attributes = []
            def addstr(self, y, x, text, attr=0):
                super().addstr(y, x, text, attr)
                self.attributes.append((text, attr))
        colors = {"selection": 1024, "warn": 2048, "muted": 4096, "fg": 8192}
        for label, shortcut in (("SoC", "S"), ("CPU", "C"), ("GPU", "G"), ("ANE", "A"), ("soc", "s")):
            win = Window()
            asmond.draw_label_hotkey(win, 0, 0, label, shortcut, colors, selected=True)
            self.assertEqual(win.attributes, [(label, colors["selection"] | asmond.curses.A_BOLD)])
            win = Window()
            asmond.draw_label_hotkey(win, 0, 0, label, shortcut, colors)
            self.assertIn((label[0], colors["warn"] | asmond.curses.A_BOLD), win.attributes)
            self.assertIn((label[1:], colors["muted"]), win.attributes)


class AppleSiliconCollectorTests(IsolatedTestCase):
    @local_process_test
    def test_legacy_intel_collector_rejects_rosetta_before_collection(self):
        source = (Path(__file__).parent / "tools/collect-intel-mac-research.sh").read_text()
        guard = source[source.index('ARCHITECTURE="'):source.index('SAMPLE_COUNT="')]
        guard = guard.replace('/usr/sbin/sysctl', 'fixture_sysctl')
        for arch, translated, override, expected in (
            ('x86_64', '', '0', 0), ('x86_64', '0', '0', 0),
            ('x86_64', '1', '0', 1), ('arm64', '0', '0', 1),
            ('x86_64', '1', '1', 0), ('arm64', '0', '1', 0),
        ):
            with self.subTest(arch=arch, translated=translated, override=override):
                script = 'uname() { printf "%s" "$FIXTURE_ARCH"; }; fixture_sysctl() { printf "%s" "$FIXTURE_TRANSLATED"; };\n' + guard + '\nprintf "guard-passed"\n'
                result = subprocess.run(['/bin/bash', '-c', script], capture_output=True, text=True, check=False,
                    env=dict(os.environ, FIXTURE_ARCH=arch, FIXTURE_TRANSLATED=translated, ASMOND_ALLOW_NON_INTEL=override))
                self.assertEqual(result.returncode, expected)
                self.assertEqual('guard-passed' in result.stdout, expected == 0)

    @classmethod
    def setUpClass(cls):
        path = Path(__file__).parent / "tools/collect-apple-silicon-research.py"
        spec = importlib.util.spec_from_file_location("apple_silicon_collector", path)
        cls.collector = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.collector)

    def test_privacy_preserves_numeric_zero_and_false_not_identities(self):
        raw = {
            "IORegistryEntryName": "Private external disk",
            "USB Serial Number": "PRIVATE123", "IOUserClientCreator": "pid 123 PrivateApp",
            "Statistics": {"Bytes (Read)": 0, "active": False},
            "nested": [{"UUID": "private", "payload": b"PRIVATE123"}],
            "temperature": float("nan"), "VDOs": [0x12345678, b"\x78\x56\x34\x12"],
            "port": {"IORegistryEntryName": "Port-USB-C@1"},
        }
        result = self.collector.clean(raw)
        self.assertNotIn("PRIVATE123", json.dumps(result))
        self.assertNotIn("Private", json.dumps(result))
        self.assertEqual(result["Statistics"], {"Bytes (Read)": 0, "active": False})
        self.assertEqual(result["nested"][0]["payload"], {"redacted_binary_bytes": 10})
        self.assertIsNone(result["temperature"])
        self.assertEqual(result["VDOs"], [0x12345678, 0x12345678])
        self.assertEqual(result["port"]["IORegistryEntryName"], "Port-USB-C@1")

    def test_network_keeps_link_counter_positions_without_addresses(self):
        raw = (
            "Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll\n"
            "en0 1500 <Link#4> aa:bb:cc:dd:ee:ff 12 0 1234 56 0 5678 0\n"
            "en0 1500 192.168.1.0 192.168.1.7 12 - 1234 56 - 5678 -\n"
            "en0 1500 fe80:: fe80::1234 12 - 1234 56 - 5678 -\n"
        ).encode()
        text = self.collector.network_rows(raw)
        self.assertNotIn("aa:bb", text)
        self.assertNotIn("192.168", text)
        self.assertNotIn("fe80", text)
        parts = text.splitlines()[1].split()
        self.assertEqual(parts[6], "1234")
        self.assertEqual(parts[9], "5678")
        self.assertEqual(len(text.splitlines()), 2)

    def test_settings_whitelist_omits_profile_names_and_arbitrary_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({
                "show_io": False, "layout": "custom", "custom_grid": "columns",
                "custom_name": "PRIVATE PROFILE", "custom_profile": "PRIVATE PROFILE",
                "custom_layout": {"a": {"panel": "io"}}, "io_mode": ["bad"],
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"ASMOND_SETTINGS_DIR": directory}):
                result = self.collector.settings_visibility()
            self.assertEqual(result["custom_panel_counts"]["io"], 1)
            self.assertFalse(result["show_io"])
            self.assertNotIn("PRIVATE", json.dumps(result))
            self.assertNotIn("io_mode", result)

    def test_sensor_worker_only_enumerates_and_reads_sensor_keys(self):
        import ctypes
        import struct

        calls = []
        keys = ("TC01", "F0Ac", "SSN ")

        class Reader:
            available = True
            connection = ctypes.c_uint32(1)
            def _call(self, data):
                calls.append(data.data8)
                output = asmond_smc._SMCKeyData()
                if data.data8 == 8:
                    output.key = int.from_bytes(keys[data.data32].encode(), "big")
                    return 0, output
                key = int(data.key).to_bytes(4, "big").decode()
                kind, raw = {
                    "#KEY": ("ui32", len(keys).to_bytes(4, "big")),
                    "TC01": ("flt ", struct.pack("<f", 43.25)),
                    "F0Ac": ("fpe2", (2000 * 4).to_bytes(2, "big")),
                }[key]
                output.key_info.data_size = len(raw)
                output.key_info.data_type = int.from_bytes(kind.encode(), "big")
                if data.data8 == 5:
                    for index, byte in enumerate(raw):
                        output.bytes[index] = byte
                return 0, output
            def close(self):
                pass

        smc = argparse.Namespace(AppleSMCTemperatureReader=Reader, _SMCKeyData=asmond_smc._SMCKeyData)
        app = argparse.Namespace(HID_TEMPS=argparse.Namespace(available=False))
        buffer = io.StringIO()
        original_path = list(sys.path)
        try:
            with mock.patch.object(self.collector.importlib, "import_module", side_effect=[smc, app]), mock.patch.object(self.collector.time, "sleep"), contextlib.redirect_stdout(buffer):
                self.collector.sensor_worker(Path("/test/libexec"))
        finally:
            sys.path[:] = original_path
        result = json.loads(buffer.getvalue())
        self.assertEqual(set(calls), {5, 8, 9})
        self.assertEqual(result["smc"]["keys"], ["F0Ac", "TC01"])
        self.assertEqual(result["smc"]["samples"][0]["values"]["F0Ac"]["value"], 2000)
        self.assertEqual(result["smc"]["samples"][0]["values"]["TC01"]["value"], 43.25)
        self.assertNotIn("SSN ", json.dumps(result))

    def test_worker_timeout_discards_unredacted_partial_output(self):
        with mock.patch.object(self.collector.subprocess, "run", side_effect=subprocess.TimeoutExpired("sensor", 45, output=b"PRIVATE")):
            code, output, error = self.collector.run(["sensor"], 45)
        self.assertEqual(code, 124)
        self.assertEqual(output, b"")
        self.assertNotIn(b"PRIVATE", error)

    def test_intel_mode_has_its_own_bundle_identity_and_rejects_rosetta(self):
        import tarfile

        calls = []
        def run(command, timeout=25):
            calls.append(command)
            if "sysctl.proc_translated" in command:
                return 1, b"", b"unknown oid"
            if "/usr/sbin/ioreg" in command or "/usr/sbin/system_profiler" in command:
                return 0, plistlib.dumps([]), b""
            if "--json" in command or "--sensor-worker" in command:
                return 0, b"{}", b""
            return 0, b"", b""
        with tempfile.TemporaryDirectory() as directory:
            with (
                mock.patch.object(sys, "argv", ["collector", "--intel", "idle", directory, "--skip-sudo"]),
                mock.patch.object(self.collector.platform, "system", return_value="Darwin"),
                mock.patch.object(self.collector.platform, "machine", return_value="x86_64"),
                mock.patch.object(self.collector.os, "geteuid", return_value=501, create=True),
                mock.patch.object(self.collector.os, "umask"),
                mock.patch.object(self.collector, "installed_libexec", return_value=Path("/test/libexec")),
                mock.patch.object(self.collector.shutil, "which", return_value="/test/asmond"),
                mock.patch.object(self.collector, "settings_visibility", return_value={}),
                mock.patch.object(self.collector, "run", side_effect=run),
                mock.patch.object(self.collector.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.collector.main()
            archive = next(Path(directory).glob("asmond-intel-mac-idle-*.tgz"))
            with tarfile.open(archive) as tar:
                entry = next(item for item in tar.getmembers() if item.name.endswith("/capture.json"))
                metadata = json.load(tar.extractfile(entry))
            self.assertEqual(metadata["native_arch"], "x86_64")
            self.assertEqual(metadata["platform"], "intel-mac")
            self.assertEqual(metadata["collector_version"], 3)
        self.assertTrue(any("machdep.cpu.model" in command for command in calls))
        with (
            mock.patch.object(sys, "argv", ["collector", "--intel", "idle"]),
            mock.patch.object(self.collector.platform, "system", return_value="Darwin"),
            mock.patch.object(self.collector.platform, "machine", return_value="x86_64"),
            mock.patch.object(self.collector, "run", return_value=(0, b"1\n", b"")),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as error:
                self.collector.main()
            self.assertEqual(error.exception.code, 2)

    def test_source_checkout_uses_current_python_without_an_installed_command(self):
        calls = []
        def run(command, timeout=25):
            calls.append(command)
            if "/usr/sbin/ioreg" in command or "/usr/sbin/system_profiler" in command:
                return 0, plistlib.dumps([]), b""
            if "--json" in command or "--sensor-worker" in command:
                return 0, b"{}", b""
            return 0, b"", b""
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source checkout"
            source.mkdir()
            for name in ("asmond.py", "asmond_smc.py"):
                (source / name).touch()
            with (
                mock.patch.object(sys, "argv", ["collector", "idle", directory, "--source-dir", str(source), "--skip-sudo"]),
                mock.patch.object(self.collector.platform, "system", return_value="Darwin"),
                mock.patch.object(self.collector.platform, "machine", return_value="arm64"),
                mock.patch.object(self.collector.os, "geteuid", return_value=501, create=True),
                mock.patch.object(self.collector.os, "umask"),
                mock.patch.object(self.collector, "installed_libexec", side_effect=AssertionError("must not require installation")),
                mock.patch.object(self.collector.shutil, "which", side_effect=AssertionError("must not use installed command")),
                mock.patch.object(self.collector, "settings_visibility", return_value={}),
                mock.patch.object(self.collector, "run", side_effect=run),
                mock.patch.object(self.collector.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.collector.main()
            for command in calls:
                if "--json" in command or "--version" in command:
                    self.assertEqual(command[:2], [sys.executable, str(source.resolve() / "asmond.py")])
            worker = next(command for command in calls if "--sensor-worker" in command)
            self.assertEqual(worker[-1], str(source.resolve()))

    def test_partial_bundle_checksums_and_invalid_plists_fail_closed(self):
        import hashlib
        import tarfile

        commands = []
        def run(command, timeout=25):
            commands.append(command)
            if "/usr/sbin/ioreg" in command:
                return 0, b"PRIVATE invalid plist", b""
            if "--json" in command or "--sensor-worker" in command:
                return 0, b'{"ok": true}', b""
            return 0, b"", b""
        with tempfile.TemporaryDirectory() as directory:
            with (
                mock.patch.object(sys, "argv", ["collector", "test", directory, "--skip-sudo"]),
                mock.patch.object(self.collector.platform, "system", return_value="Darwin"),
                mock.patch.object(self.collector.platform, "machine", return_value="arm64"),
                mock.patch.object(self.collector.os, "geteuid", return_value=501, create=True),
                mock.patch.object(self.collector.os, "umask"),
                mock.patch.object(self.collector, "installed_libexec", return_value=Path("/test/libexec")),
                mock.patch.object(self.collector.shutil, "which", return_value="/test/asmond"),
                mock.patch.object(self.collector, "settings_visibility", return_value={"show_io": False}),
                mock.patch.object(self.collector, "run", side_effect=run),
                mock.patch.object(self.collector.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.collector.main()
            archive = next(Path(directory).glob("*.tgz"))
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertEqual(archive.with_suffix(".tgz.sha256").read_text().split()[0], digest)
            with tarfile.open(archive) as tar:
                members = tar.getmembers()
                self.assertTrue(all(item.uid == 0 and item.gid == 0 and item.mode == 0o600 for item in members))
                files = {Path(item.name).name: tar.extractfile(item).read() for item in members}
            self.assertNotIn(b"PRIVATE", b"".join(files.values()))
            self.assertIn("parse_error", json.loads(files["disk-0.status.json"]))
            self.assertNotIn("disk-0.json", files)
            self.assertFalse(json.loads(files["privileged-sampling.json"])["authorized"])
            for line in files["manifest.sha256"].decode().splitlines():
                expected, name = line.split("  ", 1)
                self.assertEqual(hashlib.sha256(files[name]).hexdigest(), expected)
        self.assertTrue(all("/usr/bin/sudo" not in command for command in commands))


class M2MaxAuxiliaryTemperatureTests(IsolatedTestCase):
    fixture_machine = "arm64"

    def reader(self, values):
        reader = object.__new__(asmond_smc.AppleSMCTemperatureReader)
        reader.available = True
        reader._lock = threading.Lock()
        reader.groups = asmond_smc.temperature_key_groups("Apple M2 Max", 8, 4, model="Mac14,5")
        reader.read_fans = True
        reader.raw_temperature_keys = asmond_smc.M2_MAX_RAW_TEMPERATURE_KEYS
        reader._read_value = values.get
        return reader

    def test_only_tested_m2_chassis_and_topology_get_verified_sensors(self):
        groups = asmond_smc.temperature_key_groups("Apple M2 Max", 8, 4, model="Mac14,5")
        self.assertEqual(dict(groups.auxiliary), {"airport_proximity_c": "TW0P", "power_supply_proximity_c": "TPMP", "trackpad_c": "Ts0P", "trackpad_actuator_c": "Ts1P"})
        self.assertEqual(len(groups.cpu), 12)
        self.assertEqual(len(groups.cpu_base), 12)
        self.assertEqual(groups.cpu_labels, ())
        self.assertEqual(groups.gpu, ("Tg0f", "Tg0j", "Tg1h", "Tg1l", "Tg2f"))
        for brand, p, e, model in (("Apple M2 Max", 8, 4, ""), ("Apple M2 Max", 8, 4, "Mac14,6"), ("Apple M2 Max", 4, 8, "Mac14,5"), ("Apple M2 Pro", 8, 4, "Mac14,5"), ("Intel Core i7", 8, 4, "Mac14,5")):
            self.assertEqual(asmond_smc.temperature_key_groups(brand, p, e, model=model), asmond_smc.TemperatureKeyGroups())

    def test_native_model_detection_does_not_change_the_m4_gate(self):
        with mock.patch.object(asmond_smc.platform, "system", return_value="Darwin"), mock.patch.object(asmond_smc, "_sysctl_text", return_value="Mac14,5") as sysctl, mock.patch.object(asmond_smc.ctypes, "CDLL", side_effect=OSError("unavailable")):
            m2 = asmond_smc.AppleSMCTemperatureReader("Apple M2 Max", 8, 4)
            self.assertEqual(dict(m2.groups.auxiliary), asmond_smc.M2_MAX_MAC14_5_AUX_KEYS)
            sysctl.assert_called_once_with("hw.model")
            sysctl.reset_mock()
            m4 = asmond_smc.AppleSMCTemperatureReader("Apple M4", 4, 6)
            sysctl.assert_called_once_with("hw.model")
            self.assertEqual(m4.groups, asmond_smc.temperature_key_groups("Apple M4", 4, 6))

    def test_comparison_values_populate_only_named_auxiliaries_not_raw_duplicates(self):
        for airport, trackpad, actuator in ((40.24456787109375, 26.375, 24.875), (52.322586, 28.75, 26.625)):
            values = {"TW0P": airport, "Ts0P": trackpad, "Ts1P": actuator, "TPSP": 53.072586, "TCMb": 77.523895, "TCMz": 83.487503, "Tp01": 6.7, "FNum": 2, "F0Ac": 0, "F1Ac": 0}
            result = self.reader(values).read()
            self.assertEqual((result.airport_proximity_c, result.trackpad_c, result.trackpad_actuator_c), (airport, trackpad, actuator))
            self.assertIsNone(result.power_supply_proximity_c)
            self.assertIsNone(result.cpu_avg_c)
            self.assertIsNone(result.cpu_max_c)
            self.assertIsNone(result.cpu_max_label)
            self.assertIsNone(result.gpu_avg_c)
            self.assertIsNone(result.gpu_max_c)
            self.assertEqual(dict(result.fan_rpms), {"F0Ac": 0, "F1Ac": 0})
            self.assertEqual(dict(result.raw_temperatures_c), {"TCMb": values["TCMb"], "TCMz": values["TCMz"], "TPSP": values["TPSP"]})

    def test_missing_or_invalid_auxiliary_never_reuses_previous_value(self):
        values = {"TW0P": 40, "Ts0P": 26.375, "Ts1P": 24.875, "FNum": 1, "F0Ac": 0}
        reader = self.reader(values)
        self.assertEqual(reader.read().trackpad_c, 26.375)
        for invalid in (None, 0, -1, float("nan"), float("inf"), 150):
            values["Ts0P"] = invalid
            sample = reader.read()
            self.assertIsNone(sample.trackpad_c)
            self.assertEqual(sample.airport_proximity_c, 40)
            self.assertEqual(sample.trackpad_actuator_c, 24.875)
            self.assertEqual(sample.fan_rpms, (("F0Ac", 0),))

    def test_m2_named_auxiliaries_flow_to_report_hotspot_and_tui_without_cpu_inference(self):
        received = self.reader({"TW0P": 52.322586, "Ts0P": 28.75, "Ts1P": 26.625, "TCMb": 120, "TCMz": 140}).read()
        sample = asmond.MetricSample()
        with mock.patch.object(asmond, "auxiliary_temperature_samples", return_value=(received, asmond.HIDTemperatureSample(average_c=39, maximum_c=40, pmu_average_c=39, pmu_maximum_c=40))):
            asmond.apply_hid_temperatures(sample)
        self.assertEqual(asmond.thermal_hotspot(sample), (52.322586, "airport"))
        self.assertIsNone(sample.cpu_temp_avg_c)
        self.assertIsNone(sample.gpu_temp_avg_c)
        self.assertIsNone(sample.power_supply_temp_c)
        report = asmond.sample_to_report_dict(sample)
        self.assertEqual(report["trackpad_temp"], "28.8°C")
        self.assertEqual(report["airport_temp"], "52.3°C")
        self.assertEqual(report["cpu_temp_avg"], "n/a")
        self.assertEqual(report["raw_smc_temperatures_c"]["TCMb"], 120)
        self.assertNotIn("TEMP 140°C", asmond.build_alerts(sample, asmond.MemoryStats(), asmond.BatteryStats()))
        window = LayoutTests.RecordingWindow(9, 100)
        placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 9, 100), "normal")
        with mock.patch.object(asmond, "draw_box"):
            asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), LayoutTests.dashboard_colors())
        rendered = "\n".join(window.rendered_row(y) for y in range(9))
        for text in ("Trackpad", "28.8°C", "26.6°C", "Airport", "52.3°C"):
            self.assertIn(text, rendered)

    def test_m4_averages_and_hot_core_never_read_tcmb_or_tcmz(self):
        reader = self.reader({})
        reader.groups = asmond_smc.temperature_key_groups("Apple M4", 4, 6)
        reader.raw_temperature_keys = ()
        values = {key: 40 + index for index, key in enumerate(reader.groups.cpu)}
        values.update({key: 35 for key in reader.groups.gpu})
        values.update({key: 30 for _name, key in reader.groups.auxiliary})
        def read(key):
            self.assertNotIn(key, {"TCMb", "TCMz"})
            return values.get(key)
        reader._read_value = read
        sample = reader.read()
        self.assertEqual((sample.cpu_avg_c, sample.cpu_max_c, sample.cpu_max_label), (44.5, 49, "P9"))
        self.assertEqual((sample.gpu_avg_c, sample.gpu_max_c), (35, 35))


class M2MaxMappedTemperatureTests(IsolatedTestCase):
    fixture_machine = "arm64"

    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((Path(__file__).parent / "tests/fixtures/apple_m2_max_verified_temperatures.json").read_text())

    def reader(self, values):
        return M2MaxAuxiliaryTemperatureTests().reader(values)

    def test_real_gpu_group_and_supply_exclude_unassigned_and_cpu_values(self):
        for captured in self.fixture["samples"]:
            with self.subTest(phase=captured["phase"]):
                values = captured["values"]
                sample = self.reader(values).read()
                self.assertAlmostEqual(sample.gpu_avg_c, captured["expected_gpu_avg_c"])
                self.assertEqual(sample.gpu_max_c, captured["expected_gpu_max_c"])
                self.assertEqual(sample.power_supply_proximity_c, captured["expected_supply_proximity_c"])
                self.assertEqual(sample.fan_rpms, (("F0Ac", values["F0Ac"]), ("F1Ac", values["F1Ac"])))
                self.assertIsNone(sample.cpu_avg_c)
                self.assertIsNone(sample.cpu_max_c)
                self.assertIsNone(sample.cpu_max_label)
                raw = dict(sample.raw_temperatures_c)
                for key in ("Tg0f", "Tg0j", "Tg1h", "Tg1l", "Tg2f", "TW0P", "Ts0P", "Ts1P"):
                    self.assertNotIn(key, raw)
                for key in ("Tg0X", "Tg2X", "Tg3Z", "TPSP", "TCMb", "TCMz"):
                    self.assertEqual(raw[key], values[key])

    def test_incomplete_gpu_group_never_reuses_or_substitutes_a_temperature(self):
        values = dict(self.fixture["samples"][0]["values"])
        reader = self.reader(values)
        for key in ("Tg0f", "Tg0j", "Tg1h", "Tg1l", "Tg2f"):
            original = values[key]
            for invalid in (None, 0, -1, float("nan"), float("inf"), 150):
                with self.subTest(key=key, invalid=invalid):
                    values[key] = invalid
                    received = reader.read()
                    self.assertIsNone(received.gpu_avg_c)
                    self.assertIsNone(received.gpu_max_c)
                    self.assertEqual(received.power_supply_proximity_c, values["TPMP"])
                    self.assertEqual(len(received.fan_rpms), 2)
            values[key] = original
            self.assertEqual(reader.read().gpu_avg_c, self.fixture["samples"][0]["expected_gpu_avg_c"])

    def test_supply_loss_keeps_gpu_and_does_not_fall_back_to_m4_supply_key(self):
        values = dict(self.fixture["samples"][0]["values"])
        reader = self.reader(values)
        self.assertEqual(reader.read().power_supply_proximity_c, values["TPMP"])
        for invalid in (None, 0, -1, float("nan"), float("inf"), 150):
            values["TPMP"] = invalid
            sample = reader.read()
            self.assertIsNone(sample.power_supply_proximity_c)
            self.assertIsNotNone(sample.gpu_avg_c)
            self.assertEqual(dict(sample.raw_temperatures_c)["TPSP"], values["TPSP"])

    def test_mapped_gpu_and_supply_reach_reports_and_hotspot_without_cpu_inference(self):
        captured = self.fixture["samples"][0]
        received = self.reader(captured["values"]).read()
        sample = asmond.MetricSample()
        with mock.patch.object(asmond, "auxiliary_temperature_samples", return_value=(received, asmond.HIDTemperatureSample())):
            asmond.apply_hid_temperatures(sample)
        self.assertEqual(asmond.thermal_hotspot(sample), (captured["expected_gpu_max_c"], "GPU"))
        self.assertEqual(sample.gpu_temp_avg_c, captured["expected_gpu_avg_c"])
        self.assertIsNone(sample.cpu_temp_avg_c)
        self.assertIsNone(sample.cpu_temp_max_c)
        report = asmond.sample_to_report_dict(sample)
        self.assertEqual(report["gpu_temp_avg"], asmond.fmt_temp(captured["expected_gpu_avg_c"]))
        self.assertEqual(report["power_supply_temp"], asmond.fmt_temp(captured["expected_supply_proximity_c"]))
        self.assertEqual(report["cpu_temp_avg"], "n/a")
        self.assertNotIn("Tg0f", report["raw_smc_temperatures_c"])


class M2MaxCpuTemperatureTests(IsolatedTestCase):
    fixture_machine = "arm64"

    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((Path(__file__).parent / "tests/fixtures/apple_m2_max_cpu_temperatures.json").read_text())
        cls.active = next(frame for frame in cls.fixture["samples"] if frame["capture"] == "cpu_only" and frame["sample_index"] == 54)

    def reader(self, values):
        return M2MaxAuxiliaryTemperatureTests().reader(values)

    def test_named_cpu_group_uses_only_verified_keys_without_global_core_labels(self):
        groups = self.reader({}).groups
        self.assertEqual(groups.cpu, ("Tp05", "Tp0b", "Tp0D", "Tp0j", "Tp01", "Tp09", "Tp0X", "Tp0f", "Tp1B", "Tp1J", "Tp1h", "Tp1p"))
        self.assertEqual(groups.cpu_base, ("Tp04", "Tp0a", "Tp0C", "Tp0i", "Tp00", "Tp08", "Tp0W", "Tp0e", "Tp1A", "Tp1I", "Tp1g", "Tp1o"))
        self.assertEqual(groups.cpu_labels, ())
        for key in ("TCMb", "TCMz", "Te05", "Tp1F", "Tp1N"):
            self.assertNotIn(key, groups.cpu)

    def test_real_cpu_and_mixed_workload_frames_preserve_complete_or_missing_groups(self):
        for frame in self.fixture["samples"]:
            with self.subTest(capture=frame["capture"], index=frame["sample_index"]):
                reader = self.reader(frame["values"])
                sample = reader.read()
                if frame["expected_cpu_avg_c"] is None:
                    self.assertIsNone(sample.cpu_avg_c)
                    self.assertIsNone(sample.cpu_max_c)
                else:
                    self.assertAlmostEqual(sample.cpu_avg_c, frame["expected_cpu_avg_c"])
                    self.assertEqual(sample.cpu_max_c, frame["expected_cpu_max_c"])
                self.assertIsNone(sample.cpu_max_label)
                self.assertAlmostEqual(sample.gpu_avg_c, frame["expected_gpu_avg_c"])
                self.assertEqual(sample.gpu_max_c, frame["expected_gpu_max_c"])
                self.assertEqual(sample.power_supply_proximity_c, frame["values"]["TPMP"])
                self.assertEqual(dict(sample.fan_rpms), {key: frame["values"][key] for key in ("F0Ac", "F1Ac")})
                raw = dict(sample.raw_temperatures_c)
                self.assertTrue(set(reader.groups.cpu + reader.groups.cpu_base).isdisjoint(raw))
                self.assertEqual(raw["TCMb"], frame["values"]["TCMb"])
                self.assertEqual(raw["TCMz"], frame["values"]["TCMz"])

    def test_each_missing_or_invalid_base_or_adjusted_key_invalidates_whole_cpu_group(self):
        values = dict(self.active["values"])
        reader = self.reader(values)
        self.assertEqual(reader.read().cpu_max_c, self.active["expected_cpu_max_c"])
        for key in reader.groups.cpu_base + reader.groups.cpu:
            original = values[key]
            for invalid in (None, 0, -1, float("nan"), float("inf"), 150):
                with self.subTest(key=key, invalid=invalid):
                    values[key] = invalid
                    sample = reader.read()
                    self.assertIsNone(sample.cpu_avg_c)
                    self.assertIsNone(sample.cpu_max_c)
                    self.assertEqual(sample.gpu_max_c, self.active["expected_gpu_max_c"])
                    self.assertEqual(sample.power_supply_proximity_c, values["TPMP"])
                    self.assertEqual(len(sample.fan_rpms), 2)
            values[key] = original
            self.assertEqual(reader.read().cpu_max_c, self.active["expected_cpu_max_c"])

    def test_guard_loss_during_cpu_read_does_not_erase_gpu_auxiliaries_or_fans(self):
        values = self.active["values"]
        for failure in (0, None, OSError("base read failed")):
            with self.subTest(failure=failure):
                reader = self.reader(values)
                guard = reader.groups.cpu_base[-1]
                calls = 0
                def read(key):
                    nonlocal calls
                    if key == guard:
                        calls += 1
                        if calls == 2:
                            if isinstance(failure, Exception):
                                raise failure
                            return failure
                    return values.get(key)
                reader._read_value = read
                sample = reader.read()
                self.assertEqual(calls, 2)
                self.assertIsNone(sample.cpu_avg_c)
                self.assertIsNone(sample.cpu_max_c)
                self.assertEqual(sample.gpu_max_c, self.active["expected_gpu_max_c"])
                self.assertEqual(sample.trackpad_c, values["Ts0P"])
                self.assertEqual(len(sample.fan_rpms), 2)

    def test_invalid_guard_configuration_cannot_create_a_partial_cpu_average(self):
        reader = self.reader(self.active["values"])
        reader.groups = replace(reader.groups, cpu_base=reader.groups.cpu_base[:-1])
        sample = reader.read()
        self.assertIsNone(sample.cpu_avg_c)
        self.assertIsNone(sample.cpu_max_c)
        self.assertEqual(sample.gpu_max_c, self.active["expected_gpu_max_c"])

    def test_current_cpu_group_and_loss_reach_report_hotspot_and_power_without_inference(self):
        missing = next(frame for frame in self.fixture["samples"] if frame["capture"] == "cpu_only" and frame["sample_index"] == 56)
        for frame in (self.active, missing, self.active):
            with self.subTest(index=frame["sample_index"]):
                received = self.reader(frame["values"]).read()
                sample = asmond.MetricSample(telemetry_source="apple")
                with mock.patch.object(asmond, "auxiliary_temperature_samples", return_value=(received, asmond.HIDTemperatureSample(pmu_average_c=30, pmu_maximum_c=32))):
                    asmond.apply_hid_temperatures(sample)
                report = asmond.sample_to_report_dict(sample)
                self.assertEqual(asmond.power_row_temperature(sample, "cpu"), frame["expected_cpu_avg_c"])
                self.assertNotIn("@", sample.temp_max_source)
                if frame["expected_cpu_avg_c"] is None:
                    self.assertIsNone(sample.cpu_temp_max_c)
                    self.assertEqual(report["cpu_temp_avg"], "n/a")
                    self.assertEqual(report["cpu_temp_max"], "n/a")
                    self.assertNotEqual(asmond.thermal_hotspot(sample)[1], "CPU")
                else:
                    self.assertEqual(report["cpu_temp_avg"], asmond.fmt_temp(frame["expected_cpu_avg_c"]))
                    self.assertEqual(report["cpu_temp_max"], asmond.fmt_temp(frame["expected_cpu_max_c"]))
                    self.assertEqual(asmond.thermal_hotspot(sample), (frame["expected_cpu_max_c"], "CPU"))


class M2TemperatureComparisonCollectorTests(IsolatedTestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("m2_comparison", Path(__file__).parent / "tools/compare-m2-max-temperatures.py")
        cls.collector = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.collector)

    def raw_reader(self, kind, raw):
        calls = []
        def call(request):
            calls.append(request.data8)
            reply = asmond_smc._SMCKeyData()
            reply.key_info.data_size = len(raw)
            reply.key_info.data_type = int.from_bytes(kind.encode(), "big")
            reply.bytes[:len(raw)] = raw
            return 0, reply
        reader = self.collector.RawSMC(asmond_smc, types.SimpleNamespace(_call=call))
        return reader, calls

    def test_numeric_bytes_timestamps_and_offsets_are_preserved_without_type_guess(self):
        import struct
        cases = [("flt ", struct.pack("<f", 6.7), 6.7), ("flt ", struct.pack("<f", 0), 0), ("flt ", struct.pack("<f", float("nan")), None), ("sp78", b"\xff\x80", -0.5), ("fpe2", (10000).to_bytes(2, "big"), 2500), ("ioft", bytes.fromhex("33331e0000000000"), None)]
        for kind, raw, expected in cases:
            reader, calls = self.raw_reader(kind, raw)
            value = reader.read("TCMb")
            self.assertEqual(calls, [9, 5])
            self.assertEqual(value["raw_hex"], raw.hex())
            if expected is None:
                self.assertIsNone(value["value"])
            else:
                self.assertAlmostEqual(value["value"], expected, places=5)
            self.assertLessEqual(value["start"]["monotonic_ns"], value["end"]["monotonic_ns"])
            self.assertEqual(reader.read("dSSN")["status"], "failed")
            self.assertEqual(calls, [9, 5])
        reader, _ = self.raw_reader("ch8*", b"SECRET")
        self.assertNotIn("raw_hex", reader.read("TCMb"))

    def test_read_failure_invalidates_key_info_and_has_no_previous_value(self):
        reader, calls = self.raw_reader("ui16", b"\x00\x00")
        self.assertEqual(reader.read("F0Ac")["value"], 0)
        real_call = reader.reader._call
        reader.reader._call = lambda request: (1, asmond_smc._SMCKeyData())
        failed = reader.read("F0Ac")
        self.assertEqual(failed["status"], "failed")
        self.assertNotIn("value", failed)
        self.assertNotIn("F0Ac", reader.info)
        reader.reader._call = real_call
        self.assertEqual(reader.read("F0Ac")["value"], 0)
        self.assertEqual(calls, [9, 5, 9, 5])

    def test_discovery_is_bounded_sensor_only_and_uses_no_write_operation(self):
        reader, calls = self.raw_reader("ui32", (4).to_bytes(4, "big"))
        old_call = reader.reader._call
        def call(request):
            if request.data8 != 8:
                return old_call(request)
            calls.append(8)
            reply = asmond_smc._SMCKeyData()
            if request.data32 == 3:
                return 1, reply
            reply.key = int.from_bytes([b"TCMb", b"F0Ac", b"dSSN"][request.data32], "big")
            return 0, reply
        reader.reader._call = call
        keys, status = reader.discover()
        self.assertEqual(keys, ["F0Ac", "TCMb"])
        self.assertEqual(status, {"reported_key_count": 4, "index_read_failures": 1})
        self.assertTrue(set(calls) <= {5, 8, 9})
        oversized, calls = self.raw_reader("ui32", (8193).to_bytes(4, "big"))
        with self.assertRaises(RuntimeError):
            oversized.discover()
        self.assertEqual(calls, [9, 5])

    def test_record_has_all_phases_per_read_timing_and_json_null_not_fake_zero(self):
        module = self.collector
        now = [0.0]
        raw = types.SimpleNamespace(read=lambda key: {"status": "failed", "start": module.stamp(), "end": module.stamp()})
        cpu = types.SimpleNamespace(read_cpu_load_snapshot=lambda: object(), cpu_usage_from_snapshots=lambda prev, cur: None if prev is None else 37.5)
        handle, events = io.StringIO(), []
        def advance(delay):
            now[0] += delay
        with mock.patch.object(module.time, "monotonic", side_effect=lambda: now[0]), mock.patch.object(module, "stamp", side_effect=lambda: {"unix_ns": 1000000000 + int(now[0]*1e9), "monotonic_ns": int(now[0]*1e9)}), mock.patch.object(module.time, "sleep", side_effect=advance), mock.patch.object(module, "hid_readings", return_value={"values": []}), contextlib.redirect_stdout(io.StringIO()):
            count = module.record(handle, raw, ["TCMb"], object(), cpu, 1, 0.5, events)
        frames = [json.loads(line) for line in handle.getvalue().splitlines()]
        self.assertEqual(count, 10)
        self.assertEqual([event["phase"] for event in events], [p[0] for p in module.PHASES])
        self.assertEqual(frames[0]["host_cpu_usage_pct"], None)
        self.assertEqual(frames[1]["host_cpu_usage_pct"], 37.5)
        self.assertEqual({frame["phase"] for frame in frames}, {p[0] for p in module.PHASES})
        self.assertTrue(all("value" not in frame["smc"]["TCMb"] for frame in frames))

    def test_hid_unknown_names_are_not_exported_and_missing_readings_remain_null(self):
        hid = types.SimpleNamespace(available=True, client=1, product_key=2)
        hid.cf = types.SimpleNamespace(CFArrayGetCount=lambda services: 2, CFArrayGetValueAtIndex=lambda services, index: index + 1, CFRelease=mock.Mock())
        hid._service_name = lambda service, key: "Private Computer Name" if service == 1 else "PMU tdie0"
        hid.iokit = types.SimpleNamespace(IOHIDEventSystemClientCopyServices=lambda client: 3, IOHIDServiceClientCopyEvent=lambda service, *args: 4 if service == 1 else 0, IOHIDEventGetFloatValue=lambda *args: 39.5)
        app = types.SimpleNamespace(HID_TEMPS=hid, IOHID_TEMP_TYPE=15, IOHID_TEMP_FIELD=1)
        result = self.collector.hid_readings(app)
        self.assertNotIn("Private Computer", json.dumps(result))
        self.assertEqual(result["values"][0]["sensor"], "unclassified sensor")
        self.assertEqual(result["values"][0]["value"], 39.5)
        self.assertIsNone(result["values"][1]["value"])
        self.assertEqual(result["values"][1]["sensor"], "PMU tdie0")
        self.assertEqual(hid.cf.CFRelease.call_count, 2)

    def test_package_is_private_checksummed_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "capture"
            directory.mkdir()
            self.collector.write_json(directory / "metadata.json", {"status": "interrupted"})
            target = self.collector.package(directory, Path(root))
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(target.with_suffix(".tgz.sha256").read_text().split()[0], hashlib.sha256(target.read_bytes()).hexdigest())
            with tarfile.open(target) as archive:
                self.assertTrue(all(m.uid == 0 and m.gid == 0 and m.mode == 0o600 and m.isfile() for m in archive))
                metadata = archive.extractfile("capture/metadata.json").read()
                manifest = archive.extractfile("capture/manifest.sha256").read().decode()
                self.assertEqual(manifest.split()[0], hashlib.sha256(metadata).hexdigest())
            before = target.read_bytes()
            with self.assertRaises(FileExistsError):
                self.collector.package(directory, Path(root))
            self.assertEqual(target.read_bytes(), before)

    def test_wrong_machine_is_rejected_before_loading_runtime_or_writing_capture(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(sys, "argv", ["compare", "--source-dir", str(Path(__file__).parent), "--output-dir", root]), mock.patch.object(self.collector, "checked_identity", side_effect=RuntimeError("wrong machine")), mock.patch.object(self.collector.importlib, "import_module") as load, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.collector.main()
            load.assert_not_called()
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_identity_requires_native_nonroot_exact_model_and_topology(self):
        module = self.collector
        values = {"hw.model": "Mac14,5", "machdep.cpu.brand_string": "Apple M2 Max", "hw.perflevel0.logicalcpu": "8", "hw.perflevel1.logicalcpu": "4", "kern.osversion": "26A434"}
        with mock.patch.object(module.platform, "system", return_value="Darwin"), mock.patch.object(module.platform, "machine", return_value="arm64"), mock.patch.object(module.os, "geteuid", return_value=501), mock.patch.object(module, "sysctl", side_effect=values.get):
            self.assertEqual(module.checked_identity()["model"], "Mac14,5")
            for key, invalid in (("hw.model", "Mac14,6"), ("machdep.cpu.brand_string", "Apple M2 Pro"), ("hw.perflevel0.logicalcpu", "4")):
                with mock.patch.dict(values, {key: invalid}), self.assertRaises(RuntimeError):
                    module.checked_identity()
            with mock.patch.object(module.os, "geteuid", return_value=0), self.assertRaises(RuntimeError):
                module.checked_identity()
            with mock.patch.object(module.platform, "machine", return_value="x86_64"), self.assertRaises(RuntimeError):
                module.checked_identity()
            with mock.patch.object(module.platform, "system", return_value="Linux"), self.assertRaises(RuntimeError):
                module.checked_identity()

    def test_interrupted_main_finalizes_received_samples_and_closes_reader(self):
        reader = types.SimpleNamespace(available=True, close=mock.Mock())
        fake_smc = types.SimpleNamespace(AppleSMCTemperatureReader=lambda: reader)
        module = self.collector
        def record(handle, *args):
            handle.write('{"phase":"idle","smc":{}}\n')
            raise KeyboardInterrupt
        with tempfile.TemporaryDirectory() as root, mock.patch.object(sys, "argv", ["compare", "--source-dir", str(Path(__file__).parent), "--output-dir", root]), mock.patch.object(module, "checked_identity", return_value={"model": "Mac14,5"}), mock.patch("builtins.input", return_value=""), mock.patch.object(module.importlib, "import_module", side_effect=[fake_smc, types.SimpleNamespace(VERSION="0.8.0-dev"), object()]), mock.patch.object(module.RawSMC, "discover", return_value=(["TCMb"], {})), mock.patch.object(module, "record", side_effect=record), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(module.main(), 130)
            reader.close.assert_called_once()
            with tarfile.open(next(Path(root).glob("*.tgz"))) as archive:
                content = {Path(m.name).name: archive.extractfile(m).read() for m in archive}
                self.assertEqual(json.loads(content["metadata.json"])["status"], "interrupted")
                self.assertEqual(json.loads(content["samples.jsonl"])["phase"], "idle")
            self.assertFalse(any(p.is_dir() for p in Path(root).iterdir()))


class M2MaxCompatibilityTests(IsolatedTestCase):
    fixture_machine = "arm64"

    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((Path(__file__).parent / "tests/fixtures/apple_m2_max_telemetry.json").read_text())

    def reader(self, values):
        reader = object.__new__(asmond_smc.AppleSMCTemperatureReader)
        reader.available = True
        reader._lock = threading.Lock()
        reader.groups = asmond_smc.temperature_key_groups("Apple M2 Max", 8, 4)
        reader.read_fans = True
        reader.raw_temperature_keys = asmond_smc.M2_MAX_RAW_TEMPERATURE_KEYS
        reader._read_value = values.get
        return reader

    def test_primary_port_source_remains_authoritative(self):
        primary = self.fixture["controllers"]
        with mock.patch.object(asmond, "read_ioreg_class_items", return_value=primary) as read:
            self.assertIs(asmond.read_hpm_port_items(), primary)
        read.assert_called_once_with("AppleHPMInterface", include_child_properties=True)

    def test_real_tc_fallback_populates_cable_link_dp_and_physical_ports(self):
        temperature = mock.patch.object(asmond.HID_TEMPS, "read_battery_temperature", return_value=None)
        temperature.start()
        self.addCleanup(temperature.stop)
        fixture = self.fixture
        sources = {
            "AppleHPMInterface": [], "AppleTCController": fixture["controllers"],
            "IOPortTransportComponentCCUSBPDSOPp": fixture["cables"],
            "IOPortTransportComponentCCUSBPDSOPpp": [],
            "AppleUSBXHCIPort": fixture["usb_ports"], "IOUSBHostDevice": fixture["usb_devices"],
        }
        with mock.patch.object(asmond, "read_battery_items", return_value=fixture["battery"]), mock.patch.object(asmond, "read_ioreg_class_items", side_effect=lambda name, **_kwargs: sources[name]):
            _, stats = asmond.read_charge_stats()
        ports = {p["label"]: p for p in asmond.usb_to_report_dict(stats)["ports"]}
        self.assertTrue(ports["USB-C 1"]["connected"])
        self.assertFalse(ports["USB-C 2"]["connected"])
        self.assertTrue(ports["USB-C 3"]["connected"])
        self.assertEqual(ports["USB-C 1"]["data_link_speed_bps"], 10000000000)
        self.assertEqual(ports["USB-C 1"]["cable_current"], "5 A")
        self.assertEqual(ports["USB-C 1"]["cable_max_power"], "100.0 W")
        self.assertEqual(ports["USB-C 3"]["data_link_speed_bps"], 5000000000)
        self.assertEqual(ports["USB-C 3"]["dp_alt_mode"], "active")
        # This real fixture has no controller-to-physical-port identity. Its
        # cable/link data is verified; the charge contract must stay unmapped.
        self.assertIsNone(stats.active_port)
        reordered = asmond.usb_c_stats_from_item(fixture["battery"], list(reversed(fixture["controllers"])), fixture["cables"], fixture["usb_ports"], fixture["usb_devices"])
        self.assertEqual(asmond.usb_to_report_dict(reordered), asmond.usb_to_report_dict(stats))

    def test_each_actual_fan_is_preserved_and_raw_temperatures_are_not_mapped(self):
        for values in self.fixture["smc_samples"]:
            result = self.reader(values).read()
            self.assertEqual(dict(result.fan_rpms), {"F0Ac": values["F0Ac"], "F1Ac": values["F1Ac"]})
            self.assertNotEqual(dict(result.fan_rpms)["F1Ac"], values["F1Tg"])
            self.assertEqual(dict(result.raw_temperatures_c)["Tp1A"], 0)
            self.assertIsNone(result.cpu_avg_c)
            self.assertIsNone(result.gpu_avg_c)
            self.assertIsNone(result.cpu_max_label)

    def test_missing_failed_zero_and_invalid_fans_keep_their_actual_indices(self):
        reader = self.reader({"FNum": 2, "F0Ac": 0, "F1Ac": 2500})
        self.assertEqual(dict(reader.read().fan_rpms), {"F0Ac": 0, "F1Ac": 2500})
        for invalid in (None, -1, float("nan"), float("inf")):
            reader._read_value = {"FNum": 2, "F0Ac": invalid, "F1Ac": 2500}.get
            self.assertEqual(reader.read().fan_rpms, (("F1Ac", 2500),))
        def read(key):
            if key == "F0Ac":
                raise OSError("fan read failed")
            return {"FNum": 2, "F1Ac": 2500}.get(key)
        reader._read_value = read
        self.assertEqual(reader.read().fan_rpms, (("F1Ac", 2500),))
        for count in (None, -1, 2.5, 17, float("nan")):
            reader._read_value = {"FNum": count, "F1Ac": 2500}.get
            self.assertEqual(reader.read().fan_rpms, ())

    def test_raw_temperatures_cannot_affect_cpu_gpu_hotspot_or_alerts(self):
        received = asmond_smc.SMCTemperatureSample(fan_rpms=(("F0Ac", 0), ("F1Ac", 2500)), raw_temperatures_c=(("TCMz", 120), ("Tp1A", 0)))
        sample = asmond.MetricSample(fan_rpm=1196, temperature_source="IOHID")
        with mock.patch.object(asmond, "auxiliary_temperature_samples", return_value=(received, asmond.HIDTemperatureSample(average_c=46, maximum_c=47))):
            asmond.apply_hid_temperatures(sample)
        self.assertEqual(sample.temp_max_c, 47)
        self.assertIsNone(sample.cpu_temp_avg_c)
        self.assertIsNone(sample.gpu_temp_avg_c)
        self.assertEqual(sample.fan_rpm, 1196)
        self.assertEqual(sample.fan_rpms, {"F0Ac": 0, "F1Ac": 2500})
        self.assertEqual(sample.raw_smc_temperatures_c, {"TCMz": 120, "Tp1A": 0})
        report = asmond.sample_to_report_dict(sample)
        self.assertEqual(report["fan_rpms"]["F0Ac"], 0)
        self.assertEqual(report["raw_smc_temperatures_c"]["TCMz"], 120)
        rows = asmond.data_source_rows(argparse.Namespace(mock=False), sample, asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        fields = {name: (value, source) for name, value, source in rows}
        self.assertEqual(fields["Fan 0"][0], "0 rpm")
        self.assertIn("F1Ac", fields["Fan 1"][1])
        self.assertIn("unverified", fields["SMC TCMz"][1])
        self.assertNotIn("Fan", fields)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            asmond.print_sample(sample)
        self.assertIn("Fan 0 (F0Ac): 0 rpm", output.getvalue())
        self.assertIn("Fan 1 (F1Ac): 2500 rpm", output.getvalue())
        self.assertIn("Raw SMC temperatures (unassigned", output.getvalue())
        self.assertNotIn("Fan:          1196", output.getvalue())

    def test_both_fans_render_inside_the_existing_thermal_box(self):
        window = LayoutTests.RecordingWindow(7, 100)
        sample = asmond.MetricSample(fan_rpms={"F0Ac": 2303, "F1Ac": 2512}, thermal_pressure="Nominal", throttled=False, pmu_temp_avg_c=46, temp_max_c=47, temp_max_source="PMU")
        placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 7, 100), "normal")
        with mock.patch.object(asmond, "draw_box"):
            asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), LayoutTests.dashboard_colors())
        rendered = "\n".join(window.rendered_row(y) for y in range(7))
        for value in ("Fan 0", "Fan 1", "2303 rpm", "2512 rpm", "Pressure", "Throttled", "Hot"):
            self.assertIn(value, rendered)

    def test_smc_integer_and_fixed_point_abi_decoding_is_read_only(self):
        import struct
        entries = [("ui8 ", b"\x02", 2), ("ui16", b"\x01\x00", 256), ("ui32", b"\x00\x00\x01\x00", 256), ("fpe2", (2500 * 4).to_bytes(2, "big"), 2500), ("flt ", struct.pack("<f", 2310.5), 2310.5), ("flt ", b"\x00\x00", None)]
        for kind, raw, expected in entries:
            reader = object.__new__(asmond_smc.AppleSMCTemperatureReader)
            reader._key_info = {}
            calls = []
            def call(data):
                calls.append(data.data8)
                output = asmond_smc._SMCKeyData()
                output.key_info.data_size = len(raw)
                output.key_info.data_type = int.from_bytes(kind.encode(), "big")
                for index, byte in enumerate(raw):
                    output.bytes[index] = byte
                return 0, output
            reader._call = call
            self.assertEqual(reader._read_value("F0Ac"), expected)
            self.assertEqual(calls, [9, 5])

    def test_m2_raw_key_gate_is_exact_and_native_intel_only_opens_for_fans(self):
        translated = mock.patch.object(asmond_smc.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"0\n", b""))
        translated.start()
        self.addCleanup(translated.stop)
        with mock.patch.object(asmond_smc.platform, "system", return_value="Darwin"), mock.patch.object(asmond_smc.ctypes, "CDLL", side_effect=OSError("unavailable")):
            m2 = asmond_smc.AppleSMCTemperatureReader("Apple M2 Max", 8, 4)
            other = asmond_smc.AppleSMCTemperatureReader("Apple M2 Pro", 8, 4)
            topology = asmond_smc.AppleSMCTemperatureReader("Apple M2 Max", 4, 8)
        self.assertEqual(m2.raw_temperature_keys, asmond_smc.M2_MAX_RAW_TEMPERATURE_KEYS)
        self.assertEqual(other.raw_temperature_keys, ())
        self.assertEqual(topology.raw_temperature_keys, ())
        with mock.patch.object(asmond_smc.platform, "system", return_value="Darwin"), mock.patch.object(asmond_smc.platform, "machine", return_value="x86_64"), mock.patch.object(asmond_smc.ctypes, "CDLL", side_effect=OSError("unavailable")) as open_library:
            intel = asmond_smc.AppleSMCTemperatureReader("Intel Core i7", 4, 0)
        open_library.assert_called_once()
        self.assertTrue(intel.read_fans)
        self.assertEqual(intel.groups, asmond_smc.TemperatureKeyGroups())
        self.assertEqual(intel.raw_temperature_keys, ())
        self.assertEqual(intel.read(), asmond_smc.SMCTemperatureSample())

    def test_native_smc_rejects_short_successful_responses(self):
        import ctypes

        reader = object.__new__(asmond_smc.AppleSMCTemperatureReader)
        reader.connection = ctypes.c_uint32(1)
        def method(*args):
            args[-1]._obj.value = 79
            return 0
        reader.iokit = argparse.Namespace(IOConnectCallStructMethod=method)
        code, _output = reader._call(asmond_smc._SMCKeyData())
        self.assertNotEqual(code, asmond_smc.KERN_SUCCESS)


class IntelProCompatibilityTests(IsolatedTestCase):
    fixture_machine = "x86_64"

    def setUp(self):
        # This capture has fan/temperature evidence, but no SSD observation.
        ssd = mock.patch.object(asmond.SSD_TEMPS, "snapshot", return_value=None)
        ssd.start()
        self.addCleanup(ssd.stop)

    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((Path(__file__).parent / "tests/fixtures/intel_macbookpro_telemetry.json").read_text())

    def test_temperature_power_targets_are_never_measured_component_power(self):
        raw = self.fixture["powermetrics"]
        sample = asmond.sample_from_plist(raw)
        self.assertAlmostEqual(sample.soc_power_mw, 3734.73)
        self.assertIsNone(sample.cpu_power_mw)
        self.assertIsNone(sample.gpu_power_mw)
        self.assertEqual(sample.soc_temp_c, 44.34)
        self.assertEqual(sample.fan_rpm, 7976)
        self.assertFalse(sample.throttled)
        for component in ("cpu", "gpu", "ane", "media", "battery", "soc"):
            with self.subTest(component=component):
                for suffix in ("die_power_target", "thermal_power", "temperature_power", "power_threshold"):
                    sample = asmond.sample_from_plist({f"{component}_{suffix}": 98})
                    self.assertIsNone(getattr(sample, f"{component}_power_mw"))
        measured = asmond.sample_from_plist({**raw, "processor": {"package_watts": 3.73473, "cpu_watts": 1.25, "igpu_watts": 0.1}})
        self.assertEqual(measured.cpu_power_mw, 1250)
        self.assertEqual(measured.gpu_power_mw, 100)
        generic = asmond.sample_from_plist({"cpu_power": 1250, "gpu_power": 100})
        self.assertEqual(generic.cpu_power_mw, 1250)
        self.assertEqual(generic.gpu_power_mw, 100)

    def test_legacy_adapter_voltage_keeps_source_and_connector_boundaries(self):
        raw = {
            "ExternalConnected": True, "IsCharging": True,
            "AdapterDetails": {"AdapterID": 1953, "Current": 3050, "Voltage": 15000, "Watts": 45},
        }
        stats = asmond.usb_c_stats_from_item(raw)
        self.assertEqual(stats.adapter_voltage_v, 15.0)
        self.assertEqual(stats.adapter_current_a, 3.05)
        self.assertAlmostEqual(stats.adapter_contract_power_w, 45.75)
        self.assertEqual(stats.adapter_power_w, 45)
        self.assertIsNone(stats.system_power_w)
        self.assertEqual(stats.input_kind, "ac")
        self.assertEqual(stats.ports, [])
        self.assertEqual(asmond.usb_to_report_dict(stats)["power_source"], "adapter_details")
        primary = asmond.usb_c_stats_from_item({**raw, "AdapterDetails": {**raw["AdapterDetails"], "AdapterVoltage": 20000}})
        self.assertEqual(primary.adapter_voltage_v, 20.0)
        disconnected = asmond.usb_c_stats_from_item({**raw, "ExternalConnected": False})
        self.assertIsNone(disconnected.adapter_voltage_v)
        self.assertIsNone(disconnected.adapter_contract_power_w)

    def test_adapter_only_input_does_not_invent_magsafe_or_a_port(self):
        stats = asmond.usb_c_stats_from_item(self.fixture["adapter_only"])
        report = asmond.usb_to_report_dict(stats)
        self.assertEqual(report["input_type"], "AC Input")
        self.assertEqual(report["active_port"], "AC Input")
        self.assertEqual(report["ports"], [])
        self.assertEqual(report["voltage"], "20.0 V")
        self.assertEqual(report["current"], "3.25 A")
        self.assertEqual(report["adapter_rating"], "65.0 W")
        unplugged = asmond.usb_c_stats_from_item({**self.fixture["adapter_only"], "ExternalConnected": False})
        self.assertEqual(unplugged.input_kind, "")
        self.assertFalse(asmond.charge_input_active(unplugged))

    def test_actual_intel_fans_are_not_clamped_to_targets_or_maximums(self):
        for values in self.fixture["smc_samples"]:
            reader = object.__new__(asmond_smc.AppleSMCTemperatureReader)
            reader.available = True
            reader._lock = threading.Lock()
            reader.groups = asmond_smc.TemperatureKeyGroups()
            reader.read_fans = True
            reader.raw_temperature_keys = ()
            reader._read_value = values.get
            result = reader.read()
            self.assertEqual(dict(result.fan_rpms), {"F0Ac": values["F0Ac"], "F1Ac": values["F1Ac"]})
            self.assertGreater(dict(result.fan_rpms)["F1Ac"], values["F1Mx"])
            self.assertIsNone(result.cpu_avg_c)
            self.assertIsNone(result.gpu_avg_c)
            self.assertEqual(result.raw_temperatures_c, ())

    def test_complete_intel_temperatures_do_not_skip_fans_in_report_probe_or_stream(self):
        payload = plistlib.dumps(self.fixture["powermetrics"]) + b"\0"
        smc = asmond_smc.SMCTemperatureSample(fan_rpms=(("F0Ac", 2154), ("F1Ac", 7973)))
        args = argparse.Namespace(mock=False, live=True, interval=1.0, raw=False)
        with (
            mock.patch.object(asmond, "ensure_powermetrics_access"),
            mock.patch.object(asmond.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, payload, b"")),
            mock.patch.object(asmond, "read_cpu_load_snapshot", return_value=asmond.CpuLoadSnapshot((1, 1, 1, 1))),
            mock.patch.object(asmond.SMC_TEMPS, "read", return_value=smc),
            mock.patch.object(asmond.HID_TEMPS, "read_metrics", side_effect=AssertionError("complete Intel must not use generic HID")),
        ):
            sample = asmond.collect_report_sample(args)
            self.assertEqual(sample.fan_rpms, {"F0Ac": 2154, "F1Ac": 7973})
            self.assertEqual(sample.soc_temp_c, 44.34)
            self.assertEqual(sample.temp_max_c, 44.34)
            self.assertIsNone(sample.temperature_source)
            self.assertEqual(sample.fan_rpm, 7976)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(asmond.run_probe(args), 0)
            self.assertIn("Fan 0 (F0Ac): 2154 rpm", output.getvalue())
            self.assertIn("Fan 1 (F1Ac): 7973 rpm", output.getvalue())
        process = argparse.Namespace(stdout=io.BytesIO(payload), stderr=io.BytesIO(), poll=lambda: 0)
        stream = asmond.PowerMetricsStream(1000)
        stream.temperature_cache = mock.Mock()
        stream.temperature_cache.snapshot.return_value = (smc, asmond.HIDTemperatureSample(maximum_c=100))
        with (
            mock.patch.object(asmond, "refresh_sudo_credentials", return_value=(True, "")),
            mock.patch.object(asmond.subprocess, "Popen", return_value=process),
            mock.patch.object(asmond.HID_TEMPS, "read_metrics", side_effect=AssertionError("complete Intel must not use generic HID")),
        ):
            samples = list(stream.samples())
        stream.temperature_cache.refresh_async.assert_called_once()
        self.assertEqual(samples[0].fan_rpms, {"F0Ac": 2154, "F1Ac": 7973})
        self.assertEqual(samples[0].temp_max_c, 44.34)
        self.assertEqual(samples[0].soc_temp_c, 44.34)

    def test_indexed_fan_failure_preserves_legacy_scalar_and_thermal_fields(self):
        sample = asmond.sample_from_plist(self.fixture["powermetrics"])
        with mock.patch.object(asmond.SMC_TEMPS, "read", side_effect=OSError("unavailable")):
            asmond.apply_indexed_fans(sample)
        self.assertEqual(sample.fan_rpms, {})
        self.assertEqual(sample.fan_rpm, 7976)
        self.assertEqual(sample.soc_temp_c, 44.34)
        self.assertEqual(sample.temp_max_c, 44.34)

    def test_both_intel_fans_remain_visible_with_long_performance_reasons(self):
        sample = asmond.sample_from_plist(self.fixture["powermetrics"])
        sample.fan_rpms = {"F0Ac": 2154, "F1Ac": 7973}
        for width in (36, 48, 50, 72, 100):
            with self.subTest(width=width):
                window = LayoutTests.RecordingWindow(7, width)
                placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 7, width), "normal")
                with mock.patch.object(asmond, "draw_box"):
                    asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), LayoutTests.dashboard_colors())
                rendered = window.rendered()
                for text in ("Fan 0", "Fan 1", "2154 rpm", "7973 rpm", "Pressure", "Throttled"):
                    self.assertIn(text, rendered)
                self.assertTrue(all(0 <= y < 7 and 0 <= x and x + len(text) <= width for y, x, text in window.entries))


class DiagnosticWrappingTests(IsolatedTestCase):
    def test_all_raw_bytes_and_long_fields_survive_narrow_wrapped_views(self):
        raw = bytes(range(1, 49))
        port = asmond_ports.diagnostic_snapshot("controller:0", "Controller 1 (port unknown)", {"PortControllerEvtBuffer": raw}, mapped=False)
        port.counters = {"Very long counter name for testing": 12345678901234567890}
        port.events = [(1, "connection state changed from disconnected to connected and back again")]
        usb = asmond.UsbCStats(diagnostics=[port])
        for width in (30, 36, 50, 90):
            rows = asmond.port_diagnostic_view_rows(usb, 0, width)
            recovered = bytearray(len(raw))
            for name, value, _source in rows:
                if name.startswith("PD raw +"):
                    offset = int(name.removeprefix("PD raw +"))
                    chunk = bytes.fromhex(value)
                    recovered[offset:offset + len(chunk)] = chunk
            self.assertEqual(bytes(recovered), raw)
            logical = asmond.port_diagnostic_rows(usb, 0)
            first_raw = next(index for index, row in enumerate(rows) if row[0].startswith("PD raw"))
            # Wrapped non-hex content retains all text, including long labels.
            self.assertEqual("".join(name for name, _, _ in rows[:first_raw]), "".join(name for name, _, _ in logical if not name.startswith("PD raw")))
            self.assertEqual("".join(value for _, value, _ in rows[:first_raw]), "".join(value for name, value, _ in logical if not name.startswith("PD raw")))
            for selected in range(len(rows)):
                window = LayoutTests.RecordingWindow(8, width)
                args = argparse.Namespace(mock=False, diagnostic_index=0, diagnostic_scroll=selected)
                with mock.patch.object(asmond, "draw_charge_box"):
                    asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 0, 8, width), usb, args, LayoutTests.dashboard_colors())
                selected_line = next(text for _, _, text in window.entries if text.startswith("› "))
                self.assertTrue(selected_line.endswith(rows[selected][1]))
                self.assertTrue(all(0 <= y < 8 and 0 <= x and x + len(text) <= width for y, x, text in window.entries))

    def test_wide_diagnostic_text_stays_in_its_column_and_scrolls(self):
        value = "界" * 26 + "e\u0301" + "✈\ufe0f" + "界" * 4
        port = asmond_ports.diagnostic_snapshot("USB-C 1", "界" * 30, {"LDCM_StateDescription": value})
        usb = asmond.UsbCStats(diagnostics=[port])
        rows = asmond.port_diagnostic_view_rows(usb, 0, 36)
        wrapped_values = [text for _, text, _ in rows if text != "verified"]
        self.assertEqual(wrapped_values[0], "界" * 8)
        self.assertEqual("".join(wrapped_values), value)
        for selected in range(len(rows)):
            window = LayoutTests.RecordingWindow(12, 100)
            args = argparse.Namespace(mock=False, diagnostic_index=0, diagnostic_scroll=selected)
            with mock.patch.object(asmond, "draw_charge_box"):
                asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 10, 8, 36), usb, args, LayoutTests.dashboard_colors())
            for _y, x, text in window.entries:
                cells = len(text) + text.count("界") - text.count("\u0301")
                self.assertLessEqual(x + cells, 44)

    def test_arrow_navigation_uses_wrapped_row_count(self):
        usb = asmond.mock_usb_c_stats(4)
        fixtures = ProcessRunLoopSafetyTests()
        width = asmond.diagnostic_dashboard_layout(40, 120, "full").slot("diagnostics").rect.w
        count = len(asmond.port_diagnostic_view_rows(usb, 0, width))
        result = fixtures.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=usb), "key": asmond.curses.KEY_UP},
            {"key": asmond.curses.KEY_DOWN},
            {"key": ord("q")},
        ], with_sample=False, initial={"charge_panel": "diagnostics"})
        self.assertEqual(result["states"][1]["diagnostic_scroll"], count - 1)
        self.assertEqual(result["states"][2]["diagnostic_scroll"], 0)


class CableNavigationTests(IsolatedTestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((Path(__file__).parent / "tests/fixtures/apple_m2_max_telemetry.json").read_text())

    def stats(self, *, reverse=False):
        f = self.fixture
        return asmond.usb_c_stats_from_item(f["battery"], list(reversed(f["controllers"])) if reverse else f["controllers"], f["cables"], f["usb_ports"], f["usb_devices"])

    def test_cycle_connected_ports_including_data_only_without_emarker_and_wrap(self):
        usb = self.stats()
        self.assertEqual([p.label for p in asmond.connected_cable_ports(usb)], ["USB-C 1", "USB-C 3"])
        self.assertEqual(asmond.selected_cable_port(usb).label, "USB-C 1")
        self.assertEqual(asmond.cycle_cable_port(usb, None, 1), "USB-C 3")
        self.assertEqual(asmond.cycle_cable_port(usb, "USB-C 3", 1), "USB-C 1")
        self.assertEqual(asmond.cycle_cable_port(usb, "USB-C 1", -1), "USB-C 3")
        other = asmond.selected_cable_port(usb, "USB-C 3")
        self.assertIsNone(other.cable_info)
        self.assertIn("DisplayPort", other.active_transports)
        self.assertEqual(asmond.connected_cable_ports(asmond.UsbCStats()), [])
        self.assertIsNone(asmond.cycle_cable_port(asmond.UsbCStats(), None, 1))

    def test_focus_overview_does_not_steal_cable_arrows_until_diagnostics_is_selected(self):
        for width in (72, 100, 181):
            layout = asmond.dashboard_layout(40, width, "focus", False, "hidden", focus_diagnostics=True)
            self.assertTrue(asmond.cable_navigation_visible(layout, "focus", "battery", self.stats(), width))
            # Visibility alone does not grant keyboard ownership. The passive
            # card remains visible while an explicit diagnostics view is active.
            self.assertTrue(asmond.cable_navigation_visible(layout, "focus", "diagnostics", self.stats(), width))
        result = ProcessRunLoopSafetyTests().run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.stats()), "key": asmond.curses.KEY_RIGHT},
            {"key": ord("q")},
        ], initial={"layout": "focus", "charge_panel": "battery", "diagnostics_in_cycle": True})
        self.assertEqual(result["args"].cable_port_label, "USB-C 3")
        result["kill"].assert_not_called()

    def test_manual_selection_survives_reorder_and_rejects_ambiguous_or_absent_identity(self):
        usb = self.stats(reverse=True)
        self.assertEqual(asmond.selected_cable_port(usb, "USB-C 3").label, "USB-C 3")
        self.assertEqual(asmond.selected_cable_port(usb, "USB-C 2").label, "USB-C 1")
        usb.ports.append(asmond.UsbCPortStats("USB-C 3", connected=True, cable_query_supported=True))
        self.assertNotIn("USB-C 3", [p.label for p in asmond.connected_cable_ports(usb)])
        self.assertEqual(asmond.selected_cable_port(usb, "USB-C 3").label, "USB-C 1")

    def test_selected_port_counter_data_and_dp_render_without_changing_input(self):
        usb = self.stats()
        before = asmond.usb_to_report_dict(usb)
        for width in (24, 32, 46, 58, 90):
            window = LayoutTests.RecordingWindow(8, width + 4)
            asmond.draw_cable_section(window, 1, 2, 6, width, usb, LayoutTests.dashboard_colors(), selected_label="USB-C 3")
            rendered = window.rendered()
            self.assertIn("‹ USB-C 3 › 2/2", rendered)
            self.assertIn("no E-marker", rendered)
            self.assertIn("active", rendered)
            self.assertTrue(all(1 <= y < 7 and 2 <= x and x + len(text) <= width + 2 for y, x, text in window.entries))
        self.assertEqual(asmond.usb_to_report_dict(usb), before)
        self.assertIsNone(usb.active_port)

    def test_real_loop_cycles_without_sorting_and_cancels_pending_term(self):
        runner = ProcessRunLoopSafetyTests()
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.stats(), processes=runner.process_rows()), "key": ord("k")},
            {"key": ord("\t")},
            {"key": asmond.curses.KEY_RIGHT},
            {"key": asmond.curses.KEY_RIGHT},
            {"key": asmond.curses.KEY_LEFT},
            {"key": ord("b")},
            {"key": ord("q")},
        ], preferred="cpu", initial={"layout": "full", "process_panel": "right", "charge_panel": "cable"})
        self.assertIsNotNone(result["rendered"][1]["pending"])
        self.assertEqual([s["cable_port_label"] for s in result["states"][:6]], [None, None, None, "USB-C 3", "USB-C 1", "USB-C 3"])
        self.assertTrue(all(s["sort"] == "cpu" for s in result["rendered"]))
        self.assertTrue(all(s["pending"] is None for s in result["rendered"][2:]))
        result["kill"].assert_not_called()

    def test_real_loop_preserves_selection_and_recovers_after_unplug(self):
        unplugged = self.stats()
        next(p for p in unplugged.ports if p.label == "USB-C 3").connected = False
        result = ProcessRunLoopSafetyTests().run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.stats()), "key": asmond.curses.KEY_RIGHT},
            {"update": asmond.SideMetricsUpdate(usb_c=self.stats(reverse=True))},
            {"update": asmond.SideMetricsUpdate(usb_c=unplugged)},
            {"update": asmond.SideMetricsUpdate(usb_c=asmond.UsbCStats())},
            {"key": ord("q")},
        ], initial={"layout": "full", "charge_panel": "cable"})
        self.assertEqual([s["cable_port_label"] for s in result["states"]], [None, "USB-C 3", None, None, None])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(path, result["args"], asmond.settings_schema()))
            self.assertNotIn("cable_port_label", json.loads(path.read_text()))

    def test_menus_help_tailor_and_inspector_take_priority(self):
        custom = {"cell_1": {"panel": "process", "detail": "detail"}, "cell_2": {"panel": "cable", "detail": "normal"}}
        frames = [
            {"update": asmond.SideMetricsUpdate(usb_c=self.stats()), "key": ord("?")},
            {"key": asmond.curses.KEY_RIGHT}, {"key": ord("?")},
            {"key": ord("T")}, {"key": asmond.curses.KEY_RIGHT}, {"key": 27},
        ]
        frames += [{"key": key} for key in settings_keys("sources")]
        frames += [{"key": asmond.curses.KEY_RIGHT}, {"key": 27}, {"key": ord("m")}, {"key": ord("q")}]
        result = ProcessRunLoopSafetyTests().run_process_loop(frames, initial={"custom_layout": custom, "charge_panel": "cable"})
        self.assertTrue(all(s["cable_port_label"] is None for s in result["states"]))
        result["kill"].assert_not_called()

    def test_visible_fixed_tailor_and_focus_cable_support_navigation_but_hidden_does_not(self):
        usb = self.stats()
        custom = {"cell_1": {"panel": "cable", "detail": "normal"}}
        for name, width, current, expected in (
            ("full", 100, "cable", True), ("compact", 100, "cable", True),
            ("full", 100, "battery", False), ("focus", 181, "battery", True),
            ("focus", 100, "battery", False), ("focus", 72, "cable", True),
            ("custom", 181, "battery", True),
        ):
            with self.subTest(layout=name, width=width, current=current):
                layout = asmond.dashboard_layout(61, width, name, False, "hidden", custom, current, "columns")
                self.assertEqual(asmond.cable_navigation_visible(layout, name, current, usb, width), expected)
                self.assertEqual(asmond.cable_navigation_visible(layout, name, "diagnostics", usb, width), name in ("focus", "custom") and width >= 150)
        hidden = ProcessRunLoopSafetyTests().run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=usb, processes=ProcessRunLoopSafetyTests.process_rows()), "key": asmond.curses.KEY_RIGHT},
            {"key": ord("q")},
        ], preferred="cpu", initial={"layout": "full", "process_panel": "right", "charge_panel": "battery"})
        self.assertIsNone(hidden["args"].cable_port_label)
        self.assertEqual(hidden["rendered"][1]["sort"], "ram")

    def test_all_layouts_render_manual_selection_and_process_hint_is_truthful(self):
        fixtures = LayoutTests()
        sample, history, memory, battery, _usb, io_stats, processes = fixtures.dashboard_data()
        for name, width in (("full", 100), ("compact", 100), ("focus", 72), ("focus", 100), ("focus", 181), ("custom", 181)):
            args = fixtures.dashboard_args(name)
            args.cable_port_label = "USB-C 3"
            args.custom_grid = "columns"
            args.custom_layout = {"cell_1": {"panel": "cable", "detail": "normal"}}
            window = fixtures.RecordingWindow(61, width)
            with mock.patch.object(asmond, "draw_box"), mock.patch.object(asmond, "draw_charge_box"):
                asmond.draw_dashboard(window, sample, history, memory, battery, self.stats(), io_stats, processes, fixtures.dashboard_colors(), args, "live", "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "cable", 0, None, (), False, False, 0, False, False, 0, "", False)
            self.assertIn("‹ USB-C 3 › 2/2", window.rendered())
        window = fixtures.RecordingWindow(20, 140)
        with mock.patch.object(asmond, "draw_box"):
            asmond.draw_process_section(window, 0, 0, 20, 140, processes, "cpu", 0, None, fixtures.dashboard_colors(), focused=False)
        self.assertIn("sort cpu", window.rendered())
        self.assertNotIn("arrows move/sort", window.rendered())


class DashboardNavigationTests(IsolatedTestCase):
    @staticmethod
    def desktop_usb(*, connected=True):
        return asmond.UsbCStats(ports=[
            asmond.UsbCPortStats(f"USB-C {number}", connected=connected, data_link_query_supported=True, charge_query_supported=False)
            for number in (1, 2)
        ])

    def test_desktop_cable_fallback_keeps_process_arrows_and_does_not_persist_focus(self):
        runner = ProcessRunLoopSafetyTests()
        usb = self.desktop_usb()
        self.assertEqual(asmond.effective_charge_panel("battery", asmond.BatteryStats(), usb), "cable")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            result = runner.run_process_loop([
                {"update": asmond.SideMetricsUpdate(usb_c=usb, processes=runner.process_rows()), "key": asmond.curses.KEY_DOWN},
                {"key": asmond.curses.KEY_RIGHT}, {"key": ord("q")},
            ], preferred="cpu", initial={"layout": "full", "process_panel": "right"}, persist_path=path)
            saved = json.loads(path.read_text())
            self.assertNotIn("navigation_focus", saved)
            self.assertNotIn("navigation_targets", saved)
        self.assertEqual(result["states"][0]["navigation_targets"], ["process", "cable"])
        self.assertTrue(all(s["navigation_focus"] == "process" for s in result["states"]))
        self.assertEqual(result["rendered"][1]["selected"], 1)
        self.assertEqual(result["rendered"][2]["sort"], "ram")
        self.assertIsNone(result["args"].cable_port_label)

    def test_tab_preserves_process_row_cancels_term_and_scopes_all_arrows(self):
        runner = ProcessRunLoopSafetyTests()
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb(), processes=runner.process_rows()), "key": asmond.curses.KEY_DOWN},
            {"key": ord("k")}, {"key": 9}, {"key": ord("k")},
            {"key": asmond.curses.KEY_DOWN}, {"key": asmond.curses.KEY_RIGHT},
            {"key": asmond.curses.KEY_BTAB}, {"key": ord("k")}, {"key": ord("q")},
        ], preferred="cpu", initial={"layout": "full", "process_panel": "right"})
        self.assertIsNotNone(result["rendered"][2]["pending"])
        self.assertTrue(all(r["pending"] is None for r in result["rendered"][3:8]))
        self.assertEqual([s["navigation_focus"] for s in result["states"]], ["process"] * 3 + ["cable"] * 4 + ["process"] * 2)
        self.assertTrue(all(r["selected"] == 1 for r in result["rendered"][1:]))
        self.assertTrue(all(r["sort"] == "cpu" and r["poll_processes"] for r in result["rendered"]))
        self.assertEqual(result["args"].cable_port_label, "USB-C 2")
        self.assertIsNotNone(result["rendered"][-1]["pending"])  # Fresh confirmation after returning.
        self.assertEqual(result["read"].call_count, 2)
        result["kill"].assert_not_called()

    def test_hotplug_never_steals_process_focus_and_unplug_recovers_it(self):
        runner = ProcessRunLoopSafetyTests()
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb(connected=False), processes=runner.process_rows())},
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb())},
            {"key": 9},
            {},
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb(connected=False))},
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb()), "key": ord("q")},
        ], initial={"layout": "full", "process_panel": "right"})
        self.assertEqual([s["navigation_focus"] for s in result["states"]], ["process", "process", "process", "cable", "process", "process"])
        self.assertEqual(result["states"][4]["navigation_targets"], ["process"])
        self.assertIsNone(result["args"].cable_port_label)

    def test_explicit_charge_choice_and_process_shortcut_take_focus(self):
        runner = ProcessRunLoopSafetyTests()
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb(), processes=runner.process_rows()), "key": ord("b")},
            {"key": asmond.curses.KEY_RIGHT}, {"key": ord("p")}, {"key": ord("q")},
        ], preferred="cpu", initial={"layout": "full", "charge_panel": "cable", "process_panel": "left"})
        self.assertEqual(result["states"][1]["navigation_focus"], "diagnostics")
        self.assertEqual(result["states"][3]["navigation_focus"], "process")
        result["kill"].assert_not_called()

    def test_three_visible_targets_wrap_and_passive_diagnostics_are_skipped(self):
        runner = ProcessRunLoopSafetyTests()
        custom = {"cell_1": {"panel": "process"}, "cell_2": {"panel": "cable"}, "cell_3": {"panel": "charge"}}
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb(), processes=runner.process_rows()), "key": 9},
            {"key": 9}, {"key": 9}, {"key": asmond.curses.KEY_BTAB}, {"key": ord("q")},
        ], initial={"custom_layout": custom, "charge_panel": "diagnostics"})
        self.assertEqual(result["states"][0]["navigation_targets"], ["process", "cable", "diagnostics"])
        self.assertEqual([s["navigation_focus"] for s in result["states"]], ["diagnostics", "process", "cable", "diagnostics", "cable"])
        args = LayoutTests.dashboard_args("focus")
        layout = asmond.resolve_dashboard_layout(40, 181, args, "hidden", "battery", diagnostic_active=False)
        self.assertEqual(asmond.dashboard_navigation_targets(layout, "focus", "battery", self.desktop_usb(), [], 181), ("cable",))

    def test_single_or_unusable_targets_do_not_offer_focus_switching(self):
        runner = ProcessRunLoopSafetyTests()
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb()), "key": 9},
            {"key": asmond.curses.KEY_RIGHT}, {"size": (10, 40), "key": 9},
            {"size": (61, 180), "key": ord("q")},
        ], initial={"layout": "full", "process_panel": "hidden"})
        self.assertEqual(result["states"][0]["navigation_targets"], ["cable"])
        self.assertEqual(result["states"][1]["navigation_focus"], "cable")
        self.assertEqual(result["states"][2]["navigation_targets"], [])
        self.assertEqual(result["args"].cable_port_label, "USB-C 2")
        tiny = asmond.DashboardLayout(panels=(asmond.PanelPlacement("process", asmond.Rect(2, 0, 4, 40), "normal", "cell_1"),))
        self.assertEqual(asmond.dashboard_navigation_targets(tiny, "custom", "battery", self.desktop_usb(), [], 40), ())

    def test_help_menu_and_inspector_tab_do_not_change_dashboard_focus(self):
        frames = [
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb()), "key": 9},
            {"key": ord("?")}, {"key": 9}, {"key": ord("?")},
        ] + [{"key": key} for key in settings_keys("sources")] + [
            {"key": 9}, {"key": 27}, {"key": ord("m")}, {"key": ord("q")},
        ]
        result = ProcessRunLoopSafetyTests().run_process_loop(frames, initial={"layout": "full", "process_panel": "right"})
        self.assertTrue(all(s["navigation_focus"] == "cable" for s in result["states"][1:]))
        self.assertTrue(result["inspected"])

    def test_focus_hint_is_conditional_muted_and_stays_on_bottom_border(self):
        rect = asmond.Rect(2, 3, 8, 90)
        palette = dict(LayoutTests.dashboard_colors(), accent=256, selection=512 | asmond.curses.A_UNDERLINE,
                       muted=768, navigation_targets=("process", "cable"), navigation_focus="process")
        self.assertEqual(asmond.navigation_border_attr(palette, "process"), 512)
        self.assertEqual(asmond.navigation_border_attr(palette, "cable"), 256)
        window = LayoutTests.RecordingWindow()
        with mock.patch.object(window, "addstr", wraps=window.addstr) as write:
            asmond.draw_navigation_hint(window, rect, "process", palette)
            self.assertIn("Tab › Cable", window.rendered())
            self.assertEqual(write.call_args.args[-1], palette["muted"])
        self.assertTrue(all(y == rect.y + rect.h - 1 and rect.x < x and x + len(t) < rect.x + rect.w for y, x, t in window.entries))
        for targets, focus in (((), None), (("process",), "process"), (("process", "cable"), "cable"), (("process", "cable"), None)):
            window.entries.clear()
            colors = dict(palette, navigation_targets=targets, navigation_focus=focus)
            asmond.draw_navigation_hint(window, rect, "process", colors)
            self.assertFalse(window.entries)
            self.assertEqual(asmond.navigation_border_attr(colors, "process"), palette["accent"])
        window.entries.clear()
        asmond.draw_navigation_hint(window, asmond.Rect(0, 0, 5, 30), "process", palette, occupied=24)
        self.assertFalse(window.entries)  # Never overwrite an existing footer.

    def test_process_details_leave_bottom_border_free_for_tab_hint(self):
        palette = dict(LayoutTests.dashboard_colors(), navigation_targets=("process", "cable"), navigation_focus="process")
        window = LayoutTests.RecordingWindow(20, 100)
        with mock.patch.object(asmond, "draw_box_hotkey_title"):
            asmond.draw_process_section(window, 0, 0, 20, 100, ProcessRunLoopSafetyTests.process_rows(), "cpu", 0, None, palette)
        self.assertIn("Tab › Cable", window.rendered_row(19))
        self.assertIn("/usr/bin/cpu-worker", window.rendered_row(18))
        self.assertFalse(any(y == 19 and "worker" in t for y, _, t in window.entries))


class PresentationPreferenceTests(IsolatedTestCase):
    @staticmethod
    def menu_keys(item, change=10, *, current="theme"):
        return settings_keys(item, change)

    def test_settings_default_strict_booleans_and_restart_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                defaults = asmond.build_parser().parse_args(["--mock"])
                self.assertTrue(defaults.rounded_borders)
                self.assertTrue(defaults.diagnostics_in_cycle)
                self.assertTrue(defaults.diagnostics_in_focus)
                self.assertFalse(defaults.revoke_sudo_on_exit)
                for invalid in (None, 0, 1, "false", [], {}):
                    path.write_text(json.dumps({"rounded_borders": invalid, "diagnostics_in_cycle": invalid, "diagnostics_in_focus": invalid, "revoke_sudo_on_exit": invalid}))
                    args = asmond.build_parser().parse_args(["--mock"])
                    self.assertTrue(args.rounded_borders)
                    self.assertTrue(args.diagnostics_in_cycle)
                    self.assertTrue(args.diagnostics_in_focus)
                    self.assertFalse(args.revoke_sudo_on_exit)
                for enabled in (False, True):
                    defaults.rounded_borders = enabled
                    defaults.diagnostics_in_cycle = enabled
                    defaults.diagnostics_in_focus = enabled
                    defaults.revoke_sudo_on_exit = enabled
                    self.assertIsNone(asmond_settings.save_settings(path, defaults, asmond.settings_schema()))
                    restored = asmond.build_parser().parse_args(["--mock"])
                    self.assertIs(restored.rounded_borders, enabled)
                    self.assertIs(restored.diagnostics_in_cycle, enabled)
                    self.assertIs(restored.diagnostics_in_focus, enabled)
                    self.assertIs(restored.revoke_sudo_on_exit, enabled)

    def test_b_cycles_three_or_four_views_and_preserves_the_preference(self):
        runner = ProcessRunLoopSafetyTests()
        for enabled, expected in (
            (True, ["battery", "usb", "cable", "diagnostics", "battery"]),
            (False, ["battery", "usb", "cable", "battery", "usb"]),
        ):
            result = runner.run_process_loop([{"key": ord("b")}] * 4 + [{"key": ord("q")}], initial={"diagnostics_in_cycle": enabled})
            self.assertEqual([s["charge_panel"] for s in result["states"]], expected)
            self.assertIs(result["args"].diagnostics_in_cycle, enabled)
        self.assertEqual(asmond.cycle_charge_panel("battery", -1, False), "cable")
        self.assertEqual(asmond.cycle_charge_panel("diagnostics", -1, False), "cable")
        self.assertEqual(asmond.cycle_charge_panel("diagnostics", 1, False), "battery")

    def test_menu_toggles_save_and_leave_active_diagnostics_without_changing_tailor(self):
        keys = self.menu_keys("rounded_borders") + [ord("m")]
        keys += self.menu_keys("diagnostics_in_cycle", asmond.curses.KEY_LEFT, current="rounded_borders") + [asmond.curses.KEY_LEFT] * 2 + [ord("m"), ord("b"), ord("q")]
        custom = {"cell_1": {"panel": "port_diagnostics", "detail": "normal"}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            result = ProcessRunLoopSafetyTests().run_process_loop(
                [{"key": key} for key in keys], persist_path=path,
                initial={"charge_panel": "diagnostics", "custom_layout": custom},
            )
            saved = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertFalse(saved["rounded_borders"])
        self.assertFalse(saved["diagnostics_in_cycle"])
        self.assertEqual(result["states"][-2]["charge_panel"], "cable")
        self.assertEqual(result["states"][-1]["charge_panel"], "battery")
        self.assertEqual(result["args"].custom_layout, custom)
        result["kill"].assert_not_called()

    def test_menu_charge_selection_skips_diagnostics_but_explicit_access_still_works(self):
        keys = self.menu_keys("charge_panel", asmond.curses.KEY_RIGHT) + [ord("m")]
        keys += self.menu_keys("port_diagnostics", current="charge_panel") + [ord("b"), ord("q")]
        result = ProcessRunLoopSafetyTests().run_process_loop(
            [{"key": key} for key in keys], initial={"diagnostics_in_cycle": False, "charge_panel": "cable"},
        )
        self.assertEqual(result["states"][len(self.menu_keys("charge_panel"))]["charge_panel"], "battery")
        self.assertEqual([s["charge_panel"] for s in result["states"][-2:]], ["diagnostics", "battery"])
        self.assertFalse(result["args"].diagnostics_in_cycle)
        restart = ProcessRunLoopSafetyTests().run_process_loop([{"key": ord("q")}], initial={"diagnostics_in_cycle": False, "charge_panel": "diagnostics"})
        self.assertEqual(restart["states"][0]["charge_panel"], "battery")

    def test_all_dashboard_layouts_and_overlays_receive_border_choice_without_theme_mutation(self):
        fixtures = LayoutTests()
        for rounded in (False, True):
            for layout in asmond.LAYOUTS:
                for overlay in ({}, {"help_visible": True}, {"menu_visible": True}, {"tailor_visible": True, "tailor_menu_visible": True} if layout == "custom" else {}):
                    with self.subTest(rounded=rounded, layout=layout, overlay=overlay):
                        args = fixtures.dashboard_args(layout)
                        args.rounded_borders = rounded
                        window = fixtures.RecordingWindow(61, 181)
                        with mock.patch.object(asmond, "draw_box") as box:
                            fixtures.draw_test_dashboard(window, args, **overlay)
                        self.assertTrue(box.called)
                        self.assertTrue(all(call.kwargs["rounded"] is rounded for call in box.call_args_list))
        palette = fixtures.dashboard_colors()
        original = dict(palette)
        data = fixtures.dashboard_data()
        args = fixtures.dashboard_args()
        args.rounded_borders = False
        with mock.patch.object(asmond, "draw_box") as box:
            asmond.draw_dashboard(fixtures.RecordingWindow(61, 181), None, *data[1:], palette, args, "waiting", "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery", 0, None, (), False, True, 0, False, False, 0, "", False)
        self.assertTrue(box.called)
        self.assertTrue(all(call.kwargs["rounded"] is False for call in box.call_args_list))
        self.assertEqual(palette, original)

    def test_inspector_uses_square_choice_and_fixed_diagnostics_and_liquid_warning_remain(self):
        keys = self.menu_keys("sources") + [27, ord("m"), ord("q")]
        result = ProcessRunLoopSafetyTests().run_process_loop([{"key": key} for key in keys], initial={"rounded_borders": False, "diagnostics_in_cycle": False})
        self.assertTrue(result["inspector_palettes"])
        self.assertTrue(all(p["rounded_borders"] is False for p in result["inspector_palettes"]))
        fixtures = LayoutTests()
        data = list(fixtures.dashboard_data())
        data[4].diagnostics[0].liquid_detected = True
        args = fixtures.dashboard_args("custom", custom_layout={"right_lower": {"panel": "port_diagnostics", "detail": "normal"}})
        args.diagnostics_in_cycle = False
        window = fixtures.RecordingWindow(61, 181)
        with mock.patch.object(asmond, "draw_box"):
            asmond.draw_dashboard(window, *data, fixtures.dashboard_colors(), args, "live", "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery", 0, None, (), False, False, 0, False, False, 0, "", False)
        self.assertIn("LIQUID REPORTED", window.rendered())
        # The independent Tailor diagnostics block is not disabled by a b-cycle preference.
        layout = asmond.dashboard_layout(61, 181, "custom", True, "hidden", args.custom_layout)
        self.assertEqual(layout.slot("right_lower").panel_id, "port_diagnostics")

    def test_navigation_hint_help_and_menu_values_follow_cycle_choice(self):
        for enabled, next_title in ((False, "Battery"), (True, "Port diag")):
            palette = dict(LayoutTests.dashboard_colors(), diagnostics_in_cycle=enabled)
            window = LayoutTests.RecordingWindow(61, 181)
            with mock.patch.object(asmond, "draw_box"):
                asmond.draw_charge_box(window, asmond.Rect(0, 0, 8, 90), "CABLE", "cable", palette)
            self.assertIn(f"b › {next_title}", window.rendered_row(0))
            window = LayoutTests.RecordingWindow(61, 181)
            with mock.patch.object(asmond, "draw_box"):
                nav = asmond.CategoryNavigation(asmond.HELP_CATEGORIES, category=4, in_content=True)
                asmond.draw_help_overlay(window, palette, nav)
            self.assertEqual("cycle Battery/Input/Cable/Port diagnostics" in window.rendered(), enabled)
            self.assertIn("cycle Battery/Input/Cable", window.rendered())
            args = LayoutTests.dashboard_args()
            args.diagnostics_in_cycle = enabled
            args.rounded_borders = enabled
            for name in ("rounded_borders", "diagnostics_in_cycle"):
                value = asmond.menu_value_text(name, args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery")
                expected = ("both" if enabled else "off") if name == "diagnostics_in_cycle" else ("on" if enabled else "off")
                self.assertEqual(value, expected)

    def test_four_diagnostic_placements_load_legacy_and_persist_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                for old, expected in ((False, "off"), (True, "both")):
                    path.write_text(json.dumps({"diagnostics_in_cycle": old}))
                    self.assertEqual(asmond.diagnostics_placement(asmond.build_parser().parse_args(["--mock"])), expected)
                for mode, in_cycle, in_focus, label in (
                    ("off", False, False, "off"), ("focus", False, True, "Focus"),
                    ("cycle", True, False, "in b"), ("both", True, True, "both"),
                ):
                    path.write_text(json.dumps({"diagnostics_in_cycle": in_cycle, "diagnostics_in_focus": in_focus}))
                    args = asmond.build_parser().parse_args(["--mock"])
                    self.assertEqual(asmond.diagnostics_placement(args), mode)
                    self.assertEqual(asmond.menu_value_text("diagnostics_in_cycle", args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery"), label)
                    self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
                    restored = asmond.build_parser().parse_args(["--mock"])
                    self.assertIs(restored.diagnostics_in_cycle, in_cycle)
                    self.assertIs(restored.diagnostics_in_focus, in_focus)

    def test_focus_card_and_b_cycle_can_be_enabled_independently(self):
        fixtures = LayoutTests()
        for in_cycle, in_focus in ((False, False), (False, True), (True, False), (True, True)):
            result = ProcessRunLoopSafetyTests().run_process_loop(
                [{"key": ord("b")}] * 3 + [{"key": ord("q")}],
                initial={"diagnostics_in_cycle": in_cycle, "diagnostics_in_focus": in_focus},
            )
            self.assertEqual(any(state["charge_panel"] == "diagnostics" for state in result["states"]), in_cycle)
            args = fixtures.dashboard_args("focus")
            args.diagnostics_in_cycle, args.diagnostics_in_focus = in_cycle, in_focus
            window = fixtures.RecordingWindow(61, 100)
            fixtures.draw_test_dashboard(window, args)
            self.assertEqual("PORT DIAGNOSTICS" in window.rendered(), in_focus)

    def test_placement_menu_cycles_off_focus_in_b_both_and_wraps_backwards(self):
        keys = self.menu_keys("diagnostics_in_cycle", asmond.curses.KEY_RIGHT)
        keys += [asmond.curses.KEY_RIGHT] * 3 + [asmond.curses.KEY_LEFT, ord("m"), ord("q")]
        result = ProcessRunLoopSafetyTests().run_process_loop(
            [{"key": key} for key in keys], initial={"diagnostics_in_cycle": False, "diagnostics_in_focus": False},
        )
        changes = []
        for state in result["states"]:
            mode = asmond.diagnostics_placement(argparse.Namespace(**state))
            if not changes or changes[-1] != mode:
                changes.append(mode)
        self.assertEqual(changes, ["off", "focus", "cycle", "both", "off", "both"])


class DirectInstallerTests(IsolatedTestCase):
    local_processes = True  # Filesystem/launcher integration in temporary roots.
    @classmethod
    def setUpClass(cls):
        cls.root = Path(__file__).resolve().parent
        cls.source_version = asmond.VERSION
        major, minor, patch = asmond.VERSION.split("-", 1)[0].split(".")
        cls.newer_version = f"{major}.{minor}.{int(patch) + 1}"
        script = (cls.root / "install.sh").read_text()
        cls.installer = types.ModuleType("asmond_direct_installer_test")
        code = script.split("<<'ASMOND_INSTALLER_PY'\n", 1)[1].rsplit("\nASMOND_INSTALLER_PY", 1)[0]
        exec(compile(code, str(cls.root / "install.sh"), "exec"), cls.installer.__dict__)
        spec = importlib.util.spec_from_file_location("asmond_archive_builder_test", cls.root / "tools/build-release-archive.py")
        cls.builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.builder)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="asmond-install-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.prefix = self.base / "Asmond's test files"
        self.bin_dir = self.base / "user bin"
        if self.installer.version_channel(self.source_version) == "nightly":
            # Stable lifecycle fixtures also run from a versioned Nightly export.
            version = mock.patch.object(asmond, "VERSION", self.source_version.split("-dev.", 1)[0] + "-dev")
            version.start()
            self.addCleanup(version.stop)

    def package(self, version=None):
        version = version or asmond.VERSION
        source = self.base / ("source-" + version)
        source.mkdir()
        for name in self.installer.PACKAGE_FILES:
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.root / name, target)
        program = source / "asmond.py"
        program.write_text(program.read_text().replace(f'VERSION = "{self.source_version}"', f'VERSION = "{version}"'))
        manual = source / "man/asmond.1"
        manual.write_text(manual.read_text().replace(f'"Asmond {self.source_version}"', f'"Asmond {version}"'))
        readme = source / "README.md"
        readme.write_text(readme.read_text().replace(f"Development build: {asmond.VERSION}.", f"Current release: {version}."))
        readme.write_text(readme.read_text().replace(f"Current release: {asmond.VERSION}.", f"Current release: {version}."))
        archive, checksum = self.builder.build_archive(source, self.base / ("assets-" + version), allow_dev=True)
        return archive, checksum.read_text().split()[0], version

    def arguments(self, package=None, **overrides):
        archive, digest, version = package or self.package()
        values = dict(prefix=str(self.prefix), bin_dir=str(self.bin_dir), python=None,
                      version=version, archive=str(archive), sha256=digest, yes=True,
                      add_path=False, allow_shadow=True, update=False, rollback=False, channel=None)
        values.update(overrides)
        return argparse.Namespace(**values)

    def install(self, args):
        with contextlib.redirect_stdout(io.StringIO()):
            self.installer.install(args)

    def test_release_builder_rejects_dev_by_default_and_is_reproducible_without_history(self):
        if "-dev" in asmond.VERSION:
            with self.assertRaisesRegex(ValueError, "Development"):
                self.builder.build_archive(self.root, self.base / "refused")
        first, _checksum = self.builder.build_archive(self.root, self.base / "one", allow_dev=True)
        second, _checksum = self.builder.build_archive(self.root, self.base / "two", allow_dev=True)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        with tarfile.open(first) as archive:
            members = archive.getmembers()
        self.assertEqual({"/".join(m.name.split("/")[1:]) for m in members}, set(self.installer.PACKAGE_FILES))
        self.assertTrue(all(m.isfile() and m.uid == m.gid == m.mtime == 0 and not m.uname and not m.gname for m in members))
        with self.assertRaisesRegex(ValueError, "overwrite"):
            self.builder.build_archive(self.root, self.base / "one", allow_dev=True)

    def test_local_install_launcher_quoting_real_smoke_and_settings_are_untouched(self):
        args = self.arguments()
        self.install(args)
        config, version = self.installer.read_installation(self.prefix)
        self.assertEqual(version, asmond.VERSION)
        self.assertEqual(config["python"], str(Path(sys.executable).absolute()))
        self.assertEqual((self.prefix / ".asmond-install.json").stat().st_mode & 0o777, 0o600)
        result = subprocess.run([str(self.bin_dir / "asmond"), "--version"], cwd="/tmp", capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"Asmond {asmond.VERSION}\n")
        self.assertFalse((self.prefix / ".install.lock").exists())
        self.assertFalse(any(path.name.startswith(".candidate-") for path in (self.prefix / "releases").iterdir()))

    def test_update_and_rollback_are_atomic_and_never_downgrade_implicitly(self):
        original = self.package()
        self.install(self.arguments(original))
        newer = self.package(self.newer_version)
        self.install(self.arguments(newer, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)
        self.install(self.arguments(original, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)
        self.install(self.arguments(original, archive=None, sha256=None, version=None, rollback=True))
        self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")
        self.assertTrue((self.prefix / "releases" / self.newer_version / "asmond.py").is_file())
        self.install(self.arguments(newer, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)
        self.install(self.arguments(original, archive=None, sha256=None, version=None, rollback=True))
        retained = self.prefix / "releases" / self.newer_version / "asmond.py"
        retained.write_text(retained.read_text() + "\n# local modification\n")
        with self.assertRaisesRegex(self.installer.InstallError, "modified"):
            self.install(self.arguments(newer, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")

    def test_failed_candidate_checksum_or_smoke_leaves_the_active_version_unchanged(self):
        self.install(self.arguments())
        newer = self.package(self.newer_version)
        before = (self.prefix / ".asmond-install.json").read_bytes()
        for overrides in ({"sha256": "0" * 64}, {}):
            with mock.patch.object(self.installer, "smoke_test", side_effect=self.installer.InstallError("candidate failed")):
                with self.assertRaises(self.installer.InstallError):
                    self.install(self.arguments(newer, update=True, **overrides))
            self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")
            self.assertEqual((self.prefix / ".asmond-install.json").read_bytes(), before)
            self.assertFalse((self.prefix / "releases" / self.newer_version).exists())

    def test_rollback_checks_retained_bytes_and_links_before_any_candidate_execution(self):
        original, newer = self.package(), self.package(self.newer_version)
        self.install(self.arguments(original))
        self.install(self.arguments(newer, update=True))
        old_module = self.prefix / "releases" / original[2] / "asmond_record.py"
        content = old_module.read_bytes()
        marker = self.base / "unexpected-code-executed"
        old_module.write_bytes(content + f'\nfrom pathlib import Path as _P\n_P({str(marker)!r}).write_text("executed")\n'.encode())
        rollback = self.arguments(original, archive=None, sha256=None, version=None, rollback=True)
        with mock.patch.object(self.installer, "smoke_test", wraps=self.installer.smoke_test) as smoke:
            with self.assertRaisesRegex(self.installer.InstallError, "modified"):
                self.install(rollback)
            smoke.assert_not_called()
        self.assertFalse(marker.exists())
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)
        outside = self.base / "outside.py"
        outside.write_bytes(content)
        old_module.unlink()
        old_module.symlink_to(outside)
        with mock.patch.object(self.installer, "smoke_test") as smoke:
            with self.assertRaises(self.installer.InstallError):
                self.install(rollback)
            smoke.assert_not_called()
        self.assertEqual(outside.read_bytes(), content)
        old_module.unlink()
        old_module.write_bytes(content)
        self.install(rollback)
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + original[2])

    def test_archive_extraction_uses_the_exact_bounded_bytes_that_were_hashed(self):
        archive, digest, version = self.package()
        changed = self.base / "changed.tar.gz"
        marker = b"\n# archive changed after verification\n"
        with tarfile.open(archive, "r:gz") as source, tarfile.open(changed, "w:gz") as output:
            for member in source:
                data = source.extractfile(member).read()
                if member.name.endswith("/asmond_record.py"):
                    data += marker
                member.size = len(data)
                output.addfile(member, io.BytesIO(data))
        real_gzip = self.installer.gzip.GzipFile
        def replace_path(**kwargs):
            shutil.copyfile(changed, archive)
            return real_gzip(**kwargs)
        destination = self.base / "extracted"
        destination.mkdir()
        with mock.patch.object(self.installer.gzip, "GzipFile", side_effect=replace_path):
            self.installer.extract_package(archive, digest, version, destination)
        self.assertFalse((destination / "asmond_record.py").read_bytes().endswith(marker))
        self.assertNotEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), digest)
        with mock.patch.object(self.installer, "MAX_ARCHIVE_BYTES", 10):
            with self.assertRaisesRegex(self.installer.InstallError, "Archive exceeds"):
                self.installer.extract_package(archive, digest, version, destination)

    def test_builder_rejects_extra_runtime_and_missing_required_module_before_creating_assets(self):
        package = self.package()
        source = self.base / ("source-" + package[2])
        extra = source / "asmond_local_scratch.py"
        extra.write_text("SYNTHETIC_PRIVATE_NOTE = True\n")
        with self.assertRaisesRegex(ValueError, "Unexpected runtime"):
            self.builder.build_archive(source, self.base / "bad-extra", allow_dev=True)
        self.assertFalse((self.base / "bad-extra").exists())
        extra.unlink()
        (source / "asmond_record.py").unlink()
        with self.assertRaisesRegex(ValueError, "Missing"):
            self.builder.build_archive(source, self.base / "bad-missing", allow_dev=True)
        self.assertFalse((self.base / "bad-missing").exists())

    def test_real_smoke_rejects_wrong_version_and_bad_manual(self):
        archive, digest, version = self.package()
        extracted = self.base / "extracted"
        extracted.mkdir()
        self.installer.extract_package(archive, digest, version, extracted)
        with self.assertRaisesRegex(self.installer.InstallError, "versions do not match"):
            self.installer.smoke_test(sys.executable, extracted, "0.8.99")
        for manual in ("bad manual\n", ""):
            (extracted / "man/asmond.1").write_text(manual)
            with self.assertRaisesRegex(self.installer.InstallError, "Manual"):
                self.installer.smoke_test(sys.executable, extracted, version)
        outputs = [subprocess.CompletedProcess([], 0, f"Asmond {version}\n", ""), subprocess.CompletedProcess([], 0, "[]", "")]
        with mock.patch.object(self.installer.subprocess, "run", side_effect=outputs):
            with self.assertRaisesRegex(self.installer.InstallError, "report version"):
                self.installer.smoke_test(sys.executable, extracted, version)

    def test_foreign_directories_commands_and_symlinks_are_never_overwritten(self):
        args = self.arguments()
        with self.assertRaisesRegex(self.installer.InstallError, "Cellar"):
            self.install(self.arguments((Path(args.archive), args.sha256, args.version), bin_dir=str(self.base / "Cellar/package/bin")))
        self.assertFalse(self.prefix.exists())
        self.prefix.mkdir()
        foreign = self.prefix / "keep.txt"
        foreign.write_text("keep")
        with self.assertRaisesRegex(self.installer.InstallError, "unmanaged"):
            self.install(args)
        self.assertEqual(foreign.read_text(), "keep")
        self.prefix = self.base / "other"
        self.bin_dir.mkdir()
        command = self.bin_dir / "asmond"
        command.symlink_to(foreign)
        with self.assertRaises(self.installer.InstallError):
            self.install(self.arguments((Path(args.archive), args.sha256, args.version)))
        self.assertTrue(command.is_symlink())
        self.assertEqual(foreign.read_text(), "keep")

    def test_unsupported_os_and_root_are_rejected_before_downloads_or_install_writes(self):
        args = self.arguments(archive=None, sha256=None, version=None)
        for system in ("Linux", "Windows"):
            with mock.patch.object(self.installer.platform, "system", return_value=system), mock.patch.object(self.installer, "curl_download") as download:
                with self.assertRaisesRegex(self.installer.InstallError, "not supported"):
                    self.install(args)
                download.assert_not_called()
        with mock.patch.object(self.installer.os, "geteuid", return_value=0), mock.patch.object(self.installer, "curl_download") as download:
            with self.assertRaisesRegex(self.installer.InstallError, "normal user"):
                self.install(args)
            download.assert_not_called()
        self.assertFalse(self.prefix.exists())

    def test_archive_traversal_links_duplicates_missing_members_and_bombs_are_rejected(self):
        for member_name, kind, count in (("asmond-0.8.1/../../escape", "file", 1),
                                         ("asmond-0.8.1/asmond.py", "link", 1),
                                         ("asmond-0.8.1/asmond.py", "file", 2),
                                         ("asmond-0.8.1/asmond.py", "file", 1)):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as archive:
                for _ in range(count):
                    info = tarfile.TarInfo(member_name)
                    if kind == "link":
                        info.type = tarfile.SYMTYPE
                        info.linkname = "../../outside"
                        archive.addfile(info)
                    else:
                        info.size = 1
                        archive.addfile(info, io.BytesIO(b"x"))
            archive_file = self.base / "bad.tgz"
            archive_file.write_bytes(data.getvalue())
            destination = self.base / "candidate"
            destination.mkdir(exist_ok=True)
            with self.assertRaises(self.installer.InstallError):
                self.installer.extract_package(archive_file, hashlib.sha256(data.getvalue()).hexdigest(), "0.8.1", destination)
            self.assertEqual(list(destination.iterdir()), [])
        payload = gzip.compress(b"x" * 4096)
        archive_file.write_bytes(payload)
        with mock.patch.object(self.installer, "MAX_ARCHIVE_BYTES", 1024):
            with self.assertRaisesRegex(self.installer.InstallError, "Unpacked"):
                self.installer.extract_package(archive_file, hashlib.sha256(payload).hexdigest(), "0.8.1", destination)
        self.assertFalse((self.base / "escape").exists())

    def test_release_selection_requires_stable_matching_assets_and_strict_checksum(self):
        name = "asmond-0.8.1.tar.gz"
        base = "https://github.com/Fxxrz/asmond/releases/download/v0.8.1/"
        good = {"tag_name": "v0.8.1", "draft": False, "prerelease": False,
                "assets": [{"name": item, "browser_download_url": base + item} for item in (name, name + ".sha256")]}
        def downloader(url, destination, _limit):
            if "api.github.com" in url:
                destination.write_text(json.dumps(metadata))
            elif url.endswith(".sha256"):
                destination.write_text("a" * 64 + "  " + name + "\n")
            else:
                destination.write_bytes(b"archive")
        for metadata in (good, {**good, "draft": True}, {**good, "prerelease": True},
                         {**good, "tag_name": "v0.8.1-dev"}, {**good, "assets": []},
                         {**good, "assets": [{"name": name, "browser_download_url": "https://example.com/wrong"}]}):
            with mock.patch.object(self.installer, "curl_download", side_effect=downloader):
                if metadata is good:
                    self.assertEqual(self.installer.release_download(None, self.base)[0], "0.8.1")
                else:
                    with self.assertRaises(self.installer.InstallError):
                        self.installer.release_download(None, self.base)

    def test_unmanaged_update_shadowed_command_and_active_lock_are_rejected(self):
        args = self.arguments()
        with self.assertRaisesRegex(self.installer.InstallError, "not a direct"):
            self.install(self.arguments((Path(args.archive), args.sha256, args.version), update=True))
        with mock.patch.object(self.installer.shutil, "which", return_value="/usr/local/bin/asmond"):
            with self.assertRaisesRegex(self.installer.InstallError, "already on PATH"):
                self.install(self.arguments((Path(args.archive), args.sha256, args.version), allow_shadow=False))
        self.install(args)
        lock = self.prefix / ".install.lock"
        lock.mkdir()
        newer = self.package(self.newer_version)
        with self.assertRaisesRegex(self.installer.InstallError, "Another installer"):
            self.install(self.arguments(newer, update=True))
        self.assertTrue(lock.is_dir())
        self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")

    def test_path_setup_is_opt_in_idempotent_and_does_not_follow_profile_symlinks(self):
        home = self.base / "fake home"
        home.mkdir()
        with mock.patch.object(self.installer.Path, "home", return_value=home), mock.patch.dict(os.environ, {"SHELL": "/bin/zsh"}), contextlib.redirect_stdout(io.StringIO()):
            self.installer.add_path(self.bin_dir)
            first = (home / ".zprofile").read_bytes()
            self.installer.add_path(self.bin_dir)
            self.assertEqual((home / ".zprofile").read_bytes(), first)
            target = home / "untouched"
            target.write_text("keep")
            (home / ".bash_profile").symlink_to(target)
            with mock.patch.dict(os.environ, {"SHELL": "/bin/bash"}):
                with self.assertRaises(self.installer.InstallError):
                    self.installer.add_path(self.bin_dir)
            self.assertEqual(target.read_text(), "keep")

    def test_shell_platform_guard_precedes_bootstrap_and_help_does_not_download(self):
        script = (self.root / "install.sh").read_text()
        head = script.split("requested_python=", 1)[0]
        for name in ("Linux", "MINGW64_NT"):
            unsupported = head.replace('$(/usr/bin/uname -s)', name)
            result = subprocess.run(["/bin/bash", "-c", unsupported], capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not supported", result.stderr)
        result = subprocess.run(["/bin/bash", str(self.root / "install.sh"), "--help"], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--update", result.stdout)
        self.assertTrue((self.root / "install.sh").is_file())

    def test_update_cli_dispatches_only_managed_installs_before_any_telemetry(self):
        release = self.base / "direct/releases/0.8.1"
        release.mkdir(parents=True)
        (release / "install.sh").write_text("installer")
        (self.base / "direct/.asmond-install.json").write_text("{}")
        with mock.patch.object(asmond, "__file__", str(release / "asmond.py")), mock.patch.object(asmond.subprocess, "call", return_value=0) as call, mock.patch.object(asmond, "ensure_powermetrics_access") as access:
            self.assertEqual(asmond.main(["--update"]), 0)
            self.assertEqual(call.call_args.args[0], ["/bin/bash", str(release / "install.sh"), "--update", "--prefix", str(self.base / "direct"), "--python", sys.executable])
            access.assert_not_called()
        with mock.patch.object(asmond.subprocess, "call") as call, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(asmond.main(["--update"]), 1)
            call.assert_not_called()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            asmond.main(["--update", "--remove-settings"])

    def test_real_shell_bootstrap_installs_local_archive_without_network_or_homebrew_writes(self):
        archive, digest, version = self.package()
        result = subprocess.run(["/bin/bash", str(self.root / "install.sh"), "--yes", "--allow-shadow",
                                 "--prefix", str(self.prefix), "--bin-dir", str(self.bin_dir),
                                 "--python", sys.executable, "--archive", str(archive), "--sha256", digest, "--version", version],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Installed Asmond " + version, result.stdout)
        self.assertTrue((self.bin_dir / "asmond").is_file())
        self.assertTrue((self.root / "install.sh").is_file())

    @unittest.skipUnless(hasattr(os, "forkpty"), "requires a real controlling terminal")
    def test_confirmation_reads_and_writes_a_real_nonseekable_terminal(self):
        script = (self.root / "install.sh").read_text()
        engine = script.split("<<'ASMOND_INSTALLER_PY'\n", 1)[1].rsplit("\nASMOND_INSTALLER_PY", 1)[0]
        child = self.base / "terminal-check.py"
        child.write_text(
            "namespace = {'__name__': 'installer_terminal_test'}\n"
            f"exec(compile({engine!r}, 'installer', 'exec'), namespace)\n"
            "assert namespace['confirm']('Approve?') is True\n"
            "assert namespace['ask']('Default?', 'kept') == 'kept'\n"
            "assert namespace['confirm']('Decline?') is False\n"
            "print('TERMINAL_CHECK_OK', flush=True)\n"
        )
        # Fork only in this fresh helper process, before any threads exist. The
        # child owns a real /dev/tty even when the test runner has piped stdin.
        harness = r'''
import os, pty, select, signal, sys, time
pid, terminal = pty.fork()
if pid == 0:
    os.execv(sys.executable, [sys.executable, '-I', sys.argv[1]])
output = bytearray()
reaped = False
try:
    for prompt, answer in ((b'Approve? [y/N]', b'yes\n'), (b'Default?', b'\n'), (b'Decline? [y/N]', b'no\n')):
        deadline = time.monotonic() + 5
        while prompt not in output:
            assert time.monotonic() < deadline, bytes(output)
            if select.select([terminal], [], [], .05)[0]:
                data = os.read(terminal, 65536)
                assert data, bytes(output)
                output.extend(data)
        os.write(terminal, answer)
    deadline = time.monotonic() + 5
    while b'TERMINAL_CHECK_OK' not in output:
        assert time.monotonic() < deadline, bytes(output)
        if select.select([terminal], [], [], .05)[0]:
            data = os.read(terminal, 65536)
            assert data, bytes(output)
            output.extend(data)
    _, status = os.waitpid(pid, 0)
    reaped = True
    assert os.waitstatus_to_exitcode(status) == 0, bytes(output)
    print('TERMINAL_CHECK_OK')
finally:
    if not reaped:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)
    os.close(terminal)
'''
        result = subprocess.run([sys.executable, "-I", "-c", harness, str(child)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("TERMINAL_CHECK_OK", result.stdout)

    def test_failed_activation_keeps_the_previous_command_usable(self):
        self.install(self.arguments())
        newer = self.package(self.newer_version)
        with mock.patch.object(self.installer, "activate", side_effect=OSError("simulated activation failure")):
            with self.assertRaises(OSError):
                self.install(self.arguments(newer, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")
        result = subprocess.run([str(self.bin_dir / "asmond"), "--version"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.stdout, f"Asmond {asmond.VERSION}\n")
        self.assertFalse((self.prefix / ".install.lock").exists())

    def test_failed_first_install_can_retry_same_prefix(self):
        args = self.arguments()
        blocked = self.base / "regular file"
        blocked.write_text("keep me")
        with self.assertRaises(self.installer.InstallError):
            self.install(argparse.Namespace(**{**vars(args), "bin_dir": str(blocked / "bin")}))
        self.assertFalse(self.prefix.exists())
        self.assertEqual(blocked.read_text(), "keep me")

        atomic_file = self.installer.atomic_file

        def fail_metadata(path, *values, **kwargs):
            if path.name == ".asmond-install.json":
                raise OSError("simulated metadata write failure")
            return atomic_file(path, *values, **kwargs)

        with mock.patch.object(self.installer, "atomic_file", side_effect=fail_metadata):
            with self.assertRaisesRegex(OSError, "metadata write failure"):
                self.install(args)
        self.assertEqual(list(self.prefix.iterdir()), [])
        self.assertFalse((self.bin_dir / "asmond").exists())
        self.install(args)
        self.assertEqual(self.installer.read_installation(self.prefix)[1], asmond.VERSION)

    def test_first_install_signals_cannot_break_activation_or_leave_lock(self):
        args = self.arguments()
        activate = self.installer.activate
        previous_int = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous_int)
        previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        try:
            for signum in (signal.SIGINT, signal.SIGTERM):
                for after in (False, True):
                    with self.subTest(signum=signum, after=after):
                        self.prefix = self.base / f"prefix-{signum}-{after}"
                        self.bin_dir = self.base / f"bin-{signum}-{after}"
                        args.prefix, args.bin_dir = str(self.prefix), str(self.bin_dir)

                        def interrupted(*values):
                            if not after:
                                signal.raise_signal(signum)
                            activate(*values)
                            if after:
                                signal.raise_signal(signum)

                        error = KeyboardInterrupt if signum == signal.SIGINT else SystemExit
                        with mock.patch.object(self.installer, "activate", side_effect=interrupted):
                            with self.assertRaises(error):
                                self.install(args)
                        self.assertEqual(self.installer.read_installation(self.prefix)[1], asmond.VERSION)
                        self.assertTrue((self.bin_dir / "asmond").is_file())
                        self.assertFalse((self.prefix / ".install.lock").exists())
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_unsafe_launcher_path_is_rejected_before_install_and_on_update(self):
        args = self.arguments()
        shared = self.base / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        for folder in (shared, shared / "bin"):
            with self.subTest(folder=folder), self.assertRaisesRegex(self.installer.InstallError, "Unsafe"):
                self.install(argparse.Namespace(**{**vars(args), "bin_dir": str(folder)}))
            self.assertFalse((folder / "asmond").exists())
            self.assertFalse(self.prefix.exists())
        self.install(args)
        self.bin_dir.chmod(0o777)
        args.update = True
        with self.assertRaisesRegex(self.installer.InstallError, "Unsafe"):
            self.install(args)
        self.assertEqual(self.installer.read_installation(self.prefix)[1], asmond.VERSION)

    def test_installer_checks_native_acls_on_directories_and_launcher(self):
        args = self.arguments()

        def acl(path, entry):
            subprocess.run(["/bin/chmod", "+a", entry, str(path)], check=True, capture_output=True)
            self.addCleanup(subprocess.run, ["/bin/chmod", "-N", str(path)], check=True, capture_output=True)

        shared = self.base / "shared-acl"
        shared.mkdir(mode=0o700)
        acl(shared, "everyone allow search,add_file,delete_child")
        self.assertEqual(shared.stat().st_mode & 0o777, 0o700)
        for folder in (shared, shared / "bin"):
            with self.subTest(folder=folder), self.assertRaisesRegex(self.installer.InstallError, "Unsafe macOS ACL"):
                self.install(argparse.Namespace(**{**vars(args), "bin_dir": str(folder)}))
            self.assertFalse(self.prefix.exists())
            self.assertFalse((folder / "asmond").exists())

        self.bin_dir.mkdir(mode=0o700)
        acl(self.bin_dir, "everyone allow read,search")
        acl(self.bin_dir, "everyone deny delete")
        self.install(args)
        launcher = self.bin_dir / "asmond"
        acl(launcher, "everyone allow write")
        args.update = True
        with self.assertRaisesRegex(self.installer.InstallError, "Unsafe macOS ACL"):
            self.install(args)
        self.assertEqual(self.installer.read_installation(self.prefix)[1], asmond.VERSION)

    def test_truncated_gzip_with_matching_hash_is_a_controlled_error(self):
        path = self.base / "truncated.tar.gz"
        data = gzip.compress(b"example")[:-1]
        path.write_bytes(data)
        args = ["--yes", "--allow-shadow", "--prefix", str(self.prefix), "--bin-dir", str(self.bin_dir),
                "--version", asmond.VERSION, "--archive", str(path), "--sha256", hashlib.sha256(data).hexdigest()]
        with contextlib.redirect_stderr(io.StringIO()) as errors, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.installer.main(args), 1)
        self.assertIn("Invalid or incomplete gzip", errors.getvalue())
        self.assertFalse(self.prefix.exists())

    def test_curl_enforces_https_and_bounded_failed_downloads_remain_unusable(self):
        target = self.base / "download"
        with mock.patch.object(self.installer.subprocess, "run") as run:
            with self.assertRaisesRegex(self.installer.InstallError, "HTTPS"):
                self.installer.curl_download("http://example.com/file", target, 100)
            run.assert_not_called()
        target.write_bytes(b"too large")
        with mock.patch.object(self.installer.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            with self.assertRaisesRegex(self.installer.InstallError, "size limit"):
                self.installer.curl_download("https://github.com/Fxxrz/asmond/test", target, 2)
            command = run.call_args.args[0]
            self.assertIn("--fail", command)
            self.assertIn("--proto-redir", command)
            self.assertEqual(command[command.index("--proto-redir") + 1], "=https")

    def test_same_version_rerun_can_configure_path_and_profile_failures_do_not_break_install(self):
        args = self.arguments()
        self.install(args)
        with mock.patch.object(self.installer, "add_path") as add_path:
            self.install(self.arguments((Path(args.archive), args.sha256, args.version), add_path=True))
            add_path.assert_called_once_with(self.bin_dir)
        newer = self.package(self.newer_version)
        with mock.patch.object(self.installer, "add_path", side_effect=self.installer.InstallError("symlinked profile")):
            self.install(self.arguments(newer, update=True, add_path=True))
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)


class SudoExitTests(IsolatedTestCase):
    def test_menu_option_toggles_and_persists_without_a_new_shortcut(self):
        keys = PresentationPreferenceTests.menu_keys("revoke_sudo_on_exit") + [ord("m"), ord("q")]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            result = ProcessRunLoopSafetyTests().run_process_loop(
                [{"key": key} for key in keys], persist_path=path,
                initial={"revoke_sudo_on_exit": False},
            )
            self.assertTrue(result["args"].revoke_sudo_on_exit)
            self.assertTrue(asmond_settings.load_settings(path, asmond.settings_schema())["revoke_sudo_on_exit"])
        result = ProcessRunLoopSafetyTests().run_process_loop(
            [{"key": key} for key in keys], initial={"revoke_sudo_on_exit": True},
        )
        self.assertFalse(result["args"].revoke_sudo_on_exit)
        args = result["args"]
        value = asmond.menu_value_text("revoke_sudo_on_exit", args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery")
        self.assertEqual(value, "off")

    def test_revocation_is_noninteractive_and_uses_only_the_current_timestamp(self):
        with mock.patch.object(asmond.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"", b"")) as run:
            self.assertIsNone(asmond.revoke_sudo_credentials())
        command = run.call_args.args[0]
        options = run.call_args.kwargs
        self.assertEqual(command, ["/usr/bin/sudo", "-k"])
        self.assertIs(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(options["env"]["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
        self.assertEqual(options["timeout"], asmond.SUDO_COMMAND_TIMEOUT)
        self.assertTrue(options["capture_output"])
        self.assertFalse(options["check"])

    def test_revocation_failures_are_explicit(self):
        for result, expected in (
            (subprocess.CompletedProcess([], 1, b"", b"permission denied"), "permission denied"),
            (subprocess.CompletedProcess([], 2, b"", b""), "sudo exited with 2"),
            (subprocess.TimeoutExpired("sudo", 8), "may remain valid"),
            (OSError("fixture unavailable"), "fixture unavailable"),
        ):
            with self.subTest(result=result), mock.patch.object(asmond.subprocess, "run") as run:
                if isinstance(result, Exception):
                    run.side_effect = result
                else:
                    run.return_value = result
                self.assertIn(expected, asmond.revoke_sudo_credentials())

    @contextlib.contextmanager
    def dashboard(self, *, enabled=True, mock_mode=False, needs_sudo=True):
        args = argparse.Namespace(interval=.7, mock=mock_mode, history=None, revoke_sudo_on_exit=enabled)
        events = []
        session = mock.Mock()
        session.stop.side_effect = lambda: events.append("stop")
        session.revoke_sudo.side_effect = lambda: events.append("revoke")
        with (mock.patch.object(asmond, "DashboardSession", return_value=session),
              mock.patch.object(asmond, "powermetrics_needs_sudo", return_value=needs_sudo),
              mock.patch.object(asmond, "ensure_powermetrics_access", side_effect=lambda _: events.append("access")) as access,
              mock.patch.object(asmond.curses, "wrapper", side_effect=lambda *a: events.append("ui")) as wrapper):
            yield args, session, events, access, wrapper

    def test_dashboard_revokes_after_shutdown_and_returns_failure_when_it_cannot(self):
        for error in (None, "fixture timestamp still valid"):
            with self.subTest(error=error), self.dashboard() as (args, session, events, _, wrapper):
                def revoke():
                    events.append("revoke")
                    return error
                session.revoke_sudo.side_effect = revoke
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(asmond.run_dashboard(args), 1 if error else 0)
                self.assertEqual(events, ["access", "ui", "stop", "revoke"])
                wrapper.assert_called_once_with(asmond.run_curses, args, session)
                if error:
                    self.assertIn(error, stderr.getvalue())
                else:
                    self.assertEqual(stderr.getvalue(), "")

    def test_startup_screen_interrupt_and_shutdown_errors_still_attempt_safe_revocation(self):
        for where, error in (("access", SystemExit(1)), ("ui", asmond.curses.error("fixture screen setup")),
                             ("ui", KeyboardInterrupt()), ("stop", RuntimeError("fixture cleanup"))):
            with self.subTest(where=where), self.dashboard() as (args, session, events, access, wrapper):
                operation = {"access": access, "ui": wrapper, "stop": session.stop}[where]
                def fail(*_args):
                    events.append(where)
                    raise error
                operation.side_effect = fail
                with self.assertRaises(type(error)):
                    asmond.run_dashboard(args)
                self.assertEqual(events[-2:], ["stop", "revoke"])
                if where == "access":
                    wrapper.assert_not_called()

    def test_disabled_mock_and_root_sessions_do_not_revoke(self):
        for options in ({"enabled": False}, {"mock_mode": True}, {"needs_sudo": False}):
            with self.subTest(options=options), self.dashboard(**options) as (args, session, events, _, _):
                self.assertEqual(asmond.run_dashboard(args), 0)
                session.revoke_sudo.assert_not_called()
                self.assertEqual(events[-1], "stop")

    def test_non_dashboard_dispatch_does_not_use_tui_exit_policy(self):
        import asmond_record

        with (mock.patch.object(asmond, "load_settings", return_value={"revoke_sudo_on_exit": True}),
              mock.patch.object(asmond, "run_dashboard") as dashboard,
              mock.patch.object(asmond, "run_probe", return_value=0) as probe,
              mock.patch.object(asmond_record, "run_record", return_value=0) as record):
            self.assertEqual(asmond.main(["probe", "--mock"]), 0)
            self.assertEqual(asmond.main(["record", "--mock"]), 0)
            probe.assert_called_once()
            record.assert_called_once()
            dashboard.assert_not_called()

    def test_session_refuses_revocation_until_both_privileged_users_are_confirmed_stopped(self):
        session = asmond.DashboardSession(.7, False, asmond.History(20))
        keeper = mock.Mock()
        session.sudo_keeper = keeper
        with mock.patch.object(asmond, "revoke_sudo_credentials", return_value=None) as revoke:
            keeper.stop.return_value = False
            self.assertIn("keepalive did not stop", session.revoke_sudo())
            keeper.stop.side_effect = OSError("fixture wait failed")
            self.assertIn("keepalive shutdown failed", session.revoke_sudo())
            keeper.stop.side_effect = None
            keeper.stop.return_value = True
            for kind in ("stream", "worker"):
                setattr(session.sampler, kind, object())
                self.assertIn("sampler shutdown was not confirmed", session.revoke_sudo())
                setattr(session.sampler, kind, None)
            revoke.assert_not_called()
            self.assertIsNone(session.revoke_sudo())
            revoke.assert_called_once()
            keeper.stop.assert_called_with(timeout=asmond.SUDO_COMMAND_TIMEOUT + 1)

    def test_keepalive_noninteractive_success_and_failure_keep_no_finished_child(self):
        for code, stderr, expected in ((0, b"", (True, "")), (1, b"not cached", (False, "not cached")),
                                       (2, b"", (False, "sudo exited with 2"))):
            with self.subTest(code=code):
                proc = mock.Mock(returncode=code)
                proc.communicate.return_value = (None, stderr)
                context = mock.MagicMock()
                context.__enter__.return_value = proc
                with mock.patch.object(asmond.subprocess, "Popen", return_value=context) as popen:
                    keeper = asmond.SudoKeeper()
                    self.assertEqual(keeper._refresh(), expected)
                self.assertIsNone(keeper.process)
                self.assertEqual(popen.call_args.args[0], [asmond.SUDO_PATH, "-n", "-v"])
                self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(popen.call_args.kwargs["env"]["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
                proc.communicate.assert_called_once_with(timeout=asmond.SUDO_COMMAND_TIMEOUT)

    def test_exited_reader_cannot_hide_a_still_running_privileged_sampler(self):
        session = asmond.DashboardSession(.7, False, asmond.History(20))
        stream = asmond.PowerMetricsStream(700, include_temperatures=False)
        proc = mock.Mock(returncode=None)
        proc.poll.return_value = None
        stream.proc = proc
        session.sampler.stream = stream
        session.sudo_keeper = mock.Mock()
        session.sudo_keeper.stop.return_value = True
        with (mock.patch.object(stream, "stop") as stop,
              mock.patch.object(asmond, "revoke_sudo_credentials", return_value=None) as revoke):
            session.stop()
            self.assertTrue(session.sampler.retiring)
            self.assertIs(session.sampler.stream, stream)
            self.assertIn("sampler shutdown was not confirmed", session.revoke_sudo())
            revoke.assert_not_called()
            proc.poll.return_value = 0
            session.stop()
            self.assertIsNone(session.sampler.stream)
            self.assertFalse(session.sampler.retiring)
            self.assertIsNone(session.revoke_sudo())
            self.assertEqual(stop.call_count, 2)
            revoke.assert_called_once()

    def test_keepalive_launch_failure_and_unused_stop(self):
        keeper = asmond.SudoKeeper()
        with mock.patch.object(asmond.subprocess, "Popen", side_effect=OSError("fixture missing sudo")):
            self.assertEqual(keeper._refresh(), (False, "fixture missing sudo"))
        self.assertTrue(keeper.stop())
        with mock.patch.object(asmond, "powermetrics_needs_sudo", return_value=False), mock.patch.object(asmond.threading, "Thread") as thread:
            keeper.start()
        thread.assert_not_called()

    def test_timeout_cannot_release_ownership_or_revoke_ahead_of_a_late_refresh(self):
        waiting, release = threading.Event(), threading.Event()
        events = []
        proc = mock.Mock(returncode=None)
        proc.communicate.side_effect = subprocess.TimeoutExpired("sudo", 8)
        context = mock.MagicMock()
        context.__enter__.return_value = proc
        def wait_for_child(*_args):
            waiting.set()
            release.wait(3)
            events.append("child exited")
            proc.returncode = 0
        context.__exit__.side_effect = wait_for_child
        session = asmond.DashboardSession(.7, False, asmond.History(20))
        keeper = session.sudo_keeper
        original_stop = keeper.stop
        with (mock.patch.object(asmond.subprocess, "Popen", return_value=context) as popen,
              mock.patch.object(asmond, "powermetrics_needs_sudo", return_value=True),
              mock.patch.object(asmond, "revoke_sudo_credentials", side_effect=lambda: events.append("revoked")) as revoke):
            try:
                keeper.start()
                self.assertTrue(waiting.wait(1))
                self.assertFalse(original_stop(timeout=.01))
                self.assertIs(keeper.process, proc)
                with mock.patch.object(keeper, "stop", side_effect=lambda timeout: original_stop(.01)):
                    self.assertIn("not revoked", session.revoke_sudo())
                revoke.assert_not_called()
                release.set()
                self.assertTrue(original_stop(timeout=1))
                self.assertIsNone(session.revoke_sudo())
                self.assertEqual(events, ["child exited", "revoked"])
                popen.assert_called_once()
            finally:
                release.set()
                self.assertTrue(original_stop(timeout=1))

    def test_failed_child_wait_retains_process_even_after_keepalive_thread_exits(self):
        keeper = asmond.SudoKeeper()
        proc = mock.Mock(returncode=None)
        proc.communicate.side_effect = OSError("fixture communication failure")
        proc.poll.return_value = None
        context = mock.MagicMock()
        context.__enter__.return_value = proc
        context.__exit__.side_effect = OSError("fixture wait failure")
        with mock.patch.object(asmond.subprocess, "Popen", return_value=context) as popen:
            keeper._run()
        popen.assert_called_once()
        self.assertIs(keeper.process, proc)
        self.assertIn("wait failure", keeper.last_error)
        self.assertFalse(keeper.stop())
        proc.poll.return_value = 0
        self.assertTrue(keeper.stop())

    def test_late_gpu_probe_worker_blocks_revocation_until_shutdown_is_confirmed(self):
        entered, release = threading.Event(), threading.Event()
        events = []
        def late_probe():
            entered.set()
            release.wait(3)
            events.append("probe finished")
        class SlowWorker(threading.Thread):
            def join(self, timeout=None):
                self.requested_timeout = timeout
                super().join(timeout=min(timeout or 0, .01))
        session = asmond.DashboardSession(.7, False, asmond.History(20))
        session.sudo_keeper = mock.Mock()
        session.sudo_keeper.stop.return_value = True
        worker = SlowWorker(target=late_probe)
        session.side_workers.append(worker)
        with mock.patch.object(asmond, "revoke_sudo_credentials", side_effect=lambda: events.append("revoked")) as revoke:
            try:
                worker.start()
                self.assertTrue(entered.wait(1))
                session.stop()
                self.assertEqual(worker.requested_timeout, 2.5)
                self.assertEqual(session.side_workers, [worker])
                self.assertIn("side worker shutdown was not confirmed", session.revoke_sudo())
                revoke.assert_not_called()
                release.set()
                threading.Thread.join(worker, timeout=1)
                session.stop()
                self.assertFalse(session.side_workers)
                self.assertIsNone(session.revoke_sudo())
                self.assertEqual(events, ["probe finished", "revoked"])
            finally:
                release.set()
                threading.Thread.join(worker, timeout=1)
                session.stop()


class DashboardOwnershipTests(IsolatedTestCase):
    @contextlib.contextmanager
    def environment(self, *, mock_mode=True):
        clock, streams, threads = [100.0], [], []
        class Stream:
            stop_calls = 0
            failure = None
            pending = ()
            def __init__(self, interval):
                self.interval = interval
                streams.append(self)
            def samples(self):
                yield from self.pending
            def stop(self):
                self.stop_calls += 1
                if self.failure:
                    failure, self.failure = self.failure, None
                    raise failure
        class Thread:
            failure_at = 0
            joined = ()
            def __init__(self, target=None, args=(), **kwargs):
                self.target, self.args = target, args
                self.number = len(threads) + 1
                self.started = False
                threads.append(self)
            def start(self):
                if self.number == self.failure_at:
                    raise RuntimeError("fixture thread start failure")
                self.started = True
            @property
            def ident(self):
                return self.number if self.started else None
            def is_alive(self):
                return self.started and not self.joined
            def join(self, **kwargs):
                if not self.started:
                    raise RuntimeError("cannot join thread before it is started")
                self.joined = kwargs
        keeper = mock.Mock(last_error="")
        with contextlib.ExitStack() as stack:
            stack.enter_context(forbid_live_readers())
            stack.enter_context(mock.patch.object(asmond.time, "monotonic", side_effect=lambda: clock[0]))
            stack.enter_context(mock.patch.object(asmond, "MockStream", Stream))
            stack.enter_context(mock.patch.object(asmond, "PowerMetricsStream", Stream))
            stack.enter_context(mock.patch.object(asmond.threading, "Thread", Thread))
            stack.enter_context(mock.patch.object(asmond, "SudoKeeper", return_value=keeper))
            session = asmond.DashboardSession(1, mock_mode, asmond.History(100))
            try:
                yield session, clock, streams, threads, keeper
            finally:
                session.stop()

    @staticmethod
    def sample(at, *, power=1000, cpu=15, frequency=3200):
        return asmond.MetricSample(
            telemetry_source="intel", cpu_power_mw=power, cpu_usage_pct=cpu,
            cpu_usage_source="powermetrics", p_freq_mhz=frequency, received_at=at,
        )

    def test_reader_guard_detects_a_call_even_when_its_exception_was_caught(self):
        with self.assertRaises(AssertionError):
            with forbid_live_readers():
                try:
                    asmond.read_cpu_load_snapshot()
                except AssertionError:
                    pass

    def test_observation_deadlines_reject_future_nonfinite_and_missing_times(self):
        for stamp, now, expected in ((100, 105, True), (100, 105.001, False), (101, 100, False),
                                     (None, 100, False), (float("nan"), 100, False), (float("inf"), 100, False)):
            with self.subTest(stamp=stamp, now=now):
                self.assertEqual(asmond.observation_is_fresh(stamp, now, 5), expected)
        self.assertTrue(asmond.ChargeObservation(received_at=101).expired(100, 5))

    def test_generation_retirement_rejects_late_samples_and_eof(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler = session.sampler
            old_queue = sampler.sample_queue
            old_pump = threads[0]
            old_stream = streams[0]
            sampler.restart(2)
            old_stream.pending = [self.sample(100, power=99999)]
            old_pump.target(*old_pump.args)
            self.assertTrue(old_queue.empty())
            self.assertIsNone(sampler.poll())
            self.assertIsNone(sampler.latest)
            self.assertFalse(sampler.restart_pending)
            self.assertEqual(old_stream.stop_calls, 1)
            sampler.sample_queue.put(self.sample(100, power=2000))
            sampler.poll()
            self.assertEqual(sampler.latest.cpu_power_mw, 2000)
            session.stop()
            streams[-1].pending = [self.sample(100, power=99999)]
            threads[3].target(*threads[3].args)
            self.assertTrue(sampler.sample_queue.empty())
            self.assertIsNone(sampler.poll())
            self.assertEqual(sampler.latest.cpu_power_mw, 2000)
            self.assertEqual([s.stop_calls for s in streams], [1, 1])

    def test_restart_never_renews_an_old_measurement_or_active_alert(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler = session.sampler
            sampler.sample_queue.put(replace(self.sample(100), temp_max_c=95, throttled=True))
            sampler.poll()
            clock[0] = 104
            sampler.restart(1)
            self.assertEqual(sampler.latest.temp_max_c, 95)
            clock[0] = 106
            sampler.poll()
            self.assertIsNone(sampler.latest.cpu_power_mw)
            self.assertIsNone(sampler.latest.temp_max_c)
            self.assertIsNone(sampler.latest.throttled)
            self.assertEqual(sampler.last_good_sample_at, 100)
            sampler.sample_queue.put(self.sample(106, power=0, cpu=0))
            sampler.poll()
            self.assertEqual(sampler.latest.cpu_power_mw, 0)
            self.assertFalse(sampler.latest_stale)
            self.assertFalse(sampler.restart_pending)

    def test_retired_reader_waits_for_child_exit_before_manual_or_eof_restart(self):
        for trigger in ("interval", "eof"):
            with self.subTest(trigger=trigger), self.environment() as (session, clock, streams, threads, _keeper):
                session.start()
                sampler = session.sampler
                old_stream, old_worker = streams[0], threads[0]
                old_stream.shutdown_complete = False
                if trigger == "interval":
                    sampler.restart(2)
                else:
                    sampler.events.put((sampler.generation, "stopped"))
                    sampler.poll()
                    clock[0] = sampler.retry.retry_at
                    sampler.poll()
                for _ in range(3):
                    self.assertIn("waiting for previous process", sampler.poll())
                    self.assertTrue(old_worker.joined)
                    self.assertIs(sampler.stream, old_stream)
                    self.assertTrue(sampler.retiring)
                    self.assertTrue(sampler.restart_pending)
                    self.assertEqual(len(streams), 1)
                old_stream.shutdown_complete = True
                self.assertEqual(sampler.poll(), "restarting sampler")
                self.assertFalse(sampler.retiring)
                self.assertFalse(sampler.restart_pending)
                self.assertEqual(len(streams), 2)
                self.assertEqual(streams[1].interval, 2000 if trigger == "interval" else 1000)
                self.assertIsNone(sampler.poll())
                self.assertEqual(len(streams), 2)

    def test_known_eof_after_final_sample_retains_retry_and_native_fallback(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler = session.sampler
            sampler.sample_queue.put(self.sample(100))
            sampler.poll()
            clock[0] = 100.1
            sampler.set_cpu_usage(80, 100.1)
            sampler.events.put((sampler.generation, "stopped"))
            sampler.poll()
            retry_at = sampler.retry.retry_at
            clock[0] = 100.2
            sampler.sample_queue.put(self.sample(100.2, cpu=20))
            sampler.poll()
            self.assertEqual(sampler.latest.cpu_usage_pct, 80)
            clock[0] = 100.3
            sampler.set_cpu_usage(None, 100.3)
            self.assertEqual((sampler.latest.cpu_usage_pct, sampler.latest.cpu_usage_source), (20, "powermetrics"))
            self.assertTrue(sampler.restart_pending)
            self.assertEqual(sampler.retry.retry_at, retry_at)
            clock[0] = retry_at
            sampler.poll()
            self.assertEqual(len(streams), 2)

    def test_interrupt_after_actual_side_start_retains_worker_until_joined(self):
        entered, release = threading.Event(), threading.Event()
        real_thread = threading.Thread
        workers = []

        def blocked(*_args):
            entered.set()
            release.wait(5)

        class InterruptingThread(real_thread):
            def start(self):
                super().start()
                if not entered.wait(1):
                    raise RuntimeError("fixture worker did not enter")
                raise KeyboardInterrupt("after actual start")

            def join(self, timeout=None):
                self.requested_timeout = timeout
                super().join(timeout=min(timeout or 0, .01))

        session = asmond.DashboardSession(.7, True, asmond.History(20))
        with (mock.patch.object(session.sampler, "start"), mock.patch.object(session.sampler, "stop"),
              mock.patch.object(asmond, "side_metrics_worker", blocked),
              mock.patch.object(asmond.threading, "Thread", side_effect=lambda **kw: workers.append(InterruptingThread(**kw)) or workers[-1])):
            try:
                with self.assertRaisesRegex(KeyboardInterrupt, "after actual start"):
                    session.start()
                worker = workers[0]
                self.assertTrue(session.side_stop.is_set())
                self.assertTrue(worker.is_alive())
                self.assertEqual(session.side_workers, [worker])
                self.assertEqual(worker.requested_timeout, 2.5)
                release.set()
                real_thread.join(worker, timeout=1)
                session.stop()
                self.assertFalse(session.side_workers)
            finally:
                release.set()
                for worker in workers:
                    real_thread.join(worker, timeout=1)
                session.stop()

    def test_cancelled_start_without_identity_remains_owned_for_later_cleanup(self):
        with self.environment() as (session, _clock, _streams, threads, _keeper):
            original_start = asmond.threading.Thread.start

            def interrupted(worker):
                if worker.number == 2:
                    raise KeyboardInterrupt("start not acknowledged")
                original_start(worker)

            with mock.patch.object(asmond.threading.Thread, "start", interrupted):
                with self.assertRaisesRegex(KeyboardInterrupt, "not acknowledged"):
                    session.start()
            pending = threads[1]
            self.assertFalse(pending.started)
            self.assertFalse(pending.joined)
            self.assertEqual(session.side_workers, [pending])
            session.stop()
            self.assertEqual(session.side_workers, [pending])
            # A native start interrupted before its acknowledgement can still
            # acquire an identity later. The owner must then join that thread.
            pending.started = True
            session.stop()
            self.assertTrue(pending.joined)
            self.assertFalse(session.side_workers)

    def test_interrupt_after_side_registration_does_not_start_or_join_it(self):
        class InterruptingRegistry(list):
            def append(self, worker):
                super().append(worker)
                raise KeyboardInterrupt("after registration")

        with self.environment() as (session, _clock, _streams, threads, _keeper):
            session.side_workers = InterruptingRegistry()
            with self.assertRaisesRegex(KeyboardInterrupt, "after registration"):
                session.start()
            self.assertFalse(threads[1].started)
            self.assertFalse(threads[1].joined)
            self.assertEqual(session.side_workers, [threads[1]])
            self.assertTrue(session.side_stop.is_set())

    def test_interrupted_main_start_keeps_pending_thread_identity_owned(self):
        with self.environment() as (session, _clock, streams, threads, _keeper):
            with mock.patch.object(asmond.threading.Thread, "start", side_effect=KeyboardInterrupt("pending main start")):
                with self.assertRaisesRegex(KeyboardInterrupt, "pending main"):
                    session.start()
            pending = threads[0]
            self.assertIs(session.sampler.worker, pending)
            self.assertIs(session.sampler.stream, streams[0])
            self.assertTrue(session.sampler.retiring)
            self.assertFalse(pending.joined)
            pending.started = True
            session.stop()
            self.assertTrue(pending.joined)
            self.assertIsNone(session.sampler.worker)
            self.assertIsNone(session.sampler.stream)

    def test_published_identity_is_not_yet_a_main_or_side_start_acknowledgement(self):
        for number in (1, 2):
            with self.subTest(worker=number), self.environment() as (session, _clock, _streams, threads, _keeper):
                original_start = asmond.threading.Thread.start

                def start(worker):
                    if worker.number == number:
                        worker.identity_published = True
                        raise KeyboardInterrupt("identity before acknowledgement")
                    original_start(worker)

                identity = property(lambda worker: worker.number if worker.started or getattr(worker, "identity_published", False) else None)
                with (mock.patch.object(asmond.threading.Thread, "start", start),
                      mock.patch.object(asmond.threading.Thread, "ident", identity)):
                    with self.assertRaisesRegex(KeyboardInterrupt, "before acknowledgement"):
                        session.start()
                    pending = threads[number - 1]
                    self.assertFalse(pending.joined)
                    if number == 1:
                        self.assertIs(session.sampler.worker, pending)
                    else:
                        self.assertIn(pending, session.side_workers)
                    pending.started = True
                    session.stop()
                    self.assertTrue(pending.joined)

    def test_main_stop_error_is_not_suppressed_by_a_join_timeout(self):
        with self.environment() as (session, _clock, streams, threads, _keeper):
            session.start()
            streams[0].failure = RuntimeError("first stop failure")
            with mock.patch.object(threads[0], "join", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "first stop failure"):
                    session.stop()
            self.assertIs(session.sampler.worker, threads[0])
            self.assertTrue(session.sampler.retiring)
            self.assertFalse(session.side_workers)

    def test_main_stop_preserves_first_failure_when_join_also_fails(self):
        with self.environment() as (session, _clock, streams, threads, _keeper):
            session.start()
            streams[0].failure = RuntimeError("first stop failure")
            with mock.patch.object(threads[0], "join", side_effect=RuntimeError("later join failure")):
                with self.assertRaisesRegex(RuntimeError, "first stop failure"):
                    session.stop()
            self.assertIs(session.sampler.worker, threads[0])
            self.assertFalse(session.side_workers)

    def test_partial_start_failure_stops_all_successfully_started_owned_workers(self):
        with self.environment(mock_mode=False) as (session, clock, streams, threads, keeper):
            # Sampler starts, then the first side worker. The second side start fails.
            with mock.patch.object(asmond.threading.Thread, "failure_at", 3):
                with self.assertRaisesRegex(RuntimeError, "thread start failure"):
                    session.start()
            self.assertTrue(session.side_stop.is_set())
            self.assertTrue(session.sampler.closed)
            self.assertEqual(streams[0].stop_calls, 1)
            self.assertTrue(threads[0].joined)
            self.assertTrue(threads[1].joined)
            self.assertFalse(threads[2].joined)
            keeper.start.assert_called_once()
            keeper.stop.assert_called_once()
            with self.assertRaises(RuntimeError):
                session.start()

    def test_stop_failure_still_closes_other_workers_and_keeps_failed_child_owned(self):
        with self.environment(mock_mode=False) as (session, clock, streams, threads, keeper):
            session.start()
            streams[0].failure = OSError("fixture stop failure")
            with self.assertRaisesRegex(OSError, "stop failure"):
                session.stop()
            self.assertTrue(session.side_stop.is_set())
            self.assertTrue(session.sampler.closed)
            self.assertIs(session.sampler.stream, streams[0])
            self.assertTrue(all(t.joined for t in threads))
            keeper.stop.assert_called_once()
            session.stop()
            self.assertIsNone(session.sampler.stream)
            self.assertEqual(streams[0].stop_calls, 2)

    def test_cleanup_attempts_other_joins_after_one_fails_and_retains_ownership(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            failed = threads[1]
            with mock.patch.object(failed, "join", side_effect=RuntimeError("fixture join failure")):
                with self.assertRaisesRegex(RuntimeError, "join failure"):
                    session.stop()
            self.assertEqual(session.side_workers, [failed])
            self.assertTrue(threads[2].joined)
            self.assertTrue(session.sampler.closed)
            keeper.stop.assert_called_once()
            session.stop()
            self.assertFalse(session.side_workers)
            self.assertTrue(failed.joined)

    def test_keepalive_stop_error_cannot_bypass_side_worker_cleanup(self):
        with self.environment(mock_mode=False) as (session, clock, streams, threads, keeper):
            session.start()
            keeper.stop.side_effect = [RuntimeError("fixture keepalive failure"), None, None]
            with self.assertRaisesRegex(RuntimeError, "keepalive failure"):
                session.stop()
            self.assertTrue(all(t.joined for t in threads))
            self.assertFalse(session.side_workers)
            self.assertTrue(session.sampler.closed)

    def test_timed_out_join_retains_worker_for_a_later_stop(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            slow = threads[1]
            with mock.patch.object(slow, "join", return_value=None) as join:
                session.stop()
                join.assert_called_once_with(timeout=2.5)
            self.assertEqual(session.side_workers, [slow])
            self.assertTrue(slow.is_alive())
            self.assertTrue(session.side_stop.is_set())
            session.stop()
            self.assertFalse(session.side_workers)
            self.assertFalse(slow.is_alive())

    def test_main_join_timeout_never_creates_replacement_waiters(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler, old = session.sampler, threads[0]
            with mock.patch.object(old, "join", return_value=None):
                sampler.restart(2)
                self.assertIs(sampler.worker, old)
                for _ in range(10):
                    sampler.restart(3)
                    self.assertIn("waiting", sampler.poll())
                self.assertEqual(len(streams), 1)
                self.assertEqual(streams[0].stop_calls, 1)
            old.join(timeout=0)
            sampler.poll()
            self.assertEqual(len(streams), 2)
            self.assertEqual(streams[-1].interval, 3000)
            self.assertFalse(sampler.restart_pending)
            current = sampler.worker
            with mock.patch.object(current, "join", return_value=None):
                session.stop()
                self.assertIs(sampler.worker, current)
                self.assertIsNone(sampler.poll())
                self.assertEqual(len(streams), 2)

    def test_clock_gap_invalidates_every_source_and_rejects_old_epoch_without_ui(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler, side = session.sampler, session.metrics
            sampler.sample_queue.put(self.sample(100))
            sampler.poll()
            update = asmond.SideMetricsUpdate(
                memory=asmond.MemoryStats(swap_used_bytes=50), cpu_usage_pct=80,
                io_stats=asmond.IoStats(net_in_bps=123), processes=ProcessRunLoopSafetyTests.process_rows(),
                battery=asmond.BatteryStats(power_mw=-5000), usb_c=asmond.UsbCStats(system_power_w=30, sampled_at=100),
                source_times=dict.fromkeys(("vm", "cpu", "io", "ps", "ioreg"), 100),
            )
            side.apply(update, 1, 0)
            with mock.patch.object(session.poll_state, "observe_clock", return_value=1), mock.patch.object(asmond.SSD_TEMPS, "invalidate") as invalidate:
                self.assertTrue(session.handle_clock_gap(0))
                self.assertFalse(session.handle_clock_gap(0))
            invalidate.assert_called_once()
            self.assertIsNone(sampler.latest.cpu_power_mw)
            self.assertIsNone(side.memory.swap_usage_bytes)
            self.assertIsNone(side.io.net_in_bps)
            self.assertFalse(side.processes)
            self.assertIsNone(side.charge.battery.power_mw)
            side.apply(update, 1, 0)
            self.assertFalse(side.observed_at)
            sampler.sample_queue.put(self.sample(100, power=2000))
            sampler.poll()
            side.apply(asmond.SideMetricsUpdate(cpu_usage_pct=0, recovered=["cpu"], observation_epoch=1), 1, 0)
            self.assertEqual(sampler.latest.cpu_usage_pct, 0)
            self.assertEqual(len(streams), 2)
            session.stop()
            self.assertFalse(session.handle_clock_gap(0))

    def test_expiry_late_failure_and_zero_recovery_need_no_terminal(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler, side = session.sampler, session.metrics
            sampler.sample_queue.put(self.sample(100))
            sampler.poll()
            rows = ProcessRunLoopSafetyTests.process_rows()
            update = asmond.SideMetricsUpdate(
                memory=asmond.MemoryStats(swap_used_bytes=50), cpu_usage_pct=80, cpu_sampled_at=100,
                io_stats=asmond.IoStats(net_in_bps=123), io_sampled_at=100, processes=rows,
                recovered=["vm", "cpu", "io", "ps"],
            )
            side.apply(update, 1, 0)
            clock[0] = 107
            side.expire(1, True, True, 0)
            sampler.sample_queue.put(self.sample(107))
            sampler.poll()
            revision = side.process_revision
            self.assertEqual(sampler.latest.cpu_usage_pct, 15)
            self.assertIsNone(side.memory.swap_usage_bytes)
            self.assertIsNone(side.io.net_in_bps)
            self.assertFalse(side.processes)
            self.assertEqual(set(side.warnings), {"vm", "cpu", "io", "ps"})
            side.apply(update, 1, 0)
            self.assertEqual(sampler.latest.cpu_usage_pct, 15)
            self.assertGreater(side.process_revision, revision)
            side.apply(asmond.SideMetricsUpdate(
                memory=asmond.MemoryStats(swap_used_bytes=0), cpu_usage_pct=0, cpu_sampled_at=107,
                io_stats=asmond.IoStats(net_in_bps=0), io_sampled_at=107, processes=rows,
                recovered=["vm", "cpu", "io", "ps"],
            ), 1, 0)
            self.assertEqual(sampler.latest.cpu_usage_pct, 0)
            self.assertEqual(side.memory.swap_usage_bytes, 0)
            self.assertEqual(side.io.net_in_bps, 0)
            self.assertTrue(side.processes_received)
            self.assertFalse(side.warnings)
            session.stop()
            side.apply(update, 1, 0)
            self.assertEqual(side.memory.swap_usage_bytes, 0)

    def test_charge_key_and_sticky_liquid_survive_stale_reordered_snapshot(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            side = session.metrics
            ports = [asmond_ports.diagnostic_snapshot(label, label, {"LDCM_LiquidDetected": True}) for label in ("USB-C 1", "USB-C 2")]
            side.apply(asmond.SideMetricsUpdate(usb_c=asmond.UsbCStats(diagnostics=ports, sampled_at=100)), 1, 0)
            received, selected = side.apply(asmond.SideMetricsUpdate(
                usb_c=asmond.UsbCStats(diagnostics=list(reversed(ports)), sampled_at=90, system_power_w=30),
            ), 1, 1)
            self.assertTrue(received)
            self.assertEqual(selected, "USB-C 2")
            self.assertEqual(side.charge.resume_port, "USB-C 2")
            self.assertIsNone(side.charge.usb_c.system_power_w)
            self.assertEqual(set(side.charge.liquid_reports), {"USB-C 1", "USB-C 2"})
            args = argparse.Namespace(diagnostic_index=1, cable_port_label="USB-C 1", diagnostic_scroll=5, navigation_focus="process")
            asmond.reconcile_charge_selection(side.charge, args, selected)
            self.assertEqual(args.navigation_focus, "process")
            self.assertEqual(args.diagnostic_index, 0)
            self.assertEqual(args.diagnostic_scroll, 0)

    def test_process_refresh_rejects_inflight_old_rows_without_discarding_other_sources(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            old = asmond.SideMetricsUpdate(processes=ProcessRunLoopSafetyTests.process_rows(), source_times={"ps": 100})
            session.metrics.apply(old, 1, 0)
            clock[0] = 101
            session.request_process_refresh()
            revision = session.poll_state.snapshot()[3]
            session.metrics.apply(asmond.SideMetricsUpdate(
                processes=old.processes, memory=asmond.MemoryStats(swap_used_bytes=123),
                process_gpu_pcts={}, source_times={"ps": 100, "process-gpu": 100, "vm": 101},
            ), 1, 0)
            self.assertFalse(session.metrics.processes)
            self.assertFalse(session.metrics.processes_received)
            self.assertEqual(session.metrics.memory.swap_usage_bytes, 123)
            clock[0] = 102
            session.metrics.apply(asmond.SideMetricsUpdate(processes=old.processes), 1, 0)
            self.assertTrue(session.metrics.processes_received)
            self.assertEqual(session.poll_state.snapshot()[3], revision)

    def test_ui_cleanup_error_cannot_skip_session_shutdown(self):
        original_stop = asmond.DashboardSession.stop
        with mock.patch.object(asmond.DashboardSession, "stop", autospec=True, side_effect=original_stop) as stop, mock.patch.object(
            asmond.GraphMouse, "restore", side_effect=RuntimeError("fixture terminal restore failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "terminal restore failure"):
                ProcessRunLoopSafetyTests().run_process_loop([{"key": ord("q")}])
        self.assertEqual(stop.call_count, 1)
        session = stop.call_args.args[0]
        self.assertTrue(session.sampler.closed)
        self.assertTrue(session.side_stop.is_set())
        self.assertFalse(session.side_workers)

    def test_process_identity_change_invalidates_rows_and_requests_worker_refresh(self):
        for during_confirmation, exited in itertools.product((False, True), repeat=2):
            with self.subTest(during_confirmation=during_confirmation, exited=exited):
                runner = ProcessRunLoopSafetyTests()
                rows = runner.process_rows()
                changed = replace(rows[0], start_time="Wed Nov 18 12:00:00 2026")
                change = {"remove_identity": rows[0].pid} if exited else {"fresh_identity": changed}
                first = {"update": asmond.SideMetricsUpdate(processes=rows), "key": ord("k")}
                frames = [first]
                if during_confirmation:
                    frames.append(dict(change, key=ord("k")))
                else:
                    first.update(change)
                frames.append({"key": ord("q")})
                result = runner.run_process_loop(frames, preferred="cpu")
                self.assertIn("already exited" if exited else "changed; kill cancelled", result["states"][-1]["status"])
                self.assertGreater(result["states"][-1]["poll_revision"], result["states"][0]["poll_revision"])
                self.assertFalse(result["views"][-1]["pids"])
                self.assertFalse(result["args"].inspector_process_received)
                result["kill"].assert_not_called()


class AstraTelemetrySafetyTests(IsolatedTestCase):
    def setUp(self):
        patcher = mock.patch.object(asmond.MemoryBandwidthSampler, "read", return_value=asmond.MemoryBandwidthStats())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_delayed_reads_retain_acquisition_start_and_reset_rate_baselines(self):
        clock, memory_calls, process_calls, waits = [100.0], [], [], []
        stop = mock.Mock(is_set=lambda: False)
        def wait(_timeout):
            waits.append(1)
            clock[0] += 2
            return len(waits) == 2
        stop.wait.side_effect = wait
        def memory():
            if not memory_calls:
                clock[0] += 20
            memory_calls.append(1)
            return asmond.MemoryStats(total_bytes=24 * 1024**3)
        def processes(**_kwargs):
            if not process_calls:
                clock[0] += 20
            process_calls.append(1)
            return ProcessRunLoopSafetyTests.process_rows()
        updates = queue.Queue()
        power = mock.Mock(update=lambda rows: rows)
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                (asmond.time, "monotonic", lambda: clock[0]),
                (asmond.SideMetricsPollState, "observe_clock", lambda self: 0),
                (asmond, "read_memory_stats", memory),
                (asmond, "read_charge_stats", lambda *a, **kw: (asmond.BatteryStats(), asmond.UsbCStats())),
                (asmond, "read_cpu_load_snapshot", lambda: asmond.CpuLoadSnapshot((int(clock[0]), 0, int(clock[0]), 0), clock[0])),
                (asmond, "read_io_snapshot", lambda: asmond.IoSnapshot(timestamp=clock[0], disk_read_bytes=int(clock[0]))),
                (asmond, "read_processes", processes),
                (asmond, "ProcessPowerSampler", lambda: power),
                (asmond, "ProcessMemorySampler", lambda: asmond_process.ProcessMemorySampler(lambda row: 14 * 1024**3)),
                (asmond.subprocess, "run", mock.Mock(side_effect=AssertionError("no OS commands"))),
            ):
                stack.enter_context(mock.patch.object(target, name, value))
            asmond.side_metrics_worker(updates, stop, asmond.SideMetricsPollState(True, True, 1))
        values = list(updates.queue)
        self.assertEqual(next(u.source_times["vm"] for u in values if u.memory is not None), 100)
        self.assertEqual(next(u.source_times["ps"] for u in values if u.processes is not None), 120)
        observed = next(u.processes for u in values if u.processes)
        self.assertTrue(all(row.memory_bytes == 14 * 1024**3 for row in observed))
        self.assertTrue(all(row.memory_pct == 14 / 24 * 100 for row in observed))
        cpu = [u for u in values if "cpu" in u.source_times]
        io = [u for u in values if u.io_stats is not None]
        self.assertEqual([u.cpu_sampled_at for u in cpu], [120, 142])
        self.assertEqual([u.cpu_usage_pct for u in cpu], [None, None])
        self.assertEqual([u.io_stats.disk_read_bps for u in io], [None, None])
        power.reset.assert_called_once()

    def test_stalled_consumer_has_bounded_nonblocking_sample_handoff(self):
        samples = asmond.SampleQueue()
        events = asmond.LatestQueue(maxsize=8)
        def produce():
            for at in range(1, 10001):
                samples.put(asmond.MetricSample(cpu_power_mw=at, received_at=float(at)))
                events.put((at, "stopped"))
        worker = threading.Thread(target=produce, daemon=True)
        worker.start()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive(), "a full renderer buffer must not block its producer")
        self.assertEqual(samples.qsize(), 32)
        self.assertEqual(events.qsize(), 8)
        remaining = [samples.get_nowait() for _ in range(samples.qsize())]
        self.assertEqual(remaining[-1].cpu_power_mw, 10000)
        self.assertEqual(remaining[0].history_gap_at, 1)
        history = asmond.History(100)
        history.add(asmond.MetricSample(cpu_power_mw=42), now=0)
        for sample in remaining:
            if sample.history_gap_at is not None:
                history.add(asmond.MetricSample(), now=sample.history_gap_at)
            history.add(sample, now=sample.received_at)
        self.assertEqual(list(history.cpu_power)[:3], [42, None, 9969])

    def test_side_handoff_coalesces_sources_failures_epochs_and_original_times(self):
        updates = asmond.SideMetricsQueue()
        updates.put(asmond.SideMetricsUpdate(memory=asmond.MemoryStats(swap_used_bytes=50), source_times={"vm": 100}))
        updates.put(asmond.SideMetricsUpdate(processes=[], source_times={"ps": 101}))
        for at in range(102, 10102):
            updates.put(asmond.SideMetricsUpdate(cpu_usage_pct=30, cpu_sampled_at=at,
                                                recovered=["cpu"], source_times={"cpu": at}))
            updates.put(asmond.SideMetricsUpdate(io_stats=asmond.IoStats(disk_read_bps=at), io_sampled_at=at,
                                                recovered=["io"], source_times={"io": at}))
        updates.put(asmond.SideMetricsUpdate(warnings=["cpu:OSError"], source_times={"cpu": 10102}))
        updates.put(asmond.SideMetricsUpdate(process_gpu_pcts={}, source_times={"process-gpu": 10103}))
        self.assertEqual(updates.qsize(), 1)
        value = updates.get_nowait()
        self.assertEqual(value.memory.swap_used_bytes, 50)
        self.assertEqual(value.processes, [])
        self.assertEqual(value.source_times["vm"], 100)
        self.assertIsNone(value.cpu_usage_pct)
        self.assertIn("cpu:OSError", value.warnings)
        self.assertNotIn("cpu", value.recovered)
        self.assertEqual(value.history_gaps, {"cpu": 102, "io": 102})
        self.assertEqual(value.io_stats.disk_read_bps, 10101)
        updates.put(value)
        updates.put(asmond.SideMetricsUpdate(cpu_usage_pct=0, recovered=["cpu"], source_times={"cpu": 10104}))
        recovered = updates.get_nowait()
        self.assertEqual(recovered.cpu_usage_pct, 0)
        self.assertFalse(recovered.warnings)
        updates.put(recovered)
        updates.put(asmond.SideMetricsUpdate(cpu_usage_pct=5, observation_epoch=1, source_times={"cpu": 10105}))
        updates.put(value)  # A late publication from the previous observation epoch.
        latest = updates.get_nowait()
        self.assertEqual(latest.observation_epoch, 1)
        self.assertEqual(latest.cpu_usage_pct, 5)
        self.assertIsNone(latest.memory)

    def test_charge_coalescing_keeps_the_missing_observation_in_graph_history(self):
        updates = asmond.SideMetricsQueue()
        updates.put(asmond.SideMetricsUpdate(
            battery=asmond.BatteryStats(power_mw=1200), usb_c=asmond.UsbCStats(sampled_at=100),
            source_times={"ioreg": 99.9},
        ))
        updates.put(asmond.SideMetricsUpdate(
            battery=asmond.BatteryStats(power_mw=0), usb_c=asmond.UsbCStats(sampled_at=101),
            source_times={"ioreg": 100.9},
        ))
        value = updates.get_nowait()
        self.assertEqual(value.history_gaps, {"ioreg": 100})
        self.assertEqual(value.battery.power_mw, 0)
        self.assertEqual(value.source_times, {"ioreg": 100.9})

    def test_native_cache_worker_is_bounded_across_twenty_stream_restarts(self):
        started, release = threading.Event(), threading.Event()
        clock = [100.0]
        def blocked():
            started.set()
            if not release.wait(timeout=3):
                raise TimeoutError("fixture cleanup")
            return asmond_smc.SMCTemperatureSample(cpu_avg_c=42)
        streams = [asmond.PowerMetricsStream(700)]
        with mock.patch.object(asmond.SMC_TEMPS, "read", side_effect=blocked) as read, mock.patch.object(
            asmond.HID_TEMPS, "read_metrics", return_value=asmond.HIDTemperatureSample(),
        ), mock.patch.object(asmond.time, "monotonic", side_effect=lambda: clock[0]), mock.patch.object(
            asmond.subprocess, "Popen", side_effect=AssertionError("no real sampler"),
        ) as popen:
            try:
                streams[0].temperature_cache.refresh_async()
                self.assertTrue(started.wait(timeout=1))
                for index in range(20):
                    streams[-1].stop()
                    streams.append(asmond.PowerMetricsStream(100 + index * 100))
                    streams[-1].temperature_cache.refresh_async()
                self.assertEqual(read.call_count, 1)
                self.assertEqual(sum(s.temperature_cache.thread is not None for s in streams), 1)
                clock[0] = 111
                self.assertIsNone(streams[0].temperature_cache.snapshot()[0].cpu_avg_c)
                self.assertIsNone(streams[-1].temperature_cache.snapshot()[0].cpu_avg_c)
            finally:
                release.set()
                streams[0].temperature_cache.thread.join(timeout=1)
            self.assertFalse(streams[0].temperature_cache.thread.is_alive())
            self.assertEqual(streams[0].temperature_cache.refreshed_at, 100)
            self.assertEqual(streams[-1].temperature_cache.refreshed_at, 0)
            with mock.patch.object(asmond.SMC_TEMPS, "read", return_value=asmond_smc.SMCTemperatureSample(cpu_avg_c=77)):
                fresh = streams[-1].temperature_cache
                fresh.refresh_async()
                fresh.thread.join(timeout=1)
                self.assertEqual(fresh.snapshot()[0].cpu_avg_c, 77)
                self.assertEqual(fresh.refreshed_at, 111)
            popen.assert_not_called()

    def test_blocked_hid_battery_does_not_stop_other_side_groups(self):
        blocked, release, continued = threading.Event(), threading.Event(), threading.Event()
        stop = threading.Event()
        updates = asmond.SideMetricsQueue()
        cpu_calls = []
        def hid_read():
            blocked.set()
            if not release.wait(timeout=3):
                raise TimeoutError("fixture cleanup")
            return 27
        def cpu_read():
            cpu_calls.append(1)
            if blocked.is_set():
                continued.set()
            return asmond.CpuLoadSnapshot((len(cpu_calls), 0, len(cpu_calls), 0))
        worker = threading.Thread(target=asmond.side_metrics_worker,
                                  args=(updates, stop, asmond.SideMetricsPollState(True, True, 0.1)), daemon=True)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(asmond.HID_TEMPS, "read_battery_temperature", side_effect=hid_read))
            for name, result in (("read_memory_stats", asmond.MemoryStats()), ("read_battery_items", {"CurrentCapacity": 50}),
                                 ("read_hpm_port_items", []), ("read_io_snapshot", asmond.IoSnapshot()),
                                 ("read_processes", ProcessRunLoopSafetyTests.process_rows())):
                stack.enter_context(mock.patch.object(asmond, name, return_value=result))
            stack.enter_context(mock.patch.object(asmond, "read_cpu_load_snapshot", side_effect=cpu_read))
            stack.enter_context(mock.patch.object(asmond, "ProcessPowerSampler", return_value=mock.Mock(update=lambda rows: rows)))
            stack.enter_context(mock.patch.object(asmond, "ProcessMemorySampler", return_value=mock.Mock(update=lambda rows, total: rows)))
            stack.enter_context(mock.patch.object(asmond.SMC_TEMPS, "read", side_effect=AssertionError("battery cache must not read SMC")))
            stack.enter_context(mock.patch.object(asmond.subprocess, "run", side_effect=AssertionError("no OS command")))
            try:
                worker.start()
                self.assertTrue(blocked.wait(timeout=1))
                self.assertTrue(continued.wait(timeout=1), "CPU acquisition must proceed while native HID is blocked")
                seen = set()
                deadline = time.monotonic() + 1
                while not {"vm", "cpu"}.issubset(seen):
                    value = updates.get(timeout=max(0.01, deadline - time.monotonic()))
                    seen.update(value.source_times)
            finally:
                stop.set()
                release.set()
                worker.join(timeout=1)
                # The native gate also proves no fixture thread escaped cleanup.
                self.assertTrue(asmond.AuxiliaryTemperatureCache.native_gate.acquire(timeout=1))
                asmond.AuxiliaryTemperatureCache.native_gate.release()
            self.assertFalse(worker.is_alive())


class ReviewTelemetryRegressions(IsolatedTestCase):
    def test_legacy_health_and_capacity_priorities_do_not_change_at_low_charge(self):
        battery = plistlib.loads((Path(__file__).parent / "tests/fixtures/intel_macbookair_battery_sample.plist").read_bytes())[0]
        battery["BatteryData"].update(NominalChargeCapacity=5500, StateOfCharge=1)
        expected_full = battery["AppleRawMaxCapacity"]
        for current in (101, 100, 80, 0):
            battery["CurrentCapacity"] = battery["AppleRawCurrentCapacity"] = current
            result = asmond.battery_stats_from_item(battery)
            self.assertEqual(result.charge_pct, 1)
            self.assertEqual(result.max_capacity, expected_full)
            self.assertAlmostEqual(result.health_pct, expected_full / battery["DesignCapacity"] * 100)
        modern = {"MaxCapacity": 100, "AppleRawCurrentCapacity": 3000, "AppleRawMaxCapacity": 4800, "DesignCapacity": 5000, "BatteryData": {"NominalChargeCapacity": 4500}}
        for current in (71, None):
            modern["CurrentCapacity"] = current
            self.assertEqual(asmond.battery_stats_from_item(modern).max_capacity, 4500)
            self.assertEqual(asmond.battery_stats_from_item(modern).health_pct, 90)

    def test_auxiliary_cache_uses_consumer_interval_and_expires_blocked_refreshes(self):
        class DeferredThread:
            def __init__(self, target, **kwargs):
                self.target = target
            def start(self):
                pass
        for interval in (1, 5, 10, 30):
            with self.subTest(interval=interval):
                cache = asmond.PowerMetricsStream(interval * 1000).temperature_cache
                # Deferred targets model a permanently blocked refresh.
                cache.native_gate = threading.BoundedSemaphore(1)
                cache.refreshed_at = 100
                cache.smc = asmond_smc.SMCTemperatureSample(cpu_avg_c=42)
                clock, values = [100.0], []
                with mock.patch.object(asmond.threading, "Thread", DeferredThread), mock.patch.object(asmond.time, "monotonic", side_effect=lambda: clock[0]), mock.patch.object(asmond.SMC_TEMPS, "read", side_effect=[asmond_smc.SMCTemperatureSample(cpu_avg_c=v) for v in (43, 44, 45)]), mock.patch.object(asmond.HID_TEMPS, "read_metrics", return_value=asmond.HIDTemperatureSample()):
                    for _ in range(3):
                        clock[0] += interval + 0.01
                        values.append(cache.snapshot()[0].cpu_avg_c)
                        self.assertTrue(cache.refreshing)
                        cache.thread.target()
                    self.assertEqual(values, [42, 43, 44])
                    clock[0] += interval + 0.01
                    self.assertEqual(cache.snapshot()[0].cpu_avg_c, 45)
                    self.assertTrue(cache.refreshing)
                    clock[0] = cache.refreshed_at + max(5, 3 * interval) + 0.01
                    self.assertIsNone(cache.snapshot()[0].cpu_avg_c)

    def test_low_legacy_capacity_never_turns_milliamphours_into_percent(self):
        battery = plistlib.loads((Path(__file__).parent / "tests/fixtures/intel_macbookair_battery_sample.plist").read_bytes())[0]
        for charge in (101, 100, 80, 0):
            battery["CurrentCapacity"] = battery["AppleRawCurrentCapacity"] = charge
            battery["BatteryData"]["StateOfCharge"] = 1
            self.assertEqual(asmond.battery_charge_percentage(battery), 1)
            del battery["BatteryData"]["StateOfCharge"]
            self.assertAlmostEqual(asmond.battery_charge_percentage(battery), charge / battery["AppleRawMaxCapacity"] * 100)
        self.assertEqual(asmond.battery_charge_percentage({"CurrentCapacity": 71, "MaxCapacity": 100}), 71)
        self.assertAlmostEqual(asmond.battery_charge_percentage({"CurrentCapacity": 80, "AppleRawCurrentCapacity": 80, "AppleRawMaxCapacity": 6000}), 80 / 60)

    def test_charge_contract_mapping_is_invariant_under_independent_array_permutations(self):
        import itertools
        controllers = [{"PortType": 2, "PortNumber": 2, "PortControllerPortPDO": [(400 << 10) | 300], "PortControllerActiveContractRdo": (1 << 28) | (150 << 10)}, {"PortType": 2, "PortNumber": 1}]
        hpm = [{"PortType": 2, "PortNumber": number, "ConnectionActive": True} for number in (1, 2)]
        feeds = [{"PortType": 2, "PortNumber": number, "FedExternalConnected": number == 2} for number in (1, 2)]
        for c, h, f in itertools.product(itertools.permutations(controllers), itertools.permutations(hpm), itertools.permutations(feeds)):
            stats = asmond.usb_c_stats_from_item({"ExternalConnected": True, "BestAdapterIndex": 0, "PortControllerInfo": list(c), "FedDetails": list(f), "PowerTelemetryData": {"SystemPowerIn": 30000}}, list(h))
            self.assertEqual(stats.active_port.label, "USB-C 2")
            self.assertEqual(stats.active_port.voltage_v, 20)
            self.assertEqual(stats.active_port.current_a, 1.5)
            self.assertIsNone(stats.ports[0].voltage_v)
            self.assertEqual(stats.system_power_w, 30)
        for entries in ([{}, controllers[0]], [controllers[0], controllers[0]]):
            stats = asmond.usb_c_stats_from_item({"ExternalConnected": True, "PortControllerInfo": entries}, hpm)
            if entries[0] == entries[1]:
                self.assertIsNone(stats.active_port)
                self.assertTrue(all(port.voltage_v is None for port in stats.ports))
            else:
                self.assertEqual(stats.active_port.label, "USB-C 2")

    def test_unidentified_controller_and_feed_never_claim_a_physical_connector(self):
        contract = {"PortControllerPortPDO": [(400 << 10) | 300], "PortControllerActiveContractRdo": (1 << 28) | (150 << 10)}
        stats = asmond.usb_c_stats_from_item({"ExternalConnected": True, "PortControllerInfo": [{}, {}, contract]})
        self.assertEqual(stats.active_port.label, "Controller 3 (port unknown)")
        self.assertEqual(stats.input_kind, "ac")
        self.assertEqual(stats.active_port.power_w, 30)
        self.assertFalse(any(port.label == "MagSafe" for port in stats.ports))
        hpm = [{"PortType": 2, "PortNumber": 1, "ConnectionActive": True}]
        stats = asmond.usb_c_stats_from_item({"ExternalConnected": True, "PortControllerInfo": [contract], "FedDetails": [{"FedExternalConnected": True}], "PowerTelemetryData": {"SystemPowerIn": 30000}}, hpm)
        self.assertIsNone(stats.active_port)
        self.assertIsNone(stats.ports[0].voltage_v)
        self.assertEqual(stats.system_power_w, 30)
        self.assertEqual(asmond.usb_to_report_dict(stats)["power"], "30.0 W")
        self.assertEqual(asmond.usb_to_report_dict(stats)["active_port"], "AC Input")

    def test_blocked_native_temperature_refresh_expires_old_values_and_recovers(self):
        started, release = threading.Event(), threading.Event()
        cache = asmond.AuxiliaryTemperatureCache()
        cache.smc = asmond_smc.SMCTemperatureSample(cpu_avg_c=42)
        cache.refreshed_at = 100
        def blocked():
            started.set()
            release.wait(timeout=2)
            return asmond_smc.SMCTemperatureSample(cpu_avg_c=43)
        with mock.patch.object(asmond.SMC_TEMPS, "read", side_effect=blocked), mock.patch.object(asmond.HID_TEMPS, "read_metrics", return_value=asmond.HIDTemperatureSample()), mock.patch.object(asmond.time, "monotonic", return_value=110):
            try:
                self.assertEqual(cache.snapshot(now=100)[0].cpu_avg_c, 42)
                cache.refresh_async(now=103)
                self.assertTrue(started.wait(timeout=1))
                self.assertIsNone(cache.snapshot(now=110)[0].cpu_avg_c)
                self.assertTrue(cache.refreshing)
            finally:
                release.set()
                cache.thread.join(timeout=1)
            self.assertEqual(cache.snapshot(now=110)[0].cpu_avg_c, 43)

    def test_tui_expires_live_values_across_restarts_and_accepts_new_measurement(self):
        now, streams, frames = [100.0], [], []
        args = asmond.build_parser().parse_args(["--mock"])
        class Stream:
            def __init__(self, interval):
                streams.append(self)
                self.number = len(streams)
            def samples(self):
                if self.number in (1, 3):
                    yield asmond.MetricSample(cpu_power_mw=10000 if self.number == 1 else 20000, soc_power_mw=22000, temp_max_c=95 if self.number == 1 else 45, throttled=self.number == 1, telemetry_source="apple")
            def stop(self):
                pass
        class Thread:
            def __init__(self, target=None, args=(), **kwargs):
                self.target, self.args = target, args
                self.ident = None
            def start(self):
                self.ident = 1
                if self.target.__name__ == "pump":
                    self.target(*self.args)
            def is_alive(self):
                return False
            def join(self, **kwargs):
                pass
        class Window(LayoutTests.RecordingWindow):
            frame = 0
            def nodelay(self, *args):
                pass
            def timeout(self, *args):
                pass
            def getch(self):
                self.frame += 1
                # Deliver the recovering sample promptly; its original receive time now survives the queue.
                now[0] += 0.1 if self.frame == 4 else 10
                return ord("q") if self.frame == 5 else -1
        original = asmond.draw_dashboard
        def draw(*values):
            original(*values)
            frames.append((values[1].cpu_power_mw, asmond.build_alerts(values[1], values[3], values[4], args), list(values[2].cpu_power)))
        with contextlib.ExitStack() as stack:
            # The test skips frames to exercise sampler expiration during continuous observation.
            stack.enter_context(mock.patch.object(asmond.SideMetricsPollState, "observe_clock", return_value=0))
            for target, name, value in ((asmond, "MockStream", Stream), (asmond.threading, "Thread", Thread), (asmond.time, "monotonic", lambda: now[0]), (asmond, "init_colors", lambda _: LayoutTests.dashboard_colors()), (asmond, "draw_dashboard", draw), (asmond, "save_settings", lambda _: None), (asmond.curses, "curs_set", lambda _: None), (asmond.curses, "set_escdelay", lambda _: None)):
                stack.enter_context(mock.patch.object(target, name, value))
            asmond.run_curses(Window(61, 180), args)
        self.assertEqual([frame[0] for frame in frames], [10000, None, None, None, 20000])
        self.assertIn("THROTTLE", frames[0][1])
        self.assertTrue(all("THROTTLE" not in frame[1] and not any(alert.startswith("TEMP") for alert in frame[1]) for frame in frames[1:]))
        self.assertIn(10000, frames[-1][2])


class MockWorkloadTests(IsolatedTestCase):
    def test_repeatable_values_do_not_change_global_random_state(self):
        state = asmond.random.getstate()
        with mock.patch.object(asmond.time, "monotonic", return_value=42.5):
            first, second = asmond.mock_metric_sample(42.5), asmond.mock_metric_sample(42.5)
            first.timestamp = second.timestamp = 0
            self.assertEqual(first, second)
            for reader in (asmond.mock_memory_stats, asmond.mock_battery_stats, asmond.mock_usb_c_stats,
                           asmond.mock_io_stats, asmond.mock_processes):
                self.assertEqual(reader(42.5), reader(42.5))
        self.assertEqual(asmond.random.getstate(), state)

    def test_stream_shares_side_reader_time_and_stops(self):
        stream = asmond.MockStream(100)
        with mock.patch.object(asmond.time, "monotonic", return_value=37.25), mock.patch.object(asmond.time, "sleep"):
            samples = stream.samples()
            sample = next(samples)
            self.assertEqual(stream.t, 37.25)
            self.assertEqual(sample.cpu_power_mw, asmond.mock_power_components(37.25)[0])
            self.assertEqual(sample.cpu_usage_pct, asmond.mock_metric_sample(37.25).cpu_usage_pct)
            stream.stop()
            self.assertEqual(list(samples), [])

    def test_workload_variety_and_power_charge_usage_consistency(self):
        values = []
        for t in range(0, 360, 3):
            sample = asmond.mock_metric_sample(t)
            battery, usb = asmond.mock_battery_stats(t), asmond.mock_usb_c_stats(t)
            self.assertEqual(sample.telemetry_source, "mock")
            self.assertEqual(sample.temperature_source, "mock")
            self.assertAlmostEqual(sample.soc_power_mw, sample.cpu_power_mw + sample.gpu_power_mw + sample.ane_power_mw)
            self.assertAlmostEqual(usb.system_voltage_v * usb.system_current_a, usb.system_power_w)
            self.assertAlmostEqual(usb.active_port.power_w, usb.system_power_w)
            self.assertAlmostEqual(battery.power_mw + sample.soc_power_mw + 4200, usb.system_power_w * 1000)
            self.assertGreater(battery.power_mw, 0)
            self.assertLess(usb.system_power_w, usb.adapter_contract_power_w)
            self.assertAlmostEqual(sample.cpu_usage_pct, sum(core.usage_pct for core in sample.cores) / 10)
            self.assertAlmostEqual(sample.p_usage_pct, sum(core.usage_pct for core in sample.cores[:4]) / 4)
            self.assertAlmostEqual(sample.e_usage_pct, sum(core.usage_pct for core in sample.cores[4:]) / 6)
            self.assertTrue(all(0 <= core.usage_pct <= 100 and core.freq_mhz > 0 for core in sample.cores))
            self.assertGreaterEqual(sample.temp_max_c, max(sample.cpu_temp_avg_c, sample.gpu_temp_avg_c))
            self.assertIn(sample.temp_max_source, ("CPU@P8", "GPU"))
            values.append((sample.cpu_power_mw, sample.gpu_power_mw))
        self.assertLess(min(cpu for cpu, _gpu in values), 1500)
        self.assertGreater(max(cpu for cpu, _gpu in values), 4500)
        self.assertTrue(any(cpu < 1500 and gpu > 2000 for cpu, gpu in values))
        self.assertTrue(any(cpu > 4500 and gpu < 1000 for cpu, gpu in values))

    def test_temperature_lags_workload_start_and_stop(self):
        with mock.patch.object(asmond, "mock_activity", side_effect=lambda t, channel=0: float(0 <= t < 20)):
            start, hot, stopped, cooled = (asmond.mock_metric_sample(t) for t in (0, 19, 20, 40))
        self.assertEqual(start.cpu_power_mw, hot.cpu_power_mw)
        self.assertLess(start.cpu_temp_avg_c, hot.cpu_temp_avg_c)
        self.assertLess(stopped.cpu_power_mw, hot.cpu_power_mw)
        self.assertGreater(stopped.cpu_temp_avg_c, cooled.cpu_temp_avg_c)
        self.assertEqual(stopped.cpu_power_mw, cooled.cpu_power_mw)

    def test_memory_and_process_percentages_match_demo_totals(self):
        for t in (0, 17, 42, 91, 180, 1000000):
            memory, processes = asmond.mock_memory_stats(t), asmond.mock_processes(t)
            self.assertEqual(memory.total_bytes, memory.active_bytes + memory.wired_bytes + memory.compressed_bytes + memory.cached_bytes + memory.free_bytes)
            self.assertEqual(memory.available_bytes, memory.free_bytes + memory.cached_bytes)
            self.assertTrue(0 <= memory.used_pct <= 100 and 0 <= memory.pressure_pct <= 100)
            self.assertAlmostEqual(sum(p.cpu_pct for p in processes) / 10, asmond.mock_metric_sample(t).cpu_usage_pct)
            for process in processes:
                self.assertAlmostEqual(process.mem_pct, process.rss_kib * 1024 / memory.total_bytes * 100)


class DiagnosticFocusStyleTests(IsolatedTestCase):
    def test_active_border_and_escape_hint_fit_small_and_empty_panels(self):
        colors = dict(LayoutTests.dashboard_colors(), good=512, accent=256)
        original = colors.copy()
        for focused in (True, False):
            for width in (30, 36, 60, 90):
                for usb in (asmond.UsbCStats(), asmond.mock_usb_c_stats(4)):
                    window = LayoutTests.RecordingWindow(5, width)
                    with mock.patch.object(asmond, "draw_charge_box") as box:
                        asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 0, 5, width), usb,
                                                         argparse.Namespace(mock=False), dict(colors, diagnostic_focus=focused))
                    self.assertEqual(box.call_args.args[-1]["accent"], 256)
                    if not focused:
                        self.assertNotIn("↑↓", window.rendered_row(4))
                    self.assertIn("Esc: back", window.rendered_row(4))
                    self.assertTrue(all(0 <= x and x + len(text) <= width for _, x, text in window.entries))
        self.assertEqual(colors, original)

    def test_dashboard_focus_follows_modal_keyboard_priority(self):
        fixtures = LayoutTests()
        for help_visible, menu_visible in ((False, False), (True, False), (False, True)):
            with mock.patch.object(asmond, "draw_port_diagnostic_view", wraps=asmond.draw_port_diagnostic_view) as view:
                fixtures.draw_test_dashboard(fixtures.RecordingWindow(42, 181), fixtures.dashboard_args("focus"),
                                             charge_panel="diagnostics", help_visible=help_visible, menu_visible=menu_visible)
            self.assertEqual(view.call_args.args[-1]["diagnostic_focus"], not (help_visible or menu_visible))
        with mock.patch.object(asmond, "draw_port_diagnostic_view") as view:
            fixtures.draw_test_dashboard(fixtures.RecordingWindow(42, 181), fixtures.dashboard_args("focus"))
        view.assert_not_called()


class InterimUnicodeRegressions(IsolatedTestCase):
    @staticmethod
    def cells(text):
        return sum(0 if asmond.unicodedata.combining(c) or asmond.unicodedata.category(c) in {"Mn", "Me"}
                   else 2 if asmond.unicodedata.east_asian_width(c) in {"W", "F"} else 1 for c in text)

    def test_cell_clipping_keeps_combining_accents_with_their_base(self):
        self.assertEqual(asmond.clip_terminal_cells("e\u0301Z", 1), "e\u0301")
        self.assertEqual(asmond.clip_terminal_cells("界Z", 1), "")
        self.assertEqual(asmond.clip_terminal_cells("A界", 2), "A")
        self.assertEqual(asmond.clip_terminal_cells("ABC", 2), "AB")
        self.assertEqual(asmond.clip_terminal_cells("界", 0), "")
        self.assertEqual(asmond.clip_terminal_cells("\u0301A", 1), "A")

    def test_emoji_selectors_and_keycaps_keep_whole_two_cell_groups(self):
        for group in ("\u2764\ufe0f", "1\ufe0f\u20e3", "1\u20e3"):
            with self.subTest(group=group):
                self.assertEqual(asmond.clip_terminal_cells(group, 1), "")
                self.assertEqual(asmond.clip_terminal_cells(group, 1, pad=True), " ")
                self.assertEqual(asmond.clip_terminal_cells(group * 4, 2), group)
                self.assertEqual(asmond.clip_terminal_cells(group * 4, 3, pad=True), group + " ")
                self.assertEqual(asmond.clip_terminal_cells("A" + group, 2), "A")
                self.assertEqual(asmond.clip_terminal_cells(group + "X", 3), group + "X")
        self.assertEqual(asmond.clip_terminal_cells("界\ufe0fX", 3), "界\ufe0fX")

    def test_emoji_names_stay_inside_process_cable_and_inspector_bounds(self):
        for group in ("\u2764\ufe0f", "1\ufe0f\u20e3", "1\u20e3"):
            text = group * 60
            # Independent fixture oracle: each complete known emoji occupies
            # two cells. Replacing it with a CJK glyph avoids copying the
            # production selector/keycap logic into the width assertion.
            def cells(value):
                return self.cells(value.replace(group, "界"))
            colors = LayoutTests.dashboard_colors()
            win = LayoutTests.RecordingWindow(40, 180)
            row = asmond.ProcessInfo(123, 1, 2, 4096, text, user=text, full_command=text)
            asmond.draw_process_section(win, 3, 4, 12, 60, [row], "cpu", 0, None, colors)
            self.assertTrue(any(group in value for _, _, value in win.entries))
            self.assertTrue(all(x + cells(value) <= 64 for _, x, value in win.entries))
            device = asmond.UsbDeviceInfo(product=text, storage_model=text)
            port = asmond.UsbCPortStats("USB-C 1", connected=True, data_link_query_supported=True, device_info=device)
            win.entries.clear()
            asmond.draw_cable_section(win, 1, 1, 8, 58, asmond.UsbCStats(ports=[port]), colors)
            self.assertTrue(any(group in value for _, _, value in win.entries))
            self.assertTrue(all(x + cells(value) <= 59 for _, x, value in win.entries))
            win.entries.clear()
            with mock.patch.object(asmond, "draw_box"):
                asmond.draw_data_sources_overlay(win, colors, [("device", text, text)], 0)
            # 180-cell screen: centered inspector x=35, w=110.
            self.assertTrue(any(group in value for _, _, value in win.entries))
            self.assertTrue(all(x + cells(value) < 145 for _, x, value in win.entries if value.strip()))

    def test_safe_addstr_uses_terminal_cells_at_the_terminal_edge(self):
        win = LayoutTests.RecordingWindow(4, 12)
        asmond.safe_addstr(win, 1, 2, "e\u0301" * 12)
        self.assertEqual(win.entries[0][2], "e\u0301" * 9)
        asmond.safe_addstr(win, 2, 2, "界" * 12)
        self.assertEqual(win.entries[1][2], "界" * 4)

    def test_process_names_and_details_stay_inside_an_interior_panel(self):
        for text in ("界" * 40, "e\u0301" * 60):
            for gpu in (None, 1):
                for power in (None, 1000):
                    for width, height in ((60, 8), (90, 12)):
                        with self.subTest(text=text[:3], gpu=gpu, power=power, width=width):
                            win = LayoutTests.RecordingWindow(30, 180)
                            row = asmond.ProcessInfo(123, 1, 2, 4096, text, full_command=text,
                                                     user=text, gpu_pct=gpu, cpu_power_mw=power)
                            asmond.draw_process_section(win, 3, 4, height, width, [row], "cpu", 0, None,
                                                        LayoutTests.dashboard_colors())
                            self.assertTrue(any(text[:2] in value for _, _, value in win.entries))
                            for y, x, value in win.entries:
                                self.assertTrue(3 <= y < 3 + height)
                                self.assertLessEqual(x + self.cells(value), 4 + width)
                                if y not in (3, 3 + height - 1) and value.strip() and "│" not in value:
                                    self.assertLess(x + self.cells(value), 4 + width - 1)

    def test_inspector_columns_use_fixed_cells_and_respect_overlay_bounds(self):
        for encoding in ("utf-8", "ascii"):
            for text in ("界" * 22, "e\u0301" * 22):
                with self.subTest(encoding=encoding, text=text[:3]):
                    win = LayoutTests.RecordingWindow(40, 160)
                    win.encoding = encoding
                    rows = [("USB-C 1 device", text, "SOURCE_SENTINEL " + text * 8)]
                    with mock.patch.object(asmond, "draw_box"):
                        asmond.draw_data_sources_overlay(win, LayoutTests.dashboard_colors(), rows, 0)
                    # Overlay x=25, w=110; its text area begins x=27.
                    entry = next((x, value) for _, x, value in win.entries if "SOURCE_SENTINEL" in value)
                    self.assertEqual(entry[0], 27)
                    self.assertEqual(self.cells(entry[1].split("SOURCE_SENTINEL")[0]), 44)
                    for _, x, value in win.entries:
                        if value.strip() and "│" not in value and not any(c in value for c in "╭╮╰╯─"):
                            self.assertLess(x + self.cells(value), 135)
                    if encoding == "ascii":
                        self.assertTrue(all(value.isascii() for _, _, value in win.entries))

    def test_inspector_wraps_source_by_cells_after_encoding(self):
        win = LayoutTests.RecordingWindow(40, 160)
        source = "界" * 80
        asmond.draw_data_sources_overlay(win, LayoutTests.dashboard_colors(), [("device", "value", source)], 0)
        chunks = [value for y, x, value in win.entries if y in (31, 32) and x == 27]
        self.assertEqual("".join(chunks), source)
        self.assertTrue(all(self.cells(value) <= 106 for value in chunks))

    def test_wide_custom_box_title_stays_inside_its_own_box(self):
        win = LayoutTests.RecordingWindow(30, 160)
        asmond.draw_box(win, 2, 5, 8, 40, "界" * 40, 0)
        self.assertTrue(all(x + self.cells(value) <= 45 for _, x, value in win.entries))

    def test_unicode_usb_names_stay_inside_cable_columns_and_panel(self):
        for text in ("绿联固态硬盘外置存储设备", "Cafe\u0301 " * 16):
            for marker in (False, True):
                for encoding in ("utf-8", "ascii"):
                    for width in (30, 48, 58, 72, 96):
                        with self.subTest(text=text[:4], marker=marker, encoding=encoding, width=width):
                            win = LayoutTests.RecordingWindow(12, 160)
                            win.encoding = encoding
                            device = asmond.UsbDeviceInfo(product=text, storage_model=text)
                            port = asmond.UsbCPortStats("USB-C 1", connected=True, data_link_query_supported=True, device_info=device,
                                                       cable_info=asmond.CableInfo(cable_type="Passive", max_power_w=240) if marker else None)
                            asmond.draw_cable_section(win, 1, 1, 8, width, asmond.UsbCStats(ports=[port]), LayoutTests.dashboard_colors())
                            for y, x, rendered in win.entries:
                                self.assertTrue(1 <= y < 9)
                                self.assertLessEqual(x + self.cells(rendered), 1 + width)
                                if width >= 58:
                                    left_w = max(26, (width - 2) // 2)
                                    if x < 1 + left_w + 2:
                                        self.assertLessEqual(x + self.cells(rendered), 1 + left_w)
                                if encoding == "ascii":
                                    self.assertTrue(rendered.isascii())




class MenuPageAndSaveNoticeTests(IsolatedTestCase):
    def run_keys(self, keys, **kwargs):
        return ProcessRunLoopSafetyTests().run_process_loop([{"key": key, "size": (14, 72)} for key in keys], **kwargs)

    def test_menu_page_keys_select_only_and_clamp_in_each_pane(self):
        c = asmond.curses
        result = self.run_keys([ord("m"), c.KEY_NPAGE, c.KEY_NPAGE, c.KEY_PPAGE,
                                c.KEY_HOME, c.KEY_DOWN, 10, c.KEY_NPAGE,
                                c.KEY_NPAGE, c.KEY_NPAGE, c.KEY_PPAGE, ord("m"), ord("q")], initial={"theme": "solar"})
        states = result["states"]
        self.assertEqual([state["settings_category"] for state in states[2:5]], ["alerts", "system", "graphs"])
        self.assertEqual([state["settings_position"] for state in states[8:12]], [4, 8, 9, 5])
        self.assertEqual(result["saved"], ["gpu"])
        self.assertEqual(result["args"].theme, "solar")
        result["kill"].assert_not_called()
        result["read"].assert_not_called()

    def test_help_page_size_tracks_resize_and_context_return_survives(self):
        c = asmond.curses
        keys = settings_keys("upper_power", -1) + [ord("?"), c.KEY_HOME, c.KEY_NPAGE, c.KEY_NPAGE, c.KEY_END,
                                                  c.KEY_NPAGE, c.KEY_PPAGE, 27, ord("m"), ord("q")]
        frames = [{"key": key, "size": (24, 72)} for key in keys]
        index = len(settings_keys("upper_power", -1)) + 3
        frames[index]["size"] = (14, 72)
        result = ProcessRunLoopSafetyTests().run_process_loop(frames)
        self.assertEqual(result["states"][index]["help_scroll"], 15)
        self.assertEqual(result["states"][index + 1]["help_scroll"], 20)
        self.assertEqual(result["states"][-5]["help_scroll"], result["states"][-4]["help_scroll"])
        self.assertTrue(result["states"][-2]["settings_visible"])
        self.assertEqual(result["args"].menu_navigation.item_id, "upper_power")
        self.assertEqual(result["saved"], ["gpu"])

    def test_undersized_overlay_ignores_page_navigation(self):
        c = asmond.curses
        for opener in (ord("m"), ord("?")):
            with self.subTest(opener=opener):
                result = ProcessRunLoopSafetyTests().run_process_loop([
                    {"key": opener}, {"key": 10}, {"key": c.KEY_NPAGE, "size": (6, 20)},
                    {"key": c.KEY_PPAGE, "size": (6, 20)}, {"key": ord("q")}, {"key": ord("q")},
                ])
                self.assertEqual(result["args"].menu_navigation.position, 0)
                self.assertEqual(result["args"].help_navigation.position, 0)
                self.assertEqual(result["saved"], ["gpu"])

    def test_save_failure_survives_navigation_help_and_menu_reopening(self):
        keys = settings_keys("show_ssd", asmond.curses.KEY_RIGHT)
        keys += [ord("?"), 27, 27, ord("m"), ord("m"), ord("s"), ord("m"), ord("q")]
        result = self.run_keys(keys, save_errors=("Permission denied", "Still denied"))
        errors = [state["settings_save_error"] for state in result["states"]]
        self.assertIn("Permission denied", errors)
        self.assertEqual(errors[-2], "Still denied")
        self.assertFalse(result["args"].show_ssd)
        self.assertEqual(result["saved"], ["gpu"] * 3)
        # Exit's successful save recovers too; no error is persisted as a preference.
        self.assertEqual(result["args"].settings_save_error, "")

    def test_successful_retry_from_either_pane_persists_current_value_and_clears_notice(self):
        for categories in (False, True):
            with self.subTest(categories=categories), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                keys = settings_keys("show_ssd", asmond.curses.KEY_RIGHT)
                keys += ([27] if categories else []) + [ord("s"), ord("m"), ord("q")]
                result = self.run_keys(keys, persist_path=path, save_errors=("Disk full",))
                self.assertEqual(result["states"][-3]["settings_save_error"], "Disk full")
                self.assertEqual(result["states"][-2]["settings_save_error"], "")
                self.assertEqual(result["states"][-2]["status"], "settings saved")
                saved = json.loads(path.read_text())
                self.assertFalse(saved["show_ssd"])
                self.assertNotIn("settings_save_error", saved)

    def test_later_successful_preference_change_clears_previous_failure(self):
        keys = settings_keys("show_ssd", asmond.curses.KEY_RIGHT) + [asmond.curses.KEY_LEFT, ord("m"), ord("q")]
        result = self.run_keys(keys, save_errors=("Read only",))
        self.assertEqual(result["states"][-3]["settings_save_error"], "Read only")
        self.assertEqual(result["states"][-2]["settings_save_error"], "")
        self.assertTrue(result["args"].show_ssd)
        self.assertEqual(result["states"][-2]["status"], "settings saved")

    def test_save_notice_is_readable_in_both_panes_and_safe_at_terminal_boundaries(self):
        colors = LayoutTests.dashboard_colors()
        for height, width in ((12, 40), (24, 72), (24, 100), (61, 180)):
            for in_content in (False, True):
                with self.subTest(size=(height, width), content=in_content):
                    args = LayoutTests.dashboard_args()
                    args.menu_navigation = asmond.CategoryNavigation(asmond.menu_categories(root=False), in_content=in_content)
                    args.settings_save_error = "Permission denied\n\x1b[31m " + "界" * 200
                    window = LayoutTests.RecordingWindow(height, width)
                    with mock.patch.object(asmond, "safe_addstr", wraps=asmond.safe_addstr) as write:
                        asmond.draw_menu_overlay(window, colors, args, 0, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery")
                    frame, _side, _content = asmond.overlay_geometry(height, width, args.menu_navigation)
                    notice = window.rendered_row(frame.y + frame.h - 4)
                    reason = window.rendered_row(frame.y + frame.h - 3)
                    self.assertIn("Not saved", notice)
                    self.assertIn("s retry", notice)
                    self.assertIn("Permission denied", reason)
                    self.assertNotIn("\x1b", reason)
                    self.assertNotIn("\n", reason)
                    self.assertTrue(any("Not saved" in call.args[3] and call.args[4] == colors["bad"] for call in write.call_args_list))
                    for call in write.call_args_list:
                        if call.args[1] == frame.y + frame.h - 3 and call.args[2] == frame.x + 2:
                            cells = sum(size for _text, size in asmond.terminal_cell_groups(call.args[3]))
                            self.assertLessEqual(call.args[2] + cells, frame.x + frame.w - 2)

    def test_normal_description_returns_after_error_is_cleared(self):
        args = LayoutTests.dashboard_args()
        args.menu_navigation = asmond.CategoryNavigation(asmond.menu_categories(root=False), in_content=True)
        args.settings_save_error = ""
        window = LayoutTests.RecordingWindow(24, 100)
        asmond.draw_menu_overlay(window, LayoutTests.dashboard_colors(), args, 0,
                                 "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery")
        self.assertNotIn("Not saved", window.rendered())
        self.assertIn("theme", window.rendered().lower())

    def test_dashboard_resize_keeps_usable_menu_and_help_visible_below_dashboard_minimum(self):
        args = LayoutTests.dashboard_args()
        args.menu_navigation = asmond.CategoryNavigation(asmond.menu_categories(root=False))
        args.help_navigation = asmond.CategoryNavigation(asmond.HELP_CATEGORIES)
        args.settings_save_error = "Permission denied"
        for help_visible in (False, True):
            with self.subTest(help_visible=help_visible):
                win = LayoutTests.RecordingWindow(12, 40)
                win.erase = lambda: None
                win.refresh = lambda: None
                asmond.draw_dashboard(win, asmond.MetricSample(), asmond.History(10), asmond.MemoryStats(),
                    asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [], LayoutTests.dashboard_colors(),
                    args, "test", "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery", 0, None,
                    (), help_visible, not help_visible, 0, False, False, 0, "", False)
                self.assertIn("HELP" if help_visible else "MENU", win.rendered())
                self.assertIn("Categories", win.rendered())
                if not help_visible:
                    self.assertIn("Not saved", win.rendered())
                    self.assertIn("s retry", win.rendered())


if __name__ == "__main__":
    unittest.main()
