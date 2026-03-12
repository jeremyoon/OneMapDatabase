"""OneMap API token authentication.

Requires ONEMAP_EMAIL and ONEMAP_PASSWORD environment variables.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.request

from .config import TOKEN_URL

log = logging.getLogger(__name__)

# Refresh 1 hour before expiry to be safe
_REFRESH_MARGIN_S = 3600


class TokenManager:
    """Manages OneMap API access tokens with auto-refresh."""

    def __init__(self) -> None:
        self._token: str | None = None
        self._expires_at: float = 0.0

    @property
    def token(self) -> str:
        """Get a valid token, refreshing if needed."""
        if self._token is None or time.monotonic() > self._expires_at:
            self._refresh()
        return self._token  # type: ignore[return-value]

    def _refresh(self) -> None:
        email = os.environ.get("ONEMAP_EMAIL", "")
        password = os.environ.get("ONEMAP_PASSWORD", "")

        if not email or not password:
            raise RuntimeError(
                "Set ONEMAP_EMAIL and ONEMAP_PASSWORD environment variables. "
                "Register at https://www.onemap.gov.sg/apidocs/"
            )

        payload = json.dumps({"email": email, "password": password}).encode()
        req = urllib.request.Request(
            TOKEN_URL,
            data=payload,
            headers={"Content-Type": "application/json"},
        )

        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())

        self._token = data["access_token"]
        # Token is valid for ~3 days; refresh 1 hour early
        expiry_ts = float(data.get("expiry_timestamp", 0))
        if expiry_ts > 0:
            self._expires_at = time.monotonic() + (expiry_ts - time.time()) - _REFRESH_MARGIN_S
        else:
            # Fallback: refresh in 2 days
            self._expires_at = time.monotonic() + 172800

        log.info("Obtained OneMap API token (expires in %.0f hours)",
                 (self._expires_at - time.monotonic()) / 3600)
