"""tools/timezone_setting.py: the wanted zone and the OS zone, read only."""
import subprocess

from tools import timezone_setting as tz


def _run(out, rc=0):
    return lambda argv, timeout=10: subprocess.CompletedProcess(argv, rc, out, "")


def test_names():
    for good in ("America/New_York", "Etc/UTC", "UTC", "America/Argentina/Buenos_Aires", "Etc/GMT+5"):
        assert tz.valid_name(good), good
    for bad in ("", "../etc/passwd", "America/../../x", "/etc/localtime", "a b", None, "America/New_York\nx"):
        assert not tz.valid_name(bad), bad


def test_known_zone_needs_a_zone_file(tmp_path):
    (tmp_path / "America").mkdir()
    (tmp_path / "America/New_York").write_text("TZif")
    assert tz.known_zone("America/New_York", str(tmp_path))
    assert not tz.known_zone("America/Chicago", str(tmp_path))
    assert not tz.known_zone("America", str(tmp_path))          # a directory


def test_wanted_zone(tmp_path):
    f = tmp_path / "timezone"
    assert tz.wanted_zone(str(f)) is None
    f.write_text("America/New_York\n")
    assert tz.wanted_zone(str(f)) == "America/New_York"
    f.write_text("rm -rf /\n")
    assert tz.wanted_zone(str(f)) is None


def test_current_zone_from_timedatectl_else_the_localtime_link(tmp_path):
    link = tmp_path / "localtime"
    assert tz.current_zone(_run("America/New_York\n"), str(link)) == "America/New_York"
    assert tz.current_zone(_run("", 1), str(link)) is None
    link.symlink_to("/usr/share/zoneinfo/America/Chicago")
    assert tz.current_zone(_run("", 1), str(link)) == "America/Chicago"
    assert tz.current_zone(_run("-bad zone\n"), str(link)) == "America/Chicago"


def test_report_and_exit_codes(tmp_path, monkeypatch):
    f = tmp_path / "timezone"
    r = tz.report(_run("Etc/UTC\n"), str(f), str(tmp_path / "none"), now=0)
    assert r["match"] is None and "no wanted zone" in tz.describe(r)
    f.write_text("America/New_York\n")
    r = tz.report(_run("Etc/UTC\n"), str(f), str(tmp_path / "none"), now=0)
    assert r["match"] is False and "wanted zone is America/New_York" in tz.describe(r)
    r = tz.report(_run("America/New_York\n"), str(f), str(tmp_path / "none"), now=0)
    assert r["match"] is True and isinstance(r["utc_offset_min"], int)
    for match, code in ((True, 0), (False, 1), (None, 2)):
        monkeypatch.setattr(tz, "report", lambda match=match: {"zone": "Etc/UTC", "wanted": "Etc/UTC",
                                                                "utc_offset_min": 0, "match": match})
        assert tz.main([]) == code


def test_describe_shows_the_offset():
    assert "UTC-05:00" in tz.describe({"zone": "America/New_York", "wanted": "America/New_York",
                                       "utc_offset_min": -300, "match": True})
    assert "UTC+05:30" in tz.describe({"zone": "Asia/Kolkata", "wanted": None, "utc_offset_min": 330, "match": None})


def test_the_offset_is_the_reported_zone_s_not_the_process_s(monkeypatch):
    # Review of 357ef57: a TZ variable in the environment must not change the reported offset
    import datetime as dt
    winter = dt.datetime(2026, 12, 11, 12, tzinfo=dt.timezone.utc).timestamp()
    summer = dt.datetime(2026, 7, 1, 12, tzinfo=dt.timezone.utc).timestamp()
    monkeypatch.setenv("TZ", "UTC")
    import time
    time.tzset()
    try:
        assert tz.utc_offset_min(winter, "America/New_York") == -300
        assert tz.utc_offset_min(summer, "America/New_York") == -240
        assert tz.utc_offset_min(winter, "Asia/Kolkata") == 330
        assert tz.utc_offset_min(winter, "Not/AZone") == 0          # falls back to the process (UTC here)
        r = tz.report(_run("America/New_York\n"), "/nonexistent", "/nonexistent", now=winter)
        assert r["utc_offset_min"] == -300
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
