"""Transport order LoRa -> WiFi -> cellular for the IP uplink.

ip_upload.only_if_lora_unavailable (default true) skips the IP uplink while the
mDot is joined; ip_upload.cellular_connection (default "Quectel") is the
NetworkManager connection brought up when the server can't be reached over
WiFi. It stays up for the session but gives way as soon as LoRa or WiFi is
back. Readings delivered over IP are removed from the LoRa S&F queue (matched by capture time).
"""

import ast
import itertools
import json
import os
import sys
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools import lora_store_forward as lsf
from tools import transmit_ip
from tools.transmit_ip import IPTransmitter

HERE = os.path.dirname(__file__)
ON_DEMAND_IDLE = {"exists": True, "active": False, "autoconnect": False}
ON_DEMAND_UP = {"exists": True, "active": True, "autoconnect": False}


def _hardware(stack):
    stack.enter_context(patch("tools.aht20_temperature.get_aht20",
                              return_value={"temperature_celsius": 20.0, "relative_humidity": 50.0}))
    stack.enter_context(patch("tools.get_gps.get_location_with_retry", return_value=(None, None)))
    stack.enter_context(patch("tools.battery_manager.get_battery_status",
                              return_value={"battery_pct": 80, "battery_source": "test"}))
    stack.enter_context(patch("tools.lora_runtime_integration.get_parameter", side_effect=lambda k, d: d))
    stack.enter_context(patch("tools.pi_power.get_throttled", return_value=0))


def _tx(reachable, only_if_lora=True, cellular="Quectel"):
    tx = MagicMock()
    tx.enabled = True
    tx.only_if_lora_unavailable = only_if_lora
    tx.cellular_connection = cellular
    tx.cellular_connect_timeout_s = 90
    tx.wifi_grace_s = 45
    tx.is_reachable.return_value = reachable
    tx.wait_reachable.return_value = True
    tx.wait_tailnet.return_value = True
    tx.server_only_down.return_value = False
    tx._drain_queue.return_value = {"drained": 0, "failed": False, "failed_file": None, "drained_ts": []}
    tx.send_uplink.return_value = {"success": True, "attempts": 1}
    tx.poll_downlink.return_value = {"success": True, "commands": []}
    tx.backlog_oldest.return_value = None
    tx.max_queue_age_days = 7.0
    tx.cellular_last_upload_only = False
    return tx


import tools.ip_backlog  # noqa: E402,F401  (patched in _run)


def _run(tx, joined=False, status=ON_DEMAND_IDLE, wifi=False, up=True, in_range=False, later_status=None, lock_dir=None, down_effect=None, status_effect=None,
         down_run=None, ensure_on=None, budget=None, health_effect=None, deadline=None, up_effect=None):
    """Run ip_uplink_transmit with hardware and NetworkManager patched; return the mocks."""
    import ticktalk_main
    handler = MagicMock()
    handler.is_joined.return_value = joined
    m = {}
    import tempfile
    with ExitStack() as stack, tempfile.TemporaryDirectory() as tmp:
        tmp = lock_dir or tmp
        _hardware(stack)
        # keep the cellular-users lock and marker off the real /tmp paths
        stack.enter_context(patch("tools.lock_utils.CELLULAR_USERS_LOCK", tmp + "/users.lock"))
        stack.enter_context(patch("tools.lock_utils.CELLULAR_TEARDOWN_OWED", tmp + "/owed"))
        stack.enter_context(patch("tools.ip_backlog.STATE_PATH", tmp + "/ip_backlog.json"))
        stack.enter_context(patch("tools.transmit_ip.IPTransmitter", return_value=tx))
        stack.enter_context(patch("tools.lora_handler_concurrent.get_lora_handler", return_value=handler))
        if status_effect is not None:
            stack.enter_context(patch("tools.transmit_ip.cellular_status", side_effect=status_effect))
        elif later_status is None:
            stack.enter_context(patch("tools.transmit_ip.cellular_status", return_value=dict(status)))
        else:   # the first call sees `status`, every later one `later_status`
            seq = iter([dict(status)])
            m["status"] = stack.enter_context(patch("tools.transmit_ip.cellular_status",
                                                    side_effect=lambda c: next(seq, dict(later_status))))
        stack.enter_context(patch("tools.transmit_ip.wifi_connected", return_value=wifi))
        m["in_range"] = stack.enter_context(patch("tools.transmit_ip.wifi_in_range", return_value=in_range))
        m["health"] = stack.enter_context(patch("tools.lora_health.assess", side_effect=health_effect,
                                                return_value={"healthy": joined, "reason": "test"}))
        m["up"] = stack.enter_context(patch("tools.transmit_ip.cellular_up", return_value=up, side_effect=up_effect))
        # the rest of the wake, when cellular is the only way out; by default the configured timeout
        m["budget"] = stack.enter_context(patch("tools.transmit_ip.cellular_wake_budget_s",
                                                side_effect=(lambda d, **kw: d) if budget is None else (lambda d, **kw: budget)))
        if down_run is None:
            m["down"] = stack.enter_context(patch("tools.transmit_ip.cellular_down", side_effect=down_effect))
        else:   # the real cellular_down against a fake nmcli
            stack.enter_context(patch("tools.transmit_ip.subprocess.run", side_effect=down_run))
            m["release"] = stack.enter_context(patch("tools.usb_power.release"))
        m["ensure_on"] = stack.enter_context(patch("tools.wifi_policy.ensure_on", side_effect=ensure_on))
        m["dedup"] = stack.enter_context(patch("tools.lora_store_forward.remove_delivered", return_value=0))
        # no time limit on the drain (the dev machine's schedule and uptime aren't a wake's)
        stack.enter_context(patch("tools.transmit_ip.drain_deadline", return_value=deadline))
        m["warmup_done"] = stack.enter_context(patch("tools.cellular_warmup.finish", return_value=False))
        m["result"] = ticktalk_main.ip_uplink_transmit.__wrapped__(bitmap=[], _sensor_tracker=None, dirname=None)
    return m


class TestLoRaFirst:
    def test_lora_joined_skips_ip(self):
        tx = _tx(reachable=True)
        m = _run(tx, joined=True)
        assert m["result"]["status"] == "skipped_lora_joined"
        tx.send_uplink.assert_not_called()
        m["up"].assert_not_called()

    def test_warmup_hold_released_when_lora_is_healthy(self):
        m = _run(_tx(reachable=True), joined=True)
        m["warmup_done"].assert_called_once()

    def test_warmup_hold_released_after_cellular_upload(self):
        m = _run(_tx(reachable=False))
        m["up"].assert_called_once()
        m["warmup_done"].assert_called()
        # after cellular's own teardown, so the modem isn't switched off under it
        assert m["down"].called

    def test_lora_back_takes_cellular_session_down(self):
        m = _run(_tx(reachable=True), joined=True, status=ON_DEMAND_UP)
        m["down"].assert_called_once_with("Quectel")

    def test_lora_joined_ignored_when_flag_off(self):
        tx = _tx(reachable=True, only_if_lora=False)
        m = _run(tx, joined=True)
        assert m["result"]["success"] is True
        tx.send_uplink.assert_called_once()


