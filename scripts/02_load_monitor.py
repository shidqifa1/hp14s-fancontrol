#!/usr/bin/env python3
"""Monitor EC/H2RM fan registers while the CPU is loaded and unloaded.

Read-only: does not write to EC/H2RM, hwmon, or ACPI.
Run as root because /dev/hp14s_ec and /dev/hp14s_h2rm are 0600.
"""
import csv
import glob
import os
import shutil
import signal
import subprocess
import sys
import time

PROJECT = "/home/shidqifa/Documents/hp14s-fancontrol"
MOD = os.path.join(PROJECT, "tools/diag/hp14s_diag.ko")

if os.geteuid() != 0:
    sys.exit(f"ERROR: run as root: sudo python3 {__file__}")

out = os.path.join(PROJECT, "logs", time.strftime("%Y%m%d-%H%M%S") + "-load")
os.makedirs(out, exist_ok=True)
log_path = os.path.join(out, "load_monitor.log")


def log(msg=""):
    print(msg, flush=True)
    with open(log_path, "a") as f:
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


def pread256(fd):
    try:
        b = os.pread(fd, 256, 0)
        return b if len(b) == 256 else None
    except OSError:
        return None


log(f"=== HP 14s fan load monitor {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
try:
    subprocess.run(["insmod", MOD], check=True)
except subprocess.CalledProcessError:
    log("ERROR: insmod failed")
    sys.exit(1)

fd_ec = os.open("/dev/hp14s_ec", os.O_RDONLY)
fd_h2 = os.open("/dev/hp14s_h2rm", os.O_RDONLY)

hw_k10 = find_hwmon("k10temp")
hw_gpu = find_hwmon("amdgpu")
hw_nvme = find_hwmon("nvme")
tz0 = "/sys/class/thermal/thermal_zone0/temp"
paths = {
    "tz0": tz0,
    "k10": os.path.join(hw_k10, "temp1_input") if hw_k10 else "",
    "gpu": os.path.join(hw_gpu, "temp1_input") if hw_gpu else "",
    "nvme": os.path.join(hw_nvme, "temp1_input") if hw_nvme else "",
}
log(f"hwmon: k10={hw_k10} gpu={hw_gpu} nvme={hw_nvme}")

load_procs = []


def cleanup():
    for p in load_procs:
        if p.poll() is None:
            p.terminate()
    for p in load_procs:
        try:
            p.wait(timeout=2)
        except Exception:
            p.kill()
    load_procs.clear()


def start_load():
    n = os.cpu_count() or 2
    log(f"Starting CPU load on {n} workers")
    for _ in range(n):
        load_procs.append(subprocess.Popen(
            ["yes"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))


def stop_load():
    if load_procs:
        log("Stopping CPU load")
    cleanup()


rows = []
t0 = time.monotonic()


def sample(phase):
    ec = pread256(fd_ec)
    h2 = pread256(fd_h2)
    if ec is None or h2 is None:
        log("WARNING: short EC/H2RM read")
    fanr = (ec[0x7e] | (ec[0x7f] << 8)) if ec else None
    row = {
        "t": round(time.monotonic() - t0, 2),
        "phase": phase,
        "tz0": read_temp(paths["tz0"]),
        "k10": read_temp(paths["k10"]) if paths["k10"] else None,
        "gpu": read_temp(paths["gpu"]) if paths["gpu"] else None,
        "nvme": read_temp(paths["nvme"]) if paths["nvme"] else None,
        "fanr": fanr,
        "ec": ec.hex() if ec else "",
        "h2": h2.hex() if h2 else "",
    }
    rows.append(row)
    return row


def run_phase(phase, seconds, do_load=False, abort_temp=None):
    log(f"--- phase {phase}: {seconds}s load={do_load} ---")
    if do_load:
        start_load()
    end = time.monotonic() + seconds
    last_log = 0.0
    try:
        while time.monotonic() < end:
            r = sample(phase)
            now = time.monotonic()
            if now - last_log >= 1.0:
                ec = bytes.fromhex(r["ec"]) if r["ec"] else b"\0" * 256
                log(f"t={r['t']:6.1f}s {phase:8s} tz0={r['tz0']} "
                    f"k10={r['k10']} gpu={r['gpu']} nvme={r['nvme']} "
                    f"fanr=0x{r['fanr'] or 0:04x}({r['fanr']}) "
                    f"r71=0x{ec[0x71]:02x} r80=0x{ec[0x80]:02x} "
                    f"r83=0x{ec[0x83]:02x} r2c=0x{ec[0x2c]:02x} "
                    f"r2e=0x{ec[0x2e]:02x}")
                last_log = now
            if do_load and abort_temp is not None:
                hottest = max(x for x in (r["k10"], r["gpu"], r["tz0"])
                              if x is not None)
                if hottest >= abort_temp:
                    log(f"ABORT load: temperature {hottest}C >= {abort_temp}C")
                    break
            time.sleep(0.25)
    finally:
        if do_load:
            stop_load()
        sample(phase + "_end")


try:
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(1))
    run_phase("idle_pre", 5)
    run_phase("load", 60, do_load=True, abort_temp=86.0)
    run_phase("cooldown", 30)
finally:
    cleanup()
    os.close(fd_ec)
    os.close(fd_h2)
    subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)

