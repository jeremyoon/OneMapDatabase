"""CLI entry point with scrape, export, and stats subcommands."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from .config import INITIAL_RATE, CONCURRENCY, MAX_ROUTES_DEFAULT


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="onemap_roads",
        description="Singapore road network extraction via OneMap routing API",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Enable debug logging",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # ── scrape ─────────────────────────────────────────────────────
    sp_scrape = sub.add_parser("scrape", help="Run the road network scraper")
    sp_scrape.add_argument("--rate", type=float, default=INITIAL_RATE,
                           help=f"Initial requests/min (default: {INITIAL_RATE})")
    sp_scrape.add_argument("--concurrency", type=int, default=CONCURRENCY,
                           help=f"Max concurrent requests (default: {CONCURRENCY})")
    sp_scrape.add_argument("--max-routes", type=int, default=MAX_ROUTES_DEFAULT,
                           help=f"Max routes to query (default: {MAX_ROUTES_DEFAULT})")
    sp_scrape.add_argument("--resume", action="store_true", default=True,
                           help="Resume from existing database (default: True)")
    sp_scrape.add_argument("--no-resume", action="store_false", dest="resume",
                           help="Start fresh (ignores existing progress)")

    # ── export ─────────────────────────────────────────────────────
    sp_export = sub.add_parser("export", help="Export road network from database")
    sp_export.add_argument("--format", choices=["geojson", "graphml", "all"],
                           default="all", help="Export format (default: all)")

    # ── stats ──────────────────────────────────────────────────────
    sub.add_parser("stats", help="Show database statistics")

    # ── map ────────────────────────────────────────────────────────
    sp_map = sub.add_parser("map", help="Launch map viewer web server")
    sp_map.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    sp_map.add_argument("--port", type=int, default=8080, help="Port (default: 8080)")

    # ── diagnose ──────────────────────────────────────────────────
    sub.add_parser("diagnose", help="Analyze coverage gaps (missing reverse edges, sparse cells)")

    # ── mcp ────────────────────────────────────────────────────────
    sp_mcp = sub.add_parser("mcp", help="Run MCP server")
    sp_mcp.add_argument("--transport", choices=["stdio", "sse"], default="stdio",
                        help="Transport mode (default: stdio)")

    args = parser.parse_args()

    # Logging
    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.command == "scrape":
        _cmd_scrape(args)
    elif args.command == "export":
        _cmd_export(args)
    elif args.command == "stats":
        _cmd_stats()
    elif args.command == "diagnose":
        _cmd_diagnose()
    elif args.command == "map":
        _cmd_map(args)
    elif args.command == "mcp":
        _cmd_mcp(args)


def _cmd_scrape(args: argparse.Namespace) -> None:
    from .orchestrator import run_pipeline

    asyncio.run(run_pipeline(
        rate_per_min=args.rate,
        concurrency=args.concurrency,
        max_routes=args.max_routes,
        resume=args.resume,
    ))


def _cmd_export(args: argparse.Namespace) -> None:
    from .persistence import Database
    from .exporter import export_geojson, export_nodes_geojson, export_graphml, export_all

    db = Database()

    try:
        if args.format == "geojson":
            p = export_geojson(db)
            print(f"Edges GeoJSON: {p}")
            p = export_nodes_geojson(db)
            print(f"Nodes GeoJSON: {p}")
        elif args.format == "graphml":
            p = export_graphml(db)
            print(f"GraphML: {p}")
        else:
            paths = export_all(db)
            for name, p in paths.items():
                print(f"{name}: {p}")
    finally:
        db.close()


def _cmd_stats() -> None:
    from .persistence import Database
    from .graph import build_graph, graph_stats

    db = Database()

    print(f"Database: {db.db_path}")
    print(f"Nodes:    {db.count_nodes():,}")
    print(f"Edges:    {db.count_edges():,}")
    print(f"Routes:   {db.count_pairs('done'):,} done, "
          f"{db.count_pairs('no_route'):,} no-route, "
          f"{db.count_pairs('error'):,} errors")

    n = db.count_nodes()
    if n > 0:
        print("\nBuilding graph for analysis...")
        G = build_graph(db)
        stats = graph_stats(G)
        print(f"Connected components: {stats['connected_components']:,}")
        print(f"Largest component:    {stats['largest_component']:,} nodes")
        print(f"Average degree:       {stats['avg_degree']}")
        print(f"Isolates:             {stats['isolates']:,}")

    db.close()


def _cmd_diagnose() -> None:
    from .persistence import Database
    from .endpoints import load_postal_endpoints, build_grid_index
    from .config import GRID_CELL_KM

    db = Database()

    total_edges = db.count_edges()
    total_nodes = db.count_nodes()
    print(f"Database: {db.db_path}")
    print(f"Nodes: {total_nodes:,}  |  Edges: {total_edges:,}")

    # Missing reverse edges
    missing = db.get_missing_reverse_edges()
    print(f"\n── Missing Reverse Edges ──")
    print(f"Edges missing ANY reverse (B→A): {len(missing):,} / {total_edges:,} ({100*len(missing)/total_edges:.1f}%)")

    # Group by street
    by_street: dict[str, int] = {}
    for _, _, street in missing:
        by_street[street] = by_street.get(street, 0) + 1

    top_streets = sorted(by_street.items(), key=lambda x: -x[1])[:20]
    print(f"Top streets missing reverse:")
    for street, count in top_streets:
        print(f"  {street}: {count} edges")

    # Sparse cells
    print(f"\n── Sparse Cells (Landed Estates) ──")
    endpoints = load_postal_endpoints()
    grid = build_grid_index(endpoints)
    epc = db.get_edges_per_grid_cell(GRID_CELL_KM)

    sparse = []
    for cell, pcs in grid.items():
        if len(pcs) < 5:
            continue
        n_edges = epc.get(cell, 0)
        if n_edges < 30:
            sparse.append((len(pcs), n_edges, cell))
    sparse.sort(reverse=True)

    print(f"Cells with >=5 postal codes and <30 edges: {len(sparse)}")
    for n_pc, n_e, cell in sparse[:15]:
        lat = cell[0] * GRID_CELL_KM / 111.0
        lon = cell[1] * GRID_CELL_KM / 111.0
        print(f"  Cell {cell}: {n_pc} postal, {n_e} edges (≈{lat:.3f},{lon:.3f})")

    db.close()


def _cmd_map(args: argparse.Namespace) -> None:
    from .server import run_server
    run_server(host=args.host, port=args.port)


def _cmd_mcp(args: argparse.Namespace) -> None:
    from .mcp_server import main as mcp_main
    mcp_main(transport=args.transport)


if __name__ == "__main__":
    main()
