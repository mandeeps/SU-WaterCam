"""tools/config_schema.py is the one definition of the node's settings.

The tables in lora_runtime_integration and runtime_config.example.json are
built from it. The snapshots below started as the tables written out by hand before the
schema, so a change to a default, range or settable key shows up here as a
deliberate edit. Since then: max_retransmissions, backup_enabled and
compression_level removed (no effect); hold_awake added.
"""
import os

from tools import config_schema as cs
from tools.lora_runtime_integration import LoRaRuntimeManager as M

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULTS_BEFORE = {
    'area_threshold': 10, 'camera_flood_detection_enabled': False, 'bitmap_refresh_hours': 24,
    'bitmap_method2_enabled': True, 'stage_threshold': 50, 'monitoring_frequency': 60,
    'emergency_frequency': 10, 'photo_interval': 60, 'neighborhood_emergency_frequency': 30,
    'emergency_mode': False, 'emergency_sleep': True, 'debug_mode': False,
    'auto_shutdown_enabled': True, 'shutdown_iteration_limit': 3, 'data_retention_days': 0,
    'storage_low_free_pct': 20, 'storage_target_free_pct': 30,
    'audio_recording_enabled': False, 'iteration_count': 0, 'ip_fallback_after_hours': 12,
    'ip_fallback_min_interval_hours': 6, 'hold_awake': False,
}
RANGES_BEFORE = {
    'area_threshold': (0, 100), 'stage_threshold': (0, 65535), 'monitoring_frequency': (1, 10080),
    'emergency_frequency': (1, 240), 'photo_interval': (30, 1440),
    'neighborhood_emergency_frequency': (1, 1440),
    'shutdown_iteration_limit': (1, 100), 'data_retention_days': (0, 365),
    'emergency_max_hours': (0, 168), 'flood_baseline_water_pct': (0, 100), 'bitmap_refresh_hours': (0, 168),
    'ip_fallback_after_hours': (0, 168), 'ip_fallback_min_interval_hours': (0, 168),
    'gps_fix_interval_h': (1, 720), 'gps_cache_max_age_h': (0, 8760),
}
INTS_BEFORE = frozenset({
    'area_threshold', 'monitoring_frequency', 'emergency_frequency', 'photo_interval',
    'neighborhood_emergency_frequency', 'shutdown_iteration_limit',
    'data_retention_days', 'emergency_max_hours', 'flood_baseline_water_pct',
    'bitmap_refresh_hours',
})


def test_tables_are_unchanged():
    assert M._DEFAULT_PARAMS == DEFAULTS_BEFORE
    assert list(M._DEFAULT_PARAMS) == list(DEFAULTS_BEFORE)   # the order a new file is written in
    # lora_time_bias_s: LoRa time's measured bias (tools/lora_time.py), ranged on purpose
    assert M._PARAM_RANGES == {**RANGES_BEFORE, 'lora_time_bias_s': (-2.0, 2.0)}
    assert M._INT_PARAMS == INTS_BEFORE
    # lora_time_sync: settable on purpose (tools/lora_time.py, a mode, no range)
    assert M._SETTABLE_PARAMS == (frozenset(DEFAULTS_BEFORE) | frozenset(RANGES_BEFORE)
                                  | {'emergency_since', 'schedule', 'lora_time_sync', 'lora_time_bias_s'})


def test_template_file_is_generated_from_the_schema():
    with open(os.path.join(REPO, "runtime_config.example.json"), encoding="utf-8") as f:
        assert f.read() == cs.template_text(), "regenerate: python tools/config_schema.py --template > runtime_config.example.json"


def test_each_setting_is_defined_once_with_a_description():
    seen = set()
    for s in cs.SETTINGS:
        ident = (s.file, s.section, s.key)
        assert ident not in seen, ident
        seen.add(ident)
        assert s.doc, ident
        assert s.status in (cs.ACTIVE, cs.RESERVED, cs.NO_EFFECT, cs.LEGACY, cs.STATE), ident
        if s.range is not None and s.default is not None:
            assert s.range[0] <= s.default <= s.range[1], ident


def test_template_layout_names_real_settings():
    listed = {k for g in cs.TEMPLATE_GROUPS for k in g}
    assert listed == {s.key for s in cs.SETTINGS if s.section is None and s.in_template}
    for name, keys in cs.TEMPLATE_SECTIONS:
        assert set(keys) == {s.key for s in cs.SETTINGS if s.section == name and s.in_template}


def test_removed_keys_are_refused():
    for key in ("max_retransmissions", "backup_enabled", "compression_level"):
        assert key not in M._SETTABLE_PARAMS


def test_known_mismatches_are_listed():
    # Decided in review, key by key: emergency_frequency now follows the code (10)
    assert [k for k, _, _ in cs.template_mismatches()] == ["ip_upload.server_url"]


def test_lora_thresholds_section_defaults():
    assert cs.lora_threshold_defaults() == {
        "temperature_celsius": 0.5, "relative_humidity": 3, "camera_water_pct": 5,
        "battery_percent": 2, "pose_tilt_tenths": 10}
    with open(os.path.join(REPO, "runtime_config.example.json"), encoding="utf-8") as f:
        import json
        assert json.load(f)["lora_thresholds"] == cs.lora_threshold_defaults()
    for key in cs.lora_threshold_defaults():
        assert not cs.get(key, section="lora_thresholds").accepts_set    # edit the file, not remote


def test_cellular_keys_match_the_code_defaults():
    # cellular_health reads these from ip_upload with its own defaults; keep them in step
    from tools import cellular_health as ch
    assert cs.get("cellular_data_cap_mb", section="ip_upload").default * 1_000_000 == ch.DATA_CAP_BYTES
    assert cs.get("cellular_daily_budget_min", section="ip_upload").default * 60 == ch.DAILY_BUDGET_S
    assert cs.get("cellular_warmup", section="ip_upload").default is False
    for key in ("cellular_data_cap_mb", "cellular_daily_budget_min", "cellular_warmup"):
        assert not cs.get(key, section="ip_upload").accepts_set     # not by downlink (yet)