class TestWiFiThenCellular:
    def test_wifi_reachable_never_touches_cellular(self):
        m = _run(_tx(reachable=True), wifi=True)
        assert m["result"]["success"] is True
        m["up"].assert_not_called()
        m["down"].assert_not_called()

    def test_unreachable_brings_cellular_up_and_takes_it_down_after(self):
        tx = _tx(reachable=False)
        m = _run(tx)
        assert m["result"]["success"] is True
        m["up"].assert_called_once_with("Quectel", 90)
        tx.send_uplink.assert_called_once()
        tx.poll_downlink.assert_called_once()
        m["down"].assert_called_once_with("Quectel")      # after the upload and the poll
        tx._drain_queue.assert_called_once_with(metered=True, skip=tx._enqueue_live.return_value, stop_at=None)

    def test_wifi_up_and_server_peer_online_does_not_bring_cellular_up(self):
        tx = _tx(reachable=False)
        tx.server_only_down.return_value = True
        tx.wait_reachable.return_value = False
        m = _run(tx, wifi=True)
        m["up"].assert_not_called()
        tx.keep_queued.assert_called_once()
        tx.send_uplink.assert_not_called()
        assert m["result"]["status"] == "queued"

    def test_cellular_comes_down_when_the_post_fails_too(self):
        tx = _tx(reachable=False)
        tx.send_uplink.return_value = {"success": False, "attempts": 3, "error": "x"}
        m = _run(tx)
        m["down"].assert_called_once_with("Quectel")

    def test_cellular_comes_down_even_if_the_uplink_raises(self):
        tx = _tx(reachable=False)
        tx.send_uplink.side_effect = RuntimeError("boom")
        m = _run(tx)
        assert m["result"]["status"] == "error"
        m["down"].assert_called_once_with("Quectel")

    def test_cellular_comes_down_even_if_bringing_it_up_raises(self):
        # power_on_modem may already hold USB: an exception from cellular_up must
        # still leave a teardown owed, or the modem stays powered (#382 review)
        tx = _tx(reachable=False)

        def boom(conn, timeout):
            raise RuntimeError("nmcli crashed")
        m = _run(tx, up_effect=boom)
        assert m["result"]["status"] == "error"
        m["down"].assert_called_once_with("Quectel")

    def test_existing_session_is_used_while_wifi_is_down(self):
        tx = _tx(reachable=True)
        m = _run(tx, status=ON_DEMAND_UP, wifi=False)
        assert m["result"]["success"] is True
        m["up"].assert_not_called()
        m["down"].assert_not_called()
        tx.poll_downlink.assert_called_once()

    def test_wifi_back_takes_cellular_session_down(self):
        tx = _tx(reachable=True)
        m = _run(tx, status=ON_DEMAND_UP, wifi=True)
        m["down"].assert_called_once_with("Quectel")
        m["up"].assert_not_called()
        assert m["result"]["success"] is True

    def test_wifi_connected_but_no_route_falls_back_to_cellular_again(self):
        # WiFi gets its grace period first; only when the server still isn't
        # reachable over it does cellular come back.
        tx = _tx(reachable=False)
        tx.wait_reachable.return_value = False
        m = _run(tx, status=ON_DEMAND_UP, wifi=True, later_status=ON_DEMAND_IDLE)   # down once WiFi is back
        m["down"].assert_called_once_with("Quectel")   # once, at the end (the WiFi-back teardown is deferred, #337)
        tx.wait_reachable.assert_called_once_with(45)
        tx.wait_tailnet.assert_called_once_with(30)
        m["up"].assert_called_once()

    def test_autoconnect_connection_is_left_alone(self):
        tx = _tx(reachable=False)
        m = _run(tx, joined=True, status={"exists": True, "active": True, "autoconnect": True})
        m["down"].assert_not_called()
        m = _run(_tx(reachable=False), status={"exists": True, "active": False, "autoconnect": True})
        m["up"].assert_not_called()
        assert m["result"]["status"] == "queued"

    def test_no_such_connection_just_queues(self):
        m = _run(_tx(reachable=False), status={"exists": False, "active": False, "autoconnect": False})
        assert m["result"]["status"] == "queued"
        m["up"].assert_not_called()

    def test_cellular_fails_to_connect_queues(self):
        tx = _tx(reachable=False)
        m = _run(tx, up=False)
        assert m["result"]["status"] == "queued"
        tx.keep_queued.assert_called_once()
        # #375: a failed bring-up still gives USB back and stops a late activation
        m["down"].assert_called_once_with("Quectel")

    def test_only_way_out_keeps_trying_for_the_rest_of_the_wake(self):
        tx = _tx(reachable=False)
        m = _run(tx, budget=300)
        m["budget"].assert_called_once_with(90, margin_s=180)
        m["up"].assert_called_once_with("Quectel", 300)

    @staticmethod
    def _failed_wakes(n):
        from tools import cellular_health
        for i in range(n):
            with patch.object(cellular_health, "_boot", return_value=f"old-{i}"):
                cellular_health.record_attempt(False, 90)

    def test_after_failed_wakes_only_a_short_try(self):
        self._failed_wakes(2)
        tx = _tx(reachable=False)
        m = _run(tx, budget=300)
        m["budget"].assert_not_called()
        m["up"].assert_called_once_with("Quectel", 90)

    def test_cellular_skipped_every_other_wake_when_it_keeps_failing(self):
        from tools import cellular_health
        self._failed_wakes(cellular_health.SKIP_AFTER)
        tx = _tx(reachable=False)
        with patch.object(cellular_health, "_boot", return_value="this-wake"):
            m = _run(tx, budget=300)
        m["up"].assert_not_called()
        assert m["result"]["status"] == "queued_cellular_backoff"
        tx.keep_queued.assert_called_once()

    def test_attempt_recorded(self):
        from tools import cellular_health, config_io
        tx = _tx(reachable=False)
        tx.wait_tailnet.return_value = False
        with patch.object(cellular_health, "_boot", return_value="wake-1"):
            _run(tx)
        assert config_io.read_json(cellular_health.STATE_PATH)["consecutive_failures"] == 1
        tx2 = _tx(reachable=False)
        with patch.object(cellular_health, "_boot", return_value="wake-2"):
            _run(tx2)
        assert config_io.read_json(cellular_health.STATE_PATH)["consecutive_failures"] == 0

    def test_power_lock_not_held_while_connecting(self):
        import fcntl
        from tools import lock_utils
        seen = {}

        def fake_up(cell, timeout):
            fd = open(lock_utils.POWER_LOCK, "a")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen["power_free"] = True
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                seen["power_free"] = False
            fd.close()
            return True
        tx = _tx(reachable=False)
        m = _run(tx, up_effect=fake_up)
        assert seen.get("power_free") is True
        assert tx.lock_posts is True        # each POST attempt takes its turn instead

    def test_backlog_waits_for_the_last_upload_on_cellular(self):
        tx = _tx(reachable=False)
        tx._drain_queue.return_value = {"drained": 2, "failed": False, "failed_file": None, "drained_ts": []}
        with patch("tools.wake_gate.count_upload", return_value=False):
            m = _run(tx)
        m["up"].assert_called_once()
        tx._drain_queue.assert_not_called()
        assert m["result"]["success"] is True

    def test_last_upload_only_queues_an_earlier_reading_without_cellular(self):
        tx = _tx(reachable=False)
        tx.cellular_last_upload_only = True
        with patch("tools.wake_gate.count_upload", return_value=False), \
             patch("tools.cellular_warmup.holding", return_value=False):
            m = _run(tx)
        m["up"].assert_not_called()
        m["down"].assert_not_called()
        tx.send_uplink.assert_not_called()
        tx.keep_queued.assert_called_once()
        assert m["result"]["status"] == "queued"

    def test_last_upload_only_brings_cellular_up_on_the_last_upload_and_drains(self):
        tx = _tx(reachable=False)
        tx.cellular_last_upload_only = True
        tx._drain_queue.return_value = {"drained": 1, "failed": False, "failed_file": None, "drained_ts": [1]}
        with patch("tools.wake_gate.count_upload", return_value=True):
            m = _run(tx)
        m["up"].assert_called_once_with("Quectel", 90)
        tx.send_uplink.assert_called_once()
        tx._drain_queue.assert_called_once_with(metered=True, skip=tx._enqueue_live.return_value, stop_at=None)
        m["down"].assert_called_once_with("Quectel")
        assert m["result"]["success"] is True

    def test_last_upload_only_not_for_a_forced_ip_fallback(self):
        # ip_fallback.plan stamps the fallback when it picks it: a later upload would be refused it
        tx = _tx(reachable=False)
        tx.cellular_last_upload_only = True
        with patch("tools.wake_gate.count_upload", return_value=False), \
             patch("tools.ip_fallback.plan", return_value=(True, "stale", "test")), \
             patch("tools.cellular_warmup.holding", return_value=False):
            m = _run(tx)
        m["up"].assert_called_once()
        tx.send_uplink.assert_called_once()

    def test_last_upload_only_not_while_the_warmup_holds_the_modem(self):
        # this upload's finish() would power the warmed-up modem off before the last upload
        tx = _tx(reachable=False)
        tx.cellular_last_upload_only = True
        with patch("tools.wake_gate.count_upload", return_value=False), \
             patch("tools.cellular_warmup.holding", return_value=True):
            m = _run(tx)
        m["up"].assert_called_once()
        tx.send_uplink.assert_called_once()

    def test_last_upload_only_still_uses_wifi_on_any_upload(self):
        tx = _tx(reachable=True)
        tx.cellular_last_upload_only = True
        with patch("tools.wake_gate.count_upload", return_value=False):
            m = _run(tx, wifi=True)
        tx.send_uplink.assert_called_once()
        m["up"].assert_not_called()

    def test_last_upload_only_uses_a_session_already_up(self):
        tx = _tx(reachable=False)
        tx.cellular_last_upload_only = True
        with patch("tools.wake_gate.count_upload", return_value=False):
            m = _run(tx, later_status=ON_DEMAND_UP)    # up by the time this upload looks
        tx.send_uplink.assert_called_once()
        m["up"].assert_not_called()

    def test_wifi_drains_on_any_upload(self):
        tx = _tx(reachable=True)
        tx._drain_queue.return_value = {"drained": 2, "failed": False, "failed_file": None, "drained_ts": []}
        with patch("tools.wake_gate.count_upload", return_value=False):
            _run(tx, wifi=True)
        tx._drain_queue.assert_called_once()

    def test_modem_powered_on_under_the_lock_before_connecting(self):
        order = []
        tx = _tx(reachable=False)
        with patch("tools.transmit_ip.power_on_modem", side_effect=lambda: order.append("power")):
            _run(tx, up_effect=lambda c, t: order.append("up") or True)
        assert order == ["power", "up"]

    def test_skipped_iteration_keeps_the_warmup(self):
        import ticktalk_main
        with patch("tools.wake_gate.is_skip", return_value=True), \
                patch("tools.cellular_warmup.finish") as fin:
            ticktalk_main.ip_uplink_transmit.__wrapped__(bitmap=[], _sensor_tracker=None, dirname="SKIP")
        fin.assert_not_called()

    def test_stuck_bring_up_not_doubled(self):
        from tools import lock_utils
        tx = _tx(reachable=False)

        class Stuck:
            def __enter__(self):
                raise TimeoutError("held")

            def __exit__(self, *a):
                return False
        with patch.object(lock_utils, "cellular_connect_lock", return_value=Stuck()):
            m = _run(tx)
        m["up"].assert_not_called()
        assert m["result"]["status"] == "queued"

    def test_failed_connect_not_repeated_in_the_same_wake(self):
        from tools import cellular_health
        tx = _tx(reachable=False)
        tx.wait_tailnet.return_value = False
        with patch.object(cellular_health, "_boot", return_value="wake-1"):
            m1 = _run(tx)
            m2 = _run(_tx(reachable=False))
        assert m1["up"].call_count == 1
        m2["up"].assert_not_called()
        assert m2["result"]["status"] == "queued"

    def test_brownout_means_short_try(self):
        from tools import cellular_health
        tx = _tx(reachable=False)
        with patch.object(cellular_health, "throttled_undervolt", return_value=True):
            m = _run(tx, budget=300)
        m["up"].assert_called_once_with("Quectel", 90)

    def test_lora_health_unknown_uses_the_configured_timeout(self):
        tx = _tx(reachable=False)
        m = _run(tx, budget=300, health_effect=RuntimeError("no state"))
        m["budget"].assert_not_called()
        m["up"].assert_called_once_with("Quectel", 90)

    def test_ip_alongside_lora_uses_the_configured_timeout(self):
        # LoRa wasn't checked (IP on every wake): cellular isn't known to be the only way out
        tx = _tx(reachable=False, only_if_lora=False)
        m = _run(tx, budget=300)
        m["budget"].assert_not_called()
        m["up"].assert_called_once_with("Quectel", 90)

    def test_cellular_up_but_server_unreachable_takes_it_down(self):
        tx = _tx(reachable=False)
        tx.wait_tailnet.return_value = False
        m = _run(tx)
        assert m["result"]["status"] == "queued"
        m["down"].assert_called_once_with("Quectel")
        tx.poll_downlink.assert_not_called()

    def test_post_failure_over_cellular_takes_it_down(self):
        tx = _tx(reachable=False)
        tx.send_uplink.return_value = {"success": False, "attempts": 3, "error": "timeout"}
        m = _run(tx)
        assert m["result"]["status"] == "queued"
        m["down"].assert_called_once_with("Quectel")

    def test_cellular_path_never_probes_health(self):
        tx = _tx(reachable=False)
        _run(tx)
        tx.is_reachable.assert_called_once()   # the WiFi check, before cellular comes up
        tx.wait_reachable.assert_not_called()

    def test_downlink_command_over_cellular_is_applied(self):
        tx = _tx(reachable=False)
        tx.poll_downlink.return_value = {"success": True, "commands": [{"id": 7, "frame": "0a109032"}]}
        with patch("tools.transmit_ip.apply_downlink_command",
                   return_value={"applied": ["photo_interval"], "skipped": []}) as apply:
            _run(tx)
        apply.assert_called_once()
        tx.post_acks.assert_called_once_with([{"id": 7, "result": 0}])

    def test_downlink_polled_after_uplink_over_wifi(self):
        # The wake-start poll may have had no route even when the uplink gets
        # through; poll again whatever the transport.
        tx = _tx(reachable=True)
        _run(tx, wifi=True)
        tx.poll_downlink.assert_called_once()

    def test_no_downlink_poll_when_nothing_was_delivered(self):
        tx = _tx(reachable=True)
        tx.send_uplink.return_value = {"success": False, "attempts": 3, "error": "HTTP 500"}
        _run(tx, wifi=True)
        tx.poll_downlink.assert_not_called()

    def test_downlink_poll_failure_does_not_fail_the_uplink(self):
        tx = _tx(reachable=True)
        tx.poll_downlink.side_effect = RuntimeError("boom")
        m = _run(tx, wifi=True)
        assert m["result"]["success"] is True


