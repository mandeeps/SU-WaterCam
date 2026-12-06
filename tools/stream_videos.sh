#!/bin/sh
# Simple script to launch both optical camera and thermal camera streaming servers
# Both listen for an SSH tunnel: from your computer run
#   ssh -L 8080:127.0.0.1:8080 -L 3000:127.0.0.1:3000 pi@<node's Tailscale name>
# start this script in that session, then open http://localhost:8080/ (optical)
# and http://localhost:3000/ (thermal) in two browser windows
python video.py &
/home/pi/git/leptonic/bin/leptonic /dev/spidev0.0 &
cd /home/pi/git/leptonic/frontend && npm start
