"""Domain tests with shared default-deny fixture ownership."""
from asmond_app import asmond_rendering as rendering
from tests import asmond_test_support as support
import json
import tempfile
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond, asmond_settings


class CategorizedOverlayTests(support.IsolatedTestCase):
    def run_keys(self, keys, **kwargs):
        return support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys], **kwargs)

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
        keys = support.settings_keys("show_ssd", -1) + [27, asmond.curses.KEY_DOWN, 10, asmond.curses.KEY_DOWN,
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
        result = support.ProcessLoopFixtures().run_process_loop(frames)
        states = result["states"]
        self.assertEqual(states[2]["help_category"], "graphs")
        self.assertGreater(states[4]["help_scroll"], 0)
        self.assertEqual(states[5]["help_scroll"], 0)
        self.assertTrue(states[7]["help_visible"])
        self.assertFalse(states[7]["help_content"])
        self.assertFalse(states[8]["help_visible"])
        self.assertEqual(result["saved"], ["gpu"])

    def test_all_help_lines_are_reachable_in_wide_and_narrow_terminals(self):
        colors = support.LayoutFixtures.dashboard_colors()
        for height, width in ((12, 72), (24, 72), (24, 100), (61, 180)):
            for category in range(len(asmond.HELP_CATEGORIES)):
                with self.subTest(size=(height, width), category=category):
                    nav = asmond.CategoryNavigation(asmond.HELP_CATEGORIES, category=category, in_content=True)
                    _frame, _side, content = asmond.overlay_geometry(height, width, nav, help_page=True)
                    lines = asmond.help_lines(nav, content.w, True)
                    seen = set()
                    for offset in range(asmond.help_scroll_count(height, width, nav, True)):
                        nav.positions[nav.current.key] = offset
                        window = support.LayoutFixtures.RecordingWindow(height, width)
                        asmond.draw_help_overlay(window, colors, nav)
                        for row in range(content.h):
                            line = window.rendered_row(content.y + row)[content.x:content.x + content.w].rstrip()
                            seen.add(line)
                    self.assertTrue({line.rstrip() for line, _heading in lines} <= seen)
                    self.assertEqual(nav.position, max(0, len(lines) - content.h))

    def test_overlay_geometry_and_drawing_fit_without_changing_navigation(self):
        colors = support.LayoutFixtures.dashboard_colors()
        args = support.LayoutFixtures.dashboard_args()
        for height, width in ((1, 1), (8, 24), (12, 40), (24, 72), (24, 96), (61, 181)):
            for help_page, categories in ((False, asmond.menu_categories()), (True, asmond.HELP_CATEGORIES)):
                for category in range(len(categories)):
                    for content in (False, True):
                        with self.subTest(size=(height, width), category=category, help=help_page, content=content):
                            nav = asmond.CategoryNavigation(categories, category=category, in_content=content)
                            window = support.LayoutFixtures.RecordingWindow(height, width)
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
        keys = support.settings_keys("show_ssd", -1) + [asmond.curses.KEY_RIGHT, 10, ord("m"), ord("q")]
        frames = [{"key": key} for key in keys]
        for frame in frames[-4:]:
            frame["size"] = (8, 24)
        result = support.ProcessLoopFixtures().run_process_loop(frames)
        self.assertTrue(result["args"].show_ssd)
        self.assertEqual(result["saved"], ["gpu"])

    def test_tailor_menu_entry_returns_to_settings_and_direct_T_stays_direct(self):
        keys = support.settings_keys("tailor") + [27, ord("q"), ord("q")]
        result = self.run_keys(keys)
        self.assertTrue(result["states"][-3]["tailor"])
        self.assertTrue(result["states"][-2]["settings_visible"])
        self.assertEqual(result["args"].menu_navigation.item_id, "tailor")
        direct = self.run_keys([ord("T"), 27, ord("q")])
        self.assertFalse(direct["states"][-1]["settings_visible"])
        # Closing Tailor during confirmation must also retain the return path.
        keys = support.settings_keys("tailor") + [asmond.curses.KEY_DOWN] * asmond.TAILOR_MENU_ITEMS.index("reset")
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
                    keys = support.settings_keys("show_ssd") + [ord("m"), ord("q")]
                    result = self.run_keys(keys, persist_path=path, initial={"show_ssd": not enabled})
                    self.assertIs(result["args"].show_ssd, enabled)
                    self.assertIs(asmond.build_parser().parse_args(["--mock"]).show_ssd, enabled)
                    saved = json.loads(path.read_text())
                    self.assertNotIn("menu_navigation", saved)
                    self.assertNotIn("help_navigation", saved)


class ContextualMenuTests(support.IsolatedTestCase):
    def run_keys(self, keys, **kwargs):
        return support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys], **kwargs)

    def test_every_setting_links_to_a_visible_help_article_at_each_supported_width(self):
        self.assertEqual(set(asmond.MENU_HELP_ITEMS), {item for item, _label, _note in asmond.MENU_ITEMS})
        colors = support.LayoutFixtures.dashboard_colors()
        for item, target in asmond.MENU_HELP_ITEMS.items():
            for height, width in ((12, 40), (24, 72), (24, 100), (61, 180)):
                with self.subTest(item=item, size=(height, width)):
                    navigation = asmond.menu_help_navigation(item, height, width, True)
                    self.assertIn(target, navigation.current.items)
                    self.assertTrue(navigation.in_content)
                    window = support.LayoutFixtures.RecordingWindow(height, width)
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
                        opening = support.settings_keys(item, -1) + ([] if in_content else [27])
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
        keys = support.settings_keys("upper_power", -1) + [ord("?")] + list(b"tTvVhHkKpPbBuUnN+-")
        keys += [27, ord("m"), ord("q")]
        frames = [{"key": key} for key in keys]
        for frame in frames[-8:-5]:
            frame["size"] = (24, 72)
        frames[-5]["size"] = (61, 180)
        result = support.ProcessLoopFixtures().run_process_loop(frames)
        self.assertEqual(result["saved"], ["gpu"])
        self.assertTrue(result["states"][-2]["settings_content"])
        self.assertEqual(result["args"].menu_navigation.item_id, "upper_power")
        self.assertTrue(all(not state["tailor"] and state["charge_panel"] == "battery" for state in result["states"]))
        self.assertFalse(any(view["held"] for view in result["views"]))
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_ordinary_help_still_closes_to_dashboard_after_context_help(self):
        keys = support.settings_keys("show_ssd", -1) + [ord("?"), 27, ord("m"), ord("?"), ord("?"), ord("q")]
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
        args = support.LayoutFixtures.dashboard_args()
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
        args = support.LayoutFixtures.dashboard_args()
        args.show_ssd = True
        for core_count in (0, 2, 10, 24):
            for height in (18, 20, 21, 24, 35, 60):
                for width in (50, 54, 55, 80):
                    with self.subTest(cores=core_count, size=(height, width)):
                        sample = asmond.MetricSample(cores=[asmond.CoreMetric(str(i), 20) for i in range(core_count)],
                            ssd=asmond.SSDStats(model="Fixture", temperature_c=25, sampled_at=100))
                        placement = asmond.PanelPlacement("load", asmond.Rect(3, 2, height, width), "normal", "lower_left")
                        layout = asmond.DashboardLayout(panels=(placement,), left_io_panel=True)
                        window = support.LayoutFixtures.RecordingWindow()
                        with mock.patch.object(asmond.time, "monotonic", return_value=100):
                            asmond.draw_load_panel(window, placement, sample, asmond.History(10), support.LayoutFixtures.dashboard_colors(),
                                "rows", True, asmond.IoStats(), "disk_read", "net_in")
                            note = asmond.menu_setting_note("show_ssd", args, "rows", layout, sample)
                        self.assertEqual(note.startswith("Visible"), "SSD · Fixture" in window.rendered(), note)
                        if not note.startswith("Visible"):
                            self.assertIn("more space", note)

    def test_visibility_reasons_distinguish_layout_view_io_space_and_missing_data(self):
        args = support.LayoutFixtures.dashboard_args()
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
        args = support.LayoutFixtures.dashboard_args()
        args.show_ssd = True
        held_sample = asmond.MetricSample(cores=[asmond.CoreMetric(str(i), 20) for i in range(32)])
        args.held_graphs = asmond.HeldGraphs(asmond.History(10), held_sample, asmond.IoStats(), 50)
        live = asmond.MetricSample(cores=[asmond.CoreMetric("C0", 10)], ssd=asmond.SSDStats(model="Fixture", sampled_at=100))
        placement = asmond.PanelPlacement("load", asmond.Rect(0, 0, 35, 100), "normal", "lower_left")
        layout = asmond.DashboardLayout(panels=(placement,), left_io_panel=True)
        window = support.LayoutFixtures.RecordingWindow()
        with mock.patch.object(asmond.time, "monotonic", return_value=100):
            asmond.draw_load_panel(window, placement, live, args.held_graphs.history, support.LayoutFixtures.dashboard_colors(),
                "rows", True, asmond.IoStats(), "disk_read", "net_in", held=args.held_graphs)
            note = asmond.menu_setting_note("show_ssd", args, "rows", layout, live)
        self.assertNotIn("SSD ·", window.rendered())
        self.assertIn("more space", note)

    def test_large_average_hint_tracks_the_actual_small_row_fallback(self):
        args = support.LayoutFixtures.dashboard_args()
        sample = asmond.MetricSample(cores=[asmond.CoreMetric("C0", 10)])
        for height in (5, 6, 8, 24):
            placement = asmond.PanelPlacement("load", asmond.Rect(0, 0, height, 100), "normal", "lower_left")
            layout = asmond.DashboardLayout(panels=(placement,), left_io_panel=True)
            window = support.LayoutFixtures.RecordingWindow()
            with mock.patch.object(rendering, "draw_avg_load_graph") as graph:
                asmond.draw_load_panel(window, placement, sample, asmond.History(10), support.LayoutFixtures.dashboard_colors(),
                    "graph", True, asmond.IoStats(), "disk_read", "net_in")
            note = asmond.menu_setting_note("load_view", args, "graph", layout, sample)
            self.assertEqual("showing Small rows" in note, not graph.called)

    def test_menu_draws_current_visibility_reason_and_help_affordance(self):
        args = support.LayoutFixtures.dashboard_args()
        args.show_ssd = True
        args.menu_navigation = asmond.CategoryNavigation(asmond.menu_categories())
        args.menu_navigation.select_item("show_ssd")
        sample = asmond.MetricSample()
        for height, width in ((24, 72), (61, 180)):
            window = support.LayoutFixtures.RecordingWindow(height, width)
            asmond.draw_menu_overlay(window, support.LayoutFixtures.dashboard_colors(), args, 0, "soc", "cpu", "disk_read", "net_in",
                "graph", "hidden", "cpu", "battery", sample,
                layout=asmond.DashboardLayout(panels=(asmond.PanelPlacement("load", asmond.Rect(2, 0, 35, 110), "normal", "lower_left"),), left_io_panel=True))
            self.assertIn("Hidden: choose Small rows", window.rendered())
            self.assertIn("? help", window.rendered())


