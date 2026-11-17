"""Screenshot the phone pages (/m/) with fictional demo data, for docs/assets/phone/.

Starts the server on a free port with a temp data dir, serves a demo calendar from a local file,
and drives Chromium at 390x844, 2x. Usage: uv run python scripts/phone_shots.py [out_dir]
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def demo_ics(days: list[tuple[int, str, int]]) -> str:
    today = date.today()
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//sticky demo//EN"]
    for i, (offset, title, hour) in enumerate(days):
        d = datetime.combine(today + timedelta(days=offset), datetime.min.time()).replace(hour=hour)
        lines += ["BEGIN:VEVENT", f"UID:demo-{i}@sticky", f"DTSTART:{d:%Y%m%dT%H%M%S}",
                  f"DTEND:{d + timedelta(hours=1):%Y%m%dT%H%M%S}", f"SUMMARY:{title}", "END:VEVENT"]
    return "\r\n".join(lines + ["END:VCALENDAR"]) + "\r\n"


def seed(data: Path, ics_base: str) -> str:
    today = date.today()
    key = "demo-phone-key"
    (data / "fridge" / "photos").mkdir(parents=True)
    shutil.copy(REPO / "screens/demo/bali.jpg", data / "fridge/photos/20261101-090000.jpg")
    (data / "fridge/photos/20261101-090000.json").write_text(json.dumps({"caption": "Rice terraces", "from": "Sam"}))
    shutil.copy(REPO / "screens/demo/bali.jpg", data / "fridge/photos/20261102-090000.jpg")
    (data / "fridge/note.json").write_text(json.dumps({"text": "Dumplings tonight? I'll bring the chilli oil.",
                                                       "from": "Sam", "at": time.time() - 3 * 3600}))
    cd = lambda i, t, n: {"id": i, "title": t, "date": (today + timedelta(days=n)).isoformat()}  # noqa: E731
    (data / "prefs.json").write_text(json.dumps({
        "phone_key": key, "city": "Lisbon, PT", "lat": "38.7167", "lon": "-9.1333",
        "calendars": [{"name": "Home", "url": f"{ics_base}/home.ics"},
                      {"name": "Work", "url": f"{ics_base}/work.ics"},
                      {"name": "Old club", "url": f"{ics_base}/missing.ics"}],
        "countdowns": [cd("a1", "Lisbon", 47), cd("a2", "Passport renewal", 12), cd("a3", "Book the flights", 5),
                       cd("a4", "Sam's birthday", 1)],
        "deck": ["board", "today", "countdown", "photo", "note"], "chime": True, "sleep_minutes": 30}))
    now = time.time()
    (data / "state.json").write_text(json.dumps({
        "devices": {"192.168.1.40": {"address": "192.168.1.40", "firmware": "os-0.9.4", "page": "deck",
                                     "seen_at": now - 240, "battery": 72, "rssi": -58, "ssid": "Home"}},
        "reports": {"wifi_test": {"ok": True, "ssid": "Home", "rssi": -58, "lan_ms": 41, "public_ms": 212,
                                  "at": now - 1800},
                    "ota": {"result": "up to date", "at": now - 7200}}}))
    return key


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else REPO / "docs/assets/phone").resolve()
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="sticky-phone-"))
    cal_dir = tmp / "cal"
    cal_dir.mkdir()
    (cal_dir / "home.ics").write_text(demo_ics([(0, "Dinner at home", 19), (2, "Dentist", 9), (5, "Market", 10)]))
    (cal_dir / "work.ics").write_text(demo_ics([(1, "Design review", 15), (3, "Standup", 10)]))
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(cal_dir), **k)  # noqa: E731
    http.server.SimpleHTTPRequestHandler.log_message = lambda *a: None
    cal_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=cal_srv.serve_forever, daemon=True).start()
    ics_base = f"http://127.0.0.1:{cal_srv.server_address[1]}"

    data = tmp / "data"
    data.mkdir()
    key = seed(data, ics_base)
    port = free_port()
    env = {**os.environ, "STICKY_DATA_DIR": str(data), "STICKY_TOKEN": "demo-token", "STICKY_PORT": str(port),
           "STICKY_HOST": "127.0.0.1", "STICKY_ENV_FILE": str(tmp / "none.env"), "STICKY_CCUSAGE_CMD": "true",
           "STICKY_TZ": "Europe/Lisbon"}
    srv = subprocess.Popen([sys.executable, "-m", "sticky_server.app"], env=env, cwd=REPO,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                httpx.get(base + "/healthz", timeout=0.5)
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        h = {"Cookie": f"sticky_k={key}"}
        for i in range(3):  # fill in each calendar's status, as a test from the phone would
            httpx.post(f"{base}/m/api/calendars/{i}/test", headers=h, timeout=15)
        jobs = {"base": base, "key": key, "out": str(out), "photo": str(REPO / "screens/demo/bali.jpg")}
        subprocess.run(["node", str(REPO / "scripts/shoot_phone.mjs"), json.dumps(jobs)], check=True, cwd=REPO)
    finally:
        srv.terminate()
        srv.wait(5)
        cal_srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"phone shots in {out}")


if __name__ == "__main__":
    main()
