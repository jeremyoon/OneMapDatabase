"""Async HTTP client for the OneMap routing API with retry, caching, and rate limiting."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

from .auth import TokenManager
from .config import (
    ROUTE_URL, ROUTE_PARAMS_BASE, HEADERS,
    MAX_RETRIES, RETRY_BACKOFF_BASE, CONCURRENCY,
)
from .rate_limiter import RateLimiter

log = logging.getLogger(__name__)


class RouteClient:
    """Async client for OneMap's routing endpoint."""

    def __init__(
        self,
        rate_limiter: RateLimiter,
        token_manager: TokenManager | None = None,
        concurrency: int = CONCURRENCY,
    ) -> None:
        self.rate_limiter = rate_limiter
        self._token_mgr = token_manager or TokenManager()
        self._semaphore = asyncio.Semaphore(concurrency)
        self._session: aiohttp.ClientSession | None = None
        self.total_requests = 0
        self.total_errors = 0
        self.total_cached = 0

    async def __aenter__(self) -> RouteClient:
        # Fetch token synchronously (blocks briefly, happens once)
        token = await asyncio.to_thread(lambda: self._token_mgr.token)
        headers = {**HEADERS, "Authorization": token}
        self._session = aiohttp.ClientSession(headers=headers)
        return self

    async def __aexit__(self, *exc) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    async def fetch_route(
        self,
        start: str,
        end: str,
        etag: str | None = None,
    ) -> tuple[int, str | None, str]:
        """Fetch a route from the API.

        Args:
            start: "lat,lon" of origin
            end: "lat,lon" of destination
            etag: Optional ETag for conditional request

        Returns:
            (status_code, etag, response_body)
            - 200: new response
            - 304: not modified (body is empty)
            - 400: unreachable / no route
            - -1: all retries exhausted
        """
        params = {
            **ROUTE_PARAMS_BASE,
            "start": start,
            "end": end,
        }

        headers = {}
        if etag:
            headers["If-None-Match"] = etag

        for attempt in range(MAX_RETRIES):
            await self.rate_limiter.acquire()

            async with self._semaphore:
                try:
                    assert self._session is not None
                    async with self._session.get(
                        ROUTE_URL, params=params, headers=headers, timeout=aiohttp.ClientTimeout(total=30),
                    ) as resp:
                        self.total_requests += 1
                        status = resp.status
                        resp_etag = resp.headers.get("ETag")
                        body = await resp.text()

                        if status == 200:
                            self.rate_limiter.maybe_increase()
                            return status, resp_etag, body

                        if status == 304:
                            self.rate_limiter.maybe_increase()
                            return status, resp_etag, ""

                        if status in (400, 404):
                            # No route / unreachable — not retryable
                            return status, None, body

                        if status in (429, 503):
                            self.total_errors += 1
                            self.rate_limiter.on_error()
                            wait = RETRY_BACKOFF_BASE ** (attempt + 1)
                            log.warning(
                                "Rate limited (%d), backing off %.1fs (rate now %.0f/min)",
                                status, wait, self.rate_limiter.rate_per_min,
                            )
                            await asyncio.sleep(wait)
                            continue

                        if status == 401:
                            # Token expired — refresh and retry
                            log.warning("401 Unauthorized — refreshing token")
                            token = await asyncio.to_thread(lambda: self._token_mgr.token)
                            self._session._default_headers["Authorization"] = token
                            continue

                        if status == 403:
                            self.total_errors += 1
                            log.error("403 Forbidden — check User-Agent and Referer headers")
                            return status, None, body

                        # Other errors — retry
                        self.total_errors += 1
                        log.warning("Unexpected status %d, retrying (%d/%d)", status, attempt + 1, MAX_RETRIES)
                        await asyncio.sleep(RETRY_BACKOFF_BASE ** attempt)

                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    self.total_errors += 1
                    log.warning("Request error: %s, retrying (%d/%d)", exc, attempt + 1, MAX_RETRIES)
                    await asyncio.sleep(RETRY_BACKOFF_BASE ** attempt)

        log.error("All retries exhausted for %s → %s", start, end)
        return -1, None, ""
