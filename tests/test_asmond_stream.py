"""Direct streaming contracts, denied native boundaries and real local pipes."""

from tests.asmond_test_support import PROJECT_ROOT
import argparse
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
from unittest import mock

from tests import asmond_test_support as fixtures
from tests.test_asmond_follow import row
from asmond_app import asmond_cli as asmond
from asmond_app import asmond_record as recording
from asmond_app.asmond_system import DeferredReader


def options(**values):
    # Allow one full sampling interval for worker startup on slower hosts.
    return argparse.Namespace(mock=True, groups=("cpu", "memory"), interval=1.0, duration=1.0,
                              capabilities=False, format=recording.STREAM_FORMAT, **values)


class DirectStreamTests(fixtures.IsolatedTestCase):
    def invoke(self, args):
        with tempfile.TemporaryFile('w+b') as output, contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()) as errors:
            code = recording.run_stream(args, asmond)
            output.seek(0)
            rows = [json.loads(line) for line in output.read().splitlines()]
        return code, rows, errors.getvalue()

    def test_stream_and_capabilities_ignore_settings_and_handle_closed_stdout(self):
        for command in (["stream", "--capabilities"], ["stream", "--mock", "--duration", "0.01"]):
            with (self.subTest(command=command), mock.patch.object(asmond, "load_settings") as settings,
                  contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err):
                self.assertEqual(asmond.main(command), 0)
                settings.assert_not_called()
                self.assertEqual(err.getvalue(), "")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            with mock.patch.object(output, "write", side_effect=BrokenPipeError):
                self.assertEqual(asmond.main(["stream", "--capabilities"]), 0)

    def test_capture_error_during_final_join_is_not_a_completed_run(self):
        pump = mock.Mock()
        pump.snapshot.return_value = (None, 0, False, None)
        def stop():
            pump.snapshot.return_value = (None, 0, True, "RuntimeError")
            return []
        pump.stop.side_effect = stop
        with mock.patch.object(recording, "CapturePump", return_value=pump):
            code, rows, error = self.invoke(options())
        self.assertEqual(code, 1)
        self.assertEqual((rows[-1]["state"], rows[-1]["reason"]), ("error", "stream_failed"))
        self.assertIsNone(rows[-1]["sample"])
        self.assertIn("failed", error)

    def test_capabilities_no_capture_authorization_or_settings_write(self):
        with contextlib.redirect_stdout(io.StringIO()) as output, fixtures.forbid_live_readers(), mock.patch.object(asmond, 'load_settings', return_value={}), mock.patch.object(recording, 'CapturePump') as capture, mock.patch.object(recording, 'DailyWriter') as writer, mock.patch.object(asmond, 'save_settings') as save:
            self.assertEqual(asmond.main(['stream', '--capabilities']), 0)
        capability = json.loads(output.getvalue())
        self.assertEqual(capability['type'], 'asmond_stream_capabilities')
        self.assertEqual(capability['formats'], ['recording_snapshot-v1'])
        self.assertEqual(capability['default_groups'], ['cpu', 'memory'])
        self.assertFalse(capability['file_output'])
        self.assertFalse(capability['sigkill_cleanup_guaranteed'])
        capture.assert_not_called()
        writer.assert_not_called()
        save.assert_not_called()

    def test_shared_contract_fixtures_are_bounded_and_preserve_unavailability(self):
        folder = PROJECT_ROOT / 'tests/fixtures/stream-v1'
        self.assertEqual(len(list(folder.glob('*.jsonl'))), 8)
        for path in folder.glob('*.jsonl'):
            raw = path.read_bytes()
            self.assertTrue(raw.endswith(b'\n'))
            self.assertLessEqual(len(raw), recording.MAX_STREAM_LINE)
            value = json.loads(raw)
            self.assertEqual(value['available'], value['state'] == 'fresh')
            self.assertIs(value['mock'], True)
            if value['sample'] is not None:
                recording.validate_record(value['sample'])
            if value['state'] == 'error':
                self.assertIsNone(value['sample'])
        healthy = json.loads((folder/'healthy.jsonl').read_text())
        self.assertEqual(healthy['sample']['groups']['cpu']['host_usage_pct'], 0)
        partial = json.loads((folder/'partial.jsonl').read_text())
        self.assertTrue(partial['available'])
        self.assertIsNone(partial['sample']['groups']['memory']['pressure_pct'])

    def test_parser_defaults_and_format_bounds(self):
        with mock.patch.object(asmond, 'load_settings', return_value={}):
            parser = asmond.build_parser()
            args = parser.parse_args(['stream'])
            self.assertEqual((args.groups, args.interval), (('cpu', 'memory'), 2))
            for params in (['--groups', 'unknown'], ['--format', 'raw'], ['--interval', '0'], ['--duration', 'nan']):
                with self.subTest(params=params), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    parser.parse_args(['stream', *params])

    def test_mock_direct_contract_and_no_recording_writer(self):
        with mock.patch.object(recording, 'DailyWriter') as files, fixtures.forbid_live_readers():
            code, rows, errors = self.invoke(options())
        self.assertEqual((code, errors), (0, ''))
        self.assertTrue(rows)
        self.assertEqual(rows[-1]['state'], 'ended')
        self.assertEqual(rows[-1]['reason'], 'completed')
        self.assertFalse(rows[-1]['available'])
        samples = [v for v in rows if v['sample'] is not None]
        self.assertTrue(samples)
        for value in rows:
            self.assertIs(value['mock'], True)
            self.assertEqual((value['schema'], value['recording_schema'], value['type']), (1, 1, 'recording_snapshot'))
        for value in samples:
            self.assertEqual(set(value['sample']['groups']), {'cpu', 'memory'})
            self.assertEqual(value['sample']['type'], 'sample')
        files.assert_not_called()

    def test_power_never_prompts_when_authorization_missing(self):
        args = options()
        args.mock, args.groups = False, ('power',)
        with mock.patch.object(recording.os, 'geteuid', return_value=1000), mock.patch.object(asmond.platform, 'system', return_value='Darwin'), mock.patch.object(asmond, 'refresh_sudo_credentials', return_value=(False, 'private authentication detail')) as auth, mock.patch.object(asmond, 'ensure_powermetrics_access') as prompt:
            code, rows, errors = self.invoke(args)
        self.assertEqual(code, 2)
        self.assertEqual(rows[-1]['state'], 'error')
        self.assertIs(rows[-1]['mock'], False)
        self.assertIsNone(rows[-1]['sample'])
        self.assertEqual(rows[-1]['reason'], 'power_authorization_required')
        self.assertNotIn('private authentication', errors)
        auth.assert_called_once_with(prompt=False)
        prompt.assert_not_called()

    def test_authorized_power_uses_only_owned_noninteractive_helpers(self):
        args = options()
        args.mock, args.groups = False, ('power',)
        keeper = mock.Mock()
        keeper.stop.return_value = True
        feed = types.SimpleNamespace(lock=threading.Lock(), stream=None, failed_stream=None,
                                     cleanup_failed=False, thread=types.SimpleNamespace(is_alive=lambda: False),
                                     start=mock.Mock(), stop=mock.Mock(return_value=None),
                                     snapshot=lambda: (asmond.MetricSample(cpu_power_mw=1000), {'status':'ok'}))
        with mock.patch.object(recording.os, 'geteuid', return_value=1000), mock.patch.object(asmond.platform, 'system', return_value='Darwin'), mock.patch.object(asmond, 'refresh_sudo_credentials', return_value=(True,'')) as auth, mock.patch.object(asmond, 'ensure_powermetrics_access') as prompt, mock.patch.object(asmond, 'SudoKeeper', return_value=keeper), mock.patch.object(recording, 'StreamFeed', return_value=feed) as factory:
            code, rows, errors = self.invoke(args)
        self.assertEqual((code,errors), (0,''))
        self.assertTrue(any(value['state']=='fresh' for value in rows))
        self.assertTrue(all(value['mock'] is False for value in rows))
        auth.assert_called_once_with(prompt=False)
        prompt.assert_not_called()
        keeper.start.assert_called_once()
        keeper.stop.assert_called_once()
        feed.start.assert_called_once()
        feed.stop.assert_called_once()
        self.assertFalse(factory.call_args.kwargs['include_temperatures'])

    def test_native_root_and_wrong_platform_refused_before_capture(self):
        args = options()
        args.mock = False
        for uid, platform in ((0, 'Darwin'), (1000, 'Linux')):
            with self.subTest(uid=uid), mock.patch.object(recording.os, 'geteuid', return_value=uid), mock.patch.object(asmond.platform, 'system', return_value=platform), mock.patch.object(recording.CapturePump, 'start') as start:
                code, rows, _ = self.invoke(args)
                self.assertEqual(code, 2)
                self.assertEqual(rows[-1]['reason'], 'normal_macos_user_required')
                start.assert_not_called()

    def test_capture_construction_failure_is_reported_not_lost_in_worker(self):
        for failure in (ValueError('private fixture detail'), SystemExit('private fixture detail'), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__), mock.patch.object(recording, 'Capture', side_effect=failure):
                code, rows, errors = self.invoke(options())
            self.assertEqual(code, 1)
            self.assertEqual(rows[-1]['state'], 'error')
            self.assertIsNone(rows[-1]['sample'])
            self.assertNotIn('private fixture', errors)

    def test_cached_old_observation_is_never_retimestamped(self):
        original = row()
        with mock.patch.object(recording.Capture, 'read', return_value=original):
            code, rows, _ = self.invoke(options())
        self.assertEqual(code, 0)
        observed = [value for value in rows if value['sample'] is not None]
        self.assertTrue(observed)
        self.assertTrue(all(not value['available'] for value in observed))
        self.assertTrue(all(value['sample']['timestamp'] == original['timestamp'] for value in observed))

    def test_idle_producer_staleness_is_emitted_without_a_new_sample(self):
        from tests.test_asmond_follow import WALL
        args = options()
        args.duration = 3
        clock = [100.0]
        pump = mock.Mock()
        pump.snapshot.return_value = (row(monotonic_s=100), 1, False, None)
        pump.stop.return_value = []
        def wait(_delay):
            clock[0] += 1
        pump.changed.wait.side_effect = wait
        with mock.patch.object(recording, 'CapturePump', return_value=pump), mock.patch.object(recording.time, 'time', return_value=WALL), mock.patch.object(recording.time, 'monotonic', side_effect=lambda: clock[0]), mock.patch.object(recording, 'recording_gap_limit_s', return_value=0.5):
            code, rows, _ = self.invoke(args)
        self.assertEqual(code, 0)
        self.assertIn('fresh', [value['state'] for value in rows])
        self.assertIn('stale', [value['state'] for value in rows])
        stale = next(value for value in rows if value['state'] == 'stale')
        self.assertFalse(stale['available'])
        self.assertGreater(stale['sample_age_s'], stale['stale_after_s'])

    def test_cleanup_exception_is_an_explicit_failure_without_traceback(self):
        stop = recording.CapturePump.stop
        def failed(pump):
            stop(pump)
            raise RuntimeError('private cleanup detail')
        with mock.patch.object(recording.CapturePump, 'stop', failed):
            code, rows, errors = self.invoke(options())
        self.assertEqual(code, 1)
        self.assertEqual(rows[-1]['reason'], 'cleanup_incomplete')
        self.assertIsNone(rows[-1]['sample'])
        self.assertNotIn('private cleanup detail', errors)
        self.assertNotIn('Traceback', errors)

    def test_clock_gap_invalidates_cached_revision_until_a_new_observation(self):
        from tests.test_asmond_follow import WALL
        for wall_delta, mono_delta in ((300, 0.1), (-300, 0.1), (10, 10)):
            with self.subTest(wall_delta=wall_delta):
                state = recording.StreamState()
                state.accept(row('session_start'), WALL, 100)
                self.assertEqual(state.poll(row(monotonic_s=100), 1, WALL, 100)['state'], 'fresh')
                gap = state.poll(row(), 1, WALL+wall_delta, 100+mono_delta)
                self.assertEqual(gap['state'], 'stale')
                self.assertEqual(gap['reason'], 'clock_gap')
                self.assertFalse(gap['available'])
                self.assertIsNone(gap['sample_age_s'])
                self.assertIsNone(state.snapshot(100+mono_delta, state='stopped')['sample_age_s'])
                next_record = row(stamp='2026-12-07T10:05:00Z', monotonic_s=101+mono_delta)
                self.assertTrue(state.poll(next_record, 2, WALL+300, 101+mono_delta)['available'])

    def test_clock_gap_does_not_invalidate_a_newly_arrived_post_gap_sample(self):
        from tests.test_asmond_follow import WALL
        state = recording.StreamState()
        state.accept(row('session_start'), WALL, 100)
        state.poll(row(monotonic_s=100), 1, WALL, 100)
        next_record = row(stamp='2026-12-07T10:05:00Z', monotonic_s=100.1)
        fresh = state.poll(next_record, 2, WALL+300, 100.1)
        self.assertTrue(fresh['available'])
        self.assertEqual(fresh['sample']['timestamp'], next_record['timestamp'])

    def test_failed_or_unstarted_worker_remains_owned(self):
        for actual_start in (False, True):
            pump = recording.CapturePump(asmond, options(), None)
            start = threading.Thread.start
            def interrupted(thread):
                if actual_start:
                    start(thread)
                raise KeyboardInterrupt
            with self.subTest(started=actual_start), mock.patch.object(threading.Thread, 'start', interrupted), self.assertRaises(KeyboardInterrupt):
                pump.start()
            self.assertIsNotNone(pump.thread)
            self.assertEqual(pump.stop(), [])
            self.assertFalse(pump.thread.is_alive())

    def test_latest_slot_coalesces_without_growing_a_queue(self):
        args = options()
        args.interval, args.duration = 0.001, None
        pump = recording.CapturePump(asmond, args, None)
        count = [0]
        def read():
            count[0] += 1
            return row(value=count[0])
        with mock.patch.object(recording.Capture, 'read', side_effect=read):
            pump.start()
            deadline = time.monotonic() + 1
            while pump.snapshot()[1] < 15 and time.monotonic() < deadline:
                time.sleep(0.001)
            pump.stop()
        record, revision, finished, error = pump.snapshot()
        self.assertGreaterEqual(revision, 15)
        self.assertEqual(record['groups']['power']['cpu_power_mw'], revision)
        self.assertTrue(finished)
        self.assertIsNone(error)

    def test_negative_helper_stop_result_is_not_success(self):
        pump = recording.CapturePump(asmond, options(), None)
        pump.keeper = mock.Mock()
        pump.keeper.stop.return_value = False
        self.assertIn('helper_cleanup_failed', pump.stop())

    def test_strict_power_feed_does_not_restart_over_unreaped_helper(self):
        class Helper:
            shutdown_complete = False
            def samples(self):
                return iter(())
            def stop(self):
                pass
        helper = Helper()
        backend = types.SimpleNamespace(PowerMetricsStream=mock.Mock(return_value=helper))
        feed = recording.StreamFeed(backend, 0.01, False)
        feed.start()
        feed.thread.join(timeout=1)
        self.assertTrue(feed.cleanup_failed)
        self.assertIs(feed.failed_stream, helper)
        self.assertTrue(feed.stop_event.is_set())
        backend.PowerMetricsStream.assert_called_once()
        feed.stop()


