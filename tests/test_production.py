"""Offline checks using the production handlers with a headless GTK transport."""
import gettext
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
stubs = {name: Mock() for name in (
    "gi", "gi.repository", "jinja2", "netifaces", "websocket", "ks_includes.functions",
    "ks_includes.KlippyRest", "ks_includes.KlippyGtk", "ks_includes.config", "ks_includes.widgets.keyboard",
)}
Gtk = stubs["gi.repository"].Gtk
Gtk.Window = object
stubs["gi.repository"].GLib.idle_add = lambda func, *args: func(*args)
stubs["websocket"].WebSocketException = ConnectionError
with patch.dict(sys.modules, stubs), patch.object(sys, "path", [str(ROOT)] + sys.path):
    from ks_includes.files import KlippyFiles
    from ks_includes.KlippyWebsocket import KlippyWebsocket
    from ks_includes.printer import Printer
    from panels.base_panel import BasePanel
    from panels.print import PrintPanel
    from panels.power_recovery import create_panel as recovery_panel
    from panels.job_status import JobStatusPanel
    from panels.system import SystemPanel
    from panels.zcalibrate import ZCalibratePanel
    from screen import KlipperScreen


class TestProduction(unittest.TestCase):
    def setUp(self):
        translation = patch("builtins._", str, create=True)
        translation.start()
        self.addCleanup(translation.stop)
        self.screen = KlipperScreen.__new__(KlipperScreen)
        self.screen._ws = Mock()
        self.screen.gtk = Mock()
        self.screen.show_popup_message = Mock()
        self.screen._menu_go_back = Mock()
        self.screen.printer = self.printer = Printer(None, {}, None)
        self.printer.state = "ready"
        self.printer.data = {"virtual_sdcard": {"recovery_version": 2}, "print_stats": {"state": "standby"}}
        self.screen.files = self.files = KlippyFiles(self.screen)
        self.screen.base_panel = self.panel(BasePanel)

    def panel(self, cls):
        obj = cls.__new__(cls)
        obj._screen, obj._gtk = self.screen, self.screen.gtk
        obj._printer, obj._files = self.printer, self.files
        obj.labels = {}
        obj.update_dialog = None
        return obj

    def test_connection_callbacks(self):
        def connect():
            ws = self.screen._ws = KlippyWebsocket(self.screen, {}, "localhost", 7125)
            ws.connected = True
            ws.ws = Mock()
            return ws
        ws = connect()
        callback = Mock()
        ws.send_method("machine.update.status", {}, callback)
        ws.on_close(ws, 1006, "closed")
        self.assertIn("error", callback.call_args[0][0])
        self.assertFalse(ws.callback_table)
        new = connect()
        new.send_method("printer.objects.subscribe")
        new.on_message(json.dumps({"id": 1, "result": {}}))
        callback.assert_called_once()
        new.ws.send.side_effect = OSError("offline")
        with self.assertLogs(level="ERROR"):
            self.assertFalse(new.send_method("method", callback=callback))
        self.assertFalse(new.callback_table)

    def test_update_callbacks(self):
        panel = self.panel(SystemPanel)
        panel.update_status = {"version_info": {}}
        for response in ({"error": {"message": "refused"}}, {"result": "ok"}, None):
            self.screen._ws.send_method.return_value = bool(response)
            panel.update_program(None, "full")
            dialog = self.screen.base_panel.update_dialog
            self.assertTrue(self.screen.updating)
            if response:
                method, params, cb, target = self.screen._ws.send_method.call_args[0]
                cb(response, method, params, target)
            dialog.set_response_sensitive.assert_called_with(Gtk.ResponseType.OK, True)
            self.screen.base_panel.finish_updating(dialog, Gtk.ResponseType.OK)
            self.assertFalse(self.screen.updating)
            self.assertIsNone(self.screen.base_panel.update_dialog)

    def test_update_guards(self):
        panel = self.panel(SystemPanel)
        for state in ("ahead", "invalid", "unavailable", "no_tag"):
            info = {"git_status": state, "configured_type": "git_repo", "is_valid": True}
            panel.update_status = {"version_info": {"klipper": info}}
            self.assertTrue(panel._git_problem(info))
            panel.update_program(None, "klipper")
            panel.reset_repo(None, "klipper", True)
        for state in ("printing", "paused"):
            self.printer.data["print_stats"]["state"] = state
            panel.update_program(None, "full")
        self.screen._ws.send_method.assert_not_called()

    def test_git_versions_without_tags(self):
        panel = self.panel(SystemPanel)
        info = {"configured_type": "git_repo", "is_valid": True, "version": "?",
                "remote_version": "?", "current_hash": "0123456789", "remote_hash": "abcdef1234",
                "git_status": "update_available"}
        panel.update_status = {"version_info": {"klipper": info}}
        panel.labels = {"klipper": Mock(), "klipper_status": Mock()}
        panel.update_program_info("klipper")
        panel.labels["klipper"].set_markup.assert_called_with("<b>klipper</b>\n01234567 -> abcdef12")
        panel.labels["klipper_status"].set_sensitive.assert_called_with(True)
        self.assertEqual(info["version"], "?")

    def test_recovery_options(self):
        for state in ("detached", "corrupt"):
            self.assertFalse(SystemPanel._can_recover({"git_status": state}, hard=False))
            self.assertTrue(SystemPanel._can_recover({"git_status": state}, hard=True))
        for remote in ("origin_backup", "gitee_backup", "origin", "gitee"):
            info = {"git_status": "diverged", "remote_alias": remote}
            self.assertEqual(SystemPanel._can_recover(info, hard=False), not remote.endswith("_backup"))

    def test_calibration_guards(self):
        panel = self.panel(ZCalibratePanel)
        panel.labels["popover"] = Mock()
        panel.calibration_pending = False
        panel.buttons = {}
        send = self.screen._ws.klippy.gcode_script
        for state in ("printing", "paused"):
            self.printer.data["print_stats"]["state"] = state
            panel.start_calibration(None, "probe_zmax")
        self.printer.data["print_stats"]["state"] = "standby"
        for flag in ("recovering", "is_active", "update_locked"):
            self.printer.data["virtual_sdcard"][flag] = True
            panel.start_calibration(None, "probe_zmax")
            self.printer.data["virtual_sdcard"][flag] = False
        send.assert_not_called()
        panel.start_calibration(None, "probe_zmax")
        self.assertTrue(send.call_args[0][0].startswith("MKS_CHECK_CALIBRATION\nG28\n"))

    def test_wrapped_recovery_error(self):
        error = {"message": str({"error": "WebRequestError", "message":
                 "Recovery transform changed: check bed mesh and offsets"})}
        text = self.screen._recovery_message(error)
        self.assertIn("Check bed mesh", text)
        self.assertNotIn("WebRequestError", text)
        self.assertEqual(self.screen._recovery_message({"message": "Homing failed"}), "Homing failed")

    def test_recovery_holds_dpms_once(self):
        screen = self.screen
        screen.use_dpms = True
        screen.blanking_time = 90
        with patch.dict(screen.check_dpms_state.__globals__, {"functions": Mock(dpms_loaded=True)}) as env, \
                patch("os.system") as system:
            functions = env["functions"]
            functions.get_DPMS_state.return_value = functions.DPMS_State.On
            screen.set_recovery_awake(True)
            functions.get_DPMS_state.return_value = functions.DPMS_State.Suspend
            for _ in range(5):
                self.assertTrue(screen.check_dpms_state())
                screen.set_recovery_awake(True)
                self.assertFalse(screen.show_screensaver())
            system.assert_called_once_with("xset -display :0 dpms 0 0 0")
            screen.set_recovery_awake(False)
            screen.set_recovery_awake(False)
            self.assertEqual(system.call_count, 2)
            system.assert_called_with("xset -display :0 dpms 0 90 0")

    def test_recovery_requires_protocol_and_checkpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            self.screen.path = Path(folder) / "PowerOffData.cfg"
            filename = "part 50%.gcode"
            checkpoint = f"[Variables]\nwas_interrupted=True\nfilename={filename!r}\nbyte=80\n"
            self.screen.path.write_text(checkpoint)
            self.screen.poweroff_warning = Mock(wraps=self.screen.poweroff_warning)
            self.screen.use_dpms = False
            self.screen.blanking_time = 60
            self.screen.gtk.content_height = 400
            Gtk.Box.return_value.get_children.return_value = []
            self.screen._cur_panels = ["splash_screen"]
            self.screen.panels = {"splash_screen": Mock(labels={"text": Mock()})}
            self.screen.load_panel = {"power_recovery": recovery_panel}
            self.screen.dialogs = []
            self.screen.subscriptions = []
            self.screen._config = Mock()
            self.screen.show_all = Mock()
            self.screen.base_panel = Mock()
            self.screen.base_panel.content.get_children.return_value = []
            self.screen.check_filament_time = 1
            self.printer.config = {"heater_bed": {}}
            recover = self.screen.power_ks
            recover(Mock(), Gtk.ResponseType.OK, filename)
            self.screen.path.write_text(checkpoint + "resume_state={'version':2}\n")
            self.printer.data["virtual_sdcard"].clear()
            recover(Mock(), Gtk.ResponseType.OK, filename)
            send = self.screen._ws.klippy.gcode_script
            send.assert_not_called()
            self.printer.data["virtual_sdcard"]["recovery_version"] = 2
            self.screen.state_ready()
            self.screen.state_ready()
            self.screen.gtk.Dialog.assert_not_called()
            self.assertTrue(self.screen.recovery_awake)
            self.assertFalse(self.screen.show_screensaver())
            self.assertIsNone(self.screen.screensaver_timeout)
            self.assertIsNone(self.screen.panels["power_recovery"].timer)
            recover(Mock(), Gtk.ResponseType.OK, filename)
            send.assert_called_once_with("SDCARD_RECOVER_FILE FILEHEX=" + filename.encode().hex(),
                                         self.screen._recovery_result)
            self.assertTrue(self.screen.recovery_pending)
            self.assertEqual(self.screen._cur_panels, ["power_recovery"])
            panel = self.screen.panels["power_recovery"]
            self.screen.base_panel.add_content.assert_called_once_with(panel)
            self.screen._websocket_callback("notify_status_update", {
                "virtual_sdcard": {"recovering": True, "recovery_stage": "heat"},
                "heater_bed": {"temperature": 42.3, "target": 60}})
            self.screen.recovery_detail = self.screen._checkpoint_detail({
                "movement": {"last_position": [1, 2, 1.3], "base_position": [0, 0, .1]},
                "machine_xyz": [1., 2., 1.3], "current_layer": 6, "total_layer": 50})
            timer = stubs["gi.repository"].GLib.timeout_add_seconds
            timer.assert_called_with(1, panel.refresh)
            tick = timer.call_args[0][1]
            self.assertTrue(tick())
            label = panel.labels["progress"]
            text = label.set_text.call_args[0][0]
            for value in ("Preheating", "42.3 / 60", "1.200 mm", "1.300 mm", "6 / 50"):
                self.assertIn(value, text)
            self.screen._websocket_callback("notify_status_update", {"heater_bed": {"temperature": 49.2}})
            self.assertIn("49.2 / 60", label.set_text.call_args[0][0])
            self.screen._websocket_callback("notify_status_update", {
                "virtual_sdcard": {"recovery_stage": "home"}})
            self.assertIn("Homing axes", label.set_text.call_args[0][0])
            panel.last_update -= 4
            tick()
            method, params, callback, token = self.screen._ws.send_method.call_args[0]
            self.assertEqual(method, "printer.objects.query")
            callback({"result": {"status": {"heater_bed": {"temperature": 55.2}}}}, method, params, token)
            self.assertIn("55.2 / 60", label.set_text.call_args[0][0])
            panel.last_update -= 4
            tick()
            method, params, callback, token = self.screen._ws.send_method.call_args[0]
            self.screen._websocket_callback("notify_status_update", {
                "heater_bed": {"temperature": 58.1},
                "virtual_sdcard": {"recovery_stage": "position"}})
            callback({"result": {"status": {"heater_bed": {"temperature": 56.2}}}}, method, params, token)
            self.assertIn("58.1 / 60", label.set_text.call_args[0][0])
            self.assertIn("Returning to print position", label.set_text.call_args[0][0])
            self.screen._recovery_result({}, None, None)
            self.screen._remove_all_panels()
            self.assertIsNone(panel.timer)
            self.assertFalse(self.screen.recovery_pending)
            self.assertFalse(self.screen.recovery_awake)
            timer.assert_called_with(60, self.screen.show_screensaver)

            # Reconnect during heating without a pending local request.
            self.screen.state_ready()
            self.assertEqual(self.screen._cur_panels, ["power_recovery"])
            self.assertFalse(self.screen.recovery_requested)
            self.screen._recovery_menu = Mock(side_effect=self.screen._remove_all_panels)
            self.screen._websocket_callback("notify_status_update", {"virtual_sdcard": {"recovering": False}})
            self.assertIsNone(panel.timer)
            self.screen.poweroff_warning.assert_called_with(filename)
            recover(Mock(), Gtk.ResponseType.OK, filename)
            self.assertIsNotNone(panel.timer)
            with self.assertLogs(level="ERROR"):
                self.screen._recovery_result({"error": {"message": "Homing failed"}}, None, None)
            self.assertIsNone(panel.timer)
            self.screen.poweroff_warning.assert_called_with(filename, "Homing failed")
            recover(Mock(), Gtk.ResponseType.CLOSE, filename)
            self.assertFalse(self.screen.recovery_awake)
            self.assertTrue(self.screen.read_poweroff())
            self.screen.state_ready()
            send.reset_mock()
            recover(Mock(), Gtk.ResponseType.CANCEL, filename)
            recover(Mock(), Gtk.ResponseType.CANCEL, filename)
            recover(Mock(), Gtk.ResponseType.OK, filename)
            send.assert_called_once_with("SAVE_VARIABLE VARIABLE=was_interrupted VALUE=False",
                                         self.screen._discard_result)
            self.screen.path.write_text("[Variables]\nwas_interrupted=False\n")
            self.screen._discard_result({}, None, None)
            self.assertFalse(self.screen.recovery_awake)
            self.assertFalse(self.screen.discard_pending)

    def test_directory_and_replaced_preview(self):
        ws = self.screen._ws = KlippyWebsocket(self.screen, {}, "localhost", 7125)
        ws.send_method = Mock(return_value=True)
        ws.klippy.get_file_dir()
        self.assertEqual(ws.send_method.call_args[0][0], "server.files.get_directory")
        filename = "a.gcode"
        self.files._callback({"result": {"files": [{"filename": filename, "size": 10, "modified": 1}]}},
                             "server.files.get_directory", {"path": "gcodes"})
        old = self.files.get_file_info(filename)
        panel = self.panel(PrintPanel)
        item = {"root": "gcodes", "path": filename, "size": 99, "modified": 2}
        self.files.process_update({"action": "modify_file", "item": item})
        self.files._callback({"result": {"size": 10}}, "server.files.metadata", {"filename": filename}, old)
        self.assertEqual(self.files.get_file_info(filename)["size"], 99)
        ws.send_method.reset_mock()
        panel.confirm_print_response(Mock(), Gtk.ResponseType.OK, filename, old)
        ws.send_method.assert_not_called()
        entry = self.files.get_file_info(filename)
        entry["thumbnails"] = [{"relative_path": "old.png"}]
        self.files._callback({"result": {"size": 99}}, "server.files.metadata", {"filename": filename}, entry)
        self.assertFalse(self.files.has_thumbnail(filename))
        self.files._callback({"result": [dict(item, size=200)]}, "server.files.list", {})
        self.assertEqual(self.files.get_file_info(filename)["size"], 200)

    def test_restart_during_upgrade(self):
        panel = self.panel(JobStatusPanel)
        panel.filename = "part.gcode"
        panel.buttons = {"restart": Mock()}
        send = self.screen._ws.klippy.print_start
        self.printer.data["virtual_sdcard"]["update_locked"] = True
        panel.restart(None)
        send.assert_not_called()
        self.printer.data["virtual_sdcard"]["update_locked"] = False
        panel.restart(None)
        send.assert_called_once_with(panel.filename, panel._restart_result)
        panel._restart_result({"error": {"message": "busy"}}, "printer.print.start", {})
        panel.buttons["restart"].set_sensitive.assert_called_with(True)

    def test_localization(self):
        for lang in ("zh_CN", "zh_TW"):
            trans = gettext.translation("KlipperScreen", ROOT / "ks_includes/locales", languages=[lang])
            for message in ("Local ahead", "Discard", "Later", "Printer busy", "Resume after power loss?"):
                self.assertNotEqual(trans.gettext(message), message)


if __name__ == "__main__":
    unittest.main()
