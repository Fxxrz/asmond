"""Domain tests with shared default-deny fixture ownership."""
from asmond_app import asmond_rendering as rendering
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import argparse
import json
import tempfile
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond, asmond_settings


class MenuNavigationTests(support.IsolatedTestCase):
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
                result = support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys])
                selected = [state[field] for state in result["states"]]
                self.assertEqual(selected[1:4], [0, count - 1, 0])
                self.assertEqual(selected[-4:-2], [count - 1, 0])
                self.assertEqual(selected[-2], count - 1)
                result["read"].assert_not_called()
                result["kill"].assert_not_called()

    def test_inspector_wraps_at_current_last_row_without_changing_settings(self):
        keys = support.settings_keys("sources")
        keys += [asmond.curses.KEY_UP, asmond.curses.KEY_DOWN, 27, ord("m"), ord("q")]
        result = support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys])
        selected = [index for _, index in result["inspected"]]
        last = len(result["inspected"][0][0]) - 1
        self.assertEqual(selected, [0, last, 0])
        self.assertEqual(result["saved"], ["gpu"])
        result["kill"].assert_not_called()

    def test_process_list_wraps_and_discards_pending_term(self):
        harness = support.ProcessLoopFixtures()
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


class ReleaseUiTests(support.IsolatedTestCase):
    def test_balanced_small_ram_explains_missing_content_and_warns_in_tailor(self) -> None:
        fixtures = support.LayoutFixtures()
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
        fixtures = support.LayoutFixtures()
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
        fixtures = support.LayoutFixtures()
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


class CableNavigationTests(support.IsolatedTestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((PROJECT_ROOT / "tests/fixtures/apple_m2_max_telemetry.json").read_text())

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
        result = support.ProcessLoopFixtures().run_process_loop([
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
            window = support.LayoutFixtures.RecordingWindow(8, width + 4)
            asmond.draw_cable_section(window, 1, 2, 6, width, usb, support.LayoutFixtures.dashboard_colors(), selected_label="USB-C 3")
            rendered = window.rendered()
            self.assertIn("‹ USB-C 3 › 2/2", rendered)
            self.assertIn("no E-marker", rendered)
            self.assertIn("active", [text.strip() for _, _, text in window.entries])
            self.assertTrue(all(1 <= y < 7 and 2 <= x and x + len(text) <= width + 2 for y, x, text in window.entries))
        self.assertEqual(asmond.usb_to_report_dict(usb), before)
        self.assertIsNone(usb.active_port)

    def test_real_loop_cycles_without_sorting_and_cancels_pending_term(self):
        runner = support.ProcessLoopFixtures()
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
        result = support.ProcessLoopFixtures().run_process_loop([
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
        frames += [{"key": key} for key in support.settings_keys("sources")]
        frames += [{"key": asmond.curses.KEY_RIGHT}, {"key": 27}, {"key": ord("m")}, {"key": ord("q")}]
        result = support.ProcessLoopFixtures().run_process_loop(frames, initial={"custom_layout": custom, "charge_panel": "cable"})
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
        hidden = support.ProcessLoopFixtures().run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=usb, processes=support.ProcessLoopFixtures.process_rows()), "key": asmond.curses.KEY_RIGHT},
            {"key": ord("q")},
        ], preferred="cpu", initial={"layout": "full", "process_panel": "right", "charge_panel": "battery"})
        self.assertIsNone(hidden["args"].cable_port_label)
        self.assertEqual(hidden["rendered"][1]["sort"], "ram")

    def test_all_layouts_render_manual_selection_and_process_hint_is_truthful(self):
        fixtures = support.LayoutFixtures()
        sample, history, memory, battery, _usb, io_stats, processes = fixtures.dashboard_data()
        for name, width in (("full", 100), ("compact", 100), ("focus", 72), ("focus", 100), ("focus", 181), ("custom", 181)):
            args = fixtures.dashboard_args(name)
            args.cable_port_label = "USB-C 3"
            args.custom_grid = "columns"
            args.custom_layout = {"cell_1": {"panel": "cable", "detail": "normal"}}
            window = fixtures.RecordingWindow(61, width)
            with mock.patch.object(rendering, "draw_box"), mock.patch.object(rendering, "draw_charge_box"):
                asmond.draw_dashboard(window, sample, history, memory, battery, self.stats(), io_stats, processes, fixtures.dashboard_colors(), args, "live", "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "cable", 0, None, (), False, False, 0, False, False, 0, "", False)
            self.assertIn("‹ USB-C 3 › 2/2", window.rendered())
        window = fixtures.RecordingWindow(20, 140)
        with mock.patch.object(rendering, "draw_box"):
            asmond.draw_process_section(window, 0, 0, 20, 140, processes, "cpu", 0, None, fixtures.dashboard_colors(), focused=False)
        self.assertIn("sort cpu", window.rendered())
        self.assertNotIn("arrows move/sort", window.rendered())


class DashboardNavigationTests(support.DashboardFixtures, support.IsolatedTestCase):

    def test_desktop_cable_fallback_keeps_process_arrows_and_does_not_persist_focus(self):
        runner = support.ProcessLoopFixtures()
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
        runner = support.ProcessLoopFixtures()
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
        runner = support.ProcessLoopFixtures()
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
        runner = support.ProcessLoopFixtures()
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb(), processes=runner.process_rows()), "key": ord("b")},
            {"key": asmond.curses.KEY_RIGHT}, {"key": ord("p")}, {"key": ord("q")},
        ], preferred="cpu", initial={"layout": "full", "charge_panel": "cable", "process_panel": "left"})
        self.assertEqual(result["states"][1]["navigation_focus"], "diagnostics")
        self.assertEqual(result["states"][3]["navigation_focus"], "process")
        result["kill"].assert_not_called()

    def test_three_visible_targets_wrap_and_passive_diagnostics_are_skipped(self):
        runner = support.ProcessLoopFixtures()
        custom = {"cell_1": {"panel": "process"}, "cell_2": {"panel": "cable"}, "cell_3": {"panel": "charge"}}
        result = runner.run_process_loop([
            {"update": asmond.SideMetricsUpdate(usb_c=self.desktop_usb(), processes=runner.process_rows()), "key": 9},
            {"key": 9}, {"key": 9}, {"key": asmond.curses.KEY_BTAB}, {"key": ord("q")},
        ], initial={"custom_layout": custom, "charge_panel": "diagnostics"})
        self.assertEqual(result["states"][0]["navigation_targets"], ["process", "cable", "diagnostics"])
        self.assertEqual([s["navigation_focus"] for s in result["states"]], ["diagnostics", "process", "cable", "diagnostics", "cable"])
        args = support.LayoutFixtures.dashboard_args("focus")
        layout = asmond.resolve_dashboard_layout(40, 181, args, "hidden", "battery", diagnostic_active=False)
        self.assertEqual(asmond.dashboard_navigation_targets(layout, "focus", "battery", self.desktop_usb(), [], 181), ("cable",))

    def test_single_or_unusable_targets_do_not_offer_focus_switching(self):
        runner = support.ProcessLoopFixtures()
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
        ] + [{"key": key} for key in support.settings_keys("sources")] + [
            {"key": 9}, {"key": 27}, {"key": ord("m")}, {"key": ord("q")},
        ]
        result = support.ProcessLoopFixtures().run_process_loop(frames, initial={"layout": "full", "process_panel": "right"})
        self.assertTrue(all(s["navigation_focus"] == "cable" for s in result["states"][1:]))
        self.assertTrue(result["inspected"])

    def test_focus_hint_is_conditional_muted_and_stays_on_bottom_border(self):
        rect = asmond.Rect(2, 3, 8, 90)
        palette = dict(support.LayoutFixtures.dashboard_colors(), accent=256, selection=512 | asmond.curses.A_UNDERLINE,
                       muted=768, navigation_targets=("process", "cable"), navigation_focus="process")
        self.assertEqual(asmond.navigation_border_attr(palette, "process"), 512)
        self.assertEqual(asmond.navigation_border_attr(palette, "cable"), 256)
        window = support.LayoutFixtures.RecordingWindow()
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
        palette = dict(support.LayoutFixtures.dashboard_colors(), navigation_targets=("process", "cable"), navigation_focus="process")
        window = support.LayoutFixtures.RecordingWindow(20, 100)
        with mock.patch.object(rendering, "draw_box_hotkey_title"):
            asmond.draw_process_section(window, 0, 0, 20, 100, support.ProcessLoopFixtures.process_rows(), "cpu", 0, None, palette)
        self.assertIn("Tab › Cable", window.rendered_row(19))
        self.assertIn("/usr/bin/cpu-worker", window.rendered_row(18))
        self.assertFalse(any(y == 19 and "worker" in t for y, _, t in window.entries))


