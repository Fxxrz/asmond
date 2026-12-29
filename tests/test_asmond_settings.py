"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import argparse
import json
import sys
import os
import subprocess
import tempfile
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond, asmond_settings


class SettingsTests(support.IsolatedTestCase):
    def test_settings_read_rejects_links_and_oversized_input(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "settings.json"
            target = Path(root) / "other.json"
            target.write_text('{"theme":"amber"}')
            path.symlink_to(target)
            self.assertIn("__warning__", asmond_settings.load_settings(path, asmond.settings_schema()))
            target.write_bytes(b" " * (1024**2 + 1))
            self.assertIn("__warning__", asmond_settings.load_settings(target, asmond.settings_schema()))

    def test_custom_grid_profiles_round_trip_with_classic_legacy_copy(self) -> None:
        classic = {"upper_left": {"panel": "battery", "detail": "normal"}}
        balanced = {"cell_1": {"panel": "cable", "detail": "compact"}}
        columns = {"cell_6": {"panel": "process", "detail": "detail"}}
        args = argparse.Namespace(
            theme="classic", interval=1.0, layout="custom", show_io=False,
            custom_grid="balanced", custom_layout=balanced,
            custom_layouts={"classic": classic, "columns": columns},
            custom_slot="cell_1", custom_name="My desk",
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(settings_path, args, asmond.settings_schema()))
            raw = json.loads(settings_path.read_text())
            self.assertEqual(raw["custom_layout"], classic)
            self.assertEqual(raw["custom_layouts"], {"classic": classic, "balanced": balanced, "columns": columns})
            restored = asmond_settings.load_settings(settings_path, asmond.settings_schema())
            self.assertEqual(restored["custom_grid"], "balanced")
            self.assertEqual(restored["custom_layout"], balanced)
            self.assertEqual(restored["custom_layouts"], raw["custom_layouts"])
            self.assertEqual(restored["custom_slot"], "cell_1")
            with mock.patch.object(asmond, "SETTINGS_PATH", settings_path):
                parsed = asmond.build_parser().parse_args(["--mock", "--layout", "custom"])
            self.assertEqual(parsed.custom_grid, "balanced")
            self.assertEqual(parsed.custom_layout, balanced)
            self.assertEqual(parsed.custom_name, "My desk")

    def test_legacy_custom_layout_migrates_to_classic_without_losing_assignments(self) -> None:
        classic = {"right_middle": {"panel": "process", "detail": "detail"}}
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            settings_path.write_text(json.dumps({"layout": "custom", "custom_layout": classic, "custom_name": "Old desk"}))
            with mock.patch.object(asmond, "SETTINGS_PATH", settings_path):
                args = asmond.build_parser().parse_args(["--mock"])
            self.assertEqual(args.custom_grid, "classic")
            self.assertEqual(args.custom_layout, classic)
            self.assertIsNone(asmond_settings.save_settings(settings_path, args, asmond.settings_schema()))
            restored = asmond_settings.load_settings(settings_path, asmond.settings_schema())
            self.assertEqual(restored["custom_layouts"]["classic"], classic)
            self.assertEqual(restored["custom_name"], "Old desk")

    def test_malformed_grid_profiles_fall_back_without_exposing_invalid_slots(self) -> None:
        legacy = {"upper_left": {"panel": "ram", "detail": "compact"}}
        invalid = {
            "custom_grid": ["columns"], "custom_layout": legacy, "custom_slot": "cell_9",
            "custom_layouts": {
                "classic": [],
                "balanced": {"cell_1": {"panel": "battery", "detail": "invalid"}, "cell_6": {"panel": "process"}},
                "unknown": {"cell_1": {"panel": "ram"}},
            },
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            settings_path.write_text(json.dumps(invalid))
            restored = asmond_settings.load_settings(settings_path, asmond.settings_schema())
        self.assertEqual(restored["custom_grid"], "classic")
        self.assertEqual(restored["custom_layout"], legacy)
        self.assertEqual(restored["custom_layouts"]["balanced"], {"cell_1": {"panel": "battery", "detail": "normal"}})
        self.assertNotIn("custom_slot", restored)
        self.assertNotIn("unknown", restored["custom_layouts"])

    def test_independent_charge_blocks_and_legacy_slots_round_trip(self) -> None:
        custom = {
            "upper_left": {"panel": "battery", "detail": "normal"},
            "upper_right": {"panel": "power_input", "detail": "detail"},
            "right_lower": {"panel": "cable", "detail": "compact"},
            "right_middle": {"panel": "charge", "detail": "normal"},
        }
        args = argparse.Namespace(
            theme="classic", interval=1.0, layout="custom", show_io=False,
            custom_layout=custom, custom_name="Charge desk", custom_slot="upper_right",
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(settings_path, args, asmond.settings_schema()))
            restored = asmond_settings.load_settings(settings_path, asmond.settings_schema())
            self.assertEqual(restored["custom_layout"], custom)
            self.assertEqual(restored["custom_name"], "Charge desk")
            self.assertEqual(restored["custom_slot"], "upper_right")

    def test_rss_process_sort_survives_settings_round_trip(self) -> None:
        args = argparse.Namespace(theme="classic", interval=1.0, layout="full", show_io=False, process_sort="rss")
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings_path = Path(tmp_dir) / "settings.json"
            self.assertIsNone(asmond_settings.save_settings(settings_path, args, asmond.settings_schema()))
            self.assertEqual(asmond_settings.load_settings(settings_path, asmond.settings_schema())["process_sort"], "mem")

    def test_save_and_load_all_interactive_settings(self) -> None:
        old_path = asmond.SETTINGS_PATH
        with tempfile.TemporaryDirectory() as tmp_dir:
            asmond.SETTINGS_PATH = Path(tmp_dir) / "settings.json"
            try:
                args = argparse.Namespace(
                    theme="dracula",
                    interval=0.2,
                    layout="compact",
                    show_io=True,
                    upper_power_mode="gpu",
                    lower_power_mode="ane",
                    upper_io_mode="disk_write",
                    lower_io_mode="net_out",
                    load_view="graph",
                    process_panel="right",
                    process_sort="ram",
                    charge_panel="usb",
                    allow_root_kill=True,
                    alert_temp_c=90.0,
                    alert_swap_gib=2.5,
                    alert_battery_drain_w=20.0,
                    custom_slot="right_middle",
                    custom_layout={"right_middle": {"panel": "process", "detail": "detail"}},
                    custom_name="LLM view",
                )
                asmond.save_settings(args)
                self.assertEqual(
                    asmond.load_settings(),
                    {
                        "theme": "dracula",
                        "interval": 0.2,
                        "layout": "compact",
                        "show_io": True,
                        "rounded_borders": True,
                        "show_ssd": True,
                        "revoke_sudo_on_exit": False,
                        "diagnostics_in_cycle": True,
                        "diagnostics_in_focus": True,
                        "upper_power_mode": "gpu",
                        "lower_power_mode": "ane",
                        "upper_io_mode": "disk_write",
                        "lower_io_mode": "net_out",
                        "load_view": "graph",
                        "process_panel": "right",
                        "process_sort": "ram",
                        "charge_panel": "usb",
                        "graph_view": "power",
                        "graph_hover": True,
                        "graph_history_minutes": 10,
                        "allow_root_kill": True,
                        "alert_temp_c": 90.0,
                        "alert_swap_gib": 2.5,
                        "alert_battery_drain_w": 20.0,
                        "custom_slot": "right_middle",
                        "custom_layout": {"right_middle": {"panel": "process", "detail": "detail"}},
                        "custom_name": "LLM view",
                    },
                )
            finally:
                asmond.SETTINGS_PATH = old_path

    def test_menu_value_text_formats_alerts(self) -> None:
        args = argparse.Namespace(
            theme="classic",
            layout="full",
            interval=0.5,
            show_io=False,
            alert_temp_c=88.0,
            alert_swap_gib=1.5,
            alert_battery_drain_w=18.0,
        )
        self.assertEqual(
            asmond.menu_value_text("alert_temp", args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery"),
            "88.0°C",
        )
        self.assertEqual(
            asmond.menu_value_text("alert_swap", args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery"),
            "1.50 GiB",
        )

    def test_legacy_layout_names_map_to_focus(self) -> None:
        old_path = asmond.SETTINGS_PATH
        with tempfile.TemporaryDirectory() as tmp_dir:
            asmond.SETTINGS_PATH = Path(tmp_dir) / "settings.json"
            try:
                asmond.SETTINGS_PATH.write_text('{"layout": "thermals-only"}', encoding="utf-8")
                self.assertEqual(asmond.load_settings()["layout"], "focus")
                args = argparse.Namespace(
                    theme="classic",
                    interval=1.0,
                    layout="power-only",
                    show_io=False,
                    upper_power_mode="soc",
                    lower_power_mode="cpu",
                    upper_io_mode="disk_read",
                    lower_io_mode="net_in",
                    load_view="rows",
                    process_panel="hidden",
                    process_sort="cpu",
                    charge_panel="battery",
                    allow_root_kill=False,
                    alert_temp_c=85.0,
                    alert_swap_gib=1.0,
                    alert_battery_drain_w=15.0,
                    custom_slot="upper_left",
                    custom_layout={},
                    custom_name="full",
                )
                asmond.save_settings(args)
                self.assertEqual(asmond.load_settings()["layout"], "focus")
                self.assertNotIn("custom_name", asmond.load_settings())
            finally:
                asmond.SETTINGS_PATH = old_path

    def test_default_settings_path_uses_application_support(self) -> None:
        old_env = os.environ.get(asmond.SETTINGS_DIR_ENV)
        with tempfile.TemporaryDirectory() as tmp_dir:
            os.environ[asmond.SETTINGS_DIR_ENV] = tmp_dir
            try:
                self.assertEqual(asmond.default_settings_path(), Path(tmp_dir) / "settings.json")
            finally:
                if old_env is None:
                    os.environ.pop(asmond.SETTINGS_DIR_ENV, None)
                else:
                    os.environ[asmond.SETTINGS_DIR_ENV] = old_env

    def test_remove_settings_deletes_file(self) -> None:
        old_path = asmond.SETTINGS_PATH
        with tempfile.TemporaryDirectory() as tmp_dir:
            asmond.SETTINGS_PATH = Path(tmp_dir) / "Asmond" / "settings.json"
            try:
                asmond.SETTINGS_PATH.parent.mkdir()
                asmond.SETTINGS_PATH.write_text("{}", encoding="utf-8")
                self.assertIsNone(asmond.remove_settings())
                self.assertFalse(asmond.SETTINGS_PATH.exists())
            finally:
                asmond.SETTINGS_PATH = old_path

    def test_root_ui_never_writes_settings(self) -> None:
        old_root = asmond.is_root_process
        old_save = asmond._save_settings
        calls: list[Path] = []
        try:
            asmond.is_root_process = lambda: True
            asmond._save_settings = lambda path, args, schema: calls.append(path)
            error = asmond.save_settings(argparse.Namespace())
        finally:
            asmond.is_root_process = old_root
            asmond._save_settings = old_save
        self.assertIn("runs as root", error or "")
        self.assertEqual(calls, [])

    @support.local_process_test
    def test_fifo_settings_cannot_block_even_through_a_symlink(self):
        program = (PROJECT_ROOT / "asmond.py")
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / "settings.json"
            env = dict(os.environ, ASMOND_SETTINGS_DIR=directory)
            for target in (settings, Path(directory) / "pipe"):
                os.mkfifo(target)
                if target != settings:
                    settings.symlink_to(target)
                result = subprocess.run([sys.executable, "-B", str(program), "--version"],
                                        env=env, capture_output=True, text=True, timeout=4)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), f"Asmond {asmond.VERSION}")
                settings.unlink()

    def test_extreme_or_nonfinite_settings_are_ignored_without_blocking_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "settings.json"
            path.write_text(
                '{"interval": 9999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999, "alert_temp_c": NaN, "alert_swap_gib": true}',
                encoding="utf-8",
            )
            settings = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertNotIn("interval", settings)
        self.assertNotIn("alert_temp_c", settings)
        self.assertNotIn("alert_swap_gib", settings)
        self.assertIn("interval", settings["__warning__"])

    def test_save_settings_rejects_symlink_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            target = root / "target"
            target.mkdir()
            link = root / "Asmond"
            link.symlink_to(target, target_is_directory=True)
            args = argparse.Namespace(
                theme="classic",
                interval=1.0,
                layout="full",
                show_io=False,
                upper_power_mode="soc",
                lower_power_mode="cpu",
                upper_io_mode="disk_read",
                lower_io_mode="net_in",
                load_view="rows",
                process_panel="hidden",
                process_sort="cpu",
                charge_panel="battery",
                allow_root_kill=False,
                alert_temp_c=85.0,
                alert_swap_gib=1.0,
                alert_battery_drain_w=15.0,
                custom_slot="upper_left",
                custom_layout={},
                custom_name="",
            )
            error = asmond_settings.save_settings(link / "settings.json", args, asmond.settings_schema())
            self.assertIsNotNone(error)
            self.assertFalse((target / "settings.json").exists())

    def test_save_settings_rejects_non_regular_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "settings.json"
            path.mkdir()
            args = argparse.Namespace(
                theme="classic",
                interval=1.0,
                layout="full",
                show_io=False,
                upper_power_mode="soc",
                lower_power_mode="cpu",
                upper_io_mode="disk_read",
                lower_io_mode="net_in",
                load_view="rows",
                process_panel="hidden",
                process_sort="cpu",
                charge_panel="battery",
                allow_root_kill=False,
                alert_temp_c=85.0,
                alert_swap_gib=1.0,
                alert_battery_drain_w=15.0,
                custom_slot="upper_left",
                custom_layout={},
                custom_name="",
            )
            error = asmond_settings.save_settings(path, args, asmond.settings_schema())
            self.assertIn("regular file", error or "")
