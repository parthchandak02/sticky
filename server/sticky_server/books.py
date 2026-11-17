"""Books for the reader: upload, store, paginate, turn pages, keep progress.

Each book lives in ``<books_dir>/<id>/``: ``original.<ext>`` (the upload), ``meta.json``
``{id, title, author, added, pages, page, pos, status, ...}``, ``text.json`` (clean blocks, see
bookparse) and ``pages-<layout>.json`` (pre-broken lines per page, see booklayout). Progress is kept
as a position in the text (block, word), so the place survives turning the device or a new layout.
``<books_dir>/library.json`` remembers which book is open.
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
import uuid
from bisect import bisect_right
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, UploadFile

from . import booklayout, bookparse
from .bookparse import BookError

MAX_BYTES = 50 * 1024 * 1024
KINDS = {".pdf": "pdf", ".epub": "epub", ".txt": "txt", ".text": "txt", ".md": "md", ".markdown": "md"}
WORDS_PER_MINUTE = 230
_ID = re.compile(r"^[a-f0-9]{10}$")


def _title_from_name(name: str) -> str:
    stem = Path(name).stem
    stem = re.sub(r"[_\-.]+", " ", stem).strip()
    return stem[:80] or "Untitled"


def _cap_offset(L: booklayout.Layout) -> int:
    """Drop cap top, relative to its line, so the cap sits on the second line's baseline."""
    asc, desc = booklayout._font(1000, 400, 14).getmetrics()
    asc, desc = asc / 1000, desc / 1000

    def base(line_h: float, size: float) -> float:
        return (line_h - (asc + desc) * size) / 2 + asc * size

    return round(L.line + base(L.line, L.size) - base(L.drop_size, L.drop_size))


