"""write_capture_time: two captures in the same second get different IDs."""

from tools import capture_time as ct


def _new(tmp_path, name):
    d = tmp_path / name
    d.mkdir()
    return str(d)


def test_same_second_gets_next_free_second(tmp_path):
    a = ct.write_capture_time(_new(tmp_path, "20261208-170000"), 1000.2)
    b = ct.write_capture_time(_new(tmp_path, "20261208-170000-2"), 1000.7)
    c = ct.write_capture_time(_new(tmp_path, "20261208-170001"), 1001.1)
    assert (a, b, c) == (1000, 1001, 1002)
    assert ct.capture_time(str(tmp_path / "20261208-170000-2")) == 1001


def test_later_capture_keeps_its_own_time(tmp_path):
    ct.write_capture_time(_new(tmp_path, "a"), 1000)
    assert ct.write_capture_time(_new(tmp_path, "b"), 1030) == 1030


def test_clock_set_back_uses_plain_time(tmp_path):
    ct.write_capture_time(_new(tmp_path, "a"), 100_000)
    assert ct.write_capture_time(_new(tmp_path, "b"), 1000) == 1000


def test_lock_trouble_does_not_block_capture(tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "_unique", lambda *a: (_ for _ in ()).throw(TimeoutError()))
    assert ct.write_capture_time(_new(tmp_path, "a"), 1000) == 1000


def test_bump_limit_is_max_bump_s(tmp_path):
    ct.write_capture_time(_new(tmp_path, "a"), 1000 + ct.MAX_BUMP_S)
    assert ct.write_capture_time(_new(tmp_path, "b"), 1000) == 1001 + ct.MAX_BUMP_S
    ct.write_capture_time(_new(tmp_path / "b", "c"), 1001 + ct.MAX_BUMP_S)   # own parent
    assert ct.write_capture_time(_new(tmp_path / "b", "d"), 1000) == 1000


def test_unwritable_lock_warns_and_uses_plain_time(tmp_path, capsys):
    lock = tmp_path / (ct.LAST_FILENAME + ".lock")
    lock.write_text("")
    lock.chmod(0o444)
    d = _new(tmp_path, "a")
    assert ct.write_capture_time(d, 1000) == 1000
    assert ct.capture_time(d) == 1000
    assert "not checked for repeats" in capsys.readouterr().out
