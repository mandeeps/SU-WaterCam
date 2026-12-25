"""Both five-band TIFFs are written with lossless Deflate and predictor 2 (issue #439)."""
import struct

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")
pytest.importorskip("SimpleITK")
pytest.importorskip("pandas")
rasterio = pytest.importorskip("rasterio")

from tools import coreg_multiple as cm  # noqa: E402

COMPRESSION_TAG, PREDICTOR_TAG = 259, 317
ADOBE_DEFLATE, HORIZONTAL_DIFFERENCING = 8, 2


def first_ifd_tags(path):
    """Compression and Predictor from the first IFD, read from the file itself.

    Read directly so the test does not depend on what a given GDAL version
    reports in its metadata.
    """
    with open(path, "rb") as f:
        data = f.read()
    endian = {b"II": "<", b"MM": ">"}[data[:2]]
    magic = struct.unpack(endian + "H", data[2:4])[0]
    assert magic == 42, "expected a classic TIFF"
    ifd = struct.unpack(endian + "I", data[4:8])[0]
    count = struct.unpack(endian + "H", data[ifd:ifd + 2])[0]
    tags = {}
    for i in range(count):
        entry = data[ifd + 2 + 12 * i: ifd + 14 + 12 * i]
        tag, typ, n = struct.unpack(endian + "HHI", entry[:8])
        if typ == 3 and n == 1:                        # one SHORT, stored inline
            tags[tag] = struct.unpack(endian + "H", entry[8:10])[0]
    return tags.get(COMPRESSION_TAG), tags.get(PREDICTOR_TAG)


def _bands(h, w, seed=0):
    rng = np.random.default_rng(seed)
    # A smooth gradient plus noise: realistic enough that the predictor matters.
    base = np.add.outer(np.arange(h), np.arange(w)).astype(np.int32)
    return [np.clip(base + rng.integers(0, 8, (h, w)) + 20 * k, 0, 255).astype(np.uint8)
            for k in range(5)]


def test_final_5_band_is_deflate_with_predictor_and_lossless(tmp_path):
    data = np.stack(_bands(48, 64))
    path = tmp_path / cm.config.LEGACY_TIFF
    cm.save_multiband_tiff(data, str(path))

    assert first_ifd_tags(path) == (ADOBE_DEFLATE, HORIZONTAL_DIFFERENCING)
    with rasterio.open(path) as src:
        assert np.array_equal(src.read(), data)
        assert src.tags()["BAND_ORDER"] == ",".join(cm.config.LEGACY_BAND_ORDER)


def test_color_preserved_is_deflate_with_predictor_and_lossless(tmp_path):
    b, g, r, thermal, nir = _bands(48, 64, seed=1)
    bgr = np.dstack([b, g, r])                          # as cv2.imread returns it
    path = tmp_path / cm.config.MODEL_INPUT_TIFF
    cm.save_color_preserved_tiff(bgr, thermal, nir, str(path))

    assert first_ifd_tags(path) == (ADOBE_DEFLATE, HORIZONTAL_DIFFERENCING)
    with rasterio.open(path) as src:
        assert np.array_equal(src.read(), np.stack([r, g, b, thermal, nir]))
        assert src.tags()["BAND_ORDER"] == ",".join(cm.config.BAND_ORDER)
