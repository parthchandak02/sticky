"""Books for the reader: parsing each format, pages that fit exactly, page turns, progress, the API."""

import io
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sticky_server import booklayout as bl
from sticky_server import bookparse
from sticky_server.books import Books, frame_ctx
from sticky_server.bookparse import BookError

REPO = Path(__file__).resolve().parents[1]
WALDEN = (REPO / "screens" / "demo" / "walden.txt").read_bytes()


# ---- fixtures: tiny books built here ------------------------------------------------------
def make_pdf(pages: list[list[str]]) -> bytes:
    """A minimal, valid PDF: one Helvetica text line per entry. An empty page list draws a box only."""
    objs: list[bytes] = []
    kids = []
    font_id = 3
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(b"")  # pages tree, filled below
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for lines in pages:
        if lines:
            ops = ["BT /F1 11 Tf 14 TL 60 760 Td"]
            for ln in lines:
                esc = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                ops.append(f"({esc}) Tj T*")
            ops.append("ET")
        else:
            ops = ["0.5 g 40 40 500 700 re f"]  # a "scan": paint, no text
        stream = "\n".join(ops).encode("latin-1")
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content_id = len(objs)
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
                    b"/Resources << /Font << /F1 %d 0 R >> >> >>" % (content_id, font_id))
        kids.append(len(objs))
    objs[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % k for k in kids), len(kids))
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref))
    return out.getvalue()


def make_epub(chapters: list[tuple[str, list[str]]], title="A Small Book", author="A. Writer") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>""")
        items, refs = [], []
        for i, (head, paras) in enumerate(chapters):
            body = "".join(f"<p>{p}</p>" for p in paras)
            z.writestr(f"OEBPS/text/ch{i}.xhtml", f"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title><style>p{{margin:0}}</style></head>
<body><h2>{head}</h2>{body}<script>var x = 1;</script></body></html>""")
            items.append(f'<item id="c{i}" href="text/ch{i}.xhtml" media-type="application/xhtml+xml"/>')
            refs.append(f'<itemref idref="c{i}"/>')
        refs.reverse()  # spine order is not file order: the reader must follow the spine
        z.writestr("OEBPS/content.opf", f"""<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{title}</dc:title><dc:creator>{author}</dc:creator></metadata>
<manifest>{''.join(items)}</manifest><spine>{''.join(refs)}</spine></package>""")
    return buf.getvalue()


LOREM = ("Every page is measured with the reader's own font before it is drawn, so nothing on the glass "
         "is cut short, and a long word such as incomprehensibilities still finds its line. ")


# ---- parsing --------------------------------------------------------------------------------
def test_txt_gutenberg_header_headings_and_hyphens():
    meta, blocks = bookparse.parse("txt", WALDEN)
    assert meta == {"title": "Walden", "author": "Henry David Thoreau"}
    heads = [b["h"] for b in blocks if "h" in b]
    assert heads == [["Economy"], ["Where I Lived, and What I Lived For"]]
    assert blocks[1]["p"].startswith("When I wrote the following pages") and "\n" not in blocks[1]["p"]
    _, blocks = bookparse.parse("txt", b"The pond was deep and the morn-\ning was still.\n\n* * *\n\nNext.")
    assert blocks[0] == {"p": "The pond was deep and the morning was still."} and blocks[1] == {"s": "* * *"}


def test_markdown():
    meta, blocks = bookparse.parse("md", b"# My Notes\n\n## First\n\nSome *soft* text with a [link](http://x).\n")
    assert meta["title"] == "My Notes"
    assert blocks == [{"h": ["First"]}, {"p": "Some soft text with a link."}]


def test_epub_follows_spine_and_keeps_headings():
    data = make_epub([("Chapter One", ["First para.", "Second &amp; last."]), ("Chapter Two", ["Later."])])
    meta, blocks = bookparse.parse("epub", data)
    assert meta == {"title": "A Small Book", "author": "A. Writer"}
    # spine was reversed, so chapter two comes first; scripts and styles are dropped
    assert blocks == [{"h": ["Chapter Two"]}, {"p": "Later."}, {"h": ["Chapter One"]}, {"p": "First para."},
                      {"p": "Second & last."}]


