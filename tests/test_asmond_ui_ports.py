"""Domain tests with shared default-deny fixture ownership."""
from asmond_app import asmond_rendering as rendering
from tests import asmond_test_support as support
import argparse
import time
from unittest import mock
from tests.asmond_test_support import asmond, asmond_ports


class PortDiagnosticTests(support.IsolatedTestCase):
    def test_cycle_chip_is_visible_without_a_b_in_title_and_never_overlaps(self):
        colors = support.LayoutFixtures.dashboard_colors()
        for mode, title, target in (("battery", "BATTERY", "Power Input"), ("usb", "POWER INPUT", "Cable"), ("cable", "CABLE", "Port diag"), ("diagnostics", "PORT DIAGNOSTICS", "Battery")):
            for width in (30, 40, 90):
                win = support.LayoutFixtures.RecordingWindow(8, width)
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
            window = support.LayoutFixtures.RecordingWindow(height, width)
            rect = asmond.Rect(0, 0, height, width)
            asmond.draw_charge_panel(window, asmond.PanelPlacement("port_diagnostics", rect, "normal"), "battery", asmond.BatteryStats(), asmond.mock_usb_c_stats(4), support.LayoutFixtures.dashboard_colors())
            self.assertIn("PORT DIAGNOSTICS", window.rendered())
            self.assertTrue(all(0 <= y < height and 0 <= x and x + len(text) <= width for y, x, text in window.entries))

    def test_real_loop_direct_diagnostics_arrows_wrap_escape_preserve_process_actions(self):
        runner = support.ProcessLoopFixtures()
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
        result = support.ProcessLoopFixtures().run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=first), "key": 10},
            {"key": asmond.curses.KEY_RIGHT},
            {"update": asmond.SideMetricsUpdate(usb_c=second)},
            {"key": 27}, {"key": ord("q")},
        ], initial={"charge_panel": "diagnostics"})
        self.assertEqual(first.diagnostics[result["states"][2]["diagnostic_index"]].key, "USB-C 2")
        self.assertEqual(second.diagnostics[result["states"][3]["diagnostic_index"]].key, "USB-C 2")

    def test_liquid_warning_visible_without_diagnostic_panel_even_while_waiting(self):
        fixtures = support.LayoutFixtures()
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
        fixtures = support.LayoutFixtures()
        for width in (72, 100, 181):
            window = fixtures.RecordingWindow(61, width)
            fixtures.draw_test_dashboard(window, fixtures.dashboard_args("focus"), charge_panel="diagnostics")
            self.assertIn("PORT DIAGNOSTICS", window.rendered())

    def test_focus_optional_overview_renders_four_cards_and_compact_responsive_fallbacks(self):
        fixtures = support.LayoutFixtures()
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
        fixtures = support.LayoutFixtures()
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
        frames = [{"key": key} for key in support.settings_keys("port_diagnostics") + [27, ord("q")]]
        with mock.patch.object(asmond, "read_charge_stats", side_effect=AssertionError("inspector must not probe")):
            result = support.ProcessLoopFixtures().run_process_loop(frames)
        self.assertFalse(result["inspected"])
        self.assertTrue(any(row["charge_panel"] == "diagnostics" for row in result["states"]))

    def test_direct_view_takes_focus_cancels_term_and_restores_previous_panel(self):
        runner = support.ProcessLoopFixtures()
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
        result = support.ProcessLoopFixtures().run_process_loop([
            {"key": ord("b")}, {"key": ord("q")},
        ], initial={"charge_panel": "diagnostics"})
        self.assertEqual(result["states"][1]["charge_panel"], "battery")
        result = support.ProcessLoopFixtures().run_process_loop([
            {"key": ord("q")},
        ], initial={"charge_panel": "diagnostics"})
        self.assertEqual(len(result["states"]), 1)

    def test_compact_diagnostics_geometry_and_render_preserve_other_panels(self):
        fixtures = support.LayoutFixtures()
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
                window = support.LayoutFixtures.RecordingWindow(8, width)
                args = argparse.Namespace(mock=True, diagnostic_index=0, diagnostic_scroll=selected)
                asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 0, 8, width), usb, args, support.LayoutFixtures.dashboard_colors())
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
        result = support.ProcessLoopFixtures().run_process_loop([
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
            window = support.LayoutFixtures.RecordingWindow(8, 40)
            args = argparse.Namespace(mock=False, diagnostic_index=0, diagnostic_scroll=100)
            asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 0, 8, 40), usb, args, support.LayoutFixtures.dashboard_colors())
            self.assertNotIn("unavailable", window.rendered())
            self.assertTrue(all(0 <= y < 8 and 0 <= x and x + len(text) <= 40 for y, x, text in window.entries))

    def test_visible_process_table_has_no_actions_or_selection_while_diagnostics_focused(self):
        window = support.LayoutFixtures.RecordingWindow(20, 100)
        asmond.draw_process_section(window, 0, 0, 20, 100, support.ProcessLoopFixtures.process_rows(), "cpu", 0, 12001, support.LayoutFixtures.dashboard_colors(), focused=False)
        rendered = window.rendered()
        self.assertIn("COMMAND", rendered)
        self.assertIn("sort cpu", rendered)
        self.assertNotIn("k kill", rendered)
        self.assertNotIn("TERM", rendered)
        self.assertFalse(any(text == ">" for _, _, text in window.entries))

    def test_direct_view_works_before_main_sample_and_does_not_change_tailor(self):
        custom = {"cell_1": {"panel": "process", "detail": "detail"}}
        result = support.ProcessLoopFixtures().run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=asmond.mock_usb_c_stats(4)), "key": asmond.curses.KEY_RIGHT},
            {"key": 27}, {"key": ord("q")},
        ], with_sample=False, initial={"charge_panel": "diagnostics", "custom_layout": custom})
        self.assertEqual(result["states"][1]["diagnostic_index"], 1)
        self.assertEqual(result["args"].custom_layout, custom)
        self.assertEqual(result["args"].custom_grid, "columns")
        result["kill"].assert_not_called()
        fixtures = support.LayoutFixtures()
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


