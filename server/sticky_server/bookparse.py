"""Turn an uploaded book (PDF with a text layer, EPUB, .txt or .md) into clean blocks of text.

A book becomes a list of blocks: ``{"h": ["Chapter One", "The Pond"]}`` for a chapter heading (each
starts a new page in the reader) and ``{"p": "text"}`` for a paragraph. Whitespace is collapsed,
line-end hyphens are joined, and headers and footers repeated on most PDF pages are dropped.
"""

from __future__ import annotations

import io
import posixpath
import re
import statistics
import unicodedata
import zipfile
from collections import Counter
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any
from xml.etree import ElementTree as ET

Block = dict[str, Any]


class BookError(ValueError):
    """Something a person can fix: shown to them as is."""


LIGATURES = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st",
             "ﬆ": "st"}
_LIG_RE = re.compile("|".join(LIGATURES))
_WS = re.compile(r"\s+")


def clean(text: str) -> str:
    """One line of text: ligatures split, soft hyphens and control characters dropped, spaces collapsed."""
    text = _LIG_RE.sub(lambda m: LIGATURES[m.group(0)], text)
    text = text.replace("­", "").replace("​", "").replace("﻿", "")
    text = "".join(c for c in text if c in "\t\n" or unicodedata.category(c)[0] != "C")
    return _WS.sub(" ", text).strip()


def join_lines(lines: list[str]) -> str:
    """Join the lines of one paragraph, mending words hyphenated at a line end ("pon-" + "der")."""
    out = ""
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if out.endswith(("-", "\u2010", "\u00ad")) and len(out) > 1 and out[-2].isalpha() and line[0].islower():
            out = out[:-1] + line
        else:
            out = f"{out} {line}" if out else line
    return clean(out)


def _is_scene_break(p: str) -> bool:
    return bool(re.fullmatch(r"[*•·~#\s-]{1,12}", p)) and any(c in p for c in "*•·~#")


SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "nor", "of", "on", "or", "the", "to",
               "up", "with", "from", "into"}


def title_case(s: str) -> str:
    """'WHERE I LIVED, AND WHAT I LIVED FOR' -> 'Where I Lived, and What I Lived For'. Mixed case is kept."""
    letters = [c for c in s if c.isalpha()]
    if len(letters) < 4 or not all(c.isupper() for c in letters):
        return s
    words = s.lower().split(" ")
    out = []
    for i, w in enumerate(words):
        bare = w.strip(".,;:!?()\"'\u2018\u2019\u201c\u201d")
        roman = bool(re.fullmatch(r"[ivxlc]+", bare)) and bare not in ("i", "civil", "vix")
        if roman:
            out.append(w.upper())
        elif 0 < i < len(words) - 1 and bare in SMALL_WORDS and not out[-1].endswith((":", ".")):
            out.append(w)
        else:
            out.append(re.sub(r"[a-z]", lambda m: m.group(0).upper(), w, count=1))
    return " ".join(out)


def finish(blocks: list[Block]) -> list[Block]:
    """Drop empties, merge headings that follow each other, mark scene breaks."""
    out: list[Block] = []
    for b in blocks:
        if "h" in b:
            lines = [title_case(clean(x)) for x in b["h"] if clean(x)]
            if not lines:
                continue
            if out and "h" in out[-1] and len(out[-1]["h"]) < 3:
                out[-1]["h"].extend(lines)
            else:
                out.append({"h": lines})
        else:
            p = clean(b.get("p", ""))
            if not p:
                continue
            out.append({"s": "* * *"} if _is_scene_break(p) else {"p": p})
    while out and "h" in out[-1]:  # a heading with nothing after it
        out.pop()
    return out


