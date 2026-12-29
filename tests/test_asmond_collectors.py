"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import argparse
import contextlib
import ctypes
import io
import importlib.util
import hashlib
import json
import sys
import os
import plistlib
import subprocess
import tempfile
import tarfile
import types
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond_smc


class AppleSiliconCollectorTests(support.IsolatedTestCase):
    @support.local_process_test
    def test_legacy_intel_collector_rejects_rosetta_before_collection(self):
        source = (PROJECT_ROOT / "tools/collect-intel-mac-research.sh").read_text()
        guard = source[source.index('ARCHITECTURE="'):source.index('SAMPLE_COUNT="')]
        guard = guard.replace('/usr/sbin/sysctl', 'fixture_sysctl')
        for arch, translated, override, expected in (
            ('x86_64', '', '0', 0), ('x86_64', '0', '0', 0),
            ('x86_64', '1', '0', 1), ('arm64', '0', '0', 1),
            ('x86_64', '1', '1', 0), ('arm64', '0', '1', 0),
        ):
            with self.subTest(arch=arch, translated=translated, override=override):
                script = 'uname() { printf "%s" "$FIXTURE_ARCH"; }; fixture_sysctl() { printf "%s" "$FIXTURE_TRANSLATED"; };\n' + guard + '\nprintf "guard-passed"\n'
                result = subprocess.run(['/bin/bash', '-c', script], capture_output=True, text=True, check=False,
                    env=dict(os.environ, FIXTURE_ARCH=arch, FIXTURE_TRANSLATED=translated, ASMOND_ALLOW_NON_INTEL=override))
                self.assertEqual(result.returncode, expected)
                self.assertEqual('guard-passed' in result.stdout, expected == 0)

    @classmethod
    def setUpClass(cls):
        path = PROJECT_ROOT / "tools/collect-apple-silicon-research.py"
        spec = importlib.util.spec_from_file_location("apple_silicon_collector", path)
        cls.collector = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.collector)

    def test_privacy_preserves_numeric_zero_and_false_not_identities(self):
        raw = {
            "IORegistryEntryName": "Private external disk",
            "USB Serial Number": "PRIVATE123", "IOUserClientCreator": "pid 123 PrivateApp",
            "Statistics": {"Bytes (Read)": 0, "active": False},
            "nested": [{"UUID": "private", "payload": b"PRIVATE123"}],
            "temperature": float("nan"), "VDOs": [0x12345678, b"\x78\x56\x34\x12"],
            "port": {"IORegistryEntryName": "Port-USB-C@1"},
        }
        result = self.collector.clean(raw)
        self.assertNotIn("PRIVATE123", json.dumps(result))
        self.assertNotIn("Private", json.dumps(result))
        self.assertEqual(result["Statistics"], {"Bytes (Read)": 0, "active": False})
        self.assertEqual(result["nested"][0]["payload"], {"redacted_binary_bytes": 10})
        self.assertIsNone(result["temperature"])
        self.assertEqual(result["VDOs"], [0x12345678, 0x12345678])
        self.assertEqual(result["port"]["IORegistryEntryName"], "Port-USB-C@1")

    def test_network_keeps_link_counter_positions_without_addresses(self):
        raw = (
            "Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll\n"
            "en0 1500 <Link#4> aa:bb:cc:dd:ee:ff 12 0 1234 56 0 5678 0\n"
            "en0 1500 192.168.1.0 192.168.1.7 12 - 1234 56 - 5678 -\n"
            "en0 1500 fe80:: fe80::1234 12 - 1234 56 - 5678 -\n"
        ).encode()
        text = self.collector.network_rows(raw)
        self.assertNotIn("aa:bb", text)
        self.assertNotIn("192.168", text)
        self.assertNotIn("fe80", text)
        parts = text.splitlines()[1].split()
        self.assertEqual(parts[6], "1234")
        self.assertEqual(parts[9], "5678")
        self.assertEqual(len(text.splitlines()), 2)

    def test_settings_whitelist_omits_profile_names_and_arbitrary_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({
                "show_io": False, "layout": "custom", "custom_grid": "columns",
                "custom_name": "PRIVATE PROFILE", "custom_profile": "PRIVATE PROFILE",
                "custom_layout": {"a": {"panel": "io"}}, "io_mode": ["bad"],
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"ASMOND_SETTINGS_DIR": directory}):
                result = self.collector.settings_visibility()
            self.assertEqual(result["custom_panel_counts"]["io"], 1)
            self.assertFalse(result["show_io"])
            self.assertNotIn("PRIVATE", json.dumps(result))
            self.assertNotIn("io_mode", result)

    def test_sensor_worker_only_enumerates_and_reads_sensor_keys(self):
        import struct

        calls = []
        keys = ("TC01", "F0Ac", "SSN ")

        class Reader:
            available = True
            connection = ctypes.c_uint32(1)
            def _call(self, data):
                calls.append(data.data8)
                output = asmond_smc._SMCKeyData()
                if data.data8 == 8:
                    output.key = int.from_bytes(keys[data.data32].encode(), "big")
                    return 0, output
                key = int(data.key).to_bytes(4, "big").decode()
                kind, raw = {
                    "#KEY": ("ui32", len(keys).to_bytes(4, "big")),
                    "TC01": ("flt ", struct.pack("<f", 43.25)),
                    "F0Ac": ("fpe2", (2000 * 4).to_bytes(2, "big")),
                }[key]
                output.key_info.data_size = len(raw)
                output.key_info.data_type = int.from_bytes(kind.encode(), "big")
                if data.data8 == 5:
                    for index, byte in enumerate(raw):
                        output.bytes[index] = byte
                return 0, output
            def close(self):
                pass

        smc = argparse.Namespace(AppleSMCTemperatureReader=Reader, _SMCKeyData=asmond_smc._SMCKeyData)
        app = argparse.Namespace(HID_TEMPS=argparse.Namespace(available=False))
        buffer = io.StringIO()
        original_path = list(sys.path)
        try:
            with mock.patch.object(self.collector.importlib, "import_module", side_effect=[smc, app]), mock.patch.object(self.collector.time, "sleep"), contextlib.redirect_stdout(buffer):
                self.collector.sensor_worker(Path("/test/libexec"))
        finally:
            sys.path[:] = original_path
        result = json.loads(buffer.getvalue())
        self.assertEqual(set(calls), {5, 8, 9})
        self.assertEqual(result["smc"]["keys"], ["F0Ac", "TC01"])
        self.assertEqual(result["smc"]["samples"][0]["values"]["F0Ac"]["value"], 2000)
        self.assertEqual(result["smc"]["samples"][0]["values"]["TC01"]["value"], 43.25)
        self.assertNotIn("SSN ", json.dumps(result))

    def test_worker_timeout_discards_unredacted_partial_output(self):
        with mock.patch.object(self.collector.subprocess, "run", side_effect=subprocess.TimeoutExpired("sensor", 45, output=b"PRIVATE")):
            code, output, error = self.collector.run(["sensor"], 45)
        self.assertEqual(code, 124)
        self.assertEqual(output, b"")
        self.assertNotIn(b"PRIVATE", error)

    def test_intel_mode_has_its_own_bundle_identity_and_rejects_rosetta(self):
        import tarfile

        calls = []
        def run(command, timeout=25):
            calls.append(command)
            if "sysctl.proc_translated" in command:
                return 1, b"", b"unknown oid"
            if "/usr/sbin/ioreg" in command or "/usr/sbin/system_profiler" in command:
                return 0, plistlib.dumps([]), b""
            if "--json" in command or "--sensor-worker" in command:
                return 0, b"{}", b""
            return 0, b"", b""
        with tempfile.TemporaryDirectory() as directory:
            with (
                mock.patch.object(sys, "argv", ["collector", "--intel", "idle", directory, "--skip-sudo"]),
                mock.patch.object(self.collector.platform, "system", return_value="Darwin"),
                mock.patch.object(self.collector.platform, "machine", return_value="x86_64"),
                mock.patch.object(self.collector.os, "geteuid", return_value=501, create=True),
                mock.patch.object(self.collector.os, "umask"),
                mock.patch.object(self.collector, "installed_libexec", return_value=Path("/test/libexec")),
                mock.patch.object(self.collector.shutil, "which", return_value="/test/asmond"),
                mock.patch.object(self.collector, "settings_visibility", return_value={}),
                mock.patch.object(self.collector, "run", side_effect=run),
                mock.patch.object(self.collector.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.collector.main()
            archive = next(Path(directory).glob("asmond-intel-mac-idle-*.tgz"))
            with tarfile.open(archive) as tar:
                entry = next(item for item in tar.getmembers() if item.name.endswith("/capture.json"))
                metadata = json.load(tar.extractfile(entry))
            self.assertEqual(metadata["native_arch"], "x86_64")
            self.assertEqual(metadata["platform"], "intel-mac")
            self.assertEqual(metadata["collector_version"], 3)
        self.assertTrue(any("machdep.cpu.model" in command for command in calls))
        with (
            mock.patch.object(sys, "argv", ["collector", "--intel", "idle"]),
            mock.patch.object(self.collector.platform, "system", return_value="Darwin"),
            mock.patch.object(self.collector.platform, "machine", return_value="x86_64"),
            mock.patch.object(self.collector, "run", return_value=(0, b"1\n", b"")),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as error:
                self.collector.main()
            self.assertEqual(error.exception.code, 2)

    def test_source_checkout_uses_current_python_without_an_installed_command(self):
        calls = []
        def run(command, timeout=25):
            calls.append(command)
            if "/usr/sbin/ioreg" in command or "/usr/sbin/system_profiler" in command:
                return 0, plistlib.dumps([]), b""
            if "--json" in command or "--sensor-worker" in command:
                return 0, b"{}", b""
            return 0, b"", b""
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source checkout"
            source.mkdir()
            for name in ("asmond.py", "asmond_smc.py"):
                (source / name).touch()
            with (
                mock.patch.object(sys, "argv", ["collector", "idle", directory, "--source-dir", str(source), "--skip-sudo"]),
                mock.patch.object(self.collector.platform, "system", return_value="Darwin"),
                mock.patch.object(self.collector.platform, "machine", return_value="arm64"),
                mock.patch.object(self.collector.os, "geteuid", return_value=501, create=True),
                mock.patch.object(self.collector.os, "umask"),
                mock.patch.object(self.collector, "installed_libexec", side_effect=AssertionError("must not require installation")),
                mock.patch.object(self.collector.shutil, "which", side_effect=AssertionError("must not use installed command")),
                mock.patch.object(self.collector, "settings_visibility", return_value={}),
                mock.patch.object(self.collector, "run", side_effect=run),
                mock.patch.object(self.collector.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.collector.main()
            self.assertFalse(any("doctor" in cmd or "report" in cmd or "/usr/bin/sudo" in cmd for cmd in calls))
            for command in calls:
                if "--json" in command or "--version" in command:
                    self.assertEqual(command[:2], [sys.executable, str(source.resolve() / "asmond.py")])
            worker = next(command for command in calls if "--sensor-worker" in command)
            self.assertEqual(worker[-1], str(source.resolve()))

    def test_partial_bundle_checksums_and_invalid_plists_fail_closed(self):
        import hashlib
        import tarfile

        commands = []
        def run(command, timeout=25):
            commands.append(command)
            if "/usr/sbin/ioreg" in command:
                return 0, b"PRIVATE invalid plist", b""
            if "--json" in command or "--sensor-worker" in command:
                return 0, b'{"ok": true}', b""
            return 0, b"", b""
        with tempfile.TemporaryDirectory() as directory:
            with (
                mock.patch.object(sys, "argv", ["collector", "test", directory, "--skip-sudo"]),
                mock.patch.object(self.collector.platform, "system", return_value="Darwin"),
                mock.patch.object(self.collector.platform, "machine", return_value="arm64"),
                mock.patch.object(self.collector.os, "geteuid", return_value=501, create=True),
                mock.patch.object(self.collector.os, "umask"),
                mock.patch.object(self.collector, "installed_libexec", return_value=Path("/test/libexec")),
                mock.patch.object(self.collector.shutil, "which", return_value="/test/asmond"),
                mock.patch.object(self.collector, "settings_visibility", return_value={"show_io": False}),
                mock.patch.object(self.collector, "run", side_effect=run),
                mock.patch.object(self.collector.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.collector.main()
            archive = next(Path(directory).glob("*.tgz"))
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertEqual(archive.with_suffix(".tgz.sha256").read_text().split()[0], digest)
            with tarfile.open(archive) as tar:
                members = tar.getmembers()
                self.assertTrue(all(item.uid == 0 and item.gid == 0 and item.mode == 0o600 for item in members))
                files = {Path(item.name).name: tar.extractfile(item).read() for item in members}
            self.assertNotIn(b"PRIVATE", b"".join(files.values()))
            self.assertIn("parse_error", json.loads(files["disk-0.status.json"]))
            self.assertNotIn("disk-0.json", files)
            self.assertFalse(json.loads(files["privileged-sampling.json"])["authorized"])
            for line in files["manifest.sha256"].decode().splitlines():
                expected, name = line.split("  ", 1)
                self.assertEqual(hashlib.sha256(files[name]).hexdigest(), expected)
        self.assertTrue(all("/usr/bin/sudo" not in command for command in commands))


class M2TemperatureComparisonCollectorTests(support.IsolatedTestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("m2_comparison", PROJECT_ROOT / "tools/compare-m2-max-temperatures.py")
        cls.collector = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.collector)

    def raw_reader(self, kind, raw):
        calls = []
        def call(request):
            calls.append(request.data8)
            reply = asmond_smc._SMCKeyData()
            reply.key_info.data_size = len(raw)
            reply.key_info.data_type = int.from_bytes(kind.encode(), "big")
            reply.bytes[:len(raw)] = raw
            return 0, reply
        reader = self.collector.RawSMC(asmond_smc, types.SimpleNamespace(_call=call))
        return reader, calls

    def test_numeric_bytes_timestamps_and_offsets_are_preserved_without_type_guess(self):
        import struct
        cases = [("flt ", struct.pack("<f", 6.7), 6.7), ("flt ", struct.pack("<f", 0), 0), ("flt ", struct.pack("<f", float("nan")), None), ("sp78", b"\xff\x80", -0.5), ("fpe2", (10000).to_bytes(2, "big"), 2500), ("ioft", bytes.fromhex("33331e0000000000"), None)]
        for kind, raw, expected in cases:
            reader, calls = self.raw_reader(kind, raw)
            value = reader.read("TCMb")
            self.assertEqual(calls, [9, 5])
            self.assertEqual(value["raw_hex"], raw.hex())
            if expected is None:
                self.assertIsNone(value["value"])
            else:
                self.assertAlmostEqual(value["value"], expected, places=5)
            self.assertLessEqual(value["start"]["monotonic_ns"], value["end"]["monotonic_ns"])
            self.assertEqual(reader.read("dSSN")["status"], "failed")
            self.assertEqual(calls, [9, 5])
        reader, _ = self.raw_reader("ch8*", b"SECRET")
        self.assertNotIn("raw_hex", reader.read("TCMb"))

    def test_read_failure_invalidates_key_info_and_has_no_previous_value(self):
        reader, calls = self.raw_reader("ui16", b"\x00\x00")
        self.assertEqual(reader.read("F0Ac")["value"], 0)
        real_call = reader.reader._call
        reader.reader._call = lambda request: (1, asmond_smc._SMCKeyData())
        failed = reader.read("F0Ac")
        self.assertEqual(failed["status"], "failed")
        self.assertNotIn("value", failed)
        self.assertNotIn("F0Ac", reader.info)
        reader.reader._call = real_call
        self.assertEqual(reader.read("F0Ac")["value"], 0)
        self.assertEqual(calls, [9, 5, 9, 5])

    def test_discovery_is_bounded_sensor_only_and_uses_no_write_operation(self):
        reader, calls = self.raw_reader("ui32", (4).to_bytes(4, "big"))
        old_call = reader.reader._call
        def call(request):
            if request.data8 != 8:
                return old_call(request)
            calls.append(8)
            reply = asmond_smc._SMCKeyData()
            if request.data32 == 3:
                return 1, reply
            reply.key = int.from_bytes([b"TCMb", b"F0Ac", b"dSSN"][request.data32], "big")
            return 0, reply
        reader.reader._call = call
        keys, status = reader.discover()
        self.assertEqual(keys, ["F0Ac", "TCMb"])
        self.assertEqual(status, {"reported_key_count": 4, "index_read_failures": 1})
        self.assertTrue(set(calls) <= {5, 8, 9})
        oversized, calls = self.raw_reader("ui32", (8193).to_bytes(4, "big"))
        with self.assertRaises(RuntimeError):
            oversized.discover()
        self.assertEqual(calls, [9, 5])

    def test_record_has_all_phases_per_read_timing_and_json_null_not_fake_zero(self):
        module = self.collector
        now = [0.0]
        raw = types.SimpleNamespace(read=lambda key: {"status": "failed", "start": module.stamp(), "end": module.stamp()})
        cpu = types.SimpleNamespace(read_cpu_load_snapshot=lambda: object(), cpu_usage_from_snapshots=lambda prev, cur: None if prev is None else 37.5)
        handle, events = io.StringIO(), []
        def advance(delay):
            now[0] += delay
        with mock.patch.object(module.time, "monotonic", side_effect=lambda: now[0]), mock.patch.object(module, "stamp", side_effect=lambda: {"unix_ns": 1000000000 + int(now[0]*1e9), "monotonic_ns": int(now[0]*1e9)}), mock.patch.object(module.time, "sleep", side_effect=advance), mock.patch.object(module, "hid_readings", return_value={"values": []}), contextlib.redirect_stdout(io.StringIO()):
            count = module.record(handle, raw, ["TCMb"], object(), cpu, 1, 0.5, events)
        frames = [json.loads(line) for line in handle.getvalue().splitlines()]
        self.assertEqual(count, 10)
        self.assertEqual([event["phase"] for event in events], [p[0] for p in module.PHASES])
        self.assertEqual(frames[0]["host_cpu_usage_pct"], None)
        self.assertEqual(frames[1]["host_cpu_usage_pct"], 37.5)
        self.assertEqual({frame["phase"] for frame in frames}, {p[0] for p in module.PHASES})
        self.assertTrue(all("value" not in frame["smc"]["TCMb"] for frame in frames))

    def test_hid_unknown_names_are_not_exported_and_missing_readings_remain_null(self):
        hid = types.SimpleNamespace(available=True, client=1, product_key=2)
        hid.cf = types.SimpleNamespace(CFArrayGetCount=lambda services: 2, CFArrayGetValueAtIndex=lambda services, index: index + 1, CFRelease=mock.Mock())
        hid._service_name = lambda service, key: "Private Computer Name" if service == 1 else "PMU tdie0"
        hid.iokit = types.SimpleNamespace(IOHIDEventSystemClientCopyServices=lambda client: 3, IOHIDServiceClientCopyEvent=lambda service, *args: 4 if service == 1 else 0, IOHIDEventGetFloatValue=lambda *args: 39.5)
        app = types.SimpleNamespace(HID_TEMPS=hid, IOHID_TEMP_TYPE=15, IOHID_TEMP_FIELD=1)
        result = self.collector.hid_readings(app)
        self.assertNotIn("Private Computer", json.dumps(result))
        self.assertEqual(result["values"][0]["sensor"], "unclassified sensor")
        self.assertEqual(result["values"][0]["value"], 39.5)
        self.assertIsNone(result["values"][1]["value"])
        self.assertEqual(result["values"][1]["sensor"], "PMU tdie0")
        self.assertEqual(hid.cf.CFRelease.call_count, 2)

    def test_package_is_private_checksummed_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "capture"
            directory.mkdir()
            self.collector.write_json(directory / "metadata.json", {"status": "interrupted"})
            target = self.collector.package(directory, Path(root))
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(target.with_suffix(".tgz.sha256").read_text().split()[0], hashlib.sha256(target.read_bytes()).hexdigest())
            with tarfile.open(target) as archive:
                self.assertTrue(all(m.uid == 0 and m.gid == 0 and m.mode == 0o600 and m.isfile() for m in archive))
                metadata = archive.extractfile("capture/metadata.json").read()
                manifest = archive.extractfile("capture/manifest.sha256").read().decode()
                self.assertEqual(manifest.split()[0], hashlib.sha256(metadata).hexdigest())
            before = target.read_bytes()
            with self.assertRaises(FileExistsError):
                self.collector.package(directory, Path(root))
            self.assertEqual(target.read_bytes(), before)

    def test_wrong_machine_is_rejected_before_loading_runtime_or_writing_capture(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(sys, "argv", ["compare", "--source-dir", str(PROJECT_ROOT), "--output-dir", root]), mock.patch.object(self.collector, "checked_identity", side_effect=RuntimeError("wrong machine")), mock.patch.object(self.collector.importlib, "import_module") as load, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.collector.main()
            load.assert_not_called()
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_identity_requires_native_nonroot_exact_model_and_topology(self):
        module = self.collector
        values = {"hw.model": "Mac14,5", "machdep.cpu.brand_string": "Apple M2 Max", "hw.perflevel0.logicalcpu": "8", "hw.perflevel1.logicalcpu": "4", "kern.osversion": "26A434"}
        with mock.patch.object(module.platform, "system", return_value="Darwin"), mock.patch.object(module.platform, "machine", return_value="arm64"), mock.patch.object(module.os, "geteuid", return_value=501), mock.patch.object(module, "sysctl", side_effect=values.get):
            self.assertEqual(module.checked_identity()["model"], "Mac14,5")
            for key, invalid in (("hw.model", "Mac14,6"), ("machdep.cpu.brand_string", "Apple M2 Pro"), ("hw.perflevel0.logicalcpu", "4")):
                with mock.patch.dict(values, {key: invalid}), self.assertRaises(RuntimeError):
                    module.checked_identity()
            with mock.patch.object(module.os, "geteuid", return_value=0), self.assertRaises(RuntimeError):
                module.checked_identity()
            with mock.patch.object(module.platform, "machine", return_value="x86_64"), self.assertRaises(RuntimeError):
                module.checked_identity()
            with mock.patch.object(module.platform, "system", return_value="Linux"), self.assertRaises(RuntimeError):
                module.checked_identity()

    def test_interrupted_main_finalizes_received_samples_and_closes_reader(self):
        reader = types.SimpleNamespace(available=True, close=mock.Mock())
        fake_smc = types.SimpleNamespace(AppleSMCTemperatureReader=lambda: reader)
        module = self.collector
        def record(handle, *args):
            handle.write('{"phase":"idle","smc":{}}\n')
            raise KeyboardInterrupt
        with tempfile.TemporaryDirectory() as root, mock.patch.object(sys, "argv", ["compare", "--source-dir", str(PROJECT_ROOT), "--output-dir", root]), mock.patch.object(module, "checked_identity", return_value={"model": "Mac14,5"}), mock.patch("builtins.input", return_value=""), mock.patch.object(module.importlib, "import_module", side_effect=[fake_smc, types.SimpleNamespace(VERSION="0.8.0-dev"), object()]), mock.patch.object(module.RawSMC, "discover", return_value=(["TCMb"], {})), mock.patch.object(module, "record", side_effect=record), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(module.main(), 130)
            reader.close.assert_called_once()
            with tarfile.open(next(Path(root).glob("*.tgz"))) as archive:
                content = {Path(m.name).name: archive.extractfile(m).read() for m in archive}
                self.assertEqual(json.loads(content["metadata.json"])["status"], "interrupted")
                self.assertEqual(json.loads(content["samples.jsonl"])["phase"], "idle")
            self.assertFalse(any(p.is_dir() for p in Path(root).iterdir()))
