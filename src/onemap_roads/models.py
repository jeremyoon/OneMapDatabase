"""Data models for the road network graph."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Node:
    """A graph node identified by its raw coordinate string from the API."""
    coord_str: str   # e.g. "1.32505,103.841685"
    lat: float
    lon: float


@dataclass(frozen=True, slots=True)
class Edge:
    """A directed road segment between two nodes."""
    from_node: str        # coord_str of source node
    to_node: str          # coord_str of target node
    street_name: str
    distance_m: float
    time_s: float
    bearing_start: str    # e.g. "North East", "South"
    bearing_end: str
    turn_direction: str   # e.g. "Left", "Right", "Destination"
    geometry_coords: tuple[tuple[float, float], ...] = field(default=())  # (lat, lon) pairs


@dataclass(slots=True)
class RouteResult:
    """Parsed result of a single route query."""
    start_coord: str      # "lat,lon" of origin
    end_coord: str        # "lat,lon" of destination
    total_distance_m: float
    total_time_s: float
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    raw_geometry: str = ""  # encoded polyline
