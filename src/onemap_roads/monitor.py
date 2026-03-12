"""Live progress reporting for the scraping pipeline."""

from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger(__name__)


class Monitor:
    """Periodic console stats reporter."""

    def __init__(self, interval_s: float = 15.0) -> None:
        self.interval_s = interval_s
        self.routes_done = 0
        self.routes_total = 0
        self.new_nodes = 0
        self.new_edges = 0
        self.total_nodes = 0
        self.total_edges = 0
        self.errors = 0
        self.cached_hits = 0
        self.rate_per_min = 0.0
        self.phase = ""
        self._start_time = time.monotonic()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._start_time = time.monotonic()
        self._task = asyncio.create_task(self._report_loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._report()

    async def _report_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.interval_s)
                self._report()
        except asyncio.CancelledError:
            pass

    def _report(self) -> None:
        elapsed = time.monotonic() - self._start_time
        rps = self.routes_done / elapsed if elapsed > 0 else 0

        log.info(
            "[%s] %d/%d routes | %.1f routes/s | rate=%.0f/min | "
            "nodes=%d (+%d) | edges=%d (+%d) | errors=%d | cached=%d",
            self.phase or "?",
            self.routes_done,
            self.routes_total,
            rps,
            self.rate_per_min,
            self.total_nodes,
            self.new_nodes,
            self.total_edges,
            self.new_edges,
            self.errors,
            self.cached_hits,
        )
