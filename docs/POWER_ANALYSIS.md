# HazMapper Power Budget

**Updated:** 2026-10-06, from bench measurements on units 005 and 006 running
current `main` (006 at stock clocks on the packaged kernel since 2026-10-06),
and the field investigation in
[UNIT006_POWER_FAILURE.md](UNIT006_POWER_FAILURE.md).

Every figure below is marked **measured** or **estimate**. The estimates are
there to size things roughly, not to be relied on; the last section lists
what still needs measuring.

> **Status 2026-11-15:** the measured figures are bench numbers (005's boot and
> shutdown on 2026-10-22; the 2026-10-06 captures and load tests on 006, then on the
> bench). Treat them as provisional until more accurate data exists. Since November
> 2026 the mDot is fed from 5 V (hand-wired units: the Witty Pi's P2 5 V input, with no
> diode), not from the Witty Pi's 3.3 V rail; the off-state measurements predate that.

---

## Hardware

| Part | Notes |
|---|---|
| Raspberry Pi 4B | Stock clocks (1800 MHz) and no `initial_turbo` since `config/config.txt` dropped both; older units may still run `arm_freq=2000` (see [Peaks](#peaks-matter-more-than-averages)) |
| Witty Pi 4 | Power switching, RTC and schedule; always powered |
| Dorhea IR-Cut camera, FLIR Lepton 3.5 | Optical/NIR and thermal capture |
| MultiTech mDot | LoRaWAN, Class C (listens continuously). Fed from the battery's 5 V at the Witty Pi's P2 on 005 (since 2026-11-10) and 006, which is the standard (see [The 5 V feed](#the-mdots-5-v-feed)). The other units (007-011) still use the older wiring, planned to change as they are deployed: the Witty Pi's always-on 3.3 V rail (P4, about 3.0 V) |
| Quectel EC25 | LTE modem, on units with cellular (005, 006 and 009-011 have one) |
| AHT20, BNO055/BNO085 | Negligible draw |
| Voltaic V75, new design (aluminum case) | All units since October 2026 (006 changed from a V50 on 2026-10-17). 72 Wh (20,100 mAh). Two USB-A Always On outputs, 2 A each (3 A combined). Own draw about 7 mA (26 mW). Solar input 5–6 V, at most 2 A, maximum power point 5.2 V, on the 3.5 × 1.1 mm jack or the side USB-C port. Stops charging below 0 °C and above 45 °C; cuts its output below −15 °C and above 60 °C ([Voltaic](https://voltaicsystems.com/v75)) |
| Voltaic V50 (earlier units) | 48 Wh usable; A ports 2 A each (3 A combined); solar input capped at about 2 A |
| Voltaic 20 W 6 V ETFE panel | Peaks at 23 W, but the pack accepts only about 10 W of it |

---

## Measured draw

All figures are the Witty Pi's output (Vout × Iout), from the power logger
(`tools/powerlog.py`, one sample a minute) unless noted.

| State | Power | Source |
|---|---|---|
| Idle, booted, no work | **2.0 W** (0.40 A at 4.90 V) | measured: 005, median of 1,076 samples, no modem |
| Idle, 006 (has the LTE modem) | **2.6 W** (0.53 A at 4.89 V) | measured: 006, median of 2,792 samples. This is a difference between units, not the modem's draw: see [The LTE modem](#the-lte-modem) |
| Two captures, from the first photo to the shutdown request | **3.3–3.8 W** mean, **75–87 mWh** in 73–87 s | measured: five real ticktalk wakes on 006, 2026-10-06, sampled at 5 Hz |
| Peaks during a real wake | **7.5–8 W** (1.50–1.67 A) | measured: same five wakes, stock clocks |
| Brief peaks under synthetic load (camera, inference, 4-core stress, modem) | **8–10 W** (1.8–2.2 A) | measured: 006 load tests at 2000 MHz |
| Off: Witty Pi standby plus the mDot listening | **under about 0.05 W** on the meters; **about 0.08–0.13 W** estimated | the meters' reading is below what the mDot's radio alone draws, so they don't resolve it; see [The mDot's always-on draw](#the-mdots-always-on-draw) |

### The mDot's always-on draw

*Estimate from the firmware and the datasheets; not measured.* Options for
lowering it, and a Class B variant, are in the documentation repo's
`LORAWAN_CLASS_B_OPTION.md`. The off-state
draw is most of a unit's daily use, and the mDot is most of the off-state draw.

In Class C (`CPROC 1`; the firmware opens a continuous receive window at
start-up) the mDot listens all the time, so its 40 µA sleep modes are never used.

| Part | Draw at 3.3 V | Basis |
|---|---|---|
| Radio (SX1272) receiving, 125 kHz | about 10.5–11 mA | SX1272 datasheet |
| Processor (STM32F411 at 96 MHz) | about 3–10 mA, plus short run bursts | The build isn't tickless, so the RTOS idle thread uses plain sleep (WFI; deep sleep is locked, `mbed_rtx_idle.cpp`), woken by the 1 kHz SysTick. The AT loop polls every 10 ms and the self watchdog runs every 5 s. Sleep current at this clock depends on which peripheral clocks are on (STM32F411 datasheet). |
| The rest of the module (its 3.0 V regulator, SPI flash in standby) | about 1 mA | estimate |
| **Total** | **about 15–25 mA** | The datasheet's 43 mA "RX" figure has the processor running flat out: an upper bound. |

**Transmissions don't matter.** A wake sends a sensor packet and a bitmap per
capture, two captures per wake:
- Near a gateway at DR4 (242 B), as on 005, that's 4 uplinks and about 0.4 s on air.
- At the edge of coverage at DR0 (11 B), the bitmap doesn't fit and waits for IP, and the sensor packet goes in up to 3 chunks of about 0.37 s each: about 2.2 s per wake.

At 20 dBm (130 mA at 3.3 V) that's 0.05–0.26 mWh per wake, under 3 mWh a day
at 9–15 wakes: about 0.1% of the receive draw. The receive windows after
each uplink cost nothing extra in Class C.

**From the battery:** the mDot runs from the Witty Pi's 3.3 V. That most likely
comes from a linear regulator off the 5 V input (an assumption; the Witty Pi
manual doesn't say), so the current is drawn at 5 V:
- 15–25 mA is 75–125 mW, **1.8–3.0 Wh/day**;
- at the datasheet's 43 mA it would be 5.2 Wh/day.

The direct 5 V feed (pcb-designs `Schematic_Remaining_Work.md` #20, wired on
005 since 2026-11-10) goes into the mDot's own linear regulator. If the Witty
Pi's 3.3 V is linear too, that costs the same; if it is a switching regulator,
the 5 V feed costs up to about 1.5 times as much ([The 5 V feed](#the-mdots-5-v-feed)).
A switching regulator to about 3.6 V would save about a quarter of it.

#### The mDot's 5 V feed

The Witty Pi's P4 3.3 V rail measures about 3.0 V (meter, 2026-11-05), and the
mDot sagged below 2.8 V at its boot. That trips libmdot's low-voltage guard,
which then skips mounting the mDot's file system (lost settings and reset
loops; the mDot-AT-firmware repository's `README.md`, "User files and a low supply"; the repository is private, team access). The mDot's pin 1 takes
3.3-5 V ±5%, so it now takes the battery's 5 V instead.

**Wiring on 005 (2026-11-10):** the V50's Y-cable goes to the Witty Pi's P2
5 V and GND, and the mDot's 5 V input to the same P2 5 V. That is upstream of
the Witty Pi's switch, so the mDot stays powered (and joined) while the Pi is
off, as it did on P4. The pack's no-load output must stay at or under 5.25 V.

**Energy:** at 15-25 mA the mDot takes 75-125 mW at 5 V, 1.8-3.0 Wh/day.
- If the Witty Pi's 3.3 V rail is linear off its 5 V input (the assumption
  above), the old feed drew the same current at 5 V: **no change**.
- If it is a switching regulator (about 90 % efficient), the old feed took
  about 3.0 V × I / 0.9 from the battery: the 5 V feed costs **about 0.6-1.0
  Wh/day more** at 15-25 mA (1.3 Wh/day at the 32 mA idle figure of the
  mDot's spec).

Either way it is small next to the resets it fixes. Measuring the mDot's current
in series with its 5 V input, with the Pi off, would settle both this and the
estimate above.

**Boot under-voltage on 005 after the rewiring.** Both boots on the new wiring
flagged Pi under-voltage (0x50005 at 7 s, 0x50000 afterwards); none of the five
boots before (2026-11-05, 0x0) did. The Witty Pi's output read about 50 mV
lower at the same current (4.83 V at 0.55-1.05 A, against 4.87-4.89 V at
0.5-1.0 A on 2026-11-05).

| Boot | mDot | Under-voltage |
|---|---|---|
| 2026-11-10 16:53 | plugged into P2 while the Pi was booting | 11.0-12.8 s (1.8 s) |
| 2026-11-10 17:00, a reboot | powered all along, joined, idle (no rejoin in `lora_daemon`'s log) | 8.5-12.5 s (4.0 s) |

The reboot rules the mDot out: it drew only its idle current then. The flag
comes in the Pi's own boot peak (8-11 s in, as the WiFi firmware, the GPU
driver and the first services start), so the drop was in the supply path into
P2. The pack and the Y-cable were the same as on 2026-11-05; the only change was
the cable's USB-C plug, cut off and soldered to P2 instead.

**Load test afterwards (2026-11-10 17:11-17:17, all four cores for 5 min,
samples every 2 s):** no under-voltage at any point, nor on the boot just
before it (17:10, 0x0) or on two reboots after it (17:20 and 17:21, 0x0).

| Phase | Witty Pi Vout mean / min | Iout mean / max | P2 (meter) | CPU temp max |
|---|---|---|---|---|
| Idle | 4.91 / 4.89 V | 0.39 / 0.47 A | 4.94 V | 42 °C |
| All 4 cores | 4.85 / 4.78 V | 1.20 / 1.44 A | 4.94-4.95 V | 79 °C |

P2 doesn't move under load, so the pack, Y-cable and joints now lose next to
nothing; the 0.03-0.10 V between P2 and Vout is the Witty Pi's own switch and
current sense (about 0.09 Ω), which the USB-C input path has as well. Most
likely a joint was marginal on the first two boots and settled when it was
disturbed (an accidental short while probing reset the unit at 17:10). Solder
joints on P2 should be checked under load, with P2 measured against Vout, before
a unit is deployed. A bare Pi under full load reaches 79 °C, just under the
80 °C throttling point.

**The USB meters can't settle it:** their "under about 0.05 W" is less than the
radio alone (11 mA at 5 V is 55 mW), which fits their dead zone at low
currents. Measure the mDot's current with a multimeter in series with its VDD,
with the Pi off.

**The other off-state draws:**
- the Witty Pi's standby, about 0.5 mA (manual): 0.06 Wh/day;
- the V75's own draw in Always On, about 26 mW: 0.6 Wh/day.

**Off-state total: about 2.5–3.7 Wh/day** (5.9 at the datasheet's mDot figure).

The one-minute logger is too coarse to integrate a wake, so the 2026-10-06
figures come from a 5 Hz sampler of the same Witty Pi registers. The sampler
itself adds some load, which is in every one of those figures equally.

### The LTE modem

*Measured* on 006, 2026-10-06: five real ticktalk wakes (shutdown intercepted,
so the unit stayed on) with the modem attached or in low power (`AT+CFUN=4`
through ModemManager), uploading over WiFi or cellular.

| Run | Two captures | Mean | Peak |
|---|---|---|---|
| Modem attached, WiFi upload (×2) | 78–79 mWh | 3.7–3.8 W | 1.59–1.67 A |
| Modem in low power, WiFi upload (×2) | 76–87 mWh | 3.6–3.7 W | 1.50–1.63 A |
| Modem attached, cellular upload | 75 mWh | 3.3 W | 1.59 A |
| Cellular on its own: attach, reach the server, back to low power (×2) | 9–53 mWh | 2.8–3.9 W | 1.0 A |

- **An attached, idle modem draws less than the Witty Pi resolves** (about
  0.05 W). Idle was 3.22 W with it attached or in low power, and low power
  didn't lower the peaks either. GPS kept working in low power.
- **Re-attaching took 3 s once and 51 s the next time.**
- **WiFi may cost more than the modem:** with WiFi disconnected, idle fell to
  about 2.6–2.9 W. That comes from a single session and needs confirming.
- **Cellular costs data, not power:** 126–474 KB for a wake over cellular, of
  which our own traffic is about 10 KB; the rest is Tailscale
  ([CELLULAR_DATA.md](CELLULAR_DATA.md)). This is why cellular is the last resort
  ([IP_TRANSMISSION.md](IP_TRANSMISSION.md#transport-order-lora-wifi-cellular)).
- **Powering the modem on and registering costs about 1.1–1.3 W; the rest of
  the system about 2.0 W awake and idle, 2.5–2.9 W while capturing.** *Measured*
  on 005, 2026-12-08 (Witty Pi output, about 5 samples a second, 7 cold
  cellular wakes, signal 75–80%): the whole system read 3.2 W while the modem
  registered with the Pi otherwise near idle, against 1.9–2.1 W just after the
  modem went off. The 1.1–1.3 W likely includes some ModemManager and
  NetworkManager work on the Pi; the warm-up's figure for a registering modem
  alone is 0.6–0.9 W. With the link up and uploading the system read 3.6–5.2 W.
  So **a second of wake costs about twice a second of modem**: moving the
  bring-up to the end of the wake, where it no longer overlaps a capture,
  lengthened the wake by about 31 s and cost about 16 J (4%) more a wake
  despite 30 s less modem time ([CELLULAR_DATA.md](CELLULAR_DATA.md#cellular-only-for-the-wakes-last-upload-tried-not-adopted)).
  At a weak-signal site registration takes longer and draws more (not measured).

---

## One wake, with current software

| Step | Time | Source |
|---|---|---|
| Boot (kernel and userspace) | 11 s | measured: `systemd-analyze` on 005 and 006 |
| Next-wake alarm armed, `ticktalk` starts | about 15 s after boot | measured on 006 when testing #97 |
| Wait for the first capture | none since 2026-10-07: it starts as soon as the sensors are up (`TTStartOnArrival`, `tools/wait_for_sensors.py`); before, it waited for the next minute boundary, 0–60 s, 30 s on average | from the code |
| Two captures 60 s apart (`shutdown_iteration_limit` 2). Each runs photo, co-registration, segmentation (1.6 s via the daemon), compression and transmit, and finishes within about 15 s. | about 75 s | measured: 005 and 006 |
| Shutdown request after the last capture | `ticktalk` start to shutdown request: **1 min 48 s** | measured: 005 and 006, 2026-10-04 |
| Shutdown | about 10 s | estimate |

**A wake lasts about 2 minutes, about 0.12 Wh** (0.11–0.13 Wh).
*Partly measured:* the two captures are 75–87 mWh (above). Boot and shutdown
are estimated at about 35 mWh, as they weren't sampled. Until 2026-10-07 the
first capture also waited for the next minute boundary, at about 3.3 W: about
28 mWh on average, which made a wake about 0.14 Wh.

The Witty Pi schedule's ON window (10 or 15 min) is only a maximum: the Pi
shuts itself down when the cycle ends. Energy depends on the number of wakes,
not the length of the window.

Segmentation used to dominate. Before the SegFormer daemon it took about 40 s
per image (about 95 s on a throttled unit), and the old version of this doc
assumed 2–3 minutes. See
[SEGFORMER_OPTIMIZATION.md](SEGFORMER_OPTIMIZATION.md).

---

## Daily use by schedule

*Estimates.* The off-state draw, about 2.5–3.7 Wh/day with the V75's own draw
([The mDot's always-on draw](#the-mdots-always-on-draw)), is more than the
wakes on every schedule below. If the mDot draws its datasheet's 43 mA, add
about 2.2 Wh/day.

| Schedule | Wakes/day | Wakes | Off-state | Total |
|---|---|---|---|---|
| `watercam_on15_off1h45_offnight.wpi` (every 2 h, 06:00–22:00) | 9 | 1.1 Wh | 2.5–3.7 Wh | **about 3.5–5 Wh/day** |
| `watercam_10minutes_per_hour.wpi` | 24 | 2.9 Wh | 2.5–3.7 Wh | **about 5.5–6.5 Wh/day** |
| `watercam_daylight_2h.wpi` (every 2 h, 08:00–16:00 EST, daylight only) | 5 | 0.6 Wh | 2.5–3.7 Wh | **about 3–4.5 Wh/day** |
| Dashboard `15 95`: hourly, sunrise+30 to sunset−15, 10 min (winter, Syracuse) | 9 | 1.1–1.4 Wh | 2.5–3.7 Wh | **about 3.5–5 Wh/day** |
| The same in midsummer | 15 | 1.8–2.3 Wh | 2.5–3.7 Wh | **about 4.5–6 Wh/day** |

**These are best cases.** The schedules assume every wake ends with a clean
shutdown.

- **When one doesn't,** the Pi can stay up for the whole ON window or longer, at 2–2.6 W.
- **9 full 15-minute windows** come to about 6 Wh plus the off-state.
- **In the field, 006's use was roughly 12–15 Wh/day** in June–August, on older software. Only 20–37 wakes a month ended with a logged clean shutdown. See [UNIT006_POWER_FAILURE.md](UNIT006_POWER_FAILURE.md#energy-budget).

### Emergency mode

Emergency mode captures every `emergency_frequency` minutes (default 10,
1-240) for as long as it lasts, the first capture within a minute of it
starting. Between captures the unit **sleeps** (`tools/emergency_sleep.py`):
each wake takes one capture, sends it, picks up commands, arms the Witty Pi's
startup alarm for the next capture (this boot plus the interval) and shuts
down. It stays up instead, capturing on the loop's period as before, when the
interval is under 3 minutes (a boot costs more than it saves), during a remote
access session, with `emergency_sleep` false in `runtime_config.json`, or if the
alarm doesn't read back.

- **Per capture cycle (005 bench numbers):** boot (25–35 mWh), one capture and its uploads with the
  Pi idling at about 2 W for 2–3 minutes (70–100 mWh), shutdown (10–15 mWh):
  about 100–150 mWh. *Estimate from the measured parts.*
- **Per day at 10 minutes:** 144 cycles, about **15–22 Wh**, plus the off-state
  draw. Kept on, as before, it was about 70–110 Wh.
- **On the V75 alone:** 72 Wh lasts about **3–4 days** with no sun (kept on: 16–24 hours).
- **Solar:** a clear day's 20–30 Wh about covers it; an overcast day's 3–6 Wh
  doesn't. Emergency mode still has a time limit (see below).
- **Not yet measured end to end** on a unit: one full cycle on the 5 Hz logger
  will replace these estimates.

---

## Solar input and storage

- **The input is capped at about 10 W.** The 20 W panel (Voltaic P120: SunPower monocrystalline cells, 23.2 W, Vmp 5.21 V, Imp 4.46 A, Voc 6.61 V) peaks at 23 W, but the pack's solar input accepts at most 2 A (V75: 5–6 V, 2 A, maximum power point 5.2 V, minimum charge current 5 mA). *From the spec.* Deployed, the panel goes into the V75's 3.5 × 1.1 mm jack.
- **Temperature limits (V75 spec):** no charging below 0 °C or above 45 °C, so no solar charge on freezing days, and a sun-heated enclosure can stop charging in summer. The output cuts below −15 °C or above 60 °C; the pack then recovers into Always On, and the Witty Pi's power-restore boot plus the recovery boot (#98) handle the restart. Not yet tested in the cold.
- **Clear day:** about 20–30 Wh. **Overcast:** about 3–6 Wh. *Estimates* for Syracuse, NY (43°N), June–September; winter yield hasn't been measured.
- **Storage:** 72 Wh on the V75 (48 Wh on the V50), about 60 Wh usable after the pack's conversion to 5 V (*estimate*).
  - At 3.5–5 Wh/day that's about **12–17 days with no sun**, best case.
  - At the field figure of 12–15 Wh/day, about **4–5 days**.
- **Storage between deployments:** a switched-off unit left plugged into its V75 keeps the Witty Pi powered and the pack's own 7 mA running, and drains it in a month or two. Unplug the Y-cable; plugging it back in turns Always On on again.

### Winter: hourly daylight wakes (006)

*Estimates.* For 006's deployment: the 20 W panel on Voltaic's fixed large bracket (BK103: 50° from horizontal; the older large bracket is 40°), with thin, bare deciduous branches across part of the southern sky, and the dashboard's hourly sun-following schedule.

- **Use:** about **3.5–5 Wh/day**: 9 wakes in December (about 08:05–16:20) and the off-state draw.
- **The angle suits winter.** The December noon sun stands about 24° high, and the best fixed winter tilt at 43°N is about 55–60°.
  - At 50° the noon sun is 16° off the panel's facing direction, a loss of about 4%; at 40°, about 10%.
  - 50° sheds snow better.
- **Overcast:** about 0.3–0.6 kWh/m² a day, all of it diffuse.
  - A 50° panel sees about 82% of the sky, plus light reflected off snow on the ground, so it collects about what a flat panel would.
  - Thin branches cost 5–15%.
  - After the losses of weak light and slow charging: **about 2–3.5 Wh**.
  - The V75 charges from as little as 5 mA of input (Voltaic's spec), about 25 mW, so weak overcast light still counts.
- **Clear day:** the sun is half a degree wide, so a twig a few meters away casts only a soft blur. Thin branches dim the whole panel by 10–25% rather than casting hard shadows across cells wired in series. **About 12–22 Wh.**
- **Below 0 °C** (the pack's cell temperature) **or with snow on the panel:** 0.

| Day | Yield | Net, against 3.5–5 Wh |
|---|---|---|
| Overcast | 2–3.5 Wh | about 0 to −3 Wh |
| Clear | 12–22 Wh | about +7 to +18 Wh |
| Freezing, or snow on the panel | 0 | −3.5 to −5 Wh |

- **The balance:** with one clear day in four, the average is slightly positive. Cloud and branches don't decide winter; freezing spells do.
- **With no charge,** about 60 Wh usable lasts **12–17 days**. At the datasheet's mDot draw it's about 8 days, and cold also cuts the pack's capacity.
- **What would firm this up:**
  - the mDot's measured current, which moves daily use between about 3.5 and 7 Wh;
  - a winter day's yield measured at the site.

On current software, energy is not usually the limit. 006's failure came from:
- **brownouts at wake time**, under fast current peaks
- **the Witty Pi stranding the unit:** once it has been unpowered past its alarm time, it never wakes the Pi again

The fixes are #97 (arm the next wake before the load starts) and #98 (after a power cut, sleep until the battery recovers).

---

## Peaks matter more than averages

- **Clocks:** stock clocks (`arm_freq=1800`) and no `initial_turbo`, which held the CPU at full speed for the first 30 s of boot, lower the peak current. On 006, 2000 MHz plus the modem browned out the Pi even on a healthy supply. The old advice that overclocking saves energy by finishing sooner no longer holds: inference takes 1.6 s.
- **USB off unless needed:** `usb-power-off.service` cuts USB about 5 s into boot and it stays off until the daily GPS fix, a cellular upload or a recording needs it (`tools/usb_power.py`, `tools/gps_window.py`); the modem's start-up current then also misses the kernel and early userspace. Wakes use the last saved fix (`tools/get_gps.py`) unless a live one is due. USB still has power for about 2 s first, from when the kernel starts the USB controller; see the [guide](FIELD_DEPLOYMENT_GUIDE.md#19-enable-the-production-service). It can't help the cut-outs at the very first power-on, which happen before the kernel starts (006, 2026-10-13).
- **Wiring:** keep the Y-adapter, so the load is spread across both A ports (3 A combined). Plugging a USB-A cable in presses a mechanical switch that puts the pack in Always On; unplugging returns it to Auto Off. Never plug anything into the top (end) USB-C port while the pack powers a unit: it turns Always On off on the A ports (and on the V50 it also sagged and reset the output). Charge on the bench through the side USB-C port, which keeps Always On; deployed, both USB-C ports stay empty and the panel uses the solar jack.
- **Overlap:** within one capture iteration the IP upload runs after LoRa, once segmentation is done. Across the two iterations of a wake it can overlap: the next iteration's capture starts on the 60 s clock whether or not the previous upload has finished (006, 2026-10-14 20:45: iteration 1's upload started 20:45:58, iteration 2's photos 20:46:26 and segmentation 20:46:33). A WiFi upload ends within a second, but bringing cellular and Tailscale up can take tens of seconds (`cellular_up` allows 90 s), so a cellular upload can run during the next segmentation: the highest-draw case. On 006 the wake's peaks were the same with the modem attached or in low power, so an idle modem isn't what drives them at stock clocks.
- **Single cable vs the Y-adapter (006, 2026-10-13/14, at WiFi-cycle currents):**

  | | Single new USB-C cable (47 wakes overnight) | Y-adapter + the same cable (31 wakes) |
  |---|---|---|
  | Wakes made | 47/47 | 31/31 |
  | Power-on dips ("newly connected") | 30 % | 35 % |
  | `get_throttled` | 0x0 throughout | 0x0 throughout |
  | Vout mean / min | 4.92 / 4.81 V | 4.89 / 4.80 V |

  No difference at 0.6-0.9 A, as expected: one A port carries that easily, and the dips are a short inrush at power-on that neither wiring removes. This doesn't settle the wiring for the field, where a cellular upload can coincide with segmentation (above) and has peaked at 2.06-2.21 A, past one port's 2 A rating ([UNIT006_POWER_FAILURE.md](UNIT006_POWER_FAILURE.md)). Keep the Y-adapter until a combined segmentation + cellular test on one cable shows otherwise.

---

## Combined-load test: segmentation, all cores, WiFi and cellular (006, 2026-10-15)

006 on its V50 (wall-charged, Y-adapter), Witty Pi output sampled about 30 times
a second (`i2cget` of the current/voltage registers, which take a fresh ADC
reading each time), `get_throttled` once a second. Segmentation was the 5-band
model through the daemon in a loop; "all cores" was `stress-ng --cpu 4`. WiFi
and cellular were never on together: the WiFi radio was off whenever cellular
was up. Uploads went to a public speed-test endpoint (Cloudflare `__up`); the
whole test used about 6.4 MB of cellular data.

| Load | Mean | Peak | Min Vout | Pi under-voltage |
|---|---|---|---|---|
| Idle | 0.63 A | 0.96 A | 4.75 V | no |
| Segmentation | 1.32 A | 1.97 A | 4.63 V | no |
| Segmentation + cellular upload (2 MB) | 1.18 A | **2.51 A** | **4.55 V** | **yes** (0x50005) |
| All 4 cores | 1.42 A | 1.93 A | 4.66 V | no |
| All 4 cores + WiFi upload (100 MB) | 1.67 A | 1.97 A | 4.56 V | no |
| All 4 cores + cellular upload (3 MB) | 1.34 A | **2.60 A** | **4.48 V** | **yes** (0x50005) |
| Cellular alone (a first run, after the load ended) | 0.61 A | 1.76 A | 4.51 V | no |

- **The modem's bursts on top of CPU load are what cross the line:** 0.6-0.9 A
  above the load alone, to 2.5-2.6 A, and the Pi flagged under-voltage while it
  happened, even through the Y-adapter. WiFi under the same load stayed under
  2 A without a flag.
- **The fix in software:** heavy CPU work and cellular transmission take turns
  (`tools/lock_utils.py` `power_exclusive`). Coregistration and segmentation
  hold the power lock while they run. Over cellular, each request attempt
  (a POST, the command poll, an ack) takes the lock and lets it go afterwards
  (`upload_power_turn`), after any capture in progress: coregistration leaves a
  per-capture lease that segmentation removes, and uploads and the cellular
  warm-up wait while one is live. Bringing cellular up and waiting for Tailscale
  run without the lock (one bring-up at a time, under a separate connect lock);
  registration added about 0.15 A to segmentation's peak on 005 (2026-12-05),
  far less than a data upload. Every wait is at most 30 s, then goes ahead
  anyway, so a stuck holder never stalls a cycle, and a capture's steps stay
  inside the graph's 60 s period: past it the next iteration overtakes the
  capture and it is lost (#381). Until 2026-12 the upload held the lock from the
  bring-up to the end of the upload, and the heavy steps waited up to 120 s.
- Cellular came up in about 1 s on the second run; on the first it took about
  5 minutes, which wasn't seen again.

### Powering the modem separately (split cable or powered hub)

Feeding the modem from the battery pack directly would take its bursts off the Pi's
input, but it has two real problems:

- **Back-feeding the Pi.** A powered hub, or a split cable that keeps the VBUS
  wire to the Pi, can send 5 V back into the Pi's USB port. Many cheap hubs
  connect their supply to the upstream VBUS as well as the downstream ports. The
  Pi 4 doesn't support being powered that way: it can be left partly powered,
  fail to boot, or risk SD-card writes. On our units it is worse: when the Witty
  Pi cuts the Pi's power at shutdown, a back-fed USB port could keep the Pi
  partly powered, which can confuse the Witty Pi's halt detection (it watches
  the Pi's TXD line) and defeat the power cut. Only a hub that doesn't back-feed
  (or a cable with the Pi-side VBUS wire cut, which forum users report as
  unreliable) would be safe.
- **An always-on load.** Today the modem loses power with the Pi, and USB is
  off through early boot (`usb-power-off.service`). Powered from the pack it
  would stay on between wakes, registered on the network, a continuous drain
  on a 48–72 Wh pack, unless something switched it, and `uhubctl` would no longer
  control its power.

So the software fix is the better first step; a separately powered modem would
need a non-back-feeding switched supply.

### Is one USB-C cable enough without the overlap?

With heavy work and cellular kept apart, the peaks were 1.97 A (segmentation,
or all cores with WiFi) and 1.76 A (cellular alone): just under one A
port's 2 A rating (V50 and V75 alike). The single cable also drops less than the Y-adapter in our
earlier measurement (29 vs 59 mV/A, [UNIT006_POWER_FAILURE.md](UNIT006_POWER_FAILURE.md)),
so on a unit with a low reading it would give a higher voltage, provided the
port holds a 2 A peak. That's at the edge of the rating, so confirm it on a
unit (009, which reads low) by running this test on a single cable with the
power lock in place before taking the Y-adapter off any unit.

## Ideas that still apply

| Idea | Effect |
|---|---|
| Cap emergency mode (e.g. 6–8 h), then fall back to frequent scheduled wakes | Protects the battery during long events |
| Measure the off-state draw; if the mDot dominates, consider whether it must listen overnight | Up to about 1–2 Wh/day |
| Cache the camera's AWB gains across boots | About 5 s per wake |
| Battery-aware scheduling | Needs a real battery measurement first (see [Battery state of charge](#battery-state-of-charge)) |

No longer relevant:
- **Bigger panel:** the pack's 2 A (about 10 W) input cap makes it pointless.
- **INT8 or ONNX for speed:** done.
- **Powering the modem down between cycles:** the Pi and modem are fully off between wakes, and only on for about 2.5 minutes.
- **Keeping the modem in low power during a wake:** measured, no saving (see [The LTE modem](#the-lte-modem)).
- **Trimming the ON window:** the Pi already shuts down when its cycle ends.

---

## Battery state of charge

**Today the units have no way to measure it.** Units 005 and 006 have neither
of the sensors `tools/battery_manager.py` supports (ADS1115 at 0x48, INA260 at
0x40). Until 2026-10-07 `battery_pct` was the Witty Pi's output voltage mapped
from 4.75 V (0 %) to 5.10 V (100 %). But the pack's 5 V output is regulated, so
the voltage moves with load and cabling, not charge: a wall-powered unit read
37–54 % within minutes, and the noise set off LoRa sends. Since then no
battery percentage is sent; the Witty Pi voltage is kept for diagnostics only.

### Planned: read the pack's own charge signal through the mDot

The packs put a scaled cell voltage on a pin of their top USB-C port
([Voltaic](https://blog.voltaicsystems.com/reading-charge-level-of-voltaic-usb-battery-packs/)):

- **New design (all current units' V75s):** on the **SBU pins (A8/B8)** of the
  USB-C PD port. The redesign moved it there because D+ now carries Power
  Delivery ([V75](https://voltaicsystems.com/v75)). The scale isn't published:
  measure it on the bench against the cell voltage before using it.
- **Old design (V25/V50/V75 before the refresh):** on the **D+ pin**, about half
  the cell voltage: roughly 1.85–2.1 V full, about 1.73 V when the pack turns its
  USB output off.

The mDot can read it with no new chips:

- **ADC pin:** `PB_0` is unconnected on the main-branch HAT and unused in
  the mDot-AT-firmware repository (private, team access). In use: `PB_1` (Witty Pi switch, heartbeat, emergency out),
  `PA_5` (boot), `PC_1` (Pi state), `PA_6` (emergency in), `PC_4`/`PC_5` (ID).
  Spare ADC alternatives: `PA_1`, `PA_4`, `PA_0` (wake pin), `PA_7`.
- **Always readable:** the mDot stays powered while the Pi is off (battery 5 V;
  on hand-wired units through the Witty Pi's P2 5 V input), so it can read the pack while the Pi is off (a resting voltage, more accurate
  than one under load). Its ADC reference is about 3.0 V; check the SBU scale
  fits under it.
- **Wiring:** a USB-C breakout in the pack's top port with **only the signal pin
  (SBU on the new design) and GND** connected, never VBUS or CC. Signal to
  `PB_0` through about 10 kΩ, with 100 nF from the pin to GND, and the pack's
  ground shared with the HAT.
- **Blocker, still being investigated:** the charge signal is only on the PD
  USB-C port, and anything plugged into that port turns Always On off on the A
  ports. How to read it without losing Always On has to be worked out carefully
  before any unit is wired this way. Check on the
  bench whether a breakout with only the signal pin and GND (no VBUS, no CC
  resistors) still trips it: watch whether the pack's output stays on through a
  long low-current idle. If it does trip, the reading needs another route, or
  Voltaic's guidance on reading it while Always On stays engaged.
- **Firmware:** a new AT command in mDot-AT-firmware that reads `AnalogIn(PB_0)`
  and returns the voltage.
- **Node software:** a new first path in `battery_manager.py` that asks the
  mDot through the LoRa daemon, with the signal to cell-voltage scale
  calibrated per pack.
- **Calibration:** run the full drain test (below) with the signal logged once a
  minute, to map it to charge and set the empty point. Fix `CELL_V_MIN` while
  doing it: 3.0 V now, but the V50 cut out at about 3.45 V per cell; find the
  V75's point in the same test.
- **Accuracy to expect:** about ±10–15 % of charge mid-range, where a Li-ion
  cell's voltage is flat. Better near empty, which is when it matters.
- **v6 HAT:** add a connector for the charge-signal lead. The KiCad mDot symbol's
  pin numbers don't match MultiTech's guide (PB0/PB1 are swapped, as are
  PA0/PA7), so lay out by pin name and check the footprint.
- **Always On:** plugging anything into a USB-A port presses a mechanical
  switch that puts the pack in Always On mode, so a field unit, wired to both A
  ports, is always in it.

Also in `battery_manager.py`: the INA260 path ignores charging and charges the
whole off period at the current measured at boot. Fix it before anyone fits an
INA260.

## Boot and shutdown (005, 2026-10-22)

*Measured* with a 5 Hz sampler of the Witty Pi's Vout × Iout, started from early boot by a one-off unit; 005 in bench mode (no ticktalk), woken by a Witty Pi alarm. The sampler adds a little load.

| Phase | Time | Energy | Mean power |
|---|---|---|---|
| Power-on to kernel start (bootloader) | about 7.7 s | about 5-7 mWh | estimate: not sampled |
| Kernel start to first sample | 6 s | about 4-5 mWh | estimate |
| First sample to the Witty Pi daemon ready (uptime 6-15 s) | 9 s | 7.5 mWh | 3.0 W |
| Uptime 15-45 s | 30 s | 17.5 mWh | 2.1 W |
| Uptime 45-120 s | 75 s | 62 mWh | 3.0 W (peak 7 W at 74 s) |
| Idle, uptime 120-240 s | 120 s | 104 mWh | 3.1 W |
| Shutdown request to the sampler being killed | 8.8 s | 9.6 mWh | 3.9 W (6 W at the end) |

So, on 005 on the bench, a boot to "ready" costs about 25-35 mWh and a shutdown about 10-15 mWh (provisional until more accurate data): about 40-50 mWh together, the same as about 50-60 s of idling at 3 W. Staying up between captures only pays for gaps shorter than about a minute; for anything longer (emergency mode's 10-min interval), shutting down and waking on the Witty Pi alarm saves most of the energy:

| Emergency mode, 10-min interval | Per day |
|---|---|
| Pi kept on (about 3 W idle) | about 72 Wh |
| Shut down between captures (boot + one capture + shutdown, about 0.09 Wh, ×144, plus under 0.05 W off) | about 13-14 Wh |

The off draw (Witty Pi + mDot) was below what two cheap USB meters (different models and vendors) could read, on 006 and on 005 (2026-10-22): under their resolution, so at most a few tens of mW. The estimates use 0.05 W as an upper bound. Those readings were taken while the mDot ran from the Witty Pi's 3.3 V rail.

**Where to measure now.** The mDot takes its 5 V from the Witty Pi's P2 input, so it sits downstream of the battery's USB-A output. A meter at the battery's USB-A output (on the Y-cable) sees the whole unit's off-state draw: Witty Pi standby plus the mDot. It doesn't see the V75's own draw (about 7 mA). To get the mDot alone, measure in series with its 5 V lead; the Witty Pi's share is the difference. The cheap USB meters can't resolve these currents, so use a multimeter or a shunt.

### Why 005 idles at 3 W, not 2 W (2026-10-22)

005 idled at a steady 1.96 W from 10-04 to 10-16 and at 2.9-3.1 W from 10-19 about 15:00, after two power-on boots that afternoon (Witty Pi reason 0x0a). It is the USB devices: the Quectel EC25 modem and the PCM2902 USB microphone, which 005 didn't have in the earlier measurement. Measured at 5 Hz:

| State | Mean |
|---|---|
| Normal (USB on, modem on and searching) | 2.97-3.17 W |
| Modem in low power (`mmcli --set-power-state-low`) | 2.93 W |
| Modem de-authorized (still powered) | 2.60 W |
| Microphone de-authorized | 3.07 W |
| USB power off (`uhubctl`, all four ports) | 1.90 W |

So the modem draws about 0.6-0.9 W while powered, even in low power, and the microphone about 0.1 W. The four USB ports share one power switch, and `usb-power-on.timer` turned them on 8 s after every boot, so a unit with the modem paid about 1 W for its whole awake time. USB is now on only when needed (2026-10-22: the daily GPS fix, a cellular upload, a recording; `tools/usb_power.py`); the modem's GPS needs 40-50 s for a fix, which sets the cost.

## Still to measure

1. **Off-state draw, above all the mDot's:** below what two USB meters could read (2026-10-22), though the radio alone should show. Measure the mDot's current in series with its 5 V lead with a multimeter, Pi off (see "Where to measure now"); it moves daily use by up to 2 Wh ([The mDot's always-on draw](#the-mdots-always-on-draw)). The V75's own 7 mA is on top.
2. **Energy per wake, boot and shutdown included:** captures sampled at 5 Hz on 2026-10-06; boot and shutdown measured on 005 on 2026-10-22 (below). Still missing: the first ~14 s after power-on (bootloader and kernel, before any sampler can run), estimated.
3. **WiFi's draw:** idle looked about 0.3–0.6 W lower with WiFi disconnected, in one session.
4. **Solar charging through the V75's solar jack:** a load test while it charges from the real panel in sun.
5. **Winter yield** at the 10 W input cap, at the site, on an overcast and a clear day. (The V75 charges from 5 mA of input, per Voltaic.)
6. **The V75 in the cold and the heat:** whether output and Always On come back by themselves after a cutoff below −15 °C or above 60 °C, and the enclosure temperature on a sunny day (charging stops above 45 °C).
