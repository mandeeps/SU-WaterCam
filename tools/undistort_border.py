"""Fill the black border that lens undistortion leaves in the model input.

coreg_multiple undistorts the NIR-OFF photo with getOptimalNewCameraMatrix
alpha=1, which keeps every source pixel and so leaves curved black borders
(about 11% of the frame with the reference calibration). No segmentation model
we have was trained on such borders: every labeled scene predates the
undistortion (2026-07-24) and is in the raw camera frame. On the labeled test
set (2026-12-14) black borders lowered the RGB model's water IoU from 0.745 (raw)
to 0.692; this fill brought it back to 0.735.

The fill used here is what BORDER_REFLECT would have given at undistortion time:
a border pixel takes the value of the source pixel mirrored back into the photo,
read from the undistorted image where that source pixel landed. Geometry is
unchanged, so the TIFF, thermal registration, labels and georeferencing are
untouched; only the model's input copy is filled, and the mask is set to "not
water" over the border afterwards.

The border is rebuilt from the calibration the node used and checked against
the undistorted camera matrix coreg_multiple recorded in
coregistration_metadata.json. When either is missing or they disagree, nothing
is filled (the capture was not undistorted, or the calibration changed since).
"""
from __future__ import annotations

import json
import logging
import os
from typing import Optional

import cv2
import numpy as np

log = logging.getLogger("undistort_border")

METADATA_NAME = "coregistration_metadata.json"
#: Largest difference (pixels, full-resolution frame) between the recorded
#: undistorted camera matrix and the one rebuilt from the calibration.
MATRIX_TOLERANCE_PX = 0.5
#: Bands coreg_multiple does not undistort; the fill leaves them unchanged.
NOT_UNDISTORTED = frozenset({"thermal"})


def default_calibration_path() -> str:
    """Same file coreg_multiple._default_calibration_path() resolves."""
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(repo_root, "config", "camera_calibration.json")


class BorderFill:
    """Sampling maps for one TIFF size; `apply` fills, `valid` marks the image area.

    The outermost row of image pixels is not clean: undistortion and the resize
    into the TIFF blend it with the black border, and sampling next to it would
    pull black into the fill. So `apply` first gives every border and edge-row
    pixel the value of its nearest clean pixel (`near_y`, `near_x`), then fills
    the border by the reflect maps from that copy. Edge-row pixels keep that
    nearest-clean value in the model input; they still count as image area.
    """

    def __init__(self, map_x: np.ndarray, map_y: np.ndarray, valid: np.ndarray,
                 clean: np.ndarray, near_y: np.ndarray, near_x: np.ndarray):
        self.map_x, self.map_y, self.valid = map_x, map_y, valid
        self.clean, self.near_y, self.near_x = clean, near_y, near_x

    def apply(self, img: np.ndarray, band_names=None) -> np.ndarray:
        """Fill the border of a (bands, H, W) array. Clean image pixels are unchanged.

        `band_names` (one per band, None where unknown): bands in NOT_UNDISTORTED
        are left as they are. The thermal band is the Lepton frame resampled by
        registration, not undistorted, so it holds real values in the border.
        """
        out = img.copy()
        border = ~self.valid
        edge = self.valid & ~self.clean
        work = img.copy()
        work[:, ~self.clean] = img[:, self.near_y, self.near_x]
        names = list(band_names) if band_names is not None else [None] * img.shape[0]
        if len(names) != img.shape[0]:
            raise ValueError(f"{len(names)} band names for {img.shape[0]} bands")
        for b in range(img.shape[0]):
            if names[b] in NOT_UNDISTORTED:
                continue
            filled = cv2.remap(work[b], self.map_x, self.map_y, cv2.INTER_LINEAR,
                               borderMode=cv2.BORDER_REFLECT)
            out[b][border] = filled[border]
            out[b][edge] = work[b][edge]
        return out


def _scaled_intrinsics(cal: dict, w: int, h: int):
    K = np.array(cal["K"], dtype=np.float64)
    D = np.array(cal["D"], dtype=np.float64).reshape(-1, 1)
    cw, ch = (cal.get("img_size") or [w, h])[:2]
    if (cw, ch) != (w, h):
        sx, sy = w / float(cw), h / float(ch)
        if abs(sx - sy) > 1e-3:
            return None
        K = K.copy()
        K[0, 0] *= sx; K[0, 2] *= sx
        K[1, 1] *= sy; K[1, 2] *= sy
    return K, D


