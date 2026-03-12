# SGMap — Singapore Road Network Scraper & MCP Server

Extracts Singapore's road network graph by querying [OneMap's](https://www.onemap.gov.sg/) routing API between known building locations, then serves the resulting graph (and other Singapore geospatial data) as an MCP server and interactive web map.

## How it works

### Road network extraction

Singapore has ~115,000 unique postal codes, each mapped to a building with known coordinates. By routing between sampled pairs of buildings and decomposing the turn-by-turn instructions, we reconstruct the road graph: intersections become **nodes**, road segments become **directed edges** with street name, distance, travel time, bearings, and turn direction.

The scraper uses a 6-phase adaptive sampling strategy to maximise coverage with minimal API calls:

| Phase | Strategy | Purpose |
|-------|----------|---------|
| 1 — Adjacent grid | Route between buildings in neighbouring 1 km grid cells | Discover local road networks |
| 2 — Cross-island | Route between 25 anchor points spread across Singapore | Discover expressways and major arterials |
| 3 — Gap fill | Target grid cells with high postal-code-to-edge ratio | Fill underrepresented areas iteratively |
| 4 — Local streets | Short intra-cell routes, skip saturated cells | Discover minor roads and service lanes |
| 5 — Reverse edges | Route B→A for every known A→B edge lacking a reverse | Complete bidirectional coverage |
| 6 — Landed estates | Exhaustive pair routing within sparse cells | Cover low-density residential areas |

Each phase uses plateau detection to stop when diminishing returns are reached. The scraper is fully resumable — progress is persisted to SQLite after every batch.

**Current result:** ~52,000 intersection nodes, ~96,000 directed edges, ~4,000 unique street names.

### Instruction-to-graph mapping

Each OneMap routing response contains:
- An encoded polyline (Google format) representing the full route geometry
- An array of turn-by-turn instructions, each with a coordinate waypoint

The parser:
1. Decodes the polyline into lat/lon points
2. Maps each instruction waypoint to the nearest polyline point (monotonic matching)
3. Segments the polyline between consecutive waypoints to get per-edge geometry
4. Creates nodes from instruction coordinates (used as-is for identity — no rounding)
5. Creates directed edges with street name, distance, time, bearings, and turn direction from each consecutive instruction pair

### API details

- **Authentication:** JWT token via `POST /api/auth/post/getToken` (requires OneMap account)
- **Rate limiting:** Adaptive token-bucket starting at 80 req/min, auto-tunes up to 300
- **Caching:** ETag-based conditional requests (304 Not Modified)
- **Resilience:** Exponential backoff on 429/503, automatic token refresh on 401

## Project structure

```
src/onemap_roads/       # Road network scraper package
  auth.py               # OneMap JWT token management
  client.py             # Async HTTP client with retry + caching
  sampler.py            # 6-phase adaptive pair sampling
  parser.py             # Route response → nodes + edges
  polyline.py           # Google polyline decoder + segmentation
  persistence.py        # SQLite persistence (WAL mode, resumable)
  orchestrator.py       # Main async pipeline
  rate_limiter.py       # Adaptive token-bucket rate limiter
  endpoints.py          # Load building coords, build grid index
  graph.py              # NetworkX MultiDiGraph wrapper
  exporter.py           # Export to GeoJSON + GraphML
  monitor.py            # Live progress reporting
  mcp_server.py         # MCP server (road network tools)
  server.py             # HTTP map viewer
  config.py             # Paths, API config, sampling params
  models.py             # Node, Edge, RouteResult dataclasses
  cli.py                # CLI entry point

sgmap/                  # Standalone Docker server (no package deps)
  server.py             # Combined MCP server (buildings + transit + roads)
  roads.py              # Road network MCP tools (standalone)
  mapserver.py          # HTTP map viewer with building polygons
  preprocess.py         # Preprocess buildings/transit → SQLite
  loader.py             # Shapefile loading utility

tests/                  # Unit tests (polyline decoder, parser)
Dockerfile              # Multi-stage Docker build
docker-entrypoint.sh    # Runs map server + MCP server
```

## MCP tools

The MCP server exposes 25 tools for querying Singapore geospatial data.

### Road network (7 tools)

| Tool | Description |
|------|-------------|
| `search_streets(pattern)` | Search street names by substring |
| `search_edges(street_name, limit)` | Get all directed edges for a street |
| `find_intersection(street_a, street_b)` | Find node(s) where two streets meet |
| `get_node_edges(node_coord)` | All edges at an intersection node |
| `find_route(start_lat, start_lon, end_lat, end_lon, weight)` | Shortest path (Dijkstra) by distance or time |
| `follow_streets(street_names)` | Trace a described path through named streets |
| `get_stats()` | Network statistics (nodes, edges, components) |

### Buildings (5 tools)

| Tool | Description |
|------|-------------|
| `search_buildings(query, limit)` | Full-text search by name, road, block, postal code |
| `get_building_by_postal_code(postal_code)` | Look up buildings by 6-digit postal code |
| `find_buildings_near(lat, lon, radius_meters, limit)` | Spatial search within radius |
| `get_building_details(building_id)` | Full details for a specific building |
| `get_area_statistics(planning_area, ...)` | Aggregate stats (count, height, breakdowns) |

### Transit — bus stops (3 tools)

| Tool | Description |
|------|-------------|
| `get_bus_stop(bus_stop_num)` | Look up a bus stop by 5-digit number |
| `search_bus_stops(query, limit)` | Full-text search by stop number, road, area |
| `find_bus_stops_near(lat, lon, radius_meters, limit)` | Spatial search within radius |

### Transit — MRT/LRT stations (3 tools)

| Tool | Description |
|------|-------------|
| `search_stations(query, station_type, limit)` | Full-text search, optional MRT/LRT filter |
| `find_stations_near(lat, lon, radius_meters, station_type, limit)` | Spatial search within radius |
| `find_transit_near(lat, lon, radius_meters, limit)` | Combined bus stops + stations search |

### EV chargers (4 tools)

| Tool | Description |
|------|-------------|
| `search_chargers(query, limit)` | Full-text search by name, address, postal code |
| `get_charger_by_postal_code(postal_code)` | Look up chargers by postal code |
| `find_chargers_near(lat, lon, radius_meters, limit)` | Spatial search within radius |
| `get_charger_statistics(planning_area, category)` | Aggregate stats (counts, energy demand/capacity) |

## Web map viewer

The HTTP map server (port 8080) serves an interactive Leaflet map with:

- **OneMap base tiles** with road network overlay
- **Building polygons** coloured by land use with hover tooltips
- **Road classification:** expressway (red), major road (blue), local street (teal)
- **Dual carriageway offset** — opposing directions are visually separated by 5 m
- **Click any edge** to see distance, travel time, speed, bearing, turn direction
- **Download Full GeoJSON** button for the complete road network
- Lazy loading at zoom 17+ to keep the UI responsive

## Usage

### Run the scraper

Requires a [OneMap API account](https://www.onemap.gov.sg/apidocs/) (free).

```bash
# Set credentials
export ONEMAP_EMAIL="your@email.com"
export ONEMAP_PASSWORD="your_password"

# Install
pip install -e .

# Scrape (resumable)
onemap-roads scrape --rate 80 --concurrency 10

# Export
onemap-roads export --format all

# View map
onemap-roads map --port 8080

# Show stats
onemap-roads stats
```

### Docker deployment

The Dockerfile builds a combined MCP + map server. It requires the following data files in `data/`:

| File | Source | Description |
|------|--------|-------------|
| `roads.db` | Scraper output | Road network graph (public, generated by this tool) |
| `singapore_buildings_*.geojson` | [data.gov.sg](https://data.gov.sg/) | Building footprints with addresses |
| `LTABusStop.geojson` | [LTA DataMall](https://datamall.lta.gov.sg/) | Bus stop locations |
| `charger_info.csv` | Private | EV charger data |
| `MP2014/*.shp` | Private | Planning area / land use / subzone boundaries |
| `MTZ2000/*.shp` | Private | Transport analysis zone boundaries |

```bash
# Build
docker build -t sgmap-mcp .

# Run (MCP on :8000, map on :8080)
docker run -d --name sgmap-mcp -p 8000:8000 -p 8080:8080 sgmap-mcp
```

### Connect to Claude Code

```bash
claude mcp add sgmap-mcp --transport sse http://<host>:8000/sse
```

## Data notes

The road network (`roads.db`) is generated by scraping OneMap's public routing API and can be freely regenerated by running the scraper. All other datasets in `data/` are **not included** in this repository — some are publicly available (buildings, bus stops) and some are private (EV chargers, zone boundaries). See the table above for sources.

## Dependencies

- **Scraper:** `aiohttp`, `networkx`
- **MCP server:** `mcp[cli]`, `scipy`, `numpy`, `uvicorn`, `networkx`
- **Preprocessing (Docker build only):** `geopandas`, `shapely`, `fiona`, `pyproj`

## License

MIT
