"""MCP server for Singapore map data: buildings, transit, EV chargers, and road network.

Loads preprocessed SQLite databases, builds KDTrees for spatial queries,
and exposes tools via stdio or SSE transport.

Usage:
    python3 src/server.py          # stdio (local)
    python3 src/server.py sse      # SSE  (network)
"""

import logging
import math
import os
import sqlite3
import sys

import numpy as np
from mcp.server.fastmcp import FastMCP
from scipy.spatial import cKDTree

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE_DIR, "data", "buildings.db")

BUILDING_COLUMNS = [
    "id", "gml_id", "height", "measured_height", "creation_date",
    "latitude", "longitude", "block", "road", "building_name",
    "postal_code", "source", "land_use", "planning_area",
    "region", "subzone", "mtz_zone",
]

BUS_STOP_COLUMNS = [
    "id", "bus_stop_num", "latitude", "longitude", "nearest_road",
    "planning_area", "region", "subzone", "mtz_zone", "land_use",
]

STATION_COLUMNS = [
    "id", "station_name", "station_type", "full_name",
    "latitude", "longitude", "road", "postal_code",
    "planning_area", "region", "subzone", "land_use", "mtz_zone",
    "num_building_parts",
]

CHARGER_COLUMNS = [
    "id", "name", "postal_code", "address", "latitude", "longitude",
    "category", "car_lots", "motorcycle_lots", "total_lots",
    "exist_7_4", "exist_30", "exist_50", "exist_60",
    "exist_100", "exist_120", "exist_150", "exist_190",
    "exist_sc_total", "exist_fc_total", "exist_charger_total",
    "new_total_sc", "new_total_fc_50", "new_total_ufc_150",
    "energy_demand_kwh",
    "energy_served_sc_kwh", "energy_served_fc_50_kwh",
    "energy_served_ufc_150_kwh", "energy_served_other_fc_kwh",
    "total_energy_served_kwh", "total_energy_capacity_kwh",
    "planning_area",
]

# Earth radius in meters (for converting degrees to meters at Singapore's latitude)
EARTH_RADIUS = 6371000
SINGAPORE_LAT_RAD = math.radians(1.35)
DEG_TO_M_LAT = EARTH_RADIUS * math.radians(1)
DEG_TO_M_LON = EARTH_RADIUS * math.radians(1) * math.cos(SINGAPORE_LAT_RAD)

mcp = FastMCP(
    "sgmap-mcp",
    host=os.environ.get("MCP_HOST", "0.0.0.0"),
    port=int(os.environ.get("MCP_PORT", "8000")),
    instructions=(
        "Singapore map data server with buildings, bus stops, MRT/LRT stations, "
        "EV chargers, and a road network graph (~48k directed edges, ~34k intersection nodes). "
        "Use search_buildings/find_buildings_near for building queries, "
        "search_bus_stops/find_bus_stops_near/find_transit_near for transit, "
        "search_chargers/find_chargers_near for EV chargers, "
        "and search_streets/search_edges/find_intersection/find_route/follow_streets/get_node_edges "
        "for road network queries."
    ),
)

# Module-level state initialized on startup
_conn: sqlite3.Connection | None = None

# KDTree state for buildings
_building_tree: cKDTree | None = None
_building_ids: np.ndarray | None = None
_building_coords: np.ndarray | None = None

# KDTree state for bus stops
_bus_tree: cKDTree | None = None
_bus_ids: np.ndarray | None = None
_bus_coords: np.ndarray | None = None

# KDTree state for stations
_station_tree: cKDTree | None = None
_station_ids: np.ndarray | None = None
_station_coords: np.ndarray | None = None

# KDTree state for chargers
_charger_tree: cKDTree | None = None
_charger_ids: np.ndarray | None = None
_charger_coords: np.ndarray | None = None


def _get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        _conn.row_factory = sqlite3.Row
    return _conn


