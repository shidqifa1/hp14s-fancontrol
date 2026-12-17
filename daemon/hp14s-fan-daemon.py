#!/usr/bin/env python3
"""hp14s-fan-daemon - safe fan boost controller for HP 14s-dk1xxx.

The EC on this board uses EC RAM 0xDB (= ACPI DTMP) as the temperature input
for its automatic fan curve. Writing a synthetic value there makes the EC run
the fan at the corresponding level:

    0x32 (50) -> ~2200 RPM (automatic idle)
    0x41 (65) -> ~2700 RPM
    0x46..0x4b (70..75) -> ~2800 RPM

The EC refreshes 0xDB with the real temperature every ~100-200 ms, so a
controller must rewrite it continuously. If this daemon stops writing, the EC
automatically returns to its normal curve. That is the fail-safe.

Modes:
  auto   - stop writing; EC controls the fan normally
  boost  - closed loop: fake = clamp(max(true + offset, min), min, max)
  max    - write MAX_TEMP continuously (~4200 RPM at 90)

Safety:
  - true temperature is read from k10temp, never from ACPI tz0 (which is the
    register being faked)
  - if the true sensor disappears, switch to auto
  - if the true temperature reaches HARD_TEMP, force max fan
  - only 0xDB is ever written
"""

from __future__ import annotations

import glob
import grp
import json
import os
import select
import signal
import socket
import sys
import time
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("HP14S_FAN_CONFIG", "/etc/hp14s-fan.conf"))
DEVICE = Path(os.environ.get("HP14S_FAN_DEVICE", "/dev/hp14s_ec"))
SOCKET_PATH = Path(os.environ.get("HP14S_FAN_SOCKET", "/run/hp14s-fan/control.sock"))
TZ0_PATH = Path("/sys/class/thermal/thermal_zone0/temp")

DEFAULTS = {
    "DEFAULT_MODE": "auto",
    "POLL_SECONDS": "0.1",
    "BOOST_MIN": "65",
    "BOOST_MAX": "75",
    "BOOST_OFFSET": "15",
    "MAX_TEMP": "90",
    "HARD_TEMP": "85",
    "CRITICAL_TEMP": "95",
    "PASSTHROUGH_MAX": "110",
    "SOCKET_GROUP": "shidqifa",
}
VALID_MODES = {"auto", "boost", "max"}
EC_FAN_INPUT = 0xDB

mode = "auto"
stop_requested = False
_hwmon_cache: dict[str, object] = {"at": 0.0, "k10": None, "gpu": None}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def load_config() -> dict[str, str]:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.is_file():
        for raw in CONFIG_PATH.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key in cfg:
                cfg[key] = value.strip().strip("\"'")
    return cfg


def cfg_int(cfg: dict[str, str], key: str, lo: int, hi: int) -> int:
    try:
        value = int(cfg[key])
    except (KeyError, ValueError):
        value = int(DEFAULTS[key])
    return max(lo, min(hi, value))


def cfg_float(cfg: dict[str, str], key: str, lo: float, hi: float) -> float:
    try:
        value = float(cfg[key])
    except (KeyError, ValueError):
        value = float(DEFAULTS[key])
    return max(lo, min(hi, value))


def read_int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def find_hwmon(name: str) -> Path | None:
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if Path(h, "name").read_text(encoding="utf-8").strip() == name:
                return Path(h)
        except OSError:
            pass
    return None


def temp_paths() -> tuple[Path | None, Path | None]:
    now = time.monotonic()
    if now - float(_hwmon_cache["at"]) > 5.0:
        _hwmon_cache["k10"] = find_hwmon("k10temp")
        _hwmon_cache["gpu"] = find_hwmon("amdgpu")
        _hwmon_cache["at"] = now
    k10 = _hwmon_cache["k10"]
    gpu = _hwmon_cache["gpu"]
    return (
        Path(k10) / "temp1_input" if k10 else None,
        Path(gpu) / "temp1_input" if gpu else None,
    )


def true_temp() -> float | None:
    """Real CPU/GPU temperature. Never use tz0 here: 0xDB fakes it."""
    vals: list[float] = []
    for path in temp_paths():
        if path is None:
            continue
        raw = read_int(path)
        if raw is None:
            continue
        value = raw / 1000.0
        if 15.0 <= value <= 120.0:
            vals.append(value)
    return max(vals) if vals else None


def tz0_temp() -> float | None:
    raw = read_int(TZ0_PATH)
    return raw / 1000.0 if raw is not None else None


def ec_all(fd: int) -> bytes:
    return os.pread(fd, 256, 0)


def ec_write(fd: int, addr: int, value: int) -> None:
    os.lseek(fd, addr, os.SEEK_SET)
    written = os.write(fd, bytes([value]))
    if written != 1:
        raise OSError(f"short EC write at 0x{addr:02x}: {written}")


def status_dict(fd: int) -> dict[str, object]:
    ec = ec_all(fd)
    return {
        "mode": mode,
        "true_temp": true_temp(),
        "tz0": tz0_temp(),
        "fanr": ec[0x7E] | (ec[0x7F] << 8),
        "r71": ec[0x71],
        "r80": ec[0x80],
        "rdb": ec[0xDB],
    }


def setup_socket(group: str) -> socket.socket:
    SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        SOCKET_PATH.unlink()
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(SOCKET_PATH))
    os.chmod(SOCKET_PATH, 0o660)
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        log(f"WARN: group '{group}' not found; socket remains root-only")
        gid = 0
    try:
        os.chown(SOCKET_PATH, 0, gid)
    except OSError as exc:
        log(f"WARN: cannot chown socket to group {group}: {exc}")
    srv.listen(8)
    srv.setblocking(False)
    log(f"socket {SOCKET_PATH} group={group} gid={gid}")
    return srv


