"""tools/image_drift.py: photos registered to a reference photo, read-only on the card."""
import datetime
import json
import os
import signal
import sys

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
                                 "--roi", "0.03,0.05,0.30,0.95", "--width", "1296"], capsys)
    assert rc == 0 and abs(rows[0]["dx_px"]) < 1.0 and abs(rows[0]["dy_px"]) < 1.0, rows
    # (at 1296 px RANSAC follows the moving two thirds; at 648 it may not, which is the point of --roi)
    rc, rows, _ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o2"), "--width", "1296"], capsys)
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


# --- fixes from the first review -------------------------------------------------

def test_pure_rotation_gives_no_centre_shift(tmp_path, capsys):
    """dx/dy are the frame centre's shift: a rotation about the centre moves it ~0."""
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    capture(root, d0 + datetime.timedelta(days=1), moved(base, rot=1.0))
    rc, rows, _ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o")], capsys)
    assert rc == 0 and abs(rows[0]["dx_px"]) < 1.0 and abs(rows[0]["dy_px"]) < 1.0, rows


def test_rotation_sign_is_clockwise_on_screen(tmp_path, capsys):
    """cv2's positive angle turns the image counterclockwise on screen: reported negative."""
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    capture(root, d0 + datetime.timedelta(days=1), moved(base, rot=2.0))
    rc, rows, _ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o")], capsys)
    assert rc == 0 and abs(rows[0]["rotation_deg"] + 2.0) < 0.1, rows


def test_default_reference_is_closest_to_the_hour_not_the_earliest(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1)
    capture(root, d0.replace(hour=1), np.zeros((H, W), np.uint8))       # night: black
    noon = capture(root, d0.replace(hour=12), base)
    capture(root, d0 + datetime.timedelta(days=1, hours=12), moved(base, dx=4))
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o")], capsys)
    assert rc == 0 and summ[0]["reference"] == str(noon)
    assert len(rows) == 1 and abs(rows[0]["dx_px"] - 4) < 1.0, rows


def test_dark_reference_stops_early_and_writes_nothing(tmp_path, capsys):
    root = tmp_path / "images"
    d0 = datetime.datetime(2026, 1, 1, 12)
    dark = capture(root, d0, np.zeros((H, W), np.uint8))
    capture(root, d0 + datetime.timedelta(days=1), scene())
    out = tmp_path / "o"
    rc = idr.main(["--images", str(root), "--out", str(out), "--reference", str(dark)])
    assert rc == 1 and "features" in capsys.readouterr().err
    assert not out.exists()


def test_bad_crop_does_not_end_the_run(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    capture(root, d0 + datetime.timedelta(days=1), moved(base, dx=2))
    capture(root, d0 + datetime.timedelta(days=2), moved(base, dx=3))
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"),
                                    "--crop", "0,0.5,1,0.5005"], capsys)
    assert rc == 0 and len(rows) == 2 and summ and summ[0]["measured"] == 2
    assert all("too small" in r["crop_error"] and "dx_px" in r for r in rows), rows


def test_default_images_falls_back_outside_a_checkout(tmp_path):
    home = tmp_path / "home_images"
    assert idr.default_images(str(tmp_path / "nope"), str(home)) == str(home)
    (tmp_path / "co").mkdir()
    assert idr.default_images(str(tmp_path / "co"), str(home)) == str(tmp_path / "co")


def test_default_out_is_on_the_card_not_tmp(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    capture(root, d0 + datetime.timedelta(days=1), moved(base, dx=1))
    rc, rows, summ = run(tmp_path, ["--images", str(root)], capsys)
    assert rc == 0 and summ[0]["out"].startswith(str(tmp_path / "home" / "image_drift"))
    assert summ[0]["out"].endswith(f"-{os.getpid()}")       # two runs in one second don't share it


def test_time_limit_skips_a_photo_that_would_overrun(tmp_path, capsys, monkeypatch):
    """Each photo 'takes' 10 s; with 15 s, the second would end at 20 s: not started."""
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    for i in range(4):
        capture(root, d0 + datetime.timedelta(days=i), base)
    clock = {"t": 0.0}
    monkeypatch.setattr(idr.time, "monotonic", lambda: clock["t"])

    def fake_measure(self, path, band_rows=None):
        clock["t"] += 10.0
        return {"photo": path, "dx_px": 0.0}
    monkeypatch.setattr(idr.Registrar, "measure", fake_measure)
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"),
                                    "--max-seconds", "15"], capsys)
    assert rc == 0 and len(rows) == 1 and summ[0]["stopped_at_time_limit"] is True


