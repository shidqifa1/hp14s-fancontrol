#!/usr/bin/env python3
"""Cautious probe: is EC 0x71 the fan-level setpoint?

Run as root (auto sudo). This script writes ONLY EC byte 0x71 (observed fan
level: 8=2200, 9=2500, 10=2700 RPM) and restores the original value after
every single test and in finally. The first write uses the original value as
a control. Nothing else is written.

Safety aborts: hottest temp >= 75 C, fan RPM drops > 500 below baseline, or
fan RPM exceeds 6000. Every test window is short (3 s) and is followed by a
restore + stabilization check.
"""
import csv
import glob
import os
import signal
import subprocess
import sys
import time

PROJECT = "/home/shidqifa/Documents/hp14s-fancontrol"
MOD = os.path.join(PROJECT, "tools/diag/hp14s_diag.ko")

if os.geteuid() != 0:
    print(f"Re-running as root with sudo: {os.path.abspath(__file__)}", flush=True)
    os.execvp("sudo", ["sudo", sys.executable, os.path.abspath(__file__)] +
              sys.argv[1:])

OUT = os.path.join(PROJECT, "logs", time.strftime("%Y%m%d-%H%M%S") + "-fanlevel")
os.makedirs(OUT, exist_ok=True)
LOG = os.path.join(OUT, "fanlevel_test.log")

MAX_TEMP = 75.0
MAX_RPM = 6000
RPM_DROP_ABORT = 500
TEST_SECONDS = 3.0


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


def read_temp(path):
    try:
        return int(open(path).read().strip()) / 1000.0
    except Exception:
        return None


def read_text(path):
    try:
        return open(path).read().strip()
    except Exception:
        return None


def sigterm_to_interrupt(signum, frame):
    raise KeyboardInterrupt(f"signal {signum}")


signal.signal(signal.SIGTERM, sigterm_to_interrupt)
signal.signal(signal.SIGINT, sigterm_to_interrupt)

