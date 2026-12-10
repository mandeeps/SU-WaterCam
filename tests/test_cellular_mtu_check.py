"""Cellular MTU check (tools/cellular_mtu_check.py): the sweep, what it reads from
Tailscale and the kernel, the transfers, the confirm, the job's cleanup, and what
field setup saves. Every system call is replaced; run in a container
(--network=none) like the other system-command tests."""
import hashlib
import io
import json
import os
import subprocess

import pytest

from tools import cellular_mtu_check as m


# ── a fake unit for the sweep ────────────────────────────────────────────────

class FakeProbe(m.Probe):
    """Passes sizes up to `limit`; per-size overrides in `script` (a list of
    outcomes to give in turn: "pass", "fail", "direct", "route", "advmss", "http")."""

    def __init__(self, limit=1430, script=None, local="10.0.0.2"):
        self.limit, self.script, self.local = limit, dict(script or {}), local
        self.size, self.sets, self.reconnects = None, [], 0

    def _next(self):
        s = self.script.get(self.size)
        return s.pop(0) if s else None

    def set_mtu(self, size):
        self.size = size
        self.sets.append(size)
        self.current = self._next()
        return True

    def reconnect(self):
        self.reconnects += 1
        return True

    def wait_server(self, timeout_s):
        return True

    def default_iface(self):
        return "wlan0" if self.current == "route" else "wwan0"

    def server_path(self):
        direct = self.current == "direct"
        return {"relayed": not direct, "relay": "nyc", "cur_addr": "1.2.3.4:41641" if direct else ""}

    def relay_conn(self, relay):
        adv = self.size - 52 + (1 if self.current == "advmss" else 0)
        return {"local": self.local, "remote": "199.38.181.103", "remote_port": 443, "advmss": adv}

    def transfer(self):
        if self.current == "http":
            return m.Transfer(False, "upload refused: HTTP 429", http_error=True)
        ok = self.current == "pass" or (self.current is None and self.size <= self.limit)
        return m.Transfer(ok, "" if ok else "download stalled")


def test_sweep_stops_at_the_first_size_that_fails_twice():
    p = FakeProbe(limit=1430)
    s = m.sweep(p)
    assert (s.best, s.complete) == (1430, True)
    assert [r["size"] for r in s.records if r["outcome"] == m.FAIL] == [1440, 1440]
    assert 1460 not in p.sets
    assert p.reconnects == len(s.records)          # a new relay connection for every try


def test_a_single_failure_gets_a_second_try():
    s = m.sweep(FakeProbe(limit=1430, script={1400: ["fail", "pass"]}))
    assert (s.best, s.complete) == (1430, True)


def test_every_size_passing_gives_the_cap_and_never_more():
    p = FakeProbe(limit=1500)
    s = m.sweep(p)
    assert (s.best, s.complete, s.stop) == (1460, True, "every size passed")
    assert max(p.sets) == m.MTU_CAP == 1460


def test_nothing_passes():
    s = m.sweep(FakeProbe(limit=1300))
    assert (s.best, s.complete) == (None, True)


def test_a_direct_path_is_untested_not_a_pass():
    s = m.sweep(FakeProbe(limit=1460, script={1400: ["direct"]}))
    assert (s.best, s.complete, s.direct) == (1380, False, True)


def test_wifi_taking_the_route_is_untested():
    s = m.sweep(FakeProbe(limit=1460, script={1380: ["route"]}))
    assert (s.best, s.complete, s.direct) == (1360, False, False)
    assert "default route is wlan0" in s.stop


def test_a_relay_connection_at_the_wrong_size_is_untested():
    s = m.sweep(FakeProbe(limit=1460, script={1420: ["advmss"]}))
    assert (s.best, s.complete) == (1400, False)
    assert "advmss" in s.stop


def test_a_server_refusal_stops_the_sweep_and_is_no_size_verdict():
    s = m.sweep(FakeProbe(limit=1460, script={1400: ["http"]}))
    assert (s.best, s.complete) == (1380, False)
    assert s.records[-1]["outcome"] == m.ERROR and "429" in s.stop
    assert len([r for r in s.records if r["size"] == 1400]) == 1      # not retried as a stall


