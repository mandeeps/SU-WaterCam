#!/usr/bin/env python
# Take two photos with Dorhea IR-Cut Camera
# One with NIR filter in place and one without
# Set GPIO HIGH to include NIR in the red band and LOW for normal photo
# Call add_metadata to get info from IMU and GPS
# Run lepton and capture binaries to save data from Flir in same directory

from ticktalkpython.SQ import SQify

def take_photo(directory: str, nir: str, picam2) -> str:
    from os import path #, makedirs, chdir
    from datetime import datetime
    from tools.add_metadata import add_metadata

    time = datetime.now().strftime('%Y%m%d-%H%M%S')
    image = path.join(directory, f'{time}-NIR-{nir}.jpg')
    print(f'taking photo: {image}')

    try:
        picam2.start_and_capture_file(image, show_preview=False)
    except Exception:
        print("Camera failed to capture")

    # get IMU and GPS data and save into image EXIF and XMP
    add_metadata(image)

@SQify
def flir(directory):
    from os import makedirs, path, rename
    from glob import glob
    from tools.wake_gate import is_skip
    if is_skip(directory):
        return None   # a skipped iteration (tools/wake_gate.py)
    import subprocess
    import time as _time
    from datetime import datetime

    date = datetime.now().strftime('%Y%m%d-%H%M%S')
    _flir_t0 = _time.time()
    print(f"[flir] start")

    def _find_project_root(start):
        candidate = path.abspath(start)
        for _ in range(6):
            candidate = path.dirname(candidate)
            if path.exists(path.join(candidate, "capture")):
                return candidate
        return None

    project_root = _find_project_root(directory) or path.dirname(path.dirname(path.abspath(directory)))
    capture_bin = path.join(project_root, "capture")
    lepton_bin  = path.join(project_root, "lepton")
    lepton_reset = path.join(project_root, "tools", "lepton_reset.py")

    try:
        makedirs(directory, exist_ok=True)
    except Exception as exc:
        # No shared fallback directory: the later steps work on `directory`, so
        # frames written elsewhere would never be used, and a directory reused
        # across captures would hand stale outputs to the next one.
        print(f"Unable to create FLIR output directory '{directory}': {exc}")
        return True

    def _reset_lepton():
        import sys
        if not path.isfile(lepton_reset):
            print(f"Lepton reset script not found: {lepton_reset}")
            return
        try:
            subprocess.run(
                [sys.executable, lepton_reset], check=True, timeout=10,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            print(f"Lepton reset failed: {exc}")

    def _run_flir_cmd(label, command):
        import time

        if not path.isfile(command[0]):
            print(f"Check Lepton state - {label} binary not found: {command[0]}")
            return []

        if label == "capture":
            out_glob = path.join(directory, "IMG_*.pgm")
        elif label == "lepton":
            out_glob = path.join(directory, "lepton_temp_*.csv")
        else:
            out_glob = None

        start_time = time.time()
        try:
            proc = subprocess.run(
                command,
                timeout=20,
                cwd=directory,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired:
            print(f"Check Lepton state - {label} timed out")
            _reset_lepton()
            return []
        except Exception as exc:
            print(f"Check Lepton state - {label} failed: {exc}")
            _reset_lepton()
            return []

        if proc.returncode != 0:
            print(f"Check Lepton state - {label} failed (rc={proc.returncode})")
            _reset_lepton()
            return []

        MTIME_SLOP_SEC = 1
        # Verify output was written during this run. Allow a small mtime slop
        # for filesystems with coarse timestamp granularity and minor clock /
        # timestamp-recording skew, while still requiring output to be fresh.
        # Using mtime handles both new files and overwrites of existing files.
        if out_glob is not None:
            fresh = [f for f in glob(out_glob) if path.getmtime(f) >= start_time - MTIME_SLOP_SEC]
            if not fresh:
                print(f"Check Lepton state - {label} completed but no fresh output found")
                _reset_lepton()
                return []
            return fresh

        return []

    # Return fresh paths from each command so the rename step uses exactly
    # the files produced by this run — no re-glob that could match a file
    # from a concurrent run sharing the same (fallback) directory.
    capture_fresh = _run_flir_cmd("capture", [capture_bin])
    if not capture_fresh:
        # The failed run has already reset the Lepton. A frame is the whole point
        # of the thermal step, so try once more now that it is reset.
        print("[flir] capture failed: retrying once after the reset")
        capture_fresh = _run_flir_cmd("capture", [capture_bin])
    print(f"[flir] capture done: {_time.time() - _flir_t0:.1f}s")
    if not capture_fresh:
        print("⚠️ [flir] no thermal frame for this capture (after one retry)")
        try:
            from tools.capture_status import mark
            mark(directory, thermal="missing")
        except Exception as exc:
            print(f"Could not record the missing thermal frame: {exc}")
        return True
    lepton_fresh = _run_flir_cmd("lepton", [lepton_bin])
    print(f"[flir] lepton done: {_time.time() - _flir_t0:.1f}s")

    # Rename outputs to timestamped names matching the coregistration pipeline's expectations.
    for fresh_files, dst_name in [
        (capture_fresh, f"lepton_{date}.pgm"),
        (lepton_fresh,  f"temperatures_{date}.csv"),
    ]:
        if not fresh_files:
            # e.g. lepton timed out (capture_fresh already returns early above,
            # but lepton_fresh reaching here empty was previously unguarded:
            # max() on an empty sequence raised ValueError and crashed the
            # entire TTPython runtime process, not just this iteration).
            continue
        src_path = max(fresh_files, key=path.getmtime)
        try:
            rename(src_path, path.join(directory, dst_name))
        except Exception as exc:
            print(f"Could not rename {src_path}: {exc}")

    print(f"[flir] total: {_time.time() - _flir_t0:.1f}s")
    return True


@SQify
def take_two_photos(trigger, directory):
    from tools.wake_gate import is_skip
    if is_skip(directory):
        return None   # a skipped iteration (tools/wake_gate.py)
    try:
        from picamera2 import Picamera2
    except Exception:
        print("Camera module (picamera2) unavailable - skipping photo capture")
        return True
    from gpiozero import LED
    from os import path
    from datetime import datetime

    picam2 = None
    try:
        picam2 = Picamera2()
        config = picam2.create_still_configuration(main={"format": "RGB888", "size": (2592, 1944)})
        picam2.configure(config)
    except Exception as exc:
        print(f"Camera loading error: {exc}")
        if picam2 is not None:
            try:
                picam2.close()
            except Exception:
                pass
        return True

    import time
    # IR-CUT filter motor needs ~300 ms to move; 0.5 s provides margin.
    NIR_FILTER_SETTLE_S = 0.5
    # AWB/AEC warmup: let the camera stabilize on the scene before locking so
    # both captures use identical settings and the difference reflects the filter.
    NIR_AWB_WARMUP_S = 2.0

    pin = None
    image_off = None
    image_on = None
    try:
        # inside the try: a GPIO error must still reach the finally that closes the camera
        pin = LED(21)
        picam2.start()

        # Drive pin LOW (IR filter IN) and wait for both filter movement and
        # AWB/AEC convergence before locking controls.
        pin.off()
        time.sleep(NIR_FILTER_SETTLE_S + NIR_AWB_WARMUP_S)

        # Lock AWB and AEC at current settled values.
        try:
            meta = picam2.capture_metadata()
            gains = meta.get("ColourGains", (1.0, 1.0))
            exp   = meta.get("ExposureTime", 10_000)
            gain  = meta.get("AnalogueGain", 1.0)
            picam2.set_controls({
                "AwbEnable": False, "ColourGains": gains,
                "AeEnable": False, "ExposureTime": exp, "AnalogueGain": gain,
            })
            time.sleep(0.1)
        except Exception as exc:
            print(f"Camera control lock failed: {exc}; continuing with auto")

        print(f"Pin state is: {pin.value}")
        ts_off = datetime.now().strftime('%Y%m%d-%H%M%S')
        image_off = path.join(directory, f'{ts_off}-NIR-OFF.jpg')
        print(f'taking photo: {image_off}')
        picam2.capture_file(image_off)

        pin.on()
        time.sleep(NIR_FILTER_SETTLE_S)
        print(f"Pin state is: {pin.value}")
        ts_on = datetime.now().strftime('%Y%m%d-%H%M%S')
        image_on = path.join(directory, f'{ts_on}-NIR-ON.jpg')
        print(f'taking photo: {image_on}')
        picam2.capture_file(image_on)

    except Exception as exc:
        print(f"Camera capture failed: {exc}")
    finally:
        import time as _time
        try:
            picam2.set_controls({"AwbEnable": True, "AeEnable": True})
        except Exception:
            pass
        try:
            picam2.stop()
        except Exception:
            pass
        _time.sleep(0.5)  # let picamera2 listener thread drain before close()
        try:
            picam2.close()
        except Exception:
            pass
        if pin is not None:
            pin.close()

    # Add metadata after camera is stopped (GPS/IMU reads can be slow). The
    # import is here, not at the top: add_metadata needs libxmp (exempi), and
    # if that ever breaks the photos must still be taken.
    for img in (image_off, image_on):
        if img and path.isfile(img):
            try:
                from tools.add_metadata import add_metadata
                add_metadata(img)
            except Exception as exc:
                print(f"Metadata write failed for {img}: {exc}")

    return True
