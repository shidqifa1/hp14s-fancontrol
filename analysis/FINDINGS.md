# HP Laptop 14s-dk1122au (board 879E) Fan Control RE Findings

Environment: Ubuntu 26.04.1, kernel 7.0.0-48-generic, BIOS F.75, EC 84.54,
Athlon Gold 3150U, Secure Boot + MOK `hp14s-batcare MOK`.

## Test 01 - baseline, WMI, hwmon, ACPI (log: logs/20261216-095458)

### Tools built
- `tools/diag/hp14s_diag.c` -> signed `hp14s_diag.ko` (MOK hp14s-batcare).
  - `/dev/hp14s_ec`: 256-byte EC RAM via ACPI `ec_read()`/`ec_write()`.
  - `/dev/hp14s_h2rm`: 256-byte H2RM window at 0xFE700600 via ioremap.
  - `/sys/kernel/hp14s_diag/wmi`: raw HP BIOS WMI query helper (GUID 5FB7F034-...).
  - `/sys/kernel/hp14s_diag/wmi_result`: decoded return (`sigpass`, `return_code`, out bytes).
- `scripts/01_diag_root.sh`: safe root diagnostic run; no raw EC/H2RM writes.

### EC / H2RM memory model
EC RAM dump and H2RM dump are identical except bytes around 0x90, 0x9b, 0x9c.
H2RM 0xFE700600 is an MMIO alias/shared window of the same EC RAM.

Baseline key fields (45 C idle):
- FANR (0x7E u16 LE) = 0x0898 = 2200 RPM.
- FANS (0x80) = 0x01.
- 0x82 = 0x04 (ACPI bit set).
- 0x83 = 0x23 (LSTE=1, LWKE=1, FANE=0).
- DTMP (0xDB) = 45 C, LTMP (0xDC) = 35 C, PSV (0xF0)=0x68, CRT (0xF1)=0x69.
- Candidate nbfc registers:
  - 0x71 = 0x08 (8) -> inside nbfc 14-dk0xxx read range 5..12. Likely fan speed/level.
  - 0xDB = 0x2D (45) -> same as ACPI DTMP temperature, NOT a static fan PWM register.
  - 0x2C = 0x00, 0x2E = 0x00.

### WMI fan interface: DEAD on this board/firmware
All HP WMI GM (0x20008) fan queries return:
`sigpass=0x4c494146 ("FAIL"), bios_ret=0x3 (HPWMI_RET_UNKNOWN_COMMAND)`.
Queries tested: 0x10 (fan count trigger), 0x11 (fan speed idx 0..3),
0x26 (fan max get), 0x27 (fan max set 1/0), 0x28 design data,
0x2D (Victus-S fan speed), 0x2F (Victus-S fan table).
- 0x4C thermal profile READ -> `bios_ret=0x4` (UNKNOWN_CMDTYPE); GM -> 0x3.
- Result: hp-wmi hwmon fan inputs never appear (`is_visible` query fails), and
  `hp_wmi_fan_speed_max_set()` cannot work (returns -EINVAL).

### hp-wmi hwmon pwm1_enable
- Write 1 -> rejected (-EOPNOTSUPP, Victus-S only), value stays 2.
- Write 0 (MAX) -> sysfs returns error (write rc=1) because WMI 0x27 fails,
  but driver's cached mode changes to 0. No hardware effect: FANR stays 2200,
  FANE/FANS unchanged, temperatures unchanged.
- Write 2 (AUTO) -> same WMI 0x27(0) failure (rc=1), cached mode 2.
- Conclusion: hp-wmi MAX/AUTO path is non-functional on 879E; cached mode
  change is cosmetic and does not alter fan hardware.

### ACPI fan / TZ0
- `cooling_device4` is `Fan`, max_state=1, bound to FAN0 (PNP0C0B).
  FAN0 has only `_PR0`, no `_FST`/`_FSL`; writing cur_state=1 succeeds in
  sysfs but FANR/FANS/FANE/EC do not change -> no hardware effect.
