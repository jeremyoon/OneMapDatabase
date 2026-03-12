"""Main async pipeline orchestrating sampling, fetching, parsing, and persistence."""

from __future__ import annotations

import asyncio
import logging

from .client import RouteClient
from .config import (
    COMMIT_BATCH_SIZE, PHASE3_BATCH_SIZE, PHASE3_PLATEAU_THRESHOLD,
    PHASE4_BATCH_SIZE, PHASE4_PLATEAU_THRESHOLD, PHASE4_MAX_ROUNDS,
    GRID_CELL_KM,
)
from .endpoints import build_grid_index, load_postal_endpoints
from .monitor import Monitor
from .parser import parse_route_response
from .persistence import Database
from .rate_limiter import RateLimiter
from .sampler import (
    phase1_adjacent_grid, phase2_cross_island, phase3_gap_fill,
    phase4_local_streets, phase5_reverse_edges, phase6_landed_estates,
)

log = logging.getLogger(__name__)


async def run_pipeline(
    rate_per_min: float = 80,
    concurrency: int = 10,
    max_routes: int = 50000,
    resume: bool = True,
) -> None:
    """Run the full 3-phase scraping pipeline."""
    log.info("Loading postal endpoints from GeoJSON...")
    endpoints = await asyncio.to_thread(load_postal_endpoints)
    log.info("Loaded %d unique postal endpoints", len(endpoints))

    grid = build_grid_index(endpoints)
    log.info("Built grid index: %d occupied cells", len(grid))

    db = Database()
    limiter = RateLimiter(rate_per_min)
    monitor = Monitor()

    existing_pairs = db.count_pairs("done")
    if resume and existing_pairs > 0:
        log.info("Resuming — %d pairs already completed", existing_pairs)

    routes_done = existing_pairs if resume else 0

    monitor.total_nodes = db.count_nodes()
    monitor.total_edges = db.count_edges()

    async with RouteClient(limiter, concurrency=concurrency) as client:
        monitor.start()

        try:
            # Phase 1: Adjacent grid cells
            if routes_done < max_routes:
                routes_done = await _run_phase(
                    phase=1,
                    pairs=phase1_adjacent_grid(grid, endpoints),
                    db=db, client=client, limiter=limiter, monitor=monitor,
                    routes_done=routes_done, max_routes=max_routes,
                )

            # Phase 2: Cross-island
            if routes_done < max_routes:
                routes_done = await _run_phase(
                    phase=2,
                    pairs=phase2_cross_island(endpoints),
                    db=db, client=client, limiter=limiter, monitor=monitor,
                    routes_done=routes_done, max_routes=max_routes,
                )

            # Phase 3: Gap filling (iterative)
            if routes_done < max_routes:
                phase3_round = 0
                while routes_done < max_routes:
                    phase3_round += 1
                    edges_before = db.count_edges()

                    edges_per_cell = await asyncio.to_thread(
                        db.get_edges_per_grid_cell, GRID_CELL_KM
                    )
                    pairs = phase3_gap_fill(
                        grid, endpoints, edges_per_cell,
                        batch_size=PHASE3_BATCH_SIZE,
                    )

                    if not pairs:
                        log.info("Phase 3: No more gap-fill pairs to generate")
                        break

                    routes_done = await _run_phase(
                        phase=3,
                        pairs=pairs,
                        db=db, client=client, limiter=limiter, monitor=monitor,
                        routes_done=routes_done, max_routes=max_routes,
                    )

                    edges_after = db.count_edges()
                    new_ratio = (
                        (edges_after - edges_before) / edges_after
                        if edges_after > 0 else 1.0
                    )
                    log.info(
                        "Phase 3 round %d: %d new edges (%.2f%% of total)",
                        phase3_round, edges_after - edges_before, new_ratio * 100,
                    )

                    if new_ratio < PHASE3_PLATEAU_THRESHOLD:
                        log.info("Phase 3: Plateau detected (%.2f%% < %.2f%%), stopping",
                                 new_ratio * 100, PHASE3_PLATEAU_THRESHOLD * 100)
                        break

            # Phase 4: Intra-cell local street discovery
            if routes_done < max_routes:
                phase4_round = 0
                while routes_done < max_routes:
                    phase4_round += 1

                    if phase4_round > PHASE4_MAX_ROUNDS:
                        log.info("Phase 4: Max rounds (%d) reached, stopping", PHASE4_MAX_ROUNDS)
                        break

                    edges_before = db.count_edges()
                    routes_before = routes_done

                    edges_per_cell = await asyncio.to_thread(
                        db.get_edges_per_grid_cell, GRID_CELL_KM
                    )
                    pairs = phase4_local_streets(
                        grid, endpoints, edges_per_cell,
                        batch_size=PHASE4_BATCH_SIZE,
                    )

                    if not pairs:
                        log.info("Phase 4: No unsaturated cells left")
                        break

                    routes_done = await _run_phase(
                        phase=4,
                        pairs=pairs,
                        db=db, client=client, limiter=limiter, monitor=monitor,
                        routes_done=routes_done, max_routes=max_routes,
                    )

                    edges_after = db.count_edges()
                    new_edges = edges_after - edges_before
                    routes_this_round = routes_done - routes_before
                    edges_per_route = new_edges / max(routes_this_round, 1)
                    new_ratio = new_edges / edges_after if edges_after > 0 else 1.0

                    log.info(
                        "Phase 4 round %d: %d new edges (%.2f%% of total, %.1f edges/route)",
                        phase4_round, new_edges, new_ratio * 100, edges_per_route,
                    )

                    if new_ratio < PHASE4_PLATEAU_THRESHOLD:
                        log.info("Phase 4: Plateau detected (%.2f%% < %.2f%%), stopping",
                                 new_ratio * 100, PHASE4_PLATEAU_THRESHOLD * 100)
                        break

            # Phase 5: Discover reverse-direction edges
            if routes_done < max_routes:
                log.info("Phase 5: Finding missing reverse edges...")
                missing_reverse = await asyncio.to_thread(db.get_missing_reverse_edges)
                log.info("Phase 5: %d edges missing reverse direction", len(missing_reverse))

                if missing_reverse:
                    phase5_round = 0
                    while routes_done < max_routes and missing_reverse:
                        phase5_round += 1
                        if phase5_round > 5:
                            log.info("Phase 5: Max rounds reached, stopping")
                            break

                        edges_before = db.count_edges()
                        pairs = phase5_reverse_edges(missing_reverse, batch_size=500)

                        if not pairs:
                            break

                        routes_done = await _run_phase(
                            phase=5,
                            pairs=pairs,
                            db=db, client=client, limiter=limiter, monitor=monitor,
                            routes_done=routes_done, max_routes=max_routes,
                        )

                        edges_after = db.count_edges()
                        new_edges = edges_after - edges_before
                        log.info(
                            "Phase 5 round %d: %d new edges",
                            phase5_round, new_edges,
                        )

                        # Re-check what's still missing
                        missing_reverse = await asyncio.to_thread(
                            db.get_missing_reverse_edges
                        )
                        log.info("Phase 5: %d edges still missing reverse", len(missing_reverse))

            # Phase 6: Landed estate / sparse cell exhaustive coverage
            if routes_done < max_routes:
                log.info("Phase 6: Targeting sparse cells (landed estates)...")
                edges_per_cell = await asyncio.to_thread(
                    db.get_edges_per_grid_cell, GRID_CELL_KM
                )
                pairs = phase6_landed_estates(
                    grid, endpoints, edges_per_cell,
                    batch_size=400,
                )
                if pairs:
                    edges_before = db.count_edges()
                    routes_done = await _run_phase(
                        phase=6,
                        pairs=pairs,
                        db=db, client=client, limiter=limiter, monitor=monitor,
                        routes_done=routes_done, max_routes=max_routes,
                    )
                    new_edges = db.count_edges() - edges_before
                    log.info("Phase 6: %d new edges from sparse cells", new_edges)

        finally:
            await monitor.stop()
            db.close()

    log.info(
        "Pipeline complete: %d routes, %d nodes, %d edges",
        routes_done, monitor.total_nodes, monitor.total_edges,
    )


