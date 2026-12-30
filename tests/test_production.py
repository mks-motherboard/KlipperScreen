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

    def test_recovery_z_mismatch_messages(self):
        raw = "Recovery XYZ mismatch: Z already moved"
        heights = raw + " (current=6.755 saved=4.755)"
        message = self.screen._recovery_message
        self.assertIn("Reported Z differs from saved Z", message(raw))
        self.assertIn("Reported Z 6.755 mm", message({"message": heights}))
        self.assertIn("Check bed mesh", message("Recovery XYZ mismatch: check bed mesh and offsets"))
        zh = gettext.translation("KlipperScreen", localedir=ROOT / "ks_includes/locales", languages=["zh_CN"])
        with patch("builtins._", zh.gettext):
            self.assertIn("避免重复抬升", message(raw))
            reply = {"message": str({"error": "WebRequestError", "message": heights})}
            localized = message(reply)
            for fragment in ("6.755 mm", "4.755 mm", "续打已暂停"):
                self.assertIn(fragment, localized)
            self.assertNotIn("网格", localized)
            self.screen._cur_panels = ["main_panel"]
            self.screen._websocket_callback("notify_gcode_response", "!! " + heights)
            self.screen.show_popup_message.assert_called_once_with(localized, 3)

    def test_recovery_z_popup_does_not_cover_prompt(self):
        raw = "Recovery XYZ mismatch: Z already moved"
        self.screen._cur_panels = ["power_recovery"]
        panel = SimpleNamespace(prompt=None)
        self.screen.panels = {"power_recovery": panel}
        self.screen.recovery_requested = True
        self.screen._websocket_callback("notify_gcode_response", "!! " + raw)
        self.screen.recovery_requested = False
        panel.prompt = (self.screen._recovery_message(raw) + "\npart.gcode", [], "part.gcode")
        self.screen._websocket_callback("notify_gcode_response", "!! " + raw)
        self.screen.show_popup_message.assert_not_called()
        self.screen._websocket_callback("notify_gcode_response", "!! Homing failed")
        self.screen.show_popup_message.assert_called_once_with("Homing failed", 3)

    def _recovery_fixture(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        screen = self.screen
        screen.path = Path(folder.name) / "PowerOffData.cfg"
        screen.gtk.content_height = 400
        screen.base_panel = Mock()
        screen.check_filament_time = 1
        screen._config = Mock()
        Gtk.Box.return_value.get_children.return_value = []
        screen._cur_panels = screen.subscriptions = ["power_recovery"]
        panel = recovery_panel(screen, "")
        screen.panels = {"power_recovery": panel}
        state = {"version": 2, "filename": "part.gcode", "byte": 80, "current_layer": 18,
                 "movement": {"last_position": [1, 2, 4.755], "base_position": [0, 0, .205]},
                 "machine_xyz": [1, 2, 4.755]}

        def save(**changes):
            data = dict(state, **changes)
            screen.path.write_text("[Variables]\nwas_interrupted=True\nfilename='part.gcode'\n"
                                   f"byte=80\nresume_state={data!r}\n")
        save()
        return panel, save

    def test_recovery_uncertain_on_boot_and_status_change(self):
        panel, save = self._recovery_fixture()
        screen = self.screen
        screen.state_ready()
        old = panel.prompt
        self.assertIn("G-code Z 4.550 mm", old[0])
        self.assertIn("Saved XYZ  1.000 / 2.000 / 4.755 mm", old[0])
        self.assertIn("18 / ?", old[0])
        screen._websocket_callback("notify_status_update", {"virtual_sdcard": {"recovery_z_uncertain": True}})
        blocked = panel.prompt
        self.assertEqual([item["name"] for item in blocked[1]], ["Later", "Discard"])
        self.assertIn("Z height is unknown", blocked[0])
        self.printer.data["virtual_sdcard"].pop("recovery_z_uncertain")
        panel._prompt_action(None, Gtk.ResponseType.OK, old)
        save(recovery_z_uncertain=True)
        screen.state_ready()
        self.assertEqual(panel.prompt, blocked)
        screen.power_ks(None, Gtk.ResponseType.OK, "part.gcode")
        self.assertTrue(screen.read_poweroff())
        screen._ws.klippy.gcode_script.assert_not_called()

    def test_recovery_uncertain_rpc_and_duplicate_tap(self):
        panel, _save = self._recovery_fixture()
        screen = self.screen
        screen.state_ready()
        old = panel.prompt
        panel._prompt_action(None, Gtk.ResponseType.OK, old)
        panel._prompt_action(None, Gtk.ResponseType.OK, old)
        raw = "Recovery Z reference uncertain: previous direct lift"
        reply = {"error": {"message": str({"error": "WebRequestError", "message": raw})}}
        zh = gettext.translation("KlipperScreen", localedir=ROOT / "ks_includes/locales", languages=["zh_CN"])
        with patch("builtins._", zh.gettext), self.assertLogs(level="ERROR"):
            screen._recovery_result(reply, None, None)
            screen._websocket_callback("notify_gcode_response", "!! " + raw)
        self.assertIn("无法确认当前 Z 高度", panel.prompt[0])
        self.assertIn("保留记录", panel.prompt[0])
        self.assertEqual(len(panel.prompt[1]), 2)
        panel._prompt_action(None, Gtk.ResponseType.OK, old)
        screen._ws.klippy.gcode_script.assert_called_once()
        screen.show_popup_message.assert_not_called()

    def test_recovery_reconnect_during_lift_and_final_status(self):
        panel, save = self._recovery_fixture()
        save(recovery_z_uncertain=True)
        self.printer.data.update({"motion_report": {"live_position": [0, 0, 6.755]},
                                  "toolhead": {"homed_axes": "xy"}})
        self.printer.data["virtual_sdcard"].update(recovering=True, recovery_stage="home")
        self.screen.state_ready()
        self.assertIsNone(panel.prompt)
        label = panel.labels["progress"]
        self.assertNotIn("Reported Z", label.set_text.call_args[0][0])
        self.printer.data["toolhead"]["homed_axes"] = "xyz"
        panel.last_update -= 4
        panel.refresh()
        self.assertIn("Reported Z  6.755 mm", label.set_text.call_args[0][0])
        method, params, callback, token = self.screen._ws.send_method.call_args[0]
        self.printer.data["webhooks"] = {"state": "ready"}
        status = {"virtual_sdcard": {"recovering": False, "recovery_z_uncertain": True},
                  "print_stats": {"state": "standby"}}
        callback({"result": {"status": status}}, method, params, token)
        self.assertIsNone(panel.timer)
        self.assertIn("Z height is unknown", panel.prompt[0])
        save()
        update = self.screen._websocket_callback
        update("notify_status_update", {"virtual_sdcard": {"recovering": True, "recovery_z_uncertain": False}})
        update("notify_status_update", {"virtual_sdcard": {"recovering": False, "is_active": True}})
        self.assertIsNone(panel.prompt)
        self.assertIsNotNone(panel.timer)

    def test_recovery_warm_nozzle_then_lift_without_reissuing_commands(self):
        panel, save = self._recovery_fixture()
        save(source="auto", current_layer=8, total_layer=192, machine_xyz=[97.681, 119.453, 2.252],
             movement={"last_position": [97.681, 119.453, 2.05], "base_position": [0, 0, 0]})
        update = self.screen._websocket_callback
        label = panel.labels["progress"]
        zh = gettext.translation("KlipperScreen", localedir=ROOT / "ks_includes/locales", languages=["zh_CN"])
        with patch("builtins._", zh.gettext):
            update("notify_status_update", {
                "virtual_sdcard": {"recovering": True, "recovery_stage": "nozzle"},
                "extruder": {"temperature": 103.4, "target": 150},
                "motion_report": {"live_position": [0, 0, 0]}, "toolhead": {"homed_axes": ""}})
            self.screen.state_ready()
            text = label.set_text.call_args[0][0]
            for value in ("正在预热喷头，准备脱离模型", "103.4 / 150", "2.050 mm", "2.252 mm", "8 / 192"):
                self.assertIn(value, text)
            self.assertNotIn("当前 Z", text)
            update("notify_status_update", {"virtual_sdcard": {"recovery_stage": "lift"},
                                            "toolhead": {"homed_axes": "z"}})
            panel.last_update -= 4
            panel.refresh()
            method, params, callback, token = self.screen._ws.send_method.call_args[0]
            update("notify_status_update", {"motion_report": {"live_position": [0, 0, 4.252]}})
            stale = {"motion_report": {"live_position": [0, 0, 0]}}
            callback({"result": {"status": stale}}, method, params, token)
            text = label.set_text.call_args[0][0]
            self.assertIn("Z 轴正在向 Z MAX 方向移动", text)
            self.assertIn("当前 Z  4.252 mm", text)
            update("notify_status_update", {"virtual_sdcard": {"recovery_stage": "heat"},
                                            "extruder": {"temperature": 152, "target": 220}})
            text = label.set_text.call_args[0][0]
            self.assertIn("正在恢复打印温度", text)
            self.assertIn("152.0 / 220", text)
        self.screen._ws.klippy.gcode_script.assert_not_called()

    def test_recovery_preheat_does_not_trigger_backup_tool_resume(self):
        screen = self.screen
        self.printer.config = {"extruder": {}, "extruder1": {}}
        self.printer.devices = {name: {"target": 150, "temperature": 151} for name in self.printer.config}
        for pending, active, counter in ((True, False, 5), (False, True, 6)):
            screen.recovery_pending = pending
            self.printer.data["virtual_sdcard"]["recovering"] = active
            screen.check_filament_cnt = counter
            self.assertTrue(screen.charge_filament())
            self.assertEqual(screen.check_filament_cnt, 0)
        send = screen._ws.klippy.gcode_script
        send.assert_not_called()
        self.printer.data["virtual_sdcard"]["recovering"] = False
        screen.check_filament_cnt = 5
        self.assertTrue(screen.charge_filament())
        self.assertEqual([args[0] for args, _ in send.call_args_list], ["M104 T0 S0", "RESUME"])

    def test_recovery_preheat_error_is_localized_once_and_can_retry(self):
        panel, _save = self._recovery_fixture()
        screen = self.screen
        zh = gettext.translation("KlipperScreen", localedir=ROOT / "ks_includes/locales", languages=["zh_CN"])
        screen.state_ready()
        for raw, expected in (("Recovery nozzle temperature below minimum", "未抬升 Z 轴"),
                              ("Invalid recovery nozzle temperature", "喷头预热温度无效")):
            panel._prompt_action(None, Gtk.ResponseType.OK, panel.prompt)
            self.assertIsNone(panel.prompt)
            reply = {"error": {"message": str({"error": "WebRequestError", "message": raw})}}
            with patch("builtins._", zh.gettext), self.assertLogs(level="ERROR"):
                screen._websocket_callback("notify_gcode_response", "!! " + raw)
                screen._recovery_result(reply, None, None)
                screen._websocket_callback("notify_gcode_response", "!! " + raw)
            self.assertIn(expected, panel.prompt[0])
            self.assertEqual(panel.prompt[1][0]["response"], Gtk.ResponseType.OK)
            self.assertIsNone(panel.timer)
        self.assertEqual(screen._ws.klippy.gcode_script.call_count, 2)
        screen.show_popup_message.assert_not_called()

    def test_recovery_mismatched_checkpoint(self):
        panel, save = self._recovery_fixture()
        for mismatch in ({"filename": "other.gcode"}, {"byte": 81}, {"movement": {}}):
            save(**mismatch)
            self.screen.state_ready()
            self.assertIn("checkpoint is incomplete", panel.prompt[0])
            self.assertNotIn("18 /", panel.prompt[0])
            self.assertEqual(len(panel.prompt[1]), 2)

    def test_auto_requires_saved_machine_xyz(self):
        panel, save = self._recovery_fixture()
        for xyz in (None, [1, 2], [1, 2, 3, 4], (1, 2, 3), [1, 2, True], [1, 2, "4.755"]):
            save(source="auto", machine_xyz=xyz)
            self.screen.state_ready()
            self.assertIn("checkpoint is incomplete", panel.prompt[0])
            self.assertEqual(len(panel.prompt[1]), 2)
            self.screen.power_ks(None, Gtk.ResponseType.OK, "part.gcode")
        self.screen._ws.klippy.gcode_script.assert_not_called()
        for valid in ({"source": "auto"}, {"source": "LOG_Z", "machine_xyz": None}, {"machine_xyz": None}):
            save(**valid)
            self.screen.state_ready()
            self.assertIn("Resume after power loss?", panel.prompt[0])
            self.assertEqual(len(panel.prompt[1]), 3)

    def test_job_layers_are_not_inferred_from_lifted_z(self):
        panel = self.panel(JobStatusPanel)
        panel.state = "printing"
        panel.fans = {}
        panel.oheight = 24
        panel.file_metadata = {"object_height": 24, "layer_height": .25, "layer_count": 96}
        panel.labels = {k: Mock() for k in ("layer", "elapsed", "duration", "left", "time_left")}
        panel.buttons = {k: Mock() for k in ("z", "elapsed", "left")}
        panel.state_check = panel.update_message = panel.update_percent_complete = Mock()
        for info, expected in (({"current_layer": 18, "total_layer": 97}, "18 / 97"),
                               ({"current_layer": 18}, "18 / 96"), ({"current_layer": 0}, "? / 96"),
                               ({"current_layer": 18, "total_layer": 12}, "? / 12"), ({}, "? / 96")):
            self.printer.data["print_stats"]["info"] = info
            panel.process_update("notify_status_update", {"gcode_move": {"gcode_position": [0, 0, 6.55]}})
            panel.labels["layer"].set_label.assert_called_with(expected)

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
            state = {"version": 2, "byte": 80, "filename": filename,
                     "movement": {"last_position": [1, 2, 4.755], "base_position": [0, 0, .205]}}
            self.screen.path.write_text(checkpoint + f"resume_state={state!r}\n")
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
