#!/usr/bin/env python3
"""Cautious fan-control probe: ACPI _SCP and EC register 0x2c (nbfc HP 15s-eq).

Run as root. Writes only ACPI _SCP and EC byte 0x2c (with restore after every
value). Never writes 0xdb or any battery/BPST zone. Aborts on fan RPM change
or high temperature, and always restores original values in finally.
"""
import glob
import os
import subprocess
import sys
import time

PROJECT = "/home/shidqifa/Documents/hp14s-fancontrol"
MOD = os.path.join(PROJECT, "tools/diag/hp14s_diag.ko")

if os.geteuid() != 0:
    sys.exit(f"ERROR: run as root: sudo python3 {__file__}")

OUT = os.path.join(PROJECT, "logs", time.strftime("%Y%m%d-%H%M%S") + "-ec2c")
os.makedirs(OUT, exist_ok=True)
LOG = os.path.join(OUT, "ec2c_test.log")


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


def acpi_call(cmd):
    try:
        with open("/proc/acpi/call", "w") as f:
            f.write(cmd + "\n")
        res = open("/proc/acpi/call").read().strip()
        return res
    except Exception as e:
        return f"ERROR: {e}"


log(f"=== HP fan probe SCP/EC 0x2c {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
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


def ec_read_all():
    return os.pread(fd_ec, 256, 0)


def h2_read_all():
    return os.pread(fd_h2, 256, 0)


def ec_write_byte(addr, val):
    os.lseek(fd_ec, addr, os.SEEK_SET)
    n = os.write(fd_ec, bytes([val]))
    return n


def ec_read_byte(addr):
    b = ec_read_all()
    return b[addr]


def snap():
    ec = ec_read_all()
    h2 = h2_read_all()
    temps = {k: read_temp(p) if p else None for k, p in tpaths.items()}
    return {
        "ec": ec,
        "h2": h2,
        "temps": temps,
        "fanr": ec[0x7e] | (ec[0x7f] << 8),
        "r2c": ec[0x2c],
        "r2e": ec[0x2e],
        "r70": ec[0x70],
        "r71": ec[0x71],
        "r80": ec[0x80],
        "r83": ec[0x83],
        "rf6": ec[0xf6],
    }


def fmt(s):
    t = s["temps"]
    return (f"fanr={s['fanr']} tz0={t['tz0']} k10={t['k10']} gpu={t['gpu']} "
            f"r2c=0x{s['r2c']:02x} r2e=0x{s['r2e']:02x} r70=0x{s['r70']:02x} "
            f"r71=0x{s['r71']:02x} r80=0x{s['r80']:02x} "
            f"r83=0x{s['r83']:02x} rf6=0x{s['rf6']:02x}")


def diff_bytes(a, b, ignore=()):
    return [(i, a[i], b[i]) for i in range(min(len(a), len(b)))
            if a[i] != b[i] and i not in ignore]


def sample(label, seconds, base, abort_rpm_change=True):
    rows = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        s = snap()
        rows.append(s)
        log(f"{label:18s} " + fmt(s))
        if abort_rpm_change and abs(s["fanr"] - base["fanr"]) > 80:
            log(f"ABORT: fan RPM changed {base['fanr']} -> {s['fanr']}")
            break
        hottest = max(v for v in s["temps"].values() if v is not None)
        if hottest >= 75.0:
            log(f"ABORT: temperature {hottest}C >= 75C")
            break
        time.sleep(0.25)
    return rows


orig = snap()
base = orig
orig_2c = orig["r2c"]
log("baseline " + fmt(base))

# ---- ACPI _SCP tests ----
log("")
log("--- ACPI _SCP cooling policy tests ---")
orig_scp = (orig["rf6"] & 1)
log(f"original SCP bit (EC 0xf6 bit0)={orig_scp}")
if os.path.exists("/proc/acpi/call"):
    for val in (0, 1):
        log(f"### _SCP {val}")
        res = acpi_call(f"\\_TZ.TZ0._SCP {val}")
        log(f"_SCP {val} call returned: {res}")
        time.sleep(0.2)
        s = snap()
        log(f"after _SCP {val}: " + fmt(s))
        sample(f"scp_{val}", 2.0, base, abort_rpm_change=True)
    log(f"restore _SCP {orig_scp}")
    res = acpi_call(f"\\_TZ.TZ0._SCP {orig_scp}")
    log(f"_SCP restore returned: {res}")
    time.sleep(0.2)
    log("after restore: " + fmt(snap()))
else:
    log("/proc/acpi/call not present; skipping _SCP tests")

# ---- EC 0x2c tests ----
log("")
log("--- EC 0x2c write tests (nbfc HP 15s-eq2/eq3 profile) ---")
log(f"original EC[0x2c]=0x{orig_2c:02x} EC[0x2e]=0x{orig["r2e"]:02x}")
stop_writes = False
try:
    for val in (0x08, 0x14, 0x3c, 0x64):
        if stop_writes:
            break
        log(f"### write EC[0x2c]=0x{val:02x} ({val})")
        ec_write_byte(0x2c, val)
        time.sleep(0.1)
        s = snap()
        log(f"readback EC[0x2c]=0x{s['r2c']:02x} EC[0x2e]=0x{s['r2e']:02x} " + fmt(s))
        rows = sample(f"ec2c_{val:02x}", 3.0, base, abort_rpm_change=False)
        maxfan = max(x["fanr"] for x in rows)
        minfan = min(x["fanr"] for x in rows)
        hottest = max(v for x in rows for v in x["temps"].values()
                      if v is not None)
        log(f"summary val=0x{val:02x}: fanr {minfan}..{maxfan} "
            f"max_temp={hottest} readback=0x{rows[-1]['r2c']:02x} "
            f"r2e=0x{rows[-1]['r2e']:02x}")
        # restore after each value
        ec_write_byte(0x2c, orig_2c)
        time.sleep(0.1)
        r = snap()
        log(f"restored EC[0x2c]=0x{r['r2c']:02x} " + fmt(r))
        if abs(maxfan - base["fanr"]) > 80 or abs(minfan - base["fanr"]) > 80:
            log("FAN RPM CHANGED - stopping further EC writes")
            stop_writes = True
        if hottest >= 75.0:
            log("HIGH TEMP - stopping further EC writes")
            stop_writes = True
    # Also test keeping 0x2c=0x08 then writing 0x64 while bit set? No: simple
    # bitfield test with 0x0c/0x1c (bit3 set variants) only if no RPM change.
    if not stop_writes:
        for val in (0x0c, 0x6c):
            log(f"### write EC[0x2c]=0x{val:02x} ({val}) [bit3 variant]")
            ec_write_byte(0x2c, val)
            time.sleep(0.1)
            log("readback " + fmt(snap()))
            rows = sample(f"ec2c_{val:02x}", 2.0, base, abort_rpm_change=False)
            maxfan = max(x["fanr"] for x in rows)
            minfan = min(x["fanr"] for x in rows)
            log(f"summary val=0x{val:02x}: fanr {minfan}..{maxfan} "
                f"readback=0x{rows[-1]['r2c']:02x} r2e=0x{rows[-1]['r2e']:02x}")
            ec_write_byte(0x2c, orig_2c)
            time.sleep(0.1)
            log(f"restored EC[0x2c]=0x{snap()['r2c']:02x}")
            if abs(maxfan - base["fanr"]) > 80 or abs(minfan - base["fanr"]) > 80:
                log("FAN RPM CHANGED - stopping further EC writes")
                break
finally:
    try:
        ec_write_byte(0x2c, orig_2c)
        log(f"finally restore EC[0x2c]=0x{orig_2c:02x} -> readback "
            f"0x{ec_read_byte(0x2c):02x}")
    except Exception as e:
        log(f"finally restore EC[0x2c] error: {e}")
    try:
        acpi_call(f"\\_TZ.TZ0._SCP {orig_scp}")
    except Exception as e:
        log(f"finally restore SCP error: {e}")
    final = snap()
    log("final " + fmt(final))
    log("final EC diffs vs baseline: " + " ".join(
        f"[0x{i:02x}] {a:02x}->{b:02x}"
        for i, a, b in diff_bytes(base["ec"], final["ec"])))
    # Save dumps
    for name, data in (("ec_baseline", base["ec"]), ("ec_final", final["ec"]),
                       ("h2_baseline", base["h2"]), ("h2_final", final["h2"])):
        with open(os.path.join(OUT, name + ".hex"), "w") as f:
            f.write(data.hex() + "\n")
    try:
        os.close(fd_ec)
        os.close(fd_h2)
    except Exception:
        pass
    subprocess.run(["rmmod", "hp14s_diag"], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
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