class TestVersionChannels:
    def test_ip_uplink_carries_version_commit_and_model(self):
        tx = _tx(reachable=True)
        fields = {"software_version": 0x1A0A0100, "software_commit": 0xABC12345, "model_id": 0x4CA62324}
        with patch("tools.node_version.uplink_fields", return_value=fields):
            _run(tx, wifi=True)
        channels = {c["code"]: c["payload_hex"] for c in tx.send_uplink.call_args.args[0]}
        assert channels["01 09"] == "1a0a0100"
        assert channels["01 0A"] == "abc12345"
        assert channels["01 0B"] == "4ca62324"

    def test_missing_fields_are_left_out(self):
        tx = _tx(reachable=True)
        with patch("tools.node_version.uplink_fields", return_value={}):
            _run(tx, wifi=True)
        codes = {c["code"] for c in tx.send_uplink.call_args.args[0]}
        assert not codes & {"01 09", "01 0A", "01 0B"}


class TestCommandInUplinkReply:
    def test_live_uplink_asks_for_the_command(self):
        tx = _tx(reachable=True)
        _run(tx, wifi=True)
        assert tx.send_uplink.call_args.kwargs.get("want_command") is True

    def test_command_in_the_reply_is_applied_without_a_poll(self):
        tx = _tx(reachable=True)
        tx.send_uplink.return_value = {"success": True, "attempts": 1,
                                       "response": {"decoded": {},
                                                    "commands": [{"id": 9, "frame": "0b109032"}]}}
        with patch("tools.transmit_ip.apply_downlink_command",
                   return_value={"applied": ["photo_interval=60"], "skipped": []}) as apply:
            _run(tx, wifi=True)
        apply.assert_called_once()
        tx.post_acks.assert_called_once_with([{"id": 9, "result": 0}])
        tx.poll_downlink.assert_not_called()

    def test_empty_commands_in_the_reply_mean_nothing_pending(self):
        tx = _tx(reachable=True)
        tx.send_uplink.return_value = {"success": True, "attempts": 1,
                                       "response": {"decoded": {}, "commands": []}}
        _run(tx, wifi=True)
        tx.poll_downlink.assert_not_called()

    def test_reply_without_commands_falls_back_to_a_poll(self):
        tx = _tx(reachable=True)
        tx.send_uplink.return_value = {"success": True, "attempts": 1, "response": {"decoded": {}}}
        _run(tx, wifi=True)
        tx.poll_downlink.assert_called_once()


class TestReplyCommands:
    def test_reply_commands(self):
        from tools.transmit_ip import reply_commands
        c = [{"id": 1, "frame": "0110902a"}]
        assert reply_commands({"success": True, "response": {"commands": c}}) == {"success": True, "commands": c}
        assert reply_commands({"success": True, "response": {"commands": []}}) == \
            {"success": True, "commands": []}
        assert reply_commands({"success": True, "response": {"decoded": {}}}) is None
        assert reply_commands({"success": True, "response": None}) is None
        assert reply_commands({"success": False, "response": {"commands": c}}) is None

    def test_send_uplink_sends_the_flag_only_when_asked(self):
        from tools.transmit_ip import IPTransmitter
        tx = IPTransmitter.__new__(IPTransmitter)
        tx.device_id, tx.server_url = "watercam-006", "http://server.example.ts.net:8000"
        with patch.object(IPTransmitter, "_post_with_retry", return_value={"success": True}) as post, \
                patch("tools.transmit_ip._resolves_into_tailnet", return_value=True):
            tx.send_uplink([{"code": "02 01", "payload_hex": "0000002c"}], device_ts=1, want_command=True)
            tx.send_uplink([{"code": "02 01", "payload_hex": "0000002c"}], device_ts=1)
        assert post.call_args_list[0].args[1]["want_command"] is True
        assert "want_command" not in post.call_args_list[1].args[1]


class TestQueueFirst:
    """#311: the live reading is queued before it's sent."""

    def test_queued_before_the_send_and_unqueued_after_it(self):
        tx = _tx(reachable=True)
        order = []
        tx._enqueue_live.side_effect = lambda *a: order.append("queue") or "/q/live.json"
        tx.send_uplink.side_effect = lambda *a, **k: order.append("send") or {"success": True, "attempts": 1}
        m = _run(tx)
        assert order == ["queue", "send"]
        tx.unqueue.assert_called_once_with("/q/live.json")
        tx.keep_queued.assert_not_called()
        assert m["result"]["success"] is True

    def test_failed_send_keeps_it_queued(self):
        tx = _tx(reachable=True)
        tx._enqueue_live.return_value = "/q/live.json"
        tx.send_uplink.return_value = {"success": False, "attempts": 3, "error": "timeout"}
        _run(tx)
        tx.keep_queued.assert_called_once()
        assert tx.keep_queued.call_args.args[0] == "/q/live.json"
        tx.unqueue.assert_not_called()

    def test_an_error_mid_send_leaves_it_queued(self):
        tx = _tx(reachable=True)
        tx._enqueue_live.return_value = "/q/live.json"
        tx.send_uplink.side_effect = RuntimeError("boom")
        m = _run(tx)
        assert m["result"]["status"] == "error"
        tx._enqueue_live.assert_called_once()
        tx.unqueue.assert_not_called()

    def test_skipped_when_lora_is_healthy(self):
        tx = _tx(reachable=True)
        _run(tx, joined=True)
        tx._enqueue_live.assert_not_called()


class TestSharedCellularSession:
    """#337: the last upload to finish takes cellular down."""

    def test_uses_a_session_another_upload_brought_up(self):
        tx = _tx(reachable=False)
        m = _run(tx, later_status=ON_DEMAND_UP)    # idle at the start, up by the reachability step
        m["up"].assert_not_called()
        tx.wait_tailnet.assert_called_once_with(30)
        tx._drain_queue.assert_called_once_with(metered=True, skip=tx._enqueue_live.return_value, stop_at=None)
        m["down"].assert_not_called()               # alone here (leave() -> no teardown owed)
        assert m["result"]["success"] is True

    def test_teardown_follows_leave(self):
        from unittest.mock import patch as _p
        tx = _tx(reachable=False)
        with _p("tools.lock_utils.CellularUsers.leave", return_value=False):
            m = _run(tx)                            # brought it up, another upload still running
        m["up"].assert_called_once()
        m["down"].assert_not_called()
        tx = _tx(reachable=False)
        def leave_last(self_, started, teardown=None):
            teardown()
            return True
        with _p("tools.lock_utils.CellularUsers.leave", leave_last):
            m = _run(tx, status=ON_DEMAND_UP)       # used another's session and was the last out
        m["down"].assert_called_once_with("Quectel")


class TestTeardownFailure:
    @staticmethod
    def _nmcli(down_rc, state):
        """A fake subprocess.run for the real cellular_down: `nmcli connection
        down` exits down_rc, and the connection then shows `state`."""
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            if cmd[:3] == ["nmcli", "connection", "down"]:
                return MagicMock(returncode=down_rc, stdout="",
                                 stderr="" if down_rc == 0 else "Error: deactivation failed")
            if cmd[:3] == ["nmcli", "-g", "GENERAL.STATE"]:
                return _proc(0, state + "\n")
            raise AssertionError(f"unexpected command {cmd}")
        run.downs = lambda: [c for c in calls if c[:3] == ["nmcli", "connection", "down"]]
        return run

    def test_failed_teardown_stays_owed_for_the_next_upload(self):
        # The real cellular_down, with nmcli failing and the connection still up
        import os, tempfile
        with tempfile.TemporaryDirectory() as d:
            run = self._nmcli(4, "activated")
            m = _run(_tx(reachable=False), lock_dir=d, down_run=run)
            assert run.downs() == [["nmcli", "connection", "down", "Quectel"]]
            m["release"].assert_called_once_with("cellular")    # USB goes back all the same
            assert os.path.exists(d + "/owed")
            # the next upload (Wi-Fi, no cellular of its own) retries it and clears it
            run = self._nmcli(0, "")
            _run(_tx(reachable=True), lock_dir=d, wifi=True, down_run=run)
            assert run.downs() == [["nmcli", "connection", "down", "Quectel"]]
            assert not os.path.exists(d + "/owed")

    def test_teardown_of_an_already_down_connection_is_not_owed(self):
        # nmcli exits non-zero for a connection that isn't active: nothing owed
        import os, tempfile
        with tempfile.TemporaryDirectory() as d:
            _run(_tx(reachable=False), lock_dir=d, down_run=self._nmcli(10, ""))
            assert not os.path.exists(d + "/owed")

    def test_teardown_runs_when_the_status_check_fails(self):
        import inspect, os, tempfile

        raised = []

        def status(cell):   # fails only for the check inside the teardown
            if any(f.function == "_take_cellular_down" for f in inspect.stack()):
                raised.append(cell)
                raise RuntimeError("status failed")
            return dict(ON_DEMAND_IDLE)
        with tempfile.TemporaryDirectory() as d:
            m = _run(_tx(reachable=False), lock_dir=d, status_effect=status)
            assert raised, "the teardown's status check was never reached"
            m["down"].assert_called_once_with("Quectel")
            assert not os.path.exists(d + "/owed")


class TestDeferredTeardowns:
    """#337 follow-up: no path takes cellular down under another upload."""

    @staticmethod
    def _other_upload_running():
        # another upload holds a shared lock on the same (patched) users lock
        import fcntl, os, tools.lock_utils as lu
        fd = os.open(lu.CELLULAR_USERS_LOCK, os.O_CREAT | os.O_RDWR, 0o666)
        fcntl.flock(fd, fcntl.LOCK_SH)
        return fd

    def _run_with_other(self, tx, **kw):
        import os
        from unittest.mock import patch as _p
        from tools.lock_utils import CellularUsers
        real_join = CellularUsers.join
        holder = {}

        def join(self_):
            if "fd" not in holder:
                holder["fd"] = TestDeferredTeardowns._other_upload_running()
            real_join(self_)
        with _p.object(CellularUsers, "join", join):
            m = _run(tx, **kw)
        if "fd" in holder:
            os.close(holder["fd"])
        return m

    def test_lora_back_leaves_it_to_another_upload(self):
        m = self._run_with_other(_tx(reachable=True), joined=True, status=ON_DEMAND_UP)
        m["down"].assert_not_called()

    def test_wifi_back_goes_down_at_the_end_when_alone(self):
        tx = _tx(reachable=True)
        order = []
        tx.send_uplink.side_effect = lambda *a, **k: order.append("send") or {"success": True, "attempts": 1}
        m = _run(tx, status=ON_DEMAND_UP, wifi=True)
        m["down"].assert_called_once_with("Quectel")
        assert order == ["send"]

    def test_wifi_back_leaves_it_to_another_upload(self):
        m = self._run_with_other(_tx(reachable=True), status=ON_DEMAND_UP, wifi=True)
        m["down"].assert_not_called()

    def test_failed_tailnet_leaves_it_to_another_upload(self):
        tx = _tx(reachable=False)
        tx.wait_tailnet.return_value = False
        m = self._run_with_other(tx)
        m["up"].assert_called_once()
        m["down"].assert_not_called()
        assert m["result"]["status"] == "queued"

    def test_handoff_after_the_other_upload_finishes(self):
        # WiFi back while another upload runs: no teardown now, the request
        # stays, and the other upload (finishing last) carries it out.
        import os, tempfile
        from unittest.mock import patch as _p
        from tools.lock_utils import CellularUsers
        with tempfile.TemporaryDirectory() as tmp:
            other = CellularUsers(lock_path=tmp + "/users.lock", owed_path=tmp + "/owed")
            other.join()
            m = _run(_tx(reachable=True), status=ON_DEMAND_UP, wifi=True, lock_dir=tmp)
            m["down"].assert_not_called()
            assert os.path.exists(tmp + "/owed")
            calls = []
            assert other.leave(False, teardown=lambda: calls.append(1)) is True
            assert calls == [1] and not os.path.exists(tmp + "/owed")

    def test_failed_tailnet_alone_goes_down(self):
        tx = _tx(reachable=False)
        tx.wait_tailnet.return_value = False
        m = _run(tx)
        m["down"].assert_called_once_with("Quectel")


