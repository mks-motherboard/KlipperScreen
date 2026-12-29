import logging
import os

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib


class KlippyFiles:
    def __init__(self, screen):
        self._screen = screen
        self.callbacks = []
        self.files = {}
        self.filelist = []
        self.gcodes_path = None
        self._metadata_pending = {}
        self._metadata_retry = {}

    def initialize(self):
        if "virtual_sdcard" in self._screen.printer.get_config_section_list():
            vsd = self._screen.printer.get_config_section("virtual_sdcard")
            if "path" in vsd:
                self.gcodes_path = os.path.expanduser(vsd['path'])
        logging.info(f"Gcodes path: {self.gcodes_path}")

    def reset(self):
        self._screen = None
        self.callbacks = None
        self.files = None
        self.filelist = None
        self.gcodes_path = None
        self._metadata_pending.clear()
        self._metadata_retry.clear()

    @staticmethod
    def _is_print_file(filename):
        # Ignore hidden metadata, thumbnails and macOS AppleDouble files.
        if not isinstance(filename, str):
            return False
        parts = filename.replace("\\", "/").split("/")
        return (all(part and not part.startswith(".") for part in parts)
                and os.path.splitext(filename)[1].lower() in (".gcode", ".g", ".gco", ".ufp", ".nc"))

    def _callback(self, result, method, params, entry=None, retry=False):
        if self._screen is None:
            return False
        if method == "server.files.list":
            if "result" in result and isinstance(result['result'], list):
                newfiles = []
                deletedfiles = self.filelist.copy()
                changed = []
                for item in result['result']:
                    file = item.get('path', item.get('filename', ''))
                    if not self._is_print_file(file):
                        continue
                    if file in self.files:
                        if self._changed(file, item):
                            self.add_file(item, False)
                            changed.append(file)
                        if file in deletedfiles:
                            deletedfiles.remove(file)
                    else:
                        newfiles.append(file)
                        self.add_file(item, False)
                # Remove from the cache before notifying, exactly once.
                for file in deletedfiles:
                    self.remove_file(file, False)
                if newfiles or deletedfiles or changed:
                    self.run_callbacks(newfiles, deletedfiles, changed)
        elif method == "server.files.get_directory":
            if "result" in result:
                directory = params.get('path', 'gcodes').rstrip('/')
                if directory == 'gcodes':
                    directory = ''
                elif directory.startswith('gcodes/'):
                    directory = directory[7:]
                newfiles, changed = [], []
                for file in result['result']['files']:
                    fullpath = f"{directory}/{file['filename']}" if directory else file['filename']
                    if not self._is_print_file(fullpath):
                        continue
                    if fullpath not in self.files:
                        newfiles.append(fullpath)
                    elif self._changed(fullpath, file):
                        changed.append(fullpath)
                    else:
                        continue
                    self.add_file(dict(file, path=fullpath), False)
                if newfiles or changed:
                    self.run_callbacks(newfiles=newfiles, mods=changed)
        elif method == "server.files.metadata":
            filename = params['filename']
            if self.files.get(filename) is not entry or entry is None:
                return False
            if self._metadata_pending.get(filename) is entry:
                self._metadata_pending.pop(filename, None)
            metadata = result.get('result')
            if "error" in result or not isinstance(metadata, dict):
                if not retry and self._metadata_retry.get(filename) is not entry:
                    self._metadata_retry[filename] = entry
                    GLib.timeout_add_seconds(6, self._retry_metadata, filename, entry)
                    logging.debug(f"Metadata unavailable for {filename}; retrying once in 6 seconds")
                else:
                    logging.debug(f"Metadata unavailable for {filename}; waiting for file update")
                return False

            self._metadata_retry.pop(filename, None)
            entry.pop("thumbnails", None)
            entry.update(metadata)
            thumbnails = entry.get('thumbnails')
            if isinstance(thumbnails, list):
                thumbnails[:] = [t for t in thumbnails if isinstance(t, dict) and t.get('relative_path')]
                thumbnails.sort(key=lambda t: t.get('size', 0), reverse=True)
                for thumbnail in thumbnails:
                    path = os.path.join(os.path.dirname(filename), thumbnail['relative_path'])
                    thumbnail['local'] = False
                    if self.gcodes_path is not None:
                        local_path = os.path.join(self.gcodes_path, path)
                        if os.access(local_path, os.R_OK):
                            thumbnail['local'] = True
                            path = local_path
                    thumbnail['path'] = path
            self.run_callbacks(mods=[filename])
        return False

    def _retry_metadata(self, filename, entry):
        if (self._screen is not None and self.files.get(filename) is entry
                and self._metadata_retry.get(filename) is entry):
            self._metadata_retry.pop(filename, None)
            self.request_metadata(filename, retry=True)
        return False

    def _changed(self, filename, item):
        return any(key in item and self.files[filename].get(key) != item[key] for key in ("size", "modified"))

    def add_file(self, item, notify=True):
        if 'filename' not in item and 'path' not in item:
            logging.info(f"Error adding item, unknown filename or path: {item}")
            return

        filename = item['path'] if "path" in item else item['filename']
        if not self._is_print_file(filename):
            return
        # Replacing the entry invalidates all in-flight metadata and thumbnail callbacks.
        existed = filename in self.files
        if not existed:
            self.filelist.append(filename)
        self._metadata_pending.pop(filename, None)
        self._metadata_retry.pop(filename, None)
        self.files[filename] = {"size": item.get("size", 0), "modified": item.get("modified", 0)}
        self.request_metadata(filename)
        if notify:
            if existed:
                self.run_callbacks(mods=[filename])
            else:
                self.run_callbacks(newfiles=[filename])

    def add_file_callback(self, callback):
        if self.callbacks is not None and callback not in self.callbacks:
            self.callbacks.append(callback)

    def process_update(self, data):
        if self._screen is None or ('item' in data and data['item'].get('root') != 'gcodes'):
            return False

        action = data['action']
        if action in ("create_file", "delete_file", "modify_file") and not self._is_print_file(data['item']['path']):
            return False
        if action == "create_file":
            self.add_file(data['item'])
        elif data['action'] == "delete_file":
            self.remove_file(data['item']['path'])
        elif data['action'] == "modify_file":
            self.add_file(data['item'])
        elif data['action'] == "move_file":
            src, dst = data['source_item']['path'], data['item']['path']
            newfiles, deletedfiles, changed = [], [], []
            if src != dst and src in self.files:
                self.remove_file(src, False)
                deletedfiles.append(src)
            if self._is_print_file(dst):
                (changed if dst in self.files else newfiles).append(dst)
                self.add_file(data['item'], False)
            if newfiles or deletedfiles or changed:
                self.run_callbacks(newfiles, deletedfiles, changed)
        self._screen._ws.klippy.get_file_list(self._callback)
        return False

    def remove_file_callback(self, callback):
        if self.callbacks is not None and callback in self.callbacks:
            self.callbacks.remove(callback)

    def file_exists(self, filename):
        return filename in self.filelist

    def file_metadata_exists(self, filename):
        if self.file_exists(filename):
            return "slicer" in self.files[filename]
        return False

    def get_thumbnail_location(self, filename, small=False):
        if small and len(self.files[filename]['thumbnails']) > 1 \
                and self.files[filename]['thumbnails'][0]['width'] > self.files[filename]['thumbnails'][1]['width']:
            thumb = self.files[filename]['thumbnails'][1]
        else:
            thumb = self.files[filename]['thumbnails'][0]
        if thumb['local'] is False:
            return ['http', thumb['path']]
        return ['file', thumb['path']]

    def has_thumbnail(self, filename):
        if filename not in self.files:
            return False
        thumbnails = self.files[filename].get('thumbnails')
        return isinstance(thumbnails, list) and bool(thumbnails)

    def request_metadata(self, filename, retry=False):
        if self._screen is None or not self._is_print_file(filename):
            return False
        entry = self.files.get(filename)
        if entry is None or self._metadata_pending.get(filename) is entry:
            return False
        self._metadata_pending[filename] = entry
        try:
            sent = self._screen._ws.klippy.get_file_metadata(filename, self._callback, entry, retry)
        except Exception:
            logging.exception(f"Unable to request metadata for {filename}")
            sent = False
        if not sent:
            self._metadata_pending.pop(filename, None)
        return False

    def refresh_files(self):
        self._screen._ws.klippy.get_file_list(self._callback)
        return False

    def remove_file(self, filename, notify=True):
        if filename not in self.filelist:
            return

        self.filelist.remove(filename)
        self.files.pop(filename, None)
        self._metadata_pending.pop(filename, None)
        self._metadata_retry.pop(filename, None)

        if notify is True:
            self.run_callbacks(deletedfiles=[filename])

    def run_callbacks(self, newfiles=None, deletedfiles=None, mods=None):
        if mods is None:
            mods = []
        if deletedfiles is None:
            deletedfiles = []
        if newfiles is None:
            newfiles = []
        if not self.callbacks:
            return False
        for cb in self.callbacks:
            GLib.idle_add(self._dispatch_callback, cb, newfiles, deletedfiles, mods)
        return False

    def _dispatch_callback(self, callback, newfiles, deletedfiles, mods):
        if self.callbacks is not None and callback in self.callbacks:
            callback(newfiles, deletedfiles, mods)
        return False

    def get_file_list(self):
        return self.filelist

    def get_file_info(self, filename):
        if filename not in self.files:
            return {"path": None, "modified": 0, "size": 0}
        return self.files[filename]
