"""A command that could not be applied now is not acked, so the server's resend applies it (#402).

"Could not apply now" (a config lock held past its timeout, an OSError writing a
file, a part that raised) is told apart from "refused" (out of range, not a
raise) by config_io.watch_not_saved(); tools/transmit_ip.apply_command_frame
neither records nor acks such a frame.
"""
import json
import os
import threading
from datetime import datetime
from unittest.mock import patch

import pytest

from tools import command_log
from tools import config_io
from tools import recovery_boot as rb
from tools import schedule_control as sc
from tools import transmit_ip as tip
from tools.lora_handler_concurrent import LoRaHandler


@pytest.fixture(autouse=True)
def _command_log_files(monkeypatch, tmp_path):
    monkeypatch.setattr(command_log, "APPLIED_FILE", str(tmp_path / "applied_commands.json"))
    monkeypatch.setattr(command_log, "PENDING_ACKS_FILE", str(tmp_path / "pending_acks.json"))


@pytest.fixture
def config(monkeypatch, tmp_path):
    """runtime_config.json for the data cap, with a short lock timeout."""
    path = tmp_path / "runtime_config.json"
    path.write_text(json.dumps({"ip_upload": {"cellular_data_cap_mb": 450}}))
    monkeypatch.setattr(tip, "_DEFAULT_CONFIG_PATH", str(path))
    monkeypatch.setattr(config_io, "LOCK_TIMEOUT_S", 0.2)
    return path


class _HeldLock:
    """Another writer holding the config's lock (a separate open file: flock blocks)."""

    def __init__(self, path):
        self.path = str(path)

    def __enter__(self):
        import fcntl
        self.fd = os.open(self.path + ".lock", os.O_CREAT | os.O_RDWR, 0o666)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


def _apply(frame_hex, set_param_fn=lambda k, v: True):
    return tip.apply_command_frame(bytes.fromhex(frame_hex),
                                   lambda parts: tip.apply_downlink_command({"parts": parts}, set_param_fn))


def _cap(config):
    return json.loads(config.read_text())["ip_upload"]["cellular_data_cap_mb"]


# ── config_io.watch_not_saved ────────────────────────────────────────────────

class TestWatchNotSaved:
    def test_lock_timeout_is_noted_even_when_caught(self, config):
        with _HeldLock(config), config_io.watch_not_saved() as errors:
            try:
                with config_io.locked(str(config)):
                    pass
            except config_io.ConfigLockTimeout:
                pass
        assert len(errors) == 1 and isinstance(errors[0], config_io.ConfigLockTimeout)

    def test_failed_write_is_noted(self, tmp_path):
        with config_io.watch_not_saved() as errors:
            with pytest.raises(OSError):
                config_io.write_json(str(tmp_path / "missing_dir" / "x.json"), {})
        assert len(errors) == 1 and isinstance(errors[0], OSError)

    def test_good_write_notes_nothing_and_no_watch_is_harmless(self, tmp_path):
        with config_io.watch_not_saved() as errors:
            config_io.write_json(str(tmp_path / "x.json"), {"a": 1})
        assert errors == []
        config_io.note_not_saved(OSError("no watch"))           # no watch: ignored

    def test_nested_watch_reports_to_the_outer(self):
        with config_io.watch_not_saved() as outer:
            with config_io.watch_not_saved() as inner:
                config_io.note_not_saved(OSError("x"))
            assert len(inner) == 1
        assert len(outer) == 1

    def test_other_threads_are_not_watched(self):
        with config_io.watch_not_saved() as errors:
            t = threading.Thread(target=config_io.note_not_saved, args=(OSError("other thread"),))
            t.start()
            t.join()
        assert errors == []


# ── the issue's case: 1C 9C with the config lock held ────────────────────────

class TestDataCapRetry:
    FRAME = "071c9c02"      # seq 7: a SIM of 2 x 500 MB -> 900 MB

    def test_lock_timeout_is_not_recorded_and_not_acked(self, config):
        with _HeldLock(config):
            r = _apply(self.FRAME)
        assert r["retry"] is True and r["result"] is None
        assert command_log.seen(bytes.fromhex(self.FRAME)) is None
        assert _cap(config) == 450

    def test_the_resend_applies_it(self, config):
        with _HeldLock(config):
            _apply(self.FRAME)
        again = _apply(self.FRAME)
        assert again["retry"] is False and again["duplicate"] is False and again["result"] == command_log.APPLIED
        assert _cap(config) == 900
        assert command_log.seen(bytes.fromhex(self.FRAME)) == command_log.APPLIED

    def test_not_a_raise_is_still_rejected_and_recorded(self, config):
        r = _apply("081c9c01")       # 1 block = 450 MB: not a raise
        assert r["retry"] is False and r["result"] == command_log.REJECTED
        assert command_log.seen(bytes.fromhex("081c9c01")) == command_log.REJECTED