def test_out_of_time_keeps_what_passed():
    t = iter([0, 0, 0, 999, 999])
    s = m.sweep(FakeProbe(limit=1460), deadline=100, clock=lambda: next(t))
    assert (s.best, s.complete) == (1400, False)
    assert s.stop.startswith("out of time")


# ── what Tailscale and the kernel say ────────────────────────────────────────

SS_005 = """Recv-Q Send-Q Local Address:Port   Peer Address:Port Process
0      0         10.20.30.40:34594 199.38.181.103:443  users:(("tailscaled",pid=825,fd=30))
\t cubic wscale:7,9 rto:580 mss:1348 pmtu:1400 rcvmss:1348 advmss:1348 cwnd:10
0      0         10.20.30.40:51000 52.1.2.3:443  users:(("tailscaled",pid=825,fd=12))
\t cubic mss:1448 pmtu:1500 rcvmss:536 advmss:1448
0      0         [2600:1::5]:40000 [2a05:d014::1]:443
\t cubic mss:1368 pmtu:1440 rcvmss:1368 advmss:1368
"""


def test_parse_ss_reads_each_connection():
    conns = m.parse_ss(SS_005)
    assert conns[0] == {"local": "10.20.30.40", "local_port": 34594, "remote": "199.38.181.103",
                        "remote_port": 443, "advmss": 1348, "rcvmss": 1348, "mss": 1348, "pmtu": 1400}
    assert conns[2]["local"] == "2600:1::5" and conns[2]["advmss"] == 1368


def test_the_relay_connection_is_picked_by_local_and_relay_address():
    conns = m.parse_ss(SS_005)
    assert m.relay_connection(conns, ["10.20.30.40"], ["199.38.181.103"])["local_port"] == 34594
    assert m.relay_connection(conns, ["10.9.9.9"], ["199.38.181.103"]) is None       # Wi-Fi's address
    assert m.relay_connection(conns, ["10.20.30.40"], ["9.9.9.9"]) is None


def test_expected_advmss_allows_for_headers_and_timestamps():
    assert m.expected_advmss(1400, "10.20.30.40") == 1348
    assert m.expected_advmss(1500, "10.20.30.40") == 1448
    assert m.expected_advmss(1440, "2600:1::5") == 1368


STATUS = {"Peer": {
    "a": {"HostName": "api-server", "DNSName": "api-server.example.ts.net.", "CurAddr": "",
          "Relay": "nyc", "PeerRelay": "", "TailscaleIPs": ["100.1.1.1"]},
    "b": {"HostName": "laptop", "DNSName": "laptop.example.ts.net.", "CurAddr": "108.1.2.3:41641",
          "Relay": "nyc", "PeerRelay": "", "TailscaleIPs": ["100.2.2.2"]},
    "c": {"HostName": "other", "DNSName": "other.example.ts.net.", "CurAddr": "", "Relay": "ord",
          "PeerRelay": "100.9.9.9:7777", "TailscaleIPs": ["100.3.3.3"]},
}}


def test_peer_path_relayed_direct_and_peer_relay():
    srv = m.peer_path(STATUS, m.server_matcher("api-server.example.ts.net"))
    assert srv["relayed"] and srv["relay"] == "nyc"
    assert m.peer_path(STATUS, m.ip_matcher("100.2.2.2"))["relayed"] is False
    assert m.peer_path(STATUS, m.ip_matcher("100.3.3.3"))["relayed"] is False   # a peer relay isn't DERP
    assert m.peer_path(STATUS, m.ip_matcher("100.7.7.7")) is None