# ---- plain text and markdown ---------------------------------------------------------
_CHAPTER = re.compile(r"^(chapter|book|part|volume|letter|act|canto)\b[\s\w.:,'’-]{0,60}$", re.I)
_ROMAN = re.compile(r"^[IVXLC]{1,7}\.?$")
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_EMPH = re.compile(r"(\*{1,3}|_{1,3})(\S(?:.*?\S)?)\1")


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def parse_text(data: bytes, markdown: bool = False) -> tuple[dict[str, str], list[Block]]:
    text = _decode(data).replace("\r\n", "\n").replace("\r", "\n")
    meta: dict[str, str] = {}
    # Project Gutenberg: keep what is between the START and END markers, read Title/Author above it.
    start = re.search(r"^\*\*\* ?START OF (THE|THIS) PROJECT GUTENBERG.*$", text, re.M | re.I)
    if start:
        head = text[: start.start()]
        text = text[start.end():]
        end = re.search(r"^\*\*\* ?END OF (THE|THIS) PROJECT GUTENBERG", text, re.M | re.I)
        if end:
            text = text[: end.start()]
    else:
        head = "\n".join(text.split("\n")[:12])
    for key in ("title", "author"):
        m = re.search(rf"^{key}:\s*(.+)$", head, re.M | re.I)
        if m:
            meta[key] = clean(m.group(1))
    if not start and meta:  # a small "Title: / Author:" header at the top of a plain file
        lines = text.split("\n")
        while lines and (not lines[0].strip() or re.match(r"^(title|author):", lines[0], re.I)):
            lines.pop(0)
        text = "\n".join(lines)

    blocks: list[Block] = []
    for chunk in re.split(r"\n\s*\n", text):
        lines = [ln for ln in chunk.split("\n") if ln.strip()]
        if not lines:
            continue
        if markdown:
            m = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", lines[0])
            if m:
                level, title = len(m.group(1)), _md_inline(m.group(2))
                if level == 1 and not meta.get("title") and not blocks:
                    meta["title"] = clean(title)
                elif level <= 2:
                    blocks.append({"h": [title]})
                else:
                    blocks.append({"p": title})
                lines = lines[1:]
                if not lines:
                    continue
            lines = [_md_inline(re.sub(r"^\s*(>|[-*+]\s|\d+\.\s)\s*", "", ln)) for ln in lines]
        else:
            lines = [re.sub(r"(?<!\w)_(\S(?:.*?\S)?)_(?!\w)", r"\1", ln) for ln in lines]
        if len(lines) == 1 and _looks_like_heading(lines[0].strip()):
            blocks.append({"h": [lines[0].strip()]})
        else:
            blocks.append({"p": join_lines(lines)})
    return meta, finish(blocks)


def _md_inline(s: str) -> str:
    s = _MD_LINK.sub(r"\1", s)
    s = _MD_EMPH.sub(r"\2", s)
    return s.replace("`", "")


def _looks_like_heading(line: str) -> bool:
    if len(line) > 70:
        return False
    if _CHAPTER.match(line) or _ROMAN.match(line):
        return True
    letters = [c for c in line if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters) and not line.endswith((".", ",", ";"))


# ---- EPUB ---------------------------------------------------------------------------
BLOCK_TAGS = {"p", "div", "li", "blockquote", "br", "tr", "dt", "dd", "pre", "section", "article", "hr",
              "figcaption", "table", "ul", "ol", "aside", "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6"}
SKIP_TAGS = {"script", "style", "head", "title", "svg", "math", "nav", "rt", "rp"}


