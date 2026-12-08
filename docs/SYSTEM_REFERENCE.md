# System reference

> **Scope:** this note covers the node's command frames, acknowledgments, the wake schedule and the pose data. For the whole node (hardware, services, capture, segmentation, sending, shutdown, updates) read [OVERVIEW.md](OVERVIEW.md) first.

Settings (runtime parameters, config files, flag files, environment, service flags) are listed in [CONFIGURATION.md](CONFIGURATION.md).

## Command frames

The server controls a node with command frames. A frame is the same over LoRa
(fPort 10 downlink) and IP (hex in `/ip/downlink` and `/ip/uplink` replies), and
one parser reads both (`tools/transmit_ip.py`: `parse_command_frame`,
`apply_command_frame`):

    [seq u8][code HH LL][value]...[code HH LL][value]

Blocks have no length byte; each code has a fixed value width. A frame is valid
only if everything after `seq` parses as known blocks, otherwise nothing in it is
applied.

**seq.** 1 to 255 identifies the command; the server counts it per device and
doesn't give a device a seq it has pending or got in the last 8 days. The node
applies a frame once: the same seq and bytes again within 7 days (and within
its last 64 applied commands) is a resend, acked with the stored result and
not applied (`tools/command_log.py`). That covers the server's resends (up to
24 hours) and a copy that waited in the ChirpStack queue. A server that
counted seq fleet-wide could reuse one within the 7 days, and the node then
skipped a new, identical command; the per-device seq prevents that. `00` means unsequenced (a frame typed by hand): it is applied every time, never
deduplicated, and acked as `ak: 0`.

