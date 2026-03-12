"""MCP server exposing Singapore road network data for routing and querying."""

from __future__ import annotations

import heapq
import json
import math
import logging
import os

import networkx as nx
from mcp.server.fastmcp import FastMCP

from .config import DB_PATH
from .graph import build_graph
from .persistence import Database

log = logging.getLogger(__name__)

mcp = FastMCP(
    "singapore-roads",
    host=os.environ.get("MCP_HOST", "127.0.0.1"),
    port=int(os.environ.get("MCP_PORT", "8000")),
    instructions=(
        "Singapore road network graph with ~48k directed edges and ~34k intersection nodes. "
        "Use search_streets to discover street names, search_edges to get edge details, "
        "find_intersection to find where two streets meet, get_node_edges for all edges "
        "at an intersection, find_route for shortest-path routing, and follow_streets "
        "to trace a described path through named streets (e.g. 'down Bukit Timah Road, "
        "turn right onto Kheam Hock Road')."
    ),
)

# ── Globals loaded at startup ────────────────────────────────────────
_db: Database | None = None
_G: nx.MultiDiGraph | None = None
_street_index: dict[str, list[dict]] | None = None  # street_name_upper → [edge dicts]
_node_edges: dict[str, list[dict]] | None = None     # coord_str → [edge dicts from that node]


def _init():
    """Lazy-load the database and graph on first tool call."""
    global _db, _G, _street_index, _node_edges
    if _G is not None:
        return

    log.info("Loading road network into memory...")
    _db = Database(DB_PATH)
    _G = build_graph(_db)

    # Build street name index and node-edge index
    _street_index = {}
    _node_edges = {}

    for edge in _db.iter_all_edges():
        d = _edge_to_dict(edge)
        name_upper = (edge["street_name"] or "").upper()
        _street_index.setdefault(name_upper, []).append(d)
        _node_edges.setdefault(edge["from_node"], []).append(d)

    log.info(
        "Loaded %d nodes, %d edges, %d unique streets",
        _G.number_of_nodes(), _G.number_of_edges(), len(_street_index),
    )


