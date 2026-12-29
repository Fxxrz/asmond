"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import contextlib
import json
import plistlib
import queue
from unittest import mock
from tests.asmond_test_support import asmond, asmond_powermetrics, asmond_system


class PowermetricsFixtureTests(support.IsolatedTestCase):
    def test_partial_or_oversized_powermetrics_frames_are_bounded(self):
        import io
        for data in (b"123456789", b"123456789\0", b"\0" + b"123456789"):
            stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
            proc = mock.Mock(stdout=io.BytesIO(data), stderr=io.BytesIO())
            with (mock.patch.object(asmond, "physical_machine", return_value=("x86_64", False)),
                  mock.patch.object(asmond, "refresh_sudo_credentials", return_value=(True, "")),
                  mock.patch.object(asmond.subprocess, "Popen", return_value=proc),
                  mock.patch.object(asmond, "MAX_POWERMETRICS_FRAME", 8)):
                with self.assertRaisesRegex(ValueError, "frame too large"):
                    list(stream.samples())
                stream.stderr_thread.join(1)

    def test_strict_power_units_and_thermal_states(self):
        for value, expected in ((".5 W", 500), ("500 µW", .5), ("500 μW", .5), ("1e2 mW", 100),
                                ("bad .5 W", None), ("5 kW", None), ("5 W now", None), (True, None)):
            self.assertEqual(asmond.sample_from_plist({"cpu_power": value}).cpu_power_mw, expected)
        self.assertIsNone(asmond.sample_from_plist({"ane_inactive_ratio": .95}).ane_usage_pct)
        for value, expected in (("future", None), ("not critical", None), ("Heavy", True), ("NOMINAL", False)):
            self.assertIs(asmond.sample_from_plist({"thermal_pressure": value}).throttled, expected)

    def test_core_identity_and_incomplete_cpu_fallback(self):
        for ids in ((None, None), (1.2, 2.4), (0, 0), (False, True)):
            rows = [{"cpu": i, "idle_ratio": .5} for i in ids]
            sample = asmond.sample_from_plist({"processor": {"clusters": [{"name": "E", "cpus": rows}]}})
            self.assertEqual(sample.cores, [])
            self.assertEqual(asmond_powermetrics.intel_core_metrics_from_package({"cpus": rows}), [])
            self.assertEqual(sample.cpu_usage_pct, 50)
        sample = asmond.sample_from_plist({"processor": {"clusters": [{"name": "P", "idle_ratio": .6}, {"name": "E"}]}})
        self.assertIsNone(asmond.current_cpu_usage(sample))
        history = asmond.History(10)
        history.add(sample, 1)
        self.assertEqual(list(history.cpu_usage), [None])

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
        from asmond_app import asmond_powermetrics
        for value, expected in ((5, 5000), ("5 W", 5000), ("500 mW", 500), ("500 uw", 0.5)):
            self.assertEqual(asmond_powermetrics.watts_value_to_mw(value), expected)
        self.assertEqual(asmond_powermetrics.as_mw("cpu_power_w", "500 mW"), 500)
        self.assertEqual(asmond_powermetrics.as_mw("cpu_power_mw", "5 W"), 5000)
        for value in ("5 joules", "5 mws", "5 unknown", 1e308):
            self.assertIsNone(asmond_powermetrics.watts_value_to_mw(value))

    def test_real_m2_plist_power_units_match_components_and_elapsed_energy(self):
        rows = json.loads((PROJECT_ROOT / "tests/fixtures/apple_silicon_power_units.json").read_text())
        self.assertEqual(len(rows), 5)
        for row in rows:
            p = row["processor"]
            sample = asmond.sample_from_plist(row, interval_s=10)
            self.assertEqual(sample.soc_power_mw, p["combined_power"])
            self.assertAlmostEqual(sample.soc_power_mw, sum(p[name] for name in ("cpu_power", "gpu_power", "ane_power")), delta=0.01)
            self.assertAlmostEqual(sample.soc_power_mw, sample.cpu_power_mw + sample.gpu_power_mw + sample.ane_power_mw, delta=0.01)

    def test_apple_silicon_fixture_parses_structured_sample(self) -> None:
        fixture = PROJECT_ROOT / "tests" / "fixtures" / "apple_silicon_sample.plist"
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
        fixture = PROJECT_ROOT / "tests/fixtures/intel_macmini_sample.plist"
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
        fixture = PROJECT_ROOT / "tests" / "fixtures" / "intel_macmini_sample.plist"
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
        fixture = PROJECT_ROOT / "tests" / "fixtures" / "intel_macbookair_charging_sample.plist"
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


class ClockCacheTests(support.IsolatedTestCase):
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
                class Window(support.LayoutFixtures.RecordingWindow):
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
                def draw(*values, **overlays):
                    sample = values[1]
                    frames.append((now[0], len(streams), sample.cpu_power_mw, sample.warning, values[10]))
                with contextlib.ExitStack() as stack:
                    for target, name, value in ((asmond_system, "SampleQueue", make_queue), (asmond, "MockStream", Stream),
                        (asmond.threading, "Thread", Thread), (asmond.time, "monotonic", lambda: now[0]),
                        (asmond.time, "time", lambda: 1700000000 + now[0]),
                        (asmond, "init_colors", lambda _: support.LayoutFixtures.dashboard_colors()), (asmond, "draw_dashboard", draw),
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
                class Window(support.LayoutFixtures.RecordingWindow):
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
                def draw(*values, **overlays):
                    sample = values[1]
                    frames.append((sample.warning, tuple(getattr(sample, name) for name in ("p_freq_mhz", "e_freq_mhz", "gpu_freq_mhz"))))
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.object(asmond.SideMetricsPollState, "observe_clock", return_value=0))
                    for target, name, value in ((asmond, "MockStream", Stream), (asmond.threading, "Thread", Thread),
                        (asmond.time, "monotonic", lambda: now[0]), (asmond, "init_colors", lambda _: support.LayoutFixtures.dashboard_colors()),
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
        fixture = (PROJECT_ROOT / "tests/fixtures/apple_silicon_sample.plist").read_bytes()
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


class MockWorkloadTests(support.IsolatedTestCase):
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