log(f"=== HP EC 0x71 fan-level probe {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
subprocess.run(["insmod", MOD], check=True)

fd_ec = os.open("/dev/hp14s_ec", os.O_RDWR)
fd_h2 = os.open("/dev/hp14s_h2rm", os.O_RDONLY)

hw_k10 = find_hwmon("k10temp")
hw_gpu = find_hwmon("amdgpu")
tpaths = {
    "tz0": "/sys/class/thermal/thermal_zone0/temp",
    "k10": os.path.join(hw_k10, "temp1_input") if hw_k10 else "",
    "gpu": os.path.join(hw_gpu, "temp1_input") if hw_gpu else "",
}
ac_path = "/sys/class/power_supply/AC/online"
bat_status_path = "/sys/class/power_supply/BAT0/status"
bat_cap_path = "/sys/class/power_supply/BAT0/capacity"


def ec_all():
    return os.pread(fd_ec, 256, 0)


def h2_all():
    return os.pread(fd_h2, 256, 0)


def ec_write_byte(addr, val):
    os.lseek(fd_ec, addr, os.SEEK_SET)
    n = os.write(fd_ec, bytes([val]))
    if n != 1:
        raise OSError(f"short EC write at 0x{addr:02x}: {n}")


def snap():
    ec = ec_all()
    h2 = h2_all()
    temps = {k: (read_temp(p) if p else None) for k, p in tpaths.items()}
    present = [v for v in temps.values() if v is not None]
    return {
        "t": round(time.monotonic() - T0, 3),
        "tz0": temps["tz0"],
        "k10": temps["k10"],
        "gpu": temps["gpu"],
        "hottest": max(present) if present else None,
        "fanr": ec[0x7e] | (ec[0x7f] << 8),
        "r70": ec[0x70],
        "r71": ec[0x71],
        "r80": ec[0x80],
        "r83": ec[0x83],
        "ec": ec.hex(),
        "h2": h2.hex(),
    }


def fmt(s):
    return (f"fanr={s['fanr']} tz0={s['tz0']} k10={s['k10']} gpu={s['gpu']} "
            f"r70=0x{s['r70']:02x} r71=0x{s['r71']:02x} "
            f"r80=0x{s['r80']:02x} r83=0x{s['r83']:02x}")


def diff_bytes(a, b):
    return [(i, a[i], b[i]) for i in range(min(len(a), len(b)) if a and b else 0)
            if a[i] != b[i]]


T0 = time.monotonic()
rows = []
abort_reason = None
orig = None
base = None

try:
    log(f"AC online={read_text(ac_path)} BAT0="
        f"{read_text(bat_cap_path)}%/{read_text(bat_status_path)}")

    # ---- baseline ----
    log("--- baseline 2s (read-only) ---")
    end = time.monotonic() + 2.0
    while time.monotonic() < end:
        s = snap()
        rows.append(dict(s, phase="baseline", written=None))
        log("baseline " + fmt(s))
        if s["hottest"] is not None and s["hottest"] >= 72.0:
            raise RuntimeError(f"baseline already hot: {s['hottest']}C")
        time.sleep(0.25)
    base = rows[-1]
    orig = base["r71"]
    log(f"baseline fanr={base['fanr']} EC[0x71]=0x{orig:02x} FANS=0x{base['r80']:02x}")

    # First write the original value: verifies EC write/readback behaviour and
    # whether merely touching 0x71 perturbs the automatic fan loop.
    values = [("control_same", orig), ("level", 9), ("level", 10),
              ("level", 11), ("level", 12)]

    for label, val in values:
        log("")
        log(f"### {label}: write EC[0x71]=0x{val:02x} ({val})")
        s0 = snap()
        log("before " + fmt(s0))
        if s0["hottest"] is not None and s0["hottest"] >= 72.0:
            abort_reason = f"pre-write temp {s0['hottest']}C >= 72C"
            break
        if s0["fanr"] < base["fanr"] - RPM_DROP_ABORT:
            abort_reason = f"pre-write fan {s0['fanr']} far below baseline {base['fanr']}"
            break

        ec_write_byte(0x71, val)
        test_rows = []
        end = time.monotonic() + TEST_SECONDS
        transitions = []
        prev_key = None
        while time.monotonic() < end:
            s = snap()
            row = dict(s, phase=label, written=val)
            rows.append(row)
            test_rows.append(row)
            key = (s["fanr"], s["r71"], s["r80"])
            if key != prev_key:
                transitions.append(s)
                log(f"{label:12s} " + fmt(s))
                prev_key = key
            if s["hottest"] is not None and s["hottest"] >= MAX_TEMP:
                abort_reason = f"temp {s['hottest']}C >= {MAX_TEMP}C"
                break
            if s["fanr"] < base["fanr"] - RPM_DROP_ABORT:
                abort_reason = f"fan dropped {base['fanr']} -> {s['fanr']}"
                break
            if s["fanr"] > MAX_RPM:
                abort_reason = f"fan {s['fanr']} > {MAX_RPM}"
                break
            time.sleep(0.05)

        readbacks = [r["r71"] for r in test_rows]
        fanrs = [r["fanr"] for r in test_rows]
        hottest = max((r["hottest"] for r in test_rows
                       if r["hottest"] is not None), default=None)
        log(f"summary {label} val={val}: readback={sorted(set(readbacks))} "
            f"fanr={min(fanrs)}..{max(fanrs)} hottest={hottest} "
            f"changes={len(transitions)}")
        changed = any(abs(fr - base["fanr"]) > 80 for fr in fanrs)
        log(f"  accepted={'yes' if val in readbacks else 'no'} "
            f"fan_effect={'YES' if changed else 'no'}")

        # Restore immediately, then verify the automatic loop recovers.
        log(f"restore EC[0x71]=0x{orig:02x}")
        ec_write_byte(0x71, orig)
        stable = False
        end = time.monotonic() + 4.0
        while time.monotonic() < end:
            s = snap()
            if abs(s["fanr"] - base["fanr"]) <= 150:
                stable = True
                log("restored/stable " + fmt(s))
                break
            time.sleep(0.15)
        if not stable:
            abort_reason = (f"fan did not return to baseline after restoring "
                            f"0x71=0x{orig:02x}")
            log("WARN: " + abort_reason + " last=" + fmt(snap()))
            break

        if label == "level" and val >= 11 and max(fanrs) > 4500:
            log(f"level {val} produced {max(fanrs)} RPM; skipping higher values")
            break

        if abort_reason:
            break

except BaseException as e:
    abort_reason = abort_reason or f"{type(e).__name__}: {e}"
    log(f"STOPPED: {abort_reason}")
finally:
    try:
        if orig is not None:
            for attempt in range(3):
                ec_write_byte(0x71, orig)
                time.sleep(0.1)
                rb = ec_all()[0x71]
                log(f"finally restore attempt {attempt + 1}: "
                    f"EC[0x71]=0x{rb:02x} (want 0x{orig:02x})")
                if rb == orig:
                    break
            else:
                log("*** WARNING: EC[0x71] could not be restored to "
                    f"0x{orig:02x}; reboot recommended ***")
    except Exception as e:
        log(f"finally restore error: {type(e).__name__}: {e}")
    try:
        final = snap()
        log("final " + fmt(final))
        if base is not None:
            log("final EC diffs vs baseline: " + " ".join(
                f"[0x{i:02x}] {a:02x}->{b:02x}"
                for i, a, b in diff_bytes(bytes.fromhex(base["ec"]),
                                          bytes.fromhex(final["ec"]))))
        for name, data in (("ec_baseline", base["ec"] if base else ""),
                           ("ec_final", final["ec"]),
                           ("h2_baseline", base["h2"] if base else ""),
                           ("h2_final", final["h2"])):
            with open(os.path.join(OUT, name + ".hex"), "w") as f:
                f.write(data + "\n")
    except Exception as e:
        log(f"final snapshot/dump error: {type(e).__name__}: {e}")
    try:
        os.close(fd_ec)
        os.close(fd_h2)
    except Exception:
        pass
    subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)

