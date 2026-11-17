"""Phone pages at /m/: send a photo or a note, upload a book, countdowns, settings.

Opened from a QR code on the Sticky. See docs/design/settings.md (Phone pages) for the contract.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import fridge
from .config import ASSETS, Settings
from .prefs import ALL_PAGES, Prefs
from .state import State

WEB = Path(__file__).resolve().parent / "web"
COOKIE = "sticky_k"
COOKIE_AGE = 365 * 86400
PAGES = {"": "home", "photo": "photo", "note": "note", "book": "book", "countdowns": "countdowns",
         "settings": "settings"}
PAGE_LABELS = {"board": "Board", "today": "Today", "countdown": "Countdown", "photo": "Photo", "note": "Note",
               "reader": "Reader"}
SLEEP_STEPS = (15, 30, 60, 120)
PHONE_COMMANDS = {"wifi_test", "ota"}
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"


def _ago(seconds: float) -> str:
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} d ago"


def _bars(rssi: Any) -> int:
    if not isinstance(rssi, (int, float)):
        return 0
    return 4 if rssi >= -55 else 3 if rssi >= -67 else 2 if rssi >= -75 else 1


def _is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return (proto or request.url.scheme) == "https"


def _clean_title(v: Any) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:40]


def _iso_date(v: Any) -> str:
    try:
        return date.fromisoformat(str(v)[:10]).isoformat()
    except ValueError as exc:
        raise HTTPException(400, "pick a date") from exc


def router(settings: Settings, state: State, prefs: Prefs, live) -> APIRouter:
    r = APIRouter()
    env = Environment(loader=FileSystemLoader(WEB), autoescape=select_autoescape(["html", "j2"]))

    # ---- auth --------------------------------------------------------------------
    def authed(request: Request) -> bool:
        key = prefs.phone_key
        for k in (request.query_params.get("k"), request.cookies.get(COOKIE)):
            if k and secrets.compare_digest(k, key):
                return True
        if settings.token:
            t = (request.headers.get("x-sticky-token")
                 or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
                 or request.query_params.get("token", ""))
            if t and secrets.compare_digest(t, settings.token):
                return True
        return False

    def set_cookie(resp: Response, request: Request, key: str) -> None:
        resp.set_cookie(COOKIE, key, max_age=COOKIE_AGE, httponly=True, samesite="lax", path="/",
                        secure=_is_https(request))

    def api_auth(request: Request) -> None:
        if not authed(request):
            raise HTTPException(401, "scan the code on your Sticky")

    def html(name: str, code: int = 200, **ctx: Any) -> HTMLResponse:
        return HTMLResponse(env.get_template(f"{name}.html.j2").render(**ctx), status_code=code,
                            headers={"Cache-Control": "no-store"})

    # ---- shared view data -------------------------------------------------------------
    def device_status() -> dict[str, Any]:
        dev = state.latest_device() or {}
        reports = state.reports()
        wifi = reports.get("wifi_test") or {}
        ssid = unquote(str(dev.get("ssid") or wifi.get("ssid") or ""))
        rssi = dev.get("rssi") if isinstance(dev.get("rssi"), (int, float)) else wifi.get("rssi")
        seen = dev.get("seen_at")
        batt = dev.get("battery")
        return {
            "known": bool(dev),
            "battery": round(batt) if isinstance(batt, (int, float)) else None,
            "charging": bool(dev.get("charging")) or str(dev.get("usb", "")) == "1",
            "ssid": ssid, "rssi": rssi, "bars": _bars(rssi),
            "firmware": str(dev.get("firmware") or ""),
            "seen": _ago(time.time() - seen) if seen else "",
            "online": bool(seen and time.time() - seen < 2 * 3600),
        }

    def report_rows() -> list[dict[str, Any]]:
        rows = []
        rep = state.reports()
        if w := rep.get("wifi_test"):
            parts = [unquote(str(w.get("ssid") or "")),
                     f"{w['rssi']} dBm" if isinstance(w.get("rssi"), (int, float)) else "",
                     f"home {w['lan_ms']} ms" if w.get("lan_ms") not in (None, "", -1) else "",
                     f"public {w['public_ms']} ms" if w.get("public_ms") not in (None, "", -1) else ""]
            rows.append({"label": "Wi-Fi test", "ok": bool(w.get("ok")), "text": " · ".join(p for p in parts if p)
                         or ("OK" if w.get("ok") else "Failed"), "ago": _ago(time.time() - w.get("at", 0))})
        if o := rep.get("ota"):
            rows.append({"label": "Update", "ok": "fail" not in str(o.get("result", "")).lower(),
                         "text": str(o.get("result") or "checked")[:60], "ago": _ago(time.time() - o.get("at", 0))})
        return rows

    def calendars_view() -> list[dict[str, Any]]:
        out = []
        for i, c in enumerate(prefs.calendars()):
            st = live.calendar_status.get(c["url"]) or {}
            out.append({"i": i, "name": c.get("name") or "Calendar", "host": urlsplit(c["url"]).hostname or "link",
                        "ok": st.get("ok"), "error": st.get("error", ""), "count": st.get("count")})
        return out

    def countdowns_view() -> list[dict[str, Any]]:
        today = live.now().date()
        out = []
        for c in prefs.countdowns():
            try:
                d = date.fromisoformat(str(c.get("date"))[:10])
            except ValueError:
                continue
            out.append({**c, "days": (d - today).days, "nice": d.strftime("%a %-d %b %Y"), "past": d < today})
        return out

    def pages_view() -> list[dict[str, Any]]:
        deck = prefs.deck()
        rest = [p for p in ALL_PAGES if p not in deck]
        return [{"name": p, "label": PAGE_LABELS.get(p, p.title()), "on": p in deck} for p in deck + rest]

    def photo_count() -> int:
        return len(live.photos())

    def current_note() -> dict[str, Any] | None:
        try:
            n = json.loads((settings.fridge_dir / "note.json").read_text())
        except (OSError, json.JSONDecodeError):
            return None
        return {"text": n.get("text", ""), "from": n.get("from", ""), "ago": _ago(time.time() - n.get("at", 0))}

    def context(page: str) -> dict[str, Any]:
        now = live.now()
        ctx: dict[str, Any] = {"page": page, "status": device_status(), "day": now.strftime("%A"),
                               "date": now.strftime("%-d %B")}
        if page == "home":
            cds = [c for c in countdowns_view() if not c["past"]]
            ctx.update(next_cd=cds[0] if cds else None, photos=photo_count(), note=current_note(),
                       city=prefs.city())
        elif page == "note":
            ctx["note"] = current_note()
        elif page == "countdowns":
            ctx.update(countdowns=countdowns_view(), today=live.now().date().isoformat())
        elif page == "settings":
            ctx.update(city=prefs.city(), latlon=prefs.latlon(), calendars=calendars_view(), pages=pages_view(),
                       chime=prefs.chime(), sleep=prefs.sleep_minutes(), sleep_steps=SLEEP_STEPS,
                       reports=report_rows(), pending=[c.get("cmd") for c in state.data.get("commands", [])])
        return ctx

    # ---- static files (no auth: nothing private) ------------------------------------------
    @r.get("/m/static/{name}")
    def static(name: str) -> FileResponse:
        path = (WEB / "static" / name).resolve()
        if path.parent != (WEB / "static").resolve() or not path.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(path, headers={"Cache-Control": "public, max-age=3600"})

    @r.get("/m/fonts/{name}")
    def fonts(name: str) -> FileResponse:
        path = (ASSETS / "fonts" / name).resolve()
        if path.parent != (ASSETS / "fonts").resolve() or path.suffix != ".ttf" or not path.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})

    # ---- pages ---------------------------------------------------------------------------
    def page(request: Request, slug: str) -> Response:
        if slug not in PAGES:
            raise HTTPException(404, "no such page")
        if not authed(request):
            return html("landing", 401, page="landing", status={})
        k = request.query_params.get("k")
        if k:  # trade the link's key for a cookie, and drop it from the address bar
            rest = [(a, b) for a, b in request.query_params.multi_items() if a != "k"]
            resp = RedirectResponse(request.url.path + (f"?{urlencode(rest)}" if rest else ""), status_code=303)
            set_cookie(resp, request, k)
            return resp
        return html(PAGES[slug], **context(PAGES[slug]))

    @r.get("/m", include_in_schema=False)
    def m_root(request: Request) -> Response:
        q = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse("/m/" + q, status_code=307)

    @r.get("/m/", response_class=HTMLResponse)
    def home(request: Request) -> Response:
        return page(request, "")

    @r.get("/m/{slug}", response_class=HTMLResponse)
    def subpage(request: Request, slug: str) -> Response:
        return page(request, slug)

    # ---- JSON API ------------------------------------------------------------------------
    api = APIRouter(prefix="/m/api", dependencies=[Depends(api_auth)])

    async def body(request: Request) -> dict[str, Any]:
        try:
            b = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(400, "bad json") from exc
        if not isinstance(b, dict):
            raise HTTPException(400, "expected an object")
        return b

    @api.get("/status")
    def status() -> dict[str, Any]:
        return {"device": device_status(), "reports": report_rows()}

    # photo and note
    @api.post("/photo")
    async def photo(file: UploadFile, caption: str = "", sender: str = "") -> dict[str, str]:
        return {"id": fridge.save_photo(settings, state, await file.read(), file.filename or "",
                                        caption.strip(), sender.strip())}

    @api.post("/note")
    async def note(request: Request) -> dict[str, bool]:
        b = await body(request)
        fridge.save_note(settings, state, b.get("text", ""), str(b.get("from", "")).strip())
        return {"ok": True}

    # countdowns
    @api.get("/countdowns")
    def countdowns() -> list[dict[str, Any]]:
        return countdowns_view()

    @api.post("/countdowns")
    async def countdown_add(request: Request) -> dict[str, Any]:
        b = await body(request)
        title = _clean_title(b.get("title"))
        if not title:
            raise HTTPException(400, "give it a name")
        item = {"title": title, "date": _iso_date(b.get("date"))}
        prefs.save_countdowns(prefs.countdowns() + [item])
        return item

    @api.put("/countdowns/{cid}")
    async def countdown_edit(cid: str, request: Request) -> dict[str, Any]:
        b = await body(request)
        items = prefs.countdowns()
        hit = next((c for c in items if c.get("id") == cid), None)
        if not hit:
            raise HTTPException(404, "that date is gone")
        if "title" in b:
            title = _clean_title(b["title"])
            if not title:
                raise HTTPException(400, "give it a name")
            hit["title"] = title
        if "date" in b:
            hit["date"] = _iso_date(b["date"])
        prefs.save_countdowns(items)
        return hit

    @api.delete("/countdowns/{cid}")
    def countdown_delete(cid: str) -> dict[str, bool]:
        items = prefs.countdowns()
        keep = [c for c in items if c.get("id") != cid]
        if len(keep) == len(items):
            raise HTTPException(404, "that date is gone")
        prefs.save_countdowns(keep)
        return {"ok": True}

    # city
    @api.get("/geocode")
    def geocode(q: str) -> list[dict[str, Any]]:
        q = q.strip()
        if len(q) < 2:
            return []
        import httpx

        try:
            resp = httpx.get(GEOCODE_URL, params={"name": q, "count": 5, "language": "en", "format": "json"},
                             timeout=8)
            resp.raise_for_status()
            results = resp.json().get("results") or []
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(502, "could not look that up, try again") from exc
        out = []
        for g in results:
            if g.get("latitude") is None or g.get("longitude") is None:
                continue
            region = ", ".join(x for x in (g.get("admin1"), g.get("country_code") or g.get("country")) if x)
            place = g.get("admin1") if g.get("admin1") not in (None, "", g.get("name")) else g.get("country_code")
            out.append({"name": str(g.get("name", "")), "region": region,
                        "label": ", ".join(x for x in (str(g.get("name", "")), place) if x),
                        "lat": round(float(g["latitude"]), 4), "lon": round(float(g["longitude"]), 4)})
        return out

    @api.post("/city")
    async def city(request: Request) -> dict[str, Any]:
        b = await body(request)
        try:
            lat, lon = float(b["lat"]), float(b["lon"])
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(400, "pick a place from the list") from exc
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise HTTPException(400, "pick a place from the list")
        name = str(b.get("city") or "").strip()[:60]
        prefs.update(city=name, lat=f"{lat:.4f}", lon=f"{lon:.4f}")
        return {"city": name, "lat": f"{lat:.4f}", "lon": f"{lon:.4f}"}

    # calendars
    @api.get("/calendars")
    def calendars() -> list[dict[str, Any]]:
        return calendars_view()

    @api.post("/calendars/test")
    async def calendar_test_url(request: Request) -> dict[str, Any]:
        url = str((await body(request)).get("url", "")).strip()
        if not re.match(r"^(https?|webcal)://", url):
            raise HTTPException(400, "paste the full link")
        return live.test_calendar(url)

    @api.post("/calendars")
    async def calendar_add(request: Request) -> dict[str, Any]:
        b = await body(request)
        url = str(b.get("url", "")).strip()
        if not re.match(r"^(https?|webcal)://", url):
            raise HTTPException(400, "paste the full link")
        cals = prefs.calendars()
        if any(c["url"] == url for c in cals):
            raise HTTPException(409, "already added")
        name = _clean_title(b.get("name")) or f"Calendar {len(cals) + 1}"
        prefs.update(calendars=cals + [{"name": name, "url": url}])
        return {"ok": True, "name": name, "test": live.test_calendar(url)}

    @api.post("/calendars/{i}/test")
    def calendar_test(i: int) -> dict[str, Any]:
        cals = prefs.calendars()
        if not 0 <= i < len(cals):
            raise HTTPException(404, "that calendar is gone")
        return live.test_calendar(cals[i]["url"])

    @api.delete("/calendars/{i}")
    def calendar_delete(i: int) -> dict[str, bool]:
        cals = prefs.calendars()
        if not 0 <= i < len(cals):
            raise HTTPException(404, "that calendar is gone")
        prefs.update(calendars=cals[:i] + cals[i + 1:])
        return {"ok": True}

    # pages, sound, sleep
    @api.post("/prefs")
    async def set_prefs(request: Request) -> dict[str, Any]:
        b = await body(request)
        kw: dict[str, Any] = {}
        if "deck" in b:
            deck = b["deck"]
            if not isinstance(deck, list) or any(p not in ALL_PAGES for p in deck) or len(set(deck)) != len(deck):
                raise HTTPException(400, f"pages: {', '.join(ALL_PAGES)}")
            if not deck:
                raise HTTPException(400, "keep at least one page on")
            kw["deck"] = deck
        if "chime" in b:
            kw["chime"] = bool(b["chime"])
        if "sleep_minutes" in b:
            if b["sleep_minutes"] not in SLEEP_STEPS:
                raise HTTPException(400, f"sleep: {SLEEP_STEPS}")
            kw["sleep_minutes"] = int(b["sleep_minutes"])
        if kw:
            prefs.update(**kw)
        return {"deck": prefs.deck(), "chime": prefs.chime(), "sleep_minutes": prefs.sleep_minutes()}

    # device
    @api.post("/command")
    async def command(request: Request) -> dict[str, Any]:
        cmd = str((await body(request)).get("cmd", ""))
        if cmd not in PHONE_COMMANDS:
            raise HTTPException(400, f"commands: {', '.join(sorted(PHONE_COMMANDS))}")
        state.queue_command({"cmd": cmd})
        return {"ok": True, "queued": cmd}

    @api.post("/rotate")
    def rotate(request: Request) -> Response:
        key = prefs.rotate_phone_key()
        resp = Response(json.dumps({"ok": True}), media_type="application/json")
        set_cookie(resp, request, key)  # this phone stays in; every other one is logged out
        return resp

    r.include_router(api)
    return r
