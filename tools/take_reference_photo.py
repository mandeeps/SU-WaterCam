#!/home/pi/SU-WaterCam/venv/bin/python
"""One photo for the reference-photo step of tools/field_setup.py, taken the way the
capture pipeline takes its NIR-OFF frame (tt_take_photos.take_two_photos).

    python tools/take_reference_photo.py OUT.jpg

Why not rpicam-still: with its default auto exposure it gave nearly white photos on
some units (SU-WaterCam #357) where the pipeline's frames from the same spot were
well exposed. So this uses the pipeline's camera setup and exposure handling:
picamera2, the 2592x1944 still configuration, the IR-cut filter IN (GPIO 21 low),
a wait for the filter and for auto exposure and white balance to settle, then
exposure, gain and white balance locked at the settled values before the shot.

The constants below match tt_take_photos.py; that file is compiled into
output/ticktalk_main.pickle, so it is not edited to share them.

Prints one JSON line on success: {"path", "size", "exposure_us", "analogue_gain"}.
Exit code 0 on success, 1 on a camera error (the message goes to stderr).
"""
import json
import sys
import time

#: The pipeline's frame size (tt_take_photos.py)
PHOTO_SIZE = (2592, 1944)
#: The IR-cut filter's control pin: low = filter in (normal photo)
NIR_FILTER_GPIO = 21
#: The filter motor needs ~300 ms to move; same margin as the pipeline
NIR_FILTER_SETTLE_S = 0.5
#: Auto exposure and white balance warmup before they are locked
NIR_AWB_WARMUP_S = 2.0


def take(path: str) -> dict:
    from picamera2 import Picamera2
    from gpiozero import LED

    picam2 = Picamera2()
    pin = None
    try:
        picam2.configure(picam2.create_still_configuration(main={"format": "RGB888", "size": PHOTO_SIZE}))
        pin = LED(NIR_FILTER_GPIO)
        picam2.start()
        pin.off()                                   # filter IN, like the NIR-OFF frame
        time.sleep(NIR_FILTER_SETTLE_S + NIR_AWB_WARMUP_S)
        exposure, gain = None, None
        try:
            meta = picam2.capture_metadata()
            gains = meta.get("ColourGains", (1.0, 1.0))
            exposure = meta.get("ExposureTime", 10_000)
            gain = meta.get("AnalogueGain", 1.0)
            picam2.set_controls({"AwbEnable": False, "ColourGains": gains,
                                 "AeEnable": False, "ExposureTime": exposure, "AnalogueGain": gain})
            time.sleep(0.1)
        except Exception as exc:  # noqa: BLE001 - the pipeline carries on with auto too
            print(f"Camera control lock failed: {exc}; continuing with auto", file=sys.stderr)
        picam2.capture_file(path)
        return {"path": path, "size": list(PHOTO_SIZE), "exposure_us": exposure, "analogue_gain": gain}
    finally:
        try:
            picam2.stop()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)                             # let picamera2's listener thread drain
        try:
            picam2.close()
        except Exception:  # noqa: BLE001
            pass
        if pin is not None:
            pin.close()                             # releases the pin: filter out, as after every capture


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: take_reference_photo.py OUT.jpg", file=sys.stderr)
        return 2
    try:
        print(json.dumps(take(argv[0])))
    except Exception as exc:  # noqa: BLE001
        print(f"Camera capture failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
