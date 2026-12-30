#!/usr/bin/python

import argparse
import json
import logging
import math
import os
import subprocess
import pathlib
import re
import traceback  # noqa
import locale
import sys
import gi
import ast, configparser

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib, Pango
from importlib import import_module
from jinja2 import Environment
from signal import SIGTERM

from ks_includes import functions
from ks_includes.KlippyWebsocket import KlippyWebsocket
from ks_includes.KlippyRest import KlippyRest
from ks_includes.files import KlippyFiles
from ks_includes.KlippyGtk import KlippyGtk
from ks_includes.printer import Printer
from ks_includes.widgets.keyboard import Keyboard
from ks_includes.config import KlipperScreenConfig
from ks_includes.screen_clock import ScreenClock
from ks_includes.screen_panel import ScreenPanel
from panels.base_panel import BasePanel
from ks_includes.KlippyGcodes import KlippyGcodes

logging.getLogger("urllib3").setLevel(logging.WARNING)

RECOVERY_Z_MOVED = "Recovery XYZ mismatch: Z already moved"
RECOVERY_Z_UNCERTAIN = "Recovery Z reference uncertain: previous direct lift"
RECOVERY_NOZZLE_COLD = "Recovery nozzle temperature below minimum"
RECOVERY_NOZZLE_INVALID = "Invalid recovery nozzle temperature"

PRINTER_BASE_STATUS_OBJECTS = [
    'bed_mesh',
    'configfile',
    'display_status',
    'extruder',
    'fan',
    'gcode_move',
    'heater_bed',
    'idle_timeout',
    'pause_resume',
    'print_stats',
    'toolhead',
    'virtual_sdcard',
    'webhooks',
    'motion_report',
    'firmware_retraction',
    'exclude_object',
    'manual_probe',
]

klipperscreendir = pathlib.Path(__file__).parent.resolve()


def set_text_direction(lang=None):
    rtl_languages = ['he']
    if lang is None:
        for lng in rtl_languages:
            if locale.getlocale()[0].startswith(lng):
                lang = lng
                break
    if lang in rtl_languages:
        Gtk.Widget.set_default_direction(Gtk.TextDirection.RTL)
        logging.debug("Enabling RTL mode")
        return False
    Gtk.Widget.set_default_direction(Gtk.TextDirection.LTR)
    return True


def state_execute(callback):
    callback()
    return False


