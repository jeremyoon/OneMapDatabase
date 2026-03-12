"""Export road network to GeoJSON and GraphML formats."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import networkx as nx

from .config import EXPORT_DIR
from .graph import build_graph
from .persistence import Database

log = logging.getLogger(__name__)


def export_geojson(db: Database, output_dir: Path = EXPORT_DIR) -> Path:
    """Export edges as a GeoJSON FeatureCollection of LineStrings.

    Coordinates are [lon, lat] per GeoJSON spec.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "road_network.geojson"

    features = []
    for edge in db.iter_all_edges():
        geom = edge["geometry"]
        if geom:
            # Geometry stored as [(lat, lon), ...] — swap to [lon, lat]
            coords = [[pt[1], pt[0]] for pt in geom]
        else:
            # Fallback: straight line from→to
            coords = [
                [edge["from_lon"], edge["from_lat"]],
                [edge["to_lon"], edge["to_lat"]],
            ]

        feature = {
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": coords,
            },
            "properties": {
                "from_node": edge["from_node"],
                "to_node": edge["to_node"],
                "street_name": edge["street_name"],
                "distance_m": edge["distance_m"],
                "time_s": edge["time_s"],
                "turn_direction": edge["turn_direction"],
            },
        }
        features.append(feature)

    geojson = {
        "type": "FeatureCollection",
        "features": features,
    }

    with open(out_path, "w") as f:
        json.dump(geojson, f)

    log.info("Exported %d edges to %s", len(features), out_path)
    return out_path


def export_nodes_geojson(db: Database, output_dir: Path = EXPORT_DIR) -> Path:
    """Export nodes as a GeoJSON FeatureCollection of Points."""
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "road_nodes.geojson"

    features = []
    for node in db.iter_all_nodes():
        feature = {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [node["lon"], node["lat"]],
            },
            "properties": {
                "coord_str": node["coord_str"],
            },
        }
        features.append(feature)

    geojson = {
        "type": "FeatureCollection",
        "features": features,
    }

    with open(out_path, "w") as f:
        json.dump(geojson, f)

    log.info("Exported %d nodes to %s", len(features), out_path)
    return out_path


def export_graphml(db: Database, output_dir: Path = EXPORT_DIR) -> Path:
    """Export the road network as a GraphML file."""
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "road_network.graphml"

    G = build_graph(db)

    # GraphML can't serialize list/dict attributes — convert geometry to string
    for u, v, k, data in G.edges(keys=True, data=True):
        if data.get("geometry"):
            data["geometry"] = json.dumps(data["geometry"])
        else:
            data["geometry"] = ""

    nx.write_graphml(G, str(out_path))
    log.info("Exported GraphML (%d nodes, %d edges) to %s", G.number_of_nodes(), G.number_of_edges(), out_path)
    return out_path


def export_all(db: Database, output_dir: Path = EXPORT_DIR) -> dict[str, Path]:
    """Run all exports and return paths."""
    return {
        "edges_geojson": export_geojson(db, output_dir),
        "nodes_geojson": export_nodes_geojson(db, output_dir),
        "graphml": export_graphml(db, output_dir),
    }
