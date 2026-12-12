"""Domain tests with shared default-deny fixture ownership."""
from asmond_app import asmond_rendering as rendering
from tests import asmond_test_support as support
import unicodedata
import itertools
import tempfile
import time
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond, asmond_settings


class ChargingGraphTests(support.IsolatedTestCase):
    def test_menu_switches_graph_without_changing_sources_or_layout(self):
        frames = [{"key": key} for key in support.settings_keys("graph_view", asmond.curses.KEY_RIGHT) + [ord("m"), ord("q")]]
        result = support.ProcessLoopFixtures().run_process_loop(frames, initial={"graph_view": "power", "upper_power_mode": "soc"})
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
        colors = support.LayoutFixtures.dashboard_colors()
        history = asmond.History(64)
        now = time.monotonic()
        for i in range(30):
            history.add_charge(asmond.BatteryStats(power_mw=(i - 15) * 1000), asmond.UsbCStats(system_power_w=None if i == 20 else 25, external_connected=True), now - 30 + i)
        for width, height in ((30, 7), (72, 10), (181, 14), (25, 5)):
            window = support.LayoutFixtures.RecordingWindow(height, width)
            asmond.draw_charging_graph(window, asmond.Rect(0, 0, height, width), history, colors)
            if width >= 30:
                self.assertIn("CHARGING GRAPH", window.rendered())
                self.assertTrue(any(any(0x2800 <= ord(c) <= 0x28FF for c in text) for _, _, text in window.entries))
            self.assertTrue(all(0 <= y < height and 0 <= x and x + len(text) <= width for y, x, text in window.entries))
        window = support.LayoutFixtures.RecordingWindow(10, 120)
        asmond.draw_charging_graph(window, asmond.Rect(0, 0, 10, 120), asmond.History(8), colors)
        self.assertIn("waiting for charge samples", window.rendered())

    def test_charging_graph_hides_pre_gap_live_values_until_fresh_data(self):
        history = asmond.History(8)
        history.add_charge(asmond.BatteryStats(power_mw=6100), asmond.UsbCStats(system_power_w=27), 100)
        history.add_gap(100.55)
        colors = support.LayoutFixtures.dashboard_colors()
        rect = asmond.Rect(0, 0, 15, 100)

        def render(now):
            window = support.LayoutFixtures.RecordingWindow(rect.h, rect.w)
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


class GraphSelectionStyleTests(support.IsolatedTestCase):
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
        support.assert_header_styles(self)

    def test_selected_label_uses_one_color_including_its_shortcut(self):
        class Window(support.LayoutFixtures.RecordingWindow):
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


class InterimUnicodeRegressions(support.IsolatedTestCase):
    @staticmethod
    def cells(text):
        return sum(0 if unicodedata.combining(c) or unicodedata.category(c) in {"Mn", "Me"}
                   else 2 if unicodedata.east_asian_width(c) in {"W", "F"} else 1 for c in text)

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
            colors = support.LayoutFixtures.dashboard_colors()
            win = support.LayoutFixtures.RecordingWindow(40, 180)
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
            with mock.patch.object(rendering, "draw_box"):
                asmond.draw_data_sources_overlay(win, colors, [("device", text, text)], 0)
            # 180-cell screen: centered inspector x=35, w=110.
            self.assertTrue(any(group in value for _, _, value in win.entries))
            self.assertTrue(all(x + cells(value) < 145 for _, x, value in win.entries if value.strip()))

    def test_safe_addstr_uses_terminal_cells_at_the_terminal_edge(self):
        win = support.LayoutFixtures.RecordingWindow(4, 12)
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
                            win = support.LayoutFixtures.RecordingWindow(30, 180)
                            row = asmond.ProcessInfo(123, 1, 2, 4096, text, full_command=text,
                                                     user=text, gpu_pct=gpu, cpu_power_mw=power)
                            asmond.draw_process_section(win, 3, 4, height, width, [row], "cpu", 0, None,
                                                        support.LayoutFixtures.dashboard_colors())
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
                    win = support.LayoutFixtures.RecordingWindow(40, 160)
                    win.encoding = encoding
                    rows = [("USB-C 1 device", text, "SOURCE_SENTINEL " + text * 8)]
                    with mock.patch.object(rendering, "draw_box"):
                        asmond.draw_data_sources_overlay(win, support.LayoutFixtures.dashboard_colors(), rows, 0)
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
        win = support.LayoutFixtures.RecordingWindow(40, 160)
        source = "界" * 80
        asmond.draw_data_sources_overlay(win, support.LayoutFixtures.dashboard_colors(), [("device", "value", source)], 0)
        chunks = [value for y, x, value in win.entries if y in (31, 32) and x == 27]
        self.assertEqual("".join(chunks), source)
        self.assertTrue(all(self.cells(value) <= 106 for value in chunks))

    def test_wide_custom_box_title_stays_inside_its_own_box(self):
        win = support.LayoutFixtures.RecordingWindow(30, 160)
        asmond.draw_box(win, 2, 5, 8, 40, "界" * 40, 0)
        self.assertTrue(all(x + self.cells(value) <= 45 for _, x, value in win.entries))

    def test_unicode_usb_names_stay_inside_cable_columns_and_panel(self):
        for text in ("绿联固态硬盘外置存储设备", "Cafe\u0301 " * 16):
            for marker in (False, True):
                for encoding in ("utf-8", "ascii"):
                    for width in (30, 48, 58, 72, 96):
                        with self.subTest(text=text[:4], marker=marker, encoding=encoding, width=width):
                            win = support.LayoutFixtures.RecordingWindow(12, 160)
                            win.encoding = encoding
                            device = asmond.UsbDeviceInfo(product=text, storage_model=text)
                            port = asmond.UsbCPortStats("USB-C 1", connected=True, data_link_query_supported=True, device_info=device,
                                                       cable_info=asmond.CableInfo(cable_type="Passive", max_power_w=240) if marker else None)
                            asmond.draw_cable_section(win, 1, 1, 8, width, asmond.UsbCStats(ports=[port]), support.LayoutFixtures.dashboard_colors())
                            for y, x, rendered in win.entries:
                                self.assertTrue(1 <= y < 9)
                                self.assertLessEqual(x + self.cells(rendered), 1 + width)
                                if width >= 58:
                                    left_w = max(26, (width - 2) // 2)
                                    if x < 1 + left_w + 2:
                                        self.assertLessEqual(x + self.cells(rendered), 1 + left_w)
                                if encoding == "ascii":
                                    self.assertTrue(rendered.isascii())