class TestWiFiGraceBeforeCellular:
    """A saved WiFi network in range but not usable yet gets a bounded wait first."""

    def test_wifi_in_range_gets_a_wait_and_cellular_stays_down(self):
        tx = _tx(reachable=False)
        m = _run(tx, in_range=True)
        tx.wait_reachable.assert_called_once_with(45)
        m["up"].assert_not_called()
        assert m["result"]["success"] is True

    def test_wifi_that_never_comes_falls_back_to_cellular(self):
        tx = _tx(reachable=False)
        tx.wait_reachable.return_value = False   # the WiFi wait; cellular then waits on wait_tailnet
        m = _run(tx, in_range=True)
        tx.wait_reachable.assert_called_once_with(45)
        tx.wait_tailnet.assert_called_once_with(30)
        m["up"].assert_called_once()
        assert m["result"]["success"] is True

    def test_out_of_range_goes_straight_to_cellular(self):
        # A cellular-only field unit: no saved network in the scan, so no wait.
        tx = _tx(reachable=False)
        m = _run(tx, in_range=False)
        m["up"].assert_called_once()
        tx.wait_reachable.assert_not_called()
        tx.wait_tailnet.assert_called_once_with(30)

    def test_connected_wifi_without_the_server_yet_gets_the_wait(self):
        tx = _tx(reachable=False)
        m = _run(tx, wifi=True)
        tx.wait_reachable.assert_called_once_with(45)
        m["up"].assert_not_called()

    def test_zero_disables_the_wait(self):
        tx = _tx(reachable=False)
        tx.wifi_grace_s = 0
        m = _run(tx, in_range=True)
        m["in_range"].assert_not_called()
        m["up"].assert_called_once()

    def test_reachable_at_once_never_waits_or_scans(self):
        tx = _tx(reachable=True)
        m = _run(tx)
        tx.wait_reachable.assert_not_called()
        m["in_range"].assert_not_called()

    def test_cellular_brought_up_by_another_upload_during_the_wait_is_metered(self):
        # The LoRa fallback's upload brought cellular up while this one waited
        # for WiFi: the server answered over cellular, so drain as metered and
        # leave the session to the upload that started it.
        tx = _tx(reachable=False)
        m = _run(tx, in_range=True, later_status=ON_DEMAND_UP)
        assert m["status"].call_count == 2   # once at the start, once after the wait
        tx.wait_reachable.assert_called_once_with(45)
        tx._drain_queue.assert_called_once_with(metered=True, skip=tx._enqueue_live.return_value, stop_at=None)
        m["up"].assert_not_called()
        m["down"].assert_not_called()
        assert m["result"]["success"] is True

    def test_wifi_connected_after_the_wait_drains_unmetered_even_with_cellular_up(self):
        # WiFi joined during the wait while another upload had cellular up:
        # the probe went over WiFi, so no metered drain.
        tx = _tx(reachable=False)
        m = _run(tx, wifi=True, later_status=ON_DEMAND_UP)
        tx._drain_queue.assert_called_once_with(metered=False, skip=tx._enqueue_live.return_value, stop_at=None)
        m["up"].assert_not_called()

    def test_wifi_after_the_wait_drains_unmetered(self):
        tx = _tx(reachable=False)
        _run(tx, in_range=True)
        tx._drain_queue.assert_called_once_with(metered=False, skip=tx._enqueue_live.return_value, stop_at=None)

    def test_cellular_already_up_doesnt_wait(self):
        tx = _tx(reachable=False)
        m = _run(tx, status=ON_DEMAND_UP, in_range=True)
        assert (45,) not in [c.args for c in tx.wait_reachable.call_args_list]


class TestWiFiInRange:
    """tools.transmit_ip.wifi_in_range against canned nmcli output."""

    @staticmethod
    def _nmcli(profiles, ssids, scan):
        def run(cmd, **kw):
            args = cmd[1:]
            if args[:5] == ["-t", "-f", "UUID,TYPE", "connection", "show"]:
                out = profiles
            elif args[:2] == ["-g", "802-11-wireless.ssid"]:
                out = ssids[args[-1]]
            elif args[:4] == ["-t", "-f", "SSID", "device"]:
                out = scan
            else:
                raise AssertionError(f"unexpected nmcli call {args}")
            return MagicMock(stdout=out)
        return run

    def _in_range(self, profiles, ssids, scan):
        with patch("tools.transmit_ip.subprocess.run", side_effect=self._nmcli(profiles, ssids, scan)):
            return transmit_ip.wifi_in_range()

    def test_saved_network_in_the_scan(self):
        assert self._in_range("u1:802-11-wireless\nu2:gsm\n", {"u1": "BenchNet\n"}, "Other\nBenchNet\n")

    def test_saved_network_not_in_the_scan(self):
        assert not self._in_range("u1:802-11-wireless\n", {"u1": "BenchNet\n"}, "Other\n")

    def test_no_saved_wifi(self):
        assert not self._in_range("u2:gsm\n", {}, "BenchNet\n")

    def test_colon_in_the_ssid(self):
        assert self._in_range("u1:802-11-wireless\n", {"u1": "Lab\\:5G\n"}, "Lab\\:5G\n")

    def test_nmcli_missing_means_not_in_range(self):
        with patch("tools.transmit_ip.subprocess.run", side_effect=OSError("no nmcli")):
            assert transmit_ip.wifi_in_range() is False


class TestHandleDownlinkReply:
    def test_poll_failed(self, capsys):
        from tools.transmit_ip import handle_downlink_reply
        out = handle_downlink_reply({"success": False, "error": "timeout"}, set_param_fn=lambda k, v: None)
        assert out == {"status": "poll_failed", "error": "timeout"}
        assert "poll failed: timeout" in capsys.readouterr().out

    def test_no_command_is_reported(self, capsys):
        from tools.transmit_ip import handle_downlink_reply
        out = handle_downlink_reply({"success": True, "commands": []},
                                    set_param_fn=lambda k, v: None, label="IP downlink after uplink")
        assert out == {"status": "no_command"}
        assert "IP downlink after uplink: no pending commands" in capsys.readouterr().out

    def test_command_is_applied_and_acked(self):
        from tools.transmit_ip import handle_downlink_reply
        acks = []
        with patch("tools.transmit_ip.apply_downlink_command",
                   return_value={"applied": ["photo_interval=5"], "skipped": ["99 99"]}):
            out = handle_downlink_reply({"success": True, "commands": [{"id": 3, "frame": "039999"}]},
                                        set_param_fn=lambda k, v: None, ack_fn=acks.append)
        assert out["status"] == "applied"
        assert out["applied_params"] == ["photo_interval=5"]
        assert out["acks"] == [{"id": 3, "result": 1}]
        assert acks == [[{"id": 3, "result": 1}]]


class TestLoRaDuplicates:
    def test_delivered_readings_removed_from_lora_queue(self):
        tx = _tx(reachable=True)
        tx._drain_queue.return_value = {"drained": 2, "failed": False, "failed_file": None,
                                        "drained_ts": [100, 200]}
        m = _run(tx, wifi=True)
        delivered = m["dedup"].call_args[0][0]
        # the live reading first, then the backlog
        assert delivered[1:] == [100, 200] and len(delivered) == 3

    def test_failed_live_send_skips_the_backlog(self):
        tx = _tx(reachable=True)
        tx._drain_queue.return_value = {"drained": 1, "failed": False, "failed_file": None,
                                        "drained_ts": [100]}
        tx.send_uplink.return_value = {"success": False, "attempts": 3, "error": "boom"}
        m = _run(tx, wifi=True)
        tx._drain_queue.assert_not_called()
        m["dedup"].assert_not_called()

    def test_nothing_delivered_nothing_removed(self):
        tx = _tx(reachable=True)
        tx.send_uplink.return_value = {"success": False, "attempts": 3, "error": "boom"}
        m = _run(tx, wifi=True)
        m["dedup"].assert_not_called()


class TestRemoveDelivered:
    def test_removes_exact_capture_times(self, tmp_path):
        q = str(tmp_path)
        for t in (1000, 1060, 1120):
            lsf.enqueue("aa", None, t, queue_dir=q)
        assert lsf.remove_delivered([1060, 1121], queue_dir=q) == 1
        left = sorted(int(f.split("_")[0]) for f in os.listdir(q) if f.endswith(".json"))
        assert left == [1000, 1120]

    def test_fractional_capture_time_matches_its_second(self, tmp_path):
        q = str(tmp_path)
        lsf.enqueue("aa", None, 1000.7, queue_dir=q)
        assert lsf.remove_delivered([1000], queue_dir=q) == 1

    def test_missing_queue_dir(self, tmp_path):
        assert lsf.remove_delivered([1], queue_dir=str(tmp_path / "none")) == 0


class TestCaptureTime:
    def test_written_and_read_back(self, tmp_path):
        from tools.capture_time import capture_time, write_capture_time
        d = tmp_path / "20261007-101500"
        d.mkdir()
        assert write_capture_time(str(d), 1791400000.9) == 1791400000
        assert capture_time(str(d)) == 1791400000

    def test_falls_back_to_directory_name(self, tmp_path):
        from datetime import datetime
        from tools.capture_time import capture_time
        d = tmp_path / "20261007-101500"
        d.mkdir()
        assert capture_time(str(d)) == int(datetime(2026, 10, 7, 10, 15, 0).timestamp())

    def test_falls_back_to_now(self):
        import time
        from tools.capture_time import capture_time
        assert abs(capture_time(None) - time.time()) < 2


class TestWaitForSensors:
    def test_ready_when_paths_exist(self, tmp_path):
        from tools.wait_for_sensors import wait_for_sensors
        (tmp_path / "dev").touch()
        r = wait_for_sensors(timeout_s=1, checks=[("x", str(tmp_path / "dev"), None)], unit_dir=str(tmp_path))
        assert r["ready"] is True and r["missing"] == []

    def test_times_out_and_reports_missing(self, tmp_path):
        from tools.wait_for_sensors import wait_for_sensors
        r = wait_for_sensors(timeout_s=0.3, poll_s=0.1,
                             checks=[("camera", str(tmp_path / "nope"), None)], unit_dir=str(tmp_path))
        assert r["ready"] is False and r["missing"] == ["camera"]

    def test_daemon_skipped_when_not_installed(self, tmp_path):
        from tools.wait_for_sensors import pending
        checks = [("lora daemon", str(tmp_path / "lora.sock"), "lora_daemon.service")]
        assert pending(checks, unit_dir=str(tmp_path)) == []
        (tmp_path / "lora_daemon.service").touch()
        assert pending(checks, unit_dir=str(tmp_path)) == ["lora daemon"]