def _build_tree(table: str, id_col: str = "id") -> tuple[cKDTree, np.ndarray, np.ndarray]:
    """Build a KDTree for any table with latitude/longitude columns."""
    conn = _get_conn()
    rows = conn.execute(f"SELECT {id_col}, latitude, longitude FROM {table}").fetchall()
    ids = np.array([r[0] for r in rows], dtype=np.int64)
    coords = np.array([[r[1], r[2]] for r in rows], dtype=np.float64)
    coords_m = np.column_stack([
        coords[:, 0] * DEG_TO_M_LAT,
        coords[:, 1] * DEG_TO_M_LON,
    ])
    tree = cKDTree(coords_m)
    return tree, ids, coords


def _get_building_tree() -> tuple[cKDTree, np.ndarray, np.ndarray]:
    global _building_tree, _building_ids, _building_coords
    if _building_tree is None:
        _building_tree, _building_ids, _building_coords = _build_tree("buildings")
    return _building_tree, _building_ids, _building_coords


def _get_bus_tree() -> tuple[cKDTree, np.ndarray, np.ndarray]:
    global _bus_tree, _bus_ids, _bus_coords
    if _bus_tree is None:
        _bus_tree, _bus_ids, _bus_coords = _build_tree("bus_stops")
    return _bus_tree, _bus_ids, _bus_coords


def _get_station_tree() -> tuple[cKDTree, np.ndarray, np.ndarray]:
    global _station_tree, _station_ids, _station_coords
    if _station_tree is None:
        _station_tree, _station_ids, _station_coords = _build_tree("stations")
    return _station_tree, _station_ids, _station_coords


def _get_charger_tree() -> tuple[cKDTree, np.ndarray, np.ndarray]:
    global _charger_tree, _charger_ids, _charger_coords
    if _charger_tree is None:
        _charger_tree, _charger_ids, _charger_coords = _build_tree("chargers")
    return _charger_tree, _charger_ids, _charger_coords


def _row_to_dict(row: sqlite3.Row, columns: list[str]) -> dict:
    return {col: row[col] for col in columns}


def _rows_to_list(rows: list[sqlite3.Row], columns: list[str]) -> list[dict]:
    return [_row_to_dict(r, columns) for r in rows]


def _find_near(
    tree: cKDTree,
    ids: np.ndarray,
    coords: np.ndarray,
    lat: float,
    lon: float,
    radius_meters: float,
    limit: int,
) -> list[tuple[int, float]]:
    """Find items near a point. Returns list of (db_id, distance_meters) sorted by distance."""
    query_m = np.array([lat * DEG_TO_M_LAT, lon * DEG_TO_M_LON])
    indices = tree.query_ball_point(query_m, r=radius_meters)

    if not indices:
        # Fallback: return k-nearest
        dists, indices = tree.query(query_m, k=min(limit, len(ids)))
        if isinstance(indices, np.integer):
            indices = [int(indices)]
            dists = [float(dists)]
        else:
            indices = indices.tolist()
            dists = dists.tolist()
    else:
        pts_m = np.array([
            [coords[i, 0] * DEG_TO_M_LAT, coords[i, 1] * DEG_TO_M_LON]
            for i in indices
        ])
        dists = np.sqrt(np.sum((pts_m - query_m) ** 2, axis=1)).tolist()
        paired = sorted(zip(dists, indices))
        dists = [p[0] for p in paired[:limit]]
        indices = [p[1] for p in paired[:limit]]

    return [(int(ids[idx]), round(dist, 1)) for dist, idx in zip(dists, indices)]


# ─── Building tools ───────────────────────────────────────────────────────────