# ---- analysis ----
if rows:
    with open(os.path.join(OUT, "samples.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

report = []
if base is not None:
    report.append(f"baseline fanr={base['fanr']} r71=0x{base['r71']:02x} "
                  f"r80=0x{base['r80']:02x}")
for label, val in [(x, y) for x, y in
                   (("control_same", orig), ("level", 9), ("level", 10),
                    ("level", 11), ("level", 12)) if orig is not None]:
    rs = [r for r in rows if r.get("written") == val and r.get("phase") == label]
    if not rs:
        continue
    fanrs = [r["fanr"] for r in rs]
    r71s = [r["r71"] for r in rs]
    report.append(
        f"{label} val={val}: readback={sorted(set(r71s))} "
        f"fanr={min(fanrs)}..{max(fanrs)} "
        f"fan_changed={any(abs(x - base['fanr']) > 80 for x in fanrs)} "
        f"max_temp={max((r['hottest'] for r in rs if r['hottest'] is not None), default=None)}")
report.append(f"abort_reason={abort_reason}")
with open(os.path.join(OUT, "report.txt"), "w") as f:
    f.write("\n".join(report) + "\n")
log("")
log("\n".join(report))

for root, dirs, files in os.walk(OUT):
    for n in [root] + [os.path.join(root, o) for o in dirs + files]:
        try:
            os.chown(n, 1000, 1000)
        except OSError:
            pass
try:
    os.chown(os.path.join(PROJECT, "logs"), 1000, 1000)
except OSError:
    pass
log(f"DONE. Logs: {OUT}")
