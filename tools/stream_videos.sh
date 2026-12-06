#!/bin/sh
# Simple script to launch both optical camera and thermal camera streaming servers
# Reach them through an SSH tunnel: from your computer run
#   ssh -t -L 8080:127.0.0.1:8080 -L 3000:127.0.0.1:3000 pi@<node's Tailscale name>
# run this script from the tools/ directory in that session, then open
# http://localhost:8080/ (optical) and http://localhost:3000/ (thermal) in two
# browser windows. The thermal page is untested through the tunnel: if it
# needs another port, forward that one too.
# Ctrl-C (or a dropped SSH session) ends npm; the trap then stops the two background servers, which
# would otherwise keep running (and video.py keep the camera).
python video.py &
VPID=$!
/home/pi/git/leptonic/bin/leptonic /dev/spidev0.0 &
LPID=$!
trap 'kill $VPID $LPID 2>/dev/null' EXIT HUP INT TERM
cd /home/pi/git/leptonic/frontend && npm start
