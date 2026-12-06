#!/bin/sh
# Simple script to launch both optical camera and thermal camera streaming servers
# Reach them through an SSH tunnel: from your computer run
#   ssh -t -L 8080:127.0.0.1:8080 -L 3000:127.0.0.1:3000 pi@<node's Tailscale name>
# run this script from the tools/ directory in that session, then open
# http://localhost:8080/ (optical) and http://localhost:3000/ (thermal) in two
# browser windows. The thermal page is untested through the tunnel: if it
# needs another port, forward that one too.
python video.py &
/home/pi/git/leptonic/bin/leptonic /dev/spidev0.0 &
cd /home/pi/git/leptonic/frontend && npm start