async def _run_phase(
    phase: int,
    pairs: list[tuple[str, str]],
    db: Database,
    client: RouteClient,
    limiter: RateLimiter,
    monitor: Monitor,
    routes_done: int,
    max_routes: int,
) -> int:
    """Execute a batch of route queries for a single phase."""
    monitor.phase = f"P{phase}"
    monitor.routes_total = min(routes_done + len(pairs), max_routes)

    db.begin()

    for start, end in pairs:
        if routes_done >= max_routes:
            break

        # Skip already-queried pairs
        if db.is_pair_queried(start, end):
            continue

        # Check cache
        etag, cached_body = db.get_cached_route(start, end)

        status, new_etag, body = await client.fetch_route(start, end, etag=etag)

        if status == 304 and cached_body:
            body = cached_body
            client.total_cached += 1
            monitor.cached_hits += 1
        elif status == 200:
            db.save_route_cache(start, end, status, new_etag, body)
        elif status in (400, 404):
            db.mark_pair(start, end, phase, status="no_route")
            db.maybe_commit()
            routes_done += 1
            monitor.routes_done = routes_done
            monitor.rate_per_min = limiter.rate_per_min
            continue
        else:
            monitor.errors += 1
            db.mark_pair(start, end, phase, status="error")
            db.maybe_commit()
            routes_done += 1
            monitor.routes_done = routes_done
            continue

        # Parse response
        result = parse_route_response(body, start, end)
        if result:
            nn = db.upsert_nodes(result.nodes)
            ne = db.upsert_edges(result.edges)
            monitor.new_nodes += nn
            monitor.new_edges += ne
            monitor.total_nodes = db.count_nodes()
            monitor.total_edges = db.count_edges()

        db.mark_pair(start, end, phase, status="done")
        db.maybe_commit()

        routes_done += 1
        monitor.routes_done = routes_done
        monitor.rate_per_min = limiter.rate_per_min

    db.commit()
    return routes_done
