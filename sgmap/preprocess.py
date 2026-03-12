"""One-time preprocessing: load GeoJSON + shapefiles, spatial join, write SQLite.

Usage: python3 src/preprocess.py
"""

import ast
import csv
import json
import math
import os
import sqlite3
import sys
import time
from collections import Counter

import geopandas as gpd
import numpy as np
from scipy.spatial import cKDTree
from shapely.geometry import Point

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")

sys.path.insert(0, os.path.join(BASE_DIR, "src"))
from loader import load_shapefile

GEOJSON_PATH = os.path.join(DATA_DIR, "singapore_buildings_20260210.geojson")
BUS_STOP_GEOJSON_PATH = os.path.join(DATA_DIR, "LTABusStop.geojson")
CHARGER_CSV_PATH = os.path.join(DATA_DIR, "charger_info.csv")
DB_PATH = os.path.join(DATA_DIR, "buildings.db")

# Approximate degree-to-meter conversion at Singapore's latitude
EARTH_RADIUS = 6371000
SINGAPORE_LAT_RAD = math.radians(1.35)
DEG_TO_M_LAT = EARTH_RADIUS * math.radians(1)
DEG_TO_M_LON = EARTH_RADIUS * math.radians(1) * math.cos(SINGAPORE_LAT_RAD)

SHAPEFILES = {
    "land_use": {
        "path": os.path.join(DATA_DIR, "MP2014", "G_MP14_LAND_USE_PL.shp"),
        "fields": {"LU_DESC": "land_use"},
    },
    "planning_area": {
        "path": os.path.join(DATA_DIR, "MP2014", "MP14_PLNG_AREA_WEB_PL.shp"),
        "fields": {"PLN_AREA_N": "planning_area", "REGION_N": "region"},
    },
    "subzone": {
        "path": os.path.join(DATA_DIR, "MP2014", "MP14_SUBZONE_WEB_PL.shp"),
        "fields": {"SUBZONE_N": "subzone"},
    },
    "mtz": {
        "path": os.path.join(DATA_DIR, "MTZ2000", "MP19_mtz2000_Boundary_v1.shp"),
        "fields": {"SUB_MTZ": "mtz_zone"},
    },
}


def load_buildings() -> gpd.GeoDataFrame:
    """Load buildings GeoJSON using lat/lon as Point geometry.
    Also stores raw polygon coordinates as JSON in _polygon_json column."""
    print("Loading buildings GeoJSON...")
    t0 = time.time()
    with open(GEOJSON_PATH) as f:
        data = json.load(f)

    records = []
    for feat in data["features"]:
        props = dict(feat["properties"])
        # Store original polygon geometry as compact JSON
        geom = feat.get("geometry")
        if geom and geom.get("type") in ("Polygon", "MultiPolygon"):
            props["_polygon_json"] = json.dumps(geom["coordinates"], separators=(",", ":"))
        else:
            props["_polygon_json"] = None
        records.append(props)

    geometry = [Point(r["longitude"], r["latitude"]) for r in records]
    gdf = gpd.GeoDataFrame(records, geometry=geometry, crs="EPSG:4326")
    print(f"  Loaded {len(gdf)} buildings in {time.time() - t0:.1f}s")
    return gdf


def load_bus_stops() -> gpd.GeoDataFrame:
    """Load bus stops GeoJSON, deduplicate by BUS_STOP_NUM."""
    print("Loading bus stops GeoJSON...")
    t0 = time.time()
    with open(BUS_STOP_GEOJSON_PATH) as f:
        data = json.load(f)

    records = []
    for feat in data["features"]:
        coords = feat["geometry"]["coordinates"]
        records.append({
            "bus_stop_num": feat["properties"]["BUS_STOP_NUM"],
            "longitude": coords[0],
            "latitude": coords[1],
        })

    gdf = gpd.GeoDataFrame(
        records,
        geometry=[Point(r["longitude"], r["latitude"]) for r in records],
        crs="EPSG:4326",
    )

    before = len(gdf)
    gdf = gdf.drop_duplicates(subset=["bus_stop_num"], keep="first")
    print(f"  Loaded {before} features, {len(gdf)} after dedup in {time.time() - t0:.1f}s")
    return gdf


