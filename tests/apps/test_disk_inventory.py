"""Synthetic tests for metadata inventory safeguards."""

import os
import sqlite3

import pytest
from typer.testing import CliRunner

from disk_atlas import inventory
from disk_atlas.cli import app
from disk_atlas.inventory import create_inventory

actual_separate_filesystems = inventory._separate_filesystems


def symlink_or_skip(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not available in this environment")


@pytest.fixture(autouse=True)
def simulate_separate_filesystems(monkeypatch):
    # All temporary test paths reside on one physical filesystem.
    monkeypatch.setattr(inventory, "_separate_filesystems", lambda root, parent: True)


def test_rejects_same_filesystem(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    monkeypatch.setattr(inventory, "_separate_filesystems", lambda root, parent: False)
    with pytest.raises(ValueError, match="separate filesystem"):
        create_inventory(root, tmp_path / "catalog.sqlite", "example")
    assert not (tmp_path / "catalog.sqlite").exists()


def test_filesystem_guard_detects_same_filesystem(tmp_path):
    assert not actual_separate_filesystems(tmp_path, tmp_path)


def test_inventory_records_nested_metadata_and_is_readable_offline(tmp_path):
    root = tmp_path / "source"
    (root / "nested").mkdir(parents=True)
    (root / "nested" / "photo.jpg").write_bytes(b"abc")
    output = tmp_path / "catalog.sqlite"
    assert create_inventory(root, output, "example") == (1, 0)
    with sqlite3.connect(output) as db:
        files = db.execute("SELECT path, size FROM files").fetchall()
        assert files == [(os.path.join("nested", "photo.jpg"), 3)]
        status = db.execute("SELECT value FROM metadata WHERE key='status'").fetchone()
        identity = db.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()
        assert status == ("complete",)
        assert identity == ("unverified user label",)


def test_never_overwrite_or_create_inventory_inside_source(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    existing = tmp_path / "existing.sqlite"
    existing.write_bytes(b"untouched")
    with pytest.raises(FileExistsError):
        create_inventory(root, existing, "example")
    assert existing.read_bytes() == b"untouched"
    with pytest.raises(ValueError):
        create_inventory(root, root / "inventory.sqlite", "example")
    assert not (root / "inventory.sqlite").exists()


def test_skipped_symlink_marks_inventory_incomplete(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    symlink_or_skip(root / "link", tmp_path)
    output = tmp_path / "catalog.sqlite"
    assert create_inventory(root, output, "example") == (0, 1)
    with sqlite3.connect(output) as db:
        status = db.execute("SELECT value FROM metadata WHERE key='status'").fetchone()
        reason = db.execute("SELECT reason FROM issues").fetchone()
        assert status == ("incomplete",)
        assert reason == ("symbolic link or reparse point skipped",)


def test_cli_returns_nonzero_for_incomplete_inventory(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    symlink_or_skip(root / "link", tmp_path)
    result = CliRunner().invoke(
        app, ["inventory", str(root), "--output", str(tmp_path / "i.db"), "--label", "sample"]
    )
    assert result.exit_code == 2
    assert "incomplete" in result.output


def test_directory_read_error_is_persisted_and_incomplete(tmp_path, monkeypatch):
    root = tmp_path / "source"
    (root / "denied").mkdir(parents=True)
    original = os.scandir

    def guarded(path):
        if os.fspath(path) == os.fspath(root / "denied"):
            raise PermissionError("synthetic denial")
        return original(path)

    monkeypatch.setattr(os, "scandir", guarded)
    output = tmp_path / "catalog.sqlite"
    assert create_inventory(root, output, "sample") == (0, 1)
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT path FROM issues").fetchall() == [("denied",)]
        status = db.execute("SELECT value FROM metadata WHERE key='status'").fetchone()
        assert status == ("incomplete",)