@mcp.tool()
def search_buildings(query: str, limit: int = 20) -> list[dict]:
    """Search buildings by name, road, block, or postal code using full-text search.

    Args:
        query: Search text (building name, road name, block number, etc.)
        limit: Maximum number of results (default 20)
    """
    conn = _get_conn()
    fts_query = " ".join(f"{term}*" for term in query.strip().split())
    try:
        rows = conn.execute(
            """SELECT b.* FROM buildings b
               JOIN buildings_fts fts ON b.id = fts.rowid
               WHERE buildings_fts MATCH ?
               ORDER BY rank
               LIMIT ?""",
            (fts_query, limit),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []

    if not rows:
        like_pattern = f"%{query}%"
        rows = conn.execute(
            """SELECT * FROM buildings
               WHERE building_name LIKE ? OR road LIKE ?
                  OR block LIKE ? OR postal_code LIKE ?
               LIMIT ?""",
            (like_pattern, like_pattern, like_pattern, like_pattern, limit),
        ).fetchall()

    return _rows_to_list(rows, BUILDING_COLUMNS)


@mcp.tool()
def get_building_by_postal_code(postal_code: str) -> list[dict]:
    """Get buildings matching an exact 6-digit Singapore postal code.

    Args:
        postal_code: 6-digit Singapore postal code
    """
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM buildings WHERE postal_code = ?",
        (postal_code,),
    ).fetchall()
    return _rows_to_list(rows, BUILDING_COLUMNS)


@mcp.tool()
def find_buildings_near(
    latitude: float, longitude: float, radius_meters: float = 500, limit: int = 20
) -> list[dict]:
    """Find buildings near a given latitude/longitude within a radius.

    Args:
        latitude: WGS84 latitude (e.g., 1.2834)
        longitude: WGS84 longitude (e.g., 103.8598)
        radius_meters: Search radius in meters (default 500)
        limit: Maximum number of results (default 20)
    """
    tree, ids, coords = _get_building_tree()
    hits = _find_near(tree, ids, coords, latitude, longitude, radius_meters, limit)

    conn = _get_conn()
    results = []
    for building_id, dist in hits:
        row = conn.execute("SELECT * FROM buildings WHERE id = ?", (building_id,)).fetchone()
        if row:
            d = _row_to_dict(row, BUILDING_COLUMNS)
            d["distance_meters"] = dist
            results.append(d)
    return results


@mcp.tool()
def get_building_details(building_id: int) -> dict | None:
    """Get full details for a specific building by its ID.

    Args:
        building_id: The building's integer ID
    """
    conn = _get_conn()
    row = conn.execute(
        "SELECT * FROM buildings WHERE id = ?", (building_id,)
    ).fetchone()
    if row:
        return _row_to_dict(row, BUILDING_COLUMNS)
    return None


@mcp.tool()
def get_area_statistics(
    planning_area: str | None = None,
    subzone: str | None = None,
    land_use: str | None = None,
) -> dict:
    """Get aggregate statistics for buildings in an area or land-use category.

    Returns building count, average height, and breakdowns by land use or area.
    Provide at least one filter.

    Args:
        planning_area: Filter by planning area name (e.g., "DOWNTOWN CORE")
        subzone: Filter by subzone name (e.g., "MARINA CENTRE")
        land_use: Filter by land use type (e.g., "RESIDENTIAL")
    """
    conn = _get_conn()

    conditions = []
    params: list = []
    if planning_area:
        conditions.append("planning_area = ?")
        params.append(planning_area)
    if subzone:
        conditions.append("subzone = ?")
        params.append(subzone)
    if land_use:
        conditions.append("land_use = ?")
        params.append(land_use)

    if not conditions:
        return {"error": "Provide at least one filter (planning_area, subzone, or land_use)"}

    where = " AND ".join(conditions)

    row = conn.execute(
        f"""SELECT count(*) as cnt,
                   avg(height) as avg_height,
                   min(height) as min_height,
                   max(height) as max_height
            FROM buildings WHERE {where}""",
        params,
    ).fetchone()

    result = {
        "total_buildings": row["cnt"],
        "avg_height": round(row["avg_height"], 2) if row["avg_height"] else None,
        "min_height": round(row["min_height"], 2) if row["min_height"] else None,
        "max_height": round(row["max_height"], 2) if row["max_height"] else None,
        "filters": {
            "planning_area": planning_area,
            "subzone": subzone,
            "land_use": land_use,
        },
    }

    if not land_use:
        breakdown_rows = conn.execute(
            f"""SELECT land_use, count(*) as cnt
                FROM buildings WHERE {where} AND land_use IS NOT NULL
                GROUP BY land_use ORDER BY cnt DESC LIMIT 20""",
            params,
        ).fetchall()
        result["land_use_breakdown"] = {r["land_use"]: r["cnt"] for r in breakdown_rows}

    if not planning_area:
        breakdown_rows = conn.execute(
            f"""SELECT planning_area, count(*) as cnt
                FROM buildings WHERE {where} AND planning_area IS NOT NULL
                GROUP BY planning_area ORDER BY cnt DESC LIMIT 20""",
            params,
        ).fetchall()
        result["planning_area_breakdown"] = {
            r["planning_area"]: r["cnt"] for r in breakdown_rows
        }

    return result


