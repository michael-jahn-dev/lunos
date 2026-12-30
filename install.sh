#!/usr/bin/env bash
set -e

# Determines the directory this script itself lives in - regardless of where it's invoked from
PROJECT_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
VENV_DIR="$PROJECT_DIR/venv"
SERVICE_DIR="$HOME/.config/systemd/user"
SERVICE_FILE="$SERVICE_DIR/lunos.service"
TRAY_SERVICE_FILE="$SERVICE_DIR/lunos-tray.service"
DESKTOP_DIR="$HOME/.local/share/applications"
DESKTOP_FILE="$DESKTOP_DIR/dev.michaeljahn.Lunos.desktop"

# The tray app is optional and runs on the *system* interpreter with the distro's
# PySide6, so the daemon's venv never has to carry a ~150 MB Qt dependency.
WITH_TRAY=0
# For a machine nobody logs in to, e.g. a Raspberry Pi behind the monitor
HEADLESS=0
for arg in "$@"; do
    case "$arg" in
        --with-tray) WITH_TRAY=1 ;;
        --headless) HEADLESS=1 ;;
        -h|--help)
            echo "Usage: $0 [--with-tray | --headless]"
            echo "  --with-tray   also install the system tray app (needs python3-pyside6)"
            echo "  --headless    set up a machine without a desktop, e.g. a Raspberry Pi: monitor access"
            echo "                over ddcutil and start at boot (uses sudo)"
            exit 0
            ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

if [ "$WITH_TRAY" = "1" ] && [ "$HEADLESS" = "1" ]; then
    echo "--with-tray and --headless cannot be combined" >&2
    exit 2
fi

echo "Project directory: $PROJECT_DIR"

NEEDS_REBOOT=0
if [ "$HEADLESS" = "1" ]; then
    if ! command -v ddcutil >/dev/null 2>&1; then
        echo "" >&2
        echo "Without a desktop Lunos needs ddcutil to reach the monitor. Install it with:" >&2
        echo "  sudo apt install ddcutil" >&2
        exit 1
    fi

    echo "Setting up monitor access and start at boot (sudo)..."
    # ddcutil's own udev rule only grants access to whoever sits in front of the machine,
    # never to a service. The i2c group is what works without a login session.
    echo "i2c-dev" | sudo tee /etc/modules-load.d/lunos-i2c.conf >/dev/null
    sudo modprobe i2c-dev
    if ! getent group i2c >/dev/null; then
        echo "The group i2c does not exist. Install i2c-tools, which creates it, and try again." >&2
        exit 1
    fi
    LUNOS_USER="$(id -un)"
    # `id -nG` without a name lists the groups of this session, which is what the service gets
    if ! id -nG | tr ' ' '\n' | grep -qx i2c; then
        sudo usermod -aG i2c "$LUNOS_USER"
        NEEDS_REBOOT=1
    fi
    # Lets the user service start at boot and keep running without anyone logged in
    sudo loginctl enable-linger "$LUNOS_USER"
fi

# A venv is tied to the Python minor version it was created with. After a distro
# upgrade (e.g. Fedora 45: 3.14 -> 3.15) the old venv still exists but its packages
# live under the old lib/pythonX.Y/, so the daemon dies with ModuleNotFoundError.
# Detect that and rebuild instead of silently reusing a broken venv.
SYS_PY_VER="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if [ -d "$VENV_DIR" ]; then
    VENV_PY_VER="$("$VENV_DIR/bin/python3" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
    if [ "$VENV_PY_VER" != "$SYS_PY_VER" ] \
        || ! "$VENV_DIR/bin/python3" -c "import requests, sseclient" >/dev/null 2>&1; then
        echo "Existing venv is stale (venv: ${VENV_PY_VER:-broken}, system: $SYS_PY_VER) - recreating..."
        # Stop the service first so its Restart=always loop doesn't crash against a half-built venv
        systemctl --user stop lunos.service 2>/dev/null || true
        rm -rf "$VENV_DIR"
    fi