# ── other dispatcher branches ────────────────────────────────────────────────

class TestOtherBranches:
    def test_parameter_not_saved_is_retried(self, config):
        def set_param(key, value):      # LoRaRuntimeManager.set_parameter's path: save fails, False
            try:
                with config_io.locked(str(config)):
                    pass
            except config_io.ConfigLockTimeout:
                return False
            return True
        with _HeldLock(config):
            r = _apply("09109032", set_param)
        assert r["retry"] is True and r["result"] is None
        assert command_log.seen(bytes.fromhex("09109032")) is None

    def test_parameter_refused_is_rejected(self):
        r = _apply("0a109032", lambda k, v: False)
        assert r["retry"] is False and r["result"] == command_log.REJECTED

    def test_part_that_raises_is_retried(self):
        with patch("tools.gps_window.request", side_effect=OSError("read-only file system")):
            r = _apply("0b1999")
        assert r["retry"] is True and r["result"] is None
        assert command_log.seen(bytes.fromhex("0b1999")) is None

    def test_schedule_arm_oserror_is_retried(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rb, "log_to_wittypi", lambda *a: None)
        now = datetime(2026, 10, 22, 12, 30)

        def arm(_t):
            raise OSError("I2C bus busy")
        with config_io.watch_not_saved() as errors:
            ok, msg = sc.apply(sc.Schedule(8 * 60, 16 * 60, 120, 15), wittypi_dir=str(tmp_path), now=now,
                               arm=arm, set_param=lambda k, v: None, clock=lambda: now.timestamp())
        assert not ok and len(errors) == 1

    def test_schedule_with_no_wake_is_refused_not_retried(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rb, "log_to_wittypi", lambda *a: None)
        monkeypatch.setattr(rb, "next_on_start", lambda *a: None)
        now = datetime(2026, 10, 22, 12, 30)
        with config_io.watch_not_saved() as errors:
            ok, _ = sc.apply(sc.Schedule(8 * 60, 16 * 60, 120, 15), wittypi_dir=str(tmp_path), now=now,
                             arm=lambda t: None, set_param=lambda k, v: None, clock=lambda: now.timestamp())
        assert not ok and errors == []


# ── IP: no ack for a retry; the other commands are still acked ───────────────

def test_ip_reply_acks_only_the_commands_applied(config):
    acks = []
    reply = {"success": True, "commands": [{"id": 1, "frame": "071c9c02"}, {"id": 2, "frame": "08109032"}]}
    with _HeldLock(config):
        tip.handle_downlink_reply(reply, set_param_fn=lambda k, v: None, ack_fn=acks.extend)
    assert acks == [{"id": 2, "result": command_log.APPLIED}]


# ── LoRa: no reply for a retry; a refused parameter is acked as rejected ─────

@pytest.fixture
def handler(tmp_path):
    h = LoRaHandler.__new__(LoRaHandler)
    h.config, h.config_file = {}, str(tmp_path / "c.json")
    h.runtime_callback = h.config.__setitem__
    with patch.object(LoRaHandler, "_reply_with_status") as reply:
        h.reply = reply
        yield h


def test_lora_retry_sends_no_ack_and_the_resend_is_acked(handler, config):
    with _HeldLock(config):
        handler.decode("071c9c02")
    handler.reply.assert_not_called()
    handler.decode("071c9c02")
    handler.reply.assert_called_once_with(ack=(7, command_log.APPLIED))
    assert _cap(config) == 900


def test_lora_refused_parameter_is_acked_as_rejected(handler):
    handler.runtime_callback = lambda k, v: False        # set_parameter refused it
    handler.decode("0c109032")
    handler.reply.assert_called_once_with(ack=(12, command_log.REJECTED))


def test_lora_callback_returning_nothing_counts_as_stored(handler):
    handler.decode("0d109032")
    handler.reply.assert_called_once_with(ack=(13, command_log.APPLIED))


def test_lora_remote_debug_not_queued_is_retried(handler):
    with patch("tools.remote_debug.request", side_effect=OSError("no space left on device")):
        handler.decode("0e189803")
    handler.reply.assert_not_called()
    assert command_log.seen(bytes.fromhex("0e189803")) is None
