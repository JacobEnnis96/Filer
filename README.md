# Filer

A full-featured, controller-first file manager for **muOS** on Anbernic XX handheld devices (RG35XX, RG40XX, and similar). Built with Python and pygame, it renders directly to the device framebuffer (`/dev/fb0`) for fast, low-latency navigation without a desktop environment. **Download Link**: https://github.com/JacobEnnis96/Filer/releases/download/v0.5/Filer.muxapp

## Features

- **Browse & navigate** — folder listing with dirs-first sorting, parent (`..`) entry, and quick 10-row jumps
- **Search Current Folder** — live, multi-word filtering of the current directory (all words must match, any order)
- **Search Subfolders** — recursive search across the whole directory tree (up to 500 results), with live progress bar and cancel support
- **Mark multiple items** — tag files/folders and act on all of them at once
- **Clipboard operations** — copy or cut/move, then paste
- **Rename, delete, new folder, new text file** — with confirmation prompts for destructive actions
- **Properties / Size** — file details and folder size calculation
- **Built-in text editor** — view and edit text files with an on-screen keyboard, line insert/delete, and save
- **Storage root picker** — jump between SD1 (MMC), SD2 (SDCARD), USB, and ROOT
- **Sorting** — cycle NAME / SIZE / DATE; **hidden files** toggle
- **Button remapping** — remap all handheld buttons from the exit screen if the defaults don't match your device
- **Persistent settings** — last folder, sort order, hidden-file state, and button mapping are saved automatically

## Installation (.muxapp)

Filer is distributed as a `.muxapp` package, installed through muOS's built-in Archive Manager:

1. **Download** `Filer.muxapp` from the release page or the link at the top of this Readme.
2. **Copy it to your SD card** into the `ARCHIVE` folder:
   - SD1: `/mnt/mmc/ARCHIVE`
   - SD2: `/mnt/sdcard/ARCHIVE`
3. On the device, open **Applications → Archive Manager**.
4. Select `Filer.muxapp` in the list and press **A** to install. muOS extracts the app to its tools/apps location automatically.
5. Launch **Filer** from the muOS Applications list.

### Updating

Download the new `Filer.muxapp`, copy it into the same `ARCHIVE` folder (replacing the old file), and install it again through Archive Manager.

> **Note:** your settings live in `filer_cache/filer_config.json` inside the installed app folder. Back this file up before reinstalling if the package manager wipes the app directory on update.

## Controls

### Browser

| Button | Action |
|---|---|
| Up / Down | Move selection |
| Left / Right | Jump 10 items |
| A / START | Open folder or file (text files open in the editor) |
| B | Go up one folder / clear search |
| X | Mark / unmark item (advances selection) |
| Y | Actions menu |
| L1 | Jump to storage root |
| R1 | Search current folder |
| L2 | Toggle hidden files |
| R2 | Cycle sort (NAME / SIZE / DATE) |
| SELECT / MENU | Exit screen |

### Actions Menu (Y)

Search Current Folder, Search Subfolders..., Clear Search, Copy, Cut / Move, Paste, Edit / View Text, Rename, Properties / Size, Delete, New Folder, New Text File, Clear Marks, Refresh Folder, Sort cycle, Hidden Files toggle, Jump to Storage Root.

### Text Editor

| Button | Action |
|---|---|
| A | Edit current line (on-screen keyboard) |
| X | Insert line after current |
| Y | Delete current line |
| START | Save |
| B | Back (confirms if unsaved changes) |

### On-Screen Keyboard

| Button | Action |
|---|---|
| D-pad | Move key cursor |
| A | Type key |
| X | Toggle shift (upper/lower case) |
| L1 | Backspace |
| R1 | Space |
| START | Done |
| B | Cancel |

### Exit Screen (SELECT / MENU)

- **A** — quit to muOS
- **B** — cancel
- **Y** — start button remapping wizard

## Requirements

- Python 3.x on the device (muOS ships with one).
- **pygame** — a bundled copy is included in `libs/` and is loaded automatically if pygame is not available system-wide. On ARM64 devices the bundled `.so` files target `aarch64-linux-gnu`.

## Running on a PC (testing)

Filer also runs in a regular desktop window when no `/dev/fb0` is present or a display server is available:

```bash
python filer.py
```

Keyboard equivalents:

| Key | Button |
|---|---|
| Arrow keys | D-pad |
| Enter / Z | A |
| Esc / X | B |
| A | X |
| S | Y |
| Q / W | L1 / R1 |
| 1 / 2 | L2 / R2 |
| Space | START |
| Tab | SELECT |

## Configuration

Settings are stored in `filer_cache/filer_config.json` (created automatically next to the script):

| Key | Description |
|---|---|
| `last_dir` | Folder restored on startup |
| `show_hidden` | Show dot-files |
| `sort_by` | `NAME`, `SIZE`, or `DATE` |
| `evdev_keymap` | Custom button mapping (evdev code → action) |

Delete the file to reset all settings.

## How It Works

- On muOS (no display server, `/dev/fb0` present) the UI renders into a 32-bit surface and writes raw frames straight to the framebuffer via `os.write`, double-buffered where supported.
- Controller input is read two ways: pygame joystick API in desktop mode, and raw `evdev` event parsing (`/dev/input/event*`) on the device — including analog stick directions and key-repeat.
- Search queries are case-insensitive; every whitespace-separated word must appear in the entry name, in any order.

## License

Provided as-is for personal use. Bundled pygame is distributed under its own LGPL license (see `libs/pygame/docs/generated/LGPL.txt`).
