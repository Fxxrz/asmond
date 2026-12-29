"""Domain tests with shared default-deny fixture ownership."""
from asmond_app import asmond_rendering as rendering
from tests import asmond_test_support as support
import argparse
import plistlib
import queue
import subprocess
import threading
import time
from unittest import mock
from tests.asmond_test_support import asmond, asmond_cpu, asmond_metrics_memory, asmond_system


class SwapParsingTests(support.IsolatedTestCase):
    def test_parse_swapusage_megabytes(self) -> None:
        total, used, free = asmond.parse_swapusage(
            "total = 2048.00M  used = 1024.00M  free = 1024.00M  (encrypted)"
        )
        self.assertEqual(total, 2 * 1024**3)
        self.assertEqual(used, 1024**3)
        self.assertEqual(free, 1024**3)

    def test_parse_swapusage_gigabytes(self) -> None:
        total, used, free = asmond.parse_swapusage(
            "vm.swapusage: total = 4.00G  used = 1.30G  free = 2.70G  (encrypted)"
        )
        self.assertEqual(total, 4 * 1024**3)
        self.assertEqual(used, int(1.30 * 1024**3))
        self.assertEqual(free, int(2.70 * 1024**3))

    def test_parse_swapusage_decimal_comma(self) -> None:
        total, used, free = asmond.parse_swapusage(
            "total = 4,00G  used = 1,30G  free = 2,70G  (encrypted)"
        )
        self.assertEqual(total, 4 * 1024**3)
        self.assertEqual(used, int(1.30 * 1024**3))
        self.assertEqual(free, int(2.70 * 1024**3))


