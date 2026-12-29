"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import plistlib
import subprocess
from unittest import mock
from tests.asmond_test_support import asmond


class BatteryParsingTests(support.IsolatedTestCase):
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
        fixture = PROJECT_ROOT / "tests" / "fixtures" / "intel_macbookair_battery_sample.plist"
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
