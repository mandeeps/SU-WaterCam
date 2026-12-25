"""Cellular MTU check (tools/cellular_mtu_check.py): the sweep, what it reads from
Tailscale and the kernel, the transfers, the confirm, the job's cleanup, and what
field setup saves. Every system call is replaced; run in a container
(--network=none) like the other system-command tests."""
import hashlib
import io
import json
import os
import subprocess
import time

import pytest

from tools import cellular_mtu_check as m


# ── a fake unit for the sweep ────────────────────────────────────────────────

class FakeProbe(m.Probe):
    """Passes sizes up to `limit`; per-size overrides in `script` (a list of
    outcomes to give in turn: "pass", "fail", "direct", "route", "advmss", "http")."""

    def __init__(self, limit=1430, script=None, local="10.0.0.2"):
        self.limit, self.script, self.local = limit, dict(script or {}), local
        self.size, self.sets, self.reconnects = None, [], 0
        self.pauses, self.lookups = [], 0

    def _next(self):
        s = self.script.get(self.size)
        return s.pop(0) if s else None

    def set_mtu(self, size):
        self.size = size
        self.sets.append(size)
        self.current = self._next()
        self.lookups = 0
        return True

    def reconnect(self):
        self.reconnects += 1
        if self.current == "slow":
            return m.NOT_RUNNING
        if self.current == "norestart":
            return m.RESTART_FAILED
        return m.RECONNECTED

    def wait_server(self, timeout_s):
        return True

    def default_iface(self):
        return "wlan0" if self.current == "route" else "wwan0"

    def server_path(self):
        direct = self.current == "direct"
        return {"relayed": not direct, "relay": "nyc", "cur_addr": "1.2.3.4:41641" if direct else ""}

    def relay_conn(self, relay):
        # "noconn": no relay connection on any lookup; "late": none on the first lookup only
        self.lookups += 1
        if self.current == "noconn" or (self.current == "late" and self.lookups == 1):
            return None
        adv = self.size - 52 + (1 if self.current == "advmss" else 0)
        return {"local": self.local, "remote": "199.38.181.103", "remote_port": 443, "advmss": adv, "ts": True}

    def relay_lookup(self):
        return {"lookup": self.lookups, "port_443": []}

    def pause(self, seconds):
        self.pauses.append(seconds)

    def transfer(self):
        if self.current == "http":
            return m.Transfer(False, "upload refused: HTTP 429", http_error=True)
        ok = self.current == "pass" or (self.current in (None, "late") and self.size <= self.limit)
        return m.Transfer(ok, "" if ok else "download stalled")


def test_sweep_stops_at_the_first_size_that_fails_twice():
    p = FakeProbe(limit=1430)
    s = m.sweep(p)
    assert (s.best, s.complete) == (1430, True)
    assert [r["size"] for r in s.records if r["outcome"] == m.FAIL] == [1440, 1440]
    assert 1460 not in p.sets
    assert p.reconnects == len(s.records)          # a new relay connection for every try


def test_an_untested_try_doesnt_count_as_a_failure():
    s = m.sweep(FakeProbe(limit=1420, script={1430: ["advmss", "fail", "pass"]}))
    assert s.best == 1430                            # one failure only: the third try decides
    s = m.sweep(FakeProbe(limit=1420, script={1430: ["advmss", "fail", "fail"]}))
    assert (s.best, s.complete) == (1420, True) and s.stop.endswith("at 1430, twice")
    assert len([r for r in s.records if r["size"] == 1430]) == 3


def test_untested_twice_stops_without_a_third_try():
    s = m.sweep(FakeProbe(limit=1460, script={1420: ["advmss", "advmss", "pass"]}))
    assert (s.best, s.complete) == (1400, False)
    assert len([r for r in s.records if r["size"] == 1420]) == 2


def test_tailscale_slow_to_connect_at_a_size_fails_that_size():
    """005, 2026-12-10: at 1440 Tailscale took 42 s to run again; that is the size failing."""
    s = m.sweep(FakeProbe(limit=1460, script={1440: ["slow", "slow"]}))
    assert (s.best, s.complete) == (1430, True)
    assert s.stop == "Tailscale didn't connect within 30 s at 1440, twice"
    s = m.sweep(FakeProbe(limit=1460, script={1440: ["slow", "pass"]}))
    assert s.best == 1460


def test_a_restart_that_fails_is_an_error_not_a_size_verdict():
    s = m.sweep(FakeProbe(limit=1460, script={1440: ["norestart"]}))
    assert (s.best, s.complete) == (1430, False) and s.records[-1]["outcome"] == m.ERROR


def test_the_confirm_setup_needs_tailscale_running():
    p = FakeProbe(limit=1460, script={1430: ["slow"]})
    assert m.check_size_setup_only(p, 1430)["outcome"] == m.ERROR
    assert m.check_size_setup_only(FakeProbe(limit=1460), 1430)["outcome"] == m.PASS


def test_a_relay_connection_that_shows_late_is_looked_for_again():
    """005, 2026-12-20: "advmss not found" on 4 of ~12 tries; look again before calling it untested."""
    p = FakeProbe(limit=1460, script={1400: ["late"]})
    s = m.sweep(p)
    rec = [r for r in s.records if r["size"] == 1400]
    assert len(rec) == 1 and rec[0]["outcome"] == m.PASS
    assert rec[0]["relay_lookup"]["misses"] == 1 and len(rec[0]["relay_lookup"]["lookups"]) == 1
    assert p.pauses == [m.RELAY_LOOKUP_WAIT_S]
    assert p.reconnects == len(s.records)            # looking again restarts nothing