class Books:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._pages: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._jobs: dict[str, threading.Thread] = {}
        self.orient = "landscape"  # the layout last shown, so a page turn moves through what is on screen

    # ---- files ------------------------------------------------------------------------
    def _dir(self, book_id: str) -> Path:
        if not _ID.match(book_id or ""):
            raise KeyError(book_id)
        return self.root / book_id

    def _read(self, path: Path, default: Any = None) -> Any:
        try:
            return json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    def _write(self, path: Path, data: Any) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        tmp.replace(path)

    def meta(self, book_id: str) -> dict[str, Any] | None:
        try:
            return self._read(self._dir(book_id) / "meta.json")
        except KeyError:
            return None

    def _save_meta(self, book_id: str, **kw: Any) -> dict[str, Any]:
        with self._lock:
            m = self.meta(book_id) or {}
            m.update(kw)
            self._write(self._dir(book_id) / "meta.json", m)
            return m

    def _library(self) -> dict[str, Any]:
        return self._read(self.root / "library.json", {}) or {}

    def _set_library(self, **kw: Any) -> None:
        with self._lock:
            lib = self._library()
            lib.update(kw)
            self._write(self.root / "library.json", lib)

    # ---- the list -----------------------------------------------------------------------
    def list(self) -> list[dict[str, Any]]:
        out = []
        for d in self.root.iterdir() if self.root.is_dir() else []:
            if d.is_dir() and _ID.match(d.name):
                m = self._read(d / "meta.json")
                if m:
                    out.append(m)
        return sorted(out, key=lambda m: (m.get("opened") or m.get("added") or 0), reverse=True)

    def current_id(self) -> str | None:
        cur = self._library().get("current")
        if cur and (m := self.meta(cur)) and m.get("status") == "ready":
            return cur
        ready = [m for m in self.list() if m.get("status") == "ready"]
        return ready[0]["id"] if ready else None

    # ---- upload ---------------------------------------------------------------------------
    def add(self, filename: str, data: bytes, wait: float = 20.0) -> dict[str, Any]:
        """Store an upload and start reading it. Raises BookError with a message for the person.

        Extraction and pagination run in a thread; this waits up to `wait` seconds for them, so
        most books come back ready. A slow one comes back with status "processing" and progress.
        """
        ext = Path(filename or "").suffix.lower()
        kind = KINDS.get(ext)
        if not kind:
            raise BookError("Send a PDF, an EPUB, or a .txt or .md file.")
        if len(data) > MAX_BYTES:
            raise BookError(f"That file is over {MAX_BYTES // (1024 * 1024)} MB.")
        if len(data) < 16:
            raise BookError("That file is empty.")
        if kind == "pdf":
            if not data.startswith(b"%PDF"):
                raise BookError("That is not a PDF.")
            bookparse.pdf_has_text(data)
        if kind == "epub" and not data.startswith(b"PK"):
            raise BookError("That is not an EPUB.")
        book_id = uuid.uuid4().hex[:10]
        d = self.root / book_id
        d.mkdir(parents=True)
        (d / f"original{ext if kind != 'txt' else '.txt'}").write_bytes(data)
        self._save_meta(book_id, id=book_id, title=_title_from_name(filename), author="", added=time.time(),
                        kind=kind, pages=0, page=1, pos=[0, 0], status="processing", progress=0.0,
                        size=len(data))
        t = threading.Thread(target=self._process, args=(book_id, kind, data), daemon=True,
                             name=f"book-{book_id}")
        self._jobs[book_id] = t
        t.start()
        t.join(wait)
        m = self.meta(book_id) or {}
        if m.get("status") == "error":
            self.delete(book_id)
            raise BookError(m.get("error") or "That book could not be read.")
        return m

    def _process(self, book_id: str, kind: str, data: bytes) -> None:
        try:
            meta, blocks = bookparse.parse(kind, data, lambda f: self._save_meta(book_id, progress=round(f * 0.7, 2)))
            if not any("p" in b for b in blocks):
                raise BookError("There is no text in that file.")
            d = self._dir(book_id)
            self._write(d / "text.json", blocks)
            self._save_meta(book_id, progress=0.75, words=sum(len(b.get("p", "").split()) for b in blocks),
                            **{k: v for k, v in meta.items() if v})
            for i, L in enumerate(booklayout.LAYOUTS.values()):
                self._paginate(book_id, L, blocks)
                self._save_meta(book_id, progress=round(0.75 + 0.25 * (i + 1) / len(booklayout.LAYOUTS), 2))
            pages = len(self.pages(book_id, "landscape")["pages"])
            self._save_meta(book_id, pages=pages, status="ready", progress=1.0, opened=time.time())
            self._set_library(current=book_id)  # a new book opens on the reader
        except BookError as exc:
            if self.meta(book_id):
                self._save_meta(book_id, status="error", error=str(exc))
        except Exception as exc:  # noqa: BLE001 - a broken file must never take the server down
            if self.meta(book_id):
                self._save_meta(book_id, status="error", error=f"That book could not be read ({type(exc).__name__}).")
        finally:
            self._jobs.pop(book_id, None)

    def wait(self, book_id: str, timeout: float = 60) -> None:
        t = self._jobs.get(book_id)
        if t:
            t.join(timeout)

    # ---- pages ---------------------------------------------------------------------------------
    def _paginate(self, book_id: str, L: booklayout.Layout, blocks: list | None = None) -> dict[str, Any]:
        d = self._dir(book_id)
        if blocks is None:
            blocks = self._read(d / "text.json", [])
        P = booklayout.paginate(blocks, L)
        self._write(d / f"pages-{L.name}.json", P)
        with self._lock:
            self._pages[(book_id, L.name)] = P
            while len(self._pages) > 6:
                self._pages.popitem(last=False)
        return P

    def pages(self, book_id: str, orient: str = "landscape") -> dict[str, Any]:
        L = booklayout.LAYOUTS.get(orient, booklayout.LAYOUTS["landscape"])
        with self._lock:
            P = self._pages.get((book_id, L.name))
            if P and P.get("key") == L.key:
                self._pages.move_to_end((book_id, L.name))
                return P
        P = self._read(self._dir(book_id) / f"pages-{L.name}.json")
        if not P or P.get("key") != L.key:  # layout changed since: rebuild once, then cached
            return self._paginate(book_id, L)
        with self._lock:
            self._pages[(book_id, L.name)] = P
        return P

    def page_index(self, book_id: str, orient: str) -> int:
        """0-based page holding the saved position, in this layout."""
        m = self.meta(book_id) or {}
        P = self.pages(book_id, orient)
        starts = [tuple(p["at"]) for p in P["pages"]]
        pos = tuple(m.get("pos") or (0, 0))
        return max(0, bisect_right(starts, pos) - 1)

    def turn(self, book_id: str, step: int, orient: str | None = None) -> int:
        """Move by `step` pages (stops at the ends). Returns the new 0-based page."""
        orient = orient or self.orient
        P = self.pages(book_id, orient)
        i = min(max(0, self.page_index(book_id, orient) + step), len(P["pages"]) - 1)
        self.go(book_id, i, orient)
        return i

    def go(self, book_id: str, index: int, orient: str | None = None) -> None:
        orient = orient or self.orient
        P = self.pages(book_id, orient)
        index = min(max(0, index), len(P["pages"]) - 1)
        land = index if orient == "landscape" else None
        pos = P["pages"][index]["at"]
        if land is None:
            starts = [tuple(p["at"]) for p in self.pages(book_id, "landscape")["pages"]]
            land = max(0, bisect_right(starts, tuple(pos)) - 1)
        self._save_meta(book_id, pos=pos, page=land + 1, read_at=time.time())

    def open(self, book_id: str) -> None:
        if not self.meta(book_id):
            raise KeyError(book_id)
        self._save_meta(book_id, opened=time.time())
        self._set_library(current=book_id)

    def delete(self, book_id: str) -> bool:
        try:
            d = self._dir(book_id)
        except KeyError:
            return False
        if not d.is_dir():
            return False
        with self._lock:
            for key in [k for k in self._pages if k[0] == book_id]:
                del self._pages[key]
            shutil.rmtree(d, ignore_errors=True)
            if self._library().get("current") == book_id:
                self._set_library(current=None)
        return True

    # ---- device ----------------------------------------------------------------------------------
    def handle_action(self, frame: str, action: str) -> dict[str, Any] | None:
        """Reader and library actions; None for anything else (so other handlers get it)."""
        verb, _, arg = action.partition(":")
        if action in ("page:next", "page:prev"):
            cur = self.current_id()
            if cur:
                self.turn(cur, 1 if action == "page:next" else -1)
            return {"next": "reader", "refresh": "auto"}
        if action == "open:library":
            return {"next": "library", "refresh": "full"}
        if action == "open:reader":
            return {"next": "reader", "refresh": "full"}
        if verb == "book":
            what, _, book_id = arg.partition(":")
            if what == "open":
                if not self.meta(book_id):
                    return {"next": "library", "refresh": "full"}
                self.open(book_id)
                return {"next": "reader", "refresh": "full"}
            if what == "delete":
                self.delete(book_id)
                return {"next": "library", "refresh": "full"}
        return None

    def reader_ctx(self, orient: str = "landscape") -> dict[str, Any]:
        """Template context for the reader frame: the open book's page, or nothing (the invitation)."""
        orient = orient if orient in booklayout.LAYOUTS else "landscape"
        self.orient = orient
        cur = self.current_id()
        if not cur:
            return {"book": None, "has_books": bool(self.list())}
        L = booklayout.LAYOUTS[orient]
        m = self.meta(cur) or {}
        P = self.pages(cur, orient)
        i = self.page_index(cur, orient)
        page = P["pages"][i]
        n = len(P["pages"])
        cap_top, slot = 0, 0
        for r in page["rows"]:
            if r.get("d"):
                cap_top = slot * L.line + _cap_offset(L)
            slot += booklayout.row_slots(r)
        chapters = P["chapters"]
        ch = page.get("ch", -1)
        left = ""
        if 0 <= ch < len(chapters):
            end = chapters[ch + 1]["page"] if ch + 1 < len(chapters) else n
            words = sum(p.get("n", 0) for p in P["pages"][i + 1:end])
            mins = round(words / WORDS_PER_MINUTE)
            left = "last page of the chapter" if i + 1 >= end else (
                "under a minute left in chapter" if mins < 1 else f"{mins} min left in chapter")
        elif i + 1 >= n:
            left = "the end"
        return {"book": {"id": cur, "title": m.get("title", ""), "author": m.get("author", ""),
                         "chapter": chapters[ch]["title"] if 0 <= ch < len(chapters) else "",
                         "page": i + 1, "pages": n, "pct": round(100 * (i + 1) / n, 2), "left": left,
                         "rows": page["rows"], "L": L.css(), "cap_top": cap_top,
                         "opening": bool(page["rows"]) and page["rows"][0]["t"] == "h"},
                "has_books": True}

    def library_ctx(self, limit: int = 5) -> dict[str, Any]:
        cur = self.current_id()
        items = []
        all_books = self.list()
        for m in all_books[:limit]:
            pages = max(1, int(m.get("pages") or 1))
            page = int(m.get("page") or 1)
            items.append({"id": m["id"], "title": m.get("title", ""), "author": m.get("author", ""),
                          "status": m.get("status"), "page": page, "pages": pages,
                          "pct": round(100 * page / pages) if m.get("status") == "ready" else 0,
                          "current": m["id"] == cur})
        return {"books": items, "more": max(0, len(all_books) - limit)}