class TestGraphOrder:
    def test_ip_after_lora_and_shutdown_after_ip(self):
        src = open(os.path.join(HERE, "..", "ticktalk_main.py")).read()
        calls = {}
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) \
                    and isinstance(node.value.func, ast.Name):
                calls[node.value.func.id] = [a.id for a in node.value.args if isinstance(a, ast.Name)]
        assert calls["ip_uplink_transmit"] == ["lora_return", "sensor_tracker", "dirname"]
        assert calls["lora_token_with_tracker"] == ["bitmap", "sensor_tracker", "dirname"]
        assert calls["call_shutdown"] == ["ip_return"]


class TestConfig:
    def _tx(self, tmp_path, ip_cfg):
        p = tmp_path / "runtime_config.json"
        p.write_text(json.dumps({"ip_upload": ip_cfg}))
        return IPTransmitter(config_path=str(p))

    def test_defaults_on(self, tmp_path):
        tx = self._tx(tmp_path, {})
        assert tx.only_if_lora_unavailable is True
        assert tx.cellular_connection == "Quectel"
        assert tx.cellular_connect_timeout_s == 90

    def test_turned_off(self, tmp_path):
        tx = self._tx(tmp_path, {"only_if_lora_unavailable": False, "cellular_connection": ""})
        assert tx.only_if_lora_unavailable is False
        assert tx.cellular_connection == ""

    def test_bad_types_fall_back(self, tmp_path):
        tx = self._tx(tmp_path, {"cellular_connection": 5, "cellular_connect_timeout_s": "x"})
        assert tx.cellular_connection == ""
        assert tx.cellular_connect_timeout_s == 90

    def test_cellular_last_upload_only_needs_a_real_true(self, tmp_path):
        assert self._tx(tmp_path, {}).cellular_last_upload_only is False
        assert self._tx(tmp_path, {"cellular_last_upload_only": "yes"}).cellular_last_upload_only is False
        assert self._tx(tmp_path, {"cellular_last_upload_only": True}).cellular_last_upload_only is True


def _proc(rc=0, out=""):
    return MagicMock(returncode=rc, stdout=out, stderr="")


def test_modem_state_summary():
    out = ("  General  |  state: \x1b[32mregistered\x1b[0m\n"
           "           |  failed reason: --\n  Status   |  access tech: lte\n"
           "           |  signal quality: 41% (recent)\n  power state: on\n")
    with patch("tools.transmit_ip.subprocess.run", return_value=_proc(out=out)):
        assert transmit_ip._modem_state() == (
            "state registered, failed reason --, access tech lte, signal quality 41% (recent)")
    with patch("tools.transmit_ip.subprocess.run", side_effect=FileNotFoundError("mmcli")):
        assert transmit_ip._modem_state() == ""


class TestNmcli:
    @pytest.fixture(autouse=True)
    def usb_already_on(self):
        # these tests patch the shared subprocess module, so tools.usb_power
        # would think it had just powered the modem and wait for it
        with patch("tools.usb_power.usb_power_on", return_value=False), \
             patch("tools.transmit_ip._modem_state", return_value="state searching"):
            yield

    def test_up_runs_nmcli_with_wait(self):
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc()) as run:
            assert transmit_ip.cellular_up("Quectel", 60) is True
        assert run.call_args[0][0] == ["nmcli", "--wait", "60", "connection", "up", "Quectel"]

    def test_up_failure_returns_false(self):
        # out of time: no retry
        clock = itertools.count(0, 100)
        with patch("tools.transmit_ip.time.monotonic", side_effect=lambda: next(clock)), \
             patch("tools.transmit_ip.subprocess.run", return_value=_proc(4)) as run:
            assert transmit_ip.cellular_up("Quectel") is False
        assert run.call_count == 1

    def test_up_retries_until_the_modem_registers(self):
        # The modem is there but not registered yet: activation fails, then works
        unreg = MagicMock(returncode=4, stdout="", stderr=(
            "Error: Connection activation failed: The device could not be readied for configuration"))
        with patch("tools.transmit_ip.time.sleep"), \
             patch("tools.transmit_ip.subprocess.run", side_effect=[unreg, unreg, _proc()]) as run:
            assert transmit_ip.cellular_up("Quectel", 90) is True
        assert run.call_count == 3

    def test_up_logs_the_modem_state_on_failure(self, caplog):
        unreg = MagicMock(returncode=4, stdout="", stderr="Error: Connection activation failed")
        with patch("tools.transmit_ip.time.sleep"), \
             patch("tools.transmit_ip.subprocess.run", side_effect=[unreg, _proc()]):
            assert transmit_ip.cellular_up("Quectel", 90) is True
        assert "state searching" in caplog.text and "retrying" in caplog.text

    def test_up_gives_up_on_registration_at_the_deadline(self):
        unreg = MagicMock(returncode=4, stdout="", stderr="Error: Connection activation failed")
        clock = itertools.count(0, 20)
        with patch("tools.transmit_ip.time.sleep"), \
             patch("tools.transmit_ip.time.monotonic", side_effect=lambda: next(clock)), \
             patch("tools.transmit_ip.subprocess.run", return_value=unreg) as run:
            assert transmit_ip.cellular_up("Quectel", 90) is False
        assert 1 < run.call_count < 10

    def test_up_does_not_retry_a_missing_connection(self):
        gone = MagicMock(returncode=10, stdout="", stderr="Error: unknown connection 'Quectel'.")
        with patch("tools.transmit_ip.time.sleep") as sleep, \
             patch("tools.transmit_ip.subprocess.run", return_value=gone) as run:
            assert transmit_ip.cellular_up("Quectel", 90) is False
        assert run.call_count == 1
        sleep.assert_not_called()


    def test_up_retries_until_the_modem_appears(self):
        missing = MagicMock(returncode=10, stdout="", stderr="Error: No suitable device found for this connection")
        with patch("tools.usb_power.usb_power_on", return_value=True) as on, \
             patch("tools.usb_power.wait_for", return_value=True), \
             patch("tools.transmit_ip.time.sleep"), \
             patch("tools.transmit_ip.subprocess.run", side_effect=[missing, missing, _proc()]) as run:
            assert transmit_ip.cellular_up("Quectel", 60) is True
        on.assert_called_once()
        assert run.call_count == 3

    def test_up_gives_up_when_the_modem_never_appears(self):
        missing = MagicMock(returncode=10, stdout="", stderr="Error: No suitable device found for this connection")
        clock = itertools.count(0, 20)
        with patch("tools.usb_power.usb_power_on", return_value=True), \
             patch("tools.usb_power.wait_for", return_value=False), \
             patch("tools.transmit_ip.time.sleep"), \
             patch("tools.transmit_ip.time.monotonic", side_effect=lambda: next(clock)), \
             patch("tools.transmit_ip.subprocess.run", return_value=missing):
            assert transmit_ip.cellular_up("Quectel", 60) is False

    def test_missing_nmcli_never_raises(self):
        with patch("tools.transmit_ip.subprocess.run", side_effect=FileNotFoundError("nmcli")):
            assert transmit_ip.cellular_up("Quectel") is False
            transmit_ip.cellular_down("Quectel")
            assert transmit_ip.cellular_status("Quectel")["exists"] is False
            assert transmit_ip.wifi_connected() is False

    def test_down_failure_is_reported_and_usb_released(self):
        def run(cmd, **kw):
            if cmd[:3] == ["nmcli", "connection", "down"]:
                return _proc(4)
            return _proc(0, "activated\n")
        with patch("tools.transmit_ip.subprocess.run", side_effect=run), \
             patch("tools.usb_power.release") as release:
            with pytest.raises(transmit_ip.CellularDownError):
                transmit_ip.cellular_down("Quectel")
        release.assert_called_once_with("cellular")

    def test_down_still_active_after_success_is_reported(self):
        # `nmcli connection down` exits 0, but the connection still shows activated
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[:3])
            if cmd[:3] == ["nmcli", "connection", "down"]:
                return _proc(0, "")
            if cmd[:3] == ["nmcli", "-g", "GENERAL.STATE"]:
                return _proc(0, "activated\n")
            raise AssertionError(f"unexpected command {cmd}")
        with patch("tools.transmit_ip.subprocess.run", side_effect=run), \
             patch("tools.usb_power.release") as release:
            with pytest.raises(transmit_ip.CellularDownError, match="still active"):
                transmit_ip.cellular_down("Quectel")
        assert calls == [["nmcli", "connection", "down"], ["nmcli", "-g", "GENERAL.STATE"]]
        release.assert_called_once_with("cellular")

    def test_down_timeout_with_unknown_state_is_reported(self):
        import subprocess
        with patch("tools.transmit_ip.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("nmcli", 30)), \
             patch("tools.usb_power.release") as release:
            with pytest.raises(transmit_ip.CellularDownError):
                transmit_ip.cellular_down("Quectel")
        release.assert_called_once_with("cellular")

    def test_down_of_an_inactive_connection_is_fine(self):
        def run(cmd, **kw):
            if cmd[:3] == ["nmcli", "connection", "down"]:
                return _proc(10)
            return _proc(0, "\n")
        with patch("tools.transmit_ip.subprocess.run", side_effect=run), \
             patch("tools.usb_power.release"):
            transmit_ip.cellular_down("Quectel")

    def test_down_ok(self):
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(0, "")), \
             patch("tools.usb_power.release") as release:
            transmit_ip.cellular_down("Quectel")
        release.assert_called_once_with("cellular")

    def test_status_active_on_demand(self):
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(0, "no\nactivated\n")):
            assert transmit_ip.cellular_status("Quectel") == {"exists": True, "active": True, "autoconnect": False}

    def test_status_inactive_autoconnect(self):
        # nmcli prints no GENERAL.STATE line for an inactive connection
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(0, "yes\n")):
            assert transmit_ip.cellular_status("Quectel") == {"exists": True, "active": False, "autoconnect": True}

    def test_status_missing_connection(self):
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(10)):
            assert transmit_ip.cellular_status("Nope")["exists"] is False

    def test_wifi_connected(self):
        with patch("tools.transmit_ip.subprocess.run",
                   return_value=_proc(0, "wifi:connected\ngsm:disconnected\nloopback:connected (externally)\n")):
            assert transmit_ip.wifi_connected() is True
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(0, "wifi:disconnected\n")):
            assert transmit_ip.wifi_connected() is False


