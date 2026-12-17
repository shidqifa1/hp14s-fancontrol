#!/usr/bin/env python3
"""Probe HP SMI WMI command 0x29 (GFCS/SFCS) fan control and GTDC tags.

Run as root. Restores SFCS value to its original value in finally block.
No raw EC/H2RM writes.
"""
import glob
import os
import re
import subprocess
import sys
import time

PROJECT = "/home/shidqifa/Documents/hp14s-fancontrol"
MOD = os.path.join(PROJECT, "tools/diag/hp14s_diag.ko")

if os.geteuid() != 0:
    sys.exit(f"ERROR: run as root: sudo python3 {__file__}")

OUT = os.path.join(PROJECT, "logs", time.strftime("%Y%m%d-%H%M%S") + "-smi")
os.makedirs(OUT, exist_ok=True)
LOG = os.path.join(OUT, "smi_test.log")


def log(msg=""):
    print(msg, flush=True)
    with open(LOG, "a") as f:
        f.write(str(msg) + "\n")


def find_hwmon(name):
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(os.path.join(h, "name")).read().strip() == name:
                return h
        except OSError:
            pass
    return None


def read_int_file(path):
    try:
        return int(open(path).read().strip())
    except Exception:
        return None


def temp_c(path):
    v = read_int_file(path)
    return None if v is None else v / 1000.0


