#!/usr/bin/env bash
# Probe all commandtypes actually implemented by DSDT HWMC (READ path).
# Read-only. No WMI writes, no EC/H2RM writes.
set -u
if [ "${EUID}" -ne 0 ]; then
    echo "ERROR: run as root: sudo bash $0" >&2
    exit 1
fi

PROJECT=/home/shidqifa/Documents/hp14s-fancontrol
MOD="$PROJECT/tools/diag/hp14s_diag.ko"
OUT="$PROJECT/logs/$(date +%Y%m%d-%H%M%S)-wmi"
mkdir -p "$OUT"
exec > >(tee -a "$OUT/run.log") 2>&1

rmmod hp14s_diag 2>/dev/null || true
insmod "$MOD" || { echo "insmod failed"; exit 1; }
trap 'rmmod hp14s_diag 2>/dev/null || true; chown -R shidqifa:shidqifa "$OUT" 2>/dev/null || true' EXIT

wmi_get() {
    local label="$1" cmd="$2" query="$3" insize="$4" outsize="$5" data="${6:-}"
    if [ -n "$data" ]; then
        printf '%s %s %s %s %s\n' "$cmd" "$query" "$insize" "$outsize" "$data" \
            > /sys/kernel/hp14s_diag/wmi 2>"$OUT/.err"
    else
        printf '%s %s %s %s\n' "$cmd" "$query" "$insize" "$outsize" \
            > /sys/kernel/hp14s_diag/wmi 2>"$OUT/.err"
    fi
    local rc=$?
    local res err
    res=$(cat /sys/kernel/hp14s_diag/wmi_result 2>/dev/null)
    err=$(cat "$OUT/.err" 2>/dev/null)
    echo "$label: rc=$rc err=[$err] $res"
}

echo "=== HP WMI supported commandtypes probe $(date -Is) ==="
dd if=/dev/hp14s_ec bs=256 count=1 iflag=fullblock 2>/dev/null \
    | od -An -tx1 -v | tr -s ' \n' ' ' > "$OUT/ec_before.hex"; echo >> "$OUT/ec_before.hex"
dd if=/dev/hp14s_h2rm bs=256 count=1 iflag=fullblock 2>/dev/null \
    | od -An -tx1 -v | tr -s ' \n' ' ' > "$OUT/h2rm_before.hex"; echo >> "$OUT/h2rm_before.hex"

{
    echo "--- simple READ commands (cmd=0x01) ---"
    wmi_get "READ_0x01_GDST"   0x01 0x01 0 4
    wmi_get "READ_0x04_GDKS"   0x01 0x04 0 4
    wmi_get "READ_0x08_GBBT"   0x01 0x08 0 128
    wmi_get "READ_0x09_GHKS"   0x01 0x09 0 128
    wmi_get "READ_0x0A_GHKF"   0x01 0x0a 0 4
    wmi_get "READ_0x0C_GBBV"   0x01 0x0c 0 4
    wmi_get "READ_0x0D_GFRC"   0x01 0x0d 0 128
    wmi_get "READ_0x0F_GSAS"   0x01 0x0f 0 4
    wmi_get "READ_0x10_GWSD"   0x01 0x10 0 8
    wmi_get "READ_0x1B_GWDI"   0x01 0x1b 0 128
    wmi_get "READ_0x1D_GSDC"   0x01 0x1d 0 4
    wmi_get "READ_0x1E_GBUS"   0x01 0x1e 0 4
    wmi_get "READ_0x29_GFCS"   0x01 0x29 0 4
    wmi_get "READ_0x2A_GPES"   0x01 0x2a 0 4
    wmi_get "READ_0x2B_GBCO"   0x01 0x2b 0 4
    wmi_get "READ_0x2C_GTCS"   0x01 0x2c 0 4
    wmi_get "READ_0x31_GPSS"   0x01 0x31 0 128
    wmi_get "READ_0x35_GJGD"   0x01 0x35 0 4
    wmi_get "READ_0x36_GPST"   0x01 0x36 0 128
    wmi_get "READ_0x37_GBCT"   0x01 0x37 0 128
    wmi_get "READ_0x38_GBST"   0x01 0x38 0 4
    wmi_get "READ_0x44_GBMF"   0x01 0x44 0 128
    echo "--- GBIF battery info index 0/1 ---"
    wmi_get "READ_0x07_GBIF_0" 0x01 0x07 1 128 00
    wmi_get "READ_0x07_GBIF_1" 0x01 0x07 1 128 01
    echo "--- GTDC command 0x28 with various D032 tags (out 128) ---"
    for tag in 0 1 2 4 0x0a 0x10 0x11 0x15 0x20 0x28 0x29 0x2a 0x2c 0x30 0xaa; do
        hex=$(printf '%02x000000' "$((tag))")
        wmi_get "READ_0x28_tag_$tag" 0x01 0x28 4 128 "$hex"
    done
    echo "--- repeat GFCS/GPES to confirm stability ---"
    wmi_get "READ_0x29_GFCS_2" 0x01 0x29 0 4
    wmi_get "READ_0x2A_GPES_2" 0x01 0x2a 0 4
} 2>&1 | tee "$OUT/wmi_supported.txt"

echo
echo "--- EC/H2RM after (should be unchanged except normal counters) ---"
dd if=/dev/hp14s_ec bs=256 count=1 iflag=fullblock 2>/dev/null \
    | od -An -tx1 -v | tr -s ' \n' ' ' > "$OUT/ec_after.hex"; echo >> "$OUT/ec_after.hex"
dd if=/dev/hp14s_h2rm bs=256 count=1 iflag=fullblock 2>/dev/null \
    | od -An -tx1 -v | tr -s ' \n' ' ' > "$OUT/h2rm_after.hex"; echo >> "$OUT/h2rm_after.hex"
python3 - "$OUT" <<'PY' | tee "$OUT/diff.txt"
import sys, os
out=sys.argv[1]
for k in ("ec","h2rm"):
    a=bytes.fromhex(open(os.path.join(out,f"{k}_before.hex")).read())
    b=bytes.fromhex(open(os.path.join(out,f"{k}_after.hex")).read())
    d=[(i,x,y) for i,(x,y) in enumerate(zip(a,b)) if x!=y]
    print(f"{k} diffs: " + " ".join(f"[0x{i:02x}] {x:02x}->{y:02x}" for i,x,y in d))
PY

echo "DONE: $OUT"
