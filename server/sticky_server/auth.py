"""Who may call an endpoint: the device (its token) or a phone that scanned the QR (the phone key)."""

from __future__ import annotations

import secrets
from typing import Callable

from fastapi import HTTPException, Request

from .config import Settings
from .prefs import Prefs


def device_token_ok(request: Request, settings: Settings) -> bool:
    if not settings.token:
        return True
    supplied = (
        request.headers.get("x-sticky-token")
        or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        or request.query_params.get("token", "")
    )
    return bool(supplied) and secrets.compare_digest(supplied, settings.token)


def phone_key_ok(request: Request, prefs: Prefs) -> bool:
    k = request.cookies.get("sticky_k") or request.query_params.get("k", "")
    return bool(k) and secrets.compare_digest(k, prefs.phone_key)


def phone_or_token(settings: Settings, prefs: Prefs) -> Callable[[Request], None]:
    """FastAPI dependency: the device token, or the phone key (cookie `sticky_k` or `?k=`)."""

    def guard(request: Request) -> None:
        if device_token_ok(request, settings) or phone_key_ok(request, prefs):
            return
        raise HTTPException(401, "bad token or phone key")

    return guard