def _spatial_join_generic(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Join a GeoDataFrame (with Point geometry in EPSG:4326) against all reference layers."""
    gdf = gdf.reset_index(drop=True)
    gdf["_bid"] = gdf.index

    for name, config in SHAPEFILES.items():
        t0 = time.time()
        print(f"  Loading {name} shapefile...")
        ref = load_shapefile(config["path"])
        cols_to_keep = list(config["fields"].keys()) + ["geometry"]
        ref = ref[cols_to_keep]

        print(f"    Spatial join ({name})...")
        gdf = gpd.sjoin(gdf, ref, how="left", predicate="within")
        if "index_right" in gdf.columns:
            gdf = gdf.drop(columns=["index_right"])

        for src_col, dst_col in config["fields"].items():
            if src_col in gdf.columns:
                gdf = gdf.rename(columns={src_col: dst_col})

        gdf = gdf.drop_duplicates(subset=["_bid"], keep="first")
        print(f"    Done {name} in {time.time() - t0:.1f}s")

    gdf = gdf.drop(columns=["_bid"])
    return gdf


def enrich_bus_stops_road(bus_stops: gpd.GeoDataFrame, buildings: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Assign nearest_road to each bus stop from the closest building with a road name."""
    print("Enriching bus stops with nearest road from buildings...")
    t0 = time.time()

    # Filter buildings that have a road name
    has_road = buildings[buildings["road"].notna()].copy()
    bld_coords = np.column_stack([
        has_road["latitude"].values * DEG_TO_M_LAT,
        has_road["longitude"].values * DEG_TO_M_LON,
    ])
    tree = cKDTree(bld_coords)

    bus_coords = np.column_stack([
        bus_stops["latitude"].values * DEG_TO_M_LAT,
        bus_stops["longitude"].values * DEG_TO_M_LON,
    ])
    dists, indices = tree.query(bus_coords, k=1)

    roads = has_road["road"].values
    bus_stops = bus_stops.copy()
    bus_stops["nearest_road"] = roads[indices]

    matched = bus_stops["nearest_road"].notna().sum()
    print(f"  Assigned nearest_road to {matched}/{len(bus_stops)} bus stops in {time.time() - t0:.1f}s")
    return bus_stops


def extract_stations(conn: sqlite3.Connection) -> list[dict]:
    """Extract MRT/LRT stations from buildings table, aggregating to one row per station."""
    print("Extracting MRT/LRT stations from buildings...")
    t0 = time.time()

    rows = conn.execute("""
        SELECT building_name, latitude, longitude, road, postal_code,
               planning_area, region, subzone, land_use, mtz_zone
        FROM buildings
        WHERE building_name LIKE '%MRT STATION' OR building_name LIKE '%LRT STATION'
    """).fetchall()

    # Group by building_name
    groups: dict[str, list] = {}
    for r in rows:
        name = r[0]
        groups.setdefault(name, []).append(r)

    stations = []
    for full_name, rows in sorted(groups.items()):
        if "MRT STATION" in full_name:
            station_type = "MRT"
            station_name = full_name.replace(" MRT STATION", "")
        else:
            station_type = "LRT"
            station_name = full_name.replace(" LRT STATION", "")

        lats = [r[1] for r in rows if r[1] is not None]
        lons = [r[2] for r in rows if r[2] is not None]

        def _mode(vals):
            filtered = [v for v in vals if v is not None]
            if not filtered:
                return None
            return Counter(filtered).most_common(1)[0][0]

        stations.append({
            "station_name": station_name,
            "station_type": station_type,
            "full_name": full_name,
            "latitude": sum(lats) / len(lats) if lats else None,
            "longitude": sum(lons) / len(lons) if lons else None,
            "road": _mode([r[3] for r in rows]),
            "postal_code": _mode([r[4] for r in rows]),
            "planning_area": _mode([r[5] for r in rows]),
            "region": _mode([r[6] for r in rows]),
            "subzone": _mode([r[7] for r in rows]),
            "land_use": _mode([r[8] for r in rows]),
            "mtz_zone": _mode([r[9] for r in rows]),
            "num_building_parts": len(rows),
        })

    print(f"  Extracted {len(stations)} stations in {time.time() - t0:.1f}s")
    return stations


def write_buildings(buildings: gpd.GeoDataFrame, conn: sqlite3.Connection):
    """Write buildings to SQLite."""
    print("Writing buildings table...")
    t0 = time.time()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE buildings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            gml_id TEXT,
            height REAL,
            measured_height REAL,
            creation_date TEXT,
            latitude REAL,
            longitude REAL,
            block TEXT,
            road TEXT,
            building_name TEXT,
            postal_code TEXT,
            source TEXT,
            land_use TEXT,
            planning_area TEXT,
            region TEXT,
            subzone TEXT,
            mtz_zone TEXT,
            polygon_json TEXT
        )
    """)

    # (dataframe_col, sql_col) pairs
    col_mapping = [
        ("gml_id", "gml_id"), ("height", "height"),
        ("measured_height", "measured_height"), ("creation_date", "creation_date"),
        ("latitude", "latitude"), ("longitude", "longitude"),
        ("block", "block"), ("road", "road"),
        ("building_name", "building_name"), ("postal_code", "postal_code"),
        ("source", "source"), ("land_use", "land_use"),
        ("planning_area", "planning_area"), ("region", "region"),
        ("subzone", "subzone"), ("mtz_zone", "mtz_zone"),
        ("_polygon_json", "polygon_json"),
    ]
    df_cols = [c[0] for c in col_mapping]
    sql_cols = [c[1] for c in col_mapping]

    rows = []
    for _, row in buildings.iterrows():
        values = []
        for col in df_cols:
            val = row.get(col)
            if val is None or (isinstance(val, float) and val != val):
                values.append(None)
            else:
                values.append(val)
        rows.append(tuple(values))

    placeholders = ", ".join(["?"] * len(sql_cols))
    col_names = ", ".join(sql_cols)
    cur.executemany(
        f"INSERT INTO buildings ({col_names}) VALUES ({placeholders})",
        rows,
    )

    cur.execute("CREATE INDEX idx_postal_code ON buildings(postal_code)")
    cur.execute("CREATE INDEX idx_buildings_lat_lon ON buildings(latitude, longitude)")
    cur.execute("CREATE INDEX idx_latitude ON buildings(latitude)")
    cur.execute("CREATE INDEX idx_longitude ON buildings(longitude)")
    cur.execute("CREATE INDEX idx_planning_area ON buildings(planning_area)")
    cur.execute("CREATE INDEX idx_land_use ON buildings(land_use)")

    cur.execute("""
        CREATE VIRTUAL TABLE buildings_fts USING fts5(
            building_name,
            road,
            block,
            postal_code,
            content='buildings',
            content_rowid='id'
        )
    """)
    cur.execute("""
        INSERT INTO buildings_fts(rowid, building_name, road, block, postal_code)
        SELECT id, COALESCE(building_name, ''), COALESCE(road, ''),
               COALESCE(block, ''), COALESCE(postal_code, '')
        FROM buildings
    """)

    conn.commit()
    count = cur.execute("SELECT count(*) FROM buildings").fetchone()[0]
    non_null_lu = cur.execute(
        "SELECT count(*) FROM buildings WHERE land_use IS NOT NULL"
    ).fetchone()[0]
    print(f"  Wrote {count} buildings ({non_null_lu} with land_use) in {time.time() - t0:.1f}s")


def write_bus_stops(bus_stops: gpd.GeoDataFrame, conn: sqlite3.Connection):
    """Write bus stops to SQLite."""
    print("Writing bus_stops table...")
    t0 = time.time()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE bus_stops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bus_stop_num TEXT NOT NULL UNIQUE,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            nearest_road TEXT,
            planning_area TEXT,
            region TEXT,
            subzone TEXT,
            mtz_zone TEXT,
            land_use TEXT
        )
    """)

    columns = [
        "bus_stop_num", "latitude", "longitude", "nearest_road",
        "planning_area", "region", "subzone", "mtz_zone", "land_use",
    ]

    rows = []
    for _, row in bus_stops.iterrows():
        values = []
        for col in columns:
            val = row.get(col)
            if val is None or (isinstance(val, float) and val != val):
                values.append(None)
            else:
                values.append(val)
        rows.append(tuple(values))

    placeholders = ", ".join(["?"] * len(columns))
    col_names = ", ".join(columns)
    cur.executemany(
        f"INSERT INTO bus_stops ({col_names}) VALUES ({placeholders})",
        rows,
    )

    cur.execute("CREATE UNIQUE INDEX idx_bus_stop_num ON bus_stops(bus_stop_num)")
    cur.execute("CREATE INDEX idx_bus_stops_latitude ON bus_stops(latitude)")
    cur.execute("CREATE INDEX idx_bus_stops_longitude ON bus_stops(longitude)")
    cur.execute("CREATE INDEX idx_bus_stops_planning_area ON bus_stops(planning_area)")

    cur.execute("""
        CREATE VIRTUAL TABLE bus_stops_fts USING fts5(
            bus_stop_num,
            nearest_road,
            planning_area,
            subzone,
            content='bus_stops',
            content_rowid='id'
        )
    """)
    cur.execute("""
        INSERT INTO bus_stops_fts(rowid, bus_stop_num, nearest_road, planning_area, subzone)
        SELECT id, COALESCE(bus_stop_num, ''), COALESCE(nearest_road, ''),
               COALESCE(planning_area, ''), COALESCE(subzone, '')
        FROM bus_stops
    """)

    conn.commit()
    count = cur.execute("SELECT count(*) FROM bus_stops").fetchone()[0]
    print(f"  Wrote {count} bus stops in {time.time() - t0:.1f}s")


