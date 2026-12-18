"""Undistortion-border fill for the segmentation input (tools/undistort_border.py).

coreg_multiple undistorts with alpha=1, which leaves black borders; the daemon
fills them (as BORDER_REFLECT would have at undistortion time) before the model
runs, and reports no water there. The geometry, the TIFF and the mask frame
must not change.
"""
import json
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import segformer_daemon as daemon  # noqa: E402
import undistort_border as ub  # noqa: E402

W, H = 320, 240
# Strong barrel distortion so the alpha=1 border is wide even at this size
K = np.array([[300.0, 0, 160.0], [0, 300.0, 120.0], [0, 0, 1]])
D = np.array([-0.35, 0.12, 0.0, 0.0, 0.0]).reshape(-1, 1)


def _new_k(k=K, d=D, size=(W, H)):
    return cv2.getOptimalNewCameraMatrix(k, d, size, 1, size)[0]


def _photo():
    """A smooth, asymmetric scene so mirrored and wrong pixels differ."""
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    # Offset from 0 so no scene pixel looks like the black border
    return np.stack([30 + x * 200 / W, 30 + y * 200 / H, 30 + (x + 2 * y) * 200 / (W + 2 * H)]).astype(np.uint8)


def _undistort(img, border=cv2.BORDER_CONSTANT):
    mx, my = cv2.initUndistortRectifyMap(K, D, None, _new_k(), (W, H), cv2.CV_32FC1)
    return np.stack([cv2.remap(b, mx, my, cv2.INTER_LINEAR, borderMode=border, borderValue=0) for b in img])


def _capture(tmp_path, recorded=None, write_meta=True, shape=(H, W, 3)):
    """A capture folder: black-border TIFF path, metadata, and a calibration file."""
    cal = tmp_path / "camera_calibration.json"
    cal.write_text(json.dumps({"K": K.tolist(), "D": D.ravel().tolist(), "img_size": [W, H]}))
    if write_meta:
        info = {"nir_off": {"shape": list(shape)}}
        if recorded is not False:
            info["undistorted_camera_matrix"] = (_new_k() if recorded is None else recorded).tolist()
        (tmp_path / ub.METADATA_NAME).write_text(json.dumps({"image_info": info}))
    return str(tmp_path / "color_preserved_5_band.tiff"), str(cal)


@pytest.fixture(autouse=True)
def _fresh_cache():
    ub._cache.clear()
    yield
    ub._cache.clear()


def test_fill_matches_reflect_at_undistortion_time_and_keeps_image_area(tmp_path):
    tiff, cal = _capture(tmp_path)
    fill = ub.fill_for_capture(tiff, (W, H), calibration_path=cal)
    assert fill is not None
    black = _undistort(_photo())
    filled = fill.apply(black)
    border = ~fill.valid
    assert 0.03 < border.mean() < 0.5                               # the test has a real border
    assert (black[:, border] == 0).mean() > 0.8                     # edge pixels blend a little
    np.testing.assert_array_equal(filled[:, fill.clean], black[:, fill.clean])
    assert fill.clean.sum() > 0.95 * fill.valid.sum()                # only the edge row is touched
    reference = _undistort(_photo(), cv2.BORDER_REFLECT)
    err = np.abs(filled.astype(int) - reference.astype(int))[:, border]
    assert err.mean() < 1.0 and np.percentile(err, 99) < 4          # resampling error only
    edge = fill.valid & ~fill.clean
    assert np.abs(filled.astype(int) - reference.astype(int))[:, edge].mean() < 2.0  # no dark edge row
    assert filled[:, border].max(axis=0).min() > 0                  # nothing left black


