import glob
import json
import os
import re
import select
import shutil
import stat
import struct
import sys
import threading
import time

# ==============================================================================
# BUNDLED LIBRARIES SETUP (muOS / Anbernic XX devices)
# ==============================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LIBS_DIR = os.path.join(BASE_DIR, "libs")
if os.path.isdir(LIBS_DIR) and LIBS_DIR not in sys.path:
    sys.path.insert(0, LIBS_DIR)

CACHE_DIR = os.path.join(BASE_DIR, "filer_cache")
CONFIG_PATH = os.path.join(CACHE_DIR, "filer_config.json")


def load_user_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_user_config(cfg):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def sanitize_name(name):
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def format_size(num_bytes):
    if num_bytes < 0:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num_bytes < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(num_bytes)} B"
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f} TB"


def get_free_space_str(path):
    try:
        usage = shutil.disk_usage(path)
        return f"Free: {format_size(usage.free)}"
    except OSError:
        return ""


def get_dir_size(path, max_items=5000):
    total = 0
    count = 0
    try:
        for root, _, files in os.walk(path):
            for fn in files:
                fp = os.path.join(root, fn)
                try:
                    if not os.path.islink(fp):
                        total += os.path.getsize(fp)
                except OSError:
                    pass
                count += 1
                if count >= max_items:
                    return total, True
    except OSError:
        pass
    return total, False


def get_default_roots():
    roots = []
    for label, candidate in (
        ("SD1 (MMC)", "/mnt/mmc"),
        ("SD2 (SDCARD)", "/mnt/sdcard"),
        ("USB", "/mnt/usb"),
        ("ROOT", "/"),
    ):
        if os.path.isdir(candidate):
            roots.append((label, candidate))
    if not roots:
        roots.append(("HOME", os.path.expanduser("~")))
    return roots


def is_likely_text_file(path, sample_size=4096):
    try:
        with open(path, "rb") as f:
            chunk = f.read(sample_size)
        if b"\x00" in chunk:
            return False
        return True
    except OSError:
        return False


def matches_search(name, query):
    """Search: all whitespace-separated words must appear (any order)."""
    q = query.lower().strip()
    if not q:
        return True
    name_low = name.lower()
    return all(word in name_low for word in q.split())


# ==============================================================================
# MUOS / ANBERNIC XX PYGAME + DIRECT FRAMEBUFFER (/dev/fb0) UI
# ==============================================================================

DEFAULT_EVDEV_KEYMAP = {
    304: "A",       # BTN_SOUTH
    305: "B",       # BTN_EAST
    307: "X",       # BTN_NORTH
    308: "Y",       # BTN_WEST
    306: "X",
    309: "Y",
    310: "L1",      # BTN_TL
    311: "R1",      # BTN_TR
    312: "L2",      # BTN_TL2
    313: "R2",      # BTN_TR2
    314: "SELECT",  # BTN_SELECT
    315: "START",   # BTN_START
    316: "MENU",    # BTN_MODE
    544: "UP",
    545: "DOWN",
    546: "LEFT",
    547: "RIGHT",
    103: "UP",
    108: "DOWN",
    105: "LEFT",
    106: "RIGHT",
    28:  "A",
    1:   "B",
}