def test_pdf_text_furniture_and_hyphenation():
    pages = []
    words = ["pond", "heron", "maple", "lantern", "harbour"]
    for n, w in enumerate(words, 1):
        pages.append(["THE SMALL BOOK", f"The {w} was there when we came, and the sentence carries on with-",
                      f"out a break across the line, as books do, past the {w}.", f"Then the {w} slept.", str(n)])
    meta, blocks = bookparse.parse("pdf", make_pdf(pages))
    text = " ".join(b.get("p", "") for b in blocks)
    assert "THE SMALL BOOK" not in text  # running header on every page
    assert "without a break" in text  # line-end hyphen mended
    assert not any(b.get("p", "").strip().isdigit() for b in blocks)  # page numbers gone
    assert "The maple was there" in text and "Then the lantern slept." in text


def test_scanned_pdf_is_refused(tmp_path):
    with pytest.raises(BookError, match=r"This PDF has no text \(scanned\)\. Try an EPUB\."):
        Books(tmp_path).add("scan.pdf", make_pdf([[], [], []]))
    assert not [d for d in tmp_path.iterdir() if d.is_dir()]  # nothing left behind


def test_bad_uploads(tmp_path):
    b = Books(tmp_path)
    with pytest.raises(BookError, match="PDF, an EPUB"):
        b.add("x.exe", b"MZ" * 100)
    with pytest.raises(BookError, match="not a PDF"):
        b.add("x.pdf", b"hello there, not a pdf at all")
    with pytest.raises(BookError, match="could not be opened"):
        b.add("x.epub", b"PK" + b"\0" * 100)
    with pytest.raises(BookError, match="over 50 MB"):
        b.add("big.txt", b"a" * (50 * 1024 * 1024 + 1))


# ---- pagination ---------------------------------------------------------------------------
@pytest.mark.parametrize("orient", ["landscape", "portrait"])
def test_pages_never_overflow(orient):
    L = bl.LAYOUTS[orient]
    long_word = "https://example.com/" + "averyveryverylongpathsegment" * 6
    blocks = [{"h": ["A Chapter With a Title Long Enough to Need Two Lines on the Narrow Page"]},
              {"p": LOREM * 30}, {"p": long_word + " " + LOREM}, {"s": "* * *"}, {"p": "Short."},
              {"h": ["Two"]}, {"p": "One line."}, {"p": LOREM * 9}]
    _, walden = bookparse.parse("txt", WALDEN)
    P = bl.paginate(blocks + walden, L)
    assert bl.check_fits(P, L) == []
    m = bl.body_measure(L)
    for page in P["pages"]:
        slots = sum(bl.row_slots(r) for r in page["rows"])
        assert slots <= L.lines
        for r in page["rows"]:
            if r["t"] == "l":
                room = L.col - (bl.drop_box(L, r["d"]) if r.get("d") else r.get("dp", 0)) - (L.indent if r.get("i") else 0)
                assert bl.line_width(r["w"], m, L, r["j"]) <= room + 0.01
    # every word is on some page, in order
    words = [w for p in P["pages"] for r in p["rows"] if r["t"] == "l" for w in r["w"]]
    assert len(words) >= sum(len(b.get("p", "").split()) for b in blocks + walden)
    # a chapter title always starts a page
    assert [p["rows"][0]["t"] for p in P["pages"] if any(r["t"] == "h" for r in p["rows"])] == ["h"] * 4


def test_big_book_is_quick():
    import time

    _, walden = bookparse.parse("txt", WALDEN)
    blocks = walden * 80  # ~75k words, a 300-page paperback
    t = time.time()
    P = bl.paginate(blocks, bl.LAYOUTS["landscape"])
    assert time.time() - t < 8 and len(P["pages"]) > 300


