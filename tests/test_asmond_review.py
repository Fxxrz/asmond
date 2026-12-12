"""Independent regressions for the December complete-review findings."""

from tests.asmond_test_support import PROJECT_ROOT
import ast
import contextlib
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
from unittest import mock

from tests import asmond_test_support as fixtures
from asmond_app import asmond_cli as asmond
from asmond_app import asmond_layout as layout
from asmond_app import asmond_metrics_memory as memory
from asmond_app import asmond_ports as ports
from asmond_app import asmond_powermetrics as parsing
from asmond_app import asmond_process as process
from asmond_app import asmond_record as record
def sample(wall, monotonic):
    return dict(schema=1, type='sample', timestamp=datetime.fromtimestamp(wall, timezone.utc).isoformat(),
                monotonic_s=monotonic, groups={'cpu': {'host_usage_pct': 21}}, sources={})


class ReviewRegressionTests(fixtures.IsolatedTestCase):
    def test_installer_curl_ignores_default_configuration_before_any_other_option(self):
        source = (PROJECT_ROOT / 'install.sh').read_text()
        engine = source.split("<<'ASMOND_INSTALLER_PY'\n", 1)[1].rsplit('\nASMOND_INSTALLER_PY', 1)[0]
        node = next(n for n in ast.parse(engine).body if isinstance(n, ast.FunctionDef) and n.name == 'curl_download')
        runner = mock.Mock(return_value=types.SimpleNamespace(returncode=0))
        namespace = dict(subprocess=types.SimpleNamespace(run=runner), InstallError=RuntimeError)
        exec(compile(ast.Module(body=[node], type_ignores=[]), 'curl-fixture', 'exec'), namespace)
        destination = mock.Mock()
        destination.stat.return_value.st_size = 100
        namespace['curl_download']('https://example.invalid/release', destination, 1000)
        self.assertEqual(runner.call_args.args[0][:2], ['/usr/bin/curl', '--disable'])
        shell_call = next(line.strip() for line in source.split("<<'ASMOND_INSTALLER_PY'", 1)[0].splitlines() if '/usr/bin/curl ' in line)
        self.assertTrue(shell_call.startswith('/usr/bin/curl --disable '))

    def test_shutdown_status_cannot_reap_while_owner_holds_the_lock(self):
        attempted, polled = threading.Event(), threading.Event()
        class Gate:
            def __init__(self):
                self.lock = threading.Lock()
            def __enter__(self):
                attempted.set()
                self.lock.acquire()
            def __exit__(self, *_args):
                self.lock.release()
        owner = asmond.PowerMetricsStream(1000, include_temperatures=False)
        owner.process_lock = Gate()
        owner.proc = types.SimpleNamespace(poll=lambda: polled.set())
        values = []
        worker = threading.Thread(target=lambda: values.append(owner.shutdown_complete))
        with owner.process_lock:
            attempted.clear()
            worker.start()
            self.assertTrue(attempted.wait(2))
            self.assertFalse(polled.is_set())
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(polled.is_set())
        self.assertEqual(values, [False])

    def test_unseen_pre_gap_capture_is_stale_and_post_boundary_capture_recovers(self):
        state = record.StreamState()
        state.accept(dict(sample(1000, 100), type='session_start', interval_s=1, groups=['cpu']), 1000, 100)
        self.assertTrue(state.poll(sample(1000, 100), 1, 1000, 100)['available'])
        late = state.poll(sample(1001, 101), 2, 1001.5, 107)
        self.assertFalse(late['available'])
        self.assertEqual(late['reason'], 'clock_gap')
        self.assertEqual(late['sample']['monotonic_s'], 101)
        self.assertTrue(state.poll(sample(1002.5, 108), 3, 1002.5, 108)['available'])
        # A newly published but old capture cannot rejuvenate without a gap.
        expired = record.StreamState()
        expired.accept(dict(sample(1000, 100), type='session_start', interval_s=1, groups=['cpu']), 1000, 100)
        self.assertFalse(expired.poll(sample(1009, 100), 1, 1009, 109)['available'])

    def test_feed_retains_unconfirmed_owner_and_recovers_on_a_confirmed_retry(self):
        helper = types.SimpleNamespace(stop=mock.Mock(), shutdown_complete=False)
        feed = record.StreamFeed(types.SimpleNamespace(), 1, False)
        feed.stream = helper
        self.assertFalse(feed.stop())
        self.assertIs(feed.failed_stream, helper)
        self.assertTrue(feed.cleanup_failed)
        helper.shutdown_complete = True
        self.assertTrue(feed.stop())
        self.assertIsNone(feed.failed_stream)
        self.assertIsNone(feed.stream)

    def test_follow_and_stream_writer_never_append_after_a_partial_text_write(self):
        class Interrupted:
            def __init__(self):
                self.data = ''
                self.calls = 0
            def write(self, text):
                self.calls += 1
                self.data += text[:8]
                raise KeyboardInterrupt
            def flush(self):
                pass
        stream = Interrupted()
        output = record.SnapshotOutput(stream)
        with self.assertRaises(KeyboardInterrupt):
            output.write({'state': 'fresh'})
        output.finish({'state': 'stopped'})
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            output.write({'state': 'ended'})
        self.assertEqual(stream.calls, 1)
        self.assertNotIn('stopped', stream.data)
        output.close()

    def test_recording_index_and_session_boundaries_are_shared_and_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / 'records-2026-12-10-000001.jsonl').touch()
            (folder / 'records-2026-12-11-000001.jsonl').touch()
            with self.assertRaisesRegex(ValueError, 'ambiguous'):
                list(record.read_records(folder))
            reader = record.LiveRecordingReader(folder)
            try:
                with self.assertRaisesRegex(ValueError, 'ambiguous'):
                    reader.files()
            finally:
                reader.close()
            (folder / 'records-2026-12-11-000001.jsonl').unlink()
            with mock.patch.object(record, 'FOLLOW_MAX_FILES', 0), self.assertRaisesRegex(ValueError, 'too many'):
                list(record.read_records(folder))
        state = record.RecordingSessionState()
        state.accept(dict(sample(1000, 100), type='session_start', interval_s=1, groups=['cpu']))
        state.accept(sample(1000, 100))
        with self.assertRaisesRegex(ValueError, 'sample count'):
            state.accept(dict(sample(1000, 100), type='session_end', samples=2))

    def test_summary_and_both_csv_passes_reject_mixed_sessions(self):
        from tests.test_asmond_follow import row, encode
        backend = types.SimpleNamespace(print_console=mock.Mock(), sys=types.SimpleNamespace(stderr=io.StringIO()))
        for records in ((row('session_start'), row(), row('session_start')),
                        (row('session_start'), row(), row('session_end', samples=2)),
                        (row('session_start'), row('session_end', samples=0), row())):
            with self.subTest(records=records), tempfile.TemporaryDirectory() as root:
                session = Path(root) / 'session'
                session.mkdir()
                (session / 'records-2026-12-11-000001.jsonl').write_bytes(b''.join(map(encode, records)))
                with self.assertRaises(ValueError):
                    record.summary_lines(record.read_records(session))
                args = types.SimpleNamespace(session=session, output_dir=Path(root) / 'csv')
                self.assertEqual(record.run_export(args, backend), 1)
                self.assertFalse(args.output_dir.exists())
        # A session becoming invalid between discovery and the second pass must
        # report failure too; it cannot publish a success after writing the CSV.
        with tempfile.TemporaryDirectory() as root:
            session = Path(root) / 'session'
            session.mkdir()
            path = session / 'records-2026-12-11-000001.jsonl'
            path.write_bytes(encode(row('session_start')) + encode(row()))
            read, calls = record.read_records, []
            def mutate_before_second_pass(*args, **kwargs):
                if calls:
                    with path.open('ab') as stream:
                        stream.write(encode(row('session_start')))
                calls.append(True)
                return read(*args, **kwargs)
            args = types.SimpleNamespace(session=session, output_dir=Path(root) / 'csv')
            with mock.patch.object(record, 'read_records', side_effect=mutate_before_second_pass):
                self.assertEqual(record.run_export(args, backend), 1)
            self.assertEqual(len(calls), 2)

    def test_collector_pty_uses_a_private_settings_owner(self):
        source = (PROJECT_ROOT / 'tools/collect-intel-mac-research.sh').read_text()
        engine = source.split('run_tui_smoke() {', 1)[1].split("<<'PY'\n", 1)[1].split('\nPY\n', 1)[0]
        tree = ast.parse(engine)
        # Execute the actual setup through Popen using inert PTY/process APIs;
        # no native collector or terminal is launched by this regression.
        setup = tree.body[:next(i for i, n in enumerate(tree.body) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute) and n.value.func.attr == 'close')]
        setup = [n for n in setup if not isinstance(n, (ast.Import, ast.ImportFrom))]
        launch = mock.Mock()
        with tempfile.TemporaryDirectory() as real:
            namespace = dict(os=types.SimpleNamespace(environ={'ASMOND_SETTINGS_DIR': real}),
                             sys=types.SimpleNamespace(argv=['fixture', 'status', '1', 'inert']),
                             pty=types.SimpleNamespace(openpty=lambda: (3, 4)),
                             fcntl=types.SimpleNamespace(ioctl=lambda *_args: None),
                             termios=types.SimpleNamespace(TIOCSWINSZ=1),
                             struct=types.SimpleNamespace(pack=lambda *_args: b''),
                             tempfile=tempfile, subprocess=types.SimpleNamespace(Popen=launch))
            exec(compile(ast.Module(body=setup, type_ignores=[]), 'collector-fixture', 'exec'), namespace)
            try:
                private = Path(launch.call_args.kwargs['env']['ASMOND_SETTINGS_DIR'])
                self.assertNotEqual(private, Path(real))
                self.assertTrue(private.is_dir())
                self.assertEqual(list(private.iterdir()), [])
                self.assertEqual(launch.call_args.kwargs['env']['TERM'], 'xterm-256color')
            finally:
                namespace['settings'].cleanup()
            self.assertFalse(private.exists())

    def test_follow_once_finishes_catchup_and_rejects_partial_data_after_end(self):
        from tests.test_asmond_follow import row, encode, args
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'records-2026-12-11-000001.jsonl'
            path.write_bytes(encode(row('session_start')) + b''.join(
                encode(row(value=value, groups={'power': {'cpu_power_mw': value, 'source': 'x' * 700000}}))
                for value in (1, 2, 3)))
            output = io.StringIO()
            backend = types.SimpleNamespace(sys=types.SimpleNamespace(stdout=output, stderr=io.StringIO()), print_console=mock.Mock())
            self.assertEqual(record.run_follow(args(root), backend), 0)
            rows = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['sample']['groups']['power']['cpu_power_mw'], 3)
            path.write_bytes(encode(row('session_start')) + encode(row('session_end')) + b'{incomplete')
            output.seek(0)
            output.truncate()
            self.assertEqual(record.run_follow(args(root), backend), 1)
            self.assertEqual(json.loads(output.getvalue())['state'], 'error')

    def test_input_integer_decode_preserves_sign_and_never_rounds_to_zero(self):
        for value in (2**64 - 700, -700):
            self.assertEqual(ports.signed_u64_number(value), -700)
            stats = ports.usb_c_stats_from_item({'ExternalConnected': True, 'PowerTelemetryData': {'SystemPowerIn': value}})
            self.assertIsNone(stats.system_power_w)
        for value in (True, 1.5, '100', 2**64, -(2**63) - 1):
            self.assertIsNone(ports.signed_u64_number(value))
        self.assertEqual(ports.usb_c_stats_from_item({'ExternalConnected': True, 'PowerTelemetryData': {'SystemPowerIn': 0}}).system_power_w, 0)

    def test_energy_units_are_explicit_and_unknown_units_are_not_guessed(self):
        for value, expected in ((2, 2), ('2 mJ', 2), ('2 J', 2000), ('2 kJ', 2_000_000), ('2 MJ', 2_000_000_000), ('2 µJ', .002), ('2 μJ', .002)):
            self.assertEqual(parsing.energy_counter_to_mw(value, 1), expected, value)
        for value in ('2 bananas', '2 W', '2 J trailing', True, float('inf'), -1):
            self.assertIsNone(parsing.energy_counter_to_mw(value, 1), value)
        self.assertEqual(parsing.energy_counter_to_mw('2 J', 2), 1000)

    def test_default_readers_report_even_caught_boundary_calls_to_the_guard(self):
        for call in (lambda: process.read_processes(include_cpu_time=True), memory.read_memory_stats, memory.read_io_snapshot,
                     lambda: memory.read_swap_stats(asmond.MemoryStats()), memory.read_disk_counters, memory.read_network_bytes):
            with self.subTest(call=call), self.assertRaisesRegex(AssertionError, 'unexpected live boundar'):
                with fixtures.guard_test_boundaries():
                    call()

    def test_only_a_rendered_io_region_enables_polling(self):
        for panel, expected in (('left', False), ('right', True), ('hidden', True)):
            geometry = layout.dashboard_layout(64, 180, 'full', True, panel, charge_panel='battery')
            self.assertEqual(layout.layout_io_visible(geometry), expected, panel)
        compact = layout.dashboard_layout(24, 80, 'compact', True, 'hidden')
        self.assertFalse(layout.layout_io_visible(compact))

    def test_record_reports_cleanup_error_for_an_unconfirmed_child(self):
        helper = types.SimpleNamespace(stop=mock.Mock(), shutdown_complete=False)
        backend = types.SimpleNamespace(
            platform=types.SimpleNamespace(system=lambda: 'Darwin', mac_ver=lambda: ('fixture', (), ''), python_version=lambda: 'fixture'),
            sys=types.SimpleNamespace(stderr=mock.Mock()), HOST_MACHINE='fixture', VERSION='fixture',
            print_console=mock.Mock(), alert_thresholds=lambda _args: (0, 0, 0), ensure_powermetrics_access=mock.Mock(),
            SudoKeeper=mock.Mock(return_value=types.SimpleNamespace(start=lambda: None, stop=lambda: True)),
        )
        feed = record.StreamFeed(backend, 1, False)
        feed.stream, feed.start = helper, mock.Mock()
        writer = mock.Mock(directory=Path('fixture-session'), total=100, limit=1048576)
        args = types.SimpleNamespace(mock=False, groups=('power',), interval=1, duration=0, max_size_mib=1, output_dir=Path('.'))
        with (mock.patch.object(record.os, 'geteuid', return_value=501),
              mock.patch.object(record.threading, 'current_thread', return_value=object()),
              mock.patch.object(record, 'DailyWriter', return_value=writer),
              mock.patch.object(record, 'StreamFeed', return_value=feed)):
            self.assertEqual(record.run_record(args, backend), 1)
        self.assertEqual(writer.write.call_args.args[0]['reason'], 'cleanup_error')
        self.assertIs(feed.failed_stream, helper)

    def test_demo_term_never_revalidates_or_signals_a_real_process(self):
        driver = fixtures.ProcessLoopFixtures()
        result = driver.run_process_loop(
            [{'key': ord('k')}, {'key': ord('k')}, {'key': ord('q')}],
            initial={'mock': True},
        )
        result['read'].assert_not_called()
        result['kill'].assert_not_called()
        self.assertTrue(all(frame['pending'] is None for frame in result['rendered']))

    def test_mock_live_doctor_is_rejected_before_credentials_or_sampling(self):
        args = types.SimpleNamespace(mock=True, live=True)
        with mock.patch.object(asmond, 'diagnostic_rows') as read, mock.patch.object(asmond, 'print_console'):
            self.assertEqual(asmond.run_doctor(args), 2)
        read.assert_not_called()

    def test_packaged_readme_keeps_shipped_targets_and_pins_omitted_assets(self):
        import runpy
        builder = runpy.run_path(str(PROJECT_ROOT / 'tools/build-release-archive.py'))
        source = '[manual](man/asmond.1#keys) [guide](docs/architecture.md#state) ![view](docs/view.png) [remote](https://example.invalid/x)'
        for version in ('1.3.1', '1.3.1-dev.20261211120000.g0123456789ab'):
            rendered = builder['package_readme'](source, version, ('man/asmond.1',))
            self.assertIn('[manual](man/asmond.1#keys)', rendered)
            self.assertIn(f'https://github.com/Fxxrz/asmond/blob/v{version}/docs/architecture.md#state', rendered)
            self.assertIn(f'https://raw.githubusercontent.com/Fxxrz/asmond/v{version}/docs/view.png', rendered)
            self.assertIn('[remote](https://example.invalid/x)', rendered)