# ---- frames -------------------------------------------------------------------------------
def frame_ctx(books: Books, frame: str, ctx: dict[str, Any], orient: str | None, qr_link: str = "") -> bool:
    """Fill the reader or library context in place. Returns True when the frame renders portrait."""
    if frame not in ("reader", "library"):
        return False
    from . import qr

    ctx["qr"] = qr.svg(qr_link, 200) if qr_link else ""
    if frame == "library":
        ctx.update(books.library_ctx())
        if ctx["books"] and qr_link:
            ctx["qr"] = qr.svg(qr_link, 132)
        return False
    portrait = orient == "portrait"
    ctx.update(books.reader_ctx("portrait" if portrait else "landscape"))
    return portrait


# ---- HTTP -----------------------------------------------------------------------------------
def make_router(books: Books, guard: Callable) -> APIRouter:
    r = APIRouter(prefix="/api/books", dependencies=[Depends(guard)])

    def public(m: dict[str, Any]) -> dict[str, Any]:
        keep = ("id", "title", "author", "pages", "page", "status", "progress", "added", "error", "kind")
        return {k: m.get(k) for k in keep if k in m}

    @r.post("")
    async def upload(file: UploadFile) -> dict[str, Any]:
        data = await file.read(MAX_BYTES + 1)
        try:
            import anyio

            m = await anyio.to_thread.run_sync(lambda: books.add(file.filename or "", data))
        except BookError as exc:
            return {"error": str(exc)}
        out = {"id": m["id"], "title": m.get("title"), "pages": m.get("pages") or None}
        if m.get("status") != "ready":
            out.update(status=m.get("status"), progress=m.get("progress"))
        return out

    @r.get("")
    def listing() -> list[dict[str, Any]]:
        return [{k: m.get(k) for k in ("id", "title", "author", "pages", "page", "status")} for m in books.list()]

    @r.get("/{book_id}")
    def one(book_id: str) -> dict[str, Any]:
        m = books.meta(book_id)
        if not m:
            raise HTTPException(404, "no such book")
        return public(m)

    @r.delete("/{book_id}")
    def remove(book_id: str) -> dict[str, bool]:
        if not books.delete(book_id):
            raise HTTPException(404, "no such book")
        return {"ok": True}

    @r.post("/{book_id}/open")
    def open_book(book_id: str) -> dict[str, bool]:
        try:
            books.open(book_id)
        except KeyError as exc:
            raise HTTPException(404, "no such book") from exc
        return {"ok": True}

    return r
