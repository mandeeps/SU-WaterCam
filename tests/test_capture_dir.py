"""tools/capture_dir.py: every capture gets a directory that did not exist before."""

import os

import pytest

from tools import capture_dir


def test_first_capture_uses_plain_name(tmp_path):
    d = capture_dir.make_fresh(str(tmp_path / "images"), "20261208-170000")
    assert d == str(tmp_path / "images" / "20261208-170000")
    assert os.path.isdir(d) and os.listdir(d) == []


def test_same_second_gets_new_empty_folder(tmp_path):
    parent = str(tmp_path)
    first = capture_dir.make_fresh(parent, "20261208-170000")
    open(os.path.join(first, "capture_time"), "w").write("1")
    second = capture_dir.make_fresh(parent, "20261208-170000")
    third = capture_dir.make_fresh(parent, "20261208-170000")
    assert second == first + "-2" and third == first + "-3"
    assert os.listdir(second) == []
    assert os.listdir(first) == ["capture_time"]


def test_gives_up_after_max_tries(tmp_path, monkeypatch):
    monkeypatch.setattr(capture_dir, "MAX_TRIES", 2)
    capture_dir.make_fresh(str(tmp_path), "x")
    capture_dir.make_fresh(str(tmp_path), "x")
    with pytest.raises(OSError):
        capture_dir.make_fresh(str(tmp_path), "x")


def test_get_time_uses_fresh_directory():
    """get_time (ticktalk_main.py) creates its folder through make_fresh, not makedirs-if-missing."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "ticktalk_main.py")).read()
    body = src.split("def get_time(", 1)[1].split("\n@", 1)[0]
    assert "make_fresh(path.join(repo_root, \"images\"), now.strftime('%Y%m%d-%H%M%S'))" in body
    assert "if not path.exists(directory)" not in body