class TestWaitTailnet:
    def _status(self, self_online=True, peer_online=True):
        return json.dumps({"Self": {"Online": self_online},
                           "Peer": {"k": {"DNSName": "server.example.ts.net.", "Online": peer_online}}})

    def test_online_peer(self):
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(out=self._status())):
            assert transmit_ip.tailscale_online("server.example.ts.net") is True
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(out=self._status(self_online=False))):
            assert transmit_ip.tailscale_online("server.example.ts.net") is False

    def test_unknown_peer_or_no_tailscale_is_none(self):
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(out=self._status())):
            assert transmit_ip.tailscale_online("other.example.ts.net") is None
        with patch("tools.transmit_ip.subprocess.run", side_effect=FileNotFoundError("tailscale")):
            assert transmit_ip.tailscale_online("server.example.ts.net") is None

    def test_not_running_yet_is_false_not_none(self):
        # Booted with no network: no peers until a link comes up (006, 2026-11-17)
        for state in ("NoState", "Starting", "NeedsLogin"):
            with patch("tools.transmit_ip.subprocess.run",
                       return_value=_proc(out=json.dumps({"BackendState": state, "Self": {"Online": False}}))):
                assert transmit_ip.tailscale_online("server.example.ts.net") is False
        running = json.loads(self._status())
        running["BackendState"] = "Running"
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(out=json.dumps(running))):
            assert transmit_ip.tailscale_online("server.example.ts.net") is True

    def test_wait_tailnet_waits_out_nostate_after_cellular(self):
        # Cellular just came up and Tailscale hasn't started: wait_tailnet waits for it
        # instead of returning at once (the POST was then refused as untrusted)
        nostate = json.dumps({"BackendState": "NoState", "Self": {"Online": False}})
        running = json.dumps({"BackendState": "Running", "Self": {"Online": True},
                              "Peer": {"k": {"DNSName": "server.example.ts.net.", "Online": True}}})
        tx = IPTransmitter(override_url="http://server.example.ts.net:8000")
        with patch("tools.transmit_ip.subprocess.run",
                   side_effect=[_proc(out=nostate)] * 3 + [_proc(out=running)]) as run, \
             patch("tools.transmit_ip.trusted_server", return_value=True), \
             patch("tools.transmit_ip.time.sleep"):
            assert tx.wait_tailnet(30) is True
        assert run.call_count == 4

    def test_wait_tailnet_waits_until_online(self):
        tx = IPTransmitter(override_url="http://server.example.ts.net:8000")
        with patch("tools.transmit_ip.tailscale_online", side_effect=[False, False, True]) as online, \
             patch("tools.transmit_ip.trusted_server", return_value=True), \
             patch("tools.transmit_ip.time.sleep"):
            assert tx.wait_tailnet(30) is True
        assert online.call_count == 3

    def test_wait_tailnet_waits_for_the_name_to_resolve(self):
        # Running, but MagicDNS doesn't answer for the server yet: trusted_server()
        # would refuse the POST, so keep waiting (011, 2026-11-18)
        tx = IPTransmitter(override_url="http://server.example.ts.net:8000")
        with patch("tools.transmit_ip.tailscale_online", return_value=True), \
             patch("tools.transmit_ip.trusted_server", side_effect=[False, False, True]) as trusted, \
             patch("tools.transmit_ip.time.sleep"):
            assert tx.wait_tailnet(30) is True
        assert trusted.call_count == 3

    def test_wait_tailnet_gives_up_if_the_name_never_resolves(self):
        tx = IPTransmitter(override_url="http://server.example.ts.net:8000")
        clock = itertools.count(0, 20)
        with patch("tools.transmit_ip.tailscale_online", return_value=True), \
             patch("tools.transmit_ip.trusted_server", return_value=False), \
             patch("tools.transmit_ip.time.sleep"), \
             patch("tools.transmit_ip.time.monotonic", side_effect=lambda: next(clock)):
            assert tx.wait_tailnet(30) is False

    def test_wait_tailnet_waits_when_it_cant_tell(self):
        # Status unreadable or the server not listed yet (None): wait for trust too
        tx = IPTransmitter(override_url="http://server.example.ts.net:8000")
        with patch("tools.transmit_ip.tailscale_online", side_effect=[None, None, True]), \
             patch("tools.transmit_ip.trusted_server", side_effect=[False, False, True]) as trusted, \
             patch("tools.transmit_ip.time.sleep"):
            assert tx.wait_tailnet(30) is True
        assert trusted.call_count == 3

    def test_wait_tailnet_waits_at_least_the_floor(self):
        # The main loop passes 30 s; a weak cellular link gets TAILNET_WAIT_MIN_S
        tx = IPTransmitter(override_url="http://server.example.ts.net:8000")
        clock = itertools.count(0, 10)
        with patch("tools.transmit_ip.tailscale_online", return_value=False) as online, \
             patch("tools.transmit_ip.time.sleep"), \
             patch("tools.transmit_ip.time.monotonic", side_effect=lambda: next(clock)):
            assert tx.wait_tailnet(30) is False
        assert online.call_count == transmit_ip.TAILNET_WAIT_MIN_S // 10

    def test_wait_tailnet_gives_up(self):
        tx = IPTransmitter(override_url="http://server.example.ts.net:8000")
        clock = itertools.count(0, 20)
        with patch("tools.transmit_ip.tailscale_online", return_value=False), \
             patch("tools.transmit_ip.time.sleep"), \
             patch("tools.transmit_ip.time.monotonic", side_effect=lambda: next(clock)):
            assert tx.wait_tailnet(30) is False

    def test_non_tailnet_server_needs_no_wait(self):
        tx = IPTransmitter(override_url="http://192.0.2.10:8000")
        with patch("tools.transmit_ip.tailscale_online") as online:
            assert tx.wait_tailnet(30) is True
        online.assert_not_called()


class TestMovedUnit:
    def test_moved_unit_sends_over_ip_even_with_lora_joined(self, tmp_path, monkeypatch):
        import json
        from tools import gps_home
        monkeypatch.setattr(gps_home, "HOME_PATH", str(tmp_path / "gps_home.json"))
        (tmp_path / "gps_home.json").write_text(json.dumps({"home": [10.0, 20.0], "moved": True}))
        tx = _tx(reachable=True)
        m = _run(tx, joined=True, wifi=True)
        assert m["result"]["success"] is True
        channels = tx.send_uplink.call_args[0][0]
        codes = {c["code"]: c["payload_hex"] for c in channels}
        assert codes["01 06"] == "00000001"

    def test_unmoved_unit_still_skips_ip_when_lora_joined(self, tmp_path, monkeypatch):
        from tools import gps_home
        monkeypatch.setattr(gps_home, "HOME_PATH", str(tmp_path / "gps_home.json"))
        tx = _tx(reachable=True)
        m = _run(tx, joined=True, wifi=True)
        assert m["result"]["status"] == "skipped_lora_joined"


class TestWiFiWhenLoRaTurnsUnhealthy:
    """A wake that started with LoRa healthy has the WiFi radio off; when the IP
    path finds LoRa unhealthy, the radio goes on before the reachability check."""

    def test_radio_on_before_reachability_when_lora_unhealthy(self):
        tx = _tx(reachable=True)
        order = []
        tx.is_reachable.side_effect = lambda **kw: order.append("reachable") or True
        m = _run(tx, joined=False, ensure_on=lambda **kw: order.append("wifi on"))
        m["ensure_on"].assert_called_once()
        assert order[:2] == ["wifi on", "reachable"]

    def test_radio_left_alone_when_lora_healthy(self):
        m = _run(_tx(reachable=True), joined=True)
        m["ensure_on"].assert_not_called()


