#!/usr/bin/env python3
"""Try to trigger the EC's natural fan ramp by raising CPU frequency cap.

Run as root. Read-only on EC/H2RM. Temporarily sets CPU scaling_max_freq to
cpuinfo_max_freq (2400 MHz) and performance governor, then restores original
settings and stops load in finally. Aborts load if hottest temp >= 78 C.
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

OUT = os.path.join(PROJECT, "logs", time.strftime("%Y%m%d-%H%M%S") + "-ramp")
os.makedirs(OUT, exist_ok=True)
LOG = os.path.join(OUT, "ramp_test.log")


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


def write_text(path, value):
    try:
        with open(path, "w") as f:
            f.write(str(value))
        return True
    except Exception as e:
        log(f"WARN: write {path}={value} failed: {e}")
        return False


log(f"=== HP fan natural ramp test {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
subprocess.run(["insmod", MOD], check=True)

fd_ec = os.open("/dev/hp14s_ec", os.O_RDONLY)
fd_h2 = os.open("/dev/hp14s_h2rm", os.O_RDONLY)

hw_k10 = find_hwmon("k10temp")
hw_gpu = find_hwmon("amdgpu")
tpaths = {
    "tz0": "/sys/class/thermal/thermal_zone0/temp",
    "k10": os.path.join(hw_k10, "temp1_input") if hw_k10 else "",
    "gpu": os.path.join(hw_gpu, "temp1_input") if hw_gpu else "",
}

cpu_dir = "/sys/devices/system/cpu/cpu0/cpufreq"
orig_scale = {}
cpus = sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq"))
log(f"cpufreq dirs: {[os.path.dirname(p) for p in cpus]}")
for c in cpus:
    name = os.path.basename(os.path.dirname(c))
    orig_scale[name] = {
        "governor": read_text(os.path.join(c, "scaling_governor")),
        "max": read_text(os.path.join(c, "scaling_max_freq")),
        "min": read_text(os.path.join(c, "scaling_min_freq")),
    }
log(f"original cpufreq: {orig_scale}")
cpuinfo_max = read_text(os.path.join(cpu_dir, "cpuinfo_max_freq"))
log(f"cpuinfo_max_freq={cpuinfo_max}")

load_procs = []


def cleanup_load():
    for p in load_procs:
        if p.poll() is None:
            p.terminate()
    for p in load_procs:
        try:
            p.wait(timeout=2)
        except Exception:
            p.kill()
    load_procs.clear()


def restore_cpu():
    for name, val in orig_scale.items():
        c = f"/sys/devices/system/cpu/{name}/cpufreq"
        if val.get("governor") is not None:
            write_text(os.path.join(c, "scaling_governor"), val["governor"])
        if val.get("max") is not None:
            write_text(os.path.join(c, "scaling_max_freq"), val["max"])
        if val.get("min") is not None:
            write_text(os.path.join(c, "scaling_min_freq"), val["min"])


rows = []
t0 = time.monotonic()


def sample(phase):
    ec = os.pread(fd_ec, 256, 0)
    h2 = os.pread(fd_h2, 256, 0)
    temps = {}
    for k, p in tpaths.items():
        temps[k] = read_temp(p) if p else None
    cur = None
    try:
        cur = int(open(os.path.join(cpu_dir, "scaling_cur_freq")).read().strip())
    except Exception:
        pass
    row = {
        "t": round(time.monotonic() - t0, 2),
        "phase": phase,
        "tz0": temps["tz0"],
        "k10": temps["k10"],
        "gpu": temps["gpu"],
        "cpu_khz": cur,
        "fanr": ec[0x7e] | (ec[0x7f] << 8),
        "r70": ec[0x70],
        "r71": ec[0x71],
        "r80": ec[0x80],
        "r83": ec[0x83],
        "ec": ec.hex(),
        "h2": h2.hex(),
    }
    rows.append(row)
    return row


def hottest(row):
    vals = [row["tz0"], row["k10"], row["gpu"]]
    return max(v for v in vals if v is not None)


try:
    log("--- baseline 2s ---")
    b_end = time.monotonic() + 2.0
    while time.monotonic() < b_end:
        r = sample("baseline")
        log(f"t={r['t']:6.1f} baseline tz0={r['tz0']} k10={r['k10']} "
            f"gpu={r['gpu']} cpu={r['cpu_khz']} fanr={r['fanr']} "
            f"r71=0x{r['r71']:02x} r80=0x{r['r80']:02x} r83=0x{r['r83']:02x}")
        time.sleep(0.25)
    base = rows[-1]

    log(f"--- raise scaling_max to {cpuinfo_max} and performance governor ---")
    for c in cpus:
        write_text(os.path.join(c, "scaling_max_freq"), cpuinfo_max)
        write_text(os.path.join(c, "scaling_governor"), "performance")
    log("after raise: " + str({os.path.basename(os.path.dirname(c)):
                               (read_text(os.path.join(c, "scaling_governor")),
                                read_text(os.path.join(c, "scaling_max_freq")))
                               for c in cpus}))

    n = os.cpu_count() or 2
    log(f"--- start loaded phase ({n} workers), max 120s, abort 78C ---")
    for _ in range(n):
        load_procs.append(subprocess.Popen(
            ["yes"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    fan_changed_at = None
    last_log = 0.0
    end = time.monotonic() + 120.0
    while time.monotonic() < end:
        r = sample("load")
        now = time.monotonic()
        if r["fanr"] != base["fanr"] and fan_changed_at is None:
            fan_changed_at = r["t"]
            log(f"*** FAN RPM CHANGED at t={r['t']}: "
                f"{base['fanr']} -> {r['fanr']} ***")
        if now - last_log >= 1.0:
            log(f"t={r['t']:6.1f} load tz0={r['tz0']} k10={r['k10']} "
                f"gpu={r['gpu']} cpu={r['cpu_khz']} fanr={r['fanr']} "
                f"r71=0x{r['r71']:02x} r80=0x{r['r80']:02x} "
                f"r83=0x{r['r83']:02x}")
            last_log = now
        h = hottest(r)
        if h >= 78.0:
            log(f"ABORT load: hottest {h}C >= 78C at t={r['t']}")
            break
        time.sleep(0.25)

    cleanup_load()
    log("--- cooldown 8s ---")
    c_end = time.monotonic() + 8.0
    while time.monotonic() < c_end:
        r = sample("cooldown")
        log(f"t={r['t']:6.1f} cooldown tz0={r['tz0']} k10={r['k10']} "
            f"gpu={r['gpu']} cpu={r['cpu_khz']} fanr={r['fanr']} "
            f"r71=0x{r['r71']:02x} r80=0x{r['r80']:02x} r83=0x{r['r83']:02x}")
        time.sleep(0.5)
finally:
    cleanup_load()
    restore_cpu()
    final = sample("final")
    log(f"final tz0={final['tz0']} k10={final['k10']} gpu={final['gpu']} "
        f"cpu={final['cpu_khz']} fanr={final['fanr']} "
        f"r71=0x{final['r71']:02x} r80=0x{final['r80']:02x} "
        f"r83=0x{final['r83']:02x}")
    log("restored cpufreq: " + str({os.path.basename(os.path.dirname(c)):
                                   (read_text(os.path.join(c, "scaling_governor")),
                                    read_text(os.path.join(c, "scaling_max_freq")))
                                   for c in cpus}))
    try:
        os.close(fd_ec)
        os.close(fd_h2)
    except Exception:
        pass
    subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)

# --- analysis ---
if rows:
    with open(os.path.join(OUT, "samples.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

report = []
report.append(f"samples={len(rows)}")
ecs = [bytes.fromhex(r["ec"]) for r in rows]
fanrs = [r["fanr"] for r in rows]
report.append(f"fanr values: {sorted(set(fanrs))}")
report.append(f"max k10={max(r['k10'] for r in rows if r['k10'] is not None)}")
report.append(f"max tz0={max(r['tz0'] for r in rows if r['tz0'] is not None)}")
report.append(f"max gpu={max(r['gpu'] for r in rows if r['gpu'] is not None)}")
report.append(f"max cpu_khz={max(r['cpu_khz'] for r in rows if r['cpu_khz'] is not None)}")

changed = []
for off in range(256):
    vals = [e[off] for e in ecs]
    if len(set(vals)) > 1:
        changed.append(off)
report.append(f"changed offsets ({len(changed)}): " +
              " ".join(f"0x{x:02x}" for x in changed))
report.append("")


def pearson(xs, ys):
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = sum((x - mx) ** 2 for x in xs) ** 0.5
    dy = sum((y - my) ** 2 for y in ys) ** 0.5
    return num / (dx * dy) if dx and dy else 0.0


report.append("=== changed offsets summary ===")
for off in changed:
    vals = [e[off] for e in ecs]
    corr = pearson(vals, fanrs)
    report.append(f"0x{off:02x}: min=0x{min(vals):02x} max=0x{max(vals):02x} "
                  f"unique={len(set(vals))} corr_fanr={corr:+.2f} "
                  f"values={sorted(set(vals))[:12]}")

report.append("")
report.append("=== key offsets by fanr ===")
for fr in sorted(set(fanrs)):
    rs = [r for r in rows if r["fanr"] == fr]
    e = bytes.fromhex(rs[0]["ec"])
    ts = [r["k10"] for r in rs if r["k10"] is not None]
    report.append(f"fanr={fr} n={len(rs)} k10={min(ts):.2f}..{max(ts):.2f} "
                  f"r70=0x{e[0x70]:02x} r71=0x{e[0x71]:02x} "
                  f"r80=0x{e[0x80]:02x} r82=0x{e[0x82]:02x} "
                  f"r83=0x{e[0x83]:02x}")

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
