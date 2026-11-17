"""Break a book into lines and pages that fit the reader exactly.

Text is measured with PIL on the same font file, size and variation axes that reader.html.j2 uses,
and every page is stored as pre-broken lines. The template draws each line on its own, so Chromium
never re-wraps anything: a justified line is a flex row of words with the space shared out, a last
line is set with normal spaces. Lines are chosen per paragraph to keep word spacing even (a small
Knuth-Plass style search, no hyphenation), then laid on pages with no lone first or last lines.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any

from PIL import ImageFont

from .config import ASSETS

FONT = ASSETS / "fonts" / "Newsreader-VF.ttf"
ALGO = 4  # bump when line breaking or pagination changes, so stored pages are rebuilt


@dataclass(frozen=True)
class Layout:
    name: str
    w: int
    h: int
    left: int        # text column x, px
    top: int         # first line top, px
    col: int         # column width, px
    lines: int       # line slots per page
    size: int        # body font size, px
    line: int        # line height, px
    wght: int = 400
    opsz: int = 14
    indent: int = 26          # paragraph indent, px
    head_size: int = 30       # chapter title size, px
    head_wght: int = 560
    head_slots: int = 2       # line slots one chapter title line takes
    head_gap: int = 0         # empty line slots after a chapter title
    drop_size: int = 62       # drop cap size, px (two lines tall)
    shrink: float = 0.75      # spaces may tighten to this much of a normal space

    @property
    def key(self) -> str:
        return hashlib.sha1(json.dumps([ALGO, asdict(self)]).encode()).hexdigest()[:12]

    def css(self) -> dict[str, Any]:
        return {**asdict(self), "space": round(space_width(self), 3), "drop_w": drop_box(self)}


LAYOUTS = {
    "landscape": Layout("landscape", 800, 480, left=76, top=58, col=648, lines=12, size=20, line=30,
                        drop_size=62),
    "portrait": Layout("portrait", 480, 800, left=36, top=62, col=408, lines=23, size=18, line=28, indent=22,
                       head_size=28, head_gap=1, drop_size=58),
}


@lru_cache(maxsize=16)
def _font(size: int, wght: int, opsz: int) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(FONT), size, layout_engine=ImageFont.Layout.RAQM)
    axes = {a["name"]: i for i, a in enumerate(f.get_variation_axes())}
    vals = [0.0] * len(axes)
    vals[axes[b"Weight"]] = wght
    vals[axes[b"Optical Size"]] = opsz
    f.set_variation_by_axes(vals)
    return f


class Measure:
    """Word widths in px, cached: a 400-page book has ~20k distinct words."""

    def __init__(self, size: int, wght: int, opsz: int):
        self.font = _font(size, wght, opsz)
        self.cache: dict[str, float] = {}

    def __call__(self, word: str) -> float:
        w = self.cache.get(word)
        if w is None:
            w = self.cache[word] = self.font.getlength(word)
        return w


def body_measure(L: Layout) -> Measure:
    return Measure(L.size, L.wght, L.opsz)


def space_width(L: Layout) -> float:
    return _font(L.size, L.wght, L.opsz).getlength(" ")


def drop_box(L: Layout, letter: str = "W") -> int:
    """Room the drop cap takes beside its two lines: the letter plus a gap. "W" is the widest."""
    f = _font(L.drop_size, 600, 72)
    return int(f.getlength(letter) + L.size * 0.4 + 0.999)


def row_slots(row: dict[str, Any]) -> int:
    return int(row.get("n", 1))


def heading_slots(L: Layout, lines: int) -> int:
    """A one-line title takes head_slots; each extra line adds its own line height, rounded up to the grid."""
    return L.head_slots + -(-(lines - 1) * heading_line(L) // L.line)


def heading_line(L: Layout) -> int:
    return round(L.head_size * 1.18)


# ---- one paragraph ------------------------------------------------------------------
def split_long(word: str, m: Measure, room: float) -> list[str]:
    """A token wider than the column (a long URL) is cut into pieces that fit."""
    if m(word) <= room:
        return [word]
    parts, cur = [], ""
    for ch in word:
        if cur and m(cur + ch) > room:
            parts.append(cur)
            cur = ch
        else:
            cur += ch
    return parts + ([cur] if cur else [])


def break_paragraph(words: list[str], m: Measure, L: Layout, widths_for_line) -> list[tuple[int, int]]:
    """Best breaks for one paragraph: [(start, end), ...] word ranges, one per line.

    Cost per line is the cube of how far its spaces stretch or shrink, so the search prefers even
    lines over a greedy fill. A line fits when its words plus tightened spaces fit the column;
    the paragraph's last line must fit with normal spaces and costs nothing.
    """
    n = len(words)
    sp = space_width(L)
    ww = [m(w) for w in words]
    K = 2  # line numbers past this all have the same width
    best: dict[tuple[int, int], tuple[float, int, int]] = {(0, 0): (0.0, -1, -1)}
    seen = {(0, 0)}
    i_states: dict[int, list[int]] = {0: [0]}
    final: tuple[float, tuple[int, int]] | None = None
    for i in range(n):
        for k in i_states.get(i, []):
            cost0 = best[(i, k)][0]
            room = widths_for_line(k)
            text = 0.0
            for j in range(i + 1, n + 1):
                text += ww[j - 1]
                gaps = j - i - 1
                natural = text + gaps * sp
                last = j == n
                fits = natural <= room if last else text + gaps * sp * L.shrink <= room
                if not fits and j > i + 1:
                    break
                if last:
                    c = 0.0
                elif gaps == 0:
                    c = 5000.0 * (1 + (room - text) / room)
                else:
                    r = (room - natural) / (gaps * sp)  # >0 stretch, <0 shrink
                    r = r / (1 - L.shrink) if r < 0 else r
                    c = 100.0 * abs(r) ** 3 + 10.0
                total = cost0 + c
                nk = min(k + 1, K)
                if last:
                    if final is None or total < final[0]:
                        final = (total, (i, k))
                    continue
                key = (j, nk)
                if key not in best or total < best[key][0]:
                    best[key] = (total, i, k)
                    if key not in seen:
                        seen.add(key)
                        i_states.setdefault(j, []).append(nk)
                if not fits:
                    break
    if final is None:  # cannot happen once long words are split, but stay safe: one word per line
        return [(i, i + 1) for i in range(n)]
    ranges = [(final[1][0], n)]
    i, k = final[1]
    while i > 0:
        _, pi, pk = best[(i, k)]
        ranges.append((pi, i))
        i, k = pi, pk
    return ranges[::-1]


def line_width(words: list[str], m: Measure, L: Layout, justified: bool) -> float:
    """Narrowest width the line can take on screen (justified spaces may tighten)."""
    sp = space_width(L) * (L.shrink if justified else 1.0)
    return sum(m(w) for w in words) + sp * max(0, len(words) - 1)


def heading_measure(L: Layout) -> Measure:
    return Measure(L.head_size, L.head_wght, 36)


def wrap_heading(text: str, L: Layout, max_lines: int = 2) -> list[str]:
    """Title lines that fit the column; two lines are balanced so neither is a lonely word."""
    m = heading_measure(L)
    room = L.col
    words = text.split()
    if m(text) > room and len(words) > 1:
        splits = [(" ".join(words[:k]), " ".join(words[k:])) for k in range(1, len(words))]
        fitting = [s for s in splits if m(s[0]) <= room and m(s[1]) <= room]
        if fitting:
            return list(min(fitting, key=lambda s: max(m(s[0]), m(s[1]))))
    out: list[str] = []
    cur = ""
    for w in text.split():
        trial = f"{cur} {w}" if cur else w
        if m(trial) <= room or not cur:
            cur = trial
        else:
            out.append(cur)
            cur = w
    if cur:
        out.append(cur)
    if len(out) > max_lines:
        out = out[:max_lines]
        last = out[-1]
        while last and m(last + "…") > room:
            last = last.rsplit(" ", 1)[0] if " " in last else last[:-1]
        out[-1] = last + "…"
    return [ln if m(ln) <= room else ln[: max(1, len(ln) * room // int(m(ln) + 1))] for ln in out]


# ---- the whole book -----------------------------------------------------------------
def paginate(blocks: list[dict[str, Any]], L: Layout) -> dict[str, Any]:
    """Pages for one layout.

    Returns {"key", "layout", "pages": [{"at": [block, word], "rows": [...], "n": words, "ch": i}],
    "chapters": [{"title", "page"}]}. A row is {"t": "l", "w": [...], "j": justify, "i": indent,
    "d": drop letter, "dp": drop cap room in px} or {"t": "h", "x": [lines], "n": slots} or
    {"t": "s"} (scene break) or {"t": "gap"}. Rows take one line slot unless they say "n".
    """
    m = body_measure(L)
    drop_w = drop_box(L)
    pages: list[dict[str, Any]] = []
    chapters: list[dict[str, Any]] = []
    cur: dict[str, Any] = {"at": [0, 0], "rows": [], "n": 0, "ch": -1}
    used = 0

    def flush() -> None:
        nonlocal cur, used
        if cur["rows"]:
            pages.append(cur)
        cur = {"at": None, "rows": [], "n": 0, "ch": len(chapters) - 1}
        used = 0

    def place(row: dict[str, Any], slots: int, at: list[int]) -> None:
        nonlocal used
        if used + slots > L.lines:
            flush()
        if cur["at"] is None:
            cur["at"] = at
        cur["rows"].append(row)
        cur["n"] += len(row.get("w", []))
        used += slots

    after_heading = True  # the very first paragraph also opens without an indent
    opening = False  # first paragraph of a chapter: gets the drop cap
    for bi, b in enumerate(blocks):
        if "h" in b:
            flush()
            cur["at"] = [bi, 0]
            lines: list[str] = []
            for t in b["h"]:
                lines.extend(wrap_heading(t, L))
            lines = lines[:3]
            chapters.append({"title": " · ".join(b["h"])[:80], "page": len(pages)})
            cur["ch"] = len(chapters) - 1
            slots = heading_slots(L, len(lines))
            place({"t": "h", "x": lines, "n": slots}, slots, [bi, 0])
            for _ in range(L.head_gap):
                place({"t": "gap"}, 1, [bi, 0])
            after_heading = True
            opening = True
            continue
        if "s" in b:
            if used and used < L.lines:
                place({"t": "s"}, 1, [bi, 0])
            after_heading = True
            opening = False
            continue
        words: list[str] = []
        for w in b["p"].split(" "):
            words.extend(split_long(w, m, L.col - drop_w - L.indent))
        if not words:
            continue
        drop = ""
        if opening and words[0][:1].isalpha() and len(words[0]) > 1 and L.lines - used >= 2:
            drop = words[0][0]
        dw = drop_box(L, drop) if drop else 0
        indent = 0 if after_heading else L.indent

        def width_for(k: int, drop=drop, indent=indent, dw=dw) -> float:
            if drop:
                return L.col - dw if k < 2 else L.col
            return L.col - indent if k == 0 else L.col

        first = [words[0][1:]] + words[1:] if drop else words
        ranges = break_paragraph(first, m, L, width_for)
        rows = []
        for li, (s, e) in enumerate(ranges):
            ws = first[s:e]
            last = li == len(ranges) - 1
            row = {"t": "l", "w": ws, "j": not last and len(ws) > 1, "i": li == 0 and indent > 0}
            if drop and li == 0:
                row["d"] = drop
            if drop and li < 2:
                row["dp"] = dw
            rows.append((row, s))
        if drop and len(rows) == 1:  # a one-line opening paragraph still leaves room for the cap
            rows.append(({"t": "gap"}, len(first)))
        # Keep a paragraph's first two lines together, and never leave its last line alone.
        nlines = len(rows)
        for li, (row, s) in enumerate(rows):
            room = L.lines - used
            if li == 0 and nlines > 1 and room == 1 and used > 0:
                flush()
            elif li == nlines - 2 and nlines > 2 and room == 1:
                flush()
            elif drop and li == 0 and room < 2:
                flush()
            place(row, 1, [bi, s])
        after_heading = opening = False
    flush()
    if not pages:
        pages.append({"at": [0, 0], "rows": [], "n": 0, "ch": -1})
    for i, p in enumerate(pages):
        if p["at"] is None:
            p["at"] = pages[i - 1]["at"] if i else [0, 0]
    return {"key": L.key, "layout": L.name, "pages": pages, "chapters": chapters}


def check_fits(book_pages: dict[str, Any], L: Layout) -> list[str]:
    """Every problem found: too many line slots on a page, or a line wider than its room."""
    m = body_measure(L)
    hm = heading_measure(L)
    problems = []
    for pi, p in enumerate(book_pages["pages"]):
        slots = sum(row_slots(r) for r in p["rows"])
        if slots > L.lines:
            problems.append(f"page {pi + 1}: {slots} slots > {L.lines}")
        for r in p["rows"]:
            if r["t"] == "h":
                if any(hm(x) > L.col for x in r["x"]):
                    problems.append(f"page {pi + 1}: heading {r['x']!r} too wide")
                if heading_line(L) * (len(r["x"]) - 1) + L.head_size > r["n"] * L.line:
                    problems.append(f"page {pi + 1}: heading {r['x']!r} too tall")
            if r["t"] != "l":
                continue
            room = L.col - int(r.get("dp", 0)) - (L.indent if r.get("i") else 0)
            if line_width(r["w"], m, L, r["j"]) > room + 0.01:
                problems.append(f"page {pi + 1}: line {' '.join(r['w'])[:40]!r} too wide")
    return problems
