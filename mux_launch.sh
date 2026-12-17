#!/bin/sh
# HELP: Filer File Manager
# ICON: retroarch

APP_DIR="$(dirname "$(readlink -f "$0")")"
LOG_FILE="$APP_DIR/crash.log"
exec > "$LOG_FILE" 2>&1

echo "=== Filer Launch: $(date) ==="

RUNTIME_NAME="pyxel_2.2.8_python_3.11.squashfs"
BUNDLED_SQUASHFS="$APP_DIR/$RUNTIME_NAME"
RUNTIME_MNT="/tmp/filer_py_runtime"
CLEANUP_MOUNT=0

# Locate PortMaster directory
PM_DIR=""
for candidate in "/mnt/sdcard/MUOS/PortMaster" "/mnt/mmc/MUOS/PortMaster"; do
    if [ -d "$candidate" ]; then
        PM_DIR="$candidate"
        break
    fi
done

PY_SQUASHFS=""
# 1. Check if PortMaster already has the runtime installed
for candidate in \
    "/mnt/sdcard/MUOS/PortMaster/libs/$RUNTIME_NAME" \
    "/mnt/mmc/MUOS/PortMaster/libs/$RUNTIME_NAME" \
    "/mnt/sdcard/MUOS/PortMaster/libs/python_3.11.squashfs" \
    "/mnt/mmc/MUOS/PortMaster/libs/python_3.11.squashfs"; do
    if [ -f "$candidate" ]; then
        PY_SQUASHFS="$candidate"
        break
    fi
done

if [ -n "$PY_SQUASHFS" ]; then
    echo "Found existing runtime: $PY_SQUASHFS"
    if [ -f "$BUNDLED_SQUASHFS" ]; then
        echo "Removing duplicate bundled runtime: $BUNDLED_SQUASHFS"
        rm -f "$BUNDLED_SQUASHFS"
    fi
elif [ -f "$BUNDLED_SQUASHFS" ]; then
    if [ -n "$PM_DIR" ]; then
        LIBS_FOLDER="$PM_DIR/libs"
        mkdir -p "$LIBS_FOLDER"
        DEST="$LIBS_FOLDER/$RUNTIME_NAME"
        echo "Moving bundled runtime to $DEST..."
        mv "$BUNDLED_SQUASHFS" "$DEST" && PY_SQUASHFS="$DEST"
    else
        echo "PortMaster not found; using bundled runtime directly."
        PY_SQUASHFS="$BUNDLED_SQUASHFS"
    fi
fi

if [ -z "$PY_SQUASHFS" ]; then
    echo "ERROR: $RUNTIME_NAME not found in PortMaster/libs or $APP_DIR."
    exit 1
fi

if ! mountpoint -q "$RUNTIME_MNT" 2>/dev/null; then
    mkdir -p "$RUNTIME_MNT"
    mount -t squashfs -o loop,ro "$PY_SQUASHFS" "$RUNTIME_MNT" || exit 1
    CLEANUP_MOUNT=1
fi

export PYTHONHOME="$RUNTIME_MNT"
export PATH="$RUNTIME_MNT/bin:$PATH"
export LD_LIBRARY_PATH="/usr/lib:$RUNTIME_MNT/lib:$LD_LIBRARY_PATH"
export PYTHONPATH="$APP_DIR/libs:$RUNTIME_MNT/lib/python3.11:$RUNTIME_MNT/lib/python3.11/site-packages"

cd "$APP_DIR" || exit 1

# Pause muOS frontend so it does not overwrite /dev/fb0 or capture D-pad/button inputs
killall -STOP muxlaunch 2>/dev/null
"$RUNTIME_MNT/bin/python3" -u "$APP_DIR/filer.py"
EXIT_CODE=$?
killall -CONT muxlaunch 2>/dev/null

echo "Exit code: $EXIT_CODE"

if [ "$CLEANUP_MOUNT" -eq 1 ]; then
    umount "$RUNTIME_MNT" 2>/dev/null
    rmdir "$RUNTIME_MNT" 2>/dev/null
fi

exit $EXIT_CODE