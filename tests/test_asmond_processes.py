"""Domain tests with shared default-deny fixture ownership."""
from asmond_app import asmond_rendering as rendering
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import json
import sys
import os
import plistlib
import subprocess
import tempfile
import time
import types
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond, asmond_process, asmond_settings


class ProcessTests(support.IsolatedTestCase):
    def test_process_sort_cycle_matches_columns_and_skips_missing_gpu(self) -> None:
        processes = [asmond.ProcessInfo(1, 1.0, 10.0, 100, "a")]
        for gpu, expected in (
            (None, ("pid", "cpu", "ram", "mem", "name")),
            (0.0, ("pid", "cpu", "gpu", "ram", "mem", "name")),
        ):
            with self.subTest(gpu=gpu):
                processes[0].gpu_pct = gpu
                self.assertEqual(asmond.process_sort_modes(processes), expected)
                for index, current in enumerate(expected):
                    self.assertEqual(asmond.cycle_process_sort(processes, current, 1), expected[(index + 1) % len(expected)])
                    self.assertEqual(asmond.cycle_process_sort(processes, current, -1), expected[index - 1])
        self.assertNotIn("gpu", asmond.process_sort_modes([]))
        self.assertEqual(asmond.cycle_process_sort([], "gpu", 1), "ram")
        self.assertEqual(asmond.cycle_process_sort([], "gpu", -1), "cpu")

    def test_rss_sort_uses_resident_bytes_rather_than_rounded_ram_percent(self) -> None:
        processes = [
            asmond.ProcessInfo(1, 90.0, 0.1, 500, "a"),
            asmond.ProcessInfo(2, 1.0, 0.1, 900, "b"),
            asmond.ProcessInfo(3, 2.0, 0.1, 100, "c"),
        ]
        self.assertEqual([item.pid for item in asmond.sorted_processes(processes, "rss")], [2, 1, 3])

    def test_parse_process_line_accepts_decimal_comma(self) -> None:
        process = asmond.parse_process_line("123  12,5  3,4  45678 /Applications/Foo Bar.app/Contents/MacOS/Foo Bar")
        self.assertIsNotNone(process)
        assert process is not None
        self.assertEqual(process.pid, 123)
        self.assertEqual(process.cpu_pct, 12.5)
        self.assertEqual(process.mem_pct, 3.4)
        self.assertEqual(process.rss_kib, 45678)
        self.assertEqual(process.command, "Foo Bar")

    def test_parse_process_line_with_ppid_and_runtime(self) -> None:
        process = asmond.parse_process_line("123  1  02:03  12.5  3.4  45678 /usr/bin/python3")
        self.assertIsNotNone(process)
        assert process is not None
        self.assertEqual(process.ppid, 1)
        self.assertEqual(process.etime, "02:03")
        self.assertEqual(process.full_command, "/usr/bin/python3")

    def test_parse_process_line_with_user(self) -> None:
        process = asmond.parse_process_line("123 user 1 02:03 12.5 3.4 45678 /usr/bin/python3")
        self.assertIsNotNone(process)
        assert process is not None
        self.assertEqual(process.user, "user")
        self.assertEqual(process.ppid, 1)
        self.assertEqual(process.full_command, "/usr/bin/python3")

    def test_parse_process_line_with_stable_start_time(self) -> None:
        process = asmond.parse_process_line(
            "123 alice 1 Fri Jul 17 10:20:30 2026 02:03 12.5 3.4 45678 /usr/bin/python3 worker.py"
        )
        self.assertIsNotNone(process)
        assert process is not None
        self.assertEqual(process.start_time, "Fri Jul 17 10:20:30 2026")
        self.assertEqual(process.full_command, "/usr/bin/python3 worker.py")

    def test_process_parser_rejects_nonfinite_values(self) -> None:
        self.assertIsNone(asmond.parse_process_line("123 nan 1.0 4096 /usr/bin/a"))
        self.assertIsNone(asmond.parse_process_line("123 1.0 inf 4096 /usr/bin/a"))
        self.assertIsNone(asmond.parse_process_line("123 1.0 1.0 nan /usr/bin/a"))

    def test_sort_processes_by_cpu_and_ram(self) -> None:
        processes = [
            asmond.ProcessInfo(1, 1.0, 10.0, 100, "a", memory_pct=10.0),
            asmond.ProcessInfo(2, 9.0, 1.0, 50, "b", gpu_pct=2.0, memory_pct=1.0),
            asmond.ProcessInfo(3, 2.0, 20.0, 200, "c", gpu_pct=25.0, memory_pct=20.0),
        ]
        self.assertEqual([item.pid for item in asmond.sorted_processes(processes, "cpu")], [2, 3, 1])
        self.assertEqual([item.pid for item in asmond.sorted_processes(processes, "ram")], [3, 1, 2])
        self.assertEqual([item.pid for item in asmond.sorted_processes(processes, "gpu")], [3, 2, 1])

    def test_gpu_measurements_belong_only_to_their_own_valid_task(self):
        obj = {"pid": 11, "child": {"pid": 12, "gpu_time_ms": 150},
               "invalid_child": {"invalid": True, "gpu_time_ms": 300}}
        self.assertEqual(asmond.process_gpu_pcts_from_plist(obj, 1), {12: 15})
        self.assertEqual(asmond.process_gpu_pcts_from_plist({"pid": 12, "gpu_time": "150 ms/s"}, 2), {12: 15})
        self.assertEqual(asmond.process_gpu_pcts_from_plist({"pid": 12, "gpu_time": "150 ms"}, 2), {12: 7.5})

    def test_reject_invalid_ps_calendar_fields(self):
        for start in ("Wed Xxx 47 99:99:99 2026", "Wed Feb 29 11:00:00 2026", "Wed Oct 28 24:00:00 2026"):
            self.assertIsNone(asmond.parse_process_line(f"78 test 1 {start} 01:00 2.0 0.1 400 example"))
        self.assertIsNotNone(asmond.parse_process_line("78 test 1 Wed Oct  7 11:00:00 2026 01:00 2.0 0.1 400 example"))

    def test_process_gpu_pcts_from_plist(self) -> None:
        values = asmond.process_gpu_pcts_from_plist(
            {
                "tasks": [
                    {"pid": 123, "name": "WindowServer", "gpu_time_ms": 250.0},
                    {"pid": 456, "name": "Safari", "gpu_percent": 12.5},
                    {"pid": 789, "name": "Preview", "gpu": {"time_ns": 100_000_000}},
                    {"pid": 987, "name": "MetalApp", "gpu_time": 50_000_000},
                ]
            },
            interval_s=1.0,
        )
        self.assertAlmostEqual(values[123], 25.0)
        self.assertAlmostEqual(values[456], 12.5)
        self.assertAlmostEqual(values[789], 10.0)
        self.assertNotIn(987, values)  # Unitless durations cannot be inferred by magnitude.

    def test_process_gpu_ignores_invalid_samples_and_entries(self) -> None:
        self.assertEqual(
            asmond.process_gpu_pcts_from_plist({"invalid": True, "tasks": [{"pid": 123, "gpu_percent": 99}]}, 1.0),
            {},
        )
        self.assertEqual(
            asmond.process_gpu_pcts_from_plist(
                {"tasks": [{"pid": 123, "invalid": True, "gpu_percent": 99}, {"pid": 456, "gpu_percent": 12}]},
                1.0,
            ),
            {456: 12.0},
        )

    def test_process_gpu_pcts_from_text(self) -> None:
        text = """
Name                               ID     CPU ms/s  User%  Deadlines (<2 ms, 2-5 ms)  Wakeups (Intr, Pkg idle)  GPU ms/s  Energy Impact
WindowServer                       611    188.39    63.79  30.43   5.89               207.14  114.86            125.00    14.98
Code Helper (GPU)                  59691  0.26      77.26  0.00    0.00               0.98    0.00              0.98      0.02
ALL_TASKS                          -2     649.10    59.87  145.06  12.83              1768.40 915.78            0.00      58.89
"""
        values = asmond.process_gpu_pcts_from_text(text)
        self.assertAlmostEqual(values[611], 12.5)
        self.assertAlmostEqual(values[59691], 0.098)
        self.assertNotIn(-2, values)

    def test_process_gpu_text_all_zero_means_unavailable(self) -> None:
        text = (PROJECT_ROOT / "tests" / "fixtures" / "process_gpu_zero.txt").read_text()
        self.assertEqual(asmond.process_gpu_pcts_from_text(text), {})

    def test_process_gpu_unavailable_backoff(self) -> None:
        calls: list[list[str]] = []
        old_run = asmond.subprocess.run
        old_refresh = asmond.refresh_sudo_credentials
        state = asmond.ProcessGpuProbeState()

        def fake_run(command, **kwargs):
            calls.append(command)
            if "text" in command:
                return subprocess.CompletedProcess(command, 0, b"WindowServer 611 1.00 50.00 0.00 0.00 0.00 0.00 0.00 1.00\n", b"")
            return subprocess.CompletedProcess(command, 0, plistlib.dumps({"tasks": []}), b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.refresh_sudo_credentials = lambda prompt=False: (True, "")
            self.assertEqual(asmond.read_process_gpu_pcts(probe_state=state), {})
            self.assertEqual(len(calls), 2)
            self.assertEqual(asmond.read_process_gpu_pcts(probe_state=state), {})
            self.assertEqual(len(calls), 2)
            state.unavailable_until = 0.0
            self.assertEqual(asmond.read_process_gpu_pcts(probe_state=state), {})
            self.assertEqual(len(calls), 4)
        finally:
            asmond.subprocess.run = old_run
            asmond.refresh_sudo_credentials = old_refresh

    def test_process_gpu_exception_path_backs_off(self) -> None:
        calls = 0
        state = asmond.ProcessGpuProbeState()

        def fake_run(command, **kwargs):
            nonlocal calls
            calls += 1
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))

        values = asmond_process.read_process_gpu_pcts(
            probe_state=state,
            run=fake_run,
            refresh_sudo=lambda prompt=False: (True, ""),
        )
        self.assertEqual(values, {})
        self.assertFalse(state.can_probe())
        self.assertEqual(calls, 2)

    def test_process_gpu_missing_sudo_ticket_backs_off(self) -> None:
        state = asmond.ProcessGpuProbeState()
        values = asmond_process.read_process_gpu_pcts(
            probe_state=state,
            run=lambda command, **kwargs: self.fail("powermetrics should not run"),
            refresh_sudo=lambda prompt=False: (False, "not cached"),
        )
        self.assertEqual(values, {})
        self.assertFalse(state.can_probe())

    def test_read_processes_can_prefer_full_command_for_validation(self) -> None:
        calls: list[list[str]] = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if "command=" in command[-1]:
                text = "123 alice 1 02:03 12.5 3.4 45678 /usr/bin/python3 worker.py --job a\n"
            else:
                text = "123 alice 1 02:03 12.5 3.4 45678 python3\n"
            return subprocess.CompletedProcess(command, 0, text.encode(), b"")

        process = asmond_process.read_processes(run=fake_run, full_command=True)[0]
        self.assertIn("command=", calls[0][-1])
        self.assertEqual(process.command, "python3 worker.py --job a")
        self.assertEqual(process.full_command, "/usr/bin/python3 worker.py --job a")

    def test_pending_kill_detects_changed_full_command_arguments(self) -> None:
        original = asmond.ProcessInfo(123, 1.0, 1.0, 100, "python3", 1, "02:03", "/usr/bin/python3 a.py", "alice")
        changed = asmond.ProcessInfo(123, 1.0, 1.0, 100, "python3", 1, "02:04", "/usr/bin/python3 b.py", "alice")
        pending = asmond.PendingKill.from_process(original, time.monotonic() + 1.0)
        self.assertFalse(pending.matches(changed))

    def test_process_identity_detects_pid_reuse_by_start_time(self) -> None:
        old = asmond.ProcessInfo(123, 1.0, 1.0, 100, "python3", 1, "02:03", "/usr/bin/python3", "alice", start_time="Fri Jul 17 10:00:00 2026")
        reused = asmond.ProcessInfo(123, 1.0, 1.0, 100, "python3", 1, "00:01", "/usr/bin/python3", "alice", start_time="Fri Jul 17 11:00:00 2026")
        self.assertFalse(asmond.process_identity_matches(old, reused))

    def test_merge_process_gpu_pcts(self) -> None:
        processes = [asmond.ProcessInfo(123, 1.0, 2.0, 4096, "a"), asmond.ProcessInfo(456, 3.0, 4.0, 8192, "b")]
        asmond.merge_process_gpu_pcts(processes, {456: 33.0})
        self.assertIsNone(processes[0].gpu_pct)
        self.assertEqual(processes[1].gpu_pct, 33.0)