def test_no_relay_connection_after_every_lookup_is_untested_with_what_was_seen():
    p = FakeProbe(limit=1460)
    p.script = {1400: ["noconn"]}
    rec = m.check_size(p, 1400)
    assert rec["outcome"] == m.UNTESTED and "advmss not found" in rec["detail"]
    assert rec["relay_lookup"]["misses"] == m.RELAY_LOOKUPS
    assert len(rec["relay_lookup"]["lookups"]) == m.RELAY_LOOKUPS
    assert p.pauses == [m.RELAY_LOOKUP_WAIT_S] * (m.RELAY_LOOKUPS - 1)


def test_a_connection_with_another_size_is_not_looked_for_again():
    p = FakeProbe(limit=1460, script={1400: ["advmss"]})
    rec = m.check_size(p, 1400)
    assert rec["outcome"] == m.UNTESTED and p.pauses == [] and "relay_lookup" not in rec


def test_the_confirm_setup_gets_a_second_try():
    """005, 2026-12-20: the one setup try at 1430 found no relay connection, so no confirm was offered."""
    p = FakeProbe(limit=1460, script={1430: ["noconn"]})
    rec = m.check_size_setup_only(p, 1430, time_left=lambda: 600)
    assert rec["outcome"] == m.PASS and rec["attempt"] == 2
    assert rec["tries"][0]["outcome"] == m.UNTESTED and rec["tries"][0]["relay_lookup"]["misses"] == m.RELAY_LOOKUPS
    assert p.reconnects == 2
    p = FakeProbe(limit=1460, script={1430: ["noconn", "noconn"]})
    rec = m.check_size_setup_only(p, 1430, time_left=lambda: 600)
    assert rec["outcome"] == m.UNTESTED and rec["attempt"] == 2 and p.reconnects == 2


def test_the_confirm_setup_skips_the_second_try_without_time_for_it_or_after_an_error():
    p = FakeProbe(limit=1460, script={1430: ["noconn"]})
    short = m.CONFIRM_SETUP_S + m.CONFIRM_MIN_S + m.CONFIRM_MARGIN_S - 1
    rec = m.check_size_setup_only(p, 1430, time_left=lambda: short)
    assert rec["outcome"] == m.UNTESTED and rec["attempt"] == 1 and "tries" not in rec and p.reconnects == 1
    p = FakeProbe(limit=1460, script={1430: ["slow"]})
    rec = m.check_size_setup_only(p, 1430, time_left=lambda: 600)
    assert rec["outcome"] == m.ERROR and rec["attempt"] == 1 and p.reconnects == 1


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
    s = m.sweep(FakeProbe(limit=1460, script={1380: ["route", "route"]}))
    assert (s.best, s.complete, s.direct) == (1360, False, False)
    assert "default route is wlan0" in s.stop


def test_a_relay_connection_at_the_wrong_size_is_untested():
    s = m.sweep(FakeProbe(limit=1460, script={1420: ["advmss", "advmss"]}))
    assert (s.best, s.complete) == (1400, False)
    assert "didn't take this size" in s.stop and "advmss" not in s.stop     # plain words for the operator
    assert "advmss 1369" in s.records[-1]["detail"]


def test_an_untested_size_gets_a_second_try():
    s = m.sweep(FakeProbe(limit=1430, script={1400: ["advmss"]}))
    assert (s.best, s.complete) == (1430, True)
    assert [r["attempt"] for r in s.records if r["size"] == 1400] == [1, 2]


def test_a_direct_path_isnt_tried_again():
    s = m.sweep(FakeProbe(limit=1460, script={1400: ["direct", "pass"]}))
    assert len([r for r in s.records if r["size"] == 1400]) == 1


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


def test_no_second_try_starts_after_the_deadline():
    t = iter([0, 999, 999])
    s = m.sweep(FakeProbe(limit=1300), deadline=100, clock=lambda: next(t))
    assert len(s.records) == 1 and not s.complete and s.stop.startswith("out of time")


# ── what Tailscale and the kernel say ────────────────────────────────────────

SS_005 = """Recv-Q Send-Q Local Address:Port   Peer Address:Port Process
0      0         10.20.30.40:34594 199.38.181.103:443  users:(("tailscaled",pid=825,fd=30))
\t ts sack cubic wscale:7,9 rto:580 mss:1348 pmtu:1400 rcvmss:1348 advmss:1348 cwnd:10 notsent:0
0      0         10.20.30.40:51000 52.1.2.3:443  users:(("tailscaled",pid=825,fd=12))
\t sack cubic mss:1460 pmtu:1500 rcvmss:536 advmss:1460 bytes_sent:100 segs_out:3
0      0         [2600:1::5]:40000 [2a05:d014::1]:443
\t ts sack cubic mss:1368 pmtu:1440 rcvmss:1368 advmss:1368
"""


def test_parse_ss_reads_each_connection():
    conns = m.parse_ss(SS_005)
    assert conns[0] == {"local": "10.20.30.40", "local_port": 34594, "remote": "199.38.181.103",
                        "remote_port": 443, "advmss": 1348, "rcvmss": 1348, "mss": 1348, "pmtu": 1400,
                        "ts": True}
    assert "ts" not in conns[1]                     # no timestamps: no "ts" (not "notsent", "segs_out")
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
    assert m.expected_advmss(1500, "10.20.30.40", ts=False) == 1460


SS_005_REAL = """Recv-Q Send-Q Local Address:Port    Peer Address:Port
0      0         10.20.30.40:49064 199.38.181.103:443 
\t cubic wscale:7,9 rto:216 rtt:14.766/11.212 ato:40 mss:1394 pmtu:1500 rcvmss:1394 advmss:1448 cwnd:10 bytes_sent:7582
"""


