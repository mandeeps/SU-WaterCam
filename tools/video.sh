#!/bin/sh
# H.264 video stream from the optical camera, for focusing the lens.
#
# It listens on the node's loopback address only (the stream is
# unauthenticated). From your computer, open an SSH tunnel and run this
# script in that session:
#   ssh -L 8080:127.0.0.1:8080 pi@<node's Tailscale name>
#   ~/SU-WaterCam/tools/video.sh
# then open the network stream tcp/h264://127.0.0.1:8080 in VLC.
# rpicam-vid exits when the viewer disconnects; run the script again.
# The tunnel works when the tailnet policy allows only SSH to the node and
# when the node's firewall drops local-network connections.
#
# Usage: video.sh [PORT]   (default 8080)

PORT="${1:-8080}"

# rpicam-vid replaced libcamera-vid (current Raspberry Pi OS has no libcamera-vid).
if command -v rpicam-vid >/dev/null 2>&1; then
    VID=rpicam-vid
elif command -v libcamera-vid >/dev/null 2>&1; then
    VID=libcamera-vid
else
    echo "neither rpicam-vid nor libcamera-vid is installed (sudo apt install rpicam-apps)" >&2
    exit 1
fi

echo "Waiting for a viewer: in VLC open tcp/h264://127.0.0.1:$PORT through the SSH tunnel (ssh -L $PORT:127.0.0.1:$PORT ...)"
exec "$VID" -t 0 -n --inline --listen -o "tcp://127.0.0.1:$PORT"