class DiagnosticFocusStyleTests(support.IsolatedTestCase):
    def test_active_border_and_escape_hint_fit_small_and_empty_panels(self):
        colors = dict(support.LayoutFixtures.dashboard_colors(), good=512, accent=256)
        original = colors.copy()
        for focused in (True, False):
            for width in (30, 36, 60, 90):
                for usb in (asmond.UsbCStats(), asmond.mock_usb_c_stats(4)):
                    window = support.LayoutFixtures.RecordingWindow(5, width)
                    with mock.patch.object(rendering, "draw_charge_box") as box:
                        asmond.draw_port_diagnostic_view(window, asmond.Rect(0, 0, 5, width), usb,
                                                         argparse.Namespace(mock=False), dict(colors, diagnostic_focus=focused))
                    self.assertEqual(box.call_args.args[-1]["accent"], 256)
                    if not focused:
                        self.assertNotIn("↑↓", window.rendered_row(4))
                    self.assertIn("Esc: back", window.rendered_row(4))
                    self.assertTrue(all(0 <= x and x + len(text) <= width for _, x, text in window.entries))
        self.assertEqual(colors, original)

    def test_dashboard_focus_follows_modal_keyboard_priority(self):
        fixtures = support.LayoutFixtures()
        for help_visible, menu_visible in ((False, False), (True, False), (False, True)):
            with mock.patch.object(rendering, "draw_port_diagnostic_view", wraps=rendering.draw_port_diagnostic_view) as view:
                fixtures.draw_test_dashboard(fixtures.RecordingWindow(42, 181), fixtures.dashboard_args("focus"),
                                             charge_panel="diagnostics", help_visible=help_visible, menu_visible=menu_visible)
            self.assertEqual(view.call_args.args[-1]["diagnostic_focus"], not (help_visible or menu_visible))
        with mock.patch.object(rendering, "draw_port_diagnostic_view") as view:
            fixtures.draw_test_dashboard(fixtures.RecordingWindow(42, 181), fixtures.dashboard_args("focus"))
        view.assert_not_called()