def write_stations(stations: list[dict], conn: sqlite3.Connection):
    """Write stations to SQLite."""
    print("Writing stations table...")
    t0 = time.time()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE stations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            station_name TEXT NOT NULL,
            station_type TEXT NOT NULL,
            full_name TEXT NOT NULL UNIQUE,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            road TEXT,
            postal_code TEXT,
            planning_area TEXT,
            region TEXT,
            subzone TEXT,
            land_use TEXT,
            mtz_zone TEXT,
            num_building_parts INTEGER
        )
    """)

    columns = [
        "station_name", "station_type", "full_name",
        "latitude", "longitude", "road", "postal_code",
        "planning_area", "region", "subzone", "land_use", "mtz_zone",
        "num_building_parts",
    ]

    rows = []
    for station in stations:
        values = []
        for col in columns:
            val = station.get(col)
            if val is None or (isinstance(val, float) and val != val):
                values.append(None)
            else:
                values.append(val)
        rows.append(tuple(values))

    placeholders = ", ".join(["?"] * len(columns))
    col_names = ", ".join(columns)
    cur.executemany(
        f"INSERT INTO stations ({col_names}) VALUES ({placeholders})",
        rows,
    )

    cur.execute("CREATE INDEX idx_stations_type ON stations(station_type)")
    cur.execute("CREATE INDEX idx_stations_latitude ON stations(latitude)")
    cur.execute("CREATE INDEX idx_stations_longitude ON stations(longitude)")
    cur.execute("CREATE INDEX idx_stations_planning_area ON stations(planning_area)")

    cur.execute("""
        CREATE VIRTUAL TABLE stations_fts USING fts5(
            station_name,
            full_name,
            road,
            planning_area,
            subzone,
            content='stations',
            content_rowid='id'
        )
    """)
    cur.execute("""
        INSERT INTO stations_fts(rowid, station_name, full_name, road, planning_area, subzone)
        SELECT id, COALESCE(station_name, ''), COALESCE(full_name, ''),
               COALESCE(road, ''), COALESCE(planning_area, ''), COALESCE(subzone, '')
        FROM stations
    """)

    conn.commit()
    count = cur.execute("SELECT count(*) FROM stations").fetchone()[0]
    mrt = cur.execute("SELECT count(*) FROM stations WHERE station_type='MRT'").fetchone()[0]
    lrt = cur.execute("SELECT count(*) FROM stations WHERE station_type='LRT'").fetchone()[0]
    print(f"  Wrote {count} stations ({mrt} MRT, {lrt} LRT) in {time.time() - t0:.1f}s")


def write_chargers(conn: sqlite3.Connection):
    """Load charger_info.csv and write chargers table to SQLite."""
    print("Writing chargers table...")
    t0 = time.time()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE chargers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            postal_code TEXT,
            address TEXT,
            latitude REAL,
            longitude REAL,
            category TEXT,
            car_lots INTEGER,
            motorcycle_lots INTEGER,
            total_lots INTEGER,
            exist_7_4 INTEGER,
            exist_30 INTEGER,
            exist_50 INTEGER,
            exist_60 INTEGER,
            exist_100 INTEGER,
            exist_120 INTEGER,
            exist_150 INTEGER,
            exist_190 INTEGER,
            exist_sc_total INTEGER,
            exist_fc_total INTEGER,
            exist_charger_total INTEGER,
            new_total_sc INTEGER,
            new_total_fc_50 INTEGER,
            new_total_ufc_150 INTEGER,
            energy_demand_kwh REAL,
            energy_served_sc_kwh REAL,
            energy_served_fc_50_kwh REAL,
            energy_served_ufc_150_kwh REAL,
            energy_served_other_fc_kwh REAL,
            total_energy_served_kwh REAL,
            total_energy_capacity_kwh REAL,
            planning_area TEXT
        )
    """)

    # CSV column -> DB column mapping
    col_map = {
        "Name": ("name", str),
        "postal_code": ("postal_code", str),
        "Address_SLA": ("address", str),
        "lat": ("latitude", float),
        "lon": ("longitude", float),
        "Final_CP_category": ("category", str),
        "Car": ("car_lots", int),
        "Motorcycle": ("motorcycle_lots", int),
        "total_lots": ("total_lots", int),
        "exist_7_4": ("exist_7_4", int),
        "exist_30": ("exist_30", int),
        "exist_50": ("exist_50", int),
        "exist_60": ("exist_60", int),
        "exist_100": ("exist_100", int),
        "exist_120": ("exist_120", int),
        "exist_150": ("exist_150", int),
        "exist_190": ("exist_190", int),
        "exist_sc_total": ("exist_sc_total", int),
        "exist_fc_total": ("exist_fc_total", int),
        "exist_charger_total": ("exist_charger_total", int),
        "new_total_sc": ("new_total_sc", int),
        "new_total_fc_50": ("new_total_fc_50", int),
        "new_total_ufc_150": ("new_total_ufc_150", int),
        "Energy_demand_kWh": ("energy_demand_kwh", float),
        "energy_served_sc_kwh": ("energy_served_sc_kwh", float),
        "energy_served_fc_50_kwh": ("energy_served_fc_50_kwh", float),
        "energy_served_ufc_150_kwh": ("energy_served_ufc_150_kwh", float),
        "energy_served_other_fc_kwh": ("energy_served_other_fc_kwh", float),
    }

    db_columns = [v[0] for v in col_map.values()] + ["planning_area"]

    postal_list_rows = []  # (row_index, postal_code) for the lookup table

    with open(CHARGER_CSV_PATH, newline="") as f:
        reader = csv.DictReader(f)
        rows = []
        for csv_row in reader:
            values = []
            for csv_col, (_, typ) in col_map.items():
                raw = csv_row.get(csv_col, "").strip()
                if raw == "":
                    values.append(None)
                else:
                    try:
                        values.append(typ(float(raw)) if typ is int else typ(raw))
                    except (ValueError, TypeError):
                        values.append(None)
            values.append(None)  # planning_area — filled below
            rows.append(tuple(values))

            # Parse Postal_list (e.g. "['560215', '560216']")
            raw_pl = csv_row.get("Postal_list", "").strip()
            if raw_pl:
                try:
                    codes = ast.literal_eval(raw_pl)
                    if isinstance(codes, list):
                        for pc in codes:
                            postal_list_rows.append((len(rows), str(pc).strip()))
                except (ValueError, SyntaxError):
                    pass

    placeholders = ", ".join(["?"] * len(db_columns))
    col_names = ", ".join(db_columns)
    cur.executemany(
        f"INSERT INTO chargers ({col_names}) VALUES ({placeholders})",
        rows,
    )

    # Compute total_energy_served_kwh from the 4 component columns
    cur.execute("""
        UPDATE chargers SET total_energy_served_kwh =
            COALESCE(energy_served_sc_kwh, 0)
            + COALESCE(energy_served_fc_50_kwh, 0)
            + COALESCE(energy_served_ufc_150_kwh, 0)
            + COALESCE(energy_served_other_fc_kwh, 0)
    """)

    # Compute total_energy_capacity_kwh = sum(num_chargers * rating_kw) * 24h
    cur.execute("""
        UPDATE chargers SET total_energy_capacity_kwh = (
            COALESCE(exist_7_4, 0) * 7.4
            + COALESCE(exist_30, 0) * 30
            + COALESCE(exist_50, 0) * 50
            + COALESCE(exist_60, 0) * 60
            + COALESCE(exist_100, 0) * 100
            + COALESCE(exist_120, 0) * 120
            + COALESCE(exist_150, 0) * 150
            + COALESCE(exist_190, 0) * 190
            + COALESCE(new_total_sc, 0) * 7.4
            + COALESCE(new_total_fc_50, 0) * 50
            + COALESCE(new_total_ufc_150, 0) * 150
        ) * 24
    """)

    # Look up planning_area from buildings via nearest match
    charger_rows = cur.execute("SELECT id, latitude, longitude FROM chargers").fetchall()
    if charger_rows:
        bld_rows = conn.execute(
            "SELECT id, latitude, longitude, planning_area FROM buildings WHERE planning_area IS NOT NULL"
        ).fetchall()
        if bld_rows:
            bld_coords = np.array([[r[1], r[2]] for r in bld_rows], dtype=np.float64)
            bld_coords_m = np.column_stack([
                bld_coords[:, 0] * DEG_TO_M_LAT,
                bld_coords[:, 1] * DEG_TO_M_LON,
            ])
            tree = cKDTree(bld_coords_m)
            bld_areas = [r[3] for r in bld_rows]

            for cid, clat, clon in charger_rows:
                if clat is None or clon is None:
                    continue
                query_m = np.array([clat * DEG_TO_M_LAT, clon * DEG_TO_M_LON])
                _, idx = tree.query(query_m, k=1)
                cur.execute(
                    "UPDATE chargers SET planning_area = ? WHERE id = ?",
                    (bld_areas[idx], cid),
                )

    cur.execute("CREATE INDEX idx_chargers_postal_code ON chargers(postal_code)")
    cur.execute("CREATE INDEX idx_chargers_latitude ON chargers(latitude)")
    cur.execute("CREATE INDEX idx_chargers_longitude ON chargers(longitude)")

    # Lookup table: all postal codes associated with each charger
    cur.execute("""
        CREATE TABLE charger_postal_codes (
            charger_id INTEGER NOT NULL REFERENCES chargers(id),
            postal_code TEXT NOT NULL
        )
    """)
    cur.executemany(
        "INSERT INTO charger_postal_codes (charger_id, postal_code) VALUES (?, ?)",
        postal_list_rows,
    )
    cur.execute("CREATE INDEX idx_cpc_postal_code ON charger_postal_codes(postal_code)")
    cur.execute("CREATE INDEX idx_cpc_charger_id ON charger_postal_codes(charger_id)")

    cur.execute("""
        CREATE VIRTUAL TABLE chargers_fts USING fts5(
            name,
            address,
            postal_code,
            category,
            content='chargers',
            content_rowid='id'
        )
    """)
    cur.execute("""
        INSERT INTO chargers_fts(rowid, name, address, postal_code, category)
        SELECT id, COALESCE(name, ''), COALESCE(address, ''),
               COALESCE(postal_code, ''), COALESCE(category, '')
        FROM chargers
    """)

    conn.commit()
    count = cur.execute("SELECT count(*) FROM chargers").fetchone()[0]
    with_area = cur.execute(
        "SELECT count(*) FROM chargers WHERE planning_area IS NOT NULL"
    ).fetchone()[0]
    pc_count = cur.execute("SELECT count(*) FROM charger_postal_codes").fetchone()[0]
    print(f"  Wrote {count} chargers ({with_area} with planning_area, {pc_count} postal code mappings) in {time.time() - t0:.1f}s")


def main():
    t_total = time.time()

    # Load data
    buildings = load_buildings()
    bus_stops = load_bus_stops()

    # Spatial join both datasets against reference layers
    print("Spatial joining buildings...")
    buildings = _spatial_join_generic(buildings)
    print("Spatial joining bus stops...")
    bus_stops = _spatial_join_generic(bus_stops)

    # Enrich bus stops with nearest road from buildings
    bus_stops = enrich_bus_stops_road(bus_stops, buildings)

    # Create DB and write all tables
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    conn = sqlite3.connect(DB_PATH)

    write_buildings(buildings, conn)
    extract_and_write_stations(conn)
    write_bus_stops(bus_stops, conn)
    write_chargers(conn)

    conn.close()
    print(f"\nTotal time: {time.time() - t_total:.1f}s")
    print(f"Database: {DB_PATH}")


def extract_and_write_stations(conn: sqlite3.Connection):
    """Extract stations from buildings table and write to stations table."""
    stations = extract_stations(conn)
    write_stations(stations, conn)


if __name__ == "__main__":
    main()
