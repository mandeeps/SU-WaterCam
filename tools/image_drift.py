#!/home/pi/SU-WaterCam/venv/bin/python
"""Measure how far a unit's view has moved: register its photos to a reference photo.

A unit whose mount slowly tilts or turns moves everything in its photos, the
waterline included, so a waterline read from the masks can drift with no change
in water level. Masks hold no fixed features to tell the two apart; the photos
do. This compares photos already on the card with a reference photo and prints
the image shift, so only a few KB of numbers have to leave the unit, not the
photos (about 1 MB each).

    python tools/image_drift.py --from 20260105        # one photo a day vs the earliest since then
    python tools/image_drift.py --roi 0.6,0.3,1.0,0.6  # features only in this box
    python tools/image_drift.py --crop 0.0,0.3,0.7,0.5 --dates 20260105,20260120

Method: grayscale, scaled to --width; SIFT features (inside --roi if given);
Lowe's ratio test; a similarity transform (shift, rotation, scale) fitted with
RANSAC (cv2.estimateAffinePartial2D). A fit with a scale outside 0.9-1.1 or a
rotation past 10 degrees is reported as an error: it matched another scene.
The default reference is the earliest photo on the card, which may be a bench
photo from before deployment: give --from (the deployment day) or --reference.
Water, clouds and cars move between
photos and give false matches; --roi keeps the features on fixed things (banks,
walls, concrete), and the inlier count says how well the fit is supported.

Read-only on the card. It writes only to --out (default a new directory under
/tmp) and refuses an --out inside the images directory. It runs at the lowest
CPU priority with one OpenCV thread, and stops cleanly at --max-seconds with
the photos done so far, so it can run inside a wake without holding the unit.

It imports only the standard library, numpy and cv2, so it can be copied to a
unit and run on its own with the checkout's venv python.

Output: one JSON line per photo on stdout and in OUT/drift.jsonl, then a
summary line. Fields: photo, dx_px, dy_px (full-size pixels, photo minus
reference), rotation_deg, scale, matches, inliers, and dy_band_px, the vertical
shift at the --band rows (from the whole transform, so rotation counts too).
With --crop, OUT also gets a grayscale crop of each photo (quarter size, JPEG
quality 60, a few KB each).
"""
import argparse
import datetime
import json
import os
import re
import sys
import time

#: Capture directories are named by the node clock: images/YYYYMMDD-HHMMSS[...]/
CAPTURE_RE = re.compile(r"^(\d{8})-(\d{6})")
PHOTO_SUFFIX = "-NIR-OFF.jpg"
DEFAULT_IMAGES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "images")
#: Lowe's ratio test threshold
RATIO = 0.75
MIN_INLIERS = 10
#: A fixed mount moves a little; a fit outside these is a wrong match (another scene,
#: a dark photo), reported as an error with its numbers. On a real unit at one site
#: (2026) the fits stayed within 6 px and 0.06 degrees over three weeks, while
#: photos of another scene gave scales near 0 and rotations past 100 degrees.
MAX_ROTATION_DEG = 10.0
SCALE_RANGE = (0.9, 1.1)