class FilerUI:
    OSK_ROWS_LOWER = [
        list("1234567890-="),
        list("qwertyuiop[]"),
        list("asdfghjkl;'/"),
        list("zxcvbnm,.\\:_"),
        ["SHIFT", "SPACE", "BKSP", "CLEAR", "DONE"],
    ]
    OSK_ROWS_UPPER = [
        list("!@#$%^&*()_+"),
        list("QWERTYUIOP{}"),
        list("ASDFGHJKL:\"?"),
        list("ZXCVBNM<>|~-"),
        ["shift", "SPACE", "BKSP", "CLEAR", "DONE"],
    ]

    REMAP_ACTIONS = [
        "UP", "DOWN", "LEFT", "RIGHT",
        "A", "B", "X", "Y",
        "L1", "R1", "L2", "R2",
        "SELECT", "START",
    ]

    def __init__(self):
        try:
            import pygame
        except ImportError:
            sys.stderr.write(
                f"ERROR: pygame not found in {LIBS_DIR} or system Python.\n"
            )
            sys.exit(1)

        self.pg = pygame
        os.environ.setdefault("SDL_NOMOUSE", "1")

        self.use_fbdev = False
        self.fb_fd = None
        self.fb_bpp = 32
        self.fb_virt_w = 640
        self.fb_virt_h = 960
        self.W, self.H = 640, 480

        if os.path.exists("/dev/fb0") and not (
                os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            self._init_fbdev()
            self.screen = pygame.Surface((self.W, self.H), depth=32)
        else:
            pygame.display.init()
            info = pygame.display.Info()
            self.W = info.current_w if info.current_w > 0 else 640
            self.H = info.current_h if info.current_h > 0 else 480
            self.screen = pygame.display.set_mode((self.W, self.H))
            pygame.display.set_caption("Filer - muOS")

        pygame.font.init()

        self.cfg = load_user_config()
        saved_km = self.cfg.get("evdev_keymap")
        self.evdev_keymap = dict(DEFAULT_EVDEV_KEYMAP)
        if isinstance(saved_km, dict):
            for k, v in saved_km.items():
                try:
                    self.evdev_keymap[int(k)] = str(v)
                except ValueError:
                    pass

        self.running = True
        self.joysticks = []
        self._evdev_queue = []
        self._evdev_raw_queue = []
        self._evdev_lock = threading.Lock()
        self._init_controllers()

        # Fonts & Palette
        self.font_lg = pygame.font.Font(None, 28)
        self.font_md = pygame.font.Font(None, 24)
        self.font_sm = pygame.font.Font(None, 20)
        self.font_xs = pygame.font.Font(None, 18)

        self.C_BG = (18, 20, 26)
        self.C_PANEL = (28, 32, 42)
        self.C_HEADER = (36, 42, 56)
        self.C_ACCENT = (245, 166, 35)
        self.C_ACCENT2 = (74, 158, 255)
        self.C_SEL = (52, 66, 92)
        self.C_TEXT = (238, 240, 245)
        self.C_MUTED = (145, 155, 175)
        self.C_OK = (80, 200, 120)
        self.C_ERR = (240, 85, 85)

        # Navigation state
        self.roots = get_default_roots()
        start_dir = self.cfg.get("last_dir")
        if not start_dir or not os.path.isdir(start_dir):
            start_dir = self.roots[0][1]
        self.current_dir = os.path.abspath(start_dir)
        self.show_hidden = bool(self.cfg.get("show_hidden", False))
        self.sort_by = self.cfg.get("sort_by", "NAME")  # NAME, SIZE, DATE

        self.entries = []
        self.selected_idx = 0
        self.scroll_offset = 0
        self.marked_paths = set()
        self.clipboard_paths = []
        self.clipboard_mode = None  # "COPY" or "MOVE"

        # Search / Filter state
        self.filter_query = ""
        self.search_active = False
        self.search_query = ""
        self.search_cancel = False

        self.free_space_str = get_free_space_str(self.current_dir)
        self.status = "Ready. [R1] Search  [Y] Menu / Recursive Search"
        self.busy = False
        self.op_progress = 0.0
        self.op_label = ""

        # Modes: BROWSE, MENU, ROOT_PICK, OSK, CONFIRM, MODAL, EDITOR, REMAP, CONFIRM_EXIT
        self.mode = "BROWSE"
        self.menu_items = []
        self.menu_idx = 0
        self.root_idx = 0

        # OSK state
        self.osk_text = ""
        self.osk_row = 1
        self.osk_col = 0
        self.osk_upper = False
        self.osk_title = "Enter Text:"
        self.osk_callback = None
        self.osk_return_mode = "BROWSE"

        # Confirm / Modal
        self.confirm_title = ""
        self.confirm_lines = []
        self.confirm_action = None
        self.modal_title = ""
        self.modal_lines = []
        self.modal_is_error = False
        self.modal_return_mode = "BROWSE"

        # Text editor state
        self.editor_path = ""
        self.editor_lines = []
        self.editor_idx = 0
        self.editor_scroll = 0
        self.editor_dirty = False

        # Remap state
        self.remap_idx = 0
        self.remap_new_map = {}

        # Input repeat
        self.held_dir = None
        self.hold_timer = 0.0
        self.repeat_timer = 0.0

        self.refresh_dir(keep_selection=False)

    # ------------------------------------------------------------------
    # Framebuffer & Controller Init
    # ------------------------------------------------------------------
    def _init_fbdev(self):
        if not os.path.exists("/dev/fb0"):
            raise RuntimeError("/dev/fb0 not found.")
        self.fb_virt_w, self.fb_virt_h = 640, 960
        try:
            with open("/sys/class/graphics/fb0/virtual_size") as f:
                parts = f.read().strip().split(",")
                self.fb_virt_w, self.fb_virt_h = int(parts[0]), int(parts[1])
        except Exception:
            pass

        self.W = self.fb_virt_w
        self.H = 480 if (self.fb_virt_w == 640 and self.fb_virt_h >= 960) else self.fb_virt_h

        try:
            with open("/sys/class/graphics/fb0/bits_per_pixel") as f:
                self.fb_bpp = int(f.read().strip())
        except Exception:
            self.fb_bpp = 32

        try:
            with open("/sys/class/graphics/fb0/blank", "w") as f:
                f.write("0\n")
        except OSError:
            pass

        self.fb_fd = os.open("/dev/fb0", os.O_RDWR)
        self.use_fbdev = True

    def _flip_screen(self):
        if not self.use_fbdev:
            self.pg.display.flip()
            return
        if self.fb_fd is None:
            return
        if self.fb_bpp == 32:
            raw = bytearray(self.pg.image.tobytes(self.screen, "BGRA"))
            raw[3::4] = b"\xff" * (len(raw) // 4)
            frame = bytes(raw)
        else:
            frame = self.pg.image.tobytes(self.screen, "RGB")

        try:
            os.lseek(self.fb_fd, 0, os.SEEK_SET)
            os.write(self.fb_fd, frame)
            if self.fb_virt_h >= self.H * 2:
                os.write(self.fb_fd, frame)
        except OSError:
            pass

    def _init_controllers(self):
        pg = self.pg
        if not self.use_fbdev:
            try:
                pg.joystick.init()
                for i in range(pg.joystick.get_count()):
                    js = pg.joystick.Joystick(i)
                    js.init()
                    self.joysticks.append(js)
            except Exception:
                pass

        if not self.joysticks and glob.glob("/dev/input/event*"):
            self._start_evdev_reader()

    def _start_evdev_reader(self):
        EV_FORMAT = "llHHi"
        EV_SIZE = struct.calcsize(EV_FORMAT)
        EV_KEY = 0x01
        EV_ABS = 0x03

        def watch_device(dev_path):
            try:
                fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                return
            stick_dir_x = None
            stick_dir_y = None
            try:
                while self.running:
                    r, _, _ = select.select([fd], [], [], 0.1)
                    if not r:
                        continue
                    try:
                        data = os.read(fd, EV_SIZE * 16)
                    except OSError:
                        break
                    for off in range(0, len(data) - EV_SIZE + 1, EV_SIZE):
                        _, _, ev_type, code, val = struct.unpack_from(EV_FORMAT, data, off)
                        act = None
                        if ev_type == EV_KEY:
                            if val == 1:
                                with self._evdev_lock:
                                    self._evdev_raw_queue.append(code)
                                act = self.evdev_keymap.get(code)
                            elif val == 0 and self.evdev_keymap.get(code) in ("UP", "DOWN", "LEFT", "RIGHT"):
                                with self._evdev_lock:
                                    self._evdev_queue.append("RELEASE_DIR")
                        elif ev_type == EV_ABS:
                            if code == 17:
                                if val < 0:
                                    act = "UP"
                                elif val > 0:
                                    act = "DOWN"
                                else:
                                    with self._evdev_lock:
                                        self._evdev_queue.append("RELEASE_DIR")
                            elif code == 16:
                                if val < 0:
                                    act = "LEFT"
                                elif val > 0:
                                    act = "RIGHT"
                                else:
                                    with self._evdev_lock:
                                        self._evdev_queue.append("RELEASE_DIR")
                            elif code == 1:
                                new_y = "UP" if val < -18000 else ("DOWN" if val > 18000 else None)
                                if new_y != stick_dir_y:
                                    stick_dir_y = new_y
                                    if new_y:
                                        act = new_y
                                    else:
                                        with self._evdev_lock:
                                            self._evdev_queue.append("RELEASE_DIR")
                            elif code == 0:
                                new_x = "LEFT" if val < -18000 else ("RIGHT" if val > 18000 else None)
                                if new_x != stick_dir_x:
                                    stick_dir_x = new_x
                                    if new_x:
                                        act = new_x
                                    else:
                                        with self._evdev_lock:
                                            self._evdev_queue.append("RELEASE_DIR")
                        if act:
                            with self._evdev_lock:
                                self._evdev_queue.append(act)
            finally:
                os.close(fd)

        for path in sorted(glob.glob("/dev/input/event*")):
            threading.Thread(target=watch_device, args=(path,), daemon=True).start()

    # ------------------------------------------------------------------
    # Config, Directory & Search Operations
    # ------------------------------------------------------------------
    def _save_state(self):
        self.cfg["last_dir"] = self.current_dir
        self.cfg["show_hidden"] = self.show_hidden
        self.cfg["sort_by"] = self.sort_by
        save_user_config(self.cfg)

    def refresh_dir(self, keep_selection=True, select_name=None):
        self.search_active = False
        self.search_query = ""
        prev_name = select_name
        if prev_name is None and keep_selection and self.entries:
            prev_name = self.entries[self.selected_idx]["name"]

        new_entries = []
        parent = os.path.dirname(self.current_dir)
        if parent and parent != self.current_dir:
            new_entries.append({
                "name": "..",
                "path": parent,
                "is_dir": True,
                "size": 0,
                "mtime": 0,
                "is_link": False,
                "is_parent": True,
            })

        fq = self.filter_query.strip()
        try:
            with os.scandir(self.current_dir) as it:
                items = []
                for entry in it:
                    name = entry.name
                    if not self.show_hidden and name.startswith("."):
                        continue
                    if fq and not matches_search(name, fq):
                        continue
                    try:
                        is_link = entry.is_symlink()
                        is_dir = entry.is_dir(follow_symlinks=True)
                        st = entry.stat(follow_symlinks=False)
                        size = 0 if is_dir else st.st_size
                        mtime = st.st_mtime
                    except OSError:
                        is_link = False
                        is_dir = False
                        size = -1
                        mtime = 0
                    items.append({
                        "name": name,
                        "path": entry.path,
                        "is_dir": is_dir,
                        "size": size,
                        "mtime": mtime,
                        "is_link": is_link,
                        "is_parent": False,
                    })

            if self.sort_by == "SIZE":
                items.sort(key=lambda e: (not e["is_dir"], -e["size"], e["name"].lower()))
            elif self.sort_by == "DATE":
                items.sort(key=lambda e: (not e["is_dir"], -e["mtime"], e["name"].lower()))
            else:
                items.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))

            new_entries.extend(items)
        except OSError as e:
            self.status = f"Cannot read folder: {e}"

        self.entries = new_entries
        self.free_space_str = get_free_space_str(self.current_dir)

        if prev_name:
            for idx, e in enumerate(self.entries):
                if e["name"] == prev_name:
                    self.selected_idx = idx
                    break
            else:
                self.selected_idx = min(self.selected_idx, max(0, len(self.entries) - 1))
        else:
            self.selected_idx = 0

        self._clamp_browse_scroll()
        self._save_state()

    def _open_filter_osk(self):
        def on_filter(text):
            self.filter_query = text.strip()
            self.refresh_dir(keep_selection=False)
            if self.filter_query:
                cnt = sum(1 for e in self.entries if not e.get("is_parent"))
                self.status = f"Search '{self.filter_query}': {cnt} match(es). [B] Clear"
            else:
                self.status = "Search cleared."

        self.open_osk("Search Current Folder:", self.filter_query, on_filter, return_mode="BROWSE")

    def _open_recursive_search_osk(self):
        def on_search(text):
            q = text.strip()
            if not q:
                return
            self._start_recursive_search(q)

        self.open_osk("Search Subfolders:", self.search_query, on_search, return_mode="BROWSE")

    def _start_recursive_search(self, query):
        if self.busy:
            return
        self.busy = True
        self.search_cancel = False
        self.search_active = True
        self.search_query = query
        self.filter_query = ""
        self.op_progress = 0.0
        self.op_label = f"Searching '{query}'..."
        self.status = self.op_label
        root_dir = self.current_dir
        q_clean = query.strip()
        max_results = 500

        def worker():
            results = []
            scanned = 0
            try:
                for cur_root, dirs, files in os.walk(root_dir):
                    if self.search_cancel:
                        break
                    if not self.show_hidden:
                        dirs[:] = [d for d in dirs if not d.startswith(".")]
                    for name in dirs + files:
                        if self.search_cancel:
                            break
                        if not self.show_hidden and name.startswith("."):
                            continue
                        scanned += 1
                        if scanned % 250 == 0:
                            self.op_label = f"Scanned {scanned} | Found {len(results)}"
                        full_path = os.path.join(cur_root, name)
                        rel = os.path.relpath(full_path, root_dir)
                        if matches_search(rel, q_clean):
                            try:
                                is_link = os.path.islink(full_path)
                                is_dir = os.path.isdir(full_path)
                                st = os.lstat(full_path)
                                size = 0 if is_dir else st.st_size
                                mtime = st.st_mtime
                            except OSError:
                                is_link, is_dir, size, mtime = False, False, -1, 0
                            results.append({
                                "name": rel,
                                "path": full_path,
                                "is_dir": is_dir,
                                "size": size,
                                "mtime": mtime,
                                "is_link": is_link,
                                "is_parent": False,
                            })
                            if len(results) >= max_results:
                                self.search_cancel = True
                                break
                results.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
                self.entries = results
                self.selected_idx = 0
                self.scroll_offset = 0
                cap_note = " (capped)" if len(results) >= max_results else ""
                self.status = f"Search '{query}': {len(results)} match(es){cap_note}. [B] Exit search"
            finally:
                self.busy = False
                self.op_progress = 0.0
                self.op_label = ""

        threading.Thread(target=worker, daemon=True).start()

    def _clamp_browse_scroll(self):
        visible_rows = 11
        if self.selected_idx < self.scroll_offset:
            self.scroll_offset = self.selected_idx
        elif self.selected_idx >= self.scroll_offset + visible_rows:
            self.scroll_offset = self.selected_idx - visible_rows + 1
        self.scroll_offset = max(0, self.scroll_offset)

    def _current_entry(self):
        if not self.entries or self.selected_idx >= len(self.entries):
            return None
        return self.entries[self.selected_idx]

    def _target_paths(self):
        if self.marked_paths:
            return sorted(self.marked_paths)
        entry = self._current_entry()
        if entry and not entry.get("is_parent"):
            return [entry["path"]]
        return []

    def show_modal(self, title, text, is_error=False, return_mode="BROWSE"):
        self.modal_title = title
        self.modal_is_error = is_error
        self.modal_return_mode = return_mode
        lines = []
        for raw_line in text.splitlines():
            while len(raw_line) > 54:
                lines.append(raw_line[:54])
                raw_line = raw_line[54:]
            lines.append(raw_line)
        self.modal_lines = lines[:10]
        self.mode = "MODAL"

    def show_confirm(self, title, lines, action_fn):
        self.confirm_title = title
        self.confirm_lines = lines
        self.confirm_action = action_fn
        self.mode = "CONFIRM"

    def open_osk(self, title, initial_text, callback, return_mode="BROWSE"):
        self.osk_title = title
        self.osk_text = initial_text
        self.osk_row = 4
        self.osk_col = 4  # DONE
        self.osk_upper = False
        self.osk_callback = callback
        self.osk_return_mode = return_mode
        self.mode = "OSK"

    # ------------------------------------------------------------------
    # File Actions: Copy, Move, Delete, Rename, Mkdir, Touch, Info
    # ------------------------------------------------------------------
    def _set_clipboard(self, mode):
        targets = self._target_paths()
        if not targets:
            self.status = "Nothing selected."
            return
        self.clipboard_paths = targets
        self.clipboard_mode = mode
        self.marked_paths.clear()
        verb = "Copied" if mode == "COPY" else "Cut"
        self.status = f"{verb} {len(targets)} item(s). Navigate & Paste from [Y] menu."

    def _paste_clipboard(self):
        if not self.clipboard_paths or not self.clipboard_mode:
            self.status = "Clipboard is empty."
            return
        if self.busy:
            return

        dest_dir = self.current_dir
        sources = list(self.clipboard_paths)
        mode = self.clipboard_mode

        self.busy = True
        self.op_progress = 0.0
        self.op_label = f"{'Copying' if mode == 'COPY' else 'Moving'} {len(sources)} item(s)..."
        self.status = self.op_label

        def worker():
            done_count = 0
            errors = []
            try:
                total = len(sources)
                for idx, src in enumerate(sources):
                    if not os.path.exists(src):
                        errors.append(f"Missing: {os.path.basename(src)}")
                        continue
                    name = os.path.basename(src)
                    dst = os.path.join(dest_dir, name)
                    if os.path.abspath(src) == os.path.abspath(dst):
                        if mode == "COPY":
                            stem, ext = os.path.splitext(name)
                            dst = os.path.join(dest_dir, f"{stem}_copy{ext}")
                            counter = 2
                            while os.path.exists(dst):
                                dst = os.path.join(dest_dir, f"{stem}_copy{counter}{ext}")
                                counter += 1
                        else:
                            continue

                    self.op_label = f"{idx + 1}/{total}: {name}"
                    try:
                        if mode == "COPY":
                            if os.path.isdir(src) and not os.path.islink(src):
                                shutil.copytree(src, dst, dirs_exist_ok=True)
                            else:
                                shutil.copy2(src, dst)
                        else:
                            shutil.move(src, dst)
                        done_count += 1
                    except Exception as e:
                        errors.append(f"{name}: {e}")
                    self.op_progress = (idx + 1) / max(1, total)

                if mode == "MOVE" and not errors:
                    self.clipboard_paths = []
                    self.clipboard_mode = None

                self.refresh_dir(keep_selection=True)
                if errors:
                    self.show_modal(
                        "Completed With Errors",
                        f"Done: {done_count}/{len(sources)}\n" + "\n".join(errors[:6]),
                        is_error=True,
                    )
                else:
                    self.status = f"{'Copied' if mode == 'COPY' else 'Moved'} {done_count} item(s)."
            finally:
                self.busy = False
                self.op_progress = 0.0
                self.op_label = ""

        threading.Thread(target=worker, daemon=True).start()

    def _delete_targets(self):
        targets = self._target_paths()
        if not targets:
            return
        preview = [os.path.basename(p) for p in targets[:3]]
        if len(targets) > 3:
            preview.append(f"... and {len(targets) - 3} more")

        def do_delete():
            self.busy = True
            self.op_label = f"Deleting {len(targets)} item(s)..."
            self.status = self.op_label

            def worker():
                errors = []
                deleted = 0
                try:
                    for idx, p in enumerate(targets):
                        self.op_progress = (idx + 1) / max(1, len(targets))
                        try:
                            if os.path.isdir(p) and not os.path.islink(p):
                                shutil.rmtree(p)
                            else:
                                os.remove(p)
                            deleted += 1
                            self.marked_paths.discard(p)
                        except Exception as e:
                            errors.append(f"{os.path.basename(p)}: {e}")
                    self.refresh_dir(keep_selection=False)
                    if errors:
                        self.show_modal(
                            "Delete Errors",
                            f"Deleted: {deleted}/{len(targets)}\n" + "\n".join(errors[:6]),
                            is_error=True,
                        )
                    else:
                        self.status = f"Deleted {deleted} item(s)."
                finally:
                    self.busy = False
                    self.op_progress = 0.0
                    self.op_label = ""

            threading.Thread(target=worker, daemon=True).start()

        self.show_confirm(
            f"Delete {len(targets)} item(s)?",
            preview + ["", "This cannot be undone.", "[A] Delete   [B] Cancel"],
            do_delete,
        )

    def _rename_current(self):
        entry = self._current_entry()
        if not entry or entry.get("is_parent"):
            return
        cur_name = os.path.basename(entry["path"])
        parent_dir = os.path.dirname(entry["path"])

        def on_done(new_name):
            new_name = sanitize_name(new_name)
            if not new_name or new_name == cur_name:
                return
            dst = os.path.join(parent_dir, new_name)
            if os.path.exists(dst):
                self.show_modal("Rename Failed", f"Already exists:\n{new_name}", is_error=True)
                return
            try:
                os.rename(entry["path"], dst)
                self.marked_paths.discard(entry["path"])
                self.refresh_dir(select_name=new_name)
                self.status = f"Renamed to {new_name}"
            except OSError as e:
                self.show_modal("Rename Failed", str(e), is_error=True)

        self.open_osk("Rename Item:", cur_name, on_done, return_mode="BROWSE")

    def _create_folder(self):
        def on_done(name):
            name = sanitize_name(name)
            if not name:
                return
            target = os.path.join(self.current_dir, name)
            try:
                os.makedirs(target, exist_ok=True)
                self.refresh_dir(select_name=name)
                self.status = f"Created folder: {name}"
            except OSError as e:
                self.show_modal("New Folder Failed", str(e), is_error=True)

        self.open_osk("New Folder Name:", "", on_done, return_mode="BROWSE")

    def _create_file(self):
        def on_done(name):
            name = sanitize_name(name)
            if not name:
                return
            target = os.path.join(self.current_dir, name)
            if os.path.exists(target):
                self.show_modal("New File Failed", f"Already exists:\n{name}", is_error=True)
                return
            try:
                with open(target, "w", encoding="utf-8"):
                    pass
                self.refresh_dir(select_name=name)
                self.status = f"Created file: {name}"
            except OSError as e:
                self.show_modal("New File Failed", str(e), is_error=True)

        self.open_osk("New File Name:", "new.txt", on_done, return_mode="BROWSE")

    def _show_info(self):
        entry = self._current_entry()
        if not entry or entry.get("is_parent"):
            return
        p = entry["path"]
        try:
            st = os.lstat(p)
            perms = stat.filemode(st.st_mode)
            mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
        except OSError as e:
            self.show_modal("Info Error", str(e), is_error=True)
            return

        if entry["is_dir"] and not entry["is_link"]:
            sz, capped = get_dir_size(p)
            size_str = f"{format_size(sz)}{'+' if capped else ''} (recursive)"
        else:
            size_str = f"{format_size(entry['size'])} ({entry['size']} bytes)"

        info_text = (
            f"Name: {os.path.basename(p)}\n"
            f"Path: {p}\n"
            f"Type: {'Symlink' if entry['is_link'] else ('Directory' if entry['is_dir'] else 'File')}\n"
            f"Size: {size_str}\n"
            f"Perms: {perms}\n"
            f"Modified: {mtime}"
        )
        self.show_modal("Item Properties", info_text, is_error=False)

    # ------------------------------------------------------------------
    # Text Viewer & Editor
    # ------------------------------------------------------------------
    def _open_editor(self, path):
        try:
            size = os.path.getsize(path)
            if size > 512 * 1024:
                self.show_modal(
                    "File Too Large",
                    f"Size is {format_size(size)}.\nEditor limit is 512 KB.",
                    is_error=True,
                )
                return
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError as e:
            self.show_modal("Open Failed", str(e), is_error=True)
            return

        self.editor_path = path
        self.editor_lines = content.splitlines()
        if not self.editor_lines:
            self.editor_lines = [""]
        self.editor_idx = 0
        self.editor_scroll = 0
        self.editor_dirty = False
        self.mode = "EDITOR"

    def _save_editor(self):
        try:
            with open(self.editor_path, "w", encoding="utf-8") as f:
                f.write("\n".join(self.editor_lines) + "\n")
            self.editor_dirty = False
            self.status = f"Saved {os.path.basename(self.editor_path)}"
            self.show_modal("Saved", f"Saved:\n{os.path.basename(self.editor_path)}",
                            is_error=False, return_mode="EDITOR")
        except OSError as e:
            self.show_modal("Save Failed", str(e), is_error=True, return_mode="EDITOR")

    def _clamp_editor_scroll(self):
        visible = 13
        if self.editor_idx < self.editor_scroll:
            self.editor_scroll = self.editor_idx
        elif self.editor_idx >= self.editor_scroll + visible:
            self.editor_scroll = self.editor_idx - visible + 1
        self.editor_scroll = max(0, self.editor_scroll)

    # ------------------------------------------------------------------
    # Context Menu [Y]
    # ------------------------------------------------------------------
    def _open_action_menu(self):
        entry = self._current_entry()
        has_item = bool(entry and not entry.get("is_parent"))
        n_marked = len(self.marked_paths)
        target_label = f" ({n_marked} marked)" if n_marked else ""

        items = [
            ("Search Current Folder", self._open_filter_osk),
            ("Search Subfolders...", self._open_recursive_search_osk),
        ]
        if self.filter_query or self.search_active:
            items.append(("Clear Search", self._clear_search))
        if has_item or n_marked:
            items.append(("Copy" + target_label, lambda: self._set_clipboard("COPY")))
            items.append(("Cut / Move" + target_label, lambda: self._set_clipboard("MOVE")))
        if self.clipboard_paths:
            clip_lbl = f"Paste ({len(self.clipboard_paths)} {self.clipboard_mode.lower()})"
            items.append((clip_lbl, self._paste_clipboard))
        if has_item and not entry["is_dir"]:
            items.append(("Edit / View Text", lambda: self._open_editor(entry["path"])))
        if has_item:
            items.append(("Rename", self._rename_current))
            items.append(("Properties / Size", self._show_info))
            items.append(("Delete" + target_label, self._delete_targets))

        items.append(("New Folder", self._create_folder))
        items.append(("New Text File", self._create_file))
        if n_marked:
            items.append(("Clear Marks", lambda: self.marked_paths.clear()))
        items.append(("Refresh Folder", lambda: self.refresh_dir(keep_selection=True)))
        items.append((f"Sort: {self.sort_by} (cycle)", self._cycle_sort))
        items.append((f"Hidden Files: {'ON' if self.show_hidden else 'OFF'}", self._toggle_hidden))
        items.append(("Jump to Storage Root", self._open_root_picker))

        self.menu_items = items
        self.menu_idx = 0
        self.mode = "MENU"

    def _clear_search(self):
        self.filter_query = ""
        self.search_active = False
        self.search_query = ""
        self.refresh_dir(keep_selection=False)
        self.status = "Cleared search."

    def _cycle_sort(self):
        order = ["NAME", "SIZE", "DATE"]
        self.sort_by = order[(order.index(self.sort_by) + 1) % len(order)]
        self.refresh_dir(keep_selection=True)
        self.status = f"Sorted by {self.sort_by}"

    def _toggle_hidden(self):
        self.show_hidden = not self.show_hidden
        self.refresh_dir(keep_selection=True)
        self.status = f"Hidden files: {'ON' if self.show_hidden else 'OFF'}"

    def _open_root_picker(self):
        self.root_idx = 0
        self.mode = "ROOT_PICK"

    # ------------------------------------------------------------------
    # Input Mapping & Dispatch
    # ------------------------------------------------------------------
    def map_event_to_action(self, event):
        pg = self.pg
        if event.type == pg.KEYDOWN:
            km = {
                pg.K_UP: "UP", pg.K_DOWN: "DOWN",
                pg.K_LEFT: "LEFT", pg.K_RIGHT: "RIGHT",
                pg.K_RETURN: "A", pg.K_z: "A",
                pg.K_ESCAPE: "B", pg.K_x: "B",
                pg.K_a: "X", pg.K_s: "Y",
                pg.K_q: "L1", pg.K_w: "R1",
                pg.K_1: "L2", pg.K_2: "R2",
                pg.K_SPACE: "START", pg.K_TAB: "SELECT",
            }
            return km.get(event.key)
        return None

    def dispatch_action(self, act):
        if not act:
            return
        if act in ("UP", "DOWN", "LEFT", "RIGHT"):
            self.held_dir = act
            self.hold_timer = 0.0
            self.repeat_timer = 0.0

        if self.mode == "MODAL":
            if act in ("A", "B", "START"):
                self.mode = self.modal_return_mode
            return

        if self.mode == "CONFIRM":
            if act == "A":
                fn = self.confirm_action
                self.confirm_action = None
                self.mode = "BROWSE"
                if fn:
                    fn()
            elif act == "B":
                self.confirm_action = None
                self.mode = "BROWSE"
            return

        if self.mode == "CONFIRM_EXIT":
            if act == "A":
                self.running = False
            elif act in ("B", "SELECT"):
                self.mode = "BROWSE"
            elif act == "Y":
                self.remap_idx = 0
                self.remap_new_map = {}
                with self._evdev_lock:
                    self._evdev_raw_queue.clear()
                self.mode = "REMAP"
            return

        if self.mode == "OSK":
            self._handle_osk_action(act)
            return

        if self.mode == "MENU":
            self._handle_menu_action(act)
            return

        if self.mode == "ROOT_PICK":
            self._handle_root_action(act)
            return

        if self.mode == "EDITOR":
            self._handle_editor_action(act)
            return

        self._handle_browse_action(act)

    def _handle_browse_action(self, act):
        if act in ("SELECT", "MENU"):
            self.mode = "CONFIRM_EXIT"
            return
        if self.busy and act == "B":
            self.search_cancel = True
            self.status = "Cancelling..."
            return
        if act == "UP" and self.entries:
            self.selected_idx = (self.selected_idx - 1) % len(self.entries)
            self._clamp_browse_scroll()
        elif act == "DOWN" and self.entries:
            self.selected_idx = (self.selected_idx + 1) % len(self.entries)
            self._clamp_browse_scroll()
        elif act == "LEFT" and self.entries:
            self.selected_idx = max(0, self.selected_idx - 10)
            self._clamp_browse_scroll()
        elif act == "RIGHT" and self.entries:
            self.selected_idx = min(len(self.entries) - 1, self.selected_idx + 10)
            self._clamp_browse_scroll()
        elif act == "L1":
            self._open_root_picker()
        elif act == "R1":
            self._open_filter_osk()
        elif act == "L2":
            self._toggle_hidden()
        elif act == "R2":
            self._cycle_sort()
        elif act == "X":
            entry = self._current_entry()
            if entry and not entry.get("is_parent"):
                p = entry["path"]
                if p in self.marked_paths:
                    self.marked_paths.remove(p)
                else:
                    self.marked_paths.add(p)
                if self.selected_idx < len(self.entries) - 1:
                    self.selected_idx += 1
                    self._clamp_browse_scroll()
        elif act == "Y":
            self._open_action_menu()
        elif act == "B":
            if self.search_active or self.filter_query:
                self._clear_search()
            else:
                parent = os.path.dirname(self.current_dir)
                if parent and parent != self.current_dir:
                    prev_name = os.path.basename(self.current_dir)
                    self.current_dir = parent
                    self.refresh_dir(select_name=prev_name)
        elif act in ("A", "START"):
            entry = self._current_entry()
            if not entry:
                return
            if entry["is_dir"]:
                prev_name = os.path.basename(self.current_dir) if entry.get("is_parent") else None
                self.filter_query = ""
                self.current_dir = os.path.abspath(entry["path"])
                self.refresh_dir(select_name=prev_name)
            else:
                if is_likely_text_file(entry["path"]):
                    self._open_editor(entry["path"])
                else:
                    self._show_info()

    def _handle_menu_action(self, act):
        if act == "B":
            self.mode = "BROWSE"
        elif act == "UP":
            self.menu_idx = (self.menu_idx - 1) % len(self.menu_items)
        elif act == "DOWN":
            self.menu_idx = (self.menu_idx + 1) % len(self.menu_items)
        elif act in ("A", "START"):
            _, fn = self.menu_items[self.menu_idx]
            self.mode = "BROWSE"
            fn()

    def _handle_root_action(self, act):
        if act == "B":
            self.mode = "BROWSE"
        elif act == "UP":
            self.root_idx = (self.root_idx - 1) % len(self.roots)
        elif act == "DOWN":
            self.root_idx = (self.root_idx + 1) % len(self.roots)
        elif act in ("A", "START"):
            _, path = self.roots[self.root_idx]
            self.filter_query = ""
            self.current_dir = path
            self.refresh_dir(keep_selection=False)
            self.mode = "BROWSE"

    def _handle_editor_action(self, act):
        n = len(self.editor_lines)
        if act == "UP" and n:
            self.editor_idx = (self.editor_idx - 1) % n
            self._clamp_editor_scroll()
        elif act == "DOWN" and n:
            self.editor_idx = (self.editor_idx + 1) % n
            self._clamp_editor_scroll()
        elif act == "LEFT":
            self.editor_idx = max(0, self.editor_idx - 10)
            self._clamp_editor_scroll()
        elif act == "RIGHT":
            self.editor_idx = min(n - 1, self.editor_idx + 10)
            self._clamp_editor_scroll()
        elif act == "A":
            cur_line = self.editor_lines[self.editor_idx]

            def on_edit(new_text):
                self.editor_lines[self.editor_idx] = new_text
                self.editor_dirty = True

            self.open_osk(f"Edit Line {self.editor_idx + 1}:", cur_line, on_edit, return_mode="EDITOR")
        elif act == "X":
            self.editor_lines.insert(self.editor_idx + 1, "")
            self.editor_idx += 1
            self.editor_dirty = True
            self._clamp_editor_scroll()
        elif act == "Y":
            if len(self.editor_lines) > 1:
                self.editor_lines.pop(self.editor_idx)
                self.editor_idx = min(self.editor_idx, len(self.editor_lines) - 1)
            else:
                self.editor_lines[0] = ""
            self.editor_dirty = True
            self._clamp_editor_scroll()
        elif act == "START":
            self._save_editor()
        elif act == "B":
            if self.editor_dirty:
                def discard():
                    self.editor_dirty = False
                    self.mode = "BROWSE"
                self.show_confirm(
                    "Unsaved Changes",
                    ["Discard changes and exit editor?", "", "[A] Discard   [B] Keep Editing"],
                    discard,
                )
            else:
                self.mode = "BROWSE"

    def _handle_osk_action(self, act):
        rows = self.OSK_ROWS_UPPER if self.osk_upper else self.OSK_ROWS_LOWER
        if act == "UP":
            self.osk_row = (self.osk_row - 1) % len(rows)
            self.osk_col = min(self.osk_col, len(rows[self.osk_row]) - 1)
        elif act == "DOWN":
            self.osk_row = (self.osk_row + 1) % len(rows)
            self.osk_col = min(self.osk_col, len(rows[self.osk_row]) - 1)
        elif act == "LEFT":
            self.osk_col = (self.osk_col - 1) % len(rows[self.osk_row])
        elif act == "RIGHT":
            self.osk_col = (self.osk_col + 1) % len(rows[self.osk_row])
        elif act == "L1":
            self.osk_text = self.osk_text[:-1]
        elif act == "R1":
            self.osk_text += " "
        elif act == "X":
            self.osk_upper = not self.osk_upper
        elif act == "B":
            self.mode = self.osk_return_mode
        elif act in ("A", "START"):
            key = "DONE" if act == "START" else rows[self.osk_row][self.osk_col]
            if key in ("SHIFT", "shift"):
                self.osk_upper = not self.osk_upper
            elif key == "SPACE":
                self.osk_text += " "
            elif key == "BKSP":
                self.osk_text = self.osk_text[:-1]
            elif key == "CLEAR":
                self.osk_text = ""
            elif key == "DONE":
                cb = self.osk_callback
                text = self.osk_text
                self.mode = self.osk_return_mode
                if cb:
                    cb(text)
            else:
                self.osk_text += key

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    def draw_text(self, text, font, color, x, y, max_w=None):
        if max_w:
            while len(text) > 3 and font.size(text)[0] > max_w:
                text = text[:-4] + "..."
        surf = font.render(text, True, color)
        self.screen.blit(surf, (x, y))
        return surf.get_width()

    def render(self):
        pg = self.pg
        self.screen.fill(self.C_BG)

        if self.mode == "REMAP":
            target_btn = self.REMAP_ACTIONS[self.remap_idx]
            self._render_box(
                "Remap Handheld Buttons",
                [
                    f"Step {self.remap_idx + 1}/{len(self.REMAP_ACTIONS)}:",
                    f"Press physical button for:  [ {target_btn} ]",
                    "",
                    "Mapping will save automatically when complete.",
                ],
                self.C_ACCENT2,
            )
            self._flip_screen()
            return

        if self.mode == "EDITOR":
            self._render_editor()
        else:
            self._render_browser()

        if self.mode == "MENU":
            self._render_menu()
        elif self.mode == "ROOT_PICK":
            self._render_root_picker()
        elif self.mode == "OSK":
            self._render_osk()
        elif self.mode == "CONFIRM":
            self._render_box(self.confirm_title, self.confirm_lines, self.C_ACCENT)
        elif self.mode == "CONFIRM_EXIT":
            self._render_box("Exit Filer?",
                             ["[A] Quit to muOS",
                              "[B] Cancel",
                              "[Y] Remap / Fix Buttons"],
                             self.C_ACCENT)
        elif self.mode == "MODAL":
            self._render_box(self.modal_title,
                             self.modal_lines + ["", "Press [A] or [B] to continue"],
                             self.C_ERR if self.modal_is_error else self.C_OK)

        self._flip_screen()

    def _render_browser(self):
        pg = self.pg
        # Header
        pg.draw.rect(self.screen, self.C_HEADER, (0, 0, self.W, 44))
        self.draw_text("[L1] Roots", self.font_sm, self.C_ACCENT, 12, 13)
        tw = self.font_lg.size("muOS Filer")[0]
        self.draw_text("muOS Filer", self.font_lg, self.C_TEXT, (self.W - tw) // 2, 11)
        self.draw_text(self.free_space_str, self.font_xs, self.C_OK, self.W - 135, 14)

        # Path / Filter bar
        pg.draw.rect(self.screen, self.C_PANEL, (8, 50, self.W - 16, 52), border_radius=6)
        if self.search_active:
            hdr_line = f"Search '{self.search_query}' in: {self.current_dir}"
            hdr_col = self.C_ACCENT
        elif self.filter_query:
            hdr_line = f"Search '{self.filter_query}' in: {self.current_dir}"
            hdr_col = self.C_ACCENT
        else:
            hdr_line = f"Path: {self.current_dir}"
            hdr_col = self.C_ACCENT2
        self.draw_text(hdr_line, self.font_sm, hdr_col, 16, 56, self.W - 32)

        clip_info = (f"Clipboard: {len(self.clipboard_paths)} ({self.clipboard_mode})"
                     if self.clipboard_paths else "Clipboard: empty")
        mark_info = f"Marked: {len(self.marked_paths)}"
        meta = f"{mark_info}   |   {clip_info}   |   Sort: {self.sort_by}   |   Hidden: {'ON' if self.show_hidden else 'OFF'}"
        self.draw_text(meta, self.font_xs, self.C_MUTED, 16, 80, self.W - 32)

        # File list
        list_y = 110
        row_h = 28
        visible_rows = 11
        pg.draw.rect(self.screen, self.C_PANEL,
                     (8, list_y, self.W - 16, visible_rows * row_h + 6), border_radius=6)

        if not self.entries:
            empty_msg = "(No matches)" if (self.search_active or self.filter_query) else "(Empty folder)"
            self.draw_text(empty_msg, self.font_md, self.C_MUTED, 24, list_y + 20)
        else:
            end_idx = min(len(self.entries), self.scroll_offset + visible_rows)
            for i in range(self.scroll_offset, end_idx):
                row_idx = i - self.scroll_offset
                ry = list_y + 3 + row_idx * row_h
                e = self.entries[i]
                is_marked = e["path"] in self.marked_paths
                is_sel = (i == self.selected_idx)

                if is_sel:
                    pg.draw.rect(self.screen, self.C_SEL,
                                 (12, ry, self.W - 24, row_h - 2), border_radius=4)
                    pg.draw.rect(self.screen, self.C_ACCENT,
                                 (12, ry, 4, row_h - 2), border_radius=2)

                prefix = "[*] " if is_marked else ""
                if e["is_dir"]:
                    label = f"{prefix}[DIR] {e['name']}"
                    tcol = self.C_ACCENT if is_marked else (self.C_ACCENT2 if not e.get("is_parent") else self.C_MUTED)
                    size_str = "<DIR>"
                else:
                    label = f"{prefix}{e['name']}"
                    tcol = self.C_ACCENT if is_marked else (self.C_TEXT if is_sel else (205, 212, 225))
                    size_str = format_size(e["size"])

                self.draw_text(label, self.font_md, tcol, 22, ry + 5, self.W - 125)
                sw = self.font_xs.size(size_str)[0]
                self.draw_text(size_str, self.font_xs, self.C_MUTED, self.W - 20 - sw, ry + 7)

        # Status / Progress bar
        stat_y = 428
        if self.busy:
            pg.draw.rect(self.screen, (40, 45, 58), (8, stat_y, self.W - 16, 20), border_radius=4)
            fill_w = int((self.W - 16) * self.op_progress)
            pg.draw.rect(self.screen, self.C_OK, (8, stat_y, fill_w, 20), border_radius=4)
            self.draw_text(self.op_label, self.font_xs, self.C_TEXT, 16, stat_y + 3, self.W - 32)
        else:
            self.draw_text(self.status, self.font_xs, self.C_ACCENT, 12, stat_y + 3, self.W - 24)

        # Footer legend
        pg.draw.rect(self.screen, self.C_HEADER, (0, self.H - 26, self.W, 26))
        legend = "[A] Open  [B] Up/Clr  [X] Mark  [Y] Menu  [R1] Search  [R2] Sort  [SELECT] Exit"
        self.draw_text(legend, self.font_xs, self.C_MUTED, 10, self.H - 20)

    def _render_editor(self):
        pg = self.pg
        pg.draw.rect(self.screen, self.C_HEADER, (0, 0, self.W, 44))
        fname = os.path.basename(self.editor_path) + (" *" if self.editor_dirty else "")
        self.draw_text(f"Edit: {fname}", self.font_md, self.C_ACCENT, 14, 13, self.W - 140)
        self.draw_text(f"Lines: {len(self.editor_lines)}", self.font_xs, self.C_MUTED, self.W - 105, 14)

        list_y = 52
        row_h = 28
        visible = 13
        pg.draw.rect(self.screen, self.C_PANEL,
                     (8, list_y, self.W - 16, visible * row_h + 6), border_radius=6)

        end = min(len(self.editor_lines), self.editor_scroll + visible)
        for i in range(self.editor_scroll, end):
            ry = list_y + 3 + (i - self.editor_scroll) * row_h
            if i == self.editor_idx:
                pg.draw.rect(self.screen, self.C_SEL,
                             (12, ry, self.W - 24, row_h - 2), border_radius=4)
                pg.draw.rect(self.screen, self.C_ACCENT,
                             (12, ry, 4, row_h - 2), border_radius=2)
            lnum = f"{i + 1:>4}"
            self.draw_text(lnum, self.font_xs, self.C_MUTED, 18, ry + 7)
            self.draw_text(self.editor_lines[i], self.font_sm, self.C_TEXT, 60, ry + 6, self.W - 84)

        pg.draw.rect(self.screen, self.C_HEADER, (0, self.H - 26, self.W, 26))
        legend = "[A] Edit Line  [X] Insert Line  [Y] Delete Line  [START] Save  [B] Back"
        self.draw_text(legend, self.font_xs, self.C_MUTED, 12, self.H - 20)

    def _render_menu(self):
        pg = self.pg
        overlay = pg.Surface((self.W, self.H), pg.SRCALPHA)
        overlay.fill((0, 0, 0, 200))
        self.screen.blit(overlay, (0, 0))

        row_h = 28
        bw = 420
        bh = 56 + len(self.menu_items) * row_h + 24
        bh = min(bh, self.H - 40)
        bx, by = (self.W - bw) // 2, (self.H - bh) // 2

        pg.draw.rect(self.screen, self.C_PANEL, (bx, by, bw, bh), border_radius=10)
        pg.draw.rect(self.screen, self.C_ACCENT, (bx, by, bw, bh), 2, border_radius=10)
        self.draw_text("Actions Menu", self.font_lg, self.C_ACCENT, bx + 18, by + 12)

        ly = by + 48
        for i, (label, _) in enumerate(self.menu_items):
            ry = ly + i * row_h
            if ry + row_h > by + bh - 24:
                break
            if i == self.menu_idx:
                pg.draw.rect(self.screen, self.C_SEL, (bx + 12, ry, bw - 24, row_h - 2), border_radius=4)
                col = self.C_TEXT
            else:
                col = (205, 212, 225)
            self.draw_text(label, self.font_md, col, bx + 22, ry + 5, bw - 44)

        self.draw_text("[A] Run   [B] Cancel", self.font_xs, self.C_MUTED, bx + 18, by + bh - 22)

    def _render_root_picker(self):
        pg = self.pg
        overlay = pg.Surface((self.W, self.H), pg.SRCALPHA)
        overlay.fill((0, 0, 0, 200))
        self.screen.blit(overlay, (0, 0))

        row_h = 34
        bw = 440
        bh = 60 + len(self.roots) * row_h + 28
        bx, by = (self.W - bw) // 2, (self.H - bh) // 2
        pg.draw.rect(self.screen, self.C_PANEL, (bx, by, bw, bh), border_radius=10)
        pg.draw.rect(self.screen, self.C_ACCENT2, (bx, by, bw, bh), 2, border_radius=10)
        self.draw_text("Jump to Storage Root", self.font_lg, self.C_ACCENT2, bx + 18, by + 14)

        ly = by + 54
        for i, (label, path) in enumerate(self.roots):
            ry = ly + i * row_h
            if i == self.root_idx:
                pg.draw.rect(self.screen, self.C_SEL, (bx + 12, ry, bw - 24, row_h - 4), border_radius=4)
            self.draw_text(f"{label}  ({path})", self.font_md, self.C_TEXT, bx + 22, ry + 6, bw - 44)

        self.draw_text("[A] Open   [B] Cancel", self.font_xs, self.C_MUTED, bx + 18, by + bh - 24)

    def _render_osk(self):
        pg = self.pg
        overlay = pg.Surface((self.W, self.H), pg.SRCALPHA)
        overlay.fill((0, 0, 0, 215))
        self.screen.blit(overlay, (0, 0))

        bx, by, bw, bh = 24, 42, self.W - 48, self.H - 84
        pg.draw.rect(self.screen, self.C_PANEL, (bx, by, bw, bh), border_radius=10)
        pg.draw.rect(self.screen, self.C_ACCENT, (bx, by, bw, bh), 2, border_radius=10)

        self.draw_text(self.osk_title, self.font_md, self.C_ACCENT, bx + 18, by + 12)
        pg.draw.rect(self.screen, self.C_BG, (bx + 18, by + 40, bw - 36, 36), border_radius=6)
        disp = self.osk_text
        while len(disp) > 10 and self.font_lg.size(disp + "_")[0] > bw - 52:
            disp = disp[1:]
        self.draw_text(disp + "_", self.font_lg, self.C_TEXT, bx + 26, by + 47)

        rows = self.OSK_ROWS_UPPER if self.osk_upper else self.OSK_ROWS_LOWER
        ky = by + 90
        for r_idx, row in enumerate(rows):
            cols = len(row)
            key_w = (bw - 36) // cols
            for c_idx, ch in enumerate(row):
                kx = bx + 18 + c_idx * key_w
                sel = (r_idx == self.osk_row and c_idx == self.osk_col)
                bg = self.C_ACCENT if sel else self.C_HEADER
                fg = (15, 18, 24) if sel else self.C_TEXT
                pg.draw.rect(self.screen, bg, (kx + 2, ky, key_w - 4, 42), border_radius=5)
                tw = self.font_sm.size(ch)[0]
                self.draw_text(ch, self.font_sm, fg, kx + (key_w - tw) // 2, ky + 13)
            ky += 48

        self.draw_text("[A] Type  [X] Shift  [L1] Bksp  [R1] Space  [START] OK  [B] Cancel",
                       self.font_xs, self.C_MUTED, bx + 18, by + bh - 24)

    def _render_box(self, title, lines, border_color):
        pg = self.pg
        overlay = pg.Surface((self.W, self.H), pg.SRCALPHA)
        overlay.fill((0, 0, 0, 200))
        self.screen.blit(overlay, (0, 0))

        bw, bh = 520, 60 + len(lines) * 24 + 20
        bx, by = (self.W - bw) // 2, (self.H - bh) // 2
        pg.draw.rect(self.screen, self.C_PANEL, (bx, by, bw, bh), border_radius=10)
        pg.draw.rect(self.screen, border_color, (bx, by, bw, bh), 2, border_radius=10)

        self.draw_text(title, self.font_lg, border_color, bx + 20, by + 14)
        for idx, line in enumerate(lines):
            self.draw_text(line, self.font_sm, self.C_TEXT, bx + 20, by + 50 + idx * 24)

    # ------------------------------------------------------------------
    # Main Loop
    # ------------------------------------------------------------------
    def run(self):
        pg = self.pg
        self.running = True
        last_time = time.monotonic()
        while self.running:
            now = time.monotonic()
            dt = now - last_time
            if dt < 1.0 / 30.0:
                time.sleep((1.0 / 30.0) - dt)
                now = time.monotonic()
                dt = now - last_time
            last_time = now

            if not self.use_fbdev:
                for event in pg.event.get():
                    if event.type == pg.QUIT:
                        self.running = False
                    elif event.type == pg.KEYUP:
                        self.held_dir = None
                    else:
                        act = self.map_event_to_action(event)
                        if act:
                            self.dispatch_action(act)

            if self.mode == "REMAP":
                with self._evdev_lock:
                    raw_codes = list(self._evdev_raw_queue)
                    self._evdev_raw_queue.clear()
                    self._evdev_queue.clear()
                if raw_codes:
                    code = raw_codes[0]
                    target_act = self.REMAP_ACTIONS[self.remap_idx]
                    self.remap_new_map[code] = target_act
                    self.remap_idx += 1
                    if self.remap_idx >= len(self.REMAP_ACTIONS):
                        self.evdev_keymap.update(self.remap_new_map)
                        self.cfg["evdev_keymap"] = {
                            str(k): v for k, v in self.evdev_keymap.items()
                        }
                        save_user_config(self.cfg)
                        self.mode = "BROWSE"
            else:
                with self._evdev_lock:
                    queued = list(self._evdev_queue)
                    self._evdev_queue.clear()
                    self._evdev_raw_queue.clear()
                for act in queued:
                    if act == "RELEASE_DIR":
                        self.held_dir = None
                    else:
                        self.dispatch_action(act)

            if self.held_dir and self.mode != "REMAP":
                self.hold_timer += dt
                if self.hold_timer > 0.35:
                    self.repeat_timer += dt
                    if self.repeat_timer >= 0.07:
                        self.repeat_timer = 0.0
                        self.dispatch_action(self.held_dir)

            self.render()

        if self.fb_fd is not None:
            try:
                os.close(self.fb_fd)
            except OSError:
                pass
        try:
            pg.quit()
        except Exception:
            pass


if __name__ == "__main__":
    FilerUI().run()