"""Unit tests for IP downlink command dispatch.

Tests ``tools.transmit_ip.apply_downlink_command`` in isolation — no server,
no runtime config file, no hardware.  A simple dict accumulator is passed as
``set_param_fn`` so every test can inspect exactly what parameters were written.

Run with:
    python tests/test_ip_command_handling.py
or:
    pytest tests/test_ip_command_handling.py -v
"""

from __future__ import annotations

import struct
import sys
import os
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tools.transmit_ip import apply_downlink_command


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _accumulator():
    """Return (store dict, set_param callable) pair for capturing applied params."""
    store: dict = {}

    def _set(key, value):
        store[key] = value

    return store, _set


def _cmd(*parts: tuple[str, bytes]) -> dict:
    """Build a minimal command dict from (code, payload_bytes) tuples."""
    return {
        "parts": [
            {"code": code, "payload_hex": payload.hex()}
            for code, payload in parts
        ],
    }


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------

class TestAreaThreshold(unittest.TestCase):
    """10 90 — area_threshold_pct: direct u8 value."""

    def test_applies_value(self):
        store, fn = _accumulator()
        result = apply_downlink_command(_cmd(("10 90", struct.pack("B", 25))), fn)
        self.assertEqual(store["area_threshold"], 25)
        self.assertIn("area_threshold=25%", result["applied"])
        self.assertEqual(result["skipped"], [])

    def test_zero_value(self):
        store, fn = _accumulator()
        apply_downlink_command(_cmd(("10 90", struct.pack("B", 0))), fn)
        self.assertEqual(store["area_threshold"], 0)

    def test_rejected_value_is_skipped(self):
        # set_parameter returns False for a value outside _PARAM_RANGES (0-100)
        result = apply_downlink_command(_cmd(("10 90", struct.pack("B", 255))),
                                        lambda name, value: False)
        self.assertEqual(result["applied"], [])
        self.assertIn("10 90", result["skipped"])

    def test_wrong_payload_length_skipped(self):
        store, fn = _accumulator()
        result = apply_downlink_command(_cmd(("10 90", b"\x00\x00")), fn)  # 2 bytes, expected 1
        self.assertNotIn("area_threshold", store)
        self.assertIn("10 90", result["skipped"])


class TestStageThreshold(unittest.TestCase):
    """11 91 — stage_threshold_cm: u16 big-endian."""

    def test_rejected_value_is_skipped(self):
        result = apply_downlink_command(_cmd(("11 91", struct.pack(">H", 60000))),
                                        lambda name, value: False)
        self.assertEqual(result["applied"], [])
        self.assertIn("11 91", result["skipped"])

    def test_applies_value(self):
        store, fn = _accumulator()
        result = apply_downlink_command(_cmd(("11 91", struct.pack(">H", 150))), fn)
        self.assertEqual(store["stage_threshold"], 150)
        self.assertIn("stage_threshold=150cm", result["applied"])

    def test_large_value(self):
        store, fn = _accumulator()
        apply_downlink_command(_cmd(("11 91", struct.pack(">H", 65535))), fn)
        self.assertEqual(store["stage_threshold"], 65535)

    def test_wrong_payload_length_skipped(self):
        store, fn = _accumulator()
        result = apply_downlink_command(_cmd(("11 91", b"\x00")), fn)  # 1 byte, expected 2
        self.assertNotIn("stage_threshold", store)
        self.assertIn("11 91", result["skipped"])


class TestMonitoringFrequencyRemoved(unittest.TestCase):
    """12 92 is gone: the wake schedule (15 95, tests/test_schedule_control.py) replaced it."""

    def test_12_92_is_unrecognized(self):
        store, fn = _accumulator()
        result = apply_downlink_command(_cmd(("12 92", struct.pack(">H", 360))), fn)
        self.assertEqual(store, {})
        self.assertIn("12 92", result["skipped"])


