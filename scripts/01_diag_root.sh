#!/usr/bin/env bash
# Root-only read/diagnostic pass for HP 14s-dk1122au fan control.
# No raw EC or H2RM writes are performed by this script.
# It only toggles documented kernel/ACPI controls (hwmon pwm1_enable,
# cooling_device cur_state, ACPI FSSP) and restores their original values.

set -u

if [ "${EUID}" -ne 0 ]; then
    echo "ERROR: run this script as root: sudo bash $0" >&2
    exit 1
fi

PROJECT=/home/shidqifa/Documents/hp14s-fancontrol
MOD="$PROJECT/tools/diag/hp14s_diag.ko"
OUT="$PROJECT/logs/$(date +%Y%m%d-%H%M%S)"
USER_NAME=shidqifa
mkdir -p "$OUT"
exec > >(tee -a "$OUT/run.log") 2>&1

echo "=== hp14s fan diagnostic run $(date -Is) ==="
echo "OUT=$OUT"

# ---------- helpers ----------
log() { echo; echo "### $*"; }

dump_hex() {
    # dump_hex <file> <output-file>
    od -An -tx1 -v "$1" | tr -s ' \n' ' ' | fold -w 48 >> "$2"
    echo >> "$2"
}

snap() {
    local name="$1"
    local d="$OUT/$name"
    mkdir -p "$d"
    {
        echo "name=$name"
        echo "time=$(date -Is)"
        echo "uptime=$(cat /proc/uptime)"
        echo "--- thermal_zone temps ---"
        for z in /sys/class/thermal/thermal_zone*; do
            [ -e "$z/temp" ] || continue
            printf '%s type=%s temp=%s\n' "$(basename "$z")" \
                "$(cat "$z/type" 2>/dev/null)" "$(cat "$z/temp" 2>/dev/null)"
        done
        echo "--- hwmon inputs ---"
        for h in /sys/class/hwmon/hwmon*; do
            [ -e "$h/name" ] || continue
            printf '%s name=%s' "$(basename "$h")" "$(cat "$h/name")"
            for f in "$h"/temp*_input "$h"/fan*_input "$h"/pwm*; do
                [ -e "$f" ] || continue
                printf ' %s=%s' "$(basename "$f")" "$(cat "$f" 2>/dev/null)"
            done
            echo
        done
        echo "--- cooling devices ---"
        for c in /sys/class/thermal/cooling_device*; do
            [ -e "$c/type" ] || continue
            printf '%s type=%s cur=%s max=%s\n' "$(basename "$c")" \
                "$(cat "$c/type" 2>/dev/null)" \
                "$(cat "$c/cur_state" 2>/dev/null)" \
                "$(cat "$c/max_state" 2>/dev/null)"
        done
        echo "--- battery (read-only) ---"
        echo "BAT0 charge_behaviour=$(cat /sys/class/power_supply/BAT0/charge_behaviour 2>/dev/null)"
        echo "BAT0 status=$(cat /sys/class/power_supply/BAT0/status 2>/dev/null)"
        echo "BAT0 capacity=$(cat /sys/class/power_supply/BAT0/capacity 2>/dev/null)"
        echo "AC online=$(cat /sys/class/power_supply/AC/online 2>/dev/null)"
    } > "$d/state.txt"
    if [ -r /dev/hp14s_ec ]; then
        dd if=/dev/hp14s_ec bs=256 count=1 iflag=fullblock 2>/dev/null \
            | od -An -tx1 -v | tr -s ' \n' ' ' > "$d/ec.hex"
        echo >> "$d/ec.hex"
    fi
    if [ -r /dev/hp14s_h2rm ]; then
        dd if=/dev/hp14s_h2rm bs=256 count=1 iflag=fullblock 2>/dev/null \
            | od -An -tx1 -v | tr -s ' \n' ' ' > "$d/h2rm.hex"
        echo >> "$d/h2rm.hex"
    fi
    {
        echo "--- WMI read probes (no 0x10 trigger in snapshots) ---"
        wmi_get 0x11_0 0x20008 0x11 1 4 00
        wmi_get 0x2d 0x20008 0x2d 1 128 00
        wmi_get 0x26 0x20008 0x26 1 4 00
    } > "$d/wmi.txt"
    {
        echo "--- decoded H2RM fields ---"
        python3 - "$d/h2rm.hex" <<'PY'
import sys
try:
    b = bytes.fromhex(open(sys.argv[1]).read())
except Exception as e:
    print("no h2rm:", e); raise SystemExit
if len(b) >= 0x100:
    print(f"FANR(0x7e,le16)=0x{b[0x7e] | (b[0x7f]<<8):04x} ({b[0x7e] | (b[0x7f]<<8)})")
    print(f"FANS(0x80)=0x{b[0x80]:02x} ({b[0x80]})")
    print(f"byte83=0x{b[0x83]:02x} FANE={(b[0x83]>>4)&1} LSTE={b[0x83]&1} LWKE={(b[0x83]>>1)&1}")
    print(f"DTMP(0xdb)=0x{b[0xdb]:02x} LTMP(0xdc)=0x{b[0xdc]:02x} VTMP(0xdd)=0x{b[0xdd]:02x}")
    print(f"PSV(0xf0)=0x{b[0xf0]:02x} CRT(0xf1)=0x{b[0xf1]:02x} byteF3=0x{b[0xf3]:02x} FAON={b[0xf3]&1}")
else:
    print("H2RM dump short:", len(b))
PY
        echo "--- candidate EC registers ---"
        if [ -r /dev/hp14s_ec ]; then
            for reg in 0x2c 0x2e 0x71 0xdb; do
                printf '%s=' "$reg"
                od -An -tx1 -tu1 -j $((reg)) -N 1 /dev/hp14s_ec 2>/dev/null
            done
        fi
    } >> "$d/state.txt"
}