class GlobalUiReviewTests(support.IsolatedTestCase):
    def test_tailor_profile_names_accept_printable_utf8_without_shortcut_actions(self):
        for name in ("Büro", "机房", "Müller – GPU"):
            with self.subTest(name=name):
                keys = [ord("T")] + [asmond.curses.KEY_DOWN] * asmond.TAILOR_MENU_ITEMS.index("name")
                keys += [10] + [127] * 4 + list(name.encode("utf-8")) + [10, 27, ord("q")]
                result = support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys])
                self.assertEqual(result["args"].custom_name, name)
                result["read"].assert_not_called()
                result["kill"].assert_not_called()

    def test_inspector_and_tailor_share_theme_selection_and_a_noncolor_marker(self):
        colors = dict(support.LayoutFixtures.dashboard_colors(), selection=256, warn=512, good=768, accent=1024)
        selection = 256 | asmond.curses.A_BOLD
        window = support.LayoutFixtures.RecordingWindow(61, 180)
        with mock.patch.object(rendering, "safe_addstr", wraps=rendering.safe_addstr) as draw:
            asmond.draw_data_sources_overlay(window, colors, [("Fixture reading", "42", "Fixture source")], 0)
        selected = [call for call in draw.call_args_list if "Fixture reading" in str(call.args[3]) and call.args[-1] == selection]
        self.assertTrue(selected)
        self.assertTrue(any(call.args[3] == ">" and call.args[-1] == selection for call in draw.call_args_list))
        args = support.LayoutFixtures.dashboard_args("custom")
        layout = asmond.dashboard_layout(61, 180, "custom", True, "hidden")
        window = support.LayoutFixtures.RecordingWindow(61, 180)
        with mock.patch.object(rendering, "safe_addstr", wraps=rendering.safe_addstr) as draw:
            asmond.draw_tailor_overlay(window, layout, colors, args, True, 0, "", False)
        self.assertTrue(any(str(call.args[3]).startswith("> Profile") and call.args[-1] == selection for call in draw.call_args_list))

    def test_dashboard_escape_cancels_pending_term_and_keeps_the_app_open(self):
        harness = support.ProcessLoopFixtures()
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
        result = support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys])
        self.assertEqual(result["args"].custom_name, text[:32])
        result["kill"].assert_not_called()
        keys = start + list("机".encode("utf-8")) + [27, 10] + [127] * 4 + list("Büro".encode()) + [10, 27, ord("q")]
        result = support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys])
        self.assertEqual(result["args"].custom_name, "Büro")
        result["kill"].assert_not_called()

    def test_profile_names_need_a_visible_character_and_keep_valid_accents(self):
        for name in ("\u0301", " \u0301", "\ufe0f"):
            self.assertIsNotNone(asmond.custom_name_error(name))
        for name in ("Büro", "机房", "e\u0301", "❤\ufe0f"):
            self.assertIsNone(asmond.custom_name_error(name))

    def test_text_inputs_keep_the_cursor_within_the_terminal_cell_budget(self):
        window = support.LayoutFixtures.RecordingWindow(12, 72)
        for width in (0, 1, 5, 16):
            value = "Büro机房e\u0301"
            tail = asmond.terminal_text_tail(window, value, width)
            self.assertLessEqual(sum(cells for _group, cells in asmond.terminal_cell_groups(tail)), width)
            if tail:
                self.assertTrue(value.endswith(tail))
        editor = asmond.ProcessFilterEditor("a" * 60 + "结束")
        with mock.patch.object(rendering, "safe_addstr", wraps=rendering.safe_addstr) as draw:
            asmond.draw_process_filter_editor(window, editor, support.LayoutFixtures.dashboard_colors())
        value_lines = [call.args[3] for call in draw.call_args_list if call.args[3].endswith("▏")]
        self.assertTrue(value_lines)
        self.assertTrue(value_lines[-1].endswith("结束▏"))
        window.encoding = "ascii"
        self.assertTrue(asmond.terminal_text_tail(window, "Büro机", 5).isascii())

    def test_process_power_never_turns_an_overwide_number_into_a_smaller_suffix(self):
        process = support.ProcessLoopFixtures.process_rows()[0]
        process.cpu_power_mw = 10**30
        window = support.LayoutFixtures.RecordingWindow(20, 120)
        with mock.patch.object(rendering, "safe_addstr", wraps=rendering.safe_addstr) as draw:
            asmond.draw_process_section(window, 0, 0, 20, 120, [process], "cpu", 0, None, support.LayoutFixtures.dashboard_colors())
        # Numerical power cell (row 2, column 35) must signal truncation.
        values = [call.args[3].strip() for call in draw.call_args_list if call.args[1:3] == (2, 35)]
        self.assertEqual(values, ["..."])


