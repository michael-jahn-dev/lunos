#!/usr/bin/env bash
# Builds the portable Windows package dist/Lunos-Windows.zip. Runs on Linux: the package holds
# only prebuilt Windows wheels from PyPI. Python itself is fetched by Lunos.cmd on first start.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
DIST_DIR="$PROJECT_DIR/dist"
APP_DIR="$DIST_DIR/Lunos"
LIB_DIR="$APP_DIR/lib"

rm -rf "$APP_DIR" "$DIST_DIR/Lunos-Windows.zip"
mkdir -p "$LIB_DIR"

# Only abi3 and pure-Python wheels, so lib/ works with any Python >= 3.10.
python3 -m pip install -q --target "$LIB_DIR" --no-compile --only-binary=:all: \
    --platform win_amd64 --platform any --python-version 3.10 --implementation cp --abi abi3 --abi none \
    -r "$PROJECT_DIR/requirements.txt" PySide6_Essentials

# PySide6 is ~250 MB, most of it QML and developer tools. Keep what a widgets app loads.
python3 - "$LIB_DIR" << 'PY'
import shutil, sys
from pathlib import Path

lib = Path(sys.argv[1])
qt = lib / "PySide6"
keep = {"__init__.py", "_config.py", "_git_pyside_version.py", "pyside6.abi3.dll"}
keep |= {f"Qt6{module}.dll" for module in ("Core", "Gui", "Widgets", "Network")}
keep |= {f"Qt{module}.pyd" for module in ("Core", "Gui", "Widgets", "Network")}
for entry in qt.iterdir():
    if entry.name in keep or entry.name.startswith(("msvcp", "vcruntime", "concrt")):
        continue
    if entry.name == "plugins":
        for plugin in list(entry.rglob("*.dll")):
            if plugin.name not in ("qwindows.dll", "qmodernwindowsstyle.dll"):
                plugin.unlink()
        for folder in list(entry.iterdir()):
            if not any(folder.iterdir()):
                folder.rmdir()
        continue
    shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
shutil.rmtree(lib / "bin", ignore_errors=True)
PY

cp "$PROJECT_DIR"/{main,tray,windows_monitor,lunos_windows}.py "$PROJECT_DIR/LICENSE" \
    "$PROJECT_DIR/windows/Lunos.cmd" "$PROJECT_DIR/windows/README.txt" "$APP_DIR/"

(cd "$DIST_DIR" && python3 -m zipfile -c Lunos-Windows.zip Lunos)
echo "Built $DIST_DIR/Lunos-Windows.zip"
