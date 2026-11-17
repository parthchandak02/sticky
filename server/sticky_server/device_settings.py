"""Settings on the Sticky itself: the status screen, Wi-Fi, update, pages, countdowns, phone QR codes
and the on-screen keyboard. See docs/design/settings.md for the contract.

`DeviceSettings.context(frame)` returns the data the templates read (merged into `d`, shaped like the
demo data in screens/demo/data.json). `DeviceSettings.handle(frame, action)` answers the taps and
holds on these frames, or returns None so /api/action can try the next handler.
"""

from __future__ import annotations

import calendar
import json
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from . import qr
from .config import Settings
from .prefs import ALL_PAGES, Prefs
from .state import State

# frame -> (template, extra context), merged into app.FRAMES. deck_as: which deck dot is lit.
FRAMES: dict[str, tuple[str, dict[str, Any]]] = {
    "settings": ("settings", {"title": "Settings", "deck_as": "settings"}),
    "settings_wifi": ("settings_wifi", {"title": "Wi-Fi", "deck_as": "settings"}),
    "settings_update": ("settings_update", {"title": "Update", "deck_as": "settings"}),
    "settings_pages": ("settings_pages", {"title": "Pages and sound", "deck_as": "settings"}),
    "countdowns": ("countdowns", {"title": "Countdowns", "deck_as": "settings"}),
    "qr_phone": ("qr", {"title": "Phone", "deck_as": "settings", "qr_page": ""}),
    "qr_photo": ("qr", {"title": "Phone", "deck_as": "settings", "qr_page": "photo"}),
    "qr_note": ("qr", {"title": "Phone", "deck_as": "settings", "qr_page": "note"}),
    "qr_book": ("qr", {"title": "Phone", "deck_as": "settings", "qr_page": "book"}),
    "keyboard": ("keyboard", {"title": "Type", "deck_as": "settings"}),
}

# Commands a tap or hold may send straight to the device (do:<cmd>).
DEVICE_COMMANDS = {"ota", "wifi_test", "wifi_scan", "portal", "reboot"}
SLEEP_STEPS = (15, 30, 60, 120, 240)
PAGE_NAMES = {"board": "Board", "today": "Today", "countdown": "Countdown", "photo": "Photos",
              "note": "Note", "reader": "Reader"}
QR_PAGES = [("qr_phone", "", "Everything", "Open the Sticky on your phone"),
            ("qr_photo", "photo", "Photo", "Send a photo to the fridge"),
            ("qr_note", "note", "Note", "Pin a note"),
            ("qr_book", "book", "Book", "Upload a book to read")]
WAKE_WORDS = {"timer": "Timer", "key": "Button", "touch": "Touch", "power": "Power on"}
LIMITS = {"wifi": 63, "cd_title": 32, "cd_rename": 32, "note": 160}


# ---- small formatting helpers ------------------------------------------------------------
def ago(seconds: float | None) -> str:
    if seconds is None:
        return ""
    s = max(0, seconds)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)}m ago"
    if s < 86400:
        return f"{int(s // 3600)}h ago"
    return f"{int(s // 86400)}d ago"


def span(seconds: float | None) -> str:
    if seconds is None:
        return ""
    s = int(max(0, seconds))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else (f"{h}h {m:02d}m" if h else f"{m}m")


def bars(rssi: Any) -> int:
    if not isinstance(rssi, (int, float)) or rssi >= 0:
        return 0
    return 4 if rssi >= -55 else 3 if rssi >= -65 else 2 if rssi >= -75 else 1 if rssi >= -85 else 0


def ms(v: Any) -> str:
    if isinstance(v, (int, float)) and v >= 0:
        return f"{round(v)} ms"
    return "failed" if v is not None else ""


def add_months(d: date, n: int) -> date:
    """Calendar months, the day clamped to the month's length (31 Jan + 1 month = 28 or 29 Feb)."""
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def shift_date(d: date, step: str) -> date:
    """step like +1d, -1w, +1m."""
    sign = -1 if step.startswith("-") else 1
    n, unit = int(step.strip("+-")[:-1] or 1) * sign, step[-1]
    if unit == "d":
        return d + timedelta(days=n)
    if unit == "w":
        return d + timedelta(weeks=n)
    if unit == "m":
        return add_months(d, n)
    raise ValueError(step)