class IoStatsTests(support.IsolatedTestCase):
    def test_counter_reset_preserves_other_channels_and_recovers(self) -> None:
        before = asmond.IoSnapshot(timestamp=10, disk_read_bytes=100, disk_write_bytes=20, net_in_bytes=5)
        reset = asmond.IoSnapshot(timestamp=12, disk_read_bytes=1, disk_write_bytes=20, net_in_bytes=15)
        stats = asmond.io_stats_from_snapshots(before, reset)
        self.assertIsNone(stats.disk_read_bps)
        self.assertEqual(stats.disk_write_bps, 0)
        self.assertEqual(stats.net_in_bps, 5)
        self.assertIsNone(asmond.io_stats_from_snapshots(reset, reset).net_in_bps)
        next_sample = asmond.IoSnapshot(timestamp=14, disk_read_bytes=5, disk_write_bytes=20, net_in_bytes=15)
        self.assertEqual(asmond.io_stats_from_snapshots(reset, next_sample).disk_read_bps, 2)

    def test_io_stats_keeps_disk_read_and_write_separate(self) -> None:
        previous = asmond.IoSnapshot(timestamp=10.0, disk_read_bytes=1000, disk_write_bytes=2000)
        current = asmond.IoSnapshot(timestamp=12.0, disk_read_bytes=5000, disk_write_bytes=3000)
        stats = asmond.io_stats_from_snapshots(previous, current)
        self.assertEqual(stats.disk_read_bps, 2000)
        self.assertEqual(stats.disk_write_bps, 500)
        self.assertEqual(stats.disk_bps, 2500)

    def test_read_network_bytes_ignores_virtual_and_duplicate_interfaces(self) -> None:
        text = """Name  Mtu   Network     Address            Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll
lo0   16384 <Link#1>    00:00:00:00:00:00  1     0     100    1     0     200    0
en0   1500  <Link#4>    aa:bb:cc:dd:ee:ff  10    0     1000   20    0     2000   0
en0   1500  <Link#4>    aa:bb:cc:dd:ee:ff  10    0     9999   20    0     9999   0
utun0 1380  <Link#9>    00:00:00:00:00:00  1     0     300    1     0     400    0
"""

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, text.encode(), b"")

        self.assertEqual(asmond_metrics_memory.read_network_bytes(run=fake_run), (1000, 2000))

    def test_network_addressless_link_does_not_hide_other_interfaces(self) -> None:
        # Ventura on the third Intel Air omits Address for XHC20, leaving ten
        # fields. Nonzero counters ensure their columns are still read correctly.
        text = """Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll
XHC20* 0 <Link#4> 3 0 123 4 0 456 0
en0 1500 <Link#5> 00:00:00:00:00:01 5 0 1000 6 0 2000 0
"""
        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, text.encode(), b"")
        entries = asmond_metrics_memory.read_network_entries(run)
        self.assertEqual(entries[("XHC20", "<Link#4>", "")], (123, 456))
        self.assertEqual(entries[("en0", "<Link#5>", "00:00:00:00:00:01")], (1000, 2000))
        self.assertEqual(asmond_metrics_memory.read_network_bytes(run), (1123, 2456))

    def test_network_addressless_link_keeps_zero_and_rejects_malformed_counters(self) -> None:
        for row, expected in (
            ("XHC20* 0 <Link#4> 0 0 0 0 0 0 0", (0, 0)),
            ("XHC20* 0 <Link#4> 0 0 - 0 0 0 0", None),
            ("XHC20* 0 <Link#4> 0 0 0 0 0 -1 0", None),
            ("XHC20* 0 <Link#4> 0 0 0 0 0 18446744073709551616 0", None),
            ("XHC20* 0 <Link#4> 0 0 0 0 0 0", None),
            ("en0 1500 <Link#5> 00:00:00:00:00:01 5 0 1000 6 0 2000", None),
        ):
            with self.subTest(row=row):
                data = ("header\n" + row + "\n").encode()
                def run(command, **kwargs):
                    return subprocess.CompletedProcess(command, 0, data, b"")
                if expected is None:
                    with self.assertRaises(RuntimeError):
                        asmond_metrics_memory.read_network_bytes(run)
                else:
                    self.assertEqual(asmond_metrics_memory.read_network_bytes(run), expected)

    def test_read_disk_counters_uses_ioreg_plist_statistics(self) -> None:
        payload = [
            {
                "IOObjectClass": "IOBlockStorageDriver",
                "Statistics": {
                    "Bytes (Read)": 4096,
                    "Bytes (Write)": 8192,
                },
            }
        ]

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, plistlib.dumps(payload), b"")

        self.assertEqual(asmond_metrics_memory.read_disk_counters(run=fake_run), (4096, 8192))

    def test_live_io_rebaselines_changed_source_sets_without_losing_the_other_group(self) -> None:
        def read(now, disks, address, net_bytes):
            items = [
                {"IOObjectClass": "IOBlockStorageDriver", "IORegistryEntryID": key,
                 "Statistics": {"Bytes (Read)": reads, "Bytes (Write)": writes}}
                for key, reads, writes in disks
            ]
            netstat = f"header\nen0 1500 <Link#4> {address} 1 0 {net_bytes} 1 0 {net_bytes} 0\n"
            def run(command, **kwargs):
                payload = plistlib.dumps(items) if command[0] == asmond_system.IOREG_PATH else netstat.encode()
                return subprocess.CompletedProcess(command, 0, payload, b"")
            result = asmond_metrics_memory.read_io_snapshot(run)
            result.timestamp = result.disk_sampled_at = result.net_sampled_at = now
            return result

        first_mac = "00:00:00:00:00:01"
        other_mac = "00:00:00:00:00:02"
        original = read(10, [(1, 400, 150), (2, 160, 80)], first_mac, 10)
        detached = read(12, [(1, 600, 200)], first_mac, 20)
        self.assertEqual(asmond.io_stats_from_snapshots(original, detached), asmond.IoStats(None, None, 5, 5))
        replaced = read(14, [(1, 600, 220)], other_mac, 50)
        self.assertEqual(asmond.io_stats_from_snapshots(detached, replaced), asmond.IoStats(0, 10, None, None))
        attached = read(16, [(1, 700, 240), (3, 800, 180)], other_mac, 50)
        self.assertEqual(asmond.io_stats_from_snapshots(replaced, attached), asmond.IoStats(None, None, 0, 0))
        reset = read(18, [(3, 10, 200), (1, 1600, 280)], other_mac, 60)
        self.assertEqual(asmond.io_stats_from_snapshots(attached, reset), asmond.IoStats(None, 30, 5, 5))
        unidentified = read(20, [(0, 2000, 600)], other_mac, 60)
        still_unidentified = read(22, [(0, 2200, 620)], other_mac, 60)
        self.assertEqual(asmond.io_stats_from_snapshots(reset, unidentified), asmond.IoStats(None, None, 0, 0))
        self.assertEqual(asmond.io_stats_from_snapshots(unidentified, still_unidentified), asmond.IoStats(None, None, 0, 0))

    def test_io_readers_survive_partial_failure_with_independent_timing(self) -> None:
        def snapshot(counter, *, net_at=None, disk_at=None):
            calls = []
            def run(command, **_kwargs):
                calls.append(command[0])
                if command[0] == asmond_system.IOREG_PATH:
                    if disk_at is None:
                        return subprocess.CompletedProcess(command, 1, b"", b"")
                    payload = plistlib.dumps([{
                        "IOObjectClass": "IOBlockStorageDriver", "IORegistryEntryID": 17,
                        "Statistics": {"Bytes (Read)": counter, "Bytes (Write)": counter},
                    }])
                else:
                    if net_at is None:
                        return subprocess.CompletedProcess(command, 1, b"", b"")
                    payload = f"header\nen0 1500 <Link#4> 00:00:00:00:00:01 1 0 {counter} 1 0 {counter} 0\n".encode()
                return subprocess.CompletedProcess(command, 0, payload, b"")

            with mock.patch.object(asmond_metrics_memory.time, "monotonic", side_effect=[
                stamp for stamp in (net_at, disk_at) if stamp is not None
            ]):
                result = asmond_metrics_memory.read_io_snapshot(run)
            self.assertEqual(calls, [asmond_system.NETSTAT_PATH, asmond_system.IOREG_PATH])
            return result

        both = snapshot(100, net_at=10, disk_at=11)
        disk_only = snapshot(160, disk_at=13)
        self.assertEqual(disk_only.failed_readers, ("network",))
        self.assertEqual(asmond.io_stats_from_snapshots(both, disk_only), asmond.IoStats(30, 30, None, None))
        recovered = snapshot(180, net_at=14, disk_at=14.5)
        self.assertEqual(asmond.io_stats_from_snapshots(disk_only, recovered), asmond.IoStats(20 / 1.5, 20 / 1.5, None, None))
        net_only = snapshot(200, net_at=15)
        self.assertEqual(net_only.failed_readers, ("disk",))
        self.assertEqual(asmond.io_stats_from_snapshots(recovered, net_only), asmond.IoStats(None, None, 20, 20))
        missing = snapshot(220)
        self.assertEqual(set(missing.failed_readers), {"disk", "network"})
        self.assertEqual(asmond.io_stats_from_snapshots(net_only, missing), asmond.IoStats())
        delayed = snapshot(240, net_at=16, disk_at=22)
        self.assertEqual(asmond.io_stats_from_snapshots(recovered, delayed, max_gap_s=5), asmond.IoStats(None, None, 30, 30))

    def test_io_failures_raise_instead_of_becoming_zero_counters(self) -> None:
        def failed_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, b"", b"denied")

        with self.assertRaises(RuntimeError):
            asmond_metrics_memory.read_disk_counters(run=failed_run)
        with self.assertRaises(RuntimeError):
            asmond_metrics_memory.read_network_bytes(run=failed_run)

    def test_io_recovery_uses_last_valid_baseline(self) -> None:
        previous = asmond.IoSnapshot(timestamp=10.0, disk_read_bytes=1_000_000)
        recovered = asmond.IoSnapshot(timestamp=12.0, disk_read_bytes=1_001_000)
        stats = asmond.io_stats_from_snapshots(previous, recovered)
        self.assertEqual(stats.disk_read_bps, 500.0)


