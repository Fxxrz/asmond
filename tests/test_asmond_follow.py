"""Local JSONL following with deterministic files/clocks and denied native readers."""

import argparse
import contextlib
from datetime import datetime
import io
import json
import os
from pathlib import Path
import signal
import tempfile
from unittest import mock

from tests import asmond_test_support as fixtures
from asmond_app import asmond_cli as asmond
from asmond_app import asmond_record as recording
STAMP = "2026-12-07T10:00:00Z"
WALL = datetime.fromisoformat(STAMP.replace("Z", "+00:00")).timestamp()


def row(kind="sample", *, stamp=STAMP, value=0, **extra):
    fields = dict(schema=1, type=kind, timestamp=stamp, monotonic_s=10.0)
    if kind == "sample":
        fields.update(groups={"power": {"cpu_power_mw": value}}, sources={"power": {"status": "ok"}})
    elif kind == "session_start":
        fields.update(version="1.3.1", groups=["power"], interval_s=1, max_jsonl_bytes=1024**2)
    elif kind == "session_end":
        fields.update(reason="completed")
    else:
        fields.update(event="source.power", state="ok")
    return dict(fields, **extra)


def encode(record):
    return (json.dumps(record, ensure_ascii=False) + "\n").encode()


def write(path, *records):
    with path.open("ab") as stream:
        for record in records:
            stream.write(encode(record))


def args(session):
    return argparse.Namespace(session=Path(session), once=True, poll_interval=0.1, stale_after=None)


class FollowStateTests(fixtures.IsolatedTestCase):
    def test_states_preserve_zero_source_status_and_last_known_sample(self):
        state = recording.FollowState()
        self.assertEqual(state.snapshot(1)["state"], "waiting")
        state.accept(row("session_start"), WALL, 10)
        self.assertEqual(state.stale_after, 5)
        sample = row(sources={"power": {"status": "stale", "age_s": 30}})
        state.accept(sample, WALL + 2, 10)
        fresh = state.snapshot(11)
        self.assertTrue(fresh["available"])
        self.assertEqual(fresh["sample_age_s"], 3)
        self.assertEqual(fresh["sample"]["groups"]["power"]["cpu_power_mw"], 0)
        self.assertEqual(fresh["sample"]["sources"]["power"]["status"], "stale")
        self.assertFalse(state.snapshot(14)["available"])
        state.accept(row(value=25), WALL, 15)
        self.assertTrue(state.snapshot(15)["available"])
        state.accept(row("session_end", reason="size_limit"), WALL, 15)
        ended = state.snapshot(15)
        self.assertEqual((ended["state"], ended["reason"], ended["available"]), ("ended", "size_limit", False))
        self.assertEqual(ended["sample"]["groups"]["power"]["cpu_power_mw"], 25)
        with self.assertRaisesRegex(ValueError, "after session end"):
            state.accept(row(), WALL, 16)

    def test_future_clock_never_becomes_fresh_without_another_sample(self):
        state = recording.FollowState(20)
        state.accept(row(), WALL - 1, 100)
        self.assertEqual(state.snapshot(120)["reason"], "sample_clock_ahead")
        self.assertIsNone(state.snapshot(120)["sample_age_s"])
        state.accept(row(), WALL, 130)
        self.assertTrue(state.snapshot(130)["available"])
        self.assertEqual(state.snapshot(151)["state"], "stale")
        self.assertEqual(state.snapshot(151)["sample_age_s"], 21)

    def test_file_readers_agree_on_header_and_end_invariants(self):
        for records in (
            [row("session_start", mock="yes"), row()],
            [row("session_start"), row(), row("session_end", samples=7)],
            [row("event"), row("session_start")],
        ):
            for state in (recording.RecordingSessionState(), recording.FollowState()):
                with self.subTest(records=records, state=type(state)), self.assertRaises(ValueError):
                    for record in records:
                        if isinstance(state, recording.FollowState):
                            state.accept(record, WALL, 10)
                        else:
                            state.accept(record)

    def test_reader_rejects_impossible_host_values_and_oversized_sensors(self):
        for groups in ({"cpu": {"host_usage_pct": 175}}, {"memory": {"pressure_pct": -1}},
                       {"cpu": {"cores": {f"C{i}": {} for i in range(257)}}},
                       {"temperatures": {"fan_rpms": {f"F{i:X}Ac": 0 for i in range(17)}}}):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                recording.validate_record(row(groups=groups))

    def test_header_bounds_duplicates_and_repeated_headers_fail_clearly(self):
        for interval, groups in ((0, ["power"]), (3601, ["power"]), (1, ["power", "power"])):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                recording.FollowState().accept(row("session_start", interval_s=interval, groups=groups), WALL, 1)
        for preceding in (row("session_start"), row()):
            state = recording.FollowState()
            state.accept(preceding, WALL, 1)
            with self.assertRaisesRegex(ValueError, "header"):
                state.accept(row("session_start"), WALL, 2)
        state = recording.FollowState(15)
        state.accept(row("session_start", interval_s=3600), WALL, 1)
        self.assertEqual(state.stale_after, 15)
        state.accept(row("event"), WALL, 2)
        self.assertEqual(state.snapshot(2)["state"], "waiting")