# Save CSV
csv_path = os.path.join(out, "samples.csv")
with open(csv_path, "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
    w.writeheader()
    w.writerows(rows)

# Analysis
report = []
report.append(f"samples: {len(rows)}")
report.append("")
report.append("=== fanr summary ===")
fanrcount = {}
for r in rows:
    fanrcount.setdefault(r["fanr"], []).append(r)
for fanr in sorted(fanrcount, key=lambda x: (x is None, x)):
    rs = fanrcount[fanr]
    ec = bytes.fromhex(rs[0]["ec"])
    k10s = [x["k10"] for x in rs if x["k10"] is not None]
    report.append(
        f"fanr=0x{fanr:04x} ({fanr:4d} rpm) n={len(rs):3d} "
        f"k10={min(k10s):.1f}..{max(k10s):.1f}C "
        f"r71=0x{ec[0x71]:02x} r80=0x{ec[0x80]:02x} r83=0x{ec[0x83]:02x} "
        f"r2c=0x{ec[0x2c]:02x} r2e=0x{ec[0x2e]:02x}")

report.append("")
report.append("=== changed EC offsets and relation to fanr ===")
ecs = [bytes.fromhex(r["ec"]) for r in rows if r["ec"]]
fanrs = [r["fanr"] for r in rows if r["ec"]]
changed = []
for off in range(256):
    vals = [e[off] for e in ecs]
    if len(set(vals)) > 1:
        changed.append(off)
report.append(f"changed offsets ({len(changed)}): " +
              " ".join(f"0x{x:02x}" for x in changed))

# Pearson correlation with fanr for each changed offset
def pearson(xs, ys):
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = sum((x - mx) ** 2 for x in xs) ** 0.5
    dy = sum((y - my) ** 2 for y in ys) ** 0.5
    return num / (dx * dy) if dx and dy else 0.0

for off in changed:
    vals = [e[off] for e in ecs]
    corr = pearson(vals, fanrs)
    if abs(corr) >= 0.4:
        mapping = {}
        for v, fr in zip(vals, fanrs):
            if fr is not None:
                mapping.setdefault(fr, set()).add(v)
        pretty = "; ".join(
            f"{fr}:{sorted(vs)}" for fr, vs in sorted(mapping.items()))
        report.append(f"offset 0x{off:02x} corr={corr:+.2f} fanr->vals {pretty}")

report.append("")
report.append("=== key offsets unique values by phase ===")
for phase in ("idle_pre", "load", "load_end", "cooldown", "cooldown_end"):
    rs = [r for r in rows if r["phase"] == phase and r["ec"]]
    if not rs:
        continue
    ecs_p = [bytes.fromhex(r["ec"]) for r in rs]
    for off in (0x2c, 0x2e, 0x71, 0x7e, 0x7f, 0x80, 0x81, 0x82, 0x83,
                0x84, 0xda, 0xdb, 0xdc, 0xf0, 0xf1, 0xf3):
        vals = sorted(set(e[off] for e in ecs_p))
        report.append(f"{phase:12s} 0x{off:02x}: " +
                      " ".join(f"0x{v:02x}" for v in vals))
report.append("")
report.append("=== full changed-offset range values ===")
for off in changed:
    vals = [e[off] for e in ecs]
    report.append(f"0x{off:02x}: min=0x{min(vals):02x} max=0x{max(vals):02x} "
                  f"unique={len(set(vals))}")

with open(os.path.join(out, "report.txt"), "w") as f:
    f.write("\n".join(report) + "\n")
log("")
log("\n".join(report))
log(f"DONE. Logs: {out}")

# Make logs readable by the normal user
for root, dirs, files in os.walk(out):
    for n in [root] + [os.path.join(root, o) for o in dirs + files]:
        try:
            os.chown(n, 1000, 1000)
        except OSError:
            pass
