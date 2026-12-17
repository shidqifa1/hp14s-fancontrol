#!/usr/bin/env python3
"""Last unexplored knob: does ACPI FANE (EC 0x83 bit4) unlock >4200 RPM?

Every other input is exhausted: 0xDB is DTMP, 90 already saturates the EC fan
level at 0x10 / 4200 RPM, and 96/100/102 add nothing (Test 09). 0x70/0x90 were
free-running counters, not fan duty. The only ACPI-exposed fan bit we never
tested at full speed is FANE (0x83 bit4, toggled by the _FSL path in the DSDT
via FSSP). Test 05 toggled it at idle only, where the fan sat at 2200 RPM.

This probe:
  1. holds 0xDB=90 for 10 s        -> expect 4200 RPM, level 0x10
  2. sets 0x83 bit4 (FANE=1) while 0xDB stays 90 for 12 s
  3. restores 0x83 and keeps 0xDB=90 for 8 s -> expect back to 4200 RPM

Safety (checked every 100 ms):
  - real k10temp/amdgpu >= 80 C          -> abort
  - tz0 >= 98 C                          -> abort (104 C engages CPU cooling)
  - Processor cooling_device5..8 != 0    -> abort (CPU throttling)
  - fan RPM > 6000                       -> abort
  - fan RPM drops >400 below the best    -> restore 0x83 and abort
    (this catches FANE meaning "fan off" instead of "fan full")
Both 0x83 and 0xDB are always restored in the finally block.

Stops hp14s-fan.service first and restarts it in auto afterwards.

Run: python3 scripts/10_fane_ceiling_test.py   (auto sudo)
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

OUT = os.path.join(PROJECT, "logs", time.strftime("%Y%m%d-%H%M%S") + "-fane")
os.makedirs(OUT, exist_ok=True)
LOG = os.path.join(OUT, "fane_test.log")

FAN_VALUE = 90
MAX_TZ0 = 98.0
MAX_TRUE_TEMP = 80.0
MAX_RPM = 6000
RPM_DROP_ABORT = 400
SERVER_0X83 = 0x83
FANE_BIT = 0x10
PROC_CDEVS = ["/sys/class/thermal/cooling_device%d/cur_state" % i
              for i in range(5, 9)]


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

log(f"=== HP 14s FANE ceiling test {time.strftime('%Y-%m-%d %H:%M:%S')} ===")

have_service = subprocess.run(["systemctl", "cat", "hp14s-fan.service"],
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
if have_service:
    log("stopping hp14s-fan.service so it cannot overwrite the test writes")
    subprocess.run(["systemctl", "stop", "hp14s-fan.service"], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
subprocess.run(["insmod", MOD], check=True)

fd_ec = os.open("/dev/hp14s_ec", os.O_RDWR)
hw_k10 = find_hwmon("k10temp")
hw_gpu = find_hwmon("amdgpu")
tpaths = {
    "tz0": "/sys/class/thermal/thermal_zone0/temp",
    "k10": os.path.join(hw_k10, "temp1_input") if hw_k10 else "",
    "gpu": os.path.join(hw_gpu, "temp1_input") if hw_gpu else "",
}


def ec_all():
    return os.pread(fd_ec, 256, 0)


def ec_write_byte(addr, val):
    os.lseek(fd_ec, addr, os.SEEK_SET)
    n = os.write(fd_ec, bytes([val]))
    if n != 1:
        raise OSError(f"short EC write at 0x{addr:02x}: {n}")


T0 = time.monotonic()


def snap():
    ec = ec_all()
    temps = {k: (read_temp(p) if p else None) for k, p in tpaths.items()}
    true = temps["k10"] if temps["k10"] is not None else temps["gpu"]
    return {
        "t": round(time.monotonic() - T0, 3),
        "tz0": temps["tz0"],
        "k10": temps["k10"],
        "gpu": temps["gpu"],
        "true_temp": true,
        "fanr": ec[0x7e] | (ec[0x7f] << 8),
        "r71": ec[0x71],
        "r80": ec[0x80],
        "r83": ec[0x83],
        "rdb": ec[0xdb],
        "cdev": {os.path.basename(os.path.dirname(p)): read_text(p)
                 for p in PROC_CDEVS},
        "ec": ec.hex(),
    }


def fmt(s):
    cdev = " ".join(f"{k[-1]}={v}" for k, v in sorted(s["cdev"].items()))
    return (f"fanr={s['fanr']} tz0={s['tz0']} k10={s['k10']} gpu={s['gpu']} "
            f"r71=0x{s['r71']:02x} r80=0x{s['r80']:02x} "
            f"r83=0x{s['r83']:02x} rdb=0x{s['rdb']:02x} cdev[{cdev}]")


def safety_reason(s, best_rpm):
    if s["true_temp"] is not None and s["true_temp"] >= MAX_TRUE_TEMP:
        return f"true temp {s['true_temp']}C >= {MAX_TRUE_TEMP}C"
    if s["tz0"] is not None and s["tz0"] >= MAX_TZ0:
        return f"tz0 {s['tz0']}C >= {MAX_TZ0}C"
    if s["fanr"] > MAX_RPM:
        return f"fan {s['fanr']} > {MAX_RPM}"
    active = {k: v for k, v in s["cdev"].items() if v not in (None, "0")}
    if active:
        return f"CPU cooling active: {active}"
    if best_rpm and s["fanr"] < best_rpm - RPM_DROP_ABORT:
        return f"fan dropped {best_rpm} -> {s['fanr']}"
    return None


def hold(seconds, phase, fane, best_rpm):
    rows = []
    end = time.monotonic() + seconds
    prev_key = None
    while time.monotonic() < end:
        ec_write_byte(0xDB, FAN_VALUE)
        if fane is not None:
            ec_write_byte(SERVER_0X83, fane)
        s = snap()
        rows.append(dict(s, phase=phase))
        key = (s["fanr"], s["r71"], s["r80"], s["r83"], s["rdb"])
        if key != prev_key:
            log(f"{phase:10s} " + fmt(s))
            prev_key = key
        reason = safety_reason(s, best_rpm)
        if reason:
            return rows, reason
        time.sleep(0.1)
    return rows, None


def summarise(rows, label):
    fanrs = [r["fanr"] for r in rows]
    tail = [r["fanr"] for r in rows if r["t"] >= rows[-1]["t"] - 3.0]
    settled = sum(tail) / len(tail) if tail else (fanrs[-1] if fanrs else 0)
    levels = sorted({r["r71"] for r in rows})
    log(f"summary {label}: rpm={min(fanrs) if fanrs else 0}.."
        f"{max(fanrs) if fanrs else 0} settled~{settled:.0f} "
        f"levels={[hex(x) for x in levels]} "
        f"r83={sorted({hex(r['r83']) for r in rows})}")
    return settled


rows = []
abort_reason = None
orig_db = None
orig_83 = None
best_rpm = 0
settled_plain = 0
settled_fane = 0

try:
    log("--- baseline (read-only, service stopped) ---")
    base = snap()
    orig_db = base["rdb"]
    orig_83 = base["r83"]
    rows.append(dict(base, phase="baseline"))
    log("baseline " + fmt(base))
    log(f"original 0xDB=0x{orig_db:02x} 0x83=0x{orig_83:02x} "
        f"(FANE={(orig_83 >> 4) & 1})")

    log("")
    log(f"### 1. 0xDB={FAN_VALUE} only, 10 s")
    test_rows, reason = hold(10.0, "db90", None, 0)
    rows.extend(test_rows)
    settled_plain = summarise(test_rows, "0xDB=90 FANE=0")
    best_rpm = max([r["fanr"] for r in test_rows] + [best_rpm])
    if reason:
        abort_reason = reason

    if not abort_reason:
        fane_on = (orig_83 & ~FANE_BIT) | FANE_BIT
        log("")
        log(f"### 2. 0xDB={FAN_VALUE} + 0x83=0x{fane_on:02x} (FANE=1), 12 s")
        test_rows, reason = hold(12.0, "db90_fane1", fane_on, best_rpm)
        rows.extend(test_rows)
        settled_fane = summarise(test_rows, "0xDB=90 FANE=1")
        best_rpm = max([r["fanr"] for r in test_rows] + [best_rpm])
        if reason:
            abort_reason = reason

    if not abort_reason:
        log("")
        log(f"### 3. restore 0x83=0x{orig_83:02x}, 0xDB={FAN_VALUE}, 8 s")
        test_rows, reason = hold(8.0, "db90_restore", orig_83, best_rpm)
        rows.extend(test_rows)
        summarise(test_rows, "0xDB=90 FANE restored")
        if reason:
            abort_reason = reason

except BaseException as e:
    abort_reason = abort_reason or f"{type(e).__name__}: {e}"
    log(f"STOPPED: {abort_reason}")

finally:
    try:
        if orig_83 is not None:
            for _ in range(5):
                ec_write_byte(SERVER_0X83, orig_83)
                time.sleep(0.1)
                if ec_all()[0x83] == orig_83:
                    break
            log(f"finally 0x83=0x{ec_all()[0x83]:02x} (want 0x{orig_83:02x})")
    except Exception as e:
        log(f"finally 0x83 restore error: {type(e).__name__}: {e}")
    try:
        real = snap()["true_temp"]
        target = orig_db if orig_db is not None else 50
        if real is not None:
            target = max(target, int(round(real)))
        for _ in range(5):
            ec_write_byte(0xDB, target)
            time.sleep(0.15)
            rb = ec_all()[0xDB]
            log(f"finally 0xDB=0x{rb:02x} (want 0x{target:02x})")
            if rb == target:
                break
    except Exception as e:
        log(f"finally 0xDB restore error: {type(e).__name__}: {e}")
    try:
        log("final " + fmt(snap()))
    except Exception:
        pass
    if have_service:
        log("restarting hp14s-fan.service (auto)")
        subprocess.run(["systemctl", "start", "hp14s-fan.service"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

log("")
if abort_reason:
    log(f"RESULT: aborted: {abort_reason}")
elif settled_fane > settled_plain + 200:
    log(f"RESULT: FANE unlocks more RPM: {settled_plain:.0f} -> "
        f"{settled_fane:.0f}")
else:
    log(f"RESULT: FANE changes nothing ({settled_plain:.0f} vs "
        f"{settled_fane:.0f} RPM); 4200 is the ceiling")

with open(os.path.join(OUT, "samples.csv"), "w", newline="") as f:
    fields = ["t", "phase", "tz0", "k10", "gpu", "true_temp",
              "fanr", "r71", "r80", "r83", "rdb", "cdev", "ec"]
    for row in rows:
        if isinstance(row.get("cdev"), dict):
            row["cdev"] = " ".join(f"{k}={v}" for k, v in row["cdev"].items())
    w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
log(f"logs: {OUT}")
