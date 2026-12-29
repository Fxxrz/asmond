"""Extended producer contract: generated data and explicit native boundaries."""

import argparse
import contextlib
import copy
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
from unittest import mock

from tests import asmond_test_support as support
from tests.test_asmond_record import process
from asmond_app import asmond_cli as asmond
from asmond_app import asmond_record as record
from asmond_app import asmond_system as system
from asmond_app import asmond_ports as ports
from asmond_app.asmond_cpu import CpuLoadSnapshot
from asmond_app.asmond_metrics_memory import apply_vm_stat


FIXTURE_DIR = support.TESTS_ROOT / "fixtures" / "stream-v1-extended"


def args(*groups, mock_mode=False):
    return argparse.Namespace(groups=groups, interval=2.0, mock=mock_mode)


def memory_fixture(now, *, partial=False):
    memory = asmond.MemoryStats(total_bytes=16384 * 100, swap_total_bytes=16384 * 4,
                               swap_used_bytes=16384, swap_free_bytes=16384 * 3,
                               system_free_pct=80, pressure_level=1,
                               read_status=dict.fromkeys(("total", "swap", "pressure"), "ok"))
    apply_vm_stat(memory, "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                  "Pages free: 10.\nPages active: 25.\nPages wired down: 15.\n"
                  "Pages speculative: 3.\nPages purgeable: 5.\nFile-backed pages: 30.\n"
                  "Pages occupied by compressor: 8.\nPages stored in compressor: 12.\n"
                  "Swapins: 0.\nSwapouts: 5.\nCompressions: 40.\nDecompressions: 10.")
    memory.vm_sampled_at = now
    if partial:
        memory.vm_pages["swapouts"] = 0
        memory.read_status["swap"] = "unavailable"
        memory.vm_pages.pop("file-backed pages")
        memory.file_backed_bytes = None
        memory.pressure_level = None
    return memory


def usb_fixture(*, intel=False, maximum=False):
    cable = asmond.CableInfo("passive", "5 A", 50, 240, "USB4 Gen 3", vendor_id=12345, product_id=54321, pd_revision="PD 3.0")
    rows = [asmond.UsbCPortStats("USB-C 1", connected=True, role="sink", observed_connected=True,
                                voltage_v=20, current_a=3, power_w=60, max_power_w=65,
                                active_transports=["USB3", "DisplayPort"], transports_reported=True,
                                cable_query_supported=True, data_link_speed_bps=10_000_000_000,
                                cable_info=cable, device_info=asmond.UsbDeviceInfo(product="PRIVATE_DEVICE"))]
    diagnostics = [ports.PortDiagnostic("USB-C 1", "USB-C 1", connected=True, liquid_detected=False,
                                        counters={"Attach": 2**64 - 1, "Plug event": 0},
                                        counter_sources={"Attach": "controller"}, raw_trace=b"PRIVATE_TRACE")]
    if maximum:
        rows = [asmond.UsbCPortStats(f"USB-C {i}", observed_connected=False) for i in range(1, 17)]
        rows.append(asmond.UsbCPortStats("MagSafe", connected=True, role="sink", observed_connected=True))
        diagnostics = [ports.PortDiagnostic(f"USB-C {i}", f"USB-C {i}", liquid_detected=False,
                      counters={name: 2**64 - 1 for name in ports.COUNTER_KEYS}) for i in range(1, 17)]
        diagnostics.extend(ports.PortDiagnostic(f"xhci:{i}:{i:08x}", f"USB-C {i}",
                           counters={name: 0 for name in ports.XHCI_COUNTER_KEYS}) for i in range(1, 17))
        diagnostics.append(ports.PortDiagnostic("MagSafe", "MagSafe", connected=True))
    elif intel:
        rows = [asmond.UsbCPortStats("USB-C 2", connected=True, observed_connected=True, active_transports=["USB3"],
                                    data_link_speed_bps=5_000_000_000, data_link_query_supported=True, charge_query_supported=False)]
        diagnostics = [ports.PortDiagnostic("xhci:2:1234abcd", "USB-C 2", connected=True,
                                           overcurrent_active=False, counters={"Connect": 0, "Link error": 3})]
    return asmond.UsbCStats(ports=rows, active_index=None if intel else len(rows)-1,
                            diagnostics=diagnostics, external_connected=None if intel else True,
                            charging=None if intel else False, system_voltage_v=None if intel else 20,
                            system_current_a=None if intel else 0, system_power_w=None if intel else 0,
                            adapter_voltage_v=None if intel else 20, adapter_current_a=None if intel else 3,
                            adapter_contract_power_w=None if intel else 60, adapter_power_w=None if intel else 65,
                            adapter_name="PRIVATE_ADAPTER")