class SnapshotOutputTests(fixtures.IsolatedTestCase):
    @contextlib.contextmanager
    def pipe(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, 'wb', buffering=0) as stream:
            output = recording.SnapshotOutput(stream)
            try:
                yield read_fd, stream, output
            finally:
                output.close()
                os.close(read_fd)

    def test_full_frame_fd_flags_and_private_fd_cleanup(self):
        with self.pipe() as (read_fd, stream, output):
            self.assertFalse(os.get_blocking(stream.fileno()))
            output.write({'value': 'Büro · 机房', 'zero': 0})
            value = json.loads(os.read(read_fd, 65536))
            self.assertEqual(value['zero'], 0)
            self.assertEqual(value['value'], 'Büro · 机房')
            self.assertFalse(output.partial)
        # A separate close restores the original description before the caller closes it.
        with tempfile.TemporaryFile() as stream:
            output = recording.SnapshotOutput(stream)
            fd = output.fd
            output.close()
            self.assertTrue(os.get_blocking(stream.fileno()))
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_blocked_partial_row_is_never_followed_by_a_terminal_object(self):
        with self.pipe() as (read_fd, _stream, output):
            write = os.write
            clock = mock.Mock(return_value=0.0)
            def write_until_blocked(fd, data):
                try:
                    return write(fd, data)
                except BlockingIOError:
                    # Expire only after the actual pipe fills, independently
                    # of serialization speed and competing CI workloads.
                    clock.return_value = 2.0
                    raise
            with mock.patch.object(recording.time, 'monotonic', clock), mock.patch.object(recording.os, 'write', side_effect=write_until_blocked), self.assertRaises(recording.StreamDeadline):
                output.write({'large': 'x' * 1000000}, deadline=1.0)
            self.assertEqual(clock.return_value, 2.0)
            self.assertTrue(output.partial)
            output.finish({'type': 'terminal-must-not-be-spliced'})
            os.set_blocking(read_fd, False)
            raw = b''
            while True:
                try:
                    raw += os.read(read_fd, 65536)
                except BlockingIOError:
                    break
            self.assertTrue(raw.startswith(b'{"large":"'))
            self.assertNotIn(b'terminal-must-not-be-spliced', raw)
            self.assertNotIn(b'\n', raw)

    def test_signal_after_syscall_before_count_is_conservatively_partial(self):
        with self.pipe() as (read_fd, _stream, output):
            write = os.write
            def interrupted(fd, data):
                write(fd, data[:5])
                raise KeyboardInterrupt
            with mock.patch.object(recording.os, 'write', side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
                output.write({'value': 1})
            self.assertTrue(output.partial)
            output.finish({'bad': 'terminal'})
            self.assertEqual(os.read(read_fd, 100), b'{"val')

    def test_limits_and_initialization_descriptor_cleanup(self):
        with tempfile.TemporaryFile() as stream:
            with mock.patch.object(recording.os, 'get_blocking', side_effect=OSError('fixture')), mock.patch.object(recording.os, 'close', wraps=os.close) as close:
                with self.assertRaises(OSError):
                    recording.SnapshotOutput(stream)
                self.assertEqual(close.call_count, 1)
        with self.pipe() as (_fd, _stream, output), mock.patch.object(recording, 'MAX_STREAM_LINE', 1):
            with self.assertRaisesRegex(ValueError, 'row limit'):
                output.write({'value': 1})
            self.assertFalse(output.partial)

    def test_closed_pipe_marks_terminal_output_unwritable(self):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        with os.fdopen(write_fd, 'wb') as stream:
            output = recording.SnapshotOutput(stream)
            try:
                with self.assertRaises(BrokenPipeError):
                    output.write({'value': 1})
                self.assertTrue(output.closed_pipe)
                output.finish({'state': 'stopped'})
            finally:
                output.close()


class DeferredNativeReaderTests(fixtures.IsolatedTestCase):
    def test_initialization_is_deferred_and_shared_across_threads(self):
        reader = DeferredReader(mock.Mock(return_value=types.SimpleNamespace(read=lambda: 42)))
        reader._factory.assert_not_called()
        values = []
        threads = [threading.Thread(target=lambda: values.append(reader.read())) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=1)
        self.assertEqual(values, [42] * 8)
        reader._factory.assert_called_once_with()

    def test_power_without_temperatures_leaves_auxiliary_readers_unopened(self):
        with mock.patch.object(asmond, 'AuxiliaryTemperatureCache') as cache, mock.patch.object(asmond.SMC_TEMPS, 'get', side_effect=AssertionError('unexpected sensor initialization')):
            stream = asmond.PowerMetricsStream(1000, include_temperatures=False)
        self.assertIsNone(stream.temperature_cache)
        cache.assert_not_called()

    def test_noninteractive_sudo_does_not_inherit_the_input_stream(self):
        with mock.patch.object(asmond, 'powermetrics_needs_sudo', return_value=True), mock.patch.object(asmond.os, 'access', return_value=True), mock.patch.object(asmond.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'', b'')) as run:
            self.assertEqual(asmond.refresh_sudo_credentials(prompt=False), (True, ''))
        self.assertIn('-n', run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)

    @fixtures.local_process_test
    def test_cold_capabilities_does_not_open_native_sensor_clients(self):
        code = '''import ctypes, ctypes.util, subprocess, sys
from unittest import mock
blocked=[]
def deny(*args, **kwargs):
    blocked.append('native client or child')
    raise OSError('fixture')
with mock.patch.object(ctypes, 'CDLL', side_effect=deny), mock.patch.object(subprocess, 'Popen', side_effect=deny), mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([],1,b'',b'')):
    from asmond_app import asmond_cli as asmond
    assert asmond.HID_TEMPS._instance is None
    assert asmond.SMC_TEMPS._instance is None
    assert asmond.main(['stream','--capabilities']) == 0
    assert not blocked, blocked
'''
        result = subprocess.run([sys.executable, '-B', '-c', code], cwd=PROJECT_ROOT,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['type'], 'asmond_stream_capabilities')