class DiagnosticWrappingTests(support.IsolatedTestCase):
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
                window = support.LayoutFixtures.RecordingWindow(8, width)
                args = argparse.Namespace(mock=False, diagnostic_index=0, diagnostic_scroll=selected)
                with mock.patch.object(rendering, "draw_charge_box"):
                    asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 0, 8, width), usb, args, support.LayoutFixtures.dashboard_colors())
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
            window = support.LayoutFixtures.RecordingWindow(12, 100)
            args = argparse.Namespace(mock=False, diagnostic_index=0, diagnostic_scroll=selected)
            with mock.patch.object(rendering, "draw_charge_box"):
                asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 10, 8, 36), usb, args, support.LayoutFixtures.dashboard_colors())
            for _y, x, text in window.entries:
                cells = len(text) + text.count("界") - text.count("\u0301")
                self.assertLessEqual(x + cells, 44)

    def test_arrow_navigation_uses_wrapped_row_count(self):
        usb = asmond.mock_usb_c_stats(4)
        fixtures = support.ProcessLoopFixtures()
        width = asmond.diagnostic_dashboard_layout(40, 120, "full").slot("diagnostics").rect.w
        count = len(asmond.port_diagnostic_view_rows(usb, 0, width))
        result = fixtures.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=usb), "key": asmond.curses.KEY_UP},
            {"key": asmond.curses.KEY_DOWN},
            {"key": ord("q")},
        ], with_sample=False, initial={"charge_panel": "diagnostics"})
        self.assertEqual(result["states"][1]["diagnostic_scroll"], count - 1)
        self.assertEqual(result["states"][2]["diagnostic_scroll"], 0)
