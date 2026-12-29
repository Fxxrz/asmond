import argparse
import contextlib
import ctypes
import ctypes.util
import io
import itertools
import importlib.util
import json
import shutil
import signal
import socket
import sys
import os
import subprocess
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

# Synthetic fixtures resolve deferred readers only under these import guards.
# Production imports leave the sensor clients unopened until first use.
with (mock.patch.object(ctypes, "CDLL", side_effect=OSError("fixture: native initialization disabled")),
      mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b""))):
    from asmond_app import asmond_cli as asmond
    asmond.HID_TEMPS.get()
    asmond.SMC_TEMPS.get()
from asmond_app import asmond_powermetrics as asmond_powermetrics
from asmond_app import asmond_cpu as asmond_cpu
from asmond_app import asmond_layout as asmond_layout
from asmond_app import asmond_ports as asmond_ports
from asmond_app import asmond_metrics_memory as asmond_metrics_memory
from asmond_app import asmond_process as asmond_process
from asmond_app import asmond_settings as asmond_settings
from asmond_app import asmond_smc as asmond_smc
from asmond_app import asmond_system as asmond_system
PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_ROOT = PROJECT_ROOT / "tests"

@contextlib.contextmanager
def forbid_live_readers():
    """Synthetic state/UI tests fail even if production catches an unsafe call."""
    boundaries = (
        (asmond.subprocess, "run"), (asmond.subprocess, "Popen"), (asmond.os, "kill"),
        (asmond, "read_cpu_load_snapshot"), (asmond, "read_memory_stats"),
        (asmond, "read_charge_stats"), (asmond, "read_io_snapshot"),
        (asmond, "read_processes"), (asmond, "read_identified_process_gpu_pcts"),
        (asmond, "refresh_sudo_credentials"), (asmond, "revoke_sudo_credentials"),
        (asmond.SMC_TEMPS, "read"), (asmond.HID_TEMPS, "read_metrics"),
        (asmond.HID_TEMPS, "read_battery_temperature"), (asmond.SSD_TEMPS, "snapshot"),
        (asmond_metrics_memory, "_IOReportBandwidthReader"),
    )
    with contextlib.ExitStack() as stack:
        guards = []
        for target, name in boundaries:
            guards.append(stack.enter_context(mock.patch.object(
                target, name, side_effect=AssertionError(f"unexpected live boundary: {name}"),
            )))
        try:
            yield
        finally:
            for guard in guards:
                guard.assert_not_called()


_REAL_RUN, _REAL_POPEN, _REAL_KILL = subprocess.run, subprocess.Popen, os.kill


_REAL_CDLL = ctypes.CDLL


def local_process_test(method):
    method.local_processes = True
    return method


def native_process_counter_test(method):
    method.native_process_counter = True
    return method