- TZ0 custom methods:
  - `FRSP()` returns FANR (0x898 = 2200).
  - `FSSP(Arg0)` writes H2RM FANE = Arg0 ^ 1 (verified 0x83 0x23->0x33).
  - Toggling FANE via FSSP 0 / 1 for 4 s each changed only 0x83 bit4;
    FANR stayed 0x0898 (2200 RPM), FANS stayed 0x01, temps unchanged.
- TZ0 `_AC0` active trip at 70 C and `_AL0` contains FAN0.

### Summary so far
- WMI fan control is dead (UNKNOWN_COMMAND), so hp-wmi hwmon/ACPI vendor
  tools via WMI cannot control the fan.
- ACPI FSSP/FANE toggle alone does not change fan RPM.
- Remaining promising path: EC firmware fan registers (0x71 read speed/level,
  fan target/control register TBD), plus power/thermal interventions.
- Next: monitor EC during CPU load to observe natural fan ramp and correlate
  all changing EC bytes with FANR before any candidate EC write tests.

## Test 02 - CPU load monitor (log: logs/20261216-095752-load)

Read-only 95 s run: 5 s idle, 60 s load on 4 CPU workers, 30 s cooldown.
- k10temp rose 49.2 -> 57.2 C, then settled ~49 C; no thermal abort.
- FANR stayed 0x0898 (2200 RPM) for all 227 samples.
- FANS=0x01, FANE=0, 0x71=0x08, 0x2c=0, 0x2e=0 remained constant.
- 21 EC offsets changed only as telemetry/counters (temps 0xda/0xdb/0xdc,
  battery gauges 0x9b/0x9c/0x9f/0xa7 etc); none correlated with fan RPM.
- Conclusion: CPU load to 57 C does not trigger a fan ramp on this board;
  natural threshold is higher (~68 C according to nbfc 14-dk profile or ACPI
  active trip ~70 C), so no natural ramp state was captured yet.

## Test 03 - DSDT-supported WMI READ probe (log: logs/20261216-100231-wmi)

- `HWMC` implements COMD=0x01 (READ) and COMD=0x02 (WRITE); GM 0x20008 is
  absent. READ commandtypes returning success (ret=0, sig=PASS):
  0x01, 0x04, 0x07, 0x08, 0x09, 0x0a, 0x0c, 0x0d, 0x0f, 0x10, 0x1d, 0x1e,
  0x28, 0x29, 0x2a, 0x2b, 0x2c, 0x31, 0x35, 0x44.
- Failures: 0x1b ret=0x4; 0x36/0x37/0x38 ret=0x36/0x37/0x38 + sig=FAIL.
- Key results:
  - READ 0x29 GFCS consistently returns `00000000` (uint32 0).
  - READ 0x2a GPES consistently returns `79000000` (uint32 0x79 = 121).
  - READ 0x28 GTDC with 4-byte tag + out 128 returns thermal data blocks:
    tag 0 -> `01 31` (49 C), tag 1 -> `01 00`, tag 2 -> `01 27` (39 C),
    tag 4 -> `01 19` (25 C); tags 0x10/0x11/0x15/0x20 -> `01 ff`;
    tags 0x0a/0x28/0x29/0x2a/0x2c/0x30 -> ret=0x6 (invalid tag);
    tag 0xaa -> zeros.
- DSDT maps 0x29 GFCS/SFCS, 0x2a GPES/SPES, 0x28 GTDC/STDC via WSMI
  (SMI at port 0xB2); SFCS accepts 4-byte WBUF input.
- Next: Test 04 probes SFCS writes with safety restore and full GTDC sweep.

## Test 04 - SFCS writes + full GTDC sweep (log: logs/20261216-100636-smi)

