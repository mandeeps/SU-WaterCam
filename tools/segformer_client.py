"""Client for the persistent SegFormer daemon (tools/segformer_daemon.py).

This lives in its own module, not in ticktalk_main.py, because TickTalk runs
each @SQify function in its own process with only that function's body:
module-level helpers in ticktalk_main.py are not defined there. segformer()
imports this inside its body, like the other SQs import their tools.
"""
from typing import Optional

# One overall budget for a daemon call (connect, send and every receive).
# Inference takes ~1.6 s on the Pi; a daemon that hangs or trickles bytes must
# not hold the wake longer than this.
DAEMON_DEADLINE_S = 35.0


def segformer_via_daemon(tiff_path: str, output_path: str,
                         socket_path: str = "/run/segformer/segformer.sock",
                         rgb_only: bool = False, info: Optional[dict] = None) -> bool:
    """Send an inference request to the persistent SegFormer daemon.

    Returns True on success. The daemon keeps the ONNX model resident in
    memory, cutting the per-cycle cold-start cost of ~10–20 s.

    rgb_only: the TIFF's thermal or NIR band holds no data (the Lepton gave no
    frame, or the IR-cut filter did not move). The daemon then runs only a model
    that reads the RGB bands alone (its RGB fallback, if the loaded model reads
    more) and answers with an error otherwise.

    info: filled with the daemon's reply on success, which names the model when
    the RGB fallback made the mask ({"model": "rgb_fallback", "model_sha256"}).
    """
    import json
    import os as _os
    import socket as _socket
    import stat as _stat
    import time as _time

    request = {"tiff_path": tiff_path, "output_path": output_path}
    if rgb_only:
        request["rgb_only"] = True
    req = json.dumps(request) + "\n"
    deadline = _time.monotonic() + DAEMON_DEADLINE_S

    def arm(sock):
        """Limit the next socket operation to the time left; raise when none."""
        left = deadline - _time.monotonic()
        if left <= 0:
            raise TimeoutError(f"no answer within {DAEMON_DEADLINE_S:g} s")
        sock.settimeout(left)

    try:
        if not _stat.S_ISSOCK(_os.lstat(socket_path).st_mode):
            print(f"⚠️ {socket_path} is not a Unix socket — skipping daemon")
            return False
        with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as sock:
            arm(sock)
            sock.connect(socket_path)
            arm(sock)
            sock.sendall(req.encode())
            sock.shutdown(_socket.SHUT_WR)

            data = bytearray()
            while True:
                arm(sock)
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data.extend(chunk)

        resp = json.loads(data.strip())
        if resp.get("status") == "ok":
            if info is not None:
                info.update(resp)
            print(f"\n SegFormer daemon: {resp.get('inference_ms', '?')} ms\n")
            return True
        print(f"⚠️ SegFormer daemon error: {resp.get('message')}")
        return False
    except Exception as e:
        print(f"⚠️ Could not reach SegFormer daemon: {e}")
        return False