class _HtmlBlocks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[Block] = []
        self.buf: list[str] = []
        self.skip = 0
        self.heading: int | None = None

    def _flush(self) -> None:
        text = clean("".join(self.buf))
        self.buf = []
        if not text:
            return
        if self.heading is not None and self.heading <= 2:
            self.blocks.append({"h": [text]})
        else:
            self.blocks.append({"p": text})

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in SKIP_TAGS:
            self.skip += 1
            return
        if tag in BLOCK_TAGS:
            self._flush()
            if tag[0] == "h" and tag[1:].isdigit():
                self.heading = int(tag[1])
            if tag == "hr":
                self.blocks.append({"p": "* * *"})

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        if tag in ("br", "hr"):
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
            return
        if tag in BLOCK_TAGS:
            self._flush()
            if tag[0] == "h" and tag[1:].isdigit():
                self.heading = None

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.buf.append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def html_blocks(html: str) -> list[Block]:
    p = _HtmlBlocks()
    p.feed(html)
    p.close()
    return p.blocks


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_epub(data: bytes) -> tuple[dict[str, str], list[Block]]:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        container = ET.fromstring(z.read("META-INF/container.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
        raise BookError("This EPUB could not be opened.") from exc
    root = next((el.get("full-path") for el in container.iter() if _local(el.tag) == "rootfile"), None)
    if not root:
        raise BookError("This EPUB has no table of contents (OPF).")
    try:
        opf = ET.fromstring(z.read(root))
    except (KeyError, ET.ParseError) as exc:
        raise BookError("This EPUB could not be opened.") from exc
    base = posixpath.dirname(root)
    meta: dict[str, str] = {}
    manifest: dict[str, str] = {}
    spine: list[str] = []
    for el in opf.iter():
        name = _local(el.tag)
        if name == "title" and "title" not in meta and (el.text or "").strip():
            meta["title"] = clean(el.text or "")
        elif name == "creator" and "author" not in meta and (el.text or "").strip():
            meta["author"] = clean(el.text or "")
        elif name == "item" and el.get("id") and el.get("href"):
            if "html" in (el.get("media-type") or "") or el.get("href", "").endswith((".xhtml", ".html", ".htm")):
                manifest[el.get("id")] = el.get("href")
        elif name == "itemref" and el.get("linear", "yes") != "no":
            spine.append(el.get("idref", ""))
    blocks: list[Block] = []
    for idref in spine:
        href = manifest.get(idref)
        if not href:
            continue
        path = posixpath.normpath(posixpath.join(base, href.split("#")[0]))
        try:
            raw = z.read(str(PurePosixPath(path)))
        except KeyError:
            continue
        blocks.extend(html_blocks(_decode(raw)))
    blocks = finish(blocks)
    if not any("p" in b for b in blocks):
        raise BookError("This EPUB has no text to read.")
    return meta, blocks


# ---- PDF ----------------------------------------------------------------------------
NO_TEXT = "This PDF has no text (scanned). Try an EPUB."


def _norm_furniture(line: str) -> str:
    return re.sub(r"\d+", "#", line.strip().lower())


def pdf_has_text(data: bytes, sample: int = 8) -> None:
    """Quick check on the first pages, so a scanned PDF is refused before any slow work."""
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as exc:  # noqa: BLE001 - any failure here means we cannot read it
                raise BookError("This PDF is locked with a password.") from exc
        n = len(reader.pages)
        if n == 0:
            raise BookError("This PDF has no pages.")
        idx = sorted({min(n - 1, int(i * n / sample)) for i in range(sample)})
        chars = sum(len((reader.pages[i].extract_text() or "").strip()) for i in idx)
    except BookError:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        raise BookError("This PDF could not be opened.") from exc
    if chars < 40 * len(idx) * 0.25:
        raise BookError(NO_TEXT)


def parse_pdf(data: bytes, progress=None) -> tuple[dict[str, str], list[Block]]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        reader.decrypt("")
    meta: dict[str, str] = {}
    info = reader.metadata or {}
    title = re.sub(r"^Microsoft (Word|PowerPoint) - ", "", clean(str(info.get("/Title") or "")))
    if title and not re.match(r"^(about:|untitled|document\d*$)", title, re.I) and \
            not re.search(r"\.(docx?|pdf|txt|indd|tex)$", title, re.I):
        meta["title"] = title
    if info.get("/Author") and clean(str(info.get("/Author"))):
        meta["author"] = clean(str(info["/Author"]))
    pages: list[list[str]] = []
    n = len(reader.pages)
    for i, page in enumerate(reader.pages):
        text = page.extract_text() or ""
        pages.append([ln.rstrip() for ln in text.replace("\r", "\n").split("\n")])
        if progress and i % 10 == 0:
            progress(i / max(1, n))
    if sum(len("".join(p).strip()) for p in pages) < 40 * max(1, n) * 0.25:
        raise BookError(NO_TEXT)

    # Running headers and footers: a line at the top or bottom of most pages (digits ignored).
    edges = Counter()
    for p in pages:
        lines = [ln for ln in p if ln.strip()]
        for ln in set(lines[:2] + lines[-2:]):
            edges[_norm_furniture(ln)] += 1
    furniture = {k for k, c in edges.items() if len(pages) >= 4 and c >= 0.4 * len(pages)}

    all_lines: list[str] = []
    for p in pages:
        lines = [ln for ln in p if ln.strip()]
        keep = []
        for j, ln in enumerate(lines):
            edge = j < 2 or j >= len(lines) - 2
            if edge and (_norm_furniture(ln) in furniture or re.fullmatch(r"\s*[-–]?\s*\d{1,4}\s*[-–]?\s*", ln)):
                continue
            keep.append(ln)
        all_lines.extend(keep)
        all_lines.append("")  # page end: may or may not end a paragraph

    lengths = [len(ln.strip()) for ln in all_lines if len(ln.strip()) > 20]
    typical = statistics.median(lengths) if lengths else 60
    blocks: list[Block] = []
    para: list[str] = []
    for ln in all_lines:
        s = ln.strip()
        if not s:
            # A page break only ends the paragraph when the last line looked like an ending.
            if para and para[-1].rstrip().endswith((".", "!", "?", "”", '"', ":")) and \
                    len(para[-1].strip()) < typical * 0.85:
                blocks.append({"p": join_lines(para)})
                para = []
            continue
        if not para and len(s) < typical * 0.6 and len(s.split()) <= 8 and s[0].isupper() and \
                not s.endswith((".", ",", ";", "!", "?", ":", "\u201d", '"')):
            blocks.append({"h": [s]})  # a short title line standing alone before a paragraph
            continue
        para.append(s)
        if len(s) < typical * 0.75 and s.endswith((".", "!", "?", "”", '"', ":", "’")):
            blocks.append({"p": join_lines(para)})
            para = []
    if para:
        blocks.append({"p": join_lines(para)})
    out = []
    for b in blocks:
        p = b.get("p", "")
        out.append({"h": [p]} if p and _CHAPTER.match(p) and len(p) < 60 else b)
    return meta, finish(out)


def parse(kind: str, data: bytes, progress=None) -> tuple[dict[str, str], list[Block]]:
    if kind == "pdf":
        return parse_pdf(data, progress)
    if kind == "epub":
        return parse_epub(data)
    return parse_text(data, markdown=kind == "md")
