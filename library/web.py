"""
The Library page and its JSON API (LAN-only, like the rest of MouseSearch).
"""

from __future__ import annotations

import logging
import time
from typing import Awaitable, Callable

from quart import Blueprint, Response, jsonify, render_template, request

from .service import LibraryService

log = logging.getLogger("library")


def create_web_blueprint(
    service: LibraryService,
    *,
    send_to_kindle: Callable[[dict], Awaitable[tuple[bool, str]]],
    kindle_enabled: Callable[[], bool],
) -> Blueprint:
    bp = Blueprint("library_web", __name__)
    store = service.store

    def serialize(book: dict, progress: dict) -> dict:
        return {
            "id": book["id"],
            "title": book["title"],
            "title_sort": book["title_sort"],
            "authors": book["authors"],
            "author_sort": book["author_sort"],
            "series": book["series"],
            "series_index": book["series_index"],
            "published": book["published"],
            "added_at": book["added_at"],
            "format": book["file_format"],
            "formats": list(dict.fromkeys(entry["format"] for entry in book["formats"])),
            "size": book["file_size"],
            "folder": book["rel_dir"],
            "sync": bool(book["sync_enabled"]),
            "kobo_ok": service.kobo_compatible(book),
            "progress": progress.get(book["id"]),
        }

    @bp.get("/library")
    async def library_page():
        return await render_template("library.html", KINDLE_ENABLED=kindle_enabled())

    @bp.get("/api/library/books")
    async def list_books():
        progress = store.progress_summary(service.default_owner)
        books = [serialize(book, progress) for book in store.books()]
        return jsonify({"books": books, "last_scan": store.get_meta("last_scan")})

    @bp.post("/api/library/rescan")
    async def rescan():
        try:
            stats = await service.scan(force=bool((await request.get_json(silent=True) or {}).get("force")))
        except FileNotFoundError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 500
        return jsonify({"ok": True, "stats": stats})

    @bp.get("/api/library/books/<int:book_id>/cover")
    async def cover(book_id):
        book = store.book(book_id)
        if not book:
            return Response("", 404)
        data, mime = service.cover_bytes(book)
        if not data:
            return Response("", 404)
        return Response(data, content_type=mime, headers={"Cache-Control": "max-age=86400"})

    @bp.post("/api/library/books/<int:book_id>/sync")
    async def set_sync(book_id):
        body = await request.get_json(silent=True) or {}
        enabled = bool(body.get("enabled"))
        if not store.set_sync(book_id, enabled):
            return jsonify({"ok": False, "message": "Book not found"}), 404
        log.info("[LIBRARY] Sync %s for book %s", "on" if enabled else "off", book_id)
        return jsonify({"ok": True, "sync": enabled})

    @bp.post("/api/library/books/<int:book_id>/kindle")
    async def kindle(book_id):
        book = store.book(book_id)
        if not book:
            return jsonify({"ok": False, "message": "Book not found"}), 404
        ok, message = await send_to_kindle(book)
        return jsonify({"ok": ok, "message": message}), (200 if ok else 400)

    @bp.delete("/api/library/books/<int:book_id>")
    async def delete(book_id):
        book = store.book(book_id)
        if not book:
            return jsonify({"ok": False, "message": "Book not found"}), 404
        try:
            removed = service.delete_book(book)
        except OSError as exc:
            log.error("[LIBRARY] Delete of %s failed: %s", book_id, exc)
            return jsonify({"ok": False, "message": f"Delete failed: {exc}"}), 500
        return jsonify({"ok": True, "removed": removed, "at": time.time()})

    return bp
