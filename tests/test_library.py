import base64
import json
import zipfile

from library import metadata as md
from library import progress
from library.kobo import _decode_token, _encode_token
from library.scanner import scan_library
from library.store import LibraryStore

OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>The Test Book</dc:title>
    <dc:creator opf:role="aut" opf:file-as="Writer, Ada">Ada Writer</dc:creator>
    <dc:date>2019-03-04T00:00:00+00:00</dc:date>
    <dc:identifier opf:scheme="ISBN">978-0-00-000000-2</dc:identifier>
    <meta name="calibre:series" content="Tests"/>
    <meta name="calibre:series_index" content="2"/>
    <meta name="cover" content="cover-img"/>
  </metadata>
  <manifest>
    <item id="c1" href="Text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="c2" href="Text/ch2.xhtml" media-type="application/xhtml+xml"/>
    <item id="cover-img" href="Images/cover.jpg" media-type="image/jpeg"/>
  </manifest>
  <spine><itemref idref="c1"/><itemref idref="c2"/></spine>
</package>"""


def chapter(paragraphs):
    body = "".join(f"<p>{'word ' * 50}{i}</p>" for i in range(paragraphs))
    return f'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><div>{body}</div></body></html>'


def make_epub(path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                   "</rootfiles></container>")
        z.writestr("OEBPS/content.opf", OPF)
        z.writestr("OEBPS/Text/ch1.xhtml", chapter(10))
        z.writestr("OEBPS/Text/ch2.xhtml", chapter(10))
        z.writestr("OEBPS/Images/cover.jpg", b"\xff\xd8fakejpeg")


def test_koreader_hash_samples_offset_zero_first(tmp_path):
    path = tmp_path / "f.bin"
    path.write_bytes(bytes(range(256)) * 40)
    import hashlib

    expected = hashlib.md5()
    data = path.read_bytes()
    for offset in [0] + [1024 << (2 * i) for i in range(11)]:
        chunk = data[offset:offset + 1024]
        if not chunk:
            break
        expected.update(chunk)
    assert md.koreader_partial_md5(path) == expected.hexdigest()


def test_parse_opf_fields():
    meta = md.parse_opf(OPF.encode())
    assert meta["title"] == "The Test Book"
    assert meta["authors"] == ["Ada Writer"]
    assert meta["published"] == "2019-03-04"
    assert meta["series"] == "Tests" and meta["series_index"] == 2.0
    assert meta["isbn"] == "9780000000002"


def test_normalize_author():
    assert md.normalize_author("Corey, James S.A.") == "James S. A. Corey"
    assert md.normalize_author("James S.A. Corey") == "James S. A. Corey"


def test_sync_token_round_trip():
    assert _decode_token(_encode_token("abc.def")) == ("ours", "abc.def")
    booklore = "BOOKLORE." + base64.b64encode(json.dumps({"rawKoboSyncToken": "x.y"}).encode()).decode().rstrip("=")
    assert _decode_token(booklore) == ("booklore", "x.y")
    assert _decode_token(None) == ("none", None)
    assert _decode_token("store.token") == ("store", "store.token")


def test_scan_and_position_round_trip(tmp_path):
    root = tmp_path / "books"
    (root / "Ada Writer" / "The Test Book (2)").mkdir(parents=True)
    epub = root / "Ada Writer" / "The Test Book (2)" / "book.epub"
    make_epub(epub)
    store = LibraryStore(tmp_path / "lib.sqlite3")
    stats = scan_library(store, root)
    assert stats["added"] == 1
    book = store.books()[0]
    assert book["title"] == "The Test Book" and book["series_index"] == 2.0
    assert store.book_by_hash(md.koreader_partial_md5(epub))["id"] == book["id"]
    assert md.epub_cover(epub) == b"\xff\xd8fakejpeg"

    bookmark = progress.koreader_to_kobo(epub, "/body/DocFragment[2]/body/div/p[5]/text().0", 0.75)
    assert bookmark["Location"]["Source"] == "OEBPS/Text/ch2.xhtml"
    assert bookmark["ProgressPercent"] == 75
    xpointer, fraction = progress.kobo_to_koreader(epub, bookmark)
    assert xpointer.startswith("/body/DocFragment[2]/body/div/p[")
    assert abs(fraction - 0.75) < 1e-6

    # An empty walk must not wipe the library.
    for child in (root / "Ada Writer" / "The Test Book (2)").iterdir():
        child.unlink()
    try:
        scan_library(store, root)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("empty scan should refuse")
    assert len(store.books()) == 1
