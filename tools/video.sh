#!/bin/sh
# H.264 video stream from the optical camera, for focusing the lens.
#
# It listens on the node's loopback address only (the stream is
# unauthenticated). From your computer, open an SSH tunnel and run this
# script in that session:
#   ssh -t -L 8080:127.0.0.1:8080 pi@<node's Tailscale name>
#   ~/SU-WaterCam/tools/video.sh
# then open the network stream tcp/h264://127.0.0.1:8080 in VLC.
# It exits when the viewer disconnects; run the script again.
# The tunnel works when the tailnet policy allows only SSH to the node and
# when the node's firewall drops local-network connections.
#
# Usage: video.sh [PORT]   (default 8080)

PORT="${1:-8080}"
case "$PORT" in
    ''|*[!0-9]*) echo "usage: video.sh [PORT]  (PORT is a number, default 8080)" >&2; exit 2 ;;
esac
if [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
    echo "usage: video.sh [PORT]  (PORT is 1-65535, default 8080)" >&2; exit 2
fi

# rpicam-vid replaced libcamera-vid (current Raspberry Pi OS has no libcamera-vid).
if ! command -v rpicam-vid >/dev/null 2>&1; then
    echo "rpicam-vid is not installed (sudo apt install rpicam-apps)" >&2
    exit 1
fi

echo "Waiting for a viewer: in VLC open tcp/h264://127.0.0.1:$PORT through the SSH tunnel (ssh -t -L $PORT:127.0.0.1:$PORT ...)"
# The libav output binds the address given; --listen with a tcp:// URL would
# listen on every interface whatever the URL says.
exec rpicam-vid -t 0 -n --inline --codec libav --libav-format h264 -o "tcp://127.0.0.1:$PORT?listen=1"
