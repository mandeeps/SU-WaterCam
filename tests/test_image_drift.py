"""tools/image_drift.py: photos registered to a reference photo, read-only on the card."""
import datetime
import json
import os

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from tools import image_drift as idr

W, H = 1296, 972


def scene(seed=1):
    """A textured grayscale frame with plenty of corners for SIFT."""
    rng = np.random.default_rng(seed)
    img = (rng.random((H, W)) * 255).astype(np.uint8)
    img = cv2.GaussianBlur(img, (0, 0), 3)
    for _ in range(120):
        x, y = int(rng.integers(0, W - 60)), int(rng.integers(0, H - 60))
        cv2.rectangle(img, (x, y), (x + int(rng.integers(10, 60)), y + int(rng.integers(10, 60))),
                      int(rng.integers(0, 255)), -1)
    return img


def moved(img, dx=0.0, dy=0.0, rot=0.0):
    M = cv2.getRotationMatrix2D((W / 2, H / 2), rot, 1.0)
    M[0, 2] += dx
    M[1, 2] += dy
    return cv2.warpAffine(img, M, (W, H), borderMode=cv2.BORDER_REFLECT)


def capture(root, when, img):
    name = when.strftime("%Y%m%d-%H%M%S")
    d = root / name
    d.mkdir(parents=True)
    p = d / f"{name}-NIR-OFF.jpg"
    if img is None:
        p.write_bytes(b"not a jpeg")
    else:
        cv2.imwrite(str(p), img, [cv2.IMWRITE_JPEG_QUALITY, 95])
    (d / f"{name}-NIR-ON.jpg").write_bytes(b"x")
    return p


def run(tmp_path, args, capsys):
    rc = idr.main(args)
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines() if l.strip()]
    return rc, [l for l in lines if not l.get("summary")], [l for l in lines if l.get("summary")]


def test_known_shift_and_rotation_are_recovered(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12, 0, 0)
    capture(root, d0, base)
    capture(root, d0 + datetime.timedelta(days=1), moved(base, dx=7.0, dy=-12.0))
    capture(root, d0 + datetime.timedelta(days=2), moved(base, rot=1.0))
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "out"),
                                    "--band", "0.3,0.4"], capsys)
    assert rc == 0 and len(rows) == 2, rows
    a, b = rows
    assert abs(a["dx_px"] - 7.0) < 1.0 and abs(a["dy_px"] + 12.0) < 1.0, a
    assert abs(a["rotation_deg"]) < 0.1 and abs(a["dy_band_px"] + 12.0) < 1.0, a
    # cv2 angles are counterclockwise in the image; the fitted matrix gives -1 degree
    assert abs(abs(b["rotation_deg"]) - 1.0) < 0.1, b
    # a rotation about the centre moves the band at 35% of the height vertically by ~0
    # at mid-width, and the median across the width is ~0 too
    assert abs(b["dy_band_px"]) < 2.0, b
    assert summ[0]["measured"] == 2 and summ[0]["failed"] == 0


def test_shift_is_reported_in_full_size_pixels(tmp_path, capsys):
    """A working width half the photo's width still reports full-size pixels."""
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    capture(root, d0 + datetime.timedelta(days=1), moved(base, dx=20.0, dy=10.0))
    rc, rows, _ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"), "--width", "648"], capsys)
    assert rc == 0 and abs(rows[0]["dx_px"] - 20.0) < 1.5 and abs(rows[0]["dy_px"] - 10.0) < 1.5, rows


def test_one_photo_a_day_closest_to_the_hour():
    d = datetime.datetime
    photos = [(d(2026, 1, 1, 8), "a"), (d(2026, 1, 1, 11, 50), "b"), (d(2026, 1, 1, 15), "c"),
              (d(2026, 1, 2, 9), "d"), (d(2026, 1, 2, 16), "e")]
    assert [p for _, p in idr.pick(photos, hour=12)] == ["b", "d"]
    assert [p for _, p in idr.pick(photos, hour=16)] == ["c", "e"]
    assert [p for _, p in idr.pick(photos, hour=12, dates=["20260102"])] == ["d"]
    assert [p for _, p in idr.pick(photos, hour=12, every=True)] == ["a", "b", "c", "d", "e"]


def test_find_photos_skips_other_dirs_and_files(tmp_path):
    root = tmp_path / "images"
    root.mkdir()
    (root / "registration_transform.json").write_text("{}")
    (root / "notacapture").mkdir()
    (root / "20260103-120000-NIR-OFF.jpg").write_bytes(b"x")     # a loose photo, not a capture dir
    (root / "20260101-120000-fallback").mkdir()
    (root / "20260101-120000-fallback" / "20260101-120000-NIR-OFF.jpg").write_bytes(b"x")
    (root / "20260102-120000").mkdir()           # no photo in it
    found = idr.find_photos(str(root))
    assert [os.path.basename(p) for _, p in found] == ["20260101-120000-NIR-OFF.jpg"]