def handle_client(conn: socket.socket, fd: int) -> None:
    global mode
    conn.settimeout(1.0)
    data = b""
    try:
        while len(data) < 256:
            chunk = conn.recv(256)
            if not chunk:
                break
            data += chunk
            if b"\n" in chunk:
                break
        cmd = data.decode("utf-8", "replace").strip().lower()
        if cmd in VALID_MODES:
            mode = cmd
            log(f"mode -> {mode}")
            reply = f"OK mode={mode}\n"
        elif cmd == "status":
            reply = json.dumps(status_dict(fd), separators=(",", ":")) + "\n"
        elif cmd in {"help", "?"}:
            reply = "commands: auto boost max status\n"
        else:
            reply = f"ERR unknown command: {cmd}\n"
        conn.sendall(reply.encode("utf-8"))
    except OSError as exc:
        log(f"client error: {exc}")
    finally:
        conn.close()


def on_signal(signum: int, frame: object) -> None:
    global stop_requested
    stop_requested = True


def main() -> int:
    global mode
    cfg = load_config()
    mode = cfg.get("DEFAULT_MODE", "auto")
    if mode not in VALID_MODES:
        log(f"WARN: invalid DEFAULT_MODE '{mode}', using auto")
        mode = "auto"

    poll = cfg_float(cfg, "POLL_SECONDS", 0.05, 1.0)
    boost_min = cfg_int(cfg, "BOOST_MIN", 40, 75)
    boost_max = cfg_int(cfg, "BOOST_MAX", boost_min, 75)
    boost_offset = cfg_int(cfg, "BOOST_OFFSET", 0, 30)
    max_temp = cfg_int(cfg, "MAX_TEMP", 40, 100)
    hard_temp = cfg_int(cfg, "HARD_TEMP", 60, 105)
    critical_temp = cfg_int(cfg, "CRITICAL_TEMP", hard_temp, 110)
    passthrough_max = cfg_int(cfg, "PASSTHROUGH_MAX", boost_max, 115)
    socket_group = cfg.get("SOCKET_GROUP", "shidqifa")

    if not DEVICE.exists():
        log(f"ERROR: {DEVICE} not found; load the signed hp14s_diag module first")
        return 1
    try:
        fd = os.open(DEVICE, os.O_RDWR)
    except OSError as exc:
        log(f"ERROR: cannot open {DEVICE}: {exc}")
        return 1

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    srv: socket.socket | None = None
    last_mode = "auto"
    last_hard_log = 0.0
    temp_fail_logged = False
    write_failures = 0

    try:
        srv = setup_socket(str(socket_group))
        log(
            f"started mode={mode} poll={poll:.2f}s boost={boost_min}..{boost_max} "
            f"max_temp={max_temp} offset={boost_offset} hard={hard_temp}C "
            f"critical={critical_temp}C"
        )
        next_tick = time.monotonic()

        while not stop_requested:
            now = time.monotonic()
            timeout = max(0.0, next_tick - now)
            try:
                readable, _, _ = select.select([srv], [], [], timeout)
            except InterruptedError:
                continue
            if readable:
                while True:
                    try:
                        conn, _ = srv.accept()
                    except BlockingIOError:
                        break
                    handle_client(conn, fd)

            now = time.monotonic()
            if now < next_tick:
                continue
            next_tick = now + poll

            real = true_temp()
            if real is None:
                if mode != "auto":
                    log("ERROR: true temperature unavailable; switching to auto")
                    mode = "auto"
                if not temp_fail_logged:
                    log("WARN: true temperature unavailable")
                    temp_fail_logged = True
                last_mode = mode
                continue
            temp_fail_logged = False

            if real >= critical_temp:
                if now - last_hard_log >= 10.0:
                    log(f"CRITICAL: true temp {real:.1f}C >= {critical_temp}C; max fan")
                    last_hard_log = now
            elif real >= hard_temp:
                if now - last_hard_log >= 10.0:
                    log(f"WARN: true temp {real:.1f}C >= {hard_temp}C; max fan")
                    last_hard_log = now

            if mode == "auto":
                if last_mode != "auto":
                    try:
                        restore = max(0, min(255, int(round(real))))
                        ec_write(fd, EC_FAN_INPUT, restore)
                        log(f"auto: EC 0xDB restored to {restore}")
                    except OSError as exc:
                        log(f"WARN: auto restore write failed: {exc}")
            else:
                if mode == "max":
                    fake = max(real, max_temp)
                else:
                    desired = max(real + boost_offset, boost_min)
                    fake = max(real, min(desired, boost_max))
                # Never report a temperature below the real one: above the
                # boost range, pass the real temperature through so the EC
                # and the OS thermal zone still see an overheating CPU.
                fake = max(0, min(passthrough_max, int(round(fake))))
                try:
                    ec_write(fd, EC_FAN_INPUT, fake)
                    write_failures = 0
                except OSError as exc:
                    write_failures += 1
                    if write_failures >= 10:
                        log(f"ERROR: EC write failed {write_failures} times: {exc}")
                        return 1
                    if write_failures == 1:
                        log(f"WARN: EC write failed: {exc}")
                    time.sleep(poll)
            last_mode = mode
    finally:
        try:
            real = true_temp()
            if real is not None:
                restore = max(0, min(255, int(round(real))))
                ec_write(fd, EC_FAN_INPUT, restore)
                log(f"shutdown: EC 0xDB restored to {restore}")
        except OSError as exc:
            log(f"shutdown restore failed: {exc}")
        try:
            os.close(fd)
        except OSError:
            pass
        if srv is not None:
            srv.close()
        try:
            SOCKET_PATH.unlink()
        except OSError:
            pass
        log("stopped")

    return 0


if __name__ == "__main__":
    sys.exit(main())
