#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
# Raspberry Pi OS apt packages: no desktop/NumPy/Qt on the collector.
sudo apt-get update
sudo apt-get install -y python3 python3-smbus2 python3-libgpiod i2c-tools openssh-server tmux
sudo raspi-config nonint do_i2c 0
sudo systemctl enable --now ssh
if ! id -nG "$USER" | tr ' ' '\n' | grep -qx i2c; then
    sudo usermod -aG i2c "$USER"
fi
if ! id -nG "$USER" | tr ' ' '\n' | grep -qx gpio; then
    sudo usermod -aG gpio "$USER"
fi
printf '\nInstalled. Log out/in if added to i2c group. Reboot if /dev/i2c-1 is absent.\nDemo: bash run_pi.sh --source demo\nADS1015 check: bash run_pi.sh --source ads1015 --check\n'
