#!/bin/bash
# One real ticktalk wake with the shutdown intercepted, then everything restored.
#
#   sudo tools/held_capture.sh [--ip] [--keep-schedule] OUT_DIR
#
# The capture workflow ends a wake by powering the Pi off (call_shutdown runs
# `doas /usr/sbin/shutdown -h now`). For a test wake at the bench or at
# installation (tools/field_setup.py, step "First capture"), a stand-in doas on
# ticktalk's PATH logs the call and exits 0 instead, so the unit stays up. Only
# power-off commands (shutdown, poweroff, reboot, halt) and the stand-in's own
# probe are intercepted; every other doas call (uhubctl powering USB for the
# cellular modem and GPS, for one) goes on to the real doas, so a held wake
# exercises the same paths as a real one. The
# drop-in, the stand-in and the test's settings in runtime_config.json are put
# back afterwards, whatever happens (trap). Results in OUT_DIR: runner.log, wake.journal,
# lora_daemon.journal, doas.log, captures.txt, lora_last_sent.before/.after,
# and result.json (written last: its presence means the run is over). The exit
# status is 0 only if result.json says "done".
#
# The config is changed and put back by tools/held_capture_config.py under the
# config lock. Only the test's own settings go back (iteration_count,
# iteration_boot_id, ip_upload.enabled); a setting a command changed during the
# run is kept, and logged.
#
# Each run starts from iteration_count 0 (in the test's runtime_config.json),
# so the wake takes its usual shutdown_iteration_limit captures. The count only
# starts over at a new boot, so without this a second held wake in the same boot
# (a bench test, or field_setup run again) stopped after its first capture.
#
# --ip tests the IP path: lora_daemon is stopped for the wake (and its link
# health cache cleared), so LoRa is unavailable and the wake sends over IP, with
# ip_upload.enabled on in the test's config. lora_daemon is started again
# afterwards. The run counts as failed if no IP upload went through.
#
# The wake writes ~/wittypi/schedule.wpi and arms the Witty Pi's next start-up
# (and shutdown) alarm, as a real wake does. On a bench unit that left a schedule
# a later reboot would arm (005 then powered off hourly), so by default both are
# put back as they were: schedule.wpi restored (or removed if there was none; the
# wake's copy is kept as OUT_DIR/schedule.wpi.from-wake) and both alarms set back.
# --keep-schedule leaves what the wake set: tools/field_setup.py uses it at
# installation, where that schedule is the one the unit should keep.
#
# Run as root (systemd drop-ins); ticktalk itself still runs as its service user.
set -u
MODE=lora
KEEP_SCHEDULE=0
OUT=
USAGE="usage: held_capture.sh [--ip] [--keep-schedule] OUT_DIR"
for arg in "$@"; do
  case $arg in
    --ip) MODE=ip ;;
    --keep-schedule) KEEP_SCHEDULE=1 ;;
    -*) echo "$USAGE" >&2; exit 2 ;;
    *) OUT=$arg ;;
  esac
done
[ -n "$OUT" ] || { echo "$USAGE" >&2; exit 2; }
REPO=${WATERCAM_REPO:-/home/pi/SU-WaterCam}
CFG=$REPO/runtime_config.json
CFG_TOOL="$(cd "$(dirname "$0")" && pwd)/held_capture_config.py"
# Overridable for the tests only
TEST=${HELD_CAPTURE_RUN_DIR:-/run/ticktalk-test}
DROPIN=${HELD_CAPTURE_DROPIN:-/etc/systemd/system/ticktalk.service.d/zz-no-shutdown-test.conf}
LORA_HEALTH=${HELD_CAPTURE_LORA_HEALTH:-/tmp/watercam-lora-health.json}
WITTYPI_DIR=${HELD_CAPTURE_WITTYPI_DIR:-/home/pi/wittypi}
REAL_DOAS=${HELD_CAPTURE_REAL_DOAS:-/usr/bin/doas}
ALARMS_SAVED=0
LORA_STOPPED=0
# A wake ends by asking for the power-off (call_shutdown, after its captures:
# about 2 min in the field, longer with a bench schedule); this is only the cap
MAX_S=${HELD_CAPTURE_MAX_S:-900}
# Seconds since boot: the cap and the journal window must not follow the wall clock, which the
# wake itself may step by a day or more (tools/transmit_ip.py correct_clock, #419)
UPTIME=${HELD_CAPTURE_UPTIME:-/proc/uptime}
mono() { local u; read -r u _ < "$UPTIME"; echo "${u%%.*}"; }