| Code | Width (bytes) | Meaning | Accepted values |
|---|---|---|---|
| `10 90` | 1 | area threshold, % | 0-100 (`_PARAM_RANGES`); the node rejects larger values |
| `11 91` | 2 | stage threshold, cm (u16) | 0-65535 |
| `15 95` | 7 | wake schedule: start HH MM, end HH MM, interval u16 min, awake u8 min (site local time; `tools/schedule_control.py`) | interval 15-1440, awake 5-60 and < interval |
| `13 93` | 1 | emergency capture interval, minutes | 1-240 |
| `14 94` | 1 | flood-code interval, minutes | 1-240 |
| `16 96` | 1 | audio recording | 0 or 1 |
| `17 97` | 1 | IP upload in each of the next NN wakes | 0 cancels |
| `18 98` / `18 99` / `18 9A` | 1 | remote debug session, NN x 10 min (cellular / WiFi only / WiFi else cellular) | 0 ends |
| `1C 9C` | 1 | cellular data cap after a SIM top-off: the SIM's total volume in 500 MB blocks; the cap becomes 90% of it (`ip_upload.cellular_data_cap_mb`, `tools/cellular_health.py`) | 1-20; raise-only (refused unless above the cap in force) |
| `1A 9A` | 2 | session action: id u8 (1-255), action u8 (1 = status check); only runs inside a remote debug session ([REMOTE_DEBUG_SESSION.md](REMOTE_DEBUG_SESSION.md#session-actions)) | id 0 is rejected |
| `21 91` | 1 | emergency mode on for HH hours | 0 = `emergency_max_hours`; capped at 168 |
| `50 01` | 0 | status request: the ack is the node's status reply | |
| `19 99` | 0 | take a live GPS fix at the next wake (`tools/gps_window.py`) | |
| `19 9A` | 0 | accept the current orientation as the reference, after re-georeferencing (`tools/pose_monitor.py`) | |
| `99 99` | 0 | emergency mode off | |

The table is `DOWNLINK_CODE_LENGTHS` in `tools/transmit_ip.py`. A value outside its
range is skipped and the rest of the frame is still applied. Examples (seq `00`,
as typed by hand): `005001` status request, `00219118` emergency for 24 h,
`009999` emergency off, `0013933C` emergency capture every 60 min.

The mDot's own frames carry no seq and never reach the Pi: `!` (exactly one byte)
powers a sleeping Pi on, and `1B 9B HH` sets its watchdog. See
[REMOTE_START_AND_EMERGENCY.md](REMOTE_START_AND_EMERGENCY.md).

### Result codes

Each frame gets one result: `0` applied, `1` partly applied (some blocks out of
range), `2` rejected (invalid frame, or nothing applied).

A frame that could not be applied *now* gets no result and no ack: a write
failed with a config lock held past its 30 s timeout or an OSError (a full or
read-only disk, a busy RTC), or a block raised. The node doesn't record it, so
the server's next resend (over LoRa, or offered at the next IP poll) applies the whole
frame again; one that keeps failing expires after 24 h instead of showing as
rejected (`config_io.watch_not_saved`, `transmit_ip.apply_command_frame`).

### Dedup

The server keeps resending a command until the node acks it, over LoRa and by
offering it again in every IP reply. So the node applies a frame once:
`data/applied_commands.json` holds the last 64 applied frames as `(seq, hash of
the frame, time, result)` for 7 days (`tools/command_log.py`). A frame with the
same seq and hash is not applied again; it is acked again with the stored result.
A repeated `21 91` therefore does not restart the emergency timer. A frame with a
different hash under a reused seq counts as a new command.

### Acks

**LoRa.** One status reply per frame, JSON, sent raw. It leads with the ack, so
the ack survives trimming to the mDot's payload limit:

    {"ak":123}                      applied (10 bytes; fits even at DR0, 11 bytes)
    {"ak":123,"ar":2}               rejected (`ar` is left out when 0)
    {"ak":123,"dbg":1,"em":1,...}   the rest as room allows

Key order: `ak`, `ar`, `dbg`, `em`, `ipr`, `rd`, then the other status fields
(`tools/lora_debug_integration.py`). A status reply that answers no command (such
as the remote debug start) has no `ak`.

**IP.** The reply to `/ip/uplink` (when the uplink sets `want_command`) and
`GET /ip/downlink/{device_id}` return the pending commands, oldest first:

    {"commands": [{"id": 412, "frame": "9c219118"}, ...]}

The node applies each in order, then posts the results at once:

    POST /ip/ack  {"device_id": "...", "acks": [{"id": 412, "result": 0}, ...]}

### Pending acks

If `/ip/ack` fails (no route, non-2xx), the acks are kept in
`data/pending_acks.json` (last 64) and added to the next `/ip/uplink` body as
`"acks": [...]`. They stay there, and go again with each later uplink, until the
server answers 2xx. Acks are never sent to a server that is not trusted (see
[NODE_SECURITY.md](NODE_SECURITY.md)); commands from such a server are not
applied either.

## Wake schedule (15 95)

The dashboard sets the wake schedule with one command (7-byte value): a daily window, an interval and an awake time, in the site's local time. Wakes are start, start + interval, ... while a wake begins before end; start == end is all day (a last wake with no off time before the next day's first is dropped), end < start crosses midnight.

The node (`tools/schedule_control.py`, as `pi`, no root needed) writes `~/wittypi/schedule.wpi` as one day of ON/OFF states from BEGIN (the old file kept as `schedule.wpi.prev`), and arms the next wake with the shutdown path's code (`tools/recovery_boot.py`). If writing or arming fails, the old file is put back; the command is not acked, so the server's resend tries again (an invalid schedule is acked rejected). The Witty Pi daemon reads the new file at the next boot.

Start and end can follow the sun: an hour byte of `F0` means sunrise and `F1` sunset, with the minute byte a signed offset in minutes (-120..120), e.g. `F0 1E F1 F1` = sunrise+30 to sunset-15. The node computes sunrise and sunset itself (`tools/sun.py`, no network) from its learned home position, else its last GPS fix (08:00-16:15 until it has one), and rewrites the schedule once the window has moved 10 min or more; `sc` then also carries today's window (`SR+30-SS-15/60/10 0742-1751`). A sun-following start is rounded to the nearest point of the interval's clock grid (the hour for hourly wakes, :00/:30 for 30 or 90 min), so SR+30 at a 07:25 sunrise starts at 08:00, not 07:55; a sunrise start is never earlier than 20 minutes after sunrise (`MIN_AFTER_SUNRISE`), so with SR+30 the first wake falls 20-80 minutes after sunrise, about 30 on average (`on_grid`).

The Witty Pi counts seconds from BEGIN, so the node rewrites the file when the local UTC offset changes (DST): `ticktalk.service` runs `tools/schedule_control.py --refresh` before it starts. The active schedule is reported as `09 79` (the same 7 bytes) in sensor packets and IP uplinks, and as `sc` ("HHMM-HHMM/interval/awake") in the status reply.

## Pose levels and GPS on demand

Every capture compares the IMU's orientation with a reference adopted once the unit is mounted (`tools/pose_monitor.py`) and reports a pose level as `01 0E` (u8; IP u32) with the tilt from the reference as `01 0F` (0.1 deg, u16; IP u32), and in the status reply as `pl`:

| Level | Meaning | Trigger |
|---|---|---|
| 0 | ok | |
| 1 | re-check georeferencing | tilt >= 1 deg (heading >= 3 deg when the heading is trusted, below) for 3 captures in a row |
| 2 | knocked | tilt >= 10 deg or heading >= 25 deg for 2 captures in a row; a GPS fix that wake |
| 3 | removed or being handled | tilt >= 20 deg, the samples within one capture spread 3 deg or more, or GPS moved; at once, and a GPS fix that wake and the next two |
| 255 | no reference yet | adopted after 3 stable captures |

Levels stay until the reference is reset (`19 9A`, or `tools/pose_monitor.py --reset`). The heading is trusted when the BNO055 reports the magnetometer fully calibrated, or when saved magnetometer offsets were loaded and the fusion has run for 60 s: after a power-up the chip reports the magnetometer as 0 although the loaded offsets are right, and the heading a few seconds after start-up can be far off. A reference adopted without a trusted heading takes one from the next capture that has it. Readings whose gravity isn't about 9.81 m/s² are dropped as garbled. On 006's mount, consecutive readings differed by at most 0.25 deg pitch and 0.6 deg roll 95 % of the time, and about 1 % jumped 8-15 deg for one reading, hence the runs. With the camera 3 m up, 1 deg of pitch moves a point 20 m away by about 2 m and one 40 m away by about 9 m.

**Camera rotation from the photos (`tools/camera_move.py`).** The IMU drifts (006, 25 Oct - 12 Nov 2026: gravity reading 2.2-2.9 deg off while its photos showed at most 0.18 deg), so once a day, on the first lit capture from 11:00 local time (up to 3 tries), the node also matches the NIR-OFF photo against a reference photo and against the previous day's checked photo: SIFT features at a quarter size, FLANN matching, a three-angle rotation fit (about 1-1.5 s on a Pi 4). It reports the angle to the reference while at least 50 points match, otherwise the running total of the daily steps (a good reference match resets it), as `01 12`. The reference is the first photo checked after the pose reference is reset (`19 9A` or `--reset` clears both); state in `data/camera_move/`. The pose level still comes from the IMU alone.

USB (the modem and its GPS, the microphone) is off unless something needs it (`tools/usb_power.py`). A live GPS fix is tried once a day: at a wake when the last one is `gps_fix_interval_h` old (default 24 h) or there is none, unless a try in the last `gps_fix_interval_h` failed (both counted 15 minutes short, so the try stays on the first capture of the same wake each day). After 3 failed tries in a row it tries every third interval instead, until a fix resets the count. A knock or removal, or `19 99`, gets one at once whatever the last try. An emergency wake that will sleep after its capture (`tools/emergency_sleep.py`) skips the daily try and leaves it to the next normal wake, so the window doesn't hold the Pi up past the capture; a knock, a removal or `19 99` still gets a fix at once. The window runs on a thread during the captures for up to 8 minutes (with USB off between wakes each try is a cold start, which took 2–4.5 minutes indoors), ending at the fix, but not past the wake's awake time less 30 s, and the shutdown waits for it (`tools/gps_window.py`); otherwise the cached fix is used, marked as cached. The status reply's `ga` is the hours since the last live fix.
