"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import argparse
import contextlib
import itertools
import plistlib
import queue
import threading
import time
from dataclasses import replace
from unittest import mock
from tests.asmond_test_support import asmond, asmond_ports, asmond_process, asmond_smc


class DashboardOwnershipTests(support.IsolatedTestCase):
    @contextlib.contextmanager
    def environment(self, *, mock_mode=True):
        clock, streams, threads = [100.0], [], []
        class Stream:
            stop_calls = 0
            failure = None
            pending = ()
            def __init__(self, interval):
                self.interval = interval
                streams.append(self)
            def samples(self):
                yield from self.pending
            def stop(self):
                self.stop_calls += 1
                if self.failure:
                    failure, self.failure = self.failure, None
                    raise failure
        class Thread:
            failure_at = 0
            joined = ()
            def __init__(self, target=None, args=(), **kwargs):
                self.target, self.args = target, args
                self.number = len(threads) + 1
                self.started = False
                threads.append(self)
            def start(self):
                if self.number == self.failure_at:
                    raise RuntimeError("fixture thread start failure")
                self.started = True
            @property
            def ident(self):
                return self.number if self.started else None
            def is_alive(self):
                return self.started and not self.joined
            def join(self, **kwargs):
                if not self.started:
                    raise RuntimeError("cannot join thread before it is started")
                self.joined = kwargs
        keeper = mock.Mock(last_error="")
        with contextlib.ExitStack() as stack:
            stack.enter_context(support.forbid_live_readers())
            stack.enter_context(mock.patch.object(asmond.time, "monotonic", side_effect=lambda: clock[0]))
            stack.enter_context(mock.patch.object(asmond, "MockStream", Stream))
            stack.enter_context(mock.patch.object(asmond, "PowerMetricsStream", Stream))
            stack.enter_context(mock.patch.object(asmond.threading, "Thread", Thread))
            stack.enter_context(mock.patch.object(asmond, "SudoKeeper", return_value=keeper))
            session = asmond.DashboardSession(1, mock_mode, asmond.History(100), services=asmond.dashboard_services())
            try:
                yield session, clock, streams, threads, keeper
            finally:
                session.stop()

    @staticmethod
    def sample(at, *, power=1000, cpu=15, frequency=3200):
        return asmond.MetricSample(
            telemetry_source="intel", cpu_power_mw=power, cpu_usage_pct=cpu,
            cpu_usage_source="powermetrics", p_freq_mhz=frequency, received_at=at,
        )

    def test_reader_guard_detects_a_call_even_when_its_exception_was_caught(self):
        with self.assertRaises(AssertionError):
            with support.forbid_live_readers():
                try:
                    asmond.read_cpu_load_snapshot()
                except AssertionError:
                    pass

    def test_observation_deadlines_reject_future_nonfinite_and_missing_times(self):
        for stamp, now, expected in ((100, 105, True), (100, 105.001, False), (101, 100, False),
                                     (None, 100, False), (float("nan"), 100, False), (float("inf"), 100, False)):
            with self.subTest(stamp=stamp, now=now):
                self.assertEqual(asmond.observation_is_fresh(stamp, now, 5), expected)
        self.assertTrue(asmond.ChargeObservation(received_at=101).expired(100, 5))

    def test_generation_retirement_rejects_late_samples_and_eof(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler = session.sampler
            old_queue = sampler.sample_queue
            old_pump = threads[0]
            old_stream = streams[0]
            sampler.restart(2)
            old_stream.pending = [self.sample(100, power=99999)]
            old_pump.target(*old_pump.args)
            self.assertTrue(old_queue.empty())
            self.assertIsNone(sampler.poll())
            self.assertIsNone(sampler.latest)
            self.assertFalse(sampler.restart_pending)
            self.assertEqual(old_stream.stop_calls, 1)
            sampler.sample_queue.put(self.sample(100, power=2000))
            sampler.poll()
            self.assertEqual(sampler.latest.cpu_power_mw, 2000)
            session.stop()
            streams[-1].pending = [self.sample(100, power=99999)]
            threads[3].target(*threads[3].args)
            self.assertTrue(sampler.sample_queue.empty())
            self.assertIsNone(sampler.poll())
            self.assertEqual(sampler.latest.cpu_power_mw, 2000)
            self.assertEqual([s.stop_calls for s in streams], [1, 1])

    def test_restart_never_renews_an_old_measurement_or_active_alert(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler = session.sampler
            sampler.sample_queue.put(replace(self.sample(100), temp_max_c=95, throttled=True))
            sampler.poll()
            clock[0] = 104
            sampler.restart(1)
            self.assertEqual(sampler.latest.temp_max_c, 95)
            clock[0] = 106
            sampler.poll()
            self.assertIsNone(sampler.latest.cpu_power_mw)
            self.assertIsNone(sampler.latest.temp_max_c)
            self.assertIsNone(sampler.latest.throttled)
            self.assertEqual(sampler.last_good_sample_at, 100)
            sampler.sample_queue.put(self.sample(106, power=0, cpu=0))
            sampler.poll()
            self.assertEqual(sampler.latest.cpu_power_mw, 0)
            self.assertFalse(sampler.latest_stale)
            self.assertFalse(sampler.restart_pending)

    def test_retired_reader_waits_for_child_exit_before_manual_or_eof_restart(self):
        for trigger in ("interval", "eof"):
            with self.subTest(trigger=trigger), self.environment() as (session, clock, streams, threads, _keeper):
                session.start()
                sampler = session.sampler
                old_stream, old_worker = streams[0], threads[0]
                old_stream.shutdown_complete = False
                if trigger == "interval":
                    sampler.restart(2)
                else:
                    sampler.events.put((sampler.generation, "stopped"))
                    sampler.poll()
                    clock[0] = sampler.retry.retry_at
                    sampler.poll()
                for _ in range(3):
                    self.assertIn("waiting for previous process", sampler.poll())
                    self.assertTrue(old_worker.joined)
                    self.assertIs(sampler.stream, old_stream)
                    self.assertTrue(sampler.retiring)
                    self.assertTrue(sampler.restart_pending)
                    self.assertEqual(len(streams), 1)
                old_stream.shutdown_complete = True
                self.assertEqual(sampler.poll(), "restarting sampler")
                self.assertFalse(sampler.retiring)
                self.assertFalse(sampler.restart_pending)
                self.assertEqual(len(streams), 2)
                self.assertEqual(streams[1].interval, 2000 if trigger == "interval" else 1000)
                self.assertIsNone(sampler.poll())
                self.assertEqual(len(streams), 2)

    def test_known_eof_after_final_sample_retains_retry_and_native_fallback(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler = session.sampler
            sampler.sample_queue.put(self.sample(100))
            sampler.poll()
            clock[0] = 100.1
            sampler.set_cpu_usage(80, 100.1)
            sampler.events.put((sampler.generation, "stopped"))
            sampler.poll()
            retry_at = sampler.retry.retry_at
            clock[0] = 100.2
            sampler.sample_queue.put(self.sample(100.2, cpu=20))
            sampler.poll()
            self.assertEqual(sampler.latest.cpu_usage_pct, 80)
            clock[0] = 100.3
            sampler.set_cpu_usage(None, 100.3)
            self.assertEqual((sampler.latest.cpu_usage_pct, sampler.latest.cpu_usage_source), (20, "powermetrics"))
            self.assertTrue(sampler.restart_pending)
            self.assertEqual(sampler.retry.retry_at, retry_at)
            clock[0] = retry_at
            sampler.poll()
            self.assertEqual(len(streams), 2)

    def test_interrupt_after_actual_side_start_retains_worker_until_joined(self):
        entered, release = threading.Event(), threading.Event()
        real_thread = threading.Thread
        workers = []

        def blocked(*_args):
            entered.set()
            release.wait(5)

        class InterruptingThread(real_thread):
            def start(self):
                super().start()
                if not entered.wait(1):
                    raise RuntimeError("fixture worker did not enter")
                raise KeyboardInterrupt("after actual start")

            def join(self, timeout=None):
                self.requested_timeout = timeout
                super().join(timeout=min(timeout or 0, .01))

        services = replace(asmond.dashboard_services(), side_worker=blocked)
        session = asmond.DashboardSession(.7, True, asmond.History(20), services=services)
        with (mock.patch.object(session.sampler, "start"), mock.patch.object(session.sampler, "stop"),
              mock.patch.object(asmond.threading, "Thread", side_effect=lambda **kw: workers.append(InterruptingThread(**kw)) or workers[-1])):
            try:
                with self.assertRaisesRegex(KeyboardInterrupt, "after actual start"):
                    session.start()
                worker = workers[0]
                self.assertTrue(session.side_stop.is_set())
                self.assertTrue(worker.is_alive())
                self.assertEqual(session.side_workers, [worker])
                self.assertEqual(worker.requested_timeout, 2.5)
                release.set()
                real_thread.join(worker, timeout=1)
                session.stop()
                self.assertFalse(session.side_workers)
            finally:
                release.set()
                for worker in workers:
                    real_thread.join(worker, timeout=1)
                session.stop()

    def test_cancelled_start_without_identity_remains_owned_for_later_cleanup(self):
        with self.environment() as (session, _clock, _streams, threads, _keeper):
            original_start = asmond.threading.Thread.start

            def interrupted(worker):
                if worker.number == 2:
                    raise KeyboardInterrupt("start not acknowledged")
                original_start(worker)

            with mock.patch.object(asmond.threading.Thread, "start", interrupted):
                with self.assertRaisesRegex(KeyboardInterrupt, "not acknowledged"):
                    session.start()
            pending = threads[1]
            self.assertFalse(pending.started)
            self.assertFalse(pending.joined)
            self.assertEqual(session.side_workers, [pending])
            session.stop()
            self.assertEqual(session.side_workers, [pending])
            # A native start interrupted before its acknowledgement can still
            # acquire an identity later. The owner must then join that thread.
            pending.started = True
            session.stop()
            self.assertTrue(pending.joined)
            self.assertFalse(session.side_workers)

    def test_interrupt_after_side_registration_does_not_start_or_join_it(self):
        class InterruptingRegistry(list):
            def append(self, worker):
                super().append(worker)
                raise KeyboardInterrupt("after registration")

        with self.environment() as (session, _clock, _streams, threads, _keeper):
            session.side_workers = InterruptingRegistry()
            with self.assertRaisesRegex(KeyboardInterrupt, "after registration"):
                session.start()
            self.assertFalse(threads[1].started)
            self.assertFalse(threads[1].joined)
            self.assertEqual(session.side_workers, [threads[1]])
            self.assertTrue(session.side_stop.is_set())

    def test_interrupted_main_start_keeps_pending_thread_identity_owned(self):
        with self.environment() as (session, _clock, streams, threads, _keeper):
            with mock.patch.object(asmond.threading.Thread, "start", side_effect=KeyboardInterrupt("pending main start")):
                with self.assertRaisesRegex(KeyboardInterrupt, "pending main"):
                    session.start()
            pending = threads[0]
            self.assertIs(session.sampler.worker, pending)
            self.assertIs(session.sampler.stream, streams[0])
            self.assertTrue(session.sampler.retiring)
            self.assertFalse(pending.joined)
            pending.started = True
            session.stop()
            self.assertTrue(pending.joined)
            self.assertIsNone(session.sampler.worker)
            self.assertIsNone(session.sampler.stream)

    def test_published_identity_is_not_yet_a_main_or_side_start_acknowledgement(self):
        for number in (1, 2):
            with self.subTest(worker=number), self.environment() as (session, _clock, _streams, threads, _keeper):
                original_start = asmond.threading.Thread.start

                def start(worker):
                    if worker.number == number:
                        worker.identity_published = True
                        raise KeyboardInterrupt("identity before acknowledgement")
                    original_start(worker)

                identity = property(lambda worker: worker.number if worker.started or getattr(worker, "identity_published", False) else None)
                with (mock.patch.object(asmond.threading.Thread, "start", start),
                      mock.patch.object(asmond.threading.Thread, "ident", identity)):
                    with self.assertRaisesRegex(KeyboardInterrupt, "before acknowledgement"):
                        session.start()
                    pending = threads[number - 1]
                    self.assertFalse(pending.joined)
                    if number == 1:
                        self.assertIs(session.sampler.worker, pending)
                    else:
                        self.assertIn(pending, session.side_workers)
                    pending.started = True
                    session.stop()
                    self.assertTrue(pending.joined)

    def test_main_stop_error_is_not_suppressed_by_a_join_timeout(self):
        with self.environment() as (session, _clock, streams, threads, _keeper):
            session.start()
            streams[0].failure = RuntimeError("first stop failure")
            with mock.patch.object(threads[0], "join", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "first stop failure"):
                    session.stop()
            self.assertIs(session.sampler.worker, threads[0])
            self.assertTrue(session.sampler.retiring)
            self.assertFalse(session.side_workers)

    def test_main_stop_preserves_first_failure_when_join_also_fails(self):
        with self.environment() as (session, _clock, streams, threads, _keeper):
            session.start()
            streams[0].failure = RuntimeError("first stop failure")
            with mock.patch.object(threads[0], "join", side_effect=RuntimeError("later join failure")):
                with self.assertRaisesRegex(RuntimeError, "first stop failure"):
                    session.stop()
            self.assertIs(session.sampler.worker, threads[0])
            self.assertFalse(session.side_workers)

    def test_partial_start_failure_stops_all_successfully_started_owned_workers(self):
        with self.environment(mock_mode=False) as (session, clock, streams, threads, keeper):
            # Sampler starts, then the first side worker. The second side start fails.
            with mock.patch.object(asmond.threading.Thread, "failure_at", 3):
                with self.assertRaisesRegex(RuntimeError, "thread start failure"):
                    session.start()
            self.assertTrue(session.side_stop.is_set())
            self.assertTrue(session.sampler.closed)
            self.assertEqual(streams[0].stop_calls, 1)
            self.assertTrue(threads[0].joined)
            self.assertTrue(threads[1].joined)
            self.assertFalse(threads[2].joined)
            keeper.start.assert_called_once()
            keeper.stop.assert_called_once()
            with self.assertRaises(RuntimeError):
                session.start()

    def test_stop_failure_still_closes_other_workers_and_keeps_failed_child_owned(self):
        with self.environment(mock_mode=False) as (session, clock, streams, threads, keeper):
            session.start()
            streams[0].failure = OSError("fixture stop failure")
            with self.assertRaisesRegex(OSError, "stop failure"):
                session.stop()
            self.assertTrue(session.side_stop.is_set())
            self.assertTrue(session.sampler.closed)
            self.assertIs(session.sampler.stream, streams[0])
            self.assertTrue(all(t.joined for t in threads))
            keeper.stop.assert_called_once()
            session.stop()
            self.assertIsNone(session.sampler.stream)
            self.assertEqual(streams[0].stop_calls, 2)

    def test_cleanup_attempts_other_joins_after_one_fails_and_retains_ownership(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            failed = threads[1]
            with mock.patch.object(failed, "join", side_effect=RuntimeError("fixture join failure")):
                with self.assertRaisesRegex(RuntimeError, "join failure"):
                    session.stop()
            self.assertEqual(session.side_workers, [failed])
            self.assertTrue(threads[2].joined)
            self.assertTrue(session.sampler.closed)
            keeper.stop.assert_called_once()
            session.stop()
            self.assertFalse(session.side_workers)
            self.assertTrue(failed.joined)

    def test_keepalive_stop_error_cannot_bypass_side_worker_cleanup(self):
        with self.environment(mock_mode=False) as (session, clock, streams, threads, keeper):
            session.start()
            keeper.stop.side_effect = [RuntimeError("fixture keepalive failure"), None, None]
            with self.assertRaisesRegex(RuntimeError, "keepalive failure"):
                session.stop()
            self.assertTrue(all(t.joined for t in threads))
            self.assertFalse(session.side_workers)
            self.assertTrue(session.sampler.closed)

    def test_timed_out_join_retains_worker_for_a_later_stop(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            slow = threads[1]
            with mock.patch.object(slow, "join", return_value=None) as join:
                session.stop()
                join.assert_called_once_with(timeout=2.5)
            self.assertEqual(session.side_workers, [slow])
            self.assertTrue(slow.is_alive())
            self.assertTrue(session.side_stop.is_set())
            session.stop()
            self.assertFalse(session.side_workers)
            self.assertFalse(slow.is_alive())

    def test_main_join_timeout_never_creates_replacement_waiters(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler, old = session.sampler, threads[0]
            with mock.patch.object(old, "join", return_value=None):
                sampler.restart(2)
                self.assertIs(sampler.worker, old)
                for _ in range(10):
                    sampler.restart(3)
                    self.assertIn("waiting", sampler.poll())
                self.assertEqual(len(streams), 1)
                self.assertEqual(streams[0].stop_calls, 1)
            old.join(timeout=0)
            sampler.poll()
            self.assertEqual(len(streams), 2)
            self.assertEqual(streams[-1].interval, 3000)
            self.assertFalse(sampler.restart_pending)
            current = sampler.worker
            with mock.patch.object(current, "join", return_value=None):
                session.stop()
                self.assertIs(sampler.worker, current)
                self.assertIsNone(sampler.poll())
                self.assertEqual(len(streams), 2)

    def test_clock_gap_invalidates_every_source_and_rejects_old_epoch_without_ui(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler, side = session.sampler, session.metrics
            sampler.sample_queue.put(self.sample(100))
            sampler.poll()
            update = asmond.SideMetricsUpdate(
                memory=asmond.MemoryStats(swap_used_bytes=50), cpu_usage_pct=80,
                io_stats=asmond.IoStats(net_in_bps=123), processes=support.ProcessLoopFixtures.process_rows(),
                battery=asmond.BatteryStats(power_mw=-5000), usb_c=asmond.UsbCStats(system_power_w=30, sampled_at=100),
                source_times=dict.fromkeys(("vm", "cpu", "io", "ps", "ioreg"), 100),
            )
            side.apply(update, 1, 0)
            with mock.patch.object(session.poll_state, "observe_clock", return_value=1), mock.patch.object(asmond.SSD_TEMPS, "invalidate") as invalidate:
                self.assertTrue(session.handle_clock_gap(0))
                self.assertFalse(session.handle_clock_gap(0))
            invalidate.assert_called_once()
            self.assertIsNone(sampler.latest.cpu_power_mw)
            self.assertIsNone(side.memory.swap_usage_bytes)
            self.assertIsNone(side.io.net_in_bps)
            self.assertFalse(side.processes)
            self.assertIsNone(side.charge.battery.power_mw)
            side.apply(update, 1, 0)
            self.assertFalse(side.observed_at)
            sampler.sample_queue.put(self.sample(100, power=2000))
            sampler.poll()
            side.apply(asmond.SideMetricsUpdate(cpu_usage_pct=0, recovered=["cpu"], observation_epoch=1), 1, 0)
            self.assertEqual(sampler.latest.cpu_usage_pct, 0)
            self.assertEqual(len(streams), 2)
            session.stop()
            self.assertFalse(session.handle_clock_gap(0))

    def test_expiry_late_failure_and_zero_recovery_need_no_terminal(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            sampler, side = session.sampler, session.metrics
            sampler.sample_queue.put(self.sample(100))
            sampler.poll()
            rows = support.ProcessLoopFixtures.process_rows()
            update = asmond.SideMetricsUpdate(
                memory=asmond.MemoryStats(swap_used_bytes=50), cpu_usage_pct=80, cpu_sampled_at=100,
                io_stats=asmond.IoStats(net_in_bps=123), io_sampled_at=100, processes=rows,
                recovered=["vm", "cpu", "io", "ps"],
            )
            side.apply(update, 1, 0)
            clock[0] = 107
            side.expire(1, True, True, 0)
            sampler.sample_queue.put(self.sample(107))
            sampler.poll()
            revision = side.process_revision
            self.assertEqual(sampler.latest.cpu_usage_pct, 15)
            self.assertIsNone(side.memory.swap_usage_bytes)
            self.assertIsNone(side.io.net_in_bps)
            self.assertFalse(side.processes)
            self.assertEqual(set(side.warnings), {"vm", "cpu", "io", "ps"})
            side.apply(update, 1, 0)
            self.assertEqual(sampler.latest.cpu_usage_pct, 15)
            self.assertGreater(side.process_revision, revision)
            side.apply(asmond.SideMetricsUpdate(
                memory=asmond.MemoryStats(swap_used_bytes=0), cpu_usage_pct=0, cpu_sampled_at=107,
                io_stats=asmond.IoStats(net_in_bps=0), io_sampled_at=107, processes=rows,
                recovered=["vm", "cpu", "io", "ps"],
            ), 1, 0)
            self.assertEqual(sampler.latest.cpu_usage_pct, 0)
            self.assertEqual(side.memory.swap_usage_bytes, 0)
            self.assertEqual(side.io.net_in_bps, 0)
            self.assertTrue(side.processes_received)
            self.assertFalse(side.warnings)
            session.stop()
            side.apply(update, 1, 0)
            self.assertEqual(side.memory.swap_usage_bytes, 0)

    def test_charge_key_and_sticky_liquid_survive_stale_reordered_snapshot(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            side = session.metrics
            ports = [asmond_ports.diagnostic_snapshot(label, label, {"LDCM_LiquidDetected": True}) for label in ("USB-C 1", "USB-C 2")]
            side.apply(asmond.SideMetricsUpdate(usb_c=asmond.UsbCStats(diagnostics=ports, sampled_at=100)), 1, 0)
            received, selected = side.apply(asmond.SideMetricsUpdate(
                usb_c=asmond.UsbCStats(diagnostics=list(reversed(ports)), sampled_at=90, system_power_w=30),
            ), 1, 1)
            self.assertTrue(received)
            self.assertEqual(selected, "USB-C 2")
            self.assertEqual(side.charge.resume_port, "USB-C 2")
            self.assertIsNone(side.charge.usb_c.system_power_w)
            self.assertEqual(set(side.charge.liquid_reports), {"USB-C 1", "USB-C 2"})
            args = argparse.Namespace(diagnostic_index=1, cable_port_label="USB-C 1", diagnostic_scroll=5, navigation_focus="process")
            asmond.reconcile_charge_selection(side.charge, args, selected)
            self.assertEqual(args.navigation_focus, "process")
            self.assertEqual(args.diagnostic_index, 0)
            self.assertEqual(args.diagnostic_scroll, 0)

    def test_process_refresh_rejects_inflight_old_rows_without_discarding_other_sources(self):
        with self.environment() as (session, clock, streams, threads, keeper):
            session.start()
            old = asmond.SideMetricsUpdate(processes=support.ProcessLoopFixtures.process_rows(), source_times={"ps": 100})
            session.metrics.apply(old, 1, 0)
            clock[0] = 101
            session.request_process_refresh()
            revision = session.poll_state.snapshot()[3]
            session.metrics.apply(asmond.SideMetricsUpdate(
                processes=old.processes, memory=asmond.MemoryStats(swap_used_bytes=123),
                process_gpu_pcts={}, source_times={"ps": 100, "process-gpu": 100, "vm": 101},
            ), 1, 0)
            self.assertFalse(session.metrics.processes)
            self.assertFalse(session.metrics.processes_received)
            self.assertEqual(session.metrics.memory.swap_usage_bytes, 123)
            clock[0] = 102
            session.metrics.apply(asmond.SideMetricsUpdate(processes=old.processes), 1, 0)
            self.assertTrue(session.metrics.processes_received)
            self.assertEqual(session.poll_state.snapshot()[3], revision)

    def test_ui_cleanup_error_cannot_skip_session_shutdown(self):
        original_stop = asmond.DashboardSession.stop
        with mock.patch.object(asmond.DashboardSession, "stop", autospec=True, side_effect=original_stop) as stop, mock.patch.object(
            asmond.GraphMouse, "restore", side_effect=RuntimeError("fixture terminal restore failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "terminal restore failure"):
                support.ProcessLoopFixtures().run_process_loop([{"key": ord("q")}])
        self.assertEqual(stop.call_count, 1)
        session = stop.call_args.args[0]
        self.assertTrue(session.sampler.closed)
        self.assertTrue(session.side_stop.is_set())
        self.assertFalse(session.side_workers)

    def test_process_identity_change_invalidates_rows_and_requests_worker_refresh(self):
        for during_confirmation, exited in itertools.product((False, True), repeat=2):
            with self.subTest(during_confirmation=during_confirmation, exited=exited):
                runner = support.ProcessLoopFixtures()
                rows = runner.process_rows()
                changed = replace(rows[0], start_time="Wed Nov 18 12:00:00 2026")
                change = {"remove_identity": rows[0].pid} if exited else {"fresh_identity": changed}
                first = {"update": asmond.SideMetricsUpdate(processes=rows), "key": ord("k")}
                frames = [first]
                if during_confirmation:
                    frames.append(dict(change, key=ord("k")))
                else:
                    first.update(change)
                frames.append({"key": ord("q")})
                result = runner.run_process_loop(frames, preferred="cpu")
                self.assertIn("already exited" if exited else "changed; kill cancelled", result["states"][-1]["status"])
                self.assertGreater(result["states"][-1]["poll_revision"], result["states"][0]["poll_revision"])
                self.assertFalse(result["views"][-1]["pids"])
                self.assertFalse(result["args"].inspector_process_received)
                result["kill"].assert_not_called()


class AstraTelemetrySafetyTests(support.IsolatedTestCase):
    def setUp(self):
        patcher = mock.patch.object(asmond.MemoryBandwidthSampler, "read", return_value=asmond.MemoryBandwidthStats())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_delayed_reads_retain_acquisition_start_and_reset_rate_baselines(self):
        clock, memory_calls, process_calls, waits = [100.0], [], [], []
        stop = mock.Mock(is_set=lambda: False)
        def wait(_timeout):
            waits.append(1)
            clock[0] += 2
            return len(waits) == 2
        stop.wait.side_effect = wait
        def memory():
            if not memory_calls:
                clock[0] += 20
            memory_calls.append(1)
            return asmond.MemoryStats(total_bytes=24 * 1024**3)
        def processes(**_kwargs):
            if not process_calls:
                clock[0] += 20
            process_calls.append(1)
            return support.ProcessLoopFixtures.process_rows()
        updates = queue.Queue()
        power = mock.Mock(update=lambda rows: rows)
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                (asmond.time, "monotonic", lambda: clock[0]),
                (asmond.SideMetricsPollState, "observe_clock", lambda self: 0),
                (asmond, "read_memory_stats", memory),
                (asmond, "read_charge_stats", lambda *a, **kw: (asmond.BatteryStats(), asmond.UsbCStats())),
                (asmond, "read_cpu_load_snapshot", lambda: asmond.CpuLoadSnapshot((int(clock[0]), 0, int(clock[0]), 0), clock[0])),
                (asmond, "read_io_snapshot", lambda: asmond.IoSnapshot(timestamp=clock[0], disk_read_bytes=int(clock[0]))),
                (asmond, "read_processes", processes),
                (asmond, "ProcessPowerSampler", lambda: power),
                (asmond, "ProcessMemorySampler", lambda: asmond_process.ProcessMemorySampler(lambda row: 14 * 1024**3)),
                (asmond.subprocess, "run", mock.Mock(side_effect=AssertionError("no OS commands"))),
            ):
                stack.enter_context(mock.patch.object(target, name, value))
            asmond.side_metrics_worker(updates, stop, asmond.SideMetricsPollState(True, True, 1))
        values = list(updates.queue)
        self.assertEqual(next(u.source_times["vm"] for u in values if u.memory is not None), 100)
        self.assertEqual(next(u.source_times["ps"] for u in values if u.processes is not None), 120)
        observed = next(u.processes for u in values if u.processes)
        self.assertTrue(all(row.memory_bytes == 14 * 1024**3 for row in observed))
        self.assertTrue(all(row.memory_pct == 14 / 24 * 100 for row in observed))
        cpu = [u for u in values if "cpu" in u.source_times]
        io = [u for u in values if u.io_stats is not None]
        self.assertEqual([u.cpu_sampled_at for u in cpu], [120, 142])
        self.assertEqual([u.cpu_usage_pct for u in cpu], [None, None])
        self.assertEqual([u.io_stats.disk_read_bps for u in io], [None, None])
        power.reset.assert_called_once()

    def test_stalled_consumer_has_bounded_nonblocking_sample_handoff(self):
        samples = asmond.SampleQueue()
        events = asmond.LatestQueue(maxsize=8)
        def produce():
            for at in range(1, 10001):
                samples.put(asmond.MetricSample(cpu_power_mw=at, received_at=float(at)))
                events.put((at, "stopped"))
        worker = threading.Thread(target=produce, daemon=True)
        worker.start()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive(), "a full renderer buffer must not block its producer")
        self.assertEqual(samples.qsize(), 32)
        self.assertEqual(events.qsize(), 8)
        remaining = [samples.get_nowait() for _ in range(samples.qsize())]
        self.assertEqual(remaining[-1].cpu_power_mw, 10000)
        self.assertEqual(remaining[0].history_gap_at, 1)
        history = asmond.History(100)
        history.add(asmond.MetricSample(cpu_power_mw=42), now=0)
        for sample in remaining:
            if sample.history_gap_at is not None:
                history.add(asmond.MetricSample(), now=sample.history_gap_at)
            history.add(sample, now=sample.received_at)
        self.assertEqual(list(history.cpu_power)[:3], [42, None, 9969])

    def test_side_handoff_coalesces_sources_failures_epochs_and_original_times(self):
        updates = asmond.SideMetricsQueue()
        updates.put(asmond.SideMetricsUpdate(memory=asmond.MemoryStats(swap_used_bytes=50), source_times={"vm": 100}))
        updates.put(asmond.SideMetricsUpdate(processes=[], source_times={"ps": 101}))
        for at in range(102, 10102):
            updates.put(asmond.SideMetricsUpdate(cpu_usage_pct=30, cpu_sampled_at=at,
                                                recovered=["cpu"], source_times={"cpu": at}))
            updates.put(asmond.SideMetricsUpdate(io_stats=asmond.IoStats(disk_read_bps=at), io_sampled_at=at,
                                                recovered=["io"], source_times={"io": at}))
        updates.put(asmond.SideMetricsUpdate(warnings=["cpu:OSError"], source_times={"cpu": 10102}))
        updates.put(asmond.SideMetricsUpdate(process_gpu_pcts={}, source_times={"process-gpu": 10103}))
        self.assertEqual(updates.qsize(), 1)
        value = updates.get_nowait()
        self.assertEqual(value.memory.swap_used_bytes, 50)
        self.assertEqual(value.processes, [])
        self.assertEqual(value.source_times["vm"], 100)
        self.assertIsNone(value.cpu_usage_pct)
        self.assertIn("cpu:OSError", value.warnings)
        self.assertNotIn("cpu", value.recovered)
        self.assertEqual(value.history_gaps, {"cpu": 102, "io": 102})
        self.assertEqual(value.io_stats.disk_read_bps, 10101)
        updates.put(value)
        updates.put(asmond.SideMetricsUpdate(cpu_usage_pct=0, recovered=["cpu"], source_times={"cpu": 10104}))
        recovered = updates.get_nowait()
        self.assertEqual(recovered.cpu_usage_pct, 0)
        self.assertFalse(recovered.warnings)
        updates.put(recovered)
        updates.put(asmond.SideMetricsUpdate(cpu_usage_pct=5, observation_epoch=1, source_times={"cpu": 10105}))
        updates.put(value)  # A late publication from the previous observation epoch.
        latest = updates.get_nowait()
        self.assertEqual(latest.observation_epoch, 1)
        self.assertEqual(latest.cpu_usage_pct, 5)
        self.assertIsNone(latest.memory)

    def test_charge_coalescing_keeps_the_missing_observation_in_graph_history(self):
        updates = asmond.SideMetricsQueue()
        updates.put(asmond.SideMetricsUpdate(
            battery=asmond.BatteryStats(power_mw=1200), usb_c=asmond.UsbCStats(sampled_at=100),
            source_times={"ioreg": 99.9},
        ))
        updates.put(asmond.SideMetricsUpdate(
            battery=asmond.BatteryStats(power_mw=0), usb_c=asmond.UsbCStats(sampled_at=101),
            source_times={"ioreg": 100.9},
        ))
        value = updates.get_nowait()
        self.assertEqual(value.history_gaps, {"ioreg": 100})
        self.assertEqual(value.battery.power_mw, 0)
        self.assertEqual(value.source_times, {"ioreg": 100.9})

    def test_native_cache_worker_is_bounded_across_twenty_stream_restarts(self):
        started, release = threading.Event(), threading.Event()
        clock = [100.0]
        def blocked():
            started.set()
            if not release.wait(timeout=3):
                raise TimeoutError("fixture cleanup")
            return asmond_smc.SMCTemperatureSample(cpu_avg_c=42)
        streams = [asmond.PowerMetricsStream(700)]
        with mock.patch.object(asmond.SMC_TEMPS, "read", side_effect=blocked) as read, mock.patch.object(
            asmond.HID_TEMPS, "read_metrics", return_value=asmond.HIDTemperatureSample(),
        ), mock.patch.object(asmond.time, "monotonic", side_effect=lambda: clock[0]), mock.patch.object(
            asmond.subprocess, "Popen", side_effect=AssertionError("no real sampler"),
        ) as popen:
            try:
                streams[0].temperature_cache.refresh_async()
                self.assertTrue(started.wait(timeout=1))
                for index in range(20):
                    streams[-1].stop()
                    streams.append(asmond.PowerMetricsStream(100 + index * 100))
                    streams[-1].temperature_cache.refresh_async()
                self.assertEqual(read.call_count, 1)
                self.assertEqual(sum(s.temperature_cache.thread is not None for s in streams), 1)
                clock[0] = 111
                self.assertIsNone(streams[0].temperature_cache.snapshot()[0].cpu_avg_c)
                self.assertIsNone(streams[-1].temperature_cache.snapshot()[0].cpu_avg_c)
            finally:
                release.set()
                streams[0].temperature_cache.thread.join(timeout=1)
            self.assertFalse(streams[0].temperature_cache.thread.is_alive())
            self.assertEqual(streams[0].temperature_cache.refreshed_at, 100)
            self.assertEqual(streams[-1].temperature_cache.refreshed_at, 0)
            with mock.patch.object(asmond.SMC_TEMPS, "read", return_value=asmond_smc.SMCTemperatureSample(cpu_avg_c=77)):
                fresh = streams[-1].temperature_cache
                fresh.refresh_async()
                fresh.thread.join(timeout=1)
                self.assertEqual(fresh.snapshot()[0].cpu_avg_c, 77)
                self.assertEqual(fresh.refreshed_at, 111)
            popen.assert_not_called()

    def test_blocked_hid_battery_does_not_stop_other_side_groups(self):
        blocked, release, continued = threading.Event(), threading.Event(), threading.Event()
        stop = threading.Event()
        updates = asmond.SideMetricsQueue()
        cpu_calls = []
        def hid_read():
            blocked.set()
            if not release.wait(timeout=3):
                raise TimeoutError("fixture cleanup")
            return 27
        def cpu_read():
            cpu_calls.append(1)
            if blocked.is_set():
                continued.set()
            return asmond.CpuLoadSnapshot((len(cpu_calls), 0, len(cpu_calls), 0))
        worker = threading.Thread(target=asmond.side_metrics_worker,
                                  args=(updates, stop, asmond.SideMetricsPollState(True, True, 0.1)), daemon=True)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(asmond.HID_TEMPS, "read_battery_temperature", side_effect=hid_read))
            for name, result in (("read_memory_stats", asmond.MemoryStats()), ("read_battery_items", {"CurrentCapacity": 50}),
                                 ("read_hpm_port_items", []), ("read_io_snapshot", asmond.IoSnapshot()),
                                 ("read_processes", support.ProcessLoopFixtures.process_rows())):
                stack.enter_context(mock.patch.object(asmond, name, return_value=result))
            stack.enter_context(mock.patch.object(asmond, "read_cpu_load_snapshot", side_effect=cpu_read))
            stack.enter_context(mock.patch.object(asmond, "ProcessPowerSampler", return_value=mock.Mock(update=lambda rows: rows)))
            stack.enter_context(mock.patch.object(asmond, "ProcessMemorySampler", return_value=mock.Mock(update=lambda rows, total: rows)))
            stack.enter_context(mock.patch.object(asmond.SMC_TEMPS, "read", side_effect=AssertionError("battery cache must not read SMC")))
            stack.enter_context(mock.patch.object(asmond.subprocess, "run", side_effect=AssertionError("no OS command")))
            try:
                worker.start()
                self.assertTrue(blocked.wait(timeout=1))
                self.assertTrue(continued.wait(timeout=1), "CPU acquisition must proceed while native HID is blocked")
                seen = set()
                deadline = time.monotonic() + 1
                while not {"vm", "cpu"}.issubset(seen):
                    value = updates.get(timeout=max(0.01, deadline - time.monotonic()))
                    seen.update(value.source_times)
            finally:
                stop.set()
                release.set()
                worker.join(timeout=1)
                # The native gate also proves no fixture thread escaped cleanup.
                self.assertTrue(asmond.AuxiliaryTemperatureCache.native_gate.acquire(timeout=1))
                asmond.AuxiliaryTemperatureCache.native_gate.release()
            self.assertFalse(worker.is_alive())


class ReviewTelemetryRegressions(support.IsolatedTestCase):
    def test_legacy_health_and_capacity_priorities_do_not_change_at_low_charge(self):
        battery = plistlib.loads((PROJECT_ROOT / "tests/fixtures/intel_macbookair_battery_sample.plist").read_bytes())[0]
        battery["BatteryData"].update(NominalChargeCapacity=5500, StateOfCharge=1)
        expected_full = battery["AppleRawMaxCapacity"]
        for current in (101, 100, 80, 0):
            battery["CurrentCapacity"] = battery["AppleRawCurrentCapacity"] = current
            result = asmond.battery_stats_from_item(battery)
            self.assertEqual(result.charge_pct, 1)
            self.assertEqual(result.max_capacity, expected_full)
            self.assertAlmostEqual(result.health_pct, expected_full / battery["DesignCapacity"] * 100)
        modern = {"MaxCapacity": 100, "AppleRawCurrentCapacity": 3000, "AppleRawMaxCapacity": 4800, "DesignCapacity": 5000, "BatteryData": {"NominalChargeCapacity": 4500}}
        for current in (71, None):
            modern["CurrentCapacity"] = current
            self.assertEqual(asmond.battery_stats_from_item(modern).max_capacity, 4500)
            self.assertEqual(asmond.battery_stats_from_item(modern).health_pct, 90)

    def test_auxiliary_cache_uses_consumer_interval_and_expires_blocked_refreshes(self):
        class DeferredThread:
            def __init__(self, target, **kwargs):
                self.target = target
            def start(self):
                pass
        for interval in (1, 5, 10, 30):
            with self.subTest(interval=interval):
                cache = asmond.PowerMetricsStream(interval * 1000).temperature_cache
                # Deferred targets model a permanently blocked refresh.
                cache.native_gate = threading.BoundedSemaphore(1)
                cache.refreshed_at = 100
                cache.smc = asmond_smc.SMCTemperatureSample(cpu_avg_c=42)
                clock, values = [100.0], []
                with mock.patch.object(asmond.threading, "Thread", DeferredThread), mock.patch.object(asmond.time, "monotonic", side_effect=lambda: clock[0]), mock.patch.object(asmond.SMC_TEMPS, "read", side_effect=[asmond_smc.SMCTemperatureSample(cpu_avg_c=v) for v in (43, 44, 45)]), mock.patch.object(asmond.HID_TEMPS, "read_metrics", return_value=asmond.HIDTemperatureSample()):
                    for _ in range(3):
                        clock[0] += interval + 0.01
                        values.append(cache.snapshot()[0].cpu_avg_c)
                        self.assertTrue(cache.refreshing)
                        cache.thread.target()
                    self.assertEqual(values, [42, 43, 44])
                    clock[0] += interval + 0.01
                    self.assertEqual(cache.snapshot()[0].cpu_avg_c, 45)
                    self.assertTrue(cache.refreshing)
                    clock[0] = cache.refreshed_at + max(5, 3 * interval) + 0.01
                    self.assertIsNone(cache.snapshot()[0].cpu_avg_c)

    def test_low_legacy_capacity_never_turns_milliamphours_into_percent(self):
        battery = plistlib.loads((PROJECT_ROOT / "tests/fixtures/intel_macbookair_battery_sample.plist").read_bytes())[0]
        for charge in (101, 100, 80, 0):
            battery["CurrentCapacity"] = battery["AppleRawCurrentCapacity"] = charge
            battery["BatteryData"]["StateOfCharge"] = 1
            self.assertEqual(asmond.battery_charge_percentage(battery), 1)
            del battery["BatteryData"]["StateOfCharge"]
            self.assertAlmostEqual(asmond.battery_charge_percentage(battery), charge / battery["AppleRawMaxCapacity"] * 100)
        self.assertEqual(asmond.battery_charge_percentage({"CurrentCapacity": 71, "MaxCapacity": 100}), 71)
        self.assertAlmostEqual(asmond.battery_charge_percentage({"CurrentCapacity": 80, "AppleRawCurrentCapacity": 80, "AppleRawMaxCapacity": 6000}), 80 / 60)

    def test_charge_contract_mapping_is_invariant_under_independent_array_permutations(self):
        import itertools
        controllers = [{"PortType": 2, "PortNumber": 2, "PortControllerPortPDO": [(400 << 10) | 300], "PortControllerActiveContractRdo": (1 << 28) | (150 << 10)}, {"PortType": 2, "PortNumber": 1}]
        hpm = [{"PortType": 2, "PortNumber": number, "ConnectionActive": True} for number in (1, 2)]
        feeds = [{"PortType": 2, "PortNumber": number, "FedExternalConnected": number == 2} for number in (1, 2)]
        for c, h, f in itertools.product(itertools.permutations(controllers), itertools.permutations(hpm), itertools.permutations(feeds)):
            stats = asmond.usb_c_stats_from_item({"ExternalConnected": True, "BestAdapterIndex": 0, "PortControllerInfo": list(c), "FedDetails": list(f), "PowerTelemetryData": {"SystemPowerIn": 30000}}, list(h))
            self.assertEqual(stats.active_port.label, "USB-C 2")
            self.assertEqual(stats.active_port.voltage_v, 20)
            self.assertEqual(stats.active_port.current_a, 1.5)
            self.assertIsNone(stats.ports[0].voltage_v)
            self.assertEqual(stats.system_power_w, 30)
        for entries in ([{}, controllers[0]], [controllers[0], controllers[0]]):
            stats = asmond.usb_c_stats_from_item({"ExternalConnected": True, "PortControllerInfo": entries}, hpm)
            if entries[0] == entries[1]:
                self.assertIsNone(stats.active_port)
                self.assertTrue(all(port.voltage_v is None for port in stats.ports))
            else:
                self.assertEqual(stats.active_port.label, "USB-C 2")

    def test_unidentified_controller_and_feed_never_claim_a_physical_connector(self):
        contract = {"PortControllerPortPDO": [(400 << 10) | 300], "PortControllerActiveContractRdo": (1 << 28) | (150 << 10)}
        stats = asmond.usb_c_stats_from_item({"ExternalConnected": True, "PortControllerInfo": [{}, {}, contract]})
        self.assertEqual(stats.active_port.label, "Controller 3 (port unknown)")
        self.assertEqual(stats.input_kind, "ac")
        self.assertEqual(stats.active_port.power_w, 30)
        self.assertFalse(any(port.label == "MagSafe" for port in stats.ports))
        hpm = [{"PortType": 2, "PortNumber": 1, "ConnectionActive": True}]
        stats = asmond.usb_c_stats_from_item({"ExternalConnected": True, "PortControllerInfo": [contract], "FedDetails": [{"FedExternalConnected": True}], "PowerTelemetryData": {"SystemPowerIn": 30000}}, hpm)
        self.assertIsNone(stats.active_port)
        self.assertIsNone(stats.ports[0].voltage_v)
        self.assertEqual(stats.system_power_w, 30)
        self.assertEqual(asmond.usb_to_report_dict(stats)["power"], "30.0 W")
        self.assertEqual(asmond.usb_to_report_dict(stats)["active_port"], "AC Input")

    def test_blocked_native_temperature_refresh_expires_old_values_and_recovers(self):
        started, release = threading.Event(), threading.Event()
        cache = asmond.AuxiliaryTemperatureCache()
        cache.smc = asmond_smc.SMCTemperatureSample(cpu_avg_c=42)
        cache.refreshed_at = 100
        def blocked():
            started.set()
            release.wait(timeout=2)
            return asmond_smc.SMCTemperatureSample(cpu_avg_c=43)
        with mock.patch.object(asmond.SMC_TEMPS, "read", side_effect=blocked), mock.patch.object(asmond.HID_TEMPS, "read_metrics", return_value=asmond.HIDTemperatureSample()), mock.patch.object(asmond.time, "monotonic", return_value=110):
            try:
                self.assertEqual(cache.snapshot(now=100)[0].cpu_avg_c, 42)
                cache.refresh_async(now=103)
                self.assertTrue(started.wait(timeout=1))
                self.assertIsNone(cache.snapshot(now=110)[0].cpu_avg_c)
                self.assertTrue(cache.refreshing)
            finally:
                release.set()
                cache.thread.join(timeout=1)
            self.assertEqual(cache.snapshot(now=110)[0].cpu_avg_c, 43)

    def test_tui_expires_live_values_across_restarts_and_accepts_new_measurement(self):
        now, streams, frames = [100.0], [], []
        args = asmond.build_parser().parse_args(["--mock"])
        class Stream:
            def __init__(self, interval):
                streams.append(self)
                self.number = len(streams)
            def samples(self):
                if self.number in (1, 3):
                    yield asmond.MetricSample(cpu_power_mw=10000 if self.number == 1 else 20000, soc_power_mw=22000, temp_max_c=95 if self.number == 1 else 45, throttled=self.number == 1, telemetry_source="apple")
            def stop(self):
                pass
        class Thread:
            def __init__(self, target=None, args=(), **kwargs):
                self.target, self.args = target, args
                self.ident = None
            def start(self):
                self.ident = 1
                if self.target.__name__ == "pump":
                    self.target(*self.args)
            def is_alive(self):
                return False
            def join(self, **kwargs):
                pass
        class Window(support.LayoutFixtures.RecordingWindow):
            frame = 0
            def nodelay(self, *args):
                pass
            def timeout(self, *args):
                pass
            def getch(self):
                self.frame += 1
                # Deliver the recovering sample promptly; its original receive time now survives the queue.
                now[0] += 0.1 if self.frame == 4 else 10
                return ord("q") if self.frame == 5 else -1
        original = asmond.draw_dashboard
        def draw(*values, **overlays):
            original(*values, **overlays)
            frames.append((values[1].cpu_power_mw, asmond.build_alerts(values[1], values[3], values[4], args), list(values[2].cpu_power)))
        with contextlib.ExitStack() as stack:
            # The test skips frames to exercise sampler expiration during continuous observation.
            stack.enter_context(mock.patch.object(asmond.SideMetricsPollState, "observe_clock", return_value=0))
            for target, name, value in ((asmond, "MockStream", Stream), (asmond.threading, "Thread", Thread), (asmond.time, "monotonic", lambda: now[0]), (asmond, "init_colors", lambda _: support.LayoutFixtures.dashboard_colors()), (asmond, "draw_dashboard", draw), (asmond, "save_settings", lambda _: None), (asmond.curses, "curs_set", lambda _: None), (asmond.curses, "set_escdelay", lambda _: None)):
                stack.enter_context(mock.patch.object(target, name, value))
            asmond.run_curses(Window(61, 180), args)
        self.assertEqual([frame[0] for frame in frames], [10000, None, None, None, 20000])
        self.assertIn("THROTTLE", frames[0][1])
        self.assertTrue(all("THROTTLE" not in frame[1] and not any(alert.startswith("TEMP") for alert in frame[1]) for frame in frames[1:]))
        self.assertIn(10000, frames[-1][2])
