"""Native internal SSD fields, freshness, privacy and optional layout boundaries."""
from asmond_app import asmond_rendering as rendering
from dataclasses import replace
from unittest import mock

from tests import asmond_test_support as fixtures
from tests.asmond_test_support import asmond
from asmond_app import asmond_system as storage
class SSDHealthTests(fixtures.IsolatedTestCase):
    @staticmethod
    def smart_page():
        data = bytearray(512)
        data[1:3] = (300).to_bytes(2, 'little')
        data[3:6] = bytes((99, 99, 0))
        for offset, value in ((32, 1 << 80), (48, 12345678), (112, 203), (128, 389), (144, 10)):
            data[offset:offset + 16] = value.to_bytes(16, 'little')
        return data

    @staticmethod
    def stats(**changes):
        return replace(asmond.SSDStats(
            model='Fixture NVMe', serial_number='PRIVATE-FIXTURE', temperature_c=26.85,
            critical_warning=0, available_spare_pct=99, spare_threshold_pct=99, percentage_used=0,
            data_units_read=31250000, data_units_written=15625000, power_on_hours=389,
            unsafe_shutdowns=10, media_errors=0, power_cycles=203, error_log_entries=0, sampled_at=100,
        ), **changes)

    def test_native_log_uses_full_unsigned_counters_and_keeps_real_zero(self):
        stats = storage.parse_nvme_smart(bytes(self.smart_page()), model='Fixture NVMe')
        self.assertEqual(stats.data_units_read, 1 << 80)
        self.assertEqual(stats.read_bytes, (1 << 80) * 512000)
        self.assertEqual(stats.written_bytes, 12345678 * 512000)
        self.assertEqual((stats.critical_warning, stats.available_spare_pct, stats.spare_threshold_pct, stats.percentage_used), (0, 99, 99, 0))
        self.assertEqual((stats.power_on_hours, stats.unsafe_shutdowns, stats.media_errors, stats.error_log_entries), (389, 10, 0, 0))
        self.assertAlmostEqual(stats.temperature_c, 26.85)
        self.assertIn('e+', asmond.fmt_ssd_total(stats.data_units_read))

    def test_invalid_pages_missing_units_and_vendor_wear_are_not_invented_health(self):
        for data in (b'', bytes(511), bytes(513), bytes(512), b'\xff' * 512):
            with self.subTest(length=len(data)):
                self.assertIsNone(storage.parse_nvme_smart(data))
        data = self.smart_page()
        data[1:3], data[3], data[4], data[5] = b'\xff\xff', 101, 255, 255
        data[32:64] = bytes(32)
        stats = storage.parse_nvme_smart(bytes(data))
        self.assertIsNone(stats.temperature_c)
        self.assertIsNone(stats.available_spare_pct)
        self.assertIsNone(stats.spare_threshold_pct)
        self.assertEqual(stats.percentage_used, 255)
        self.assertIsNone(stats.read_bytes)
        self.assertIsNone(stats.written_bytes)
        self.assertEqual(asmond.fmt_ssd_total(stats.data_units_read), 'n/a')

    def test_metadata_requires_strings_and_releases_owned_cf_values(self):
        reader = object.__new__(storage.InternalNVMeReader)
        reader.cf = mock.Mock()
        reader._property = mock.Mock(return_value=100)
        reader._string = mock.Mock(side_effect=[1, 2])
        reader.cf.CFDictionaryGetTypeID.return_value = 10
        reader.cf.CFStringGetTypeID.return_value = 20
        reader.cf.CFGetTypeID.side_effect = lambda value: 10 if value == 100 else 20
        reader.cf.CFDictionaryGetValue.side_effect = [201, 202]
        def text(value, buffer, _length, _encoding):
            buffer.value = b' Fixture NVMe ' if value == 201 else b'bad\x1bserial'
            return True
        reader.cf.CFStringGetCString.side_effect = text
        self.assertEqual(reader._identity(7), ('Fixture NVMe', None))
        self.assertEqual(reader.cf.CFRelease.call_args_list, [mock.call(1), mock.call(2), mock.call(100)])
        reader.cf.CFGetTypeID.return_value = 999
        reader.cf.CFGetTypeID.side_effect = None
        self.assertEqual(reader._identity(7), (None, None))

    def test_cache_expires_metadata_without_probe_and_failure_clears_previous_health(self):
        cache = storage.StorageTemperatureCache()
        with mock.patch.object(storage.platform, 'system', return_value='Darwin'), mock.patch.object(storage, 'InternalNVMeReader') as native:
            native.return_value.read.return_value = self.stats()
            self.assertAlmostEqual(cache.snapshot(now=100, wait_s=1), 26.85)
            self.assertEqual(cache.health_snapshot(now=129).sampled_at, 100)
            self.assertIsNone(cache.health_snapshot(now=131))
            self.assertIsNone(cache.health_snapshot(now=99))
            self.assertEqual(native.return_value.read.call_count, 1)
            native.return_value.read.return_value = None
            self.assertIsNone(cache.snapshot(now=132, wait_s=1))
            self.assertIsNone(cache.health_snapshot(now=132))
            self.assertIsNone(cache.stats)

    def test_storage_enrichment_uses_shared_cache_without_root_or_extra_reader(self):
        stats = self.stats()
        sample = asmond.MetricSample()
        with mock.patch.object(asmond.SSD_TEMPS, 'snapshot', return_value=26.85) as snapshot, mock.patch.object(asmond.SSD_TEMPS, 'health_snapshot', return_value=stats):
            asmond.apply_storage_health(sample)
        self.assertIs(sample.ssd, stats)
        snapshot.assert_called_once_with(wait_s=0.0)
        self.assertEqual(sample.ssd_temp_c, stats.temperature_c)
        self.assertIs(asmond.current_ssd_stats(sample, now=130), stats)
        self.assertIsNone(asmond.current_ssd_stats(sample, now=130.01))
        self.assertIsNone(asmond.current_ssd_stats(sample, now=99))

    def test_report_omits_serial_and_does_not_refresh_old_cache_observations(self):
        sample = asmond.MetricSample(ssd=self.stats(), ssd_temp_c=26.85)
        with mock.patch.object(asmond.time, 'monotonic', return_value=100):
            report = asmond.sample_to_report_dict(sample)
        self.assertEqual(report['ssd']['percentage_used'], 0)
        self.assertEqual(report['ssd']['media_errors'], 0)
        self.assertNotIn('PRIVATE-FIXTURE', str(report))
        with mock.patch.object(asmond.time, 'monotonic', return_value=131):
            report = asmond.sample_to_report_dict(sample)
            self.assertIsNone(report['ssd'])
            self.assertEqual(report['ssd_temp'], 'n/a')

    def test_source_inspector_shows_exact_counters_and_serial_only_locally(self):
        args = asmond.build_parser().parse_args([])
        stats = self.stats(percentage_used=150)
        with mock.patch.object(asmond.time, 'monotonic', return_value=100):
            rows = asmond.data_source_rows(args, asmond.MetricSample(ssd=stats), asmond.MemoryStats(),
                asmond.BatteryStats(), asmond.UsbCStats(), asmond.IoStats(), [])
        fields = {label: (value, source) for label, value, source in rows}
        self.assertEqual(fields['SSD serial'][0], 'PRIVATE-FIXTURE')
        self.assertIn('not included', fields['SSD serial'][1])
        self.assertEqual(fields['SSD used'][0], '150%')
        self.assertIn('vendor wear estimate', fields['SSD used'][1])
        self.assertEqual(fields['SSD media errors'][0], '0')
        self.assertEqual(fields['SSD read total'][0], '16 TB')

    def draw(self, *, h=35, w=110, view='rows', show_io=True, at=100, stats=True, held=None, show_ssd=True):
        sample = asmond.MetricSample(cores=[asmond.CoreMetric(f'C{i}', 20) for i in range(10)],
            cpu_usage_pct=15, gpu_usage_pct=5, ssd=self.stats() if stats else None)
        win = fixtures.LayoutFixtures.RecordingWindow()
        with mock.patch.object(asmond.time, 'monotonic', return_value=at):
            asmond.draw_usage_matrix(win, 0, 0, h, w, sample, asmond.History(10),
                fixtures.LayoutFixtures.dashboard_colors(), view, show_io, asmond.IoStats(), 'disk_read', 'net_in', held=held, show_ssd=show_ssd)
        return win

    def test_summary_sits_between_small_average_rows_and_disk_net(self):
        win = self.draw()
        labels = {text: (y, x) for y, x, text in win.entries}
        y = next(y for text, (y, _x) in labels.items() if text.startswith('SSD ·'))
        self.assertLess(labels['GPU avg'][0], y)
        self.assertEqual(labels['Disk / Net'][0] - (y + 4) - 1, 2)
        self.assertIn('0x00', win.rendered())
        self.assertIn('0%', win.rendered())
        self.assertNotIn('PRIVATE-FIXTURE', win.rendered())
        self.assertIn('Read total', win.rendered())
        self.assertIn('Write total', win.rendered())
        self.assertIn('389 h', win.rendered())

    def test_large_graph_small_panel_no_io_missing_and_stale_health_hide_summary(self):
        for options in ({'view':'graph'}, {'h':22}, {'h':24}, {'w':45}, {'show_io':False}, {'stats':False}, {'at':131}):
            with self.subTest(options=options):
                win = self.draw(**options)
                self.assertNotIn('SSD ·', win.rendered())

    def test_summary_does_not_invent_spare_threshold_alarm_or_use_held_storage(self):
        win = fixtures.LayoutFixtures.RecordingWindow()
        colors = fixtures.LayoutFixtures.dashboard_colors()
        colors['bad'] = 999
        with mock.patch.object(rendering, 'safe_addstr', wraps=rendering.safe_addstr) as draw:
            asmond.draw_ssd_summary(win, 2, 2, 100, self.stats(), colors)
        self.assertFalse(any(call.args[-1] == 999 for call in draw.call_args_list))
        with mock.patch.object(rendering, 'safe_addstr', wraps=rendering.safe_addstr) as draw:
            asmond.draw_ssd_summary(win, 2, 2, 100, self.stats(critical_warning=1, power_on_hours=1 << 100), colors)
        self.assertTrue(any(call.args[3] == '0x01' and call.args[-1] == 999 for call in draw.call_args_list))
        history = asmond.History(10)
        held = asmond.HeldGraphs(history, asmond.MetricSample(ssd=self.stats(model='old model')), asmond.IoStats(), 50)
        self.assertNotIn('old model', self.draw(held=held).rendered())

    def test_summary_values_keep_label_gap_and_fit_minimum_width(self):
        for width in (50, 51, 52, 65, 110):
            with self.subTest(width=width):
                win = fixtures.LayoutFixtures.RecordingWindow()
                asmond.draw_ssd_summary(win, 2, 2, width, self.stats(power_on_hours=1 << 127), fixtures.LayoutFixtures.dashboard_colors())
                if width < 51:
                    self.assertFalse(win.entries)
                for y in range(2, 7):
                    spans = sorted((x, x + len(text)) for yy, x, text in win.entries if yy == y)
                    self.assertTrue(all(2 <= start < end <= 2 + width for start, end in spans))
                    self.assertTrue(all(end < start for (_x, end), (start, _end) in zip(spans, spans[1:])))

    def test_visibility_preference_hides_only_summary_and_dispatches_in_every_layout(self):
        visible, hidden = self.draw(), self.draw(show_ssd=False)
        self.assertIn('SSD ·', visible.rendered())
        self.assertNotIn('SSD ·', hidden.rendered())
        for label in ('CPU avg', 'GPU avg', 'Disk / Net'):
            self.assertIn(label, hidden.rendered())
        args = fixtures.LayoutFixtures.dashboard_args()
        args.show_ssd = False
        data = list(fixtures.LayoutFixtures.dashboard_data())
        data[0].ssd = self.stats()
        data[0].ssd_temp_c = 26.85
        with mock.patch.object(asmond.time, 'monotonic', return_value=100):
            rows = asmond.data_source_rows(args, data[0], *data[2:])
            self.assertIn('SSD used', [label for label, _value, _source in rows])
            for layout in asmond.LAYOUTS:
                args.layout = layout
                window = fixtures.LayoutFixtures.RecordingWindow(61, 181)
                with mock.patch.object(rendering, 'draw_load_panel') as load:
                    fixtures.LayoutFixtures().draw_test_dashboard(window, args)
                for call in load.call_args_list:
                    self.assertIs(call.kwargs['show_ssd'], False)
            window = fixtures.LayoutFixtures.RecordingWindow(61, 181)
            asmond.draw_thermals_panel(window, asmond.PanelPlacement('thermals', asmond.Rect(0, 0, 10, 100), 'normal'),
                data[0], data[3], fixtures.LayoutFixtures.dashboard_colors())
            self.assertIn('SSD', window.rendered())
            self.assertIn('26.9°C', window.rendered())

    def test_zero_lifetime_units_remain_real_zero_through_model_report_and_summary(self):
        stats = self.stats(data_units_read=0, data_units_written=0)
        self.assertEqual(stats.read_bytes, 0)
        self.assertEqual(stats.written_bytes, 0)
        self.assertIsNone(self.stats(data_units_read=None).read_bytes)
        self.assertIsNone(self.stats(data_units_written=None).written_bytes)
        with mock.patch.object(asmond.time, 'monotonic', return_value=100):
            reported = asmond.sample_to_report_dict(asmond.MetricSample(ssd=stats))['ssd']
        self.assertEqual(reported['data_units_read'], 0)
        self.assertEqual(reported['data_units_written'], 0)
        window = fixtures.LayoutFixtures.RecordingWindow()
        asmond.draw_ssd_summary(window, 2, 2, 100, stats, fixtures.LayoutFixtures.dashboard_colors())
        self.assertEqual(window.rendered().count('0 B'), 2)
