# hp14s-fancontrol

Fan boost control for HP Laptop 14s-dk1xxx (14s-dk1122au), board `879E`.

## Status

Fan control **works** via EC RAM `0xDB`. The EC uses `0xDB` (the same byte
ACPI exposes as `DTMP` / thermal zone 0) as the temperature input for its fan
curve. Writing a synthetic value makes the EC run the fan at that level:

| EC `0xDB` | Fan |
|-----------|-----|
| `50` (0x32) | ~2200 RPM (normal idle) |
| `65` (0x41) | ~2700 RPM |
| `70..75` (0x46..0x4b) | 2800 -> 3300 RPM (ramps over a few seconds) |
| `85` (0x55) | ~3600 RPM |
| `90..95` (0x5a..0x5f) | **4200 RPM (ceiling)** |

`0x71` and `0x80` are read-only status mirrors, not controls. WMI fan
commands, `SFCS`, `_SCP`, `0x2C`, and `_FSP` do not control the fan. See
`analysis/FINDINGS.md` for all negative results.

The EC refreshes `0xDB` with the real temperature every ~100-200 ms, so a
controller must rewrite it continuously. If the controller stops, the EC
automatically returns to its normal curve. This is the fail-safe.

## Install

The project uses the signed `hp14s_diag.ko` module (already enrolled in the
project MOK) to access EC RAM. The install script copies it into
`/lib/modules/$(uname -r)/updates/`, enables it at boot, and installs the
daemon + CLI:

```bash
sudo /home/shidqifa/Documents/hp14s-fancontrol/scripts/install_fan_daemon.sh
```

Then:

```bash
hp14s-fan status   # mode=auto, fan ~2200
hp14s-fan boost    # fan ramps to ~3300
hp14s-fan status
hp14s-fan auto     # back to the EC curve
```

Modes:

- `auto` — no writes; normal EC fan curve. Default after boot.
- `boost` — closed loop `0xDB = clamp(max(true_temp + 15, 65), 65, 75)`;
  observed 3300 RPM in live boost at ~61 C.
- `max` — `0xDB = 90`; ~4200 RPM (probe: 95 gives the same, so 90 is used
  for margin below the 104 °C passive trip). This is the EC ceiling: 96,
  100 and 102 °C as well as the `FANE` bit (`0x83` bit4) all stay at level
  `0x10` / 4200 RPM (see Test 09 and Test 10 in `analysis/FINDINGS.md`).

The Unix socket `/run/hp14s-fan/control.sock` is group `shidqifa`, so the CLI
works without sudo. The daemon runs as root and only ever writes `0xDB`.

## Safety

- True temperature is read from `k10temp` (fallback `amdgpu`), never from
  ACPI `tz0`, because `tz0` is the register being faked.
- If the true sensor disappears, the daemon switches to `auto`.
- The written value is never below the real temperature. Above the boost
  range the real temperature is passed through (capped at 110 °C), so the EC
  and the OS thermal zone still see an overheating CPU.
- At `HARD_TEMP` (85 °C) the pass-through already produces maximum fan;
  `CRITICAL_TEMP` (95 °C) is logged. The OS still owns the real critical
  shutdown path.
- `auto` mode stops writing entirely; the EC resumes control within a few
  hundred milliseconds, including if the daemon crashes or is SIGKILLed.
- Only EC `0xDB` is written. Battery/charge registers are not touched.

`boost`/`max` only increase cooling relative to the real temperature. A
quiet mode below the ~2200 RPM minimum was **not** tested and is not offered,
because writing `0xDB` below the real CPU temperature could reduce cooling.

## Files

| Path | Function |
|------|----------|
| `daemon/hp14s-fan-daemon.py` | root daemon, writes EC `0xDB` |
| `daemon/hp14s-fan` | user CLI (`auto`, `boost`, `max`, `status`) |
| `config/hp14s-fan.conf` | default mode, poll interval, boost range |
| `systemd/hp14s-fan.service` | systemd unit |
| `scripts/install_fan_daemon.sh` | install module + service |
| `scripts/uninstall_fan_daemon.sh` | remove service + module autoload |
| `analysis/FINDINGS.md` | all reverse-engineering results |
| `logs/` | raw test logs |

Config is `/etc/hp14s-fan.conf`. After editing:

```bash
sudo systemctl restart hp14s-fan
```

## Uninstall

```bash
sudo /home/shidqifa/Documents/hp14s-fancontrol/scripts/uninstall_fan_daemon.sh
```

Uninstalling returns the fan to full EC control and removes the autoload
entry for the diagnostic module. Existing logs are kept.

## Related

- [hp14s-batcare](https://github.com/shidqifa1/hp14s-batcare) — battery charge
  limiter for the same laptop (patched `hp-wmi` `charge_behaviour`, 80/40
  daemon, Rust/GTK4 desktop app). The desktop app also exposes the fan modes
  from this project in its **Kontrol Fan** panel.