def box(text):
    """'x0,y0,x1,y1' as fractions of the frame, 0 <= x0 < x1 <= 1 (same for y)."""
    try:
        x0, y0, x1, y1 = (float(v) for v in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected x0,y0,x1,y1 fractions, got {text!r}")
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise argparse.ArgumentTypeError(f"box {text!r} is not inside 0..1 with x0<x1, y0<y1")
    return (x0, y0, x1, y1)


def day(text):
    """YYYYMMDD as a date."""
    try:
        return datetime.datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYYMMDD, got {text!r}")


def band(text):
    """'y0,y1' as fractions of the frame height."""
    try:
        y0, y1 = (float(v) for v in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected y0,y1 fractions, got {text!r}")
    if not 0 <= y0 < y1 <= 1:
        raise argparse.ArgumentTypeError(f"band {text!r} is not inside 0..1 with y0<y1")
    return (y0, y1)


def find_photos(images_dir):
    """[(datetime, path)] of every capture's NIR-OFF photo, oldest first."""
    out = []
    try:
        names = os.listdir(images_dir)
    except OSError:
        return out
    for name in names:
        m = CAPTURE_RE.match(name)
        d = os.path.join(images_dir, name)
        if not m or not os.path.isdir(d):
            continue
        try:
            when = datetime.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
            files = os.listdir(d)
        except (ValueError, OSError):
            continue
        for f in sorted(files):
            if f.endswith(PHOTO_SUFFIX):
                out.append((when, os.path.join(d, f)))
                break
    out.sort()
    return out


def pick(photos, hour=None, dates=None, every=False):
    """The photos to measure: every one, or per day the one closest to `hour`
    (node clock, 0-24), only on `dates` (YYYYMMDD strings) if given."""
    if dates is not None:
        dates = set(dates)
        photos = [p for p in photos if p[0].strftime("%Y%m%d") in dates]
    if every:
        return list(photos)
    best = {}
    for when, path in photos:
        day = when.date()
        off = abs(when.hour + when.minute / 60 + when.second / 3600 - hour)
        if day not in best or off < best[day][0]:
            best[day] = (off, when, path)
    return [(w, p) for _, w, p in (best[d] for d in sorted(best))]


def inside(path, parent):
    path, parent = os.path.realpath(path), os.path.realpath(parent)
    return path == parent or path.startswith(parent + os.sep)


class Registrar:
    """SIFT features of the reference once; each photo is fitted against them."""

    def __init__(self, cv2, np, reference, width, roi=None):
        self.cv2, self.np, self.width, self.roi = cv2, np, width, roi
        self.sift = cv2.SIFT_create()
        self.matcher = cv2.BFMatcher(cv2.NORM_L2)
        img = self.load(reference)
        if img is None:
            raise ValueError(f"cannot read reference photo {reference}")
        self.ref_shape = img.shape
        self.ref_kp, self.ref_des = self.features(img)

    def load(self, path):
        """Grayscale at the working width; (image, full-size width) or None."""
        g = self.cv2.imread(path, self.cv2.IMREAD_GRAYSCALE)
        if g is None:
            return None
        self.full_w = g.shape[1]
        if g.shape[1] != self.width:
            h = round(g.shape[0] * self.width / g.shape[1])
            g = self.cv2.resize(g, (self.width, h), interpolation=self.cv2.INTER_AREA)
        return g

    def features(self, img):
        mask = None
        if self.roi is not None:
            h, w = img.shape
            x0, y0, x1, y1 = self.roi
            mask = self.np.zeros((h, w), self.np.uint8)
            mask[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)] = 255
        return self.sift.detectAndCompute(img, mask)

    def measure(self, path, band_rows=None):
        """Dict for one photo: the similarity transform from reference to photo."""
        np, cv2 = self.np, self.cv2
        img = self.load(path)
        if img is None:
            return {"photo": path, "error": "unreadable"}
        if img.shape != self.ref_shape:
            return {"photo": path, "error": f"size {img.shape[::-1]} differs from the reference {self.ref_shape[::-1]}"}
        full = self.full_w / self.width        # working px -> full-size px
        kp, des = self.features(img)
        if des is None or self.ref_des is None or len(des) < 2 or len(self.ref_des) < 2:
            return {"photo": path, "error": "too few features", "matches": 0}
        good = []
        for pair in self.matcher.knnMatch(self.ref_des, des, k=2):
            if len(pair) == 2 and pair[0].distance < RATIO * pair[1].distance:
                good.append(pair[0])
        out = {"photo": path, "matches": len(good)}
        if len(good) < MIN_INLIERS:
            out["error"] = "too few matches"
            return out
        src = np.float32([self.ref_kp[m.queryIdx].pt for m in good])
        dst = np.float32([kp[m.trainIdx].pt for m in good])
        A, inl = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=3.0)
        n_in = int(inl.sum()) if inl is not None else 0
        out["inliers"] = n_in
        if A is None or n_in < MIN_INLIERS:
            out["error"] = "no transform with enough inliers"
            return out
        scale = float(np.hypot(A[0, 0], A[1, 0]))
        out.update({
            "dx_px": round(float(A[0, 2]) * full, 1),
            "dy_px": round(float(A[1, 2]) * full, 1),
            "rotation_deg": round(float(np.degrees(np.arctan2(A[1, 0], A[0, 0]))), 3),
            "scale": round(scale, 4),
        })
        if not (SCALE_RANGE[0] <= scale <= SCALE_RANGE[1]) or abs(out["rotation_deg"]) > MAX_ROTATION_DEG:
            out["error"] = "implausible transform (another scene or a wrong match)"
        if band_rows is not None:
            h, w = self.ref_shape
            y = (band_rows[0] + band_rows[1]) / 2 * h
            xs = np.linspace(0, w - 1, 9)
            # vertical position the reference's band moves to, across the width
            moved = A[1, 0] * xs + A[1, 1] * y + A[1, 2]
            out["dy_band_px"] = round(float(np.median(moved - y)) * full, 1)
        return out