class TestEmergencyFrequency(unittest.TestCase):
    """13 93 - emergency capture interval: u8 minutes, 1-240."""

    def test_applies_minutes(self):
        for mins in (1, 10, 240):
            with self.subTest(mins=mins):
                store, fn = _accumulator()
                apply_downlink_command(_cmd(("13 93", struct.pack("B", mins))), fn)
                self.assertEqual(store["emergency_frequency"], mins)

    def test_out_of_range_skipped(self):
        for mins in (0, 241, 255):
            with self.subTest(mins=mins):
                store, fn = _accumulator()
                result = apply_downlink_command(_cmd(("13 93", struct.pack("B", mins))), fn)
                self.assertNotIn("emergency_frequency", store)
                self.assertIn("13 93", result["skipped"])


class TestFloodCodeFrequency(unittest.TestCase):
    """14 94 - flood-code interval: u8 minutes, 1-240."""

    def test_applies_minutes(self):
        for mins in (1, 30, 240):
            with self.subTest(mins=mins):
                store, fn = _accumulator()
                apply_downlink_command(_cmd(("14 94", struct.pack("B", mins))), fn)
                self.assertEqual(store["neighborhood_emergency_frequency"], mins)

    def test_out_of_range_skipped(self):
        for mins in (0, 241):
            with self.subTest(mins=mins):
                store, fn = _accumulator()
                result = apply_downlink_command(_cmd(("14 94", struct.pack("B", mins))), fn)
                self.assertNotIn("neighborhood_emergency_frequency", store)
                self.assertIn("14 94", result["skipped"])


class TestAudioRecordingEnabled(unittest.TestCase):
    """16 96 — audio_recording_enabled: direct u8 bool (0/1)."""

    def test_enable(self):
        store, fn = _accumulator()
        result = apply_downlink_command(_cmd(("16 96", struct.pack("B", 1))), fn)
        self.assertEqual(store["audio_recording_enabled"], True)
        self.assertIn("audio_recording_enabled=True", result["applied"])
        self.assertEqual(result["skipped"], [])

    def test_disable(self):
        store, fn = _accumulator()
        apply_downlink_command(_cmd(("16 96", struct.pack("B", 0))), fn)
        self.assertEqual(store["audio_recording_enabled"], False)

    def test_wrong_payload_length_skipped(self):
        store, fn = _accumulator()
        result = apply_downlink_command(_cmd(("16 96", b"\x00\x00")), fn)  # 2 bytes, expected 1
        self.assertNotIn("audio_recording_enabled", store)
        self.assertIn("16 96", result["skipped"])


class TestMultiPartCommand(unittest.TestCase):
    """A single command dict may carry multiple parts."""

    def test_two_parts_both_applied(self):
        store, fn = _accumulator()
        cmd = _cmd(
            ("10 90", struct.pack("B", 30)),
            ("11 91", struct.pack(">H", 200)),
        )
        result = apply_downlink_command(cmd, fn)
        self.assertEqual(store["area_threshold"], 30)
        self.assertEqual(store["stage_threshold"], 200)
        self.assertEqual(len(result["applied"]), 2)
        self.assertEqual(result["skipped"], [])

    def test_mixed_valid_and_unknown(self):
        store, fn = _accumulator()
        cmd = {
            "parts": [
                {"code": "10 90", "payload_hex": struct.pack("B", 15).hex()},
                {"code": "FF FF", "payload_hex": "deadbeef"},
            ],
        }
        result = apply_downlink_command(cmd, fn)
        self.assertEqual(store["area_threshold"], 15)
        self.assertEqual(len(result["applied"]), 1)
        self.assertIn("FF FF", result["skipped"])


