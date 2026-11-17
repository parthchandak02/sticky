"""Notes and photos for the fridge pages. Shared by the token API (Hermes) and the phone pages."""

from __future__ import annotations

import io
import json
import time

from fastapi import HTTPException

from .config import Settings
from .state import State

PHOTO_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
HEIC_SUFFIXES = (".heic", ".heif")


def save_note(settings: Settings, state: State, text: str, sender: str = "") -> None:
    text = str(text or "").strip()
    if not text:
        raise HTTPException(400, "text is required")
    (settings.fridge_dir / "note.json").write_text(json.dumps(
        {"text": text[:160], "from": str(sender or "")[:12], "at": time.time()}))
    state.fridge_update(note_heart=None)


def _heic_to_jpeg(data: bytes) -> bytes:
    try:
        import pillow_heif  # optional: not every install has it
    except ImportError as exc:
        raise HTTPException(415, "HEIC photos need converting first: pick Most Compatible in Camera "
                                 "settings, or send it from the phone page") from exc
    from PIL import Image

    pillow_heif.register_heif_opener()
    buf = io.BytesIO()
    Image.open(io.BytesIO(data)).convert("RGB").save(buf, "JPEG", quality=90)
    return buf.getvalue()


def save_photo(settings: Settings, state: State, data: bytes, filename: str, caption: str = "",
               sender: str = "", taken: str = "", place: str = "") -> str:
    """Store a photo for the photo page. Returns its id."""
    suffix = "." + (filename or "p.jpg").rsplit(".", 1)[-1].lower()
    if suffix in HEIC_SUFFIXES and len(data) >= 1000:
        data, suffix = _heic_to_jpeg(data), ".jpg"
    if suffix not in PHOTO_SUFFIXES or len(data) < 1000:
        raise HTTPException(400, "send a jpg, png or webp photo")
    d = settings.fridge_dir / "photos"
    d.mkdir(parents=True, exist_ok=True)
    name = time.strftime("%Y%m%d-%H%M%S")
    n = 1
    while any((d / f"{name}{s}").exists() for s in PHOTO_SUFFIXES):  # two photos in one second
        n += 1
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{n}"
    (d / f"{name}{suffix}").write_bytes(data)
    (d / f"{name}.json").write_text(json.dumps({"caption": caption[:40], "from": sender[:12], "at": time.time(),
                                                  "taken": taken[:10], "place": place[:40]}))
    state.fridge_update(photo_index=0)
    return name
