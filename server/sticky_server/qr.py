"""QR codes for the Sticky's screens, and the phone links they carry."""

from __future__ import annotations

import segno

from .prefs import Prefs


def phone_link(prefs: Prefs, page: str = "") -> str:
    """Link to a phone page, with the phone key. Public URL when set, else the LAN URL."""
    base = prefs.public_url() or prefs.lan_url()
    return f"{base}/m/{page}?k={prefs.phone_key}" if base else ""


def wifi_payload(ssid: str, password: str) -> str:
    special = set('\\;,:"')
    esc = lambda v: "".join("\\" + c if c in special else c for c in v)  # noqa: E731
    return f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(password)};;"


def svg(text: str, size: int) -> str:
    """Crisp black-on-white SVG, `size` px square, quiet zone included. For Jinja: {{ qr_svg(url, 240)|safe }}."""
    q = segno.make(text, error="m", micro=False)
    rows = list(q.matrix_iter(scale=1, border=2))
    n = len(rows)
    rects = "".join(f'<rect x="{x}" y="{y}" width="1" height="1"/>'
                    for y, row in enumerate(rows) for x, on in enumerate(row) if on)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" width="{size}" height="{size}" '
            f'shape-rendering="crispEdges"><rect width="{n}" height="{n}" fill="#fff"/>'
            f'<g fill="#000">{rects}</g></svg>')
