"""Settings you change from the Sticky or your phone, kept in one JSON file next to state.json.

Environment variables (.env) are the defaults; anything saved here wins. Nothing in this file is
committed: it holds your calendar links, your city and the phone key.
"""

from __future__ import annotations

import json
import secrets
import threading
import uuid
from pathlib import Path
from typing import Any

from .config import Settings

ALL_PAGES = ("board", "today", "countdown", "photo", "note", "reader")


class Prefs:
    def __init__(self, path: Path, settings: Settings):
        self.path = path
        self.s = settings
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {}
        if path.is_file():
            try:
                self.data = json.loads(path.read_text())
            except json.JSONDecodeError:
                self.data = {}
        changed = False
        if not self.data.get("phone_key"):
            self.data["phone_key"] = secrets.token_urlsafe(18)
            changed = True
        if "countdowns" not in self.data:
            self.data["countdowns"] = self._legacy_countdowns()
            changed = True
        if changed:
            self._save()

    def _legacy_countdowns(self) -> list[dict[str, Any]]:
        f = self.s.countdowns_file
        if not f.is_file():
            return []
        try:
            items = json.loads(f.read_text())
        except json.JSONDecodeError:
            return []
        return [{"id": uuid.uuid4().hex[:8], "title": str(i.get("what") or i.get("title") or "?"),
                 "date": str(i.get("date"))} for i in items if i.get("date")]

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        tmp.replace(self.path)

    # ---- generic -------------------------------------------------------------------
    def get(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self.data))

    def update(self, **kw: Any) -> None:
        with self._lock:
            self.data.update(kw)
            self._save()

    # ---- typed views (env value when nothing is saved) -------------------------------
    @property
    def phone_key(self) -> str:
        return self.data["phone_key"]

    def rotate_phone_key(self) -> str:
        self.update(phone_key=secrets.token_urlsafe(18))
        return self.phone_key

    def latlon(self) -> tuple[str, str]:
        return str(self.data.get("lat") or self.s.lat), str(self.data.get("lon") or self.s.lon)

    def city(self) -> str:
        return str(self.data.get("city") or "")

    def calendars(self) -> list[dict[str, str]]:
        """[{name, url}]. The env STICKY_CALENDAR_ICS (comma separated) is used when none are saved."""
        cals = self.data.get("calendars")
        if cals:
            return [c for c in cals if c.get("url")]
        return [{"name": "", "url": u.strip()} for u in self.s.calendar_ics.split(",") if u.strip()]

    def countdowns(self) -> list[dict[str, Any]]:
        """[{id, title, date: YYYY-MM-DD}], sorted by date."""
        return sorted(self.data.get("countdowns", []), key=lambda c: c.get("date", ""))

    def save_countdowns(self, items: list[dict[str, Any]]) -> None:
        for i in items:
            i.setdefault("id", uuid.uuid4().hex[:8])
        self.update(countdowns=items)

    def deck(self) -> list[str]:
        pages = self.data.get("deck")
        return [p for p in pages if p in ALL_PAGES] if pages else list(self.s.deck)

    def chime(self) -> bool:
        return bool(self.data.get("chime", True))

    def sleep_minutes(self) -> int:
        return int(self.data.get("sleep_minutes", 30))

    def public_url(self) -> str:
        return str(self.data.get("public_url") or self.s.public_url).rstrip("/")

    def lan_url(self) -> str:
        return str(self.data.get("lan_url") or self.s.lan_url).rstrip("/")