def example_rows(intel=False, maximum=False):
    """Produce real Capture and StreamState frames with synthetic reader observations."""
    now = [100.0]
    wall = [1797800000.0]
    header_groups = ("cpu", "power", "temperatures", "memory", "io", "battery", *record.OPTIONAL_GROUPS)
    sample = asmond.MetricSample(telemetry_source="intel" if intel else "apple_silicon",
                                 cpu_power_mw=1234, gpu_power_mw=0, soc_power_mw=1900,
                                 p_usage_pct=None if intel else 2, e_usage_pct=None if intel else 10,
                                 gpu_usage_pct=0, ane_usage_pct=None if intel else 0,
                                 media_usage_pct=None if intel else 7, thermal_pressure="Nominal", throttled=False,
                                 cores=[asmond.CoreMetric(f"{'C' if intel else 'P'}{i}", 0, 1000)
                                        for i in range(256 if maximum else 4)])
    smc = asmond.SMCTemperatureSample(cpu_avg_c=49, fan_rpms=tuple((f"F{i:X}Ac", 0) for i in range(16 if maximum else 2)))
    battery = asmond.BatteryStats() if intel else asmond.BatteryStats(charge_pct=80, charging=False,
                 power_mw=0, cycle_count=0, time_remaining_min=45, design_capacity=5000, max_capacity=4800, raw_max_capacity=4780)
    ssd = asmond.SSDStats(model="PRIVATE_DRIVE", serial_number="PRIVATE_SERIAL", temperature_c=31,
                          critical_warning=0, available_spare_pct=99, spare_threshold_pct=10, percentage_used=2,
                          data_units_read=2**128 - 1, data_units_written=0, power_on_hours=12, unsafe_shutdowns=0,
                          media_errors=0, power_cycles=3, error_log_entries=0, sampled_at=99)
    storage = mock.Mock()
    storage.close.return_value = True
    storage.health_observation.return_value = (ssd, 99, "ok")
    # Exercise the real qualification path. Both counters must advance
    # before a later zero write rate is meaningful.
    counters = mock.Mock()
    counters.read.side_effect = [
        ((7, 1, 7, 2), (0, 0)),
        ((7, 1, 7, 2), (6_000_000_000, 2_000_000_000)),
        ((7, 1, 7, 2), (12_000_000_000, 2_000_000_000)),
        ((7, 1, 7, 2), (0, 0)),
    ]
    feed = mock.Mock()
    feed.snapshot.side_effect = lambda: (copy.deepcopy(sample), {"status": "ok", "received_age_s": 0.5,
                                              "received_at_monotonic_s": now[0] - 0.5})
    frames, follow_frames = [], []
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(record.time, "monotonic", side_effect=lambda: now[0]))
        stack.enter_context(mock.patch.object(record.time, "time", side_effect=lambda: wall[0]))
        stack.enter_context(mock.patch.object(record, "timestamp", side_effect=lambda: datetime.fromtimestamp(wall[0], timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")))
        bindings = {"HOST_MACHINE": "x86_64" if intel else "arm64", "StorageTemperatureCache": lambda: storage,

                    "read_memory_stats": lambda: memory_fixture(now[0], partial=now[0] > 102),
                    "read_cpu_load_snapshot": lambda: CpuLoadSnapshot((int(now[0]), 10, 0, 200), now[0]),
                    "read_io_snapshot": lambda: asmond.IoSnapshot(timestamp=now[0], disk_read_bytes=int(now[0]),
                                      disk_write_bytes=0, net_in_bytes=int(now[0]), net_out_bytes=0),
                    "read_charge_stats": lambda **_: (battery, usb_fixture(intel=intel, maximum=maximum))}
        stack.enter_context(mock.patch.object(support.asmond_metrics_memory, "_IOReportBandwidthReader", return_value=counters))
        for name, value in bindings.items():
            stack.enter_context(mock.patch.object(asmond, name, value))
        stack.enter_context(mock.patch.object(asmond.SMC_TEMPS, "read", return_value=smc))
        stack.enter_context(mock.patch.object(asmond.HID_TEMPS, "read_metrics", return_value=asmond.HIDTemperatureSample()))
        stack.enter_context(mock.patch.object(record, "read_processes", return_value=[process(name="PRIVATE_PROCESS")]))
        # Generate an explicit mock-labelled envelope even though the guarded
        # capture exercises the native-reader branch and Intel availability.
        capture = record.Capture(asmond, args(*header_groups), feed)
        state, follow = record.StreamState(), record.FollowState()
        header = record.entry("session_start", version=asmond.VERSION, mock=True, groups=list(header_groups), interval_s=2, max_jsonl_bytes=0)
        state.accept(header, wall[0], now[0])
        follow.accept(header, wall[0], now[0])
        frames.append(state.snapshot(now[0]))
        observation = None
        for revision in range(1, 5):
            if revision == 3:
                sample.thermal_pressure = "Future-state"
                sample.ane_usage_pct = None
            if revision == 4:
                # Preserve the old SMART clock and simulate loss/clock gap.
                now[0] += 40
                wall[0] += 40
                assert observation is not None
                frames.append(state.poll(observation, revision - 1, wall[0], now[0]))
                follow_frames.append(follow.snapshot(now[0]))
                storage.health_observation.return_value = (None, 99, "stale")
                feed.snapshot.side_effect = lambda: (None, {"status": "clock_gap"})
            observation = capture.read()
            record.validate_record(observation)
            frames.append(state.poll(observation, revision, wall[0], now[0]))
            follow.accept(observation, wall[0], now[0])
            follow_frames.append(follow.snapshot(now[0]))
            now[0] += 2
            wall[0] += 2
        # Explicit terminal/error markers use the same output state contract.
        frames.append(state.snapshot(now[0], state="stopped", reason="signal"))
        end = record.entry("session_end", reason="completed", samples=4)
        follow.accept(end, wall[0], now[0])
        follow_frames.append(follow.snapshot(now[0]))
        assert capture.close()
    return frames, follow_frames


def jsonl(rows):
    return "".join(json.dumps(row, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n" for row in rows)


class ExtendedTelemetryTests(support.IsolatedTestCase):
    def test_default_groups_unchanged_and_capability_extension(self):
        with mock.patch.object(asmond, "load_settings", return_value={}):
            parser = asmond.build_parser()
            self.assertEqual(parser.parse_args(["record"]).groups, record.DEFAULT_RECORD_GROUPS)
            self.assertEqual(parser.parse_args(["stream"]).groups, ("cpu", "memory"))
        caps = record.stream_capabilities(asmond.VERSION)
        self.assertEqual(set(caps["optional_groups"]), {"ssd", "memory_bandwidth", "ports", "process_count"})
        self.assertEqual(caps["group_authorization"]["power"], "cached_noninteractive_sudo_only")
        self.assertTrue(all(caps["group_authorization"][key] == "none" for key in record.OPTIONAL_GROUPS))
        self.assertEqual(caps["recording_schema"], 1)

    def test_memory_subsource_and_overlapping_definitions(self):
        memory = memory_fixture(100)
        values = record.memory_values(memory, record.CounterRates(2))
        self.assertEqual(values["free_bytes"], 163840)
        self.assertEqual(values["cached_bytes"], 35 * 16384)
        self.assertEqual(values["reclaimable_bytes"], 45 * 16384)
        self.assertEqual(values["physical_used_pct"], 87)
        self.assertEqual(values["used_pct"], 60)
        self.assertEqual(values["pressure_state"], "Normal")
        self.assertEqual(values["swap_free_bytes"], 3 * 16384)
        missing = record.memory_values(memory_fixture(101, partial=True), record.CounterRates(2))
        self.assertIsNone(missing["cached_bytes"])
        self.assertIsNone(missing["used_bytes"])
        self.assertIsNone(missing["swap_free_bytes"])
        self.assertEqual(missing["physical_used_pct"], 87)
        memory.vm_pages["pages free"] = 200
        memory.free_bytes = 200 * 16384
        self.assertIsNone(record.memory_values(memory, record.CounterRates(2))["physical_used_bytes"])

    def test_battery_unknown_capacity_and_input_distinctions(self):
        stats = asmond.BatteryStats(raw_max_capacity=100, design_capacity=5000, time_remaining_min=65535, charging=False)
        usb = asmond.UsbCStats(external_connected=False, system_power_w=55, adapter_power_w=65)
        row = record.battery_values(stats, usb)
        self.assertFalse(row["charging"])
        self.assertIsNone(row["raw_max_capacity_mah"])
        self.assertIsNone(row["time_remaining_min"])
        self.assertIsNone(row["measured_input_w"])
        self.assertIsNone(row["adapter_rated_power_w"])
        row = record.battery_values(stats, usb_fixture())
        self.assertEqual(row["measured_input_w"], 0)
        self.assertEqual(row["adapter_contract_power_w"], 60)
        self.assertEqual(row["adapter_rated_power_w"], 65)

    def test_storage_and_port_exact_counters_privacy_and_limits(self):
        ssd = asmond.SSDStats(serial_number="PRIVATE_SERIAL", data_units_read=2**128 - 1,
                              data_units_written=2**128, media_errors=0, critical_warning=256)
        row = record.storage_values(ssd)
        self.assertEqual(row["data_units_read"], str(2**128 - 1))
        self.assertIsNone(row["data_units_written"])
        self.assertEqual(row["media_errors"], "0")
        self.assertIsNone(row["critical_warning"])
        value = record.usb_values(usb_fixture())
        self.assertEqual(value["ports"]["usb_c_1"]["dp_alt_mode_active"], True)
        self.assertEqual(value["diagnostics"]["hpm_usb_c_1"]["counters"]["controller_attach"], str(2**64 - 1))
        self.assertEqual(value["diagnostics"]["hpm_usb_c_1"]["counters"]["hpm_plug_event"], "0")
        self.assertNotIn("PRIVATE", json.dumps(value))
        intel = record.usb_values(usb_fixture(intel=True))
        self.assertIsNone(intel["ports"]["usb_c_2"]["dp_alt_mode_active"])
        self.assertIsNone(intel["diagnostics"]["xhci_usb_c_2"]["liquid_detected"])
        self.assertFalse(intel["diagnostics"]["xhci_usb_c_2"]["overcurrent_active"])
        self.assertNotIn("1234abcd", json.dumps(intel))
        self.assertIsNone(intel["active_port_id"])
        magsafe = asmond.UsbCPortStats("MagSafe", connected=True, observed_connected=True, transports_reported=True)
        self.assertIsNone(record.port_values(magsafe)["dp_alt_mode_active"])
        self.assertIsNone(record.port_values(magsafe)["usb3_active"])

    def test_port_identity_duplicates_and_unknown_connection_do_not_publish_invented_values(self):
        invalid = asmond.UsbCPortStats("Controller 1", connected=True, voltage_v=20)
        unknown = asmond.UsbCPortStats("USB-C 3", connected=True, voltage_v=20)
        usb = usb_fixture()
        usb.ports.extend([copy.deepcopy(usb.ports[0]), invalid, unknown])
        row = record.usb_values(usb)
        self.assertEqual(set(row["ports"]), {"usb_c_3"})
        self.assertIsNone(row["ports"]["usb_c_3"]["connected"])
        self.assertIsNone(row["ports"]["usb_c_3"]["voltage_v"])
        self.assertIsNone(row["active_port_id"])
        self.assertEqual(record.core_values(asmond.MetricSample(cores=[asmond.CoreMetric("C0"), asmond.CoreMetric("C0"), asmond.CoreMetric("PRIVATE")])), {})

    def test_native_groups_are_explicit_and_charge_reader_shared(self):
        with mock.patch.object(asmond, "read_charge_stats", return_value=(asmond.BatteryStats(), usb_fixture())) as charge, mock.patch.object(asmond, "MemoryBandwidthSampler") as bw, mock.patch.object(asmond, "StorageTemperatureCache") as storage:
            capture = record.Capture(asmond, args("battery", "ports"), None)
            result = capture.read()
            capture.close()
        charge.assert_called_once_with(include_usb_details=True, include_device_details=False, include_battery_temperature=True)
        bw.assert_not_called()
        storage.assert_not_called()
        self.assertEqual(set(result["groups"]), {"battery", "ports"})
        with mock.patch.object(record, "read_processes", return_value=[process(name="PRIVATE_PROCESS")]) as reader:
            capture = record.Capture(asmond, args("process_count"), None)
            result = capture.read()
        reader.assert_called_once()
        self.assertEqual(result["groups"], {"process_count": {"process_count": 1}})
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_cache_age_and_gap_do_not_renew_observation(self):
        storage = mock.Mock()
        storage.close.return_value = True
        stats = asmond.SSDStats(sampled_at=95, percentage_used=0)
        storage.health_observation.return_value = (stats, 95, "ok")
        with mock.patch.object(asmond, "StorageTemperatureCache", return_value=storage), mock.patch.object(record.time, "monotonic", return_value=100), mock.patch.object(record.time, "time", return_value=100):
            capture = record.Capture(asmond, args("ssd"), None)
            first = capture.read()
            self.assertEqual(first["sources"]["ssd"]["age_s"], 5)
        with mock.patch.object(record.time, "monotonic", return_value=102), mock.patch.object(record.time, "time", return_value=102):
            second = capture.read()
            self.assertEqual(second["sources"]["ssd"]["age_s"], 7)
        with mock.patch.object(record.time, "monotonic", return_value=126), mock.patch.object(record.time, "time", return_value=126):
            stale = capture.read()
            self.assertEqual(stale["sources"]["ssd"]["status"], "stale")
            self.assertIsNone(stale["groups"]["ssd"])
        storage.invalidate.assert_called_once()
        self.assertTrue(capture.close())
        storage.close.assert_called_once()

    def test_long_intervals_refresh_smart_before_next_capture(self):
        for interval in (20, 30, 31, 60, 3600):
            with self.subTest(interval=interval), mock.patch.object(asmond, "StorageTemperatureCache", system.StorageTemperatureCache):
                opts = args("ssd")
                opts.interval = interval
                clock = [100.0]
                def wait(seconds):
                    clock[0] += seconds
                with (mock.patch.object(system.platform, "system", return_value="Darwin"),
                      mock.patch.object(system, "InternalNVMeReader") as reader,
                      mock.patch.object(record.time, "monotonic", side_effect=lambda: clock[0]),
                      mock.patch.object(record.time, "time", side_effect=lambda: clock[0] + 1700000000)):
                    reader.return_value.read.return_value = asmond.SSDStats(temperature_c=42)
                    capture = record.Capture(asmond, opts, None)
                    try:
                        capture.read()
                        capture.wait_for_next(interval, wait, True)
                        capture.storage.thread.join(1)
                        self.assertEqual(clock[0], 100 + interval)
                        sample = capture.read()
                        self.assertEqual(sample["sources"]["ssd"]["age_s"], 5)
                        self.assertEqual(sample["groups"]["ssd"]["temperature_c"], 42)
                        self.assertEqual(reader.return_value.read.call_count, 2)
                        capture.wait_for_next(interval, lambda _: True, True)
                        self.assertEqual(reader.return_value.read.call_count, 2)
                    finally:
                        self.assertTrue(capture.close())

    def test_owned_storage_cache_failure_and_expiry(self):
        cache = system.StorageTemperatureCache()
        cache.stats = asmond.SSDStats(sampled_at=100, temperature_c=32)
        cache.value_started_at = 100
        with mock.patch.object(system.time, "monotonic", return_value=130):
            self.assertEqual(cache.health_observation()[2], "ok")
        with mock.patch.object(system.time, "monotonic", return_value=131):
            self.assertEqual(cache.health_observation(), (None, 100, "stale"))
        self.assertTrue(cache.close())
        self.assertIsNone(cache.health_observation()[0])

    def test_direct_and_follow_fixture_contract(self):
        for label, intel, maximum in (("apple", False, False), ("intel", True, False), ("maximum", False, True)):
            with self.subTest(label=label):
                direct, follow = example_rows(intel, maximum)
                for name, rows in ((label+"-direct.jsonl", direct), (label+"-follow.jsonl", follow)):
                    # The maximum geometry needs one representative frame
                    # per producer, not repeated copies of the large map.
                    raw = jsonl([rows[3 if name.endswith("-direct.jsonl") else 2]] if maximum else rows)
                    self.assertNotIn("PRIVATE", raw)
                    self.assertEqual(raw, (FIXTURE_DIR / name).read_text())
                    for row in rows:
                        if row["sample"] is not None:
                            record.validate_record(row["sample"])
                        self.assertLessEqual(len(jsonl([row]).encode()), record.MAX_STREAM_LINE)
                sample = direct[1]["sample"]
                self.assertEqual(sample["groups"]["ssd"]["data_units_read"], str(2**128 - 1))
                self.assertEqual(sample["groups"]["process_count"]["process_count"], 1)
                self.assertIsNotNone(sample["groups"]["ports"])
                self.assertEqual(direct[3]["sample"]["groups"]["memory"]["activity"]["swapouts"]["status"], "reset")
                self.assertIsNone(direct[3]["sample"]["groups"]["temperatures"]["thermal_pressure_state"])
                self.assertFalse(direct[4]["available"])
                self.assertEqual(direct[4]["reason"], "clock_gap")
                if maximum:
                    self.assertEqual(len(sample["groups"]["cpu"]["cores"]), 256)
                    self.assertEqual(len(sample["groups"]["temperatures"]["fan_rpms"]), 16)
                    self.assertEqual(len(sample["groups"]["ports"]["ports"]), 17)
                if intel:
                    self.assertEqual(sample["sources"]["memory_bandwidth"]["status"], "unsupported")
                else:
                    self.assertEqual(sample["sources"]["memory_bandwidth"]["status"], "baseline")
                    self.assertEqual(direct[2]["sample"]["groups"]["memory_bandwidth"]["write_bps"], 1e9)
                    self.assertEqual(direct[3]["sample"]["groups"]["memory_bandwidth"]["write_bps"], 0)
                latest = follow[-2]["sample"]
                self.assertEqual(latest["sources"]["ssd"]["status"], "stale")
                self.assertIsNone(latest["groups"]["power"])

    def test_new_fields_follow_csv_and_reject_malformed_counters(self):
        _, frames = example_rows()
        sample = frames[0]["sample"]
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            base = Path(folder)
            writer = record.DailyWriter(base, 1024**2)
            writer.write(sample)
            writer.close()
            out = base / "csv"
            self.assertEqual(record.run_export(argparse.Namespace(session=writer.directory, output_dir=out), asmond), 0)
            self.assertIn(str(2**128 - 1), (out/"metrics.csv").read_text())
        for bad in (2**128, str(2**128), "-1", "01", "1e3", True):
            malformed = copy.deepcopy(sample)
            malformed["groups"]["ssd"]["data_units_read"] = bad
            with self.assertRaises(ValueError):
                record.validate_record(malformed)
        malformed = copy.deepcopy(sample)
        malformed["groups"]["ports"]["ports"]["usb_c_99"] = {}
        with self.assertRaises(ValueError):
            record.validate_record(malformed)
        future = copy.deepcopy(sample)
        future["groups"]["memory"]["pressure_state"] = "future-state"
        record.validate_record(future)

    def test_actual_mock_stream_record_and_follow_with_optional_groups(self):
        selected = (*record.OPTIONAL_GROUPS, "cpu", "memory", "battery", "temperatures")
        options = argparse.Namespace(mock=True, groups=selected, interval=1.0, duration=1.0,
                                     capabilities=False, format=record.STREAM_FORMAT)
        with support.forbid_live_readers(), mock.patch.object(record, "DailyWriter") as writer, tempfile.TemporaryFile("w+b") as output, contextlib.redirect_stdout(output):
            self.assertEqual(record.run_stream(options, asmond), 0)
            output.seek(0)
            frames = [json.loads(line) for line in output.read().splitlines()]
        writer.assert_not_called()
        sample = next(frame["sample"] for frame in frames if frame["available"])
        self.assertEqual(set(sample["groups"]), set(selected))
        self.assertTrue(all(source["status"] == "ok" for key, source in sample["sources"].items() if key in record.OPTIONAL_GROUPS))
        self.assertEqual(frames[-1]["state"], "ended")
        self.assertFalse(frames[-1]["available"])
        with tempfile.TemporaryDirectory() as folder, support.forbid_live_readers(), contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(asmond, "load_settings", return_value={}):
                options = asmond.build_parser().parse_args(["record", "--mock", "--groups", ",".join(selected), "--duration", "0.01", "--output-dir", folder])
            self.assertEqual(record.run_record(options, asmond), 0)
            session = next(Path(folder).iterdir())
            stored = [row for row in record.read_records(session) if row["type"] == "sample"]
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(record.run_follow(argparse.Namespace(session=session, once=True, poll_interval=0.5, stale_after=None), asmond), 0)
            followed = json.loads(output.getvalue())
            self.assertEqual(followed["state"], "ended")
            self.assertEqual(followed["sample"], stored[-1])

    def test_independent_owned_readers_close_on_failure(self):
        with mock.patch.object(asmond, "HOST_MACHINE", "arm64"), mock.patch.object(asmond, "StorageTemperatureCache") as storage, mock.patch.object(asmond, "MemoryBandwidthSampler") as bandwidth:
            capture = record.Capture(asmond, args("ssd", "memory_bandwidth"), None)
            bandwidth.return_value.close.side_effect = OSError("private native failure")
            with self.assertRaises(OSError):
                capture.close()
            storage.return_value.close.assert_called_once()

    def test_headless_capture_cleanup_failure_survives_terminal_shutdown(self):
        with mock.patch.object(record, "Capture") as factory:
            owner = factory.return_value
            owner.close.return_value = False
            pump = record.CapturePump(asmond, args("ssd", mock_mode=True), record.time.monotonic() - 1)
            pump.start()
            pump.thread.join(timeout=2)
            self.assertTrue(pump.snapshot()[2])
            self.assertIn("capture_cleanup_failed", pump.stop())
            self.assertIs(pump.capture, owner)
            owner.close.return_value = True
            self.assertIn("capture_cleanup_failed", pump.stop())
            self.assertIsNone(pump.capture)
            self.assertEqual(pump.stop(), [])

    def test_record_cannot_report_success_when_owned_reader_cleanup_fails(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()), mock.patch.object(record.Capture, "close", return_value=False):
            with mock.patch.object(asmond, "load_settings", return_value={}):
                options = asmond.build_parser().parse_args(["record", "--mock", "--groups", "ssd", "--duration", "0.01", "--output-dir", folder])
            self.assertEqual(record.run_record(options, asmond), 1)
            rows = list(record.read_records(next(Path(folder).iterdir())))
            self.assertEqual(rows[-1]["reason"], "cleanup_error")

    def test_hpm_connection_evidence_uses_explicit_physical_identity(self):
        item = {"PortType": 2, "PortNumber": 1, "ConnectionActive": False, "TransportsActive": []}
        known = record.usb_values(ports.usb_c_stats_from_item({}, hpm_items=[item]))
        self.assertFalse(known["ports"]["usb_c_1"]["connected"])
        item.pop("ConnectionActive")
        unknown = record.usb_values(ports.usb_c_stats_from_item({}, hpm_items=[item]))
        self.assertIsNone(unknown["ports"]["usb_c_1"]["connected"])
        duplicate = record.usb_values(ports.usb_c_stats_from_item({}, hpm_items=[item, item]))
        self.assertEqual(duplicate["ports"], {})