mkdir -p "$OUT"
exec >>"$OUT/runner.log" 2>&1
log() { echo "$(date +%T) $*"; }
# One Witty Pi utilities.sh function; i2cget/i2cset live in /usr/sbin
wp() { bash -c "PATH=\"\$PATH:/usr/sbin:/sbin\"; cd \"$WITTYPI_DIR\" && . ./utilities.sh >/dev/null 2>&1 && $1"; }
ALARM_RE='^[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]$'

restore_schedule() {
  local sched="$WITTYPI_DIR/schedule.wpi"
  if [ -f "$OUT/schedule.wpi.before" ]; then
    if ! cmp -s "$OUT/schedule.wpi.before" "$sched"; then
      [ -f "$sched" ] && cp -p "$sched" "$OUT/schedule.wpi.from-wake"
      cp -p "$OUT/schedule.wpi.before" "$sched"
      log "schedule.wpi put back as it was"
    fi
  elif [ -f "$OUT/schedule.wpi.absent" ] && [ -f "$sched" ]; then
    mv "$sched" "$OUT/schedule.wpi.from-wake"
    log "schedule.wpi removed (there was none before; the wake's copy is in $OUT)"
  fi
  [ "$ALARMS_SAVED" = 1 ] || return 0
  local kind v d h m sec
  for kind in startup shutdown; do
    v=$(cat "$OUT/alarm_$kind.before")
    if [ "$v" = "00 00:00:00" ]; then
      wp "clear_${kind}_time" >/dev/null 2>&1
    else
      read -r d h m sec <<<"${v//:/ }"
      wp "set_${kind}_time $((10#$d)) $((10#$h)) $((10#$m)) $((10#$sec))" >/dev/null 2>&1
    fi
  done
  log "Witty Pi alarms set back: startup $(wp get_startup_time 2>/dev/null), shutdown $(wp get_shutdown_time 2>/dev/null)"
}
STATUS=error
REASON="did not finish"

finish() {
  systemctl stop ticktalk 2>/dev/null
  [ "$KEEP_SCHEDULE" = 1 ] || restore_schedule
  if [ -f "$OUT/runtime_config.json.orig" ]; then
    if python3 -B "$CFG_TOOL" restore "$CFG" "$OUT"; then
      log "test settings put back in runtime_config.json"
    else
      STATUS=error; REASON="could not put the test settings in runtime_config.json back (the original is in runtime_config.json.orig)"
      log "$REASON"
    fi
  fi
  rm -f "$DROPIN"
  systemctl daemon-reload
  systemctl reset-failed ticktalk 2>/dev/null
  [ -f "$TEST/doas.log" ] && cp "$TEST/doas.log" "$OUT/"
  rm -rf "$TEST"
  if [ "$LORA_STOPPED" = 1 ]; then
    rm -f "$LORA_HEALTH"        # "daemon not running" isn't cached, but be sure
    systemctl start lora_daemon && log "lora_daemon started again"
  fi
  log "restored"
  printf '{"status": "%s", "reason": "%s", "mode": "%s", "finished": "%s"}\n' \
    "$STATUS" "$REASON" "$MODE" "$(date -Is)" > "$OUT/result.json.tmp"
  mv "$OUT/result.json.tmp" "$OUT/result.json"
  chown -R pi:pi "$OUT"
  [ "$STATUS" = done ] || exit 1   # exit in an EXIT trap sets the script's status
}
trap finish EXIT

if systemctl is-active -q ticktalk; then
  REASON="ticktalk is already running"; log "$REASON"; exit 1
fi
cp "$REPO/data/lora_last_sent.json" "$OUT/lora_last_sent.before" 2>/dev/null
ls -d "$REPO"/images/2* 2>/dev/null | sort > "$OUT/images.before"
if [ "$KEEP_SCHEDULE" = 0 ]; then
  if [ -f "$WITTYPI_DIR/schedule.wpi" ]; then
    cp -p "$WITTYPI_DIR/schedule.wpi" "$OUT/schedule.wpi.before"
  else
    touch "$OUT/schedule.wpi.absent"
  fi
  wp get_startup_time > "$OUT/alarm_startup.before" 2>/dev/null
  wp get_shutdown_time > "$OUT/alarm_shutdown.before" 2>/dev/null
  if grep -qE "$ALARM_RE" "$OUT/alarm_startup.before" && grep -qE "$ALARM_RE" "$OUT/alarm_shutdown.before"; then
    ALARMS_SAVED=1
    log "saved: schedule.wpi ($([ -f "$OUT/schedule.wpi.before" ] && echo present || echo none)), alarms startup $(cat "$OUT/alarm_startup.before"), shutdown $(cat "$OUT/alarm_shutdown.before")"
  else
    log "could not read the Witty Pi alarms; they won't be set back (schedule.wpi will be)"
  fi