- Full GTDC (0x28) tag sweep 0x00..0xaa confirmed valid tags:
  - 0x00..0x07: tag 0x00=0x32 (50C), 0x01=0x00, 0x02=0x29 (41C),
    0x03=0x34 (52C), 0x04=0x19 (25C), 0x06=0x00, 0x07=`01 00 c8 03`
    (0x03c8=968, likely CPU freq/other data); tags 0x05/0x08..0x0f fail ret=6.
  - 0x10..0x15 valid: 0x10=0x00, 0x11..0x15=`01 ff` (invalid sensor).
  - 0x20..0x24 valid: all `01 ff`.
  - 0x25..0xaa fail ret=6. No fan RPM field found.
- GFCS (0x29 READ) initially 0; SFCS (0x29 WRITE) accepts the 4-byte value
  and GFCS reads back exactly the written bytes (tested 1, 2, 3, 4, 0x64,
  0xff); restore to 0 works. `bios_ret=0`, `sigpass=PASS` every time.
- During every SFCS test FANR remained 0x0898 (2200 RPM), FANS=1, FANE=0,
  0x71=0x08, 0x2c=0, 0x2e=0, temps unchanged (abort thresholds not hit).
- Only notable EC oddity: byte 0x70 transiently `ac -> 70` during SFCS=4/100/
  255 tests and returned to `ac` at final check; no RPM/temp effect.
- Conclusion: GFCS/SFCS is a real SMI-backed read/write scalar setting but has
  no immediate effect on EC fan control or RPM on this board (possibly a
  stored setting applied only at boot/other condition). Not a direct fan
  control path.

## Next candidates (Test 05)

- ACPI `\_TZ.TZ0._SCP` writes SCP bit (EC 0xf6 bit0) - test active/passive
  policy toggling for fan effect.
- EC registers from nbfc HP profiles:
  - 0x2c/0x2e pair (HP 15s-eq2xxx/eq3xxx/OMEN/Victus profiles; write 0x2c,
    read 0x2e) - both read 0 on this board. Test cautious writes with
    immediate restore and RPM/temp abort.
  - 0xdb/0x71 pair (HP 14-dk0xxx profile; write 0xdb, read 0x71) - 0xdb is
    ACPI DTMP temp on this board, 0x71=8; defer raw 0xdb write as higher risk.

## Test 05 - ACPI _SCP + EC 0x2c cautious writes (log: logs/20261216-101021-ec2c)

- `\_TZ.TZ0._SCP 0/1` calls succeed and toggle EC 0xf6 bit0 (`rf6=0x00`
  vs `0x01`), restored to 0. No change in FANR (2200), FANS/FANE, 0x71,
  temps, or any fan register.
- EC 0x2c writes via `/dev/hp14s_ec` (ACPI ec_write) succeed: readback
  immediately equals written value for 0x08, 0x14, 0x3c, 0x64, 0x0c, 0x6c,
  and EC does not overwrite it while sampled (3 s).
- EC 0x2e stayed 0x00 for all writes (never mirrors 0x2c).
- FANR stayed 2200 RPM for all values; temps 47-48.5 C unchanged. Restored
  0x2c=0x00 verified; final EC diffs only telemetry/counters except none in
  0x70..0x83.
- Conclusion: 0x2c/0x2e pair is not the fan control path on this board (0x2c
  is a writable scratch/config byte with no fan effect). _SCP policy bit also
  has no fan effect.

### Next: Test 06 natural fan curve characterization

- Current CPU scaling_max is 1700 MHz while CPU max is 2400 MHz (battery /
  conservative governor?). Test 02 at 1700 MHz plateaued at ~57 C and fan
  stayed 2200 RPM, below likely ramp threshold (~60-68 C).
- Run CPU load with scaling_max raised to 2400 MHz + performance governor
  (restored in finally) while monitoring EC/H2RM at 0.25 s, abort at 78 C.
- Goal: trigger natural fan ramp to identify actual EC fan control/duty
  registers and correlate them with FANR/0x71 before any further raw writes.

## Test 06 - natural fan ramp characterization (log: logs/20261216-152748-ramp)