class ProcessMemoryTests(support.IsolatedTestCase):
    def reader(self):
        c = asmond_process.c
        info = asmond_process._ProcBsdInfo()
        info.pbi_pid, info.pbi_ppid, info.pbi_uid = 123, 7, 501
        info.pbi_start_tvsec, info.pbi_start_tvusec = int(time.time()) - 120, 1234
        state = {"info": info, "bsd_size": c.sizeof(info), "rusage_status": 0,
                 "footprint": 14 * 1024**3, "replace": False}
        calls = []
        def bsd(pid, flavor, argument, buffer, size):
            self.assertEqual((pid, flavor, argument, size), (123, 3, 0, 136))
            calls.append("bsd")
            if state["replace"] and calls.count("bsd") == 2:
                info.pbi_start_tvusec += 1
            c.memmove(buffer, c.byref(info), c.sizeof(info))
            return state["bsd_size"]
        def usage(pid, flavor, buffer):
            self.assertEqual((pid, flavor), (123, 0))
            calls.append("rusage")
            result = c.cast(buffer, c.POINTER(asmond_process._RusageInfoV0)).contents
            result.ri_phys_footprint = state["footprint"]
            result.ri_proc_start_abstime = 99
            return state["rusage_status"]
        lib = types.SimpleNamespace(proc_pidinfo=bsd, proc_pid_rusage=usage)
        with mock.patch.object(asmond_process.sys, "platform", "darwin"), mock.patch.object(c, "CDLL", return_value=lib):
            reader = asmond_process._ProcessMemoryReader()
        row = asmond.ProcessInfo(123, 5, 1, 250 * 1024, "worker", ppid=7, etime="02:00",
                                 start_time=asmond_process._ps_start_time(info.pbi_start_tvsec))
        return reader, row, state, calls

    def test_native_v0_and_bsd_layouts_match_stable_apple_abi(self):
        c = asmond_process.c
        self.assertEqual(c.sizeof(asmond_process._RusageInfoV0), 96)
        self.assertEqual(asmond_process._RusageInfoV0.ri_phys_footprint.offset, 72)
        self.assertEqual(asmond_process._RusageInfoV0.ri_proc_start_abstime.offset, 80)
        self.assertEqual(c.sizeof(asmond_process._ProcBsdInfo), 136)
        self.assertEqual(asmond_process._ProcBsdInfo.pbi_start_tvsec.offset, 120)

    def test_native_footprint_is_read_between_matching_process_identities(self):
        reader, row, state, calls = self.reader()
        self.assertEqual(reader(row), 14 * 1024**3)
        self.assertEqual(calls, ["bsd", "rusage", "bsd"])
        state["footprint"] = 0
        self.assertEqual(reader(row), 0)
        self.assertEqual((row.rss_kib, row.mem_pct), (250 * 1024, 1))

    def test_denied_partial_or_reused_process_does_not_produce_fake_memory(self):
        for condition in ("denied", "partial", "parent", "pid", "start", "microseconds", "reused"):
            reader, row, state, calls = self.reader()
            if condition == "denied":
                state["rusage_status"] = -1
            elif condition == "partial":
                state["bsd_size"] = 135
            elif condition == "parent":
                row.ppid = 8
            elif condition == "pid":
                state["info"].pbi_pid = 124
            elif condition == "start":
                row.start_time = "Thu Jan 1 00:00:00 1970"
            elif condition == "microseconds":
                state["info"].pbi_start_tvusec = 1_000_000
            else:
                state["replace"] = True
            with self.subTest(condition=condition):
                self.assertIsNone(reader(row))

    def test_missing_start_and_first_second_or_invalid_pids_are_not_joined(self):
        for changes in ({"start_time": ""}, {"etime": ""}, {"etime": "00:00"},
                        {"pid": True}, {"pid": 0}, {"pid": 2**31}):
            reader, row, _, calls = self.reader()
            vars(row).update(changes)
            self.assertIsNone(reader(row))
            self.assertEqual(calls, [])

    def test_sampler_replaces_only_display_memory_and_calculates_percentage(self):
        reader, row, _, _ = self.reader()
        rows = [row]
        self.assertIs(asmond_process.ProcessMemorySampler(reader).update(rows, 24 * 1024**3), rows)
        self.assertEqual(row.memory_bytes, 14 * 1024**3)
        self.assertAlmostEqual(row.memory_pct, 14 / 24 * 100)
        self.assertEqual((row.mem_pct, row.rss_kib), (1, 250 * 1024))

    def test_unavailable_reader_is_attempted_once_and_clears_old_display_values(self):
        row = asmond.ProcessInfo(123, 1, 1, 100, "a", memory_bytes=1024, memory_pct=5)
        with mock.patch.object(asmond_process, "_ProcessMemoryReader", side_effect=OSError("unavailable")) as reader:
            sampler = asmond_process.ProcessMemorySampler()
            for _ in range(2):
                sampler.update([row], 1024)
                self.assertIsNone(row.memory_bytes)
                self.assertIsNone(row.memory_pct)
            reader.assert_called_once()
        self.assertEqual(row.rss_kib, 100)

    def test_invalid_failed_missing_zero_and_large_footprints_remain_distinct(self):
        row = asmond.ProcessInfo(123, 1, 1, 100, "a")
        for value in (None, -1, True, 1.5, 2**64, OSError("gone")):
            def read(_row):
                if isinstance(value, Exception):
                    raise value
                return value
            asmond_process.ProcessMemorySampler(read).update([row], 1024)
            self.assertIsNone(row.memory_bytes)
            self.assertIsNone(row.memory_pct)
        for value in (0, 2048):
            asmond_process.ProcessMemorySampler(lambda _: value).update([row], 1024)
            self.assertEqual(row.memory_bytes, value)
            self.assertEqual(row.memory_pct, value / 1024 * 100)
        for total in (0, -1, True):
            asmond_process.ProcessMemorySampler(lambda _: 2048).update([row], total)
            self.assertEqual(row.memory_bytes, 2048)
            self.assertIsNone(row.memory_pct)

    def test_memory_sorts_use_footprint_and_leave_unknown_last(self):
        rows = [asmond.ProcessInfo(1, 0, 90, 9999, "rss-high"),
                asmond.ProcessInfo(2, 0, 1, 1, "footprint-high", memory_bytes=14 * 1024**3, memory_pct=58),
                asmond.ProcessInfo(3, 0, 5, 500, "idle", memory_bytes=0, memory_pct=0)]
        for key in ("ram", "mem"):
            self.assertEqual([p.pid for p in asmond.sorted_processes(rows, key)], [2, 3, 1])
        self.assertEqual([p.pid for p in asmond.sorted_processes(rows, "rss")], [1, 3, 2])

    def test_mem_and_ram_show_footprint_while_details_keep_rss(self):
        row = asmond.ProcessInfo(123, 0, 1, 250 * 1024, "ollama", memory_bytes=14 * 1024**3, memory_pct=58.3)
        colors = support.LayoutFixtures.dashboard_colors()
        for focused in (False, True):
            win = support.LayoutFixtures.RecordingWindow(20, 100)
            with mock.patch.object(rendering, "draw_box_hotkey_title"):
                asmond.draw_process_section(win, 0, 0, 20, 100, [row], "mem", 0, None, colors, focused=focused)
            self.assertIn("MEM", win.rendered_row(1))
            self.assertNotIn("RSS", win.rendered_row(1))
            self.assertIn("14.0 GiB", win.rendered_row(2))
            self.assertIn("58.3", win.rendered_row(2))
            self.assertIn("RSS 250.0 MiB", win.rendered_row(17))
        row.memory_bytes = row.memory_pct = None
        win = support.LayoutFixtures.RecordingWindow(20, 100)
        with mock.patch.object(rendering, "draw_box_hotkey_title"):
            asmond.draw_process_section(win, 0, 0, 20, 100, [row], "mem", 0, None, colors)
        self.assertEqual(win.rendered_row(2).count("n/a"), 2)

    def test_mem_unit_boundaries_keep_significant_digits_with_all_optional_columns(self):
        values = [None, 0, 999 * 1024, 1000 * 1024**2, 1023 * 1024**2,
                  1024**3, 1000 * 1024**3, 1024**4, 2**64 - 1]
        for gpu in (None, 4.0):
            for power in (None, 1250):
                for value in values:
                    row = asmond.ProcessInfo(123, 0, 1, 100, "fixture", gpu_pct=gpu, cpu_power_mw=power,
                                             memory_bytes=value, memory_pct=None if value is None else 4)
                    win = support.LayoutFixtures.RecordingWindow(24, 120)
                    asmond.draw_process_section(win, 0, 0, 20, 100, [row], "mem", 0, None,
                                                support.LayoutFixtures.dashboard_colors())
                    start = 24 if gpu is None else 31
                    text = asmond.fmt_bytes_zero(value)
                    expected = text if len(text) <= 10 else "..."
                    with self.subTest(gpu=gpu, power=power, value=value):
                        self.assertEqual(win.rendered_row(2)[start:start + 10].strip(), expected)
                        self.assertIn("fixture", win.rendered_row(2))
                        self.assertTrue(all(x + len(text) <= 100 for _y, x, text in win.entries))

    def test_legacy_rss_sort_loads_as_mem_in_the_same_column(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "settings.json"
            for name in ("rss", "mem"):
                path.write_text(json.dumps({"process_sort": name}))
                self.assertEqual(asmond_settings.load_settings(path, asmond.settings_schema())["process_sort"], "mem")

    def test_ps_start_labels_keep_the_callers_timezone_and_c_locale(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, b"123 0 1 100 /usr/bin/a\n", b""))
        with mock.patch.dict(os.environ, {"TZ": "UTC0", "LC_ALL": "de_DE.UTF-8"}):
            asmond_process.read_processes(run=run)
        environment = run.call_args.kwargs["env"]
        self.assertEqual(environment["TZ"], "UTC0")
        self.assertEqual(environment["LC_ALL"], "C")
        self.assertEqual(environment["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")

    def test_native_start_time_format_is_independent_of_locale_names(self):
        local = time.struct_time((2026, 11, 19, 9, 8, 7, 3, 323, 0))
        with mock.patch.object(asmond_process.time, "localtime", return_value=local):
            self.assertEqual(asmond_process._ps_start_time(123), "Thu Nov 19 09:08:07 2026")

    @support.native_process_counter_test
    def test_native_footprint_of_this_python_process_is_readable(self):
        if sys.platform != "darwin":
            self.skipTest("macOS libproc only")
        reader = asmond_process._ProcessMemoryReader()
        identity = reader._identity(os.getpid())
        self.assertIsNotNone(identity)
        row = asmond.ProcessInfo(os.getpid(), 0, 0, 0, "python", ppid=os.getppid(), etime="00:01",
                                 start_time=asmond_process._ps_start_time(identity[3]))
        value = reader(row)
        self.assertIs(type(value), int)
        self.assertGreater(value, 0)


class ProcessPowerTests(support.IsolatedTestCase):
    def sampler(self, frames):
        self.frame = 0
        self.calls = []

        def read(pid):
            self.calls.append(pid)
            if pid == os.getpid():
                return 10, b"s" * 16, frames[self.frame].get("own", 100 + self.frame)
            return frames[self.frame].get(pid)

        return asmond_process.ProcessPowerSampler(read, lambda: frames[self.frame].get("at", self.frame * 2_000_000_000))

    def test_native_v6_layout_and_read_only_call_match_apple_sdk(self):
        c = asmond_process.c
        self.assertEqual(c.sizeof(asmond_process._RusageInfoV6), 464)
        self.assertEqual(asmond_process._RusageInfoV6.ri_energy_nj.offset, 336)
        self.assertEqual(asmond_process._RusageInfoV6.ri_proc_start_abstime.offset, 80)

        def native(pid, flavor, buffer):
            self.assertEqual((pid, flavor), (123, 6))
            usage = c.cast(buffer, c.POINTER(asmond_process._RusageInfoV6)).contents
            usage.ri_proc_start_abstime = 456
            usage.ri_energy_nj = 789
            return 0

        lib = types.SimpleNamespace(proc_pid_rusage=native)
        with mock.patch.object(asmond_process.sys, "platform", "darwin"), mock.patch.object(c, "CDLL", return_value=lib):
            reader = asmond_process._ProcessEnergyReader()
            self.assertEqual(reader(123), (456, bytes(16), 789))
            self.assertIsNone(reader(0))
            self.assertIsNone(reader(2**32 + 123))
        lib.proc_pid_rusage = lambda *_: -1
        self.assertIsNone(reader(123))

    def test_energy_delta_uses_elapsed_time_and_keeps_idle_zero_distinct(self):
        def raw(energy):
            return 20, b"p" * 16, energy
        sampler = self.sampler([{123: raw(1_000_000_000), 124: raw(500), 125: None},
                                {123: raw(3_000_000_000), 124: raw(500), 125: None}])
        rows = [asmond.ProcessInfo(pid, 0, 0, 0, "worker") for pid in (123, 124, 125)]
        sampler.update(rows)
        self.assertTrue(all(p.cpu_power_mw is None for p in rows))
        self.frame = 1
        sampler.update(rows)
        self.assertEqual([p.cpu_power_mw for p in rows], [1000.0, 0.0, None])
        self.assertEqual([p.pid for p in asmond.sorted_processes(rows, "power")], [123, 124, 125])

    def test_unsupported_and_stalled_own_source_never_fabricates_zero_watts(self):
        for own in ((0, 0), (100, 100)):
            with self.subTest(own=own):
                sampler = self.sampler([{"own": own[0], 123: (20, b"p" * 16, 500)},
                                        {"own": own[1], 123: (20, b"p" * 16, 900)}])
                rows = [asmond.ProcessInfo(123, 90, 0, 0, "worker", cpu_power_mw=42)]
                sampler.update(rows)
                self.frame = 1
                sampler.update(rows)
                self.assertIsNone(rows[0].cpu_power_mw)
                self.assertNotIn("power", asmond.process_sort_modes(rows))
                if own[0] == 0:
                    self.assertEqual(self.calls, [os.getpid(), os.getpid()])

    def test_native_failure_leaves_other_process_data_intact(self):
        for error in (OSError("missing API"), AttributeError("missing symbol")):
            with self.subTest(error=type(error).__name__), mock.patch.object(asmond_process, "_ProcessEnergyReader", side_effect=error) as reader:
                sampler = asmond_process.ProcessPowerSampler()
                rows = [asmond.ProcessInfo(123, 12, 3, 4096, "worker")]
                for _ in range(2):
                    self.assertIs(sampler.update(rows), rows)
                    self.assertIsNone(rows[0].cpu_power_mw)
                    self.assertEqual(rows[0].cpu_pct, 12)
                reader.assert_called_once()

    def test_pid_reuse_exec_and_ps_identity_changes_reset_baseline(self):
        changes = ((21, b"p" * 16, 900), (20, b"q" * 16, 900), (20, b"p" * 16, 900))
        for index, changed in enumerate(changes):
            with self.subTest(change=index):
                sampler = self.sampler([{123: (20, b"p" * 16, 500)}, {123: changed}, {123: (*changed[:2], 1100)}])
                row = asmond.ProcessInfo(123, 10, 0, 1, "worker", start_time="old", full_command="/bin/worker")
                sampler.update([row])
                self.frame = 1
                if index == 2:
                    row.start_time = "new"
                sampler.update([row])
                self.assertIsNone(row.cpu_power_mw)
                self.frame = 2
                sampler.update([row])
                self.assertAlmostEqual(row.cpu_power_mw, 0.0001)

    def test_reset_missing_counter_and_counter_decrease_require_new_baseline(self):
        for middle in (None, (20, b"p" * 16, 400), (20, b"p" * 16, 0)):
            with self.subTest(middle=middle):
                sampler = self.sampler([{123: (20, b"p" * 16, 500)}, {123: middle},
                                        {123: (20, b"p" * 16, 600)}, {123: (20, b"p" * 16, 800)}])
                row = asmond.ProcessInfo(123, 10, 0, 1, "worker")
                sampler.update([row])
                self.frame = 1
                sampler.update([row])
                self.assertIsNone(row.cpu_power_mw)
                self.frame = 2
                sampler.update([row])
                if middle is None or middle[2] == 0:
                    self.assertIsNone(row.cpu_power_mw)
                self.frame = 3
                sampler.update([row])
                self.assertAlmostEqual(row.cpu_power_mw, 0.0001)
                sampler.reset()
                sampler.update([row])
                self.assertIsNone(row.cpu_power_mw)

    def test_nonadvancing_clock_does_not_divide_by_a_fake_interval(self):
        sampler = self.sampler([{123: (20, b"p" * 16, 500), "at": 20},
                                {123: (20, b"p" * 16, 900), "at": 20}])
        row = asmond.ProcessInfo(123, 10, 0, 1, "worker")
        sampler.update([row])
        self.frame = 1
        sampler.update([row])
        self.assertIsNone(row.cpu_power_mw)

    def test_process_column_and_sort_navigation_follow_mem(self):
        row = asmond.ProcessInfo(123, 10, 2, 1024, "worker", cpu_power_mw=1250)
        expected = ("pid", "cpu", "ram", "mem", "power", "name")
        self.assertEqual(asmond.process_sort_modes([row]), expected)
        self.assertEqual(asmond.cycle_process_sort([row], "mem", 1), "power")
        self.assertEqual(asmond.cycle_process_sort([row], "power", 1), "name")
        self.assertEqual(asmond.cycle_process_sort([row], "name", -1), "power")
        self.assertEqual(asmond.effective_process_sort([], "power"), "cpu")
        colors = dict.fromkeys(("accent", "muted", "warn", "fg", "bold", "bad", "good", "dim"), 0)
        for gpu in (None, 2.0):
            row.gpu_pct = gpu
            for width in (53 if gpu is None else 60, 100):
                with self.subTest(gpu=gpu, width=width), mock.patch.object(rendering, "draw_box_hotkey_title"):
                    win = support.LayoutFixtures.RecordingWindow(8, width)
                    asmond.draw_process_section(win, 0, 0, 8, width, [row], "power", 0, None, colors)
                    headers = win.rendered_row(1)
                    self.assertLess(headers.index("MEM"), headers.index("CPU power"))
                    self.assertLess(headers.index("CPU power"), headers.index("CMD" if width < 100 else "COMMAND"))
                    self.assertIn("1.25 W", win.rendered_row(2))
                    self.assertTrue(all(x + len(text) < width for _, x, text in win.entries))

    def test_intel_ram_power_uses_verified_field_and_never_clock_hold(self):
        root = PROJECT_ROOT / "tests" / "fixtures"
        for name, expected in (("intel_macmini_sample.plist", 688.997), ("intel_macbookair_charging_sample.plist", 544.9)):
            with self.subTest(name=name):
                sample = asmond.sample_from_plist(plistlib.loads((root / name).read_bytes()))
                self.assertAlmostEqual(sample.ram_power_mw, expected)
                self.assertEqual(asmond.sample_to_report_dict(sample)["ram_power"], asmond.fmt_power(expected))
        for value in (None, 0, -1, True, float("nan"), float("inf"), "3 GB/s"):
            with self.subTest(value=value):
                sample = asmond.sample_from_plist({"processor": {"package_watts": 5, "dram_watts": value}})
                self.assertIsNone(sample.ram_power_mw)
        for obj in ({"processor": {"cpu_energy": 1000, "dram_energy": 500}},
                    {"processor": {"ram_power": 600, "dram_bandwidth": 500}},
                    {"processor": {"invalid": True, "dram_watts": 0.5}}):
            self.assertIsNone(asmond.sample_from_plist(obj).ram_power_mw)

    def test_ram_row_history_is_independent_and_keeps_reported_total(self):
        sample = asmond.MetricSample(telemetry_source="intel", soc_power_mw=5000, cpu_power_mw=2500,
                                     gpu_power_mw=100, ram_power_mw=650)
        history = asmond.History(4)
        history.add(sample, now=10)
        self.assertEqual(asmond.effective_total_power_mw(sample), 5000)
        self.assertEqual(list(asmond.power_history_for_row(history, "ram")), [650])
        self.assertEqual(asmond.avg_power_window(history, history.ram_power, now=11), 650)
        history.resize(8)
        self.assertEqual(history.ram_power.maxlen, 8)
        sample.ram_power_mw = None
        history.add(sample, now=11)
        self.assertIsNone(sample.ram_power_mw)
        colors = dict.fromkeys(("accent", "muted", "warn", "fg"), 0)
        win = support.LayoutFixtures.RecordingWindow()
        with mock.patch.object(rendering, "draw_box"):
            asmond.draw_power_section(win, 0, 0, 7, 90, sample, history, asmond.BatteryStats(), 1, colors)
        rendered = "\n".join(win.rendered_row(i) for i in range(7))
        self.assertIn("RAM", rendered)
        self.assertIn("n/a", next(win.rendered_row(y) for y in range(7) if "RAM" in win.rendered_row(y)))
        history.clear_power()
        self.assertFalse(asmond.power_row_supported(sample, history, "ram"))