class FollowPipeRegressionTests(fixtures.IsolatedTestCase):
    child_code = '''import sys
from tests import asmond_test_support as fixtures
with fixtures.guard_test_boundaries(), fixtures.forbid_live_readers():
    result = fixtures.asmond.main(sys.argv[1:])
raise SystemExit(result)
'''

    @contextlib.contextmanager
    def follower(self, *, large=False):
        from tests.test_asmond_follow import row, encode
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'records-2026-12-11-000001.jsonl'
            path.write_bytes(encode(row('session_start')) + encode(row(groups={'memory': {'source': 'x' * (1000000 if large else 1)}})))
            child = subprocess.Popen([sys.executable, '-B', '-c', self.child_code, 'follow', root],
                                     cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                yield child
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                child.stdout.close()
                child.stderr.close()

    @fixtures.local_process_test
    def test_follow_interrupts_a_real_full_pipe_without_splicing(self):
        for sig, expected in ((signal.SIGTERM, 0), (signal.SIGINT, 130)):
            with self.subTest(signal=sig), self.follower(large=True) as child:
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                time.sleep(.1)  # Let the large frame fill the pipe without a consumer.
                child.send_signal(sig)
                self.assertEqual(child.wait(timeout=5), expected)
                raw, error = child.stdout.read(), child.stderr.read()
                self.assertEqual(error, b'')
                self.assertTrue(raw.startswith(b'{'))
                self.assertFalse(raw.endswith(b'\n'))
                self.assertNotIn(b'reader_stopped', raw)
                for complete in raw.split(b'\n')[:-1]:
                    json.loads(complete)

    @fixtures.local_process_test
    def test_follow_closed_consumer_exits_cleanly(self):
        with self.follower() as child:
            child.stdout.close()
            self.assertEqual(child.wait(timeout=5), 0)
            self.assertEqual(child.stderr.read(), b'')