def test_derp_addresses_of_one_region():
    derp = {"Regions": {"1": {"RegionCode": "nyc", "Nodes": [
        {"IPv4": "199.38.181.103", "IPv6": "2607:f740::1"}, {"STUNOnly": True, "IPv4": "1.1.1.1"},
        {"IPv4": "none", "IPv6": ""}]}, "2": {"RegionCode": "ord", "Nodes": [{"IPv4": "2.2.2.2"}]}}}
    assert m.derp_addresses(derp, "nyc") == ["199.38.181.103", "2607:f740::1"]


# ── the transfers ────────────────────────────────────────────────────────────

class FakeResp:
    def __init__(self, status=200, js=None, chunks=(), exc=None):
        self.status_code, self._js, self._chunks, self._exc = status, js, chunks, exc

    def json(self):
        return self._js

    def iter_content(self, n):
        for c in self._chunks:
            yield c
        if self._exc:
            raise self._exc

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeSession:
    def __init__(self, post=None, get=None, echo=True):
        self.post_resp, self.get_resp, self.echo, self.sent = post, get, echo, None

    def post(self, url, data=None, **kw):
        self.sent = data
        if isinstance(self.post_resp, Exception):
            raise self.post_resp
        if self.post_resp is None and self.echo:
            return FakeResp(js={"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        return self.post_resp

    def get(self, url, **kw):
        if isinstance(self.get_resp, Exception):
            raise self.get_resp
        return self.get_resp


def _full():
    return FakeResp(chunks=[b"x" * 65536] * 4)


def test_transfer_passes_with_every_byte_both_ways():
    t = m.bulk_transfer(FakeSession(get=_full()), "http://s:8000", "d", {})
    assert t.ok and not t.http_error


def test_transfer_fails_when_the_upload_hash_differs():
    s = FakeSession(post=FakeResp(js={"bytes": m.MTU_CHECK_BYTES, "sha256": "0" * 64}), get=_full())
    assert not m.bulk_transfer(s, "http://s:8000", "d", {}).ok


def test_transfer_fails_on_a_short_download():
    t = m.bulk_transfer(FakeSession(get=FakeResp(chunks=[b"x" * 1000])), "http://s:8000", "d", {})
    assert not t.ok and "incomplete" in t.reason


def test_a_stall_is_a_failure_not_an_http_error():
    import requests
    t = m.bulk_transfer(FakeSession(get=FakeResp(chunks=[b"x" * 1000], exc=requests.ConnectionError())),
                        "http://s:8000", "d", {})
    assert not t.ok and not t.http_error and "stalled" in t.reason


@pytest.mark.parametrize("where", ["post", "get"])
def test_a_refusal_is_an_http_error(where):
    s = FakeSession(post=FakeResp(status=429) if where == "post" else None,
                    get=FakeResp(status=429) if where == "get" else _full())
    t = m.bulk_transfer(s, "http://s:8000", "d", {})
    assert not t.ok and t.http_error and "429" in t.reason


# ── what field setup saves ───────────────────────────────────────────────────

def _result(best=1430, complete=True, direct=False, confirm=None):
    return {"sweep": {"best": best, "complete": complete, "direct": direct, "stop": "x"},
            "confirm": {"ok": True} if confirm is None else confirm}


def test_decide_saves_a_confirmed_size():
    assert m.decide(_result(), "1420") == ("pass", 1430, m.decide(_result(), "1420")[2])


@pytest.mark.parametrize("current,saved", [("1420", None), ("1460", None), ("1500", 1460), ("auto", 1460),
                                           ("0", 1460)])
def test_decide_direct_path_keeps_a_value_at_or_under_the_cap(current, saved):
    for res in (_result(best=1380, complete=False, direct=True),
                _result(confirm={"ok": False, "direct": True})):
        status, size, _ = m.decide(res, current)
        assert (status, size) == ("warn", saved)


@pytest.mark.parametrize("res", [
    None, {"error": "cellular didn't come up"}, _result(complete=False), _result(best=None),
    _result(best=1500), _result(best=1300), _result(confirm={"ok": False, "reason": "not done"})])
def test_decide_keeps_the_value_otherwise(res):
    status, size, msg = m.decide(res, "1420")
    assert (status, size) == ("fail", None) and msg


# ── the confirm ──────────────────────────────────────────────────────────────

@pytest.fixture
def job(tmp_path, monkeypatch):
    d = tmp_path / "job"
    (d / "confirm").mkdir(parents=True)
    monkeypatch.setattr(m, "POINTER_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(m, "POINTER", str(tmp_path / "run" / "current"))
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "current").write_text(str(d))
    return d


def _phase(job, p):
    (job / "state.json").write_text(json.dumps({"phase": p}))


class NoRead(io.RawIOBase):
    def read(self, *a):
        raise AssertionError("read stdin")


def test_status_reads_no_input_and_says_where_the_check_is(job):
    out = io.StringIO()
    _phase(job, "sweep")
    assert m.cmd_status(out) == 2 and "not ready" in out.getvalue()
    _phase(job, "confirm")
    assert m.cmd_status(io.StringIO()) == 0
    _phase(job, "done")
    assert m.cmd_status(io.StringIO()) == 3


def test_confirm_refused_before_the_sweep_is_done_without_reading(job):
    _phase(job, "sweep")
    assert m.cmd_confirm("n", stdin=NoRead(), stdout=io.BytesIO(), stderr=io.StringIO()) == 2
    assert not (job / "confirm" / "marker.json").exists()


def test_confirm_short_input_writes_no_marker(job):
    _phase(job, "confirm")
    assert m.cmd_confirm("n", stdin=io.BytesIO(b"x" * 1000), stdout=io.BytesIO(), stderr=io.StringIO()) == 4
    assert not (job / "confirm" / "marker.json").exists()


def test_confirm_writes_the_marker_and_sends_the_bytes_back(job, monkeypatch):
    _phase(job, "confirm")
    monkeypatch.setenv("SSH_CONNECTION", "100.2.2.2 58804 100.64.0.5 22")
    status = {"Peer": {"x": {"HostName": "laptop", "CurAddr": "", "Relay": "nyc", "PeerRelay": "",
                             "TailscaleIPs": ["100.2.2.2"]}}}
    out = io.BytesIO()
    assert m.cmd_confirm("secret", stdin=io.BytesIO(b"x" * m.MTU_CHECK_BYTES), stdout=out,
                         stderr=io.StringIO(), status_json=lambda: status) == 0
    assert len(out.getvalue()) == m.MTU_CHECK_BYTES
    marker = json.loads((job / "confirm" / "marker.json").read_text())
    assert marker["client"] == "100.2.2.2" and marker["path"]["relayed"]
    assert m.check_marker(marker, m.nonce_hash("secret"))["ok"]


def test_check_marker_refusals():
    good = {"nonce": "s", "bytes": m.MTU_CHECK_BYTES, "path": {"relayed": True}}
    h = m.nonce_hash("s")
    assert m.check_marker(good, h)["ok"]
    assert not m.check_marker(None, h)["ok"]
    assert not m.check_marker({**good, "nonce": "old"}, h)["ok"]
    assert not m.check_marker({**good, "bytes": 10}, h)["ok"]
    assert not m.check_marker({**good, "path": None}, h)["ok"]
    direct = m.check_marker({**good, "path": {"relayed": False}}, h)
    assert not direct["ok"] and direct["direct"]


def test_wait_confirm_gives_up_after_the_window(tmp_path):
    (tmp_path / "confirm").mkdir()
    t = iter(range(0, 1000, 100))
    r = m.wait_confirm(str(tmp_path), "h", window_s=300, clock=lambda: next(t), sleep=lambda s: None)
    assert not r["ok"] and "wasn't done" in r["reason"]


# ── the job's start and cleanup ──────────────────────────────────────────────

@pytest.fixture
def system(job, monkeypatch):
    """The job's system calls, recorded: nothing runs."""
    calls = []

    def run(argv, timeout=60):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(m, "_run", run)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    monkeypatch.setattr(m, "_systemctl_active", lambda unit: False)
    monkeypatch.setattr(m, "cellular_busy", lambda: False)
    restored = []
    monkeypatch.setattr(m, "restore", lambda conn, setup, take_down=True: restored.append((conn, setup, take_down))
                        or {"setup_restored": True})
    from tools import transmit_ip, usb_power
    monkeypatch.setattr(transmit_ip, "cellular_down", lambda conn: calls.append(["cellular_down", conn]))
    monkeypatch.setattr(transmit_ip, "power_on_modem", lambda: calls.append(["power_on_modem"]))
    monkeypatch.setattr(usb_power, "holders", lambda: [])
    from tools import lock_utils

    class Users:
        def join(self):
            calls.append(["join"])

        def leave(self, started, teardown=None):
            calls.append(["leave"])
            if teardown:
                teardown()
            return True
    monkeypatch.setattr(lock_utils, "CellularUsers", Users)
    (job / "job.json").write_text(json.dumps({"conn": "Quectel", "setup": "hotspot", "nonce_hash": "h"}))
    return {"calls": calls, "restored": restored, "transmit_ip": transmit_ip}


def _result_of(job):
    return json.loads((job / "result.json").read_text())


def test_the_safety_timer_starts_before_wifi_goes_off_and_restores_everything(job, system, monkeypatch):
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", lambda conn, t: False)
    assert m.run_job(str(job)) == 1
    calls = system["calls"]
    timer = next(i for i, c in enumerate(calls) if c[0] == "systemd-run")
    wifi_off = calls.index(["nmcli", "device", "disconnect", "wlan0"])
    assert timer < wifi_off
    assert calls[timer][-3:] == ["restore", "Quectel", "hotspot"] and "--on-active=%d" % m.WINDOW_S in calls[timer]
    assert system["restored"] == [("Quectel", "hotspot", False)]   # cellular went down through CellularUsers
    assert ["cellular_down", "Quectel"] in calls[calls.index(["leave"]):]
    assert any(c[:2] == ["systemctl", "stop"] for c in calls)
    res = _result_of(job)
    assert res["error"] == "cellular didn't come up" and not os.path.exists(m.POINTER)


def test_a_signal_mid_check_still_restores_and_writes_the_result(job, system, monkeypatch):
    def stopped(conn, t):
        raise m._Stop("SIGTERM")
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", stopped)
    assert m.run_job(str(job)) == 1
    assert system["restored"] and _result_of(job)["error"] == "stopped (SIGTERM)"
    assert json.loads((job / "state.json").read_text())["phase"] == "done"


@pytest.mark.parametrize("busy", ["ticktalk", "upload"])
def test_refuses_to_start_while_the_app_or_an_upload_runs(job, system, monkeypatch, busy):
    if busy == "ticktalk":
        monkeypatch.setattr(m, "_systemctl_active", lambda unit: unit == "ticktalk")
    else:
        monkeypatch.setattr(m, "cellular_busy", lambda: True)
    assert m.run_job(str(job)) == 1
    assert ["nmcli", "device", "disconnect", "wlan0"] not in system["calls"]
    assert "error" in _result_of(job)


def test_a_full_run_sweeps_and_waits_for_the_confirm(job, system, monkeypatch):
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", lambda conn, t: True)
    monkeypatch.setattr(system["transmit_ip"], "IPTransmitter", lambda: object())
    probe = FakeProbe(limit=1420)
    monkeypatch.setattr(m, "wait_confirm", lambda job, h: {"ok": True, "path": {"relayed": True}})
    assert m.run_job(str(job), probe_factory=lambda tx: probe) == 0
    res = _result_of(job)
    assert res["sweep"]["best"] == 1420 and res["sweep"]["complete"]
    assert res["confirm"]["ok"] and res["confirm_setup"]["outcome"] == m.PASS
    assert probe.sets[0] == m.MTU_FLOOR and probe.sets[-1] == 1420      # starts low, ends at the chosen size
    assert m.decide(res, "1500")[:2] == ("pass", 1420)