fi

# Create venv and install dependencies
if [ ! -d "$VENV_DIR" ]; then
    echo "Creating virtual environment..."
    python3 -m venv "$VENV_DIR"
fi

echo "Installing dependencies..."
"$VENV_DIR/bin/pip" install -q --upgrade pip
"$VENV_DIR/bin/pip" install -q -r "$PROJECT_DIR/requirements.txt"

# Create systemd service
mkdir -p "$SERVICE_DIR"

cat > "$SERVICE_FILE" << EOF
[Unit]
Description=Lunos - Ambient Light Brightness Daemon
# plasma-powerdevil.service: start after PowerDevil where it exists (KDE), so the
# preferred backend is more likely to be up already; ignored on other desktops.
After=network-online.target plasma-powerdevil.service
Wants=network-online.target

[Service]
ExecStart=$VENV_DIR/bin/python3 $PROJECT_DIR/main.py
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF

if [ "$WITH_TRAY" = "1" ]; then
    # Checked against the system interpreter, which is what the unit below runs.
    # Deliberately not auto-pip-installed: PySide6 is a large wheel and the distro
    # package is the supported path on Fedora.
    if ! /usr/bin/python3 -c "import PySide6" >/dev/null 2>&1; then
        echo "" >&2
        echo "The tray app needs PySide6 on the system interpreter. Install it with:" >&2
        echo "  sudo dnf install python3-pyside6" >&2
        echo "(non-Fedora: create a separate venv and 'pip install PySide6')" >&2
        exit 1
    fi

    mkdir -p "$DESKTOP_DIR"

    # graphical-session.target is the standard hook for session-scoped user services
    # on both Plasma 6 and GNOME. Deliberately NOT Requires=lunos.service: telling the
    # user the daemon is down is one of the tray's jobs, so it must start without it.
    cat > "$TRAY_SERVICE_FILE" << EOF
[Unit]
Description=Lunos - System Tray App
PartOf=graphical-session.target
After=graphical-session.target

[Service]
ExecStart=/usr/bin/python3 $PROJECT_DIR/tray.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
EOF

    # Required, not cosmetic: this is what QApplication.setDesktopFileName() refers to,
    # and what gives the settings window its icon and identity on Wayland.
    cat > "$DESKTOP_FILE" << EOF
[Desktop Entry]
Type=Application
Name=Lunos
GenericName=Ambient Brightness
Comment=Match monitor brightness to ambient light
Exec=/usr/bin/python3 $PROJECT_DIR/tray.py
Icon=$PROJECT_DIR/assets/lunos.svg
Terminal=false
Categories=Settings;HardwareSettings;
StartupNotify=false
SingleMainWindow=true
EOF
fi

systemctl --user daemon-reload
systemctl --user enable lunos.service
# restart (not just start) so a re-run picks up changes to main.py in an already-running service
systemctl --user restart lunos.service

if [ "$WITH_TRAY" = "1" ]; then
    systemctl --user enable lunos-tray.service
    systemctl --user restart lunos-tray.service
fi

echo ""
echo "Lunos is running. Check status with:"
echo "  systemctl --user status lunos.service"
echo "Watch logs live with:"
if [ "$HEADLESS" = "1" ]; then
    # Raspberry Pi OS found no journal files for `journalctl --user` (seen on a Zero 2 W)
    echo "  sudo journalctl _SYSTEMD_USER_UNIT=lunos.service -f"
else
    echo "  journalctl --user -u lunos.service -f"
fi

if [ "$WITH_TRAY" = "1" ]; then
    echo ""
    echo "Tray app installed. Check it with:"
    echo "  systemctl --user status lunos-tray.service"
    echo "On GNOME the icon also needs: sudo dnf install gnome-shell-extension-appindicator"
fi

if [ "$NEEDS_REBOOT" = "1" ]; then
    echo ""
    echo "Lunos has no access to the monitor yet: the new i2c group only applies after a restart."
    echo "  sudo reboot"
fi
