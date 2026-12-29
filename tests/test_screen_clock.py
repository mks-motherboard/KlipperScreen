"""Offline checks for the KlipperScreen display timezone."""
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, Mock, mock_open, patch

ROOT = Path(__file__).resolve().parents[1]
stubs = {"gi": Mock(), "gi.repository": Mock(), "requests": Mock()}
with patch.dict(sys.modules, stubs), patch.object(sys, "path", [str(ROOT)] + sys.path):
    from ks_includes import screen_clock as clock


class TestScreenClock(unittest.TestCase):
    def setUp(self):
        self.glib = Mock(Error=RuntimeError)
        self.glib.idle_add.side_effect = lambda callback, *args: callback(*args)
        self.http = MagicMock()
        self.response = self.http.get.return_value.__enter__.return_value
        self.response.status_code = 200
        self.response.raw.read.return_value = b"Asia/Shanghai\n"
        self.threading = Mock()
        mocks = patch.multiple(clock, GLib=self.glib, requests=self.http, threading=self.threading)
        mocks.start()
        self.addCleanup(mocks.stop)

    def test_request_and_zone_file(self):
        with patch.object(Path, "open", mock_open(read_data=b"TZif")):
            self.assertEqual(clock.network_timezone(), "Asia/Shanghai")
        self.http.get.assert_called_once_with("https://ipapi.co/timezone/", timeout=3,
                                              stream=True, allow_redirects=False)
        self.response.raw.read.assert_called_once_with(129, decode_content=True)
        with patch.object(Path, "open", mock_open(read_data=b"text")):
            self.assertIsNone(clock.network_timezone())

    def test_invalid_reply_never_opens_files(self):
        with patch.object(Path, "open") as opened:
            self.response.status_code = 429
            self.assertIsNone(clock.network_timezone())
            self.response.raw.read.assert_not_called()
            self.response.status_code = 200
            for value in (b"", b"../etc/localtime", b"/etc/passwd", b'{"error":true}', b"A/" + b"x" * 127):
                with self.subTest(value=value):
                    self.response.raw.read.return_value = value
                    self.assertIsNone(clock.network_timezone())
            opened.assert_not_called()

    def test_slow_dns_does_not_block_display(self):
        with patch.object(clock.time, "monotonic", return_value=10) as now:
            display = clock.ScreenClock()
            self.threading.Thread.return_value.start.assert_called_once_with()
            self.http.get.assert_not_called()
            self.assertFalse(display.ready)
            now.return_value = 13
            self.assertTrue(display.ready)
            self.assertEqual(display.local_time(1609459200), datetime.fromtimestamp(1609459200))

    def test_timeout_retries_then_recovers_with_legacy_glib(self):
        del self.glib.TimeZone.new_identifier
        self.http.get.side_effect = TimeoutError
        display = clock.ScreenClock()
        for delay in (30, 60, 120, 240, 480, 960, 1800, 1800):
            self.threading.Thread.call_args[1]["target"]()
            self.assertTrue(display.ready)
            timer = self.glib.timeout_add_seconds
            timer.assert_called_once_with(delay, display._start_lookup)
            self.assertFalse(timer.call_args[0][1]())
            timer.reset_mock()
        self.http.get.side_effect = None
        with patch.object(Path, "open", mock_open(read_data=b"TZif")):
            self.threading.Thread.call_args[1]["target"]()
        self.glib.TimeZone.new.assert_called_once_with("Asia/Shanghai")
        timer.assert_not_called()

    def test_offset_at_each_timestamp_across_dst(self):
        display = clock.ScreenClock()
        zone = self.glib.TimeZone.new_identifier.return_value
        # New York jumps from 01:59 EST to 03:00 EDT on 2024-03-10.
        zone.find_interval.side_effect = lambda kind, stamp: int(stamp >= 1710054000)
        zone.get_offset.side_effect = lambda interval: (-18000, -14400)[interval]
        self.assertFalse(display._finish_lookup("America/New_York"))
        self.glib.TimeZone.new.assert_not_called()
        self.assertEqual(display.local_time(1710053940).strftime("%H:%M"), "01:59")
        self.assertEqual(display.local_time(1710054000).strftime("%H:%M"), "03:00")


if __name__ == "__main__":
    unittest.main()
