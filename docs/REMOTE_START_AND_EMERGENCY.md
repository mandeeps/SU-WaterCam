# Remote start and emergency mode

Two separate commands, each with one meaning whatever the Pi's power state.

| Downlink (fPort 10) | Meaning | Who handles it |
|---|---|---|
| `!` (0x21, exactly one byte) | **Remote start**: power a sleeping Pi on | The mDot. If the Pi is off (GPIO5/PA_6 low) it pulses the Witty Pi switch (PB_1, 1.5 s); if the Pi is on it does nothing. It never forwards the byte. |
| `[seq] 21 91 HH` | **Emergency mode on** for `HH` hours (hex, `01`–`A8`, so up to 168 h); `21 91 00` uses `emergency_max_hours` (default 24; a nonzero `HH` is also stored as the new `emergency_max_hours`, so a later `21 91 00` uses that value) | The node, over LoRa or IP. It acks with its status (`{"ak":seq,"dbg":1,"em":1,...}`). |
| `[seq] 99 99` | **Emergency mode off** | The node, over LoRa or IP. It acks with its status. |

`21 91` and `99 99` are command frames: a leading `seq` byte, then the blocks
([SYSTEM_REFERENCE.md](SYSTEM_REFERENCE.md#command-frames)). The server picks the
seq; a frame typed by hand uses seq `00`, for example `00219118` (on for 24 h) and
`009999` (off). A resent frame (same seq and bytes) is acked again but not applied
again, so a resend does not restart the emergency timer; seq `00` is applied every
time.

## Why they were split

`!` used to mean both. A sleeping Pi woke for one normal cycle and was **not** in
emergency mode, because the mDot doesn't forward `!` and its log line about it is
printed before the Pi is up. A Pi that was already on read that log line and
**turned emergency mode on**. So "Enable Emergency Mode" on the dashboard did nothing
lasting for a sleeping node, and waking a node that happened to be on put it into
emergency mode, which takes its Witty Pi shutdown alarm out of the schedule.

Now the node only logs the mDot's `EMERGENCY: PA_6 pin state: N` line. A bare
`21` payload, which reaches the Pi when the mDot's Class C processor is off
(`AT+CPROC=0`), is logged the same way.

## Emergency mode for a sleeping node

The mDot drops downlinks while the Pi is off, so the API delivers `21 91 HH` the
way it delivers a remote debug request: send it; if the node doesn't answer within
60 s, send `!`, wait 75 s for the Pi to boot, then resend the command every 35 s
until 4 minutes after the `!`, until the node's status uplink acks it (`ak` equal to the frame's seq; `em: 1` shows it took
effect). Over IP the command is offered in every reply until `POST /ip/ack`. A woken Pi runs `lora_daemon` before ticktalk,
so the command arrives before the normal cycle ends.

## While in emergency mode

- It captures every `emergency_frequency` minutes (default 10, 1-240; `13 93`), the
  first within a minute of starting, and uploads each capture. A remote access session
  holds the unit the same way once its wake's captures are done. A change of
  `emergency_frequency` applies from the next capture.
- Between captures the Pi is off (`tools/emergency_sleep.py`): after each
  capture and its uploads it picks up commands, arms the startup alarm for the
  next capture (this boot plus `emergency_frequency`, at least 3 minutes away)
  and shuts down. A GPS window still open at that point (a knock, a server
  request) runs to its end first, and the wake is timed after it, so a long
  window can't outlast the alarm; the shutdown keeps that alarm rather than the schedule's next
  slot (`tools/ensure_next_wake.py` never moves a wake later). It stays up and
  captures on the loop's period instead when the interval is under 3 minutes,
  during a remote access session, with `emergency_sleep` false, or if the alarm
  doesn't read back. The mDot listens meanwhile, and a command sent while the Pi
  is off is delivered at the next wake, at most one interval later. At each
  boot the runtime re-arms the backstop below before capturing, replacing the
  shutdown `runScript.sh` arms for the end of the schedule's current ON window.
- `call_shutdown` skips the iteration limit, and the Witty Pi's shutdown alarm moves
  from the schedule to a backstop an hour after emergency mode should end, with
  the startup alarm 10 minutes after that (each sleep then sets the startup alarm
  for its next capture).
  `call_shutdown` re-arms the backstop each iteration, so a resend moves it out
  too. Three layers end emergency mode: the graph at the time limit,
  `max_awake.py` 15 minutes plus one capture interval later if the graph hangs
  (when the unit sleeps between captures, as by default, `max_awake.py` already
  powers off a wake that runs past `max_awake_minutes`, leaving emergency mode
  on), and the Witty Pi's backstop
  an hour later if the Pi itself is stuck (#209); the startup alarm then brings
  the unit back by itself. `emergency_max_hours` 0 no longer means "no limit":
  it ends after 72 hours, so a forgotten emergency can't run an unvisited unit
  flat. A value above 168 (only a hand edit of `runtime_config.json` can set
  one) ends after 168 hours. A missing `emergency_since`, or one more than 5 minutes ahead of the
  clock, restarts the emergency's clock at the next iteration.
- It ends after `HH` hours (`emergency_since` + `emergency_max_hours`), on `99 99`,
  or when the dashboard turns it off. Ending it re-arms the installed
  `schedule.wpi` (it never rewrites the file). With none installed it puts one
  back: `~/wittypi/schedule.wpi.deploy`, else the newest `schedule.wpi.deploy-*`
  (in `~/wittypi` or `~`), else the newest `~/wittypi/schedule.wpi.bak-*`, else
  `config/wittypi/watercam_daylight_2h.wpi`; only if none can be installed does it
  generate one from the `wittypi_*` settings. When the LoRa daemon ends it (a LoRa
  `99 99`), `runScript.sh` can't run (the daemon has `NoNewPrivileges`, so sudo
  fails): it arms the startup alarm for the schedule's next slot directly and
  clears the backstop's shutdown alarm; the next boot's `runScript.sh` arms both
  as usual.
- If the capture graph is hung and can't end it, `max-awake.timer`
  (`tools/max_awake.py`) does: 15 minutes plus one `emergency_frequency` past that deadline it turns
  `emergency_mode` off and powers the unit off; the next slot is armed on the way down.
  A unit that sleeps between captures doesn't wait that long: a wake that runs past
  `max_awake_minutes` (default 60) is powered off with emergency mode left on. If that
  unit couldn't arm its next capture (a Witty Pi I2C fault), it stays up capturing until
  then, and after the power-off it wakes at its next schedule slot, which can be hours
  away at night: emergency captures pause until then.

## Older nodes

A bare `21` payload (the IP command before `21 91`) and frames without a seq byte
are no longer accepted. Update the nodes and the API together: a node running older
software ignores frames that start with a seq byte, and a new node no longer treats
`!` as emergency mode.