fi

# The test's settings (the original is saved in $OUT and put back in finish())
if ! python3 -B "$CFG_TOOL" apply "$CFG" "$MODE" "$OUT"; then
  REASON="could not write the test settings to runtime_config.json"; log "$REASON"; exit 1
fi
if [ "$MODE" = ip ]; then
  log "test settings: iteration_count 0, ip_upload on"
else
  log "test settings: iteration_count 0"
fi

if [ "$MODE" = ip ]; then
  if systemctl is-active -q lora_daemon; then
    systemctl stop lora_daemon && LORA_STOPPED=1
  fi
  rm -f "$LORA_HEALTH"
  log "LoRa off for this wake (lora_daemon stopped)"
fi

mkdir -p "$TEST/bin"
cat > "$TEST/bin/doas" <<EOF
#!/bin/sh
# Power-off commands and the probe stop here; everything else runs for real
case "\$1" in
  shutdown|*/shutdown|poweroff|*/poweroff|reboot|*/reboot|halt|*/halt|/bin/true)
    echo "\$(date +%T) TEST-DOAS intercepted: \$*" >> "$TEST/doas.log"
    exit 0 ;;
esac
echo "\$(date +%T) TEST-DOAS passed through: \$*" >> "$TEST/doas.log"
exec "$REAL_DOAS" "\$@"
EOF
chmod 755 "$TEST/bin/doas"; chmod 777 "$TEST"
mkdir -p "$(dirname "$DROPIN")"
cat > "$DROPIN" <<EOF
[Service]
Environment=PATH=$TEST/bin:$REPO/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
Restart=no
EOF
systemctl daemon-reload

# The stand-in must be what ticktalk's doas resolves to, or the wake powers off
systemd-run --wait -q -p User=pi -p "Environment=PATH=$TEST/bin:/usr/bin:/bin" \
  "$REPO/venv/bin/python" -c 'from subprocess import call; call(["doas", "/bin/true", "probe"])'
if ! grep -q probe "$TEST/doas.log" 2>/dev/null; then
  REASON="the shutdown stand-in did not work, so no wake was run"; log "$REASON"; exit 1
fi
log "doas probe ok"

# The journal from here on, by cursor: --since a wall-clock time misses or repeats lines once the
# wake steps the clock (and the IP check below counts "IP uplink OK" lines)
t0=$(date '+%Y-%m-%d %H:%M:%S')
cursor=$(journalctl -n 0 --show-cursor --no-pager 2>/dev/null | sed -n 's/^-- cursor: //p' | tail -1)
log "ticktalk start"
systemctl start --no-block ticktalk
sleep "${HELD_CAPTURE_SETTLE_S:-5}"
end=$(( $(mono) + MAX_S ))
ended() { grep -q "shutdown" "$TEST/doas.log" 2>/dev/null; }
while systemctl is-active -q ticktalk && ! ended && [ "$(mono)" -lt "$end" ]; do sleep 1; done
if ended; then
  # The wake asked for its power-off: its normal end. Let it finish writing.
  log "shutdown requested (intercepted)"
  for _ in $(seq 10); do systemctl is-active -q ticktalk || break; sleep 1; done
  systemctl stop ticktalk
  STATUS=done; REASON=""
elif systemctl is-active -q ticktalk; then
  log "still running after $MAX_S s, stopping"; systemctl stop ticktalk
  REASON="the wake was still running after $MAX_S s and was stopped"
else
  STATUS=done; REASON=""
fi
log "ticktalk ended"
if [ -n "$cursor" ]; then since=(--after-cursor "$cursor"); else since=(--since "$t0"); fi
journalctl -u ticktalk "${since[@]}" --no-pager -o short-unix > "$OUT/wake.journal"
journalctl -u lora_daemon "${since[@]}" --no-pager -o short-unix > "$OUT/lora_daemon.journal"
cp "$REPO/data/lora_last_sent.json" "$OUT/lora_last_sent.after" 2>/dev/null
ls -d "$REPO"/images/2* 2>/dev/null | sort > "$OUT/images.after"
comm -13 "$OUT/images.before" "$OUT/images.after" > "$OUT/captures.txt"
if [ "$MODE" = ip ] && [ "$STATUS" = done ]; then
  n=$(grep -c "IP uplink OK" "$OUT/wake.journal")
  log "IP uploads delivered: $n"
  if [ "$n" -eq 0 ]; then
    STATUS=error; REASON="no IP upload was delivered with LoRa off"
  fi
fi