class StreamProcessTests(fixtures.IsolatedTestCase):
    child_code = '''import sys
from unittest import mock
from tests import asmond_test_support as fixtures
from asmond_app import asmond_record as recording
from tests.test_asmond_follow import row
import time
mode=sys.argv[1]
count=0
def large():
    global count
    count+=1
    value=row(groups={'memory': {'source': 'x'*(1000000 if mode=='block-first' or count>1 else 1)}}, sources={'memory': {'status':'ok'}})
    value['timestamp']=recording.timestamp()
    value['monotonic_s']=time.monotonic()
    return value
with fixtures.guard_test_boundaries(), fixtures.forbid_live_readers():
    if mode=='normal':
        code=fixtures.asmond.main(sys.argv[2:])
    else:
        with mock.patch.object(recording.Capture,'read',side_effect=large):
            code=fixtures.asmond.main(sys.argv[2:])
raise SystemExit(code)
'''

    def launch(self, mode, *args):
        return subprocess.Popen([sys.executable, '-B', '-c', self.child_code, mode, 'stream', '--mock', '--interval', '1', *args],
                                cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    @fixtures.local_process_test
    def test_real_finite_stream_flushes_and_ends(self):
        # Capture setup and scheduling consume duration too. Allow three
        # intervals instead of requiring a second sample within 200 ms slack.
        child = self.launch('normal', '--duration', '3.2')
        stdout, stderr = child.communicate(timeout=10)
        self.assertEqual((child.returncode, stderr), (0, b''))
        rows = [json.loads(line) for line in stdout.splitlines()]
        self.assertGreaterEqual(len([v for v in rows if v['state']=='fresh']), 2)
        observed = [v['sample']['monotonic_s'] for v in rows if v['state']=='fresh']
        self.assertEqual(observed, sorted(set(observed)))
        self.assertEqual(rows[-1]['state'], 'ended')
        self.assertTrue(stdout.endswith(b'\n'))

    @fixtures.local_process_test
    def test_finite_duration_ends_even_when_consumer_never_reads(self):
        child = self.launch('block-first', '--duration', '0.2')
        try:
            self.assertEqual(child.wait(timeout=4), 0)
            raw, error = child.stdout.read(), child.stderr.read()
            self.assertEqual(error, b'')
            self.assertGreater(len(raw), 0)
            self.assertFalse(raw.endswith(b'\n'))
            self.assertNotIn(b'"reason":"completed"', raw)
        finally:
            child.stdout.close()
            child.stderr.close()

    @fixtures.local_process_test
    def test_sigterm_and_sigint_cancel_blocked_writer_without_splicing(self):
        for sig, expected in ((signal.SIGTERM, 0), (signal.SIGINT, 130)):
            with self.subTest(signal=sig):
                child = self.launch('block-second')
                try:
                    # First observation is small. A second fills the pipe.
                    first = json.loads(child.stdout.readline())
                    self.assertIn(first['state'], {'waiting','fresh'})
                    time.sleep(1.3)
                    child.send_signal(sig)
                    self.assertEqual(child.wait(timeout=5), expected)
                    raw, error = child.stdout.read(), child.stderr.read()
                    self.assertEqual(error, b'')
                    complete = raw.split(b'\n')
                    for line in complete[:-1]:
                        json.loads(line)
                    if complete[-1]:
                        self.assertNotIn(b'"reason":"signal"', complete[-1])
                finally:
                    child.stdout.close()
                    child.stderr.close()

    @fixtures.local_process_test
    def test_real_closed_consumer_exits_without_late_flush_error(self):
        child = self.launch('normal')
        first = json.loads(child.stdout.readline())
        self.assertIn(first['state'], {'waiting','fresh'})
        child.stdout.close()
        self.assertEqual(child.wait(timeout=5), 0)
        self.assertEqual(child.stderr.read(), b'')
        child.stderr.close()