def test_refuses_output_inside_images(tmp_path, capsys):
    root = tmp_path / "images"
    capture(root, datetime.datetime(2026, 1, 1, 12), scene())
    rc = idr.main(["--images", str(root), "--out", str(root / "drift")])
    assert rc == 2
    assert not (root / "drift").exists()


def test_unreadable_photo_is_reported_not_fatal(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    capture(root, d0 + datetime.timedelta(days=1), None)
    capture(root, d0 + datetime.timedelta(days=2), moved(base, dx=3))
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o")], capsys)
    assert rc == 0 and rows[0]["error"] == "unreadable" and "dx_px" in rows[1]
    assert summ[0]["failed"] == 1


def test_time_limit_stops_cleanly(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    for i in range(3):
        capture(root, d0 + datetime.timedelta(days=i), moved(base, dx=i))
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"),
                                    "--max-seconds", "0"], capsys)
    assert rc == 0 and rows == [] and summ[0]["stopped_at_time_limit"] is True
    lines = (tmp_path / "o" / "drift.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["summary"] is True


def test_crop_is_small_grayscale_and_outside_images(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    capture(root, d0 + datetime.timedelta(days=1), moved(base, dy=4))
    out = tmp_path / "o"
    rc, rows, _ = run(tmp_path, ["--images", str(root), "--out", str(out), "--crop", "0,0.25,0.5,0.75"], capsys)
    c = cv2.imread(rows[0]["crop"], cv2.IMREAD_UNCHANGED)
    assert rc == 0 and c.ndim == 2 and c.shape == (H // 2 // 4, W // 2 // 4)
    assert os.path.dirname(rows[0]["crop"]) == str(out)
    assert not any("crop_" in p.name for p in root.rglob("*"))


def test_roi_keeps_features_in_the_box(tmp_path, capsys):
    """Only the left third is fixed; the rest, most of the frame, moves. Without the
    ROI the fit follows the moving majority; with it, the fixed part."""
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    other = moved(base, dx=-25, dy=15)
    mix = base.copy()
    mix[:, W // 3:] = other[:, W // 3:]
    capture(root, d0 + datetime.timedelta(days=1), mix)
    rc, rows, _ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"),
                                 "--roi", "0.03,0.05,0.30,0.95"], capsys)
    assert rc == 0 and abs(rows[0]["dx_px"]) < 1.0 and abs(rows[0]["dy_px"]) < 1.0, rows
    rc, rows, _ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o2")], capsys)
    assert rc == 0 and abs(rows[0]["dx_px"] + 25) < 1.0, rows     # without it: the majority


@pytest.mark.parametrize("bad", ["0.5,0.1,0.4,0.9", "0,0,1", "a,b,c,d", "0,0,1.2,1"])
def test_bad_box_is_rejected(bad):
    with pytest.raises(SystemExit):
        idr.main(["--roi", bad])


def test_size_mismatch_is_an_error(tmp_path, capsys):
    root = tmp_path / "images"
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, scene())
    small = cv2.resize(scene(), (W // 2, H // 2 + 7))
    capture(root, d0 + datetime.timedelta(days=1), small)
    rc, rows, _ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o")], capsys)
    assert rc == 0 and "differs" in rows[0]["error"]


def test_implausible_fit_is_an_error(tmp_path, capsys):
    """A fit that halves the scale is not a mount moving: flagged, numbers kept."""
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    M = cv2.getRotationMatrix2D((W / 2, H / 2), 0, 0.5)
    capture(root, d0 + datetime.timedelta(days=1), cv2.warpAffine(base, M, (W, H), borderMode=cv2.BORDER_REFLECT))
    capture(root, d0 + datetime.timedelta(days=2), moved(base, rot=25.0))
    capture(root, d0 + datetime.timedelta(days=3), moved(base, dx=5))
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o")], capsys)
    assert rc == 0
    assert "implausible" in rows[0].get("error", "") and abs(rows[0]["scale"] - 0.5) < 0.05, rows[0]
    assert "implausible" in rows[1].get("error", "") and abs(abs(rows[1]["rotation_deg"]) - 25) < 1, rows[1]
    assert "error" not in rows[2], rows[2]
    assert summ[0]["failed"] == 2


def test_from_skips_earlier_photos_and_the_reference_follows(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, scene(seed=7))                                    # bench photo
    ref = capture(root, d0 + datetime.timedelta(days=1), base)
    capture(root, d0 + datetime.timedelta(days=2), moved(base, dy=6))
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"),
                                    "--from", "20260102"], capsys)
    assert rc == 0 and summ[0]["reference"] == str(ref)
    assert len(rows) == 1 and abs(rows[0]["dy_px"] - 6) < 1.0, rows


def test_bad_from_is_rejected():
    with pytest.raises(SystemExit):
        idr.main(["--from", "2026-01-02"])
