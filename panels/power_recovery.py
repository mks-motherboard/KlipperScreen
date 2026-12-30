import logging
import time

from gi.repository import GLib, Gtk, Pango

from ks_includes.screen_panel import ScreenPanel


def create_panel(*args):
    return PowerRecoveryPanel(*args)


class PowerRecoveryPanel(ScreenPanel):
    def __init__(self, screen, title):
        super().__init__(screen, title)
        self.timer = None
        self.stage = None
        self.query_token = None
        label = self.labels["progress"] = Gtk.Label()
        label.set_justify(Gtk.Justification.CENTER)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(label)
        self.content.pack_start(scroll, True, True, 0)
        self.actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, homogeneous=True)
        self.actions.set_no_show_all(True)
        self.content.pack_end(self.actions, False, False, 0)
        self.prompt = None

    def activate(self):
        self._screen.set_recovery_awake(True)

    def show_prompt(self, text, buttons, filename):
        self.stop_progress()
        if self.prompt == (text, buttons, filename):
            return
        self.prompt = (text, buttons, filename)
        self.labels["progress"].set_text(text)
        for child in self.actions.get_children():
            self.actions.remove(child)
        for index, item in enumerate(buttons):
            button = self._gtk.Button(None, item["name"], f"color{index + 1}")
            button.set_size_request(-1, int(self._gtk.content_height / 5))
            button.connect("clicked", self._prompt_action, item["response"], self.prompt)
            self.actions.pack_start(button, True, True, 0)
            button.show_all()
        self.actions.show()

    def _prompt_action(self, widget, response_id, prompt):
        # Ignore queued touches from a previous prompt after a status change.
        if self.prompt is prompt:
            self._screen.power_ks(widget, response_id, prompt[2])

    def start_progress(self):
        if self.timer is not None:
            return
        self.prompt = None
        self.actions.hide()
        self.started = self.last_update = time.monotonic()
        self.refresh()
        if self.timer is None:
            self.timer = GLib.timeout_add_seconds(1, self.refresh)

    def deactivate(self):
        self.prompt = None
        self.stop_progress()
        self._screen.set_recovery_awake(False)

    def stop_progress(self):
        self.query_token = None
        if self.timer is not None:
            GLib.source_remove(self.timer)
            self.timer = None

    def process_update(self, action, data):
        if self.timer is None or action != "notify_status_update":
            return
        # Short lifts may finish before the next one-second timer tick.
        if (any(name in data for name in ("extruder", "extruder1", "heater_bed", "virtual_sdcard"))
                or "live_position" in data.get("motion_report", {}) or "homed_axes" in data.get("toolhead", {})):
            self.last_update = time.monotonic()
            self.queried_at = None
            self.refresh()

    def _query_result(self, response, method, params, token):
        if self.timer is None or self.query_token is not token:
            return
        self.query_token = None
        status = (response.get("result") or {}).get("status", {})
        # Only fill in missing updates. Do not replace newer websocket data.
        if status and self.last_update == self.queried_at:
            self.last_update = time.monotonic()
            # A missed update may also have ended recovery or started the job.
            self._screen._websocket_callback("notify_status_update", status)

    def refresh(self):
        sd = self._printer.get_stat("virtual_sdcard")
        stage = sd.get("recovery_stage")
        temperatures = []
        heating = False
        for name, label in (("extruder", "T0"), ("extruder1", "T1"), ("heater_bed", _("Bed"))):
            heater = self._printer.get_stat(name)
            temp, target = heater.get("temperature"), heater.get("target")
            if isinstance(temp, (int, float)) and isinstance(target, (int, float)):
                temperatures.append(f"{label}   {temp:.1f} / {target:.0f} °C")
                heating |= target > 0 and temp < target - 1
        # Older hosts only expose a generic heating stage. Never infer that
        # the nozzle is ready to move from a temperature reading on the UI.
        title = {
            "nozzle": _("Preheating nozzle to release the print"),
            "lift": _("Moving Z toward Z MAX"),
            "heat": _("Preheating to print temperature"),
            "home": _("Homing axes"),
            "position": _("Returning to print position"),
        }.get(stage, _("Preheating") if heating else _("Preparing"))
        if title != self.stage:
            logging.info("Power recovery panel: %s, heaters=%d", title, len(temperatures))
            self.stage = title
        now = time.monotonic()
        if now - self.last_update >= 3 and self.query_token is None:
            objects = {"virtual_sdcard": None, "print_stats": ["state", "filename", "info"]}
            if self._printer.get_stat("motion_report"):
                objects["motion_report"] = ["live_position"]
                objects["toolhead"] = ["homed_axes"]
            for name in ("extruder", "extruder1", "heater_bed"):
                if self._printer.config_section_exists(name):
                    objects[name] = ["temperature", "target"]
            self.queried_at = self.last_update = now
            self.query_token = object()
            if not self._screen._ws.send_method("printer.objects.query", {"objects": objects},
                                                self._query_result, self.query_token):
                self.query_token = None
        elapsed = int(now - self.started)
        lines = [f"{title}    {elapsed // 60:02d}:{elapsed % 60:02d}", self._screen.recovery_detail]
        # Klipper reports a commanded position, not a physical Z measurement.
        position = self._printer.get_stat("motion_report", "live_position")
        homed = self._printer.get_stat("toolhead", "homed_axes")
        if ("z" in (homed or "") and isinstance(position, (list, tuple))
                and len(position) >= 3 and isinstance(position[2], (int, float))):
            lines.append(f"{_('Reported Z')}  {position[2]:.3f} mm")
        message = "\n".join(filter(None, lines + temperatures))
        if message != self.labels["progress"].get_text():
            self.labels["progress"].set_text(message)
        return True
