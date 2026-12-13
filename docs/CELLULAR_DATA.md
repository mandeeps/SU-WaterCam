# Cellular Data Use

**Measured:** 2026-10-07 on unit 006 (T-Mobile LTE, Quectel EC25), by recording
`wwan0` and `tailscale0` with `tcpdump` during a real ticktalk wake with WiFi off.
`tailscale0` carries our own traffic before encryption; the rest of what crosses
`wwan0` is overhead. Two wakes of about 100 s each. Measured again on current
software on 2026-12-08 (bench unit 005, see
[below](#bench-capture-on-current-software-2026-12-08)).

Cellular is the last resort: LoRa first, then WiFi (see
[IP_TRANSMISSION.md](IP_TRANSMISSION.md#transport-order-lora-wifi-cellular)).

## Per wake

| | Run 1 | Run 2 |
|---|---|---|
| **Total on `wwan0`** | **474 KB** | **126 KB** |
| Our traffic (API requests, DNS) | 10 KB | 10 KB |
| Tailscale probing every relay (DERP) region over HTTPS | ~280 KB | 0 |
| Tailscale's home relay (no direct path to the API server on cellular, so uploads are relayed) | 64 KB | 42 KB |
| Tailscale coordination server (network map resync) | 33 KB | 44 KB |
| Tailscale direct-path probes to the API server's private addresses (Docker bridges, LAN), which can't answer over cellular | 80 KB | 28 KB |
| Tailscale direct-path probes to the server's public address | 14 KB | 8 KB |
| Tailscale log uploads | 0 | 0 |

- **Most of it comes in the first 15 s after the link comes up** (328 KB and
  72 KB). Whether Tailscale probes every relay region varies: run 2 followed a
  `tailscaled` restart and didn't.
- **While the link stays up,** Tailscale costs about 0.4–2 KB/s (1.5–7 MB an
  hour), mostly the private-address probes. A normal wake keeps cellular up for
  about a minute. A wake that brought cellular up takes it down again once the
  upload and the command poll are done, or on any failure, also in emergency
  mode (the unit stays on, but not the modem): before 2026-10 a successful
  upload left it up, which on a unit that stays awake meant hours of probes.
- **Turning off log uploads** (`--no-logs-no-support`) made no difference in
  October 2026: no log traffic was seen either way. By December it did: on a
  bench unit (Tailscale 1.106.4, 2026-12-08) log uploads took 22-25 KB of a
  ~145 KB cold cellular wake, and 0 with the flag. `tools/install_system.py`
  adds it to `FLAGS` in `/etc/default/tailscaled`, from the next boot. The
  catch: Tailscale support can't see the node's logs.

## What a cellular wake sends

- **Only when the link is the problem.** Cellular comes up when the server can't
  be reached over WiFi. If WiFi is connected and Tailscale shows the server's
  peer online, the server itself is down: cellular would only burn data, so the
  reading is queued for a later wake.
- **A capped backlog.** A cellular wake sends its reading and at most 5 queued
  readings or 200 KB of them (`CELLULAR_DRAIN_MAX_ENTRIES`,
  `CELLULAR_DRAIN_MAX_BYTES` in `tools/transmit_ip.py`); WiFi sends them all.
- **A backlog waits for WiFi while LoRa works.** On a wake where LoRa is
  healthy, queued IP readings go over WiFi when it is connected; cellular is
  used for them only when the oldest would age out (after `max_queue_age_days`)
  within the next 24 hours (`CELLULAR_WINDOW_S` in `tools/ip_backlog.py`), with
  the same cap of 5 readings or 200 KB per session, and the modem goes down
  again after. After a cellular attempt that sent nothing, the next one waits
  3 hours (`CELLULAR_RETRY_S`).
- **One bitmap in the queue.** Queued readings keep only the newest bitmap, the
  largest part of a reading, so a long outage doesn't send a stack of scenes.
  The bitmap goes base64 (a third smaller than hex).
- **Torn down after the upload.** The modem connection goes down as soon as the
  upload and the command poll are done.

## The private-address filter (2026-10-12)

Four real wakes on 006 over cellular only, alternating the filter off and on, after
the tailnet policy was tightened that day. Every upload succeeded.

| KB on `wwan0` per wake | Off | Off | On | On |
|---|---|---|---|---|
| **Total** | **105** | **317** | **307** | **94** |
| Tailscale relays (DERP) | 35 | 258 | 266 | 42 |
| Tailscale coordination server | 35 | 36 | 37 | 49 |
| Probes to the API server's private addresses | 28 | 19 | 0 | 0 |
| Direct-path probes to the server's public address | 7 | 4 | 4 | 3 |

- **The filter removes the private-address probes completely:** nftables counted
  15–18 KB dropped per wake, and nothing reached the modem.
- **The total is dominated by something else:** in one wake of each mode
  Tailscale probed every relay region (about 220 KB extra), as in run 1 above.
  Four wakes can't show whether the filter lowers the total; cutting the relay
  probing needs the `derpMap` change below.
- **No side effects seen:** uploads, DNS and the modem link were unaffected.

## A cellular-only unit in the field (2026-11-30 to 2026-12-05)

One unit uploads over cellular only, on an hourly daylight schedule with two
captures a wake. Its counter (`cellular_kib_total`, in KiB) showed:

- **3.2–7.1 MiB a day on v2026.11.6** (2026-12-01 to 12-04). There are two
  likely causes:
  - Each wake brought cellular up once per upload, and the second bring-up
    often failed and retried. v2026.11.7 keeps a session that worked up for
    the wake's next upload (#359, still being checked in the field).
  - Tailscale's relay (DERP) connections over cellular timed out ("deadline
    exceeded") 20–28 times a wake, to every region. The path MTU below may
    be the reason.
- **An hour held awake with cellular up** (a remote session) used about
  2.5 MiB. This was measured once, on two units on 2026-12-05. Keep remote
  sessions on cellular short.
- **After the fixes: 0.9–1.2 MiB a day** per cellular-only unit (two units,
  2026-12-07 to 12-08, on v2026.11.9 with `gsm.mtu` 1420), about 100–135 KiB
  a wake over 9 hourly wakes. The day with the v2026.11.9 update over cellular
  read 1.15 and 1.72 MiB (the install took about 170 KB both ways, its whole
  session about 470 KB in total). At the after-fixes rate a one-time 500 MB
  SIM lasts more than a year.

## Path MTU on 1NCE (2026-12-05)

The modem's interface (`wwan0`) comes up with MTU 1500, but the path through
1NCE (T-Mobile LTE) carries less. On 009, pings with "don't fragment" set got
through at 1460 and not at 1500, and no error comes back (but see below: TCP
can fail at a smaller size than pings):

```bash
ping -I wwan0 -M do -s 1432 -c 3 1.1.1.1   # 1432 + 28 header bytes = 1460: replies
ping -I wwan0 -M do -s 1472 -c 3 1.1.1.1   # 1472 + 28 = 1500: no reply
```

TCP connections that send full-size packets then stall and retry. This hits
TLS handshakes with large certificates (Tailscale's relay connections above)
and SSH's key exchange (it stalled unless a smaller key-exchange algorithm was
forced).

**Applied on the same unit on 2026-12-05:**

```bash
sudo nmcli connection modify Quectel gsm.mtu 1460   # kept across restarts
sudo ip link set wwan0 mtu 1460                     # the running link, if it is up
```

Undo with `gsm.mtu 0` (automatic). Its effect on daily data use is still being
measured.

**Pings overstate the limit (2026-12-06, #377).** On the bench unit (005), "don't
fragment" pings got through at 1460, to 1.1.1.1 and to the home DERP relay alike.
Real TCP over `wwan0` gave a smaller limit: a 30 KB HTTPS download and a TLS
handshake with the relay stalled at link MTU 1500, 1460 and 1440 (0 bytes in
15 s) and worked at 1430, 1420 and 1400. With the link at 1460 and WiFi down,
Tailscale's relay and control connections timed out for 4 minutes and the API
was unreachable. Why ICMP and TCP differ is not confirmed. The likely reason is
that the echo reply can be fragmented on its way in, while TCP is sent with
"don't fragment". So 005's TCP limit is 1430-1439. 009 and 010 run at 1460 and
deliver every wake, probably because Tailscale reaches the server directly over
WireGuard (packets of about 1360 bytes); their TCP limit is not measured. A lower
MTU than the path needs costs almost nothing, but one higher than the path
breaks connections. So:

- **The installer** (`tools/install_system.py`) sets the profile's `gsm.mtu` to
  1420 while it is still automatic (0), and lowers a value above 1460 to 1460
  unless it is run with `--keep-cellular-mtu`. A value from 1 to 1460 is left as
  it is. It changes only the stored profile; a link that is up keeps its MTU until
  the next bring-up. `--keep-cellular-mtu` is new in the release that brings the
  cap: an update to that release runs the installed (older) installer first, which
  doesn't know the option, so that update always applies the cap.
- **Field setup's cellular check** (`tools/cellular_mtu_check.py`, replacing the
  earlier TLS-handshake probe, which could pass a size the relay path couldn't
  carry: #421) measures what Tailscale's relay connection carries, the way a
  deployed unit runs. A background job (as root) turns Wi-Fi off, power-cycles the
  modem as a scheduled wake does, and brings Tailscale up over `wwan0`. For 1360,
  1380, 1400, 1420, 1430, 1440 and 1460 in turn it sets the link's MTU, restarts
  `tailscaled` so the relay connection opens again at that size (a TCP connection
  keeps the segment size it announced when it opened), checks with `ss` that it
  did (advmss is the MTU less 40 on IPv4, and less 12 more when the connection uses
  TCP timestamps) and
  that the path to the server is relayed, then sends and fetches 256 KiB through
  the API (`/ip/devices/{id}/mtu-check`). A size that fails gets one more try; a
  second failure ends the sweep. Then the operator's laptop confirms the largest
  size that passed through a relay with a printed command (with a one-time code):
  it sends 256 KiB to the unit over SSH, gets 256 KiB back, and reports the count
  to the unit in a last short SSH call. Only then is it saved to `gsm.mtu`. A direct path (no relay)
  doesn't test the size: the profile keeps its value if it is at most 1460, and is
  set to 1460 otherwise. Anything else (no size passed, no confirm, the check cut
  short) leaves the profile as it is and fails the step. A separate system timer
  brings Wi-Fi back and takes cellular down 18 minutes after the start, whatever
  happens to the job. One run uses about 4 MB. Background:
  documentation `CELLULAR_MTU.md`.
  The check doesn't start while a remote access session is on (its cleanup would
  take cellular down under the session). Known limit: don't request a session
  while the check runs (its 18 minutes). A cellular session (18 98, or 18 9A with
  no known Wi-Fi in range) requested then finds cellular up, so it doesn't bring
  it up itself, and the check's cleanup takes cellular down under it: a
  cellular-only unit is unreachable until that session ends. A Wi-Fi session
  (18 99 or 18 9A) with a known network in range rejoins Wi-Fi mid-check, which
  probably spoils the check instead. If it happened, end the session (End remote
  debug on the dashboard, `18 98 00`, or `tools/remote_debug.py stop` on site)
  or let it run out, then request a new one.
- **The readiness check** warns when a cellular unit's profile is still on
  automatic (#377) or set outside 1360-1460.

## Bench capture on current software (2026-12-08)

Bench unit 005 on v2026.11.9, set up as a cellular-only unit (WiFi off, LoRa
down, 2 captures, warm-up off, audio off), cold cellular wake each time,
`tcpdump -i any` (scripted: a cold cellular-only wake wrapped in a capture).
The capture's `wwan0` bytes matched the unit's cellular counter to the byte.
Three wakes, 144–146 KB each:

| Per wake, on `wwan0` | KB |
|---|---|
| Tailscale relay (DERP, home region), which carries our API traffic | 79–83 |
| Tailscale coordination server | 29–32 |
| Tailscale log uploads | 22–25 |
| Other (other relay regions, direct-path and STUN probes) | 5–14 |
| *Our API traffic, measured inside `tailscale0`* | *44–53* |

- **About 100 KB comes in the first 15 s** after the link comes up (Tailscale
  reconnecting), as in October.
- **The API echoed every upload back:** each `POST /ip/uplink` (about 10 KB,
  mostly the base64 flood bitmap) got a 13.5 KB reply holding the stored
  reading with the bitmap as hex, so each bitmap byte crossed the link about
  3.3 times. The node reads only `device_id`, the presence of `decoded` and
  `commands` from the reply. Fixed in the API (WaterCam-Team/API #323,
  deployed 2026-12-08): the reply carries `camera_flood_bitmap_bytes`
  instead of the bitmap; deployed units needed no change. The saving grows
  with the bitmap (13–30 KB a wake), so it matters most in a flood.
- **Tailscale log uploads now cost 22–25 KB a wake** (0 in October). With
  `--no-logs-no-support` they were 0 over three more wakes; `install_system.py`
  sets it (#410).
- **The link sits idle between the two uploads** for 26–32 s while the second
  capture runs, costing 15–22 KB a wake.
- Without the echo and the log uploads, a wake on this unit is expected at
  roughly 70–90 KB (an estimate, not yet measured with both in place).

### Cellular only for the wake's last upload (tried, not adopted)

To save the idle link between captures, a test flag (#411) queued the first
reading and brought cellular up once, for the last upload. A/B on 005, four
cold wakes alternating, similar bitmap sizes:

| | Today (link up from the first upload) | Last upload only |
|---|---|---|
| Cellular per wake | 99.0 / 90.2 KB | 98.4 / 74.7 KB |
| Modem on | 60 s | 27–30 s |
| Wake length | 157–158 s | 187–190 s |
| Energy per wake | 425–427 J | 440–444 J |

About 8 KB less data (within the wake-to-wake spread) for about 16 J (4%)
more energy and the first reading 1.5–2 min later: today the 25–29 s bring-up
overlaps the second capture, and moved to the end it lengthens the wake. A
second of wake costs about twice a second of modem
([POWER_ANALYSIS.md](POWER_ANALYSIS.md#the-lte-modem)). Not adopted; #411
closed.

## Options not yet tried (Tailscale stays, for remote access)

| Option | Saves (estimate) | Needs |
|---|---|---|
| Disable unneeded relay regions in the tailnet policy (`derpMap`, region set to `null`), keeping the home region and a few nearby | up to ~220 KB when the region probing happens | Tailnet admin. Applies to every device on the tailnet. |
| On the node, drop RFC1918 destinations on `wwan0` (nftables) so the private-address probes never reach the modem | 28–80 KB per wake, and most of the steady cost | **Measured 2026-10-12, now on by default** (guide 1.5.1, `config/nftables/watercam-cellular.nft`): 19–28 KB per wake down to 0, see below. Dropped at `wwan0`'s egress hook, because a drop in an output chain makes the send fail with `EPERM`, and `tailscaled` answers that by rebinding and re-running netcheck (`maybeRebindOnError`), which probes every relay region. |
| Tighten the ACL so `tag:watercam` only sees the API server and admin machines (006 sees 11 peers, mostly shared-in devices) | ~15–25 KB, plus fewer updates while up | Tailnet admin (the ACL is kept in the admin console, not in this repository). |
| Inbound UDP to the API server's Tailscale port through the campus firewall, so a direct path forms | ~10–25 KB | Campus IT |
| Turn off Tailscale log uploads (`--no-logs-no-support`) | 22–25 KB per wake | **Done:** `install_system.py` (#410); from each unit's next boot after the release. Cost: Tailscale support can't see node logs. |
| API reply without the echoed bitmap | 13–30 KB per wake | **Done:** WaterCam-Team/API #323, server side only. |
| Bring cellular up only for the wake's last upload | ~8 KB (noise) | **Tried, not adopted** (#411): costs ~4% more energy a wake, see above. |
| Drop the `/health` probes over cellular; one POST per wake | ~5 KB | **Done:** after bringing cellular up, the node waits on `tailscale status` (local, no traffic) instead of probing `/health` every 2 s, and the POST is the check. The WiFi-side check is unchanged. |

Together these were expected to bring a cellular wake to roughly 40–70 KB. That was
not reached: the 2026-10-12 measurements with the private-address filter on were
94–317 KB.

The baseline cost of Tailscale reconnecting its coordination and relay links,
about 30–40 KB per link change, remains while it runs.
