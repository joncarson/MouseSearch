"""
OPDS 1.2 catalog at ``/api/v1/opds`` (BookLore's path), HTTP Basic auth with
the logins imported from BookLore (bcrypt hashes).

Feeds: books on the e-readers (the sync checkbox), recently added, all books,
authors, series, and OpenSearch search.
"""

from __future__ import annotations

import base64
import logging
import math
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape

import bcrypt
from quart import Blueprint, Response, request, send_file

from .service import LibraryService

log = logging.getLogger("library")

PREFIX = "/api/v1/opds"
NAV_TYPE = "application/atom+xml;profile=opds-catalog;kind=navigation"
ACQ_TYPE = "application/atom+xml;profile=opds-catalog;kind=acquisition"
MIME_TYPES = {
    "epub": "application/epub+zip",
    "kepub": "application/kepub+zip",
    "pdf": "application/pdf",
    "mobi": "application/x-mobipocket-ebook",
    "azw3": "application/vnd.amazon.ebook",
    "azw": "application/vnd.amazon.ebook",
    "fb2": "application/x-fictionbook+xml",
    "cbz": "application/vnd.comicbook+zip",
    "cbr": "application/vnd.comicbook-rar",
    "txt": "text/plain",
}
PAGE_SIZE = 50


def _iso(ts: float | None) -> str:
    return datetime.fromtimestamp(ts or time.time(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def create_opds_blueprint(service: LibraryService) -> Blueprint:
    bp = Blueprint("opds", __name__, url_prefix=PREFIX)
    store = service.store
    verified_cache: dict[tuple[str, str], float] = {}

    def check_auth() -> bool:
        header = request.headers.get("Authorization") or ""
        if not header.lower().startswith("basic "):
            return False
        try:
            username, _, password = base64.b64decode(header[6:]).decode("utf-8").partition(":")
        except Exception:
            return False
        row = store.query_one("SELECT password_hash FROM opds_users WHERE username=?", (username,))
        if not row:
            log.warning("[OPDS] Unknown user %r", username)
            return False
        stored = row["password_hash"]
        # bcrypt is deliberately slow and readers fetch many pages; remember a
        # successful check briefly (keyed on the password too).
        cache_key = (username + ":" + password, stored)
        if verified_cache.get(cache_key, 0) > time.time():
            return True
        try:
            ok = bcrypt.checkpw(password.encode("utf-8"), stored.replace("$2a$", "$2b$", 1).encode("utf-8"))
        except ValueError:
            ok = False
        if ok:
            if len(verified_cache) > 64:
                verified_cache.clear()
            verified_cache[cache_key] = time.time() + 600
        else:
            log.warning("[OPDS] Wrong password for %r", username)
        return ok

    @bp.before_request
    async def require_auth():
        if not check_auth():
            return Response("Authentication required", 401,
                            {"WWW-Authenticate": 'Basic realm="MouseSearch OPDS"'})
        return None

    def feed(feed_id: str, title: str, kind: str, entries: list[str], links: list[str] = ()) -> Response:
        self_href = request.full_path.rstrip("?")
        body = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/" '
            'xmlns:opds="http://opds-spec.org/2010/catalog" '
            'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">',
            f"<id>urn:mousesearch:{escape(feed_id)}</id>",
            f"<title>{escape(title)}</title>",
            f"<updated>{_iso(None)}</updated>",
            "<author><name>MouseSearch</name></author>",
            f'<link rel="self" href="{escape(self_href)}" type="{kind}"/>',
            f'<link rel="start" href="{PREFIX}" type="{NAV_TYPE}"/>',
            f'<link rel="search" href="{PREFIX}/search.opds" type="application/opensearchdescription+xml"/>',
            *links,
            *entries,
            "</feed>",
        ]
        return Response("\n".join(body), content_type=kind + ";charset=utf-8")

    def nav_entry(entry_id: str, title: str, href: str, content: str = "", kind: str = ACQ_TYPE) -> str:
        return (
            f"<entry><title>{escape(title)}</title><id>urn:mousesearch:{escape(entry_id)}</id>"
            f"<updated>{_iso(None)}</updated>"
            + (f'<content type="text">{escape(content)}</content>' if content else "")
            + f'<link rel="subsection" href="{escape(href)}" type="{kind}"/></entry>'
        )

    def book_entry(book: dict) -> str:
        parts = [
            "<entry>",
            f"<title>{escape(book['title'])}</title>",
            f"<id>urn:mousesearch:book:{book['id']}</id>",
            f"<updated>{_iso(book['updated_at'])}</updated>",
        ]
        for author in book["authors"] or []:
            parts.append(f"<author><name>{escape(author)}</name></author>")
        if book["published"]:
            parts.append(f"<dc:issued>{escape(book['published'])}</dc:issued>")
        if book["language"]:
            parts.append(f"<dc:language>{escape(book['language'])}</dc:language>")
        if book["publisher"]:
            parts.append(f"<dc:publisher>{escape(book['publisher'])}</dc:publisher>")
        summary = book["description"]
        if book["series"]:
            index = book["series_index"]
            label = f"{book['series']} #{index:g}" if index is not None else book["series"]
            parts.append(f'<category term="{escape(book["series"])}" label="{escape(label)}"/>')
            summary = f"{label}. {summary}".strip()
        if summary:
            parts.append(f'<summary type="text">{escape(summary[:1500])}</summary>')
        parts.append(f'<link rel="http://opds-spec.org/image" href="{PREFIX}/{book["id"]}/cover" type="image/jpeg"/>')
        parts.append(f'<link rel="http://opds-spec.org/image/thumbnail" href="{PREFIX}/{book["id"]}/cover" type="image/jpeg"/>')
        for entry in book["formats"]:
            fmt = entry["format"]
            parts.append(
                f'<link rel="http://opds-spec.org/acquisition" href="{PREFIX}/{book["id"]}/download/{fmt}" '
                f'type="{MIME_TYPES.get(fmt, "application/octet-stream")}" length="{entry["size"]}"/>'
            )
        parts.append("</entry>")
        return "".join(parts)

    def sorted_books(books: list[dict], order: str) -> list[dict]:
        if order == "recent":
            return sorted(books, key=lambda b: -b["added_at"])
        if order == "series":
            return sorted(books, key=lambda b: (b["series_index"] if b["series_index"] is not None else 1e9, b["title_sort"]))
        return sorted(books, key=lambda b: (b["title_sort"], b["author_sort"]))

    def acquisition(feed_id: str, title: str, books: list[dict], order: str, params: dict) -> Response:
        books = sorted_books(books, order)
        try:
            page = max(1, int(request.args.get("page", 1)))
        except ValueError:
            page = 1
        pages = max(1, math.ceil(len(books) / PAGE_SIZE))
        page = min(page, pages)
        chunk = books[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
        links = []
        base = request.path

        def page_href(number):
            return escape(base + "?" + urlencode({**params, "page": number}))

        if page < pages:
            links.append(f'<link rel="next" href="{page_href(page + 1)}" type="{ACQ_TYPE}"/>')
        if page > 1:
            links.append(f'<link rel="previous" href="{page_href(page - 1)}" type="{ACQ_TYPE}"/>')
        links.append(f"<opensearch:totalResults>{len(books)}</opensearch:totalResults>")
        links.append(f"<opensearch:itemsPerPage>{PAGE_SIZE}</opensearch:itemsPerPage>")
        return feed(feed_id, title, ACQ_TYPE, [book_entry(b) for b in chunk], links)

    def matches(book: dict, query: str) -> bool:
        haystack = " ".join([book["title"], " ".join(book["authors"]), book["series"]]).casefold()
        return all(term in haystack for term in query.casefold().split())

    @bp.get("")
    @bp.get("/")
    async def root():
        books = store.books()
        synced = sum(1 for b in books if b["sync_enabled"])
        entries = [
            nav_entry("sync", "On my e-readers", f"{PREFIX}/catalog?shelf=sync", f"{synced} books ticked for syncing"),
            nav_entry("recent", "Recently added", f"{PREFIX}/recent", "Newest books in the library"),
            nav_entry("all", "All books", f"{PREFIX}/catalog", f"{len(books)} books by title"),
            nav_entry("authors", "Authors", f"{PREFIX}/authors", "Browse by author", NAV_TYPE),
            nav_entry("series", "Series", f"{PREFIX}/series", "Browse by series", NAV_TYPE),
        ]
        return feed("root", "MouseSearch Library", NAV_TYPE, entries)

    @bp.get("/catalog")
    async def catalog():
        books = store.books()
        params = {}
        title, order = "All books", "title"
        if request.args.get("q"):
            query = request.args["q"]
            books = [b for b in books if matches(b, query)]
            params["q"], title = query, f"Search: {query}"
        if request.args.get("author"):
            author = request.args["author"]
            books = [b for b in books if author in b["authors"]]
            params["author"], title = author, author
            order = "series"
        if request.args.get("series"):
            series = request.args["series"]
            books = [b for b in books if b["series"] == series]
            params["series"], title, order = series, series, "series"
        if request.args.get("shelf") == "sync" or request.args.get("shelfId"):
            books = [b for b in books if b["sync_enabled"]]
            params["shelf"], title = "sync", "On my e-readers"
        return acquisition("catalog", title, books, order, params)

    @bp.get("/recent")
    async def recent():
        return acquisition("recent", "Recently added", store.books(), "recent", {})

    @bp.get("/authors")
    async def authors():
        counts: dict[str, int] = {}
        for book in store.books():
            for author in book["authors"] or ["Unknown"]:
                counts[author] = counts.get(author, 0) + 1
        entries = [
            nav_entry(f"author:{name}", name, f"{PREFIX}/catalog?author={quote(name)}", f"{count} books")
            for name, count in sorted(counts.items(), key=lambda kv: kv[0].split(" ")[-1].casefold())
        ]
        return feed("authors", "Authors", NAV_TYPE, entries)

    @bp.get("/series")
    async def series():
        counts: dict[str, int] = {}
        for book in store.books():
            if book["series"]:
                counts[book["series"]] = counts.get(book["series"], 0) + 1
        entries = [
            nav_entry(f"series:{name}", name, f"{PREFIX}/catalog?series={quote(name)}", f"{count} books")
            for name, count in sorted(counts.items(), key=lambda kv: kv[0].casefold())
        ]
        return feed("series", "Series", NAV_TYPE, entries)

    @bp.get("/search.opds")
    async def opensearch():
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">'
            "<ShortName>MouseSearch</ShortName><Description>Search the library</Description>"
            f'<Url type="{ACQ_TYPE}" template="{PREFIX}/catalog?q={{searchTerms}}"/>'
            "</OpenSearchDescription>"
        )
        return Response(xml, content_type="application/opensearchdescription+xml;charset=utf-8")

    @bp.get("/<int:book_id>/cover")
    async def cover(book_id):
        book = store.book(book_id)
        if not book:
            return Response("Not found", 404)
        data, mime = service.cover_bytes(book)
        if not data:
            return Response("No cover", 404)
        return Response(data, content_type=mime, headers={"Cache-Control": "max-age=86400"})

    @bp.get("/<int:book_id>/download")
    @bp.get("/<int:book_id>/download/<fmt>")
    async def download(book_id, fmt=None):
        book = store.book(book_id)
        if not book:
            return Response("Not found", 404)
        path = service.file_for_format(book, fmt)
        if not path.is_file():
            return Response("File missing", 404)
        log.info("[OPDS] Download %s (%s)", book["title"], path.name)
        return await send_file(path, mimetype=MIME_TYPES.get(path.suffix.lstrip(".").lower(), "application/octet-stream"),
                               as_attachment=True, attachment_filename=path.name)

    return bp
