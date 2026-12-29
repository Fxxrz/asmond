"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
import argparse
import contextlib
import io
import plistlib
import queue
import subprocess
import threading
import time
import types
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond, asmond_smc, asmond_system


class DiagnosticsTests(support.IsolatedTestCase):
    fixture_machine = "arm64"

    def setUp(self):
        patcher = mock.patch.object(asmond.MemoryBandwidthSampler, "read", return_value=asmond.MemoryBandwidthStats())
        patcher.start()
        self.addCleanup(patcher.stop)

    def isolate_report_readers(self) -> None:
        for target, name, value in (
            (asmond, "read_cpu_load_snapshot", asmond.CpuLoadSnapshot((0, 0, 0, 0))),
            (asmond, "refresh_sudo_credentials", (True, "")),
            (asmond, "physical_machine", ("arm64", False)),
            (asmond, "can_write_settings", True),
            (asmond.platform, "platform", "macOS fixture"),
            (asmond.platform, "mac_ver", ("27.2", ("", "", ""), "arm64")),
            (asmond.SMC_TEMPS, "read", asmond.SMCTemperatureSample()),
            (asmond.HID_TEMPS, "read_metrics", asmond.HIDTemperatureSample()),
            (asmond.SSD_TEMPS, "snapshot", None),
        ):
            patcher = mock.patch.object(target, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_diagnostics_exit_code_treats_fail_as_error(self) -> None:
        self.assertEqual(asmond.diagnostics_exit_code([("python", "ok", "3"), ("pm", "warn", "cached")]), 0)
        self.assertEqual(asmond.diagnostics_exit_code([("powermetrics", "fail", "missing")]), 1)

    def test_doctor_accepts_native_intel_with_hardware_dependent_metrics(self) -> None:
        old_machine = asmond.platform.machine
        old_physical = asmond.physical_machine
        old_can_write = asmond.can_write_settings
        old_check = asmond.check_command
        old_needs_sudo = asmond.powermetrics_needs_sudo
        old_refresh = asmond.refresh_sudo_credentials
        try:
            asmond.platform.machine = lambda: "x86_64"
            asmond.physical_machine = lambda _machine: ("x86_64", False)
            asmond.can_write_settings = lambda: True
            asmond.check_command = lambda name: ("ok", f"/usr/bin/{name}")
            asmond.powermetrics_needs_sudo = lambda: True
            asmond.refresh_sudo_credentials = lambda prompt=False: (False, "sudo not cached")
            rows = asmond.diagnostic_rows(argparse.Namespace(mock=False, live=False, interval=1.0))
        finally:
            asmond.platform.machine = old_machine
            asmond.physical_machine = old_physical
            asmond.can_write_settings = old_can_write
            asmond.check_command = old_check
            asmond.powermetrics_needs_sudo = old_needs_sudo
            asmond.refresh_sudo_credentials = old_refresh

        platform_row = next(row for row in rows if row[0] == "platform")
        self.assertEqual(platform_row[1], "ok")
        self.assertIn("Intel x86_64", platform_row[2])
        self.assertIn("hardware/macOS", platform_row[2])
        self.assertEqual(asmond.diagnostics_exit_code(rows), 0)

    def test_powermetrics_command_uses_platform_specific_samplers(self) -> None:
        physical = mock.patch.object(asmond, "physical_machine", side_effect=lambda *_: (asmond.platform.machine(), False))
        physical.start()
        self.addCleanup(physical.stop)
        old_machine = asmond.platform.machine
        old_needs_sudo = asmond.powermetrics_needs_sudo
        try:
            asmond.powermetrics_needs_sudo = lambda: False
            asmond.platform.machine = lambda: "arm64"
            self.assertIn(asmond.POWER_SAMPLERS, asmond.powermetrics_command(1000, "1"))
            asmond.platform.machine = lambda: "x86_64"
            command = asmond.powermetrics_command(1000, "1")
            self.assertIn(asmond.INTEL_POWER_SAMPLERS, command)
            samplers = command[command.index("--samplers") + 1].split(",")
            self.assertIn("smc", samplers)
            self.assertNotIn("ane_power", samplers)
            self.assertNotIn("battery", command)
        finally:
            asmond.platform.machine = old_machine
            asmond.powermetrics_needs_sudo = old_needs_sudo

    def test_physical_machine_detects_rosetta(self) -> None:
        def translated_run(command, **kwargs):
            self.assertEqual(command[0], asmond_system.SYSCTL_PATH)
            return subprocess.CompletedProcess(command, 0, b"1\n", b"")

        self.assertEqual(asmond_system.physical_machine("x86_64", run=translated_run), ("arm64", True))
        self.assertEqual(asmond_system.physical_machine("arm64", run=translated_run), ("arm64", False))

    def test_sudo_refresh_uses_trusted_path_and_environment(self) -> None:
        old_run = asmond.subprocess.run
        old_needs_sudo = asmond.powermetrics_needs_sudo
        calls: list[tuple[list[str], dict]] = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, b"", b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.powermetrics_needs_sudo = lambda: True
            with mock.patch.object(asmond.os, "access", return_value=True):
                self.assertEqual(asmond.refresh_sudo_credentials(prompt=False), (True, ""))
        finally:
            asmond.subprocess.run = old_run
            asmond.powermetrics_needs_sudo = old_needs_sudo
        self.assertEqual(calls[0][0], [asmond.SUDO_PATH, "-n", "-v"])
        self.assertEqual(calls[0][1]["env"]["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")

    def test_powermetrics_access_message_uses_stderr_only(self) -> None:
        old_refresh = asmond.refresh_sudo_credentials
        old_needs_sudo = asmond.powermetrics_needs_sudo
        stdout = io.StringIO()
        stderr = io.StringIO()
        try:
            asmond.powermetrics_needs_sudo = lambda: True
            asmond.refresh_sudo_credentials = lambda prompt=True: (True, "")
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                asmond.ensure_powermetrics_access(argparse.Namespace(mock=False))
        finally:
            asmond.refresh_sudo_credentials = old_refresh
            asmond.powermetrics_needs_sudo = old_needs_sudo
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("unprivileged", stderr.getvalue())

    def test_doctor_rejects_non_plist_powermetrics_output(self) -> None:
        def fake_run(command, **kwargs):
            self.assertEqual(command[:3], [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH])
            self.assertFalse(kwargs.get("text", False))
            return subprocess.CompletedProcess(command, 0, b"not a plist", b"")

        with mock.patch.object(asmond.platform, "platform", return_value="macOS-test"), mock.patch.object(asmond, "physical_machine", return_value=("arm64", False)), mock.patch.object(asmond, "refresh_sudo_credentials", return_value=(True, "")), mock.patch.object(asmond, "powermetrics_needs_sudo", return_value=True), mock.patch.object(asmond.subprocess, "run", side_effect=fake_run) as run:
            rows = asmond.diagnostic_rows(argparse.Namespace(mock=False, live=True, interval=1.0))
            run.assert_called_once()
        sample_row = next(row for row in rows if row[0] == "powermetrics sample")
        self.assertEqual(sample_row[1], "fail")
        self.assertIn("plist invalid", sample_row[2])

    def test_powermetrics_stream_reports_unexpected_eof(self) -> None:
        cache_refresh = mock.patch.object(asmond.AuxiliaryTemperatureCache, "refresh_async")
        cache_refresh.start()
        self.addCleanup(cache_refresh.stop)
        old_popen = asmond.subprocess.Popen
        old_refresh = asmond.refresh_sudo_credentials

        class EmptyPipe:
            def read(self, _size=-1):
                return b""

            def readline(self):
                return b""

        class EndedProcess:
            stdout = EmptyPipe()
            stderr = EmptyPipe()

            def poll(self):
                return 7

        try:
            asmond.refresh_sudo_credentials = lambda prompt=False: (True, "")
            asmond.subprocess.Popen = lambda *args, **kwargs: EndedProcess()
            samples = list(asmond.PowerMetricsStream(1000).samples())
        finally:
            asmond.subprocess.Popen = old_popen
            asmond.refresh_sudo_credentials = old_refresh

        self.assertEqual(len(samples), 1)
        self.assertIn("exit 7", samples[0].warning or "")

    def test_powermetrics_stream_stop_during_sudo_refresh_prevents_spawn(self) -> None:
        old_popen = asmond.subprocess.Popen
        old_refresh = asmond.refresh_sudo_credentials
        stream = asmond.PowerMetricsStream(1000)
        popen_calls = 0

        def refresh_and_stop(prompt=False):
            stream.stop()
            return True, ""

        def fake_popen(*args, **kwargs):
            nonlocal popen_calls
            popen_calls += 1
            raise AssertionError("powermetrics must not start after stop")

        try:
            asmond.refresh_sudo_credentials = refresh_and_stop
            asmond.subprocess.Popen = fake_popen
            self.assertEqual(list(stream.samples()), [])
        finally:
            asmond.subprocess.Popen = old_popen
            asmond.refresh_sudo_credentials = old_refresh

        self.assertEqual(popen_calls, 0)

    def test_stopped_stream_does_not_yield_decoded_buffered_values_or_warnings(self) -> None:
        for parse_error in (False, True):
            with self.subTest(parse_error=parse_error):
                stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
                proc = types.SimpleNamespace(stdout=io.BytesIO(plistlib.dumps({"sample": 1}) + b"\0" + plistlib.dumps({"sample": 2}) + b"\0"), stderr=io.BytesIO(), poll=lambda: 0)

                def parse(*_args, **_kwargs):
                    stream.stop_event.set()
                    if parse_error:
                        raise ValueError("parse interrupted by stop")
                    return asmond.MetricSample(cpu_power_mw=1234)

                with mock.patch.object(asmond, "refresh_sudo_credentials", return_value=(True, "")), mock.patch.object(asmond.subprocess, "Popen", return_value=proc), mock.patch.object(asmond, "sample_from_plist", side_effect=parse) as parsed:
                    self.assertEqual(list(stream.samples()), [])
                    parsed.assert_called_once()
                stream.stop()

    def test_powermetrics_stream_stop_closes_pipes_when_signalling_is_denied(self) -> None:
        for denied_signal in ("terminate", "kill"):
            with self.subTest(signal=denied_signal):
                stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
                process = mock.Mock()
                process.poll.return_value = None
                getattr(process, denied_signal).side_effect = PermissionError("operation not permitted")
                process.wait.side_effect = (
                    [asmond.subprocess.TimeoutExpired("powermetrics", 1), -13]
                    if denied_signal == "kill" else [-13]
                )
                stream.proc = process
                with mock.patch.object(asmond.subprocess, "run") as run:
                    stream.stop()
                self.assertTrue(stream.stop_event.is_set())
                process.stdout.close.assert_called_once()
                process.stderr.close.assert_called_once()
                self.assertEqual(process.wait.call_args, mock.call(timeout=1.5))
                if denied_signal == "terminate":
                    process.kill.assert_not_called()
                run.assert_not_called()

    def test_delayed_privileged_sampler_cleanup_targets_only_its_unreaped_child(self) -> None:
        stream = asmond.PowerMetricsStream(20000, include_temperatures=False)
        process = mock.Mock()
        process.pid = 12345
        process.args = [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH, "--sample-rate", "20000"]
        process.returncode = None
        process.poll.return_value = None
        process.terminate.side_effect = PermissionError("operation not permitted")
        process.wait.side_effect = [asmond.subprocess.TimeoutExpired("powermetrics", 1.5), -15]
        stream.proc = process
        with mock.patch.object(asmond.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            stream.stop()
        self.assertEqual(run.call_args.args[0], [asmond.SUDO_PATH, "-n", "/bin/kill", "-TERM", "12345"])
        self.assertEqual(run.call_args.kwargs["stdin"], asmond.subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["timeout"], 1)
        self.assertEqual(process.wait.call_count, 2)

    def test_privileged_sampler_cleanup_uses_kill_only_after_term_times_out(self) -> None:
        stream = asmond.PowerMetricsStream(20000, include_temperatures=False)
        process = mock.Mock(pid=12345, returncode=None)
        process.args = [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH]
        process.poll.return_value = None
        process.terminate.side_effect = PermissionError("operation not permitted")
        process.wait.side_effect = [
            asmond.subprocess.TimeoutExpired("powermetrics", 1.5),
            asmond.subprocess.TimeoutExpired("powermetrics", 1), -9,
        ]
        stream.proc = process
        with mock.patch.object(asmond.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            stream.stop()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [asmond.SUDO_PATH, "-n", "/bin/kill", "-TERM", "12345"],
            [asmond.SUDO_PATH, "-n", "/bin/kill", "-KILL", "12345"],
        ])

    def test_privileged_sampler_signal_rejects_foreign_reaped_or_unsafe_targets(self) -> None:
        stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
        for change in ("foreign", "reaped", "pid", "command", "signal"):
            with self.subTest(change=change):
                process = mock.Mock(pid=12345, returncode=None)
                process.args = [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH]
                stream.proc = process if change != "foreign" else None
                if change == "reaped":
                    process.returncode = 0
                if change == "pid":
                    process.pid = 1
                if change == "command":
                    process.args = [asmond.SUDO_PATH, "-n", "/bin/sleep"]
                with mock.patch.object(asmond.subprocess, "run") as run:
                    self.assertFalse(stream.signal_owned_sampler(process, "STOP" if change == "signal" else "TERM"))
                run.assert_not_called()

    def test_privileged_sampler_cleanup_warns_without_prompting_when_sudo_is_denied(self) -> None:
        stream = asmond.PowerMetricsStream(20000, include_temperatures=False)
        process = mock.Mock(pid=12345, returncode=None)
        process.args = [asmond.SUDO_PATH, "-n", asmond.POWERMETRICS_PATH]
        process.poll.return_value = None
        process.terminate.side_effect = PermissionError("operation not permitted")
        process.wait.side_effect = asmond.subprocess.TimeoutExpired("powermetrics", 1.5)
        stream.proc = process
        with (
            mock.patch.object(asmond.subprocess, "run", return_value=mock.Mock(returncode=1)) as run,
            mock.patch.object(asmond, "print_console") as console,
        ):
            stream.stop()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1], "-n")
        console.assert_called_once()
        self.assertIn("cleanup delayed", console.call_args.args[0])

    def test_powermetrics_stream_closed_read_during_stop_is_not_a_sampler_error(self) -> None:
        stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
        process = mock.Mock()
        process.poll.return_value = None
        process.terminate.side_effect = PermissionError("operation not permitted")
        process.wait.return_value = -13
        process.stderr.readline.return_value = b""

        def read_and_stop(_size):
            stream.stop()
            raise ValueError("I/O operation on closed file")

        process.stdout.read.side_effect = read_and_stop
        with (
            mock.patch.object(asmond, "refresh_sudo_credentials", return_value=(True, "")),
            mock.patch.object(asmond.subprocess, "Popen", return_value=process),
        ):
            self.assertEqual(list(stream.samples()), [])
        process.stdout.close.assert_called_once()
        process.stderr.close.assert_called_once()

    def test_powermetrics_stream_stop_racing_popen_reaps_new_process(self) -> None:
        cache_refresh = mock.patch.object(asmond.AuxiliaryTemperatureCache, "refresh_async")
        cache_refresh.start()
        self.addCleanup(cache_refresh.stop)
        old_popen = asmond.subprocess.Popen
        old_refresh = asmond.refresh_sudo_credentials
        old_machine = asmond.physical_machine
        stream = asmond.PowerMetricsStream(1000)

        class RunningProcess:
            stdout = None
            stderr = None

            def __init__(self) -> None:
                self.running = True
                self.terminate_calls = 0
                self.wait_calls = 0

            def poll(self):
                return None if self.running else 0

            def terminate(self):
                self.terminate_calls += 1
                self.running = False

            def wait(self, timeout=None):
                self.wait_calls += 1
                return 0

            def kill(self):
                self.running = False

        process = RunningProcess()

        def popen_and_stop(*args, **kwargs):
            stream.stop()
            return process

        try:
            asmond.refresh_sudo_credentials = lambda prompt=False: (True, "")
            asmond.physical_machine = lambda: ("x86_64", False)
            asmond.subprocess.Popen = popen_and_stop
            self.assertEqual(list(stream.samples()), [])
        finally:
            asmond.subprocess.Popen = old_popen
            asmond.refresh_sudo_credentials = old_refresh
            asmond.physical_machine = old_machine

        self.assertIs(stream.proc, process)
        self.assertEqual(process.terminate_calls, 1)
        self.assertEqual(process.wait_calls, 1)
        self.assertFalse(process.running)

    def test_powermetrics_stream_does_not_enrich_top_level_invalid_sample(self) -> None:
        cache_refresh = mock.patch.object(asmond.AuxiliaryTemperatureCache, "refresh_async")
        cache_refresh.start()
        self.addCleanup(cache_refresh.stop)
        old_popen = asmond.subprocess.Popen
        old_refresh = asmond.refresh_sudo_credentials
        old_apply = asmond.apply_hid_temperatures
        payload = plistlib.dumps({"invalid": True, "processor": {"cpu_energy": 1000}}) + b"\0"
        apply_calls = 0

        class PayloadPipe:
            def __init__(self) -> None:
                self.remaining = payload

            def read(self, _size=-1):
                value, self.remaining = self.remaining, b""
                return value

            def readline(self):
                return b""

        class EndedProcess:
            stdout = PayloadPipe()
            stderr = PayloadPipe()

            def poll(self):
                return 0

        def fake_apply(sample):
            nonlocal apply_calls
            apply_calls += 1
            sample.cpu_temp_avg_c = 42.0

        try:
            asmond.refresh_sudo_credentials = lambda prompt=False: (True, "")
            asmond.subprocess.Popen = lambda *args, **kwargs: EndedProcess()
            asmond.apply_hid_temperatures = fake_apply
            samples = list(asmond.PowerMetricsStream(1000).samples())
        finally:
            asmond.subprocess.Popen = old_popen
            asmond.refresh_sudo_credentials = old_refresh
            asmond.apply_hid_temperatures = old_apply

        self.assertEqual(apply_calls, 0)
        self.assertGreaterEqual(len(samples), 1)
        self.assertEqual(samples[0].warning, asmond.INVALID_SAMPLE_WARNING)
        self.assertIsNone(samples[0].cpu_temp_avg_c)
        self.assertFalse(asmond.powermetrics_sample_is_usable(samples[0]))

    def test_mock_report_contains_anonymized_core_sections(self) -> None:
        args = argparse.Namespace(mock=True, live=False, interval=1.0)
        data = asmond.report_data(args)
        self.assertEqual(data["app"], "Asmond")
        self.assertIn("diagnostics", data)
        self.assertIn("snapshot", data)
        self.assertEqual(data["snapshot"]["usb_c"]["active_port"], "MagSafe")
        self.assertEqual(data["snapshot"]["usb_c"]["input_type"], "MagSafe")
        self.assertNotIn(str(Path.home()), data["settings_path"])

    def test_mock_core_labels_match_apple_global_cpu_ids(self) -> None:
        stream = asmond.MockStream(100)
        sample = next(stream.samples())

        self.assertEqual(
            [core.label for core in sample.cores],
            ["P6", "P7", "P8", "P9", "E0", "E1", "E2", "E3", "E4", "E5"],
        )

    def test_report_diagnostics_anonymize_user_local_command_paths(self) -> None:
        self.isolate_report_readers()
        old_home = asmond.real_user_home
        old_check = asmond.check_command
        old_can_write = asmond.can_write_settings
        try:
            asmond.real_user_home = lambda: Path("/Users/alice")
            asmond.check_command = lambda name: ("ok", f"/Users/alice/bin/{name}")
            asmond.can_write_settings = lambda: True
            rows = asmond.diagnostic_rows_for_report(argparse.Namespace(mock=True, live=False, interval=1.0), None)
        finally:
            asmond.real_user_home = old_home
            asmond.check_command = old_check
            asmond.can_write_settings = old_can_write

        powermetrics_row = next(row for row in rows if row[0] == "powermetrics")
        self.assertEqual(powermetrics_row, ("powermetrics", "ok", "~/bin/powermetrics"))

    def test_support_report_omits_free_form_usb_names_in_markdown_and_json(self):
        private = "SYNTHETIC_PRIVATE_DESCRIPTOR"
        device = asmond.UsbDeviceInfo(
            manufacturer=private + "_maker", product=private + "_device",
            storage_manufacturer=private + "_vendor", storage_model=private + "_drive",
            medium_type=private + "_medium", capacity_bytes=500_000_000_000,
        )
        usb = asmond.UsbCStats(ports=[asmond.UsbCPortStats(
            "USB-C 2", connected=True, device_info=device, active_transports=["USB3"],
            data_link_speed_bps=10_000_000_000,
        )])
        battery, memory = asmond.BatteryStats(), asmond.MemoryStats()
        with (mock.patch.object(asmond, "load_settings", return_value={}),
              mock.patch.object(asmond, "read_memory_stats", return_value=memory),
              mock.patch.object(asmond, "read_charge_stats", return_value=(battery, usb)),
              mock.patch.object(asmond, "collect_report_sample", return_value=None),
              mock.patch.object(asmond, "diagnostic_rows_for_report", return_value=[])):
            for flags in ([], ["--json"], ["--live"], ["--live", "--json"]):
                with self.subTest(flags=flags), contextlib.redirect_stdout(io.StringIO()) as stdout:
                    self.assertEqual(asmond.main(["report", *flags]), 0)
                self.assertNotIn(private, stdout.getvalue())
                self.assertIn("10 Gb/s", stdout.getvalue())
                self.assertIn("500 GB", stdout.getvalue())
        rows = asmond.data_source_rows(argparse.Namespace(mock=False), None, memory, battery, usb, asmond.IoStats(), [])
        self.assertIn(("USB-C 2 device", device.product), [(label, value) for label, value, _ in rows])

    def test_live_report_anonymizes_powermetrics_warning_in_snapshot_and_diagnostics(self) -> None:
        self.isolate_report_readers()
        old_home = asmond.real_user_home
        try:
            asmond.real_user_home = lambda: Path("/Users/alice")
            sample = asmond.MetricSample(warning="failed at /Users/alice/Private/job\x1b")
            snapshot = asmond.sample_to_report_dict(sample)
            rows = asmond.diagnostic_rows_for_report(
                argparse.Namespace(mock=False, live=True, interval=1.0),
                sample,
            )
        finally:
            asmond.real_user_home = old_home

        self.assertEqual(snapshot["warning"], "failed at ~/Private/job?")
        sample_row = next(row for row in rows if row[0] == "powermetrics sample")
        self.assertEqual(sample_row, ("powermetrics sample", "fail", "failed at ~/Private/job?"))

    def test_live_report_distinguishes_partial_from_unusable_powermetrics_sample(self) -> None:
        self.isolate_report_readers()
        partial = asmond.sample_from_plist(
            {
                "processor": {"cpu_energy": 1000},
                "gpu": {"invalid": True},
            },
            interval_s=1.0,
        )
        invalid = asmond.sample_from_plist(
            {"invalid": True, "processor": {"cpu_energy": 1000}},
            interval_s=1.0,
        )
        args = argparse.Namespace(mock=False, live=True, interval=1.0)

        partial_row = next(
            row
            for row in asmond.diagnostic_rows_for_report(args, partial)
            if row[0] == "powermetrics sample"
        )
        invalid_row = next(
            row
            for row in asmond.diagnostic_rows_for_report(args, invalid)
            if row[0] == "powermetrics sample"
        )

        self.assertEqual(partial_row[1], "warn")
        self.assertIn("ignored 1 invalid block", partial_row[2])
        self.assertEqual(invalid_row[1], "fail")

    def test_source_status_marks_missing_expected_sources(self) -> None:
        args = argparse.Namespace(mock=False, show_io=True, layout="full")
        text = asmond.source_status(
            args,
            asmond.MetricSample(warning="sampler stopped"),
            asmond.MemoryStats(),
            asmond.BatteryStats(),
            asmond.UsbCStats(),
            asmond.IoStats(),
            [],
            "left",
        )
        self.assertIn("src pm", text)
        self.assertIn("miss", text)
        self.assertIn("ioreg", text)
        self.assertIn("ps", text)

    def test_source_status_includes_side_metric_warnings(self) -> None:
        args = argparse.Namespace(mock=False, show_io=False, layout="focus")
        text = asmond.source_status(
            args,
            asmond.MetricSample(),
            asmond.MemoryStats(total_bytes=1, available_bytes=1),
            asmond.BatteryStats(charge_pct=50.0),
            asmond.UsbCStats(),
            asmond.IoStats(),
            [],
            "hidden",
            ("vm:RuntimeError", "io:TimeoutError"),
        )
        self.assertIn("warn vm:RuntimeError,io:TimeoutError", text)

    @mock.patch.object(asmond, "read_cpu_load_snapshot", new=lambda: asmond.CpuLoadSnapshot((0, 0, 0, 0)))
    def test_side_worker_reports_polling_errors(self) -> None:
        old_memory = asmond.read_memory_stats
        old_charge = asmond.read_charge_stats
        updates: queue.Queue[asmond.SideMetricsUpdate] = queue.Queue()
        stop_event = threading.Event()

        def broken_memory():
            raise RuntimeError("boom")

        try:
            asmond.read_memory_stats = broken_memory
            asmond.read_charge_stats = lambda *_, **__: (asmond.BatteryStats(), asmond.UsbCStats())
            worker = threading.Thread(
                target=asmond.side_metrics_worker,
                args=(updates, stop_event, asmond.SideMetricsPollState(), False),
                daemon=True,
            )
            worker.start()
            deadline = time.monotonic() + 1.0
            warnings: list[str] = []
            while time.monotonic() < deadline and not warnings:
                try:
                    warnings.extend(updates.get(timeout=0.1).warnings)
                except queue.Empty:
                    pass
            self.assertIn("vm:RuntimeError", warnings)
        finally:
            stop_event.set()
            if "worker" in locals():
                worker.join(timeout=1.0)
            asmond.read_memory_stats = old_memory
            asmond.read_charge_stats = old_charge

    def test_display_path_uses_path_relative_to_home(self) -> None:
        old_home = asmond.real_user_home
        try:
            asmond.real_user_home = lambda: Path("/Users/alice")
            self.assertEqual(asmond.display_path(Path("/Users/alice/Library/x")), "~/Library/x")
            self.assertEqual(asmond.display_path(Path("/Users/alice2/Library/x")), "/Users/alice2/Library/x")
        finally:
            asmond.real_user_home = old_home

    def test_anonymize_text_paths_handles_embedded_home_and_controls(self) -> None:
        old_home = asmond.real_user_home
        try:
            asmond.real_user_home = lambda: Path("/Users/alice")
            text = asmond.anonymize_text_paths("failed at /Users/alice/Library/x\nnext")
            self.assertEqual(text, "failed at ~/Library/x?next")
            self.assertEqual(asmond.anonymize_text_paths("/Users/alice2/x"), "/Users/alice2/x")
        finally:
            asmond.real_user_home = old_home

    def test_terminal_text_replaces_control_characters(self) -> None:
        self.assertEqual(asmond.sanitize_terminal_text("ok\x1b[31m\n"), "ok?[31m?")
        self.assertEqual(
            asmond.sanitize_terminal_text("x\u009b31m\u009dtitle\u009c"),
            "x?31m?title?",
        )
        self.assertEqual(asmond.sanitize_terminal_text("a\u2028b\u2029c"), "a?b?c")
        self.assertEqual(asmond.sanitize_terminal_text("left\u202eright"), "left?right")

    def test_probe_text_keeps_degree_in_utf8_and_falls_back_under_ascii(self) -> None:
        sample = asmond.MetricSample(soc_temp_c=40.0, temp_max_c=42.0)
        self.assertEqual(asmond.encoding_safe_text("40.0°C · CPU", "utf-8"), "40.0°C · CPU")

        raw = io.BytesIO()
        ascii_stream = io.TextIOWrapper(raw, encoding="ascii", errors="strict")
        with contextlib.redirect_stdout(ascii_stream):
            asmond.print_sample(sample)
        ascii_stream.flush()
        output = raw.getvalue().decode("ascii")

        self.assertIn("Temp avg:     40.0 C", output)
        self.assertIn("Temp max:     42.0 C", output)
        self.assertNotIn("?C", output)

    def test_live_report_reuses_collected_powermetrics_sample(self) -> None:
        self.isolate_report_readers()
        calls: list[list[str]] = []
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access
        old_memory = asmond.read_memory_stats
        old_charge = asmond.read_charge_stats
        payload = plistlib.dumps({"processor": {"cpu_power": 123}, "thermal_pressure": "Nominal"})

        def fake_run(command, **kwargs):
            if asmond.POWERMETRICS_PATH not in command:
                raise AssertionError(f"unexpected system command in report fixture: {command}")
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, payload, b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            asmond.read_memory_stats = lambda: asmond.MemoryStats()
            asmond.read_charge_stats = lambda *_, **__: (asmond.BatteryStats(), asmond.UsbCStats())
            args = argparse.Namespace(mock=False, live=True, interval=1.0)
            data = asmond.report_data(args)
            self.assertEqual(len(calls), 1)
            self.assertEqual(data["snapshot"]["powermetrics"]["cpu_power"], "123 mW")
            self.assertEqual(data["diagnostics"][-1]["name"], "powermetrics sample")
            self.assertEqual(data["diagnostics"][-1]["status"], "ok")
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure
            asmond.read_memory_stats = old_memory
            asmond.read_charge_stats = old_charge

    def test_live_intel_report_uses_mach_cpu_source(self) -> None:
        self.isolate_report_readers()
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access
        old_memory = asmond.read_memory_stats
        old_charge = asmond.read_charge_stats
        old_cpu = asmond.read_cpu_load_snapshot
        payload = plistlib.dumps(
            {
                "processor": {
                    "package_watts": 6.0,
                    "cpu_watts": 3.0,
                    "packages": [
                        {
                            "cores_active_ratio": 0.90,
                            "cores": [
                                {"core": 0, "c_state_ratio": 0.1},
                                {"core": 1, "c_state_ratio": 0.1},
                            ],
                        }
                    ],
                }
            }
        )
        snapshots = iter(
            [
                asmond.CpuLoadSnapshot((100, 100, 100, 0)),
                asmond.CpuLoadSnapshot((110, 120, 170, 0)),
            ]
        )

        def fake_run(command, **kwargs):
            if asmond.POWERMETRICS_PATH not in command:
                raise AssertionError(f"unexpected system command in report fixture: {command}")
            return subprocess.CompletedProcess(command, 0, payload, b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            asmond.read_memory_stats = lambda: asmond.MemoryStats()
            asmond.read_charge_stats = lambda *_, **__: (asmond.BatteryStats(), asmond.UsbCStats())
            asmond.read_cpu_load_snapshot = lambda: next(snapshots)
            args = argparse.Namespace(mock=False, live=True, interval=1.0)
            data = asmond.report_data(args)
            self.assertEqual(data["snapshot"]["powermetrics"]["cpu_usage"], "30%")
            self.assertEqual(data["snapshot"]["powermetrics"]["cpu_usage_source"], "mach")
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure
            asmond.read_memory_stats = old_memory
            asmond.read_charge_stats = old_charge
            asmond.read_cpu_load_snapshot = old_cpu

    def test_live_report_timeout_returns_warning_sample(self) -> None:
        self.isolate_report_readers()
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access
        old_memory = asmond.read_memory_stats
        old_charge = asmond.read_charge_stats

        def fake_run(command, **kwargs):
            if asmond.POWERMETRICS_PATH not in command:
                raise AssertionError(f"unexpected system command in report fixture: {command}")
            raise subprocess.TimeoutExpired(command, timeout=kwargs.get("timeout"))

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            asmond.read_memory_stats = lambda: asmond.MemoryStats()
            asmond.read_charge_stats = lambda *_, **__: (asmond.BatteryStats(), asmond.UsbCStats())
            args = argparse.Namespace(mock=False, live=True, interval=1.0)
            data = asmond.report_data(args)
            self.assertIn("timed out", data["snapshot"]["powermetrics"]["warning"])
            self.assertEqual(data["diagnostics"][-1]["name"], "powermetrics sample")
            self.assertEqual(data["diagnostics"][-1]["status"], "fail")
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure
            asmond.read_memory_stats = old_memory
            asmond.read_charge_stats = old_charge

    def test_probe_returns_error_for_invalid_plist(self) -> None:
        self.isolate_report_readers()
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, b"not a plist", b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            args = argparse.Namespace(mock=False, interval=1.0, raw=False)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(asmond.run_probe(args), 1)
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure

    def test_intel_probe_uses_mach_cpu_source_and_intel_labels(self) -> None:
        old_run = asmond.subprocess.run
        old_ensure = asmond.ensure_powermetrics_access
        old_cpu = asmond.read_cpu_load_snapshot
        payload = plistlib.dumps(
            {
                "processor": {
                    "package_watts": 6.0,
                    "cpu_watts": 3.0,
                    "igpu_watts": 0.1,
                    "freq_hz": 2_230_000_000,
                    "packages": [{"cores_active_ratio": 0.9}],
                },
                "smc": {"cpu_die": 79.2, "fan": 1200},
            }
        )
        snapshots = iter(
            [
                asmond.CpuLoadSnapshot((100, 100, 100, 0)),
                asmond.CpuLoadSnapshot((110, 120, 170, 0)),
            ]
        )

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, payload, b"")

        try:
            asmond.subprocess.run = fake_run
            asmond.ensure_powermetrics_access = lambda args: None
            asmond.read_cpu_load_snapshot = lambda: next(snapshots)
            args = argparse.Namespace(mock=False, interval=1.0, raw=False)
            output = io.StringIO()
            with (contextlib.redirect_stdout(output),
                  mock.patch.object(asmond.SMC_TEMPS, "read", return_value=asmond_smc.SMCTemperatureSample()),
                  mock.patch.object(asmond.SSD_TEMPS, "snapshot", return_value=None)):
                self.assertEqual(asmond.run_probe(args), 0)
        finally:
            asmond.subprocess.run = old_run
            asmond.ensure_powermetrics_access = old_ensure
            asmond.read_cpu_load_snapshot = old_cpu

        text = output.getvalue()
        self.assertIn("Package:      6.00 W", text)
        self.assertIn("CPU usage:    30%  2.23 GHz", text)
        self.assertIn("Temp avg:     79.2°C", text)
        self.assertIn("Fan:          1200 rpm", text)
        self.assertNotIn("\nP usage:", text)
        self.assertNotIn("\nE usage:", text)

    def test_mock_flag_is_accepted_after_subcommands(self) -> None:
        for argv in (["probe", "--mock"], ["doctor", "--mock"], ["report", "--mock"]):
            with self.subTest(argv=argv):
                args = asmond.build_parser().parse_args(argv)
                self.assertTrue(args.mock)

    def test_probe_raw_help_says_values_are_not_anonymized(self) -> None:
        parser = asmond.build_parser()
        probe_action = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
        help_text = probe_action.choices["probe"].format_help()
        normalized_help = " ".join(help_text.split())
        self.assertIn("keys and values", normalized_help)
        self.assertIn("not anonymized", normalized_help)

    def test_mock_live_report_labels_demo_sample(self) -> None:
        self.isolate_report_readers()
        args = argparse.Namespace(mock=True, live=True, interval=1.0)
        data = asmond.report_data(args)
        self.assertEqual(data["diagnostics"][-1], {"name": "mock sample", "status": "ok", "note": "generated demo snapshot"})

    def test_print_sample_uses_effective_total_power(self) -> None:
        sample = asmond.MetricSample(telemetry_source="apple", cpu_power_mw=100, gpu_power_mw=50, fan_rpm=1196)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            asmond.print_sample(sample)
        self.assertIn("SoC/Total:    150 mW", output.getvalue())
        self.assertIn("Fan:          1196 rpm", output.getvalue())

    def test_probe_and_report_keep_performance_limits_separate_from_throttling(self) -> None:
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
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            asmond.print_sample(sample)

        text = output.getvalue()
        self.assertIn("Thermal:      Nominal", text)
        self.assertIn("Throttled:    False", text)
        self.assertIn("Perf reasons: CPU LIMIT THERMAL, CPU LIMIT TURBO_ATTENUATION", text)
        self.assertNotIn("Throttle:     CPU LIMIT", text)

        report = asmond.sample_to_report_dict(sample)
        self.assertIsNotNone(report)
        assert report is not None
        self.assertFalse(report["throttled"])
        self.assertEqual(report["throttle_reasons"], [])
        self.assertEqual(
            report["performance_limit_reasons"],
            ["CPU LIMIT THERMAL", "CPU LIMIT TURBO_ATTENUATION"],
        )