wmi_get() {
    local label="$1" cmd="$2" query="$3" insize="$4" outsize="$5" data="${6:-}"
    if [ -n "$data" ]; then
        printf '%s %s %s %s %s\n' "$cmd" "$query" "$insize" "$outsize" "$data" \
            > /sys/kernel/hp14s_diag/wmi 2>"$OUT/.wmi_err"
    else
        printf '%s %s %s %s\n' "$cmd" "$query" "$insize" "$outsize" \
            > /sys/kernel/hp14s_diag/wmi 2>"$OUT/.wmi_err"
    fi
    local rc=$?
    local res
    res=$(cat /sys/kernel/hp14s_diag/wmi_result 2>/dev/null)
    local err
    err=$(cat "$OUT/.wmi_err" 2>/dev/null)
    echo "$label: write_rc=$rc err=[$err] $res"
}

acpi_call() {
    local expr="$1"
    printf '%s\n' "$expr" > /proc/acpi/call 2>/dev/null || { echo "acpi_call_write_failed: $expr"; return 1; }
    cat /proc/acpi/call 2>/dev/null
    echo
}

# ---------- baseline environment ----------
log "Environment"
uname -a
cat /etc/os-release | head -5
for f in /sys/class/dmi/id/sys_vendor /sys/class/dmi/id/product_name \
         /sys/class/dmi/id/product_version /sys/class/dmi/id/board_name \
         /sys/class/dmi/id/bios_version; do
    [ -r "$f" ] && echo "$(basename "$f")=$(cat "$f")"
done
cat /sys/kernel/security/lockdown 2>/dev/null || true
cat /proc/cmdline
echo "--- modules ---"
lsmod | grep -E 'hp_wmi|acpi_call|ec_sys|hp14s_diag' || true
modinfo -F signer /lib/modules/$(uname -r)/updates/hp-wmi.ko 2>/dev/null || true

log "Load signed hp14s_diag module"
rmmod hp14s_diag 2>/dev/null || true
if ! insmod "$MOD"; then
    echo "ERROR: insmod failed"
    dmesg | tail -40
    exit 1
fi
ls -l /dev/hp14s_ec /dev/hp14s_h2rm /sys/kernel/hp14s_diag 2>&1
dmesg | tail -15 > "$OUT/dmesg-load.txt"

# Dynamic discovery of hp-wmi hwmon and Fan cooling device
HWMON=
for h in /sys/class/hwmon/hwmon*; do
    if [ "$(cat "$h/name" 2>/dev/null)" = "hp" ]; then HWMON="$h"; break; fi
done
COOL=
for c in /sys/class/thermal/cooling_device*; do
    if [ "$(cat "$c/type" 2>/dev/null)" = "Fan" ]; then COOL="$c"; break; fi
done
echo "HWMON=$HWMON COOL=$COOL"
[ -n "$HWMON" ] && ls -la "$HWMON"
[ -n "$COOL" ] && ls -la "$COOL"

ORIG_PWM=$(cat "$HWMON/pwm1_enable" 2>/dev/null || echo 2)
ORIG_COOL=$(cat "$COOL/cur_state" 2>/dev/null || echo 0)
echo "ORIG_PWM=$ORIG_PWM ORIG_COOL=$ORIG_COOL"