class SystemMetricsTests(support.IsolatedTestCase):
    def setUp(self):
        patcher = mock.patch.object(asmond.MemoryBandwidthSampler, "read", return_value=asmond.MemoryBandwidthStats())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cpu_usage_from_mach_snapshots_uses_user_system_and_nice(self) -> None:
        previous = asmond_cpu.CpuLoadSnapshot((100, 200, 300, 400))
        current = asmond_cpu.CpuLoadSnapshot((120, 230, 380, 410))
        self.assertAlmostEqual(asmond_cpu.cpu_usage_from_snapshots(previous, current) or 0.0, 42.85714, places=4)

    def test_cpu_usage_from_mach_snapshots_rejects_empty_or_wrapped_deltas(self) -> None:
        previous = asmond_cpu.CpuLoadSnapshot((100, 200, 300, 400))
        self.assertIsNone(asmond_cpu.cpu_usage_from_snapshots(previous, previous))
        self.assertIsNone(asmond_cpu.cpu_usage_from_snapshots(previous, asmond_cpu.CpuLoadSnapshot((99, 200, 300, 400))))

    def test_system_cpu_usage_overrides_only_intel_global_average(self) -> None:
        intel = asmond.MetricSample(telemetry_source="intel", cpu_usage_pct=90.0)
        apple = asmond.MetricSample(telemetry_source="apple", cpu_usage_pct=90.0)
        self.assertTrue(asmond.apply_system_cpu_usage(intel, 25.0))
        self.assertFalse(asmond.apply_system_cpu_usage(apple, 25.0))
        self.assertEqual(intel.cpu_usage_pct, 25.0)
        self.assertEqual(intel.cpu_usage_source, "mach")
        self.assertEqual(apple.cpu_usage_pct, 90.0)

    def test_history_latest_cpu_usage_can_follow_side_override(self) -> None:
        history = asmond.History(4)
        sample = asmond.MetricSample(telemetry_source="intel", cpu_usage_pct=90.0)
        history.add(sample)
        self.assertEqual(list(history.cpu_usage), [90.0])
        self.assertTrue(asmond.apply_system_cpu_usage(sample, 25.0))
        history.update_latest_cpu_usage(asmond.current_cpu_usage(sample))
        self.assertEqual(list(history.cpu_usage), [25.0])

    def test_side_poll_state_tracks_sampler_interval_and_revision(self) -> None:
        state = asmond.SideMetricsPollState()
        self.assertEqual(state.snapshot(), (False, False, 1.0, 0))
        state.update(True, False, 10.0)
        self.assertEqual(state.snapshot(), (True, False, 10.0, 1))
        state.update(True, False, 10.0)
        self.assertEqual(state.snapshot(), (True, False, 10.0, 1))
        state.update(True, True, 0.01)
        self.assertEqual(state.snapshot(), (True, True, 0.1, 2))

    def test_read_memory_stats_combines_vm_stat_pressure_and_swap(self) -> None:
        vm_stat = """Mach Virtual Memory Statistics: (page size of 4096 bytes)
Pages free:                               100.
Pages active:                             200.
Pages speculative:                         50.
Pages wired down:                          80.
Pages purgeable:                           10.
File-backed pages:                         60.
Pages occupied by compressor:              40.
"""
        pressure = "System-wide memory free percentage: 73%\n"
        swap = "total = 2.00G  used = 512.00M  free = 1.50G  (encrypted)\n"

        def fake_run(command, **kwargs):
            if command[:3] == [asmond_system.SYSCTL_PATH, "-n", "hw.memsize"]:
                return subprocess.CompletedProcess(command, 0, str(4096 * 1000).encode(), b"")
            if command == [asmond_system.SYSCTL_PATH, "-n", "kern.memorystatus_vm_pressure_level"]:
                return subprocess.CompletedProcess(command, 0, b"1\n", b"")
            if command == [asmond_system.VM_STAT_PATH]:
                return subprocess.CompletedProcess(command, 0, vm_stat.encode(), b"")
            if command == [asmond_system.MEMORY_PRESSURE_PATH]:
                return subprocess.CompletedProcess(command, 0, pressure.encode(), b"")
            if command[:3] == [asmond_system.SYSCTL_PATH, "-n", "vm.swapusage"]:
                return subprocess.CompletedProcess(command, 0, swap.encode(), b"")
            return subprocess.CompletedProcess(command, 1, b"", b"")

        stats = asmond_metrics_memory.read_memory_stats(run=fake_run)
        self.assertEqual(stats.total_bytes, 4096 * 1000)
        self.assertEqual(stats.free_bytes, 100 * 4096)
        self.assertEqual(stats.file_backed_bytes, 60 * 4096)
        self.assertEqual(stats.speculative_bytes, 50 * 4096)
        self.assertEqual(stats.used_bytes, 840 * 4096)
        self.assertEqual(stats.cached_bytes, 70 * 4096)
        self.assertEqual(stats.reclaimable_bytes, 170 * 4096)
        self.assertEqual(stats.active_bytes, 200 * 4096)
        self.assertEqual(stats.wired_bytes, 80 * 4096)
        self.assertEqual(stats.compressed_bytes, 40 * 4096)
        self.assertEqual(stats.system_free_pct, 73.0)
        self.assertEqual(stats.pressure_state, "Normal")
        self.assertEqual(stats.swap_used_bytes, 512 * 1024**2)

    def test_reclaim_does_not_count_speculative_file_cache_twice(self) -> None:
        for page_size in (4096, 16384):
            for speculative in (0, 8, 20):
                stats = asmond.MemoryStats(total_bytes=100 * page_size)
                asmond_metrics_memory.apply_vm_stat(stats, f"""Mach Virtual Memory Statistics: (page size of {page_size} bytes)
Pages free: 10.
Pages speculative: {speculative}.
File-backed pages: 20.
Pages purgeable: 3.
""")
                with self.subTest(page_size=page_size, speculative=speculative):
                    self.assertEqual(stats.free_bytes, 10 * page_size)
                    self.assertEqual(stats.cached_bytes, 23 * page_size)
                    # Moving a file-backed page onto the speculative queue
                    # cannot create another reclaimable physical page.
                    self.assertEqual(stats.reclaimable_bytes, 33 * page_size)
                    self.assertEqual(stats.physical_used_bytes, (90 - speculative) * page_size)

    def test_reclaim_can_be_known_without_a_separate_speculative_counter(self) -> None:
        stats = asmond.MemoryStats(total_bytes=100 * 4096)
        asmond_metrics_memory.apply_vm_stat(stats, """Mach Virtual Memory Statistics: (page size of 4096 bytes)
Pages free: 10.
File-backed pages: 20.
Pages purgeable: 3.
""")
        self.assertEqual(stats.reclaimable_bytes, 33 * 4096)
        self.assertIsNone(stats.physical_used_bytes)
        stats.vm_pages.pop("file-backed pages")
        self.assertIsNone(stats.reclaimable_bytes)

    def test_missing_vm_stat_keeps_known_ram_swap_and_pressure_separate(self) -> None:
        def read(vm_stat, pressure):
            def run(command, **kwargs):
                if command == [asmond_system.SYSCTL_PATH, "-n", "kern.memorystatus_vm_pressure_level"]:
                    return subprocess.CompletedProcess(command, 1, b"", b"unavailable")
                if command == [asmond_system.VM_STAT_PATH] and vm_stat is None:
                    raise subprocess.TimeoutExpired(command, 1)
                response = {
                    "hw.memsize": b"17179869184",
                    "vm.swapusage": b"total = 0.00M used = 0.00M free = 0.00M",
                    asmond_system.VM_STAT_PATH: vm_stat,
                    asmond_system.MEMORY_PRESSURE_PATH: pressure,
                }[command[-1]]
                return subprocess.CompletedProcess(command, 0 if response is not None else 1, response or b"", b"")
            return asmond_metrics_memory.read_memory_stats(run=run)

        missing = read(None, None)
        self.assertEqual(asmond.memory_to_report_dict(missing), {
            "total": "16.0 GiB", "used": "n/a", "used_pct": "n/a", "pressure": "n/a", "swap_used": "0 B",
        })
        window = support.LayoutFixtures.RecordingWindow(20, 60)
        asmond.draw_memory_section(window, 0, 0, 16, 56, missing, None, support.LayoutFixtures.dashboard_colors())
        self.assertIn("n/a", window.rendered())
        self.assertNotIn("100%", window.rendered())
        independent = read(None, b"System-wide memory free percentage: 73%")
        self.assertEqual(asmond.memory_to_report_dict(independent)["pressure"], "27%")
        self.assertIsNone(independent.used_bytes)
        partial = read(b"Mach Virtual Memory Statistics: (page size of 4096 bytes)\nPages active: 0.\nPages wired down: 0.\n", None)
        self.assertEqual(asmond.memory_to_report_dict(partial)["used"], "n/a")
        zero = read(b"Mach Virtual Memory Statistics: (page size of 4096 bytes)\nPages free: 4194304.\nFile-backed pages: 0.\n", None)
        self.assertEqual(asmond.memory_to_report_dict(zero)["used"], "0 B")
        self.assertIsNone(zero.pressure_pct)

    @mock.patch.object(asmond, "read_cpu_load_snapshot", new=lambda: asmond.CpuLoadSnapshot((0, 0, 0, 0)))
    def test_side_worker_skips_hidden_io_and_process_polling(self) -> None:
        calls = {"io": 0, "processes": 0}
        started = threading.Event()
        old_read_io = asmond.read_io_snapshot
        old_read_processes = asmond.read_processes
        old_read_memory = asmond.read_memory_stats
        old_read_charge = asmond.read_charge_stats

        def fake_read_io() -> asmond.IoSnapshot:
            calls["io"] += 1
            return asmond.IoSnapshot(timestamp=time.monotonic())

        def fake_read_processes() -> list[asmond.ProcessInfo]:
            calls["processes"] += 1
            return []

        try:
            asmond.read_io_snapshot = fake_read_io
            asmond.read_processes = fake_read_processes
            asmond.read_memory_stats = lambda: asmond.MemoryStats()
            def charge(*_, **__):
                started.set()
                return asmond.BatteryStats(), asmond.UsbCStats()
            asmond.read_charge_stats = charge
            updates: queue.Queue[asmond.SideMetricsUpdate] = queue.Queue()
            stop = threading.Event()
            poll_state = asmond.SideMetricsPollState(poll_io=False, poll_processes=False)
            worker = threading.Thread(target=asmond.side_metrics_worker, args=(updates, stop, poll_state))
            worker.start()
            self.assertTrue(started.wait(timeout=1.0))
            stop.set()
            worker.join(timeout=1.0)
            self.assertEqual(calls["io"], 0)
            self.assertEqual(calls["processes"], 0)
        finally:
            asmond.read_io_snapshot = old_read_io
            asmond.read_processes = old_read_processes
            asmond.read_memory_stats = old_read_memory
            asmond.read_charge_stats = old_read_charge

    def test_side_worker_restarts_cpu_and_io_baselines_after_wall_clock_gap(self) -> None:
        wall, monotonic, polls = 1000.0, 10.0, 0

        def advance(_timeout):
            nonlocal wall, monotonic, polls
            polls += 1
            monotonic += 2.0
            wall += 22.0 if polls == 2 else 2.0
            return polls == 4

        stop = mock.Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = advance
        updates = queue.Queue()
        poll_state = asmond.SideMetricsPollState(poll_io=True, sample_interval_s=2.0)
        with (
            mock.patch.object(asmond.time, "time", side_effect=lambda: wall),
            mock.patch.object(asmond.time, "monotonic", side_effect=lambda: monotonic),
            mock.patch.object(asmond, "read_memory_stats", return_value=asmond.MemoryStats()),
            mock.patch.object(asmond, "read_charge_stats", return_value=(asmond.BatteryStats(), asmond.UsbCStats())) as charge,
            mock.patch.object(asmond, "read_cpu_load_snapshot", side_effect=lambda: asmond.CpuLoadSnapshot(
                (100 + 10 * polls, 100 + 20 * polls, 100 + 70 * polls, 100), monotonic,
            )),
            mock.patch.object(asmond, "read_io_snapshot", side_effect=lambda: asmond.IoSnapshot(
                timestamp=monotonic, disk_read_bytes=(100, 200, 10000, 10100)[polls],
            )),
        ):
            asmond.side_metrics_worker(updates, stop, poll_state)
        caches = [call.args[0] for call in charge.call_args_list]
        self.assertEqual(len(caches), 4)
        self.assertIs(caches[0], caches[1])
        self.assertIsNot(caches[1], caches[2])
        self.assertIs(caches[2], caches[3])
        seen = list(updates.queue)
        self.assertEqual(
            [(update.observation_epoch, update.cpu_usage_pct) for update in seen if "cpu" in update.recovered],
            [(0, None), (0, 30.0), (1, None), (1, 30.0)],
        )
        self.assertEqual(
            [(update.observation_epoch, update.io_stats.disk_read_bps) for update in seen if update.io_stats is not None],
            [(0, None), (0, 50.0), (1, None), (1, 50.0)],
        )

    def test_sampler_retry_uses_bounded_exponential_backoff(self) -> None:
        retry = asmond.SamplerRetryState(base_delay_s=0.5, max_delay_s=2.0)
        self.assertEqual(retry.schedule(now=10.0), 0.5)
        self.assertFalse(retry.ready(now=10.49))
        self.assertTrue(retry.ready(now=10.5))
        self.assertEqual(retry.schedule(now=20.0), 1.0)
        self.assertEqual(retry.schedule(now=30.0), 2.0)
        self.assertEqual(retry.schedule(now=40.0), 2.0)
        retry.reset()
        self.assertFalse(retry.ready(now=100.0))

    def test_power_average_uses_elapsed_time_not_sample_count(self) -> None:
        history = asmond.History(10)
        history.add(asmond.MetricSample(cpu_power_mw=100.0), now=10.0)
        history.add(asmond.MetricSample(cpu_power_mw=300.0), now=35.0)
        history.add(asmond.MetricSample(cpu_power_mw=500.0), now=45.0)
        self.assertEqual(asmond.avg_power_window(history, history.cpu_power, window_s=30.0, now=45.0), 400.0)