def save_crop(cv2, path, crop, out_dir):
    g = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    if g is None:
        return None
    h, w = g.shape
    x0, y0, x1, y1 = crop
    c = g[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]
    c = cv2.resize(c, (max(1, c.shape[1] // 4), max(1, c.shape[0] // 4)), interpolation=cv2.INTER_AREA)
    name = os.path.join(out_dir, "crop_" + os.path.basename(path))
    cv2.imwrite(name, c, [cv2.IMWRITE_JPEG_QUALITY, 60])
    return name


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--images", default=DEFAULT_IMAGES, help="the capture directories (default: the repo's images/)")
    ap.add_argument("--reference", help="reference photo (default: the earliest NIR-OFF photo)")
    ap.add_argument("--hour", type=float, default=12.0, help="per day, the capture closest to this hour of the node clock (default 12)")
    ap.add_argument("--every", action="store_true", help="every capture, not one a day")
    ap.add_argument("--dates", type=lambda s: s.split(","), help="only these days, YYYYMMDD,YYYYMMDD,...")
    ap.add_argument("--from", dest="from_day", type=day, help="ignore photos before this day, YYYYMMDD (e.g. bench photos before deployment); also the default reference's earliest day")
    ap.add_argument("--roi", type=box, help="features only in this box, x0,y0,x1,y1 fractions")
    ap.add_argument("--band", type=band, help="also report the vertical shift at these rows, y0,y1 fractions")
    ap.add_argument("--crop", type=box, help="save a small grayscale crop of each photo, x0,y0,x1,y1 fractions")
    ap.add_argument("--width", type=int, default=1296, help="working width in pixels (default 1296, the mask size)")
    ap.add_argument("--max-seconds", type=float, default=240.0, help="stop after this long with the photos done (default 240)")
    ap.add_argument("--out", help="output directory (default: a new one under /tmp)")
    a = ap.parse_args(argv)
    if not 0 <= a.hour <= 24:
        ap.error("--hour must be 0-24")
    if a.width < 64:
        ap.error("--width must be at least 64")

    start = time.monotonic()
    out_dir = a.out or os.path.join("/tmp", "image_drift-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    if inside(out_dir, a.images):
        print(f"refusing to write inside the images directory: {out_dir}", file=sys.stderr)
        return 2
    try:
        os.nice(19)
    except OSError:
        pass
    import cv2
    import numpy as np
    cv2.setNumThreads(1)

    photos = find_photos(a.images)
    if a.from_day is not None:
        photos = [p for p in photos if p[0].date() >= a.from_day]
    if not photos and not a.reference:
        print(f"no {PHOTO_SUFFIX} photos under {a.images}", file=sys.stderr)
        return 1
    reference = a.reference or photos[0][1]
    chosen = [(w, p) for w, p in pick(photos, a.hour, a.dates, a.every)
              if os.path.realpath(p) != os.path.realpath(reference)]
    os.makedirs(out_dir, exist_ok=True)
    try:
        reg = Registrar(cv2, np, reference, a.width, a.roi)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 1
    done = failed = 0
    stopped = False
    with open(os.path.join(out_dir, "drift.jsonl"), "a") as log:
        for when, path in chosen:
            if time.monotonic() - start > a.max_seconds:
                stopped = True
                break
            try:
                r = reg.measure(path, a.band)
            except Exception as e:    # one bad photo must not end the run
                r = {"photo": path, "error": f"{type(e).__name__}: {e}"}
            r["taken"] = when.strftime("%Y-%m-%d %H:%M:%S")
            if a.crop is not None:
                r["crop"] = save_crop(cv2, path, a.crop, out_dir)
            line = json.dumps(r)
            print(line, flush=True)
            log.write(line + "\n")
            log.flush()
            done += 1
            failed += "error" in r
    summary = {"summary": True, "reference": reference, "photos_on_card": len(photos),
               "chosen": len(chosen), "measured": done, "failed": failed,
               "stopped_at_time_limit": stopped, "seconds": round(time.monotonic() - start, 1),
               "out": out_dir}
    line = json.dumps(summary)
    print(line, flush=True)
    with open(os.path.join(out_dir, "drift.jsonl"), "a") as log:
        log.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
