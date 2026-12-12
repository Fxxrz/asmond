"""Package boundaries and exact legacy-to-package installer migration."""
from __future__ import annotations

import hashlib
import importlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tarfile
from unittest import mock

from tests import asmond_test_support as support


class PackageBoundaryTests(support.IsolatedTestCase):
    def test_source_entry_delegates_to_cli_and_preserves_exit_code(self):
        entry = importlib.import_module('asmond')
        self.assertIs(entry.main, support.asmond.main)
        with mock.patch.object(support.asmond, 'main', return_value=23) as dispatch:
            with self.assertRaises(SystemExit) as stopped:
                runpy.run_path(str(support.PROJECT_ROOT / 'asmond.py'), run_name='__main__')
        self.assertEqual(stopped.exception.code, 23)
        dispatch.assert_called_once_with()

    @support.local_process_test
    def test_views_and_input_import_without_entrypoint_native_clients_or_workers(self):
        code = '''import ctypes, subprocess, threading, sys
from unittest import mock
blocked=[]
def deny(*args, **kwargs):
    blocked.append('acquisition or worker startup')
    raise AssertionError(blocked[-1])
with mock.patch.object(ctypes, 'CDLL', side_effect=deny), mock.patch.object(subprocess, 'run', side_effect=deny), mock.patch.object(subprocess, 'Popen', side_effect=deny), mock.patch.object(threading, 'Thread', side_effect=deny):
    from asmond_app import asmond_rendering, asmond_input
    assert 'asmond_app.asmond_cli' not in sys.modules
    assert not blocked, blocked
'''
        result = subprocess.run([sys.executable, '-B', '-c', code], cwd=support.PROJECT_ROOT,
                                capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stderr), (0, b''))

    @support.local_process_test
    def test_bare_old_module_on_search_path_cannot_replace_package_model(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'asmond_models.py').write_text("raise AssertionError('bare module was imported')\n")
            result = subprocess.run([sys.executable, '-B', '-E', '-s', str(support.PROJECT_ROOT / 'asmond.py'),
                                     'report', '--mock', '--json'], cwd=directory, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['version'], support.asmond.VERSION)


class PackageMigrationTests(support.DirectInstallerFixtures, support.IsolatedTestCase):
    local_processes = True

    def legacy_package(self, *, files=None):
        """Generated legacy payload; no old source, captures or external downloads."""
        version = '0.8.1'
        names = self.installer.LEGACY_PACKAGE_FILES if files is None else files
        payload = {name: b'# generated legacy fixture\n' for name in names}
        payload['asmond.py'] = ("import json, sys\n"
                               f"print('Asmond {version}' if '--version' in sys.argv else json.dumps({{'version': '{version}'}}))\n").encode()
        payload['man/asmond.1'] = f'.TH ASMOND 1 "fixture" "Asmond {version}"\n'.encode()
        archive = self.base / 'legacy.tar.gz'
        with tarfile.open(archive, 'w:gz') as package:
            for name, data in payload.items():
                item = tarfile.TarInfo(f'asmond-{version}/{name}')
                item.size = len(data)
                package.addfile(item, io.BytesIO(data))
        return archive, hashlib.sha256(archive.read_bytes()).hexdigest(), version

    def test_legacy_upgrade_and_rollback_preserve_integrity_and_command(self):
        legacy = self.legacy_package()
        self.install(self.arguments(legacy))
        old = self.prefix / 'releases' / legacy[2]
        old_bytes = {name: (old / name).read_bytes() for name in self.installer.LEGACY_PACKAGE_FILES}
        current = self.package()
        self.install(self.arguments(current, update=True))
        result = subprocess.run([str(self.bin_dir / 'asmond'), '--version'], capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f'Asmond {current[2]}'.encode()))
        metadata = self.installer.read_json(self.prefix / 'releases' / current[2] / '.asmond-release.json')
        self.assertEqual(set(metadata['files']), set(self.installer.PACKAGE_FILES))
        self.install(self.arguments(current, archive=None, sha256=None, version=None, rollback=True))
        self.assertEqual(self.installer.read_installation(self.prefix)[1], legacy[2])
        self.assertTrue(all((old / name).read_bytes() == data for name, data in old_bytes.items()))
        self.install(self.arguments(current, update=True))
        self.assertEqual(self.installer.read_installation(self.prefix)[1], current[2])

    def test_mixed_legacy_and_package_archives_fail_before_any_extraction(self):
        legacy = set(self.installer.LEGACY_PACKAGE_FILES)
        packaged = set(self.installer.PACKAGE_FILES)
        for names in (legacy | {next(iter(packaged - legacy))},
                      (legacy - {'asmond_models.py'}) | {'asmond_app/asmond_models.py'}):
            with self.subTest(files=sorted(names)):
                archive, digest, version = self.legacy_package(files=names)
                destination = self.base / 'refused'
                destination.mkdir(exist_ok=True)
                with self.assertRaises(self.installer.InstallError):
                    self.installer.extract_package(archive, digest, version, destination)
                self.assertEqual(list(destination.iterdir()), [])

    def test_legacy_rollback_rejects_tampering_before_running_retained_code(self):
        legacy = self.legacy_package()
        self.install(self.arguments(legacy))
        current = self.package()
        self.install(self.arguments(current, update=True))
        target = self.prefix / 'releases' / legacy[2] / 'asmond_models.py'
        target.write_bytes(target.read_bytes() + b'\n# modified\n')
        with mock.patch.object(self.installer, 'smoke_test') as smoke:
            with self.assertRaisesRegex(self.installer.InstallError, 'modified'):
                self.install(self.arguments(current, archive=None, sha256=None, version=None, rollback=True))
        smoke.assert_not_called()
        self.assertEqual(self.installer.read_installation(self.prefix)[1], current[2])

    def test_nested_unexpected_module_and_symlink_are_rejected_by_builder(self):
        package = self.package()
        source = self.base / ('source-' + package[2])
        extra = source / 'asmond_app/asmond_scratch.py'
        extra.write_text('# private scratch\n')
        with self.assertRaisesRegex(ValueError, 'Unexpected runtime'):
            self.builder.build_archive(source, self.base / 'extra-refused', allow_dev=True)
        extra.unlink()
        model = source / 'asmond_app/asmond_models.py'
        model.unlink()
        model.symlink_to(support.PROJECT_ROOT / 'asmond_app/asmond_models.py')
        with self.assertRaisesRegex(ValueError, 'symlinked'):
            self.builder.build_archive(source, self.base / 'link-refused', allow_dev=True)
