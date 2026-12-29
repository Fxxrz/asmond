"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import argparse
import contextlib
import json
import sys
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond, asmond_layout, asmond_settings


class CustomProfileTests(support.IsolatedTestCase):
    @staticmethod
    def profile_args():
        return argparse.Namespace(
            theme="classic", interval=1.0, layout="custom", show_io=False,
            custom_grid="balanced", custom_slot="cell_1", custom_name="Work",
            custom_layout={"cell_1": {"panel": "battery", "detail": "normal"}},
            custom_layouts={"classic": {"upper_left": {"panel": "ram", "detail": "detail"}}},
            custom_profiles={}, custom_profile="default",
        )

    def test_profiles_round_trip_multiple_assignments_on_the_same_grid(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        self.assertTrue(asmond_layout.duplicate_custom_profile(args))
        copy_id = args.custom_profile
        args.custom_name = "Gaming"
        args.custom_layout = asmond.update_custom_slot(args.custom_layout, "cell_1", "load", grid="balanced")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
            raw = json.loads(path.read_text())
            self.assertEqual(raw["custom_layout"]["upper_left"]["panel"], "ram")
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                restored = asmond.build_parser().parse_args(["--mock"])
            self.assertEqual(restored.custom_profile, copy_id)
            self.assertEqual(restored.custom_name, "Gaming")
            self.assertEqual(restored.custom_layout["cell_1"]["panel"], "load")
            asmond_layout.activate_custom_profile(restored, "default")
            self.assertEqual(restored.custom_name, "Work")
            self.assertEqual(restored.custom_grid, "balanced")
            self.assertEqual(restored.custom_layout["cell_1"]["panel"], "battery")
            asmond_layout.activate_custom_profile(restored, copy_id)
            self.assertEqual(restored.custom_layout["cell_1"]["panel"], "load")
            self.assertEqual(restored.custom_layouts["classic"], args.custom_layouts["classic"])

    def test_duplicate_is_deep_independent_and_uses_unique_names_and_bounded_ids(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        self.assertTrue(asmond_layout.duplicate_custom_profile(args))
        args.custom_layout["cell_1"]["panel"] = "cable"
        args.custom_layouts["classic"]["upper_left"]["panel"] = "process"
        original = args.custom_profiles["default"]
        self.assertEqual(original["layouts"]["balanced"]["cell_1"]["panel"], "battery")
        self.assertEqual(original["layouts"]["classic"]["upper_left"]["panel"], "ram")
        asmond_layout.activate_custom_profile(args, "default")
        for _ in range(asmond_layout.MAX_CUSTOM_PROFILES - 2):
            self.assertTrue(asmond_layout.duplicate_custom_profile(args))
        before = json.dumps(vars(args), sort_keys=True)
        self.assertFalse(asmond_layout.duplicate_custom_profile(args))
        self.assertEqual(json.dumps(vars(args), sort_keys=True), before)
        self.assertEqual(len({p["name"].casefold() for p in args.custom_profiles.values()}), asmond_layout.MAX_CUSTOM_PROFILES)

    def test_deleting_profile_preserves_other_assignments_and_protects_the_last(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        self.assertFalse(asmond_layout.delete_custom_profile(args))
        self.assertTrue(asmond_layout.duplicate_custom_profile(args))
        copied = args.custom_profile
        args.custom_layout["cell_1"]["panel"] = "cable"
        args.custom_show_graph = False
        self.assertTrue(asmond_layout.delete_custom_profile(args))
        self.assertNotIn(copied, args.custom_profiles)
        self.assertEqual(args.custom_profile, "default")
        self.assertEqual(args.custom_layout["cell_1"]["panel"], "battery")
        self.assertTrue(args.custom_show_graph)
        before = json.dumps(vars(args), sort_keys=True)
        self.assertFalse(asmond_layout.delete_custom_profile(args))
        self.assertEqual(json.dumps(vars(args), sort_keys=True), before)

    def test_graph_visibility_is_independent_per_profile_and_survives_settings(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        asmond_layout.duplicate_custom_profile(args)
        copied = args.custom_profile
        args.custom_show_graph = False
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                restored = asmond.build_parser().parse_args(["--mock"])
            self.assertFalse(restored.custom_show_graph)
            asmond_layout.activate_custom_profile(restored, "default")
            self.assertTrue(restored.custom_show_graph)
            asmond_layout.activate_custom_profile(restored, copied)
            self.assertFalse(restored.custom_show_graph)

    def test_grids_without_graph_reclaim_space_and_leave_builtin_layouts_unchanged(self):
        for grid in asmond.CUSTOM_GRIDS:
            for height, width in ((24, 72), (40, 100), (61, 181)):
                with self.subTest(grid=grid, height=height, width=width):
                    shown = asmond.dashboard_layout(height, width, "custom", False, "hidden", custom_grid=grid)
                    hidden = asmond.dashboard_layout(height, width, "custom", False, "hidden", custom_grid=grid, custom_show_graph=False)
                    self.assertIsNotNone(shown.panel("power_graph"))
                    self.assertIsNone(hidden.panel("power_graph"))
                    first = hidden.slot(asmond.custom_grid_slot_ids(grid)[0])
                    self.assertEqual(first.rect.y, 2)
                    self.assertGreaterEqual(sum(p.rect.h * p.rect.w for p in hidden.panels), sum(p.rect.h * p.rect.w for p in shown.panels if p.slot != "top"))
                    for placement in hidden.panels:
                        self.assertGreaterEqual(placement.rect.y, 2)
                        self.assertLessEqual(placement.rect.y + placement.rect.h, height - 1)
                        self.assertLessEqual(placement.rect.x + placement.rect.w, width)
        for name in ("full", "compact", "focus"):
            shown = asmond.dashboard_layout(61, 181, name, False, "hidden")
            hidden = asmond.dashboard_layout(61, 181, name, False, "hidden", custom_show_graph=False)
            self.assertEqual(shown, hidden)

    def test_profiles_sanitize_malformed_fields_and_choose_valid_active_profile(self):
        value = {
            "bad/key": {"name": "Invalid"}, "bad": [],
            "reserved": {"name": "FULL"},
            "ok": {"name": " Desk\x1b \n work ", "grid": ["columns"], "layouts": {"classic": {"upper_left": {"panel": "battery"}}}},
            "other": {"name": "Other", "grid": "balanced", "layouts": {"balanced": {"cell_9": {"panel": "ram"}}}},
        }
        clean = asmond_layout.sanitize_custom_profiles(value)
        self.assertEqual(tuple(clean), ("ok", "other"))
        self.assertEqual(clean["ok"]["name"], "Desk work")
        self.assertEqual(clean["ok"]["grid"], "classic")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"custom_profiles": value, "custom_profile": ["invalid"], "custom_slot": "cell_6"}))
            restored = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertEqual(restored["custom_profile"], "ok")
        self.assertEqual(restored["custom_slot"], "upper_left")
        self.assertEqual(restored["custom_layout"]["upper_left"]["panel"], "battery")

    def test_invalid_profile_records_keep_legacy_assignments_for_migration(self):
        legacy = {"upper_left": {"panel": "battery", "detail": "compact"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"custom_layout": legacy, "custom_name": "Old desk", "custom_profiles": {"bad": {"name": "full"}}}))
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                args = asmond.build_parser().parse_args(["--mock"])
            self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
            restored = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertEqual(restored["custom_name"], "Old desk")
        self.assertEqual(restored["custom_profiles"]["default"]["layouts"]["classic"], legacy)

    def test_slot_transfer_resolves_defaults_without_mutating_source_or_other_grids(self):
        layout = {"cell_1": {"panel": "battery", "detail": "compact"}}
        original = json.loads(json.dumps(layout))
        copied = asmond_layout.transfer_custom_slot(layout, "cell_1", "cell_2", "balanced")
        self.assertEqual(copied["cell_2"], layout["cell_1"])
        swapped = asmond_layout.transfer_custom_slot(layout, "cell_1", "cell_2", "balanced", swap=True)
        self.assertEqual(swapped["cell_1"], {"panel": "thermals", "detail": "normal"})
        self.assertEqual(swapped["cell_2"], original["cell_1"])
        self.assertEqual(layout, original)
        self.assertEqual(asmond_layout.transfer_custom_slot(layout, "cell_1", "bad", "balanced"), original)

    @staticmethod
    def keys_for(item):
        return [asmond.curses.KEY_DOWN] * asmond.TAILOR_MENU_ITEMS.index(item)

    def run_keys(self, keys, **kwargs):
        return support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys], **kwargs)

    def test_tailor_opens_directly_and_numbers_select_fields_without_a_grid_submenu(self):
        result = self.run_keys(
            [ord("T"), ord("g"), ord("1"), 27, ord("q")],
            initial={"layout": "full"},
        )
        self.assertTrue(result["states"][1]["tailor"])
        self.assertEqual(result["states"][1]["layout"], "custom")
        self.assertEqual([s["menu_selected"] for s in result["states"][1:4]], [0, 0, asmond.TAILOR_MENU_ITEMS.index("panel")])
        self.assertFalse(result["states"][4]["tailor"])
        result["kill"].assert_not_called()

    def test_numeric_shortcuts_select_only_fields_in_the_active_grid(self):
        result = self.run_keys([ord("T"), ord("4"), ord("7"), 27, ord("q")], initial={"custom_grid": "balanced", "custom_layout": {}})
        self.assertEqual(result["states"][2]["slot"], "cell_4")
        self.assertEqual(result["states"][3]["slot"], "cell_4")
        self.assertEqual(result["states"][2]["menu_selected"], asmond.TAILOR_MENU_ITEMS.index("panel"))

    def test_single_profile_row_explains_how_to_create_another_and_graph_row_toggles(self):
        result = self.run_keys([ord("T"), asmond.curses.KEY_RIGHT, 27, ord("q")])
        self.assertIn("Duplicate profile", result["states"][2]["status"])
        self.assertIn("1/1", asmond.tailor_menu_value_text("profile", result["args"]))
        keys = [ord("T")] + self.keys_for("graph") + [10, 27, ord("q")]
        result = self.run_keys(keys)
        self.assertFalse(result["args"].custom_show_graph)
        self.assertFalse(result["args"].custom_profiles["default"]["show_graph"])

    def test_profile_delete_requires_confirmation_and_keeps_an_existing_profile(self):
        args = self.profile_args()
        asmond_layout.sync_custom_profile(args)
        asmond_layout.duplicate_custom_profile(args)
        for confirm in (False, True):
            with self.subTest(confirm=confirm):
                keys = [ord("T")] + self.keys_for("delete") + [10, 10 if confirm else 27, 27, ord("q")]
                result = self.run_keys(keys, initial=json.loads(json.dumps(vars(args))))
                self.assertEqual(len(result["args"].custom_profiles), 1 if confirm else 2)
                self.assertEqual(result["args"].custom_profile, "default" if confirm else "profile_01")
        result = self.run_keys([ord("T")] + self.keys_for("delete") + [10, 27, ord("q")])
        self.assertEqual(len(result["args"].custom_profiles), 1)

    def test_tailor_arrow_menu_duplicates_renames_and_restores_profiles_after_restart(self):
        keys = [ord("T")] + self.keys_for("duplicate") + [10, asmond.curses.KEY_UP, 10]
        keys += [127] * len("Work copy") + list(map(ord, "Gaming")) + [10]
        keys += [asmond.curses.KEY_UP] * asmond.TAILOR_MENU_ITEMS.index("name")
        keys += [asmond.curses.KEY_LEFT, 27, ord("q")]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            result = self.run_keys(keys, persist_path=path)
            restored = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertEqual(restored["custom_profile"], "default")
        self.assertEqual(restored["custom_name"], "Work")
        self.assertEqual(restored["custom_profiles"]["profile_01"]["name"], "Gaming")
        self.assertEqual(result["args"].custom_layout["cell_1"]["panel"], "process")
        result["kill"].assert_not_called()

    def test_small_window_blocks_tailor_edits_and_cancels_confirmation(self):
        runner = support.ProcessLoopFixtures()
        small = (18, 65)
        result = runner.run_process_loop([{"key": ord("T"), "size": small}, {"key": ord("1")}, {"key": ord("q")}])
        self.assertFalse(result["states"][1]["tailor"])
        for action in ("reset", "copy", "delete"):
            with self.subTest(action=action):
                frames = [{"key": k} for k in [ord("T"), *self.keys_for(action), 10]]
                frames.extend([{}, {"size": small, "key": 10}, {"key": 10}, {"size": (38, 128), "key": 27}, {"key": ord("q")}])
                before = {"cell_1": {"panel": "battery", "detail": "normal"}}
                initial = self.profile_args()
                initial.custom_grid = "balanced"
                initial.custom_slot = "cell_1"
                initial.custom_layout = before
                asmond_layout.sync_custom_profile(initial)
                asmond_layout.duplicate_custom_profile(initial)
                result = runner.run_process_loop(frames, initial=json.loads(json.dumps(vars(initial))))
                self.assertEqual(len(result["args"].custom_profiles), 2)
                self.assertEqual(result["states"][-5]["confirm"], action)
                self.assertFalse(result["states"][-4]["confirm"])
                self.assertEqual(result["args"].custom_layout, before)

    def test_tailor_copy_and_reset_require_confirmation_and_only_touch_current_grid(self):
        before = {"cell_1": {"panel": "battery", "detail": "compact"}}
        classic = {"upper_left": {"panel": "cable", "detail": "normal"}}
        for operation in ("copy", "reset"):
            for confirm in (False, True):
                with self.subTest(operation=operation, confirm=confirm):
                    keys = [ord("T")] + self.keys_for(operation) + [10, 10 if confirm else 27, 27, ord("q")]
                    result = self.run_keys(keys, initial={"custom_grid": "balanced", "custom_layout": before, "custom_layouts": {"classic": classic}})
                    self.assertEqual(result["states"][-3]["confirm"], operation)
                    actual = result["args"].custom_layout
                    if not confirm:
                        self.assertEqual(actual, before)
                    elif operation == "reset":
                        self.assertEqual(actual, {})
                    else:
                        self.assertEqual(actual["cell_2"], before["cell_1"])
                    self.assertEqual(result["args"].custom_layouts["classic"], classic)
                    result["kill"].assert_not_called()

    def test_profile_rename_rejects_duplicate_name_and_escape_cancels_edit(self):
        keys = [ord("T")] + self.keys_for("duplicate") + [10, asmond.curses.KEY_UP, 10]
        keys += [127] * len("Work copy") + list(map(ord, "Work")) + [10]
        keys += [27, 27, ord("q")]
        result = self.run_keys(keys)
        self.assertEqual(result["args"].custom_name, "Work copy")
        self.assertEqual(result["args"].custom_profiles["default"]["name"], "Work")

    def test_tailor_does_not_hide_failed_save_for_panel_edits_or_reset(self):
        for item in ("panel", "reset"):
            with self.subTest(item=item), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "settings.json"
                path.mkdir()
                keys = [ord("T")] + self.keys_for(item)
                keys += [asmond.curses.KEY_RIGHT] if item == "panel" else [10, 10]
                keys += [27, ord("q")]
                result = self.run_keys(keys, persist_path=path)
                self.assertTrue(result["states"][-1]["status"].startswith("settings not saved:"))

    def test_tailor_swap_is_keyboard_accessible_and_preserves_details(self):
        result = self.run_keys(
            [ord("T")] + self.keys_for("swap") + [10, 27, ord("q")],
            initial={"custom_grid": "balanced", "custom_layout": {"cell_1": {"panel": "battery", "detail": "compact"}}},
        )
        self.assertEqual(result["args"].custom_layout["cell_1"]["panel"], "thermals")
        self.assertEqual(result["args"].custom_layout["cell_2"], {"panel": "battery", "detail": "compact"})

    @unittest.skipUnless(os.name == "posix" and os.geteuid() != 0, "isolated settings need an unprivileged POSIX PTY")
    @support.local_process_test
    def test_real_pty_tailor_profiles_restart_and_inspector_without_extra_shortcuts(self):
        import fcntl
        import pty
        import select
        import struct
        import termios

        root = PROJECT_ROOT
        with tempfile.TemporaryDirectory(prefix="asmond-tailor-pty-") as tmp:
            settings_path = Path(tmp) / "settings.json"
            child = None
            master = None
            output = bytearray()

            def drain(seconds=0.05):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    ready, _, _ = select.select([master], [], [], min(0.02, max(0, deadline - time.monotonic())))
                    if ready:
                        try:
                            chunk = os.read(master, 65536)
                        except OSError:
                            break
                        if not chunk:
                            break
                        output.extend(chunk)

            def wait_for(predicate):
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    drain()
                    if predicate():
                        return
                    if child.poll() is not None:
                        break
                self.fail("PTY condition timed out: " + output[-1500:].decode("utf-8", "replace"))

            def settings():
                return json.loads(settings_path.read_text()) if settings_path.exists() else {}

            def send(keys):
                os.write(master, keys)
                drain(0.08)

            def start(*options):
                nonlocal master, child
                master, slave = pty.openpty()
                fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 61, 181, 0, 0))
                env = dict(os.environ, TERM="xterm-256color", LANG="en_US.UTF-8", ASMOND_SETTINGS_DIR=tmp)
                child = subprocess.Popen(
                    [sys.executable, str(root / "asmond.py"), "--mock", "-i", "0.1", *options],
                    stdin=slave, stdout=slave, stderr=slave, cwd=root, env=env,
                )
                os.close(slave)
                wait_for(lambda: b"THERMALS" in output)

            def stop():
                send(b"q")
                deadline = time.monotonic() + 5.0
                while child.poll() is None and time.monotonic() < deadline:
                    drain()
                self.assertEqual(child.poll(), 0, output[-1500:].decode("utf-8", "replace"))
                os.close(master)

            down, up, right, left = b"\x1bOB", b"\x1bOA", b"\x1bOC", b"\x1bOD"
            try:
                start("--layout", "full")
                send(b"T")
                wait_for(lambda: b"TAILOR" in output)
                send(down + right)
                wait_for(lambda: settings().get("custom_grid") == "balanced")
                send(down * (asmond.TAILOR_MENU_ITEMS.index("panel") - asmond.TAILOR_MENU_ITEMS.index("grid")) + right)
                wait_for(lambda: settings().get("custom_layouts", {}).get("balanced", {}).get("cell_1", {}).get("panel") == "thermals")
                send(down * (asmond.TAILOR_MENU_ITEMS.index("duplicate") - asmond.TAILOR_MENU_ITEMS.index("panel")) + b"\r")
                wait_for(lambda: settings().get("custom_profile") == "profile_01")
                send(up + b"\r" + b"\x7f" * len("Default copy") + b"PTY profile\r")
                wait_for(lambda: settings().get("custom_name") == "PTY profile")
                send(up * 2 + right)
                wait_for(lambda: settings().get("custom_layouts", {}).get("balanced", {}).get("cell_1", {}).get("panel") == "load")
                send(up * asmond.TAILOR_MENU_ITEMS.index("panel") + left)
                wait_for(lambda: settings().get("custom_profile") == "default")
                self.assertEqual(settings()["custom_layouts"]["balanced"]["cell_1"]["panel"], "thermals")
                send(down * asmond.TAILOR_MENU_ITEMS.index("graph") + right)
                wait_for(lambda: settings().get("custom_show_graph") is False)
                send(b"2")
                wait_for(lambda: settings().get("custom_slot") == "cell_2")
                send(b"1")
                wait_for(lambda: settings().get("custom_slot") == "cell_1")
                send(b"\x1b")
                send(b"m" + down * 5 + b"\r" + down + b"\r")
                wait_for(lambda: b"DATA SOURCES" in output)
                send(down * 35)
                send(b"\x1b")
                send(b"m")
                stop()
                output.clear()
                start()
                send(b"T" + right)
                wait_for(lambda: settings().get("custom_profile") == "profile_01")
                self.assertEqual(settings()["custom_name"], "PTY profile")
                self.assertEqual(settings()["custom_layouts"]["balanced"]["cell_1"]["panel"], "load")
                self.assertTrue(settings()["custom_show_graph"])
                send(down * asmond.TAILOR_MENU_ITEMS.index("delete") + b"\r\r")
                wait_for(lambda: len(settings().get("custom_profiles", {})) == 1)
                self.assertEqual(settings()["custom_profile"], "default")
                self.assertFalse(settings()["custom_show_graph"])
                self.assertEqual(settings()["custom_layouts"]["balanced"]["cell_1"]["panel"], "thermals")
                send(b"\x1b")
                stop()
                self.assertNotIn(b"Traceback", output)
            finally:
                if child is not None and child.poll() is None:
                    child.terminate()
                    drain(0.2)
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=5)
                if master is not None:
                    with contextlib.suppress(OSError):
                        os.close(master)


