"""Read-only file metadata inventories.  They do not prove backup coverage."""

from __future__ import annotations

import os
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path


def _separate_filesystems(root: Path, output_parent: Path) -> bool:
    """Refuse to write inventory files onto the scanned filesystem."""
    return root.stat().st_dev != output_parent.stat().st_dev


def create_inventory(root: Path, output: Path, label: str) -> tuple[int, int]:
    """Write one new inventory outside root; never write to the scanned tree.

    Skips, errors, mount boundaries, and detected root replacement mark the
    result incomplete. File sizes are logical bytes, not allocated space.
    """
    root = root.resolve(strict=True)
    if not root.is_dir() or not label.strip():
        raise ValueError("A directory and non-empty drive label are required")
    output = output.absolute()
    parent = output.parent.resolve(strict=True)
    if parent == root or parent.is_relative_to(root):
        raise ValueError("Inventory must be stored outside the scanned tree")
    if not _separate_filesystems(root, parent):
        raise ValueError("Inventory destination must be on a separate filesystem")
    output = parent / output.name
    root_stat = root.stat()
    fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    count = errors = 0
    with sqlite3.connect(output) as db:
        db.executescript("""
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE files (path TEXT PRIMARY KEY, size INTEGER NOT NULL,
                                modified_ns INTEGER NOT NULL);
            CREATE TABLE issues (path TEXT NOT NULL, reason TEXT NOT NULL);
        """)
        meta = {
            "schema": "1", "label": label, "root": str(root),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "incomplete", "identity": "unverified user label",
        }
        db.executemany("INSERT INTO metadata VALUES (?, ?)", meta.items())
        db.commit()

        def issue(path: Path, reason: str) -> None:
            nonlocal errors
            errors += 1
            db.execute("INSERT INTO issues VALUES (?, ?)", (str(path.relative_to(root)), reason))

        def walk(directory: Path) -> None:
            nonlocal count
            try:
                with os.scandir(directory) as iterator:
                    children = list(iterator)
            except OSError as exc:
                issue(directory, f"directory: {exc}")
                return
            for entry in children:
                path = Path(entry.path)
                try:
                    info = entry.stat(follow_symlinks=False)
                    is_reparse = bool(
                        getattr(info, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    )
                    if stat.S_ISLNK(info.st_mode) or is_reparse:
                        issue(path, "symbolic link or reparse point skipped")
                    elif info.st_dev != root_stat.st_dev:
                        issue(path, "filesystem boundary skipped")
                    elif stat.S_ISDIR(info.st_mode):
                        walk(path)
                    elif stat.S_ISREG(info.st_mode):
                        db.execute("INSERT INTO files VALUES (?, ?, ?)",
                                   (str(path.relative_to(root)), info.st_size, info.st_mtime_ns))
                        count += 1
                    else:
                        issue(path, "non-regular entry skipped")
                except OSError as exc:
                    issue(path, f"entry: {exc}")

        walk(root)
        try:
            after = root.stat()
            if (root_stat.st_dev, root_stat.st_ino) != (after.st_dev, after.st_ino):
                issue(root, "scan root changed")
        except OSError as exc:
            issue(root, f"scan root unavailable: {exc}")
        db.execute("UPDATE metadata SET value = ? WHERE key = 'status'",
                   ("complete" if not errors else "incomplete",))
        db.execute("INSERT INTO metadata VALUES ('finished_at', ?)",
                   (datetime.now(timezone.utc).isoformat(),))
        db.commit()
    return count, errors
