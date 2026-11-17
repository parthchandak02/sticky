"""Settings on the device: deck, actions, keyboard, countdowns, device reports and telemetry."""

import json
import sys
from datetime import date, datetime, timedelta
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from sticky_server.device_settings import add_months, shift_date


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("STICKY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STICKY_TOKEN", "t")
    monkeypatch.setenv("STICKY_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("STICKY_CCUSAGE_CMD", "true")
    monkeypatch.setenv("STICKY_LAN_URL", "http://192.168.1.5:8787")
    monkeypatch.setenv("STICKY_PUBLIC_URL", "")
    for mod in [m for m in sys.modules if m.startswith("sticky_server")]:
        del sys.modules[mod]
    from sticky_server import app as appmod

    with TestClient(appmod.app, headers={"X-Sticky-Token": "t"}) as c:
        c.appmod = appmod
        yield c


def act(client, frame, action):
    r = client.post("/api/action", json={"frame": frame, "action": action})
    assert r.status_code == 200, r.text
    return r.json()


def type_text(client, text):
    for ch in text:
        act(client, "keyboard", "key:space" if ch == " " else f"key:{ch}")


# ---- deck --------------------------------------------------------------------------------
def test_deck_has_settings_last_servers_and_commands(client):
    prefs = client.appmod.prefs
    prefs.update(deck=["today", "note"], chime=False, sleep_minutes=60)
    client.appmod.state.queue_command({"cmd": "wifi_test"})
    deck = client.get("/screen/deck").json()
    assert deck["deck"] == ["today", "note", "settings"]
    assert deck["start"] == "today"
    assert deck["servers"] == ["http://192.168.1.5:8787"]
    assert deck["do"] == [{"cmd": "wifi_test"}]
    assert deck["sleep_seconds"] == 3600
    assert "settings" in deck["frames"] and "keyboard" in deck["frames"]
    assert client.get("/screen/deck").json()["do"] == []  # drained
    # A waiting prompt starts on approve, but the chime follows the setting.
    client.post("/api/permission", json={"session_id": "s9", "tool_name": "Bash", "sticky_host": "m"})
    deck = client.get("/screen/deck").json()
    assert deck["start"] == "approve" and deck["chime"] is False
    prefs.update(chime=True)
    assert client.get("/screen/deck").json()["chime"] is True


# ---- simple actions ------------------------------------------------------------------------
def test_open_back_and_device_commands(client):
    assert act(client, "settings", "open:settings_wifi") == {"next": "settings_wifi", "refresh": "full"}
    assert act(client, "settings_wifi", "back") == {"next": "settings", "refresh": "full"}
    assert act(client, "qr_photo", "back")["next"] == "settings"
    assert act(client, "settings", "back")["next"] == "board"
    assert act(client, "board", "back")["next"] == "board"  # the old chain still answers
    for cmd in ("ota", "wifi_test", "wifi_scan", "portal", "reboot"):
        assert act(client, "settings", f"do:{cmd}") == {"next": "settings", "refresh": "partial", "do": [{"cmd": cmd}]}
    assert client.post("/api/action", json={"frame": "settings", "action": "do:format"}).status_code == 400
    # page:next / page:prev belong to the reader, not to Settings
    assert client.post("/api/action", json={"frame": "reader", "action": "page:next"}).status_code == 200  # the reader handles it


def test_pages_chime_sleep(client):
    prefs = client.appmod.prefs
    assert act(client, "settings_pages", "page:toggle:today") == {"next": "settings_pages", "refresh": "partial"}
    assert "today" not in prefs.deck()
    act(client, "settings_pages", "page:toggle:today")
    assert prefs.deck()[:2] == ["board", "today"]  # back in its place
    act(client, "settings_pages", "page:toggle:reader")
    assert prefs.deck()[-1] == "reader"
    for p in list(prefs.deck()):
        act(client, "settings_pages", f"page:toggle:{p}")
    assert len(prefs.deck()) == 1  # never empty
    chime = prefs.chime()
    act(client, "settings_pages", "chime:toggle")
    assert prefs.chime() is not chime
    act(client, "settings_pages", "sleep:120")
    assert prefs.sleep_minutes() == 120
    act(client, "settings_pages", "sleep:1")
    assert prefs.sleep_minutes() == 5


# ---- keyboard ------------------------------------------------------------------------------
def test_wifi_password_keyboard(client):
    r = act(client, "settings_wifi", "wifi:pick:Neighbours")
    assert r == {"next": "keyboard", "refresh": "full"}
    view = client.appmod.device.kb_view()
    assert view["masked"] and view["label"] == "Password for Neighbours" and not view["shift"]
    type_text(client, "pa")
    assert act(client, "keyboard", "key:shift") == {"next": "keyboard", "refresh": "partial"}
    type_text(client, "ss")  # shift is one letter only
    act(client, "keyboard", "key:123")
    type_text(client, "4!")
    assert client.appmod.device.kb_view()["display"] == "•" * 5 + "!"  # the key just typed shows
    act(client, "keyboard", "key:abc")
    type_text(client, "x")
    act(client, "keyboard", "key:back")
    view = client.appmod.device.kb_view()
    assert view["display"] == "•" * 6 and view["count"] == 6
    act(client, "keyboard", "key:show")
    assert client.appmod.device.kb_view()["display"] == "paSs4!"
    # Too short for WPA: stays on the keyboard with a message.
    r = act(client, "keyboard", "key:ok")
    assert r["next"] == "keyboard" and "8" in client.appmod.device.kb_view()["error"]
    act(client, "keyboard", "key:space")
    type_text(client, "zz")
    r = act(client, "keyboard", "key:ok")
    assert r == {"next": "settings_wifi", "refresh": "full",
                 "do": [{"cmd": "wifi_add", "ssid": "Neighbours", "pass": "paSs4! zz"}]}
    assert client.appmod.device.kb is None


def test_open_network_joins_without_keyboard_and_forget(client):
    client.post("/api/device/report", json={"cmd": "wifi_scan", "networks": [
        {"ssid": "Library Guest", "rssi": -70, "secure": False, "saved": False}]})
    r = act(client, "settings_wifi", "wifi:pick:Library Guest")
    assert r["do"] == [{"cmd": "wifi_add", "ssid": "Library Guest", "pass": ""}]
    r = act(client, "settings_wifi", "wifi:forget:Studio")
    assert r == {"next": "settings_wifi", "refresh": "partial", "do": [{"cmd": "wifi_forget", "ssid": "Studio"}]}


def test_keyboard_cancel_and_note(client):
    act(client, "settings_wifi", "wifi:pick:Studio")
    assert act(client, "keyboard", "key:cancel") == {"next": "settings_wifi", "refresh": "full"}
    assert act(client, "settings", "edit:note") == {"next": "keyboard", "refresh": "full"}
    assert client.appmod.device.kb_view()["shift"] is True  # a new note starts with a capital
    type_text(client, "hi there")
    assert act(client, "keyboard", "key:ok") == {"next": "settings", "refresh": "full"}
    note = json.loads((client.appmod.settings.fridge_dir / "note.json").read_text())
    assert note["text"] == "Hi there"
    # Editing again starts from the pinned text.
    act(client, "settings", "edit:note")
    assert client.appmod.device.kb_view()["display"] == "Hi there"


# ---- countdowns ------------------------------------------------------------------------------
def test_month_math():
    assert add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert add_months(date(2026, 12, 15), 1) == date(2027, 1, 15)
    assert add_months(date(2027, 1, 15), -1) == date(2026, 12, 15)
    assert add_months(date(2027, 3, 31), -1) == date(2027, 2, 28)
    assert shift_date(date(2027, 1, 1), "-1w") == date(2026, 12, 25)
    assert shift_date(date(2027, 1, 1), "+1d") == date(2027, 1, 2)


def test_countdown_editing(client):
    prefs = client.appmod.prefs
    assert act(client, "countdowns", "cd:new") == {"next": "keyboard", "refresh": "full"}
    type_text(client, "lisbon")
    assert act(client, "keyboard", "key:ok") == {"next": "countdowns", "refresh": "full"}
    [cd] = prefs.countdowns()
    today = datetime.now(client.appmod.device.tz).date()
    assert cd["title"] == "Lisbon" and cd["date"] == (today + timedelta(days=30)).isoformat()
    prefs.save_countdowns([{**cd, "date": "2027-01-31"}])
    assert act(client, "countdowns", f"cd:{cd['id']}:+1m") == {"next": "countdowns", "refresh": "partial"}
    assert prefs.countdowns()[0]["date"] == "2027-02-28"
    act(client, "countdowns", f"cd:{cd['id']}:-1w")
    act(client, "countdowns", f"cd:{cd['id']}:+1d")
    assert prefs.countdowns()[0]["date"] == "2027-02-22"
    act(client, "countdowns", f"cd:{cd['id']}:title")
    act(client, "keyboard", "key:back")
    type_text(client, "!")
    act(client, "keyboard", "key:ok")
    assert prefs.countdowns()[0]["title"] == "Lisbo!"
    assert act(client, "countdowns", f"cd:{cd['id']}:delete") == {"next": "countdowns", "refresh": "full"}
    assert prefs.countdowns() == []
    # A countdown deleted elsewhere: just redraw.
    assert act(client, "countdowns", "cd:gone:+1d") == {"next": "countdowns", "refresh": "partial"}


# ---- reports and telemetry --------------------------------------------------------------------
def test_device_report(client):
    assert client.post("/api/device/report", json={"ok": True}).status_code == 400
    assert client.post("/api/device/report", json={"cmd": "ota"}, headers={"X-Sticky-Token": "x"}).status_code == 401
    r = client.post("/api/device/report", json={"cmd": "wifi_test", "ok": True, "ssid": "Home 5G", "rssi": -58,
                                                "ip": "192.168.1.42", "lan_ms": 38, "public_ms": -1})
    assert r.json() == {"ok": True}
    client.post("/api/device/report", json={"cmd": "wifi_scan", "networks": [
        {"ssid": "Studio", "rssi": -80, "secure": True, "saved": True},
        {"ssid": "Home 5G", "rssi": -50, "secure": True, "saved": True},
        {"ssid": "", "rssi": -20}, {"ssid": "Studio", "rssi": -60}]})
    reports = client.appmod.state.reports()
    assert reports["wifi_test"]["lan_ms"] == 38 and "at" in reports["wifi_test"]
    assert [n["ssid"] for n in reports["wifi_scan"]["networks"]] == ["Home 5G", "Studio"]
    st = client.appmod.device.status()
    assert st["lan_ms"] == "38 ms" and st["public_ms"] == "failed" and st["tested"] == "just now"
    rows = client.appmod.device.wifi(st)["rows"]
    assert {r["ssid"] for r in rows} == {"Home 5G", "Studio"}
    client.post("/api/device/report", json={"cmd": "wifi_add", "ok": True, "saved": ["Studio", "Home 5G"]})
    assert client.appmod.device.status()["saved"] == ["Studio", "Home 5G"]


def test_telemetry_headers(client):
    h = {"X-Sticky-Ssid": quote("Home 5G, upstairs"), "X-Sticky-Ip": "192.168.1.42",
         "X-Sticky-Wifi-Saved": ",".join(quote(s, safe="") for s in ["Home 5G, upstairs", "Studio"]),
         "X-Sticky-Ota": quote("up to date"), "X-Sticky-Ota-Age": "125", "X-Sticky-Wake": "key",
         "X-Sticky-Usb": "1", "X-Sticky-Via": "public", "X-Sticky-Uptime": "11520", "X-Sticky-Rssi": "-61",
         "X-Sticky-Orient": "landscape", "X-Sticky-Battery": "oops"}
    client.get("/screen/deck", headers=h)
    dev = client.appmod.state.latest_device()
    assert dev["ssid"] == "Home 5G, upstairs" and dev["ip"] == "192.168.1.42"
    assert dev["wifi_saved"] == ["Home 5G, upstairs", "Studio"]
    assert dev["ota"] == "up to date" and dev["ota_age"] == 125 and dev["uptime"] == 11520
    assert dev["usb"] == 1 and dev["via"] == "public" and dev["wake"] == "key" and dev["rssi"] == -61
    assert "battery" not in dev  # a garbled number is dropped
    st = client.appmod.device.status()
    assert st["bars"] == 3 and st["via"] == "public" and st["usb"] is True and st["wake"] == "Button"
    assert st["ota_ago"] == "2h ago" and st["uptime"] == "3h 12m"


def test_qr_links(client, tmp_path):
    from dataclasses import replace

    from sticky_server.device_settings import DeviceSettings
    from sticky_server.prefs import Prefs

    dev = client.appmod.device
    assert dev.qr("qr_photo")["link"].startswith("http://192.168.1.5:8787/m/photo?k=")
    client.appmod.prefs.update(public_url="https://sticky.example.com")
    q = dev.qr("qr_book")
    assert q["host"] == "sticky.example.com" and q["link"].startswith("https://sticky.example.com/m/book?k=")
    assert [t["on"] for t in q["tabs"]] == [False, False, False, True]
    bare = replace(client.appmod.settings, lan_url="", public_url="")
    none = DeviceSettings(bare, client.appmod.state, Prefs(tmp_path / "p2.json", bare))
    assert none.qr("qr_phone")["link"] == ""  # the template then says to set STICKY_PUBLIC_URL


def test_settings_frames_render(client):
    """Every Settings frame renders with live data and has its controls."""
    try:
        r = client.get("/screen/settings.json")
    except Exception as exc:  # no Chromium here
        pytest.skip(f"no browser: {exc}")
    acts = {h["action"] for h in r.json()["hotspots"]}
    assert {"open:settings_wifi", "do:wifi_test", "do:ota", "edit:note", "open:qr_phone"} <= acts
    act(client, "settings_wifi", "wifi:pick:Studio")
    keys = {h["action"] for h in client.get("/screen/keyboard.json").json()["hotspots"]}
    assert {"key:q", "key:shift", "key:123", "key:back", "key:space", "key:ok", "key:cancel", "key:show"} <= keys
    for frame in ("settings_wifi", "settings_update", "settings_pages", "countdowns", "qr_phone", "qr_book"):
        assert client.get(f"/screen/{frame}.png").status_code == 200, frame