ORIG_FANE=
if [ -r /dev/hp14s_h2rm ]; then
    ORIG_FANE=$(python3 - <<'PY'
b = open('/dev/hp14s_h2rm','rb').read(256)
print((b[0x83] >> 4) & 1 if len(b) > 0x83 else '')
PY
)
fi
echo "ORIG_FANE=$ORIG_FANE"

restore() {
    echo
    echo "### restore controls (trap/cleanup)"
    [ -n "$HWMON" ] && [ -w "$HWMON/pwm1_enable" ] && \
        echo "$ORIG_PWM" > "$HWMON/pwm1_enable" 2>&1 || true
    [ -n "$COOL" ] && [ -w "$COOL/cur_state" ] && \
        echo "$ORIG_COOL" > "$COOL/cur_state" 2>&1 || true
    if [ -n "$ORIG_FANE" ] && [ -w /proc/acpi/call ]; then
        # FSSP(Arg0) sets FANE = Arg0 ^ 1
        acpi_call "\\_TZ.TZ0.FSSP $((ORIG_FANE ^ 1))" >/dev/null 2>&1 || true
    fi
    echo "final pwm1_enable=$(cat "$HWMON/pwm1_enable" 2>/dev/null)"
    echo "final cooling cur_state=$(cat "$COOL/cur_state" 2>/dev/null)"
    echo "final FANE=$(python3 - <<'PY'
try:
    b = open('/dev/hp14s_h2rm','rb').read(256)
    print((b[0x83] >> 4) & 1 if len(b) > 0x83 else 'err')
except Exception as e:
    print('err', e)
PY
)"
}
trap restore EXIT INT TERM

log "Baseline snapshot"
snap 00_baseline

log "Raw WMI query matrix (read-only / trigger probe)"
{
    echo "--- 0x10 fan count trigger (GM, insize=1, outsize=4, data=00) ---"
    wmi_get "0x10_GM_i1_o4" 0x20008 0x10 1 4 00
    wmi_get "0x10_GM_i0_o4" 0x20008 0x10 0 4
    wmi_get "0x10_READ_i1_o4" 0x01 0x10 1 4 00
    echo "--- 0x11 fan speed get for fan 0/1/2/3 ---"
    for idx in 00 01 02 03; do
        wmi_get "0x11_GM_idx$idx" 0x20008 0x11 1 4 "$idx"
    done
    echo "--- 0x26 max fan speed get ---"
    wmi_get "0x26_GM_i1_o4" 0x20008 0x26 1 4 00
    wmi_get "0x26_GM_i4_o4" 0x20008 0x26 4 4 00000000
    echo "--- 0x28 system design data (8 bytes) ---"
    wmi_get "0x28_GM_i8_o8" 0x20008 0x28 8 8 0000000000000000
    echo "--- 0x2D Victus-S fan speed get (out 128) ---"
    wmi_get "0x2d_GM_i1_o128" 0x20008 0x2d 1 128 00
    echo "--- 0x2F Victus-S fan table (in 4, out 128) ---"
    wmi_get "0x2f_GM_i4_o128" 0x20008 0x2f 4 128 00000000
    echo "--- 0x4C thermal profile read ---"
    wmi_get "0x4c_READ_i0_o4" 0x01 0x4c 0 4
    wmi_get "0x4c_READ_i4_o4" 0x01 0x4c 4 4 00000000
    wmi_get "0x4c_GM_i0_o4" 0x20008 0x4c 0 4
} 2>&1 | tee "$OUT/wmi_matrix.txt"

echo
echo "Re-probe 0x11 after 0x10 trigger:"
wmi_get "0x11_post_trigger_idx0" 0x20008 0x11 1 4 00
wmi_get "0x11_post_trigger_idx1" 0x20008 0x11 1 4 01

log "Direct WMI fan-max get/set (0x26 / 0x27)"
wmi_get "0x26_before" 0x20008 0x26 1 4 00
wmi_get "0x27_enable1" 0x20008 0x27 4 0 01000000
sleep 3
wmi_get "0x26_after_enable1" 0x20008 0x26 1 4 00
wmi_get "0x11_after_enable1_idx0" 0x20008 0x11 1 4 00
snap 01_wmi_max_enabled
wmi_get "0x27_disable" 0x20008 0x27 4 0 00000000
sleep 1
wmi_get "0x26_after_disable" 0x20008 0x26 1 4 00
snap 02_wmi_max_disabled