class KlipperScreen(Gtk.Window):
    """ Class for creating a screen for Klipper via HDMI """
    _cur_panels = []
    connecting = False
    connecting_to_printer = None
    connected_printer = None
    files = None
    keyboard = None
    load_panel = {}
    panels = {}
    popup_message = None
    screensaver = None
    printers = printer = None
    subscriptions = []
    updating = False
    _ws = None
    screensaver_timeout = None
    recovery_awake = False
    recovery_dpms = False
    dpms_timer = None
    reinit_count = 0
    max_retries = 4
    initialized = initializing = False
    popup_timeout = None
    tempstore_timeout = None

    def __init__(self, args, version):
        try:
            super().__init__(title="KlipperScreen")
        except Exception as e:
            logging.exception(e)
            raise RuntimeError from e
        self.blanking_time = 600
        self.use_dpms = True
        self.apiclient = None
        self.version = version
        self.dialogs = []
        self.confirm = None
        self.panels_reinit = []
        self.print_temp_mark =False

        self.allow_poweroff = True
        self.poweroff_filename = ""
        self.poweroff_version = None
        self.path = "/home/mks/printer_data/config/PowerOffData.cfg"
        self.was_interrupted = False

        self.filament_none = False
        self.check_filament_time = None
        self.check_filament = [True,True]
        self.check_filament_cnt = 0
        self.current_sensor_index = 0

        configfile = os.path.normpath(os.path.expanduser(args.configfile))

        self._config = KlipperScreenConfig(configfile, self)
        self.lang_ltr = set_text_direction(self._config.get_main_config().get("language", None))
        self.env = Environment(extensions=["jinja2.ext.i18n"], autoescape=True)
        self.env.install_gettext_translations(self._config.get_lang())

        self.connect("key-press-event", self._key_press_event)
        self.connect("configure_event", self.update_size)
        monitor = Gdk.Display.get_default().get_primary_monitor()
        if monitor is None:
            monitor = Gdk.Display.get_default().get_monitor(0)
        if monitor is None:
            raise RuntimeError("Couldn't get default monitor")
        self.width = self._config.get_main_config().getint("width", monitor.get_geometry().width)
        self.height = self._config.get_main_config().getint("height", monitor.get_geometry().height)
        self.set_default_size(self.width, self.height)
        self.set_resizable(True)
        if not (self._config.get_main_config().get("width") or self._config.get_main_config().get("height")):
            self.fullscreen()
        self.aspect_ratio = self.width / self.height
        self.vertical_mode = self.aspect_ratio < 1.0
        logging.info(f"Screen resolution: {self.width}x{self.height}")
        self.theme = self._config.get_main_config().get('theme')
        self.show_cursor = self._config.get_main_config().getboolean("show_cursor", fallback=False)
        self.gtk = KlippyGtk(self)
        self.init_style()
        self.set_icon_from_file(os.path.join(klipperscreendir, "styles", "icon.svg"))

        self.clock = ScreenClock()
        self.base_panel = BasePanel(self, title="Base Panel")
        self.add(self.base_panel.main_grid)
        self.show_all()
        if self.show_cursor:
            self.get_window().set_cursor(
                Gdk.Cursor.new_for_display(Gdk.Display.get_default(), Gdk.CursorType.ARROW))
            os.system("xsetroot  -cursor_name  arrow")
        else:
            self.get_window().set_cursor(
                Gdk.Cursor.new_for_display(Gdk.Display.get_default(), Gdk.CursorType.BLANK_CURSOR))
            os.system("xsetroot  -cursor ks_includes/emptyCursor.xbm ks_includes/emptyCursor.xbm")
        self.base_panel.activate()
        if self._config.errors:
            errors_str = self._config.get_errors()
            if 'print_mode' not in errors_str:
                self.show_error_modal("Invalid config file", self._config.get_errors())
                # Prevent this dialog from being destroyed
                self.dialogs = []
        self.set_screenblanking_timeout(self._config.get_main_config().get('screen_blanking'))

        self.initial_connection()

    def initial_connection(self):
        self.printers = self._config.get_printers()
        state_callbacks = {
            "disconnected": self.state_disconnected,
            "error": self.state_error,
            "paused": self.state_printing,
            "printing": self.state_printing,
            "ready": self.state_ready,
            "startup": self.state_startup,
            "shutdown": self.state_shutdown
        }
        for printer in self.printers:
            printer["data"] = Printer(state_execute, state_callbacks, self.process_busy_state)
        default_printer = self._config.get_main_config().get('default_printer')
        logging.debug(f"Default printer: {default_printer}")
        if [True for p in self.printers if default_printer in p]:
            self.connect_printer(default_printer)
        elif len(self.printers) == 1:
            pname = list(self.printers[0])[0]
            self.connect_printer(pname)
        else:
            self.base_panel.show_printer_select(True)
            self.show_printer_select()

    def connect_printer(self, name):
        self.connecting_to_printer = name
        if self._ws is not None and self._ws.connected:
            self._ws.close()
            self.connected_printer = None
            self.printer.state = "disconnected"
            if self.files:
                self.files.reset()
                self.files = None

        self.connecting = True
        self.initialized = False

        ind = 0
        logging.info(f"Connecting to printer: {name}")
        for printer in self.printers:
            if name == list(printer)[0]:
                ind = self.printers.index(printer)
                break

        self.printer = self.printers[ind]["data"]
        self.apiclient = KlippyRest(
            self.printers[ind][name]["moonraker_host"],
            self.printers[ind][name]["moonraker_port"],
            self.printers[ind][name]["moonraker_api_key"],
        )

        self.printer_initializing(_("Connecting to %s") % name, remove=True)

        self._ws = KlippyWebsocket(self,
                                   {
                                       "on_connect": self.init_printer,
                                       "on_message": self._websocket_callback,
                                       "on_close": self.websocket_disconnected
                                   },
                                   self.printers[ind][name]["moonraker_host"],
                                   self.printers[ind][name]["moonraker_port"],
                                   )

        self.files = KlippyFiles(self)
        self._ws.initial_connect()

    def ws_subscribe(self):
        requested_updates = {
            "objects": {
                "bed_mesh": ["profile_name", "mesh_max", "mesh_min", "probed_matrix", "bmc_points", "profiles"],
                "configfile": ["config"],
                "display_status": ["progress", "message"],
                "fan": ["speed"],
                "gcode_move": ["extrude_factor", "gcode_position", "homing_origin", "speed_factor", "speed", "offset_position"],
                "idle_timeout": ["state"],
                "pause_resume": ["is_paused"],
                "print_stats": ["print_duration", "total_duration", "filament_used", "filename", "state", "message",
                                "info"],
                "toolhead": ["homed_axes", "estimated_print_time", "print_time", "position", "extruder",
                             "max_accel", "max_accel_to_decel", "max_velocity", "square_corner_velocity"],
                "virtual_sdcard": None,
                "webhooks": ["state", "state_message"],
                "firmware_retraction": ["retract_length", "retract_speed", "unretract_extra_length", "unretract_speed"],
                "motion_report": ["live_position", "live_velocity", "live_extruder_velocity"],
                "exclude_object": ["current_object", "objects", "excluded_objects"],
                "manual_probe": ['is_active'],
            }
        }
        for extruder in self.printer.get_tools():
            requested_updates['objects'][extruder] = [
                "target", "temperature", "pressure_advance", "smooth_time", "power"]
        for h in self.printer.get_heaters():
            requested_updates['objects'][h] = ["target", "temperature", "power"]
        for f in self.printer.get_fans():
            requested_updates['objects'][f] = ["speed"]
        for f in self.printer.get_filament_sensors():
            requested_updates['objects'][f] = ["enabled", "filament_detected"]
        for p in self.printer.get_output_pins():
            requested_updates['objects'][p] = ["value"]

        self._ws.klippy.object_subscription(requested_updates)

    def _load_panel(self, panel, *args, **kwargs):
        if panel not in self.load_panel:
            logging.debug(f"Loading panel: {panel}")
            panel_path = os.path.join(os.path.dirname(__file__), 'panels', f"{panel}.py")
            logging.info(f"Panel path: {panel_path}")
            if not os.path.exists(panel_path):
                logging.error(f"Panel {panel} does not exist")
                raise FileNotFoundError(os.strerror(2), "\n" + panel_path)

            module = import_module(f"panels.{panel}")
            if not hasattr(module, "create_panel"):
                raise ImportError(f"Cannot locate create_panel function for {panel}")
            self.load_panel[panel] = getattr(module, "create_panel")

        try:
            return self.load_panel[panel](*args, **kwargs)
        except Exception as e:
            logging.exception(e)
            raise RuntimeError(f"Unable to create panel: {panel}\n{e}") from e

    def show_panel(self, panel_name, panel_type, title, remove=None, pop=True, **kwargs):
        try:
            if remove == 2:
                self._remove_all_panels()
                self.panels_reinit = list(self.panels)
            elif remove == 1:
                self._remove_current_panel(pop)
            extruder_mark = panel_name == 'extrude' if self.printer.config_section_exists("extruder1") else 0
            if panel_name not in self.panels or panel_name == 'offset_control' or panel_name == 'adjusting_offset' or extruder_mark:
                try:
                    self.panels[panel_name] = self._load_panel(panel_type, self, title, **kwargs)
                except Exception as e:

                    if panel_name in self.panels:
                        del self.panels[panel_name]
                    self.show_error_modal(f"Unable to load panel {panel_type}", f"{e}")
                    return
            elif 'extra' in kwargs:
                logging.info(f"extra: {kwargs['extra']}")
                self.panels[panel_name].__init__(self, title, **kwargs)

            self._cur_panels.append(panel_name)
            if panel_name in self.panels_reinit:
                logging.info("Reinitializing panel")
                self.panels[panel_name].__init__(self, title, **kwargs)
                self.panels_reinit.remove(panel_name)
            self.attach_panel(panel_name)
        except Exception as e:
            logging.exception(f"Error attaching panel:\n{e}")

    def attach_panel(self, panel_name):
        self.base_panel.add_content(self.panels[panel_name])
        logging.debug(f"Current panel hierarchy: {' > '.join(self._cur_panels)}")
        self.base_panel.show_back(len(self._cur_panels) > 1)
        if hasattr(self.panels[panel_name], "process_update"):
            self.add_subscription(panel_name)
            self.process_update("notify_status_update", self.printer.data)
            self.process_update("notify_busy", self.printer.busy)
        if hasattr(self.panels[panel_name], "activate"):
            self.panels[panel_name].activate()
        self.show_all()

    def show_popup_message(self, message, level=3):
        self.close_screensaver()
        if self.popup_message is not None:
            self.close_popup_message()

        msg = Gtk.Button(label=f"{message}")
        msg.set_hexpand(True)
        msg.set_vexpand(True)
        msg.get_child().set_line_wrap(True)
        msg.get_child().set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        msg.get_child().set_max_width_chars(40)
        msg.connect("clicked", self.close_popup_message)
        msg.get_style_context().add_class("message_popup")
        if level == 1:
            msg.get_style_context().add_class("message_popup_echo")
        elif level == 2:
            msg.get_style_context().add_class("message_popup_warning")
        else:
            msg.get_style_context().add_class("message_popup_error")

        popup = Gtk.Popover.new(self.base_panel.titlebar)
        popup.get_style_context().add_class("message_popup_popover")
        popup.set_size_request(self.width * .9, -1)
        popup.set_halign(Gtk.Align.CENTER)
        popup.add(msg)
        popup.popup()

        self.popup_message = popup
        self.popup_message.show_all()

        if self._config.get_main_config().getboolean('autoclose_popups', True):
            if self.popup_timeout is not None:
                GLib.source_remove(self.popup_timeout)
                self.popup_timeout = None
            self.popup_timeout = GLib.timeout_add_seconds(10, self.close_popup_message)

        return False

    def close_popup_message(self, widget=None):
        if self.popup_message is None:
            return
        self.popup_message.popdown()
        if self.popup_timeout is not None:
            GLib.source_remove(self.popup_timeout)
        self.popup_message = self.popup_timeout = None
        return False

    def show_error_modal(self, err, e=""):
        logging.error(f"Showing error modal: {err} {e}")

        title = Gtk.Label()
        title.set_markup(f"<b>{err}</b>\n")
        title.set_line_wrap(True)
        title.set_halign(Gtk.Align.START)
        title.set_hexpand(True)
        version = Gtk.Label(label=f"{self.version}")
        version.set_halign(Gtk.Align.END)

        message = Gtk.Label(label=f"{e}")
        message.set_line_wrap(True)
        scroll = self.gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(message)

        help_msg = _("Provide KlipperScreen.log when asking for help.\n")
        help_msg += _("KlipperScreen will reboot")
        help_notice = Gtk.Label(label=help_msg)
        help_notice.set_line_wrap(True)

        grid = Gtk.Grid()
        grid.attach(title, 0, 0, 1, 1)
        grid.attach(version, 1, 0, 1, 1)
        grid.attach(Gtk.Separator(), 0, 1, 2, 1)
        grid.attach(scroll, 0, 2, 2, 1)
        grid.attach(help_notice, 0, 3, 2, 1)

        buttons = [
            {"name": _("Go Back"), "response": Gtk.ResponseType.CANCEL}
        ]
        dialog = self.gtk.Dialog(self, buttons, grid, self.error_modal_response)
        dialog.set_title(_("Error"))

    def error_modal_response(self, dialog, response_id):
        self.gtk.remove_dialog(dialog)
        self.restart_ks()

    def restart_ks(self, *args):
        logging.debug(f"Restarting {sys.executable} {' '.join(sys.argv)}")
        os.execv(sys.executable, ['python'] + sys.argv)
        self._ws.send_method("machine.services.restart", {"service": "KlipperScreen"})  # Fallback

    def init_style(self):
        settings = Gtk.Settings.get_default()
        settings.set_property("gtk-theme-name", "Adwaita")
        settings.set_property("gtk-application-prefer-dark-theme", False)
        css_data = pathlib.Path(os.path.join(klipperscreendir, "styles", "base.css")).read_text()

        with open(os.path.join(klipperscreendir, "styles", "base.conf")) as f:
            style_options = json.load(f)
        # Load custom theme
        theme = os.path.join(klipperscreendir, "styles", self.theme)
        theme_style = os.path.join(theme, "style.css")
        theme_style_conf = os.path.join(theme, "style.conf")

        if os.path.exists(theme_style):
            with open(theme_style) as css:
                css_data += css.read()
        if os.path.exists(theme_style_conf):
            try:
                with open(theme_style_conf) as f:
                    style_options.update(json.load(f))
            except Exception as e:
                logging.error(f"Unable to parse custom template conf file:\n{e}")

        self.gtk.color_list = style_options['graph_colors']

        for i in range(len(style_options['graph_colors']['extruder']['colors'])):
            num = "" if i == 0 else i
            css_data += "\n.graph_label_extruder%s {border-left-color: #%s}" % (
                num,
                style_options['graph_colors']['extruder']['colors'][i]
            )
        for i in range(len(style_options['graph_colors']['bed']['colors'])):
            css_data += "\n.graph_label_heater_bed%s {border-left-color: #%s}" % (
                "" if i == 0 else i + 1,
                style_options['graph_colors']['bed']['colors'][i]
            )
        for i in range(len(style_options['graph_colors']['fan']['colors'])):
            css_data += "\n.graph_label_fan_%s {border-left-color: #%s}" % (
                i + 1,
                style_options['graph_colors']['fan']['colors'][i]
            )
        for i in range(len(style_options['graph_colors']['sensor']['colors'])):
            css_data += "\n.graph_label_sensor_%s {border-left-color: #%s}" % (
                i + 1,
                style_options['graph_colors']['sensor']['colors'][i]
            )

        css_data = css_data.replace("KS_FONT_SIZE", f"{self.gtk.font_size}")

        style_provider = Gtk.CssProvider()
        style_provider.load_from_data(css_data.encode())

        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(),
            style_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    def _go_to_submenu(self, widget, name):
        logging.info(f"#### Go to submenu {name}")
        # Find current menu item
        if "main_panel" in self._cur_panels:
            menu = "__main"
        elif "splash_screen" in self._cur_panels:
            menu = "__splashscreen"
        else:
            menu = "__print"

        logging.info(f"#### Menu {menu}")
        disname = self._config.get_menu_name(menu, name)
        menuitems = self._config.get_menu_items(menu, name)
        if len(menuitems) != 0:
            self.show_panel(name, "menu", disname, 1, False, items=menuitems)
        else:
            logging.info("No items in menu")

    def _remove_all_panels(self):
        for _ in self.base_panel.content.get_children():
            self.base_panel.content.remove(_)
        for dialog in self.dialogs:
            self.gtk.remove_dialog(dialog)
        for panel in list(self.panels):
            if hasattr(self.panels[panel], "deactivate"):
                self.panels[panel].deactivate()
        self.subscriptions.clear()
        self._cur_panels.clear()
        self.close_screensaver()

    def _remove_current_panel(self, pop=True):
        if len(self._cur_panels) < 1:
            self.reload_panels()
            return
        self.base_panel.remove(self.panels[self._cur_panels[-1]].content)
        if hasattr(self.panels[self._cur_panels[-1]], "deactivate"):
            self.panels[self._cur_panels[-1]].deactivate()
        if self._cur_panels[-1] in self.subscriptions:
            self.subscriptions.remove(self._cur_panels[-1])
        if pop:
            del self._cur_panels[-1]
            self.attach_panel(self._cur_panels[-1])

    def _menu_go_back(self, widget=None, home=False):
        logging.info(f"#### Menu go {'home' if home else 'back'}")
        self.remove_keyboard()
        if self._config.get_main_config().getboolean('autoclose_popups', True):
            self.close_popup_message()
        while len(self._cur_panels) > 1:
            self._remove_current_panel()
            if not home:
                break

    def add_subscription(self, panel_name):
        if panel_name not in self.subscriptions:
            self.subscriptions.append(panel_name)

    def set_recovery_awake(self, active):
        if active == self.recovery_awake:
            return
        self.recovery_awake = active
        if active:
            self.close_screensaver()
            self.reset_screensaver_timeout()
            self.recovery_dpms = (self.use_dpms and functions.dpms_loaded is True
                                  and self.blanking_time > 0)
            if self.recovery_dpms:
                os.system("xset -display :0 dpms 0 0 0")
                if functions.get_DPMS_state() not in (functions.DPMS_State.On, functions.DPMS_State.Fail):
                    self.wake_screen()
        else:
            self.discard_pending = False
            if self.recovery_dpms:
                os.system(f"xset -display :0 dpms 0 {self.blanking_time} 0")
                self.recovery_dpms = False
            self.reset_screensaver_timeout()

    def reset_screensaver_timeout(self, *args):
        if self.screensaver_timeout is not None:
            GLib.source_remove(self.screensaver_timeout)
            self.screensaver_timeout = None
        if not self.recovery_awake and not self.use_dpms and self.blanking_time > 0:
            self.screensaver_timeout = GLib.timeout_add_seconds(self.blanking_time, self.show_screensaver)

    def show_screensaver(self):
        if self.recovery_awake or self.screensaver is not None:
            return False
        logging.debug("Showing Screensaver")
        self.remove_keyboard()
        for dialog in self.dialogs:
            logging.debug("Hiding dialog")
            dialog.hide()

        close = Gtk.Button()
        close.connect("clicked", self.close_screensaver)

        box = Gtk.Box()
        box.set_size_request(self.width, self.height)
        box.pack_start(close, True, True, 0)
        box.set_halign(Gtk.Align.CENTER)
        box.get_style_context().add_class("screensaver")
        self.remove(self.base_panel.main_grid)
        self.add(box)

        # Avoid leaving a cursor-handle
        close.grab_focus()
        self.screensaver = box
        self.screensaver.show_all()
        self.power_devices(None, self._config.get_main_config().get("screen_off_devices", ""), on=False)
        if self.screensaver_timeout is not None:
            GLib.source_remove(self.screensaver_timeout)
            self.screensaver_timeout = None
        return False

    def close_screensaver(self, widget=None):
        if self.screensaver is None:
            return False
        logging.debug("Closing Screensaver")
        self.remove(self.screensaver)
        self.screensaver = None
        self.add(self.base_panel.main_grid)
        if self.use_dpms:
            self.wake_screen()
        else:
            self.reset_screensaver_timeout()
        for dialog in self.dialogs:
            logging.info(f"Restoring Dialog {dialog}")
            dialog.show()
        self.show_all()
        self.power_devices(None, self._config.get_main_config().get("screen_on_devices", ""), on=True)

    def check_dpms_state(self):
        if self.recovery_awake:
            return True
        if not self.use_dpms:
            self.dpms_timer = None
            return False
        state = functions.get_DPMS_state()
        if state == functions.DPMS_State.Fail:
            logging.info("DPMS State FAIL: Stopping DPMS Check")
            self.dpms_timer = None
            self.set_dpms(False)
            return False
        elif state != functions.DPMS_State.On:
            if self.screensaver is None:
                self.show_screensaver()
        return True

    def wake_screen(self):
        # Wake the screen (it will go to standby as configured)
        if self._config.get_main_config().get('screen_blanking') != "off":
            logging.debug("Screen wake up")
            os.system("xset -display :0 dpms force on")

    def set_dpms(self, use_dpms):
        self.use_dpms = use_dpms
        logging.info(f"DPMS set to: {self.use_dpms}")
        self.set_screenblanking_timeout(self._config.get_main_config().get('screen_blanking'))

    def set_screenblanking_timeout(self, time):
        for timer in (self.dpms_timer, self.screensaver_timeout):
            if timer is not None:
                GLib.source_remove(timer)
        self.dpms_timer = self.screensaver_timeout = None
        os.system("xset -display :0 s blank")
        os.system("xset -display :0 s off")
        self.use_dpms = self._config.get_main_config().getboolean("use_dpms", fallback=True)

        if time == "off":
            logging.debug(f"Screen blanking: {time}")
            self.blanking_time = 0
            os.system("xset -display :0 dpms 0 0 0")
            return

        self.blanking_time = abs(int(time))
        logging.debug(f"Changing screen blanking to: {self.blanking_time}")
        if self.use_dpms and functions.dpms_loaded is True:
            os.system("xset -display :0 +dpms")
            if functions.get_DPMS_state() == functions.DPMS_State.Fail:
                logging.info("DPMS State FAIL")
                self.show_popup_message("DPMS has failed to load")
                self._config.set("main", "use_dpms", "False")
            else:
                logging.debug("Using DPMS")
                os.system("xset -display :0 s off")
                os.system(f"xset -display :0 dpms 0 {self.blanking_time} 0")
                self.dpms_timer = GLib.timeout_add_seconds(1, self.check_dpms_state)
                return
        # Without dpms just blank the screen
        logging.debug("Not using DPMS")
        self.use_dpms = False
        os.system("xset -display :0 dpms 0 0 0")
        self.reset_screensaver_timeout()
        return

    def show_printer_select(self, widget=None):
        self.base_panel.show_heaters(False)
        self.show_panel("printer_select", "printer_select", _("Printer Select"), 2)

    def process_busy_state(self, busy):
        self.process_update("notify_busy", busy)
        return False

    def websocket_disconnected(self, msg):
        self.recovery_pending = self.recovery_requested = False
        self.base_panel.dismiss_update_dialog()
        self.printer_initializing(msg, remove=True)
        self.printer.state = "disconnected"
        self.connecting = True
        self.connected_printer = None
        self.files.reset()
        self.files = None
        self.initialized = False
        self.connect_printer(self.connecting_to_printer)

    def state_disconnected(self):
        self.recovery_pending = self.recovery_requested = False
        logging.debug("### Going to disconnected")
        self.close_screensaver()
        self.initialized = False
        self.reinit_count = 0
        self._init_printer(_("Klipper has disconnected"), remove=True)

    def state_error(self):
        self.recovery_pending = self.recovery_requested = False
        self.close_screensaver()
        msg = _("Klipper has encountered an error.") + "\n"
        state = self.printer.get_stat("webhooks", "state_message")
        if "FIRMWARE_RESTART" in state:
            msg += _("A FIRMWARE_RESTART may fix the issue.") + "\n"
        elif "micro-controller" in state:
            msg += _("Please recompile and flash the micro-controller.") + "\n"
        self.printer_initializing(msg + "\n" + state, remove=True)

    def state_printing(self):
        self.recovery_pending = self.recovery_requested = False
        if self.printer.config_section_exists("extruder1"):
            self.print_temp_mark = True
        if self.filament_none:
            self.filament_none = False
            script = {"script": "M117 Printing..."}
            self._filament_change_action(
                None,
                _("The filament is used up")
                + "\n\n" + _("Do you need to replace the filament now?"),
                "printer.gcode.script",
                script
            )
        else:
            self.close_screensaver()
            self.base_panel_show_all()
            for dialog in self.dialogs:
                self.gtk.remove_dialog(dialog)
            self.show_panel('job_status', "job_status", _("Printing"), 2)

    recovery_pending = False
    recovery_requested = False
    discard_pending = False
    recovery_detail = ""
    checkpoint_z_uncertain = False
    poweroff_byte = None

    def _checkpoint_detail(self, state, metadata=None):
        try:
            movement = state["movement"]
            z = movement["last_position"][2] - movement["base_position"][2]
            layers = ScreenPanel.format_layers(state, metadata)
            text = f"G-code Z {z:.3f} mm    {_('Layer:')} {layers}"
            xyz = state.get("machine_xyz")
            if xyz is not None or state.get("source") == "auto":
                if (not isinstance(xyz, list) or len(xyz) != 3
                        or any(type(v) not in (int, float) or not math.isfinite(v) for v in xyz)):
                    return ""
                text += f"\n{_('Saved XYZ')}  {xyz[0]:.3f} / {xyz[1]:.3f} / {xyz[2]:.3f} mm"
            return text
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            return ""

    def _recovery_panel(self):
        if self._cur_panels[-1:] != ["power_recovery"]:
            self.show_panel("power_recovery", "power_recovery", _("Power loss recovery"), 2)
            self.base_panel.show_estop(True)
        return self.panels["power_recovery"]

    def _show_recovery(self):
        self.recovery_pending = True
        self._recovery_panel().start_progress()

    def read_poweroff(self):
        self.recovery_detail = ""
        self.checkpoint_z_uncertain = False
        self.poweroff_version = self.poweroff_byte = None
        varfile = configparser.ConfigParser(interpolation=None)
        try:
            varfile.read(self.path, encoding="utf-8")
            if not varfile.has_section("Variables"):
                return False
            saved = {key: ast.literal_eval(value) for key, value in varfile.items("Variables")
                     if key in ("was_interrupted", "filename", "byte", "resume_state")}
        except (configparser.Error, OSError, ValueError, SyntaxError, TypeError, RecursionError):
            logging.exception("Cannot read power recovery checkpoint")
            return False

        if (saved.get("was_interrupted") is not True or not saved.get("filename")
                or not isinstance(saved["filename"], str)
                or type(saved.get("byte")) is not int or saved["byte"] <= 0):
            return False
        self.poweroff_filename = saved["filename"]
        self.poweroff_byte = saved["byte"]
        # An incomplete record may be kept or discarded. Never display another file's position.
        state = saved.get("resume_state")
        if isinstance(state, dict):
            self.checkpoint_z_uncertain = state.get("recovery_z_uncertain") is True
            if (state.get("filename") == self.poweroff_filename and state.get("byte") == self.poweroff_byte
                    and isinstance(state.get("movement"), dict)):
                metadata = self.files.get_file_info(self.poweroff_filename) if self.files else None
                self.recovery_detail = self._checkpoint_detail(state, metadata)
                if self.recovery_detail:
                    self.poweroff_version = state.get("version")
        return True

    def _recovery_warning(self):
        if self.checkpoint_z_uncertain or self.printer.get_stat("virtual_sdcard", "recovery_z_uncertain") is True:
            return self._recovery_message(RECOVERY_Z_UNCERTAIN)
        if self.printer.get_stat("virtual_sdcard", "recovery_version") != 2:
            return _("Update Klipper before resuming this print.")
        if self.poweroff_version != 2:
            return _("This checkpoint is incomplete. The print cannot be resumed safely.")
        return None

    def poweroff_warning(self, filename, error=None):
        warning = self._recovery_warning()
        buttons = [
            {"name": _("Later"), "response": Gtk.ResponseType.CLOSE},
            {"name": _("Discard"), "response": Gtk.ResponseType.CANCEL}
        ]
        if not warning:
            buttons.insert(0, {"name": _("Retry") if error else _("Resume"), "response": Gtk.ResponseType.OK})

        prompt = warning or error or _("Resume after power loss?")
        if warning and error and error != warning:
            prompt += "\n" + error
        text = "\n".join(filter(None, (prompt, filename, self.recovery_detail)))
        self._recovery_panel().show_prompt(text, buttons, filename)

    def power_ks(self, widget, response_id, filename):
        if self.recovery_pending or self.discard_pending:
            return
        if response_id not in (Gtk.ResponseType.OK, Gtk.ResponseType.CANCEL):
            self._recovery_menu()
            return
        if (self.updating or self.printer.print_job_active()
                or self.printer.get_stat("virtual_sdcard", "update_locked")):
            self.show_popup_message(_("Printer busy"))
            return
        previous_byte = self.poweroff_byte
        if (not self.read_poweroff() or self.poweroff_filename != filename
                or (previous_byte is not None and self.poweroff_byte != previous_byte)):
            self.state_ready(wait=False)
            return
        if response_id == Gtk.ResponseType.CANCEL:
            command = "SAVE_VARIABLE VARIABLE=was_interrupted VALUE=False"
            callback = self._discard_result
        else:
            if self._recovery_warning():
                self.poweroff_warning(filename)
                return
            logging.info("Recovering print: %s", filename)
            command = "SDCARD_RECOVER_FILE FILEHEX=" + filename.encode("utf8").hex()
            callback = self._recovery_result
        if not self._ws.klippy.gcode_script(command, callback):
            self.poweroff_warning(filename, _("Not connected"))
        elif response_id == Gtk.ResponseType.OK:
            self.recovery_requested = True
            self._show_recovery()
        else:
            self.discard_pending = True
            self.panels["power_recovery"].actions.set_sensitive(False)

    def _recovery_menu(self):
        self.show_panel('main_panel', "main_menu", None, 2, items=self._config.get_menu_items("__main"))
        self.base_panel_show_all()

    def _discard_result(self, response, method, params):
        if not self.discard_pending:
            return
        self.discard_pending = False
        self.panels["power_recovery"].actions.set_sensitive(True)
        if "error" in response or self.read_poweroff():
            self.poweroff_warning(self.poweroff_filename, _("Failed to discard the checkpoint."))
        else:
            self._recovery_menu()

    @staticmethod
    def _recovery_error_text(error):
        message = error.get("message") if isinstance(error, dict) else error
        if isinstance(message, str) and message.lstrip().startswith("{"):
            try:
                nested = ast.literal_eval(message)
                if isinstance(nested, dict):
                    message = nested.get("message", message)
            except (ValueError, SyntaxError):
                pass
        if not isinstance(message, str) or not message:
            return _("Recovery failed")
        return message[3:] if message.startswith("!! ") else message

    @classmethod
    def _recovery_message(cls, error):
        message = cls._recovery_error_text(error)
        if message.startswith(RECOVERY_NOZZLE_COLD):
            return _("Nozzle too cold to lift Z. Check the saved target and the current nozzle temperature.")
        if message.startswith(RECOVERY_NOZZLE_INVALID):
            return _("Invalid nozzle preheat temperature. Check the recovery settings.")
        if message.startswith(RECOVERY_Z_UNCERTAIN):
            return _("Previous recovery interrupted. Z height is unknown. "
                     "Resume disabled to avoid lifting Z twice. Checkpoint retained.")
        if message.startswith(RECOVERY_Z_MOVED):
            heights = re.fullmatch(
                r" \(current=(?P<current>[+-]?\d+(?:\.\d+)?) saved=(?P<saved>[+-]?\d+(?:\.\d+)?)\)",
                message[len(RECOVERY_Z_MOVED):].rstrip()
            )
            if heights:
                return _("Reported Z %(current)s mm differs from saved Z %(saved)s mm. "
                         "Recovery paused to avoid lifting Z twice.") % heights.groupdict()
            return _("Reported Z differs from saved Z. Recovery paused to avoid lifting Z twice.")
        if message.startswith(("Recovery transform changed", "Recovery XYZ mismatch",
                               "Unsupported recovery mesh transform", "Invalid recovery mesh offsets")):
            return _("Recovery stopped. Check bed mesh and Z offset before retrying.")
        if message.startswith(("Recovery bed mesh profile missing", "Recovery bed mesh profile changed")):
            return _("Restore the original bed mesh before resuming.")
        return message

    def _recovery_result(self, response, method, params):
        self.recovery_pending = self.recovery_requested = False
        if "error" in response:
            logging.error("Power recovery failed: %s", response["error"])
            raw = self._recovery_error_text(response["error"])
            message = self._recovery_message(raw)
            if self.printer.state != "ready":
                return
            if self.read_poweroff():
                if raw.startswith(RECOVERY_Z_UNCERTAIN):
                    self.checkpoint_z_uncertain = True
                self.poweroff_warning(self.poweroff_filename, message)
            else:
                self._recovery_menu()
                self.show_popup_message(message)

    def state_ready(self, wait=True):
        # Do not return to main menu if completing a job, timeouts/user input will return
        if "job_status" in self._cur_panels and wait:
            return
        if self.recovery_pending or self.printer.get_stat("virtual_sdcard", "recovering"):
            self.read_poweroff()
            self._show_recovery()
        elif wait and (self.printer.get_stat("virtual_sdcard", "is_active")
                       or self.printer.get_stat("print_stats", "state") in ("printing", "paused")):
            # The SD card can become active before print_stats changes to printing.
            return
        elif self.read_poweroff() and "job_status" not in self._cur_panels:
            self.poweroff_warning(self.poweroff_filename)
        else:
            self.show_panel('main_panel', "main_menu", None, 2, items=self._config.get_menu_items("__main"))
            self.base_panel_show_all()

    def state_startup(self):
        self.recovery_pending = self.recovery_requested = False
        self.printer_initializing(_("Klipper is attempting to start"), remove="power_recovery" in self._cur_panels)

    def state_shutdown(self):
        self.recovery_pending = self.recovery_requested = False
        self.close_screensaver()
        msg = self.printer.get_stat("webhooks", "state_message")
        msg = msg if "ready" not in msg else ""
        self.printer_initializing(_("Klipper has shutdown") + "\n\n" + msg, remove=True)

    def toggle_macro_shortcut(self, value):
        self.base_panel.show_macro_shortcut(value)

    def change_language(self, widget, lang):
        self._config.install_language(lang)
        self.lang_ltr = set_text_direction(lang)
        self.env.install_gettext_translations(self._config.get_lang())
        self._config._create_configurable_options(self)
        self._config.set('main', 'language', lang)
        self._config.save_user_config_options()
        self.reload_panels()

    def reload_panels(self, *args):
        if "printer_select" in self._cur_panels:
            self.show_printer_select()
            return
        self._remove_all_panels()
        if self.printer is not None:
            self.printer.change_state(self.printer.state)
    
    def change_nozzle_size(self, *args):
        self._ws.klippy.gcode_script(f"SET_NOZZLE_SIZE S={args[0]}")

    def charge_filament(self):
        if self.recovery_pending or self.printer.get_stat("virtual_sdcard", "recovering"):
            # A stale backup-tool wait must not send M104/RESUME when the
            # recovery routine warms a nozzle to release the print.
            self.check_filament_cnt = 0
            return True
        # 获取温度状态
        T0_target = self.printer.get_dev_stat("extruder", "target")
        T1_target = self.printer.get_dev_stat("extruder1", "target") if self.printer.config_section_exists("extruder1") else 0
        T0_current = self.printer.get_dev_stat("extruder", "temperature")
        T1_current = self.printer.get_dev_stat("extruder1", "temperature")
        
        # 处理恢复条件
        if self.check_filament_cnt == 5 and T1_current >= T1_target and T1_target > 100:
            self.check_filament_cnt = 0
            self._ws.klippy.gcode_script("M104 T0 S0")
            self._ws.klippy.gcode_script("RESUME")
        if self.check_filament_cnt == 6 and T0_current >= T0_target and T0_target > 100:
            self.check_filament_cnt = 0
            self._ws.klippy.gcode_script("M104 T1 S0")
            self._ws.klippy.gcode_script("RESUME")
        
        # 检查打印状态
        ps = self.printer.get_stat("print_stats")
        if 'print_duration' not in ps or ps['print_duration'] <= 0 or ps['state'] != "printing":
            return True
        if self.filament_none or self.check_filament_cnt >= 5:
            return True
        # 获取当前挤出头
        if self.printer.get_tools():
            self.current_extruder = self.printer.get_stat("toolhead", "extruder")
        
        sensors = self.printer.get_filament_sensors()
        if not sensors:  # 如果没有传感器
            return False
        
        # 获取当前要检测的传感器
        x = sensors[self.current_sensor_index]
        
        try:
            filamentdata = self.apiclient.send_request(f"printer/objects/query?{x}")
            # 安全访问嵌套字典
            status = filamentdata.get('result', {}).get('status', {})
            if isinstance(status, dict):
                sensor_status = status.get(x)
                if isinstance(sensor_status, dict) and 'filament_detected' in sensor_status and 'enabled' in sensor_status:
                    self.check_filament[self.current_sensor_index] = sensor_status['filament_detected']
                    if sensor_status['enabled'] == False:
                        self.check_filament[self.current_sensor_index] = True
            
            # 更新索引以便下次检测下一个传感器
            self.current_sensor_index = (self.current_sensor_index + 1) % len(sensors)
            
        except Exception as e:
            print(f"Error checking sensor {x}: {str(e)}")
        
        # 确定有温度的挤出头
        has_temp_T0 = T0_target > 0
        has_temp_T1 = T1_target > 0 and self.printer.config_section_exists("extruder1")
        
        # 检测逻辑
        if has_temp_T0 and has_temp_T1:
            # 双挤出头都有温度：任一挤出头持续无料就计数
            if not self.check_filament[0] or not self.check_filament[1]:
                self.check_filament_cnt += 1
            else:
                self.check_filament_cnt = 0
        elif has_temp_T0:
            # 只有T0有温度
            if not self.check_filament[0]:
                self.check_filament_cnt += 1
            else:
                self.check_filament_cnt = 0
        elif has_temp_T1:
            # 只有T1有温度
            if not self.check_filament[1]:
                self.check_filament_cnt += 1
            else:
                self.check_filament_cnt = 0
        
        # 处理无料情况
        if self.check_filament_cnt > 3 and self.check_filament_cnt < 5:
            self._handle_empty_filament(has_temp_T0, has_temp_T1, T0_target, T1_target)

        return True

    def _handle_empty_filament(self, has_temp_T0, has_temp_T1, T0_target, T1_target):
        #处理无料情况
        if has_temp_T0 and has_temp_T1:
            # 双挤出头都有温度 - 直接暂停
            self.check_filament_cnt = 7
            self.filament_none = True
            if not self.check_filament[0] and not self.check_filament[1]:
                self._ws.klippy.gcode_script("SAVE_VARIABLE VARIABLE=select_extruder VALUE=3")
            elif not self.check_filament[0]:
                self._ws.klippy.gcode_script("SAVE_VARIABLE VARIABLE=select_extruder VALUE=1")
            elif not self.check_filament[1]:
                self._ws.klippy.gcode_script("SAVE_VARIABLE VARIABLE=select_extruder VALUE=2")
            self._ws.klippy.print_pause()
        elif has_temp_T0 and not has_temp_T1:
            # 只有T0有温度 - 检查是否可以切换到T1
            if (self.printer.config_section_exists("extruder1") and 
                not self.check_filament[0] and 
                self.check_filament[1] and 
                self.current_extruder == 'extruder'):
                self._switch_to_backup(5, "T0", "T1", T0_target, "E1", "E2")
            else:
                self.check_filament_cnt = 7
                self.filament_none = True
                self._ws.klippy.print_pause()
        elif has_temp_T1 and not has_temp_T0:
            # 只有T1有温度 - 检查是否可以切换到T0
            if (self.printer.config_section_exists("extruder") and 
                not self.check_filament[1] and 
                self.check_filament[0] and 
                self.current_extruder == 'extruder1'):
                self._switch_to_backup(6, "T1", "T0", T1_target, "E2", "E1")
            else:
                self.check_filament_cnt = 7
                self.filament_none = True
                self._ws.klippy.print_pause()
        else:
            # 其他情况直接暂停
            self.check_filament_cnt = 7
            self.filament_none = True
            self._ws.klippy.print_pause()

    def _switch_to_backup(self, cnt, from_ext, to_ext, temp, from_msg, to_msg):
        #切换到备用挤出头
        self.check_filament_cnt = cnt
        self._ws.klippy.print_pause()
        self._ws.klippy.gcode_script(from_ext)
        self._ws.klippy.gcode_script(to_ext)
        self._ws.klippy.gcode_script(f"M109 {to_ext} S{temp}")
        self.show_popup_message(_(f"{from_msg} filament is empty, switch to {to_msg}"), level=1)

    def _cleanup_filament_timer(self):
        #清理定时器
        self.filament_none = False
        self.check_filament_cnt = 0
        if self.check_filament_time is not None:
            GLib.source_remove(self.check_filament_time)
            self.check_filament_time = None

    def _websocket_callback(self, action, data):
        if self.connecting:
            return
        if action == "notify_klippy_disconnected":
            self.printer.process_update({'webhooks': {'state': "disconnected"}})
            self._cleanup_filament_timer()
            return
        elif action == "notify_klippy_shutdown":
            self.printer.process_update({'webhooks': {'state': "shutdown"}})
            self._cleanup_filament_timer()
        elif action == "notify_klippy_ready":
            if not self.initialized:
                self.reinit_count = 0
                return
            self.printer.process_update({'webhooks': {'state': "ready"}})
            self._cleanup_filament_timer()
        elif action == "notify_status_update" and self.printer.state != "shutdown":
            self.printer.process_update(data)
            sd = data.get("virtual_sdcard", {})
            if sd.get("recovering") and not self.recovery_pending and self.printer.state == "ready":
                self.read_poweroff()
                self._show_recovery()
            elif (sd.get("recovering") is False and self.recovery_pending
                  and not self.recovery_requested and self.printer.state == "ready"):
                # Reconnected mid-recovery: no local RPC callback on failure.
                self.recovery_pending = False
                self.state_ready()
            elif (sd.get("recovery_z_uncertain") and not self.recovery_pending and not self.checkpoint_z_uncertain
                  and self._cur_panels[-1:] == ["power_recovery"] and self.printer.state == "ready"):
                self.state_ready()
            if self.check_filament_time is None:
                self.check_filament_time = GLib.timeout_add_seconds(3, self.charge_filament)
            if ('manual_probe' in data and data['manual_probe']['is_active']
                    and not any(panel in self._cur_panels for panel in ('zoffset', 'zcalibrate'))):
                self.show_panel('zoffset', "zcalibrate", None, 1, False)
        elif action == "notify_filelist_changed":
            if self.files is not None:
                self.files.process_update(data)
        elif action == "notify_metadata_update":
            if self.files is not None:
                self.files.request_metadata(data['filename'])
        elif action == "notify_update_response":
            if 'message' in data and 'Error' in data['message']:
                logging.error(f"{action}:{data['message']}")
                self.show_popup_message(data['message'], 3)
        elif action == "notify_power_changed":
            logging.debug("Power status changed: %s", data)
            self.printer.process_power_update(data)
            self.panels['splash_screen'].check_power_status()
        elif action == "notify_gcode_response" and self.printer.state not in ["error", "shutdown"]:
            if not (data.startswith("B:") or data.startswith("T:")):
                if data.startswith("echo: "):
                    self.show_popup_message(data[6:], 1)
                elif data.startswith("!! ") and data[3:].startswith((
                        RECOVERY_Z_MOVED, RECOVERY_Z_UNCERTAIN, RECOVERY_NOZZLE_COLD, RECOVERY_NOZZLE_INVALID)):
                    # The command reply and the G-code notification may arrive in either order.
                    message = self._recovery_message(data[3:])
                    on_recovery = self._cur_panels[-1:] == ["power_recovery"]
                    panel = self.panels.get("power_recovery") if on_recovery else None
                    inline = panel and panel.prompt and message in panel.prompt[0].splitlines()
                    if not (inline or (on_recovery and self.recovery_requested)):
                        self.show_popup_message(message, 3)
                elif data.startswith("!! "):
                    self.show_popup_message(data[3:], 3)
                elif "unknown" in data.lower() and \
                        not ("TESTZ" in data or "MEASURE_AXES_NOISE" in data or "ACCELEROMETER_QUERY" in data):
                    self.show_popup_message(data)
                elif "SAVE_CONFIG" in data and self.printer.state == "ready":
                    script = {"script": "SAVE_CONFIG"}
                    self._confirm_send_action(
                        None,
                        _("Save configuration?") + "\n\n" + _("Klipper will reboot"),
                        "printer.gcode.script",
                        script
                    )
        self.process_update(action, data)

    def process_update(self, *args):
        GLib.idle_add(self.base_panel.process_update, *args)
        for x in self.subscriptions:
            GLib.idle_add(self.panels[x].process_update, *args)
    
    def _filament_change_action(self, widget, text, method, params=None):
        buttons = [
            {"name": _("Unload"), "response": Gtk.ResponseType.APPLY},
            {"name": _("Load"), "response": Gtk.ResponseType.OK},
            {"name": _("Print"), "response": Gtk.ResponseType.YES},
            {"name": _("Cancel"), "response": Gtk.ResponseType.CANCEL}
        ]

        try:
            j2_temp = self.env.from_string(text)
            text = j2_temp.render()
        except Exception as e:
            logging.debug(f"Error parsing jinja for confirm_send_action\n{e}")

        label = Gtk.Label()
        label.set_markup(text)
        label.set_hexpand(True)
        label.set_halign(Gtk.Align.CENTER)
        label.set_vexpand(True)
        label.set_valign(Gtk.Align.CENTER)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)

        if self.confirm is not None:
            self.gtk.remove_dialog(self.confirm)
        self.confirm = self.gtk.Dialog(self, buttons, label, self._filament_change_action_response, method, params)
        self.confirm.set_title("KlipperScreen")

    def _filament_change_action_response(self, dialog, response_id, method, params):
        if response_id == Gtk.ResponseType.APPLY:
            self.show_popup_message("Start unload filament!.")
            self._ws.klippy.gcode_script(f"UNLOAD_FILAMENT SPEED={2 * 60}")
        elif response_id == Gtk.ResponseType.OK:
            self.show_popup_message("Start load filament!.")
            self._ws.klippy.gcode_script(f"LOAD_FILAMENT SPEED={2 * 60}")
        elif response_id == Gtk.ResponseType.YES:
            self.gtk.remove_dialog(dialog)
            self._ws.klippy.gcode_script("RESUME")
            self.check_filament_cnt = 0
        elif response_id == Gtk.ResponseType.CANCEL:
            self.gtk.remove_dialog(dialog)
            self.check_filament_cnt = 0

    def _confirm_send_action(self, widget, text, method, params=None):
        buttons = [
            {"name": _("Continue"), "response": Gtk.ResponseType.OK},
            {"name": _("Cancel"), "response": Gtk.ResponseType.CANCEL}
        ]

        try:
            j2_temp = self.env.from_string(text)
            text = j2_temp.render()
        except Exception as e:
            logging.debug(f"Error parsing jinja for confirm_send_action\n{e}")

        label = Gtk.Label()
        label.set_markup(text)
        label.set_hexpand(True)
        label.set_halign(Gtk.Align.CENTER)
        label.set_vexpand(True)
        label.set_valign(Gtk.Align.CENTER)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)

        if self.confirm is not None:
            self.gtk.remove_dialog(self.confirm)
        self.confirm = self.gtk.Dialog(self, buttons, label, self._confirm_send_action_response, method, params)
        self.confirm.set_title("KlipperScreen")

    def _confirm_send_action_response(self, dialog, response_id, method, params):
        self.gtk.remove_dialog(dialog)
        if response_id == Gtk.ResponseType.OK:
            self._send_action(None, method, params)
        if method == "server.files.delete_directory":
            GLib.timeout_add_seconds(2, self.files.refresh_files)

    def _send_action(self, widget, method, params):
        logging.info(f"{method}: {params}")
        self._ws.send_method(method, params)

    def printer_initializing(self, msg, remove=False):
        if 'splash_screen' not in self.panels or remove:
            self.show_panel('splash_screen', "splash_screen", None, 2)
        self.panels['splash_screen'].update_text(msg)

    def search_power_devices(self, devices):
        found_devices = []
        if self.connected_printer is None or not devices:
            return found_devices
        devices = [str(i.strip()) for i in devices.split(',')]
        power_devices = self.printer.get_power_devices()
        if power_devices:
            found_devices = [dev for dev in devices if dev in power_devices]
            logging.info(f"Found {found_devices}", )
        return found_devices

    def power_devices(self, widget=None, devices=None, on=False):
        devs = self.search_power_devices(devices)
        for dev in devs:
            if on:
                self._ws.klippy.power_device_on(dev)
            else:
                self._ws.klippy.power_device_off(dev)

    def _init_printer(self, msg, remove=False):
        self.printer_initializing(msg, remove)
        self.initializing = False
        GLib.timeout_add_seconds(3, self.init_printer)
        return False

    def init_printer(self):
        if self.initializing:
            return False
        self.initializing = True
        if self.reinit_count > self.max_retries or 'printer_select' in self._cur_panels:
            self.initializing = False
            return False
        state = self.apiclient.get_server_info()
        if state is False:
            logging.info("Moonraker not connected")
            self.initializing = False
            return False
        self.connecting = not self._ws.connected
        self.connected_printer = self.connecting_to_printer
        self.base_panel.set_ks_printer_cfg(self.connected_printer)

        # Moonraker is ready, set a loop to init the printer
        self.reinit_count += 1

        # Power control is an optional Moonraker component. Do not repeatedly
        # request an endpoint that is absent on printers without [power].
        components = state['result'].get('components')
        if isinstance(components, list) and 'power' not in components:
            self.printer.configure_power_devices({'devices': []})
        else:
            powerdevs = self.apiclient.send_request("machine/device_power/devices")
            if powerdevs is not False:
                self.printer.configure_power_devices(powerdevs['result'])

        if state['result']['klippy_connected'] is False:
            logging.info("Klipper not connected")
            msg = _("Moonraker: connected") + "\n\n"
            msg += f"Klipper: {state['result']['klippy_state']}" + "\n\n"
            if self.reinit_count <= self.max_retries:
                msg += _("Retrying") + f' #{self.reinit_count}'
            return self._init_printer(msg)
        printer_info = self.apiclient.get_printer_info()
        if printer_info is False:
            return self._init_printer("Unable to get printer info from moonraker")

        config = None
        try:
            config = self.apiclient.send_request("printer/objects/query?configfile")
            config_data = config.get('result', {}).get('status', {}).get('configfile', {}).get('config', {})
            if not any(k.startswith('heater_bed') for k in config_data.keys()):
                if self.reinit_count <= self.max_retries:
                    logging.info(f"The configfile cannot obtain the heater_bed, retrying... ({self.reinit_count + 1}/{self.max_retries})")
                    msg = _("Retrying") + f' #{self.reinit_count}'
                    return self._init_printer(msg, True)
                else:
                    logging.error("Max retries reached, still cannot get heater_bed from configfile")

        except Exception as e:
            logging.error(f"Error getting configfile: {str(e)}")
            if self.reinit_count <= self.max_retries:
                msg = _("Retrying") + f' #{self.reinit_count}'
                return self._init_printer(msg, True)
            else:
                logging.error("Max retries reached with errors")

        # Reinitialize printer if config is valid
        self.printer.reinit(printer_info['result'], config['result']['status'])

        self.ws_subscribe()
        extra_items = (self.printer.get_tools()
                       + self.printer.get_heaters()
                       + self.printer.get_fans()
                       + self.printer.get_filament_sensors()
                       + self.printer.get_output_pins()
                       )

        data = self.apiclient.send_request("printer/objects/query?" + "&".join(PRINTER_BASE_STATUS_OBJECTS +
                                                                               extra_items))
        if data is False:
            return self._init_printer("Error getting printer object data with extra items")
        if "result" in data and "status" in data['result'] and "idle_timeout" in data['result']['status'] and "state" in data['result']['status']['idle_timeout']:
            data['result']['status']['idle_timeout']['state'] = 'Ready'
        self.printer.process_update(data['result']['status'])

        self.files.initialize()
        self.files.refresh_files()

        logging.info("Printer initialized")
        self.initialized = True
        self.reinit_count = 0
        self.initializing = False
        return False

    def init_tempstore(self):
        tempstore = self.apiclient.send_request("server/temperature_store")
        if tempstore and isinstance(tempstore.get("result"), dict) and tempstore["result"]:
            self.printer.init_temp_store(tempstore)
            if hasattr(self.panels[self._cur_panels[-1]], "update_graph_visibility"):
                self.panels[self._cur_panels[-1]].update_graph_visibility()
            if self.tempstore_timeout:
                self.remove_tempstore_timeout()
        else:
            logging.error(f'Tempstore not ready: {tempstore} Retrying in 3 seconds')
            if self.tempstore_timeout:
                return False
            if self.reinit_count < self.max_retries:
                self.reinit_count += 1
                self.tempstore_timeout = GLib.timeout_add_seconds(3, self.retry_init_tempstore)
            else:
                logging.error("Max retries reached. Stopping attempts to initialize tempstore.")
                self.remove_tempstore_timeout()
            return False

        server_config = self.apiclient.send_request("server/config")
        if server_config:
            try:
                self.printer.tempstore_size = server_config["result"]["config"]["data_store"]["temperature_store_size"]
                logging.info(f"Temperature store size: {self.printer.tempstore_size}")
            except KeyError:
                logging.error("Couldn't get the temperature store size")
        return False

    def remove_tempstore_timeout(self):
        GLib.source_remove(self.tempstore_timeout)
        self.tempstore_timeout = None
        self.reinit_count = 0

    def retry_init_tempstore(self):
        self.remove_tempstore_timeout()
        return self.init_tempstore()

    def base_panel_show_all(self):
        self.base_panel.show_macro_shortcut(self._config.get_main_config().getboolean('side_macro_shortcut', True))
        self.base_panel.show_heaters(True)
        self.base_panel.show_estop(True)

    def show_keyboard(self, entry=None, event=None):
        if self.keyboard is not None:
            return

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.set_size_request(self.gtk.content_width, self.gtk.keyboard_height)
        box.set_vexpand(False)

        if self._config.get_main_config().getboolean("use-matchbox-keyboard", False):
            return self._show_matchbox_keyboard(box)
        if entry is None:
            logging.debug("Error: no entry provided for keyboard")
            return
        box.get_style_context().add_class("keyboard_box")
        box.add(Keyboard(self, self.remove_keyboard, entry=entry))
        self.keyboard = {"box": box}
        self.base_panel.content.pack_end(box, False, False, 0)
        self.base_panel.content.show_all()

    def _show_matchbox_keyboard(self, box):
        env = os.environ.copy()
        usrkbd = os.path.expanduser("~/.matchbox/keyboard.xml")
        if os.path.isfile(usrkbd):
            env["MB_KBD_CONFIG"] = usrkbd
        else:
            env["MB_KBD_CONFIG"] = "ks_includes/locales/keyboard.xml"
        p = subprocess.Popen(["matchbox-keyboard", "--xid"], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env)
        xid = int(p.stdout.readline())
        logging.debug(f"XID {xid}")
        logging.debug(f"PID {p.pid}")

        keyboard = Gtk.Socket()
        box.get_style_context().add_class("keyboard_matchbox")
        box.pack_start(keyboard, True, True, 0)
        self.base_panel.content.pack_end(box, False, False, 0)

        self.show_all()
        keyboard.add_id(xid)

        self.keyboard = {
            "box": box,
            "process": p,
            "socket": keyboard
        }
        return

    def remove_keyboard(self, widget=None, event=None):
        if self.keyboard is None:
            return
        if 'process' in self.keyboard:
            os.kill(self.keyboard['process'].pid, SIGTERM)
        self.base_panel.content.remove(self.keyboard['box'])
        self.keyboard = None

    def _key_press_event(self, widget, event):
        keyval_name = Gdk.keyval_name(event.keyval)
        if keyval_name == "Escape":
            self._menu_go_back(home=True)
        elif keyval_name == "BackSpace" and len(self._cur_panels) > 1 and self.keyboard is None:
            self.base_panel.back()

    def update_size(self, *args):
        width, height = self.get_size()
        if width != self.width or height != self.height:
            logging.info(f"Size changed: {self.width}x{self.height}")
        self.width, self.height = width, height
        new_ratio = self.width / self.height
        new_mode = new_ratio < 1.0
        ratio_delta = abs(self.aspect_ratio - new_ratio)
        if ratio_delta > 0.1 and self.vertical_mode != new_mode:
            self.reload_panels()
            self.vertical_mode = new_mode
            self.aspect_ratio = new_ratio
            logging.info(f"Vertical mode: {self.vertical_mode}")