class LiveRecordingReaderTests(fixtures.IsolatedTestCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path = self.folder / "records-2026-12-07-000001.jsonl"

    def reader(self):
        reader = recording.LiveRecordingReader(self.folder)
        self.addCleanup(reader.close)
        return reader

    def test_complete_lines_only_with_utf8_split_between_appends(self):
        first = row("session_start")
        raw = encode(row(groups={"power": {"source": "Büro · 机房", "cpu_power_mw": 0}}))
        split = raw.index("机".encode()) + 1
        self.path.write_bytes(encode(first) + raw[:split])
        reader = self.reader()
        self.assertEqual(list(reader.read_available()), [first])
        self.assertTrue(reader.caught_up)
        self.assertEqual(list(reader.read_available()), [])
        with self.path.open("ab") as stream:
            stream.write(raw[split:])
        self.assertEqual(list(reader.read_available())[0]["groups"]["power"]["source"], "Büro · 机房")
        self.assertEqual(reader.pending, b"")

    def test_rotation_follows_sequence_even_after_clock_rollback(self):
        write(self.folder / "records-2026-12-08-000001.jsonl", row(value=1))
        reader = self.reader()
        self.assertEqual(list(reader.read_available())[0]["groups"]["power"]["cpu_power_mw"], 1)
        write(self.folder / "records-2026-12-07-000002.jsonl", row(value=2), row(value=3))
        self.assertEqual([v["groups"]["power"]["cpu_power_mw"] for v in reader.read_available()], [2, 3])
        self.assertEqual(list(reader.read_available()), [])
        self.assertEqual(reader.sequence, 2)

    def test_incomplete_rotated_file_is_not_silently_discarded(self):
        self.path.write_bytes(encode(row()) + b'{"schema":')
        reader = self.reader()
        list(reader.read_available())
        write(self.folder / "records-2026-12-08-000002.jsonl", row())
        with self.assertRaisesRegex(ValueError, "before file rotation"):
            list(reader.read_available())

    def test_current_file_truncation_or_replacement_fails_closed(self):
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                write(self.path, row())
                reader = self.reader()
                list(reader.read_available())
                if replacement:
                    other = self.folder / "replacement"
                    other.write_bytes(encode(row(value=2)))
                    other.replace(self.path)
                else:
                    self.path.write_bytes(b"")
                with self.assertRaises(recording.RecordingChanged):
                    list(reader.read_available())
                reader.close()

    def test_replaced_directory_and_symlinked_directory_fail_closed(self):
        linked = self.folder / "linked"
        linked.symlink_to(self.folder, target_is_directory=True)
        with self.assertRaises(OSError):
            recording.LiveRecordingReader(linked)
        reader = self.reader()
        with mock.patch.object(recording.os, "stat", return_value=argparse.Namespace(st_dev=-1, st_ino=-1)):
            with self.assertRaises(recording.RecordingChanged):
                list(reader.read_available())

    def test_symlink_and_fifo_inputs_are_never_read_as_records(self):
        target = self.folder / "target"
        target.write_bytes(encode(row()))
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            list(self.reader().read_available())
        self.path.unlink()
        os.mkfifo(self.path)
        with self.assertRaisesRegex(ValueError, "regular file"):
            list(self.reader().read_available())

    def test_ambiguous_sequence_and_file_count_are_bounded(self):
        write(self.path, row())
        write(self.folder / "records-2026-12-08-000001.jsonl", row())
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            list(self.reader().read_available())
        with mock.patch.object(recording, "FOLLOW_MAX_FILES", 0), self.assertRaisesRegex(ValueError, "too many"):
            list(self.reader().read_available())

    def test_large_history_is_parsed_in_bounded_batches_without_replay(self):
        write(self.path, *(row(value=i) for i in range(40)))
        reader = self.reader()
        records = []
        with mock.patch.object(recording, "FOLLOW_BATCH_BYTES", 70):
            for _ in range(1000):
                records.extend(reader.read_available())
                if reader.caught_up:
                    break
            else:
                self.fail("reader did not catch up")
        self.assertEqual([v["groups"]["power"]["cpu_power_mw"] for v in records], list(range(40)))
        self.assertEqual(list(reader.read_available()), [])

    def test_empty_directory_waits_then_accepts_a_new_file(self):
        reader = self.reader()
        self.assertEqual(list(reader.read_available()), [])
        self.assertTrue(reader.caught_up)
        write(self.path, row())
        self.assertEqual(list(reader.read_available()), [row()])

    def test_invalid_complete_and_oversized_pending_rows_fail(self):
        for raw in (b'{"schema":2,"type":"sample"}\n', b'{"schema":1,"schema":1}\n', b'NaN\n', b'\n', b'\xef\xbb\xbf' + encode(row()), encode(row()).decode().encode('utf-16')):
            self.path.write_bytes(raw)
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                list(self.reader().read_available())
        self.path.write_bytes(b"x" * 80)
        with mock.patch.object(recording, "MAX_LINE", 80), self.assertRaisesRegex(ValueError, "oversized"):
            list(self.reader().read_available())

    def test_failed_initialization_closes_owned_descriptors(self):
        with mock.patch.object(recording.os, "fstat", side_effect=OSError("fixture")), mock.patch.object(recording.os, "close", wraps=os.close) as close:
            with self.assertRaises(OSError):
                recording.LiveRecordingReader(self.folder)
            self.assertEqual(close.call_count, 1)
        reader = self.reader()
        write(self.path, row())
        with mock.patch.object(recording.os, "fstat", side_effect=OSError("fixture")), mock.patch.object(recording.os, "close", wraps=os.close) as close:
            with self.assertRaises(OSError):
                reader.open_file(1, self.path.name)
            self.assertEqual(close.call_count, 1)


class FollowCommandTests(fixtures.IsolatedTestCase):
    def invoke(self, options):
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors, mock.patch.object(recording.time, "time", return_value=WALL), mock.patch.object(recording.time, "monotonic", return_value=10):
            code = recording.run_follow(options, asmond)
        return code, [json.loads(line) for line in output.getvalue().splitlines()], errors.getvalue()

    def test_once_returns_latest_sample_only_and_preserves_input(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "records-2026-12-07-000001.jsonl"
            write(path, row("session_start"), *(row(value=i) for i in range(20)))
            before = path.read_bytes()
            code, output, error = self.invoke(args(root))
            self.assertEqual((code, len(output), error), (0, 1, ""))
            self.assertEqual(output[0]["sample"]["groups"]["power"]["cpu_power_mw"], 19)
            self.assertEqual(output[0]["state"], "fresh")
            self.assertEqual(path.read_bytes(), before)

    def test_live_fresh_stale_recovery_and_end_without_poll_spam(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "records-2026-12-07-000001.jsonl"
            write(path, row("session_start"), row())
            options = args(root)
            options.once, options.stale_after = False, 0.5
            clock = [0]
            def sleep(_delay):
                clock[0] += 1
                if clock[0] == 2:
                    write(path, row(stamp="2026-12-07T10:00:02Z", value=2))
                elif clock[0] == 3:
                    write(path, row("session_end"))
                if clock[0] > 4:
                    raise AssertionError("follow did not stop")
            previous = signal.getsignal(signal.SIGTERM)
            with contextlib.redirect_stdout(io.StringIO()) as output, mock.patch.object(recording.time, "time", side_effect=lambda: WALL + clock[0]), mock.patch.object(recording.time, "monotonic", side_effect=lambda: 10 + clock[0]), mock.patch.object(recording.time, "sleep", side_effect=sleep):
                self.assertEqual(recording.run_follow(options, asmond), 0)
            self.assertEqual([json.loads(line)["state"] for line in output.getvalue().splitlines()], ["fresh", "stale", "fresh", "ended"])
            self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_identical_idle_polls_do_not_repeat_samples(self):
        with tempfile.TemporaryDirectory() as root:
            write(Path(root) / "records-2026-12-07-000001.jsonl", row())
            options = args(root)
            options.once = False
            with contextlib.redirect_stdout(io.StringIO()) as output, mock.patch.object(recording.time, "time", return_value=WALL), mock.patch.object(recording.time, "monotonic", return_value=10), mock.patch.object(recording.time, "sleep", side_effect=[None, None, KeyboardInterrupt]):
                self.assertEqual(recording.run_follow(options, asmond), 130)
            self.assertEqual([json.loads(line)["state"] for line in output.getvalue().splitlines()], ["fresh", "stopped"])

    def test_ended_empty_and_abruptly_stopped_sessions_remain_distinct(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(self.invoke(args(root))[1][0]["state"], "waiting")
            path = Path(root) / "records-2026-12-07-000001.jsonl"
            write(path, row(stamp="2026-12-07T09:00:00Z"))
            self.assertEqual(self.invoke(args(root))[1][0]["state"], "stale")
            write(path, row("session_end", reason="interrupted"))
            self.assertEqual(self.invoke(args(root))[1][0]["state"], "ended")

    def test_parse_errors_emit_unavailability_and_leave_input_unchanged(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "records-2026-12-07-000001.jsonl"
            path.write_bytes(b'{"schema":99,"type":"sample"}\n')
            before = path.read_bytes()
            code, output, error = self.invoke(args(root))
            self.assertEqual(code, 1)
            self.assertIn("unsupported recording schema", error)
            self.assertEqual(output[0]["state"], "error")
            self.assertFalse(output[0]["available"])
            self.assertIsNone(output[0]["sample"])
            self.assertEqual(path.read_bytes(), before)

    def test_closed_pipe_and_argument_bounds(self):
        stream = mock.Mock()
        stream.fileno.side_effect = io.UnsupportedOperation
        stream.write.side_effect = BrokenPipeError
        stream.close.side_effect = BrokenPipeError
        self.assertFalse(recording.emit_follow_snapshot({}, stream))
        stream.close.assert_called_once()
        with mock.patch.object(asmond, "load_settings", return_value={}):
            parser = asmond.build_parser()
            options = parser.parse_args(["follow", "/tmp", "--once", "--poll-interval", "0.1", "--stale-after", "1"])
            self.assertTrue(options.once)
            for flag, value in (("--poll-interval", "0"), ("--poll-interval", "61"), ("--stale-after", "nan"), ("--stale-after", "0")):
                with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    parser.parse_args(["follow", "/tmp", flag, value])

    def test_dispatch_does_not_start_readers_dashboard_or_save_settings(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(asmond, "load_settings", return_value={}), mock.patch.object(asmond, "run_dashboard") as dashboard, mock.patch.object(asmond, "save_settings") as save, mock.patch.object(asmond, "ensure_powermetrics_access") as authorize, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(asmond.main(["follow", root, "--once"]), 0)
            self.assertEqual(json.loads(output.getvalue())["state"], "waiting")
            dashboard.assert_not_called()
            save.assert_not_called()
            authorize.assert_not_called()
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                asmond.main(["--remove-settings", "follow", root, "--once"])

    def test_mock_provenance_is_explicit_and_never_guessed(self):
        for generated in (True, False, None):
            with self.subTest(mock=generated):
                state = recording.FollowState()
                state.accept(row("session_start", mock=generated), WALL, 10)
                state.accept(row(), WALL, 10)
                self.assertIs(state.snapshot(10)["mock"], generated)
        with self.assertRaisesRegex(ValueError, "mock flag"):
            recording.FollowState().accept(row("session_start", mock="yes"), WALL, 10)