log "hwmon pwm1_enable tests"
echo "read initial=$(cat "$HWMON/pwm1_enable")"
echo "write 1 (manual, expected EOPNOTSUPP):"
echo 1 > "$HWMON/pwm1_enable" 2>&1; echo "rc=$? val=$(cat "$HWMON/pwm1_enable")"
echo "write 0 (MAX):"
echo 0 > "$HWMON/pwm1_enable" 2>&1; echo "rc=$? val=$(cat "$HWMON/pwm1_enable")"
sleep 4
snap 03_hwmon_pwm_max
wmi_get "0x11_pwm_max_idx0" 0x20008 0x11 1 4 00
echo "write 2 (AUTO restore):"
echo 2 > "$HWMON/pwm1_enable" 2>&1; echo "rc=$? val=$(cat "$HWMON/pwm1_enable")"
sleep 2
snap 04_hwmon_pwm_auto

log "ACPI cooling_device4 Fan cur_state tests"
if [ -n "$COOL" ]; then
    echo "type=$(cat "$COOL/type") max=$(cat "$COOL/max_state") initial=$(cat "$COOL/cur_state")"
    echo 1 > "$COOL/cur_state" 2>&1; echo "write 1 rc=$? val=$(cat "$COOL/cur_state")"
    sleep 4
    snap 05_cooling_state1
    echo 0 > "$COOL/cur_state" 2>&1; echo "write 0 rc=$? val=$(cat "$COOL/cur_state")"
    sleep 1
    snap 06_cooling_state0
else
    echo "Fan cooling device not found"
fi

log "ACPI TZ0 FRSP / FSSP tests"
echo "FRSP before: $(acpi_call '\_TZ.TZ0.FRSP' | tr '\n' ' ')"
echo "FSSP 0 (sets FANE=1): $(acpi_call '\_TZ.TZ0.FSSP 0' | tr '\n' ' ')"
sleep 4
echo "FRSP after FSSP 0: $(acpi_call '\_TZ.TZ0.FRSP' | tr '\n' ' ')"
snap 07_fssp_arg0_fane1
echo "FSSP 1 (sets FANE=0): $(acpi_call '\_TZ.TZ0.FSSP 1' | tr '\n' ' ')"
sleep 4
echo "FRSP after FSSP 1: $(acpi_call '\_TZ.TZ0.FRSP' | tr '\n' ' ')"
snap 08_fssp_arg1_fane0
echo "restore FANE=$ORIG_FANE via FSSP $((ORIG_FANE ^ 1)): $(acpi_call "\\_TZ.TZ0.FSSP $((ORIG_FANE ^ 1))" | tr '\n' ' ')"
sleep 1
echo "FRSP after restore: $(acpi_call '\_TZ.TZ0.FRSP' | tr '\n' ' ')"
snap 09_restored

log "Compare snapshots (changed EC/H2RM bytes and state diffs)"
python3 - "$OUT" <<'PY' | tee "$OUT/diff_report.txt"
import sys, os, glob
out = sys.argv[1]
snaps = sorted(d for d in os.listdir(out) if os.path.isdir(os.path.join(out, d)))
print("snapshots:", snaps)
def loadhex(path):
    try:
        return bytes.fromhex(open(path).read())
    except Exception:
        return None
base = "00_baseline"
for s in snaps:
    if s == base: continue
    for kind in ("ec", "h2rm"):
        a = loadhex(os.path.join(out, base, kind + ".hex"))
        b = loadhex(os.path.join(out, s, kind + ".hex"))
        if a is None or b is None:
            print(f"{s} {kind}: missing dump")
            continue
        diffs = [(i, a[i], b[i]) for i in range(min(len(a), len(b))) if a[i] != b[i]]
        if diffs:
            print(f"{s} {kind} diffs ({len(diffs)}): " +
                  " ".join(f"[0x{i:02x}] {x:02x}->{y:02x}" for i,x,y in diffs))
        else:
            print(f"{s} {kind}: no changes")
PY
echo "--- state summary per snapshot ---"
for d in "$OUT"/*/; do
    echo "=== $(basename "$d") ==="
    cat "$d/state.txt"
done

log "Collect logs and cleanup"
dmesg | tail -200 > "$OUT/dmesg-tail.txt"
trap - EXIT INT TERM
restore
rmmod hp14s_diag 2>/dev/null || true
dmesg | tail -30 > "$OUT/dmesg-unload.txt"
chown -R "$USER_NAME:$USER_NAME" "$OUT" 2>/dev/null || true
echo "DONE. Logs: $OUT"
