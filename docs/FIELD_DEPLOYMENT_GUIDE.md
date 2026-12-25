# Field Deployment Guide: Configuring and Installing an Assembled HazMapper Unit

**Audience:** Written assuming you have an assembled unit and flashed the SD card image (published as release assets of the team's private `sd-images` repository, as described in `README.md`) but need to set up remote access, the WittyPi schdedule, and the auto-start functionality. 

**Scope:** This guide starts where the hardware build guide (`README.md`) ends, it assumes you have a fully assembled unit (all components installed, case prepared; the lid and cable entries are sealed at the site, 2.5).

If any hardware step (soldering, wiring, case prep) hasn't been done yet, stop and follow `README.md` first.

**Installing a prepared unit at its site without a technical background?** Use
[FIELD_INSTALL_STEP_BY_STEP.md](FIELD_INSTALL_STEP_BY_STEP.md): the same field
procedure (Phase 2) in plain language, with what the team must do first and a
unit sheet to print.

---

## Overview:

1. **Bench configuration** — do this before you leave, while the unit still has network access and you can fix issues.
2. **Field installation** — physical attachment, and on-site verification that everything survived the trip and is working from its final position.

---

## Phase 1: Bench Configuration Checklist

### 1.1 Connect to the unit

(Unplug the serial adapter once you can log in over SSH or Tailscale: see 2.2.1.) Use a USB UART serial adapter (https://www.adafruit.com/product/954) to connect to the Raspberry Pi after you've inserted the flashed SD card into the Raspberry Pi. The white wire connects to pin 8, green to pin 10, and you can connect the black wire to any free ground pin on the Raspberry Pi, like pin 14.

****Make sure the red wire is NOT connected to the Pi****

You will need software on your computer to connect to the Raspberry Pi over the serial link. On a Linux system I would recommend tio. On Windows: (https://learn.adafruit.com/windows-tools-for-the-electrical-engineer/serial-terminal)

Once you've connected the serial adapter, started your connection software with it set to the correct port for the serial adapter, and turned the Raspberry Pi on by tapping the button on the WittyPi you should see some text eventually. It will take time for the system to complete its first boot, and it should reboot automatically after it expands the filesystem to the size of the SD card. If you do not see text in your software, try hitting Enter to see if you get a response. If nothing appears double check how the serial adapter is connected.

If you get the expected login prompt you can log into the system with the standard username pi and password. You will not see the password as you type it, just type it out and hit Enter. If you are at SU campus the system should automatically connect to AirOrangeX and display its IP address (v4 and v6), at which point you can switch to using SSH to connect to the Raspberry Pi, or continue using the serial adapter.

If you want to connect to a different WiFi network you can use 'sudo nmtui' to set up the connection. (https://www.howtogeek.com/devops/how-to-manage-linux-wi-fi-networks-with-nmtui/)

If you need to edit a text file you can use `nano filename.txt`

You can check that the camera is in focus by capturing a photo with `rpicam-still --immediate -n --output test.jpg` and viewing the photo by copying it to your system once SSH is setup or by shutting down the Raspberry Pi and copying the file from the SD card. Always pass `--immediate` to `rpicam-still`: without it, its auto exposure settles in a preview first and on some units the photo comes out washed out (overexposed several times over; #357). The live stream in `tools/video.py` or `tools/video.sh` is easier for focusing (README, "Remote Video Streaming").

### 1.2 Set a unique hostname

```bash
sudo hostnamectl set-hostname <site-name>
```

Use a name that either identifies the deployment location or the unit number.

After changing it, confirm `/etc/hosts` was updated — the `127.0.0.1` line must match the new hostname, not the base SD image's original name:

```bash
cat /etc/hosts
```

If it does not match, use `sudoedit /etc/hosts` to change it. Log out and back in to check the changes applied.

Every unit flashed from the same SD image starts with the same machine ID and
network keys. Give this unit its own, then shut it down and start it again
with the Witty Pi button:

```bash
sudo rm /etc/machine-id && sudo systemd-machine-id-setup
sudo rm -f /var/lib/NetworkManager/secret_key /var/lib/dhcpcd/duid
sudo shutdown -h now
```

Never reboot a unit (`reboot`, `systemctl reboot`, `shutdown -r`): the Witty Pi
cuts power when the Pi goes down, and nothing turns it on again, so the unit
stays off until someone presses the button. Once `tools/install_system.py --apply`
has run (1.3.1), interactive shells for pi and root refuse those commands
(`/etc/profile.d/hazmapper-no-reboot.sh`, sourced from `/etc/bash.bashrc`), and
`reboot.target`, `kexec.target` and `soft-reboot.target` are masked, so systemd
refuses a reboot however it is asked for (a script or a package's hook too).
Halting is not affected. Anything that says "reboot to finish" (a kernel or
firmware update) needs a halt and the button instead.
To restart a unit you can't reach by hand, run
`/home/pi/SU-WaterCam/venv/bin/python /home/pi/SU-WaterCam/tools/safe_restart.py`:
it arms the Witty Pi startup alarm 4 minutes ahead, reads it back, then halts
(less than 2 minutes ahead, the shutdown hook `ensure_next_wake.py` would
replace it with the next schedule slot).

systemd, journald and NetworkManager all treat the machine ID as unique, and
the NetworkManager key sets the unit's IPv6 address, so two clones on the same
network would otherwise share it. Check with `cat /etc/machine-id` that it no
longer matches another unit's.

When making a new SD image, empty the machine ID and delete those two files
before capturing it, so each unit generates its own on first boot:

```bash
sudo truncate -s 0 /etc/machine-id
sudo rm -f /var/lib/NetworkManager/secret_key /var/lib/dhcpcd/duid
```

### 1.2.1 Give the unit its own `pi` password

The serial console stays enabled for field repairs, so `pi`'s password is a root
login for anyone holding the unit. Set one that is unique to this unit, at least 16
random characters, and store it in the team's password manager as
`ufo-01-01-NNN serial`:

```bash
passwd
```

Never reuse another unit's password or the image default. See
[NODE_SECURITY.md](NODE_SECURITY.md), which also has what to do when a unit is lost.

Loose header cables on the console pins with nothing at the other end let noise
onto the Pi's RX line, and the login prompt (`agetty`) restarts on every "input
overrun" (006 logged 11,556 in 41 hours). Tie off the free ends (RX to GND, or a
cap), and install the drop-in that rate-limits those messages so they can't flood
the journal (the prompt still comes back at once):

```bash
sudo install -D -m 644 config/serial-getty-noise.conf \
  /etc/systemd/system/serial-getty@ttyAMA0.service.d/watercam-noise.conf
sudo systemctl daemon-reload
```

### 1.3 Confirm remote access (Tailscale)

First switch DNS to systemd-resolved (run from `/home/pi/SU-WaterCam`):

```bash
sudo apt install systemd-resolved
sudo install -m 644 config/networkmanager/90-dns-systemd-resolved.conf /etc/NetworkManager/conf.d/
sudo install -D -m 644 config/systemd-resolved/90-watercam.conf /etc/systemd/resolved.conf.d/90-watercam.conf
sudo systemctl restart systemd-resolved
sudo systemctl reload NetworkManager
readlink /etc/resolv.conf      # prints: ../run/systemd/resolve/stub-resolv.conf
sudo ss -lnup | grep -cE ':(5355|5353) '   # prints: 0 (no LLMNR or mDNS responder)
```

`90-watercam.conf` turns off LLMNR and multicast DNS, which resolved enables by
default: they answer name queries from anyone on the same WiFi or cellular network.

Without it, NetworkManager and Tailscale both write `/etc/resolv.conf`. Each time a
connection comes up or goes down, including the `Quectel` connection the software
starts on demand (1.5.1), NetworkManager's rewrite drops Tailscale's DNS server. The
server's tailnet name then stops resolving for seconds to minutes. The IP uplink takes
that to mean WiFi can't reach the server and brings cellular up, on every wake. With
resolved, NetworkManager hands it each connection's DNS servers, and Tailscale adds
its own for tailnet names only.

Do this before installing Tailscale; tailscaled picks its DNS mode when it starts. On
a unit where Tailscale is already up, restart it afterwards. That drops an SSH session
over Tailscale, so do it over serial or local SSH, or detach it and reconnect after a
few seconds:

```bash
sudo systemd-run systemctl restart tailscaled
```

Run the command provided by Tailscale to install

If there is an issue with the script check (https://console.tailscale.com/admin/machines/new-linux)

```bash
tailscale up --ssh
```

This will allow logging into the system using SSH now and when the unit is in the field connected via cellular modem.

Log in interactively as above (it prints a URL to open). If you use an auth key
instead, never put it on the command line, where it stays in `~/.bash_history` on
the SD card: write it to a file, pass `--auth-key=file:/path/to/key`, then delete
the file. Use a one-off, pre-tagged key (`tag:watercam`) that expires soon, so a
copy that survives somewhere can't add another machine to the tailnet.

Check that tailnet names resolve through resolved. `tailscale0` should list
`100.100.100.100`, and the server should answer by name (prints `200`):

```bash
resolvectl dns
curl -s -o /dev/null -w '%{http_code}\n' "$(python3 -c 'import json; print(json.load(open("runtime_config.json"))["ip_upload"]["server_url"])')/health"
```

The second check needs `runtime_config.json`, so it can wait until 1.5.

### 1.3.1 Put the unit on the current release

Units run releases, not `main` ([RELEASES.md](RELEASES.md)). Check what it runs:

```bash
cd /home/pi/SU-WaterCam && python -m tools.node_version
```

Install the release signers once, outside the checkout, so the node only accepts
signed releases ([RELEASES.md](RELEASES.md#release-signing)):

```bash
sudo install -D -m 644 config/release_signers /etc/watercam/release_signers
git config --global gpg.format ssh
git config --global gpg.ssh.allowedSignersFile /etc/watercam/release_signers
```

If it isn't on the current release, or `.git` is larger than a few MB (`du -sh .git`),
follow [RELEASES.md](RELEASES.md#updating-a-node): update, or convert the full clone to
a shallow one first. Check each release with `git verify-tag` before checking it out.

After updating, install the release's system files: the units, `doas.conf`, the
firewall and the other files that sections 1.3.3 to 1.9 copy by hand. One command
does them all, and only changes what differs:

```bash
tools/install_system.py                 # dry run first: what would change
sudo tools/install_system.py --apply    # then, if the firewall changed, --confirm-firewall
```

It leaves `ticktalk`, `wittypi-recovery`, `runtime_config.json`, the schedule, `config.txt`
and `cmdline.txt` alone. The sections below explain each file and remain the reference.
The script reports missing apt packages but doesn't install them. [RELEASES.md](RELEASES.md#updating-a-node)
has the options.

### 1.3.2 Remove packages a node doesn't need

Fewer packages means less to patch and less for an intruder to use. These have nothing
depending on them on a node, and the software doesn't use them (checked on 005 and 006,
2026-10-12):

```bash
P=""; for p in neovim wget lrzsz minicom gcc-12 g++-12 cpp-12 python3.11-minimal libpython3.11-minimal; do
  dpkg -s "$p" >/dev/null 2>&1 && P="$P $p"; done
[ -n "$P" ] && sudo apt purge --autoremove $P
RC=$(dpkg -l | awk '/^rc/{print $2}'); [ -n "$RC" ] && sudo apt purge $RC   # config left by removed packages
rm -rf /home/pi/SU-WaterCam/venv/lib/python3.11      # pre-trixie venv copy, never loaded
```

Only installed packages are passed to `apt`: on a fresh trixie unit some of these
(the bookworm leftovers) don't exist at all, and `apt` would stop on them. On units
upgraded from bookworm the venv's `lib/python3.11` is about 300 MB: Python 3.13 reads
only `lib/python3.13`.

Units set up before 2026-10-12 have apt's `python3-opencv`, which pulls in about 450 MB
the nodes never use (VTK, LLVM 17, AMD's GPU runtime, OpenMPI). Swap it for pip's headless
build, which gives the same results (`requirements.txt`), and restart the segmentation
daemon so it loads the new one:

```bash
/home/pi/SU-WaterCam/venv/bin/pip install opencv-python-headless==4.14.0.94
/home/pi/SU-WaterCam/venv/bin/python -c "import cv2; print(cv2.__version__, cv2.__file__)"   # 4.14.0, in venv/
sudo apt purge --autoremove python3-opencv
sudo systemctl restart segformer_daemon
```

If `uname -r` doesn't end in `-rt`, the real-time kernel isn't used and can go too:
`sudo apt purge linux-image-rpi-v8-rt 'linux-image-*-rpi-v8-rt'`. Check
`/boot/firmware/kernel8.img` is still there afterwards.

Turn off apt's background jobs, which download package lists over whatever link is up,
cellular included (`docs/1NCE_SIM_EXHAUSTION.md`), and remove `man-db`: a deployed node
doesn't need man pages, and its timer rebuilds their index. The `dpkg` rule keeps later
installs from adding man pages and docs (copyright notices stay):

```bash
sudo systemctl mask apt-daily.timer apt-daily-upgrade.timer man-db.timer
sudo apt purge --autoremove man-db
printf '%s\n' 'path-exclude /usr/share/man/*' 'path-exclude /usr/share/doc/*' \
  'path-include /usr/share/doc/*/copyright' | sudo tee /etc/dpkg/dpkg.cfg.d/01-nodoc
sudo rm -rf /usr/share/man/* && sudo find /usr/share/doc -type f ! -name copyright -delete
```

Updates are then done by hand (`docs/RELEASES.md`).

**Keep these**, which look removable but aren't:

| Package | Why it stays |
|---|---|
| `python3.13` | The venv runs on it (trixie's Python). |
| `curl` | The Witty Pi's `utilities.sh` sets the clock from network time with it. `libcurl` stays anyway for OpenCV and GDAL. |
| `git`, `perl` | `tools/node_version.py` and updates use git, which needs perl. |
| `gcc-14`, `build-essential`, `python3-dev` | `requirements.txt` builds `RPi.GPIO` from source; without them the venv can't be rebuilt on the unit. |
| `nano` (or `vim-tiny`) | An editor for repairs over the serial console. |
| `tio` | Typing AT commands to the mDot (`tio /dev/ttyAMA5`) or the modem by hand. It replaces `minicom`, which the README also mentions but nobody has used on 005 or 006. |

Afterwards, run the health check (1.10) and a test cycle (1.11) as usual.

### 1.3.3 Boot settings, base packages and other system files

Our images come with these; check them on a unit set up another way, and after
an OS upgrade. Reboot after changing `config.txt` or `cmdline.txt`.

**`/boot/firmware/config.txt`:** the settings in `config/config.txt` must be
present:
- `dtoverlay=uart5` and `enable_uart=1`: the mDot is on the Pi 4's alternative
  UART, `/dev/ttyAMA5` (GPIO 12/13, header pins 32/33), not the primary one, whose TX line the Witty
  Pi watches to tell that the Pi has halted;
- `gpio=5=op,dh` (**mDot units only**): drives GPIO5 (header pin 29) high from the
  firmware, so the mDot's PA_6 input reads "Pi is on" for remote start. Without
  it the line depends on the Pi's boot pull-up, which is too weak for the mDot's
  2.1 V minimum input-high level. Never set it on a handheld unit whose capture
  button is on pin 29. Check it after a reboot with `pinctrl get 5`: it must
  show `op` and `| hi` (e.g. `5: op -- pu | hi`; trixie shows the drive as `--`). A Witty Pi L3V7 (firmware ID 0x37) has a daemon that
  reconfigures GPIO5, so don't use that model on an mDot unit;
- `dtparam=i2c_arm=on`, `dtparam=i2c_arm_baudrate=400000`: Witty Pi, IMU, AHT20;
- `dtparam=spi=on`: the Lepton thermal camera;
- `camera_auto_detect=0` with `dtoverlay=ov5647`: the RGB camera;
- `dtoverlay=disable-bt` (Bluetooth off), audio, HDMI and LEDs off, to save power;
- **stock clocks:** no `arm_freq`, `over_voltage` or `initial_turbo` lines
  (an overclock or boot turbo raises the boot inrush that dips the supply;
  [POWER_ANALYSIS.md](POWER_ANALYSIS.md)). `arm_boost=1` is the Pi 4's stock
  1.8 GHz and stays.

`config/config.txt` also has a `spidev.bufsiz` line, which does nothing there:
it belongs in `cmdline.txt`.

**`/boot/firmware/cmdline.txt`:** don't copy `config/cmdline.txt` over it (its
`root=` is generic and it loads the USB-gadget modules). Make sure the one line
contains `spidev.bufsiz=131072` (Lepton frames) and
`cfg80211.ieee80211_regdom=US` (WiFi channels), keeping the image's own
`root=PARTUUID=…`.

**Packages** the software needs:

```bash
sudo apt install i2c-tools gpsd opendoas nftables uhubctl tio
```

(`i2c-tools` for the Witty Pi and the recovery/next-wake services, `gpsd` for
GNSS, `opendoas` for the shutdown/USB/clock rules in 1.9, `nftables` for the
cellular filter in 1.5.1, `uhubctl` for USB power in 1.9, `tio` for the mDot.)
`lrzsz` isn't needed: `tools/mdot_serial_flash.py` in the mDot-AT-firmware repository
(private, team access) has its own YMODEM sender.

**Cellular modem GNSS** (units with the Quectel EC25):

```bash
sudo install -m 755 config/quectel-gnss-enable /usr/local/bin/
sudo install -m 644 config/77-mm-quectel-ignore-gps.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger
```

The helper turns the GNSS engine on (`AT+QGPS=1`) for `quectel-gnss.service`
(1.9); the udev rule keeps ModemManager off the modem's GNSS ports so gpsd can
use them. XTRA assistance data, which can speed up a cold GNSS fix, doesn't load
correctly on the current modem firmware (README, "XTRA assisted GPS data").

**Witty Pi software** comes from the UUGear installer on our images, in
`/home/pi/wittypi`. Settings:
- **Default ON:** on (register 17 = 1) with a **10 s delay** (register 47), so
  the Pi isn't switched on into a supply that is still settling when power
  returns.
- **Low-voltage cut-off and recovery voltage: not used** (register 41 "ignore
  power mode" = 0; registers 19 and 22 are left as they are, since their value
  doesn't matter then, and `tools/wittypi_settings.py` doesn't check them). Our units are fed 5 V into the
  Witty Pi's USB-C input (power mode 0, register 7), and in that mode the
  firmware ignores both thresholds: it never blocks an alarm on voltage and
  never shuts down or wakes on it (`canTriggerAlarm()`, the low-voltage and
  recovery checks in the firmware only act in mode 1, the 6-30 V input, or
  with register 41 set). The V50's output is regulated 5 V until the pack is
  empty and then cuts off, so a threshold would give no warning anyway; an
  empty pack is handled by Default ON plus recovery boot (1.9) and the mDot
  watchdog. Don't set register 41: a threshold would then also act on the
  brief dips at power-on and during uploads, and could cut a cycle short.
- **Power-cut delay:** 7 s (register 21 = 70).

Check them with `venv/bin/python tools/wittypi_settings.py` (read-only; the
readiness report runs the same check) and set any that differ with `--apply`.
field_setup's `finish` step applies them at the site too. The full register
dump is in [WITTYPI_SCHEDULING.md](WITTYPI_SCHEDULING.md) section 7.

**Expected from the image, leave enabled:**
- `fake-hwclock`: keeps the clock moving forward across boots. Each boot starts
  at the time saved at the last shutdown, and `rtc-early-clock` only moves the
  clock forward from there. Without it, a boot whose RTC read fails starts at
  systemd-timesyncd's stale clock file (it isn't running, so the file is as old
  as the image) or systemd's build date, so capture times are wrong and
  Tailscale's TLS fails until network or GPS time.
- `ModemManager`: NetworkManager's `Quectel` cellular profile goes through it.
  Disabled, the unit has no cellular link. The udev rule above keeps
  ModemManager off the modem's GNSS ports.
- `zramswap`.

Mask the file indexer like the other timers in 1.3.2: `sudo systemctl mask locate.timer`.

**Firewall:** the node's input firewall and the cellular filter, both in 1.5.1,
next to Tailscale's own rules. No `ufw` and no stock `nftables.service`.

**Tailscale:** the tailnet ACL lives in the Tailscale admin console, not on the
node and not in this public repository (it names who can reach the units). It
limits the relays (DERP) to nyc, ord and iad, which cuts cellular data. Ask the
tailnet admin for changes.

### 1.4 Sync the clock

This should have been done automatically, but check the system time is correct.

```bash
sudo /home/pi/wittypi/syncTime.sh
```

How the unit keeps time (NTP is off; `timedatectl` reports "not synchronized", which is expected):

1. **At boot,** the Witty Pi daemon copies its RTC into the system clock, or
   the other way round if the RTC's time looks bad.
2. **Soon after the LoRa join,** `lora_daemon` sets the clock from LoRa network
   time (about 10 ms) when the LoRa link is healthy, at most once a day.
3. **About 30 s after boot,** `beforeScript.sh` runs `syncTime.sh`. Unless LoRa
   time already set the clock, it takes network time (`network_time.py`) from
   the API server's reply, or, if the API server is down, from public https
   servers. It never uses plain http, which a captive portal can answer, and
   refuses an answer more than a day off a clock that looks valid. That needs
   internet at boot: WiFi, or cellular if the modem autoconnects. A unit whose
   modem is kept off until needed has no internet at boot without WiFi.
4. **Without internet,** `syncTime.sh` takes the time from GPS instead (gpsd,
   through `gps_time.py`) if the modem has power, waiting up to 90 s for a fix.
   The GPS is the modem's, and works with its data connection down. Later in
   the wake, the server's reply to an upload or the daily GPS fix can still set
   it. `docs/TIME_SYNC.md` has the whole order.
5. **The RTC holds local time.** After a daylight-saving change, the first boot
   runs an hour off until one of these corrects it. A unit with none of them
   isn't corrected for the change or for drift, so check its clock at each
   visit.

**Set the time zone** (the RTC, its alarms and the schedule are local time), with
the unit held awake. It records the wanted zone in `/etc/watercam/timezone` and,
if the system zone differs, changes it, rewrites the RTC and re-arms the alarms
(`docs/TIME_SYNC.md`, "Time zone"):

```bash
cd ~/SU-WaterCam
venv/bin/python -c "from tools.lora_runtime_integration import set_parameter; set_parameter('hold_awake', True)"
venv/bin/python tools/field_setup.py --step timezone      # default America/New_York
venv/bin/python tools/timezone_setting.py                 # e.g. "America/New_York (UTC-05:00), as wanted"
```

Keep the hold for the rest of the bench configuration (the last item of 1.14 sets
it for deployment), or set it back to `False` if the unit goes back on its
schedule now.

Install this repo's time sync into the Witty Pi folder (the stock `syncTime.sh`
has no GPS fallback and takes any plain-http answer):

```bash
cp /home/pi/SU-WaterCam/config/wittypi/syncTime.sh /home/pi/SU-WaterCam/config/wittypi/network_time.py /home/pi/SU-WaterCam/config/wittypi/gps_time.py /home/pi/wittypi/
```

### 1.5 Configure `runtime_config.json`

This is the unit's operating settings. The file `/home/pi/SU-WaterCam/runtime_config.json` should be edited to have the name of the specific unit and other settings.

```bash
nano /home/pi/SU-WaterCam/runtime_config.json
```

The required change is to set a unique name. The system hostname or something derived from it would make sense.

```json
"ip_upload": {
  "device_id": "watercam-007",
  ...
}
```

The other top-level fields control monitoring behavior. The full list of
settings, with defaults and where each lives, is in
[CONFIGURATION.md](CONFIGURATION.md). The main ones, from
`tools/lora_runtime_integration.py`'s parameter definitions:

| Field                              | Units   | Range   | Meaning                                                                                           |
| ---------------------------------- | ------- | ------- | ------------------------------------------------------------------------------------------------- |
| `area_threshold`                   | points  | 0–100   | Percentage points of water above the unit's baseline that count as a flood, and the rise between captures that counts as growing (default 10) |
| `camera_flood_detection_enabled`   | bool    |         | Node-side flood flags (07 17 detected, 07 27 growing); default `false`. Needs the baseline (section 2.4.1). The water % (07 37) is sent either way |
| `bitmap_refresh_hours`             | hours   | 0–168   | LoRa sends the mask bitmap (08 18) only when the water % moved by `max(1, area_threshold)` points since the last bitmap sent, a flood flag is set or changed, emergency mode is on, or the last one is this old (default 24); 0 sends it every capture. IP uploads send it every capture (`tools/bitmap_policy.py`) |
| `bitmap_method2_enabled`           | bool    |         | LoRa bitmap method 2 (lossless context model, up to 640 px, about twice the pixels in the same bytes); default `true`. `false` goes back to methods 0/1 up to 160 px. Needs an API that decodes it (docs/BITMAP_DECODING_SPEC.md) |
| `stage_threshold`                  | cm      | 0–65535 | Reserved: kept and reported, but unused on the node (the server applies its own stream gauge thresholds) |
| `monitoring_frequency`             | minutes | 1–10080 | How often the unit checks/reports under normal conditions                                         |
| `emergency_frequency`              | minutes | 1–240   | Time between captures (and uploads) in emergency mode and while a remote access session holds the unit awake after its wake's captures (default 10); applied to the running program from the next capture. In emergency mode the unit is off between captures from 3 minutes up (`emergency_sleep`) |
| `photo_interval`                   | seconds | 30–1440 | Time between captures during a normal wake (default 60; three captures, then shutdown); applied to the running program |
| `neighborhood_emergency_frequency` | minutes | 1–1440  | Reporting frequency once a *neighboring* unit signals emergency                                   |
| `ip_fallback_after_hours`          | hours   | 0–168   | One IP upload, even with `ip_upload.enabled` false, when no bitmap was delivered for this long and LoRa holds bitmaps back (default 12; 0 = off). About 90 KB per cellular wake (`tools/ip_fallback.py`) |
| `ip_fallback_min_interval_hours`   | hours   | 0–168   | At most one such fallback upload this often, whether or not it got through (default 6) |

Also confirm before deploying:

- `emergency_mode: false` and `debug_mode: false` — both should be off for a normal deployment (`debug_mode` also turns on the LoRa handler's `DEBUG:` lines and the per-poll GPS lines, see 1.9.1)
- `ip_upload.enabled` — `true` if this site will use cellular/IP upload in addition to (or instead of) LoRa; if so, fill in `server_url` for the UFONet API server this unit reports to (already set for our tailnet), and give it this unit's own token: on the dashboard, Management → select the unit → IP access token → Generate (the token is shown once), then run `venv/bin/python tools/set_ip_token.py` on the unit and paste it at the hidden prompt (docs/IP_TRANSMISSION.md, "Installing the IP token"). Once the server enforces tokens (`IP_AUTH=enforce`), a unit without one can't send over IP.
- **LoRa sensor packet:** each capture sends the capture time plus only the fields
  that changed enough since they were last sent (`data/lora_last_sent.json`). Fields
  in the `lora_thresholds` section of `runtime_config.json` use a step in their own
  unit (temperature 0.5 °C, humidity 3 points, water % 5 points, battery 2 points,
  tilt from the reference 10 tenths of a degree); any other field uses 5%, relative.
  `clock_unverified` is not tracked: it is sent only when it is 1 (a capture taken
  before the clock was verified) and left out otherwise. Orientation (the IMU's heading, roll, pitch) uses an absolute threshold instead,
  `lora_imu_threshold_deg` (default 2°), allowing for the heading wrapping at 360°.
  Every `lora_full_send_hours` (default 24) all fields go out, since LoRa uplinks are
  unconfirmed and a lost packet would otherwise leave an old value on the server.
  `always_transmit_sensors: true` sends every field every capture.
- **Registration orientation check:** co-registration reuses the cached optical-to-thermal
  transform (`images/registration_transform.json`) on every capture and never re-solves it on
  its own. After each co-registration the node compares the IMU pose with the one recorded for
  that transform and writes `registration_check.json` into the capture folder. `status: shifted`
  means the unit tilted by `coreg_tilt_threshold_deg` (default 5°, from the gravity vector) or
  turned by `coreg_rotation_threshold_deg` (default 15°, heading included). Turns only count when
  the magnetometer is calibrated, since an uncalibrated BNO055 reads heading 0. A flag is a
  prompt to check the alignment, not an error: the cached transform is still used. If the
  alignment is off, re-seed (`tools/seed_registration_cache.py`); if it is fine, run
  `python -m tools.registration_orientation --reset` from `~/SU-WaterCam`. A cache with no
  recorded pose (new, re-seeded, or from before this check) takes the next reading as its
  reference, so install and seed with the unit in its final position.
  The status also goes to the server as `registration_status` (field code `01 08`, LoRa and IP)
  whenever it changes, and the dashboard shows **Check alignment** on the unit's card while it
  is `shifted`.
- **Pose reference for georeferencing:** separately, `tools/pose_monitor.py` watches for the unit
  being knocked, removed or tilted enough to spoil georeferencing (1° of tilt; see
  `docs/SYSTEM_REFERENCE.md`, "Pose levels"). Once the unit is mounted in its final position and
  georeferenced, run `venv/bin/python tools/pose_monitor.py --reset`: the next three stable captures
  become the reference. After re-georeferencing a unit that was knocked, reset it again (or send
  "Accept current orientation" from the dashboard).
- **Transport order** (on by default): LoRa first, then WiFi, then cellular only if
  neither works. The modem is only kept off until needed once it is set up as in
  1.5.1 below.
- **IP fallback** (on by default, `ip_fallback_after_hours` 12): when no bitmap was
  delivered for 12 h because LoRa holds them back (DR0's 11 B fits none), one capture
  goes over IP even with `ip_upload.enabled` false, at most every 6 h; the server can
  also ask for uploads with `17 97 NN` (dashboard **Request IP upload**). It needs
  `ip_upload.server_url`, `device_id` and `api_key` set. About 90 KB per cellular
  wake ([IP_TRANSMISSION.md](IP_TRANSMISSION.md#ip-fallback-when-lora-cant-carry-bitmaps)).

### 1.5.1 Keep the cellular modem off unless LoRa and WiFi fail

The SIM's data is limited (500 MB for its lifetime), and a wake that uses cellular
costs 126–474 KB, almost all of it Tailscale overhead
([CELLULAR_DATA.md](CELLULAR_DATA.md)). So the modem's data connection should stay
down and only come up when the reading can't be sent any other way. The software
already does this ([IP_TRANSMISSION.md](IP_TRANSMISSION.md#transport-order-lora-wifi-cellular)),
but **only for a connection whose autoconnect is off**. Out of the box, `Quectel`
autoconnects and cellular is up on every wake.

Enable it on the unit (run from `/home/pi/SU-WaterCam`):

```bash
sudo nmcli connection modify Quectel connection.autoconnect no
sudo install -m 644 config/polkit/50-watercam-networkmanager.rules /etc/polkit-1/rules.d/
nmcli connection down Quectel      # takes effect now rather than at the next boot
```

The polkit rule lets `pi` (which runs ticktalk with no login session) bring the
connection up and down, and switch the WiFi radio off while LoRa works (1.9.1).
Changing the connection's settings still needs `sudo`. Check it with
`nmcli general permissions`: `network-control` and `enable-disable-wifi` both `yes`.

Keep the modem's interface named `wwan0`. Since Trixie, udev renames it to a name
like `wwp1s0u1u4i4`, and the cellular filter, the data counter and the checks below
all expect `wwan0`. Without this file they never see the modem, and cellular traffic
goes out unfiltered:

```bash
sudo install -D -m 644 config/systemd-network/10-wwan.link /etc/systemd/network/10-wwan.link
sudo udevadm control --reload      # applies the next time USB power brings the modem up
```

After the next cellular session, `journalctl -k -b | grep "renamed from wwan0"` prints
nothing. A line there means the file didn't match and the interface was renamed.

Keep Tailscale's probes to private addresses off the modem. Tailscale tries every
address the API server advertises, including LAN and Docker ones that can never
answer over cellular, and each try costs data ([CELLULAR_DATA.md](CELLULAR_DATA.md)):

```bash
sudo install -D -m 644 config/nftables/watercam-cellular.nft /etc/nftables.d/watercam-cellular.nft
sudo install -m 644 config/watercam-cellular-filter.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now watercam-cellular-filter.service   # starts whenever wwan0 exists
sudo nft list table netdev watercam_cellular                     # shows the two drop rules
```

Drop everything that reaches the node from WiFi, Ethernet or cellular except
Tailscale ([NODE_SECURITY.md](NODE_SECURITY.md)). Remote access is Tailscale SSH,
so the node needs nothing else inbound; a bench tool started with `--bind 0.0.0.0`
stays unreachable from the local network. Install it from a Tailscale SSH session:
it never blocks `tailscale0`.

```bash
sudo install -D -m 644 config/nftables/watercam-host.nft /etc/nftables.d/watercam-host.nft
sudo install -m 644 config/watercam-firewall.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now watercam-firewall.service   # loads before the network at every boot
sudo nft list chain inet watercam_host input            # policy drop, Tailscale accepted
```

To reach a bench tool from the LAN for one session, open its port; the rule is gone
at the next reboot: `sudo nft insert rule inet watercam_host input tcp dport 8080 accept`.

Don't enable the stock `nftables.service`: its `/etc/nftables.conf` starts with
`flush ruleset`, which would also remove Tailscale's own firewall rules.

Count the cellular data the unit uses, so the server can track it against the SIM's
allowance (`tools/cellular_usage.py`). The total is reported on the first wake of
each day:

```bash
sudo install -m 644 config/watercam-cellular-usage.service /etc/systemd/system/
sudo install -m 755 config/networkmanager/dispatcher.d/90-watercam-cellular-usage \
    /etc/NetworkManager/dispatcher.d/
sudo systemctl daemon-reload
sudo systemctl enable watercam-cellular-usage.service   # runs whenever wwan0 exists
venv/bin/python -m tools.cellular_usage show            # after a cellular session
```

Check it, as `pi` and without `sudo`:

```bash
nmcli -g connection.autoconnect connection show Quectel    # prints: no
nmcli connection up Quectel && nmcli connection down Quectel   # both succeed
ip route | grep default                                     # no wwan0 route once it's down
```

If `nmcli connection up` says "Insufficient privileges", the polkit rule is missing.
The modem stays registered on the network while its data connection is down. That
costs no measurable power and keeps GPS working.

**What else changes with the modem off.** Anything that needed internet at boot
or at the start of a wake now only has it over WiFi, or later in a wake once
cellular is brought up for an upload:

- **Clock:** the boot-time network time sync (1.4) fails without WiFi. Install
  this repo's `syncTime.sh` and `gps_time.py`, so the clock is set from GPS
  instead (#130).
- **Commands sent over IP** (the dashboard's IP downlink) are normally collected
  at the start of a wake, which skips cellular. On a unit with only cellular,
  they arrive after that wake's upload. On a unit whose LoRa is joined, IP isn't
  used at all, so commands must go by LoRa.
- **The IP upload backlog** is only sent when WiFi or cellular is used.
- **Over-the-air model updates** (planned) also need an IP link: WiFi, or a wake
  that used cellular.
- **GPS is unaffected:** the modem stays registered and its GNSS keeps working.

**Remote access:** with this on, the unit is only reachable over cellular
(Tailscale) during a wake in which LoRa and WiFi both failed. Set it up while you
can still reach the unit another way. Don't turn it on remotely for a unit whose only link is
cellular unless you accept that. To undo it:
`sudo nmcli connection modify Quectel connection.autoconnect yes`.

### 1.6 LoRa registration

This can be tricky. 

If the mDot has already been flashed with our custom firmware (the mDot-AT-firmware repository, https://github.com/WaterCam-Team/mDot-AT-firmware: private, team access) then you can proceed to connecting to a gateway after the mDot ID is registered with ChirpStack. If the firmware has not been flashed, follow the instructions in the firmware GitHub. If it has programming headers installed the easy way is to use the USB development board (https://multitech.com/product/multitech-mdot-micro-developer-kit-global/). If not, the same USB serial adapter used for the Raspberry Pi can be used to flash the firmware following the instructions in the repository.

The mDot module's DevEUI must already be registered in ChirpStack before the unit can join the network. **This should be done ahead of time by the ChirpStack administrator**, confirm with them that this specific unit's DevEUI is registered and assigned to the correct application/device profile. The DevEUI is unique per mDot module (read it from the module over serial with `AT+DI?`, the query `tools/mdot_subband.py` uses, if you need to look it up).

Once it's confirmed that the device is running our firmware and it is set up in ChirpStack, set the mDot's settings and join as described in the mDot-AT-firmware repository (private, team access), `docs/BUILD_AND_FLASH.md` sections 5 (the settings our units need: sub-band 1, no sub-band search, join mode AUTO_OTA, keys matching ChirpStack) and 5b (registering an mDot with ChirpStack, first join on OTA, then AUTO_OTA).

**Set the gateway's sub-band before the first join.** A new mDot uses US915
sub-band 0 (all 64 channels) and our gateway listens on sub-band 1, so only about
one join request in eight is heard and a join can take 15 minutes. On the Pi:

```bash
python3 tools/mdot_subband.py            # sets and saves sub-band 1 and no sub-band search (nothing if already set)
python3 tools/mdot_subband.py --check    # report only
```

The tool stops `lora_daemon` while it uses the serial port and starts it again
if it was running. If you stopped the daemon yourself first, it stays stopped and
the tool says so: start it with `sudo systemctl start lora_daemon`, or run the
tool with `--restart-daemon`.

It also sets join retries to 0 (`AT+JR=0`). Otherwise an mDot that keeps
failing to join, out of range or at the edge of coverage, moves on to the next
sub-band after a few tries, round all eight. Then it can't join our gateway even
once it's back in range. 006 drifted from 1 to 8 in a day on the bench out of
range, and to 3 at its site.

It stops and restarts `lora_daemon` around it. A gateway on another sub-band:
`--sub-band N`, or `--from-mask` on a unit that has joined and sent an uplink.

**mDot firmware.** Units run `4.1.5-wc2610-sw3` or later (`ATI`). It restarts
the mDot by itself if its firmware stops, or if the Pi is on but the LoRa daemon's
keep-alive (`AT+ALIVE`, every 5 minutes) stops for an hour. Put the unit on
release v2026.10.4 or later (1.3.1) **before** flashing it, or the silence
restart never arms. Flash with `tools/mdot_serial_flash.py` from the
mDot-AT-firmware repository (private, team access; its `docs/BUILD_AND_FLASH.md`): it reads the sub-band, Pi watchdog,
silence limit and join nonce before the flash and puts back any the flash
changed. After any flash, with `lora_daemon` stopped, check by hand:

- `AT+FSB?` is the gateway's sub-band (1). A flash on 005 once left it at 8, and
  the mDot never joined until it was set back (`AT+FSB=1`, `AT&W`).
- `AT+WDOG?` starts with 20 and `AT+SILENCE?` with 60.
- Start `lora_daemon` and leave it at least 5 minutes, then stop it again
  briefly: `AT+SILENCE?` now shows `60,1,…` (armed by the keep-alive). Start
  the daemon again afterwards.

**If every join fails** after a flash or several restarts, the network server is
probably rejecting join nonces it has already seen. Ask the ChirpStack
administrator to flush the device's OTAA nonces, then on the mDot `AT+JN=0,0`
and `AT+JOIN`.

I'd recommend using SSH at this point to connect to the Raspberry Pi instead of serial. On the Raspberry Pi run `tio /dev/ttyAMA5` to issue the commands to connect to the gateway when you know it is in range.

### 1.7 IMU Stage 1 calibration

**Has to be done before the unit is installed outside.** It doesn't have to be
at the site: any magnetically clean outdoor spot works, such as a lawn or open
area at least 5-10 m from cars, buildings, metal fences and power lines. Not a
workbench: computers, power supplies, steel furniture and building rebar bend
the field and end up in the offsets. Why the site itself isn't needed: the
offsets correct the unit's own field (the V75's steel-cased cells, screws,
connectors, boards), which moves with the unit. Whatever the site adds (its
pole, nearby metal) is fixed, and because a mounted camera never turns, it
shows up as one constant heading offset, which Stage 2 measures at the site.

Calibrate the unit fully assembled and powered as deployed: battery in place,
antennas on, lid closed, BNO055 fixed in its final position. Remounting the
sensor means recalibrating.

Each unit needs a unit config JSON for the tool (`unit_config_UFO<NNN>.json` in
`~/SU-WaterCam`, not in git):

```json
{
  "unit_id": "UFO-006",
  "imu_calibration_file": "/home/pi/SU-WaterCam/bno055_calibration.json",
  "imu_mount_offset_deg": 0.0,
  "imu_magnetic_declination_deg": -11.5,
  "imu_heading_correction_deg": 0.0
}
```

`imu_magnetic_declination_deg` is negative for west: about -11.9 in the Syracuse
area. Compute the site's value from its surveyed position with NOAA's World
Magnetic Model, offline, so the coordinates go nowhere (e.g. the `pygeomag`
package with its `WMM_2025.COF`), or use NOAA's calculator.

The tools this guide runs are executable and use the node venv's Python, so
`./tools/bno055_calibration.py ...` (with tab completion) works as well as
`venv/bin/python tools/bno055_calibration.py ...`. Plain `python3` (the system
one) lacks their dependencies.

The calibration has three parts, and they can be done in two goes:

- **Gyroscope and accelerometer: anywhere, indoors included.** They don't
  depend on the magnetic field.
  ```bash
  cd ~/SU-WaterCam && venv/bin/python tools/bno055_calibration.py -u unit_config_UFO006.json --mode calibrate --stages gyro,accel
  ```
  Gyroscope: still on a flat surface. Accelerometer: six positions, base down,
  lid down and four 45-degree tilts, antennas clear. The magnetometer is saved
  as "not calibrated" (zeros, `"mag": null` under `components`), so whatever it
  learned on the bench is never saved or loaded.
- **Magnetometer: outdoors at a magnetically clean spot** (see above), at the
  site if need be. It keeps the saved gyroscope and accelerometer offsets.
  ```bash
  cd ~/SU-WaterCam && venv/bin/python tools/bno055_calibration.py -u unit_config_UFO006.json --mode calibrate --stages mag
  ```
  Slow figure-eights for at least 30 s until `mag` reaches 3. It needs the
  unit in hand, so at the site do it before mounting.

Running without `--stages` does all three at once. Check that
`bno055_calibration.json` lists all three parts under `components` when done.
Until the magnetometer is calibrated, headings are unreliable (the node logs a
warning at boot) and georeferencing will be difficult.

After a reboot, check the offsets load and the status with the unit still
(Ctrl-C to stop; see "Checking calibration status at any time" in
`docs/IMU_CALIBRATION.md`):
`venv/bin/python tools/bno055_calibration.py -u unit_config_UFO006.json --mode log --interval 2`.
Watch `cal=sys/gyro/accel/mag`: `mag` may start below 2 for a few seconds after
boot, then should reach 2-3 and stay there with the unit not moving. Stage 2
needs `mag` at 2 or more.

Stage 2 (`--mode mount` with a surveyed bearing, about a minute with the unit
still) is done at the site after mounting: see `docs/IMU_CALIBRATION.md`.

### 1.7.1 Clear the learned mount position

A unit learns its mount position from its first three consistent GPS fixes, and
from then on alerts (`01 06`, with its position, over LoRa and IP) when two
fixes put it more than `gps_move_alert_m` (default 50 m) away: it may have been
taken or come off its mount. Clear the old position before a unit goes to a new
site, so it learns the new one there:

```bash
python tools/gps_home.py --reset
```

`python tools/gps_home.py` shows whether a position has been learned and
whether the unit counts as moved.

Any wake with a good fix learns a position, including the bench tests in 1.10
and 1.11 next to a window. So clear it again as the last bench step (1.14), and
at the site check that it was learned there (2.4). A home learned at the bench
makes every `04 03` distance on the dashboard the distance from the bench to
the site and, if that is more than `gps_move_alert_m`, the unit alerts as
moved once it is mounted.

Clear any flood baseline from a previous site the same way
(`python tools/flood_baseline.py --reset`); the new one is set at the site
(section 2.4.1).

### 1.8 Confirm camera calibration exists

A generic calibration for our camera ships in the repository as `config/camera_calibration.json` (2592×1944) and transfers from unit to unit while the hardware stays the same. A unit's own calibration is better for georeferencing: make it with `tools/calibrate_node.py` on the node.

```bash
ls config/camera_calibration.json
```

If missing, this file should be copied over or it needs to be redone before deployment (using the 25x18-square, 30mm calib.io checkerboard) use `tools/camera_calibration.py`

### 1.9 Enable the production service

The application is run via `ticktalk.service`

```bash
sudo cp config/lora_daemon.service config/segformer_daemon.service \
        config/ticktalk.service config/wittypi-recovery.service config/wittypi-boot-mark.service \
        config/wittypi-next-wake.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl disable watercam.service 2>/dev/null   # if it was ever enabled
sudo systemctl enable --now lora_daemon.service segformer_daemon.service
sudo systemctl enable ticktalk.service wittypi-recovery.service wittypi-boot-mark.service
sudo systemctl enable --now wittypi-next-wake.service
```

`ticktalk` and the WittyPi services start on the next boot.

**Unit files change with releases.** The installed units are copies, so a
`git checkout` of a new release does not update them. They also carry systemd sandbox settings
(`ticktalk`, `lora_daemon`, `segformer_daemon`, `powerlog`): after copying,
`systemd-analyze security lora_daemon` should read about 2.5 OK and `ticktalk` about 7.1 MEDIUM
(it runs doas, so it can't drop privileges). `ticktalk.service`,
`lora_daemon.service` and `segformer_daemon.service` set
`Environment=PYTHONUNBUFFERED=1` (and `ticktalk.service` also
`TT_PICKLE_POLICY=enforce`: its runtime refuses network messages holding types
outside `ticktalkpython/SafeUnpickle.py`'s allowlist, logged as `dropped a … network
message: blocked …`), so each `print()` reaches the journal when it
happens (with buffered stdout, journal timestamps bunch together: two captures
60 s apart are logged within the same second). On a unit installed before that,
copy the three files again as above and run `sudo systemctl daemon-reload`;
check with `systemctl show ticktalk.service -p Environment`. The new unit takes
effect when the service next starts (next wake, or restart lora_daemon and
segformer_daemon now).

**ticktalk watchdog.** `ticktalk.service` sets `WatchdogSec=15min`: each capture
iteration sends systemd a heartbeat (`tools/systemd_watchdog.py`, from
`call_shutdown`), and if none arrives for 15 minutes, because the graph has
stalled (a dead worker, a wedged read), systemd kills ticktalk and
`Restart=on-failure` starts it again 10 s later. Iterations are about a minute
apart, so a normal wake never comes near it. In emergency mode the interval is
`emergency_frequency` (10 minutes by default, up to 240), so the capture-loop
watcher (`tools/photo_interval_watcher.py`) sends the heartbeat between
iterations, for as long as the last iteration is no older than the current
period plus 15 minutes. `systemctl show ticktalk -p
WatchdogUSec -p WatchdogTimestamp` shows the setting and the last heartbeat; a
restart shows as `Watchdog timeout` in `journalctl -u ticktalk`. Copy the unit
again on units installed before it (as above).

**Hard maximum awake time.** A wake normally lasts 1–3 minutes (see `OVERVIEW.md`
section 8) and `ticktalk` powers the Pi off at the end of it. The Witty Pi
schedule's ON window (10–15 minutes) is only a maximum. `max-awake.timer` is the backstop for when
that doesn't happen (a hung capture, a restart loop): every 5 minutes it checks
the uptime and, past `max_awake_minutes` (`runtime_config.json`, default 60,
`0` turns it off), runs the same `doas /usr/sbin/shutdown -h now` that
`call_shutdown()` uses, so the Witty Pi sees a normal halt and
`wittypi-next-wake.service` arms the next slot. It never powers off while a
remote debug session is active (one left marked active past its end, as when
`remote-debug.service` stopped mid-session, doesn't count), during the installer's grace after field_setup's
`finish` step (`data/max_awake_grace.json`, 20 minutes, never more than 30; not past
emergency mode's deadline), while `hold_awake` is true in
`runtime_config.json` (set it to keep a unit up on the bench, clear it
afterwards; the old flag file `/etc/watercam/hold-awake` still works), or in
emergency mode set to stay up between captures (`emergency_sleep` false, or an
`emergency_frequency` under 3 minutes) until that has run `emergency_max_hours`
(default 24, `0` = no expiry) plus 15 minutes plus one `emergency_frequency` from
`emergency_since`. An emergency wake that sleeps between captures (the default)
lasts minutes, so it gets the normal limit: a crashed or looping `ticktalk` is
powered off after `max_awake_minutes`, emergency mode stays on, and the next
boot carries on with it. The capture graph normally ends emergency mode at
`emergency_max_hours`; this covers a hung graph, which would otherwise keep the
unit up until the battery is flat. (The Witty Pi's shutdown
alarm, moved to an hour after that end, is the last resort if the Pi itself hangs.)
Past that deadline it turns `emergency_mode` off and powers off as above. A
missing or unusable `emergency_since` counts from boot. `tools/max_awake.py
check --dry-run` says what it would do.

```bash
sudo cp config/max-awake.service config/max-awake.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now max-awake.timer
```

On a unit that is meant to stay on (a development unit, or one held on for bench
work with `ticktalk` stopped), create the hold flag **before** enabling the
timer, or it powers the Pi off within 5 minutes of passing the limit:
`cd ~/SU-WaterCam && venv/bin/python -c "from tools.lora_runtime_integration import set_parameter; set_parameter('hold_awake', True)"` (`False` to release).

`lora_daemon.service` owns the mDot serial port, and every LoRa send or
receive in `ticktalk` goes through it. Without it the unit has no LoRa.
`segformer_daemon.service` keeps the flood-segmentation model loaded. Without
it `ticktalk` falls back to loading the model on every cycle, about 40 s
instead of about 2 s. Both start before `ticktalk.service`; `--now` also starts
them straight away for the test cycle in 1.11.

`wittypi-next-wake.service` checks the WittyPi's startup alarm every time
the unit shuts down. The WittyPi's own script arms its alarms only at boot,
and after a boot between slots (the button, say) it skips the next slot. At
shutdown this service arms the next `schedule.wpi` slot instead whenever the
armed wake is missing, past or later than that slot. It never moves a wake
later, and leaves a recovery boot's deliberate wake alone.

`wittypi-recovery.service` handles recovery after a power outage. Leave the
WittyPi on "Default ON", so it boots the Pi whenever power returns. When a
boot comes from power returning rather than from the schedule, the service
arms the next `schedule.wpi` slot at least 2 hours away and shuts down before
the cameras and modem start, giving the battery time to recharge. Settings are
under `recovery_boot` in `runtime_config.json`.

This also applies when you first connect power, so a freshly connected unit
goes straight back to sleep. **Press the WittyPi button** to start a normal
cycle. On the bench, turn it off with `sudo systemctl disable
wittypi-recovery.service` (part of pre-deployment mode, 1.14), not with
`"recovery_boot": {"enabled": false}` in `runtime_config.json`; field_setup's
`finish` step turns both back on, and `readiness_check.py --stage deployed`
fails a unit with either off.

Keep USB off unless something needs it. The cellular modem draws 0.6-0.9 W
whenever it has power, even idle, and the microphone about 0.1 W
(docs/POWER_ANALYSIS.md). `usb-power-off.service` turns USB off about 5 s into
boot and nothing turns it back on by default: `tools/usb_power.py` turns it on
for the daily GPS fix (`tools/gps_window.py`: once the last live fix is
`gps_fix_interval_h` old, default 24 h, at most one try a day; at once after a
knock or removal, or when the server asks; up to 5 minutes, within the wake's
awake time, with the shutdown waiting for it), for a cellular upload or remote session, and for recording, and
off again when the last of these is done. Wakes in between use the last saved
fix (`gps_last_fix.json`, kept for `gps_cache_max_age_h`, default 30 days),
marked as cached. A Pi 4's USB ports share one power switch, so the modem and
microphone are always on or off together. The four `uhubctl` lines from
`config/doas.conf` let `pi` turn USB on and off.

```bash
sudo apt install uhubctl
sudo cp config/usb-power-off.service config/quectel-gnss.service /etc/systemd/system/
sudo cp config/wittypi/syncTime.sh config/wittypi/network_time.py /home/pi/wittypi/
# The Witty Pi daemon sets the clock from the RTC again at boot, after rtc-early-clock
# has; the second set only steps it back and makes journald start a new file. Skip it
# when the two already agree (tools/wittypi_patch.py; --check, --revert):
tools/wittypi_patch.py --apply
# Units set up before 2026-10-22: the old timer turned USB on 8 s after every boot
sudo systemctl disable --now usb-power-on.timer 2>/dev/null; sudo rm -f /etc/systemd/system/usb-power-on.{timer,service}
sudo systemctl daemon-reload
sudo systemctl disable quectel-gnss.service   # drops the old gpsd.service link
sudo systemctl enable quectel-gnss.service usb-power-off.service
grep uhubctl config/doas.conf | sudo tee -a /etc/doas.conf && sudo doas -C /etc/doas.conf
```

Set the clock from the Witty Pi RTC at the start of each boot. Otherwise the
system clock starts at the last shutdown's time (on a 30-minute schedule, about
28 minutes behind) until the Witty Pi daemon corrects it, and `tailscaled`
starts with that wrong time and may not connect for part of the wake.
`rtc-early-clock.service` runs before `tailscaled`, the LoRa daemon and
`ticktalk`; it only moves the clock forward, ignores an RTC that lost power or
reads an implausible time, and gives up after 5 s without a Witty Pi. The clock
still counts as unverified (`clock_unverified`, sent only while it is 1) until network, GPS or server
time confirms it.

```bash
sudo cp config/rtc-early-clock.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable rtc-early-clock.service
```

Install the clock helper. A unit with no WiFi at boot gets no network time, and
without a GPS fix no GPS time either; after each IP upload it sets its clock and
the Witty Pi RTC from the server's reply when they're more than 5 s off:

```bash
sudo install -o root -g root -m 755 config/watercam-set-clock /usr/local/sbin/
grep watercam-set-clock config/doas.conf | sudo tee -a /etc/doas.conf && sudo doas -C /etc/doas.conf
```

`quectel-gnss.service` now starts whenever the modem's AT port appears, and
hands the GPS port to gpsd, which was already running. To keep USB on from the
start on a bench unit, run `sudo systemctl mask usb-power-off.service`
(`unmask` to undo; masking survives updates). The old flag file
`/etc/watercam/usb-on-at-boot` still works.
To turn it on by hand, run `doas uhubctl -l 1-1 -a on`.

Optionally, install the power logger. It writes one line a minute to
`~/powerlog/powerlog.csv`, synced to disk so the last reading before a
brownout survives, with a marker line for every boot. When a unit fails in
the field, this log shows when the power dropped and how each boot started.
`tools/power_test_report.py ~/powerlog/powerlog.csv` summarizes it.

```bash
sudo cp config/powerlog.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now powerlog.service
```

Keep the systemd journal on the microSD card, so a wake that went wrong can be
read back on the unit (`journalctl -b -1`) after it has shut down. This is the
default for every unit: `tools/install_system.py --apply` installs
`config/journald-persistent.conf` as `zz-watercam-journal.conf` and removes the
older RAM-only drop-in. It keeps up to 90 days, costs about 5-30 MB of journal a
day (measured on two units), and sets `SystemMaxFiles=1000`, because
journald's default of 100 files holds only about 3 days on a node. By hand:

```bash
sudo mkdir -p /etc/systemd/journald.conf.d
sudo cp config/journald-persistent.conf /etc/systemd/journald.conf.d/zz-watercam-journal.conf
sudo rm -f /etc/systemd/journald.conf.d/journald-volatile.conf
sudo systemctl restart systemd-journald
```

Only where card wear matters more than the history, keep it in RAM instead
(`install_system.py --volatile-journal`, or `config/journald-volatile.conf` by
hand). Logs then last until the next shutdown or power cut; the power log above
is the record that survives one.

The LoRa handler's `DEBUG:` lines (every AT command, payload hex) and the
per-poll GPS lines are off by default. Turn them on for a test or problem unit
with the runtime parameter `debug_mode: true` in `runtime_config.json` (the
unit's own config, kept across software updates). A change applies at the next
start of each service. For one service only, set `Environment=WATERCAM_DEBUG=1`
in its unit.

```bash
cd ~/SU-WaterCam && venv/bin/python -c "from tools.lora_runtime_integration import set_parameter; set_parameter('debug_mode', True)"
```

005 (test unit) and 006 keep debug output on for now.

Rotate the logs that otherwise only grow: the power log, the bench
`~/throttle_log.csv`, ticktalk's `output.log` and `data/temp_humidity.csv`
(each kept to four 5 MB compressed copies). `~/wittypi/wittyPi.log` is left
alone: this boot's offset into it is how the unit tells this boot's lines from
earlier ones.

```bash
sudo cp config/logrotate-watercam.conf /etc/logrotate.d/watercam
sudo logrotate -d /etc/logrotate.d/watercam    # check it parses
```

### 1.9.1 LoRa health, WiFi only when needed, photo retention

**LoRa health.** Each boot the unit asks the network whether it hears it: a
link check (`AT+NLC`) that the network server must answer with the signal
margin and the number of gateways (`tools/lora_health.py`). The mDot's
"joined" flag isn't enough: it's a saved session, still set with no gateway in
range. LoRa counts as healthy with an answer from a gateway at least
`lora_min_margin_db` (default 5 dB) above the noise floor, and at most one
failed check in the last three wakes. History: `data/lora_health.json`.

**WiFi off while LoRa works.** Healthy LoRa turns the WiFi radio off for the
wake, as cellular already is; otherwise WiFi comes on so the IP uplink can use
it before cellular (`tools/wifi_policy.py`). NetworkManager remembers the
radio state, so the next boot starts with WiFi off too. WiFi stays on during a
remote access session, while the unit counts as moved from its mount, while the
IP queue holds readings that haven't aged out (they go over WiFi on the next
connected wake), and with
`"wifi_when_lora_healthy": true` in `runtime_config.json`. **Set that on bench
units before updating them, and before running a test cycle on one**, or a unit
with good LoRa drops off SSH: a single ticktalk cycle turns the radio off, and it
stays off until something turns it back on. To reach
a deployed unit with WiFi off, start a remote access session from the
dashboard: WiFi only (`18 99`), WiFi then cellular (`18 9A`), or cellular
directly for units without WiFi (`18 98`).

**Photo retention.** By default every file is kept (`data_retention_days` 0)
while the system is being developed. Set a number of days to remove JPEG and
TIFF files (never masks, bitmaps or metadata) older than that, and audio too.
Whatever the setting, when the card's free space is at or below
`storage_low_free_pct` (20 %) each wake removes the oldest JPEGs and TIFFs until
`storage_target_free_pct` (30 %) is free (`tools/data_retention.py`), so a full
card can't stop the unit. The photos aren't uploaded, so this is the only copy.

### 1.9.2 Optional, legacy and bench-only services

- **Remote debug session** (dashboard "Remote access"): install
  `config/remote-debug.service`, `.timer` and `.path` and enable the timer and
  path units, as in [REMOTE_DEBUG_SESSION.md](REMOTE_DEBUG_SESSION.md). Install it
  on every unit that should accept remote-access requests (`sudo systemctl enable
  --now remote-debug.timer remote-debug.path`); the startup health check (1.10)
  warns when either isn't enabled.
- **filebrowser:** handheld units only, never on deployed fixed nodes (`sudo
  systemctl disable --now filebrowser` if an old install has it): it serves the
  photos over HTTP and costs cellular data ([1NCE_SIM_EXHAUSTION.md](1NCE_SIM_EXHAUSTION.md)).
- **Legacy, never install:** `watercam.service` (replaced by ticktalk; the unit file is gone from `config/`),
  `gps.service` (replaced by `quectel-gnss.service`), `button.service`,
  `temperature.service` (removed from `config/`); `config/dhcpcd.conf` (NetworkManager is used) and
  `config/avrdude_gpio.conf` (Witty Pi firmware flashing only).
- **Bench-only:** the `throttle-log` service (logs `get_throttled` at boot and
  shutdown to `~/throttle_log.csv`), `~/test_wake.sh`, and any ticktalk drop-ins
  under `/etc/systemd/system/ticktalk.service.d/`. Remove them before deploying.

### 1.10 Run the startup health check

`tools/initial_health_check.py` checks CPU temperature, WittyPi voltages, GPS fix, and IMU availability in one shot, and sends a LoRa alert on failure.

```bash
cd /home/pi/SU-WaterCam
venv/bin/python tools/initial_health_check.py --no-alert; echo "exit code: $?"
```

It prints `Health check: OK` or `FAIL` with each reason, then every reading.
Without `--no-alert`, a failure also queues a LoRa alert.

Exit code `0` means everything passed. If it fails, read the printed failure reasons (`gps_unavailable`, `imu_unavailable`, `internal_voltage_low_*V`,
etc.) and resolve them before moving on. GPS will very likely fail indoors, re-check it outdoors in Phase 2.

After the readings it prints `WARN` lines for setup mistakes (they don't change
the exit code): on an mDot unit, GPIO5 not driven high (`pinctrl get 5` should say
`op ... | hi`; see 1.3.3) or a Witty Pi L3V7 (firmware ID 0x37); and
`remote-debug.timer` or `remote-debug.path` not enabled.

### 1.11 Test a full capture-and-transmit cycle

```bash
sudo systemctl start ticktalk.service
journalctl -u ticktalk.service -f
```

Watch the log for a completed photo capture and a successful LoRa/IP
transmission. Then confirm the reading actually arrived — check the UFONet dashboard for this device's `device_id` and confirm a fresh
reading shows up. Stop the service again if you still need the unit up, as the service shuts the Raspberry Pi down once it has finished capturing data:

```bash
sudo systemctl stop ticktalk.service
```

### 1.11.1 Power wiring

- **V50 to Witty Pi through the Y-adapter:** both V50 USB-A ports into the
  dual USB-A to single USB-C cable, into the Witty Pi's USB-C input. Each A port
  is rated 5 V / 2 A (3 A for both, Voltaic's booklet); a cellular upload
  during segmentation has peaked at 2.06-2.21 A, past one port's rating
  ([POWER_ANALYSIS.md](POWER_ANALYSIS.md#peaks-matter-more-than-averages),
  [UNIT006_POWER_FAILURE.md](UNIT006_POWER_FAILURE.md)). Use a short, thick USB-C
  cable and seat both ends firmly: a marginal cable dropped 006's power at wakes.
- **Prefer the P2 power feed to the USB-C socket.** 006's Witty Pi socket cut
  power whenever the plug was pushed or wiggled, and the box tilted, with two
  different adapters and cables (logged as "power supply is newly connected",
  with no voltage sag first). Wire the Y-cable to the Witty Pi's P2 header
  instead ([WITTYPI_P2_POWER_HARNESS.md](WITTYPI_P2_POWER_HARNESS.md)). On a unit
  still on USB-C, push and wiggle the plug while watching for a new boot
  (`grep -a "System starts up because" ~/wittypi/wittyPi.log | tail -3`).
- **Secure the mDot's wiring.** The mDot runs from the Witty Pi's own 3.3 V rail
  (P3 header), so touching its jumper wires reset the whole unit on 005, and a
  lifted mDot ground left the mDot hung. Solder or latch its VDD and GND, connect
  PA_6 to GPIO5 (pin 29), and tug-test each wire during the wiggle test.
- **Units without the PCB: tape the switch MOSFET down.** Without the HAT, the
  MOSFET that presses the Witty Pi switch (gate on the mDot's PB_1, a 10 kΩ
  pull-down to GND) hangs loose on its leads and jumpers, and moving it or the
  wires near it cut 006's power three times. Tape it (or hot-glue it) down to the
  board or case, put heat-shrink over its leads and the resistor's joints, and
  connect or disconnect any of these wires only with the unit off
  ([WITTYPI_P2_POWER_HARNESS.md](WITTYPI_P2_POWER_HARNESS.md#secure-the-mdot-wiring)).
- **The A ports are always on:** anything in a USB-A port presses the V50's
  Always On switch, so the pack never auto-shuts off under a light load.
- **Never use the V50's top USB-C port** while it powers a unit: anything in it
  turns Always On off on the A ports and sags the output. Charge on the bench
  through the **side** port, which keeps the pack full while it powers the unit.
- **Solar:** the panel goes into the V50's solar input (at most about 2 A).
- Check after wiring: `get_throttled` is `0x0` after a capture cycle (1.11) and
  the Witty Pi reports Vout around 4.9 V (`~/powerlog/powerlog.csv`).
- **Pass rule: Witty Pi output voltage at least 4.7 V under load, and
  `get_throttled` `0x0`**, during a wake: the `vout` column of
  `~/powerlog/powerlog.csv` while the unit segments or uploads, or the startup
  health check, which fails below 4.7 V (`internal_voltage_low_*V`). The Pi's
  under-voltage threshold is about 4.63 V. A weak supply or cable shows up as a
  low `vout` and as `get_throttled` `0x50000` (under-voltage has occurred, and
  throttling has occurred) at shutdown: swap in a known-good 5.1 V supply and a
  short, thick USB-C cable, then retest. Don't judge by `vin`: the Witty Pi's
  input reading is 0.4-0.5 V low on several boards (about 4.5 V from a 5.0 V
  supply, below its own output reading), so it is only logged.

### 1.12 Weatherproofing

Once everything above passes, follow `README.md`'s sealing steps (silicone sealant on the case's fixed openings, LWIR window installation for the Lepton, a water resistance check of those) before transporting the unit. Leave the lid and the cable entries to seal at the site: field_setup's power tests need the case open, and the installer closes it after the final data check (2.5; [FIELD_INSTALL_STEP_BY_STEP.md](FIELD_INSTALL_STEP_BY_STEP.md) section J).

### 1.13 Set the power schedule (WittyPi)

The WittyPi controls when the Pi is powered on/off and needs to be told what schedule to use. For a normal deployment use this repo's daylight schedule. It wakes for up to 15 min every 2 h while the camera can see: 08:00–16:00 EST, which is 09:00–17:00 during daylight saving, since the Witty Pi counts seconds from `BEGIN`.

```bash
cp /home/pi/SU-WaterCam/config/wittypi/watercam_daylight_2h.wpi /home/pi/wittypi/schedule.wpi
```

It was checked against sunrise and sunset for Syracuse (43° N) all year. At a site far from that latitude, check the first and last wake times. Don't run `runScript.sh` on the bench, because it arms the schedule and the unit then shuts down at the end of the window. The daemon arms it at the next boot, which is when you press the button at deployment.

If you want to use one of the default schedules run `./wittypi/wittyPi.sh`

If you need to customize the schedule you can write a `.wpi` file for this deployment: (https://github.com/uugear/Witty-Pi-4/tree/main/Software/wittypi/schedules)

Whatever schedule you install, keep a copy as `schedule.wpi.deploy` (`cp /home/pi/wittypi/schedule.wpi /home/pi/wittypi/schedule.wpi.deploy`). If `schedule.wpi` is ever missing when emergency mode ends, the software puts that copy back (else the newest `schedule.wpi.deploy-*` or `schedule.wpi.bak-*`, else the daylight preset above) rather than generating a generic schedule (`tools/witty_pi_4.py` `fallback_schedule_sources`).

Then install this repo's `beforeScript.sh`, which lets the WittyPi arm the next wake about 15 s after boot instead of about 55 s:

```bash
cp /home/pi/SU-WaterCam/config/wittypi/beforeScript.sh /home/pi/wittypi/beforeScript.sh
```

### 1.14 Post-install smoke checklist

**Start with the readiness report**, a few days before the deployment, so anything
red is decided at the bench, not at the site:

```bash
cd ~/SU-WaterCam && sudo venv/bin/python tools/readiness_check.py --transport cellular   # or lora / wifi; default auto
```

It reads the unit itself rather than notes about it, and changes nothing. It checks:
- the release and pickle, and whether the system files match it (`tools/install_system.py`);
- the services, `runtime_config.json`, and the transport the site will use;
- the mDot firmware, watchdog and sub-band, read through `lora_daemon` (read-only, never ATZ);
- the IMU calibration and declination, and the models;
- the IR-cut filter's last verdict;
- the schedule, power flags, SIM data, disk space and clock.

Each line is PASS, WARN or FAIL, with what to do. Exit 1 means at least one FAIL.
Mark a FAIL you have decided to live with as accepted with `--accept <name>` (e.g.
`--accept mdot_firmware`), and keep the output with the unit's notes. `--json` is for scripts
and agents. After field_setup's finish step, run it again with `--stage deployed`: then a hold
flag, a disabled `ticktalk` or a missing schedule fail too.

Then run through this on the bench, after the last reboot and before the unit leaves
for the site:

- [ ] `pinctrl get 5` shows `op` and `| hi` (mDot units only; not on a handheld with the
      capture button on pin 29).
- [ ] Units without the PCB: the switch MOSFET is taped down, its leads and the
      pull-down resistor are insulated, and nudging them doesn't restart the unit
      (no new "System starts up" line in `~/wittypi/wittyPi.log`) (1.11.1).
- [ ] `systemctl is-enabled remote-debug.timer remote-debug.path max-awake.timer` prints `enabled`
      (`hold_awake` is set again in the last item; field_setup's `finish`
      clears it at the site).
- [ ] `systemctl is-enabled rtc-early-clock.service` prints `enabled`, and after a
      reboot `journalctl -b -u rtc-early-clock` shows `system clock ... -> RTC ...`
      or a `skip:` reason (an RTC that lost power must be set before deploying).
- [ ] `venv/bin/python tools/initial_health_check.py --no-alert` prints no
      `WARN` lines (GPS may fail indoors).
- [ ] **Power feed:** on the P2 harness, or the USB-C plug passed a push and
      wiggle test with no new boot; then tilt the closed box in every direction,
      including the mounting angle, again with no new boot (1.11.1).
      `venv/bin/python tools/field_setup.py --step wiggle` runs the 60 s watched
      test (output voltage, throttle flags, restarts); field setup at the site no
      longer does.
- [ ] **mDot:** `AT+FSB?` is 1 and `AT+JR?` is 0 (`tools/mdot_subband.py --check`),
      `AT+WDOG?` starts with 20. On `4.1.5-wc2610-sw3` or later, `AT+SILENCE?` shows
      `60,1,…` after the LoRa daemon has run 5 minutes (stop it to query, then start
      it again; 1.6). Those builds restart every 20 s when they can't join (seen with
      sw6 and sw7, 2026-10-22; mDot-AT-firmware #22). A unit that may be out of LoRa
      range when it starts stays on `4.1.5-wc2610` until that is fixed, as 006 does.
- [ ] `sudo doas -C /etc/doas.conf` passes and `/etc/doas.conf` matches
      `config/doas.conf` (`sudo diff config/doas.conf /etc/doas.conf`).
- [ ] Witty Pi output voltage is at least 4.7 V under load: `vout` in
      `~/powerlog/powerlog.csv` during a capture cycle, `get_throttled` `0x0`,
      and no `internal_voltage_low_*V` from the health check (1.11.1).
- [ ] **IP token:** if `ip_upload.enabled` is true, the operator installs the
      unit's token from their own terminal with `tools/set_ip_token.py`
      ([IP_TRANSMISSION.md](IP_TRANSMISSION.md#installing-the-ip-token)); don't
      paste it into a chat or command line. A unit without a token is
      unauthenticated on the dashboard.
- [ ] One full cycle (1.11) reached the dashboard (with `ticktalk.service`
      enabled for the test; the last item disables it again until the install).
- [ ] The dashboard shows the unit's transport as LoRa before it leaves the
      bench. A routine IP upload switches it to `ip`; set it back in the device
      panel's Transport section.
- [ ] `systemctl show ticktalk.service -p Environment` includes
      `PYTHONUNBUFFERED=1` and `TT_PICKLE_POLICY=enforce` (the unit file from this
      release, 1.9), and `journalctl -u ticktalk -b | grep "network message"` prints
      nothing after a bench capture.
- [ ] **WiFi:** `nmcli -t -f NAME,TYPE con show | grep wireless` lists only the
      site's network and the project's setup hotspot (a project-specific name
      and password that installers set on their phone; kept on the private unit
      sheet, never in the repository). Delete bench, home and guest profiles
      (`sudo nmcli con delete NAME`): the unit joins any network with a saved name,
      and anyone can set up a look-alike of an open or shared-password network
      ([NODE_SECURITY.md](NODE_SECURITY.md)). Never save an open network. The
      setup hotspot stays until the install: field_setup's `finish` step turns its
      autoconnect off, so a deployed unit no longer joins it.
- [ ] **No auth key in the shell history:** `grep -c tskey ~/.bash_history` prints
      `0` (if not, revoke that key in the Tailscale admin console and edit the
      line out).
- [ ] **Tailscale:** the unit appears in the admin console with the
      `tag:watercam` tag and no personal owner (the ACL itself is kept by the
      tailnet admin, outside this repository).
- [ ] **Firewall:** `systemctl is-enabled watercam-firewall.service` says
      `enabled`, and `sudo nft list chain inet watercam_host input` shows
      `policy drop` (1.5.1).
- [ ] **Last: pre-deployment mode.** Clear the mount position learned during the
      bench tests, `venv/bin/python tools/gps_home.py --reset` (1.7.1). Then put
      the unit in pre-deployment mode, so it stays on when the installer connects
      power and doesn't run its schedule until `field_setup.py` finishes:
      ```bash
      venv/bin/python -c "from tools.lora_runtime_integration import set_parameter; set_parameter('hold_awake', True)"
      sudo systemctl disable ticktalk.service wittypi-recovery.service
      [ -f ~/wittypi/schedule.wpi ] && mv ~/wittypi/schedule.wpi ~/wittypi/schedule.wpi.deploy
      (export PATH=$PATH:/usr/sbin; cd ~/wittypi && . ./utilities.sh && clear_startup_time && clear_shutdown_time \
        && echo "startup $(get_startup_time) shutdown $(get_shutdown_time)")   # both 00 00:00:00
      /usr/sbin/i2cset -y 1 0x08 49 0 && /usr/sbin/i2cget -y 1 0x08 49   # guaranteed wake off: 0x00
      ```
      With no `schedule.wpi`, no alarms and the guaranteed wake off (the shutdown
      leaves it as it is on a held unit; the first shutdown after `finish` sets it
      again), nothing on the Witty Pi wakes the unit in storage and
      nothing cuts it off during setup (the Witty Pi software arms a shutdown at
      the end of the current ON slot when it boots with a schedule). The schedule
      comes back from the dashboard at field_setup's `finish`. If none was saved there,
      `finish` offers to restore the parked `schedule.wpi.deploy` (answers-file key: a piece of the
      prompt, `Restore the parked schedule`), and says plainly if the unit ends with no schedule.
      Leave `recovery_boot.enabled` true in `runtime_config.json`. Field_setup's
      `start` step keeps the hold, and `finish` removes it, enables both services
      and applies the Witty Pi settings. `readiness_check.py` (bench stage) reports
      this state as info. Shut down without another test cycle.
      Do this step shortly before deployment (the evening before, say): the
      mDot's Pi watchdog stays on (`AT+WDOG`, 20 h by default), so a unit left
      longer than that with its battery connected is powered on by the watchdog,
      and the hold then keeps it up until the battery is flat.

## Phase 2: Field Installation

Plain-language version for installers: [FIELD_INSTALL_STEP_BY_STEP.md](FIELD_INSTALL_STEP_BY_STEP.md).

**The easy way:** at the site, connect to the unit over your phone's hotspot
(saved on the unit before the trip, so the unit and your laptop both join it)
and run

```bash
cd ~/SU-WaterCam && venv/bin/python tools/field_setup.py
```

It walks you through this phase one numbered step at a time, in the order you
handle the unit (before mounting, mounting, at the final position), checks each
step and says what to do if one fails. Progress is saved: run it again to carry
on. `--dry-run` first, at the bench, shows what it would do without changing
anything. The sections below are the same procedure by hand
(docs/SETUP_MODE_DESIGN.md 8.1).

**Lessons from installs:**

1. **Run `field_setup.py` first, before anything else at the site.** Its first
   step (`start`) holds the unit awake. With ticktalk enabled, a button press
   does a full wake that ends in a shutdown, so without the hold the unit
   powers off in the middle of setup.
2. **Ship units in pre-deployment mode (1.14, last item).** Otherwise plugging in
   power triggers the recovery boot: it shuts down and arms the next schedule
   slot at least 2 h away, which can be the next morning (press the Witty Pi
   button only once its light shows the Pi is off, then run `field_setup.py`
   straight away). The
   `finish` step applies the schedule again once you confirm it is saved on
   the dashboard. It also turns recovery boot on and sets the Witty Pi's
   Default ON and delays (1.3.3) without asking, and fails if it can't. When it
   passes, it leaves the installer about 20 to 30 minutes for the readiness
   report and the data check: it writes the max-awake grace (20 minutes) and
   moves the Witty Pi's shutdown time to 10 minutes after it, so the hardware
   still ends the wake if the Pi hangs. Only with `max-awake.timer` enabled and
   active and `max_awake_minutes` above 0; the next slot is armed on the way
   down either way. Step `health` treats a
   GPS-only failure (no fix yet) as a warning. Before you leave, check the next
   startup time with
   `export PATH=$PATH:/usr/sbin; cd ~/wittypi && . ./utilities.sh && get_startup_time`.
3. **The camera orientation reference is set at the first capture after
   mounting.** The `new_site` step only removes the old one
   (`registration_orientation.py --forget`). `--reset` takes the pose at the
   moment you run it, so use it only with the unit mounted and aimed for good.
4. **Slow guest or relay Wi-Fi.** Copying a full-size reference photo over it
   can take minutes, and Tailscale SSH may not connect within a ~2 min wake.
   Use a phone hotspot, and keep the unit held awake for steps that move files.
5. **Weak downlinks.** Run a link check from the unit before relying on LoRa
   commands or remote start at a site. If link checks get no answer, set the
   unit's transport to IP on the dashboard: commands then wait for the unit's
   next IP poll instead of going over LoRa. Remote start still goes over LoRa.

### 2.1 Site selection

- Camera has a clear, unobstructed view of the area to monitor.
- Camera looks **down at the area as steeply as possible while still covering it**, with little or no sky in view, and not toward
  the midday sun (south) where there is a choice. At a shallow angle, water reflects the sky in both the photo
  and the thermal image, so it looks less like water; sun glare off water saturates the photo.
- Solar panel has clear southern exposure (or whatever maximizes light at the install location) with minimal shading across the day.
- Mount is **rigid** — the pole must not sway or rotate
- Within range of a LoRa gateway or cellular coverage, as applicable to this unit's transport configuration.

### 2.2 Mount and record physical measurements

Once mounted, **record these values on-site** 

- **Mount height** above the water surface (or the ground, noting how far below it the water is). Measure it
  with a tape measure.
- **Compass heading** the camera faces. Stand 3-5 m behind the unit (on the side away from its view) and
  away from the pole, hold the phone flat and point its top edge the same way as the camera: on or next to the enclosure the battery, panel and a metal
  pole throw it far off (about 100° on one unit), and the unit's own IMU heading is biased the same way on
  a metal pole.
- **Angle the camera points down** (pitch, degrees below horizontal): a phone inclinometer app, the phone on
  its edge with its long side along the camera's aim, against a face of the enclosure that runs parallel to
  the aim. Held across the aim it reads roll; on a face that isn't parallel to the aim it reads that face's
  tilt. On one unit a clinometer on the lid agreed with the solved pitch to under 1° (so on that
  enclosure the lid runs parallel to the aim; check yours).
- Pole material and any known magnetic interference sources nearby.
- GPS coordinates of the installation taken with RTK hardware, **with an RTK fix** (check the receiver
  before recording: points recorded without one were 17-19 m off at one site).
- RTK ground control points in the camera's field of view.
- **An RTK scan (viDoc / Pix4DCatch)** after the mount is final, covering the unit itself and its pole or
  tree (scan up at it from two or three sides, from the ground up), and as much of what the camera sees
  as can be reached (near bank, railings, posts, the water's edge; the LiDAR reaches about 4 m, so the
  far side only if someone goes over to it). The steps are in the
  Georeferencing repository's `docs/SCAN_SITE_SURVEY.md`, section 1. This is for installations where the
  team plans a survey; the plain-language install guide treats it as optional for that reason.

This is needed for the georeferencing process: the flood map places each pixel's water on the ground
from the camera's position, height, heading and tilt, so a few degrees or half a meter wrong moves the
mapped water by meters. The pose is solved from the scan and the reference photo, and these readings
check it; where the scan can't see the camera's view, the position and height come only from these
readings. On one installation the scan missed the unit (no frame looked up at it) and the height had to
be estimated.

### 2.2.1 Checks learned at installations

- **Unplug the serial adapter once SSH works.** At an installation, a USB-serial adapter left on the 40-pin header
  of the running unit stopped every I2C device (Witty Pi, IMU, AHT20) from answering until it was unplugged.
  Work over Tailscale through the setup hotspot; if I2C devices go missing with an adapter attached, unplug it
  first.
- **Judge the view from the reference photo or a capture, not an `rpicam-still` auto-exposure still.** On some
  units `rpicam-still` with default auto exposure washes out completely (SU-WaterCam #357). The setup program's
  reference photo now uses the capture's own exposure handling. For a quick manual still use
  `rpicam-still --immediate -n -o test.jpg`, which exposed correctly where tested (#357). Re-aim away from branches close to the lens.
- **Check the first capture's mask,** not just that it ran. The 5-band iter_100 checkpoint can give masks along
  the frame edges and scattered specks; the team chooses the model per unit (the RGB `segformer_type_pool`
  model is set with a `segformer_daemon` drop-in, as on 006), and the dashboard shows which one a unit runs
  (`model_bands`). `tools/field_setup.py` warns, in the first capture and again in finish, when the loaded
  model is the old 5-band one (it reads the daemon's `/run/segformer/model.json`, else the `--model` of the
  running service; a model that declares its own name is never flagged).
- **Prove cellular with no Wi-Fi available** (step-by-step guide section I: hotspot off, and no other saved
  Wi-Fi in range), and watch the first two or three scheduled wakes on the dashboard the same day and again the
  next morning.
- **Do bench work before the trip:** the mDot 5 V feed and firmware, IMU and camera calibration don't fit into a
  site visit.

### 2.3 Power on and verify

```bash
ssh <hostname>   # via Tailscale, once it reconnects
```

A unit shipped in pre-deployment mode (1.14, last item) stays up, held, with
`ticktalk` disabled, until `field_setup.py`'s `finish` step. Doing Phase 2 by
hand instead, finish the same way once 2.4.2 is done:

```bash
cd ~/SU-WaterCam
venv/bin/python -c "from tools.lora_runtime_integration import set_parameter; set_parameter('hold_awake', False)"
sudo systemctl enable ticktalk.service wittypi-recovery.service
venv/bin/python tools/wittypi_settings.py --apply
```

then save the unit's schedule on the dashboard (it is applied at the next IP
contact), and run the readiness report (Before You Leave). Check the monitoring
software with `journalctl -u ticktalk.service -f` once it runs.

GPS acquiring a fix outdoors from a cold start can take a few minutes (XTRA assistance doesn't work on the current modem firmware — see "XTRA assisted GPS data" in `README.md`). Give it time before troubleshooting.

### 2.4 Confirm data is flowing from the final position

Check the dashboard again for a reading with GPS coordinates matching the actual install location, and confirm the WittyPi schedule is triggering boots as expected.

Check the mount position: `venv/bin/python tools/gps_home.py` should show a
home set after the unit was mounted, with no moved state, and the dashboard's
move distance should stay well under `gps_move_alert_m`. If the home was set before the
install (a wake on the way, or a bench home that was never cleared), run
`venv/bin/python tools/gps_home.py --reset` so it learns the mount position on
its next wakes.

### 2.4.1 Set the flood baseline

The camera sees some water in normal conditions, so a flood is judged against
the water percentage at installation. Once a capture from the final position
has been segmented (the dashboard shows its mask and water %), on the unit:

```bash
cd ~/SU-WaterCam
venv/bin/python tools/flood_baseline.py --set-from-latest   # or --set N, N = 0-100
venv/bin/python tools/flood_baseline.py --show
```

Pick a capture in normal conditions: after rain or with a high river, use
`--set N` with the usual level instead. Flood detection stays off until
`camera_flood_detection_enabled` is set to `true` in `runtime_config.json`; then
the unit sends flood detected (07 17) when the water percentage is at least
baseline + `area_threshold`, and flood growing (07 27) when it rose by
`area_threshold` or more since the previous capture. After moving or re-aiming
the camera, run `--reset` and set the baseline again.

### 2.4.2 Take and upload the reference photo

The dashboard draws each water map on a reference photo from the unit's own
camera (the device panel's "Water Projection on Reference Photo"), and the
Georeference page reads its pixels. Take it once the camera is in its final
position, and again after re-aiming it.

The water maps are not plain photos: before segmenting, the capture workflow
undistorts the frame with `config/camera_calibration.json`
(`tools/coreg_multiple.py`), so a map is a grid over the undistorted frame. The
reference photo is a raw frame, and the dashboard maps each of its pixels
through the same calibration to the water map. That only works for a full
frame from this camera, so take it exactly as below.

1. On the unit, keep it up and free the camera:

   ```bash
   cd ~/SU-WaterCam
   venv/bin/python -c "from tools.lora_runtime_integration import set_parameter; set_parameter('hold_awake', True)"
   sudo systemctl stop ticktalk.service
   ```

2. Take a full-resolution frame, the size the capture workflow uses, the way the
   capture takes its NIR-OFF frame: IR-cut filter in (GPIO 21 low) so it is a
   normal color photo, a short wait for auto exposure and white balance to
   settle, then both locked for the shot. `tools/take_reference_photo.py` does
   this (`tools/field_setup.py` runs it for you). Don't use `rpicam-still` with
   default auto exposure: on some units it washes out completely (#357). If you
   need a manual still, add `--immediate` (`rpicam-still --immediate -n -o x.jpg`).

   ```bash
   ~/SU-WaterCam/venv/bin/python ~/SU-WaterCam/tools/take_reference_photo.py ~/reference.jpg
   ```

   Keep the 4:3 shape (the helper uses the capture's 2592x1944). A smaller 4:3
   size also works (the dashboard scales the calibration), but a 16:9 size is a
   cropped view: the dashboard then stretches the water map over it, and the
   water toward the edges is drawn off by a few percent. The photo has no lens
   correction, which is what the dashboard expects.

3. Copy it to your computer (`scp <hostname>:reference.jpg .` over Tailscale)
   and look at it: the view the camera will monitor, in focus.

4. Release the unit. `ticktalk` then runs a normal cycle and powers off:

   ```bash
   venv/bin/python -c "from tools.lora_runtime_integration import set_parameter; set_parameter('hold_awake', False)"
   sudo systemctl start ticktalk.service
   ```

5. On the dashboard, **Management**: select the unit and upload the photo
   under *Reference photo*. Uploading clears any saved projection points. Don't
   click new ones: the 4-point projection is only for a photo taken from
   somewhere other than the unit's camera.

6. If the unit has no camera calibration on the server yet, on the
   **Georeference** page select the unit, paste the contents of
   `config/camera_calibration.json` (`K`, `D`, `img_size`) into *Camera
   calibration*, and save.

Check the device panel: the note under the photo should say the water is
"drawn through the unit's lens calibration". If it says the overlay is
stretched, the calibration is missing or the photo's shape doesn't match it.

### 2.5 Final weatherproofing

Confirm all cable entries are sealed, connections to the solar panel are secure, and the case is fully closed before leaving the site.

---

## Before You Leave: Remote Verification

- **Readiness**: `sudo venv/bin/python tools/readiness_check.py --stage deployed --transport <site's>` has no FAIL.

- **Dashboard**: check for regular incoming readings at the expected
  `monitoring_frequency` cadence.
- **Reference photo** (2.4.2): uploaded, and the device panel's water
  projection says it is drawn through the unit's lens calibration.
- **Remote access**: `ssh <hostname>` over Tailscale (only works while the Pi is powered on per its WittyPi schedule
- **Remote Start**: if the system is in range of a LoRa gateway and connected to it you can send a remote start signal from the Chirpstack server or through the dashboard (the dashboard is still under development so it might have issues)
