"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
import argparse
from tests.asmond_test_support import asmond, asmond_layout


class RenderGeometryTests(support.LayoutFixtures, support.IsolatedTestCase):
    def test_new_custom_grids_render_all_assigned_areas(self) -> None:
        for grid, width, expected in (
            ("balanced", 120, ("POWER", "THERMALS", "CPU / GPU LOAD", "RAM")),
            ("columns", 181, ("POWER", "THERMALS", "RAM", "CPU / GPU LOAD", "CLOCKS", "BATTERY")),
            ("columns", 100, ("POWER", "THERMALS", "RAM", "CPU / GPU LOAD", "CLOCKS", "BATTERY")),
        ):
            with self.subTest(grid=grid, width=width):
                args = self.dashboard_args("custom", show_io=False)
                args.custom_grid = grid
                args.custom_slot = "cell_1"
                window = self.RecordingWindow(61, width)
                self.draw_test_dashboard(window, args)
                layout = asmond.dashboard_layout(61, width, "custom", False, "hidden", custom_grid=grid)
                self.assertEqual(len(layout.panels), len(expected) + 1)
                for index, title in enumerate(expected, 1):
                    rect = layout.slot(f"cell_{index}").rect
                    self.assertIn(title, window.rendered_row(rect.y)[rect.x:rect.x + rect.w])
                self.assertEqual(window.refresh_calls, 1)

    def test_narrow_grid_thermal_blocks_keep_complete_temperatures_and_sources(self) -> None:
        sample = self.dashboard_data()[0]
        for width in (48, 60, 72):
            with self.subTest(width=width):
                window = self.RecordingWindow(24, width)
                placement = asmond.PanelPlacement("thermals", asmond.Rect(0, 0, 24, width), "normal")
                asmond.draw_thermals_panel(window, placement, sample, asmond.BatteryStats(), self.dashboard_colors())
                rendered = window.rendered()
                for value in ("31.0°C", "30.5°C", "31.2°C", "27.2°C", "26.1°C"):
                    self.assertIn(value, rendered)
                self.assertIn("E5", rendered)

    def test_global_grid_menu_describes_current_raster_and_narrow_fallback(self) -> None:
        for grid, width, shape in (("classic", 100, "7 slots"), ("balanced", 120, "2 columns · 2 rows"), ("columns", 181, "3 columns · 2 rows"), ("columns", 100, "2 columns · 3 rows")):
            with self.subTest(grid=grid, width=width):
                args = self.dashboard_args("custom")
                args.custom_grid = grid
                window = self.RecordingWindow(40, width)
                layout = asmond.dashboard_layout(40, width, "custom", False, "hidden", custom_grid=grid)
                asmond.draw_tailor_overlay(window, layout, self.dashboard_colors(), args, True, 0, "", False)
                self.assertIn("Layout grid", window.rendered())
                self.assertIn(asmond_layout.CUSTOM_GRID_SPECS[grid].title, window.rendered())
                self.assertIn(shape, window.rendered())

    def test_grid_profiles_restore_separate_slot_assignments(self) -> None:
        classic = {"upper_left": {"panel": "battery", "detail": "normal"}}
        profiles, active = asmond_layout.switch_custom_grid("classic", classic, {}, "balanced")
        self.assertEqual(active, {})
        balanced = asmond_layout.update_custom_slot(active, "cell_1", "cable", "compact", "balanced")
        profiles, active = asmond_layout.switch_custom_grid("balanced", balanced, profiles, "columns")
        columns = asmond_layout.update_custom_slot(active, "cell_1", "process", grid="columns")
        profiles, restored = asmond_layout.switch_custom_grid("columns", columns, profiles, "classic")
        self.assertEqual(restored, classic)
        profiles, restored = asmond_layout.switch_custom_grid("classic", restored, profiles, "balanced")
        self.assertEqual(restored, balanced)
        self.assertEqual(profiles["columns"], columns)
        self.assertEqual(classic, {"upper_left": {"panel": "battery", "detail": "normal"}})

    def test_grid_slot_numbers_and_polling_follow_the_selected_grid(self) -> None:
        self.assertEqual(asmond_layout.custom_grid_slot_ids("classic"), asmond.CUSTOM_SLOT_IDS)
        for grid, count in (("balanced", 4), ("columns", 6)):
            self.assertEqual(asmond.tailor_slot_number("cell_1", grid), 1)
            self.assertEqual(asmond.tailor_slot_for_key(ord(str(count)), grid), f"cell_{count}")
            self.assertIsNone(asmond.tailor_slot_for_key(ord(str(count + 1)), grid))
            args = self.dashboard_args("custom", show_io=True)
            args.custom_grid = grid
            self.assertFalse(asmond.layout_uses_io(args))
            self.assertFalse(asmond.layout_uses_process(args, "hidden"))
            args.custom_layout = {"cell_1": {"panel": "io", "detail": "normal"}, "cell_2": {"panel": "process", "detail": "detail"}}
            self.assertTrue(asmond.layout_uses_io(args))
            self.assertTrue(asmond.layout_uses_process(args, "hidden"))

    def test_new_grid_geometry_keeps_all_cells_bounded_and_non_overlapping(self) -> None:
        for grid, count in (("balanced", 4), ("columns", 6)):
            for height in (24, 32, 48, 61):
                for width in (72, 100, 143, 144, 181):
                    with self.subTest(grid=grid, height=height, width=width):
                        layout = asmond.dashboard_layout(height, width, "custom", False, "hidden", custom_grid=grid)
                        self.assertEqual(len(layout.panels), count + 1)
                        for placement in layout.panels:
                            rect = placement.rect
                            self.assertGreaterEqual(rect.x, 0)
                            self.assertGreaterEqual(rect.y, 2)
                            self.assertGreaterEqual(rect.h, 3)
                            self.assertLessEqual(rect.x + rect.w, width)
                            self.assertLessEqual(rect.y + rect.h, height - 1)
                        for index, placement in enumerate(layout.panels):
                            left = placement.rect
                            for other in layout.panels[index + 1:]:
                                right = other.rect
                                self.assertFalse(left.x < right.x + right.w and right.x < left.x + left.w and left.y < right.y + right.h and right.y < left.y + left.h)

    def test_custom_dashboard_renders_tailor_editor_and_menu(self) -> None:
        custom_layout = {"right_middle": {"panel": "process", "detail": "detail"}}
        args = self.dashboard_args("custom", show_io=True, custom_layout=custom_layout)
        args.custom_name = "LLM view"
        window = self.RecordingWindow(61, 181)

        self.draw_test_dashboard(
            window,
            args,
            tailor_visible=True,
            tailor_menu_visible=True,
        )

        rendered = window.rendered()
        self.assertIn("TAILOR", rendered)
        self.assertIn("Custom panel", rendered)
        self.assertIn("LLM view", rendered)
        self.assertIn("PROCESSES", rendered)

    def test_custom_dashboard_keeps_independent_charge_sources(self) -> None:
        custom = {
            "upper_left": {"panel": "battery", "detail": "normal"},
            "upper_right": {"panel": "power_input", "detail": "normal"},
            "right_lower": {"panel": "cable", "detail": "normal"},
        }
        args = self.dashboard_args("custom", show_io=False, custom_layout=custom)
        for charge_mode in ("battery", "usb", "cable"):
            with self.subTest(charge_mode=charge_mode):
                window = self.RecordingWindow(61, 181)
                self.draw_test_dashboard(window, args, charge_panel=charge_mode)
                layout = asmond.dashboard_layout(61, 181, "custom", False, "hidden", custom, charge_mode)
                for slot_id, title, value in (
                    ("upper_left", "BATTERY", "Health"),
                    ("upper_right", "POWER INPUT", "MagSafe"),
                    ("right_lower", "CABLE", "USB4 Gen 3"),
                ):
                    rect = layout.slot(slot_id).rect
                    content = "\n".join(window.rendered_row(y)[rect.x:rect.x + rect.w] for y in range(rect.y, rect.y + rect.h))
                    self.assertIn(title, content)
                    self.assertIn(value, content)

    def test_every_selectable_tailor_block_renders_its_registered_content(self) -> None:
        sample, history, memory, battery, usb_c, io_stats, processes = self.dashboard_data()
        for panel_id in asmond.CUSTOM_PANEL_IDS:
            with self.subTest(panel_id=panel_id):
                window = self.RecordingWindow(25, 100)
                spec = asmond.PANEL_SPECS[panel_id]
                placement = asmond.PanelPlacement(panel_id, asmond.Rect(0, 0, 24, 100), spec.default_detail)
                asmond.draw_dashboard_panel(
                    window, placement, sample, history, memory, battery, usb_c, io_stats,
                    processes, self.dashboard_colors(), self.dashboard_args("custom"),
                    "soc", "cpu", "disk_read", "net_in", "rows", "cpu", "battery", 0, None, False,
                )
                title = "BATTERY" if panel_id == "charge" else spec.title.upper()
                self.assertIn(title, window.rendered_row(0))
                content = "\n".join(window.rendered_row(y).strip("│ ") for y in range(1, 23))
                self.assertTrue(content.strip())
        self.assertNotIn("power_graph", asmond.CUSTOM_PANEL_IDS)

    def test_tailor_editor_uses_friendly_names_and_reports_hidden_and_small_slots(self) -> None:
        for slot_id, panel_id, expected in (
            ("right_bottom", "io", ("Disk / Net", "normal (fixed)", "hidden at this size", "Slot hidden")),
            ("upper_left", "process", ("Processes", "detail (fixed)", "40x7", "Small slot")),
        ):
            with self.subTest(slot_id=slot_id):
                # Leave the optional bottom slot unconfigured so it is genuinely hidden.
                custom = {} if slot_id == "right_bottom" else {slot_id: {"panel": panel_id, "detail": "detail"}}
                args = self.dashboard_args("custom", show_io=False, custom_layout=custom)
                args.custom_slot = slot_id
                layout = asmond.dashboard_layout(40, 80, "custom", False, "hidden", custom)
                window = self.RecordingWindow(40, 80)
                asmond.draw_tailor_overlay(window, layout, self.dashboard_colors(), args, True, 0, "", False)
                for text in expected:
                    self.assertIn(text, window.rendered())

    def test_full_layout_geometry_matches_existing_dashboard_grid(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden")
        self.assertEqual(layout.slot("top").rect, asmond.Rect(2, 0, 11, 181))
        self.assertEqual(layout.slot("upper_left").rect, asmond.Rect(13, 0, 7, 90))
        self.assertEqual(layout.slot("upper_right").rect, asmond.Rect(13, 90, 7, 91))
        self.assertEqual(layout.slot("lower_left").rect, asmond.Rect(20, 0, 40, 90))
        self.assertEqual(layout.slot("right_top").rect, asmond.Rect(20, 90, 6, 91))
        self.assertEqual(layout.slot("right_middle").rect, asmond.Rect(26, 90, 26, 91))
        self.assertEqual(layout.slot("right_lower").rect, asmond.Rect(52, 90, 8, 91))
        self.assertIsNone(layout.slot("right_bottom"))
        self.assertTrue(layout.left_io_panel)

    def test_full_layout_gives_unused_battery_height_to_ram(self) -> None:
        battery_layout = asmond.dashboard_layout(
            61,
            181,
            "full",
            True,
            "hidden",
            charge_panel="battery",
        )
        usb_layout = asmond.dashboard_layout(
            61,
            181,
            "full",
            True,
            "hidden",
            charge_panel="usb",
        )

        self.assertEqual(battery_layout.slot("right_middle").rect, asmond.Rect(26, 90, 28, 91))
        self.assertEqual(battery_layout.slot("right_lower").rect, asmond.Rect(54, 90, 6, 91))
        self.assertEqual(battery_layout.slot("right_lower").detail, "normal")
        self.assertEqual(usb_layout.slot("right_middle").rect, asmond.Rect(26, 90, 26, 91))
        self.assertEqual(usb_layout.slot("right_lower").rect, asmond.Rect(52, 90, 8, 91))

    def test_full_layout_keeps_input_panel_tall_after_battery_fallback(self) -> None:
        effective = asmond.effective_charge_panel(
            "battery",
            asmond.BatteryStats(),
            asmond.UsbCStats(system_voltage_v=20.0),
        )

        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden", charge_panel=effective)

        self.assertEqual(effective, "usb")
        self.assertEqual(layout.slot("right_lower").rect.h, asmond.CHARGE_PANEL_H)

    def test_full_layout_process_right_reuses_ram_slot(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", False, "right")
        process_slot = layout.slot("right_middle")
        self.assertIsNotNone(process_slot)
        self.assertEqual(process_slot.panel_id, "process")
        self.assertEqual(process_slot.rect, asmond.Rect(26, 90, 26, 91))

    def test_full_layout_delays_charge_until_ram_has_room(self) -> None:
        compact_height = asmond.dashboard_layout(37, 120, "full", False, "hidden")
        self.assertIsNone(compact_height.slot("right_lower"))
        self.assertGreaterEqual(compact_height.slot("right_middle").rect.h, asmond.MIN_RAM_PANEL_H)

        enough_height = asmond.dashboard_layout(41, 120, "full", False, "hidden")
        self.assertIsNotNone(enough_height.slot("right_lower"))
        self.assertGreaterEqual(enough_height.slot("right_middle").rect.h, asmond.MIN_RAM_PANEL_H)

    def test_focus_layout_keeps_charge_area_below_top_panels(self) -> None:
        layout = asmond.dashboard_layout(40, 120, "focus", False, "hidden")
        self.assertEqual(layout.slot("top").rect, asmond.Rect(2, 0, 10, 120))
        self.assertEqual(layout.slot("upper_left").rect, asmond.Rect(12, 0, 7, 60))
        self.assertEqual(layout.slot("upper_right").rect, asmond.Rect(12, 60, 7, 60))
        self.assertEqual(layout.slot("main").rect, asmond.Rect(19, 0, 20, 120))

    def test_panel_specs_cover_builtin_dashboard_panels(self) -> None:
        self.assertIn("full", asmond.LAYOUT_TEMPLATES)
        for panel_id in ("power_graph", "power", "thermals", "load", "clocks", "ram", "charge", "io", "process"):
            self.assertIn(panel_id, asmond.PANEL_SPECS)

    def test_builtin_layout_templates_define_named_panel_slots(self) -> None:
        full_slots = [(slot.slot_id, slot.default_panel_id, slot.optional) for slot in asmond.LAYOUT_TEMPLATES["full"].slots]
        self.assertEqual(
            full_slots,
            [
                ("top", "power_graph", False),
                ("upper_left", "power", False),
                ("upper_right", "thermals", False),
                ("lower_left", "load", False),
                ("right_top", "clocks", False),
                ("right_middle", "ram", False),
                ("right_lower", "charge", True),
                ("right_bottom", "io", True),
            ],
        )
        focus_slots = [(slot.slot_id, slot.default_panel_id) for slot in asmond.LAYOUT_TEMPLATES["focus"].slots]
        self.assertEqual(focus_slots, [("top", "power_graph"), ("upper_left", "power"), ("upper_right", "thermals"), ("main", "charge")])
        custom_slots = [(slot.slot_id, slot.default_panel_id, slot.optional) for slot in asmond.LAYOUT_TEMPLATES["custom"].slots]
        self.assertEqual(custom_slots, full_slots)

    def test_full_layout_panel_placements_have_detail_levels(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden")
        panels = {(panel.panel_id, panel.slot): panel for panel in layout.panels}
        self.assertEqual(panels[("power_graph", "top")].detail, "detail")
        self.assertEqual(panels[("power", "upper_left")].detail, "normal")
        self.assertEqual(panels[("thermals", "upper_right")].detail, "normal")
        self.assertEqual(panels[("load", "lower_left")].detail, "detail")
        self.assertEqual(panels[("ram", "right_middle")].detail, "detail")
        self.assertEqual(panels[("charge", "right_lower")].detail, "normal")

    def test_compact_layout_uses_compact_panel_details(self) -> None:
        layout = asmond.dashboard_layout(32, 100, "compact", True, "hidden")
        self.assertTrue(layout.panels)
        panels = {(panel.panel_id, panel.slot): panel.detail for panel in layout.panels}
        self.assertEqual(panels[("power", "upper_left")], "compact")
        self.assertEqual(panels[("ram", "right_middle")], "compact")
        self.assertEqual(panels[("charge", "right_lower")], "compact")
        self.assertEqual(panels[("thermals", "upper_right")], "normal")
        self.assertEqual(panels[("load", "lower_left")], "detail")

    def test_panel_specs_only_offer_real_detail_variants(self) -> None:
        self.assertEqual(asmond.detail_levels_for_panel("power"), ("compact", "normal"))
        self.assertEqual(asmond.detail_levels_for_panel("ram"), ("compact", "detail"))
        self.assertEqual(asmond.detail_levels_for_panel("charge"), ("compact", "normal", "detail"))
        self.assertEqual(asmond.detail_levels_for_panel("thermals"), ("normal",))
        self.assertEqual(asmond.detail_levels_for_panel("load"), ("detail",))
        self.assertEqual(asmond.cycle_value(asmond.detail_levels_for_panel("load"), "detail", 1), "detail")

    def test_tailor_slot_key_mapping_is_scoped_to_custom_slots(self) -> None:
        self.assertEqual(asmond.tailor_slot_number("upper_left"), 1)
        self.assertEqual(asmond.tailor_slot_for_key(ord("1")), "upper_left")
        self.assertEqual(asmond.tailor_slot_for_key(ord("7")), "right_bottom")
        self.assertIsNone(asmond.tailor_slot_for_key(ord("8")))
        self.assertEqual(asmond.TAILOR_MENU_ITEMS[:6], ("profile", "grid", "graph", "slot", "panel", "detail"))

    def test_tailor_menu_stays_at_top_and_switches_sides(self) -> None:
        left_anchor = asmond.Rect(20, 0, 10, 80)
        right_anchor = asmond.Rect(20, 100, 10, 80)
        height = len(asmond.TAILOR_MENU_ITEMS) + 7
        self.assertEqual(asmond.tailor_menu_rect(60, 180, left_anchor), asmond.Rect(2, 126, height, 52))
        self.assertEqual(asmond.tailor_menu_rect(60, 180, right_anchor), asmond.Rect(2, 2, height, 52))

    def test_custom_layout_name_is_cleaned_and_rejects_reserved_names(self) -> None:
        self.assertEqual(asmond.clean_custom_name("  LLM   view  "), "LLM view")
        self.assertIsNone(asmond.custom_name_error("LLM view"))
        self.assertEqual(asmond.custom_name_error("custom"), "name is reserved")
        self.assertEqual(asmond.custom_name_error(" "), "name is empty")
        args = argparse.Namespace(layout="custom", custom_name="LLM view")
        self.assertEqual(asmond.custom_layout_label(args), "custom:LLM view")

    def test_process_panel_replaces_the_matching_slot_metadata(self) -> None:
        left = asmond.dashboard_layout(61, 181, "full", False, "left")
        right = asmond.dashboard_layout(61, 181, "full", False, "right")
        self.assertEqual(asmond.layout_panel(left, "process", "lower_left").rect, left.slot("lower_left").rect)
        self.assertEqual(asmond.layout_panel(right, "process", "right_middle").rect, right.slot("right_middle").rect)

    def test_dashboard_layout_can_lookup_panels_by_slot_or_panel_id(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden")
        self.assertEqual(layout.slot("upper_left"), layout.panel("power", "upper_left"))
        self.assertEqual(layout.slot("right_middle"), layout.panel("ram", "right_middle"))
        self.assertIsNone(layout.slot("missing"))

    def test_io_slot_is_only_present_when_layout_allocates_it(self) -> None:
        layout = asmond.dashboard_layout(61, 181, "full", True, "hidden")
        self.assertIsNone(asmond.layout_panel(layout, "io", "right_bottom"))
        placements = asmond.panel_placements_from_template(
            "full",
            asmond.LAYOUT_TEMPLATES["full"],
            {"right_bottom": asmond.Rect(52, 90, 7, 91)},
        )
        self.assertEqual(placements, (asmond.PanelPlacement("io", asmond.Rect(52, 90, 7, 91), "normal", "right_bottom"),))

    def test_custom_layout_assigns_panel_and_detail_to_slots(self) -> None:
        layout = asmond.dashboard_layout(
            61,
            181,
            "custom",
            False,
            "hidden",
            {
                "upper_left": {"panel": "ram", "detail": "compact"},
                "right_middle": {"panel": "process", "detail": "detail"},
            },
        )
        self.assertEqual(layout.slot("upper_left").panel_id, "ram")
        self.assertEqual(layout.slot("upper_left").detail, "compact")
        self.assertEqual(layout.slot("right_middle").panel_id, "process")
        self.assertEqual(layout.slot("right_middle").detail, "detail")
        self.assertEqual(layout.slot("upper_right").panel_id, "thermals")

    def test_empty_custom_layout_starts_from_full_grid(self) -> None:
        full = asmond.dashboard_layout(61, 181, "full", False, "hidden")
        custom = asmond.dashboard_layout(61, 181, "custom", False, "hidden", {})
        self.assertEqual(
            [(panel.slot, panel.panel_id, panel.rect) for panel in custom.panels],
            [(panel.slot, panel.panel_id, panel.rect) for panel in full.panels],
        )

    def test_custom_layout_sanitizes_invalid_saved_slots(self) -> None:
        cleaned = asmond.sanitize_custom_layout(
            {
                "upper_left": {"panel": "ram", "detail": "tiny"},
                "nope": {"panel": "power", "detail": "normal"},
                "right_top": {"panel": "unknown", "detail": "detail"},
            }
        )
        self.assertEqual(cleaned, {"upper_left": {"panel": "ram", "detail": "detail"}})

    def test_tailor_updates_one_slot_without_mutating_other_saved_assignments(self) -> None:
        custom = {
            "upper_left": {"panel": "ram", "detail": "detail"},
            "right_middle": {"panel": "process", "detail": "detail"},
        }
        updated = asmond_layout.update_custom_slot(custom, "upper_left", panel_id="battery")
        self.assertEqual(updated["upper_left"], {"panel": "battery", "detail": "normal"})
        self.assertEqual(updated["right_middle"], custom["right_middle"])
        self.assertEqual(custom["upper_left"], {"panel": "ram", "detail": "detail"})
        self.assertEqual(asmond_layout.update_custom_slot(custom, "missing", panel_id="cable"), custom)
        self.assertEqual(asmond_layout.update_custom_slot(updated, "upper_left", detail="detail"), updated)
        compact = asmond_layout.update_custom_slot(updated, "upper_left", detail="compact")
        self.assertEqual(compact["upper_left"]["detail"], "compact")
        self.assertEqual(asmond_layout.update_custom_slot(custom, "upper_left", panel_id="missing"), custom)

    def test_custom_battery_height_returns_spare_rows_to_the_panel_above(self) -> None:
        custom = {"right_lower": {"panel": "battery", "detail": "normal"}}
        battery_layout = asmond.dashboard_layout(61, 181, "custom", False, "hidden", custom)
        legacy_layout = asmond.dashboard_layout(61, 181, "custom", False, "hidden")
        self.assertEqual(battery_layout.slot("right_lower").rect.h, 6)
        self.assertEqual(battery_layout.slot("right_middle").rect.h, legacy_layout.slot("right_middle").rect.h + 2)
        self.assertEqual(battery_layout.slot("right_lower").detail, "normal")

    def test_tailor_size_hint_accounts_for_single_column_charge_content(self) -> None:
        self.assertEqual(asmond_layout.panel_size_hint("battery", "normal", 90), (30, 6))
        self.assertEqual(asmond_layout.panel_size_hint("battery", "normal", 40), (30, 10))
        self.assertEqual(asmond_layout.panel_size_hint("battery", "compact", 40), (30, 8))
        self.assertEqual(asmond_layout.panel_size_hint("cable", "normal", 90), (30, 8))
        self.assertEqual(asmond_layout.panel_size_hint("cable", "normal", 40), (30, 13))
        self.assertEqual(asmond_layout.panel_size_hint("cable", "compact", 40), (30, 9))
        self.assertEqual(asmond_layout.panel_size_hint("power_input", "detail", 90), (30, 10))

    def test_custom_panels_stay_within_grid_at_supported_terminal_sizes(self) -> None:
        for height, width in ((24, 72), (35, 100), (48, 120), (61, 181)):
            for slot_id in asmond.CUSTOM_SLOT_IDS:
                for panel_id in asmond.CUSTOM_PANEL_IDS:
                    custom = {slot_id: {"panel": panel_id, "detail": asmond.default_detail_for_panel(panel_id)}}
                    layout = asmond.dashboard_layout(height, width, "custom", False, "hidden", custom)
                    with self.subTest(size=(height, width), slot=slot_id, panel=panel_id):
                        for placement in layout.panels:
                            rect = placement.rect
                            self.assertGreaterEqual(rect.x, 0)
                            self.assertGreaterEqual(rect.y, 0)
                            self.assertGreater(rect.w, 0)
                            self.assertGreater(rect.h, 0)
                            self.assertLessEqual(rect.x + rect.w, width)
                            self.assertLessEqual(rect.y + rect.h, height - 1)
                        rects = [placement.rect for placement in layout.panels]
                        for index, left in enumerate(rects):
                            for right in rects[index + 1:]:
                                self.assertFalse(
                                    left.x < right.x + right.w and right.x < left.x + left.w
                                    and left.y < right.y + right.h and right.y < left.y + left.h
                                )

    def test_custom_layout_visibility_uses_effective_default_slots(self) -> None:
        args = argparse.Namespace(layout="custom", show_io=False, custom_layout={})
        self.assertFalse(asmond.layout_uses_io(args))
        self.assertFalse(asmond.layout_uses_process(args, "hidden"))
        args.show_io = True
        self.assertTrue(asmond.layout_uses_io(args))
        args.show_io = False
        args.custom_layout = {"right_bottom": {"panel": "process", "detail": "detail"}}
        self.assertFalse(asmond.layout_uses_io(args))
        self.assertTrue(asmond.layout_uses_process(args, "hidden"))
