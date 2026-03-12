"""Extract (lat, lon) per postal code from the GeoJSON dataset and build a grid index."""

from __future__ import annotations

import json
import math
from pathlib import Path

from .config import GEOJSON_PATH, GRID_CELL_KM


def load_postal_endpoints(
    geojson_path: Path = GEOJSON_PATH,
) -> dict[str, tuple[float, float]]:
    """Load unique postal codes → (lat, lon) from the GeoJSON file.

    Takes the first occurrence of each postal code.
    Skips features with null or 'NIL' postal codes.
    """
    endpoints: dict[str, tuple[float, float]] = {}

    with open(geojson_path, "r") as f:
        data = json.load(f)

    for feat in data["features"]:
        props = feat["properties"]
        pc = props.get("postal_code")
        if not pc or pc == "NIL":
            continue
        if pc in endpoints:
            continue
        lat = props.get("latitude")
        lon = props.get("longitude")
        if lat is not None and lon is not None:
            endpoints[pc] = (float(lat), float(lon))

    return endpoints


def build_grid_index(
    endpoints: dict[str, tuple[float, float]],
    cell_km: float = GRID_CELL_KM,
) -> dict[tuple[int, int], list[str]]:
    """Index postal codes into grid cells.

    Cell key = (floor(lat / cell_deg), floor(lon / cell_deg))
    where cell_deg ≈ cell_km / 111 km/degree.
    """
    cell_deg = cell_km / 111.0
    grid: dict[tuple[int, int], list[str]] = {}

    for pc, (lat, lon) in endpoints.items():
        cell = (math.floor(lat / cell_deg), math.floor(lon / cell_deg))
        grid.setdefault(cell, []).append(pc)

    return grid


def coord_str(lat: float, lon: float) -> str:
    """Format lat/lon as the OneMap API coordinate string: 'lat,lon'."""
    return f"{lat},{lon}"
