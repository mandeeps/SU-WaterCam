"""segformer_via_daemon gives up after one overall deadline (stage 1 item 7)."""
import json
import os
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tools import segformer_client  # noqa: E402


def _serve(path, handler):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    stop = threading.Event()

    def run():
        srv.settimeout(0.2)
        conns = []
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            conns.append(c)
            handler(c, stop)
        for c in conns:
            c.close()
        srv.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return stop, t


def _call(path, result):
    result.append(segformer_client.segformer_via_daemon("a.tif", "b.tif", path))


def _run_with_limit(path, limit):
    result = []
    t = threading.Thread(target=_call, args=(path, result), daemon=True)
    start = time.monotonic()
    t.start()
    t.join(limit)
    return result, time.monotonic() - start, t.is_alive()


def _never_answers(conn, stop):
    pass   # accepts, reads nothing, says nothing


def _trickle(conn, stop):
    def run():
        try:
            while not stop.is_set():
                conn.send(b" ")
                time.sleep(0.2)
        except OSError:
            pass
    threading.Thread(target=run, daemon=True).start()


def _fast(conn, stop):
    conn.recv(4096)
    conn.sendall(json.dumps({"status": "ok", "inference_ms": 5}).encode())
    conn.close()


@pytest.mark.parametrize("handler", [_never_answers, _trickle])
def test_hung_daemon_fails_within_deadline(tmp_path, monkeypatch, handler):
    monkeypatch.setattr(segformer_client, "DAEMON_DEADLINE_S", 1.0)
    path = str(tmp_path / "s.sock")
    stop, t = _serve(path, handler)
    try:
        result, took, alive = _run_with_limit(path, 5)
        assert not alive, "call still hanging after 5 s"
        assert result == [False]
        assert took < 2.0
    finally:
        stop.set()
        t.join(2)


def test_fast_answer_still_works(tmp_path, monkeypatch):
    monkeypatch.setattr(segformer_client, "DAEMON_DEADLINE_S", 1.0)
    path = str(tmp_path / "s.sock")
    stop, t = _serve(path, _fast)
    try:
        result, took, alive = _run_with_limit(path, 5)
        assert result == [True]
    finally:
        stop.set()
        t.join(2)