- Raised CPU scaling_max 1700 -> 2400 MHz and governor performance; 4 CPU
  workers for 120 s. Max k10 66.875 C, tz0/gpu 66 C, no abort. Restored
  cpufreq afterwards.
- **Fan ramp observed for the first time:**
  - FANR 2200 RPM / 0x71=0x08 / FANS 0x80=0x01 below k10 ~63.4 C.
  - FANR 2500 RPM / 0x71 first 8 then 9 / FANS=0x02 from k10 ~63.4 to ~65.75.
  - FANR 2700 RPM / 0x71=0x0a / FANS=0x03 from k10 ~65.75 onward; stable
    at 66-67 C for the rest of the 120 s load.
- Key correlated EC bytes: 0x71 (fan level 8/9/10), 0x80 FANS (1/2/3),
  FANR 0x7e/0x7f (2200/2500/2700), plus temp telemetry 0xda/db/df and
  battery 0x56/dc. 0x70 is a fast-changing counter/timer (0x14..0xe8 every
  sample), NOT a fan PWM; 0x90 also behaves like a counter. FANE 0x83 stayed
  0x23 throughout.
- Conclusion: EC fan curve uses fan-level byte 0x71 and status byte 0x80;
  open-loop levels 8/9/10 correspond to 2200/2500/2700 RPM in auto mode.
  Natural ramp begins at ~63.4 C and reaches 2700 RPM by ~65.75 C.
- Next: Test 07 cautious writes to 0x71 (levels 9..12) with fast sampling and
  restore, to see whether it is the direct fan level setpoint (or read-only
  status overwritten by EC). If ineffective, test FANS 0x80 values 2/3.
  - Script ready: `scripts/07_fan_level_test.py`. Writes only EC 0x71, starts
    with the original value as a control, then 9/10/11/12, samples at 50 ms,
    restores after every value, aborts at >=75 C, RPM drop >500, or RPM
    >6000. Pending root run.

## Test 07 - direct EC 0x71 writes (log: logs/20261216-154207-fanlevel)

- Baseline 2200 RPM, `0x71=0x08`, `0x80=0x01`, ~56 C.
- Write `0x71=0x08` (control): readback 8, fan unchanged.
- Write `0x71=9/10/11`: first sample already read back 8; EC reverted the
  byte in under 50 ms. Fan stayed 2200 RPM.
- Write `0x71=12`: one sample read back 12, next sample back to 8. Fan stayed
  2200 RPM. This is decisive: even when 0x71 held 12, RPM did not change.
- Restored `0x71=0x08`; final fan 2200 RPM, no temp issue. Final EC diffs
  only telemetry/counters.
- Conclusion: **0x71 is an EC-owned status/mirror of the fan level, not a
  writable setpoint.** 0x80 is very likely the matching status byte.
- Next: Test 08 writes `0x80=2/3` (low risk, likely mirror), then cautious
  `0xDB=65/70/75` held for 3 s. 0xDB is DTMP on this board (ACPI `_TMP`) and
  is also the write register in the NBFC HP 14-dk0xxx profile (55..75), so it
  may be the EC fan-loop input despite being readable as temperature. Only
  write values above the current true temperature, abort on k10 >=75 C, and
  restore after every value.
  - Script ready: `scripts/08_fans_dtmp_test.py`. Part A: `0x80=2/3`
    (2 s). Part B: `0xDB=65/70/75` held for 3 s each, rewriting every 100 ms
    so a slow EC refresh cannot erase it. True temp (k10, fallback GPU) is
    used for the 75 C abort; tz0 is ignored because 0xDB deliberately fakes
    it. Pending root run.

## Test 08 - EC 0xDB is the fan control input (log: logs/20261216-155534-fansdb)

- Baseline 2200 RPM, `0xDB=0x32` (50 C), `0x71=0x08`, `0x80=0x01`, true
  k10 ~50.6 C.
