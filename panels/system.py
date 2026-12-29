import logging
import os

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Pango, GLib

from ks_includes.screen_panel import ScreenPanel


def create_panel(*args):
    return SystemPanel(*args)


# Same as ALLOWED_SERVICES in moonraker
# https://github.com/Arksine/moonraker/blob/master/moonraker/components/machine.py
ALLOWED_SERVICES = (
    "crowsnest",
    "MoonCord",
    "moonraker",
    "moonraker-telegram-bot",
    "klipper",
    "KlipperScreen",
    "sonar",
    "webcamd",
)


class SystemPanel(ScreenPanel):
    def __init__(self, screen, title):
        super().__init__(screen, title)
        self.refresh = None
        self.update_dialog = None
        grid = self._gtk.HomogeneousGrid()
        grid.set_row_homogeneous(False)

        self.update_all = self._gtk.Button('arrow-up', _('Full Update'), 'color1')
        self.update_all.connect("clicked", self.show_update_info, "full")
        self.update_all.set_vexpand(False)
        self.refresh = self._gtk.Button('refresh', _('Refresh'), 'color2')
        self.refresh.connect("clicked", self.refresh_updates)
        self.refresh.set_vexpand(False)

        reboot = self._gtk.Button('refresh', _('Restart'), 'color3')
        reboot.connect("clicked", self.reboot_poweroff, "reboot")
        reboot.set_vexpand(False)
        shutdown = self._gtk.Button('shutdown', _('Shutdown'), 'color4')
        shutdown.connect("clicked", self.reboot_poweroff, "poweroff")
        shutdown.set_vexpand(False)

        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self.infogrid = Gtk.Grid()
        self.infogrid.get_style_context().add_class("system-program-grid")
        self.local_version = Gtk.Label(label=f"KlipperScreen {self._screen.version}")
        self.local_version.set_halign(Gtk.Align.START)
        self.local_version.get_style_context().add_class('updater-item')
        self.infogrid.attach(self.local_version, 0, 0, 3, 1)
        self.programs = []
        self.update_status = {}
        update_resp = self._screen.apiclient.send_request("machine/update/status")
        self._apply_update_status(update_resp)
        scroll.add(self.infogrid)

        grid.attach(scroll, 0, 0, 4, 2)
        grid.attach(self.update_all, 0, 2, 1, 1)
        grid.attach(self.refresh, 1, 2, 1, 1)
        grid.attach(reboot, 2, 2, 1, 1)
        grid.attach(shutdown, 3, 2, 1, 1)
        self.content.add(grid)

    def activate(self):
        self.get_updates()

    def refresh_updates(self, widget=None):
        self.refresh.set_sensitive(False)
        self._screen.show_popup_message(_("Checking for updates, please wait..."), level=1)
        # A multi-source fetch can outlast the REST client's three-second timeout.
        if not self._screen._ws.send_method("machine.update.status", {"refresh": True}, self._refresh_done):
            self._refresh_done(None)

    def _refresh_done(self, response, *args):
        self.refresh.set_sensitive(True)
        self._screen.close_popup_message()
        if response and 'version_info' in response.get('result', {}):
            self._apply_update_status(response)
        else:
            self._screen.show_popup_message(_("Refresh") + " - " + _("Error"), level=2)

    def process_update(self, action, data):
        if action == "notify_update_refreshed" and 'version_info' in data:
            self._apply_update_status({'result': data})

    def get_updates(self):
        response = self._screen.apiclient.send_request("machine/update/status")
        if response:
            self._apply_update_status(response)

    def _apply_update_status(self, response):
        self.update_status = response.get('result', {}) if response else {}
        items = sorted(self.update_status.get('version_info', {}))
        self.update_all.set_sensitive(bool(items) and not self.update_status.get('busy', False))
        if items != self.programs:
            for child in self.infogrid.get_children():
                if child != self.local_version:
                    self.infogrid.remove(child)
            for prog in self.programs:
                for key in (prog, f"{prog}_status", f"{prog}_restart"):
                    self.labels.pop(key, None)
            self.programs = items
            for i, prog in enumerate(items, start=1):
                label = self.labels[prog] = Gtk.Label("")
                label.set_hexpand(True)
                label.set_halign(Gtk.Align.START)
                label.get_style_context().add_class('updater-item')
                self.infogrid.attach(label, 1, i, 1, 1)
                status = self.labels[f"{prog}_status"] = self._gtk.Button()
                status.set_hexpand(False)
                status.connect("clicked", self.show_update_info, prog)
                self.infogrid.attach(status, 2, i, 1, 1)
                if prog in ALLOWED_SERVICES:
                    restart = self.labels[f"{prog}_restart"] = self._gtk.Button("refresh", scale=.7)
                    restart.connect("clicked", self.restart, prog)
                    self.infogrid.attach(restart, 0, i, 1, 1)
            self.infogrid.show_all()
        for prog in items:
            self.update_program_info(prog)
        if not items:
            logging.info("No update manager configured or update status unavailable")

    def restart(self, widget, program):
        if program not in ALLOWED_SERVICES:
            return

        if self._screen.updating or self._printer.print_job_active():
            self._screen.show_popup_message(_("Printer busy"))
            return
        logging.info(f"Restarting service: {program}")
        self._screen._ws.send_method("machine.services.restart", {"service": program})

    def show_update_info(self, widget, program):
        info = self.update_status.get('version_info', {}).get(program, {})
        if not self.update_status or (program != "full" and not info):
            return

        if self._printer.print_job_active():
            self._screen.show_popup_message(_("Printer busy"))
            return
        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        vbox.set_halign(Gtk.Align.CENTER)
        vbox.set_valign(Gtk.Align.CENTER)

        label = Gtk.Label()
        label.set_line_wrap(True)
        if program == "full":
            label.set_markup('<b>' + _("Perform a full upgrade?") + '</b>')
            vbox.add(label)
        elif 'configured_type' in info and info['configured_type'] == 'git_repo':
            problem = self._git_problem(info)
            if problem:
                if not self._can_recover(info):
                    self._screen.show_popup_message(problem)
                    return
                label.set_text(f"{problem}\n" + _("Do you want to recover %s?") % program
                               + "\n" + _("Recovery can discard local changes."))
                vbox.add(label)
                scroll.add(vbox)
                recoverybuttons = [
                    {"name": _("Recover Hard"), "response": Gtk.ResponseType.OK},
                    {"name": _("Cancel"), "response": Gtk.ResponseType.CANCEL}
                ]
                if self._can_recover(info, hard=False):
                    recoverybuttons.insert(1, {"name": _("Recover Soft"), "response": Gtk.ResponseType.APPLY})
                dialog = self._gtk.Dialog(self._screen, recoverybuttons, scroll, self.reset_confirm, program)
                dialog.set_title(_("Recover"))
                return
            else:
                if self._git_is_current(info):
                    return
                ncommits = len(info.get('commits_behind', []))
                label.set_markup("<b>" +
                                 _("Outdated by %d") % ncommits +
                                 " " + ngettext("commit", "commits", ncommits) +
                                 ":</b>\n")
                vbox.add(label)

                for c in info.get('commits_behind', []):
                    commit_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
                    title = Gtk.Label()
                    title.set_line_wrap(True)
                    title.set_line_wrap_mode(Pango.WrapMode.CHAR)
                    subject = GLib.markup_escape_text(c['subject'])
                    author = GLib.markup_escape_text(c['author'])
                    title.set_markup(f"\n<b>{subject}</b>\n<i>{author}</i>\n")
                    title.set_halign(Gtk.Align.START)
                    commit_box.add(title)

                    details = Gtk.Label(label=f"{c['message']}")
                    details.set_line_wrap(True)
                    details.set_halign(Gtk.Align.START)
                    commit_box.add(details)
                    commit_box.add(Gtk.Separator())
                    vbox.add(commit_box)

        elif "package_count" in info:
            label.set_markup((
                f'<b>{info["package_count"]} '
                + ngettext("Package will be updated", "Packages will be updated", info["package_count"])
                + ':</b>\n'
            ))
            label.set_halign(Gtk.Align.CENTER)
            vbox.add(label)
            grid = Gtk.Grid()
            grid.set_column_homogeneous(True)
            grid.set_halign(Gtk.Align.CENTER)
            grid.set_valign(Gtk.Align.CENTER)
            i = 0
            for j, c in enumerate(info["package_list"]):
                label = Gtk.Label()
                label.set_markup(f"  {c}  ")
                label.set_halign(Gtk.Align.START)
                label.set_ellipsize(Pango.EllipsizeMode.END)
                pos = (j % 3)
                grid.attach(label, pos, i, 1, 1)
                if pos == 2:
                    i += 1
            vbox.add(grid)
        else:
            label.set_markup(
                "<b>" + _("%s will be updated to version") % program.capitalize()
                + f": {info['remote_version']}</b>"
            )
            vbox.add(label)

        scroll.add(vbox)

        buttons = [
            {"name": _("Update"), "response": Gtk.ResponseType.OK},
            {"name": _("Cancel"), "response": Gtk.ResponseType.CANCEL}
        ]
        dialog = self._gtk.Dialog(self._screen, buttons, scroll, self.update_confirm, program)
        dialog.set_title(_("Update"))

    def update_confirm(self, dialog, response_id, program):
        self._gtk.remove_dialog(dialog)
        if response_id == Gtk.ResponseType.OK:
            logging.debug(f"Updating {program}")
            self.update_program(self, program)

    def reset_confirm(self, dialog, response_id, program):
        self._gtk.remove_dialog(dialog)
        if response_id == Gtk.ResponseType.OK:
            logging.debug(f"Recovering hard {program}")
            self.reset_repo(self, program, True)
        if response_id == Gtk.ResponseType.APPLY:
            logging.debug(f"Recovering soft {program}")
            self.reset_repo(self, program, False)

    def reset_repo(self, widget, program, hard):
        info = self.update_status.get("version_info", {}).get(program, {})
        if not self._can_recover(info, hard):
            return
        msg = _("Starting recovery for") + f' {program}...'
        self._start_update("machine.update.recover", {"name": program, "hard": hard}, msg)

    def update_program(self, widget, program):
        if not self.update_status:
            return
        if program != "full":
            info = self.update_status.get("version_info", {}).get(program)
            if not info:
                return
            if info.get('configured_type') == 'git_repo':
                if self._git_problem(info) or self._git_is_current(info):
                    return
            elif info.get('package_count') == 0 or (
                    'version' in info and info['version'] == info.get('remote_version')):
                return
        msg = _("Updating") if program == "full" else _("Starting update for") + f' {program}...'
        if program in ['klipper', 'moonraker', 'system', 'full']:
            self._start_update(f"machine.update.{program}", {}, msg)
        else:
            self._start_update("machine.update.client", {"name": program}, msg)

    def _start_update(self, method, params, msg):
        if self._screen.updating or self.update_status.get("busy") or self._printer.print_job_active():
            self._screen.show_popup_message(_("Printer busy"))
            return
        panel = self._screen.base_panel
        panel.process_update("notify_update_response", {"message": msg, "complete": False})
        if not self._screen._ws.send_method(method, params, self._update_result, panel.update_dialog):
            panel.complete_update(_("Not connected"))

    def _update_result(self, result, method, params, dialog):
        # Rejections and no-op updates can return without a progress event.
        panel = self._screen.base_panel
        if dialog is not panel.update_dialog:
            return
        if "error" in result:
            error = result["error"]
            panel.complete_update(error.get("message", _("Error")) if isinstance(error, dict) else str(error))
        else:
            panel.complete_update(_("Update request finished."))

    @staticmethod
    def _can_recover(info, hard=True):
        state = info.get("git_status")
        if hard:
            return state in ("dirty", "diverged", "corrupt", "detached")
        return state == "dirty" or (state == "diverged" and info.get("remote_alias") not in
                                    ("origin_backup", "gitee_backup"))

    @staticmethod
    def _git_problem(info):
        state = info.get("git_status")
        messages = {
            "ahead": _("Local ahead"),
            "diverged": _("Diverged"),
            "dirty": _("Local changes"),
            "detached": _("Detached HEAD"),
            "unavailable": _("Source offline"),
            "corrupt": _("Corrupt repo"),
            "invalid": _("Invalid"),
            "no_tag": _("No release tag"),
        }
        if state in messages:
            return messages[state]
        if info.get("is_dirty"):
            return messages["dirty"]
        if info.get("detached"):
            return messages["detached"]
        if not info.get("is_valid"):
            return messages["invalid"]
        return None

    def update_program_info(self, p):

        if 'version_info' not in self.update_status or p not in self.update_status['version_info']:
            logging.info(f"Unknown version: {p}")
            return

        info = self.update_status['version_info'][p]
        style = self.labels[f"{p}_status"].get_style_context()
        style.remove_class('invalid')
        style.remove_class('update')

        if p == "system":
            self.labels[p].set_markup("<b>System</b>")
            if info['package_count'] == 0:
                self.labels[f"{p}_status"].set_label(_("Up To Date"))
                self.labels[f"{p}_status"].get_style_context().remove_class('update')
                self.labels[f"{p}_status"].set_sensitive(False)
            else:
                self._needs_update(p, local="", remote=info['package_count'])

        elif 'configured_type' in info and info['configured_type'] == 'git_repo':
            info = dict(info)
            for version, ref in (("version", "current_hash"), ("remote_version", "remote_hash")):
                if info.get(version) in (None, "", "?"):
                    info[version] = (info.get(ref) or "?")[:8]
            problem = self._git_problem(info)
            if not problem:
                if self._git_is_current(info):
                    self._already_updated(p, info)
                else:
                    self.labels[p].set_markup(f"<b>{p}</b>\n{info['version']} -> {info['remote_version']}")
                    self._needs_update(p, info['version'], info['remote_version'])
            else:
                logging.info(f"{problem} {p} {info['version']}")
                self.labels[p].set_markup(f"<b>{p}</b>\n{info['version']}")
                self.labels[f"{p}_status"].set_label(problem)
                self.labels[f"{p}_status"].get_style_context().add_class('invalid')
                self.labels[f"{p}_status"].set_sensitive(self._can_recover(info))
            remote, branch = info.get('remote_alias'), info.get('branch')
            if remote and branch and remote != '?' and branch != '?':
                source = GLib.markup_escape_text(f"{remote}/{branch}")
                name, _, version = self.labels[p].get_label().partition("\n")
                self.labels[p].set_markup(f"{name}  <small>{source}</small>\n{version}")
        elif 'version' in info and info['version'] == info['remote_version']:
            self._already_updated(p, info)
        else:
            self.labels[p].set_markup(f"<b>{p}</b>\n{info['version']} -> {info['remote_version']}")
            self._needs_update(p, info['version'], info['remote_version'])

    @staticmethod
    def _git_is_current(info):
        if info.get("git_status") in ("current", "update_available"):
            return info["git_status"] == "current"
        current, remote = info.get('current_hash'), info.get('remote_hash')
        if current and remote and current != '?' and remote != '?':
            return current == remote
        return info.get('version') == info.get('remote_version')

    def _already_updated(self, p, info):
        logging.info(f"{p} {info['version']}")
        self.labels[p].set_markup(f"<b>{p}</b>\n{info['version']}")
        self.labels[f"{p}_status"].set_label(_("Up To Date"))
        self.labels[f"{p}_status"].get_style_context().remove_class('update')
        self.labels[f"{p}_status"].set_sensitive(False)

    def _needs_update(self, p, local="", remote=""):
        logging.info(f"{p} {local} -> {remote}")
        self.labels[f"{p}_status"].set_label(_("Update"))
        self.labels[f"{p}_status"].get_style_context().add_class('update')
        self.labels[f"{p}_status"].set_sensitive(True)

    def reboot_poweroff(self, widget, method):
        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        vbox.set_halign(Gtk.Align.CENTER)
        vbox.set_valign(Gtk.Align.CENTER)
        if method == "reboot":
            label = Gtk.Label(label=_("Are you sure you wish to reboot the system?"))
        else:
            label = Gtk.Label(label=_("Are you sure you wish to shutdown the system?"))
        vbox.add(label)
        scroll.add(vbox)
        buttons = [
            {"name": _("Host"), "response": Gtk.ResponseType.OK},
            {"name": _("Printer"), "response": Gtk.ResponseType.APPLY},
            {"name": _("Cancel"), "response": Gtk.ResponseType.CANCEL}
        ]
        dialog = self._gtk.Dialog(self._screen, buttons, scroll, self.reboot_poweroff_confirm, method)
        if method == "reboot":
            dialog.set_title(_("Restart"))
        else:
            dialog.set_title(_("Shutdown"))

    def reboot_poweroff_confirm(self, dialog, response_id, method):
        self._gtk.remove_dialog(dialog)
        if response_id == Gtk.ResponseType.OK:
            if method == "reboot":
                os.system("systemctl reboot")
            else:
                os.system("systemctl poweroff")
        elif response_id == Gtk.ResponseType.APPLY:
            if method == "reboot":
                self._screen._ws.send_method("machine.reboot")
            else:
                self._screen._ws.send_method("machine.shutdown")