log(f"=== HP fan SMI/WMI probe {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
subprocess.run(["insmod", MOD], check=True)

fd_ec = os.open("/dev/hp14s_ec", os.O_RDONLY)
fd_h2 = os.open("/dev/hp14s_h2rm", os.O_RDONLY)

hw_k10 = find_hwmon("k10temp")
hw_gpu = find_hwmon("amdgpu")
paths = {
    "tz0": "/sys/class/thermal/thermal_zone0/temp",
    "k10": os.path.join(hw_k10, "temp1_input") if hw_k10 else "",
    "gpu": os.path.join(hw_gpu, "temp1_input") if hw_gpu else "",
}

RES_RE = re.compile(r"bios_ret=0x([0-9a-fA-F]+).*sigpass=0x([0-9a-fA-F]+) "
                    r"out=(\d+) data=([0-9a-fA-F]*)")


def wmi(cmd, query, insize, outsize, data=b""):
    line = f"{cmd} {query} {insize} {outsize} {data.hex()}\n"
    with open("/sys/kernel/hp14s_diag/wmi", "w") as f:
        f.write(line)
    res = open("/sys/kernel/hp14s_diag/wmi_result").read().strip()
    m = RES_RE.search(res)
    if not m:
        return {"raw": res, "ret": None, "sig": None, "out": b""}
    return {
        "raw": res,
        "ret": int(m.group(1), 16),
        "sig": int(m.group(2), 16),
        "out": bytes.fromhex(m.group(4)) if m.group(4) else b"",
    }


def ec_bytes():
    return os.pread(fd_ec, 256, 0)


def h2_bytes():
    return os.pread(fd_h2, 256, 0)


def snapshot(label):
    ec = ec_bytes()
    h2 = h2_bytes()
    t = {k: temp_c(p) if p else None for k, p in paths.items()}
    fanr = ec[0x7e] | (ec[0x7f] << 8)
    return {
        "label": label,
        "t": time.monotonic(),
        "tz0": t["tz0"], "k10": t["k10"], "gpu": t["gpu"],
        "fanr": fanr,
        "ec": ec, "h2": h2,
        "r71": ec[0x71], "r80": ec[0x80], "r83": ec[0x83],
        "r2c": ec[0x2c], "r2e": ec[0x2e],
        "r7e": ec[0x7e], "r7f": ec[0x7f],
    }


def fmt(s):
    return (f"{s['label']:28s} tz0={s['tz0']} k10={s['k10']} gpu={s['gpu']} "
            f"fanr={s['fanr']} r71=0x{s['r71']:02x} r80=0x{s['r80']:02x} "
            f"r83=0x{s['r83']:02x} r2c=0x{s['r2c']:02x} r2e=0x{s['r2e']:02x}")


def baseline_stats(label, seconds=2.0):
    rows = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        s = snapshot(label)
        rows.append(s)
        log(fmt(s))
        time.sleep(0.25)
    return rows


def gfc_read():
    r = wmi(0x01, 0x29, 0, 4)
    val = int.from_bytes(r["out"][:4].ljust(4, b"\0"), "little")
    return r, val


def gpe_read():
    r = wmi(0x01, 0x2a, 0, 4)
    val = int.from_bytes(r["out"][:4].ljust(4, b"\0"), "little")
    return r, val


def sfcs_write(val, outsize=4):
    data = int(val).to_bytes(4, "little")
    return wmi(0x02, 0x29, 4, outsize, data)


def diff_bytes(a, b):
    return [(i, a[i], b[i]) for i in range(min(len(a), len(b))) if a[i] != b[i]]


def chown_out():
    for root, dirs, files in os.walk(OUT):
        for n in [root] + [os.path.join(root, o) for o in dirs + files]:
            try:
                os.chown(n, 1000, 1000)
            except OSError:
                pass


orig_gfcs_val = 0
try:
    log("--- baseline snapshots ---")
    base_rows = baseline_stats("baseline", 2.0)
    base = base_rows[-1]
    r, orig_gfcs_val = gfc_read()
    log(f"GFCS read: raw={r['raw']} value=0x{orig_gfcs_val:08x} ({orig_gfcs_val})")
    r, gp = gpe_read()
    log(f"GPES read: raw={r['raw']} value=0x{gp:08x} ({gp})")
    r, gp2 = gpe_read()
    log(f"GPES read2: value=0x{int.from_bytes(r['out'][:4].ljust(4, b'\0'), 'little'):08x}")

    log("")
    log("--- GTDC command 0x28 tag sweep 0x00..0xAA (first 8 bytes) ---")
    tags_log_path = os.path.join(OUT, "gtdc_tags.txt")
    with open(tags_log_path, "w") as tf:
        for tag in range(0xAB):
            data = bytes([tag, 0, 0, 0])
            r = wmi(0x01, 0x28, 4, 128, data)
            if r["ret"] == 0:
                line = (f"tag=0x{tag:02x} ret=0 out={r['out'][:8].hex()} "
                        f"len={len(r['out'])}")
                tf.write(line + "\n")
                if any(r["out"][:8]):
                    log(line)
            else:
                tf.write(f"tag=0x{tag:02x} ret=0x{r['ret']:x} sig=0x{r['sig']:08x}\n")
    log(f"Full GTDC sweep saved to {tags_log_path}")

    log("")
    log("--- SFCS write tests ---")
    test_values = [1, 2, 3, 4, 0x64, 0xFF]
    for val in test_values:
        log(f"### SFCS write 0x{val:08x} ({val})")
        w = sfcs_write(val)
        log(f"SFCS write raw: {w['raw']}")
        rr, cur = gfc_read()
        log(f"GFCS after write: raw={rr['raw']} value=0x{cur:08x} ({cur})")
        rows = baseline_stats(f"sfcs_{val}", 4.0)
        minfan = min(x["fanr"] for x in rows)
        maxfan = max(x["fanr"] for x in rows)
        maxk10 = max(x["k10"] for x in rows if x["k10"] is not None)
        ec_diffs = diff_bytes(base["ec"], rows[-1]["ec"])
        h2_diffs = diff_bytes(base["h2"], rows[-1]["h2"])
        # Ignore naturally changing telemetry/timer bytes in summary
        log(f"summary val={val}: fanr {minfan}..{maxfan} maxk10={maxk10} "
            f"ec_diffs={len(ec_diffs)} h2_diffs={len(h2_diffs)}")
        interesting = [(i, a, b) for i, a, b in ec_diffs
                       if i not in {0x56, 0x72, 0x73, 0x74, 0x90, 0x9b,
                                    0x9c, 0x9f, 0xa7, 0xa8, 0xa9, 0xaa, 0xab,
                                    0xbb, 0xc1, 0xc2, 0xda, 0xdb, 0xdc, 0xdf,
                                    0xec}]
        if interesting:
            log("interesting EC diffs: " + " ".join(
                f"[0x{i:02x}] {a:02x}->{b:02x}" for i, a, b in interesting))

        log(f"restore SFCS original value 0x{orig_gfcs_val:08x}")
        w = sfcs_write(orig_gfcs_val)
        log(f"SFCS restore raw: {w['raw']}")
        rr, cur = gfc_read()
        log(f"GFCS after restore: raw={rr['raw']} value=0x{cur:08x} ({cur})")
        baseline_stats(f"restored_after_{val}", 1.5)

        if maxfan - minfan > 100 or minfan != base["fanr"]:
            log("FAN RPM CHANGED - stopping further write tests")
            break
        if maxk10 is not None and maxk10 >= 70:
            log("HIGH TEMP - stopping further write tests")
            break

    log("")
    log("--- final checks ---")
    rr, cur = gfc_read()
    log(f"final GFCS: raw={rr['raw']} value=0x{cur:08x}")
    final = snapshot("final")
    log(fmt(final))
    ec_diffs = diff_bytes(base["ec"], final["ec"])
    log("final EC diffs vs baseline: " + " ".join(
        f"[0x{i:02x}] {a:02x}->{b:02x}" for i, a, b in ec_diffs))
finally:
    try:
        if orig_gfcs_val is not None:
            w = sfcs_write(orig_gfcs_val)
            log(f"finally restore SFCS 0x{orig_gfcs_val:08x}: {w['raw']}")
    except Exception as e:
        log(f"finally restore error: {e}")
    try:
        os.close(fd_ec)
        os.close(fd_h2)
    except Exception:
        pass
    subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
    chown_out()
    log(f"DONE. Logs: {OUT}")
