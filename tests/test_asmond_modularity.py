"""Domain/runtime boundaries and responsive menu branding."""
from asmond_app import asmond_rendering as rendering
from tests.asmond_test_support import PROJECT_ROOT

import subprocess
import sys
import threading
from unittest import mock

from tests import asmond_test_support as fixtures
from asmond_app import asmond_cli as asmond
from asmond_app import asmond_models as models
from asmond_app import asmond_powermetrics as parsing
from asmond_app import asmond_system as runtime
class RuntimeBoundaryTests(fixtures.IsolatedTestCase):
    @fixtures.local_process_test
    def test_domain_and_runtime_import_without_ui_or_native_initialization(self):
        code = '''import ctypes, subprocess, threading, sys
from unittest import mock
blocked=[]
def deny(*args, **kwargs):
    blocked.append('native or worker startup')
    raise AssertionError('unexpected startup')
with mock.patch.object(ctypes,'CDLL',side_effect=deny), mock.patch.object(subprocess,'run',side_effect=deny), mock.patch.object(subprocess,'Popen',side_effect=deny), mock.patch.object(threading,'Thread',side_effect=deny):
    from asmond_app import asmond_models, asmond_ports, asmond_system
    from typing import get_type_hints
    assert get_type_hints(asmond_models.GraphRegion)['rect'].__name__ == 'Rect'
    assert not blocked, blocked
    assert 'asmond' not in sys.modules
    assert 'asmond_app.asmond_cli' not in sys.modules
    assert 'asmond_app.asmond_rendering' not in sys.modules
    assert 'curses' not in sys.modules
print('HEADLESS_IMPORT_OK')
'''
        result = subprocess.run([sys.executable, '-B', '-c', code], cwd=PROJECT_ROOT,
                                capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stderr), (0, b''))
        self.assertEqual(result.stdout.strip(), b'HEADLESS_IMPORT_OK')

    def test_runtime_accepts_explicit_readers_without_application_globals(self):
        ready, stopped = threading.Event(), threading.Event()

        class Stream:
            def samples(self):
                yield models.MetricSample(cpu_power_mw=0, cpu_usage_pct=12, telemetry_source='apple')
                ready.set()
                stopped.wait(5)

            def stop(self):
                stopped.set()

        keeper = mock.Mock()
        keeper.stop.return_value = True
        revoke = mock.Mock(return_value=None)
        factory = mock.Mock(return_value=Stream())
        def worker(_queue, stop, _state, _mock):
            stop.wait(5)
        services = runtime.DashboardServices(
            stream_factory=factory,
            apply_cpu_usage=lambda sample, value: parsing.apply_system_cpu_usage(sample, value, host_machine='arm64'),
            keepalive_factory=lambda: keeper,
            side_worker=worker,
            gpu_worker=worker,
            invalidate_storage=mock.Mock(),
            revoke_sudo=revoke,
        )
        session = runtime.DashboardSession(1, True, models.History(10), services=services)
        try:
            session.start()
            self.assertTrue(ready.wait(3))
            session.sampler.poll()
            self.assertEqual(session.sampler.latest.cpu_power_mw, 0)
            self.assertEqual(list(session.sampler.history.cpu_usage), [12])
            factory.assert_called_once_with(True, 1000)
            keeper.start.assert_not_called()
        finally:
            session.stop()
        self.assertTrue(stopped.is_set())
        self.assertFalse(session.side_workers)
        self.assertIsNone(session.sampler.stream)
        self.assertIsNone(session.revoke_sudo())
        revoke.assert_called_once()


