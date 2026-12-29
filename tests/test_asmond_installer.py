"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import argparse
import contextlib
import io
import gzip
import hashlib
import json
import shutil
import signal
import sys
import os
import subprocess
import tempfile
import tarfile
import unittest
from pathlib import Path
from unittest import mock
from tests.asmond_test_support import asmond


class PackagingTests(support.IsolatedTestCase):
    @support.local_process_test
    def test_intel_collector_redacts_process_task_names_and_pids(self) -> None:
        script_path = PROJECT_ROOT / "tools" / "collect-intel-mac-research.sh"
        script = script_path.read_text(encoding="utf-8")
        function = script.split("sanitize_text() {", 1)[1].split("\n}\n\nsanitize_plist()", 1)[0]
        sanitizer = function.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        header = (script_path.parents[1] / "tests/fixtures/process_gpu_zero.txt").read_text().splitlines()[0]
        task_text = (
            f"proc_pidpath 735 failed(0)\n{header}\n"
            f"{'mdsync 123':35}{82135:<7}410.38 11.58 0.00 0.00 11.80 3.93 0.00 15.62\n"
            f"{'ALL_TASKS':35}{-2:<7}500.00 20.00 1.00 2.00 3.00 4.00 5.00 6.00\n"
            f"{'Unexpected 444':35}{8481:<7}1 2 3 4 5 6 7\n"
            f"{'Unknown':35}{8482:<7}1 2 3 4 5 6 n/a 8\n"
            f"{header.removesuffix('  Energy Impact')}\n"
            f"{'Another app':35}{8483:<7}1 2 3 4 5 6 7\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.txt"
            target = Path(tmp) / "target.txt"
            source.write_text(task_text, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-", str(source), str(target), "process-tasks"],
                input=sanitizer,
                text=True,
                check=False,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            redacted = target.read_text(encoding="utf-8")

        self.assertIn("proc_pidpath <pid> failed", redacted)
        self.assertIn("process_002 1002 1 2 3 4 5 6 7", redacted)
        self.assertIn("Omitted 2 unrecognized task lines", redacted)
        for private in ("Unexpected", "Unknown", "Another app", "8481", "8482", "8483"):
            self.assertNotIn(private, redacted)
        self.assertIn("process_001 1001 410.38", redacted)
        self.assertIn("all_tasks -2 500.00", redacted)
        self.assertNotIn("mdsync", redacted)
        self.assertNotIn("82135", redacted)
        self.assertNotIn("735", redacted)

    @support.local_process_test
    def test_task_plist_rejects_unrecognized_process_details(self):
        import plistlib
        script = (PROJECT_ROOT / "tools/collect-intel-mac-research.sh").read_text()
        sanitizer = script.split("sanitize_plist() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        with tempfile.TemporaryDirectory() as root:
            source, target = Path(root) / "raw", Path(root) / "clean"
            source.write_bytes(plistlib.dumps({"tasks": [
                {"pid": 45, "name": "SECRET"}, {"pid": 44, "comm": "SECRET", "cpu_energy": 1},
                {"pid": 42, "child": {"pid": 43, "name": "SECRET"}}]}))
            result = subprocess.run([sys.executable, "-", str(source), str(target)],
                                    input=sanitizer, text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = plistlib.loads(target.read_bytes())
            self.assertEqual(data["tasks"], [{"pid": 1001, "cpu_energy": 1}])
            self.assertEqual(data["tasks_omitted"], 2)

    @support.local_process_test
    def test_intel_collector_redacts_boot_arguments_in_default_text_mode(self) -> None:
        script_path = PROJECT_ROOT / "tools" / "collect-intel-mac-research.sh"
        script = script_path.read_text(encoding="utf-8")
        function = script.split("sanitize_text() {", 1)[1].split("\n}\n\nsanitize_plist()", 1)[0]
        sanitizer = function.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.txt"
            target = Path(tmp) / "target.txt"
            source.write_text(
                "Boot arguments: keepsyms=1 api_token=private-value\n"
                "proc_pidpath 735 failed(0)\n"
                "OS version: 23J30\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-", str(source), str(target), "text"],
                input=sanitizer,
                text=True,
                check=False,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            redacted = target.read_text(encoding="utf-8")

        self.assertEqual(
            redacted,
            "Boot arguments: <redacted>\nproc_pidpath <pid> failed(0)\nOS version: 23J30\n",
        )
        self.assertNotIn("private-value", redacted)
        self.assertNotIn("735", redacted)

    @support.local_process_test
    def test_intel_collector_tui_harness_supports_timed_soak(self) -> None:
        script_path = PROJECT_ROOT / "tools" / "collect-intel-mac-research.sh"
        script = script_path.read_text(encoding="utf-8")
        function = script.split("run_tui_smoke() {", 1)[1].split("\n}\n\ncat >", 1)[0]
        harness = function.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            fake_tui = target / "fake_tui.py"
            status_path = target / "status.txt"
            fake_tui.write_text(
                """
import os
import select
import sys
import time
import tty

assert os.environ.get("TERM") == "xterm-256color"
tty.setcbreak(sys.stdin.fileno())
counter = 0
while True:
    print(f"last sample 12:00:{counter % 60:02d}", flush=True)
    ready, _, _ = select.select([sys.stdin], [], [], 0.05)
    if ready and sys.stdin.read(1) == "q":
        break
    counter += 1
    time.sleep(0.01)
""".lstrip(),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-", str(status_path), "1", sys.executable, str(fake_tui)],
                env={**os.environ, "TERM": "dumb"},
                input=harness,
                text=True,
                check=False,
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            values = dict(
                line.split("=", 1)
                for line in status_path.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )

        self.assertEqual(values["exit_code"], "0")
        self.assertEqual(values["quit_sent"], "1")
        self.assertEqual(values["requested_seconds"], "1")
        self.assertEqual(values["traceback_seen"], "0")
        self.assertEqual(values["sudo_refresh_failed_seen"], "0")
        self.assertEqual(values["sampler_restart_seen"], "0")
        self.assertEqual(values["stale_seen"], "0")
        self.assertEqual(values["activity_windows_expected"], "1")
        self.assertEqual(values["activity_windows_seen"], "1")
        self.assertEqual(values["activity_windows_missed"], "0")
        self.assertGreaterEqual(int(values["sample_timestamps_seen"]), 2)
        self.assertGreater(int(values["bytes_seen"]), 0)

    @support.local_process_test
    def test_install_layout_runs_with_helper_modules_beside_entrypoint(self) -> None:
        root = PROJECT_ROOT
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            shutil.copy2(root / "asmond.py", target / "asmond.py")
            shutil.copytree(root / "asmond_app", target / "asmond_app", ignore=shutil.ignore_patterns("__pycache__"))
            proc = subprocess.run(
                [sys.executable, str(target / "asmond.py"), "--version"],
                cwd="/tmp",
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, f"Asmond {asmond.VERSION}\n")

    def test_manual_version_matches_runtime(self) -> None:
        manual_header = (PROJECT_ROOT / "man" / "asmond.1").read_text(encoding="utf-8").splitlines()[0]
        self.assertIn(f'"Asmond {asmond.VERSION}"', manual_header)


class DirectInstallerTests(support.DirectInstallerFixtures, support.IsolatedTestCase):
    local_processes = True  # Filesystem/launcher integration in temporary roots.





    def test_release_builder_rejects_dev_by_default_and_is_reproducible_without_history(self):
        if "-dev" in asmond.VERSION:
            with self.assertRaisesRegex(ValueError, "Development"):
                self.builder.build_archive(self.root, self.base / "refused")
        first, _checksum = self.builder.build_archive(self.root, self.base / "one", allow_dev=True)
        second, _checksum = self.builder.build_archive(self.root, self.base / "two", allow_dev=True)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        with tarfile.open(first) as archive:
            members = archive.getmembers()
        self.assertEqual({"/".join(m.name.split("/")[1:]) for m in members}, set(self.installer.PACKAGE_FILES))
        self.assertTrue(all(m.isfile() and m.uid == m.gid == m.mtime == 0 and not m.uname and not m.gname for m in members))
        with self.assertRaisesRegex(ValueError, "overwrite"):
            self.builder.build_archive(self.root, self.base / "one", allow_dev=True)

    def test_local_install_launcher_quoting_real_smoke_and_settings_are_untouched(self):
        args = self.arguments()
        self.install(args)
        config, version = self.installer.read_installation(self.prefix)
        self.assertEqual(version, asmond.VERSION)
        self.assertEqual(config["python"], str(Path(sys.executable).absolute()))
        self.assertEqual((self.prefix / ".asmond-install.json").stat().st_mode & 0o777, 0o600)
        result = subprocess.run([str(self.bin_dir / "asmond"), "--version"], cwd="/tmp", capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"Asmond {asmond.VERSION}\n")
        self.assertFalse((self.prefix / ".install.lock").exists())
        self.assertFalse(any(path.name.startswith(".candidate-") for path in (self.prefix / "releases").iterdir()))

    def test_reactivation_tracks_the_last_active_version_and_restores_metadata_on_failure(self):
        first, second, third = (self.package(version) for version in ("1.4.1", "1.4.2", "1.4.3"))
        for candidate in (first, second, third):
            self.install(self.arguments(candidate))
        for _ in range(2):
            self.install(self.arguments(third, rollback=True, archive=None, version=None, sha256=None))
        meta = self.prefix / "releases" / third[2] / ".asmond-release.json"
        previous = meta.read_bytes()
        with mock.patch.object(self.installer, "activate", side_effect=OSError("fixture failure")):
            with self.assertRaises(OSError):
                self.install(self.arguments(third, update=True))
        self.assertEqual(meta.read_bytes(), previous)
        self.install(self.arguments(third, update=True))
        self.install(self.arguments(third, rollback=True, archive=None, version=None, sha256=None))
        self.assertEqual(self.installer.read_installation(self.prefix)[1], first[2])

    def test_update_and_rollback_are_atomic_and_never_downgrade_implicitly(self):
        original = self.package()
        self.install(self.arguments(original))
        newer = self.package(self.newer_version)
        self.install(self.arguments(newer, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)
        self.install(self.arguments(original, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)
        self.install(self.arguments(original, archive=None, sha256=None, version=None, rollback=True))
        self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")
        self.assertTrue((self.prefix / "releases" / self.newer_version / "asmond.py").is_file())
        self.install(self.arguments(newer, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)
        self.install(self.arguments(original, archive=None, sha256=None, version=None, rollback=True))
        retained = self.prefix / "releases" / self.newer_version / "asmond.py"
        retained.write_text(retained.read_text() + "\n# local modification\n")
        with self.assertRaisesRegex(self.installer.InstallError, "modified"):
            self.install(self.arguments(newer, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")

    def test_failed_candidate_checksum_or_smoke_leaves_the_active_version_unchanged(self):
        self.install(self.arguments())
        newer = self.package(self.newer_version)
        before = (self.prefix / ".asmond-install.json").read_bytes()
        for overrides in ({"sha256": "0" * 64}, {}):
            with mock.patch.object(self.installer, "smoke_test", side_effect=self.installer.InstallError("candidate failed")):
                with self.assertRaises(self.installer.InstallError):
                    self.install(self.arguments(newer, update=True, **overrides))
            self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")
            self.assertEqual((self.prefix / ".asmond-install.json").read_bytes(), before)
            self.assertFalse((self.prefix / "releases" / self.newer_version).exists())

    def test_rollback_checks_retained_bytes_and_links_before_any_candidate_execution(self):
        original, newer = self.package(), self.package(self.newer_version)
        self.install(self.arguments(original))
        self.install(self.arguments(newer, update=True))
        old_module = self.prefix / "releases" / original[2] / "asmond_app" / "asmond_record.py"
        content = old_module.read_bytes()
        marker = self.base / "unexpected-code-executed"
        old_module.write_bytes(content + f'\nfrom pathlib import Path as _P\n_P({str(marker)!r}).write_text("executed")\n'.encode())
        rollback = self.arguments(original, archive=None, sha256=None, version=None, rollback=True)
        with mock.patch.object(self.installer, "smoke_test", wraps=self.installer.smoke_test) as smoke:
            with self.assertRaisesRegex(self.installer.InstallError, "modified"):
                self.install(rollback)
            smoke.assert_not_called()
        self.assertFalse(marker.exists())
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)
        outside = self.base / "outside.py"
        outside.write_bytes(content)
        old_module.unlink()
        old_module.symlink_to(outside)
        with mock.patch.object(self.installer, "smoke_test") as smoke:
            with self.assertRaises(self.installer.InstallError):
                self.install(rollback)
            smoke.assert_not_called()
        self.assertEqual(outside.read_bytes(), content)
        old_module.unlink()
        old_module.write_bytes(content)
        self.install(rollback)
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + original[2])

    def test_archive_extraction_uses_the_exact_bounded_bytes_that_were_hashed(self):
        archive, digest, version = self.package()
        changed = self.base / "changed.tar.gz"
        marker = b"\n# archive changed after verification\n"
        with tarfile.open(archive, "r:gz") as source, tarfile.open(changed, "w:gz") as output:
            for member in source:
                data = source.extractfile(member).read()
                if member.name.endswith("/asmond_record.py"):
                    data += marker
                member.size = len(data)
                output.addfile(member, io.BytesIO(data))
        real_gzip = self.installer.gzip.GzipFile
        def replace_path(**kwargs):
            shutil.copyfile(changed, archive)
            return real_gzip(**kwargs)
        destination = self.base / "extracted"
        destination.mkdir()
        with mock.patch.object(self.installer.gzip, "GzipFile", side_effect=replace_path):
            self.installer.extract_package(archive, digest, version, destination)
        self.assertFalse((destination / "asmond_app" / "asmond_record.py").read_bytes().endswith(marker))
        self.assertNotEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), digest)
        with mock.patch.object(self.installer, "MAX_ARCHIVE_BYTES", 10):
            with self.assertRaisesRegex(self.installer.InstallError, "Archive exceeds"):
                self.installer.extract_package(archive, digest, version, destination)

    def test_builder_rejects_extra_runtime_and_missing_required_module_before_creating_assets(self):
        package = self.package()
        source = self.base / ("source-" + package[2])
        extra = source / "asmond_local_scratch.py"
        extra.write_text("SYNTHETIC_PRIVATE_NOTE = True\n")
        with self.assertRaisesRegex(ValueError, "Unexpected runtime"):
            self.builder.build_archive(source, self.base / "bad-extra", allow_dev=True)
        self.assertFalse((self.base / "bad-extra").exists())
        extra.unlink()
        (source / "asmond_app" / "asmond_record.py").unlink()
        with self.assertRaisesRegex(ValueError, "Missing"):
            self.builder.build_archive(source, self.base / "bad-missing", allow_dev=True)
        self.assertFalse((self.base / "bad-missing").exists())

    def test_real_smoke_rejects_wrong_version_and_bad_manual(self):
        archive, digest, version = self.package()
        extracted = self.base / "extracted"
        extracted.mkdir()
        self.installer.extract_package(archive, digest, version, extracted)
        with self.assertRaisesRegex(self.installer.InstallError, "versions do not match"):
            self.installer.smoke_test(sys.executable, extracted, "0.8.99")
        for manual in ("bad manual\n", ""):
            (extracted / "man/asmond.1").write_text(manual)
            with self.assertRaisesRegex(self.installer.InstallError, "Manual"):
                self.installer.smoke_test(sys.executable, extracted, version)
        outputs = [subprocess.CompletedProcess([], 0, f"Asmond {version}\n", ""), subprocess.CompletedProcess([], 0, "[]", "")]
        with mock.patch.object(self.installer.subprocess, "run", side_effect=outputs):
            with self.assertRaisesRegex(self.installer.InstallError, "report version"):
                self.installer.smoke_test(sys.executable, extracted, version)

    def test_foreign_directories_commands_and_symlinks_are_never_overwritten(self):
        args = self.arguments()
        with self.assertRaisesRegex(self.installer.InstallError, "Cellar"):
            self.install(self.arguments((Path(args.archive), args.sha256, args.version), bin_dir=str(self.base / "Cellar/package/bin")))
        self.assertFalse(self.prefix.exists())
        self.prefix.mkdir()
        foreign = self.prefix / "keep.txt"
        foreign.write_text("keep")
        with self.assertRaisesRegex(self.installer.InstallError, "unmanaged"):
            self.install(args)
        self.assertEqual(foreign.read_text(), "keep")
        self.prefix = self.base / "other"
        self.bin_dir.mkdir()
        command = self.bin_dir / "asmond"
        command.symlink_to(foreign)
        with self.assertRaises(self.installer.InstallError):
            self.install(self.arguments((Path(args.archive), args.sha256, args.version)))
        self.assertTrue(command.is_symlink())
        self.assertEqual(foreign.read_text(), "keep")

    def test_unsupported_os_and_root_are_rejected_before_downloads_or_install_writes(self):
        args = self.arguments(archive=None, sha256=None, version=None)
        for system in ("Linux", "Windows"):
            with mock.patch.object(self.installer.platform, "system", return_value=system), mock.patch.object(self.installer, "curl_download") as download:
                with self.assertRaisesRegex(self.installer.InstallError, "not supported"):
                    self.install(args)
                download.assert_not_called()
        with mock.patch.object(self.installer.os, "geteuid", return_value=0), mock.patch.object(self.installer, "curl_download") as download:
            with self.assertRaisesRegex(self.installer.InstallError, "normal user"):
                self.install(args)
            download.assert_not_called()
        self.assertFalse(self.prefix.exists())

    def test_archive_traversal_links_duplicates_missing_members_and_bombs_are_rejected(self):
        for member_name, kind, count in (("asmond-0.8.1/../../escape", "file", 1),
                                         ("asmond-0.8.1/asmond.py", "link", 1),
                                         ("asmond-0.8.1/asmond.py", "file", 2),
                                         ("asmond-0.8.1/asmond.py", "file", 1)):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as archive:
                for _ in range(count):
                    info = tarfile.TarInfo(member_name)
                    if kind == "link":
                        info.type = tarfile.SYMTYPE
                        info.linkname = "../../outside"
                        archive.addfile(info)
                    else:
                        info.size = 1
                        archive.addfile(info, io.BytesIO(b"x"))
            archive_file = self.base / "bad.tgz"
            archive_file.write_bytes(data.getvalue())
            destination = self.base / "candidate"
            destination.mkdir(exist_ok=True)
            with self.assertRaises(self.installer.InstallError):
                self.installer.extract_package(archive_file, hashlib.sha256(data.getvalue()).hexdigest(), "0.8.1", destination)
            self.assertEqual(list(destination.iterdir()), [])
        payload = gzip.compress(b"x" * 4096)
        archive_file.write_bytes(payload)
        with mock.patch.object(self.installer, "MAX_ARCHIVE_BYTES", 1024):
            with self.assertRaisesRegex(self.installer.InstallError, "Unpacked"):
                self.installer.extract_package(archive_file, hashlib.sha256(payload).hexdigest(), "0.8.1", destination)
        self.assertFalse((self.base / "escape").exists())

    def test_release_selection_requires_stable_matching_assets_and_strict_checksum(self):
        name = "asmond-0.8.1.tar.gz"
        base = "https://github.com/Fxxrz/asmond/releases/download/v0.8.1/"
        good = {"tag_name": "v0.8.1", "draft": False, "prerelease": False,
                "assets": [{"name": item, "browser_download_url": base + item} for item in (name, name + ".sha256")]}
        def downloader(url, destination, _limit):
            if "api.github.com" in url:
                destination.write_text(json.dumps(metadata))
            elif url.endswith(".sha256"):
                destination.write_text("a" * 64 + "  " + name + "\n")
            else:
                destination.write_bytes(b"archive")
        for metadata in (good, {**good, "draft": True}, {**good, "prerelease": True},
                         {**good, "tag_name": "v0.8.1-dev"}, {**good, "assets": []},
                         {**good, "assets": [{"name": name, "browser_download_url": "https://example.com/wrong"}]}):
            with mock.patch.object(self.installer, "curl_download", side_effect=downloader):
                if metadata is good:
                    self.assertEqual(self.installer.release_download(None, self.base)[0], "0.8.1")
                else:
                    with self.assertRaises(self.installer.InstallError):
                        self.installer.release_download(None, self.base)

    def test_unmanaged_update_shadowed_command_and_active_lock_are_rejected(self):
        args = self.arguments()
        with self.assertRaisesRegex(self.installer.InstallError, "not a direct"):
            self.install(self.arguments((Path(args.archive), args.sha256, args.version), update=True))
        with mock.patch.object(self.installer.shutil, "which", return_value="/usr/local/bin/asmond"):
            with self.assertRaisesRegex(self.installer.InstallError, "already on PATH"):
                self.install(self.arguments((Path(args.archive), args.sha256, args.version), allow_shadow=False))
        self.install(args)
        lock = self.prefix / ".install.lock"
        lock.mkdir()
        newer = self.package(self.newer_version)
        with self.assertRaisesRegex(self.installer.InstallError, "Another installer"):
            self.install(self.arguments(newer, update=True))
        self.assertTrue(lock.is_dir())
        self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")

    def test_path_setup_is_opt_in_idempotent_and_does_not_follow_profile_symlinks(self):
        home = self.base / "fake home"
        home.mkdir()
        with mock.patch.object(self.installer.Path, "home", return_value=home), mock.patch.dict(os.environ, {"SHELL": "/bin/zsh"}), contextlib.redirect_stdout(io.StringIO()):
            self.installer.add_path(self.bin_dir)
            first = (home / ".zprofile").read_bytes()
            self.installer.add_path(self.bin_dir)
            self.assertEqual((home / ".zprofile").read_bytes(), first)
            target = home / "untouched"
            target.write_text("keep")
            (home / ".bash_profile").symlink_to(target)
            with mock.patch.dict(os.environ, {"SHELL": "/bin/bash"}):
                with self.assertRaises(self.installer.InstallError):
                    self.installer.add_path(self.bin_dir)
            self.assertEqual(target.read_text(), "keep")

    def test_shell_platform_guard_precedes_bootstrap_and_help_does_not_download(self):
        script = (self.root / "install.sh").read_text()
        head = script.split("requested_python=", 1)[0]
        for name in ("Linux", "MINGW64_NT"):
            unsupported = head.replace('$(/usr/bin/uname -s)', name)
            result = subprocess.run(["/bin/bash", "-c", unsupported], capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not supported", result.stderr)
        result = subprocess.run(["/bin/bash", str(self.root / "install.sh"), "--help"], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--update", result.stdout)
        self.assertTrue((self.root / "install.sh").is_file())

    def test_update_cli_dispatches_only_managed_installs_before_any_telemetry(self):
        release = self.base / "direct/releases/0.8.1"
        release.mkdir(parents=True)
        (release / "install.sh").write_text("installer")
        (self.base / "direct/.asmond-install.json").write_text("{}")
        with mock.patch.object(asmond, "__file__", str(release / "asmond_app" / "asmond_cli.py")), mock.patch.object(asmond.subprocess, "call", return_value=0) as call, mock.patch.object(asmond, "ensure_powermetrics_access") as access:
            self.assertEqual(asmond.main(["--update"]), 0)
            self.assertEqual(call.call_args.args[0], ["/bin/bash", str(release / "install.sh"), "--update", "--prefix", str(self.base / "direct"), "--python", sys.executable])
            access.assert_not_called()
        with mock.patch.object(asmond.subprocess, "call") as call, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(asmond.main(["--update"]), 1)
            call.assert_not_called()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            asmond.main(["--update", "--remove-settings"])

    def test_real_shell_bootstrap_installs_local_archive_without_network_or_homebrew_writes(self):
        archive, digest, version = self.package()
        result = subprocess.run(["/bin/bash", str(self.root / "install.sh"), "--yes", "--allow-shadow",
                                 "--prefix", str(self.prefix), "--bin-dir", str(self.bin_dir),
                                 "--python", sys.executable, "--archive", str(archive), "--sha256", digest, "--version", version],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Installed Asmond " + version, result.stdout)
        self.assertTrue((self.bin_dir / "asmond").is_file())
        self.assertTrue((self.root / "install.sh").is_file())

    @unittest.skipUnless(hasattr(os, "forkpty"), "requires a real controlling terminal")
    def test_confirmation_reads_and_writes_a_real_nonseekable_terminal(self):
        script = (self.root / "install.sh").read_text()
        engine = script.split("<<'ASMOND_INSTALLER_PY'\n", 1)[1].rsplit("\nASMOND_INSTALLER_PY", 1)[0]
        child = self.base / "terminal-check.py"
        child.write_text(
            "namespace = {'__name__': 'installer_terminal_test'}\n"
            f"exec(compile({engine!r}, 'installer', 'exec'), namespace)\n"
            "assert namespace['confirm']('Approve?') is True\n"
            "assert namespace['ask']('Default?', 'kept') == 'kept'\n"
            "assert namespace['confirm']('Decline?') is False\n"
            "print('TERMINAL_CHECK_OK', flush=True)\n"
        )
        # Fork only in this fresh helper process, before any threads exist. The
        # child owns a real /dev/tty even when the test runner has piped stdin.
        harness = r'''
import os, pty, select, signal, sys, time
pid, terminal = pty.fork()
if pid == 0:
    os.execv(sys.executable, [sys.executable, '-I', sys.argv[1]])
output = bytearray()
reaped = False
try:
    for prompt, answer in ((b'Approve? [y/N]', b'yes\n'), (b'Default?', b'\n'), (b'Decline? [y/N]', b'no\n')):
        deadline = time.monotonic() + 5
        while prompt not in output:
            assert time.monotonic() < deadline, bytes(output)
            if select.select([terminal], [], [], .05)[0]:
                data = os.read(terminal, 65536)
                assert data, bytes(output)
                output.extend(data)
        os.write(terminal, answer)
    deadline = time.monotonic() + 5
    while b'TERMINAL_CHECK_OK' not in output:
        assert time.monotonic() < deadline, bytes(output)
        if select.select([terminal], [], [], .05)[0]:
            data = os.read(terminal, 65536)
            assert data, bytes(output)
            output.extend(data)
    _, status = os.waitpid(pid, 0)
    reaped = True
    assert os.waitstatus_to_exitcode(status) == 0, bytes(output)
    print('TERMINAL_CHECK_OK')
finally:
    if not reaped:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)
    os.close(terminal)
'''
        result = subprocess.run([sys.executable, "-I", "-c", harness, str(child)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("TERMINAL_CHECK_OK", result.stdout)

    def test_failed_activation_keeps_the_previous_command_usable(self):
        self.install(self.arguments())
        newer = self.package(self.newer_version)
        with mock.patch.object(self.installer, "activate", side_effect=OSError("simulated activation failure")):
            with self.assertRaises(OSError):
                self.install(self.arguments(newer, update=True))
        self.assertEqual(os.readlink(self.prefix / "current"), f"releases/{asmond.VERSION}")
        result = subprocess.run([str(self.bin_dir / "asmond"), "--version"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.stdout, f"Asmond {asmond.VERSION}\n")
        self.assertFalse((self.prefix / ".install.lock").exists())

    def test_failed_first_install_can_retry_same_prefix(self):
        args = self.arguments()
        blocked = self.base / "regular file"
        blocked.write_text("keep me")
        with self.assertRaises(self.installer.InstallError):
            self.install(argparse.Namespace(**{**vars(args), "bin_dir": str(blocked / "bin")}))
        self.assertFalse(self.prefix.exists())
        self.assertEqual(blocked.read_text(), "keep me")

        atomic_file = self.installer.atomic_file

        def fail_metadata(path, *values, **kwargs):
            if path.name == ".asmond-install.json":
                raise OSError("simulated metadata write failure")
            return atomic_file(path, *values, **kwargs)

        with mock.patch.object(self.installer, "atomic_file", side_effect=fail_metadata):
            with self.assertRaisesRegex(OSError, "metadata write failure"):
                self.install(args)
        self.assertEqual(list(self.prefix.iterdir()), [])
        self.assertFalse((self.bin_dir / "asmond").exists())
        self.install(args)
        self.assertEqual(self.installer.read_installation(self.prefix)[1], asmond.VERSION)

    def test_first_install_signals_cannot_break_activation_or_leave_lock(self):
        args = self.arguments()
        activate = self.installer.activate
        previous_int = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous_int)
        previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        try:
            for signum in (signal.SIGINT, signal.SIGTERM):
                for after in (False, True):
                    with self.subTest(signum=signum, after=after):
                        self.prefix = self.base / f"prefix-{signum}-{after}"
                        self.bin_dir = self.base / f"bin-{signum}-{after}"
                        args.prefix, args.bin_dir = str(self.prefix), str(self.bin_dir)

                        def interrupted(*values):
                            if not after:
                                signal.raise_signal(signum)
                            activate(*values)
                            if after:
                                signal.raise_signal(signum)

                        error = KeyboardInterrupt if signum == signal.SIGINT else SystemExit
                        with mock.patch.object(self.installer, "activate", side_effect=interrupted):
                            with self.assertRaises(error):
                                self.install(args)
                        self.assertEqual(self.installer.read_installation(self.prefix)[1], asmond.VERSION)
                        self.assertTrue((self.bin_dir / "asmond").is_file())
                        self.assertFalse((self.prefix / ".install.lock").exists())
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_unsafe_launcher_path_is_rejected_before_install_and_on_update(self):
        args = self.arguments()
        shared = self.base / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        for folder in (shared, shared / "bin"):
            with self.subTest(folder=folder), self.assertRaisesRegex(self.installer.InstallError, "Unsafe"):
                self.install(argparse.Namespace(**{**vars(args), "bin_dir": str(folder)}))
            self.assertFalse((folder / "asmond").exists())
            self.assertFalse(self.prefix.exists())
        self.install(args)
        self.bin_dir.chmod(0o777)
        args.update = True
        with self.assertRaisesRegex(self.installer.InstallError, "Unsafe"):
            self.install(args)
        self.assertEqual(self.installer.read_installation(self.prefix)[1], asmond.VERSION)

    def test_installer_checks_native_acls_on_directories_and_launcher(self):
        args = self.arguments()

        def acl(path, entry):
            subprocess.run(["/bin/chmod", "+a", entry, str(path)], check=True, capture_output=True)
            self.addCleanup(subprocess.run, ["/bin/chmod", "-N", str(path)], check=True, capture_output=True)

        shared = self.base / "shared-acl"
        shared.mkdir(mode=0o700)
        acl(shared, "everyone allow search,add_file,delete_child")
        self.assertEqual(shared.stat().st_mode & 0o777, 0o700)
        for folder in (shared, shared / "bin"):
            with self.subTest(folder=folder), self.assertRaisesRegex(self.installer.InstallError, "Unsafe macOS ACL"):
                self.install(argparse.Namespace(**{**vars(args), "bin_dir": str(folder)}))
            self.assertFalse(self.prefix.exists())
            self.assertFalse((folder / "asmond").exists())

        self.bin_dir.mkdir(mode=0o700)
        acl(self.bin_dir, "everyone allow read,search")
        acl(self.bin_dir, "everyone deny delete")
        self.install(args)
        launcher = self.bin_dir / "asmond"
        acl(launcher, "everyone allow write")
        args.update = True
        with self.assertRaisesRegex(self.installer.InstallError, "Unsafe macOS ACL"):
            self.install(args)
        self.assertEqual(self.installer.read_installation(self.prefix)[1], asmond.VERSION)

    def test_truncated_gzip_with_matching_hash_is_a_controlled_error(self):
        path = self.base / "truncated.tar.gz"
        data = gzip.compress(b"example")[:-1]
        path.write_bytes(data)
        args = ["--yes", "--allow-shadow", "--prefix", str(self.prefix), "--bin-dir", str(self.bin_dir),
                "--version", asmond.VERSION, "--archive", str(path), "--sha256", hashlib.sha256(data).hexdigest()]
        with contextlib.redirect_stderr(io.StringIO()) as errors, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.installer.main(args), 1)
        self.assertIn("Invalid or incomplete gzip", errors.getvalue())
        self.assertFalse(self.prefix.exists())

    def test_curl_enforces_https_and_bounded_failed_downloads_remain_unusable(self):
        target = self.base / "download"
        with mock.patch.object(self.installer.subprocess, "run") as run:
            with self.assertRaisesRegex(self.installer.InstallError, "HTTPS"):
                self.installer.curl_download("http://example.com/file", target, 100)
            run.assert_not_called()
        target.write_bytes(b"too large")
        with mock.patch.object(self.installer.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            with self.assertRaisesRegex(self.installer.InstallError, "size limit"):
                self.installer.curl_download("https://github.com/Fxxrz/asmond/test", target, 2)
            command = run.call_args.args[0]
            self.assertIn("--fail", command)
            self.assertIn("--proto-redir", command)
            self.assertEqual(command[command.index("--proto-redir") + 1], "=https")

    def test_same_version_rerun_can_configure_path_and_profile_failures_do_not_break_install(self):
        args = self.arguments()
        self.install(args)
        with mock.patch.object(self.installer, "add_path") as add_path:
            self.install(self.arguments((Path(args.archive), args.sha256, args.version), add_path=True))
            add_path.assert_called_once_with(self.bin_dir)
        newer = self.package(self.newer_version)
        with mock.patch.object(self.installer, "add_path", side_effect=self.installer.InstallError("symlinked profile")):
            self.install(self.arguments(newer, update=True, add_path=True))
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/" + self.newer_version)
