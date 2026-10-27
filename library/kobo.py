"""
Kobo store stand-in at ``/api/kobo/<token>`` — the URL BookLore handed out, so
the Kobo's ``api_endpoint`` setting keeps working unchanged.

Books ticked for syncing are offered to the Kobo as store entitlements (plain
EPUB, like BookLore did); everything we do not handle is proxied to the real
Kobo store so purchases and the store keep working. Reading state the Kobo
reports is kept per book, and when a KOReader device has read further we push
that position back to the Kobo.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from quart import Blueprint, Response, jsonify, request, send_file

from . import progress as conv
from .service import LibraryService

log = logging.getLogger("library")

KOBO_STOREAPI = "https://storeapi.kobo.com"
KOBO_CDN = "https://cdn.kobo.com/book-images"
TOKEN_PREFIX = "MSLIB."
BOOKLORE_PREFIX = "BOOKLORE."
SYNC_BATCH = 50
IMAGE_PREFIX = "msl-"
PROXY_HEADERS = {"authorization", "user-agent", "accept", "accept-language"}
RESOURCES = json.loads((Path(__file__).with_name("kobo_resources.json")).read_text())


def kobo_time(ts: float | None = None) -> str:
    moment = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _encode_token(raw: str | None) -> str:
    payload = json.dumps({"raw": raw or ""}).encode()
    return TOKEN_PREFIX + base64.b64encode(payload).decode().rstrip("=")


def _decode_token(header: str | None) -> tuple[str, str | None]:
    """-> (kind, raw Kobo store sync token); kind is 'none', 'ours', 'booklore' or 'store'."""
    if not header:
        return "none", None
    for prefix, kind, field in ((TOKEN_PREFIX, "ours", "raw"), (BOOKLORE_PREFIX, "booklore", "rawKoboSyncToken")):
        if header.startswith(prefix):
            body = header[len(prefix):]
            try:
                data = json.loads(base64.b64decode(body + "=" * (-len(body) % 4)))
                return kind, (data.get(field) or None)
            except Exception:
                return kind, None
    if "." in header:
        return "store", header
    return "none", None


def create_kobo_blueprint(service: LibraryService) -> Blueprint:
    bp = Blueprint("kobo", __name__, url_prefix="/api/kobo/<token>")
    store = service.store
    client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=False)

    # --- helpers -------------------------------------------------------------
    def owner_for(token: str) -> str | None:
        row = store.query_one("SELECT owner FROM kobo_tokens WHERE token=?", (token,))
        return row["owner"] if row else None

    def base_url() -> str:
        proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http").split(",")[0].strip()
        host = (request.headers.get("X-Forwarded-Host") or request.host).split(",")[0].strip()
        return f"{proto}://{host}"

    def api_base(token: str) -> str:
        return f"{base_url()}/api/kobo/{token}"

    def image_id(book: dict) -> str:
        return f"{IMAGE_PREFIX}{book['id']}-{int(book['updated_at'])}"

    def book_metadata(book: dict, token: str) -> dict:
        series = {"Id": "", "Name": "", "Number": "", "NumberFloat": 0.0}
        if book["series"]:
            index = book["series_index"] if book["series_index"] is not None else 1
            series = {
                "Id": "series_" + hashlib.md5(book["series"].encode()).hexdigest()[:12],
                "Name": book["series"],
                "Number": f"{index:g}",
                "NumberFloat": float(index),
            }
        book_id = str(book["id"])
        return {
            "Categories": ["00000000-0000-0000-0000-000000000001"],
            "Contributors": book["authors"],
            "ContributorRoles": [{"Name": name} for name in book["authors"]],
            "CoverImageId": image_id(book),
            "CrossRevisionId": book_id,
            "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
            "CurrentLoveDisplayPrice": {"TotalAmount": 0},
            "Description": book["description"] or None,
            "DownloadUrls": [{
                "DrmType": "None",
                "Format": "EPUB3",
                "Size": book["file_size"],
                "Url": f"{api_base(token)}/v1/books/{book_id}/download",
                "Platform": "Generic",
            }],
            "EntitlementId": book_id,
            "ExternalIds": [],
            "Genre": "00000000-0000-0000-0000-000000000001",
            "IsEligibleForKoboLove": False,
            "IsInternetArchive": False,
            "IsPreOrder": False,
            "IsSocialEnabled": True,
            "Isbn": book["isbn"] or None,
            "Language": (book["language"] or "en")[:2],
            "PhoneticPronunciations": {},
            "PublicationDate": f"{book['published']}T00:00:00Z" if len(book["published"]) == 10 else None,
            "Publisher": {"Imprint": book["publisher"] or "", "Name": book["publisher"] or ""},
            "RevisionId": book_id,
            "Series": series,
            "Slug": "".join(c if c.isalnum() else "-" for c in book["title"].lower()),
            "Title": book["title"],
            "WorkId": book_id,
        }

    def book_entitlement(book: dict, removed: bool = False) -> dict:
        now = kobo_time()
        return {
            "Accessibility": "Full",
            "ActivePeriod": {"From": now},
            "Created": kobo_time(book["added_at"]),
            "CrossRevisionId": str(book["id"]),
            "Id": str(book["id"]),
            "IsHiddenFromArchive": False,
            "IsLocked": False,
            "IsRemoved": removed,
            "LastModified": now,
            "OriginCategory": "Imported",
            "RevisionId": str(book["id"]),
            "Status": "Active",
        }

    def koreader_bookmark_if_newer(owner: str, book: dict, kobo_row: dict | None) -> dict | None:
        """A Kobo bookmark built from KOSync progress, if KOReader read more recently."""
        latest = store.kosync_latest_for_book(owner, book["id"])
        if not latest or latest["percentage"] is None:
            return None
        if kobo_row and (latest["timestamp"] <= kobo_row["received_at"]
                         or (kobo_row.get("sent_at") and latest["timestamp"] <= kobo_row["sent_at"])):
            return None
        try:
            bookmark = conv.koreader_to_kobo(service.primary_path(book), latest["progress"], latest["percentage"])
        except Exception as exc:
            log.warning("[KOBO] Position translation failed for %s: %s", book["id"], exc)
            bookmark = {"ProgressPercent": int(round(latest["percentage"] * 100))}
        bookmark["LastModified"] = kobo_time(latest["timestamp"])
        return bookmark

    def reading_state(owner: str, book: dict, *, mark_sent: bool) -> dict:
        row = store.kobo_state_get(owner, book["id"])
        # BookLore stored some unset timestamps as the text "null".
        state = {k: v for k, v in (row["state"] if row else {}).items() if v not in (None, "null", "")}
        now = kobo_time()
        state.setdefault("EntitlementId", str(book["id"]))
        state.setdefault("Created", kobo_time(book["added_at"]))
        state.setdefault("StatusInfo", {"LastModified": now, "Status": "ReadyToRead", "TimesStartedReading": 0})
        state.setdefault("Statistics", {"LastModified": now})
        state.setdefault("CurrentBookmark", {"LastModified": now})
        newer = koreader_bookmark_if_newer(owner, book, row)
        if newer:
            state["CurrentBookmark"] = newer
            percent = newer.get("ProgressPercent") or 0
            status = "Finished" if percent >= 100 else ("Reading" if percent > 0 else "ReadyToRead")
            state["StatusInfo"] = {**state.get("StatusInfo", {}), "Status": status, "LastModified": now}
            state["LastModified"] = now
            state["PriorityTimestamp"] = now
            if mark_sent:
                store.execute("""INSERT INTO kobo_state(owner,book_id,state,received_at,sent_at) VALUES(?,?,?,?,?)
                                 ON CONFLICT(owner,book_id) DO UPDATE SET sent_at=excluded.sent_at""",
                              (owner, book["id"], json.dumps(state), 0, time.time()))
        state.setdefault("LastModified", now)
        state.setdefault("PriorityTimestamp", now)
        return state

    async def proxy(token: str, path: str, *, sync_raw: str | None = None, body: bytes | None = None):
        """Forward the current request to the real Kobo store."""
        url = KOBO_STOREAPI + path
        if request.query_string:
            url += "?" + request.query_string.decode()
        headers = {}
        for name, value in request.headers.items():
            lower = name.lower()
            if lower == "x-kobo-synctoken":
                continue
            if lower in PROXY_HEADERS or lower.startswith("x-kobo-"):
                headers[name] = value
        if sync_raw:
            headers["x-kobo-synctoken"] = sync_raw
        if body is None:
            body = await request.get_data()
        if body:
            headers["Content-Type"] = request.headers.get("Content-Type", "application/json")
        try:
            upstream = await client.request(request.method, url, headers=headers, content=body or None)
        except httpx.HTTPError as exc:
            log.warning("[KOBO] Store proxy %s %s failed: %s", request.method, path, exc)
            return None
        return upstream

    def relay(upstream: httpx.Response | None) -> Response:
        if upstream is None:
            return jsonify({})
        headers = {k: v for k, v in upstream.headers.items() if k.lower().startswith("x-kobo-")}
        content_type = upstream.headers.get("content-type", "application/json")
        return Response(upstream.content, status=upstream.status_code, headers=headers, content_type=content_type)

    def book_or_none(book_id: str) -> dict | None:
        return store.book(int(book_id)) if book_id.isdigit() else None

    @bp.before_request
    async def check_token():
        token = request.view_args.get("token") if request.view_args else None
        if not token or not owner_for(token):
            log.warning("[KOBO] Unknown sync token on %s", request.path.split("/v1/")[-1][:60])
            return jsonify({"error": "unknown token"}), 401
        return None

    # --- endpoints -----------------------------------------------------------
    @bp.get("/v1/initialization")
    async def initialization(token):
        resources = None
        upstream = await proxy(token, "/v1/initialization")
        if upstream is not None and upstream.status_code == 200:
            try:
                resources = upstream.json().get("Resources")
            except ValueError:
                resources = None
        resources = dict(resources or RESOURCES)
        base = api_base(token)
        resources["image_host"] = base_url()
        resources["image_url_template"] = f"{base}/v1/books/{{ImageId}}/thumbnail/{{Width}}/{{Height}}/false/image.jpg"
        resources["image_url_quality_template"] = (
            f"{base}/v1/books/{{ImageId}}/thumbnail/{{Width}}/{{Height}}/{{Quality}}/{{IsGreyscale}}/image.jpg")
        resources["library_sync"] = f"{base}/v1/library/sync"
        return Response(json.dumps({"Resources": resources}), content_type="application/json",
                        headers={"x-kobo-apitoken": "e30="})

    @bp.post("/v1/auth/device")
    async def auth_device(token):
        body = await request.get_json(force=True, silent=True) or {}
        return jsonify({
            "AccessToken": uuid.uuid4().hex,
            "RefreshToken": uuid.uuid4().hex,
            "TokenType": "Bearer",
            "TrackingId": str(uuid.uuid4()),
            "UserKey": body.get("UserKey", ""),
        })

    @bp.post("/v1/analytics/gettests")
    async def analytics_tests(token):
        return jsonify({"Result": "Success", "TestKey": uuid.uuid4().hex[:24], "Tests": {}})

    @bp.route("/v1/analytics/event", methods=["POST", "PUT"])
    async def analytics_event(token):
        return Response("", 200)

    @bp.get("/v1/products/<product_id>/nextread")
    async def nextread(token, product_id):
        return Response("", 200)

    @bp.get("/v1/library/sync")
    async def library_sync(token):
        owner = owner_for(token)
        kind, raw = _decode_token(request.headers.get("x-kobo-synctoken"))
        if kind == "none":
            # Fresh device (or a reset): it has none of our books.
            store.execute("DELETE FROM kobo_device_books WHERE token=?", (token,))
            log.info("[KOBO] Sync without a token: sending the whole sync shelf")
        all_books = {b["id"]: b for b in store.books(include_missing=True)}
        desired = {
            bid: b for bid, b in all_books.items()
            if b["missing_since"] is None and b["sync_enabled"] and service.kobo_compatible(b)
        }
        have = {row["book_id"]: row["synced_version"]
                for row in store.query("SELECT book_id, synced_version FROM kobo_device_books WHERE token=?", (token,))}

        added = sorted((bid for bid in desired if bid not in have), key=lambda bid: -desired[bid]["added_at"])
        changed = [bid for bid in desired if bid in have and desired[bid]["updated_at"] > have[bid]]
        removed = [bid for bid in have if bid not in desired]

        entries: list[dict] = []
        budget = SYNC_BATCH
        now = time.time()
        with store.transaction() as conn:
            for bid in added[:budget]:
                book = desired[bid]
                entries.append({"NewEntitlement": {
                    "BookEntitlement": book_entitlement(book),
                    "BookMetadata": book_metadata(book, token),
                    "ReadingState": reading_state(owner, book, mark_sent=False),
                }})
                conn.execute("INSERT OR REPLACE INTO kobo_device_books(token,book_id,synced_version) VALUES(?,?,?)",
                             (token, bid, now))
            budget -= min(budget, len(added))
            for bid in changed[:budget]:
                book = desired[bid]
                entries.append({"ChangedProductMetadata": {
                    "BookEntitlement": book_entitlement(book),
                    "BookMetadata": book_metadata(book, token),
                }})
                conn.execute("UPDATE kobo_device_books SET synced_version=? WHERE token=? AND book_id=?",
                             (now, token, bid))
            budget -= min(budget, len(changed))
            for bid in removed[:budget]:
                book = all_books.get(bid) or {"id": bid, "added_at": now, "title": str(bid)}
                entries.append({"ChangedEntitlement": {
                    "BookEntitlement": book_entitlement(book, removed=True),
                    "BookMetadata": {
                        "CrossRevisionId": str(bid), "EntitlementId": str(bid), "RevisionId": str(bid),
                        "WorkId": str(bid), "Title": str(bid), "CoverImageId": f"{IMAGE_PREFIX}{bid}-0",
                    },
                }})
                conn.execute("DELETE FROM kobo_device_books WHERE token=? AND book_id=?", (token, bid))
            budget -= min(budget, len(removed))

        more_local = len(added) + len(changed) + len(removed) > SYNC_BATCH
        headers = {}
        if more_local:
            headers["x-kobo-sync"] = "continue"
            headers["x-kobo-synctoken"] = _encode_token(raw)
        else:
            # Reading positions KOReader moved since the Kobo last reported.
            for bid, book in desired.items():
                if bid in have:
                    row = store.kobo_state_get(owner, bid)
                    if koreader_bookmark_if_newer(owner, book, row):
                        state = reading_state(owner, book, mark_sent=True)
                        entries.append({"ChangedReadingState": {"ReadingState": state}})
            upstream = await proxy(token, "/v1/library/sync", sync_raw=raw, body=b"")
            new_raw = raw
            if upstream is not None and upstream.status_code == 200:
                try:
                    store_entries = upstream.json()
                    if isinstance(store_entries, list):
                        entries.extend(store_entries)
                except ValueError:
                    pass
                new_raw = upstream.headers.get("x-kobo-synctoken") or raw
                if (upstream.headers.get("x-kobo-sync") or "").lower() == "continue":
                    headers["x-kobo-sync"] = "continue"
            headers["x-kobo-synctoken"] = _encode_token(new_raw)
        log.info("[KOBO] Sync: %d new, %d changed, %d removed, %d entries sent%s",
                 min(len(added), SYNC_BATCH), len(changed), len(removed), len(entries),
                 " (more to come)" if headers.get("x-kobo-sync") else "")
        return Response(json.dumps(entries), content_type="application/json", headers=headers)

    @bp.get("/v1/library/<book_id>/metadata")
    async def metadata(token, book_id):
        book = book_or_none(book_id)
        if book is None:
            if book_id.isdigit():
                return jsonify({"error": "not found"}), 404
            return relay(await proxy(token, f"/v1/library/{book_id}/metadata"))
        return jsonify([book_metadata(book, token)])

    @bp.get("/v1/library/<book_id>/state")
    async def get_state(token, book_id):
        book = book_or_none(book_id)
        if book is None:
            if book_id.isdigit():
                return jsonify([])
            return relay(await proxy(token, f"/v1/library/{book_id}/state"))
        return jsonify([reading_state(owner_for(token), book, mark_sent=True)])

    @bp.put("/v1/library/<book_id>/state")
    async def put_state(token, book_id):
        if not book_id.isdigit():
            return relay(await proxy(token, f"/v1/library/{book_id}/state"))
        owner = owner_for(token)
        body = await request.get_json(force=True, silent=True) or {}
        results = []
        now_text = kobo_time()
        for incoming in body.get("ReadingStates") or []:
            entitlement = str(incoming.get("EntitlementId") or book_id)
            if not entitlement.isdigit():
                continue
            existing = store.kobo_state_get(owner, int(entitlement))
            merged = dict(existing["state"]) if existing else {}
            for key in ("CurrentBookmark", "StatusInfo", "Statistics"):
                if incoming.get(key):
                    part = dict(incoming[key])
                    part.setdefault("LastModified", now_text)
                    merged[key] = part
            for key in ("Created", "LastModified", "PriorityTimestamp"):
                if incoming.get(key):
                    merged[key] = incoming[key]
            merged["EntitlementId"] = entitlement
            merged.setdefault("LastModified", now_text)
            store.kobo_state_put(owner, int(entitlement), merged)
            bookmark = merged.get("CurrentBookmark") or {}
            book = store.book(int(entitlement))
            log.info("[KOBO] %s: %s at %s%% (%s)", owner, book["title"] if book else entitlement,
                     bookmark.get("ProgressPercent"), (merged.get("StatusInfo") or {}).get("Status"))
            results.append({
                "EntitlementId": entitlement,
                "CurrentBookmarkResult": {"Result": "Success"},
                "StatisticsResult": {"Result": "Success"},
                "StatusInfoResult": {"Result": "Success"},
            })
        return jsonify({"RequestResult": "Success", "UpdateResults": results})

    @bp.delete("/v1/library/<book_id>")
    async def delete_from_device(token, book_id):
        if not book_id.isdigit():
            return relay(await proxy(token, f"/v1/library/{book_id}"))
        store.set_sync(int(book_id), False)
        store.execute("DELETE FROM kobo_device_books WHERE token=? AND book_id=?", (token, int(book_id)))
        log.info("[KOBO] Book %s removed on the Kobo; unticked sync", book_id)
        return Response("", 200)

    @bp.get("/v1/books/<book_id>/download")
    async def download(token, book_id):
        book = book_or_none(book_id)
        if book is None:
            if book_id.isdigit():
                return Response("Not found", 404)
            return relay(await proxy(token, f"/v1/books/{book_id}/download"))
        path = service.primary_path(book)
        log.info("[KOBO] Download %s", book["title"])
        return await send_file(path, mimetype="application/epub+zip", as_attachment=True,
                               attachment_filename=path.name)

    @bp.get("/v1/books/<image>/<path:rest>")
    async def thumbnail(token, image, rest):
        if "thumbnail" not in rest:
            return relay(await proxy(token, f"/v1/books/{image}/{rest}"))
        if image.startswith(IMAGE_PREFIX):
            book_id = image[len(IMAGE_PREFIX):].split("-")[0]
            book = book_or_none(book_id)
            if book:
                data, mime = service.cover_bytes(book)
                if data:
                    return Response(data, content_type=mime, headers={"Cache-Control": "max-age=604800"})
            return Response("", 404)
        # A store book cover: fetch from Kobo's CDN.
        tail = rest.split("thumbnail/", 1)[1]
        try:
            upstream = await client.get(f"{KOBO_CDN}/{image}/{tail}")
        except httpx.HTTPError:
            return Response("", 502)
        return Response(upstream.content, status=upstream.status_code, content_type="image/jpeg")

    @bp.route("/<path:rest>", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def catch_all(token, rest):
        return relay(await proxy(token, "/" + rest))

    return bp