class OverlayBrandTests(fixtures.IsolatedTestCase):
    def render(self, rows, columns, help_page):
        win = fixtures.LayoutFixtures.RecordingWindow(rows, columns)
        colors = fixtures.LayoutFixtures.dashboard_colors()
        colors.update(accent=1, muted=2)
        navigation = asmond.CategoryNavigation(asmond.HELP_CATEGORIES if help_page else asmond.menu_categories())
        result = asmond.draw_category_frame(win, colors, navigation, help_page=help_page)
        return win, colors, result

    def test_original_ascii_style_uses_only_spare_space_in_menu_and_help(self):
        for help_page in (False, True):
            with self.subTest(help=help_page):
                win, colors, geometry = self.render(64, 130, help_page)
                frame, _content = geometry
                first_y = frame.y - len(asmond.SMALL_LOGO_LINES) - 1
                self.assertGreaterEqual(first_y, 2)
                for index, line in enumerate(asmond.SMALL_LOGO_LINES):
                    self.assertIn(line.strip(), win.rendered_row(first_y + index))
                with mock.patch.object(rendering, 'safe_addstr') as draw:
                    asmond.draw_logo(win, first_y, frame.x, frame.w, colors, subtle=True, compact=True)
                self.assertEqual({call.args[-1] for call in draw.call_args_list}, {colors['accent'], colors['muted']})

    def test_logo_scales_by_both_available_width_and_height(self):
        win = fixtures.LayoutFixtures.RecordingWindow(30, 140)
        colors = fixtures.LayoutFixtures.dashboard_colors()
        for width, height, expected in ((100, 8, 8), (100, 7, 1), (100, 6, 1), (50, 8, 1), (3, 8, 1), (100, 2, 1), (100, 0, 0)):
            with self.subTest(width=width, height=height):
                self.assertEqual(asmond.draw_logo(win, 1, 0, width, colors, max_height=height), expected)

    def test_compact_ascii_logo_is_small_aligned_and_uses_original_strokes(self):
        artwork = asmond.SMALL_LOGO_LINES
        self.assertEqual(len(artwork), 5)
        self.assertEqual({len(line) for line in artwork}, {38})
        self.assertLess(len(artwork), len(asmond.LOGO_LINES))
        self.assertLess(len(artwork[0]), asmond.LOGO_WIDTH)
        self.assertTrue(set(''.join(artwork)) <= set(' $/\\|_'))
        self.assertTrue(all(line.isascii() for line in artwork))
        self.assertGreater(asmond.SMALL_LOGO_SPLIT, 0)
        self.assertLess(asmond.SMALL_LOGO_SPLIT, len(artwork[0]))

    def test_compact_selection_and_ascii_encoding(self):
        for width, height, encoding, expected in (
            (100, 8, 'utf-8', 5), (40, 5, 'utf-8', 5),
            (39, 5, 'utf-8', 1), (100, 4, 'utf-8', 1),
            (100, 8, 'ascii', 5), (100, 8, 'invalid-codec', 5),
        ):
            with self.subTest(width=width, height=height, encoding=encoding):
                win = fixtures.LayoutFixtures.RecordingWindow(20, 120)
                win.encoding = encoding
                colors = fixtures.LayoutFixtures.dashboard_colors()
                self.assertEqual(asmond.draw_logo(win, 2, 0, width, colors, max_height=height, compact=True), expected)
                if expected == 1:
                    self.assertIn('Asmond', win.rendered_row(2))
                else:
                    self.assertIn('$', win.rendered())
                    self.assertNotIn('?', win.rendered())

    def test_dashboard_text_beneath_logo_and_spacing_is_erased(self):
        for rows, columns in ((50, 118), (64, 130)):
            for help_page in (False, True):
                with self.subTest(rows=rows, columns=columns, help=help_page):
                    win = fixtures.LayoutFixtures.RecordingWindow(rows, columns)
                    # Model an already drawn dashboard, including the gap that
                    # previously retained CPU/GPU labels underneath the logo.
                    for y in range(rows):
                        win.addstr(y, 0, ("CPU/GPU avg @ " * columns)[:columns])
                    header = win.rendered_row(1)
                    colors = fixtures.LayoutFixtures.dashboard_colors()
                    navigation = asmond.CategoryNavigation(asmond.HELP_CATEGORIES if help_page else asmond.menu_categories())
                    frame, _content = asmond.draw_category_frame(win, colors, navigation, help_page=help_page)
                    first_y = frame.y - len(asmond.SMALL_LOGO_LINES) - 1
                    self.assertGreaterEqual(first_y - 1, 2)
                    self.assertEqual(win.rendered_row(1), header)
                    anchor = (frame.w - len(asmond.SMALL_LOGO_LINES[0])) // 2
                    for index, line in enumerate(asmond.SMALL_LOGO_LINES):
                        expected = (" " * anchor + line).ljust(frame.w)
                        actual = win.rendered_row(first_y + index).ljust(columns)[frame.x:frame.x + frame.w]
                        self.assertEqual(actual, expected)
                    for y in (first_y - 1, frame.y - 1):
                        self.assertEqual(win.rendered_row(y).ljust(columns)[frame.x:frame.x + frame.w], " " * frame.w)

    def test_original_logo_rows_share_a_fixed_horizontal_origin(self):
        win = fixtures.LayoutFixtures.RecordingWindow(12, 129)
        colors = fixtures.LayoutFixtures.dashboard_colors()
        asmond.draw_logo(win, 1, 0, 129, colors)
        for index, line in enumerate(asmond.LOGO_LINES):
            self.assertEqual(win.rendered_row(1 + index), " " * ((129 - asmond.LOGO_WIDTH) // 2) + line)

    def test_compact_brand_keeps_content_and_notice_rows_available(self):
        for size in ((24, 80), (18, 60), (12, 40)):
            for help_page in (False, True):
                with self.subTest(size=size, help=help_page):
                    win, _colors, geometry = self.render(*size, help_page)
                    frame, content = geometry
                    self.assertIn('Asmond', win.rendered_row(frame.y))
                    self.assertGreater(content.h, 0)
                    self.assertLess(content.y + content.h, frame.y + frame.h)
                    self.assertNotIn('/$$$$$$', win.rendered())

    def test_brand_changes_no_menu_geometry_or_navigation(self):
        for help_page in (False, True):
            win, _colors, geometry = self.render(64, 130, help_page)
            frame, content = geometry
            navigation = asmond.CategoryNavigation(asmond.HELP_CATEGORIES if help_page else asmond.menu_categories())
            expected_frame, _sidebar, expected_content = asmond.overlay_geometry(64, 130, navigation, help_page=help_page)
            self.assertEqual((frame, content), (expected_frame, expected_content))
            self.assertIn('Categories', win.rendered())
            self.assertIn('Esc', win.rendered_row(frame.y + frame.h - 2))