@contextlib.contextmanager
def guard_test_boundaries(*, local_processes=False, native_process_counter=False):
    """Deny native acquisition by default, including caught/background errors."""
    blocked, children = [], []

    def denied(name):
        def call(*args, **kwargs):
            blocked.append(name)
            raise AssertionError(f"unexpected live boundary: {name}")
        return call

    def local_command(command, kwargs):
        if not isinstance(command, (list, tuple)) or not command or kwargs.get("shell"):
            return False
        executable = Path(command[0]).resolve()
        if executable == Path(sys.executable).resolve():
            # Only the test interpreter, with the explicit harness modes or
            # Asmond entry used by the private CLI/PTY fixtures.
            arguments = list(command[1:])
            if not arguments:
                return False
            if arguments[0] == "-":
                return len(arguments) >= 3 and (bool(kwargs.get("input")) or kwargs.get("stdin") == subprocess.PIPE)
            if arguments[:2] in (["-B", "-c"], ["-I", "-c"]):
                return len(arguments) >= 3
            while arguments and arguments[0] in {"-B", "-s", "-E"}:
                arguments.pop(0)
            if not arguments:
                return False
            program = Path(arguments[0]).resolve()
            return program.name == "asmond.py" and (program == PROJECT_ROOT / "asmond.py"
                    or program.is_relative_to(Path(tempfile.gettempdir()).resolve()))
        if executable == Path("/bin/bash"):
            if len(command) < 2:
                return False
            if command[1] == "-c":
                return len(command) == 3
            script = Path(command[1]).resolve()
            if script.name == "install.sh":
                return script == PROJECT_ROOT / "install.sh" or script.is_relative_to(Path(tempfile.gettempdir()).resolve())
            return (script.name == "asmond-nightly" and script.is_relative_to(Path(tempfile.gettempdir()).resolve())
                    and command[2:] in (["--version"], ["--config-path"]))
        if executable == Path("/bin/chmod"):
            acl = (len(command) == 4 and command[1] == "+a") or (len(command) == 3 and command[1] == "-N")
            return (acl
                    and Path(command[-1]).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        if executable == Path("/bin/ls"):
            return len(command) > 1 and Path(command[-1]).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
        # Installer smoke tests launch only their temporary --version command.
        return (list(command[1:]) == ["--version"] and executable.name == "asmond"
                and executable.is_relative_to(Path(tempfile.gettempdir()).resolve()))

    def popen(command, *args, **kwargs):
        if not local_processes or not local_command(command, kwargs):
            return denied("Popen")(command)
        child = _REAL_POPEN(command, *args, **kwargs)
        children.append(child)
        return child

    def run(command, *args, **kwargs):
        if not local_processes or not local_command(command, kwargs):
            return denied("run")(command)
        return _REAL_RUN(command, *args, **kwargs)

    def kill(pid, sig):
        if local_processes and sig in {0, signal.SIGINT, signal.SIGTERM, signal.SIGKILL, signal.SIGWINCH}:
            for child in children:
                if child.pid == pid:
                    if child.poll() is not None:
                        raise ProcessLookupError(pid)
                    return _REAL_KILL(pid, sig)
        return denied("kill")(pid, sig)

    def native_library(name, *args, **kwargs):
        # Filesystem ACL checks legitimately use libc; Mach has its own guard.
        if name in (None, "/usr/lib/libSystem.B.dylib") or native_process_counter and name == "/usr/lib/libproc.dylib":
            return _REAL_CDLL(name, *args, **kwargs)
        return denied("native sensor library")(name)

    boundaries = [
        (subprocess, "run", run), (subprocess, "Popen", popen), (os, "kill", kill),
        (asmond.platform, "platform", lambda: "macOS fixture"),
        (asmond.platform, "mac_ver", lambda: ("27.2", ("", "", ""), "arm64")),
        (asmond_cpu, "system_library", denied("Mach CPU library")),
        (asmond.SMC_TEMPS, "read", denied("SMC read")),
        (asmond.SSD_TEMPS, "snapshot", denied("SSD snapshot")),
        (asmond, "StorageTemperatureCache", denied("headless storage owner")),
        (asmond.HID_TEMPS, "read_metrics", denied("HID metrics")),
        (asmond.HID_TEMPS, "read_battery_temperature", denied("HID battery temperature")),
    ]
    # Self-process counters only need libc. Never grant unrestricted dylib access.
    boundaries.append((ctypes, "CDLL", native_library))
    for name in ("connect", "connect_ex", "bind", "sendto"):
        boundaries.append((socket.socket, name, denied("socket." + name)))
    boundaries.append((socket, "getaddrinfo", denied("DNS lookup")))
    with contextlib.ExitStack() as stack:
        # Keep default settings and all inherited child-process home paths in
        # a private fixture even when unittest is launched outside a sandbox.
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(mock.patch.dict(os.environ, {"HOME": str(home), "ASMOND_SETTINGS_DIR": str(home)}))
        stack.enter_context(mock.patch.object(asmond, "SETTINGS_PATH", home / "settings.json"))
        for target, name, replacement in boundaries:
            stack.enter_context(mock.patch.object(target, name, side_effect=replacement))
        try:
            yield
        finally:
            if blocked:
                raise AssertionError(f"unexpected live boundaries (including caught calls): {blocked}")


class IsolatedTestCase(unittest.TestCase):
    fixture_machine = None

    def _callSetUp(self):
        # Install before any subclass setUp; cleanup runs after fixture cleanups.
        method = getattr(self, self._testMethodName)
        guard = guard_test_boundaries(
            local_processes=getattr(method, "local_processes", getattr(self, "local_processes", False)),
            native_process_counter=getattr(method, "native_process_counter", False),
        )
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        if self.fixture_machine is not None:
            identity = mock.patch.object(asmond, "HOST_MACHINE", self.fixture_machine)
            identity.start()
            self.addCleanup(identity.stop)
            # Command/report composition uses the same declared fixture host.
            # Rosetta detection itself is tested through its owning module
            # with an explicit runner, never by probing the test machine.
            physical = mock.patch.object(asmond, "physical_machine", return_value=(self.fixture_machine, False))
            physical.start()
            self.addCleanup(physical.stop)
        super()._callSetUp()


def settings_keys(item, action=10):
    """Open settings through its real category and row navigation."""
    for number, category in enumerate(asmond.menu_categories()):
        if item in category.items:
            return ([ord("m"), asmond.curses.KEY_HOME]
                    + [asmond.curses.KEY_DOWN] * number + [10, asmond.curses.KEY_HOME]
                    + [asmond.curses.KEY_DOWN] * category.items.index(item) + [action])
    raise ValueError(item)


class LayoutFixtures:
    class RecordingWindow:
        def __init__(self, height: int = 100, width: int = 200) -> None:
            self.height = height
            self.width = width
            self.encoding = "utf-8"
            self.entries: list[tuple[int, int, str]] = []
            self.erase_calls = 0
            self.refresh_calls = 0

        def getmaxyx(self) -> tuple[int, int]:
            return self.height, self.width

        def attron(self, _attr: int) -> None:
            pass

        def attroff(self, _attr: int) -> None:
            pass

        def erase(self) -> None:
            self.erase_calls += 1
            self.entries.clear()

        def refresh(self) -> None:
            self.refresh_calls += 1

        def addstr(self, y: int, x: int, text: str, _attr: int = 0) -> None:
            self.entries.append((y, x, text))

        def rendered_row(self, y: int) -> str:
            cells = [" "] * self.width
            for entry_y, x, text in self.entries:
                if entry_y != y:
                    continue
                cells[x : x + len(text)] = text
            return "".join(cells).rstrip()

        def rendered(self) -> str:
            return "\n".join(self.rendered_row(y) for y in range(self.height))

    @staticmethod
    def dashboard_colors() -> dict[str, int]:
        colors = {name: 0 for name in ("accent", "fg", "muted", "good", "warn", "bad", "dim", "bold")}
        colors.update({f"graph_{index}": 0 for index in range(len(asmond.GRAPH_GRADIENT_COLORS))})
        return colors

    @staticmethod
    def dashboard_args(layout: str = "full", *, show_io: bool = True, custom_layout=None) -> argparse.Namespace:
        return argparse.Namespace(
            interval=1.0,
            theme="apple",
            layout=layout,
            show_io=show_io,
            mock=True,
            custom_layout=custom_layout or {},
            custom_name="",
            custom_slot="upper_left",
            alert_temp_c=85.0,
            alert_swap_gib=1.0,
            alert_battery_drain_w=15.0,
            allow_root_kill=False,
        )

    @staticmethod
    def dashboard_data():
        sample = next(asmond.MockStream(100).samples())
        sample.telemetry_source = "apple"
        sample.cpu_temp_avg_c = 43.2
        sample.cpu_temp_max_c = 46.1
        sample.cpu_temp_max_label = "E5"
        sample.gpu_temp_avg_c = 38.4
        sample.gpu_temp_max_c = 40.2
        sample.pmu_temp_avg_c = 31.0
        sample.power_supply_temp_c = 30.5
        sample.airport_temp_c = 31.2
        sample.trackpad_temp_c = 27.2
        sample.trackpad_actuator_temp_c = 26.1
        sample.temperature_source = "AppleSMC"
        sample.temp_max_source = "CPU@E5"
        sample.warning = "partial mock warning"
        history = asmond.History(128)
        for index in range(48):
            history.add(sample, now=float(index))
            history.add_io(asmond.mock_io_stats(float(index)))
        return (
            sample,
            history,
            asmond.mock_memory_stats(4.0),
            asmond.mock_battery_stats(4.0),
            asmond.mock_usb_c_stats(4.0),
            asmond.mock_io_stats(4.0),
            asmond.mock_processes(4.0),
        )

    def draw_test_dashboard(
        self,
        window,
        args,
        *,
        process_panel: str = "hidden",
        charge_panel: str = "battery",
        help_visible: bool = False,
        menu_visible: bool = False,
        tailor_visible: bool = False,
        tailor_menu_visible: bool = False,
    ) -> None:
        sample, history, memory, battery, usb_c, io_stats, processes = self.dashboard_data()
        asmond.draw_dashboard(
            window,
            sample,
            history,
            memory,
            battery,
            usb_c,
            io_stats,
            processes,
            self.dashboard_colors(),
            args,
            "live",
            "soc",
            "cpu",
            "disk_read",
            "net_in",
            "rows",
            process_panel,
            "cpu",
            charge_panel,
            1,
            None,
            ("sensor retry",),
            help_visible,
            menu_visible,
            0,
            tailor_visible,
            tailor_menu_visible,
            0,
            "LLM view",
            False,
        )


class ProcessLoopFixtures(unittest.TestCase):
    @staticmethod
    def process_rows(*, gpu: bool = False) -> list[asmond.ProcessInfo]:
        return [
            asmond.ProcessInfo(
                12001, 80.0, 1.0, 4096, "cpu-worker", 2, "01:00",
                "/usr/bin/cpu-worker", "demo", 1.0 if gpu else None,
                "Tue Oct 20 10:00:00 2026",
                memory_bytes=4096 * 1024, memory_pct=1.0,
            ),
            asmond.ProcessInfo(
                12002, 10.0, 2.0, 8192, "gpu-worker", 2, "01:00",
                "/usr/bin/gpu-worker", "demo", 90.0 if gpu else None,
                "Tue Oct 20 10:00:00 2026",
                memory_bytes=8192 * 1024, memory_pct=2.0,
            ),
        ]

    def gpu_update(self, *, include_rows=True):
        rows = self.process_rows(gpu=True)
        return asmond.SideMetricsUpdate(
            processes=rows if include_rows else None,
            process_gpu_pcts={asmond.gpu_process_identity(row): row.gpu_pct for row in rows},
            process_gpu_expires_at=time.monotonic() + 60,
        )

    def run_process_loop(self, frames: list[dict], *, preferred: str = "gpu", with_sample: bool = True, initial: dict | None = None, persist_path: Path | None = None, save_errors: tuple[str | None, ...] = ()) -> dict:
        """Drive the real UI loop with deterministic, separately delivered workers."""
        args = asmond.build_parser().parse_args(["--mock", "--layout", "custom"])
        # This fixture tests live UI semantics with explicitly inert readers.
        args.mock = False
        args.process_sort = preferred
        args.process_panel = "hidden"
        args.charge_panel = "battery"
        args.rounded_borders = True
        args.diagnostics_in_cycle = True
        args.diagnostics_in_focus = True
        args.custom_grid = "columns"
        args.custom_layout = {"cell_1": {"panel": "process", "detail": "detail"}}
        args.custom_layouts = {}
        args.custom_slot = "cell_1"
        args.custom_name = "Work"
        args.custom_profiles = {}
        args.custom_profile = "default"
        if initial:
            vars(args).update(initial)
            if "diagnostics_in_cycle" in initial and "diagnostics_in_focus" not in initial:
                args.diagnostics_in_focus = bool(initial["diagnostics_in_cycle"])
        rendered = []
        saved = []
        save_results = iter(save_errors)
        states = []
        inspected = []
        inspector_palettes = []
        channels = {}
        identities = {process.pid: process for process in self.process_rows(gpu=True)}
        sample = next(asmond.MockStream(100).samples())
        wall_offset = 0.0
        wall_time = time.time
        simulate_gap = any("wall_jump" in frame for frame in frames)
        simulated_time = [frames[0].get("at", time.monotonic())]
        telemetry = []
        charge_observations = []
        side_observations = []
        power_observations = []
        view_observations = []

        class SingleSampleStream:
            def __init__(self, _interval):
                pass

            def samples(self):
                if with_sample:
                    yield sample

            def stop(self):
                pass

        class ScriptedWindow:
            def __init__(self):
                self.index = 0
                self.size = (61, 180)

            def nodelay(self, _value):
                pass

            def timeout(self, _value):
                pass

            def refresh(self):
                pass

            def getmaxyx(self):
                nonlocal wall_offset
                frame = frames[self.index]
                simulated_time[0] = frame.get("at", simulated_time[0])
                if "fresh_identity" in frame:
                    fresh = frame["fresh_identity"]
                    identities[fresh.pid] = fresh
                if "remove_identity" in frame:
                    identities.pop(frame["remove_identity"], None)
                self.size = frame.get("size", self.size)
                wall_offset = frame.get("wall_jump", wall_offset)
                if "sample" in frame:
                    channels["samples"].put(frame["sample"])
                if "update" in frame:
                    channels["side_queue"].put(frame["update"])
                return self.size

            def getch(self):
                key = frames[self.index].get("key", -1)
                self.index += 1
                return key

        class ControlledThread:
            def __init__(self, target=None, args=(), **_kwargs):
                self.target = target
                self.args = args
                self.ident = None

            def start(self):
                self.ident = 1
                # No real worker, privilege escalation or asynchronous races.
                if self.target is asmond.side_metrics_worker:
                    channels["side_queue"] = self.args[0]
                    channels["poll_state"] = self.args[2]
                elif self.target.__name__ == "pump":
                    _, channels["generation"], channels["samples"] = self.args
                    if not simulate_gap or channels["generation"] == 0:
                        self.target(*self.args)

            def is_alive(self):
                return False

            def join(self, **_kwargs):
                pass

        def record_dashboard(*values, **overlays):
            held = getattr(args, "held_graphs", None)
            view_observations.append({
                "held": held is not None,
                "graph_power": list(asmond.graph_history(args, values[2]).cpu_power),
                "live_power": list(values[2].cpu_power),
                "filter": args.process_filter,
                "pids": [p.pid for p in values[7]],
                "editing": args.process_filter_editor is not None,
                "inline": bool(args.process_filter_editor and args.process_filter_editor.inline),
                "input": args.process_filter_editor.text if args.process_filter_editor else None,
                "io_read": values[6].disk_read_bps, "side_warnings": list(values[21]),
            })
            charge_observations.append((
                values[4].power_mw, values[5].system_power_w, asmond.liquid_warning_text(values[5], overlays["liquid_reports"]),
            ))
            current = values[1]
            power_observations.append((current.cpu_power_mw if current else None, list(values[2].power_times)))
            side_observations.append((
                asmond.current_cpu_usage(current) if current is not None else None,
                current.cpu_usage_source if current is not None else None,
                values[3].swap_usage_bytes, len(values[7]), values[2].cpu_usage[-1] if values[2].cpu_usage else None,
            ))
            if simulate_gap:
                latest, history, io, processes = values[1], values[2], values[6], values[7]
                telemetry.append((
                    latest.cpu_power_mw, asmond.avg_power_window(history, history.cpu_power),
                    io.disk_read_bps, len(processes), channels["generation"],
                ))
            rendered.append({
                "sort": values[17], "selected": values[19], "pending": values[20],
                "poll_processes": channels["poll_state"].snapshot()[1],
            })
            states.append(json.loads(json.dumps({
                "tailor": overlays["tailor_visible"], "menu_selected": overlays["tailor_menu_selected"],
                "settings_selected": overlays["menu_selected"],
                "settings_category": args.menu_navigation.current.key,
                "settings_content": args.menu_navigation.in_content,
                "settings_position": args.menu_navigation.position,
                "help_category": args.help_navigation.current.key,
                "help_content": args.help_navigation.in_content,
                "help_return_menu": args.help_return_menu,
                "help_scroll": args.help_navigation.position,
                "show_ssd": args.show_ssd,
                "help_visible": overlays["help_visible"], "settings_visible": overlays["menu_visible"],
                "status": values[10], "settings_save_error": args.settings_save_error,
                "layout": args.layout, "profile": args.custom_profile,
                "name": args.custom_name, "grid": args.custom_grid,
                "show_graph": args.custom_show_graph,
                "slot": args.custom_slot, "panels": args.custom_layout,
                "profiles": args.custom_profiles, "confirm": args.tailor_confirm,
                "charge_panel": values[18], "diagnostic_index": args.diagnostic_index,
                "diagnostic_scroll": args.diagnostic_scroll,
                "cable_port_label": args.cable_port_label,
                "navigation_focus": args.navigation_focus,
                "navigation_targets": args.navigation_targets,
                "rounded_borders": args.rounded_borders, "poll_io": channels["poll_state"].snapshot()[0],
                "poll_revision": channels["poll_state"].snapshot()[3],
                "diagnostics_in_cycle": args.diagnostics_in_cycle,
                "diagnostics_in_focus": args.diagnostics_in_focus,
            })))

        def save_for_test(namespace):
            saved.append(namespace.process_sort)
            error = next(save_results, None)
            if error:
                return error
            if persist_path is not None:
                return asmond_settings.save_settings(persist_path, namespace, asmond.settings_schema())
            return None

        def record_inspector(_win, palette, rows, selected, **_kwargs):
            inspected.append((rows, selected))
            inspector_palettes.append(dict(palette))

        with contextlib.ExitStack() as stack:
            if any("at" in frame for frame in frames):
                stack.enter_context(mock.patch.object(asmond.time, "monotonic", side_effect=lambda: simulated_time[0]))
                stack.enter_context(mock.patch.object(asmond.time, "time", side_effect=lambda: 1700000000 + simulated_time[0]))
            stack.enter_context(forbid_live_readers())
            if simulate_gap:
                stack.enter_context(mock.patch.object(asmond.time, "time", side_effect=lambda: wall_time() + wall_offset))
            stack.enter_context(mock.patch.object(asmond.threading, "Thread", ControlledThread))
            stack.enter_context(mock.patch.object(asmond, "MockStream", SingleSampleStream))
            stack.enter_context(mock.patch.object(asmond, "PowerMetricsStream", SingleSampleStream))
            stack.enter_context(mock.patch.object(asmond, "SudoKeeper", return_value=types.SimpleNamespace(start=lambda: None, stop=lambda: True, last_error=None)))
            stack.enter_context(mock.patch.object(asmond, "draw_dashboard", side_effect=record_dashboard))
            stack.enter_context(mock.patch.object(asmond, "draw_process_filter_editor"))
            stack.enter_context(mock.patch.object(
                asmond, "draw_data_sources_overlay",
                side_effect=record_inspector,
            ))
            stack.enter_context(mock.patch.object(asmond, "init_colors", return_value={}))
            stack.enter_context(mock.patch.object(asmond.curses, "curs_set"))
            stack.enter_context(mock.patch.object(asmond.curses, "set_escdelay"))
            stack.enter_context(mock.patch.object(asmond, "is_root_process", return_value=False))
            stack.enter_context(mock.patch.object(asmond, "save_settings", side_effect=save_for_test))
            read_process = stack.enter_context(mock.patch.object(
                asmond, "read_process_for_kill", side_effect=identities.get,
            ))
            kill = stack.enter_context(mock.patch.object(asmond.os, "kill"))
            asmond.run_curses(ScriptedWindow(), args)
        return {"rendered": rendered, "saved": saved, "states": states, "args": args, "inspected": inspected, "inspector_palettes": inspector_palettes, "read": read_process, "kill": kill, "telemetry": telemetry, "charge_observations": charge_observations, "side_observations": side_observations, "power_observations": power_observations, "views": view_observations}


class M2TemperatureFixtures:
    def reader(self, values):
        reader = object.__new__(asmond_smc.AppleSMCTemperatureReader)
        reader.available = True
        reader._lock = threading.Lock()
        reader.groups = asmond_smc.temperature_key_groups("Apple M2 Max", 8, 4, model="Mac14,5")
        reader.read_fans = True
        reader.raw_temperature_keys = asmond_smc.M2_MAX_RAW_TEMPERATURE_KEYS
        reader._read_value = values.get
        return reader


class PreferenceFixtures:
    @staticmethod
    def menu_keys(item, change=10, *, current="theme"):
        return settings_keys(item, change)


class DirectInstallerFixtures:
    @classmethod
    def setUpClass(cls):
        cls.root = PROJECT_ROOT
        cls.source_version = asmond.VERSION
        major, minor, patch = asmond.VERSION.split("-", 1)[0].split(".")
        cls.newer_version = f"{major}.{minor}.{int(patch) + 1}"
        script = (cls.root / "install.sh").read_text()
        cls.installer = types.ModuleType("asmond_direct_installer_test")
        code = script.split("<<'ASMOND_INSTALLER_PY'\n", 1)[1].rsplit("\nASMOND_INSTALLER_PY", 1)[0]
        exec(compile(code, str(cls.root / "install.sh"), "exec"), cls.installer.__dict__)
        spec = importlib.util.spec_from_file_location("asmond_archive_builder_test", cls.root / "tools/build-release-archive.py")
        cls.builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.builder)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="asmond-install-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.prefix = self.base / "Asmond's test files"
        self.bin_dir = self.base / "user bin"
        if self.installer.version_channel(self.source_version) == "nightly":
            # Stable lifecycle fixtures also run from a versioned Nightly export.
            version = mock.patch.object(asmond, "VERSION", self.source_version.split("-dev.", 1)[0] + "-dev")
            version.start()
            self.addCleanup(version.stop)

    def package(self, version=None):
        version = version or asmond.VERSION
        source = self.base / ("source-" + version)
        source.mkdir()
        for name in self.installer.PACKAGE_FILES:
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.root / name, target)
        program = source / "asmond_app" / "asmond_cli.py"
        program.write_text(program.read_text().replace(f'VERSION = "{self.source_version}"', f'VERSION = "{version}"'))
        manual = source / "man/asmond.1"
        manual.write_text(manual.read_text().replace(f'"Asmond {self.source_version}"', f'"Asmond {version}"'))
        readme = source / "README.md"
        readme.write_text(readme.read_text().replace(f"Development build: {asmond.VERSION}.", f"Current release: {version}."))
        readme.write_text(readme.read_text().replace(f"Current release: {asmond.VERSION}.", f"Current release: {version}."))
        archive, checksum = self.builder.build_archive(source, self.base / ("assets-" + version), allow_dev=True)
        return archive, checksum.read_text().split()[0], version

    def arguments(self, package=None, **overrides):
        archive, digest, version = package or self.package()
        values = dict(prefix=str(self.prefix), bin_dir=str(self.bin_dir), python=None,
                      version=version, archive=str(archive), sha256=digest, yes=True,
                      add_path=False, allow_shadow=True, update=False, rollback=False, channel=None)
        values.update(overrides)
        return argparse.Namespace(**values)

    def install(self, args):
        with contextlib.redirect_stdout(io.StringIO()):
            self.installer.install(args)


