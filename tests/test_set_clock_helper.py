"""config/watercam-set-clock: the RTC is written before the system clock, and a failure
part way puts the RTC back on the (unchanged) system clock, so the two clocks agree and the
callers, which re-arm the Witty Pi alarms only after a success, are right not to
(v2026.12.1 review). Runs the script with stand-ins for date -s and i2cset."""
import os
import shutil
import subprocess

import pytest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "config", "watercam-set-clock")
PATH_LINE = "export PATH=/usr/sbin:/usr/bin:/sbin:/bin"
SOURCE_FILE = "/run/watercam-time-source"

NEW = 1794287896          # 2026-11-10 05:18:16 UTC: the time the helper is asked to set
OLD = 1794201496          # one day earlier: the system clock before the step


def bcd(n):
    return n // 10 * 16 + n % 10


def rtc_values(ts):
    """Register -> BCD value, as the Witty Pi gets them for `ts` in UTC (TZ=UTC below)."""
    real_date = shutil.which("date")
    fields = subprocess.run([real_date, "-u", "-d", f"@{ts}", "+%S %M %H %d %u %m %y"],
                            capture_output=True, text=True, check=True).stdout.split()
    return {58 + i: bcd(int(f)) for i, f in enumerate(fields)}


@pytest.fixture
def helper(tmp_path):
    real_date = shutil.which("date")
    assert real_date
    fake = tmp_path / "bin"
    fake.mkdir()
    log = tmp_path / "log"
    (fake / "date").write_text(f"""#!/bin/bash
for a in "$@"; do
  if [ "$a" = -s ]; then echo "date-set $*" >> "{log}"; exit "${{DATE_SET_RC:-0}}"; fi
done
if [ "$*" = "+%s" ]; then echo {OLD}; exit 0; fi
if [ -n "${{DATE_FIELD_FAIL:-}}" ] && [ "${{@: -1}}" = "$DATE_FIELD_FAIL" ]; then exit 1; fi
exec "{real_date}" "$@"
""")
    # Fails at register FAIL_AT the first time only (the put-back then works), or every
    # time with FAIL_ALWAYS
    (fake / "i2cset").write_text(f"""#!/bin/bash
if [ -n "${{FAIL_AT:-}}" ] && [ "$4" = "$FAIL_AT" ]; then
  if [ -n "${{FAIL_ALWAYS:-}}" ] || [ ! -e "{tmp_path}/failed" ]; then
    touch "{tmp_path}/failed"; echo "i2c-fail $4" >> "{log}"; exit 1
  fi
fi
echo "i2c $4 $5" >> "{log}"
""")
    for f in fake.iterdir():
        f.chmod(0o755)
    text = open(SCRIPT).read()
    assert PATH_LINE in text and SOURCE_FILE in text
    source_file = tmp_path / "source"
    script = tmp_path / "watercam-set-clock"
    script.write_text(text.replace(PATH_LINE, f"export PATH={fake}:/usr/sbin:/usr/bin:/sbin:/bin")
                      .replace(SOURCE_FILE, str(source_file)))

    def run(ts=NEW, source_path=None, **env):
        if source_path is not None:
            script.write_text(script.read_text().replace(str(source_file), source_path))
        if log.exists():
            log.unlink()
        r = subprocess.run(["bash", str(script), str(ts), "gps"], capture_output=True, text=True,
                           env={"TZ": "UTC", "PATH": os.environ["PATH"], **env})
        lines = log.read_text().splitlines() if log.exists() else []
        return r, lines, source_file

    return run


def rtc_after(lines):
    """The value each register holds after the run (the last write to it)."""
    regs = {}
    for line in lines:
        if line.startswith("i2c "):
            _, reg, val = line.split()
            regs[int(reg)] = int(val)
    return regs


def test_rtc_is_written_before_the_system_clock(helper):
    r, lines, source = helper()
    assert r.returncode == 0, r.stderr
    assert [line.split()[0] for line in lines] == ["i2c"] * 7 + ["date-set"]
    assert rtc_after(lines) == rtc_values(NEW)
    assert source.read_text().strip() == "gps"


def test_an_i2c_error_part_way_leaves_the_system_clock_and_puts_the_rtc_back(helper):
    r, lines, source = helper(FAIL_AT="61")
    assert r.returncode == 1, (r.returncode, r.stderr)     # never 2: callers retry on 2
    assert not any(line.startswith("date-set") for line in lines)
    assert rtc_after(lines) == rtc_values(OLD)              # the RTC agrees with the old clock
    assert "clock not changed" in r.stderr
    assert not source.exists()


def test_a_failed_system_clock_set_puts_the_rtc_back(helper):
    r, lines, _ = helper(DATE_SET_RC="1")
    assert r.returncode == 1, (r.returncode, r.stderr)
    assert rtc_after(lines) == rtc_values(OLD)
    assert "RTC put back" in r.stderr


def test_a_failed_put_back_is_reported(helper):
    r, lines, _ = helper(FAIL_AT="60", FAIL_ALWAYS="1")
    assert r.returncode == 1
    assert not any(line.startswith("date-set") for line in lines)
    assert "putting the RTC back failed too" in r.stderr


def test_a_field_date_cannot_give_writes_nothing(helper):
    # Without the check, i2cset would get "" as the value (which i2c-tools 4.4 accepts) and
    # the step could report success with that RTC field wrong
    r, lines, _ = helper(DATE_FIELD_FAIL="+%d")
    assert r.returncode == 1, (r.returncode, r.stderr)
    assert not any(line.startswith(("i2c ", "date-set")) for line in lines)


def test_an_unwritable_source_file_does_not_fail_a_done_step(helper, tmp_path):
    r, lines, _ = helper(source_path=str(tmp_path / "no-such-dir" / "source"))
    assert r.returncode == 0, r.stderr
    assert lines[-1].startswith("date-set")
    assert "could not record the time source" in r.stderr