def test_sift_is_capped(monkeypatch, tmp_path):
    seen = {}
    real = cv2.SIFT_create

    def create(*a, **k):
        seen.update(k)
        return real(*a, **k)
    monkeypatch.setattr(cv2, "SIFT_create", create)
    p = tmp_path / "r.jpg"
    cv2.imwrite(str(p), scene())
    reg = idr.Registrar(cv2, np, str(p), 1296)
    assert seen.get("nfeatures") == idr.MAX_FEATURES and len(reg.ref_kp) <= idr.MAX_FEATURES


def test_bad_dates_are_rejected():
    with pytest.raises(SystemExit):
        idr.main(["--dates", "2026-01-02"])


def test_photos_on_card_counts_before_from(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, scene(seed=5))
    capture(root, d0 + datetime.timedelta(days=1), base)
    capture(root, d0 + datetime.timedelta(days=2), moved(base, dx=1))
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"),
                                    "--from", "20260102"], capsys)
    assert summ[0]["photos_on_card"] == 3 and summ[0]["photos_from"] == 2


def test_crop_names_of_a_capture_and_its_fallback_twin_differ(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    p = capture(root, d0 + datetime.timedelta(days=1), moved(base, dx=1))
    twin = root / (p.parent.name + "-fallback")
    twin.mkdir()
    cv2.imwrite(str(twin / p.name), moved(base, dx=2))
    rc, rows, _ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"),
                                 "--every", "--crop", "0,0,0.5,0.5"], capsys)
    crops = [r["crop"] for r in rows]
    assert rc == 0 and len(crops) == 2 and len(set(crops)) == 2 and all(os.path.exists(c) for c in crops)


# --- fixes from the second review ------------------------------------------------

class BrokenStdout:
    def write(self, _):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        raise BrokenPipeError(32, "Broken pipe")


def test_broken_stdout_keeps_every_row_and_one_summary(tmp_path, monkeypatch):
    """A dropped SSH channel breaks stdout: the file must still get everything."""
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    for i in range(1, 4):
        capture(root, d0 + datetime.timedelta(days=i), moved(base, dx=i))
    out = tmp_path / "o"
    monkeypatch.setattr(sys, "stdout", BrokenStdout())
    rc = idr.main(["--images", str(root), "--out", str(out)])
    monkeypatch.undo()
    lines = [json.loads(l) for l in (out / "drift.jsonl").read_text().splitlines()]
    assert rc == 0 and len([l for l in lines if not l.get("summary")]) == 3
    assert [l.get("summary") for l in lines].count(True) == 1 and lines[-1]["summary"] is True


def test_small_roi_names_the_roi_in_the_error(tmp_path, capsys):
    root = tmp_path / "images"
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, scene())
    capture(root, d0 + datetime.timedelta(days=1), scene())
    rc = idr.main(["--images", str(root), "--out", str(tmp_path / "o"), "--roi", "0,0,0.02,0.02"])
    err = capsys.readouterr().err
    assert rc == 1 and "--roi" in err and "dark or blank" not in err, err


def test_sigterm_still_writes_the_summary_and_restores_handlers(tmp_path, capsys, monkeypatch):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    for i in range(1, 3):
        capture(root, d0 + datetime.timedelta(days=i), moved(base, dx=i))
    # a sentinel, so a missing handler fails the test instead of killing pytest
    # (in the container pytest is PID 1, which drops such a signal silently)
    class Sentinel(Exception):
        pass

    def sentinel(signum, frame):
        raise Sentinel()
    before = signal.signal(signal.SIGTERM, sentinel)

    def killed(self, path, band_rows=None):
        os.kill(os.getpid(), signal.SIGTERM)
        return {"photo": path}
    monkeypatch.setattr(idr.Registrar, "measure", killed)
    out = tmp_path / "o"
    try:
        with pytest.raises(SystemExit) as e:
            idr.main(["--images", str(root), "--out", str(out)])
        assert e.value.code == 128 + signal.SIGTERM
        last = json.loads((out / "drift.jsonl").read_text().splitlines()[-1])
        assert last["summary"] is True
        assert signal.getsignal(signal.SIGTERM) is sentinel
    finally:
        signal.signal(signal.SIGTERM, before)


