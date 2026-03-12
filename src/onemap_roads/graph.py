"""NetworkX MultiDiGraph wrapper for the road network."""

from __future__ import annotations

import networkx as nx

from .persistence import Database


def build_graph(db: Database) -> nx.MultiDiGraph:
    """Build a NetworkX MultiDiGraph from the SQLite database."""
    G = nx.MultiDiGraph()

    for node in db.iter_all_nodes():
        G.add_node(
            node["coord_str"],
            lat=node["lat"],
            lon=node["lon"],
        )

    for edge in db.iter_all_edges():
        G.add_edge(
            edge["from_node"],
            edge["to_node"],
            key=edge["street_name"],
            street_name=edge["street_name"],
            distance_m=edge["distance_m"],
            time_s=edge["time_s"],
            bearing_start=edge["bearing_start"],
            bearing_end=edge["bearing_end"],
            turn_direction=edge["turn_direction"],
            geometry=edge["geometry"],
        )

    return G


def graph_stats(G: nx.MultiDiGraph) -> dict:
    """Compute basic graph statistics."""
    undirected = G.to_undirected()
    components = list(nx.connected_components(undirected))

    degrees = [d for _, d in G.degree()]
    avg_degree = sum(degrees) / len(degrees) if degrees else 0

    return {
        "nodes": G.number_of_nodes(),
        "edges": G.number_of_edges(),
        "connected_components": len(components),
        "largest_component": max(len(c) for c in components) if components else 0,
        "avg_degree": round(avg_degree, 2),
        "isolates": nx.number_of_isolates(G),
    }
