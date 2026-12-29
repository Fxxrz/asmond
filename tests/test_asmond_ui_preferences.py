"""Domain tests with shared default-deny fixture ownership."""
from asmond_app import asmond_rendering as rendering
from tests import asmond_test_support as support
import argparse
import contextlib
import io
import json
import subprocess
import tempfile
import threading
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond, asmond_settings


class PresentationPreferenceTests(support.PreferenceFixtures, support.IsolatedTestCase):

    def test_settings_default_strict_booleans_and_restart_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                defaults = asmond.build_parser().parse_args(["--mock"])
                self.assertTrue(defaults.rounded_borders)
                self.assertTrue(defaults.diagnostics_in_cycle)
                self.assertTrue(defaults.diagnostics_in_focus)
                self.assertFalse(defaults.revoke_sudo_on_exit)
                for invalid in (None, 0, 1, "false", [], {}):
                    path.write_text(json.dumps({"rounded_borders": invalid, "diagnostics_in_cycle": invalid, "diagnostics_in_focus": invalid, "revoke_sudo_on_exit": invalid}))
                    args = asmond.build_parser().parse_args(["--mock"])
                    self.assertTrue(args.rounded_borders)
                    self.assertTrue(args.diagnostics_in_cycle)
                    self.assertTrue(args.diagnostics_in_focus)
                    self.assertFalse(args.revoke_sudo_on_exit)
                for enabled in (False, True):
                    defaults.rounded_borders = enabled
                    defaults.diagnostics_in_cycle = enabled
                    defaults.diagnostics_in_focus = enabled
                    defaults.revoke_sudo_on_exit = enabled
                    self.assertIsNone(asmond_settings.save_settings(path, defaults, asmond.settings_schema()))
                    restored = asmond.build_parser().parse_args(["--mock"])
                    self.assertIs(restored.rounded_borders, enabled)
                    self.assertIs(restored.diagnostics_in_cycle, enabled)
                    self.assertIs(restored.diagnostics_in_focus, enabled)
                    self.assertIs(restored.revoke_sudo_on_exit, enabled)

    def test_b_cycles_three_or_four_views_and_preserves_the_preference(self):
        runner = support.ProcessLoopFixtures()
        for enabled, expected in (
            (True, ["battery", "usb", "cable", "diagnostics", "battery"]),
            (False, ["battery", "usb", "cable", "battery", "usb"]),
        ):
            result = runner.run_process_loop([{"key": ord("b")}] * 4 + [{"key": ord("q")}], initial={"diagnostics_in_cycle": enabled})
            self.assertEqual([s["charge_panel"] for s in result["states"]], expected)
            self.assertIs(result["args"].diagnostics_in_cycle, enabled)
        self.assertEqual(asmond.cycle_charge_panel("battery", -1, False), "cable")
        self.assertEqual(asmond.cycle_charge_panel("diagnostics", -1, False), "cable")
        self.assertEqual(asmond.cycle_charge_panel("diagnostics", 1, False), "battery")

    def test_menu_toggles_save_and_leave_active_diagnostics_without_changing_tailor(self):
        keys = self.menu_keys("rounded_borders") + [ord("m")]
        keys += self.menu_keys("diagnostics_in_cycle", asmond.curses.KEY_LEFT, current="rounded_borders") + [asmond.curses.KEY_LEFT] * 2 + [ord("m"), ord("b"), ord("q")]
        custom = {"cell_1": {"panel": "port_diagnostics", "detail": "normal"}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            result = support.ProcessLoopFixtures().run_process_loop(
                [{"key": key} for key in keys], persist_path=path,
                initial={"charge_panel": "diagnostics", "custom_layout": custom},
            )
            saved = asmond_settings.load_settings(path, asmond.settings_schema())
        self.assertFalse(saved["rounded_borders"])
        self.assertFalse(saved["diagnostics_in_cycle"])
        self.assertEqual(result["states"][-2]["charge_panel"], "cable")
        self.assertEqual(result["states"][-1]["charge_panel"], "battery")
        self.assertEqual(result["args"].custom_layout, custom)
        result["kill"].assert_not_called()

    def test_menu_charge_selection_skips_diagnostics_but_explicit_access_still_works(self):
        keys = self.menu_keys("charge_panel", asmond.curses.KEY_RIGHT) + [ord("m")]
        keys += self.menu_keys("port_diagnostics", current="charge_panel") + [ord("b"), ord("q")]
        result = support.ProcessLoopFixtures().run_process_loop(
            [{"key": key} for key in keys], initial={"diagnostics_in_cycle": False, "charge_panel": "cable"},
        )
        self.assertEqual(result["states"][len(self.menu_keys("charge_panel"))]["charge_panel"], "battery")
        self.assertEqual([s["charge_panel"] for s in result["states"][-2:]], ["diagnostics", "battery"])
        self.assertFalse(result["args"].diagnostics_in_cycle)
        restart = support.ProcessLoopFixtures().run_process_loop([{"key": ord("q")}], initial={"diagnostics_in_cycle": False, "charge_panel": "diagnostics"})
        self.assertEqual(restart["states"][0]["charge_panel"], "battery")

    def test_all_dashboard_layouts_and_overlays_receive_border_choice_without_theme_mutation(self):
        fixtures = support.LayoutFixtures()
        for rounded in (False, True):
            for layout in asmond.LAYOUTS:
                for overlay in ({}, {"help_visible": True}, {"menu_visible": True}, {"tailor_visible": True, "tailor_menu_visible": True} if layout == "custom" else {}):
                    with self.subTest(rounded=rounded, layout=layout, overlay=overlay):
                        args = fixtures.dashboard_args(layout)
                        args.rounded_borders = rounded
                        window = fixtures.RecordingWindow(61, 181)
                        with mock.patch.object(rendering, "draw_box") as box:
                            fixtures.draw_test_dashboard(window, args, **overlay)
                        self.assertTrue(box.called)
                        self.assertTrue(all(call.kwargs["rounded"] is rounded for call in box.call_args_list))
        palette = fixtures.dashboard_colors()
        original = dict(palette)
        data = fixtures.dashboard_data()
        args = fixtures.dashboard_args()
        args.rounded_borders = False
        with mock.patch.object(rendering, "draw_box") as box:
            asmond.draw_dashboard(fixtures.RecordingWindow(61, 181), None, *data[1:], palette, args, "waiting", "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery", 0, None, (), False, True, 0, False, False, 0, "", False)
        self.assertTrue(box.called)
        self.assertTrue(all(call.kwargs["rounded"] is False for call in box.call_args_list))
        self.assertEqual(palette, original)

    def test_inspector_uses_square_choice_and_fixed_diagnostics_and_liquid_warning_remain(self):
        keys = self.menu_keys("sources") + [27, ord("m"), ord("q")]
        result = support.ProcessLoopFixtures().run_process_loop([{"key": key} for key in keys], initial={"rounded_borders": False, "diagnostics_in_cycle": False})
        self.assertTrue(result["inspector_palettes"])
        self.assertTrue(all(p["rounded_borders"] is False for p in result["inspector_palettes"]))
        fixtures = support.LayoutFixtures()
        data = list(fixtures.dashboard_data())
        data[4].diagnostics[0].liquid_detected = True
        args = fixtures.dashboard_args("custom", custom_layout={"right_lower": {"panel": "port_diagnostics", "detail": "normal"}})
        args.diagnostics_in_cycle = False
        window = fixtures.RecordingWindow(61, 181)
        with mock.patch.object(rendering, "draw_box"):
            asmond.draw_dashboard(window, *data, fixtures.dashboard_colors(), args, "live", "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery", 0, None, (), False, False, 0, False, False, 0, "", False)
        self.assertIn("LIQUID REPORTED", window.rendered())
        # The independent Tailor diagnostics block is not disabled by a b-cycle preference.
        layout = asmond.dashboard_layout(61, 181, "custom", True, "hidden", args.custom_layout)
        self.assertEqual(layout.slot("right_lower").panel_id, "port_diagnostics")

    def test_navigation_hint_help_and_menu_values_follow_cycle_choice(self):
        for enabled, next_title in ((False, "Battery"), (True, "Port diag")):
            palette = dict(support.LayoutFixtures.dashboard_colors(), diagnostics_in_cycle=enabled)
            window = support.LayoutFixtures.RecordingWindow(61, 181)
            with mock.patch.object(rendering, "draw_box"):
                asmond.draw_charge_box(window, asmond.Rect(0, 0, 8, 90), "CABLE", "cable", palette)
            self.assertIn(f"b › {next_title}", window.rendered_row(0))
            window = support.LayoutFixtures.RecordingWindow(61, 181)
            with mock.patch.object(rendering, "draw_box"):
                nav = asmond.CategoryNavigation(asmond.HELP_CATEGORIES, category=4, in_content=True)
                asmond.draw_help_overlay(window, palette, nav)
            self.assertEqual("cycle Battery/Input/Cable/Port diagnostics" in window.rendered(), enabled)
            self.assertIn("cycle Battery/Input/Cable", window.rendered())
            args = support.LayoutFixtures.dashboard_args()
            args.diagnostics_in_cycle = enabled
            args.rounded_borders = enabled
            for name in ("rounded_borders", "diagnostics_in_cycle"):
                value = asmond.menu_value_text(name, args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery")
                expected = ("both" if enabled else "off") if name == "diagnostics_in_cycle" else ("on" if enabled else "off")
                self.assertEqual(value, expected)

    def test_four_diagnostic_placements_load_legacy_and_persist_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            with mock.patch.object(asmond, "SETTINGS_PATH", path):
                for old, expected in ((False, "off"), (True, "both")):
                    path.write_text(json.dumps({"diagnostics_in_cycle": old}))
                    self.assertEqual(asmond.diagnostics_placement(asmond.build_parser().parse_args(["--mock"])), expected)
                for mode, in_cycle, in_focus, label in (
                    ("off", False, False, "off"), ("focus", False, True, "Focus"),
                    ("cycle", True, False, "in b"), ("both", True, True, "both"),
                ):
                    path.write_text(json.dumps({"diagnostics_in_cycle": in_cycle, "diagnostics_in_focus": in_focus}))
                    args = asmond.build_parser().parse_args(["--mock"])
                    self.assertEqual(asmond.diagnostics_placement(args), mode)
                    self.assertEqual(asmond.menu_value_text("diagnostics_in_cycle", args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery"), label)
                    self.assertIsNone(asmond_settings.save_settings(path, args, asmond.settings_schema()))
                    restored = asmond.build_parser().parse_args(["--mock"])
                    self.assertIs(restored.diagnostics_in_cycle, in_cycle)
                    self.assertIs(restored.diagnostics_in_focus, in_focus)

    def test_focus_card_and_b_cycle_can_be_enabled_independently(self):
        fixtures = support.LayoutFixtures()
        for in_cycle, in_focus in ((False, False), (False, True), (True, False), (True, True)):
            result = support.ProcessLoopFixtures().run_process_loop(
                [{"key": ord("b")}] * 3 + [{"key": ord("q")}],
                initial={"diagnostics_in_cycle": in_cycle, "diagnostics_in_focus": in_focus},
            )
            self.assertEqual(any(state["charge_panel"] == "diagnostics" for state in result["states"]), in_cycle)
            args = fixtures.dashboard_args("focus")
            args.diagnostics_in_cycle, args.diagnostics_in_focus = in_cycle, in_focus
            window = fixtures.RecordingWindow(61, 100)
            fixtures.draw_test_dashboard(window, args)
            self.assertEqual("PORT DIAGNOSTICS" in window.rendered(), in_focus)

    def test_placement_menu_cycles_off_focus_in_b_both_and_wraps_backwards(self):
        keys = self.menu_keys("diagnostics_in_cycle", asmond.curses.KEY_RIGHT)
        keys += [asmond.curses.KEY_RIGHT] * 3 + [asmond.curses.KEY_LEFT, ord("m"), ord("q")]
        result = support.ProcessLoopFixtures().run_process_loop(
            [{"key": key} for key in keys], initial={"diagnostics_in_cycle": False, "diagnostics_in_focus": False},
        )
        changes = []
        for state in result["states"]:
            mode = asmond.diagnostics_placement(argparse.Namespace(**state))
            if not changes or changes[-1] != mode:
                changes.append(mode)
        self.assertEqual(changes, ["off", "focus", "cycle", "both", "off", "both"])


class SudoExitTests(support.IsolatedTestCase):
    def test_menu_option_toggles_and_persists_without_a_new_shortcut(self):
        keys = support.PreferenceFixtures.menu_keys("revoke_sudo_on_exit") + [ord("m"), ord("q")]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            result = support.ProcessLoopFixtures().run_process_loop(
                [{"key": key} for key in keys], persist_path=path,
                initial={"revoke_sudo_on_exit": False},
            )
            self.assertTrue(result["args"].revoke_sudo_on_exit)
            self.assertTrue(asmond_settings.load_settings(path, asmond.settings_schema())["revoke_sudo_on_exit"])
        result = support.ProcessLoopFixtures().run_process_loop(
            [{"key": key} for key in keys], initial={"revoke_sudo_on_exit": True},
        )
        self.assertFalse(result["args"].revoke_sudo_on_exit)
        args = result["args"]
        value = asmond.menu_value_text("revoke_sudo_on_exit", args, "soc", "cpu", "disk_read", "net_in", "rows", "hidden", "cpu", "battery")
        self.assertEqual(value, "off")

    def test_revocation_is_noninteractive_and_uses_only_the_current_timestamp(self):
        with mock.patch.object(asmond.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"", b"")) as run:
            self.assertIsNone(asmond.revoke_sudo_credentials())
        command = run.call_args.args[0]
        options = run.call_args.kwargs
        self.assertEqual(command, ["/usr/bin/sudo", "-k"])
        self.assertIs(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(options["env"]["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
        self.assertEqual(options["timeout"], asmond.SUDO_COMMAND_TIMEOUT)
        self.assertTrue(options["capture_output"])
        self.assertFalse(options["check"])

    def test_revocation_failures_are_explicit(self):
        for result, expected in (
            (subprocess.CompletedProcess([], 1, b"", b"permission denied"), "permission denied"),
            (subprocess.CompletedProcess([], 2, b"", b""), "sudo exited with 2"),
            (subprocess.TimeoutExpired("sudo", 8), "may remain valid"),
            (OSError("fixture unavailable"), "fixture unavailable"),
        ):
            with self.subTest(result=result), mock.patch.object(asmond.subprocess, "run") as run:
                if isinstance(result, Exception):
                    run.side_effect = result
                else:
                    run.return_value = result
                self.assertIn(expected, asmond.revoke_sudo_credentials())

    @contextlib.contextmanager
    def dashboard(self, *, enabled=True, mock_mode=False, needs_sudo=True):
        args = argparse.Namespace(interval=.7, mock=mock_mode, history=None, revoke_sudo_on_exit=enabled)
        events = []
        session = mock.Mock()
        session.stop.side_effect = lambda: events.append("stop")
        session.revoke_sudo.side_effect = lambda: events.append("revoke")
        with (mock.patch.object(asmond, "DashboardSession", return_value=session),
              mock.patch.object(asmond, "powermetrics_needs_sudo", return_value=needs_sudo),
              mock.patch.object(asmond, "ensure_powermetrics_access", side_effect=lambda _: events.append("access")) as access,
              mock.patch.object(asmond.curses, "wrapper", side_effect=lambda *a: events.append("ui")) as wrapper):
            yield args, session, events, access, wrapper

    def test_dashboard_revokes_after_shutdown_and_returns_failure_when_it_cannot(self):
        for error in (None, "fixture timestamp still valid"):
            with self.subTest(error=error), self.dashboard() as (args, session, events, _, wrapper):
                def revoke():
                    events.append("revoke")
                    return error
                session.revoke_sudo.side_effect = revoke
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(asmond.run_dashboard(args), 1 if error else 0)
                self.assertEqual(events, ["access", "ui", "stop", "revoke"])
                wrapper.assert_called_once_with(asmond.run_curses, args, session)
                if error:
                    self.assertIn(error, stderr.getvalue())
                else:
                    self.assertEqual(stderr.getvalue(), "")

    def test_startup_screen_interrupt_and_shutdown_errors_still_attempt_safe_revocation(self):
        for where, error in (("access", SystemExit(1)), ("ui", asmond.curses.error("fixture screen setup")),
                             ("ui", KeyboardInterrupt()), ("stop", RuntimeError("fixture cleanup"))):
            with self.subTest(where=where), self.dashboard() as (args, session, events, access, wrapper):
                operation = {"access": access, "ui": wrapper, "stop": session.stop}[where]
                def fail(*_args):
                    events.append(where)
                    raise error
                operation.side_effect = fail
                with self.assertRaises(type(error)):
                    asmond.run_dashboard(args)
                self.assertEqual(events[-2:], ["stop", "revoke"])
                if where == "access":
                    wrapper.assert_not_called()

    def test_unconfirmed_shutdown_fails_without_revoke_enabled(self):
        with self.dashboard(enabled=False) as (args, session, _, _, _):
            session.stop.side_effect = lambda: False
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(asmond.run_dashboard(args), 1)
            self.assertIn("shutdown incomplete", err.getvalue())
            session.revoke_sudo.assert_not_called()

    def test_disabled_mock_and_root_sessions_do_not_revoke(self):
        for options in ({"enabled": False}, {"mock_mode": True}, {"needs_sudo": False}):
            with self.subTest(options=options), self.dashboard(**options) as (args, session, events, _, _):
                self.assertEqual(asmond.run_dashboard(args), 0)
                session.revoke_sudo.assert_not_called()
                self.assertEqual(events[-1], "stop")

    def test_non_dashboard_dispatch_does_not_use_tui_exit_policy(self):
        from asmond_app import asmond_record
        with (mock.patch.object(asmond, "load_settings", return_value={"revoke_sudo_on_exit": True}),
              mock.patch.object(asmond, "run_dashboard") as dashboard,
              mock.patch.object(asmond, "run_probe", return_value=0) as probe,
              mock.patch.object(asmond_record, "run_record", return_value=0) as record):
            self.assertEqual(asmond.main(["probe", "--mock"]), 0)
            self.assertEqual(asmond.main(["record", "--mock"]), 0)
            probe.assert_called_once()
            record.assert_called_once()
            dashboard.assert_not_called()

    def test_session_refuses_revocation_until_both_privileged_users_are_confirmed_stopped(self):
        session = asmond.DashboardSession(.7, False, asmond.History(20), services=asmond.dashboard_services())
        keeper = mock.Mock()
        session.sudo_keeper = keeper
        with mock.patch.object(asmond, "revoke_sudo_credentials", return_value=None) as revoke:
            keeper.stop.return_value = False
            self.assertIn("keepalive did not stop", session.revoke_sudo())
            keeper.stop.side_effect = OSError("fixture wait failed")
            self.assertIn("keepalive shutdown failed", session.revoke_sudo())
            keeper.stop.side_effect = None
            keeper.stop.return_value = True
            for kind in ("stream", "worker"):
                setattr(session.sampler, kind, object())
                self.assertIn("sampler shutdown was not confirmed", session.revoke_sudo())
                setattr(session.sampler, kind, None)
            revoke.assert_not_called()
            self.assertIsNone(session.revoke_sudo())
            revoke.assert_called_once()
            keeper.stop.assert_called_with(timeout=asmond.SUDO_COMMAND_TIMEOUT + 1)

    def test_keepalive_noninteractive_success_and_failure_keep_no_finished_child(self):
        for code, stderr, expected in ((0, b"", (True, "")), (1, b"not cached", (False, "not cached")),
                                       (2, b"", (False, "sudo exited with 2"))):
            with self.subTest(code=code):
                proc = mock.Mock(returncode=code)
                proc.communicate.return_value = (None, stderr)
                with mock.patch.object(asmond.subprocess, "Popen", return_value=proc) as popen:
                    keeper = asmond.SudoKeeper()
                    self.assertEqual(keeper._refresh(), expected)
                self.assertIsNone(keeper.process)
                self.assertEqual(popen.call_args.args[0], [asmond.SUDO_PATH, "-n", "-v"])
                self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(popen.call_args.kwargs["env"]["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
                proc.communicate.assert_called_once_with(timeout=asmond.SUDO_COMMAND_TIMEOUT)

    def test_exited_reader_cannot_hide_a_still_running_privileged_sampler(self):
        session = asmond.DashboardSession(.7, False, asmond.History(20), services=asmond.dashboard_services())
        stream = asmond.PowerMetricsStream(700, include_temperatures=False)
        proc = mock.Mock(returncode=None)
        proc.poll.return_value = None
        stream.proc = proc
        session.sampler.stream = stream
        session.sudo_keeper = mock.Mock()
        session.sudo_keeper.stop.return_value = True
        with (mock.patch.object(stream, "stop") as stop,
              mock.patch.object(asmond, "revoke_sudo_credentials", return_value=None) as revoke):
            session.stop()
            self.assertTrue(session.sampler.retiring)
            self.assertIs(session.sampler.stream, stream)
            self.assertIn("sampler shutdown was not confirmed", session.revoke_sudo())
            revoke.assert_not_called()
            proc.poll.return_value = 0
            session.stop()
            self.assertIsNone(session.sampler.stream)
            self.assertFalse(session.sampler.retiring)
            self.assertIsNone(session.revoke_sudo())
            self.assertEqual(stop.call_count, 2)
            revoke.assert_called_once()

    def test_keepalive_launch_failure_and_unused_stop(self):
        keeper = asmond.SudoKeeper()
        with mock.patch.object(asmond.subprocess, "Popen", side_effect=OSError("fixture missing sudo")):
            self.assertEqual(keeper._refresh(), (False, "fixture missing sudo"))
        self.assertTrue(keeper.stop())
        with mock.patch.object(asmond, "powermetrics_needs_sudo", return_value=False), mock.patch.object(asmond.threading, "Thread") as thread:
            keeper.start()
        thread.assert_not_called()

    def test_timeout_cannot_release_ownership_or_revoke_ahead_of_a_late_refresh(self):
        waiting, release = threading.Event(), threading.Event()
        events = []
        proc = mock.Mock(returncode=None)
        proc.communicate.side_effect = subprocess.TimeoutExpired("sudo", 8)
        def wait_for_child(*_args, **_kwargs):
            waiting.set()
            release.wait(3)
            events.append("child exited")
            proc.returncode = 0
            return 0
        proc.wait.side_effect = wait_for_child
        session = asmond.DashboardSession(.7, False, asmond.History(20), services=asmond.dashboard_services())
        keeper = session.sudo_keeper
        original_stop = keeper.stop
        with (mock.patch.object(asmond.subprocess, "Popen", return_value=proc) as popen,
              mock.patch.object(asmond, "powermetrics_needs_sudo", return_value=True),
              mock.patch.object(asmond, "revoke_sudo_credentials", side_effect=lambda: events.append("revoked")) as revoke):
            try:
                keeper.start()
                self.assertTrue(waiting.wait(1))
                self.assertFalse(original_stop(timeout=.01))
                self.assertIs(keeper.process, proc)
                with mock.patch.object(keeper, "stop", side_effect=lambda timeout: original_stop(.01)):
                    self.assertIn("not revoked", session.revoke_sudo())
                revoke.assert_not_called()
                release.set()
                self.assertTrue(original_stop(timeout=1))
                self.assertIsNone(session.revoke_sudo())
                self.assertEqual(events, ["child exited", "revoked"])
                popen.assert_called_once()
            finally:
                release.set()
                self.assertTrue(original_stop(timeout=1))

    def test_failed_child_wait_retains_process_even_after_keepalive_thread_exits(self):
        keeper = asmond.SudoKeeper()
        proc = mock.Mock(returncode=None)
        proc.communicate.side_effect = OSError("fixture communication failure")
        proc.poll.return_value = None
        proc.wait.side_effect = OSError("fixture wait failure")
        with mock.patch.object(asmond.subprocess, "Popen", return_value=proc) as popen:
            keeper._run()
        popen.assert_called_once()
        self.assertIs(keeper.process, proc)
        self.assertIn("wait failure", keeper.last_error)
        self.assertFalse(keeper.stop())
        proc.poll.return_value = 0
        self.assertTrue(keeper.stop())

    def test_late_gpu_probe_worker_blocks_revocation_until_shutdown_is_confirmed(self):
        entered, release = threading.Event(), threading.Event()
        events = []
        def late_probe():
            entered.set()
            release.wait(3)
            events.append("probe finished")
        class SlowWorker(threading.Thread):
            def join(self, timeout=None):
                self.requested_timeout = timeout
                super().join(timeout=min(timeout or 0, .01))
        session = asmond.DashboardSession(.7, False, asmond.History(20), services=asmond.dashboard_services())
        session.sudo_keeper = mock.Mock()
        session.sudo_keeper.stop.return_value = True
        worker = SlowWorker(target=late_probe)
        session.side_workers.append(worker)
        with mock.patch.object(asmond, "revoke_sudo_credentials", side_effect=lambda: events.append("revoked")) as revoke:
            try:
                worker.start()
                self.assertTrue(entered.wait(1))
                session.stop()
                self.assertEqual(worker.requested_timeout, 2.5)
                self.assertEqual(session.side_workers, [worker])
                self.assertIn("side worker shutdown was not confirmed", session.revoke_sudo())
                revoke.assert_not_called()
                release.set()
                threading.Thread.join(worker, timeout=1)
                session.stop()
                self.assertFalse(session.side_workers)
                self.assertIsNone(session.revoke_sudo())
                self.assertEqual(events, ["probe finished", "revoked"])
            finally:
                release.set()
                threading.Thread.join(worker, timeout=1)
                session.stop()
