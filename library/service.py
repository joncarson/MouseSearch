"""
The library service shared by the web UI, KOSync, OPDS and Kobo endpoints.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import Callable

from . import metadata as md
from .scanner import import_booklore, scan_library
from .store import LibraryStore

log = logging.getLogger("library")

KOBO_FORMATS = ("epub", "kepub")


class LibraryService:
    def __init__(self, *, data_path: Path, root: Path, default_owner: str = "jonc"):
        self.root = Path(root)
        self.data_path = Path(data_path)
        self.store = LibraryStore(self.data_path / "library.sqlite3")
        self.cover_cache = self.data_path / "library_covers"
        self.default_owner = default_owner
        self.download_metadata: Callable[[], dict] | None = None
        self._scan_lock = asyncio.Lock()

    # --- scanning ------------------------------------------------------------
    def maybe_import_booklore(self) -> dict | None:
        """Import /data/booklore-export.json once, then rename it out of the way."""
        export = self.data_path / "booklore-export.json"
        if not export.is_file() or self.store.get_meta("booklore_imported"):
            return None
        result = import_booklore(self.store, export, owner_by_user_id={1: self.default_owner})
        try:
            export.rename(export.with_suffix(".json.imported"))
        except OSError:
            pass
        log.info("[LIBRARY] Imported BookLore export: %s", result)
        return result

    async def scan(self, *, force: bool = False) -> dict:
        async with self._scan_lock:
            downloads = {}
            if self.download_metadata:
                try:
                    downloads = self.download_metadata() or {}
                except Exception as exc:
                    log.warning("[LIBRARY] Could not read download records: %s", exc)
            stats = await asyncio.to_thread(scan_library, self.store, self.root, force=force,
                                            download_metadata=downloads)
            if stats["added"] or stats["updated"] or stats["removed"]:
                log.info("[LIBRARY] Scan: %s", stats)
            return stats

    # --- books ---------------------------------------------------------------
    def path_of(self, rel: str) -> Path:
        path = (self.root / rel).resolve()
        if self.root.resolve() not in path.parents and path != self.root.resolve():
            raise ValueError("path escapes the library")
        return path

    def primary_path(self, book: dict) -> Path:
        return self.path_of(book["primary_file"])

    def file_for_format(self, book: dict, fmt: str | None) -> Path:
        if fmt:
            for entry in book["formats"]:
                if entry["format"] == fmt:
                    return self.path_of(entry["file"])
        return self.primary_path(book)

    def kobo_compatible(self, book: dict) -> bool:
        return book.get("file_format") in KOBO_FORMATS

    def cover_bytes(self, book: dict) -> tuple[bytes | None, str]:
        if book.get("cover_file"):
            try:
                path = self.path_of(book["cover_file"])
                return path.read_bytes(), ("image/png" if path.suffix.lower() == ".png" else "image/jpeg")
            except (OSError, ValueError):
                pass
        cached = self.cover_cache / f"{book['id']}-{int(book['file_mtime'])}.img"
        if cached.is_file():
            data = cached.read_bytes()
            return (data or None), _image_type(data)
        data = None
        if book.get("file_format") in KOBO_FORMATS:
            data = md.epub_cover(self.primary_path(book))
        try:
            self.cover_cache.mkdir(parents=True, exist_ok=True)
            for stale in self.cover_cache.glob(f"{book['id']}-*.img"):
                stale.unlink(missing_ok=True)
            cached.write_bytes(data or b"")
        except OSError:
            pass
        return data, _image_type(data)

    def delete_book(self, book: dict) -> list[str]:
        """Remove the book's files (and its folder when nothing else lives there)."""
        removed = []
        directory = self.path_of(book["rel_dir"]) if book["rel_dir"] else self.root
        others = [
            row for row in self.store.books()
            if row["id"] != book["id"] and row["rel_dir"] == book["rel_dir"]
        ]
        if book["rel_dir"] and not others and directory != self.root.resolve():
            shutil.rmtree(directory)
            removed.append(book["rel_dir"] + "/")
            parent = directory.parent
            # Drop an author folder that is now empty.
            if parent != self.root.resolve():
                try:
                    parent.rmdir()
                    removed.append(parent.relative_to(self.root.resolve()).as_posix() + "/")
                except OSError:
                    pass
        else:
            for entry in book["formats"]:
                path = self.path_of(entry["file"])
                path.unlink(missing_ok=True)
                removed.append(entry["file"])
        self.store.execute("UPDATE books SET missing_since=?, sync_enabled=0 WHERE id=?", (time.time(), book["id"]))
        log.info("[LIBRARY] Deleted book %s (%s): %s", book["id"], book["title"], removed)
        return removed


def _image_type(data: bytes | None) -> str:
    if data and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/jpeg"