def test_first_photo_is_checked_against_the_limit(tmp_path, capsys, monkeypatch):
    """The reference took 10 s to load; with 15 s a first photo would end near 20 s."""
    root = tmp_path / "images"
    d0 = datetime.datetime(2026, 1, 1, 12)
    for i in range(3):
        capture(root, d0 + datetime.timedelta(days=i), scene())
    clock = {"t": 0.0}
    monkeypatch.setattr(idr.time, "monotonic", lambda: clock["t"])

    class Slow:
        def __init__(self, *a, **k):
            clock["t"] += 10.0

        def measure(self, path, band_rows=None):
            clock["t"] += 10.0
            return {"photo": path, "dx_px": 0.0}
    monkeypatch.setattr(idr, "Registrar", Slow)
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"),
                                    "--max-seconds", "15"], capsys)
    assert rc == 0 and rows == [] and summ[0]["stopped_at_time_limit"] is True


def test_reference_crop_is_saved_for_comparison(tmp_path, capsys):
    root = tmp_path / "images"
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    capture(root, d0 + datetime.timedelta(days=1), moved(base, dx=1))
    rc, rows, summ = run(tmp_path, ["--images", str(root), "--out", str(tmp_path / "o"),
                                    "--crop", "0,0,0.5,0.5"], capsys)
    rc_ = summ[0]["reference_crop"]
    assert rc == 0 and os.path.basename(rc_).startswith("crop_reference_") and os.path.exists(rc_)
    assert rc_ != rows[0]["crop"]


# --- fixes from the third and fourth reviews -------------------------------------

class SignalSentinel(Exception):
    pass


@pytest.fixture
def sentinels():
    """Raising handlers for SIGTERM and SIGHUP, so a missing handler in the tool
    fails the test instead of killing pytest; the old ones come back after."""
    def raise_(signum, frame):
        raise SignalSentinel(signum)
    saved = {s: signal.signal(s, raise_) for s in (signal.SIGTERM, signal.SIGHUP)}
    yield raise_
    for s, h in saved.items():
        signal.signal(s, h)

def _three(root):
    base = scene()
    d0 = datetime.datetime(2026, 1, 1, 12)
    capture(root, d0, base)
    for i in range(1, 4):
        capture(root, d0 + datetime.timedelta(days=i), moved(base, dx=i))


def _summaries(out):
    lines = [json.loads(l) for l in (out / "drift.jsonl").read_text().splitlines()]
    return lines, [l.get("summary") for l in lines].count(True)


def test_two_signals_at_once_still_give_one_summary(tmp_path, monkeypatch, sentinels):
    root = tmp_path / "images"
    _three(root)
    sigs = {signal.SIGTERM, signal.SIGHUP}

    def both(self, path, band_rows=None):
        signal.pthread_sigmask(signal.SIG_BLOCK, sigs)
        os.kill(os.getpid(), signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGHUP)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, sigs)
        return {"photo": path}
    monkeypatch.setattr(idr.Registrar, "measure", both)
    out = tmp_path / "o"
    with pytest.raises(SystemExit):
        idr.main(["--images", str(root), "--out", str(out)])
    lines, n = _summaries(out)
    assert n == 1 and lines[-1]["summary"] is True
    assert signal.getsignal(signal.SIGTERM) is sentinels


def test_signal_during_the_summary_is_ignored(tmp_path, monkeypatch, sentinels):
    root = tmp_path / "images"
    _three(root)
    real = idr.json.dumps

    def dumps(obj, *a, **k):
        if isinstance(obj, dict) and obj.get("summary"):
            os.kill(os.getpid(), signal.SIGTERM)
        return real(obj, *a, **k)
    monkeypatch.setattr(idr.json, "dumps", dumps)
    out = tmp_path / "o"
    rc = idr.main(["--images", str(root), "--out", str(out)])
    lines, n = _summaries(out)
    assert rc == 0 and n == 1 and len(lines) == 4


def test_nohup_keeps_sighup_ignored(tmp_path, monkeypatch):
    root = tmp_path / "images"
    _three(root)
    saved = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    real = idr.Registrar.measure

    def hup(self, path, band_rows=None):
        os.kill(os.getpid(), signal.SIGHUP)
        return real(self, path, band_rows)
    monkeypatch.setattr(idr.Registrar, "measure", hup)
    out = tmp_path / "o"
    try:
        rc = idr.main(["--images", str(root), "--out", str(out)])
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, saved)
    lines, n = _summaries(out)
    assert rc == 0 and lines[-1]["measured"] == 3


