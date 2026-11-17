"""Phone pages (/m/): auth, countdowns, calendars, city, device commands, and live data from Prefs."""

import io
import sys
from datetime import date, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("STICKY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STICKY_TOKEN", "t")
    monkeypatch.setenv("STICKY_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("STICKY_CCUSAGE_CMD", "true")
    monkeypatch.setenv("STICKY_LAT", "")
    monkeypatch.setenv("STICKY_LON", "")
    monkeypatch.setenv("STICKY_CALENDAR_ICS", "")
    for mod in [m for m in sys.modules if m.startswith("sticky_server")]:
        del sys.modules[mod]
    from sticky_server import app as appmod

    with TestClient(appmod.app, follow_redirects=False) as c:
        c.appmod = appmod
        c.key = appmod.prefs.phone_key
        yield c


def signed_in(client):
    r = client.get(f"/m/?k={client.key}")
    assert r.status_code == 303
    return r


# ---- auth ----------------------------------------------------------------------------
def test_key_sets_cookie_and_drops_query(client):
    r = signed_in(client)
    assert r.headers["location"] == "/m/"
    cookie = r.headers["set-cookie"]
    assert f"sticky_k={client.key}" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Max-Age=31536000" in cookie and "Secure" not in cookie
    page = client.get("/m/")
    assert page.status_code == 200 and "Countdowns" in page.text
    for p in ("photo", "note", "book", "countdowns", "settings"):
        assert client.get(f"/m/{p}").status_code == 200, p


def test_key_keeps_other_query_and_secure_behind_https(client):
    r = client.get(f"/m/settings?x=1&k={client.key}", headers={"X-Forwarded-Proto": "https"})
    assert r.headers["location"] == "/m/settings?x=1" and "Secure" in r.headers["set-cookie"]


def test_bad_or_missing_key_shows_landing(client):
    for url in ("/m/", f"/m/note?k=nope"):
        r = client.get(url)
        assert r.status_code == 401 and "Scan the code" in r.text and "set-cookie" not in r.headers
    assert client.get("/m/api/status").status_code == 401
    client.cookies.set("sticky_k", "wrong")
    assert client.get("/m/api/countdowns").status_code == 401
    assert client.get("/m/nope").status_code in (401, 404)


def test_device_token_also_works(client):
    assert client.get("/m/api/status", headers={"X-Sticky-Token": "t"}).status_code == 200
    assert client.get("/m/api/status", headers={"X-Sticky-Token": "x"}).status_code == 401


def test_rotate_key_logs_out_others(client):
    signed_in(client)
    old = client.key
    r = client.post("/m/api/rotate")
    assert r.status_code == 200
    new = client.appmod.prefs.phone_key
    assert new != old and f"sticky_k={new}" in r.headers["set-cookie"]
    assert client.get("/m/api/status").status_code == 200  # this phone got the new cookie
    other = TestClient(client.appmod.app, cookies={"sticky_k": old})
    assert other.get("/m/api/status").status_code == 401


def test_static_files_are_public(client):
    assert client.get("/m/static/phone.css").status_code == 200
    assert client.get("/m/fonts/Inter-400.ttf").status_code == 200
    assert client.get("/m/static/../phone.py").status_code == 404
    assert client.get("/m/fonts/README.md").status_code == 404


# ---- countdowns ---------------------------------------------------------------------------
def test_countdown_crud_and_frame(client):
    signed_in(client)
    soon = (date.today() + timedelta(days=10)).isoformat()
    later = (date.today() + timedelta(days=40)).isoformat()
    a = client.post("/m/api/countdowns", json={"title": "Lisbon", "date": later}).json()
    b = client.post("/m/api/countdowns", json={"title": "Dentist", "date": soon}).json()
    assert client.post("/m/api/countdowns", json={"title": "", "date": soon}).status_code == 400
    assert client.post("/m/api/countdowns", json={"title": "x", "date": "soon"}).status_code == 400
    items = client.get("/m/api/countdowns").json()
    assert [i["title"] for i in items] == ["Dentist", "Lisbon"] and items[0]["days"] == 10
    cd = client.appmod.live.data()["countdown"]
    assert cd["days"] == 10 and cd["what"] == "days to Dentist" and cd["next"][0]["name"] == "Lisbon"

    assert client.put(f"/m/api/countdowns/{b['id']}", json={"title": "Dentist, 9am"}).status_code == 200
    assert client.put(f"/m/api/countdowns/{a['id']}", json={"date": soon}).json()["date"] == soon
    assert client.put("/m/api/countdowns/nope", json={"title": "x"}).status_code == 404
    assert {i["title"] for i in client.get("/m/api/countdowns").json()} == {"Dentist, 9am", "Lisbon"}

    assert client.delete(f"/m/api/countdowns/{a['id']}").json()["ok"]
    assert client.delete(f"/m/api/countdowns/{b['id']}").json()["ok"]
    assert client.delete(f"/m/api/countdowns/{b['id']}").status_code == 404
    cd = client.appmod.live.data()["countdown"]
    assert cd["what"] == "Add a date from Settings" and cd["next"] == []


# ---- calendars -------------------------------------------------------------------------------
def _ics(title: str, day_offset: int, hour: int = 10) -> bytes:
    d = datetime.combine(date.today() + timedelta(days=day_offset), datetime.min.time()).replace(hour=hour)
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//EN\r\n"
        f"BEGIN:VEVENT\r\nUID:{title}@t\r\nDTSTART:{d:%Y%m%dT%H%M%S}\r\nDTEND:{d + timedelta(hours=1):%Y%m%dT%H%M%S}\r\n"
        f"SUMMARY:{title}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()


@pytest.fixture()
def fake_ics(monkeypatch):
    """httpx.get answers calendar URLs from this dict; anything else is a 404."""
    feeds = {}
    real_get = httpx.get

    def get(url, *a, **kw):
        if url in feeds:
            return httpx.Response(200, content=feeds[url], request=httpx.Request("GET", url))
        if url.startswith("https://cal.test/"):
            return httpx.Response(404, request=httpx.Request("GET", url))
        return real_get(url, *a, **kw)

    monkeypatch.setattr(httpx, "get", get)
    return feeds


def test_calendars_merge_and_one_failure_does_not_break_others(client, fake_ics):
    signed_in(client)
    fake_ics["https://cal.test/home.ics"] = _ics("Dinner", 1, 19)
    fake_ics["https://cal.test/work.ics"] = _ics("Review", 2, 9)
    for name, url in (("Home", "https://cal.test/home.ics"), ("Work", "https://cal.test/work.ics")):
        r = client.post("/m/api/calendars", json={"name": name, "url": url}).json()
        assert r["ok"] and r["test"]["ok"] and r["test"]["count"] == 1
    assert client.post("/m/api/calendars", json={"url": "https://cal.test/home.ics"}).status_code == 409
    assert client.post("/m/api/calendars", json={"url": "not a link"}).status_code == 400
    client.post("/m/api/calendars", json={"name": "Gone", "url": "https://cal.test/gone.ics"})

    live = client.appmod.live
    events = live.events()
    assert [(e["title"], e["calendar"]) for e in events] == [("Dinner", "Home"), ("Review", "Work")]
    cards = live.data()["today"]["cards"]
    assert [c["what"] for c in cards] == ["Dinner", "Review"]

    cals = client.get("/m/api/calendars").json()
    assert [c["name"] for c in cals] == ["Home", "Work", "Gone"]
    assert cals[0]["ok"] and cals[2]["ok"] is False and cals[2]["error"] == "Link not found"
    assert "cal.test/gone" not in client.get("/m/settings").text  # links are never shown back in full

    t = client.post("/m/api/calendars/test", json={"url": "https://cal.test/gone.ics"}).json()
    assert t == {"ok": False, "error": "Link not found"}
    assert client.post("/m/api/calendars/2/test").json()["ok"] is False
    assert client.delete("/m/api/calendars/2").json()["ok"]
    assert client.delete("/m/api/calendars/5").status_code == 404
    assert [c["name"] for c in client.get("/m/api/calendars").json()] == ["Home", "Work"]


def test_no_calendar_invites_action(client):
    cards = client.appmod.live.data()["today"]["cards"]
    assert cards[0]["what"] == "Add a calendar"


# ---- city and weather -----------------------------------------------------------------------
def test_city_geocode_and_weather_follow_prefs(client, monkeypatch):
    signed_in(client)
    calls = []
    real_get = httpx.get

    def get(url, *a, params=None, **kw):
        calls.append((url, params))
        if "geocoding-api" in url:
            return httpx.Response(200, json={"results": [
                {"name": "Porto", "admin1": "Porto", "country_code": "PT", "latitude": 41.14961, "longitude": -8.61099},
                {"name": "Porto Alegre", "admin1": "Rio Grande do Sul", "country_code": "BR",
                 "latitude": -30.0328, "longitude": -51.2302}]}, request=httpx.Request("GET", url))
        if "api.open-meteo.com" in url:
            return httpx.Response(200, json={"current": {"temperature_2m": 18.4, "weather_code": 0},
                                             "hourly": {"precipitation_probability": [0] * 24},
                                             "daily": {"temperature_2m_max": [21], "temperature_2m_min": [12]}},
                                  request=httpx.Request("GET", url))
        return real_get(url, *a, params=params, **kw)

    monkeypatch.setattr(httpx, "get", get)
    assert client.appmod.live.data()["today"]["temp"] == ""  # no city yet: no weather, no request
    assert not [c for c in calls if "api.open-meteo.com" in c[0]]

    res = client.get("/m/api/geocode", params={"q": "Porto"}).json()
    assert res[0] == {"name": "Porto", "region": "Porto, PT", "label": "Porto, PT", "lat": 41.1496, "lon": -8.611}
    assert calls[-1][1]["name"] == "Porto" and calls[-1][1]["count"] == 5
    assert client.get("/m/api/geocode", params={"q": "P"}).json() == []

    assert client.post("/m/api/city", json={"city": "Porto, Porto", "lat": 91, "lon": 0}).status_code == 400
    r = client.post("/m/api/city", json={"city": "Porto, PT", "lat": res[0]["lat"], "lon": res[0]["lon"]}).json()
    assert r == {"city": "Porto, PT", "lat": "41.1496", "lon": "-8.6110"}
    assert client.appmod.prefs.latlon() == ("41.1496", "-8.6110")
    today = client.appmod.live.data()["today"]
    assert today["temp"] == 18 and today["hi"] == 21
    wx = [c for c in calls if "api.open-meteo.com" in c[0]][-1][1]
    assert (wx["latitude"], wx["longitude"]) == ("41.1496", "-8.6110")


# ---- prefs and device commands ------------------------------------------------------------
def test_pages_sound_sleep(client):
    signed_in(client)
    r = client.post("/m/api/prefs", json={"deck": ["today", "reader", "board"], "chime": False, "sleep_minutes": 60})
    assert r.json() == {"deck": ["today", "reader", "board"], "chime": False, "sleep_minutes": 60}
    p = client.appmod.prefs
    assert p.deck() == ["today", "reader", "board"] and not p.chime() and p.sleep_minutes() == 60
    assert client.post("/m/api/prefs", json={"deck": ["nope"]}).status_code == 400
    assert client.post("/m/api/prefs", json={"deck": []}).status_code == 400
    assert client.post("/m/api/prefs", json={"sleep_minutes": 7}).status_code == 400
    html = client.get("/m/settings").text
    assert html.index('data-page="today"') < html.index('data-page="reader"') < html.index('data-page="note"')


def test_commands_are_queued(client):
    signed_in(client)
    assert client.post("/m/api/command", json={"cmd": "wifi_test"}).json() == {"ok": True, "queued": "wifi_test"}
    assert client.post("/m/api/command", json={"cmd": "ota"}).status_code == 200
    assert client.post("/m/api/command", json={"cmd": "wifi_test"}).status_code == 200
    assert client.post("/m/api/command", json={"cmd": "reboot"}).status_code == 400
    assert "Runs when the Sticky wakes" in client.get("/m/settings").text
    assert client.appmod.state.take_commands() == [{"cmd": "wifi_test"}, {"cmd": "ota"}]


def test_status_and_reports(client):
    signed_in(client)
    st = client.appmod.state
    st.device_seen("10.0.0.5", "os-1", "deck", telemetry={"battery": 64, "rssi": -60, "ssid": "Home%20Net"})
    st.device_report("wifi_test", {"ok": True, "ssid": "Home Net", "rssi": -60, "lan_ms": 40, "public_ms": 200})
    st.device_report("ota", {"result": "up to date"})
    s = client.get("/m/api/status").json()
    assert s["device"]["battery"] == 64 and s["device"]["ssid"] == "Home Net" and s["device"]["bars"] == 3
    assert s["device"]["online"] and s["device"]["firmware"] == "os-1"
    assert [r["label"] for r in s["reports"]] == ["Wi-Fi test", "Update"]
    assert "home 40 ms" in s["reports"][0]["text"]
    assert "64%" in client.get("/m/").text


# ---- photo and note --------------------------------------------------------------------------
def test_photo_and_note_from_phone(client):
    signed_in(client)
    assert client.post("/m/api/note", json={"text": "Back by 7", "from": "S"}).json()["ok"]
    assert client.appmod.live.data()["note"]["text"] == "Back by 7"
    assert client.post("/m/api/note", json={"text": "  "}).status_code == 400
    buf = io.BytesIO()
    Image.new("RGB", (900, 600), (90, 120, 160)).save(buf, "JPEG")
    r = client.post("/m/api/photo", files={"file": ("photo.jpg", buf.getvalue(), "image/jpeg")},
                    params={"caption": "Garden", "sender": "S"})
    assert r.status_code == 200
    assert client.appmod.live.data()["photo"]["caption"] == "Garden"
    r = client.post("/m/api/photo", files={"file": ("x.gif", b"GIF89a" + b"0" * 2000, "image/gif")})
    assert r.status_code == 400
    # the token API uses the same code
    r = client.post("/api/fridge/photo", files={"file": ("a.png", buf.getvalue(), "image/png")},
                    headers={"X-Sticky-Token": "t"})
    assert r.status_code == 200 and len(client.appmod.live.photos()) == 2
