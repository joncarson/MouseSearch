"""
Read book metadata straight from the files in the library folder.

Sources, best first: a Calibre-style ``metadata.opf`` next to the book, the OPF
package document inside an EPUB, and finally the folder names
(``Author/Title``). Everything here is blocking file IO; callers run it in a
thread.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import zipfile
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

EBOOK_EXTENSIONS = ("epub", "kepub", "azw3", "azw", "mobi", "pdf", "fb2", "cbz", "cbr", "txt")
# Which file represents the book when a folder holds several formats.
PRIMARY_FORMAT_ORDER = ("epub", "kepub", "azw3", "mobi", "azw", "pdf", "fb2", "cbz", "cbr", "txt")
COVER_NAMES = ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg")

NS = {
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
    "container": "urn:oasis:names:tc:opendocument:xmlns:container",
}
OPF_NS = "{%s}" % NS["opf"]

_SERIES_SUFFIX = re.compile(r"\s*\((\d+(?:\.\d+)?)\)\s*$")
_WS = re.compile(r"\s+")
_TAG = re.compile(r"<[^>]+>")


def koreader_partial_md5(path: Path) -> str | None:
    """
    KOReader's document fingerprint (``partial_md5_checksum``): md5 over 1 KiB
    samples at offsets 0, 1K, 4K, 16K ... 1G. The first sample is at 0 because
    LuaJIT's ``bit.lshift(1024, -2)`` wraps to a zero shift result.
    """
    digest = hashlib.md5()
    try:
        with open(path, "rb") as handle:
            for i in range(-1, 11):
                handle.seek(0 if i < 0 else 1024 << (2 * i))
                chunk = handle.read(1024)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _text(node) -> str:
    if node is None:
        return ""
    return _WS.sub(" ", "".join(node.itertext())).strip()


def _clean_description(value: str) -> str:
    value = _TAG.sub(" ", value or "")
    value = (value.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<")
             .replace("&gt;", ">").replace("&#39;", "'").replace("&quot;", '"'))
    return _WS.sub(" ", value).strip()


def _normalize_date(value: str) -> str:
    """Reduce OPF dates (``2021-06-30T04:00:00+00:00``, ``2021``) to ISO date text."""
    value = (value or "").strip()
    match = re.match(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", value)
    if not match or match.group(1) in ("0101", "0100"):
        # Calibre writes 0101-01-01 for "unknown".
        return ""
    year, month, day = match.groups()
    return "-".join(part for part in (year, month, day) if part)


def parse_opf(data: bytes) -> dict:
    """Pull the fields we show out of an OPF package document."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return {}
    metadata = root.find("opf:metadata", NS)
    if metadata is None:
        metadata = root.find(".//{*}metadata")
    if metadata is None:
        return {}

    result: dict = {}
    title = _text(metadata.find("dc:title", NS))
    if title:
        result["title"] = title

    authors, author_sort = [], ""
    for creator in metadata.findall("dc:creator", NS):
        role = creator.get(OPF_NS + "role") or creator.get("role") or ""
        if role and role not in ("aut",):
            continue
        name = _text(creator)
        if name:
            authors.append(name)
            if not author_sort:
                author_sort = creator.get(OPF_NS + "file-as") or creator.get("file-as") or ""
    if authors:
        result["authors"] = authors
    if author_sort:
        result["author_sort"] = author_sort

    for tag, key in (("dc:publisher", "publisher"), ("dc:language", "language")):
        value = _text(metadata.find(tag, NS))
        if value:
            result[key] = value
    description = _clean_description(_text(metadata.find("dc:description", NS)))
    if description:
        result["description"] = description
    published = _normalize_date(_text(metadata.find("dc:date", NS)))
    if published:
        result["published"] = published

    for identifier in metadata.findall("dc:identifier", NS):
        scheme = (identifier.get(OPF_NS + "scheme") or identifier.get("scheme") or "").lower()
        value = _text(identifier).replace("urn:isbn:", "").replace("-", "")
        if scheme == "isbn" or re.fullmatch(r"97[89]\d{10}|\d{9}[\dXx]", value):
            result["isbn"] = value
            break

    # Calibre (EPUB2-style) series + timestamp, and EPUB3 collections.
    epub3_series = {}
    for meta in metadata.findall("opf:meta", NS) + metadata.findall("{*}meta"):
        name = meta.get("name") or ""
        content = meta.get("content") or ""
        if name == "calibre:series" and content:
            result["series"] = content
        elif name == "calibre:series_index" and content:
            try:
                result["series_index"] = float(content)
            except ValueError:
                pass
        elif name == "calibre:timestamp" and content:
            result["calibre_added"] = content
        elif name == "calibre:title_sort" and content:
            result["title_sort"] = content
        prop = meta.get("property") or ""
        if prop == "belongs-to-collection":
            epub3_series[meta.get("id") or ""] = {"name": _text(meta)}
        elif prop == "group-position":
            ref = (meta.get("refines") or "").lstrip("#")
            epub3_series.setdefault(ref, {})["index"] = _text(meta)
    if "series" not in result:
        for entry in epub3_series.values():
            if entry.get("name"):
                result["series"] = entry["name"]
                try:
                    result["series_index"] = float(entry.get("index") or 0) or None
                except ValueError:
                    pass
                break
    return result