# ─── Bus stop tools ───────────────────────────────────────────────────────────


@mcp.tool()
def get_bus_stop(bus_stop_num: str) -> dict | None:
    """Get a bus stop by its 5-digit stop number.

    Args:
        bus_stop_num: Bus stop number (e.g., "14199")
    """
    conn = _get_conn()
    row = conn.execute(
        "SELECT * FROM bus_stops WHERE bus_stop_num = ?", (bus_stop_num,)
    ).fetchone()
    if row:
        return _row_to_dict(row, BUS_STOP_COLUMNS)
    return None


@mcp.tool()
def search_bus_stops(query: str, limit: int = 20) -> list[dict]:
    """Search bus stops by stop number, road name, planning area, or subzone.

    Args:
        query: Search text (bus stop number, road name, area name, etc.)
        limit: Maximum number of results (default 20)
    """
    conn = _get_conn()
    fts_query = " ".join(f"{term}*" for term in query.strip().split())
    try:
        rows = conn.execute(
            """SELECT b.* FROM bus_stops b
               JOIN bus_stops_fts fts ON b.id = fts.rowid
               WHERE bus_stops_fts MATCH ?
               ORDER BY rank
               LIMIT ?""",
            (fts_query, limit),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []

    if not rows:
        like_pattern = f"%{query}%"
        rows = conn.execute(
            """SELECT * FROM bus_stops
               WHERE bus_stop_num LIKE ? OR nearest_road LIKE ?
                  OR planning_area LIKE ? OR subzone LIKE ?
               LIMIT ?""",
            (like_pattern, like_pattern, like_pattern, like_pattern, limit),
        ).fetchall()

    return _rows_to_list(rows, BUS_STOP_COLUMNS)


@mcp.tool()
def find_bus_stops_near(
    latitude: float, longitude: float, radius_meters: float = 500, limit: int = 20
) -> list[dict]:
    """Find bus stops near a given latitude/longitude within a radius.

    Args:
        latitude: WGS84 latitude (e.g., 1.2834)
        longitude: WGS84 longitude (e.g., 103.8598)
        radius_meters: Search radius in meters (default 500)
        limit: Maximum number of results (default 20)
    """
    tree, ids, coords = _get_bus_tree()
    hits = _find_near(tree, ids, coords, latitude, longitude, radius_meters, limit)

    conn = _get_conn()
    results = []
    for stop_id, dist in hits:
        row = conn.execute("SELECT * FROM bus_stops WHERE id = ?", (stop_id,)).fetchone()
        if row:
            d = _row_to_dict(row, BUS_STOP_COLUMNS)
            d["distance_meters"] = dist
            results.append(d)
    return results


# ─── Station tools ────────────────────────────────────────────────────────────


@mcp.tool()
def search_stations(
    query: str, station_type: str | None = None, limit: int = 20
) -> list[dict]:
    """Search MRT/LRT stations by name, road, or area.

    Args:
        query: Search text (station name, road name, etc.)
        station_type: Optional filter: "MRT" or "LRT"
        limit: Maximum number of results (default 20)
    """
    conn = _get_conn()
    fts_query = " ".join(f"{term}*" for term in query.strip().split())

    type_filter = ""
    params: list = [fts_query]
    if station_type:
        type_filter = "AND s.station_type = ?"
        params.append(station_type.upper())
    params.append(limit)

    try:
        rows = conn.execute(
            f"""SELECT s.* FROM stations s
                JOIN stations_fts fts ON s.id = fts.rowid
                WHERE stations_fts MATCH ? {type_filter}
                ORDER BY rank
                LIMIT ?""",
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []

    if not rows:
        like_pattern = f"%{query}%"
        params2: list = [like_pattern, like_pattern, like_pattern]
        type_filter2 = ""
        if station_type:
            type_filter2 = "AND station_type = ?"
            params2.append(station_type.upper())
        params2.append(limit)
        rows = conn.execute(
            f"""SELECT * FROM stations
                WHERE (station_name LIKE ? OR full_name LIKE ? OR road LIKE ?)
                {type_filter2}
                LIMIT ?""",
            params2,
        ).fetchall()

    return _rows_to_list(rows, STATION_COLUMNS)


@mcp.tool()
def find_stations_near(
    latitude: float,
    longitude: float,
    radius_meters: float = 1000,
    station_type: str | None = None,
    limit: int = 10,
) -> list[dict]:
    """Find MRT/LRT stations near a given latitude/longitude within a radius.

    Args:
        latitude: WGS84 latitude (e.g., 1.2834)
        longitude: WGS84 longitude (e.g., 103.8598)
        radius_meters: Search radius in meters (default 1000)
        station_type: Optional filter: "MRT" or "LRT"
        limit: Maximum number of results (default 10)
    """
    tree, ids, coords = _get_station_tree()
    hits = _find_near(tree, ids, coords, latitude, longitude, radius_meters, limit)

    conn = _get_conn()
    results = []
    for station_id, dist in hits:
        row = conn.execute("SELECT * FROM stations WHERE id = ?", (station_id,)).fetchone()
        if row:
            d = _row_to_dict(row, STATION_COLUMNS)
            d["distance_meters"] = dist
            if station_type and d["station_type"] != station_type.upper():
                continue
            results.append(d)
    return results


# ─── Combined transit tool ────────────────────────────────────────────────────


@mcp.tool()
def find_transit_near(
    latitude: float,
    longitude: float,
    radius_meters: float = 500,
    limit: int = 10,
) -> dict:
    """Find both bus stops and MRT/LRT stations near a given point.

    Args:
        latitude: WGS84 latitude (e.g., 1.2834)
        longitude: WGS84 longitude (e.g., 103.8598)
        radius_meters: Search radius in meters (default 500)
        limit: Maximum number of each type to return (default 10)
    """
    bus_stops = find_bus_stops_near(latitude, longitude, radius_meters, limit)
    stations = find_stations_near(latitude, longitude, radius_meters, limit=limit)
    return {
        "bus_stops": bus_stops,
        "stations": stations,
    }


# ─── EV Charger tools ─────────────────────────────────────────────────────────


@mcp.tool()
def search_chargers(query: str, limit: int = 20) -> list[dict]:
    """Search EV chargers by name, address, postal code, or category using full-text search.

    Args:
        query: Search text (carpark name, address, postal code, category, etc.)
        limit: Maximum number of results (default 20)
    """
    conn = _get_conn()
    fts_query = " ".join(f"{term}*" for term in query.strip().split())
    try:
        rows = conn.execute(
            """SELECT c.* FROM chargers c
               JOIN chargers_fts fts ON c.id = fts.rowid
               WHERE chargers_fts MATCH ?
               ORDER BY rank
               LIMIT ?""",
            (fts_query, limit),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []

    if not rows:
        like_pattern = f"%{query}%"
        rows = conn.execute(
            """SELECT * FROM chargers
               WHERE name LIKE ? OR address LIKE ?
                  OR postal_code LIKE ? OR category LIKE ?
               LIMIT ?""",
            (like_pattern, like_pattern, like_pattern, like_pattern, limit),
        ).fetchall()

    return _rows_to_list(rows, CHARGER_COLUMNS)


@mcp.tool()
def get_charger_by_postal_code(postal_code: str) -> list[dict]:
    """Get EV chargers matching an exact 6-digit Singapore postal code.

    Args:
        postal_code: 6-digit Singapore postal code
    """
    conn = _get_conn()
    rows = conn.execute(
        """SELECT DISTINCT c.* FROM chargers c
           LEFT JOIN charger_postal_codes cpc ON c.id = cpc.charger_id
           WHERE c.postal_code = ? OR cpc.postal_code = ?""",
        (postal_code, postal_code),
    ).fetchall()
    return _rows_to_list(rows, CHARGER_COLUMNS)


@mcp.tool()
def find_chargers_near(
    latitude: float, longitude: float, radius_meters: float = 1000, limit: int = 20
) -> list[dict]:
    """Find EV chargers near a given latitude/longitude within a radius.

    Args:
        latitude: WGS84 latitude (e.g., 1.2834)
        longitude: WGS84 longitude (e.g., 103.8598)
        radius_meters: Search radius in meters (default 1000)
        limit: Maximum number of results (default 20)
    """
    tree, ids, coords = _get_charger_tree()
    hits = _find_near(tree, ids, coords, latitude, longitude, radius_meters, limit)

    conn = _get_conn()
    results = []
    for charger_id, dist in hits:
        row = conn.execute("SELECT * FROM chargers WHERE id = ?", (charger_id,)).fetchone()
        if row:
            d = _row_to_dict(row, CHARGER_COLUMNS)
            d["distance_meters"] = dist
            results.append(d)
    return results


@mcp.tool()
def get_charger_statistics(
    planning_area: str | None = None,
    category: str | None = None,
) -> dict:
    """Get aggregate statistics for EV chargers, optionally filtered by planning area or category.

    Returns total charger counts (existing and new), energy demand/served breakdowns,
    and breakdowns by category or planning area. Provide no filters for island-wide totals.

    Args:
        planning_area: Filter by planning area name (e.g., "ANG MO KIO")
        category: Filter by charger category (e.g., "HDB", "Commercial")
    """
    conn = _get_conn()

    conditions = []
    params: list = []
    if planning_area:
        conditions.append("planning_area = ?")
        params.append(planning_area)
    if category:
        conditions.append("category = ?")
        params.append(category)

    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    row = conn.execute(
        f"""SELECT
                count(*) as cnt,
                COALESCE(sum(exist_sc_total), 0) as total_exist_sc,
                COALESCE(sum(exist_fc_total), 0) as total_exist_fc,
                COALESCE(sum(exist_charger_total), 0) as total_exist_all,
                COALESCE(sum(new_total_sc), 0) as total_new_sc,
                COALESCE(sum(new_total_fc_50), 0) as total_new_fc_50,
                COALESCE(sum(new_total_ufc_150), 0) as total_new_ufc_150,
                round(COALESCE(sum(energy_demand_kwh), 0), 2) as total_energy_demand_kwh,
                round(COALESCE(sum(energy_served_sc_kwh), 0), 2) as energy_served_sc_kwh,
                round(COALESCE(sum(energy_served_fc_50_kwh), 0), 2) as energy_served_fc_50_kwh,
                round(COALESCE(sum(energy_served_ufc_150_kwh), 0), 2) as energy_served_ufc_150_kwh,
                round(COALESCE(sum(energy_served_other_fc_kwh), 0), 2) as energy_served_other_fc_kwh,
                round(COALESCE(sum(total_energy_served_kwh), 0), 2) as total_energy_served_kwh,
                COALESCE(sum(total_lots), 0) as total_parking_lots
            FROM chargers{where}""",
        params,
    ).fetchone()

    result = {
        "total_carparks": row[0],
        "existing_chargers": {
            "slow": row[1],
            "fast": row[2],
            "total": row[3],
        },
        "new_chargers_planned": {
            "slow": row[4],
            "fast_50kw": row[5],
            "ultrafast_150kw": row[6],
            "total": row[4] + row[5] + row[6],
        },
        "energy_demand_kwh": row[7],
        "energy_served_kwh": {
            "slow_charging": row[8],
            "fast_50kw": row[9],
            "ultrafast_150kw": row[10],
            "other_fast": row[11],
            "total": row[12],
        },
        "total_parking_lots": row[13],
        "filters": {
            "planning_area": planning_area,
            "category": category,
        },
    }

    if not category:
        breakdown_rows = conn.execute(
            f"""SELECT category, count(*) as cnt,
                       COALESCE(sum(exist_charger_total), 0) as exist_total,
                       COALESCE(sum(new_total_sc + new_total_fc_50 + new_total_ufc_150), 0) as new_total,
                       round(COALESCE(sum(total_energy_served_kwh), 0), 2) as energy_served
                FROM chargers{where} AND category IS NOT NULL
                GROUP BY category ORDER BY cnt DESC LIMIT 20""" if where else
            """SELECT category, count(*) as cnt,
                      COALESCE(sum(exist_charger_total), 0) as exist_total,
                      COALESCE(sum(new_total_sc + new_total_fc_50 + new_total_ufc_150), 0) as new_total,
                      round(COALESCE(sum(total_energy_served_kwh), 0), 2) as energy_served
               FROM chargers WHERE category IS NOT NULL
               GROUP BY category ORDER BY cnt DESC LIMIT 20""",
            params if where else [],
        ).fetchall()
        result["category_breakdown"] = {
            r[0]: {"carparks": r[1], "existing_chargers": r[2], "new_chargers": r[3], "energy_served_kwh": r[4]}
            for r in breakdown_rows
        }

    if not planning_area:
        breakdown_rows = conn.execute(
            f"""SELECT planning_area, count(*) as cnt,
                       COALESCE(sum(exist_charger_total), 0) as exist_total,
                       COALESCE(sum(new_total_sc + new_total_fc_50 + new_total_ufc_150), 0) as new_total,
                       round(COALESCE(sum(total_energy_served_kwh), 0), 2) as energy_served
                FROM chargers{where} AND planning_area IS NOT NULL
                GROUP BY planning_area ORDER BY energy_served DESC LIMIT 20""" if where else
            """SELECT planning_area, count(*) as cnt,
                      COALESCE(sum(exist_charger_total), 0) as exist_total,
                      COALESCE(sum(new_total_sc + new_total_fc_50 + new_total_ufc_150), 0) as new_total,
                      round(COALESCE(sum(total_energy_served_kwh), 0), 2) as energy_served
               FROM chargers WHERE planning_area IS NOT NULL
               GROUP BY planning_area ORDER BY energy_served DESC LIMIT 20""",
            params if where else [],
        ).fetchall()
        result["planning_area_breakdown"] = {
            r[0]: {"carparks": r[1], "existing_chargers": r[2], "new_chargers": r[3], "energy_served_kwh": r[4]}
            for r in breakdown_rows
        }

    return result


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    # Register road network tools onto the same MCP instance
    from roads import register_tools, _init_roads
    register_tools(mcp)
    _init_roads()

    transport = sys.argv[1] if len(sys.argv) > 1 else "stdio"
    mcp.run(transport=transport)