def main():
    version = functions.get_software_version()
    parser = argparse.ArgumentParser(description="KlipperScreen - A GUI for Klipper")
    parser.add_argument("-v", "--version", action="version", version=f"KlipperScreen {version}")
    homedir = os.path.expanduser("~")

    parser.add_argument(
        "-c", "--configfile", default=os.path.join(homedir, "KlipperScreen.conf"), metavar='<configfile>',
        help="Location of KlipperScreen configuration file"
    )
    logdir = os.path.join(homedir, "printer_data", "logs")
    if not os.path.exists(logdir):
        logdir = "/tmp"
    parser.add_argument(
        "-l", "--logfile", default=os.path.join(logdir, "KlipperScreen.log"), metavar='<logfile>',
        help="Location of KlipperScreen logfile output"
    )
    args = parser.parse_args()
    git_version = functions.get_git_version()

    functions.setup_logging(
        os.path.normpath(os.path.expanduser(args.logfile)),
        version,
        git_version
    )

    functions.patch_threading_excepthook()

    logging.info(f"KlipperScreen version: {version}")
    logging.info(f"Git version: {git_version}")
    if not Gtk.init_check():
        logging.critical("Failed to initialize Gtk")
        raise RuntimeError
    try:
        win = KlipperScreen(args, version)
    except Exception as e:
        logging.exception("Failed to initialize window")
        raise RuntimeError from e
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    Gtk.main()


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        logging.exception(f"Fatal error in main loop:\n{ex}")
        sys.exit(1)
