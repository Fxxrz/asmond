"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
import argparse
from tests.asmond_test_support import asmond


class AlertTests(support.IsolatedTestCase):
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


class CapabilityTests(support.IsolatedTestCase):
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
