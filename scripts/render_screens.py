"""Render every Sticky screen: Jinja template -> HTML -> headless Chromium -> 4 gray levels.

The output is exactly what the device would show, plus a hotspot list per frame
(rectangles of every element with data-tap / data-hold) that firmware can map touches to.

    uv run python scripts/render_screens.py            # all frames
    uv run python scripts/render_screens.py board      # some frames
"""

from __future__ import annotations

import copy
import functools
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

from sticky_server import screens
from sticky_server.screens import dither_photo

ROOT = Path(__file__).resolve().parent.parent
SCREENS = ROOT / "screens"
OUT = SCREENS / "out"


def snap(path: Path) -> None:
    screens.snap(Image.open(path)).save(path)


DEMO_QR = "https://sticky.example.com/m/book?k=demo"
# Public-domain titles for the library; only Walden has real text (screens/demo/walden.txt).
DEMO_SHELF = [("Persuasion", "Jane Austen", 0.62), ("The Odyssey", "Homer, tr. Samuel Butler", 0.18),
              ("Leaves of Grass", "Walt Whitman", 0.91), ("Middlemarch", "George Eliot", 0.05)]


@functools.lru_cache(maxsize=2)
def demo_books(empty: bool = False):
    """A throwaway shelf for the reader and library frames, built with the real pagination."""
    from sticky_server.books import Books

    books = Books(Path(tempfile.mkdtemp(prefix="sticky-books-")))
    if empty:
        return books
    para = ("It is a truth that every page here is measured before it is drawn, so that nothing on the "
            "glass is ever cut short or left hanging. ") * 30
    body = "\n\n".join([para] * 80)
    for i, (title, author, done) in enumerate(DEMO_SHELF):
        m = books.add(f"{title}.txt", f"Title: {title}\nAuthor: {author}\n\n{body}".encode())
        books.go(m["id"], int(done * m["pages"]))
        books._save_meta(m["id"], opened=1000 + i)
    w = books.add("walden.txt", (SCREENS / "demo" / "walden.txt").read_bytes())
    books.open(w["id"])
    return books


def book_ctx(spec: dict) -> dict:
    from sticky_server.books import frame_ctx

    books = demo_books(spec.get("empty", False))
    cur = books.current_id()
    orient = spec.get("orient", "landscape")
    if cur:
        books.go(cur, spec.get("page", 1) - 1, orient)
    ctx: dict = {}
    frame_ctx(books, spec.get("frame", "reader"), ctx, orient, "" if spec.get("no_qr") else DEMO_QR)
    return ctx


def build(names: list[str]) -> list[dict]:
    flow = json.loads((SCREENS / "flow.json").read_text())
    data = json.loads((SCREENS / "demo" / "data.json").read_text())
    env = screens.environment()
    (OUT / "html").mkdir(parents=True, exist_ok=True)
    (OUT / "img").mkdir(parents=True, exist_ok=True)

    for photo in data.get("photos", []):
        w, h = photo["size"]
        dither_photo(SCREENS / "demo" / photo["src"], OUT / "img" / photo["out"], (w, h),
                     photo.get("gamma", 0.85), photo.get("contrast", 1.0),
                     tuple(photo.get("center", (0.5, 0.4))), photo.get("zoom", 1.0))

    jobs = []
    for fid, f in flow["frames"].items():
        if names and fid not in names:
            continue
        d = copy.deepcopy(data)
        for sid, patch in f.get("patch_sessions", {}).items():
            for s in d["sessions"]:
                if s["id"] == sid:
                    s.update(patch)
        d.update(f.get("data", {}))
        portrait = f.get("orient") == "portrait"
        w, h = (480, 800) if portrait else (800, 480)
        deck_as = f.get("deck_as", fid)
        ctx = dict(d=d, frame=fid, w=w, h=h, title=f.get("title", ""),
                   deck_len=len(flow["deck"]),
                   deck_idx=flow["deck"].index(deck_as) if deck_as in flow["deck"] else -1,
                   **f.get("set", {}))
        if "book" in f:
            ctx.update(book_ctx(f["book"]))
        html = env.get_template(f["template"] + ".html.j2").render(**ctx)
        page = OUT / "html" / f"{fid}.html"
        page.write_text(html)
        jobs.append({"id": fid, "html": str(page), "png": str(OUT / f"{fid}.png"), "w": w, "h": h})
    return jobs


def main() -> None:
    jobs = build(sys.argv[1:])
    spec = OUT / "jobs.json"
    spec.write_text(json.dumps(jobs))
    subprocess.run(["node", str(ROOT / "scripts" / "shoot_screens.mjs"), str(spec)], check=True)
    for j in jobs:
        snap(Path(j["png"]))
    flow = json.loads((SCREENS / "flow.json").read_text())
    hotspots = json.loads((OUT / "hotspots.json").read_text()) if (OUT / "hotspots.json").exists() else {}
    hotspots.update(json.loads((OUT / "hotspots.new.json").read_text()))
    (OUT / "hotspots.json").write_text(json.dumps(hotspots, indent=1))
    (OUT / "hotspots.new.json").unlink()
    manifest = {"deck": flow["deck"], "actions": flow["actions"], "holds": flow.get("holds", {}),
                "scroll": flow.get("scroll", {}), "frames": {}}
    for fid, f in flow["frames"].items():
        portrait = f.get("orient") == "portrait"
        manifest["frames"][fid] = {"img": f"{fid}.png", "w": 480 if portrait else 800, "h": 800 if portrait else 480,
                                   "orient": f.get("orient", "landscape"), "deck_as": f.get("deck_as", fid),
                                   "hotspots": hotspots.get(fid, [])}
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=1))
    print(f"rendered {len(jobs)} frames -> {OUT}")


if __name__ == "__main__":
    main()
