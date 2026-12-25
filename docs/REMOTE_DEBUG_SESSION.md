# Remote debug session: Tailscale SSH over cellular, started over LoRa

An admin can ask a deployed node, over LoRa, to bring its cellular connection up
and stay reachable with `tailscale ssh` for a set time, even if the Pi is off.
The node stops its capture workflow, so nothing shuts it down mid-session, and
everything goes back to normal when the admin ends the session or the time runs
out.

It is a standalone command, separate from emergency mode (which keeps capturing)
and from the planned maintenance mode (#117, Wi-Fi only).

## Command

`18 98 NN`, in a command frame (`[seq] 18 98 NN`, e.g. `00189803` by hand) on fPort 10
like the other downlinks. It has the same meaning over IP. The node acks it with a
status reply led by `"ak":seq` ([SYSTEM_REFERENCE.md](SYSTEM_REFERENCE.md#command-frames)).
The code picks the connection:

| Code | Connection |
|---|---|
| `18 98 NN` | Cellular directly, for units without WiFi (what `18 98` always meant) |
| `18 99 NN` | WiFi only: never cellular, so no SIM data |
| `18 9A NN` | WiFi if a known network answers within 2.5 min, else cellular |

WiFi is off while LoRa works (`tools/wifi_policy.py`); the WiFi sessions turn it
on and wait for a known network and Tailscale. With none in range, `18 99`
stays unreachable rather than use cellular. The session asks NetworkManager to
connect and cycles the radio once if that fails. A new code sent while the session
is still unreachable switches its connection, so `18 9A` after `18 99` falls back
to cellular. A Wi-Fi-only unit (`ip_upload.cellular_connection` set to `""` or
`null`) treats `18 98` and `18 9A` like `18 99`: it never powers USB for a modem
it doesn't have. A session that is still unreachable tries again every 5 minutes;
after three failed retries the node restarts once (a WiFi driver can refuse to
associate until the Pi restarts) and the session carries on after the boot. The
restart arms the Witty Pi startup alarm 4 minutes ahead on the Witty Pi RTC, reads
it back, then halts (`shutdown -h now`). It never reboots: the Witty Pi cuts power
when the Pi goes down, so a reboot leaves the unit off. If the alarm can't be
armed, the node stays up instead. Outside a
session, a bench unit (`wifi_when_lora_healthy`) whose radio is off gets it turned
back on within 30 s. The dashboard's Remote Access panel
picks the code (Connection). The status uplink adds `"wf"`: 1 when the session
is on WiFi.

| `NN` | Meaning |
|---|---|
| `01`–`18` (hex) | Start the session, or extend a running one, for `NN × 10` minutes (10 min to 4 h) from now |
| `00` | End the session and restore normal operation |

Values above `18` are capped at 4 h. On the node, the LoRa decoder sees it as
category `18`, command `98`, value `NN`, read as hex.

A start that arrives while field setup's cellular MTU check runs is kept and applied
once the check is over (its cleanup would take cellular down under the session): see
[CELLULAR_DATA.md](CELLULAR_DATA.md). `00` cancels a start kept this way, and one older
than 40 minutes is dropped.

## Session actions

While a session is up, the admin can ask the node to do one thing and get a short
answer over LoRa. Currently there is one action, the status check; collect logs, test
capture and restart service would use the same dispatch (`ACTIONS` in
`tools/remote_debug.py`).

**Command:** `1A 9A II AA` in a command frame (`[seq] 1A 9A II AA`, e.g. `00 1A 9A 0C 01`
by hand), the same over LoRa and IP. `II` is the action id (1-255, `00` is rejected), `AA`
the action: `01` status check. The API picks ids that aren't reused within 10 minutes.

**Where it runs:** `lora_daemon` (NoNewPrivileges) and the IP downlink only spool it as a
file in `data/remote_debug_actions/` (`remote_debug.request_action`); `remote-debug.path`
starts `remote-debug.service` at once, and `tick` runs it with the privileges the
actions need. With no session running the action is refused, with a result.

**IP poll:** ticktalk, which normally polls the IP command queue, is stopped during a
session, so every `tick` (30 s) polls it once the session has Tailscale up, applies each
frame like ticktalk does (`handle_downlink_reply`: each frame once, then `/ip/ack`) and runs
any spooled action. The poll applies every queued command, not only actions (parameters,
schedule, emergency, remote session codes), because ticktalk is stopped. A schedule change
or emergency off re-arms the Witty Pi, so the next tick puts the session's alarms back. Over IP the ack is the only report; the result goes over LoRa.

**De-dup:** a frame that came over both transports is applied once (`data/applied_commands.json`).
The action id is also remembered for 10 minutes in `remote_debug.json` (`"actions"`), so
the same id in two different frames runs once. It is forgotten when the session ends.

**Result** (LoRa uplink, compact JSON, trimmed from the end to the payload limit like the
status uplink; it is not sent if `ai`, `ac` and `ok` (24 B) don't fit):

| Field | Meaning |
|---|---|
| `ai` | the action id |
| `ac` | the action code |
| `ok` | 1 done, 0 not done |
| `er` | only with `ok` 0: 1 no session, 2 unknown action, 3 failed |
| `sv` | status check: service bitmask, 1 ticktalk, 2 lora_daemon, 4 segformer_daemon, 8 remote-debug (its timer) |
| `vr` | status check: software version, `2026.10.7`, `+N` commits past the tag, `!` if modified |
| `ca` | status check: minutes since the newest capture in `images/` |
| `tn`, `wf`, `cl` | status check: Tailscale, WiFi, cellular up (0/1) |

Example, 78 B: `{"ai":255,"ac":1,"ok":1,"sv":14,"vr":"2026.10.7","ca":37,"tn":1,"wf":1,"cl":0}`
(53 B at SF9 keeps `ai` to `vr`). No SIM data. The action id is `ai`, not `ak`, which the API reads as a command ack.

## Sequence

```
admin: dashboard "Remote debug" (minutes, wake if off)
API:   send 18 98 NN (Class C, delivered at once)
         node awake? -> lora_daemon starts the session -> status uplink within ~2 min
         no status after 60 s and "wake" ticked:
           send "!"         mDot pulses the Witty Pi switch: Pi boots (~60 s)
           after 75 s, resend 18 98 NN every 35 s until 4 min after the "!",
           until a status uplink says rd > 0
node:  1. hold the Witty Pi alarms                (the Pi stays on past its window; see below)
       2. stop ticktalk.service                   (no capture load, no call_shutdown)
       3. nmcli connection up Quectel             (pi may do this: polkit rule)
       4. wait for Tailscale: BackendState Running and Self.Online (up to 120 s)
       5. LoRa status uplink {"ak":<seq>,"dbg":1,"rd":<min left>,"tn":<tailscale 0/1>,"cl":<cellular 0/1>,
          "wf":<wifi 0/1>,"tt":<ticktalk stopped 0/1>,"wa":<shutdown alarm held 0/1>}
admin: tailscale ssh pi@ufo-01-01-NNN...
end:   dashboard "End remote debug" (18 98 00), or on the node:
         ~/SU-WaterCam/venv/bin/python ~/SU-WaterCam/tools/remote_debug.py stop
       or the time runs out (checked every 30 s by remote-debug.timer)
node:  1. cellular down, if it is managed on demand (Quectel autoconnect off)
       2. clear the session's backstop shutdown alarm, then re-arm the Witty Pi from the installed schedule.wpi (runScript.sh);
          not in emergency mode, which sets its own alarms (a backstop shutdown
          and the next capture's startup)
       3. start ticktalk.service: a normal cycle, then its usual shutdown
          (not if ticktalk.service is disabled, as on a bench unit: it stays up;
          in emergency mode a "power off" end starts ticktalk instead)
       4. LoRa status uplink with rd 0
```

## Session end and Witty Pi alarms

**End by uptime.** The session's end is kept as seconds since boot (`until_mono` in
`data/remote_debug.json`), so a clock step (syncTime at boot, `correct_clock` after an
upload) can neither cut a session short nor stretch it. Every tick moves the wall-clock
`until`, which max_awake, the WiFi policy and the last-downlink check read, to now + the
time left. A start or extension sets the end at most `MAX_MINUTES` (240) from now, and
never more than 240 min after the session started in this boot. After a restart mid-session
the uptime end belongs to the last boot, and the clock may not be set yet that soon after
boot: for the rest of that boot the end follows the wall-clock `until`, as it did before,
capped the same way, until a start or extension counts it by uptime again. A session started
by the previous release is counted by uptime from its first tick in the same boot.

**Alarms.** On a unit with a `schedule.wpi`, the session keeps a Witty Pi shutdown alarm at
its end + 10 min (`ALARM2_SLACK_S`) instead of clearing it: if the Pi hangs or
remote-debug.service dies, the Witty Pi still powers it off; the clean stop at the end
normally comes first. The startup alarm is moved to the first schedule slot at least 2 min
after that cut when it is unset or earlier than that; a later one is left as it is. Both are timed
by the Witty Pi RTC's now + the time left, not the system clock, which can be a day off.
Each tick only reads them and writes one only when it is off (the alarm registers are
EEPROM-backed): after an extension, or after a schedule or emergency-off command re-armed
them. A unit without a `schedule.wpi` (bench, parked) keeps the shutdown alarm cleared, as
before: a cut there would leave no startup alarm. If the RTC can't be read, the shutdown
alarm is cleared instead. In emergency mode the startup alarm (the next capture) is left
alone. An alarm is written day 0 first and its day last, so it practically never passes
through "now" while its registers change (the firmware fires an alarm 0-1 s after its time;
the one remaining case is a half-written 23:59:59 on day 0 at 00:00:00 on the 1st).
Known limits: after a clock step, `ensure_next_wake` (re-arming after the step) pulls the
startup alarm to the next slot, which can be before the backstop; the next tick (within 30 s)
moves it back. A start from the command line during a restart attempt moves the restart's
startup alarm to the first slot after the session.

**Operators:** a session that runs out cuts detached work too (and on a scheduled unit the
backstop powers the Pi off 10 min later): extend the session before a long operation.


`remote_debug.py stop --shutdown` skips the capture cycle and powers off at once;
the Witty Pi wakes the Pi at its next scheduled slot.

### Why the API resends after `!`

The mDot does not pass `!` to the Pi, and it drops any downlink that arrives
while the Pi is off. A woken Pi runs its normal boot: `lora_daemon` starts first,
then ticktalk, which shuts the Pi down after its cycles (a few minutes). The
resends make sure `18 98` reaches `lora_daemon` in that gap. The API sends the
plain command first and only sends `!` when there is no answer, which saves the
wake round trip for a node that is already up. `!` is only a remote start, so it
is harmless to a running Pi: the mDot checks the Pi's GPIO5 and does nothing
([REMOTE_START_AND_EMERGENCY.md](REMOTE_START_AND_EMERGENCY.md)).

The Witty Pi itself doesn't cut a woken Pi short: booted between slots, it arms
the shutdown for the end of the next ON slot, and `recovery_boot` only defers
boots caused by power returning, not switch presses.

## Node pieces

- **`tools/remote_debug.py`**: `start --minutes N`, `stop [--shutdown]`,
  `status`, `tick`. State in `data/remote_debug.json`: end time, what started
  it, and whether cellular was already up. Written atomically.
- **`lora_daemon`**: on `18 98/99/9A NN`, writes the request file and returns.
  It runs with `NoNewPrivileges`, so the session itself (which runs doas to stop
  ticktalk, re-arm the Witty Pi and power off or reboot) can't run there.
  **`remote-debug.path`** starts `remote-debug.service` as soon as the file is
  written; the service sends the status uplinks through the daemon's socket.
- **IP downlink**: the command (acked with `POST /ip/ack`) writes a request file that the timer picks up, since
  ticktalk can't stop itself and keep running the session.
- **Actions:** `remote_debug.request_action`, `handle_action`, `run_spooled_actions`,
  `poll_ip_commands` (see Session actions above).
- **`remote-debug.timer`** runs `remote_debug.py tick` every 30 s as `pi`. It
  applies a pending request and ends an expired session. It doesn't depend on
  `lora_daemon`, which a node without an mDot doesn't run.
- **Privileges**: `pi` stops and starts ticktalk with
  `doas systemctl stop|start ticktalk.service` (two nopass rules added to
  `config/doas.conf`), falling back to `sudo -n`. The Witty Pi calls are the ones
  emergency mode already uses. `nmcli` needs the polkit rule from section 1.5.1
  of the deployment guide.

## Safety

- **Every session ends:** 4 h maximum, and the timer ends an expired session even
  after a reboot or a `lora_daemon` crash.
- **Restore only re-arms the installed schedule.** It never writes `schedule.wpi`.
  (`apply_emergency_schedule(False)` regenerates the file from config values, so
  it isn't used here.)
- **Restarting a node mid-session doesn't strand it:** at boot, `tick` sees the
  session is still running and keeps ticktalk stopped. A session that expired
  while the Pi was off is ended on the first tick.
- **Data rate:** the status uplink is trimmed to the mDot's payload limit, keeping
  `{"ak":N,"dbg":1,"rd":N}` (about 25 B), where `ak` (the command's seq, 10 B alone)
  is what the API confirms with. The ack alone fits even at SF10 (11 B), so the API
  can confirm at any rate; `dbg` and `rd` come as room allows. The session starts either way.
- **Cost:** a session uses roughly 1–5 MB of the 500 MB SIM (Tailscale overhead
  plus the SSH traffic) and keeps the Pi on at about 2–2.6 W. Use short sessions
  on units with marginal power.

## Working on a cellular unit (lessons from a deployed unit, 2026-12)

- **Use a session, not a normal wake.** A scheduled wake is up for only a few
  minutes (its captures `photo_interval` apart, 60 s by default, then the shutdown). Over cellular, Tailscale
  usually relays through DERP (carrier NAT blocks direct UDP), and the SSH
  handshake can stall for longer than the whole wake. On one unit, catching the
  hourly wakes failed all day; within a session SSH worked.
- **SSH options that helped:**
  `ssh -o KexAlgorithms=curve25519-sha256 -o ControlPath=none -o ConnectTimeout=40 pi@ufo-01-01-NNN.<tailnet>.ts.net`
  (wrap it in `timeout 100` in scripts). This is the same Tailscale SSH as
  `tailscale ssh` (tailscaled answers port 22 on the tailnet address), so the
  Tailscale SSH check still applies: approve it first. OpenSSH 10 defaults to a
  post-quantum key exchange (`mlkem768x25519-sha256`) with larger handshake
  packets, and a shared control socket can hang on a dead earlier connection.
  With these options a connection took about 4 s.
- **Don't wait for `tailscale status` to say online:** it lags behind the node.
  Try SSH anyway, with generous timeouts as above.
- **`tailscale netcheck` on the node** shows where the SIM's traffic reaches the
  internet and the latency to each DERP region. The nearest region can be far from
  the unit: the carrier's gateway decides it, not the site.
- **Installing a release over cellular** works, but costs SIM data: a shallow
  fetch of the tag, plus `pip install` if `requirements.txt` changed (check the
  release notes first; use WiFi when you can).
  `sudo tools/install_system.py --release vYYYY.MM.N --apply --allow-cellular`.
  Run it detached so a dropped connection can't interrupt it, with absolute paths
  (the unit runs as root, so `~` would be `/root`):
  `sudo systemd-run --unit=install-release --working-directory=/home/pi/SU-WaterCam /bin/bash -c "/home/pi/SU-WaterCam/tools/install_system.py --release vYYYY.MM.N --apply --allow-cellular > /home/pi/install.log 2>&1"`.
  Read `/home/pi/install.log` afterwards and run `--check` (before a retry, run
  `sudo systemctl reset-failed install-release`). **If the log has a `FIREWALL:`
  line,** the release loaded the firewall and it is stopped again after 5 minutes
  unless you open a new SSH connection and run
  `sudo tools/install_system.py --confirm-firewall`. The installer restarts
  `lora_daemon` and `segformer_daemon`, and in some releases journald, gpsd or the
  cellular filter; it never starts or stops ticktalk, so it doesn't start a capture
  cycle inside the session.
- **A test cycle inside a session runs more captures than `shutdown_iteration_limit`.**
  The session stops ticktalk; if you start it again for a test, `call_shutdown()`
  won't power off while the session is active (`Not shutting down: a remote access
  session is active (set by the last downlink check)`), and each such iteration
  lets one more capture start (`tools/wake_gate.py`). So ticktalk keeps capturing,
  and uploading over cellular, for as long as the session lasts. Once the wake's
  captures are done, `tools/photo_interval_watcher.py` slows the period to
  `emergency_frequency` (default 10 min; the log shows
  `📸 Capture period 60s → <N>s (emergency_frequency)`), but a capture already
  scheduled still runs. Expect the extra captures, and stop ticktalk
  (`doas systemctl stop ticktalk.service`) before you end the session. Normal
  wakes aren't affected.
- **A shutdown test with a stand-in `doas`** (a script that logs the call and
  exits 0, put on ticktalk's PATH by a systemd drop-in for `ticktalk.service`):
  keep the script under `/run`, so a reboot clears it, and remove the drop-in
  (`sudo rm` it, then `sudo systemctl daemon-reload`) before the session ends.
  Ending a session, by `remote_debug.py stop` or when its time runs out, starts
  ticktalk for a normal cycle (except with `--shutdown`); with the stand-in still
  on its PATH, `call_shutdown()` believes it shut down, so the unit stays up,
  uploading over cellular, until the Witty Pi cuts power at the end of its window.
  `remote_debug.py stop` itself runs outside ticktalk and uses the real `doas`:
  `~/SU-WaterCam/venv/bin/python ~/SU-WaterCam/tools/remote_debug.py stop --shutdown`
  re-arms the Witty Pi and powers off at once (check `Schedule next startup` in
  `~/wittypi/wittyPi.log` at the next wake). In emergency mode it does neither:
  the schedule isn't re-armed and ticktalk is started instead.

## Install on a node

```bash
cd ~/SU-WaterCam
sudo tools/install_system.py --apply   # installs the units and doas.conf (checked with `doas -C` first)
mkdir -p data/remote_debug_actions   # optional: the node creates it on the first action
sudo systemctl restart lora_daemon
```
