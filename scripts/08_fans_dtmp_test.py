#!/usr/bin/env python3
"""Probe EC fan status 0x80 and the NBFC 0xDB write register, cautiously.

Part A (EC 0x80 = 2/3) is skipped by default because 0x80 is almost
certainly a status mirror. Part B writes EC 0xDB = 65/70/75 for 3 s each. 0xDB is DTMP (the ACPI _TMP
source) on this board, but it is also the write register in the NBFC HP
14-dk0xxx profile, so it may be the fan-loop input. Only values above the
current true temperature are used, then the original byte is restored.

Run as root (auto sudo). Writes only 0x80 and 0xDB, restores after every test
and in finally. Aborts on true CPU/GPU temp >= 75 C, RPM drop > 500 from
baseline, or RPM > 6000. tz0 is deliberately faked by the 0xDB test, so it is
never used for the abort decision.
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

OUT = os.path.join(PROJECT, "logs", time.strftime("%Y%m%d-%H%M%S") + "-fansdb")
os.makedirs(OUT, exist_ok=True)
LOG = os.path.join(OUT, "fansdb_test.log")

TEST_FANS = False  # 0x80 is almost certainly a status mirror
MAX_TRUE_TEMP = 75.0
MAX_RPM = 6000
RPM_DROP_ABORT = 500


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

log(f"=== HP EC 0x80/0xDB fan probe {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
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


T0 = time.monotonic()


def snap():
    ec = ec_all()
    h2 = h2_all()
    temps = {k: (read_temp(p) if p else None) for k, p in tpaths.items()}
    true = temps["k10"] if temps["k10"] is not None else temps["gpu"]
    return {
        "t": round(time.monotonic() - T0, 3),
        "tz0": temps["tz0"],
        "k10": temps["k10"],
        "gpu": temps["gpu"],
        "true_temp": true,
        "fanr": ec[0x7e] | (ec[0x7f] << 8),
        "r70": ec[0x70],
        "r71": ec[0x71],
        "r80": ec[0x80],
        "r83": ec[0x83],
        "r2c": ec[0x2c],
        "r2d": ec[0x2d],
        "r2e": ec[0x2e],
        "rdb": ec[0xdb],
        "ec": ec.hex(),
        "h2": h2.hex(),
    }


def fmt(s):
    return (f"fanr={s['fanr']} tz0={s['tz0']} k10={s['k10']} gpu={s['gpu']} "
            f"r71=0x{s['r71']:02x} r80=0x{s['r80']:02x} "
            f"rdb=0x{s['rdb']:02x}")


def safety_reason(s, base):
    if s["true_temp"] is not None and s["true_temp"] >= MAX_TRUE_TEMP:
        return f"true temp {s['true_temp']}C >= {MAX_TRUE_TEMP}C"
    if s["fanr"] < base["fanr"] - RPM_DROP_ABORT:
        return f"fan dropped {base['fanr']} -> {s['fanr']}"
    if s["fanr"] > MAX_RPM:
        return f"fan {s['fanr']} > {MAX_RPM}"
    return None


def hold(addr, val, seconds, phase):
    """Write val continuously for `seconds`, sampling every ~100 ms."""
    rows = []
    end = time.monotonic() + seconds
    prev_key = None
    while time.monotonic() < end:
        ec_write_byte(addr, val)
        s = snap()
        row = dict(s, phase=phase, written=val)
        rows.append(row)
        key = (s["fanr"], s["r71"], s["r80"], s["rdb"])
        if key != prev_key:
            log(f"{phase:9s} val={val:3d} " + fmt(s))
            prev_key = key
        reason = safety_reason(s, base)
        if reason:
            return rows, reason
        time.sleep(0.1)
    return rows, None


def restore(addr, orig, timeout=8.0):
    for _ in range(3):
        ec_write_byte(addr, orig)
        time.sleep(0.1)
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        s = snap()
        last = s
        fan_ok = abs(s["fanr"] - base["fanr"]) <= 150
        if addr == 0x80:
            value_ok = s["r80"] == orig
        else:
            value_ok = True  # EC may legitimately refresh DTMP immediately
        if fan_ok and value_ok:
            return True, s
        time.sleep(0.15)
    return False, last


def diff_bytes(a, b):
    if not a or not b:
        return []
    return [(i, a[i], b[i]) for i in range(min(len(a), len(b))) if a[i] != b[i]]


rows = []
abort_reason = None
base = None
orig_80 = None
orig_db = None
found_control = None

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
        if s["true_temp"] is not None and s["true_temp"] >= 72.0:
            raise RuntimeError(f"baseline already hot: {s['true_temp']}C")
        time.sleep(0.25)
    base = rows[-1]
    orig_80 = base["r80"]
    orig_db = base["rdb"]
    log(f"baseline fanr={base['fanr']} EC[0x80]=0x{orig_80:02x} "
        f"EC[0xDB]=0x{orig_db:02x}")

    # ---- Part A: FANS status byte 0x80 ----
    log("")
    log("--- Part A: EC 0x80 (FANS) writes ---")
    for val in ((2, 3) if TEST_FANS else ()):
        if val == orig_80:
            continue
        log(f"### write EC[0x80]=0x{val:02x} ({val}) for 2s")
        test_rows, reason = hold(0x80, val, 2.0, "fans")
        rows.extend(test_rows)
        fanrs = [r["fanr"] for r in test_rows]
        changed = any(abs(fr - base["fanr"]) > 80 for fr in fanrs)
        log(f"summary 0x80={val}: readback={sorted(set(r['r80'] for r in test_rows))} "
            f"fanr={min(fanrs)}..{max(fanrs)} fan_changed={changed}")
        if changed:
            found_control = f"0x80={val}"
            log(f"*** FAN EFFECT FROM 0x80={val} ***")
        ok, s = restore(0x80, orig_80)
        log(f"restore 0x80=0x{orig_80:02x}: ok={ok} " + fmt(s))
        if reason:
            abort_reason = reason
            break
        if not ok:
            abort_reason = "fan/status did not return after restoring 0x80"
            break
        if changed:
            break

    # ---- Part B: NBFC 0xDB write register ----
    if not abort_reason and not found_control:
        log("")
        log("--- Part B: EC 0xDB (DTMP / NBFC write reg) writes ---")
        true_now = base["true_temp"]
        if true_now is None:
            log("no true CPU/GPU temperature; skipping 0xDB test")
        else:
            for val in (65, 70, 75):
                pre = snap()
                true_now = pre["true_temp"]
                if true_now is not None and true_now >= 72.0:
                    abort_reason = f"pre-write true temp {true_now}C >= 72C"
                    break
                if true_now is not None and val <= true_now + 2:
                    log(f"skip 0xDB={val}: not safely above true temp {true_now}C")
                    continue
                log(f"### hold EC[0xDB]=0x{val:02x} ({val}) for 3s "
                    f"(true temp {true_now}C)")
                test_rows, reason = hold(0xDB, val, 3.0, "dtmp")
                rows.extend(test_rows)
                fanrs = [r["fanr"] for r in test_rows]
                tz0s = [r["tz0"] for r in test_rows if r["tz0"] is not None]
                true_max = max((r["true_temp"] for r in test_rows
                                if r["true_temp"] is not None), default=None)
                changed = any(abs(fr - base["fanr"]) > 80 for fr in fanrs)
                tracks = bool(tz0s) and max(abs(x - val) for x in tz0s) <= 2
                log(f"summary 0xDB={val}: readback={sorted(set(r['rdb'] for r in test_rows))} "
                    f"fanr={min(fanrs)}..{max(fanrs)} tz0={min(tz0s)}..{max(tz0s)} "
                    f"true_max={true_max} fan_changed={changed} tz0_tracks_write={tracks}")
                if changed:
                    found_control = f"0xDB={val}"
                    log(f"*** FAN EFFECT FROM 0xDB={val} ***")
                ok, s = restore(0xDB, orig_db, timeout=10.0)
                log(f"restore 0xDB=0x{orig_db:02x}: fan_ok={ok} " + fmt(s))
                if reason:
                    abort_reason = reason
                    break
                if not ok:
                    abort_reason = "fan did not return after restoring 0xDB"
                    break
                if changed and max(fanrs) > 4500:
                    log(f"0xDB={val} already produced {max(fanrs)} RPM; "
                        "skipping higher values")
                    break

except BaseException as e:
    abort_reason = abort_reason or f"{type(e).__name__}: {e}"
    log(f"STOPPED: {abort_reason}")
finally:
    try:
        if orig_80 is not None:
            for _ in range(3):
                ec_write_byte(0x80, orig_80)
                time.sleep(0.1)
                if ec_all()[0x80] == orig_80:
                    break
            log(f"finally 0x80=0x{ec_all()[0x80]:02x} (want 0x{orig_80:02x})")
        if orig_db is not None:
            for _ in range(5):
                ec_write_byte(0xDB, orig_db)
                time.sleep(0.15)
                rb = ec_all()[0xdb]
                log(f"finally 0xDB=0x{rb:02x} (want 0x{orig_db:02x})")
                if rb == orig_db:
                    break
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
    report.append(f"baseline fanr={base['fanr']} r80=0x{base['r80']:02x} "
                  f"rdb=0x{base['rdb']:02x} true_temp={base['true_temp']}")
for addr, label, vals in ((0x80, "fans", (2, 3)),
                          (0xDB, "dtmp", (65, 70, 75))):
    for val in vals:
        rs = [r for r in rows if r.get("phase") == label and r.get("written") == val]
        if not rs:
            continue
        fanrs = [r["fanr"] for r in rs]
        key = "r80" if addr == 0x80 else "rdb"
        report.append(
            f"0x{addr:02x}={val}: readback={sorted(set(r[key] for r in rs))} "
            f"fanr={min(fanrs)}..{max(fanrs)} "
            f"fan_changed={any(abs(x - base['fanr']) > 80 for x in fanrs)} "
            f"tz0={min(r['tz0'] for r in rs if r['tz0'] is not None)}.."
            f"{max(r['tz0'] for r in rs if r['tz0'] is not None)}")
report.append(f"found_control={found_control}")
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
