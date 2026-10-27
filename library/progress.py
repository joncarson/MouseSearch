"""
Translate reading positions between the Kobo and KOReader-style readers.

The Kobo (reading plain EPUBs) reports a chapter (``Location.Source``, the spine
document) and an overall percentage. KOReader / CrossPoint report an xpointer
(``/body/DocFragment[N]/body/div/p[7]/text().0``) and an overall fraction.
DocFragment[N] is the N-th spine document, so the chapter maps exactly; inside
the chapter we place the reader at the block element whose text offset matches
the percentage, estimated from chapter sizes.
"""

from __future__ import annotations

import functools
import re
from html.parser import HTMLParser
from pathlib import Path

from .metadata import Epub

BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "td", "dd", "dt",
              "section", "article", "figure", "figcaption", "aside", "header", "footer", "table", "ul", "ol"}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source",
             "track", "wbr", "image"}
_DOCFRAGMENT = re.compile(r"/body/DocFragment\[(\d+)\]")


class _Node:
    __slots__ = ("tag", "children", "parent", "text_len")

    def __init__(self, tag, parent=None):
        self.tag = tag
        self.parent = parent
        self.children: list[_Node] = []
        self.text_len = 0


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root")
        self.current = self.root

    def handle_starttag(self, tag, attrs):
        tag = tag.lower().split(":")[-1]
        node = _Node(tag, self.current)
        self.current.children.append(node)
        if tag not in VOID_TAGS:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower().split(":")[-1]
        self.current.children.append(_Node(tag, self.current))

    def handle_endtag(self, tag):
        tag = tag.lower().split(":")[-1]
        node = self.current
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.current = node.parent

    def handle_data(self, data):
        size = len(data.strip())
        node = self.current
        while node is not None:
            node.text_len += size
            node = node.parent


def _body(root: _Node) -> _Node | None:
    stack = [root]
    while stack:
        node = stack.pop(0)
        if node.tag == "body":
            return node
        stack.extend(node.children)
    return None


def _leaf_blocks(node: _Node, out: list):
    """Block elements with text and no block children, in document order."""
    block_children = [c for c in node.children if c.tag in BLOCK_TAGS]
    if node.tag in BLOCK_TAGS and node.text_len and not block_children:
        out.append(node)
        return
    for child in node.children:
        _leaf_blocks(child, out)


def _xpath_from_body(node: _Node) -> str:
    """crengine-style path below <body>: a tag gets [n] only when it has same-name siblings."""
    parts = []
    while node is not None and node.tag != "body":
        parent = node.parent
        same = [c for c in parent.children if c.tag == node.tag]
        parts.append(f"{node.tag}[{same.index(node) + 1}]" if len(same) > 1 else node.tag)
        node = parent
    return "/".join(reversed(parts))


@functools.lru_cache(maxsize=64)
def _spine(path: str, mtime: float) -> tuple[tuple[str, int], ...]:
    """((zip path, uncompressed size), ...) for the book's spine documents."""
    with Epub(Path(path)) as book:
        sizes = {info.filename: info.file_size for info in book.zip.infolist()}
        return tuple((href, sizes.get(href, 0)) for href in book.spine())


def spine_info(path: Path) -> tuple[tuple[str, int], ...]:
    return _spine(str(path), path.stat().st_mtime)


def _chapter_bounds(spine, index: int) -> tuple[float, float]:
    total = sum(size for _, size in spine) or 1
    start = sum(size for _, size in spine[:index]) / total
    return start, start + spine[index][1] / total


def _chapter_index(spine, source: str) -> int | None:
    """Match the Kobo's Location.Source ("OEBPS/Text/ch1.xhtml" or "4934!OEBPS!ch1.xhtml")."""
    if not source:
        return None
    source = re.sub(r"^\d+!", "", source).replace("!", "/").lstrip("/")
    source = source.split("#")[0]
    for i, (href, _) in enumerate(spine):
        if href == source or href.endswith("/" + source) or source.endswith("/" + href):
            return i
    name = source.rsplit("/", 1)[-1]
    for i, (href, _) in enumerate(spine):
        if href.rsplit("/", 1)[-1] == name:
            return i
    return None


def kobo_to_koreader(path: Path, bookmark: dict) -> tuple[str | None, float | None]:
    """Kobo CurrentBookmark -> (xpointer, fraction 0..1)."""
    percent = bookmark.get("ProgressPercent")
    fraction = None if percent is None else max(0.0, min(1.0, float(percent) / 100.0))
    try:
        spine = spine_info(path)
    except Exception:
        return None, fraction
    location = bookmark.get("Location") or {}
    index = _chapter_index(spine, location.get("Source") or "")
    if index is None:
        if fraction is None:
            return None, None
        # No usable chapter: pick the one containing the percentage.
        index = 0
        for i in range(len(spine)):
            start, end = _chapter_bounds(spine, i)
            if start <= fraction < end:
                index = i
                break
    start, end = _chapter_bounds(spine, index)
    within = bookmark.get("ContentSourceProgressPercent")
    if within:
        within = float(within) / 100.0
    elif fraction is not None and end > start and start <= fraction <= end:
        within = (fraction - start) / (end - start)
    else:
        within = 0.0
    if fraction is None:
        fraction = start + (end - start) * within
    xpointer = f"/body/DocFragment[{index + 1}]/body"
    if within > 0.01:
        try:
            with Epub(path) as book:
                builder = _TreeBuilder()
                builder.feed(book.zip.read(spine[index][0]).decode("utf-8", "replace"))
            body = _body(builder.root)
            blocks: list[_Node] = []
            if body is not None:
                _leaf_blocks(body, blocks)
            total = sum(b.text_len for b in blocks)
            if blocks and total:
                target, running = within * total, 0
                chosen = blocks[-1]
                for block in blocks:
                    if running + block.text_len > target:
                        chosen = block
                        break
                    running += block.text_len
                xpointer = f"/body/DocFragment[{index + 1}]/body/{_xpath_from_body(chosen)}"
        except Exception:
            pass
    return xpointer, fraction


def koreader_to_kobo(path: Path, xpointer: str | None, fraction: float | None) -> dict:
    """KOReader progress -> Kobo CurrentBookmark fields (without timestamps)."""
    bookmark: dict = {}
    if fraction is not None:
        bookmark["ProgressPercent"] = int(round(max(0.0, min(1.0, fraction)) * 100))
    try:
        spine = spine_info(path)
    except Exception:
        return bookmark
    index = None
    match = _DOCFRAGMENT.search(xpointer or "")
    if match:
        index = int(match.group(1)) - 1
    if (index is None or not 0 <= index < len(spine)) and fraction is not None:
        for i in range(len(spine)):
            start, end = _chapter_bounds(spine, i)
            if start <= fraction < end:
                index = i
                break
    if index is None or not 0 <= index < len(spine):
        return bookmark
    start, end = _chapter_bounds(spine, index)
    within = 0
    if fraction is not None and end > start:
        within = int(round(max(0.0, min(1.0, (fraction - start) / (end - start))) * 100))
    bookmark["ContentSourceProgressPercent"] = within
    bookmark["Location"] = {"Value": "kobo.1.1", "Type": "KoboSpan", "Source": spine[index][0]}
    return bookmark