class DashboardFixtures:
    @staticmethod
    def desktop_usb(*, connected=True):
        return asmond.UsbCStats(ports=[
            asmond.UsbCPortStats(f"USB-C {number}", connected=connected, data_link_query_supported=True, charge_query_supported=False)
            for number in (1, 2)
        ])




def assert_header_styles(self):
    class Window(LayoutFixtures.RecordingWindow):
        def __init__(self, width, encoding):
            super().__init__(3, width)
            self.encoding = encoding
            self.attributes = []

        def addstr(self, y, x, text, attr=0):
            super().addstr(y, x, text, attr)
            self.attributes.append((y, x, text, attr))

    for theme_name, layout, width, encoding, colored in itertools.product(
        asmond.THEMES, ("full", "compact", "focus", "custom"), (72, 100, 181), ("utf-8", "ascii"), (True, False),
    ):
        with self.subTest(theme=theme_name, layout=layout, width=width, encoding=encoding, colored=colored):
            args = argparse.Namespace(
                interval=0.7, theme=theme_name, layout=layout,
                custom_name="工作 e\u0301 server", custom_grid="columns",
            )
            colors = {"fg": 256, "muted": 512, "accent": 768, "good": 1024,
                      "selection": 1024, "dim": 1280, "warn": 1536}
            if not colored:
                colors = dict.fromkeys(colors, 0)
            if not colored or theme_name in ("mono", "amber", "solar-amber"):
                colors["selection"] = asmond.curses.A_UNDERLINE
            window = Window(width, encoding)
            asmond.draw_header(window, args, colors)
            selected = colors["selection"] | asmond.curses.A_BOLD
            highlights = [(x, text) for _, x, text, attr in window.attributes if attr == selected]
            self.assertTrue(any(text == "0.7s" and attr == colors["accent"] | asmond.curses.A_BOLD
                                for _, _, text, attr in window.attributes))
            self.assertEqual(highlights[0][1], theme_name)
            self.assertTrue(highlights[1][1].startswith(layout))
            self.assertIn("  Theme: ", [text for _, _, text, _ in window.attributes])
            self.assertIn("  Layout: ", [text for _, _, text, _ in window.attributes])
            for key in ("q", "m", "?"):
                self.assertTrue(any(text == key and attr == colors["warn"] | asmond.curses.A_BOLD
                                    for _, _, text, attr in window.attributes))
            occupied = set()
            for y, x, text, _ in window.attributes:
                text.encode(encoding)
                cells = sum(size for _, size in asmond.terminal_cell_groups(text))
                positions = {(y, col) for col in range(x, x + cells)}
                self.assertFalse(positions & occupied, window.attributes)
                self.assertTrue(all(y == 0 and 0 <= col < width - 1 for y, col in positions))
                occupied.update(positions)
            if width >= 100:
                self.assertIn("q quit", window.rendered_row(0))
                self.assertIn("m menu", window.rendered_row(0))
                self.assertIn("? help", window.rendered_row(0))
