"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import asmond


class RenderDashboardTests(support.LayoutFixtures, support.IsolatedTestCase):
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