class Epub:
    """Minimal EPUB reader: OPF metadata, spine order and the cover image."""

    def __init__(self, path: Path):
        self.path = path
        self.zip = zipfile.ZipFile(path)
        container = ET.fromstring(self.zip.read("META-INF/container.xml"))
        rootfile = container.find(".//container:rootfile", NS)
        self.opf_path = unquote(rootfile.get("full-path"))
        self.opf_dir = posixpath.dirname(self.opf_path)
        self.opf_bytes = self.zip.read(self.opf_path)
        self.opf = ET.fromstring(self.opf_bytes)

    def close(self):
        self.zip.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _href(self, href: str) -> str:
        return posixpath.normpath(posixpath.join(self.opf_dir, unquote(href.split("#")[0])))

    def manifest(self) -> dict[str, dict]:
        items = {}
        for item in self.opf.iter(OPF_NS + "item"):
            items[item.get("id")] = {
                "href": self._href(item.get("href") or ""),
                "media_type": item.get("media-type") or "",
                "properties": item.get("properties") or "",
            }
        return items

    def spine(self) -> list[str]:
        """Zip paths of the spine documents, in reading order."""
        manifest = self.manifest()
        paths = []
        for itemref in self.opf.iter(OPF_NS + "itemref"):
            item = manifest.get(itemref.get("idref"))
            if item:
                paths.append(item["href"])
        return paths

    def cover_bytes(self) -> bytes | None:
        manifest = self.manifest()
        candidate = None
        for item in manifest.values():
            if "cover-image" in item["properties"]:
                candidate = item["href"]
                break
        if candidate is None:
            for meta in self.opf.iter(OPF_NS + "meta"):
                if meta.get("name") == "cover" and meta.get("content") in manifest:
                    candidate = manifest[meta.get("content")]["href"]
                    break
        if candidate is None:
            for item_id, item in manifest.items():
                if item["media_type"].startswith("image/") and "cover" in (item_id + item["href"]).lower():
                    candidate = item["href"]
                    break
        if candidate is None:
            return None
        try:
            return self.zip.read(candidate)
        except KeyError:
            return None


def epub_metadata(path: Path) -> dict:
    try:
        with Epub(path) as book:
            return parse_opf(book.opf_bytes)
    except Exception:
        return {}


def epub_cover(path: Path) -> bytes | None:
    try:
        with Epub(path) as book:
            return book.cover_bytes()
    except Exception:
        return None


def folder_guess(rel_dir: str, primary_file: str) -> dict:
    """Title/author/series from the ``Author/Title (N)`` folder layout."""
    parts = [p for p in Path(rel_dir).parts if p not in ("", ".")]
    guess: dict = {}
    if len(parts) >= 2:
        guess["authors"] = [parts[0]]
        title = parts[-1]
    elif parts:
        title = parts[0]
    else:
        title = Path(primary_file).stem
    match = _SERIES_SUFFIX.search(title)
    if match:
        guess["series_index"] = float(match.group(1))
        title = title[: match.start()]
    guess["title"] = title.replace("_", " ").strip() or Path(primary_file).stem
    return guess


_INITIALS = re.compile(r"\b([A-Z])\.(?=[A-Z])")


def normalize_author(name: str) -> str:
    """``Corey, James S.A.`` / ``James S.A. Corey`` -> ``James S. A. Corey``."""
    name = _WS.sub(" ", (name or "").strip())
    if name.count(",") == 1:
        last, first = (part.strip() for part in name.split(","))
        if first and last and " " not in last:
            name = f"{first} {last}"
    name = _INITIALS.sub(r"\1. ", name)
    return _WS.sub(" ", name).strip()


def sort_key_title(title: str) -> str:
    lowered = (title or "").casefold().strip()
    for article in ("the ", "a ", "an "):
        if lowered.startswith(article):
            return lowered[len(article):]
    return lowered


def author_sort_name(name: str) -> str:
    """``Matt Dinniman`` -> ``Dinniman, Matt`` (leave ``Last, First`` alone)."""
    name = (name or "").strip()
    if not name or "," in name or " " not in name:
        return name
    first, _, last = name.rpartition(" ")
    return f"{last}, {first}"


def find_ebook_files(directory: Path) -> list[Path]:
    files = []
    try:
        for entry in directory.iterdir():
            if entry.is_file() and not entry.name.startswith(".") and entry.suffix.lower().lstrip(".") in EBOOK_EXTENSIONS:
                files.append(entry)
    except OSError:
        return []
    return files


def file_format(path: Path | str) -> str:
    name = str(path).lower()
    if name.endswith(".kepub.epub"):
        return "kepub"
    return Path(name).suffix.lstrip(".")


def pick_primary(files: list[Path]) -> Path:
    order = {fmt: i for i, fmt in enumerate(PRIMARY_FORMAT_ORDER)}
    return sorted(files, key=lambda p: (order.get(file_format(p), 99), p.name.casefold()))[0]