class MenuPageAndSaveNoticeTests(support.IsolatedTestCase):
    def run_keys(self, keys, **kwargs):
        return support.ProcessLoopFixtures().run_process_loop([{"key": key, "size": (14, 72)} for key in keys], **kwargs)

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
        keys = support.settings_keys("upper_power", -1) + [ord("?"), c.KEY_HOME, c.KEY_NPAGE, c.KEY_NPAGE, c.KEY_END,
                                                  c.KEY_NPAGE, c.KEY_PPAGE, 27, ord("m"), ord("q")]
        frames = [{"key": key, "size": (24, 72)} for key in keys]
        index = len(support.settings_keys("upper_power", -1)) + 3
        frames[index]["size"] = (14, 72)
        result = support.ProcessLoopFixtures().run_process_loop(frames)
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
                result = support.ProcessLoopFixtures().run_process_loop([
                    {"key": opener}, {"key": 10}, {"key": c.KEY_NPAGE, "size": (6, 20)},
                    {"key": c.KEY_PPAGE, "size": (6, 20)}, {"key": ord("q")}, {"key": ord("q")},
                ])
                self.assertEqual(result["args"].menu_navigation.position, 0)
                self.assertEqual(result["args"].help_navigation.position, 0)
                self.assertEqual(result["saved"], ["gpu"])

    def test_save_failure_survives_navigation_help_and_menu_reopening(self):
        keys = support.settings_keys("show_ssd", asmond.curses.KEY_RIGHT)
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
                keys = support.settings_keys("show_ssd", asmond.curses.KEY_RIGHT)
                keys += ([27] if categories else []) + [ord("s"), ord("m"), ord("q")]
                result = self.run_keys(keys, persist_path=path, save_errors=("Disk full",))
                self.assertEqual(result["states"][-3]["settings_save_error"], "Disk full")
                self.assertEqual(result["states"][-2]["settings_save_error"], "")
                self.assertEqual(result["states"][-2]["status"], "settings saved")
                saved = json.loads(path.read_text())
                self.assertFalse(saved["show_ssd"])
                self.assertNotIn("settings_save_error", saved)

    def test_later_successful_preference_change_clears_previous_failure(self):
        keys = support.settings_keys("show_ssd", asmond.curses.KEY_RIGHT) + [asmond.curses.KEY_LEFT, ord("m"), ord("q")]
        result = self.run_keys(keys, save_errors=("Read only",))
        self.assertEqual(result["states"][-3]["settings_save_error"], "Read only")
        self.assertEqual(result["states"][-2]["settings_save_error"], "")
        self.assertTrue(result["args"].show_ssd)
        self.assertEqual(result["states"][-2]["status"], "settings saved")

    def test_save_notice_is_readable_in_both_panes_and_safe_at_terminal_boundaries(self):
        colors = support.LayoutFixtures.dashboard_colors()
        for height, width in ((12, 40), (24, 72), (24, 100), (61, 180)):
            for in_content in (False, True):
                with self.subTest(size=(height, width), content=in_content):
                    args = support.LayoutFixtures.dashboard_args()
                    args.menu_navigation = asmond.CategoryNavigation(asmond.menu_categories(root=False), in_content=in_content)
                    args.settings_save_error = "Permission denied\n\x1b[31m " + "界" * 200
                    window = support.LayoutFixtures.RecordingWindow(height, width)
                    with mock.patch.object(rendering, "safe_addstr", wraps=rendering.safe_addstr) as write:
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
        args = support.LayoutFixtures.dashboard_args()
        args.menu_navigation = asmond.CategoryNavigation(asmond.menu_categories(root=False), in_content=True)
        args.settings_save_error = ""
        window = support.LayoutFixtures.RecordingWindow(24, 100)
        asmond.draw_menu_overlay(window, support.LayoutFixtures.dashboard_colors(), args, 0,
                                 "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery")
        self.assertNotIn("Not saved", window.rendered())
        self.assertIn("theme", window.rendered().lower())

    def test_dashboard_resize_keeps_usable_menu_and_help_visible_below_dashboard_minimum(self):
        args = support.LayoutFixtures.dashboard_args()
        args.menu_navigation = asmond.CategoryNavigation(asmond.menu_categories(root=False))
        args.help_navigation = asmond.CategoryNavigation(asmond.HELP_CATEGORIES)
        args.settings_save_error = "Permission denied"
        for help_visible in (False, True):
            with self.subTest(help_visible=help_visible):
                win = support.LayoutFixtures.RecordingWindow(12, 40)
                win.erase = lambda: None
                win.refresh = lambda: None
                asmond.draw_dashboard(win, asmond.MetricSample(), asmond.History(10), asmond.MemoryStats(),
                    asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [], support.LayoutFixtures.dashboard_colors(),
                    args, "test", "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery", 0, None,
                    (), help_visible, not help_visible, 0, False, False, 0, "", False)
                self.assertIn("HELP" if help_visible else "MENU", win.rendered())
                self.assertIn("Categories", win.rendered())
                if not help_visible:
                    self.assertIn("Not saved", win.rendered())
                    self.assertIn("s retry", win.rendered())
