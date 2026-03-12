"""SQLite persistence layer — cache, progress tracking, and graph storage."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .config import DB_PATH, COMMIT_BATCH_SIZE
from .models import Node, Edge


class Database:
    """Synchronous SQLite wrapper (use via asyncio.to_thread for async context)."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._create_tables()
        self._pending = 0

    def _create_tables(self) -> None:
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS route_cache (
                start_coord TEXT NOT NULL,
                end_coord   TEXT NOT NULL,
                status_code INTEGER,
                etag        TEXT,
                response    TEXT,
                created_at  TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (start_coord, end_coord)
            );

            CREATE TABLE IF NOT EXISTS queried_pairs (
                start_coord TEXT NOT NULL,
                end_coord   TEXT NOT NULL,
                phase       INTEGER,
                status      TEXT DEFAULT 'pending',
                created_at  TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (start_coord, end_coord)
            );

            CREATE TABLE IF NOT EXISTS nodes (
                coord_str TEXT PRIMARY KEY,
                lat       REAL NOT NULL,
                lon       REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_nodes_lat_lon ON nodes(lat, lon);

            CREATE TABLE IF NOT EXISTS edges (
                from_node      TEXT NOT NULL,
                to_node        TEXT NOT NULL,
                street_name    TEXT NOT NULL,
                distance_m     REAL,
                time_s         REAL,
                bearing_start  TEXT,
                bearing_end    TEXT,
                turn_direction TEXT,
                geometry       TEXT,
                PRIMARY KEY (from_node, to_node, street_name),
                FOREIGN KEY (from_node) REFERENCES nodes(coord_str),
                FOREIGN KEY (to_node)   REFERENCES nodes(coord_str)
            );
        """)

    # ── Route Cache ────────────────────────────────────────────────────

    def get_cached_route(self, start: str, end: str) -> tuple[str | None, str | None]:
        """Return (etag, response_body) or (None, None) if not cached."""
        row = self.conn.execute(
            "SELECT etag, response FROM route_cache WHERE start_coord=? AND end_coord=?",
            (start, end),
        ).fetchone()
        if row:
            return row[0], row[1]
        return None, None

    def save_route_cache(
        self, start: str, end: str, status_code: int, etag: str | None, response: str,
    ) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO route_cache
               (start_coord, end_coord, status_code, etag, response)
               VALUES (?, ?, ?, ?, ?)""",
            (start, end, status_code, etag, response),
        )

    # ── Queried Pairs ─────────────────────────────────────────────────

    def is_pair_queried(self, start: str, end: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM queried_pairs WHERE start_coord=? AND end_coord=? AND status='done'",
            (start, end),
        ).fetchone()
        return row is not None

    def mark_pair(self, start: str, end: str, phase: int, status: str = "done") -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO queried_pairs
               (start_coord, end_coord, phase, status)
               VALUES (?, ?, ?, ?)""",
            (start, end, phase, status),
        )

    def count_pairs(self, status: str = "done") -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM queried_pairs WHERE status=?", (status,)
        ).fetchone()
        return row[0] if row else 0

    # ── Nodes ──────────────────────────────────────────────────────────

    def upsert_nodes(self, nodes: list[Node]) -> int:
        """Insert nodes, ignoring duplicates. Returns count of new inserts."""
        if not nodes:
            return 0
        cursor = self.conn.executemany(
            "INSERT OR IGNORE INTO nodes (coord_str, lat, lon) VALUES (?, ?, ?)",
            [(n.coord_str, n.lat, n.lon) for n in nodes],
        )
        return cursor.rowcount

    def count_nodes(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]

    def get_all_node_coords(self) -> set[str]:
        rows = self.conn.execute("SELECT coord_str FROM nodes").fetchall()
        return {r[0] for r in rows}

    # ── Edges ──────────────────────────────────────────────────────────

    def upsert_edges(self, edges: list[Edge]) -> int:
        """Insert edges, ignoring duplicates. Returns count of new inserts."""
        if not edges:
            return 0
        cursor = self.conn.executemany(
            """INSERT OR IGNORE INTO edges
               (from_node, to_node, street_name, distance_m, time_s,
                bearing_start, bearing_end, turn_direction, geometry)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    e.from_node, e.to_node, e.street_name,
                    e.distance_m, e.time_s,
                    e.bearing_start, e.bearing_end,
                    e.turn_direction,
                    json.dumps(e.geometry_coords) if e.geometry_coords else None,
                )
                for e in edges
            ],
        )
        return cursor.rowcount

    def count_edges(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]

    def get_edge_node_pairs(self) -> set[tuple[str, str]]:
        """Return set of (from_node, to_node) for all edges."""
        rows = self.conn.execute("SELECT from_node, to_node FROM edges").fetchall()
        return {(r[0], r[1]) for r in rows}

    # ── Grid Coverage Stats ────────────────────────────────────────────

    def get_edges_per_grid_cell(self, cell_km: float = 1.0) -> dict[tuple[int, int], int]:
        """Count edges whose from_node falls in each grid cell.

        Grid cell = (floor(lat / cell_deg), floor(lon / cell_deg))
        """
        cell_deg = cell_km / 111.0  # approximate
        rows = self.conn.execute("""
            SELECT CAST(n.lat / ? AS INTEGER) AS grid_lat,
                   CAST(n.lon / ? AS INTEGER) AS grid_lon,
                   COUNT(*)
            FROM edges e
            JOIN nodes n ON e.from_node = n.coord_str
            GROUP BY grid_lat, grid_lon
        """, (cell_deg, cell_deg)).fetchall()
        return {(r[0], r[1]): r[2] for r in rows}

    # ── Batch Control ──────────────────────────────────────────────────

    def begin(self) -> None:
        self.conn.execute("BEGIN")

    def commit(self) -> None:
        self.conn.execute("COMMIT")
        self._pending = 0

    def maybe_commit(self) -> None:
        """Commit if pending writes exceed batch size."""
        self._pending += 1
        if self._pending >= COMMIT_BATCH_SIZE:
            try:
                self.conn.execute("COMMIT")
            except sqlite3.OperationalError:
                pass  # not in a transaction
            self.conn.execute("BEGIN")
            self._pending = 0

    def close(self) -> None:
        try:
            self.conn.execute("COMMIT")
        except sqlite3.OperationalError:
            pass
        self.conn.close()

    # ── Full Export Queries ─────────────────────────────────────────────

    def iter_all_edges(self):
        """Yield all edges as dicts for export."""
        cursor = self.conn.execute("""
            SELECT e.from_node, e.to_node, e.street_name,
                   e.distance_m, e.time_s, e.bearing_start, e.bearing_end,
                   e.turn_direction, e.geometry,
                   n1.lat AS from_lat, n1.lon AS from_lon,
                   n2.lat AS to_lat, n2.lon AS to_lon
            FROM edges e
            JOIN nodes n1 ON e.from_node = n1.coord_str
            JOIN nodes n2 ON e.to_node = n2.coord_str
        """)
        for row in cursor:
            yield {
                "from_node": row[0], "to_node": row[1], "street_name": row[2],
                "distance_m": row[3], "time_s": row[4],
                "bearing_start": row[5], "bearing_end": row[6],
                "turn_direction": row[7],
                "geometry": json.loads(row[8]) if row[8] else None,
                "from_lat": row[9], "from_lon": row[10],
                "to_lat": row[11], "to_lon": row[12],
            }

    def iter_edges_in_bbox(self, min_lat: float, min_lon: float, max_lat: float, max_lon: float):
        """Yield edges whose from_node falls within the bounding box."""
        cursor = self.conn.execute("""
            SELECT e.from_node, e.to_node, e.street_name,
                   e.distance_m, e.time_s, e.bearing_start, e.bearing_end,
                   e.turn_direction, e.geometry,
                   n1.lat AS from_lat, n1.lon AS from_lon,
                   n2.lat AS to_lat, n2.lon AS to_lon
            FROM edges e
            JOIN nodes n1 ON e.from_node = n1.coord_str
            JOIN nodes n2 ON e.to_node = n2.coord_str
            WHERE n1.lat BETWEEN ? AND ?
              AND n1.lon BETWEEN ? AND ?
        """, (min_lat, max_lat, min_lon, max_lon))
        for row in cursor:
            yield {
                "from_node": row[0], "to_node": row[1], "street_name": row[2],
                "distance_m": row[3], "time_s": row[4],
                "bearing_start": row[5], "bearing_end": row[6],
                "turn_direction": row[7],
                "geometry": json.loads(row[8]) if row[8] else None,
                "from_lat": row[9], "from_lon": row[10],
                "to_lat": row[11], "to_lon": row[12],
            }

    def iter_all_nodes(self):
        """Yield all nodes as dicts."""
        cursor = self.conn.execute("SELECT coord_str, lat, lon FROM nodes")
        for row in cursor:
            yield {"coord_str": row[0], "lat": row[1], "lon": row[2]}

    def get_missing_reverse_edges(self) -> list[tuple[str, str, str]]:
        """Return (to_node, from_node, street_name) for edges missing their reverse.

        These are edges A→B where no B→A edge exists (any street name).
        Returns deduplicated pairs suitable for route queries.
        """
        rows = self.conn.execute("""
            SELECT DISTINCT e.to_node, e.from_node, e.street_name
            FROM edges e
            WHERE NOT EXISTS (
                SELECT 1 FROM edges r
                WHERE r.from_node = e.to_node
                  AND r.to_node = e.from_node
            )
        """).fetchall()
        return [(r[0], r[1], r[2]) for r in rows]