def test_closed_stdout_pipe_exits_zero(tmp_path):
    """End to end: the reader of stdout has gone (a dropped SSH channel)."""
    import subprocess
    root = tmp_path / "images"
    _three(root)
    r, w = os.pipe()
    os.close(r)
    out = tmp_path / "o"
    try:
        p = subprocess.run([sys.executable, idr.__file__, "--images", str(root), "--out", str(out)],
                           stdout=w, stderr=subprocess.PIPE, timeout=300)
    finally:
        os.close(w)
    lines, n = _summaries(out)
    assert p.returncode == 0 and not p.stderr, p.stderr.decode()[-500:]
    assert n == 1 and lines[-1]["measured"] == 3


def test_signal_right_after_install_still_gives_a_summary(sentinels, tmp_path, monkeypatch):
    """A SIGTERM delivered the moment the handlers are in place, before any photo."""
    root = tmp_path / "images"
    _three(root)
    real = signal.signal

    def install(sig, handler):
        old = real(sig, handler)
        if sig == signal.SIGHUP and callable(handler) and handler is not sentinels:
            os.kill(os.getpid(), signal.SIGTERM)
        return old
    monkeypatch.setattr(idr.signal, "signal", install)
    out = tmp_path / "o"
    try:
        with pytest.raises(SystemExit):
            idr.main(["--images", str(root), "--out", str(out)])
    finally:
        monkeypatch.undo()
    lines, n = _summaries(out)
    assert n == 1 and lines[-1]["measured"] == 0
    # every handler the tool installed is restored
    assert signal.getsignal(signal.SIGTERM) is sentinels and signal.getsignal(signal.SIGHUP) is sentinels


def test_summary_survives_a_signal_even_before_signals_are_ignored(sentinels, tmp_path, monkeypatch):
    """Models a signal landing at the very start of the finally: with SIG_IGN made
    ineffective, only the summarizing flag keeps the handler from raising."""
    root = tmp_path / "images"
    _three(root)
    real = signal.signal

    def no_ignore(sig, handler):
        if handler == signal.SIG_IGN:
            return signal.getsignal(sig)
        return real(sig, handler)
    monkeypatch.setattr(idr.signal, "signal", no_ignore)
    real_dumps = idr.json.dumps

    def dumps(obj, *a, **k):
        if isinstance(obj, dict) and obj.get("summary"):
            os.kill(os.getpid(), signal.SIGTERM)
        return real_dumps(obj, *a, **k)
    monkeypatch.setattr(idr.json, "dumps", dumps)
    out = tmp_path / "o"
    try:
        rc = idr.main(["--images", str(root), "--out", str(out)])
    finally:
        monkeypatch.undo()
    lines, n = _summaries(out)
    assert rc == 0 and n == 1 and lines[-1]["measured"] == 3


def test_full_card_and_broken_stderr_still_exit_zero(tmp_path):
    """drift.jsonl can't be written and stdout and stderr are both unwritable."""
    import subprocess
    if not os.path.exists("/dev/full"):
        pytest.skip("no /dev/full")
    root = tmp_path / "images"
    _three(root)
    out = tmp_path / "o"
    (out / "drift.jsonl").mkdir(parents=True)      # open(..., "a") fails: like a full card
    with open("/dev/full", "w") as full:
        p = subprocess.run([sys.executable, idr.__file__, "--images", str(root), "--out", str(out)],
                           stdout=full, stderr=full, timeout=300)
    assert p.returncode == 0


def test_main_in_a_thread_returns_normally(tmp_path):
    """Signals can't be handled outside the main thread: the run still works."""
    import threading
    root = tmp_path / "images"
    _three(root)
    out = tmp_path / "o"
    result = {}

    def target():
        try:
            result["rc"] = idr.main(["--images", str(root), "--out", str(out)])
        except BaseException as e:      # noqa: B902 (the point is to see it)
            result["exc"] = e
    th = threading.Thread(target=target)
    th.start()
    th.join(300)
    assert "exc" not in result and result.get("rc") == 0, result
    lines, n = _summaries(out)
    assert n == 1 and lines[-1]["measured"] == 3


def test_handler_set_from_c_is_left_alone(tmp_path, monkeypatch, sentinels):
    """getsignal() is None for a handler set outside Python: not replaced, not restored."""
    root = tmp_path / "images"
    _three(root)
    real_get = signal.getsignal
    monkeypatch.setattr(idr.signal, "getsignal",
                        lambda s: None if s == signal.SIGHUP else real_get(s))
    try:
        rc = idr.main(["--images", str(root), "--out", str(tmp_path / "o")])
    finally:
        monkeypatch.undo()
    assert rc == 0 and real_get(signal.SIGHUP) is sentinels
