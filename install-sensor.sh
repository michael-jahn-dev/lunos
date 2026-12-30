#!/usr/bin/env bash
# Sets up a Raspberry Pi with a TSL2591 as the light sensor for Lunos (sensor_server.py).
# Run it on the Pi. The daemon itself is installed with install.sh, on the machine that
# controls the monitor.
set -e

PROJECT_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
SERVICE_DIR="$HOME/.config/systemd/user"
SERVICE_FILE="$SERVICE_DIR/lunos-sensor.service"
PORT=8080

case "${1:-}" in
    "") ;;
    -h|--help) echo "Usage: $0   (on the Raspberry Pi; uses sudo)"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
esac

if [ ! -e /dev/i2c-1 ]; then
    if ! command -v raspi-config >/dev/null 2>&1; then
        echo "/dev/i2c-1 does not exist and raspi-config is not available to enable I2C." >&2
        exit 1
    fi
    echo "Enabling I2C (sudo)..."
    sudo raspi-config nonint do_i2c 0
fi

NEEDS_REBOOT=0
[ -e /dev/i2c-1 ] || NEEDS_REBOOT=1

LUNOS_USER="$(id -un)"
# `id -nG` without a name lists the groups of this session, which is what the service gets
if ! id -nG | tr ' ' '\n' | grep -qx i2c; then
    sudo usermod -aG i2c "$LUNOS_USER"
    NEEDS_REBOOT=1
fi
# Lets the user service start at boot and keep running without anyone logged in
sudo loginctl enable-linger "$LUNOS_USER"

mkdir -p "$SERVICE_DIR"
cat > "$SERVICE_FILE" << UNIT
[Unit]
Description=Lunos - Light Sensor (TSL2591)

[Service]
ExecStart=/usr/bin/python3 $PROJECT_DIR/sensor_server.py --port $PORT
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable lunos-sensor.service
systemctl --user restart lunos-sensor.service

echo ""
echo "The sensor service is installed. Set this as sensor_url in Lunos:"
echo "  http://$(hostname).local:$PORT/events"
echo "Watch its log with:"
# Not `journalctl --user`: Raspberry Pi OS found no journal files for it (seen on a Zero 2 W)
echo "  sudo journalctl _SYSTEMD_USER_UNIT=lunos-sensor.service -f"

if [ "$NEEDS_REBOOT" = "1" ]; then
    echo ""
    echo "Access to the sensor only works after a restart:"
    echo "  sudo reboot"
fi
