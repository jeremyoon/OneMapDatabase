"""Shapefile loading utility.

Handles fiona 1.9.x / shapely 2.0.4 compatibility: fiona.model.Geometry
objects aren't directly usable by shapely, so we serialize through JSON.
Also reprojects from SVY21 (EPSG:3414) to WGS84 (EPSG:4326).
"""

import json

import fiona
import geopandas as gpd
import shapely
from pyproj import Transformer


_transformer = Transformer.from_crs("EPSG:3414", "EPSG:4326", always_xy=True)


def _convert_tuples(obj):
    """Recursively convert tuples to lists for JSON serialization."""
    if isinstance(obj, (tuple, list)):
        return [_convert_tuples(item) for item in obj]
    return obj


def _reproject_coords(coords, depth):
    """Recursively reproject coordinates from SVY21 to WGS84.

    depth=0: a single point [x, y]
    depth=1: a ring [[x,y], ...]
    depth=2: a polygon [ring, ring, ...]
    depth=3: a multipolygon [polygon, polygon, ...]
    """
    if depth == 0:
        lon, lat = _transformer.transform(coords[0], coords[1])
        return [lon, lat]
    return [_reproject_coords(c, depth - 1) for c in coords]


def _geom_depth(geom_type):
    """Return coordinate nesting depth for GeoJSON geometry types."""
    return {
        "Point": 0, "MultiPoint": 1,
        "LineString": 1, "MultiLineString": 2,
        "Polygon": 2, "MultiPolygon": 3,
    }[geom_type]


def load_shapefile(path: str) -> gpd.GeoDataFrame:
    """Load a shapefile and reproject from SVY21 to WGS84.

    Works around fiona/shapely compat issues by:
    1. Converting coordinate tuples to lists
    2. Reprojecting SVY21→WGS84 at coordinate level
    3. Parsing through shapely.from_geojson
    """
    records = []
    with fiona.open(path) as src:
        for feat in src:
            props = dict(feat["properties"])
            geom_mapping = dict(feat["geometry"])
            geom_mapping["coordinates"] = _convert_tuples(geom_mapping["coordinates"])
            depth = _geom_depth(geom_mapping["type"])
            geom_mapping["coordinates"] = _reproject_coords(
                geom_mapping["coordinates"], depth
            )
            geom_json = json.dumps(geom_mapping)
            geom = shapely.from_geojson(geom_json)
            if not geom.is_valid:
                geom = geom.buffer(0)
            props["geometry"] = geom
            records.append(props)

    gdf = gpd.GeoDataFrame(records, geometry="geometry", crs="EPSG:4326")
    return gdf
