# Image drift: has the unit's view moved?

`tools/image_drift.py` measures how far a unit's photos have moved against a
reference photo, on the unit itself, and prints a few numbers per photo. It is
for remote checks when the photos can't be fetched cheaply: a photo is about
1.1 MB, while the output for a month of daily photos is a few KB.

## Why it is needed

A waterline or water extent read from the masks moves when the water moves,
but also when the mount slowly tilts or turns. The masks hold no fixed
features, so they cannot tell the two apart. The IMU's tilt reading
(`pose_tilt_change_deg`, see `tools/registration_orientation.py`) says that
the unit tilted and by how much, but not how far the image moved. This tool
measures the image shift directly from fixed features in the photos (banks,
walls, concrete).

## What it measures

For each chosen photo, a similarity transform from the reference photo to it:

| Field | Meaning |
|---|---|
| `dx_px`, `dy_px` | shift in full-size pixels (2592x1944 photos), photo minus reference; positive `dy_px` means the scene moved down in the frame |
| `rotation_deg` | rotation of the photo against the reference |
| `scale` | 1.0 for a fixed mount and lens |
| `dy_band_px` | with `--band`, the vertical shift at those rows (rotation included): the shift of a waterline in that band |
| `matches`, `inliers` | feature matches after the ratio test, and those the fit kept; a few dozen inliers or fewer is a weak fit |
| `error` | why a photo has no usable fit: unreadable, too few features or matches, a size different from the reference, or an implausible transform |

Masks are half size (1296x972), so a mask's shift is half of `dx_px` and `dy_px`.

Method: grayscale at `--width` pixels (default 1296), SIFT features (inside
`--roi` if given), Lowe's ratio test, then `cv2.estimateAffinePartial2D` with
RANSAC. A fit with a scale outside 0.9-1.1 or a rotation past 10 degrees is
reported as `implausible transform`: it matched another scene (a bench photo,
another site) or a dark frame, not a mount that moved.

## Running it

From `~/SU-WaterCam`, with the node's venv:

```bash
venv/bin/python tools/image_drift.py --from YYYYMMDD --roi x0,y0,x1,y1 --band y0,y1
```

- `--from`: the deployment day. Without it the default reference is the
  earliest photo on the card, which may be a bench photo; every fit then fails.
  `--reference PATH` names the reference photo directly.
- `--roi`: keep features to fixed things. Water, sky, vegetation in wind and
  parked cars move between photos and pull the fit; choose the box from a
  photo of the site.
- `--band`: the rows of the waterline, to get `dy_band_px`.
- By default one photo per day, the capture closest to noon of the node clock
  (`--hour`); `--every` takes them all, `--dates` limits the days.
- `--crop x0,y0,x1,y1` also saves a grayscale crop of each photo at quarter
  size, JPEG quality 60 (a few KB to tens of KB each), to check by eye.
- Output: JSON lines on stdout and in `OUT/drift.jsonl`, then a summary line.
  `--out` defaults to a new directory under `/tmp`; a directory inside
  `images/` is refused.

The script imports only the standard library, numpy and cv2, so a copy can
run from outside the checkout with the venv's python.

## On a field unit

- It only reads the photos. It runs at the lowest CPU priority with one
  OpenCV thread and stops at `--max-seconds` (default 240) with what it has,
  so it fits inside a wake without holding the unit on.
- It is slow: about 6-7 s a photo on a laptop at the default width, and more
  on a Pi. With the default time limit, one wake covers a few photos; run it
  over several wakes with `--dates`, or lower `--width` (648 halves the work;
  shifts are still given in full-size pixels).
- Photos may already be gone: `data_retention_days` and the free-space rule
  (`tools/data_retention.py`) remove the oldest captures. The summary line
  gives `photos_on_card`.

## Limits

- It measures the image, not the cause: a moved mount, a camera knocked in
  its housing and a refocused lens look alike.
- A scene that changed a lot (snow, leaves, high water over the features in
  `--roi`) gives few inliers or none.
- Shifts under about a pixel are within the fit's noise.
