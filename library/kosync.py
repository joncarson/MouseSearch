"""
KOSync server (KOReader "Progress sync"), at the path BookLore used:
``/api/koreader``. Same wire protocol as koreader-sync-server.

Progress is merged across readers: when the Kobo (or another KOReader device
with a different copy of the file) has read further more recently, GET returns
that position translated into an xpointer.
"""

from __future__ import annotations

import hmac
import logging
import time

from quart import Blueprint, jsonify, request

from . import progress as conv
from .service import LibraryService

log = logging.getLogger("library")


def create_kosync_blueprint(service: LibraryService) -> Blueprint:
    bp = Blueprint("kosync", __name__, url_prefix="/api/koreader")
    store = service.store

    def authenticated_owner() -> str | None:
        username = (request.headers.get("x-auth-user") or "").strip()
        key = (request.headers.get("x-auth-key") or "").strip().lower()
        if not username or not key:
            return None
        row = store.query_one("SELECT * FROM kosync_users WHERE username=?", (username,))
        if row and hmac.compare_digest(row["password_md5"].lower(), key):
            return row["owner"]
        log.warning("[KOSYNC] Rejected login for %r", username)
        return None

    def unauthorized():
        return jsonify({"message": "Unauthorized"}), 401

    @bp.get("/healthcheck")
    async def healthcheck():
        return jsonify({"state": "OK"})

    @bp.post("/users/create")
    async def create_user():
        return jsonify({"message": "Registration is disabled; ask the library admin for a login."}), 402

    @bp.get("/users/auth")
    async def auth():
        if not authenticated_owner():
            return unauthorized()
        return jsonify({"authorized": "OK"})

    @bp.put("/syncs/progress")
    async def put_progress():
        owner = authenticated_owner()
        if not owner:
            return unauthorized()
        body = await request.get_json(force=True, silent=True) or {}
        document = str(body.get("document") or "").strip().lower()
        if not document:
            return jsonify({"message": "Field 'document' not provided."}), 403
        try:
            percentage = float(body.get("percentage")) if body.get("percentage") is not None else None
        except (TypeError, ValueError):
            percentage = None
        timestamp = store.kosync_put(
            owner, document, body.get("progress"), percentage,
            str(body.get("device") or "")[:100], str(body.get("device_id") or "")[:100],
        )
        book = store.book_by_hash(document)
        log.info("[KOSYNC] %s: %s at %.1f%% from %s", owner, book["title"] if book else document,
                 (percentage or 0) * 100, body.get("device") or "?")
        return jsonify({"document": document, "timestamp": timestamp})

    @bp.get("/syncs/progress/<document>")
    async def get_progress(document):
        owner = authenticated_owner()
        if not owner:
            return unauthorized()
        document = document.strip().lower()
        own = store.kosync_get(owner, document)
        best = None
        if own:
            best = (own["timestamp"], dict(own))
        book = store.book_by_hash(document)
        if book:
            sibling = store.kosync_latest_for_book(owner, book["id"])
            if sibling and (best is None or sibling["timestamp"] > best[0]):
                best = (sibling["timestamp"], dict(sibling))
            kobo = store.kobo_state_get(owner, book["id"])
            bookmark = (kobo or {}).get("state", {}).get("CurrentBookmark") or {}
            if kobo and bookmark.get("ProgressPercent") is not None and (best is None or kobo["received_at"] > best[0]):
                try:
                    xpointer, fraction = conv.kobo_to_koreader(service.primary_path(book), bookmark)
                except Exception as exc:
                    log.warning("[KOSYNC] Kobo position translation failed for %s: %s", book["id"], exc)
                    xpointer, fraction = None, float(bookmark["ProgressPercent"]) / 100.0
                best = (kobo["received_at"], {
                    "progress": xpointer, "percentage": fraction,
                    "device": "Kobo", "device_id": "kobo-store-sync", "timestamp": int(kobo["received_at"]),
                })
        if best is None:
            return jsonify({})
        row = best[1]
        payload = {"document": document, "timestamp": int(row.get("timestamp") or time.time())}
        for key in ("progress", "percentage", "device", "device_id"):
            if row.get(key) is not None:
                payload[key] = row[key]
        return jsonify(payload)

    return bp