class TestIPBacklogOnLoRaWakes:
    """The IP queue is sent on LoRa-healthy wakes: over WiFi when connected, over
    cellular only when its oldest reading is within a day of aging out."""

    @staticmethod
    def _tx(age_days):
        import time
        tx = _tx(reachable=True)
        tx.backlog_oldest.return_value = time.time() - age_days * 86400
        tx._drain_queue.return_value = {"drained": 2, "failed": False, "failed_file": None,
                                        "drained_ts": [11, 12]}
        return tx

    def test_drained_over_wifi(self):
        tx = self._tx(1)
        m = _run(tx, joined=True, wifi=True)
        assert m["result"]["status"] == "skipped_lora_joined"
        tx._drain_queue.assert_called_once_with(metered=False, stop_at=None)
        m["dedup"].assert_called_once_with([11, 12])
        tx.send_uplink.assert_not_called()
        m["up"].assert_not_called()

    def test_waits_for_wifi_while_far_from_aging_out(self):
        tx = self._tx(5)
        m = _run(tx, joined=True)
        tx._drain_queue.assert_not_called()
        m["up"].assert_not_called()

    def test_cellular_when_about_to_age_out(self):
        tx = self._tx(6.5)
        m = _run(tx, joined=True)
        m["up"].assert_called_once()
        tx._drain_queue.assert_called_once_with(metered=True, stop_at=None)
        m["down"].assert_called_once_with("Quectel")
        assert m["result"]["drained"] == 2

    def test_no_cellular_bring_up_past_the_drain_deadline(self):
        tx = self._tx(6.5)
        m = _run(tx, joined=True, deadline=-1.0)     # passed already
        m["up"].assert_not_called()
        tx._drain_queue.assert_not_called()

    def test_session_already_up_is_used_then_taken_down(self):
        tx = self._tx(6.5)
        m = _run(tx, joined=True, status=ON_DEMAND_UP)
        m["up"].assert_not_called()
        tx._drain_queue.assert_called_once_with(metered=True, stop_at=None)
        m["down"].assert_called_once_with("Quectel")

    def test_failed_cellular_up_is_taken_down(self):
        tx = self._tx(6.5)
        m = _run(tx, joined=True, up=False)
        tx._drain_queue.assert_not_called()
        m["down"].assert_called_once_with("Quectel")

    def test_failed_cellular_attempt_is_not_retried_for_a_while(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            tx = self._tx(6.5)
            tx.wait_tailnet.return_value = False    # the server can't be reached over cellular
            m = _run(tx, joined=True, lock_dir=d)
            m["up"].assert_called_once()
            tx = self._tx(6.5)
            m = _run(tx, joined=True, lock_dir=d)   # the next wake, within the retry time
            m["up"].assert_not_called()
            tx._drain_queue.assert_not_called()

    def test_successful_cellular_drain_does_not_hold_the_next_back(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            _run(self._tx(6.5), joined=True, lock_dir=d)
            m = _run(self._tx(6.5), joined=True, lock_dir=d)
            m["up"].assert_called_once()

    def test_no_cellular_connection_just_waits(self):
        tx = self._tx(6.5)
        m = _run(tx, joined=True, status={"exists": False, "active": False, "autoconnect": False})
        m["up"].assert_not_called()
        tx._drain_queue.assert_not_called()

    def test_empty_queue_does_nothing(self):
        tx = _tx(reachable=True)
        m = _run(tx, joined=True, wifi=True)
        tx._drain_queue.assert_not_called()
        tx.is_reachable.assert_not_called()


def test_backlog_oldest_skips_aged_out_entries(tmp_path):
    import time
    tx = IPTransmitter(config_path=str(tmp_path / "none.json"), queue_dir=str(tmp_path / "q"))
    assert tx.backlog_oldest() is None
    assert transmit_ip.ip_backlog_pending(str(tmp_path / "q")) is False
    now = time.time()
    tx._enqueue([{"code": "00 01", "payload_hex": "00"}], 1)
    tx._enqueue([{"code": "00 01", "payload_hex": "00"}], 2)
    files = sorted(os.listdir(tmp_path / "q"))
    for name, at in zip(files, (now - 30 * 86400, now - 3600)):
        path = tmp_path / "q" / name
        rec = json.loads(path.read_text())
        rec["enqueued_at"] = at
        path.write_text(json.dumps(rec))
    assert abs(tx.backlog_oldest() - (now - 3600)) < 1
    assert len(os.listdir(tmp_path / "q")) == 1     # the aged-out entry is dropped
    assert transmit_ip.ip_backlog_pending(str(tmp_path / "q"), str(tmp_path / "none.json")) is True


def test_aged_out_queue_is_emptied_and_does_not_keep_wifi_on(tmp_path, monkeypatch):
    import time
    from tools import wifi_policy
    q = tmp_path / "q"
    tx = IPTransmitter(config_path=str(tmp_path / "none.json"), queue_dir=str(q))
    tx._enqueue([{"code": "00 01", "payload_hex": "00"}], 1)
    (q / "junk.json").write_text("not json")
    name = next(f for f in os.listdir(q) if f != "junk.json")
    rec = json.loads((q / name).read_text())
    rec["enqueued_at"] = time.time() - 30 * 86400
    (q / name).write_text(json.dumps(rec))
    monkeypatch.setattr(transmit_ip, "_DEFAULT_QUEUE_DIR", str(q))
    monkeypatch.setattr(transmit_ip, "_DEFAULT_CONFIG_PATH", str(tmp_path / "none.json"))
    monkeypatch.setattr(transmit_ip.drop_counter, "record", lambda *a, **k: None)
    with patch.object(wifi_policy, "_session_active", return_value=False), \
         patch.object(wifi_policy, "_keep_on_param", return_value=False), \
         patch.object(wifi_policy, "_moved", return_value=False), \
         patch.object(wifi_policy, "_ip_fallback_due", return_value=False), \
         patch.object(wifi_policy, "radio_is_on", return_value=True), \
         patch.object(wifi_policy, "radio", return_value=True) as radio:
        assert wifi_policy.apply({"healthy": True}) == "WiFi off: LoRa is healthy"
    radio.assert_called_once_with(False)
    assert [f for f in os.listdir(q) if f.endswith(".json")] == []


class TestCellularWakeBudget:
    """cellular_wake_budget_s: the rest of the scheduled wake, never below the timeout."""

    @staticmethod
    def _param(awake):
        sched = {"start": 480, "end": 975, "interval": 60, "awake": awake}
        return lambda name, default=None: sched if name == "schedule" else default

    def test_rest_of_the_wake_less_the_margin(self):
        # 10 min awake, 2 min in: 600 - 120 - 180
        assert transmit_ip.cellular_wake_budget_s(90, get_param=self._param(10), uptime_s=120) == 300

    def test_never_below_the_configured_timeout(self):
        assert transmit_ip.cellular_wake_budget_s(90, get_param=self._param(10), uptime_s=400) == 90

    def test_capped_on_a_long_wake(self):
        assert transmit_ip.cellular_wake_budget_s(90, get_param=self._param(60), uptime_s=120) == \
            transmit_ip.CELLULAR_WAKE_MAX_S

    def test_emergency_mode_uses_the_configured_timeout(self):
        sched = {"start": 480, "end": 975, "interval": 60, "awake": 10}
        param = {"schedule": sched, "emergency_mode": True}
        assert transmit_ip.cellular_wake_budget_s(90, get_param=lambda n, d=None: param.get(n, d),
                                                  uptime_s=120) == 90

    def test_no_schedule_uses_the_configured_timeout(self):
        assert transmit_ip.cellular_wake_budget_s(90, get_param=lambda n, d=None: d, uptime_s=60) == 90

    def test_unreadable_schedule_uses_the_configured_timeout(self):
        def boom(name, default=None):
            raise OSError("no config")
        assert transmit_ip.cellular_wake_budget_s(90, get_param=boom, uptime_s=60) == 90


class TestProbeTcpMtu:
    """#377: the largest link MTU at which TCP gets through, smallest size first,
    stopping at the first failure."""

    def _run(self, monkeypatch, path, sudo_from=None, first_target_dead=False, blip_at=None, deadline=None):
        link = {"mtu": 1420}
        sets, tries = [], []
        blips = {"left": 2 if blip_at else 0}

        def set_link(iface, mtu):
            sets.append(mtu)
            if sudo_from is not None and mtu >= sudo_from:
                return False
            link["mtu"] = mtu
            return True

        def handshake(name, ip, iface="wwan0"):
            tries.append((link["mtu"], name))
            if link["mtu"] == blip_at and blips["left"]:        # signal lost for one round
                blips["left"] -= 1
                return False
            return not (first_target_dead and name == "derp") and link["mtu"] <= path
        monkeypatch.setattr(transmit_ip, "set_link_mtu", set_link)
        monkeypatch.setattr(transmit_ip, "link_mtu", lambda iface="wwan0": link["mtu"])
        monkeypatch.setattr(transmit_ip, "tls_handshake_ok", handshake)
        res = transmit_ip.probe_tcp_mtu(targets=[("derp", "192.0.2.1"), ("one", "1.1.1.1")], deadline=deadline)
        return res, sets, tries

    def test_stops_at_the_first_size_that_fails(self, monkeypatch):
        (mtu, note), sets, tries = self._run(monkeypatch, path=1430)
        assert (mtu, note) == (1430, "TCP stalls at 1440")
        assert sets == [1280, 1380, 1400, 1420, 1430, 1440]        # never 1460 or 1500
        # every target, twice, before calling it a stall
        assert tries[-4:] == [(1440, "derp"), (1440, "one"), (1440, "derp"), (1440, "one")]

    def test_one_lost_round_does_not_lower_the_mtu(self, monkeypatch):
        (mtu, _), sets, _ = self._run(monkeypatch, path=1430, blip_at=1380)
        assert mtu == 1430 and sets == [1280, 1380, 1400, 1420, 1430, 1440]

    def test_stops_when_out_of_time_keeping_what_passed(self, monkeypatch):
        clock = iter([0, 0, 100, 100])      # checked once per size: 1280 and 1380 in time
        monkeypatch.setattr(transmit_ip.time, "monotonic", lambda: next(clock))
        (mtu, note), sets, _ = self._run(monkeypatch, path=1500, deadline=50)
        assert (mtu, note) == (1380, "out of time before trying 1400") and sets == [1280, 1380]

    def test_full_path_and_nothing_at_all(self, monkeypatch):
        assert self._run(monkeypatch, path=1500)[0] == (1500, "TCP passes at every size tried")
        (mtu, note), sets, _ = self._run(monkeypatch, path=1000)
        assert (mtu, note) == (None, "TCP fails even at 1280") and sets == [1280]

    def test_a_dead_first_target_falls_back(self, monkeypatch):
        assert self._run(monkeypatch, path=1430, first_target_dead=True)[0][0] == 1430

    def test_link_that_cannot_be_set(self, monkeypatch):
        (mtu, note), _, tries = self._run(monkeypatch, path=1500, sudo_from=1280)
        assert mtu is None and "needs sudo" in note and tries == []
        (mtu, note), _, _ = self._run(monkeypatch, path=1500, sudo_from=1460)
        assert mtu == 1440 and "needs sudo" in note

    def test_targets_are_the_home_relay_then_the_fallback(self):
        status = json.dumps({"Self": {"Relay": "nyc"}})
        derp = json.dumps({"Regions": {"1": {"RegionCode": "nyc", "Nodes": [
            {"HostName": "derp1i.tailscale.com", "IPv4": "199.38.181.103"}]},
            "12": {"RegionCode": "ord", "Nodes": [{"HostName": "derp12e.tailscale.com", "IPv4": "209.177.158.15"}]}}})
        with patch("tools.transmit_ip.subprocess.run", side_effect=[_proc(out=status), _proc(out=derp)]):
            assert transmit_ip.mtu_probe_targets() == [("derp1i.tailscale.com", "199.38.181.103"),
                                                       transmit_ip.MTU_PROBE_FALLBACK]
        with patch("tools.transmit_ip.subprocess.run", side_effect=OSError("no tailscale")):
            assert transmit_ip.mtu_probe_targets() == [transmit_ip.MTU_PROBE_FALLBACK]
        # STUN-only and IPv4-less nodes are skipped; no home relay or bad JSON: the fallback only
        nodes = json.dumps({"Regions": {"1": {"RegionCode": "nyc", "Nodes": [
            {"HostName": "stun1.tailscale.com", "IPv4": "192.0.2.5", "STUNOnly": True},
            {"HostName": "derp1a.tailscale.com", "IPv4": "none"},
            {"HostName": "derp1b.tailscale.com"},
            {"HostName": "derp1c.tailscale.com", "IPv4": "192.0.2.7"}]}}})
        with patch("tools.transmit_ip.subprocess.run", side_effect=[_proc(out=status), _proc(out=nodes)]):
            assert transmit_ip.mtu_probe_targets()[0] == ("derp1c.tailscale.com", "192.0.2.7")
        for st, dm in ((json.dumps({"Self": {}}), nodes), ("not json", nodes)):
            with patch("tools.transmit_ip.subprocess.run", side_effect=[_proc(out=st), _proc(out=dm)]):
                assert transmit_ip.mtu_probe_targets() == [transmit_ip.MTU_PROBE_FALLBACK]

    def test_handshake_is_bound_to_the_interface_and_fails_on_a_stall(self):
        import socket
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.connect.side_effect = socket.timeout("timed out")
        with patch("tools.transmit_ip.socket.socket", return_value=sock):
            assert transmit_ip.tls_handshake_ok("derp1i.tailscale.com", "199.38.181.103") is False
        sock.setsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"wwan0")
        sock.settimeout.assert_called_with(transmit_ip.MTU_PROBE_TIMEOUT_S)
        # a completed handshake: True, with the relay's name for SNI and no certificate check
        sock = MagicMock()
        sock.__enter__.return_value = sock
        ctx = MagicMock()
        with patch("tools.transmit_ip.socket.socket", return_value=sock), \
                patch("ssl.create_default_context", return_value=ctx):
            assert transmit_ip.tls_handshake_ok("derp1i.tailscale.com", "199.38.181.103") is True
        sock.connect.assert_called_with(("199.38.181.103", 443))
        assert ctx.wrap_socket.call_args.kwargs["server_hostname"] == "derp1i.tailscale.com"
        assert ctx.check_hostname is False
        # TLS 1.0 and 1.1 are refused (CodeQL; every DERP relay and 1.1.1.1 speak 1.3)
        import ssl
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2

    def test_default_route_iface(self):
        with patch("tools.transmit_ip.subprocess.run",
                   return_value=_proc(out="1.1.1.1 via 10.145.60.218 dev wwan0 src 10.145.60.217 uid 1000\n")) as run:
            assert transmit_ip.default_route_iface() == "wwan0"
        assert run.call_args[0][0] == ["ip", "route", "get", "1.1.1.1"]     # the route the kernel picks
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(out="")):
            assert transmit_ip.default_route_iface() == ""


