"""Road network tools — loads roads.db into a NetworkX graph and provides query tools.

Standalone module with no dependency on the onemap_roads package.
Registers tools onto a FastMCP instance passed in via register_tools().
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3

import networkx as nx

log = logging.getLogger(__name__)

ROADS_DB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "roads.db",
)

# ── Module-level state ───────────────────────────────────────────────
_roads_conn: sqlite3.Connection | None = None
_G: nx.MultiDiGraph | None = None
_street_index: dict[str, list[dict]] | None = None
_node_edges: dict[str, list[dict]] | None = None


def _init_roads():
    """Load roads.db into a NetworkX graph and build indexes."""
    global _roads_conn, _G, _street_index, _node_edges
    if _G is not None:
        return

    log.info("Loading road network from %s ...", ROADS_DB_PATH)
    _roads_conn = sqlite3.connect(f"file:{ROADS_DB_PATH}?mode=ro", uri=True)

    # Build graph
    _G = nx.MultiDiGraph()

    for row in _roads_conn.execute("SELECT coord_str, lat, lon FROM nodes"):
        _G.add_node(row[0], lat=row[1], lon=row[2])

    cursor = _roads_conn.execute("""
        SELECT e.from_node, e.to_node, e.street_name,
               e.distance_m, e.time_s, e.bearing_start, e.bearing_end,
               e.turn_direction, e.geometry,
               n1.lat AS from_lat, n1.lon AS from_lon,
               n2.lat AS to_lat, n2.lon AS to_lon
        FROM edges e
        JOIN nodes n1 ON e.from_node = n1.coord_str
        JOIN nodes n2 ON e.to_node = n2.coord_str
    """)

    _street_index = {}
    _node_edges = {}

    for row in cursor:
        from_node, to_node, street_name = row[0], row[1], row[2]
        d = {
            "from_node": from_node, "to_node": to_node,
            "street_name": street_name,
            "distance_m": row[3], "time_s": row[4],
            "bearing_start": row[5], "bearing_end": row[6],
            "turn_direction": row[7],
            "from_lat": row[9], "from_lon": row[10],
            "to_lat": row[11], "to_lon": row[12],
        }

        _G.add_edge(
            from_node, to_node, key=street_name,
            street_name=street_name,
            distance_m=row[3], time_s=row[4],
            bearing_start=row[5], bearing_end=row[6],
            turn_direction=row[7],
            geometry=json.loads(row[8]) if row[8] else None,
        )

        name_upper = (street_name or "").upper()
        _street_index.setdefault(name_upper, []).append(d)
        _node_edges.setdefault(from_node, []).append(d)

    log.info(
        "Loaded %d nodes, %d edges, %d unique streets",
        _G.number_of_nodes(), _G.number_of_edges(), len(_street_index),
    )


def _haversine_m(lat1, lon1, lat2, lon2):
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return 6371000 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _nearest_node(lat, lon):
    _init_roads()
    best_node, best_dist = None, float("inf")
    for node_id, data in _G.nodes(data=True):
        d = _haversine_m(lat, lon, data["lat"], data["lon"])
        if d < best_dist:
            best_dist = d
            best_node = node_id
    return best_node


def _format_edge_list(edges, limit=50):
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


# ── Tool registration ────────────────────────────────────────────────

def register_tools(mcp):
    """Register all road-network tools onto the given FastMCP instance."""

    @mcp.tool()
    def search_streets(pattern: str) -> str:
        """Search for street names matching a pattern (case-insensitive substring match).

        Use this first to discover exact street names before querying edges.

        Args:
            pattern: Substring to search for in street names (e.g. "bukit timah", "kheam hock")
        """
        _init_roads()
        pattern_upper = pattern.upper()
        matches = sorted(name for name in _street_index if pattern_upper in name)
        if not matches:
            return f"No streets matching '{pattern}'."
        lines = [f"Found {len(matches)} street(s) matching '{pattern}':\n"]
        for name in matches[:50]:
            lines.append(f"  {name} ({len(_street_index[name])} edges)")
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
        _init_roads()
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
        _init_roads()
        edges_a = _street_index.get(street_a.upper(), [])
        edges_b = _street_index.get(street_b.upper(), [])
        if not edges_a:
            return f"Street '{street_a}' not found."
        if not edges_b:
            return f"Street '{street_b}' not found."

        nodes_a = {e["from_node"] for e in edges_a} | {e["to_node"] for e in edges_a}
        nodes_b = {e["from_node"] for e in edges_b} | {e["to_node"] for e in edges_b}
        shared = nodes_a & nodes_b
        if not shared:
            return f"No intersection found between '{street_a}' and '{street_b}'."

        lines = [f"Found {len(shared)} intersection node(s) between {street_a.upper()} and {street_b.upper()}:\n"]
        for node in sorted(shared):
            nd = _G.nodes[node]
            lines.append(f"Node {node} (lat={nd['lat']}, lon={nd['lon']})")
            lines.append("  Edges FROM this node:")
            for e in _node_edges.get(node, []):
                lines.append(f"    -> {e['to_node']} via {e['street_name']} ({e['distance_m']:.0f}m, bearing {e['bearing_start']}, turn: {e['turn_direction']})")
            incoming = [e for el in [edges_a, edges_b] for e in el if e["to_node"] == node]
            if incoming:
                lines.append("  Edges TO this node:")
                for e in incoming:
                    lines.append(f"    <- {e['from_node']} via {e['street_name']} ({e['distance_m']:.0f}m, bearing {e['bearing_end']}, turn: {e['turn_direction']})")
            lines.append("")
        return "\n".join(lines)

    @mcp.tool()
    def get_node_edges(node_coord: str) -> str:
        """Get all edges connected to a specific intersection node.

        Shows both outgoing and incoming edges with full details.

        Args:
            node_coord: Node coordinate string, e.g. "1.32505,103.841685"
        """
        _init_roads()
        if node_coord not in _G:
            return f"Node '{node_coord}' not found in the graph."
        nd = _G.nodes[node_coord]
        lines = [f"Node {node_coord} (lat={nd['lat']}, lon={nd['lon']})\n"]

        out_edges = _node_edges.get(node_coord, [])
        lines.append(f"Outgoing edges ({len(out_edges)}):")
        for e in out_edges:
            lines.append(f"  -> {e['to_node']} via {e['street_name']} ({e['distance_m']:.0f}m, {e['time_s']:.0f}s, bearing {e['bearing_start']}->{e['bearing_end']}, turn: {e['turn_direction']})")

        in_edges = []
        for pred in _G.predecessors(node_coord):
            for key, data in _G[pred][node_coord].items():
                in_edges.append({"from_node": pred, "street_name": data.get("street_name", key), "distance_m": data.get("distance_m", 0), "bearing_end": data.get("bearing_end", ""), "turn_direction": data.get("turn_direction", "")})
        lines.append(f"\nIncoming edges ({len(in_edges)}):")
        for e in in_edges:
            lines.append(f"  <- {e['from_node']} via {e['street_name']} ({e['distance_m']:.0f}m, bearing_end {e['bearing_end']}, turn: {e['turn_direction']})")
        return "\n".join(lines)

    @mcp.tool()
    def find_route(start_lat: float, start_lon: float, end_lat: float, end_lon: float, weight: str = "distance_m") -> str:
        """Find the shortest route between two coordinates through the road network.

        Uses Dijkstra's algorithm on the scraped graph.

        Args:
            start_lat: Starting latitude
            start_lon: Starting longitude
            end_lat: Ending latitude
            end_lon: Ending longitude
            weight: Edge weight for shortest path — "distance_m" (default) or "time_s"
        """
        _init_roads()
        start_node = _nearest_node(start_lat, start_lon)
        end_node = _nearest_node(end_lat, end_lon)
        if not start_node or not end_node:
            return "Could not find graph nodes near the given coordinates."

        sd, ed = _G.nodes[start_node], _G.nodes[end_node]
        try:
            path = nx.shortest_path(_G, start_node, end_node, weight=weight)
        except nx.NetworkXNoPath:
            return f"No route found between {start_node} and {end_node}. The nodes may be in disconnected components."

        total_dist, total_time, steps = 0, 0, []
        for i in range(len(path) - 1):
            u, v = path[i], path[i + 1]
            edge_data = min(_G[u][v].values(), key=lambda d: d.get(weight, float("inf")))
            dist, ts = edge_data.get("distance_m", 0), edge_data.get("time_s", 0)
            total_dist += dist
            total_time += ts
            steps.append(f"{i+1}. {edge_data.get('street_name', '?')}: {u} -> {v} | {dist:.0f}m, {ts:.0f}s | bearing {edge_data.get('bearing_start', '?')}->{edge_data.get('bearing_end', '?')} | turn: {edge_data.get('turn_direction', '?')}")

        lines = [
            f"Route from ({start_lat}, {start_lon}) to ({end_lat}, {end_lon})",
            f"Snapped to: {start_node} -> {end_node}",
            f"  Start snap: {_haversine_m(start_lat, start_lon, sd['lat'], sd['lon']):.0f}m",
            f"  End snap: {_haversine_m(end_lat, end_lon, ed['lat'], ed['lon']):.0f}m",
            f"Total: {total_dist:.0f}m ({total_dist/1000:.2f}km), {total_time:.0f}s ({total_time/60:.1f}min)",
            f"Steps ({len(steps)}):\n",
        ] + steps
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
        _init_roads()
        if len(street_names) < 1:
            return "Provide at least one street name."

        names = [n.upper() for n in street_names]
        for name in names:
            if name not in _street_index:
                return f"Street '{name}' not found. Use search_streets to find the correct name."

        if len(names) == 1:
            return _format_edge_list(_street_index[names[0]])

        all_segments, lines = [], []
        for i in range(len(names) - 1):
            sa, sb = names[i], names[i + 1]
            ea, eb = _street_index[sa], _street_index[sb]
            na = {e["from_node"] for e in ea} | {e["to_node"] for e in ea}
            nb = {e["from_node"] for e in eb} | {e["to_node"] for e in eb}
            shared = na & nb
            if not shared:
                lines.append(f"\nNo intersection found between {sa} and {sb}.")
                continue
            lines.append(f"\n{'='*60}")
            lines.append(f"Transition: {sa} -> {sb}")
            lines.append(f"Intersection node(s): {len(shared)}\n")
            for node in sorted(shared):
                nd = _G.nodes[node]
                lines.append(f"  Intersection at {node} (lat={nd['lat']}, lon={nd['lon']})")
                arriving = [e for e in ea if e["to_node"] == node]
                departing = [e for e in eb if e["from_node"] == node]
                if arriving:
                    lines.append(f"    Arriving on {sa}:")
                    for e in arriving:
                        lines.append(f"      <- {e['from_node']} | {e['distance_m']:.0f}m | bearing {e['bearing_start']}->{e['bearing_end']} | turn: {e['turn_direction']}")
                        all_segments.append(e)
                if departing:
                    lines.append(f"    Departing on {sb}:")
                    for e in departing:
                        lines.append(f"      -> {e['to_node']} | {e['distance_m']:.0f}m | bearing {e['bearing_start']}->{e['bearing_end']} | turn: {e['turn_direction']}")
                        all_segments.append(e)
                if not arriving and not departing:
                    lines.append(f"    (node is shared but no direct arriving/departing edges found)")
                lines.append("")

        if all_segments:
            td = sum(e["distance_m"] for e in all_segments)
            tt = sum(e["time_s"] for e in all_segments)
            lines.insert(0, f"Path through {' -> '.join(names)}: {td:.0f}m total, {tt:.0f}s")
        return "\n".join(lines)

    @mcp.tool()
    def get_stats() -> str:
        """Get summary statistics of the road network graph."""
        _init_roads()
        undirected = _G.to_undirected()
        components = list(nx.connected_components(undirected))
        degrees = [d for _, d in _G.degree()]
        avg_degree = round(sum(degrees) / len(degrees), 2) if degrees else 0
        return (
            f"Road Network Statistics:\n"
            f"  Nodes (intersections): {_G.number_of_nodes():,}\n"
            f"  Edges (directed road segments): {_G.number_of_edges():,}\n"
            f"  Unique streets: {len(_street_index):,}\n"
            f"  Connected components: {len(components):,}\n"
            f"  Largest component: {max(len(c) for c in components) if components else 0:,} nodes\n"
            f"  Average degree: {avg_degree}\n"
            f"  Isolates: {nx.number_of_isolates(_G):,}"
        )