- **Writing 0xDB changes the fan immediately:**
  - `0xDB=65` -> 2200 then 2500 then **2700 RPM**; `0x71` 8->9->10,
    `0x80` 1->2->3.
  - `0xDB=70` -> 2200 -> 2500 -> 2700 -> **2800 RPM**; `0x80` reaches 4.
  - `0xDB=75` -> 2500 -> 2700 -> **2800 RPM**; same top speed.
  - Restore `0xDB=50` -> back to **2200 RPM**, `0x71=8`, `0x80=1`.
- `tz0` follows the written 0xDB while it is held (e.g. 65/70/75), confirming
  0xDB is DTMP (the ACPI `_TMP` source). The EC periodically rewrites it to
  the real temperature, so a controller must rewrite 0xDB continuously
  (100 ms in this test); when writing stops, auto control resumes.
- True k10 stayed 50-51 C during the test; no abort. Final state fully
  restored (2200 RPM, `0xDB=0x32`).
- Conclusion: **0xDB is the working fan control register**, matching the NBFC
  HP 14-dk0xxx profile (read 0x71, write 0xDB, 55..75). It controls the fan
  by feeding the EC's thermal loop a synthetic temperature. Auto curve:
  ~50 C -> 2200; 65 -> 2700; 70-75 -> 2800. `0x71`/`0x80` remain read-only
  status mirrors.
- Safety caveat for a permanent controller: never write 0xDB below the real
  CPU temperature if that would reduce cooling; clamp to the real temp or
  above, rewrite continuously, and stop writing (auto fallback) if the
  daemon dies or true temp exceeds a hard limit. A boost mode (force
  65..75) is low-risk; a quiet mode needs one more cautious low-value test
  and may not go below the 2200 RPM minimum.

### Fan control implementation (boost + auto)

- `daemon/hp14s-fan-daemon.py`: root daemon; writes only EC 0xDB.
  - `auto`: no writes; on transition writes the real temp once so tz0 clears.
  - `boost`: `clamp(max(k10 + 15, 65), 65, 75)` every 100 ms.
  - `max`: 0xDB=MAX_TEMP (90) every 100 ms; ~4200 RPM.
  - True temp from `k10temp` (fallback `amdgpu`), never tz0.
  - Sensor loss -> auto; true temp >=85 C -> max fan; >=95 C -> critical log.
  - SIGTERM/SIGINT -> write real temp once and exit. SIGKILL/crash -> EC
    refreshes 0xDB and resumes auto within a few hundred ms.
- `daemon/hp14s-fan`: user CLI over `/run/hp14s-fan/control.sock` (group
  `shidqifa`): `status|auto|boost|max`.
- `systemd/hp14s-fan.service` + `scripts/install_fan_daemon.sh` install the
  signed `hp14s_diag.ko` into `/lib/modules/$(uname -r)/updates/`, enable it
  via `modules-load.d`, and start the daemon in `auto`.
- `scripts/uninstall_fan_daemon.sh` removes the service, CLI, config and
  module autoload entry.
- Thermal-zone mapping on this kernel: the 70 C active trip is bound to the
  Fan cooling device (`cdev4`); the four Processor cooling devices
  (`cdev0..3`) are bound to the 104 C passive trip. A fake tz0 of 65-75 C
  should therefore trigger only the no-op Fan cdev, not CPU throttling.
  This should be rechecked with `cooling_device{5..8}/cur_state` during the
  first live boost validation.
- Quiet mode below the 2200 RPM minimum was not tested and is not offered;
  0xDB below the real CPU temperature could reduce cooling.


## Live validation 2026-12-16 (log: this session, user-run)

- After `scripts/install_fan_daemon.sh`, the service ran in `auto`:
  fan 2500 RPM at true 62.1 C, `0xDB=0x3d`, level `0x09`, status `0x02`.
- `hp14s-fan boost` -> `0xDB=0x4b` (75), tz0 75.0 C, **fan 3300 RPM**,
  level `0x0b`, status `0x05` after 3 s. True temp stayed 61.0 C.