def _edge_to_dict(edge: dict) -> dict:
    """Convert a raw DB edge dict to a clean output dict."""
    return {
        "from_node": edge["from_node"],
        "to_node": edge["to_node"],
        "street_name": edge["street_name"],
        "distance_m": edge["distance_m"],
        "time_s": edge["time_s"],
        "bearing_start": edge["bearing_start"],
        "bearing_end": edge["bearing_end"],
        "turn_direction": edge["turn_direction"],
        "from_lat": edge["from_lat"],
        "from_lon": edge["from_lon"],
        "to_lat": edge["to_lat"],
        "to_lon": edge["to_lon"],
    }


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Approximate distance in meters between two lat/lon points."""
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return 6371000 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _nearest_node(lat: float, lon: float) -> str | None:
    """Find the graph node nearest to a lat/lon coordinate."""
    _init()
    best_node = None
    best_dist = float("inf")
    for node_id, data in _G.nodes(data=True):
        d = _haversine_m(lat, lon, data["lat"], data["lon"])
        if d < best_dist:
            best_dist = d
            best_node = node_id
    return best_node


def _format_edge_list(edges: list[dict], limit: int = 50) -> str:
    """Format a list of edges as readable text."""
    if not edges:
        return "No edges found."

    truncated = len(edges) > limit
    show = edges[:limit]

    lines = [f"Found {len(edges)} edge(s)" + (f" (showing first {limit})" if truncated else "") + ":\n"]
    for i, e in enumerate(show, 1):
        lines.append(
            f"{i}. {e['street_name']}: "
            f"{e['from_node']} -> {e['to_node']} | "
            f"{e['distance_m']:.0f}m, {e['time_s']:.0f}s | "
            f"bearing {e['bearing_start']} -> {e['bearing_end']} | "
            f"turn: {e['turn_direction']}"
        )
    return "\n".join(lines)


# ── MCP Tools ────────────────────────────────────────────────────────

@mcp.tool()
def search_streets(pattern: str) -> str:
    """Search for street names matching a pattern (case-insensitive substring match).

    Use this first to discover exact street names before querying edges.

    Args:
        pattern: Substring to search for in street names (e.g. "bukit timah", "kheam hock")
    """
    _init()
    pattern_upper = pattern.upper()
    matches = sorted(
        name for name in _street_index
        if pattern_upper in name
    )
    if not matches:
        return f"No streets matching '{pattern}'."

    lines = [f"Found {len(matches)} street(s) matching '{pattern}':\n"]
    for name in matches[:50]:
        count = len(_street_index[name])
        lines.append(f"  {name} ({count} edges)")
    if len(matches) > 50:
        lines.append(f"  ... and {len(matches) - 50} more")
    return "\n".join(lines)


@mcp.tool()
def search_edges(street_name: str, limit: int = 30) -> str:
    """Get all directed edges for a specific street name.

    Returns edge details including from/to nodes, distance, time, bearings,
    and turn direction. Use search_streets first if unsure of exact name.

    Args:
        street_name: Exact street name (case-insensitive), e.g. "BUKIT TIMAH ROAD"
        limit: Maximum number of edges to return (default 30)
    """
    _init()
    edges = _street_index.get(street_name.upper(), [])
    return _format_edge_list(edges, limit)


@mcp.tool()
def find_intersection(street_a: str, street_b: str) -> str:
    """Find the intersection node(s) where two streets meet.

    Returns the shared nodes and all edges at each intersection, which lets
    you see how traffic flows between the two streets.

    Args:
        street_a: First street name (case-insensitive)
        street_b: Second street name (case-insensitive)
    """
    _init()
    edges_a = _street_index.get(street_a.upper(), [])
    edges_b = _street_index.get(street_b.upper(), [])

    if not edges_a:
        return f"Street '{street_a}' not found."
    if not edges_b:
        return f"Street '{street_b}' not found."

    # Collect all nodes touched by each street
    nodes_a = set()
    for e in edges_a:
        nodes_a.add(e["from_node"])
        nodes_a.add(e["to_node"])

    nodes_b = set()
    for e in edges_b:
        nodes_b.add(e["from_node"])
        nodes_b.add(e["to_node"])

    shared = nodes_a & nodes_b
    if not shared:
        return f"No intersection found between '{street_a}' and '{street_b}'."

    lines = [f"Found {len(shared)} intersection node(s) between {street_a.upper()} and {street_b.upper()}:\n"]
    for node in sorted(shared):
        node_data = _G.nodes[node]
        lines.append(f"Node {node} (lat={node_data['lat']}, lon={node_data['lon']})")

        # Show edges AT this node involving either street
        lines.append("  Edges FROM this node:")
        for e in _node_edges.get(node, []):
            lines.append(
                f"    -> {e['to_node']} via {e['street_name']} "
                f"({e['distance_m']:.0f}m, bearing {e['bearing_start']}, turn: {e['turn_direction']})"
            )

        # Show edges TO this node
        incoming = []
        for e_list in [edges_a, edges_b]:
            for e in e_list:
                if e["to_node"] == node:
                    incoming.append(e)
        if incoming:
            lines.append("  Edges TO this node:")
            for e in incoming:
                lines.append(
                    f"    <- {e['from_node']} via {e['street_name']} "
                    f"({e['distance_m']:.0f}m, bearing {e['bearing_end']}, turn: {e['turn_direction']})"
                )
        lines.append("")

    return "\n".join(lines)


@mcp.tool()
def get_node_edges(node_coord: str) -> str:
    """Get all edges connected to a specific intersection node.

    Shows both outgoing and incoming edges with full details.

    Args:
        node_coord: Node coordinate string, e.g. "1.32505,103.841685"
    """
    _init()

    if node_coord not in _G:
        return f"Node '{node_coord}' not found in the graph."

    node_data = _G.nodes[node_coord]
    lines = [f"Node {node_coord} (lat={node_data['lat']}, lon={node_data['lon']})\n"]

    # Outgoing
    out_edges = _node_edges.get(node_coord, [])
    lines.append(f"Outgoing edges ({len(out_edges)}):")
    for e in out_edges:
        lines.append(
            f"  -> {e['to_node']} via {e['street_name']} "
            f"({e['distance_m']:.0f}m, {e['time_s']:.0f}s, "
            f"bearing {e['bearing_start']}->{e['bearing_end']}, turn: {e['turn_direction']})"
        )

    # Incoming
    in_edges = []
    for pred in _G.predecessors(node_coord):
        for key, data in _G[pred][node_coord].items():
            in_edges.append({
                "from_node": pred,
                "street_name": data.get("street_name", key),
                "distance_m": data.get("distance_m", 0),
                "bearing_end": data.get("bearing_end", ""),
                "turn_direction": data.get("turn_direction", ""),
            })

    lines.append(f"\nIncoming edges ({len(in_edges)}):")
    for e in in_edges:
        lines.append(
            f"  <- {e['from_node']} via {e['street_name']} "
            f"({e['distance_m']:.0f}m, bearing_end {e['bearing_end']}, turn: {e['turn_direction']})"
        )

    return "\n".join(lines)


@mcp.tool()
def find_route(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    weight: str = "distance_m",
) -> str:
    """Find the shortest route between two coordinates through the road network.

    Uses Dijkstra's algorithm on the scraped graph. The route is constrained
    to roads that have been discovered by the scraper.

    Args:
        start_lat: Starting latitude
        start_lon: Starting longitude
        end_lat: Ending latitude
        end_lon: Ending longitude
        weight: Edge weight for shortest path — "distance_m" (default) or "time_s"
    """
    _init()

    start_node = _nearest_node(start_lat, start_lon)
    end_node = _nearest_node(end_lat, end_lon)

    if not start_node or not end_node:
        return "Could not find graph nodes near the given coordinates."

    start_data = _G.nodes[start_node]
    end_data = _G.nodes[end_node]

    try:
        path = nx.shortest_path(_G, start_node, end_node, weight=weight)
    except nx.NetworkXNoPath:
        return (
            f"No route found between {start_node} and {end_node}. "
            "The nodes may be in disconnected components of the scraped graph."
        )

    # Build route description
    total_dist = 0
    total_time = 0
    steps = []

    for i in range(len(path) - 1):
        u, v = path[i], path[i + 1]
        # Pick the edge with smallest weight
        edge_data = min(_G[u][v].values(), key=lambda d: d.get(weight, float("inf")))
        dist = edge_data.get("distance_m", 0)
        time_s = edge_data.get("time_s", 0)
        total_dist += dist
        total_time += time_s
        steps.append(
            f"{i+1}. {edge_data.get('street_name', '?')}: "
            f"{u} -> {v} | {dist:.0f}m, {time_s:.0f}s | "
            f"bearing {edge_data.get('bearing_start', '?')}->{edge_data.get('bearing_end', '?')} | "
            f"turn: {edge_data.get('turn_direction', '?')}"
        )

    lines = [
        f"Route from ({start_lat}, {start_lon}) to ({end_lat}, {end_lon})",
        f"Snapped to: {start_node} -> {end_node}",
        f"  Start snap distance: {_haversine_m(start_lat, start_lon, start_data['lat'], start_data['lon']):.0f}m",
        f"  End snap distance: {_haversine_m(end_lat, end_lon, end_data['lat'], end_data['lon']):.0f}m",
        f"Total: {total_dist:.0f}m ({total_dist/1000:.2f}km), {total_time:.0f}s ({total_time/60:.1f}min)",
        f"Steps ({len(steps)}):\n",
    ]
    lines.extend(steps)
    return "\n".join(lines)


@mcp.tool()
def follow_streets(street_names: list[str]) -> str:
    """Trace a path through the road network following a sequence of street names.

    Finds connected edges that follow the given streets in order, showing
    where each transition (turn) happens. Use this for queries like
    "going down Bukit Timah Road and turning right into Kheam Hock Road".

    Args:
        street_names: Ordered list of street names to follow, e.g. ["BUKIT TIMAH ROAD", "KHEAM HOCK ROAD"]
    """
    _init()

    if len(street_names) < 1:
        return "Provide at least one street name."

    # Normalize
    names = [n.upper() for n in street_names]

    # Validate all streets exist
    for name in names:
        if name not in _street_index:
            return f"Street '{name}' not found. Use search_streets to find the correct name."

    if len(names) == 1:
        edges = _street_index[names[0]]
        return _format_edge_list(edges)

    # For each consecutive pair of streets, find the intersection and the edges
    all_segments: list[dict] = []
    lines = []

    for i in range(len(names) - 1):
        street_a = names[i]
        street_b = names[i + 1]

        edges_a = _street_index[street_a]
        edges_b = _street_index[street_b]

        # Find shared nodes (intersections)
        nodes_a = set()
        for e in edges_a:
            nodes_a.add(e["from_node"])
            nodes_a.add(e["to_node"])

        nodes_b = set()
        for e in edges_b:
            nodes_b.add(e["from_node"])
            nodes_b.add(e["to_node"])

        shared = nodes_a & nodes_b
        if not shared:
            lines.append(f"\nNo intersection found between {street_a} and {street_b}.")
            continue

        lines.append(f"\n{'='*60}")
        lines.append(f"Transition: {street_a} -> {street_b}")
        lines.append(f"Intersection node(s): {len(shared)}\n")

        for node in sorted(shared):
            node_data = _G.nodes[node]
            lines.append(f"  Intersection at {node} (lat={node_data['lat']}, lon={node_data['lon']})")

            # Edges arriving at this intersection on street_a
            arriving = [e for e in edges_a if e["to_node"] == node]
            # Edges departing from this intersection on street_b
            departing = [e for e in edges_b if e["from_node"] == node]

            if arriving:
                lines.append(f"    Arriving on {street_a}:")
                for e in arriving:
                    lines.append(
                        f"      <- {e['from_node']} | {e['distance_m']:.0f}m | "
                        f"bearing {e['bearing_start']}->{e['bearing_end']} | "
                        f"turn at intersection: {e['turn_direction']}"
                    )
                    all_segments.append(e)

            if departing:
                lines.append(f"    Departing on {street_b}:")
                for e in departing:
                    lines.append(
                        f"      -> {e['to_node']} | {e['distance_m']:.0f}m | "
                        f"bearing {e['bearing_start']}->{e['bearing_end']} | "
                        f"turn: {e['turn_direction']}"
                    )
                    all_segments.append(e)

            if not arriving and not departing:
                lines.append(f"    (node is shared but no direct arriving/departing edges found)")

            lines.append("")

    if all_segments:
        total_dist = sum(e["distance_m"] for e in all_segments)
        total_time = sum(e["time_s"] for e in all_segments)
        lines.insert(0, f"Path through {' -> '.join(names)}: {total_dist:.0f}m total, {total_time:.0f}s")

    return "\n".join(lines)


@mcp.tool()
def get_stats() -> str:
    """Get summary statistics of the road network graph."""
    _init()
    from .graph import graph_stats

    stats = graph_stats(_G)
    return (
        f"Road Network Statistics:\n"
        f"  Nodes (intersections): {stats['nodes']:,}\n"
        f"  Edges (directed road segments): {stats['edges']:,}\n"
        f"  Unique streets: {len(_street_index):,}\n"
        f"  Connected components: {stats['connected_components']:,}\n"
        f"  Largest component: {stats['largest_component']:,} nodes\n"
        f"  Average degree: {stats['avg_degree']}\n"
        f"  Isolates: {stats['isolates']:,}"
    )


def main(transport: str = "stdio"):
    """Run the MCP server.

    Args:
        transport: "stdio" for CLI usage, "sse" for HTTP/Docker usage.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Pre-load on startup so first tool call is fast
    _init()
    mcp.run(transport=transport)


if __name__ == "__main__":
    import sys
    t = sys.argv[1] if len(sys.argv) > 1 else "stdio"
    main(transport=t)
