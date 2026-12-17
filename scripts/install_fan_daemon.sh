#!/usr/bin/env bash
# Install the signed hp14s_diag module and the hp14s-fan boost daemon.
set -euo pipefail

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KVER="$(uname -r)"
MOD_SRC="$PROJECT/tools/diag/hp14s_diag.ko"
MOD_DST="/lib/modules/$KVER/updates/hp14s_diag.ko"

[ "$(id -u)" -eq 0 ] || { echo "must run as root (sudo)" >&2; exit 1; }
[ -f "$MOD_SRC" ] || { echo "missing $MOD_SRC" >&2; exit 1; }

echo "Installing signed EC diagnostic module for kernel $KVER"
install -Dm644 "$MOD_SRC" "$MOD_DST"
depmod -a "$KVER"
printf 'hp14s_diag\n' > /etc/modules-load.d/hp14s-diag.conf

if ! lsmod | grep -q '^hp14s_diag '; then
    echo "Loading hp14s_diag"
    modprobe hp14s_diag || true
fi

if [ ! -e /dev/hp14s_ec ]; then
    echo "ERROR: /dev/hp14s_ec did not appear." >&2
    echo "Secure Boot / MOK check:" >&2
    echo "  mokutil --test-key '$PROJECT/mok/MOK.der'" >&2
    echo "Kernel log:" >&2
    dmesg | tail -20 >&2 || true
    exit 1
fi

echo "Installing daemon, CLI, config and systemd unit"
install -Dm755 "$PROJECT/daemon/hp14s-fan-daemon.py" /usr/local/libexec/hp14s-fan-daemon.py
install -Dm755 "$PROJECT/daemon/hp14s-fan" /usr/local/bin/hp14s-fan
if [ ! -e /etc/hp14s-fan.conf ]; then
    install -Dm644 "$PROJECT/config/hp14s-fan.conf" /etc/hp14s-fan.conf
else
    echo "Keeping existing /etc/hp14s-fan.conf"
    if ! grep -q '^MAX_TEMP=' /etc/hp14s-fan.conf; then
        printf '\n# max mode fake temperature (90 = ~4200 RPM ceiling)\nMAX_TEMP=90\n' >> /etc/hp14s-fan.conf
    fi
fi
install -Dm644 "$PROJECT/systemd/hp14s-fan.service" /etc/systemd/system/hp14s-fan.service

systemctl daemon-reload
systemctl enable hp14s-fan.service
systemctl restart hp14s-fan.service
sleep 1
systemctl --no-pager --full status hp14s-fan.service || true
echo
hp14s-fan status || true