class TestMalformedInput(unittest.TestCase):
    """Edge cases: bad payloads, missing fields, wrong types."""

    def test_empty_parts_list(self):
        store, fn = _accumulator()
        result = apply_downlink_command({"parts": []}, fn)
        self.assertEqual(store, {})
        self.assertEqual(result["applied"], [])
        self.assertEqual(result["skipped"], [])

    def test_missing_parts_field(self):
        store, fn = _accumulator()
        result = apply_downlink_command({}, fn)
        self.assertEqual(result["applied"], [])

    def test_parts_not_a_list(self):
        store, fn = _accumulator()
        result = apply_downlink_command({"parts": "bad"}, fn)
        self.assertEqual(result["applied"], [])

    def test_part_not_a_dict(self):
        store, fn = _accumulator()
        result = apply_downlink_command({"parts": ["notadict"]}, fn)
        self.assertEqual(result["applied"], [])
        self.assertEqual(len(result["skipped"]), 1)

    def test_invalid_hex_payload(self):
        store, fn = _accumulator()
        result = apply_downlink_command(
            {"parts": [{"code": "10 90", "payload_hex": "ZZ"}]},
            fn,
        )
        self.assertNotIn("area_threshold", store)
        self.assertIn("10 90", result["skipped"])

    def test_set_param_called_once_per_valid_part(self):
        calls = []
        result = apply_downlink_command(
            _cmd(
                ("10 90", struct.pack("B", 5)),
                ("13 93", struct.pack("B", 5)),
            ),
            lambda k, v: calls.append((k, v)),
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ("area_threshold", 5))
        self.assertEqual(calls[1], ("emergency_frequency", 5))


class TestEmergencyMode(unittest.TestCase):
    """The API sends these as command frames (see test_command_acks.py)."""

    def test_bare_code_21_is_unknown(self):
        store, setp = _accumulator()
        result = apply_downlink_command(_cmd(("21", b"")), setp)
        self.assertEqual(store, {})
        self.assertEqual(result["skipped"], ["21"])

    def test_code_9999_turns_emergency_off(self):
        store, setp = _accumulator()
        apply_downlink_command(_cmd(("99 99", b"")), setp)
        self.assertEqual(store, {"emergency_mode": False})

    def test_emergency_codes_take_no_payload(self):
        store, setp = _accumulator()
        result = apply_downlink_command(_cmd(("21 91", b""), ("99 99", b"\x00")), setp)
        self.assertEqual(store, {})
        self.assertEqual(result["skipped"], ["21 91", "99 99"])

    def test_old_api_part_without_a_code_is_skipped(self):
        # What the API queued before: {"name": "emergency_mode", "enable": True}
        store, setp = _accumulator()
        apply_downlink_command({"parts": [{"name": "emergency_mode", "enable": True}]}, setp)
        self.assertEqual(store, {})

    def test_tlv_21_00_is_not_an_emergency(self):
        store, setp = _accumulator()
        apply_downlink_command(_cmd(("21 00", b"")), setp)
        self.assertEqual(store, {})


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main(verbosity=2)


def test_21_91_turns_emergency_on_for_hh_hours():
    """IP downlink 21 91 HH: emergency on, duration HH hours from now."""
    import time as _time
    from tools.transmit_ip import apply_downlink_command
    calls = {}
    r = apply_downlink_command({"parts": [{"code": "21 91", "payload_hex": "0c"}]},
                               lambda k, v: calls.__setitem__(k, v))
    assert calls["emergency_max_hours"] == 12 and calls["emergency_mode"] is True
    assert abs(calls["emergency_since"] - _time.time()) < 5
    assert r["applied"] == ["emergency_mode=True(12h)"]


def test_downlink_1c_9c_raises_the_data_cap(tmp_path, monkeypatch):
    import json
    from tools import transmit_ip as ti
    cfg = tmp_path / "runtime_config.json"
    cfg.write_text(json.dumps({"ip_upload": {}}))
    monkeypatch.setattr(ti, "_DEFAULT_CONFIG_PATH", str(cfg))
    parts = ti.parse_downlink_frame(bytes.fromhex("1C9C02"))
    assert parts == [{"code": "1C 9C", "payload_hex": "02"}]
    r = apply_downlink_command({"parts": parts}, set_param_fn=lambda k, v: True)
    assert r["applied"] == ["cellular_data_cap_mb=900"] and r["skipped"] == []
    assert json.loads(cfg.read_text())["ip_upload"]["cellular_data_cap_mb"] == 900
    again = apply_downlink_command({"parts": parts}, set_param_fn=lambda k, v: True)
    assert again["applied"] == [] and again["skipped"] == ["1C 9C"]     # not a raise