def test_005s_ss_shows_no_ts_flag_but_uses_timestamps():
    """005's ss (2026-12-10) prints no "ts" although advmss is MTU - 52: run 1 of the
    bench stopped at 1360 (advmss 1308) because only 1320 was accepted."""
    c = m.parse_ss(SS_005_REAL)[0]
    assert "ts" not in c and c["advmss"] == 1448
    assert m.announced(c, 1500)
    assert m.announced({**c, "advmss": 1308}, 1360) and m.announced({**c, "advmss": 1320}, 1360)
    for other in m.MTU_CHECK_SIZES:                 # no reading of one size passes for another
        for adv in (other - 52, other - 40):
            assert [s for s in m.MTU_CHECK_SIZES if m.announced({**c, "advmss": adv}, s)] == [other]


def test_a_connection_without_timestamps_still_counts():
    conns = m.parse_ss(SS_005)
    assert m.announced(conns[0], 1400) and m.announced(conns[1], 1500) and m.announced(conns[2], 1440)
    assert not m.announced(conns[1], 1460) and not m.announced(None, 1400)
    assert not m.announced({**conns[0], "advmss": 1360}, 1400)     # "ts" shown: only MTU - 52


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


def test_relay_regions_are_the_servers_and_the_units_home():
    assert m.relay_regions("nyc", "iad") == ["nyc", "iad"]
    assert m.relay_regions("nyc", "nyc") == ["nyc"]
    assert m.relay_regions("nyc", "") == ["nyc"]
    assert m.home_relay({"Self": {"Relay": "iad"}}) == "iad" and m.home_relay({}) == ""


# 005, 2026-12-20 at 1420: the server's relay is nyc, the unit's home relay is iad, and the
# only port-443 connection from the link went to an iad node with the size's MSS
DERP_1220 = {"Regions": {
    "1": {"RegionCode": "nyc", "Nodes": [{"IPv4": "199.38.181.103", "IPv6": "2607:f740:f::e19"}]},
    "27": {"RegionCode": "iad", "Nodes": [{"IPv4": "178.156.152.106"}, {"IPv4": "178.156.152.91"}]}}}
SS_1220 = ("ESTAB 0 0 10.145.60.217:56058 178.156.152.106:443\n"
           "\t cubic wscale:7,7 rto:204 mss:1368 pmtu:1420 rcvmss:1368 advmss:1368 cwnd:10\n")


def _probe_with(monkeypatch, home, ss=SS_1220):
    def fake_run(argv, timeout=60):
        out = ""
        if argv[:3] == ["tailscale", "debug", "derp-map"]:
            out = json.dumps(DERP_1220)
        elif argv[:2] == ["tailscale", "status"]:
            out = json.dumps({"Self": {"Relay": home}, "Peer": {}})
        elif "ss" in argv:
            out = ss
        elif argv[:2] == ["ip", "-o"]:
            out = "5: wwan0    inet 10.145.60.217/30 scope global wwan0\n"
        return subprocess.CompletedProcess(argv, 0, out, "")
    monkeypatch.setattr(m, "_run", fake_run)

    class Tx:
        server_url = "http://server.example.ts.net:8000"
    return m.SystemProbe(Tx())


def test_the_relay_connection_to_the_units_home_region_counts(monkeypatch):
    p = _probe_with(monkeypatch, home="iad")
    conn = p.relay_conn("nyc")
    assert conn["remote"] == "178.156.152.106" and conn["region"] == "iad" and m.announced(conn, 1420)
    assert p.relay_lookup()["home_relay"] == "iad"


def test_a_connection_outside_both_regions_still_doesnt_count(monkeypatch):
    p = _probe_with(monkeypatch, home="nyc")                  # home is nyc too: iad isn't looked at
    assert p.relay_conn("nyc") is None
    look = p.relay_lookup()
    assert look["home_relay"] == "nyc" and "178.156.152.106" not in look["relay_addrs"]
    assert look["port_443"][0]["remote"] == "178.156.152.106"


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
        if hasattr(data, "read"):
            parts = []
            while True:
                piece = data.read(65536)
                if not piece:
                    break
                parts.append(piece)
            data = b"".join(parts)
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


def test_a_slow_upload_stops_at_its_time_cap():
    t = iter(range(0, 10000, 7))
    up = m._Upload(b"x" * m.MTU_CHECK_BYTES, max_s=60, clock=lambda: next(t))
    with pytest.raises(m._TooSlow):
        while up.read(65536):
            pass
    assert 0 < up.pos < m.MTU_CHECK_BYTES

    class Slow(FakeSession):
        def post(self, url, data=None, **kw):
            return super().post(url, data=data, **kw)
    t2 = iter(range(0, 10000, 7))
    r = m.bulk_transfer(Slow(get=_full()), "http://s:8000", "d", {}, clock=lambda: next(t2))
    assert not r.ok and not r.http_error and "too slow" in r.reason


