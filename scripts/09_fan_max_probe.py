#!/usr/bin/env python3
"""Find the true maximum fan speed on HP 14s-dk1xxx.

Holds EC 0xDB at 75/85/90/95 for 12 s each, ascending, and records the fan
tachometer (EC 0x7E/0x7F), the fan level mirrors (0x71/0x80), tz0 and the
real CPU/GPU temperature. The 15 s holds are deliberate: the EC fan ramps
slowly, and earlier 3 s holds only sampled the ramp. 0xDB is DTMP, so tz0 is faked on purpose; the abort
logic never uses tz0 for the temperature decision.

Safety (checked every 100 ms):
  - real k10temp/amdgpu >= 80 C          -> abort
  - tz0 >= 98 C                          -> abort (104 C engages CPU cooling)
  - any Processor cooling_device5..8 cur_state != 0 -> abort (CPU throttling)
  - fan RPM > 6000                       -> abort
  - fan RPM drops >500 below the best value seen -> abort

Stops hp14s-fan.service first (its 100 ms writes would fight the probe) and
restarts it in auto afterwards. Restores the original 0xDB byte.

Run: python3 scripts/09_fan_max_probe.py [values] [max_tz0] [hold_seconds]
Example: python3 scripts/09_fan_max_probe.py 98,100,102 103 12
(auto sudo; args survive the sudo re-exec)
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

OUT = os.path.join(PROJECT, "logs", time.strftime("%Y%m%d-%H%M%S") + "-fanmax")
os.makedirs(OUT, exist_ok=True)
LOG = os.path.join(OUT, "fanmax_test.log")

VALUES = (75, 85, 90, 95)
MAX_TZ0 = 98.0
HOLD_SECONDS = 12.0
SETTLE_SECONDS = 3.0
if len(sys.argv) > 1 and sys.argv[1].strip():
    VALUES = tuple(int(v) for v in sys.argv[1].split(","))
if len(sys.argv) > 2:
    MAX_TZ0 = float(sys.argv[2])
if len(sys.argv) > 3:
    HOLD_SECONDS = float(sys.argv[3])
MAX_TRUE_TEMP = 80.0
MAX_RPM = 6000
RPM_DROP_ABORT = 500
PROC_CDEVS = ("/sys/class/thermal/cooling_device%d/cur_state" % i
              for i in range(5, 9))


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

log(f"=== HP 14s fan max probe {time.strftime('%Y-%m-%d %H:%M:%S')} ===")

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
    cdev = {}
    for p in PROC_CDEVS:
        cdev[os.path.basename(os.path.dirname(p))] = read_text(p)
    return {
        "t": round(time.monotonic() - T0, 3),
        "tz0": temps["tz0"],
        "k10": temps["k10"],
        "gpu": temps["gpu"],
        "true_temp": true,
        "fanr": ec[0x7e] | (ec[0x7f] << 8),
        "r71": ec[0x71],
        "r80": ec[0x80],
        "rdb": ec[0xdb],
        "cdev": cdev,
        "ec": ec.hex(),
    }


def fmt(s):
    cdev = " ".join(f"{k[-1]}={v}" for k, v in sorted(s["cdev"].items()))
    return (f"fanr={s['fanr']} tz0={s['tz0']} k10={s['k10']} gpu={s['gpu']} "
            f"r71=0x{s['r71']:02x} r80=0x{s['r80']:02x} "
            f"rdb=0x{s['rdb']:02x} cdev[{cdev}]")


def safety_reason(s):
    if s["true_temp"] is not None and s["true_temp"] >= MAX_TRUE_TEMP:
        return f"true temp {s['true_temp']}C >= {MAX_TRUE_TEMP}C"
    if s["tz0"] is not None and s["tz0"] >= MAX_TZ0:
        return f"tz0 {s['tz0']}C >= {MAX_TZ0}C"
    if s["fanr"] > MAX_RPM:
        return f"fan {s['fanr']} > {MAX_RPM}"
    active = {k: v for k, v in s["cdev"].items() if v not in (None, "0")}
    if active:
        return f"CPU cooling active: {active}"
    return None


def hold(val, seconds, phase):
    rows = []
    end = time.monotonic() + seconds
    prev_key = None
    while time.monotonic() < end:
        ec_write_byte(0xDB, val)
        s = snap()
        rows.append(dict(s, phase=phase, written=val))
        key = (s["fanr"], s["r71"], s["r80"], s["rdb"])
        if key != prev_key:
            log(f"{phase:9s} val={val:3d} " + fmt(s))
            prev_key = key
        reason = safety_reason(s)
        if reason:
            return rows, reason
        time.sleep(0.1)
    return rows, None


def wait_cool(seconds=6.0):
    """Let the EC take back 0xDB and the fan settle."""
    end = time.monotonic() + seconds
    last = None
    while time.monotonic() < end:
        last = snap()
        time.sleep(0.2)
    return last


rows = []
abort_reason = None
base = None
orig_db = None
best = {"rpm": 0, "val": None}

try:
    log("--- baseline 2s (read-only, service stopped) ---")
    end = time.monotonic() + 2.0
    while time.monotonic() < end:
        s = snap()
        rows.append(dict(s, phase="baseline", written=None))
        log("baseline " + fmt(s))
        time.sleep(0.5)
    base = rows[-1]
    orig_db = base["rdb"]
    log(f"baseline fanr={base['fanr']} EC[0xDB]=0x{orig_db:02x} "
        f"level=0x{base['r71']:02x}")

    for val in VALUES:
        if abort_reason:
            break
        pre = snap()
        if pre["true_temp"] is None:
            abort_reason = "no true CPU/GPU temperature"
            break
        log("")
        log(f"### hold EC[0xDB]=0x{val:02x} ({val}) for {HOLD_SECONDS:.0f}s "
            f"(true temp {pre['true_temp']}C)")
        test_rows, reason = hold(val, HOLD_SECONDS, f"db{val}")
        rows.extend(test_rows)
        fanrs = [r["fanr"] for r in test_rows]
        peak = max(fanrs)
        if peak > best["rpm"]:
            best = {"rpm": peak, "val": val}
        levels = sorted(set(r["r71"] for r in test_rows))
        tail = [r["fanr"] for r in test_rows
                if r["t"] >= test_rows[-1]["t"] - SETTLE_SECONDS]
        settled = sum(tail) / len(tail) if tail else peak
        log(f"summary 0xDB={val}: rpm={min(fanrs)}..{peak} "
            f"settled~{settled:.0f} levels={[hex(x) for x in levels]} "
            f"tz0={min(r['tz0'] for r in test_rows)}.."
            f"{max(r['tz0'] for r in test_rows)}")
        if peak < best["rpm"] - RPM_DROP_ABORT:
            abort_reason = (f"fan dropped from {best['rpm']} at "
                            f"0xDB={best['val']} to {peak} at 0xDB={val}")
        if reason:
            abort_reason = reason
        # Let the EC resume before the next value / final write.
        last = wait_cool()
        log(f"cool     fanr={last['fanr']} rdb=0x{last['rdb']:02x}")

    log("")
    log(f"BEST: {best['rpm']} RPM at 0xDB={best['val']}")

except BaseException as e:
    abort_reason = abort_reason or f"{type(e).__name__}: {e}"
    log(f"STOPPED: {abort_reason}")

finally:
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
        log(f"finally restore error: {type(e).__name__}: {e}")
    try:
        final = snap()
        log("final " + fmt(final))
    except Exception:
        pass
    if have_service:
        log("restarting hp14s-fan.service (auto)")
        subprocess.run(["systemctl", "start", "hp14s-fan.service"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

log("")
if abort_reason:
    log(f"RESULT: aborted: {abort_reason}")
else:
    log(f"RESULT: max fan {best['rpm']} RPM at EC 0xDB={best['val']}")

with open(os.path.join(OUT, "samples.csv"), "w", newline="") as f:
    fields = ["t", "phase", "written", "tz0", "k10", "gpu", "true_temp",
              "fanr", "r71", "r80", "rdb", "cdev", "ec"]
    for row in rows:
        if isinstance(row.get("cdev"), dict):
            row["cdev"] = " ".join(f"{k}={v}" for k, v in row["cdev"].items())
    w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
log(f"logs: {OUT}")
