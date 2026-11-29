# Cellular Data Use

**Measured:** 2026-10-07 on unit 006 (T-Mobile LTE, Quectel EC25), by recording
`wwan0` and `tailscale0` with `tcpdump` during a real ticktalk wake with WiFi off.
`tailscale0` carries our own traffic before encryption; the rest of what crosses
`wwan0` is overhead. Two wakes of about 100 s each.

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
- **Turning off log uploads** (`--no-logs-no-support`) made no difference: no
  log traffic was seen either way.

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

## Options not yet tried (Tailscale stays, for remote access)

| Option | Saves (estimate) | Needs |
|---|---|---|
| Disable unneeded relay regions in the tailnet policy (`derpMap`, region set to `null`), keeping the home region and a few nearby | up to ~220 KB when the region probing happens | Tailnet admin. Applies to every device on the tailnet. |
| On the node, drop RFC1918 destinations on `wwan0` (nftables) so the private-address probes never reach the modem | 28–80 KB per wake, and most of the steady cost | **Measured 2026-10-12, now on by default** (guide 1.5.1, `config/nftables/watercam-cellular.nft`): 19–28 KB per wake down to 0, see below. Dropped at `wwan0`'s egress hook, because a drop in an output chain makes the send fail with `EPERM`, and `tailscaled` answers that by rebinding and re-running netcheck (`maybeRebindOnError`), which probes every relay region. |
| Tighten the ACL so `tag:watercam` only sees the API server and admin machines (006 sees 11 peers, mostly shared-in devices) | ~15–25 KB, plus fewer updates while up | Tailnet admin (the ACL is kept in the admin console, not in this repository). |
| Inbound UDP to the API server's Tailscale port through the campus firewall, so a direct path forms | ~10–25 KB | Campus IT |
| Drop the `/health` probes over cellular; one POST per wake | ~5 KB | **Done:** after bringing cellular up, the node waits on `tailscale status` (local, no traffic) instead of probing `/health` every 2 s, and the POST is the check. The WiFi-side check is unchanged. |

Together these were expected to bring a cellular wake to roughly 40–70 KB. That was
not reached: the 2026-10-12 measurements with the private-address filter on were
94–317 KB.

The baseline cost of Tailscale reconnecting its coordination and relay links,
about 30–40 KB per link change, remains while it runs.