def write_note(settings: Settings, state: State, text: str, sender: str = "") -> None:
    """Same file and effect as POST /api/fridge/note."""
    (settings.fridge_dir / "note.json").write_text(json.dumps(
        {"text": text[:160], "from": sender[:12], "at": time.time()}))
    state.fridge_update(note_heart=None)


def clean_report(cmd: str, body: dict[str, Any]) -> dict[str, Any]:
    """Keep a device report small and well typed before it is stored."""
    out: dict[str, Any] = {}
    for k, v in body.items():
        if k == "cmd" or not isinstance(k, str) or len(k) > 24:
            continue
        if isinstance(v, (bool, int, float)) or v is None:
            out[k] = v
        elif isinstance(v, str):
            out[k] = v[:120]
        elif k == "saved" and isinstance(v, list):
            out[k] = [str(s)[:64] for s in v[:16]]
    if cmd == "wifi_scan":
        nets, seen = [], set()
        for n in body.get("networks") or []:
            if not isinstance(n, dict) or not str(n.get("ssid", "")).strip():
                continue
            ssid = str(n["ssid"])[:64]
            if ssid in seen:
                continue
            seen.add(ssid)
            rssi = n.get("rssi")
            nets.append({"ssid": ssid, "rssi": rssi if isinstance(rssi, (int, float)) else None,
                         "secure": bool(n.get("secure", True)), "saved": bool(n.get("saved", False))})
        out["networks"] = sorted(nets, key=lambda n: -(n["rssi"] if n["rssi"] is not None else -999))[:24]
    return out


