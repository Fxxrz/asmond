"""Domain tests with shared default-deny fixture ownership."""
from asmond_app import asmond_rendering as rendering
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import argparse
import contextlib
import ctypes
import io
import json
import plistlib
import subprocess
import threading
import time
from dataclasses import replace
from unittest import mock
from tests.asmond_test_support import asmond, asmond_smc, asmond_system


class AppleSMCTemperatureTests(support.IsolatedTestCase):
    fixture_machine = "arm64"

    def test_non_string_hid_property_is_released_without_conversion(self):
        reader = asmond_smc.HIDTemperatureReader.__new__(asmond_smc.HIDTemperatureReader)
        reader.cf, reader.iokit = mock.Mock(), mock.Mock()
        reader.iokit.IOHIDServiceClientCopyProperty.return_value = 9
        reader.cf.CFGetTypeID.return_value = 1
        reader.cf.CFStringGetTypeID.return_value = 2
        self.assertEqual(reader._service_name(1, 2), "")
        reader.cf.CFStringGetCString.assert_not_called()
        reader.cf.CFRelease.assert_called_once_with(9)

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


class M2MaxAuxiliaryTemperatureTests(support.M2TemperatureFixtures, support.IsolatedTestCase):
    fixture_machine = "arm64"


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
        window = support.LayoutFixtures.RecordingWindow(9, 100)
        placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 9, 100), "normal")
        with mock.patch.object(rendering, "draw_box"):
            asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), support.LayoutFixtures.dashboard_colors())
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


class M2MaxMappedTemperatureTests(support.IsolatedTestCase):
    fixture_machine = "arm64"

    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((PROJECT_ROOT / "tests/fixtures/apple_m2_max_verified_temperatures.json").read_text())

    def reader(self, values):
        return support.M2TemperatureFixtures().reader(values)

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


class M2MaxCpuTemperatureTests(support.IsolatedTestCase):
    fixture_machine = "arm64"

    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((PROJECT_ROOT / "tests/fixtures/apple_m2_max_cpu_temperatures.json").read_text())
        cls.active = next(frame for frame in cls.fixture["samples"] if frame["capture"] == "cpu_only" and frame["sample_index"] == 54)

    def reader(self, values):
        return support.M2TemperatureFixtures().reader(values)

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


class M2MaxCompatibilityTests(support.IsolatedTestCase):
    fixture_machine = "arm64"

    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((PROJECT_ROOT / "tests/fixtures/apple_m2_max_telemetry.json").read_text())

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
        window = support.LayoutFixtures.RecordingWindow(7, 100)
        sample = asmond.MetricSample(fan_rpms={"F0Ac": 2303, "F1Ac": 2512}, thermal_pressure="Nominal", throttled=False, pmu_temp_avg_c=46, temp_max_c=47, temp_max_source="PMU")
        placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 7, 100), "normal")
        with mock.patch.object(rendering, "draw_box"):
            asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), support.LayoutFixtures.dashboard_colors())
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

        reader = object.__new__(asmond_smc.AppleSMCTemperatureReader)
        reader.connection = ctypes.c_uint32(1)
        def method(*args):
            args[-1]._obj.value = 79
            return 0
        reader.iokit = argparse.Namespace(IOConnectCallStructMethod=method)
        code, _output = reader._call(asmond_smc._SMCKeyData())
        self.assertNotEqual(code, asmond_smc.KERN_SUCCESS)


class IntelProCompatibilityTests(support.IsolatedTestCase):
    fixture_machine = "x86_64"

    def setUp(self):
        # This capture has fan/temperature evidence, but no SSD observation.
        ssd = mock.patch.object(asmond.SSD_TEMPS, "snapshot", return_value=None)
        ssd.start()
        self.addCleanup(ssd.stop)

    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((PROJECT_ROOT / "tests/fixtures/intel_macbookpro_telemetry.json").read_text())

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
                window = support.LayoutFixtures.RecordingWindow(7, width)
                placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 7, width), "normal")
                with mock.patch.object(rendering, "draw_box"):
                    asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), support.LayoutFixtures.dashboard_colors())
                rendered = window.rendered()
                for text in ("Fan 0", "Fan 1", "2154 rpm", "7973 rpm", "Pressure", "Throttled"):
                    self.assertIn(text, rendered)
                self.assertTrue(all(0 <= y < 7 and 0 <= x and x + len(text) <= width for y, x, text in window.entries))