class TestLinkMtu:
    def test_reads_sysfs_and_sets_with_sudo(self, tmp_path, monkeypatch):
        monkeypatch.setattr(transmit_ip, "SYSFS_NET", str(tmp_path))
        (tmp_path / "wwan0").mkdir()
        (tmp_path / "wwan0" / "mtu").write_text("1420\n")
        assert transmit_ip.link_mtu() == 1420 and transmit_ip.link_mtu("wwan9") == 0
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc()) as run:
            assert transmit_ip.set_link_mtu("wwan0", 1430) is True
        assert run.call_args[0][0] == ["sudo", "-n", "ip", "link", "set", "wwan0", "mtu", "1430"]
        with patch("tools.transmit_ip.subprocess.run", return_value=_proc(1)):
            assert transmit_ip.set_link_mtu("wwan0", 1430) is False


# ── power_on_modem: USB only under the power lock (#382) ─────────────────────

@pytest.mark.parametrize("held, acquired", [(True, True), (False, False)])
def test_power_on_modem_acquires_usb_only_under_the_lock(monkeypatch, held, acquired):
    import contextlib
    from unittest.mock import MagicMock
    from tools import lock_utils, usb_power
    import tools.transmit_ip as tip

    @contextlib.contextmanager
    def turn(_what):
        yield held
    acquire = MagicMock(return_value=True)
    monkeypatch.setattr(lock_utils, "upload_power_turn", turn)
    monkeypatch.setattr(usb_power, "holders", lambda: [])
    monkeypatch.setattr(usb_power, "acquire", acquire)
    monkeypatch.setattr(tip, "MODEM_POWER_ON_SETTLE_S", 0)
    tip.power_on_modem()
    assert acquire.called is acquired


def test_backlog_bring_up_that_raises_still_takes_cellular_down(tmp_path, monkeypatch):
    # drain_on_lora_wake: power_on_modem may already hold USB when cellular_up
    # raises; the teardown must still run (#382 review)
    import time as _t
    from unittest.mock import MagicMock
    from tools import ip_backlog, lock_utils, cellular_health
    import tools.transmit_ip as tip
    monkeypatch.setattr(lock_utils, "CELLULAR_USERS_LOCK", str(tmp_path / "users.lock"))
    monkeypatch.setattr(lock_utils, "CELLULAR_TEARDOWN_OWED", str(tmp_path / "owed"))
    monkeypatch.setattr(lock_utils, "CELLULAR_CONNECT_LOCK", str(tmp_path / "connect.lock"))
    monkeypatch.setattr(lock_utils, "PowerHold", MagicMock())
    monkeypatch.setattr(ip_backlog, "STATE_PATH", str(tmp_path / "ip_backlog.json"))
    monkeypatch.setattr(cellular_health, "STATE_PATH", str(tmp_path / "cellular_health.json"))
    monkeypatch.setattr(cellular_health, "policy", lambda *a, **k: cellular_health.Policy(True, False, False, ""))
    monkeypatch.setattr(tip, "wifi_connected", lambda: False)
    monkeypatch.setattr(tip, "drain_deadline", lambda *a, **k: None)
    monkeypatch.setattr(tip, "cellular_status", lambda c: {"active": False})
    monkeypatch.setattr(tip, "power_on_modem", lambda: None)
    down = MagicMock()
    monkeypatch.setattr(tip, "cellular_down", down)

    def boom(conn, timeout):
        raise RuntimeError("nmcli crashed")
    monkeypatch.setattr(tip, "cellular_up", boom)
    tx = MagicMock()
    tx.backlog_oldest.return_value = _t.time() - 7 * 86400 + 3600     # ages out in an hour
    tx.max_queue_age_days = 7
    tx.cellular_connect_timeout_s = 90
    with pytest.raises(RuntimeError):
        ip_backlog.drain_on_lora_wake(tx, "Quectel", on_demand=True, cellular_active=False)
    down.assert_called_once_with("Quectel")


def _backlog_cellular(tmp_path, monkeypatch, drain=None, failed_recently=None, while_waiting=None,
                      used_bytes=0, policy=None, up=True, up_effect=None, drain_effect=None):
    """drain_on_lora_wake over cellular with the real cellular_health state;
    returns (cellular_up mock, the state file's path)."""
    import json
    import time as _t
    from unittest.mock import MagicMock
    from tools import ip_backlog, lock_utils, cellular_health
    import tools.transmit_ip as tip
    monkeypatch.setattr(lock_utils, "CELLULAR_USERS_LOCK", str(tmp_path / "users.lock"))
    monkeypatch.setattr(lock_utils, "CELLULAR_TEARDOWN_OWED", str(tmp_path / "owed"))
    monkeypatch.setattr(lock_utils, "CELLULAR_CONNECT_LOCK", str(tmp_path / "connect.lock"))
    monkeypatch.setattr(lock_utils, "PowerHold", MagicMock())
    monkeypatch.setattr(ip_backlog, "STATE_PATH", str(tmp_path / "ip_backlog.json"))
    state = tmp_path / "cellular_health.json"
    monkeypatch.setattr(cellular_health, "STATE_PATH", str(state))
    monkeypatch.setattr(cellular_health, "_boot", lambda: "t1")
    from tools import cellular_usage
    usage = tmp_path / "cellular_usage.json"
    usage.write_text(json.dumps({"total_bytes": used_bytes}))
    monkeypatch.setattr(cellular_usage, "STATE_PATH", str(usage))
    monkeypatch.setattr(cellular_health, "_today", lambda: "2026-12-06")

    pol = policy or cellular_health.Policy(True, False, False, "")
    monkeypatch.setattr(cellular_health, "policy", lambda *a, **k: pol)
    if failed_recently is not None:
        monkeypatch.setattr(cellular_health, "failed_recently", lambda *a, **k: failed_recently)
    monkeypatch.setattr(tip, "wifi_connected", lambda: False)
    monkeypatch.setattr(tip, "drain_deadline", lambda *a, **k: None)
    def status(c):
        # Called once the connect lock is held: another upload's bring-up ended
        # while this waited for the lock
        if while_waiting:
            while_waiting(cellular_health)
        return {"active": False}
    monkeypatch.setattr(tip, "cellular_status", status)
    monkeypatch.setattr(tip, "power_on_modem", lambda: None)
    monkeypatch.setattr(tip, "cellular_down", MagicMock())
    up = MagicMock(return_value=up, side_effect=up_effect)
    monkeypatch.setattr(tip, "cellular_up", up)
    tx = MagicMock()
    tx.backlog_oldest.return_value = _t.time() - 7 * 86400 + 3600     # ages out in an hour
    tx.max_queue_age_days = 7
    tx.cellular_connect_timeout_s = 90
    tx.wait_tailnet.return_value = True
    tx._drain_queue.return_value = drain
    tx._drain_queue.side_effect = drain_effect
    ip_backlog.drain_on_lora_wake(tx, "Quectel", on_demand=True, cellular_active=False)
    return up, state


def test_backlog_drain_out_of_time_does_not_use_the_days_capped_connection(tmp_path, monkeypatch):
    # The link came up but the wake's time ran out before anything was sent:
    # past the data cap, that isn't the day's connection (#383 review)
    import json
    _, state = _backlog_cellular(tmp_path, monkeypatch, drain={
        "drained": 0, "failed": False, "failed_file": None, "drained_ts": [], "out_of_time": True})
    st = json.loads(state.read_text())
    assert not st.get("cap_done")
    assert st.get("consecutive_failures", 0) == 0       # the link itself worked


def test_backlog_drain_that_sends_uses_the_days_capped_connection(tmp_path, monkeypatch):
    import json
    _, state = _backlog_cellular(tmp_path, monkeypatch, drain={
        "drained": 2, "failed": False, "failed_file": None, "drained_ts": [1, 2], "out_of_time": False})
    assert json.loads(state.read_text())["cap_done"] is True


def test_backlog_does_not_bring_up_cellular_after_a_failure_this_wake(tmp_path, monkeypatch):
    # An upload's bring-up already failed this wake: the backlog doesn't spend
    # another (past the data cap, another of the day's tries)
    up, _ = _backlog_cellular(tmp_path, monkeypatch, failed_recently=True)
    up.assert_not_called()


def test_backlog_rechecks_under_the_lock_for_a_failure_while_it_waited(tmp_path, monkeypatch):
    # An upload's bring-up was still open when the backlog looked, and failed
    # while the backlog waited for the connect lock (#383 review)
    def upload_fails(ch):
        ch.record_start()
        ch.record_attempt(False, 90.0)
    up, _ = _backlog_cellular(tmp_path, monkeypatch, while_waiting=upload_fails)
    up.assert_not_called()


def test_backlog_rechecks_under_the_lock_for_the_days_capped_connection(tmp_path, monkeypatch):
    # Past the data cap, an upload delivered while the backlog waited for the lock
    def upload_delivers(ch):
        ch.record_start()
        ch.record_attempt(True, 30.0)
    up, _ = _backlog_cellular(tmp_path, monkeypatch, while_waiting=upload_delivers,
                              used_bytes=451_000_000)
    up.assert_not_called()


def test_backlog_under_the_cap_is_not_held_by_an_earlier_delivery(tmp_path, monkeypatch):
    def upload_delivers(ch):
        ch.record_start()
        ch.record_attempt(True, 30.0)
    up, _ = _backlog_cellular(tmp_path, monkeypatch, while_waiting=upload_delivers, drain={
        "drained": 1, "failed": False, "failed_file": None, "drained_ts": [1], "out_of_time": False})
    up.assert_called_once()


def _backlog_failure_recorded(tmp_path):
    return (tmp_path / "ip_backlog.json").exists()


def test_backlog_policy_skip_is_not_recorded_as_a_failure(tmp_path, monkeypatch):
    # Choosing not to connect (a limit) isn't a failed attempt: it doesn't hold
    # the backlog off cellular for CELLULAR_RETRY_S
    from tools import cellular_health
    up, _ = _backlog_cellular(tmp_path, monkeypatch,
                              policy=cellular_health.Policy(False, False, False, "daily budget used"))
    up.assert_not_called()
    assert not _backlog_failure_recorded(tmp_path)


def test_backlog_skip_under_the_lock_is_not_recorded_as_a_failure(tmp_path, monkeypatch):
    up, _ = _backlog_cellular(tmp_path, monkeypatch, failed_recently=True)
    up.assert_not_called()
    assert not _backlog_failure_recorded(tmp_path)


def test_backlog_failed_bring_up_is_still_recorded(tmp_path, monkeypatch):
    up, _ = _backlog_cellular(tmp_path, monkeypatch, up=False)
    up.assert_called_once()
    assert _backlog_failure_recorded(tmp_path)


def test_backlog_bring_up_that_raises_is_recorded_as_a_failure(tmp_path, monkeypatch):
    # An exception is a failed attempt too: the CELLULAR_RETRY_S wait starts
    with pytest.raises(RuntimeError):
        _backlog_cellular(tmp_path, monkeypatch, up_effect=RuntimeError("nmcli crashed"))
    assert _backlog_failure_recorded(tmp_path)


def test_backlog_drain_that_raises_is_recorded_as_a_failure(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError):
        _backlog_cellular(tmp_path, monkeypatch, drain_effect=RuntimeError("disk error"))
    assert _backlog_failure_recorded(tmp_path)
