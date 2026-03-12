"""Parse OneMap routing API responses into nodes and edges."""

from __future__ import annotations

import json

from .models import Node, Edge, RouteResult
from .polyline import decode_polyline, segment_polyline


def parse_route_response(
    response_text: str,
    start_coord: str,
    end_coord: str,
) -> RouteResult | None:
    """Parse a JSON route response into a RouteResult with nodes and edges.

    Returns None if the response indicates no route found.
    """
    data = json.loads(response_text)

    # Check for route existence
    if data.get("status_message") == "Found route between points":
        pass
    elif "route_geometry" not in data:
        return None

    route_geom = data.get("route_geometry", "")
    route_instructions = data.get("route_instructions", [])
    route_summary = data.get("route_summary", {})

    if not route_instructions:
        return None

    total_distance = float(route_summary.get("total_distance", 0))
    total_time = float(route_summary.get("total_time", 0))

    # Decode polyline for geometry segments
    polyline_coords = decode_polyline(route_geom) if route_geom else []

    # Extract waypoint coordinates from instructions
    # Actual format: [direction, street, distance_m, coord_str, time_s,
    #                  dist_display, bearing_start, bearing_end, mode, description]
    waypoint_coords: list[tuple[float, float]] = []
    instruction_data: list[dict] = []

    for inst in route_instructions:
        coord_raw = inst[3]  # e.g. "1.32505,103.841685"
        parts = coord_raw.split(",")
        lat = float(parts[0])
        lon = float(parts[1])
        waypoint_coords.append((lat, lon))

        instruction_data.append({
            "direction": inst[0],         # "Head", "Right", "Left", "Destination"
            "street_name": inst[1],
            "distance_m": float(inst[2]),
            "coord_str": coord_raw,
            "time_s": float(inst[4]),
            "bearing_start": inst[6] if len(inst) > 6 else "",  # "North East"
            "bearing_end": inst[7] if len(inst) > 7 else "",    # "North"
        })

    # Segment polyline between waypoints
    if polyline_coords and len(waypoint_coords) >= 2:
        segments = segment_polyline(polyline_coords, waypoint_coords)
    else:
        segments = [[] for _ in range(max(0, len(waypoint_coords) - 1))]

    # Build nodes
    nodes: list[Node] = []
    for wp in instruction_data:
        parts = wp["coord_str"].split(",")
        node = Node(
            coord_str=wp["coord_str"],
            lat=float(parts[0]),
            lon=float(parts[1]),
        )
        nodes.append(node)

    # Build edges: edge[i] connects node[i] → node[i+1], uses instruction[i]
    edges: list[Edge] = []
    for i in range(len(instruction_data) - 1):
        src = instruction_data[i]
        dst = instruction_data[i + 1]

        # Skip zero-distance edges (e.g. "Destination" instructions)
        if src["distance_m"] <= 0 and src["direction"].lower().startswith("destination"):
            continue

        geom = tuple(tuple(c) for c in segments[i]) if i < len(segments) and segments[i] else ()

        edge = Edge(
            from_node=src["coord_str"],
            to_node=dst["coord_str"],
            street_name=src["street_name"],
            distance_m=src["distance_m"],
            time_s=src["time_s"],
            bearing_start=src["bearing_start"],
            bearing_end=src["bearing_end"],
            turn_direction=dst["direction"],  # turn at the destination node
            geometry_coords=geom,
        )
        edges.append(edge)

    return RouteResult(
        start_coord=start_coord,
        end_coord=end_coord,
        total_distance_m=total_distance,
        total_time_s=total_time,
        nodes=nodes,
        edges=edges,
        raw_geometry=route_geom,
    )