# ---- the store, page turns, progress ----------------------------------------------------------
def test_turn_pages_progress_and_delete(tmp_path):
    b = Books(tmp_path)
    m = b.add("walden.txt", WALDEN)
    assert m["status"] == "ready" and m["title"] == "Walden" and m["pages"] > 3
    assert b.current_id() == m["id"]  # a new book opens on the reader
    assert b.handle_action("reader", "page:prev") == {"next": "reader", "refresh": "auto"}
    assert b.meta(m["id"])["page"] == 1  # cannot go before the first page
    for _ in range(3):
        b.handle_action("reader", "page:next")
    assert b.meta(m["id"])["page"] == 4
    for _ in range(50):
        b.handle_action("reader", "page:next")
    assert b.meta(m["id"])["page"] == m["pages"]  # stops on the last page
    b.handle_action("reader", "page:prev")
    assert b.meta(m["id"])["page"] == m["pages"] - 1
    # progress is on disk and survives a restart
    again = Books(tmp_path)
    assert again.meta(m["id"])["page"] == m["pages"] - 1 and again.current_id() == m["id"]
    # turning the device keeps the place: the portrait page holds the same words
    land_at = tuple(again.pages(m["id"], "landscape")["pages"][m["pages"] - 2]["at"])
    pi = again.page_index(m["id"], "portrait")
    pp = again.pages(m["id"], "portrait")["pages"]
    assert tuple(pp[pi]["at"]) <= land_at and (pi + 1 == len(pp) or tuple(pp[pi + 1]["at"]) > land_at)
    assert b.handle_action("library", f"book:delete:{m['id']}") == {"next": "library", "refresh": "full"}
    assert b.list() == [] and b.current_id() is None


def test_actions_left_for_others(tmp_path):
    b = Books(tmp_path)
    assert b.handle_action("settings_pages", "page:toggle:reader") is None
    assert b.handle_action("board", "allow:x") is None
    assert b.handle_action("reader", "open:library") == {"next": "library", "refresh": "full"}
    assert b.handle_action("library", "book:open:0123456789") == {"next": "library", "refresh": "full"}
    assert b.handle_action("library", "book:delete:../../etc") == {"next": "library", "refresh": "full"}


def test_frames_context(tmp_path):
    b = Books(tmp_path)
    ctx: dict = {}
    assert frame_ctx(b, "reader", ctx, "landscape", "https://x.example/m/book?k=1") is False
    assert ctx["book"] is None and ctx["qr"].startswith("<svg")
    first = b.add("a.epub", make_epub([("One", [LOREM * 4])]))
    second = b.add("walden.txt", WALDEN)
    ctx = {}
    assert frame_ctx(b, "reader", ctx, "portrait") is True
    assert ctx["book"]["title"] == "Walden" and ctx["book"]["page"] == 1 and ctx["book"]["rows"][0]["t"] == "h"
    b.handle_action("library", f"book:open:{first['id']}")
    ctx = {}
    frame_ctx(b, "library", ctx, None)
    assert [x["id"] for x in ctx["books"]] == [first["id"], second["id"]] and ctx["books"][0]["current"]


# ---- HTTP -------------------------------------------------------------------------------------
@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("STICKY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STICKY_TOKEN", "t")
    monkeypatch.setenv("STICKY_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("STICKY_CCUSAGE_CMD", "true")
    for mod in [m for m in sys.modules if m.startswith("sticky_server")]:
        del sys.modules[mod]
    from sticky_server import app as appmod

    with TestClient(appmod.app) as c:
        c.appmod = appmod
        yield c


def test_api_upload_list_delete_and_auth(client):
    tok = {"X-Sticky-Token": "t"}
    assert client.get("/api/books").status_code == 401
    r = client.post("/api/books", files={"file": ("walden.txt", WALDEN, "text/plain")}, headers=tok).json()
    assert r["title"] == "Walden" and r["pages"] > 3 and len(r["id"]) == 10
    key = client.appmod.prefs.phone_key
    listing = client.get(f"/api/books?k={key}").json()  # the phone key works too
    assert listing == [{"id": r["id"], "title": "Walden", "author": "Henry David Thoreau", "pages": r["pages"],
                        "page": 1, "status": "ready"}]
    client.cookies.set("sticky_k", key)
    assert client.get(f"/api/books/{r['id']}").json()["title"] == "Walden"
    client.cookies.clear()
    bad = client.post("/api/books", files={"file": ("scan.pdf", make_pdf([[]]), "application/pdf")}, headers=tok)
    assert bad.json() == {"error": "This PDF has no text (scanned). Try an EPUB."}
    act = client.post("/api/action", json={"frame": "reader", "action": "page:next"}, headers=tok).json()
    assert act == {"next": "reader", "refresh": "auto"}
    assert client.get(f"/api/books/{r['id']}", headers=tok).json()["page"] == 2
    assert client.delete(f"/api/books/{r['id']}", headers=tok).json() == {"ok": True}
    assert client.get(f"/api/books/{r['id']}", headers=tok).status_code == 404
    assert client.get("/api/books", headers={"X-Sticky-Token": "t", "Cookie": "sticky_k=wrong"}).json() == []
