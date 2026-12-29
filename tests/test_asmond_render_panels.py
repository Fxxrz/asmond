"""Domain tests with shared default-deny fixture ownership."""
from asmond_app import asmond_rendering as rendering
from tests import asmond_test_support as support
import argparse
import contextlib
import io
from dataclasses import replace
from unittest import mock
from tests.asmond_test_support import asmond


class RenderPanelsTests(support.LayoutFixtures, support.IsolatedTestCase):
    def test_process_sort_highlight_follows_visible_column_and_gpu_fallback(self) -> None:
        class AttributeWindow(self.RecordingWindow):
            def __init__(self) -> None:
                super().__init__()
                self.attributes: dict[tuple[int, str], int] = {}

            def addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
                super().addstr(y, x, text, attr)
                self.attributes[y, text] = attr

        processes = [asmond.ProcessInfo(12, 3.0, 4.0, 500, "demo")]
        colors = self.dashboard_colors()
        colors["warn"] = 1
        for sort_key, expected in (("pid", "PID"), ("cpu", "CPU%"), ("ram", "RAM%"), ("mem", "MEM"), ("name", "COMMAND"), ("gpu", "CPU%")):
            with self.subTest(sort_key=sort_key):
                window = AttributeWindow()
                asmond.draw_process_section(window, 0, 0, 15, 90, processes, sort_key, 0, None, colors)
                self.assertNotIn((1, "GPU%"), window.attributes)
                highlighted = [
                    label
                    for label in ("PID", "CPU%", "RAM%", "MEM")
                    if window.attributes[1, label] == colors["warn"] | asmond.curses.A_BOLD
                ]
                if sort_key == "name":
                    self.assertEqual(highlighted, [])
                    self.assertEqual(window.attributes[1, "COMMAND ↵"], colors["warn"] | asmond.curses.A_BOLD | asmond.curses.A_UNDERLINE)
                else:
                    self.assertEqual(highlighted, [expected])
                    self.assertEqual(window.attributes[1, "COMMAND"], colors["muted"])
                if sort_key == "gpu":
                    self.assertIn("sort cpu", window.rendered_row(0))

        processes[0].gpu_pct = 0.0
        window = AttributeWindow()
        asmond.draw_process_section(window, 0, 0, 15, 90, processes, "gpu", 0, None, colors)
        self.assertEqual(window.attributes[1, "GPU%"], colors["warn"] | asmond.curses.A_BOLD)

    def test_fixed_charge_blocks_show_missing_source_without_fallback(self) -> None:
        for panel_id, title, message in (
            ("battery", "BATTERY", "no battery telemetry"),
            ("power_input", "POWER INPUT", "no charge-input telemetry"),
            ("cable", "CABLE", "no public cable telemetry"),
        ):
            with self.subTest(panel_id=panel_id):
                window = self.RecordingWindow()
                placement = asmond.PanelPlacement(panel_id, asmond.Rect(0, 0, 8, 90), "normal")
                asmond.draw_charge_panel(
                    window, placement, "usb", asmond.BatteryStats(), asmond.UsbCStats(), self.dashboard_colors(),
                )
                self.assertIn(title, window.rendered_row(0))
                self.assertIn(message, window.rendered_row(1))

    def test_power_input_panel_does_not_guess_usb_c_without_correlated_input(self) -> None:
        usb_c = asmond.usb_c_stats_from_item(
            {
                "ExternalConnected": True,
                "PortControllerInfo": [{}],
                "FedDetails": [{}],
            },
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "ConnectionActive": 1,
                    "TransportsActive": ["USB3"],
                }
            ],
        )
        self.assertIsNone(usb_c.active_port)
        self.assertFalse(asmond.charge_input_active(usb_c))

        window = self.RecordingWindow()
        colors = {"good": 0, "muted": 0, "fg": 0, "warn": 0}
        asmond.draw_usb_c_section(window, 0, 0, 8, 50, usb_c, colors)

        self.assertIn("Input", window.rendered_row(1))
        self.assertIn("n/a", window.rendered_row(1))
        self.assertNotIn("USB-C", window.rendered_row(1))

    def test_power_input_provenance_agrees_across_panel_report_and_inspector(self):
        port = asmond.UsbCPortStats("USB-C 1", connected=True, voltage_v=15, current_a=2, power_w=30)
        stats = asmond.UsbCStats(ports=[port], active_index=0, external_connected=True, input_kind="usb-c",
                                 system_voltage_v=19.5, system_power_w=0,
                                 adapter_voltage_v=20, adapter_current_a=2.5, adapter_contract_power_w=50,
                                 adapter_power_w=65)
        adapter = replace(stats, system_power_w=None)
        pd = replace(adapter, adapter_contract_power_w=None)
        rated = asmond.UsbCStats(external_connected=True, input_kind="ac", adapter_power_w=65)
        for usb, power, code, long_label, short_label, provenance in (
            (stats, "0.0 W", "measured", "", "", "PowerTelemetryData.SystemPowerIn"),
            (adapter, "50.0 W", "adapter_details", "adapter VxA", "VxA", "reported adapter voltage × current"),
            (pd, "30.0 W", "pd_contract", "PD contract", "PD", "decoded active USB-PD contract"),
            (rated, "n/a", "unavailable", "", "", "no usable reading"),
            (replace(stats, external_connected=False), "n/a", "unavailable", "", "", "no usable reading"),
        ):
            with self.subTest(code=code, connected=usb.external_connected):
                report = asmond.usb_to_report_dict(usb)
                self.assertEqual((report["power"], report["power_source"]), (power, code))
                sources = asmond.data_source_rows(argparse.Namespace(mock=False), None, asmond.MemoryStats(),
                                                  asmond.BatteryStats(), usb, asmond.IoStats(), [])
                self.assertIn(("Input power", power, provenance), sources)
                colors = {"good": 0, "muted": 0, "fg": 0, "warn": 0}
                full, compact = self.RecordingWindow(), self.RecordingWindow()
                asmond.draw_usb_c_section(full, 0, 0, 8, 54, usb, colors)
                asmond.draw_usb_c_section(compact, 0, 0, 3, 24, usb, colors, detail="compact")
                self.assertIn(f"{power} · {long_label}" if long_label else power, full.rendered_row(2))
                if code == "measured":
                    self.assertIn(power, compact.rendered_row(2))
                    self.assertNotIn("meas", full.rendered_row(2))
                    self.assertNotIn("meas", compact.rendered_row(2))
                elif short_label:
                    self.assertIn(f"{power} · {short_label}", compact.rendered_row(2))
                elif usb is rated:
                    self.assertIn("Rating", compact.rendered_row(2))
                    self.assertIn("65.0 W", compact.rendered_row(2))
                else:
                    self.assertIn("n/a", compact.rendered_row(2))
                    self.assertEqual(report["adapter_rating"], "n/a")
                    self.assertEqual(report["active_port"], "n/a")
                    self.assertTrue(any(label == "Graph input power" and value == "n/a" for label, value, _ in sources))
                if usb.external_connected:
                    self.assertEqual(report["adapter_rating_source"], "adapter_rating")
                    self.assertIn("Rating", full.rendered())
                    self.assertIn("65.0 W", full.rendered())
        measured = asmond.usb_to_report_dict(stats)
        self.assertEqual((measured["voltage"], measured["voltage_source"]), ("19.5 V", "measured"))
        self.assertEqual((measured["current"], measured["current_source"]), ("2.50 A", "adapter_details"))

    def test_power_input_panel_uses_the_same_unknown_state_as_report(self) -> None:
        usb_c = asmond.usb_c_stats_from_item(
            {},
            [
                {
                    "PortDescription": "Port-USB-C@1",
                    "PortType": 2,
                    "PortNumber": 1,
                    "ConnectionActive": False,
                }
            ],
        )
        self.assertEqual(asmond.usb_to_report_dict(usb_c)["state"], "unknown")

        window = self.RecordingWindow()
        colors = {"good": 0, "muted": 0, "fg": 0, "warn": 0}
        asmond.draw_usb_c_section(window, 0, 0, 8, 50, usb_c, colors)

        self.assertIn("State", window.rendered_row(0))
        self.assertIn("unknown", window.rendered_row(0))

    def test_box_uses_one_complete_unicode_border_or_one_complete_acs_fallback(self) -> None:
        class BoxWindow:
            def __init__(self) -> None:
                self.characters: list[tuple[int, int, object]] = []
                self.strings: list[tuple[int, int, str]] = []
                self.encoding = "utf-8"

            def getmaxyx(self) -> tuple[int, int]:
                return 20, 40

            def attron(self, _attr: int) -> None:
                pass

            def attroff(self, _attr: int) -> None:
                pass

            def hline(self, *_args) -> None:
                pass

            def vline(self, *_args) -> None:
                pass

            def addch(self, y: int, x: int, char: object) -> None:
                self.characters.append((y, x, char))

            def addstr(self, y: int, x: int, text: str, _attr: int = 0) -> None:
                self.strings.append((y, x, text))

        window = BoxWindow()
        acs_names = ("ACS_HLINE", "ACS_VLINE", "ACS_ULCORNER", "ACS_URCORNER", "ACS_LLCORNER", "ACS_LRCORNER")
        patches = [mock.patch.object(asmond.curses, name, index, create=True) for index, name in enumerate(acs_names, 1)]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            asmond.draw_box(window, 1, 2, 5, 10, "TEST", 0)

        self.assertEqual(window.characters, [])
        self.assertIn((1, 2, "╭────────╮"), window.strings)
        self.assertIn((5, 2, "╰────────╯"), window.strings)
        self.assertEqual(sum(text == "│" for _y, _x, text in window.strings), 6)

        square = BoxWindow()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            unicode_border = stack.enter_context(mock.patch.object(rendering, "draw_unicode_box_border"))
            asmond.draw_box(square, 1, 2, 5, 10, "TEST", 0, rounded=False)
        unicode_border.assert_not_called()
        self.assertEqual(len(square.characters), 4)
        self.assertEqual(square.strings, [(1, 4, " TEST ")])

        class FallbackBoxWindow(BoxWindow):
            encoding = "ascii"

            def __init__(self) -> None:
                super().__init__()
                self.encoding = "ascii"

            def addstr(self, y: int, x: int, text: str, _attr: int = 0) -> None:
                super().addstr(y, x, text, _attr)

        fallback = FallbackBoxWindow()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            asmond.draw_box(fallback, 1, 2, 5, 10, "TEST", 0)

        self.assertEqual(len(fallback.characters), 4)
        self.assertFalse(any(any(glyph in text for glyph in asmond.ROUNDED_BOX_GLYPHS) for _y, _x, text in fallback.strings))

    def test_clock_panel_rows_keep_apple_silicon_cluster_labels(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="apple",
            p_freq_mhz=3200.0,
            e_freq_mhz=1800.0,
            gpu_freq_mhz=600.0,
            raw_keys=12,
        )

        rows = asmond.clock_panel_rows(sample)
        labels = [label for label, _value in rows]

        self.assertEqual(rows, [("P cores", "3.20 GHz"), ("E cores", "1.80 GHz"), ("GPU", "600 MHz")])
        self.assertNotIn("CPU", labels)
        self.assertNotIn("Cores", labels)
        self.assertNotIn("Temp avg", labels)
        self.assertNotIn("Temp max", labels)

    def test_thermals_panel_displays_raw_performance_limits_without_false_throttling(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "thermal_pressure": "Nominal",
                "processor": {
                    "package_watts": 5.0,
                    "packages": [
                        {"perf_limit_reasons": ["CPU LIMIT THERMAL", "CPU LIMIT TURBO_ATTENUATION"]}
                    ],
                },
            }
        )
        window = self.RecordingWindow()
        placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 7, 100), "normal")
        colors = {"bad": 0, "good": 0, "warn": 0, "muted": 0}
        old_draw_box = rendering.draw_box
        try:
            rendering.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), colors)
        finally:
            rendering.draw_box = old_draw_box

        rendered = "\n".join(window.rendered_row(y) for y in range(7))
        self.assertIn("Pressure", rendered)
        self.assertIn("Nominal", rendered)
        self.assertIn("Throttled", rendered)
        self.assertIn("no", rendered)
        self.assertIn("Perf reason", rendered)
        self.assertIn("CPU LIMIT THERMAL, CPU LIMIT TURBO_ATTENUATION", rendered)
        self.assertNotIn("Throttle    CPU LIMIT", rendered)

    def test_thermals_panel_shows_verified_hotspot_and_physical_sensors(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="apple",
            cpu_temp_avg_c=41.5,
            cpu_temp_max_c=45.5,
            cpu_temp_max_label="E5",
            gpu_temp_avg_c=38.2,
            gpu_temp_max_c=42.0,
            pmu_temp_avg_c=31.8,
            pmu_temp_max_c=35.3,
            airport_temp_c=31.6,
            power_supply_temp_c=31.5,
            trackpad_temp_c=27.0,
            trackpad_actuator_temp_c=25.8,
            soc_temp_c=41.5,
            temp_max_c=45.5,
            thermal_pressure="Nominal",
            throttled=False,
        )
        window = self.RecordingWindow()
        placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 8, 50), "normal")
        colors = {"bad": 0, "good": 0, "warn": 0, "muted": 0}
        old_draw_box = rendering.draw_box
        try:
            rendering.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), colors)
        finally:
            rendering.draw_box = old_draw_box

        rendered = "\n".join(window.rendered_row(y) for y in range(8))
        self.assertIn("Pressure", rendered)
        self.assertIn("Nominal", rendered)
        self.assertIn("Throttled", rendered)
        self.assertIn("Hot", rendered)
        self.assertIn("45.5°C · E5", rendered)
        self.assertIn("PMU avg", rendered)
        self.assertIn("31.8°C", rendered)
        self.assertIn("Power supply", rendered)
        self.assertIn("Airport", rendered)
        self.assertIn("Trackpad", rendered)
        self.assertIn("Trackpad act", rendered)
        self.assertNotIn("Temp avg", rendered)
        self.assertNotIn("Batt temp", rendered)
        sensor_label = next(entry for entry in window.entries if entry[2] == "Power supply")
        sensor_value = next(entry for entry in window.entries if entry[2] == "31.5°C")
        self.assertGreaterEqual(sensor_value[1] - (sensor_label[1] + len(sensor_label[2])), 2)
        hot_label = next(entry for entry in window.entries if entry[2] == "Hot")
        hot_value = next(entry for entry in window.entries if entry[2] == "45.5°C · E5")
        self.assertGreaterEqual(hot_value[1] - (hot_label[1] + len(hot_label[2])), 2)

        wide_window = self.RecordingWindow()
        wide_placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 8, 60), "normal")
        try:
            rendering.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_thermals_panel(wide_window, wide_placement, sample, asmond.BatteryStats(), colors)
        finally:
            rendering.draw_box = old_draw_box
        wide_rendered = "\n".join(wide_window.rendered_row(y) for y in range(8))
        self.assertIn("45.5°C · CPU@E5", wide_rendered)

    def test_hotspot_uses_hottest_verified_sensor_and_source(self) -> None:
        sample = asmond.MetricSample(
            cpu_temp_max_c=45.5,
            gpu_temp_max_c=42.0,
            pmu_temp_max_c=47.2,
            power_supply_temp_c=31.5,
        )

        self.assertEqual(asmond.thermal_hotspot(sample), (47.2, "PMU"))

    def test_hotspot_identifies_a_verified_cpu_core(self) -> None:
        sample = asmond.MetricSample(cpu_temp_max_c=45.5, cpu_temp_max_label="E5")

        self.assertEqual(asmond.thermal_hotspot(sample), (45.5, "CPU@E5"))

    def test_power_panel_places_cpu_and_gpu_average_temperatures_in_own_column(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="apple",
            soc_power_mw=5000.0,
            cpu_power_mw=2500.0,
            gpu_power_mw=800.0,
            ane_power_mw=0.0,
            cpu_temp_avg_c=43.3,
            gpu_temp_avg_c=39.1,
        )
        window = self.RecordingWindow()
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = rendering.draw_box
        try:
            rendering.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_power_section(
                window,
                0,
                0,
                7,
                50,
                sample,
                asmond.History(8),
                asmond.BatteryStats(),
                1.0,
                colors,
            )
        finally:
            rendering.draw_box = old_draw_box

        rendered = "\n".join(window.rendered_row(y) for y in range(7))
        self.assertIn("temp avg", rendered)
        self.assertIn("CPU", rendered)
        self.assertIn("43.3°C", rendered)
        self.assertIn("GPU", rendered)
        self.assertIn("39.1°C", rendered)
        temp_header = next(entry for entry in window.entries if entry[2] == "temp avg")
        average_header = next(entry for entry in window.entries if entry[2] == "30s avg")
        peak_header = next(entry for entry in window.entries if entry[2] == "peak")
        self.assertLess(average_header[1], peak_header[1])
        self.assertLess(peak_header[1], temp_header[1])
        self.assertGreaterEqual(peak_header[1] - (average_header[1] + len(average_header[2])), 3)
        self.assertGreaterEqual(temp_header[1] - (peak_header[1] + len(peak_header[2])), 3)
        self.assertIsNone(asmond.power_row_temperature(sample, "soc"))
        self.assertIsNone(asmond.power_row_temperature(sample, "ane"))
        self.assertIsNone(
            asmond.power_row_temperature(
                asmond.MetricSample(telemetry_source="intel", soc_temp_c=80.0),
                "cpu",
            )
        )

    def test_power_panel_spreads_summary_columns_when_space_is_available(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="apple",
            soc_power_mw=5000.0,
            cpu_power_mw=2500.0,
            gpu_power_mw=800.0,
            cpu_temp_avg_c=43.3,
            gpu_temp_avg_c=39.1,
        )
        window = self.RecordingWindow()
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = rendering.draw_box
        try:
            rendering.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_power_section(
                window,
                0,
                0,
                7,
                90,
                sample,
                asmond.History(8),
                asmond.BatteryStats(),
                1.0,
                colors,
            )
        finally:
            rendering.draw_box = old_draw_box

        headers = {text: x for _, x, text in window.entries if text in {"temp avg", "30s avg", "peak"}}
        average_gap = headers["peak"] - (headers["30s avg"] + len("30s avg"))
        temperature_gap = headers["temp avg"] - (headers["peak"] + len("peak"))
        self.assertGreaterEqual(average_gap, 7)
        self.assertGreaterEqual(temperature_gap, 7)

    def test_graph_gradient_uses_smooth_palette_and_legacy_fallback(self) -> None:
        gradient_colors = {"dim": 1, "good": 2, "warn": 3, "bad": 4}
        gradient_colors.update({f"graph_{index}": 100 + index for index in range(11)})

        self.assertEqual(asmond.graph_gradient_attr(None, gradient_colors, warn_at=0.55, bad_at=0.85), 1)
        self.assertEqual(asmond.graph_gradient_attr(0.01, gradient_colors, warn_at=0.55, bad_at=0.85), 100)
        self.assertEqual(asmond.graph_gradient_attr(0.50, gradient_colors, warn_at=0.55, bad_at=0.85), 105)
        self.assertEqual(asmond.graph_gradient_attr(1.00, gradient_colors, warn_at=0.55, bad_at=0.85), 110)
        self.assertEqual(asmond.power_graph_attr(50.0, 100.0, gradient_colors), 105)
        self.assertEqual(asmond.load_graph_attr(50.0, gradient_colors), 105)
        self.assertEqual(asmond.io_graph_attr(50.0, 100.0, gradient_colors), 105)

        basic_colors = {"dim": 1, "good": 2, "warn": 3, "bad": 4}
        self.assertEqual(asmond.power_graph_attr(54.0, 100.0, basic_colors), 2)
        self.assertEqual(asmond.power_graph_attr(55.0, 100.0, basic_colors), 3)
        self.assertEqual(asmond.power_graph_attr(85.0, 100.0, basic_colors), 4)
        self.assertEqual(asmond.load_graph_attr(59.0, basic_colors), 2)
        self.assertEqual(asmond.load_graph_attr(60.0, basic_colors), 3)
        self.assertEqual(asmond.load_graph_attr(90.0, basic_colors), 4)

    def test_color_initialization_keeps_mono_theme_monochrome(self) -> None:
        initialized: list[tuple[int, int, int]] = []

        def init_pair(pair: int, foreground: int, background: int) -> None:
            initialized.append((pair, foreground, background))

        with (
            mock.patch.object(asmond.curses, "has_colors", return_value=True),
            mock.patch.object(asmond.curses, "start_color"),
            mock.patch.object(asmond.curses, "use_default_colors"),
            mock.patch.object(asmond.curses, "init_pair", side_effect=init_pair),
            mock.patch.object(asmond.curses, "color_pair", side_effect=lambda pair: pair * 100),
            mock.patch.object(asmond.curses, "COLORS", 256, create=True),
            mock.patch.object(asmond.curses, "COLOR_PAIRS", 256, create=True),
        ):
            classic = asmond.init_colors("classic")
            classic_calls = tuple(initialized)
            initialized.clear()
            mono = asmond.init_colors("mono")
            mono_calls = tuple(initialized)

        self.assertEqual(len([key for key in classic if key.startswith("graph_")]), 11)
        self.assertFalse([key for key in mono if key.startswith("graph_")])
        self.assertEqual(len(classic_calls), 7 + 11)
        self.assertEqual(len(mono_calls), 7)

    def test_battery_panel_uses_two_columns_and_owns_battery_temperature(self) -> None:
        battery = asmond.BatteryStats(
            charge_pct=78.0,
            charging=True,
            power_mw=12000.0,
            time_remaining_min=85,
            health_pct=91.0,
            cycle_count=120,
            temperature_c=29.7,
            max_capacity=4500,
            design_capacity=5000,
        )
        window = self.RecordingWindow()
        colors = {"muted": 0, "fg": 0, "warn": 0, "good": 0}

        asmond.draw_battery_section(window, 0, 0, 6, 46, battery, colors)

        rendered = "\n".join(window.rendered_row(y) for y in range(6))
        self.assertIn("Charge 78%", rendered)
        self.assertIn("Health 91%", rendered)
        self.assertIn("Temp   29.7°C", rendered)
        self.assertIn("Design 4500/5000 mAh", rendered)

        narrow_window = self.RecordingWindow()
        asmond.draw_battery_section(narrow_window, 0, 0, 6, 35, battery, colors)
        narrow_rendered = "\n".join(narrow_window.rendered_row(y) for y in range(6))
        self.assertIn("Temp", narrow_rendered)
        self.assertIn("29.7°C", narrow_rendered)
        for row_y in {entry_y for entry_y, _, _ in narrow_window.entries}:
            entries = sorted(
                (entry_x, entry_x + len(text) - 1)
                for entry_y, entry_x, text in narrow_window.entries
                if entry_y == row_y
            )
            self.assertTrue(all(left[1] < right[0] for left, right in zip(entries, entries[1:])))

    def test_clock_panel_rows_use_single_intel_cpu_clock(self) -> None:
        sample = asmond.MetricSample(
            telemetry_source="intel",
            p_freq_mhz=2300.0,
            gpu_freq_mhz=750.0,
            raw_keys=12,
            cores=[
                asmond.CoreMetric("C0", freq_mhz=2200.0),
                asmond.CoreMetric("C1", freq_mhz=2400.0),
            ],
        )

        rows = asmond.clock_panel_rows(sample)
        labels = [label for label, _value in rows]

        self.assertEqual(rows, [("CPU", "2.30 GHz"), ("GPU", "750 MHz")])
        self.assertNotIn("P cores", labels)
        self.assertNotIn("E cores", labels)
        self.assertNotIn("Cores", labels)

    def test_clock_panel_rows_use_intel_label_without_core_rows(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "processor": {
                    "package_watts": 6.1,
                    "cpu_watts": 2.9,
                    "freq_hz": 2_170_000_000,
                }
            }
        )

        rows = asmond.clock_panel_rows(sample)
        labels = [label for label, _value in rows]

        self.assertEqual(rows[0], ("CPU", "2.17 GHz"))
        self.assertNotIn("P cores", labels)
        self.assertNotIn("E cores", labels)

    def test_power_graph_live_label_hides_unsupported_ane(self) -> None:
        history = asmond.History(8)
        sample = asmond.MetricSample(
            telemetry_source="apple",
            soc_power_mw=1200.0,
            cpu_power_mw=800.0,
            gpu_power_mw=200.0,
        )

        label = asmond.power_graph_live_label(sample, history)

        self.assertEqual(label, "SoC 1.20 W  CPU 800 mW  GPU 200 mW")
        self.assertNotIn("ANE", label)

    def test_power_graph_live_label_uses_package_on_intel(self) -> None:
        history = asmond.History(8)
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=6100.0, cpu_power_mw=2900.0)

        label = asmond.power_graph_live_label(sample, history)

        self.assertEqual(label, "Package 6.10 W  CPU 2.90 W")
        self.assertEqual(asmond.selected_power_label("soc", sample), "Package")

    def test_intel_host_keeps_package_label_before_or_between_full_samples(self) -> None:
        partial = asmond.sample_from_plist({"smc": {"cpu_die": 79.2, "fan": 1200}})
        self.assertIsNone(partial.telemetry_source)
        old_host_machine = asmond.HOST_MACHINE
        try:
            asmond.HOST_MACHINE = "x86_64"
            self.assertTrue(asmond.is_intel_sample(partial))
            self.assertEqual(asmond.total_power_label(), "Package")
            self.assertEqual(asmond.total_power_label(partial), "Package")
            self.assertEqual(asmond.selected_power_label("soc", partial), "Package")
            self.assertTrue(asmond.apply_system_cpu_usage(partial, 37.5))
            self.assertEqual(partial.cpu_usage_pct, 37.5)
            self.assertEqual(partial.cpu_usage_source, "mach")
            self.assertEqual(asmond.clock_panel_rows(partial)[0][0], "CPU")

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                asmond.print_sample(partial)
            self.assertIn("Package:", output.getvalue())
            self.assertNotIn("SoC/Total:", output.getvalue())
            self.assertNotIn("P usage:", output.getvalue())

            explicit_apple = asmond.MetricSample(telemetry_source="apple")
            self.assertFalse(asmond.is_intel_sample(explicit_apple))
            self.assertEqual(asmond.total_power_label(explicit_apple), "SoC")
        finally:
            asmond.HOST_MACHINE = old_host_machine

    def test_intel_package_label_propagates_to_menu_and_graph_hotkeys(self) -> None:
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=6100.0)
        self.assertEqual(
            asmond.menu_value_text(
                "upper_power",
                argparse.Namespace(),
                "soc",
                "cpu",
                "disk_read",
                "net_in",
                "rows",
                "hidden",
                "cpu",
                "battery",
                sample,
            ),
            "Package",
        )

        window = self.RecordingWindow()
        colors = {"fg": 0, "muted": 0, "warn": 0}
        asmond.draw_power_mode_legend(window, 0, 100, "soc", "soc", ("soc",), sample, colors)
        legend = window.rendered_row(0)
        self.assertIn("upper S Package", legend)
        self.assertIn("lower s Package", legend)

    def test_intel_package_value_does_not_overlap_power_panel_label(self) -> None:
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=6100.0, cpu_power_mw=2900.0)
        history = asmond.History(8)
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = rendering.draw_box
        try:
            rendering.draw_box = lambda *_args, **_kwargs: None
            for detail, height, width in (("compact", 5, 40), ("normal", 7, 50)):
                with self.subTest(detail=detail):
                    window = self.RecordingWindow()
                    asmond.draw_power_section(
                        window,
                        0,
                        0,
                        height,
                        width,
                        sample,
                        history,
                        asmond.BatteryStats(),
                        1.0,
                        colors,
                        detail,
                    )
                    label_y, label_x, label = next(entry for entry in window.entries if entry[2] == "Package")
                    value_y, value_x, _value = next(entry for entry in window.entries if entry[2] == "6.10 W")
                    self.assertEqual(value_y, label_y)
                    self.assertGreaterEqual(value_x, label_x + len(label) + 1)
        finally:
            rendering.draw_box = old_draw_box

    def test_power_panel_hides_summaries_when_narrow_values_would_overlap(self) -> None:
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=123_450.0, cpu_power_mw=99_990.0)
        window = self.RecordingWindow()
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = rendering.draw_box
        try:
            rendering.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_power_section(
                window,
                0,
                0,
                7,
                34,
                sample,
                asmond.History(8),
                asmond.BatteryStats(),
                1.0,
                colors,
            )
        finally:
            rendering.draw_box = old_draw_box

        self.assertNotIn("30s avg", [text for _, _, text in window.entries])
        self.assertNotIn("peak", [text for _, _, text in window.entries])
        for y in {entry_y for entry_y, _, _ in window.entries}:
            entries = sorted((x, x + len(text) - 1) for entry_y, x, text in window.entries if entry_y == y)
            self.assertTrue(all(left[1] < right[0] for left, right in zip(entries, entries[1:])))

    def test_compact_intel_power_panel_keeps_unit_at_minimum_two_column_width(self) -> None:
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=100_000.0, cpu_power_mw=99_990.0)
        window = self.RecordingWindow()
        colors = {"accent": 0, "muted": 0, "fg": 0, "warn": 0}
        old_draw_box = rendering.draw_box
        try:
            rendering.draw_box = lambda *_args, **_kwargs: None
            asmond.draw_power_section(
                window,
                0,
                0,
                5,
                38,
                sample,
                asmond.History(8),
                asmond.BatteryStats(),
                1.0,
                colors,
                "compact",
            )
        finally:
            rendering.draw_box = old_draw_box

        self.assertIn("100.00 W", [text for _, _, text in window.entries])

    def test_power_graph_live_label_keeps_real_zero_ane(self) -> None:
        history = asmond.History(8)
        sample = asmond.MetricSample(soc_power_mw=1200.0, cpu_power_mw=800.0, gpu_power_mw=200.0, ane_power_mw=0.0)

        label = asmond.power_graph_live_label(sample, history)

        self.assertIn("ANE/NPU 0 mW", label)

    def test_power_panel_rows_do_not_include_battery(self) -> None:
        history = asmond.History(8)
        sample = asmond.MetricSample(soc_power_mw=1200.0, cpu_power_mw=800.0, gpu_power_mw=200.0, ane_power_mw=0.0)
        rows = [mode for mode in asmond.supported_power_modes(sample, history)]

        self.assertEqual(rows, ["soc", "cpu", "gpu", "ane"])

    def test_ram_detail_rows_put_free_before_swap(self) -> None:
        memory = asmond.MemoryStats(
            total_bytes=24 * 1024**3,
            free_bytes=512 * 1024**2,
            cached_bytes=4 * 1024**3,
            available_bytes=6 * 1024**3,
            active_bytes=8 * 1024**3,
            wired_bytes=3 * 1024**3,
            compressed_bytes=2 * 1024**3,
            swap_total_bytes=4 * 1024**3,
            swap_used_bytes=1024**3,
        )

        labels = [label for label, _text, _value, _good in asmond.memory_detail_value_rows(memory)]

        self.assertEqual(labels[:4], ["Phys", "Free", "Swap", "Cache"])

    def test_swap_pairs_fit_the_actual_ram_rectangle_without_truncating_amounts(self):
        colors = self.dashboard_colors()
        for used, total in ((1536 * 1024**2, 3 * 1024**3), (1023 * 1024**2, 2 * 1024**3),
                            (1000 * 1024**3, 1023 * 1024**3), (0, 2 * 1024**3)):
            memory = asmond.MemoryStats(swap_used_bytes=used, swap_total_bytes=total)
            text = asmond.memory_swap_text(memory)
            for width in (0, 5, 8, 9, 15, 25, 28, 40, 72):
                win = self.RecordingWindow(20, 120)
                asmond.draw_memory_detail_rows(win, 5, 11, 1, width,
                                              [("Swap", text, used, False)], colors)
                with self.subTest(used=used, total=total, width=width):
                    self.assertTrue(all(11 <= x and x + len(value) <= 11 + width for _y, x, value in win.entries))
                    if width - 8 >= len(text):
                        self.assertIn(text, win.rendered_row(5))
                    elif width > 8:
                        self.assertIn("..."[:min(3, width - 8)], win.rendered_row(5))

    def test_nonzero_swap_stays_inside_ram_when_bandwidth_splits_the_panel(self):
        memory = asmond.mock_memory_stats(0)
        memory.swap_used_bytes, memory.swap_total_bytes = 1536 * 1024**2, 3 * 1024**3
        text = asmond.memory_swap_text(memory)
        for width in (30, 58, 60, 90):
            sample = asmond.MetricSample(memory_bandwidth_gbps={"DRAM": 120.0})
            win = self.RecordingWindow(30, 130)
            asmond.draw_memory_section(win, 3, 11, 20, width, memory, sample, self.dashboard_colors())
            with self.subTest(width=width):
                self.assertIn(text, win.rendered())
                self.assertTrue(all(11 <= x and x + len(value) <= 11 + width for _y, x, value in win.entries))

    def test_bandwidth_amounts_fit_without_losing_units_or_overrunning_rows(self):
        rows = [("BW DRAM", "120.00 GB/s"), ("BW CPU", "400.00 GB/s")]
        for height in (0, 1, 2, 3):
            for width in (0, 5, 8, 9, 10, 15, 24, 28, 30, 58):
                win = self.RecordingWindow(20, 100)
                drawn = asmond.draw_bandwidth_rows(win, 5, 11, height, width, rows, self.dashboard_colors())
                with self.subTest(width=width, height=height):
                    self.assertEqual(drawn, min(height, len(rows)) if width else 0)
                    self.assertTrue(all(11 <= x and x + len(value) <= 11 + width for _y, x, value in win.entries))
                    if width >= 20:
                        for offset, (_name, text) in enumerate(rows[:height]):
                            self.assertIn(text, win.rendered_row(5 + offset))

    def test_compact_swap_never_displays_a_partial_amount(self):
        for used, total in ((0, 2 * 1024**3), (1536 * 1024**2, 3 * 1024**3),
                            (1000 * 1024**3, 1023 * 1024**3)):
            memory = asmond.mock_memory_stats(0)
            memory.swap_used_bytes, memory.swap_total_bytes = used, total
            text = asmond.memory_swap_text(memory)
            for height in (7, 9, 12):
                for width in (30, 31, 32, 40, 60):
                    win = self.RecordingWindow(25, 100)
                    asmond.draw_memory_section(win, 3, 7, height, width, memory, None,
                                               self.dashboard_colors(), detail="compact")
                    expected = text if len(text) <= width - 11 else "..."
                    with self.subTest(used=used, width=width, height=height):
                        value = next(value for y, x, value in win.entries if y == 3 + height - 2 and x == 17)
                        self.assertEqual(value, expected)
                        self.assertTrue(all(7 <= x and x + len(value) <= 7 + width for _y, x, value in win.entries))

    def test_six_line_battery_panel_renders_all_four_rows(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden", charge_panel="battery")
        placement = layout.slot("right_lower")
        battery = asmond.BatteryStats(
            charge_pct=15.0,
            charging=False,
            power_mw=-3790.0,
            time_remaining_min=189,
            health_pct=96.0,
            cycle_count=69,
            temperature_c=23.8,
            max_capacity=4466,
            design_capacity=4629,
        )
        window = self.RecordingWindow()
        colors = {"muted": 0, "fg": 0, "warn": 0, "good": 0}

        asmond.draw_battery_section(
            window,
            placement.rect.y + 1,
            placement.rect.x + 2,
            placement.rect.h - 2,
            placement.rect.w - 4,
            battery,
            colors,
            placement.detail,
        )

        rendered = "\n".join(window.rendered_row(y) for y in range(placement.rect.y, placement.rect.y + placement.rect.h))
        for label in ("Charge", "State", "Power", "Time", "Health", "Cycles", "Temp", "Design"):
            self.assertIn(label, rendered)
