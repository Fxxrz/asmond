"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
import time
from dataclasses import replace
from unittest import mock
from tests.asmond_test_support import asmond, asmond_ports


class ProcessRunLoopSafetyTests(support.ProcessLoopFixtures, support.IsolatedTestCase):



    def test_silent_side_reader_expires_without_clock_gap_and_recovers(self):
        def update(at, cpu, swap, disk):
            return asmond.SideMetricsUpdate(
                memory=asmond.MemoryStats(total_bytes=1024, swap_used_bytes=swap),
                cpu_usage_pct=cpu, cpu_sampled_at=at,
                io_stats=asmond.IoStats(disk_read_bps=disk), io_sampled_at=at,
                processes=self.process_rows(), recovered=["vm", "cpu", "io", "ps"],
                source_times=dict.fromkeys(("vm", "cpu", "io", "ps"), at),
            )
        frames = [{"at": at, "sample": asmond.MetricSample(
            telemetry_source="intel", cpu_power_mw=1000, cpu_usage_pct=15,
            cpu_usage_source="powermetrics", received_at=at,
        )} for at in range(100, 113)]
        frames[0]["update"] = update(100, 80, 50, 123)
        frames[9]["update"] = update(100, 99, 999, 999)  # Completed late; never freshen on receipt.
        frames[10]["update"] = update(110, 35, 60, 400)
        frames[-1]["key"] = ord("q")
        result = self.run_process_loop(frames, initial={"interval": 1, "custom_layout": {
            "cell_1": {"panel": "process", "detail": "detail"},
            "cell_2": {"panel": "ram", "detail": "detail"},
            "cell_3": {"panel": "io", "detail": "normal"},
        }})
        self.assertEqual(result["side_observations"][0][:4], (80, "mach", 50, 2))
        for index in (7, 8, 9):
            self.assertEqual(result["side_observations"][index][:4], (15, "powermetrics", None, 0))
            self.assertIsNone(result["views"][index]["io_read"])
            self.assertTrue({"vm:stale", "cpu:stale", "ps:stale", "io:stale"}.issubset(result["views"][index]["side_warnings"]))
        self.assertEqual(result["side_observations"][10][:4], (35, "mach", 60, 2))
        self.assertEqual(result["views"][10]["io_read"], 400)
        self.assertFalse(result["views"][10]["side_warnings"])
        self.assertFalse(any("clock gap" in state["status"] for state in result["states"]))

    def test_clock_gap_discards_previous_stream_and_side_updates(self) -> None:
        old_update = asmond.SideMetricsUpdate(
            io_stats=asmond.IoStats(disk_read_bps=123.0), processes=self.process_rows(),
        )
        with mock.patch.object(asmond.SSD_TEMPS, "invalidate") as invalidate_storage:
            result = self.run_process_loop([
                {"update": old_update},
                {"wall_jump": 20.0, "update": old_update, "sample": asmond.MetricSample(cpu_power_mw=5000.0)},
                {"sample": asmond.MetricSample(cpu_power_mw=700.0),
                 "update": asmond.SideMetricsUpdate(io_stats=asmond.IoStats(), observation_epoch=1)},
                {"key": ord("q"), "update": asmond.SideMetricsUpdate(
                    io_stats=asmond.IoStats(disk_read_bps=50.0), observation_epoch=1,
                )},
            ])
            invalidate_storage.assert_called_once()
        self.assertIsNotNone(result["telemetry"][0][0])
        self.assertEqual(result["telemetry"][0][2:], (123.0, 2, 0))
        self.assertEqual(result["telemetry"][1:], [
            (None, None, None, 0, 1),
            (700.0, 700.0, None, 0, 1),
            (700.0, 700.0, 50.0, 0, 1),
        ])
        self.assertTrue(result["states"][1]["status"].startswith("clock gap"))

    def test_charge_failure_and_gap_mark_liquid_as_last_reported_until_explicit_clear(self) -> None:
        def reading(state, *, epoch=0, port="USB-C 1"):
            return asmond.SideMetricsUpdate(
                battery=asmond.BatteryStats(power_mw=-40000),
                usb_c=asmond.UsbCStats(system_power_w=27, diagnostics=[
                    asmond_ports.diagnostic_snapshot(port, port, {"LDCM_LiquidDetected": state}),
                ]),
                observation_epoch=epoch, recovered=["ioreg"],
            )

        result = self.run_process_loop([
            {"update": reading(True)},
            {"update": asmond.SideMetricsUpdate(warnings=["ioreg:TimeoutExpired"])},
            {"update": reading(None, port="USB-C 2")},
            {"wall_jump": 25, "update": reading(False)},
            {"update": reading(False, epoch=1), "key": ord("q")},
        ])
        self.assertEqual(result["charge_observations"], [
            (-40000, 27, "LIQUID REPORTED: USB-C 1"),
            (None, None, "LIQUID LAST REPORTED: USB-C 1"),
            (-40000, 27, "LIQUID LAST REPORTED: USB-C 1"),
            (None, None, "LIQUID LAST REPORTED: USB-C 1"),
            (-40000, 27, ""),
        ])

    def test_aged_charge_snapshot_never_appears_as_a_live_reading(self) -> None:
        port = asmond_ports.diagnostic_snapshot("USB-C 1", "USB-C 1", {"LDCM_LiquidDetected": True})
        result = self.run_process_loop([{
            "update": asmond.SideMetricsUpdate(
                battery=asmond.BatteryStats(power_mw=-40000),
                usb_c=asmond.UsbCStats(system_power_w=27, diagnostics=[port],
                                       sampled_at=time.monotonic() - asmond.CHARGE_DATA_MAX_AGE - 1),
            ),
            "key": ord("q"),
        }])
        self.assertEqual(result["charge_observations"], [(None, None, "LIQUID LAST REPORTED: USB-C 1")])

    def test_failed_side_readers_clear_live_values_and_keep_native_cpu_fallback(self) -> None:
        native = asmond.MetricSample(telemetry_source="intel", cpu_usage_pct=24, cpu_usage_source="powermetrics")
        result = self.run_process_loop([
            {"sample": native, "update": asmond.SideMetricsUpdate(
                cpu_usage_pct=80, processes=self.process_rows(), memory=asmond.MemoryStats(swap_used_bytes=50),
            )},
            {"sample": replace(native, cpu_usage_pct=24, cpu_usage_source="powermetrics"),
             "update": asmond.SideMetricsUpdate(warnings=["cpu:OSError", "vm:OSError", "ps:OSError"])},
            {"update": asmond.SideMetricsUpdate(recovered=["cpu", "vm", "ps"], processes=self.process_rows(),
                                               memory=asmond.MemoryStats(swap_used_bytes=0))},
            {"update": asmond.SideMetricsUpdate(cpu_usage_pct=0, recovered=["cpu"]), "key": ord("q")},
        ])
        # A retained native fallback stays live, but a failed Mach read is a
        # history gap rather than another measurement of that fallback.
        self.assertEqual(result["side_observations"], [
            (80, "mach", 50, 2, 80), (24, "powermetrics", None, 0, None),
            (24, "powermetrics", 0, 2, None), (0, "mach", 0, 2, 0),
        ])

    def test_gpu_sort_preference_survives_startup_worker_delay_and_temporary_loss(self) -> None:
        result = self.run_process_loop([
            {"key": ord("t")},
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows())},
            {"update": self.gpu_update(include_rows=False)},
            {"update": asmond.SideMetricsUpdate(process_gpu_pcts={})},
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows())},
            {"update": self.gpu_update(include_rows=False)},
            {"key": ord("q")},
        ])
        self.assertEqual([frame["sort"] for frame in result["rendered"]], ["cpu", "cpu", "gpu", "cpu", "cpu", "gpu", "gpu"])
        self.assertEqual(result["saved"], ["gpu", "gpu"])
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_gpu_observation_never_follows_a_reused_pid(self):
        old = self.process_rows(gpu=True)[1]
        replacement = replace(old, start_time="Tue Oct 20 10:03:00 2026", gpu_pct=None)
        with mock.patch.object(asmond.PROCESS_GPU_PROBE_STATE, "can_probe", return_value=True), \
             mock.patch.object(asmond, "read_processes", side_effect=[[old], [replacement]]), \
             mock.patch.object(asmond, "read_process_gpu_pcts", return_value={old.pid: 90.0}):
            self.assertEqual(asmond.read_identified_process_gpu_pcts(), {})
        with mock.patch.object(asmond.PROCESS_GPU_PROBE_STATE, "can_probe", return_value=True), \
             mock.patch.object(asmond, "read_processes", side_effect=[[old], [old]]), \
             mock.patch.object(asmond, "read_process_gpu_pcts", return_value={old.pid: 90.0}):
            self.assertEqual(asmond.read_identified_process_gpu_pcts(), {asmond.gpu_process_identity(old): 90.0})
        result = self.run_process_loop([
            {"update": self.gpu_update()},
            {"update": asmond.SideMetricsUpdate(processes=[replacement]), "key": ord("q")},
        ])
        self.assertEqual([frame["sort"] for frame in result["rendered"]], ["gpu", "cpu"])
        self.assertIsNone(replacement.gpu_pct)

    def test_power_sort_loss_cancels_pending_term_and_preserves_preference(self):
        rows = self.process_rows()
        rows[0].cpu_power_mw, rows[1].cpu_power_mw = 1000, 2000
        result = self.run_process_loop([
            {"update": asmond.SideMetricsUpdate(processes=rows), "key": ord("k")},
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows())},
            {"key": ord("q")},
        ], preferred="power")
        self.assertEqual(result["rendered"][0]["sort"], "power")
        self.assertEqual(result["rendered"][1]["sort"], "cpu")
        self.assertIsNone(result["rendered"][1]["pending"])
        self.assertEqual(result["saved"], ["power"])
        result["kill"].assert_not_called()

    def test_power_column_too_narrow_blocks_term_but_keeps_polling(self):
        rows = self.process_rows()
        rows[0].cpu_power_mw = 1000
        result = self.run_process_loop([
            {"size": (61, 150), "update": asmond.SideMetricsUpdate(processes=rows), "key": ord("k")},
            {"key": ord("k")},
            {"key": ord("q")},
        ], preferred="power")
        self.assertTrue(all(frame["poll_processes"] for frame in result["rendered"]))
        self.assertTrue(all(frame["pending"] is None for frame in result["rendered"]))
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_effective_sort_change_resets_cursor_and_pending_term(self) -> None:
        result = self.run_process_loop([
            {"update": self.gpu_update(), "key": asmond.curses.KEY_DOWN},
            {"key": ord("k")},
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows(), process_gpu_pcts={}), "key": ord("k")},
            {"key": ord("q")},
        ])
        self.assertEqual(result["rendered"][1]["selected"], 1)
        self.assertEqual(result["rendered"][2], {
            "sort": "cpu", "selected": 0, "pending": None, "poll_processes": True,
        })
        self.assertEqual(result["rendered"][3]["pending"], 12001)
        self.assertEqual(result["read"].call_count, 2)
        self.assertEqual(result["saved"], ["gpu"])
        result["kill"].assert_not_called()

    def test_columns_gpu_table_too_narrow_blocks_term_but_keeps_polling(self) -> None:
        result = self.run_process_loop([
            {"size": (61, 150), "update": self.gpu_update(), "key": ord("k")},
            {"key": ord("k")},
            {"key": ord("q")},
        ])
        self.assertTrue(all(frame["poll_processes"] for frame in result["rendered"]))
        self.assertTrue(all(frame["pending"] is None for frame in result["rendered"]))
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_expired_term_hint_disappears_even_without_another_key(self):
        start = 100.0
        result = self.run_process_loop([
            {"at": start, "update": asmond.SideMetricsUpdate(processes=self.process_rows(), source_times={"ps": start}), "key": ord("k")},
            {"at": start + 1}, {"at": start + 3.1}, {"at": start + 3.2, "key": ord("q")},
        ], preferred="cpu", initial={"interval": 2})
        self.assertIn("within 3s", result["states"][1]["status"])
        self.assertNotIn("press k again", result["states"][2]["status"])
        self.assertIsNone(result["rendered"][2]["pending"])
        result["kill"].assert_not_called()

    def test_resize_hidden_process_table_cancels_pending_term_before_return(self) -> None:
        result = self.run_process_loop([
            {"update": self.gpu_update(), "key": ord("k")},
            {"size": (61, 150)},
            {"size": (61, 180), "key": ord("k")},
            {"key": ord("q")},
        ])
        self.assertIsNone(result["rendered"][1]["pending"])
        self.assertIsNone(result["rendered"][2]["pending"])
        self.assertEqual(result["rendered"][3]["pending"], 12002)
        self.assertEqual(result["read"].call_count, 2)
        result["kill"].assert_not_called()

    def test_columns_table_below_cpu_width_disables_polling_and_term(self) -> None:
        result = self.run_process_loop([
            {"size": (61, 90), "update": asmond.SideMetricsUpdate(processes=self.process_rows()), "key": ord("k")},
            {"key": ord("k")},
            {"key": ord("q")},
        ])
        self.assertTrue(all(not frame["poll_processes"] for frame in result["rendered"]))
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_term_targets_same_effective_order_as_rendered_gpu_or_cpu_table(self) -> None:
        for gpu, expected_sort, expected_pid in ((True, "gpu", 12002), (False, "cpu", 12001)):
            with self.subTest(gpu=gpu):
                result = self.run_process_loop([
                    {"update": self.gpu_update() if gpu else asmond.SideMetricsUpdate(processes=self.process_rows()), "key": ord("k")},
                    {"key": ord("k")},
                    {"key": ord("q")},
                ])
                self.assertTrue(all(frame["sort"] == expected_sort for frame in result["rendered"]))
                result["kill"].assert_called_once_with(expected_pid, asmond.signal.SIGTERM)
                self.assertEqual(result["saved"], ["gpu"])

    def test_sort_arrow_starts_from_visible_fallback_column(self) -> None:
        result = self.run_process_loop([
            {"update": asmond.SideMetricsUpdate(processes=self.process_rows()), "key": asmond.curses.KEY_RIGHT},
            {"key": ord("q")},
        ])
        self.assertEqual([frame["sort"] for frame in result["rendered"]], ["cpu", "ram"])
        self.assertEqual(result["saved"], ["ram", "ram"])
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_waiting_dashboard_does_not_allow_invisible_process_term(self) -> None:
        result = self.run_process_loop([
            {"update": self.gpu_update(), "key": ord("k")},
            {"key": ord("k")},
            {"key": ord("q")},
        ], with_sample=False)
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_terminal_too_small_pauses_hidden_workers_and_blocks_term(self) -> None:
        result = self.run_process_loop([
            {"size": (23, 180), "update": self.gpu_update(), "key": ord("k")},
            {"key": ord("k")},
            {"size": (24, 180), "key": ord("q")},
        ], initial={"layout": "full", "process_panel": "left", "show_io": True})
        self.assertEqual([frame["poll_processes"] for frame in result["rendered"]], [False, False, True])
        # Full/left replaces the load region; no Disk/Net pixels are visible at either size.
        self.assertEqual([frame["poll_io"] for frame in result["states"]], [False, False, False])
        result["read"].assert_not_called()
        result["kill"].assert_not_called()

    def test_modal_overlays_cancel_pending_term_and_block_hidden_actions(self) -> None:
        for toggle in ("?", "m", "T"):
            with self.subTest(toggle=toggle):
                result = self.run_process_loop([
                    {"update": self.gpu_update(), "key": ord("k")},
                    {"key": ord(toggle)},
                    {"key": ord("k")},
                    {"key": ord(toggle)},
                    {"key": ord("k")},
                    {"key": ord("q")},
                ])
                self.assertEqual(result["rendered"][1]["pending"], 12002)
                self.assertIsNone(result["rendered"][2]["pending"])
                self.assertIsNone(result["rendered"][4]["pending"])
                self.assertEqual(result["rendered"][5]["pending"], 12002)
                self.assertEqual(result["read"].call_count, 2)
                result["kill"].assert_not_called()
