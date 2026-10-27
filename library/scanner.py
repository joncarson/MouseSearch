"""
Index the library folder into the store, and the one-time BookLore import.

A "book" is a folder holding ebook files (``Author/Title/Title.epub`` plus maybe
an .azw3 of the same book). A folder holding several files of the same format
is treated as several books, grouped by filename.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from . import metadata as md
from .store import LibraryStore

log = logging.getLogger("library")


def _parse_time(value) -> float | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.fromisoformat(text) if fmt is None else datetime.strptime(text, fmt)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _groups_in(directory: Path, root: Path):
    """Yield (group_key, rel_dir, [files]) for the books in one folder."""
    files = md.find_ebook_files(directory)
    if not files:
        return
    rel_dir = directory.relative_to(root).as_posix()
    if rel_dir == ".":
        rel_dir = ""
    by_format: dict[str, list[Path]] = {}
    for path in files:
        by_format.setdefault(md.file_format(path), []).append(path)
    # Author/Title folders hold one book (extra files are other formats or
    # editions of it); loose files in an author folder or the root are each a book.
    if rel_dir.count("/") >= 1 or all(len(group) == 1 for group in by_format.values()):
        yield rel_dir, rel_dir, files
        return
    # Several books share this folder: one book per filename stem.
    by_stem: dict[str, list[Path]] = {}
    for path in files:
        stem = path.name[: -len(".kepub.epub")] if path.name.lower().endswith(".kepub.epub") else path.stem
        by_stem.setdefault(stem.casefold(), []).append(path)
    for stem, group in sorted(by_stem.items()):
        yield f"{rel_dir}//{stem}", rel_dir, group


def _merge_metadata(rel_dir: str, files: list[Path], primary: Path, booklore_meta: dict | None,
                    download_meta: dict | None = None) -> dict:
    meta: dict = {}
    meta.update(md.folder_guess(rel_dir, primary.name))
    folder_series_index = meta.get("series_index")
    if md.file_format(primary) in ("epub", "kepub"):
        meta.update({k: v for k, v in md.epub_metadata(primary).items() if v})
    if download_meta:
        # What MouseSearch knew when it grabbed the torrent (MAM title/author/series).
        meta.update({k: v for k, v in download_meta.items() if v})
    if booklore_meta:
        mapped = {
            "title": booklore_meta.get("title"),
            "authors": booklore_meta.get("authors"),
            "published": md._normalize_date(booklore_meta.get("published") or ""),
            "description": md._clean_description(booklore_meta.get("description") or ""),
            "publisher": booklore_meta.get("publisher"),
            "language": booklore_meta.get("language"),
            "isbn": booklore_meta.get("isbn"),
            "series": booklore_meta.get("series"),
            "series_index": booklore_meta.get("series_index") if booklore_meta.get("series") else None,
        }
        meta.update({k: v for k, v in mapped.items() if v})
    opf_path = primary.parent / "metadata.opf"
    if opf_path.is_file():
        try:
            opf = {k: v for k, v in md.parse_opf(opf_path.read_bytes()).items() if v}
        except OSError:
            opf = {}
        if booklore_meta and booklore_meta.get("published"):
            # BookLore looked up the original release date; Calibre's dc:date is
            # usually the date of this particular ebook edition.
            opf.pop("published", None)
        meta.update(opf)
    if folder_series_index is not None and meta.get("series"):
        # "Title (3)" folders are hand-curated; trust them over fetched metadata.
        meta["series_index"] = folder_series_index
    if not meta.get("series"):
        meta["series_index"] = None
    meta["authors"] = list(dict.fromkeys(md.normalize_author(a) for a in meta.get("authors") or [] if a))
    return meta


def _cover_for(directory: Path, root: Path) -> str:
    for name in md.COVER_NAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate.relative_to(root).as_posix()
    return ""


def scan_library(store: LibraryStore, root: Path, *, force: bool = False, download_metadata=None) -> dict:
    """
    Walk the library folder and bring the index up to date. Blocking.

    ``download_metadata`` maps a book folder (relative to the root) to what
    MouseSearch recorded when it downloaded it.
    """
    download_metadata = download_metadata or {}
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"Library folder {root} does not exist")
    started = time.time()
    booklore_paths: dict = store.get_meta("booklore_paths", {}) or {}
    booklore_meta: dict = store.get_meta("booklore_metadata", {}) or {}
    booklore_added: dict = store.get_meta("booklore_added", {}) or {}
    booklore_shelf = set(store.get_meta("booklore_kobo_shelf", []) or [])
    existing = {row["group_key"]: row for row in store.query("SELECT * FROM books")}
    used_ids = {row["id"] for row in existing.values()}
    seen: set[str] = set()
    stats = {"added": 0, "updated": 0, "removed": 0, "unchanged": 0}

    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "@", "#")))
        directory = Path(dirpath)
        for group_key, rel_dir, files in _groups_in(directory, root):
            seen.add(group_key)
            row = existing.get(group_key)
            primary = md.pick_primary(files)
            if row is not None:
                # Keep serving the file this book was indexed with while it exists.
                for candidate in files:
                    if candidate.relative_to(root).as_posix() == row["primary_file"]:
                        primary = candidate
                        break
            try:
                stat = primary.stat()
            except OSError:
                continue
            primary_rel = primary.relative_to(root).as_posix()
            unchanged = (
                row is not None and not force and row["missing_since"] is None
                and row["primary_file"] == primary_rel and row["file_size"] == stat.st_size
                and abs(row["file_mtime"] - stat.st_mtime) < 1
            )
            if unchanged:
                stats["unchanged"] += 1
                continue

            book_id = row["id"] if row else None
            if book_id is None:
                # Reuse BookLore's id. When a folder holds two copies BookLore saw as
                # separate books, prefer the one the Kobo has, and serve that file.
                candidates = [primary] + [f for f in files if f != primary]
                candidates.sort(key=lambda f: booklore_paths.get(f.relative_to(root).as_posix()) not in booklore_shelf)
                for candidate in candidates:
                    mapped = booklore_paths.get(candidate.relative_to(root).as_posix())
                    if mapped and mapped not in used_ids:
                        book_id = int(mapped)
                        if md.file_format(candidate) == md.file_format(primary):
                            primary = candidate
                        break
            try:
                stat = primary.stat()
            except OSError:
                continue
            primary_rel = primary.relative_to(root).as_posix()
            if book_id is None:
                book_id = store.next_book_id()
            used_ids.add(book_id)

            meta = _merge_metadata(rel_dir, files, primary, booklore_meta.get(str(book_id)),
                                   download_metadata.get(rel_dir))
            authors = meta.get("authors") or []
            ko_hash = md.koreader_partial_md5(primary)
            formats = [
                {"file": f.relative_to(root).as_posix(), "format": md.file_format(f), "size": f.stat().st_size}
                for f in sorted(files, key=lambda p: p.name.casefold())
            ]
            now = time.time()
            added_at = (
                row["added_at"] if row else
                booklore_added.get(str(book_id))
                or _parse_time(meta.get("calibre_added"))
                or stat.st_mtime
            )
            values = {
                "id": book_id,
                "group_key": group_key,
                "rel_dir": rel_dir,
                "primary_file": primary_rel,
                "formats": json.dumps(formats),
                "file_format": md.file_format(primary),
                "file_size": stat.st_size,
                "file_mtime": stat.st_mtime,
                "ko_hash": ko_hash,
                "title": meta.get("title") or primary.stem,
                "title_sort": md.sort_key_title(meta.get("title_sort") or meta.get("title") or primary.stem),
                "authors": json.dumps(authors),
                "author_sort": (md.author_sort_name(authors[0]) if authors else "").casefold(),
                "series": meta.get("series") or "",
                "series_index": meta.get("series_index"),
                "published": meta.get("published") or "",
                "description": meta.get("description") or "",
                "publisher": meta.get("publisher") or "",
                "language": meta.get("language") or "",
                "isbn": meta.get("isbn") or "",
                "cover_file": _cover_for(primary.parent, root) if len(list(_groups_in(primary.parent, root))) == 1 else "",
                "added_at": added_at,
                "updated_at": now,
                "sync_enabled": row["sync_enabled"] if row else (1 if book_id in booklore_shelf else 0),
            }
            columns = ", ".join(values)
            placeholders = ", ".join("?" for _ in values)
            updates = ", ".join(f"{k}=excluded.{k}" for k in values if k not in ("id", "added_at"))
            with store.transaction() as conn:
                conn.execute(
                    f"INSERT INTO books({columns}, missing_since) VALUES({placeholders}, NULL) "
                    f"ON CONFLICT(group_key) DO UPDATE SET {updates}, missing_since=NULL",
                    tuple(values.values()),
                )
                if ko_hash:
                    conn.execute("INSERT OR REPLACE INTO book_hashes(hash, book_id) VALUES(?,?)", (ko_hash, book_id))
            stats["updated" if row else "added"] += 1

    now = time.time()
    live = sum(1 for row in existing.values() if row["missing_since"] is None)
    if not seen and live:
        # An empty walk over a populated library is a mount problem, not a mass
        # delete; marking everything missing would make the Kobo drop every book.
        raise FileNotFoundError(f"Library folder {root} looks empty; refusing to mark {live} books missing")
    for group_key, row in existing.items():
        if group_key not in seen and row["missing_since"] is None:
            store.execute("UPDATE books SET missing_since=?, sync_enabled=0 WHERE id=?", (now, row["id"]))
            stats["removed"] += 1
    stats["seconds"] = round(time.time() - started, 1)
    store.set_meta("last_scan", {"at": now, **stats})
    return stats


def import_booklore(store: LibraryStore, export_path: Path, *, owner_by_user_id: dict[int, str]) -> dict:
    """
    One-time import of a BookLore export (see tools/booklore_export): book IDs by
    file path (so the Kobo keeps its entitlements), metadata, the Kobo shelf,
    Kobo token, KOReader + OPDS logins, and the Kobo's last-synced book set.
    """
    data = json.loads(Path(export_path).read_text())
    paths, added, metadata = {}, {}, {}
    max_id = 0
    for book in data.get("books") or []:
        rel = "/".join(part for part in (book.get("sub") or "", book.get("file") or "") if part)
        paths[rel] = book["id"]
        max_id = max(max_id, int(book["id"]))
        ts = _parse_time(book.get("added_on"))
        if ts:
            added[str(book["id"])] = ts
    for entry in data.get("metadata") or []:
        metadata[str(entry["id"])] = entry
    store.set_meta("booklore_paths", paths)
    store.set_meta("booklore_added", added)
    store.set_meta("booklore_metadata", metadata)
    store.set_meta("booklore_kobo_shelf", data.get("kobo_shelf") or [])
    store.set_meta("id_floor", max_id)

    owner = owner_by_user_id.get(1, "jonc")
    token = data.get("kobo_token")
    now = time.time()
    with store.transaction() as conn:
        if token:
            conn.execute("INSERT OR REPLACE INTO kobo_tokens(token, owner) VALUES(?,?)", (token, owner))
            for book_id in data.get("kobo_last_snapshot") or []:
                conn.execute(
                    "INSERT OR REPLACE INTO kobo_device_books(token, book_id, synced_version) VALUES(?,?,?)",
                    # Version 0: the first sync re-sends our metadata (new cover ids) for these.
                    (token, int(book_id), 0),
                )
        for user in data.get("koreader_users") or []:
            conn.execute("INSERT OR REPLACE INTO kosync_users(username, password_md5, owner) VALUES(?,?,?)",
                         (user["username"], user["password_md5"].lower(), owner))
        for user in data.get("opds_users") or []:
            conn.execute("INSERT OR REPLACE INTO opds_users(username, password_hash) VALUES(?,?)",
                         (user["username"], user["password_hash"]))
        for book in data.get("books") or []:
            if book.get("hash"):
                conn.execute("INSERT OR IGNORE INTO book_hashes(hash, book_id) VALUES(?,?)",
                             (book["hash"].lower(), int(book["id"])))
        for state in data.get("kobo_reading_states") or []:
            try:
                book_id = int(state["entitlement_id"])
            except (TypeError, ValueError):
                continue
            blob = {
                "EntitlementId": str(book_id),
                "Created": state.get("created"),
                "LastModified": state.get("last_modified"),
                "PriorityTimestamp": state.get("priority_timestamp"),
                "CurrentBookmark": state.get("current_bookmark") or {},
                "Statistics": state.get("statistics") or {},
                "StatusInfo": state.get("status_info") or {},
            }
            blob = {k: v for k, v in blob.items() if v not in (None, "null", "")}
            received = _parse_time(state.get("last_modified")) or now
            conn.execute(
                "INSERT OR REPLACE INTO kobo_state(owner, book_id, state, received_at, sent_at) VALUES(?,?,?,?,?)",
                (owner, book_id, json.dumps(blob), received, received),
            )
    store.set_meta("booklore_imported", {"at": now, "books": len(paths)})
    return {"books": len(paths), "kobo_shelf": len(data.get("kobo_shelf") or []),
            "kosync_users": len(data.get("koreader_users") or []), "opds_users": len(data.get("opds_users") or [])}
