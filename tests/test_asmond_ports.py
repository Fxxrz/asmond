"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import json
from unittest import mock
from tests.asmond_test_support import asmond


class UsbCTests(support.IsolatedTestCase):
    @staticmethod
    def m4_power_source_fixture() -> dict:
        path = PROJECT_ROOT / "tests" / "fixtures" / "apple_m4_magsafe_power_source.json"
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

    def test_unverified_port_evidence_and_conflicting_cable_ratings(self):
        hpm = {"PortType": 2, "PortNumber": 1, "ConnectionActive": True}
        for fed in (False, "false", None):
            battery = {"ExternalConnected": True, "FedDetails": [{"PortType": 2, "PortNumber": 1,
                                                                  "FedExternalConnected": fed}]}
            self.assertIsNone(asmond.usb_c_stats_from_item(battery, [hpm]).active_port)
        for count, rdo in ((0, 0x10025896), (1, 0x20025896)):
            battery = {"ExternalConnected": True, "PortControllerInfo": [
                {"PortType": 2, "PortNumber": 1, "PortControllerNPDOs": count,
                 "PortControllerPortPDO": [0x0006412C], "PortControllerActiveContractRdo": rdo}]}
            stats = asmond.usb_c_stats_from_item(battery, [hpm])
            self.assertIsNone(stats.active_port)
            self.assertIsNone(stats.ports[0].power_w)
        cables = [{"ParentPortType": 2, "ParentPortNumber": 1, "Specification Revision": 3,
                   "Metadata": {"VDOs": [3 << 27, 0, 0, value << 5]}} for value in (1, 2)]
        for order in (cables, cables[::-1], cables + cables[:1]):
            self.assertIsNone(asmond.usb_c_stats_from_item({}, [hpm], order).ports[0].cable_info)
        for transports, label in ((None, "unavailable"), ([], "not active"), (["DisplayPort"], "active")):
            stats = asmond.usb_c_stats_from_item({}, [{**hpm, "TransportsActive": transports}])
            self.assertEqual(asmond.usb_to_report_dict(stats)["ports"][0]["dp_alt_mode"], label)
        self.assertIsNone(asmond.UsbCPortStats("MagSafe", connected=True, transports_reported=True).dp_alt_mode)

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
                        transports_reported=True,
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
                        transports_reported=True,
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
                        transports_reported=True,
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
            transports_reported=True,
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
                        "PortControllerActiveContractRdo": 0x178258A8,
                        "PortControllerNPDOs": 1,
                        "PortControllerPortPDO": [0x0901F42C],
                    },
                    {
                        "PortType": 2, "PortNumber": 2,
                        "PortControllerActiveContractRdo": 0x178258A8,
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