class DataSourceInspectorTests(support.IsolatedTestCase):
    def test_inspector_keeps_zero_values_missing_values_and_derived_sources_distinct(self):
        args = argparse.Namespace(mock=False, inspector_polling=(False, False))
        sample = asmond.MetricSample(
            telemetry_source="apple",
            cpu_power_mw=1000.0, gpu_power_mw=0.0, cpu_usage_pct=12.5,
            cpu_usage_source="mach", temperature_source="AppleSMC + IOHID",
            cpu_temp_avg_c=43.2, raw_keys=321, memory_bandwidth_gbps={"dram": 2.5},
        )
        rows = asmond.data_source_rows(args, sample, asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        fields = {label: (value, source) for label, value, source in rows}
        self.assertEqual(fields["GPU power"][0], "0 mW")
        self.assertEqual(fields["ANE power"][0], "n/a")
        self.assertIn("sum of available", fields["SoC"][1])
        self.assertEqual(fields["CPU avg load"][1], "mach")
        self.assertEqual(fields["Temp readers"][0], "AppleSMC + IOHID")
        self.assertIn("not recorded", fields["CPU temp avg"][1])
        self.assertEqual(fields["Process rows"][0], "n/a")
        self.assertEqual(fields["Disk read"][0], "n/a")
        self.assertEqual(fields["Raw keys"][0], "321")
        self.assertIn("not sensor count", fields["Raw keys"][1])
        self.assertTrue(any(label.startswith("Bandwidth") and "2.50" in value for label, value, _ in rows))
        sample.soc_power_mw = 1500.0
        rows = asmond.data_source_rows(args, sample, asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        self.assertIn("powermetrics", next(source for label, _, source in rows if label == "SoC"))

    def test_inspector_uses_the_sample_platform_independently_of_test_host(self):
        args = argparse.Namespace(mock=False)
        for source, label, other in (("apple", "SoC", "Package"), ("intel", "Package", "SoC")):
            with self.subTest(source=source), mock.patch.object(asmond, "HOST_MACHINE", "x86_64" if source == "apple" else "arm64"):
                rows = asmond.data_source_rows(
                    args, asmond.MetricSample(telemetry_source=source, soc_power_mw=1200),
                    asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [],
                )
                labels = [name for name, _, _ in rows]
                self.assertIn(label, labels)
                self.assertNotIn(other, labels)

    def test_inspector_mock_provenance_never_claims_live_hardware_and_does_not_probe(self):
        args = argparse.Namespace(mock=True)
        with mock.patch.object(asmond.subprocess, "run", side_effect=AssertionError("inspector must not probe")):
            rows = asmond.data_source_rows(
                args, next(asmond.MockStream(100).samples()), asmond.mock_memory_stats(4),
                asmond.mock_battery_stats(4), asmond.mock_usb_c_stats(4),
                asmond.mock_io_stats(4), asmond.mock_processes(4), ("ioreg:TimeoutError",),
            )
        self.assertTrue(rows)
        self.assertTrue(all(source == "mock (generated data)" for _, _, source in rows))

    def test_inspector_empty_snapshot_and_real_zero_process_count_are_distinct(self):
        args = argparse.Namespace(mock=False, inspector_polling=(False, True), inspector_process_received=True)
        rows = asmond.data_source_rows(args, None, asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        self.assertIn(("Main sampler", "awaiting first sample", "powermetrics"), rows)
        self.assertEqual(next(value for label, value, _ in rows if label == "Process rows"), "0")
        args.inspector_polling = (False, False)
        rows = asmond.data_source_rows(args, None, asmond.MemoryStats(), asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        self.assertEqual(next(value for label, value, _ in rows if label == "Process rows"), "n/a")

    def test_inspector_renderer_scrolls_all_rows_and_stays_inside_terminal(self):
        fixtures = support.LayoutFixtures()
        rows = [(f"Reading {i}", f"{i}.0 W", "Long source description: " + "x" * 90) for i in range(80)]
        for height, width in ((24, 72), (40, 100), (61, 181)):
            for selected in (0, 35, 79):
                with self.subTest(height=height, width=width, selected=selected):
                    window = fixtures.RecordingWindow(height, width)
                    asmond.draw_data_sources_overlay(window, fixtures.dashboard_colors(), rows, selected)
                    rendered = window.rendered()
                    self.assertIn("DATA SOURCES", rendered)
                    self.assertIn(f"{selected + 1}/80 Reading {selected}", rendered)
                    for y, x, text in window.entries:
                        self.assertGreaterEqual(y, 0)
                        self.assertLess(y, height)
                        self.assertGreaterEqual(x, 0)
                        self.assertLessEqual(x + len(text), width)

    def test_menu_inspector_is_read_only_scrollable_and_esc_returns_to_menu(self):
        keys = support.settings_keys("sources")
        keys += [asmond.curses.KEY_DOWN, ord("k"), ord("k"), 27, ord("m"), ord("q")]
        result = support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys])
        self.assertEqual([selected for _, selected in result["inspected"]], [0, 1, 1, 1])
        result["read"].assert_not_called()
        result["kill"].assert_not_called()
        # Opening/scrolling the inspector does not persist or mutate settings.
        self.assertEqual(result["saved"], ["gpu"])
