"""Domain tests with shared default-deny fixture ownership."""
from tests import asmond_test_support as support
from tests.asmond_test_support import PROJECT_ROOT
import importlib.util
import sys
import subprocess
import threading
import unittest
from tests.asmond_test_support import asmond, asmond_cpu


class TestIsolationTests(support.IsolatedTestCase):
    def test_every_test_module_uses_the_shared_default_guard(self):
        paths = sorted((PROJECT_ROOT / "tests").glob("test_asmond*.py"))
        self.assertTrue(paths, "test-module scan must not be empty")
        checked = 0
        for path in paths:
            module = importlib.import_module("tests." + path.stem)
            for case in vars(module).values():
                if (isinstance(case, type) and issubclass(case, unittest.TestCase)
                        and case.__module__ == module.__name__):
                    with self.subTest(case=f"{module.__name__}.{case.__name__}"):
                        self.assertTrue(issubclass(case, support.IsolatedTestCase))
                        self.assertIs(case._callSetUp, support.IsolatedTestCase._callSetUp)
                        checked += 1
        self.assertGreater(checked, 0)

    @support.local_process_test
    def test_each_test_module_imports_without_native_acquisition(self):
        code = """
import ctypes, ctypes.util, importlib, subprocess, sys
from unittest import mock
# ctypes.util initializes its own libc support; sensor imports remain guarded.
blocked = []
def deny(name):
    def call(*args, **kwargs):
        blocked.append(name)
        raise OSError('blocked live import boundary: ' + name)
    return call
with (mock.patch.object(ctypes, 'CDLL', side_effect=deny('CDLL')),
      mock.patch.object(subprocess, 'run', side_effect=deny('run')),
      mock.patch.object(subprocess, 'Popen', side_effect=deny('Popen'))):
    importlib.import_module(sys.argv[1])
assert not blocked, blocked
"""
        paths = sorted((PROJECT_ROOT / "tests").glob("test_asmond*.py"))
        self.assertTrue(paths, "import scan must not be empty")
        for path in paths:
            with self.subTest(module=path.stem):
                result = subprocess.run(
                    [sys.executable, "-B", "-c", code, "tests." + path.stem],
                    cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_caught_network_and_unapproved_library_calls_are_detected(self):
        import ctypes
        import socket
        class CaughtCall(support.IsolatedTestCase):
            def runTest(self):
                for call in (lambda: socket.getaddrinfo("fixture.invalid", 0),
                             lambda: ctypes.CDLL("fixture-unapproved-library")):
                    with self.assertRaises(AssertionError):
                        call()
        result = unittest.TestResult()
        CaughtCall().run(result)
        self.assertIn("DNS lookup", result.failures[0][1])
        self.assertIn("native sensor library", result.failures[0][1])

    def test_caught_background_sensor_call_still_fails_the_test(self):
        class CaughtCall(support.IsolatedTestCase):
            def runTest(self):
                def worker():
                    try:
                        asmond.SMC_TEMPS.read()
                    except AssertionError:
                        pass
                thread = threading.Thread(target=worker)
                thread.start()
                thread.join(timeout=1)
                self.assertFalse(thread.is_alive())

        result = unittest.TestResult()
        CaughtCall().run(result)
        self.assertFalse(result.wasSuccessful())
        self.assertIn("SMC read", result.failures[0][1])

    def test_guard_covers_overridden_setup_and_fixture_cleanup(self):
        for phase in ("setup", "cleanup"):
            class CaughtCall(support.IsolatedTestCase):
                def setUp(self):
                    def call():
                        try:
                            asmond_cpu.system_library()
                        except AssertionError:
                            pass
                    if phase == "setup":
                        call()
                    else:
                        self.addCleanup(call)

                def runTest(self):
                    pass

            result = unittest.TestResult()
            CaughtCall().run(result)
            with self.subTest(phase=phase):
                self.assertFalse(result.wasSuccessful())
                self.assertIn("Mach CPU library", result.failures[0][1])

    def test_local_process_exception_cannot_run_sudo_or_hardware_tools(self):
        for command in ([asmond.SUDO_PATH, "-n", "-v"], [asmond.IOREG_PATH, "-a"]):
            class RejectedCommand(support.IsolatedTestCase):
                @support.local_process_test
                def runTest(self):
                    try:
                        subprocess.run(command)
                    except AssertionError:
                        pass

            result = unittest.TestResult()
            RejectedCommand().run(result)
            with self.subTest(command=command[0]):
                self.assertFalse(result.wasSuccessful())
                self.assertIn("unexpected live boundaries", result.failures[0][1])