- `cooling_device5..8/cur_state` all `0` during boost: the fake tz0 does
  **not** trigger the 104 C passive/Processor trip. Only the 70 C active trip
  (Fan cdev4, no-op) is engaged, as predicted.
- `hp14s-fan auto` -> tz0 back to 61.0 C, `0xDB=0x3d`; fan 2700 RPM after
  3 s (slow spindown/hysteresis, not stuck).
- Correction to Test 08: `0xDB=75` reaches **3300 RPM** when held long enough,
  not 2800. The 3 s holds in Test 08 sampled the ramp, not the plateau.
  Level mirror reached `0x0b` (11); earlier tests only reached `0x0a`.
- Open question: is 3300 RPM the hardware maximum, or do `0xDB` values above
  75 still increase it? `scripts/09_fan_max_probe.py` sweeps 75/80/85/90 in
  6 s steps with aborts on true temp >=80 C, tz0 >=95 C, Processor cdev
  activity, RPM >6000, or an RPM drop. It stops the fan service first and
  restarts it in auto afterwards.

## Test 09 - true fan ceiling (log: logs/20261216-173856-fanmax)

- On AC power, holding each value for 12 s:
  - `0xDB=75` -> 3300 RPM, level up to `0x0d`
  - `0xDB=85` -> 3600 RPM, level `0x0e`
  - `0xDB=90` -> **4200 RPM**, level `0x10`
  - `0xDB=95` -> 4200 RPM, level `0x10` (no further gain)
- No abort: true temp stayed 53-57 C, tz0 followed the written value,
  Processor cooling devices stayed at 0. The 90/95 holds are safe because
  104 C is the passive trip and the value is rewritten every 100 ms.
- The ACPI `FMAX` constant is `0x16DA` (5850), but the EC fan loop tops out
  at 4200 RPM / level 16. ACPI's FMAX is not the real ceiling here.
- Earlier 3 s / 6 s holds only sampled the ramp; the fan needs ~10 s to
  settle. This is why 75 looked like 2800-3300.
- Implementation: `MAX_TEMP=90` (default) is the lowest value that reaches
  the ceiling. `max` mode writes 90; `boost` keeps its 75 clamp so it stays
  a quieter mid-step. 95 adds nothing but reduces the margin to the 104 C
  passive trip, so it is not used.

## Test 10 - FANE does not unlock more (log: logs/20261216-175647-fane)

- Goal: test the last ACPI-exposed fan bit. `FANE` (EC `0x83` bit4) is what
  `_FSL`/`FSSP` toggles; Test 05 only toggled it at idle (2200 RPM).
- Procedure (`scripts/10_fane_ceiling_test.py`): `0xDB=90` for 10 s,
  then `0x83` bit4=1 with `0xDB=90` for 12 s, then restore `0x83` for 8 s.
- Results, all at `tz0=90`, true temp 55-57 C, `cdev5..8 = 0`:
  - `0xDB=90`, FANE=0 -> 4200 RPM, level `0x10`
  - `0xDB=90`, FANE=1 -> 4200 RPM, level `0x10`
  - restored       -> 4200 RPM, level `0x10`
- `RESULT: FANE changes nothing (4200 vs 4200 RPM)`.
- Note: the original `0x83` read `0x21` during this test (LSTE/LWKE differ
  from the `0x23` seen in Test 05), restored exactly.
- Conclusion: every software-visible input is now exhausted. `0xDB`
  (DTMP) is the only fan input, it saturates the EC at level 16 / 4200 RPM
  from 90 C upward, and `FANE`, `_SCP`, `0x2c`, `0x2e`, SMI and the WMI
  thermal profile all show no fan effect. 4200 RPM is the EC/firmware
  ceiling for this board. Anything above that is physical (dust, worn fan,
  or an EC firmware cap for the 15 W SKU), not a missing software trick.
