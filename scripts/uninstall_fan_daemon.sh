#!/usr/bin/env bash
# Remove the hp14s-fan daemon, CLI, config and module autoload entry.
set -euo pipefail

KVER="$(uname -r)"

[ "$(id -u)" -eq 0 ] || { echo "must run as root (sudo)" >&2; exit 1; }

systemctl disable --now hp14s-fan.service 2>/dev/null || true
rm -f /etc/systemd/system/hp14s-fan.service
rm -f /usr/local/libexec/hp14s-fan-daemon.py
rm -f /usr/local/bin/hp14s-fan
rm -f /etc/hp14s-fan.conf
rm -f /etc/modules-load.d/hp14s-diag.conf

# The module may still be held open by a terminal; unloading is best effort.
rmmod hp14s_diag 2>/dev/null || true
rm -f "/lib/modules/$KVER/updates/hp14s_diag.ko"
depmod -a "$KVER" 2>/dev/null || true

systemctl daemon-reload
echo "hp14s-fan removed. Logs in the project are kept."