def test_the_upload_goes_out_in_pieces_with_a_length_over_real_http():
    """requests and urllib3 send the piecewise body with a Content-Length and every
    byte (a server on loopback)."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import requests
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", "-1"))
            body = self.rfile.read(n)
            seen.update(length=n, chunked=self.headers.get("Transfer-Encoding"))
            out = json.dumps({"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(m.MTU_CHECK_BYTES))
            self.end_headers()
            self.wfile.write(b"y" * m.MTU_CHECK_BYTES)

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        t = m.bulk_transfer(requests.Session(), f"http://127.0.0.1:{srv.server_port}", "d", {})
    finally:
        srv.shutdown()
    assert t.ok, t.reason
    assert seen == {"length": m.MTU_CHECK_BYTES, "chunked": None}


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

UNIT = "field-setup-mtu-120000-ab12"


@pytest.fixture
def job(tmp_path, monkeypatch):
    """Root's folders under tmp_path; returns field setup's job folder."""
    monkeypatch.setattr(m, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(m, "RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(m, "POINTER", str(tmp_path / "run" / "current"))
    monkeypatch.setattr(m, "REMOTE_STATE", str(tmp_path / "remote_debug.json"))
    monkeypatch.setattr(m, "REMOTE_LOCK", str(tmp_path / "remote_debug.lock"))
    monkeypatch.setattr(m, "_root_dir", lambda path, mode=0o755: os.makedirs(path, exist_ok=True))
    d = tmp_path / "session" / "mtu_check"
    d.mkdir(parents=True)
    return d


@pytest.fixture
def running(job, tmp_path):
    """A job waiting in some phase, as the job would leave it, for code "secret"."""
    os.makedirs(m.state_dir(UNIT))
    os.makedirs(m.confirm_dir(UNIT))
    with open(m.POINTER, "w") as f:
        f.write(UNIT)
    with open(os.path.join(m.state_dir(UNIT), "spec.json"), "w") as f:
        json.dump({"nonce_hash": m.nonce_hash("secret")}, f)
    return m.confirm_dir(UNIT)


def _phase(p, **extra):
    with open(os.path.join(m.state_dir(UNIT), "state.json"), "w") as f:
        json.dump({"phase": p, **extra}, f)


class NoRead(io.RawIOBase):
    def read(self, *a):
        raise AssertionError("read stdin")


RELAYED = {"Peer": {"x": {"HostName": "laptop", "CurAddr": "", "Relay": "nyc", "PeerRelay": "",
                          "TailscaleIPs": ["100.2.2.2"]}}}


def _confirm(code="secret", data=b"x" * m.MTU_CHECK_BYTES, status=RELAYED):
    out, err = io.BytesIO(), io.StringIO()
    rc = m.cmd_confirm(code, stdin=io.BytesIO(data), stdout=out, stderr=err, status_json=lambda: status)
    return rc, out.getvalue(), err.getvalue()


def test_status_reads_no_input_and_says_where_the_check_is(running):
    out = io.StringIO()
    _phase("sweep")
    assert m.cmd_status(out) == 2 and "not ready" in out.getvalue()
    _phase("confirm", confirm_until=1000 + 250)
    out = io.StringIO()
    assert m.cmd_status(out, clock=lambda: 1000) == 0 and out.getvalue().startswith("ready (4 min left)")
    _phase("done")
    out = io.StringIO()
    assert m.cmd_status(out) == 3 and "finished" in out.getvalue()


def test_status_ignores_a_pointer_that_isnt_a_unit_name(running):
    os.makedirs(m.state_dir("other"))
    with open(os.path.join(m.state_dir("other"), "state.json"), "w") as f:
        json.dump({"phase": "confirm"}, f)
    with open(m.POINTER, "w") as f:
        f.write("other")
    assert m.running_unit() is None and m.cmd_status(io.StringIO()) == 3


def test_confirm_refused_before_the_sweep_is_done_without_reading(running):
    _phase("sweep")
    assert m.cmd_confirm("secret", stdin=NoRead(), stdout=io.BytesIO(), stderr=io.StringIO()) == 2
    assert not os.path.exists(os.path.join(running, "marker.json"))


def test_a_wrong_code_is_refused_before_anything_is_read_or_written(running):
    _phase("confirm")
    err = io.StringIO()
    assert m.cmd_confirm("old", stdin=NoRead(), stdout=io.BytesIO(), stderr=err) == 2
    assert "wrong code" in err.getvalue() and not os.listdir(running)
    assert m.cmd_received("old", "262144", out=io.StringIO(), stderr=io.StringIO()) == 2


def test_confirm_short_input_writes_no_marker(running):
    _phase("confirm")
    assert _confirm(data=b"x" * 1000)[0] == 4
    assert not os.path.exists(os.path.join(running, "marker.json"))


def test_the_confirm_counts_only_with_the_laptops_report(running, monkeypatch):
    _phase("confirm")
    monkeypatch.setenv("SSH_CONNECTION", "100.2.2.2 58804 100.64.0.5 22")
    rc, sent, _ = _confirm()
    assert rc == 0 and len(sent) == m.MTU_CHECK_BYTES
    marker = json.loads(open(os.path.join(running, "marker.json")).read())
    assert marker["client"] == "100.2.2.2" and marker["path"]["relayed"]
    h = m.nonce_hash("secret")
    assert not m.check_marker(marker, h)["ok"]                    # the download isn't known yet
    out = io.StringIO()
    assert m.cmd_received("secret", " 262144", out=out, stderr=io.StringIO()) == 0 and "Done" in out.getvalue()
    received = json.loads(open(os.path.join(running, "received.json")).read())
    assert m.check_marker(marker, h, received)["ok"]


def test_a_short_download_fails_the_confirm(running, monkeypatch):
    _phase("confirm")
    monkeypatch.setenv("SSH_CONNECTION", "100.2.2.2 58804 100.64.0.5 22")
    _confirm()
    out = io.StringIO()
    m.cmd_received("secret", "70000", out=out, stderr=io.StringIO())
    assert "Only 70000" in out.getvalue()
    r = m.wait_confirm(running, m.nonce_hash("secret"), window_s=10, clock=lambda: 0, sleep=lambda s: None)
    assert not r["ok"] and "70000" in r["reason"]


def test_the_job_waits_for_the_laptops_report_not_just_the_marker(running, monkeypatch):
    _phase("confirm")
    monkeypatch.setenv("SSH_CONNECTION", "100.2.2.2 58804 100.64.0.5 22")
    _confirm()
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        if len(sleeps) == 2:                    # the report arrives a few seconds after the marker
            m.cmd_received("secret", "262144", out=io.StringIO(), stderr=io.StringIO())
    r = m.wait_confirm(running, m.nonce_hash("secret"), window_s=300, clock=lambda: 0, sleep=sleep)
    assert r["ok"] and len(sleeps) == 2


def test_a_report_without_a_confirm_is_refused(running):
    _phase("confirm")
    err = io.StringIO()
    assert m.cmd_received("secret", "262144", out=io.StringIO(), stderr=err) == 4
    assert not os.path.exists(os.path.join(running, "received.json"))


def test_a_new_confirm_clears_an_earlier_report(running, monkeypatch):
    _phase("confirm")
    monkeypatch.setenv("SSH_CONNECTION", "100.2.2.2 58804 100.64.0.5 22")
    _confirm()
    m.cmd_received("secret", "100", out=io.StringIO(), stderr=io.StringIO())
    _confirm()
    assert not os.path.exists(os.path.join(running, "received.json"))


def test_check_marker_refusals():
    good = {"nonce": "s", "bytes": m.MTU_CHECK_BYTES, "path": {"relayed": True}}
    rec = {"bytes": m.MTU_CHECK_BYTES}
    h = m.nonce_hash("s")
    assert m.check_marker(good, h, rec)["ok"]
    assert not m.check_marker(None, h, rec)["ok"]
    assert not m.check_marker({**good, "nonce": "old"}, h, rec)["ok"]
    assert not m.check_marker({**good, "bytes": 10}, h, rec)["ok"]
    assert not m.check_marker({**good, "path": None}, h, rec)["ok"]
    assert not m.check_marker(good, h, None)["ok"]
    assert not m.check_marker(good, h, {"bytes": -1})["ok"]
    direct = m.check_marker({**good, "path": {"relayed": False}}, h, rec)
    assert not direct["ok"] and direct["direct"]


def test_wait_confirm_gives_up_after_the_window(tmp_path):
    t = iter(range(0, 1000, 100))
    r = m.wait_confirm(str(tmp_path), "h", window_s=300, clock=lambda: next(t), sleep=lambda s: None)
    assert not r["ok"] and "wasn't done" in r["reason"]


def test_root_doesnt_follow_a_symlink_pi_planted(tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"conn": "leak"}))
    link = tmp_path / "job.json"
    link.symlink_to(secret)
    assert m._read_json(str(link)) is None
    target = tmp_path / "target"
    target.write_text("keep")
    (tmp_path / f"out.json.{os.getpid()}.tmp").symlink_to(target)
    with pytest.raises(OSError):
        m._write_json(str(tmp_path / "out.json"), {"a": 1})
    assert target.read_text() == "keep"


def test_root_doesnt_hang_on_a_fifo_or_read_a_huge_file(tmp_path):
    fifo = tmp_path / "marker.json"
    os.mkfifo(fifo)
    assert m._read_json(str(fifo)) is None           # returns at once: no writer needed
    big = tmp_path / "big.json"
    big.write_text(json.dumps({"x": "y" * (m.JSON_MAX_BYTES + 10)}))
    assert m._read_json(str(big)) is None
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"a": 1}))
    assert m._read_json(str(ok)) == {"a": 1}


def test_roots_folder_must_be_roots_and_not_a_symlink(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(RuntimeError):
        m._root_dir(str(tmp_path / "link"))
    with pytest.raises(RuntimeError):           # tests don't run as root: not root's
        m._root_dir(str(tmp_path / "new"))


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
    monkeypatch.setattr(m, "_check_busy", lambda unit: False)
    monkeypatch.setattr(m, "claim_cellular", lambda: calls.append(["claim"]) or 7)
    monkeypatch.setattr(m, "release_claim", lambda fd: calls.append(["release", fd]))
    monkeypatch.setattr(m, "_chown_pi", lambda path: calls.append(["chown", path]))
    handlers = {}
    monkeypatch.setattr(m.signal, "signal", lambda sig, h: handlers.__setitem__(sig, h))
    restored = []
    monkeypatch.setattr(m, "restore", lambda conn, setup, take_down=True: restored.append((conn, setup, take_down))
                        or {"setup_restored": True})
    from tools import transmit_ip, usb_power
    monkeypatch.setattr(transmit_ip, "cellular_down", lambda conn: calls.append(["cellular_down", conn]))
    monkeypatch.setattr(transmit_ip, "power_on_modem", lambda: calls.append(["power_on_modem"]))
    monkeypatch.setattr(transmit_ip, "cellular_up", lambda conn, t: calls.append(["cellular_up"]) or True)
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
    return {"calls": calls, "restored": restored, "transmit_ip": transmit_ip, "handlers": handlers}


def _result_of():
    return json.loads(open(m.result_path(UNIT)).read())


def test_the_safety_timer_starts_before_wifi_goes_off_and_restores_everything(job, system, monkeypatch):
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", lambda conn, t: False)
    assert m.run_job(str(job), UNIT) == 1
    calls = system["calls"]
    timer = next(i for i, c in enumerate(calls) if c[0] == "systemd-run")
    wifi_off = calls.index(["nmcli", "device", "disconnect", "wlan0"])
    assert timer < wifi_off
    assert calls[timer][-3:] == ["restore", "Quectel", "hotspot"] and "--on-active=%d" % m.WINDOW_S in calls[timer]
    assert f"--unit={UNIT}-restore" in calls[timer]
    assert system["restored"] == [("Quectel", "hotspot", False)]   # cellular went down through CellularUsers
    assert ["cellular_down", "Quectel"] in calls[calls.index(["leave"]):]
    assert ["systemctl", "stop", f"{UNIT}-restore.timer"] in calls
    res = _result_of()
    assert res["error"] == "cellular didn't come up" and not os.path.exists(m.POINTER)
    spec = json.loads(open(os.path.join(m.state_dir(UNIT), "spec.json")).read())
    assert spec == {"conn": "Quectel", "setup": "hotspot", "nonce_hash": "h"}


def test_no_upload_can_start_while_cellular_restarts(job, system):
    m.run_job(str(job), UNIT)
    calls = [c[0] for c in system["calls"]]
    assert calls.index("claim") < calls.index("cellular_down") < calls.index("power_on_modem") \
        < calls.index("cellular_up") < calls.index("release") < calls.index("join")


def test_signals_are_caught_and_then_ignored_during_the_cleanup(job, system, monkeypatch):
    seen = []
    orig_restore = m.restore

    def restore(conn, setup, take_down=True):
        seen.append(dict(system["handlers"]))
        return orig_restore(conn, setup, take_down)
    monkeypatch.setattr(m, "restore", restore)
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", lambda conn, t: False)
    m.run_job(str(job), UNIT)
    assert seen[0][m.signal.SIGTERM] is m.signal.SIG_IGN and seen[0][m.signal.SIGHUP] is m.signal.SIG_IGN
    # Before the cleanup, a signal raises _Stop, which `except Exception` can't catch
    assert issubclass(m._Stop, BaseException) and not issubclass(m._Stop, Exception)


def test_a_job_stopped_mid_sweep_keeps_its_tries_and_saves_nothing(job, system, monkeypatch):
    probe = FakeProbe(limit=1460)
    orig = probe.transfer

    def transfer():
        if probe.size == 1400:
            system["handlers"][m.signal.SIGTERM](m.signal.SIGTERM, None)
        return orig()
    probe.transfer = transfer
    monkeypatch.setattr(system["transmit_ip"], "IPTransmitter", lambda: object())
    assert m.run_job(str(job), UNIT, probe_factory=lambda tx: probe) == 1
    res = _result_of()
    assert [r["size"] for r in res["sweep"]["records"]] == [1360, 1380]
    assert res["sweep"]["best"] == 1380 and res["sweep"]["complete"] is False
    assert m.decide(res, "1500")[:2] == ("fail", None)


def test_a_signal_mid_check_still_restores_and_writes_the_result(job, system, monkeypatch):
    def stopped():
        system["handlers"][m.signal.SIGTERM](m.signal.SIGTERM, None)
    monkeypatch.setattr(system["transmit_ip"], "power_on_modem", stopped)
    assert m.run_job(str(job), UNIT) == 1
    assert system["restored"] and "stopped before it finished (SIGTERM)" in _result_of()["error"]
    assert json.loads(open(os.path.join(m.state_dir(UNIT), "state.json")).read())["phase"] == "done"


@pytest.mark.parametrize("busy", ["ticktalk", "upload"])
def test_refuses_to_start_while_the_app_or_an_upload_runs_and_changes_nothing(job, system, monkeypatch, busy):
    if busy == "ticktalk":
        monkeypatch.setattr(m, "_systemctl_active", lambda unit: unit == "ticktalk")
    else:
        monkeypatch.setattr(m, "claim_cellular", lambda: None)
    assert m.run_job(str(job), UNIT) == 1
    assert ["nmcli", "device", "disconnect", "wlan0"] not in system["calls"]
    assert not any(c[0] in ("cellular_down", "systemd-run") for c in system["calls"])
    assert system["restored"] == []                 # nothing to undo: Wi-Fi and cellular untouched
    assert "error" in _result_of()


def test_refuses_to_start_during_a_remote_access_session_and_changes_nothing(job, system, tmp_path):
    # The session's link isn't a cellular user: the cleanup would take cellular down under it
    (tmp_path / "remote_debug.json").write_text(json.dumps({"active": True, "until": time.time() + 600}))
    assert m.run_job(str(job), UNIT) == 1
    assert ["nmcli", "device", "disconnect", "wlan0"] not in system["calls"]
    assert not any(c[0] in ("claim", "cellular_down", "systemd-run") for c in system["calls"])
    assert system["restored"] == []
    assert "remote access session" in _result_of()["error"]
    assert not os.path.exists(m.POINTER)           # its own pointer, written first, is gone again


@pytest.mark.parametrize("state", [{"active": True, "until": 1000.0}, {"active": False}, "{garbled", None])
def test_an_ended_or_unreadable_session_doesnt_block_the_check(job, tmp_path, state):
    if state is not None:
        (tmp_path / "remote_debug.json").write_text(state if isinstance(state, str) else json.dumps(state))
    assert m._remote_session_active() is False


def test_restore_turns_wifi_autoconnect_back_on_before_connecting(monkeypatch):
    # `device disconnect` turned it off; a failed connect (no known network in range) wouldn't
    # turn it back on, and Wi-Fi would then stay off until the next boot
    calls = []

    def nm(*args, timeout=60):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(m, "_run", lambda argv, timeout=60: subprocess.CompletedProcess(argv, 0, "", ""))
    m.restore("Quectel", "hotspot", nm=nm, take_down=False)
    auto = ["device", "set", "wlan0", "autoconnect", "yes"]
    assert auto in calls and calls.index(auto) < calls.index(["device", "connect", "wlan0"])


def test_a_refused_job_leaves_the_running_jobs_pointer(job, system, monkeypatch):
    os.makedirs(m.RUN_DIR, exist_ok=True)
    with open(m.POINTER, "w") as f:
        f.write("field-setup-mtu-running-1")
    monkeypatch.setattr(m, "_check_busy", lambda unit: unit == "field-setup-mtu-running-1")
    assert m.run_job(str(job), UNIT) == 1
    assert open(m.POINTER).read() == "field-setup-mtu-running-1"
    assert "another cellular check" in _result_of()["error"]
    assert not any(c[0] in ("claim", "cellular_down", "systemd-run") for c in system["calls"])


def test_a_stale_pointer_from_an_ended_job_is_replaced(job, system, monkeypatch):
    os.makedirs(m.RUN_DIR, exist_ok=True)
    with open(m.POINTER, "w") as f:
        f.write("field-setup-mtu-ended-1")          # its job is no longer active
    seen = []
    monkeypatch.setattr(system["transmit_ip"], "cellular_up",
                        lambda conn, t: seen.append(open(m.POINTER).read()) or False)
    m.run_job(str(job), UNIT)
    assert seen == [UNIT] and not os.path.exists(m.POINTER)


def test_the_pointer_stays_until_the_cleanup_is_done(job, system, monkeypatch):
    # A remote session deferred while the check runs starts once the pointer is gone
    # (remote_debug.mtu_check_running): only after cellular and Wi-Fi are restored
    seen = {}

    def restore(conn, setup, take_down=True):
        seen["restore"] = m.running_unit()
        return {"setup_restored": True}
    monkeypatch.setattr(m, "restore", restore)
    orig = m._run

    def run(argv, timeout=60):
        if argv[:2] == ["systemctl", "stop"]:
            seen["timer_stop"] = m.running_unit()
        return orig(argv, timeout)
    monkeypatch.setattr(m, "_run", run)
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", lambda conn, t: False)
    m.run_job(str(job), UNIT)
    assert seen == {"restore": UNIT, "timer_stop": UNIT}
    assert not os.path.exists(m.POINTER)


def test_check_busy_counts_a_job_in_cleanup_and_a_restore(monkeypatch):
    answers = {}

    def run(argv, timeout=60):
        rc, out = answers.get(argv[-1], (3, "inactive"))
        return subprocess.CompletedProcess(argv, rc, out + "\n", "")
    monkeypatch.setattr(m, "_run", run)
    u = "field-setup-mtu-090000-ab12"
    assert m._check_busy(u) is False
    answers[f"{u}-restore.timer"] = (0, "elapsed")       # fired and done: a killed job's leftover
    assert m._check_busy(u) is False
    for unit, answer in ((f"{u}.service", (3, "deactivating")), (f"{u}-restore.timer", (0, "waiting")),
                         (f"{u}-restore.service", (0, "activating")), (f"{u}.service", (1, ""))):
        answers.clear()
        answers[unit] = answer
        assert m._check_busy(u) is True, (unit, answer)


def test_remote_debugs_lock_is_held_over_the_pointer_and_the_session_check(job, system, monkeypatch, tmp_path):
    import fcntl
    open(m.REMOTE_LOCK, "w").close()
    seen = []

    def session_active():
        fd = os.open(m.REMOTE_LOCK, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen.append("free")
        except OSError:
            seen.append(("held", m.running_unit()))
        finally:
            os.close(fd)
        return False
    monkeypatch.setattr(m, "_remote_session_active", session_active)
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", lambda conn, t: False)
    m.run_job(str(job), UNIT)
    assert seen == [("held", UNIT)]
    fd = os.open(m.REMOTE_LOCK, os.O_RDONLY)            # released afterwards
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.close(fd)


def test_a_busy_remote_debug_lock_refuses_the_check_and_changes_nothing(job, system, monkeypatch):
    # A session start holds it for minutes; that session would refuse the check anyway
    import fcntl
    open(m.REMOTE_LOCK, "w").close()
    holder = os.open(m.REMOTE_LOCK, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    monkeypatch.setattr(m, "REMOTE_LOCK_WAIT_S", 0.2)
    try:
        assert m.run_job(str(job), UNIT) == 1
    finally:
        os.close(holder)
    assert "starting or stopping" in _result_of()["error"]
    assert not os.path.exists(m.POINTER)
    assert not any(c[0] in ("claim", "cellular_down", "systemd-run") for c in system["calls"])


def test_a_missing_remote_debug_lock_is_made_and_given_to_pi(job, system, monkeypatch):
    # remote_debug never ran here: the job still decides under the lock, in pi's file
    assert not os.path.exists(m.REMOTE_LOCK)
    given = []
    monkeypatch.setattr(m, "_fchown_pi", lambda fd: given.append(fd))
    fd = m._take_remote_lock(0)
    assert fd is not None and fd >= 0
    os.close(fd)
    assert os.path.exists(m.REMOTE_LOCK) and given == [fd]


def test_the_pointer_is_replaced_in_one_step(job, monkeypatch):
    os.makedirs(m.RUN_DIR, exist_ok=True)
    m._write_pointer("field-setup-mtu-old-1")
    replaced = []
    real = os.replace
    monkeypatch.setattr(m.os, "replace", lambda a, b: (replaced.append((a, b)), real(a, b))[1])
    m._write_pointer(UNIT)
    assert replaced and replaced[0][1] == m.POINTER and open(m.POINTER).read() == UNIT
    assert os.listdir(m.RUN_DIR) == ["current"]


def test_the_pointer_is_written_before_the_session_check(job, system, monkeypatch):
    # A session requested from then on is deferred rather than started under the check
    seen = []
    monkeypatch.setattr(m, "_remote_session_active", lambda: seen.append(m.running_unit()) or False)
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", lambda conn, t: False)
    m.run_job(str(job), UNIT)
    assert seen == [UNIT]


def test_a_job_doesnt_remove_a_pointer_another_job_wrote_since(job, system, monkeypatch):
    def up(conn, t):
        with open(m.POINTER, "w") as f:            # another job took over meanwhile
            f.write("field-setup-mtu-later-1")
        return False
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", up)
    m.run_job(str(job), UNIT)
    assert open(m.POINTER).read() == "field-setup-mtu-later-1"


def test_a_failed_state_write_doesnt_skip_the_cleanup(job, system, monkeypatch):
    orig = m._write_json

    def write(path, data):
        if path.endswith("state.json") and data.get("phase") == "done":
            raise OSError("disk full")
        return orig(path, data)
    monkeypatch.setattr(m, "_write_json", write)
    monkeypatch.setattr(system["transmit_ip"], "cellular_up", lambda conn, t: False)
    m.run_job(str(job), UNIT)
    assert system["restored"] and ["systemctl", "stop", f"{UNIT}-restore.timer"] in system["calls"]
    assert "disk full" in _result_of()["phase_done"] and not os.path.exists(m.POINTER)


def test_a_job_with_a_bad_unit_name_does_nothing(job, system):
    assert m.run_job(str(job), "../../etc") == 64
    assert system["calls"] == [] and not os.path.exists(m.STATE_DIR)


def test_each_run_gets_a_new_folder(job, system):
    os.makedirs(m.state_dir(UNIT))
    with pytest.raises(FileExistsError):
        m.run_job(str(job), UNIT)
    assert system["calls"] == []


def _full_run(job, system, monkeypatch, probe, clock=None, wait=None):
    monkeypatch.setattr(system["transmit_ip"], "IPTransmitter", lambda: object())
    got = {}

    def wait_confirm(folder, h, window_s, clock):
        got.update(folder=folder, h=h, window_s=window_s)
        return wait or {"ok": True, "path": {"relayed": True}}
    monkeypatch.setattr(m, "wait_confirm", wait_confirm)
    kw = {"clock": clock} if clock else {}
    rc = m.run_job(str(job), UNIT, probe_factory=lambda tx: probe, **kw)
    return rc, got


def test_a_full_run_offers_the_confirm_after_a_setup_try_that_missed(job, system, monkeypatch):
    # the sweep's try at 1420 passes; the first confirm setup finds no relay connection, the second does
    probe = FakeProbe(limit=1420, script={1420: ["pass", "noconn"]})
    rc, got = _full_run(job, system, monkeypatch, probe)
    res = _result_of()
    assert rc == 0 and res["sweep"]["best"] == 1420
    assert res["confirm_setup"]["outcome"] == m.PASS and res["confirm_setup"]["attempt"] == 2
    assert res["confirm"]["ok"] and got["window_s"] == m.CONFIRM_WINDOW_S


def test_a_full_run_sweeps_and_waits_for_the_confirm(job, system, monkeypatch):
    probe = FakeProbe(limit=1420)
    sets = []
    orig = probe.set_mtu
    probe.set_mtu = lambda size: sets.append(size) or orig(size)
    rc, got = _full_run(job, system, monkeypatch, probe)
    assert rc == 0
    res = _result_of()
    assert res["sweep"]["best"] == 1420 and res["sweep"]["complete"]
    assert res["confirm"]["ok"] and res["confirm_setup"]["outcome"] == m.PASS
    assert sets[:2] == [m.MTU_FLOOR, m.MTU_FLOOR] and sets[-1] == 1420   # starts low, ends at the chosen size
    assert probe.reconnects == len(res["sweep"]["records"]) + 2         # the start and the confirm setup too
    assert got == {"folder": m.confirm_dir(UNIT), "h": "h", "window_s": m.CONFIRM_WINDOW_S}
    assert ["chown", m.confirm_dir(UNIT)] in system["calls"]
    assert m.decide(res, "1500")[:2] == ("pass", 1420)


class ClockProbe(FakeProbe):
    """Each transfer takes the next of `durations` seconds on `now`."""

    def __init__(self, durations, **kw):
        super().__init__(**kw)
        self.now, self.durations = [0.0], list(durations)

    def transfer(self):
        self.now[0] += self.durations.pop(0)
        return super().transfer()


@pytest.mark.parametrize("last,window", [(125, 270), (410, None)])
def test_a_late_sweep_shortens_the_confirm_or_skips_it(job, system, monkeypatch, last, window):
    # 1360-1420 pass, 1430 fails twice; every try starts before the sweep's deadline
    probe = ClockProbe([125] * 5 + [last], limit=1420)
    rc, got = _full_run(job, system, monkeypatch, probe, clock=lambda: probe.now[0])
    res = _result_of()
    assert res["sweep"]["complete"] and res["sweep"]["best"] == 1420
    end = probe.now[0]
    if window:
        assert got["window_s"] == window and end + window <= m.WINDOW_S - m.CONFIRM_MARGIN_S
    else:
        assert got == {} and "out of time" in res["confirm"]["reason"]
