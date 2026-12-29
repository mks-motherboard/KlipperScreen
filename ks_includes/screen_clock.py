import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from gi.repository import GLib


def network_timezone():
    # Request just the IANA name, without printer information or Moonraker headers.
    with requests.get("https://ipapi.co/timezone/", timeout=3, stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            return None
        data = response.raw.read(129, decode_content=True)
    if len(data) > 128:
        return None
    name = data.decode("ascii").strip()
    if not re.fullmatch(r"UTC|[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)+", name):
        return None
    # Older GLib versions silently substitute UTC for an unknown identifier.
    with (Path("/usr/share/zoneinfo") / name).open("rb") as zone_file:
        if zone_file.read(4) != b"TZif":
            return None
    return name


class ScreenClock:
    """Resolve the display timezone without changing the host or process clock."""

    def __init__(self):
        self._zone = None
        self._retry_delay = 30
        # DNS can outlast the HTTP timeout. Never keep the clock blank indefinitely.
        self._ready_at = time.monotonic() + 3
        self._start_lookup()

    def _start_lookup(self):
        threading.Thread(target=self._lookup, daemon=True).start()
        return False

    def _lookup(self):
        try:
            name = network_timezone()
        except Exception as exc:
            logging.debug("Timezone lookup failed: %s", exc)
            name = None
        GLib.idle_add(self._finish_lookup, name)

    def _finish_lookup(self, name):
        self._ready_at = 0
        if name:
            try:
                new_zone = getattr(GLib.TimeZone, "new_identifier", GLib.TimeZone.new)
                self._zone = new_zone(name)
            except (TypeError, ValueError, GLib.Error):
                logging.debug("Cannot load timezone %s", name, exc_info=True)
        if self._zone is None:
            logging.info("Using system timezone, retrying in %d seconds", self._retry_delay)
            GLib.timeout_add_seconds(self._retry_delay, self._start_lookup)
            self._retry_delay = min(self._retry_delay * 2, 1800)
        else:
            logging.info("Using network timezone %s for the display", name)
        return False

    @property
    def ready(self):
        return time.monotonic() >= self._ready_at

    def local_time(self, timestamp=None):
        if timestamp is None:
            timestamp = time.time()
        if self._zone is None:
            return datetime.fromtimestamp(timestamp)
        # Look up the offset at the event time, including DST transitions.
        interval = self._zone.find_interval(GLib.TimeType.UNIVERSAL, int(timestamp))
        offset = self._zone.get_offset(interval)
        return datetime.fromtimestamp(timestamp, timezone(timedelta(seconds=offset)))
