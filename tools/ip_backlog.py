"""The IP queue on a wake where LoRa is healthy.

ip_uplink_transmit (ticktalk_main.py) drains the IP queue (data/ip_uplink_pending)
before each live IP upload, but a wake where LoRa is healthy makes no IP upload.
A reading queued while neither LoRa nor the server could be reached may exist only
there, so on a unit whose LoRa stays healthy it aged out after
ip_upload.max_queue_age_days. drain_on_lora_wake sends it on such wakes.
"""

import json
import os
import time

# The IP backlog goes over cellular on a LoRa-healthy wake only when its oldest
# reading would otherwise age out (ip_upload.max_queue_age_days) within this long
CELLULAR_WINDOW_S = 24 * 3600
# After a cellular attempt that sent nothing (no link, no server, a failed send),
# the next one waits this long, so an unreachable server doesn't bring the modem
# up on every wake inside the window
CELLULAR_RETRY_S = 3 * 3600
STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "ip_backlog.json")


def _last_cellular_failure() -> float:
    try:
        with open(STATE_PATH) as f:
            return float(json.load(f).get("cellular_failed_at", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0


def _record_cellular_failure() -> None:
    try:
        from tools import config_io
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        config_io.write_json(STATE_PATH, {"cellular_failed_at": time.time()}, mode=0o644)
    except Exception as exc:   # noqa: BLE001
        print(f"⚠️ IP backlog: could not record the failed attempt: {exc}")


def _bring_up_spent() -> str:
    """Why this wake shouldn't bring up cellular again, "" if it may: an upload's
    bring-up failed this wake, or past the data cap the day's connection was
    made or its tries are used (tools/cellular_health.py). "" if unknown."""
    try:
        from tools import cellular_health
        if cellular_health.failed_recently():
            return "a cellular bring-up failed this wake"
        return cellular_health.capped_day_spent()
    except Exception:   # noqa: BLE001
        return ""


def drain_on_lora_wake(tx, cell, on_demand, cellular_active):
    """Send the IP queue on a wake where LoRa is healthy and no live IP upload runs.

    A reading queued while neither LoRa nor the server could be reached may exist
    only there, and the queue was drained only by IP uploads, which a LoRa-healthy
    wake skips: so it aged out. Now it is sent:
    - over WiFi whenever WiFi is connected (wifi_policy keeps the radio on while
      the queue holds readings), at no data cost;
    - over cellular only when the oldest reading would age out within
      CELLULAR_WINDOW_S, with the usual metered cap per wake (5 readings or
      200 KB), and not within CELLULAR_RETRY_S of a failed attempt. A
      session already up is used; one brought up here is taken down again, and
      its bytes are counted like any other (tools/cellular_usage.py).
    Either drain stops near the scheduled end of the wake (drain_deadline).
    Returns the drain result, or None when nothing was sent."""
    from tools.transmit_ip import cellular_down, cellular_status, cellular_up, drain_deadline, wifi_connected
    from tools import lora_store_forward as _lsf

    oldest = tx.backlog_oldest()
    if oldest is None:
        return None
    left_s = oldest + tx.max_queue_age_days * 86400 - time.time()
    drain = None
    if wifi_connected():
        if not tx.is_reachable(timeout_s=5):
            print("📶 IP backlog: WiFi is up but the server isn't reachable — sending it later")
            return None
        drain = tx._drain_queue(metered=False, stop_at=drain_deadline())
    elif left_s > CELLULAR_WINDOW_S:
        print(f"📶 IP backlog waits for WiFi (the oldest reading ages out in {left_s / 3600:.0f} h)")
        return None
    elif not on_demand:
        print(f"⚠️ IP backlog ages out in {max(0, left_s) / 3600:.0f} h and there is no WiFi or cellular to send it")
        return None
    elif (deadline := drain_deadline()) is not None and time.monotonic() >= deadline:
        print("📶 IP backlog: too close to the end of the wake to bring up cellular — sending it later")
        return None
    elif 0 <= time.time() - _last_cellular_failure() < CELLULAR_RETRY_S:
        print(f"📶 IP backlog: the last cellular attempt failed less than "
              f"{CELLULAR_RETRY_S // 3600} h ago — not trying again yet")
        return None
    else:
        from tools.lock_utils import CellularUsers, PowerHold
        power = PowerHold()
        users = CellularUsers()
        users.join()
        started = False
        opened = False      # record_start ran and no record_attempt closed it yet
        skipped = False     # chose not to connect (a limit): not a failed attempt
        judged = False      # the attempt's failure was recorded, or found not to be one
        try:
            # Connecting runs without the power lock (captures don't wait behind it,
            # #381), under the connect lock (one bring-up at a time); each request
            # attempt then takes its turn on the power lock (tx.lock_posts)
            pol = None
            if not cellular_active:
                # The backoff, brownout guard and daily budget (tools/cellular_health.py)
                # apply here too: this optional sender waits whenever any of them limits cellular
                try:
                    from tools import cellular_health
                    # decide_skip: on a LoRa-healthy wake nothing else makes the every-other-wake call
                    pol = cellular_health.policy()
                except Exception:
                    pol = None
            if cellular_active:
                reachable = tx.wait_tailnet(30)
            elif pol is not None and (not pol.try_cellular or pol.brownout or pol.budget_used):
                # Not on the failure count alone: on a LoRa-healthy unit this is the only
                # cellular try, so blocking on it would never let a success reset it
                print(f"📶 IP backlog: not bringing up {cell} ({pol.reason}) — sending later")
                reachable = False
                skipped = True
            else:
                from tools.lock_utils import cellular_connect_lock
                hold = cellular_connect_lock(tx.cellular_connect_timeout_s + 40)
                stuck = False
                try:
                    hold.__enter__()
                except TimeoutError:
                    hold = None
                    stuck = True    # another bring-up ran past its timeout: don't add a second
                except OSError:
                    hold = None     # lock file unusable: go on without it
                try:
                    if stuck:
                        print(f"⚠️ IP backlog: another {cell} bring-up is still going — sending later")
                        reachable = False
                    elif cellular_status(cell)["active"]:
                        reachable = tx.wait_tailnet(30)     # another upload brought it up
                    elif (why := _bring_up_spent()):
                        # Checked under the connect lock: an upload's bring-up may have
                        # ended while this waited for it
                        print(f"📶 IP backlog: not bringing up {cell} ({why}) — sending later")
                        reachable = False
                        skipped = True
                    else:
                        print(f"📶 IP backlog ages out in {max(0, left_s) / 3600:.0f} h — bringing up {cell} to send it")
                        t0 = time.monotonic()
                        try:
                            from tools import cellular_health
                            cellular_health.record_start()
                            opened = True
                        except Exception:
                            pass
                        from tools.transmit_ip import power_on_modem
                        p0 = time.monotonic()
                        power_on_modem()
                        # Within the wake: never past the drain deadline (the end less its
                        # margin), less any wait for the power lock
                        budget = int(tx.cellular_connect_timeout_s - (time.monotonic() - p0))
                        dl = drain_deadline()
                        if dl is not None:
                            budget = min(budget, int(dl - time.monotonic()))
                        try:
                            started = cellular_up(cell, budget) if budget >= 20 else False
                        except Exception:
                            # power_on_modem may hold USB already: leave the teardown owed
                            users.request_teardown()
                            raise
                        if not started:
                            users.request_teardown()    # give USB back and stop a late activation
                            try:
                                from tools import cellular_health
                                cellular_health.record_attempt(False, time.monotonic() - t0)
                                opened = False
                            except Exception:
                                pass
                        reachable = started and tx.wait_tailnet(30)
                finally:
                    if hold is not None:
                        hold.__exit__(None, None, None)
            tx.lock_posts = True
            if reachable:
                drain = tx._drain_queue(metered=True, stop_at=drain_deadline())
            elif not skipped:
                print(f"⚠️ IP backlog: server not reachable over {cell}")
            # A skip isn't a failed attempt: it doesn't start the CELLULAR_RETRY_S wait
            if not skipped and (not drain or drain["failed"]):
                _record_cellular_failure()
            judged = True
            # The link worked if anything was delivered or nothing failed (a drain
            # stopped by the time limit before sending); also over a session already up
            link_ok = bool(drain and (drain.get("drained") or not drain["failed"]))
            if started or (cellular_active and link_ok):
                try:
                    from tools import cellular_health
                    cellular_health.record_attempt(link_ok, time.monotonic() - t0 if started else 0.0,
                                                   close_open=started,
                                                   delivered=bool(drain and drain.get("drained")))
                    if started:
                        opened = False
                except Exception:
                    pass

        finally:
            if not judged and not skipped:
                # An exception (cellular_up, wait_tailnet, the drain) is a failed
                # attempt too: start the CELLULAR_RETRY_S wait
                _record_cellular_failure()
            if opened:      # an exception skipped the outcome: close the attempt as failed
                try:
                    from tools import cellular_health
                    cellular_health.record_attempt(False, time.monotonic() - t0)
                except Exception:
                    pass
            def _down():
                try:
                    cellular_down(cell)
                except Exception as exc:
                    print(f"⚠️ IP backlog: could not take {cell} down: {exc}")
                    raise
            try:
                if users.leave(started, teardown=_down) and started:
                    print(f"📶 IP backlog: {cell} taken down")
            except Exception as exc:
                print(f"⚠️ IP backlog: cellular users check failed: {exc}")
            power.release()
    if not drain:
        return None
    if drain["drained"]:
        print(f"✅ IP backlog: sent {drain['drained']} queued reading(s)")
    if drain["failed"]:
        print(f"⚠️ IP backlog: send failed on {drain['failed_file']} — the rest waits")
    if drain.get("drained_ts"):
        _lsf.remove_delivered(drain["drained_ts"])
    return drain
