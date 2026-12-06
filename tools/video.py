#!/home/pi/SU-WaterCam/venv/bin/python
# PiCamera2 streaming video example
# We are using it to help focus the optical camera.
#
# It listens on 127.0.0.1 only: the stream is unauthenticated. From your
# computer, open an SSH tunnel that starts it:
#   ssh -t -L 8080:127.0.0.1:8080 pi@<node's Tailscale name> \
#       'cd ~/SU-WaterCam && venv/bin/python tools/video.py'
# then open http://localhost:8080/ in a browser. Ctrl-C stops it (-t passes
# Ctrl-C to the node). The tunnel works when the tailnet policy allows only
# SSH to the node and when the node's firewall
# (config/nftables/watercam-host.nft) drops local-network connections.
# --bind ADDRESS listens elsewhere (--bind 0.0.0.0 for a bench on a trusted
# network, with the port opened in the firewall for the session:
#   sudo nft insert rule inet watercam_host input tcp dport 8080 accept);
# --port changes the port.

import argparse
import io
import socketserver
from http import server
from threading import Condition

# HTML page for the MJPEG streaming demo
PAGE = """\
<html>
<head>
<title>Pi Camera Stream</title>
</head>
<body>
<img src="stream.mjpg" width="640" height="480" />
</body>
</html>
"""

# Class to handle streaming output
class StreamingOutput(io.BufferedIOBase):
    def __init__(self):
        self.frame = None
        self.condition = Condition()

    def write(self, buf):
        with self.condition:
            self.frame = buf
            self.condition.notify_all()

# Class to handle HTTP requests
class StreamingHandler(server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/':
            # Redirect root path to index.html
            self.send_response(301)
            self.send_header('Location', '/index.html')
            self.end_headers()
        elif self.path == '/index.html':
            # Serve the HTML page
            content = PAGE.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', len(content))
            self.end_headers()
            self.wfile.write(content)
        elif self.path == '/stream.mjpg':
            # Set up MJPEG streaming
            self.send_response(200)
            self.send_header('Age', 0)
            self.send_header('Cache-Control', 'no-cache, private')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=FRAME')
            self.end_headers()
            try:
                while True:
                    with output.condition:
                        output.condition.wait()
                        frame = output.frame
                    self.wfile.write(b'--FRAME\r\n')
                    self.send_header('Content-Type', 'image/jpeg')
                    self.send_header('Content-Length', len(frame))
                    self.end_headers()
                    self.wfile.write(frame)
                    self.wfile.write(b'\r\n')
            except Exception as e:
                print(
                    'Removed streaming client %s: %s',
                    self.client_address, str(e))
        else:
            # Handle 404 Not Found
            self.send_error(404)
            self.end_headers()

# Class to handle streaming server 
class StreamingServer(socketserver.ThreadingMixIn, server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True

def bind_address(override=None):
    """--bind if given, else loopback (reach it through an SSH tunnel)."""
    return override or "127.0.0.1"


output = None


def main(argv=None):
    global output
    parser = argparse.ArgumentParser(description="MJPEG stream from the optical camera, for focusing")
    parser.add_argument("--bind", help="address to listen on (default: 127.0.0.1, for an SSH tunnel)")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)

    from picamera2 import Picamera2
    from picamera2.encoders import JpegEncoder
    from picamera2.outputs import FileOutput

    # Create Picamera2 instance and configure it
    picam2 = Picamera2()
    picam2.configure(picam2.create_video_configuration(main={"size": (640, 480)}))
    output = StreamingOutput()
    picam2.start_recording(JpegEncoder(), FileOutput(output))

    try:
        # Set up and start the streaming server
        address = (bind_address(args.bind), args.port)
        print(f"Streaming on http://{address[0]}:{address[1]}/", flush=True)
        if address[0] == "127.0.0.1":
            print(f"From your computer: ssh -t -L {args.port}:127.0.0.1:{args.port} pi@<node>, "
                  f"then open http://localhost:{args.port}/", flush=True)
        httpd = StreamingServer(address, StreamingHandler)
        httpd.serve_forever()
    finally:
        # Stop recording when the script is interrupted
        picam2.stop_recording()


if __name__ == "__main__":
    main()