class DeviceSettings:
    def __init__(self, settings: Settings, state: State, prefs: Prefs):
        self.s, self.state, self.prefs = settings, state, prefs
        self.tz = ZoneInfo(settings.tz)
        self._lock = threading.Lock()
        self.kb: dict[str, Any] | None = None  # the text being typed, and what it is for
        self.cd_selected: str | None = None

    # ---- what the device last told us ------------------------------------------------------
    def _saved_networks(self, dev: dict[str, Any], reports: dict[str, Any]) -> list[str]:
        saved, at = list(dev.get("wifi_saved") or []), dev.get("seen_at", 0)
        for cmd in ("wifi_add", "wifi_forget"):
            r = reports.get(cmd) or {}
            if isinstance(r.get("saved"), list) and r.get("at", 0) > at:
                saved, at = list(r["saved"]), r["at"]
        return saved

    def _ota(self, dev: dict[str, Any], reports: dict[str, Any], now: float) -> tuple[str, float | None]:
        """Last update check: (result, seconds ago). The newer of the telemetry and the ota report."""
        result, when = "", None
        if dev.get("ota"):
            age = dev.get("ota_age")
            when = dev.get("seen_at", now) - (age * 60 if isinstance(age, (int, float)) else 0)
            result = str(dev["ota"])
        r = reports.get("ota") or {}
        if r.get("result") and (when is None or r.get("at", 0) > when):
            result, when = str(r["result"]), r["at"]
        return result, (now - when if when is not None else None)

    def published(self) -> str:
        try:
            return str(json.loads((self.s.firmware_dir / "sticky-os.json").read_text()).get("version", ""))
        except (OSError, json.JSONDecodeError, AttributeError):
            return ""

    def status(self, now: float | None = None) -> dict[str, Any]:
        now = now or time.time()
        dev = self.state.latest_device() or {}
        reports = self.state.reports()
        test = reports.get("wifi_test") or {}
        ota, ota_ago = self._ota(dev, reports, now)
        rssi = dev.get("rssi")
        battery = dev.get("battery")
        usb = dev.get("usb")
        uptime = dev.get("uptime")
        return {
            "seen": bool(dev),
            "seen_ago": ago(now - dev["seen_at"]) if dev.get("seen_at") else "",
            "ssid": dev.get("ssid") or (test.get("ssid") if test else "") or "",
            "rssi": rssi if isinstance(rssi, (int, float)) else None,
            "bars": bars(rssi),
            "ip": dev.get("ip") or test.get("ip") or "",
            "via": {"lan": "home", "public": "public"}.get(str(dev.get("via", "")), ""),
            "lan_ms": ms(test.get("lan_ms")),
            "public_ms": ms(test.get("public_ms")),
            "channel": test.get("channel") or "",
            "test_ok": test.get("ok") if test else None,
            "tested": ago(now - test["at"]) if test.get("at") else "",
            "fw": dev.get("firmware") or "",
            "published": self.published(),
            "ota": ota,
            "ota_ago": ago(ota_ago) if ota_ago is not None else "",
            "battery": round(battery) if isinstance(battery, (int, float)) and battery >= 0 else None,
            "usb": bool(usb) if usb is not None else bool(dev.get("charging")),
            "charging": bool(dev.get("charging")),
            "wake": WAKE_WORDS.get(str(dev.get("wake", "")), str(dev.get("wake", "")).capitalize()),
            "uptime": span(uptime) if isinstance(uptime, (int, float)) else "",
            "saved": self._saved_networks(dev, reports),
        }

    # ---- template data ------------------------------------------------------------------
    def context(self, frame: str, now: float | None = None) -> dict[str, Any]:
        st = self.status(now)
        out: dict[str, Any] = {"status": st}
        if frame == "settings":
            out["menu"] = self.menu(st)
        elif frame == "settings_wifi":
            out["wifi"] = self.wifi(st, now)
        elif frame == "settings_pages":
            out["pages_cfg"] = self.pages_cfg()
        elif frame == "countdowns":
            out["cds"] = self.countdowns()
        elif frame.startswith("qr_"):
            out["qr"] = self.qr(frame)
        elif frame == "keyboard":
            out["kb"] = self.kb_view()
        return out

    def menu(self, st: dict[str, Any]) -> list[dict[str, str]]:
        cds = self.prefs.countdowns()
        deck = self.prefs.deck()
        return [
            {"label": "Wi-Fi", "sub": st["ssid"] or "not connected", "tap": "open:settings_wifi"},
            {"label": "Update", "sub": st["ota"] or (st["fw"] or "unknown"), "tap": "open:settings_update"},
            {"label": "Pages and sound", "sub": f"{len(deck)} pages, chime {'on' if self.prefs.chime() else 'off'}",
             "tap": "open:settings_pages"},
            {"label": "Countdowns", "sub": f"{len(cds)} date{'s' if len(cds) != 1 else ''}", "tap": "open:countdowns"},
            {"label": "Fridge note", "sub": "type a new one", "tap": "edit:note"},
            {"label": "Phone", "sub": "QR codes", "tap": "open:qr_phone"},
        ]

    def wifi(self, st: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        now = now or time.time()
        scan = self.state.reports().get("wifi_scan") or {}
        saved = st["saved"]
        rows: dict[str, dict[str, Any]] = {}
        for n in scan.get("networks") or []:
            rows[n["ssid"]] = {"ssid": n["ssid"], "bars": bars(n.get("rssi")), "secure": n.get("secure", True),
                               "saved": n["ssid"] in saved, "in_range": True}
        for s in saved:
            rows.setdefault(s, {"ssid": s, "bars": 0, "secure": True, "saved": True, "in_range": False})
        if st["ssid"] and st["ssid"] in rows:
            rows[st["ssid"]].update(bars=st["bars"] or rows[st["ssid"]]["bars"], in_range=True)
        cur = st["ssid"]
        order = sorted(rows.values(), key=lambda r: (r["ssid"] != cur, not r["saved"], not r["in_range"], -r["bars"]))
        for r in order:
            r["current"] = r["ssid"] == cur
        return {"rows": order[:6], "more": max(0, len(order) - 6),
                "scanned": ago(now - scan["at"]) if scan.get("at") else ""}

    def pages_cfg(self) -> dict[str, Any]:
        deck = self.prefs.deck()
        pages = [{"name": p, "label": PAGE_NAMES.get(p, p.title()), "on": p in deck,
                  "pos": deck.index(p) + 1 if p in deck else 0} for p in ALL_PAGES]
        sleep = self.prefs.sleep_minutes()
        steps = sorted(set(SLEEP_STEPS) | {sleep})
        return {"pages": pages, "chime": self.prefs.chime(), "sleep": sleep,
                "steps": [{"m": m, "label": f"{m // 60}h" if m >= 60 and m % 60 == 0 else f"{m}m"} for m in steps]}

    def _today(self) -> date:
        return datetime.now(self.tz).date()

    def countdowns(self) -> dict[str, Any]:
        today = self._today()
        items = []
        for c in self.prefs.countdowns():
            try:
                d = date.fromisoformat(c["date"])
            except (KeyError, ValueError):
                continue
            items.append({"id": c["id"], "title": c.get("title", "?"), "date": d.strftime("%a %-d %b %Y"),
                          "days": (d - today).days})
        sel = next((i for i in items if i["id"] == self.cd_selected), items[0] if items else None)
        return {"items": items[:5], "more": max(0, len(items) - 5), "sel": sel}

    def qr(self, frame: str) -> dict[str, Any]:
        page = FRAMES[frame][1]["qr_page"]
        link = qr.phone_link(self.prefs, page)
        tabs = [{"frame": f, "label": label, "on": f == frame} for f, _, label, _ in QR_PAGES]
        line = next(t for f, _, _, t in QR_PAGES if f == frame)
        return {"link": link, "host": urlparse(link).netloc if link else "", "line": line, "tabs": tabs}

    # ---- keyboard ------------------------------------------------------------------------
    def open_keyboard(self, purpose: str, label: str, title: str, ret: str, text: str = "", arg: str = "",
                      mask: bool = False) -> dict[str, Any]:
        with self._lock:
            self.kb = {"purpose": purpose, "label": label, "title": title, "ret": ret, "text": text, "arg": arg,
                       "mask": mask, "show": False, "shift": not mask and not text, "layer": "abc",
                       "error": "", "last": ""}
        return {"next": "keyboard", "refresh": "full"}

    def kb_view(self) -> dict[str, Any]:
        kb = self.kb or {"purpose": "", "label": "Nothing to edit", "title": "Type", "text": "", "mask": False,
                         "show": False, "shift": False, "layer": "abc", "error": "", "last": ""}
        text = kb["text"]
        if kb["mask"] and not kb["show"]:
            # Like a phone: dots, but the key just typed stays readable for a moment.
            shown = "•" * max(0, len(text) - 1) + (text[-1:] if kb["last"] else "•" * min(1, len(text)))
        else:
            shown = text
        tail = 80 if not kb["mask"] else 40
        if len(shown) > tail:
            shown = "…" + shown[-(tail - 1):]
        return {"label": kb["label"], "title": kb["title"], "display": shown, "count": len(text),
                "max": LIMITS.get(kb["purpose"], 60), "masked": kb["mask"], "showing": kb["show"],
                "shift": kb["shift"], "layer": kb["layer"], "error": kb["error"],
                "long": len(shown) > 22}

    def _key(self, key: str) -> dict[str, Any]:
        kb = self.kb
        stay = {"next": "keyboard", "refresh": "partial"}
        if kb is None:
            return {"next": "settings", "refresh": "full"}
        kb["error"], kb["last"] = "", ""
        if key == "cancel":
            self.kb = None
            return {"next": kb["ret"], "refresh": "full"}
        if key == "ok":
            return self._submit(kb)
        if key == "shift":
            kb["shift"] = not kb["shift"]
        elif key in ("123", "sym", "abc"):
            kb["layer"] = key
        elif key == "show":
            kb["show"] = not kb["show"]
        elif key == "back":
            kb["text"] = kb["text"][:-1]
        elif key == "space" or len(key) == 1:
            ch = " " if key == "space" else (key.upper() if kb["shift"] else key)
            if len(kb["text"]) >= LIMITS.get(kb["purpose"], 60):
                kb["error"] = "That is the most it takes"
            else:
                kb["text"] += ch
                kb["last"] = ch
                kb["shift"] = False
        return stay

    def _submit(self, kb: dict[str, Any]) -> dict[str, Any]:
        text, purpose = kb["text"], kb["purpose"]
        stay = {"next": "keyboard", "refresh": "partial"}
        if purpose == "wifi":
            if 0 < len(text) < 8:
                kb["error"] = "Wi-Fi passwords have 8 or more characters"
                return stay
            self.kb = None
            return {"next": kb["ret"], "refresh": "full", "do": [{"cmd": "wifi_add", "ssid": kb["arg"], "pass": text}]}
        if not text.strip():
            kb["error"] = "Type something first"
            return stay
        self.kb = None
        if purpose == "cd_title":
            item = {"id": uuid.uuid4().hex[:8], "title": text.strip(),
                    "date": (self._today() + timedelta(days=30)).isoformat()}
            self.prefs.save_countdowns(self.prefs.countdowns() + [item])
            self.cd_selected = item["id"]
        elif purpose == "cd_rename":
            items = self.prefs.countdowns()
            for c in items:
                if c["id"] == kb["arg"]:
                    c["title"] = text.strip()
            self.prefs.save_countdowns(items)
        elif purpose == "note":
            write_note(self.s, self.state, text.strip())
            self.state.flash("Note pinned")
        return {"next": kb["ret"], "refresh": "full"}

    # ---- actions --------------------------------------------------------------------------
    def handle(self, frame: str, action: str) -> dict[str, Any] | None:
        verb, _, arg = action.partition(":")
        same = {"next": frame, "refresh": "partial"}
        if verb == "open" and arg in FRAMES:
            if arg == "keyboard":
                return None
            return {"next": arg, "refresh": "full"}
        if action == "back" and frame in FRAMES:
            if frame == "keyboard":
                return self._key("cancel")
            if frame == "settings":
                return {"next": self.prefs.deck()[0] if self.prefs.deck() else "board", "refresh": "full"}
            return {"next": "settings", "refresh": "full"}
        if verb == "do" and arg in DEVICE_COMMANDS:
            return {**same, "do": [{"cmd": arg}]}
        if verb == "key":
            return self._key(arg)
        if verb == "wifi":
            sub, _, ssid = arg.partition(":")
            if not ssid:
                return None
            if sub == "pick":
                scan = self.state.reports().get("wifi_scan") or {}
                net = next((n for n in scan.get("networks") or [] if n["ssid"] == ssid), None)
                if net is not None and not net.get("secure", True):
                    return {"next": "settings_wifi", "refresh": "partial",
                            "do": [{"cmd": "wifi_add", "ssid": ssid, "pass": ""}]}
                return self.open_keyboard("wifi", f"Password for {ssid}", "Wi-Fi password", "settings_wifi",
                                          arg=ssid, mask=True)
            if sub == "forget":
                return {"next": "settings_wifi", "refresh": "partial", "do": [{"cmd": "wifi_forget", "ssid": ssid}]}
            return None
        if verb == "page" and arg.startswith("toggle:"):
            self._toggle_page(arg.removeprefix("toggle:"))
            return {"next": "settings_pages", "refresh": "partial"}
        if action == "chime:toggle":
            self.prefs.update(chime=not self.prefs.chime())
            return {"next": "settings_pages", "refresh": "partial"}
        if verb == "sleep":
            try:
                minutes = int(arg)
            except ValueError:
                return None
            self.prefs.update(sleep_minutes=max(5, min(1440, minutes)))
            return {"next": "settings_pages", "refresh": "partial"}
        if verb == "cd":
            return self._countdown(arg)
        if action == "edit:note":
            note = self.s.fridge_dir / "note.json"
            try:
                text = json.loads(note.read_text()).get("text", "")
            except (OSError, json.JSONDecodeError):
                text = ""
            return self.open_keyboard("note", "Fridge note", "Fridge note", frame if frame in FRAMES else "settings",
                                      text=text)
        return None

    def _toggle_page(self, name: str) -> None:
        if name not in ALL_PAGES:
            return
        deck = self.prefs.deck()
        if name in deck:
            if len(deck) > 1:
                deck.remove(name)
        else:
            before = ALL_PAGES[:ALL_PAGES.index(name)]
            at = max((i + 1 for i, p in enumerate(deck) if p in before), default=0)
            deck.insert(at, name)
        self.prefs.update(deck=deck)

    def _countdown(self, arg: str) -> dict[str, Any] | None:
        stay = {"next": "countdowns", "refresh": "partial"}
        if arg == "new":
            return self.open_keyboard("cd_title", "What are you counting down to?", "New countdown", "countdowns")
        cid, _, op = arg.partition(":")
        items = self.prefs.countdowns()
        item = next((c for c in items if c.get("id") == cid), None)
        if item is None:
            return stay  # gone already (deleted on the phone): just redraw
        if op == "select":
            self.cd_selected = cid
            return stay
        if op == "title":
            return self.open_keyboard("cd_rename", "New name", "Rename countdown", "countdowns",
                                      text=item.get("title", ""), arg=cid)
        if op == "delete":
            self.prefs.save_countdowns([c for c in items if c.get("id") != cid])
            if self.cd_selected == cid:
                self.cd_selected = None
            return {"next": "countdowns", "refresh": "full"}
        if op in ("+1d", "-1d", "+1w", "-1w", "+1m", "-1m"):
            item["date"] = shift_date(date.fromisoformat(item["date"]), op).isoformat()
            self.cd_selected = cid
            self.prefs.save_countdowns(items)
            return stay
        return None