def test_fill_scales_with_the_deployed_calibration(tmp_path):
    """Node geometry: a photo undistorted with config/camera_calibration.json,
    then resized 50% into the TIFF (here 1296x972 -> 648x486)."""
    cal_path = Path(ub.default_calibration_path())
    cal = json.loads(cal_path.read_text())
    PW, PH = 1296, 972
    k, d = ub._scaled_intrinsics(cal, PW, PH)
    new_k = cv2.getOptimalNewCameraMatrix(k, d, (PW, PH), 1, (PW, PH))[0]
    (tmp_path / ub.METADATA_NAME).write_text(json.dumps({"image_info": {
        "nir_off": {"shape": [PH, PW, 3]}, "undistorted_camera_matrix": new_k.tolist()}}))
    tiff = str(tmp_path / "color_preserved_5_band.tiff")
    fill = ub.fill_for_capture(tiff, (PW // 2, PH // 2), calibration_path=str(cal_path))
    assert fill is not None and fill.valid.shape == (PH // 2, PW // 2)
    y, x = np.mgrid[0:PH, 0:PW].astype(np.float32)
    photo = np.stack([30 + x * 200 / PW, 30 + y * 200 / PH, 30 + (x + 2 * y) * 200 / (PW + 2 * PH)]).astype(np.uint8)
    mx, my = cv2.initUndistortRectifyMap(k, d, None, new_k, (PW, PH), cv2.CV_32FC1)
    und = lambda mode: np.stack([cv2.resize(cv2.remap(b, mx, my, cv2.INTER_LINEAR, borderMode=mode), (PW // 2, PH // 2))
                                 for b in photo])
    filled = fill.apply(und(cv2.BORDER_CONSTANT))
    border = ~fill.valid
    assert 0.03 < border.mean() < 0.3
    err = np.abs(filled.astype(int) - und(cv2.BORDER_REFLECT).astype(int))[:, border]
    assert err.mean() < 1.5


@pytest.mark.parametrize("case", ["no_metadata", "no_matrix", "matrix_mismatch", "wrong_shape"])
def test_no_fill_when_capture_was_not_undistorted_or_calibration_disagrees(tmp_path, case):
    if case == "no_metadata":
        tiff, cal = _capture(tmp_path, write_meta=False)
    elif case == "no_matrix":
        tiff, cal = _capture(tmp_path, recorded=False)
    elif case == "matrix_mismatch":
        other = _new_k(); other[0, 0] += 3.0                       # calibration changed since capture
        tiff, cal = _capture(tmp_path, recorded=other)
    else:
        tiff, cal = _capture(tmp_path, shape=(H, W + 40, 3))        # aspect differs from calibration
    assert ub.fill_for_capture(tiff, (W, H), calibration_path=cal) is None


def test_no_fill_when_calibration_missing(tmp_path):
    tiff, _ = _capture(tmp_path)
    assert ub.fill_for_capture(tiff, (W, H), calibration_path=str(tmp_path / "missing.json")) is None


class _AllWater:
    """ORT stand-in: an RGB model that calls every pixel water."""
    def get_inputs(self):
        return [type("I", (), {"name": "x", "shape": [1, 3, H, W]})()]

    def get_modelmeta(self):
        return type("M", (), {"custom_metadata_map": {"bands": "red,green,blue"}})()

    def run(self, _outputs, feeds):
        self.seen = feeds["x"]
        logits = np.zeros((1, 2, H, W), np.float32)
        logits[:, 1] = 1.0
        return [logits]


def _write_tiff(path, bands):
    import rasterio
    with rasterio.open(path, "w", driver="GTiff", height=H, width=W, count=bands.shape[0], dtype="uint8") as dst:
        dst.write(bands)
        dst.update_tags(BAND_ORDER="red,green,blue")


def test_daemon_fills_input_and_reports_no_water_in_border(tmp_path, monkeypatch):
    tiff, cal = _capture(tmp_path)
    monkeypatch.setattr(ub, "default_calibration_path", lambda: cal)
    monkeypatch.setattr(daemon, "BORDER_FILL", True)
    _write_tiff(tiff, _undistort(_photo()))
    sess, out = _AllWater(), str(tmp_path / "mask.png")
    daemon.run_inference(sess, tiff, out)
    mask = cv2.imread(out, cv2.IMREAD_GRAYSCALE)
    valid = ub.fill_for_capture(tiff, (W, H), calibration_path=cal).valid
    assert (mask[valid] == 255).all() and (mask[~valid] == 0).all()
    raw = sess.seen[0]
    # The model never saw a black (all-band minimum) border region
    assert not np.isclose(raw[:, ~valid], raw.min(axis=(1, 2))[:, None]).all(axis=0).any()


def test_daemon_unchanged_when_fill_off(tmp_path, monkeypatch):
    tiff, cal = _capture(tmp_path)
    monkeypatch.setattr(ub, "default_calibration_path", lambda: cal)
    monkeypatch.setattr(daemon, "BORDER_FILL", False)
    _write_tiff(tiff, _undistort(_photo()))
    out = str(tmp_path / "mask.png")
    daemon.run_inference(_AllWater(), tiff, out)
    assert (cv2.imread(out, cv2.IMREAD_GRAYSCALE) == 255).all()     # border neither filled nor cleared


def test_daemon_unchanged_for_capture_without_metadata(tmp_path, monkeypatch):
    tiff, cal = _capture(tmp_path, write_meta=False)
    monkeypatch.setattr(ub, "default_calibration_path", lambda: cal)
    monkeypatch.setattr(daemon, "BORDER_FILL", True)
    _write_tiff(tiff, _photo())
    out = str(tmp_path / "mask.png")
    daemon.run_inference(_AllWater(), tiff, out)
    assert (cv2.imread(out, cv2.IMREAD_GRAYSCALE) == 255).all()


def test_fill_failure_never_breaks_inference(tmp_path, monkeypatch):
    tiff, cal = _capture(tmp_path)
    monkeypatch.setattr(daemon, "BORDER_FILL", True)

    def boom(*a, **k):
        raise RuntimeError("broken calibration")
    monkeypatch.setattr(ub, "fill_for_capture", boom)
    _write_tiff(tiff, _undistort(_photo()))
    out = str(tmp_path / "mask.png")
    daemon.run_inference(_AllWater(), tiff, out)
    assert (cv2.imread(out, cv2.IMREAD_GRAYSCALE) == 255).all()


def test_failure_inside_the_fill_segments_without_it(tmp_path, monkeypatch):
    """A fill that raises while being applied (e.g. a dtype cv2.remap rejects)
    must not fail the inference, and the mask must not be cleared either."""
    tiff, cal = _capture(tmp_path)
    monkeypatch.setattr(ub, "default_calibration_path", lambda: cal)
    monkeypatch.setattr(daemon, "BORDER_FILL", True)

    def boom(self, img, band_names=None):
        raise RuntimeError("remap rejected the dtype")
    monkeypatch.setattr(ub.BorderFill, "apply", boom)
    _write_tiff(tiff, _undistort(_photo()))
    out = str(tmp_path / "mask.png")
    daemon.run_inference(_AllWater(), tiff, out)
    assert (cv2.imread(out, cv2.IMREAD_GRAYSCALE) == 255).all()


def test_apply_leaves_the_thermal_band_alone():
    fill = ub.build_fill(K, D, _new_k(), (W, H), (W, H))
    black = _undistort(_photo())
    thermal = (np.arange(W, dtype=np.uint8)[None, :] * np.ones((H, 1), np.uint8))[None]
    img = np.concatenate([black, thermal])
    out = fill.apply(img, ["red", "green", "blue", "thermal"])
    np.testing.assert_array_equal(out[3], img[3])
    assert (out[:3, ~fill.valid] != img[:3, ~fill.valid]).any()
    with pytest.raises(ValueError):
        fill.apply(img, ["red", "green"])


class _FiveBand(_AllWater):
    def get_inputs(self):
        return [type("I", (), {"name": "x", "shape": [1, 5, H, W]})()]

    def get_modelmeta(self):
        return type("M", (), {"custom_metadata_map": {"bands": "red,green,blue,thermal,nir"}})()


def test_daemon_keeps_registered_thermal_in_the_border(tmp_path, monkeypatch):
    """Thermal is registered, not undistorted: it has real values in the border."""
    import rasterio
    tiff, cal = _capture(tmp_path)
    monkeypatch.setattr(ub, "default_calibration_path", lambda: cal)
    optical = _undistort(_photo())
    thermal = (40 + np.arange(W)[None, :] * 150 // W + np.zeros((H, 1), int)).astype(np.uint8)[None]
    bands = np.concatenate([optical, thermal, optical[:1]])
    with rasterio.open(tiff, "w", driver="GTiff", height=H, width=W, count=5, dtype="uint8") as dst:
        dst.write(bands)
        dst.update_tags(BAND_ORDER="red,green,blue,thermal,nir")
    seen = {}
    for flag in (False, True):
        monkeypatch.setattr(daemon, "BORDER_FILL", flag)
        sess = _FiveBand()
        daemon.run_inference(sess, tiff, str(tmp_path / f"m{flag}.png"))
        seen[flag] = sess.seen[0]
    valid = ub.fill_for_capture(tiff, (W, H), calibration_path=cal).valid
    np.testing.assert_array_equal(seen[True][3], seen[False][3])          # thermal untouched
    assert not np.allclose(seen[True][0][~valid], seen[False][0][~valid])  # optical filled
    assert not np.allclose(seen[True][4][~valid], seen[False][4][~valid])  # NIR filled


def test_main_applies_the_no_border_fill_flag(tmp_path, monkeypatch):
    for argv, expected in ((["--no-border-fill"], False), ([], True)):
        monkeypatch.setattr(sys, "argv", ["segformer_daemon.py", "--model", "m.onnx", "--rgb-model", "",
                                          "--socket", str(tmp_path / "s.sock")] + argv)
        monkeypatch.setattr(daemon, "BORDER_FILL", not expected)
        monkeypatch.setattr(daemon, "load_first_usable", lambda c: ("m.onnx", object()))
        monkeypatch.setattr(daemon, "model_metadata", lambda s: {})
        monkeypatch.setattr(daemon, "record_model", lambda *a, **k: None)
        monkeypatch.setattr(daemon, "serve", lambda *a, **k: None)
        daemon.main()
        assert daemon.BORDER_FILL is expected


def test_cli_flag_turns_fill_off(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["segformer_daemon.py", "--no-border-fill"])
    assert daemon.parse_args().no_border_fill is True
    monkeypatch.setattr(sys, "argv", ["segformer_daemon.py"])
    assert daemon.parse_args().no_border_fill is False