def build_fill(K: np.ndarray, D: np.ndarray, new_K: np.ndarray, photo_wh: tuple,
               tiff_wh: tuple) -> BorderFill:
    """Maps for a TIFF of size tiff_wh made by undistorting a photo_wh photo with
    (K, D) -> new_K and then resizing (cv2.resize pixel-centre convention)."""
    W, H = photo_wh
    w, h = tiff_wh
    sx, sy = w / float(W), h / float(H)
    # Camera matrix of the resized undistorted frame: x_t = (x_f + 0.5) * s - 0.5
    P = new_K.astype(np.float64).copy()
    P[0, 0] *= sx; P[0, 2] = (P[0, 2] + 0.5) * sx - 0.5
    P[1, 1] *= sy; P[1, 2] = (P[1, 2] + 0.5) * sy - 0.5
    # Source (raw photo, full resolution) coordinates of every TIFF pixel
    src_x, src_y = cv2.initUndistortRectifyMap(K, D, None, P, (w, h), cv2.CV_32FC1)
    valid = (src_x >= 0) & (src_x <= W - 1) & (src_y >= 0) & (src_y <= H - 1)

    map_x = np.tile(np.arange(w, dtype=np.float32), (h, 1))
    map_y = np.tile(np.arange(h, dtype=np.float32)[:, None], (1, w))
    ys, xs = np.nonzero(~valid)
    if len(xs):
        rx = src_x[ys, xs].astype(np.float64)
        ry = src_y[ys, xs].astype(np.float64)
        # BORDER_REFLECT ("fedcba|abcdefgh"): -1 -> 0, W -> W-1
        rx = np.where(rx < 0, -rx - 1, np.where(rx > W - 1, 2 * W - 1 - rx, rx))
        ry = np.where(ry < 0, -ry - 1, np.where(ry > H - 1, 2 * H - 1 - ry, ry))
        rx = np.clip(rx, 0, W - 1); ry = np.clip(ry, 0, H - 1)
        pts = np.stack([rx, ry], axis=1).reshape(-1, 1, 2)
        dst = cv2.undistortPoints(pts, K, D, P=P).reshape(-1, 2)
        map_x[ys, xs] = dst[:, 0]
        map_y[ys, xs] = dst[:, 1]

    # Clean = image pixels not touching the border (3x3); nearest clean pixel for the rest
    clean = cv2.erode(valid.astype(np.uint8), np.ones((3, 3), np.uint8),
                      borderType=cv2.BORDER_CONSTANT, borderValue=1) > 0
    _, labels = cv2.distanceTransformWithLabels((~clean).astype(np.uint8), cv2.DIST_L2, 5,
                                                labelType=cv2.DIST_LABEL_PIXEL)
    cy, cx = np.nonzero(clean)
    lut_y = np.zeros(labels.max() + 1, np.intp); lut_x = np.zeros(labels.max() + 1, np.intp)
    lut_y[labels[cy, cx]] = cy; lut_x[labels[cy, cx]] = cx
    near = labels[~clean]
    return BorderFill(map_x, map_y, valid, clean, lut_y[near], lut_x[near])


_cache: dict = {}


def fill_for_capture(tiff_path: str, tiff_wh: tuple,
                     calibration_path: Optional[str] = None) -> Optional[BorderFill]:
    """The BorderFill for this capture's TIFF, or None when it was not undistorted
    (no recorded matrix), the calibration is missing, or the two disagree."""
    meta_path = os.path.join(os.path.dirname(os.path.abspath(tiff_path)), METADATA_NAME)
    try:
        with open(meta_path) as f:
            info = (json.load(f) or {}).get("image_info") or {}
        recorded = info.get("undistorted_camera_matrix")
        shape = (info.get("nir_off") or {}).get("shape")
        if not recorded or not shape:
            return None
        H, W = int(shape[0]), int(shape[1])
        recorded = np.array(recorded, dtype=np.float64)
    except (OSError, ValueError, TypeError, AttributeError):
        return None

    cal_path = calibration_path or default_calibration_path()
    try:
        with open(cal_path) as f:
            cal = json.load(f)
        mtx = _scaled_intrinsics(cal, W, H)
    except (OSError, ValueError, KeyError, TypeError):
        mtx = None
    if mtx is None:
        log.warning("border fill skipped: calibration %s unusable for %dx%d", cal_path, W, H)
        return None
    K, D = mtx
    new_K, _ = cv2.getOptimalNewCameraMatrix(K, D, (W, H), 1, (W, H))
    if recorded.shape != (3, 3) or np.abs(new_K - recorded).max() > MATRIX_TOLERANCE_PX:
        log.warning("border fill skipped: calibration does not match the capture's recorded "
                    "undistorted camera matrix (%s)", meta_path)
        return None

    key = (tuple(K.ravel()), tuple(D.ravel()), tuple(new_K.ravel()), (W, H), tuple(tiff_wh))
    if key not in _cache:
        _cache.clear()
        _cache[key] = build_fill(K, D, new_K, (W, H), tuple(tiff_wh))
    return _cache[key]
