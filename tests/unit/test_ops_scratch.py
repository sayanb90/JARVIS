"""Vision's finished test folders are cleared, and nothing else under the same folder (SCRUM-432)."""
from __future__ import annotations

import os

import pytest

from ops import scratch

NOW = 1_800_000_000.0
DAY = 86400


def put(root, rel, age_days):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * 5000)
    for q in (p, *p.parents):
        if q == root:
            break
        os.utime(q, (NOW - age_days * DAY,) * 2)
    return p


def run(root, **kw):
    return scratch.clean(root, now=NOW, user="vision", **kw)


def test_old_test_folders_go_and_recent_ones_stay(tmp_path):
    old, top = put(tmp_path, "s15-a/pytest-of-vision/pytest-0/test_x0/f", 4), put(tmp_path, "pytest-of-vision/pytest-1/f", 4)
    new = put(tmp_path, "t1/pytest-of-vision/pytest-0/f", 2)
    dry = run(tmp_path)
    assert dry["folders"] == 2 and dry["gb"] > 0 and old.exists() and top.exists()                   # a dry run removes nothing
    assert run(tmp_path, apply=True) == dry
    assert sorted(p.name for p in tmp_path.iterdir()) == ["t1"] and new.exists()                       # the emptied s15-a went too


def test_one_recent_file_deep_inside_keeps_the_whole_folder(tmp_path):
    old = put(tmp_path, "a/pytest-of-vision/pytest-0/f", 9)
    new = old.parent / "deep"
    new.write_text("x")
    os.utime(new, (NOW - DAY,) * 2)
    for q in (old.parent, old.parent.parent):
        os.utime(q, (NOW - 9 * DAY,) * 2)
    assert run(tmp_path, apply=True)["folders"] == 0 and old.exists()


@pytest.mark.parametrize("rel", [
    "claude-1001/x/pytest-of-vision/pytest-0/f",                      # a running Claude session keeps its files here
    "cc-socks/pytest-of-vision/f",
    "notes/report.md",
    "a/pytest-of-tradestone/pytest-0/f",
    "a/b/c/d/pytest-of-vision/f",                                     # deeper than the runs ever put it
])
def test_everything_else_stays(tmp_path, rel):
    p = put(tmp_path, rel, 30)
    assert run(tmp_path, apply=True)["folders"] == 0 and p.exists()


def test_a_folder_with_other_files_in_it_stays(tmp_path):
    gone, kept = put(tmp_path, "w3/pytest-of-vision/pytest-0/f", 9), put(tmp_path, "w3/result.txt", 9)
    assert run(tmp_path, apply=True)["folders"] == 1 and not gone.exists() and kept.exists()


def test_links_are_not_followed(tmp_path):
    outside = put(tmp_path, "outside/keep.txt", 30)
    root = tmp_path / "root"
    inside = put(root, "a/pytest-of-vision/pytest-0/f", 9)
    for link, at in ((inside.parent / "link", 9), (root / "pytest-of-vision", 9)):
        link.symlink_to(outside.parent)
        os.utime(link, (NOW - at * DAY,) * 2, follow_symlinks=False)
    os.utime(inside.parent, (NOW - 9 * DAY,) * 2)
    assert run(root, apply=True)["folders"] == 1 and outside.exists() and (root / "pytest-of-vision").is_symlink()


def test_a_folder_that_cannot_be_removed_is_reported(tmp_path, monkeypatch):
    put(tmp_path, "a/pytest-of-vision/pytest-0/f", 9)
    monkeypatch.setattr(scratch.shutil, "rmtree", lambda p: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
    r = run(tmp_path, apply=True)
    assert r["folders"] == 0 and "Permission denied" in scratch.to_text(r, True)
    assert run(tmp_path / "missing", apply=True) == {"folders": 0, "gb": 0.0, "errors": []}


def test_command_line_says_what_would_go(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(scratch, "clean", lambda apply: {"folders": 3, "gb": 1.25, "errors": []})
    assert scratch.main([]) == 0 and "3 would be removed (1.2 GB)" in capsys.readouterr().out
    assert scratch.main(["--apply"]) == 0 and "3 removed" in capsys.readouterr().out