class BandwidthParsingTests(support.IsolatedTestCase):
    def test_bandwidth_counters_from_plist(self) -> None:
        sample = asmond.sample_from_plist(
            {
                "bandwidth_counters": [
                    {"name": "CPU", "value": 12_500_000_000},
                    {"name": "GPU", "value": 3_250_000_000},
                    {"name": "ANE0", "value": 750_000_000},
                    {"name": "DRAM", "value": 20_000_000_000},
                ]
            }
        )
        self.assertAlmostEqual(sample.memory_bandwidth_gbps["CPU"], 12.5)
        self.assertAlmostEqual(sample.memory_bandwidth_gbps["GPU"], 3.25)
        self.assertAlmostEqual(sample.memory_bandwidth_gbps["ANE"], 0.75)
        self.assertAlmostEqual(sample.memory_bandwidth_gbps["DRAM"], 20.0)

    def test_bandwidth_labels_combine_multiple_ane_counters(self) -> None:
        counters = asmond.bandwidth_counters_from_plist(
            {
                "bandwidth_counters": [
                    {"name": "ANE0", "value": 1_000_000_000},
                    {"name": "ANE1", "value": 2_000_000_000},
                ]
            }
        )
        self.assertEqual(counters, {"ANE": 3.0})


class MemoryPressurePresentationTests(support.IsolatedTestCase):
    def test_cli_failure_keeps_pressure_unknown_but_native_state_and_reclaim_known(self):
        from asmond_app import asmond_record
        memory = asmond.MemoryStats(total_bytes=1000 * 4096, pressure_level=4,
                                    read_status={"total": "ok", "pressure": "unavailable"})
        asmond_metrics_memory.apply_vm_stat(memory, "Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
                                            "Pages free: 100.\nFile-backed pages: 300.\nPages purgeable: 0.\n")
        self.assertEqual(memory.reclaimable_bytes, 400 * 4096)
        self.assertIsNone(memory.pressure_pct)
        for height in (9, 11, 20):
            win = support.LayoutFixtures.RecordingWindow(25, 90)
            asmond.draw_memory_section(win, 0, 0, height, 80, memory, None, support.LayoutFixtures.dashboard_colors())
            row = win.rendered_row(2)
            self.assertIn("Pressure", row)
            self.assertIn("n/a", row)
            self.assertIn("Critical", row)
            self.assertNotIn("60%", row)
            self.assertNotIn("40%", row)
            self.assertNotIn("Reclaim", row)
        self.assertEqual(asmond.memory_to_report_dict(memory)["pressure"], "n/a")
        self.assertIsNone(asmond_record.memory_values(memory, asmond_record.CounterRates(1))["pressure_pct"])
        rows = asmond.data_source_rows(argparse.Namespace(mock=False), None, memory,
                                      asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        pressure = next(row for row in rows if row[0] == "RAM pressure")
        self.assertEqual(pressure[1], "n/a")
        self.assertIn("unavailable", pressure[2])
        native = next(row for row in rows if row[0] == "RAM pressure state")
        self.assertEqual(native[1], "Critical")

    def test_only_successful_cli_percentages_are_used_including_real_zero(self):
        for reported, expected in ((0, 100), (25, 75), (100, 0)):
            memory = asmond.MemoryStats(system_free_pct=reported, read_status={"pressure": "ok"})
            self.assertEqual(memory.pressure_pct, expected)
            memory.read_status["pressure"] = "unavailable"
            self.assertIsNone(memory.pressure_pct)

    def test_native_pressure_reader_accepts_only_documented_levels(self):
        for raw, expected in ((b"1\n", 1), (b"2", 2), (b"4", 4), (b"0", None),
                              (b"3", None), (b"8", None), (b"-1", None),
                              (b"Normal", None), (b"1.0", None), (b"", None), (None, None)):
            run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, raw, b""))
            with self.subTest(raw=raw):
                self.assertEqual(asmond_metrics_memory.read_memory_pressure_level(run), expected)
            self.assertEqual(run.call_args.args[0], [asmond_system.SYSCTL_PATH, "-n", "kern.memorystatus_vm_pressure_level"])
            self.assertEqual(run.call_args.kwargs["env"]["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
            self.assertEqual(run.call_args.kwargs["timeout"], 1)

    def test_native_source_errors_never_become_normal(self):
        for error in (OSError("denied"), subprocess.TimeoutExpired("sysctl", 1)):
            self.assertIsNone(asmond_metrics_memory.read_memory_pressure_level(mock.Mock(side_effect=error)))
        self.assertIsNone(asmond_metrics_memory.read_memory_pressure_level(
            mock.Mock(return_value=subprocess.CompletedProcess([], 1, b"1", b"denied"))))
        with self.assertRaisesRegex(AssertionError, "unexpected reader"):
            asmond_metrics_memory.read_memory_pressure_level(mock.Mock(side_effect=AssertionError("unexpected reader")))

    def test_state_is_independent_of_the_percentage_and_rejects_invalid_flags(self):
        memory = asmond.MemoryStats(system_free_pct=5)
        for level, expected in ((1, "Normal"), (2, "Warn"), (4, "Critical"),
                                (None, None), (True, None), (0, None), (3, None), (8, None)):
            memory.pressure_level = level
            self.assertEqual(memory.pressure_state, expected)
            self.assertEqual(memory.pressure_pct, 95)

    def test_status_replaces_the_duplicate_free_percentage_without_changing_graph_colors(self):
        colors = support.LayoutFixtures.dashboard_colors()
        for height in (9, 11, 18):
            meters = []
            for level, label in ((1, "Normal"), (2, "Warn"), (4, "Critical"), (None, "n/a")):
                memory = asmond.MemoryStats(total_bytes=1024**3, system_free_pct=43, pressure_level=level)
                win = support.LayoutFixtures.RecordingWindow(22, 70)
                with mock.patch.object(rendering, "safe_addstr", wraps=rendering.safe_addstr) as draw:
                    asmond.draw_memory_section(win, 0, 0, height, 64, memory, None, colors)
                row = win.rendered_row(2)
                self.assertIn("Pressure", row)
                self.assertIn("57%", row)
                self.assertIn(label, row)
                self.assertNotIn("43%", row)
                meters.append([call.args[1:] for call in draw.call_args_list if call.args[1] == 3])
            self.assertTrue(all(meter == meters[0] for meter in meters[1:]))

    def test_free_displays_only_unused_pages(self):
        memory = asmond.MemoryStats()
        asmond_metrics_memory.apply_vm_stat(memory, """Mach Virtual Memory Statistics: (page size of 4096 bytes)
Pages free: 10.
Pages speculative: 8.
""")
        row = next(row for row in asmond.memory_detail_value_rows(memory) if row[0] == "Free")
        self.assertEqual(row[2], 10 * 4096)
        self.assertNotIn("Free+Spec", [row[0] for row in asmond.memory_detail_value_rows(memory)])

    def test_stale_memory_clears_the_native_pressure_state_with_its_snapshot(self):
        with mock.patch.object(asmond.time, "monotonic", return_value=100):
            sampler = asmond.DashboardSampler(1, True, asmond.History(20), stream_factory=asmond.dashboard_services().stream_factory, apply_cpu_usage=asmond.apply_system_cpu_usage)
            metrics = asmond.SideMetricsState(sampler)
            metrics.apply(asmond.SideMetricsUpdate(memory=asmond.MemoryStats(pressure_level=4), source_times={"vm": 100}), 1, 0)
            self.assertEqual(metrics.memory.pressure_state, "Critical")
        with mock.patch.object(asmond.time, "monotonic", return_value=110):
            metrics.expire(1, False, False, 0)
        self.assertIsNone(metrics.memory.pressure_state)


class MemoryAccountingTests(support.IsolatedTestCase):
    def snapshot(self, page_size=4096):
        memory = asmond.MemoryStats(total_bytes=1000 * page_size, read_status={"total": "ok"})
        asmond_metrics_memory.apply_vm_stat(memory, f"""Mach Virtual Memory Statistics: (page size of {page_size} bytes)
Pages free: 100.
Pages speculative: 30.
File-backed pages: 300.
Pages purgeable: 40.
Pages active: 200.
Pages inactive: 300.
Pages wired down: 150.
Pages occupied by compressor: 120.
""")
        return memory

    def test_used_includes_non_file_backed_memory_without_subtracting_purgeable_twice(self):
        for size in (4096, 16384):
            memory = self.snapshot(size)
            self.assertEqual(memory.used_bytes, 600 * size)
            self.assertEqual(memory.used_pct, 60)
            self.assertEqual(memory.free_bytes, 100 * size)
            self.assertEqual(memory.cached_bytes, 340 * size)
            self.assertEqual(memory.reclaimable_bytes, 440 * size)
            self.assertEqual(memory.physical_used_bytes, 870 * size)
            self.assertNotEqual(memory.used_bytes, memory.active_bytes + memory.wired_bytes)
            self.assertNotEqual(memory.used_bytes, memory.total_bytes - memory.reclaimable_bytes)

    def test_queue_changes_do_not_change_used_until_free_or_file_backed_changes(self):
        memory = self.snapshot()
        before = memory.used_bytes
        memory.active_bytes += 30 * 4096
        memory.wired_bytes -= 30 * 4096
        memory.compressed_bytes += 50 * 4096
        self.assertEqual(memory.used_bytes, before)
        memory.free_bytes -= 50 * 4096
        self.assertEqual(memory.used_bytes, before + 50 * 4096)
        memory.file_backed_bytes += 50 * 4096
        self.assertEqual(memory.used_bytes, before)

    def test_used_requires_measured_free_file_backed_and_total_counters(self):
        for missing in ("pages free", "file-backed pages"):
            memory = self.snapshot()
            memory.vm_pages.pop(missing)
            self.assertIsNone(memory.used_bytes)
            self.assertIsNone(memory.used_pct)
        for source in ("total", "vm_stat"):
            memory = self.snapshot()
            memory.read_status[source] = "unavailable"
            self.assertIsNone(memory.used_bytes)
        memory = self.snapshot()
        memory.file_backed_bytes = None
        self.assertIsNone(memory.used_bytes)
        memory = self.snapshot()
        memory.total_bytes = 0
        self.assertIsNone(memory.used_bytes)
        # Partial old-style objects must not silently use active+wired.
        self.assertIsNone(asmond.MemoryStats(total_bytes=1000, active_bytes=200, wired_bytes=100).used_bytes)

    def test_zero_is_known_but_inconsistent_used_counters_are_unavailable(self):
        memory = self.snapshot()
        memory.free_bytes = memory.total_bytes
        memory.file_backed_bytes = 0
        self.assertEqual(memory.used_bytes, 0)
        self.assertEqual(memory.used_pct, 0)
        memory.file_backed_bytes = 4096
        self.assertIsNone(memory.used_bytes)
        memory.free_bytes = -4096
        memory.file_backed_bytes = 0
        self.assertIsNone(memory.used_bytes)

    def test_speculative_is_not_required_for_used_or_free_but_is_required_for_phys(self):
        memory = self.snapshot()
        memory.vm_pages.pop("pages speculative")
        memory.speculative_bytes = None
        self.assertEqual(memory.used_bytes, 600 * 4096)
        row = next(r for r in asmond.memory_detail_value_rows(memory) if r[0] == "Free")
        self.assertEqual(row[2], 100 * 4096)
        self.assertIsNone(memory.physical_used_bytes)

    def test_report_and_sources_use_the_same_accounting_and_explicit_definitions(self):
        memory = self.snapshot()
        report = asmond.memory_to_report_dict(memory)
        self.assertEqual(report["used_pct"], "60%")
        rows = asmond.data_source_rows(argparse.Namespace(mock=False), None, memory,
                                      asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        used = next(row for row in rows if row[0] == "RAM used")
        free = next(row for row in rows if row[0] == "RAM Free")
        self.assertIn("hw.memsize - vm_stat free - file-backed", used[2])
        self.assertIn("unused free pages only", free[2])

    def test_vm_counter_numbers_require_a_complete_native_integer(self):
        for token, expected in (("0.", 0), ("123", 123), ("1,234.", 1234),
                                ("12345678901234567890.", 12345678901234567890),
                                ("123garbage", None), ("1,2,3", None), ("1,23.", None),
                                ("123.5", None), ("123..", None), ("123.abc", None),
                                ("-1.", None), ("+123.", None), ("1 KiB", None)):
            memory = asmond.MemoryStats(total_bytes=10000 * 4096, read_status={"total": "ok"})
            asmond_metrics_memory.apply_vm_stat(memory, "Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
                                                f"Pages free: {token}\nFile-backed pages: 20.\nPages purgeable: 10.\nPages wired down: 3.\n")
            with self.subTest(token=token):
                self.assertEqual(memory.vm_pages.get("pages free"), expected)
                self.assertEqual(memory.vm_value(memory.wired_bytes, "pages wired down"), 3 * 4096)
                if expected is None:
                    self.assertIsNone(memory.vm_value(memory.free_bytes, "pages free"))
                    self.assertIsNone(memory.used_bytes)
                    self.assertIsNone(memory.reclaimable_bytes)
                else:
                    self.assertEqual(memory.free_bytes, expected * 4096)

    def test_failed_vm_parse_does_not_reuse_prior_counters_or_invent_zero(self):
        memory = self.snapshot()
        memory.system_free_pct, memory.pressure_level = 70, 1
        asmond_metrics_memory.apply_vm_stat(memory, "invalid VM header\nPages free: 10.\n")
        self.assertEqual(memory.read_status["vm_stat"], "unavailable")
        self.assertEqual(memory.vm_pages, {})
        self.assertIsNone(memory.vm_page_size_bytes)
        self.assertIsNone(memory.used_bytes)
        self.assertIsNone(memory.physical_used_bytes)
        self.assertIsNone(memory.reclaimable_bytes)
        self.assertEqual(memory.pressure_pct, 30)
        self.assertEqual(memory.pressure_state, "Normal")
        empty = asmond.MemoryStats()
        asmond_metrics_memory.apply_vm_stat(empty, "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: invalid\n")
        self.assertIsNone(empty.vm_value(empty.free_bytes, "pages free"))
