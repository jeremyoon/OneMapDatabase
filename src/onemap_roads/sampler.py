"""4-phase coverage-adaptive pair sampling."""

from __future__ import annotations

import logging
import math
import random
from typing import Iterator

log = logging.getLogger(__name__)

from .config import (
    PHASE1_ROUTES, PHASE2_ANCHOR_COUNT, PHASE2_ROUTES,
    PHASE3_BATCH_SIZE, PHASE4_PAIRS_PER_CELL, PHASE4_BATCH_SIZE,
    PHASE4_CELL_SATURATION_EDGES,
    GRID_CELL_KM,
)
from .endpoints import coord_str


def _bidirectional(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Add the reverse of every pair so both carriageways are discovered."""
    out: list[tuple[str, str]] = []
    for a, b in pairs:
        out.append((a, b))
        out.append((b, a))
    return out


# ── Neighbor offsets for 8-connected grid cells ──────────────────────
_NEIGHBORS = [
    (-1, -1), (-1, 0), (-1, 1),
    (0, -1),           (0, 1),
    (1, -1),  (1, 0),  (1, 1),
]


def phase1_adjacent_grid(
    grid: dict[tuple[int, int], list[str]],
    endpoints: dict[str, tuple[float, float]],
    max_routes: int = PHASE1_ROUTES,
) -> list[tuple[str, str]]:
    """Generate pairs by routing between random endpoints in neighboring grid cells.

    Returns list of (start_coord_str, end_coord_str).
    """
    pairs: list[tuple[str, str]] = []
    cells = list(grid.keys())

    # Build neighbor map
    cell_set = set(cells)
    neighbor_pairs: list[tuple[tuple[int, int], tuple[int, int]]] = []

    for cell in cells:
        for dr, dc in _NEIGHBORS:
            neighbor = (cell[0] + dr, cell[1] + dc)
            if neighbor in cell_set and cell < neighbor:  # avoid duplicates
                neighbor_pairs.append((cell, neighbor))

    random.shuffle(neighbor_pairs)

    for cell_a, cell_b in neighbor_pairs:
        if len(pairs) >= max_routes:
            break

        pc_a = random.choice(grid[cell_a])
        pc_b = random.choice(grid[cell_b])

        lat_a, lon_a = endpoints[pc_a]
        lat_b, lon_b = endpoints[pc_b]

        pairs.append((coord_str(lat_a, lon_a), coord_str(lat_b, lon_b)))

    return _bidirectional(pairs)


def phase2_cross_island(
    endpoints: dict[str, tuple[float, float]],
    anchor_count: int = PHASE2_ANCHOR_COUNT,
    max_routes: int = PHASE2_ROUTES,
) -> list[tuple[str, str]]:
    """Select anchor points spread across Singapore and route between them.

    Uses a greedy farthest-point sampling to pick anchors.
    """
    all_pcs = list(endpoints.keys())
    if len(all_pcs) < anchor_count:
        anchor_count = len(all_pcs)

    # Greedy farthest-point sampling
    anchors: list[str] = [random.choice(all_pcs)]
    for _ in range(anchor_count - 1):
        best_pc = None
        best_dist = -1.0

        # Sample subset for performance
        sample = random.sample(all_pcs, min(2000, len(all_pcs)))

        for pc in sample:
            lat, lon = endpoints[pc]
            min_dist = min(
                _approx_dist(lat, lon, *endpoints[a]) for a in anchors
            )
            if min_dist > best_dist:
                best_dist = min_dist
                best_pc = pc

        if best_pc:
            anchors.append(best_pc)

    # Generate pairs between anchors
    pairs: list[tuple[str, str]] = []
    anchor_coords = [(pc, endpoints[pc]) for pc in anchors]

    for i in range(len(anchor_coords)):
        for j in range(i + 1, len(anchor_coords)):
            if len(pairs) >= max_routes:
                break
            pc_a, (lat_a, lon_a) = anchor_coords[i]
            pc_b, (lat_b, lon_b) = anchor_coords[j]
            pairs.append((coord_str(lat_a, lon_a), coord_str(lat_b, lon_b)))

        if len(pairs) >= max_routes:
            break

    random.shuffle(pairs)
    return _bidirectional(pairs[:max_routes])


def phase3_gap_fill(
    grid: dict[tuple[int, int], list[str]],
    endpoints: dict[str, tuple[float, float]],
    edges_per_cell: dict[tuple[int, int], int],
    postal_per_cell: dict[tuple[int, int], int] | None = None,
    batch_size: int = PHASE3_BATCH_SIZE,
) -> list[tuple[str, str]]:
    """Generate pairs targeting underrepresented grid cells.

    Ranks cells by postal_codes / discovered_edges ratio — high ratio means
    the cell has many endpoints but few discovered road segments.
    """
    if postal_per_cell is None:
        postal_per_cell = {cell: len(pcs) for cell, pcs in grid.items()}

    # Score each cell: higher = more underrepresented
    cell_scores: list[tuple[float, tuple[int, int]]] = []
    for cell, n_postal in postal_per_cell.items():
        n_edges = edges_per_cell.get(cell, 0)
        # Avoid division by zero; +1 so unvisited cells get high scores
        score = n_postal / (n_edges + 1)
        cell_scores.append((score, cell))

    cell_scores.sort(reverse=True)
    top_cells = [cell for _, cell in cell_scores[:50]]

    pairs: list[tuple[str, str]] = []
    cell_set = set(grid.keys())

    for cell in top_cells:
        if len(pairs) >= batch_size:
            break

        # Route from this cell to neighboring cells
        neighbors = [
            (cell[0] + dr, cell[1] + dc)
            for dr, dc in _NEIGHBORS
            if (cell[0] + dr, cell[1] + dc) in cell_set
        ]

        if not neighbors:
            continue

        for _ in range(min(5, batch_size - len(pairs))):
            neighbor = random.choice(neighbors)
            pc_a = random.choice(grid[cell])
            pc_b = random.choice(grid[neighbor])
            lat_a, lon_a = endpoints[pc_a]
            lat_b, lon_b = endpoints[pc_b]
            pairs.append((coord_str(lat_a, lon_a), coord_str(lat_b, lon_b)))

    return _bidirectional(pairs)


def phase4_local_streets(
    grid: dict[tuple[int, int], list[str]],
    endpoints: dict[str, tuple[float, float]],
    edges_per_cell: dict[tuple[int, int], int],
    pairs_per_cell: int = PHASE4_PAIRS_PER_CELL,
    batch_size: int = PHASE4_BATCH_SIZE,
    saturation_threshold: int = PHASE4_CELL_SATURATION_EDGES,
) -> list[tuple[str, str]]:
    """Generate short intra-cell routes to discover local streets.

    Routes between different buildings within the same grid cell.
    The short distance forces the router onto minor/local roads
    instead of arterials and expressways.

    Prioritises cells with high postal density but low edge coverage.
    Skips cells that already have >= saturation_threshold edges.
    """
    # Score cells: postal_codes / (edges + 1), skip saturated cells
    cell_scores: list[tuple[float, tuple[int, int]]] = []
    skipped = 0
    for cell, pcs in grid.items():
        if len(pcs) < 2:
            continue  # need at least 2 endpoints to form a pair
        n_edges = edges_per_cell.get(cell, 0)
        if n_edges >= saturation_threshold:
            skipped += 1
            continue  # cell is well-covered
        score = len(pcs) / (n_edges + 1)
        cell_scores.append((score, cell))

    cell_scores.sort(reverse=True)
    log.info("Phase 4 sampling: %d candidate cells, %d saturated (>=%d edges)",
             len(cell_scores), skipped, saturation_threshold)

    if not cell_scores:
        return []

    pairs: list[tuple[str, str]] = []

    for _, cell in cell_scores:
        if len(pairs) >= batch_size:
            break

        pcs = grid[cell]
        n = min(pairs_per_cell, len(pcs) * (len(pcs) - 1) // 2)

        # Pick diverse pairs within the cell
        sample_size = min(len(pcs), max(pairs_per_cell * 2, 20))
        sample = random.sample(pcs, sample_size) if len(pcs) > sample_size else pcs

        generated = 0
        attempts = 0
        max_attempts = n * 3

        while generated < n and attempts < max_attempts:
            attempts += 1
            pc_a, pc_b = random.sample(sample, 2)
            lat_a, lon_a = endpoints[pc_a]
            lat_b, lon_b = endpoints[pc_b]

            # Skip if points are essentially the same building
            if abs(lat_a - lat_b) < 0.0001 and abs(lon_a - lon_b) < 0.0001:
                continue

            pairs.append((coord_str(lat_a, lon_a), coord_str(lat_b, lon_b)))
            generated += 1

    random.shuffle(pairs)
    return _bidirectional(pairs[:batch_size])


def phase5_reverse_edges(
    missing_reverse: list[tuple[str, str, str]],
    batch_size: int = 500,
) -> list[tuple[str, str]]:
    """Generate route queries to discover missing reverse-direction edges.

    For each edge A→B where B→A doesn't exist, routes from B to A.
    Groups by street and samples representative pairs to avoid redundancy
    (a single route through a street discovers all intermediate reverse edges).

    Args:
        missing_reverse: list of (to_node, from_node, street_name) from
                         Database.get_missing_reverse_edges()
        batch_size: max pairs to return
    """
    # Group by street name — one route per street is usually enough
    by_street: dict[str, list[tuple[str, str]]] = {}
    for to_node, from_node, street in missing_reverse:
        by_street.setdefault(street, []).append((to_node, from_node))

    pairs: list[tuple[str, str]] = []

    # Sort streets by number of missing reverse edges (most missing first)
    streets_sorted = sorted(by_street.items(), key=lambda x: -len(x[1]))

    for street, edge_pairs in streets_sorted:
        if len(pairs) >= batch_size:
            break

        if len(edge_pairs) <= 2:
            # Small street: route each pair directly
            for start, end in edge_pairs:
                pairs.append((start, end))
        else:
            # Large street: pick endpoints (first→last, last→first)
            # to traverse the full street in reverse
            # Use the node coords directly as start/end
            random.shuffle(edge_pairs)
            # Take a few spread-out pairs rather than all
            step = max(1, len(edge_pairs) // 3)
            for i in range(0, len(edge_pairs), step):
                pairs.append(edge_pairs[i])
                if len(pairs) >= batch_size:
                    break

    random.shuffle(pairs)
    log.info("Phase 5: %d streets with missing reverse, %d route pairs generated",
             len(by_street), len(pairs))
    return pairs[:batch_size]  # NOT bidirectional — these are already targeted reverse


def phase6_landed_estates(
    grid: dict[tuple[int, int], list[str]],
    endpoints: dict[str, tuple[float, float]],
    edges_per_cell: dict[tuple[int, int], int],
    min_postal: int = 5,
    max_edges: int = 30,
    batch_size: int = 400,
) -> list[tuple[str, str]]:
    """Exhaustive routing within sparse cells (landed estates, small roads).

    Unlike Phase 4 which samples randomly, this generates ALL unique pairs
    within qualifying cells to ensure complete coverage.

    Args:
        grid: grid cell → list of postal codes
        endpoints: postal code → (lat, lon)
        edges_per_cell: cell → edge count
        min_postal: minimum postal codes for a cell to qualify
        max_edges: cells with more edges than this are skipped
        batch_size: max pairs to return
    """
    # Find qualifying cells
    candidates: list[tuple[float, tuple[int, int]]] = []
    for cell, pcs in grid.items():
        if len(pcs) < min_postal:
            continue
        n_edges = edges_per_cell.get(cell, 0)
        if n_edges >= max_edges:
            continue
        # Score: more postal codes and fewer edges = higher priority
        score = len(pcs) / (n_edges + 1)
        candidates.append((score, cell))

    candidates.sort(reverse=True)

    pairs: list[tuple[str, str]] = []
    seen = set()

    for _, cell in candidates:
        if len(pairs) >= batch_size:
            break

        pcs = grid[cell]
        # Generate ALL unique pairs within the cell
        for i in range(len(pcs)):
            for j in range(i + 1, len(pcs)):
                if len(pairs) >= batch_size:
                    break

                pc_a, pc_b = pcs[i], pcs[j]
                lat_a, lon_a = endpoints[pc_a]
                lat_b, lon_b = endpoints[pc_b]

                # Skip same-building pairs
                if abs(lat_a - lat_b) < 0.0001 and abs(lon_a - lon_b) < 0.0001:
                    continue

                pair_key = (coord_str(lat_a, lon_a), coord_str(lat_b, lon_b))
                rev_key = (pair_key[1], pair_key[0])

                if pair_key not in seen and rev_key not in seen:
                    seen.add(pair_key)
                    pairs.append(pair_key)

    log.info("Phase 6: %d qualifying cells, %d route pairs generated",
             len(candidates), len(pairs))
    return _bidirectional(pairs[:batch_size])


def _approx_dist(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Approximate distance in km using Euclidean on degree coords."""
    dlat = (lat1 - lat2) * 111.0
    dlon = (lon1 - lon2) * 111.0 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.sqrt(dlat * dlat + dlon * dlon)
