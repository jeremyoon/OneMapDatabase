"""HTTP server hosting OneMap base map with scraped road network overlay."""

from __future__ import annotations

import json
import logging
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs

from .config import DB_PATH
from .persistence import Database

log = logging.getLogger(__name__)

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>OneMap Roads — Singapore Road Network</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
      integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
        integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body { height: 100%; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  #map { height: 100%; width: 100%; }

  #stats-panel {
    position: absolute; top: 10px; right: 10px; z-index: 1000;
    background: rgba(255,255,255,0.95); border-radius: 8px;
    padding: 12px 16px; box-shadow: 0 2px 8px rgba(0,0,0,0.2);
    font-size: 13px; min-width: 220px;
  }
  #stats-panel h3 { margin: 0 0 8px; font-size: 14px; }
  .stat { display: flex; justify-content: space-between; margin: 3px 0; }
  .stat .val { font-weight: 600; }
  #download-btn {
    display: block; width: 100%; margin-top: 10px; padding: 7px 0;
    background: #457b9d; color: #fff; border: none; border-radius: 5px;
    font-size: 13px; cursor: pointer; text-align: center;
  }
  #download-btn:hover { background: #1d3557; }
  #download-btn:disabled { background: #aaa; cursor: wait; }

  #detail-panel {
    position: absolute; bottom: 0; left: 0; right: 0; z-index: 1000;
    background: #fff; box-shadow: 0 -2px 12px rgba(0,0,0,0.25);
    padding: 16px 24px; display: none;
    max-height: 45vh; overflow-y: auto;
    border-top: 3px solid #e63946;
  }
  #detail-panel.open { display: block; }
  #detail-panel h3 { margin: 0 0 10px; font-size: 16px; }
  #detail-close {
    position: absolute; top: 10px; right: 16px;
    background: none; border: none; font-size: 22px; cursor: pointer;
    color: #666; line-height: 1;
  }
  #detail-close:hover { color: #000; }
  .detail-grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
    gap: 8px 24px;
  }
  .detail-row { display: flex; justify-content: space-between; padding: 4px 0;
                border-bottom: 1px solid #f0f0f0; }
  .detail-label { color: #666; font-size: 12px; text-transform: uppercase; letter-spacing: 0.5px; }
  .detail-value { font-weight: 600; font-size: 13px; text-align: right; }
  .detail-coords { font-family: monospace; font-size: 11px; color: #555;
                    margin-top: 8px; padding: 6px 10px; background: #f7f7f7;
                    border-radius: 4px; word-break: break-all; }
  .detail-direction-arrow { display: inline-block; font-size: 18px; vertical-align: middle;
                            margin: 0 6px; color: #e63946; }

  #legend {
    position: absolute; bottom: 30px; left: 10px; z-index: 999;
    background: rgba(255,255,255,0.95); border-radius: 8px;
    padding: 10px 14px; box-shadow: 0 2px 8px rgba(0,0,0,0.2);
    font-size: 12px; transition: bottom 0.2s;
  }
  #legend h4 { margin: 0 0 6px; font-size: 13px; }
  .legend-item { display: flex; align-items: center; margin: 3px 0; }
  .legend-swatch { width: 24px; height: 4px; margin-right: 8px; border-radius: 2px; }

  #zoom-hint {
    position: absolute; top: 50%; left: 50%; transform: translate(-50%,-50%);
    z-index: 800; background: rgba(0,0,0,0.7); color: #fff;
    padding: 12px 24px; border-radius: 8px; font-size: 15px;
    pointer-events: none; transition: opacity 0.3s;
  }
  #zoom-hint.hidden { opacity: 0; }

  .loading-spinner {
    position: absolute; top: 10px; left: 50%; transform: translateX(-50%);
    z-index: 1001; background: rgba(255,255,255,0.95); border-radius: 6px;
    padding: 6px 16px; box-shadow: 0 2px 8px rgba(0,0,0,0.15);
    font-size: 13px; display: none;
  }
  .loading-spinner.active { display: block; }
</style>
</head>
<body>
<div id="map"></div>

<div id="stats-panel">
  <h3>Road Network</h3>
  <div class="stat"><span>Total edges (DB)</span><span class="val" id="s-edges-total">-</span></div>
  <div class="stat"><span>Total nodes (DB)</span><span class="val" id="s-nodes-total">-</span></div>
  <div class="stat"><span>Routes (done)</span><span class="val" id="s-routes-done">-</span></div>
  <div class="stat"><span>Routes (no route)</span><span class="val" id="s-routes-noroute">-</span></div>
  <div class="stat"><span>Routes (error)</span><span class="val" id="s-routes-error">-</span></div>
  <hr style="margin:6px 0;border:none;border-top:1px solid #e0e0e0">
  <div class="stat"><span>Visible edges</span><span class="val" id="s-edges-vis">-</span></div>
  <div class="stat"><span>Visible streets</span><span class="val" id="s-streets-vis">-</span></div>
  <div class="stat"><span>Visible km</span><span class="val" id="s-km-vis">-</span></div>
  <button id="download-btn" onclick="downloadGeoJSON()">Download Full GeoJSON</button>
</div>

<div id="detail-panel">
  <button id="detail-close">&times;</button>
  <div id="detail-content"></div>
</div>

<div id="legend">
  <h4>Road type</h4>
  <div class="legend-item"><div class="legend-swatch" style="background:#e63946;height:5px"></div> Expressway</div>
  <div class="legend-item"><div class="legend-swatch" style="background:#457b9d"></div> Major road</div>
  <div class="legend-item"><div class="legend-swatch" style="background:#2a9d8f"></div> Local street</div>
</div>

<div id="zoom-hint">Zoom in to level 17+ to see roads</div>
<div id="loading-bar" class="loading-spinner">Loading edges&hellip;</div>

<script>
const MIN_ZOOM = 17;

// ── Map init ────────────────────────────────────────────────────────
const map = L.map('map', {
  center: [1.3521, 103.8198],
  zoom: 12,
  maxZoom: 19,
  minZoom: 11
});

L.tileLayer('https://www.onemap.gov.sg/maps/tiles/Default/{z}/{x}/{y}.png', {
  maxZoom: 19,
  detectRetina: true,
  attribution:
    '<img src="https://www.onemap.gov.sg/web-assets/images/logo/om_logo.png" ' +
    'style="height:20px;width:20px;vertical-align:middle"> ' +
    'Map data &copy; contributors, <a href="https://www.onemap.gov.sg" target="_blank">OneMap</a>'
}).addTo(map);

// ── State ────────────────────────────────────────────────────────────
let edgesLayer = null;
let highlightLayer = null;
let arrowLayer = null;
let startMarker = null;
let endMarker = null;
let fetchController = null;

const detailPanel = document.getElementById('detail-panel');
const detailContent = document.getElementById('detail-content');
const legend = document.getElementById('legend');
const zoomHint = document.getElementById('zoom-hint');
const loadingBar = document.getElementById('loading-bar');

function clearSelection() {
  if (highlightLayer) { map.removeLayer(highlightLayer); highlightLayer = null; }
  if (arrowLayer) { map.removeLayer(arrowLayer); arrowLayer = null; }
  if (startMarker) { map.removeLayer(startMarker); startMarker = null; }
  if (endMarker) { map.removeLayer(endMarker); endMarker = null; }
  detailPanel.classList.remove('open');
  legend.style.bottom = '30px';
}

document.getElementById('detail-close').addEventListener('click', clearSelection);
map.on('click', function(e) {
  if (e.originalEvent._edgeClicked) return;
  clearSelection();
});

// ── Helpers ──────────────────────────────────────────────────────────
function formatTime(s) {
  if (s == null) return '-';
  if (s < 60) return s.toFixed(0) + 's';
  return Math.floor(s / 60) + 'm ' + Math.round(s % 60) + 's';
}

function bearingToArrow(b) {
  if (!b) return '';
  const arrows = {
    'North': '\u2191', 'South': '\u2193', 'East': '\u2192', 'West': '\u2190',
    'North East': '\u2197', 'North West': '\u2196',
    'South East': '\u2198', 'South West': '\u2199',
  };
  return arrows[b] || b;
}

function computeSpeed(dist, time) {
  if (!dist || !time || time === 0) return '-';
  return ((dist / 1000) / (time / 3600)).toFixed(1) + ' km/h';
}

function addDirectionArrow(coords) {
  if (coords.length < 2) return;
  const mid = Math.floor(coords.length / 2);
  const p1 = coords[mid - 1] || coords[0];
  const p2 = coords[mid];
  const angle = Math.atan2(p2[0] - p1[0], p2[1] - p1[1]) * 180 / Math.PI;
  const icon = L.divIcon({
    html: '<div style="font-size:20px;color:#e63946;transform:rotate(' + (-angle) + 'deg);' +
          'text-shadow:0 0 3px #fff,0 0 3px #fff;">\u25B2</div>',
    className: '', iconSize: [20, 20], iconAnchor: [10, 10],
  });
  arrowLayer = L.marker([p2[1], p2[0]], { icon: icon, interactive: false }).addTo(map);
}

// ── Road classification ──────────────────────────────────────────────
const EXPRESSWAYS = new Set([
  'AYER RAJAH EXPRESSWAY', 'AYE',
  'BUKIT TIMAH EXPRESSWAY', 'BKE',
  'CENTRAL EXPRESSWAY', 'CTE',
  'EAST COAST PARKWAY', 'ECP',
  'KALLANG-PAYA LEBAR EXPRESSWAY', 'KPE',
  'KRANJI EXPRESSWAY', 'KJE',
  'MARINA COASTAL EXPRESSWAY', 'MCE',
  'PAN ISLAND EXPRESSWAY', 'PIE',
  'SELETAR EXPRESSWAY', 'SLE',
  'TAMPINES EXPRESSWAY', 'TPE',
  'NORTH-SOUTH CORRIDOR', 'NSC',
]);

function classifyRoad(name) {
  if (!name) return 'local';
  const upper = name.toUpperCase();
  if (EXPRESSWAYS.has(upper) || upper.includes('EXPRESSWAY')) return 'expressway';
  if (upper.includes('AVENUE') || upper.includes('HIGHWAY') ||
      upper.includes('BOULEVARD') || upper.includes('FLYOVER') ||
      upper.includes('ROAD') || upper.includes('DRIVE'))
    return 'major';
  return 'local';
}

const ROAD_STYLES = {
  expressway: { color: '#e63946', weight: 4, opacity: 0.9 },
  major:      { color: '#457b9d', weight: 2.5, opacity: 0.8 },
  local:      { color: '#2a9d8f', weight: 2, opacity: 0.7 },
};

// ── Edge click handler ───────────────────────────────────────────────
function onEdgeClick(e, feature) {
  e.originalEvent._edgeClicked = true;
  clearSelection();

  const p = feature.properties;
  const coords = feature.geometry.coordinates;

  highlightLayer = L.geoJSON(feature, {
    style: { color: '#ffee00', weight: 7, opacity: 1 },
  }).addTo(map);

  addDirectionArrow(coords);

  const startCoord = coords[0];
  const endCoord = coords[coords.length - 1];

  startMarker = L.circleMarker([startCoord[1], startCoord[0]], {
    radius: 6, color: '#2d6a4f', fillColor: '#40916c', fillOpacity: 1, weight: 2,
  }).addTo(map).bindTooltip('Start', { permanent: false, direction: 'top' });

  endMarker = L.circleMarker([endCoord[1], endCoord[0]], {
    radius: 6, color: '#9d0208', fillColor: '#dc2f02', fillOpacity: 1, weight: 2,
  }).addTo(map).bindTooltip('End', { permanent: false, direction: 'top' });

  const cls = classifyRoad(p.street_name);
  const clsLabel = cls.charAt(0).toUpperCase() + cls.slice(1);

  detailContent.innerHTML =
    '<h3>' + (p.street_name || 'Unknown Road') + '</h3>' +
    '<div class="detail-grid">' +
      '<div class="detail-row"><span class="detail-label">Distance</span>' +
        '<span class="detail-value">' + (p.distance_m || 0).toFixed(1) + ' m</span></div>' +
      '<div class="detail-row"><span class="detail-label">Travel time</span>' +
        '<span class="detail-value">' + formatTime(p.time_s) + '</span></div>' +
      '<div class="detail-row"><span class="detail-label">Speed</span>' +
        '<span class="detail-value">' + computeSpeed(p.distance_m, p.time_s) + '</span></div>' +
      '<div class="detail-row"><span class="detail-label">Road class</span>' +
        '<span class="detail-value">' + clsLabel + '</span></div>' +
      '<div class="detail-row"><span class="detail-label">Turn at end</span>' +
        '<span class="detail-value">' + (p.turn_direction || '-') + '</span></div>' +
      '<div class="detail-row"><span class="detail-label">Bearing</span>' +
        '<span class="detail-value">' +
          bearingToArrow(p.bearing_start) + ' ' + (p.bearing_start || '') +
          '<span class="detail-direction-arrow">&rarr;</span>' +
          bearingToArrow(p.bearing_end) + ' ' + (p.bearing_end || '') +
        '</span></div>' +
      '<div class="detail-row"><span class="detail-label">Geometry points</span>' +
        '<span class="detail-value">' + coords.length + '</span></div>' +
    '</div>' +
    '<div class="detail-coords">' +
      '<strong>From:</strong> ' + p.from_node +
      '<span class="detail-direction-arrow">&rarr;</span>' +
      '<strong>To:</strong> ' + p.to_node +
    '</div>';

  detailPanel.classList.add('open');
  legend.style.bottom = (detailPanel.offsetHeight + 10) + 'px';
}

// ── Perpendicular offset for dual carriageways ──────────────────────
// Offsets a line of [lon,lat] coords to the RIGHT of the travel direction
// by `meters` distance. Two opposite-direction edges will naturally separate
// because each is shifted right of its own travel direction.
const METERS_PER_DEG_LAT = 111320;
function offsetCoords(coords, meters) {
  if (coords.length < 2 || meters === 0) return coords;
  const out = [];
  for (let i = 0; i < coords.length; i++) {
    // Compute segment direction (forward or backward for endpoints)
    let dx, dy;
    if (i < coords.length - 1) {
      dx = coords[i+1][0] - coords[i][0];
      dy = coords[i+1][1] - coords[i][1];
    } else {
      dx = coords[i][0] - coords[i-1][0];
      dy = coords[i][1] - coords[i-1][1];
    }
    // Average with previous segment at interior points for smoother offset
    if (i > 0 && i < coords.length - 1) {
      const dx2 = coords[i][0] - coords[i-1][0];
      const dy2 = coords[i][1] - coords[i-1][1];
      dx = (dx + dx2) / 2;
      dy = (dy + dy2) / 2;
    }
    const len = Math.sqrt(dx*dx + dy*dy);
    if (len === 0) { out.push(coords[i]); continue; }
    // Perpendicular to the right: rotate (dx,dy) by -90deg -> (dy, -dx)
    const lat = coords[i][1];
    const metersPerDegLon = METERS_PER_DEG_LAT * Math.cos(lat * Math.PI / 180);
    const offLon = (dy / len) * meters / metersPerDegLon;
    const offLat = -(dx / len) * meters / METERS_PER_DEG_LAT;
    out.push([coords[i][0] + offLon, coords[i][1] + offLat]);
  }
  return out;
}

const OFFSET_METERS = 5; // shift each direction 5m to the right

// ── Lazy-loading edges by viewport ───────────────────────────────────
function clearEdges() {
  if (edgesLayer) { map.removeLayer(edgesLayer); edgesLayer = null; }
  document.getElementById('s-edges-vis').textContent = '-';
  document.getElementById('s-streets-vis').textContent = '-';
  document.getElementById('s-km-vis').textContent = '-';
}

function loadEdges() {
  const zoom = map.getZoom();

  if (zoom < MIN_ZOOM) {
    clearEdges();
    clearSelection();
    zoomHint.classList.remove('hidden');
    return;
  }
  zoomHint.classList.add('hidden');

  // Cancel any in-flight request
  if (fetchController) fetchController.abort();
  fetchController = new AbortController();

  const b = map.getBounds();
  const bbox = b.getSouth() + ',' + b.getWest() + ',' + b.getNorth() + ',' + b.getEast();

  loadingBar.classList.add('active');

  fetch('/api/edges?bbox=' + encodeURIComponent(bbox), { signal: fetchController.signal })
    .then(r => r.json())
    .then(data => {
      loadingBar.classList.remove('active');
      clearEdges();

      const streets = new Set();
      let totalKm = 0;
      const layers = { expressway: [], major: [], local: [] };

      data.features.forEach(f => {
        const p = f.properties;
        streets.add(p.street_name);
        totalKm += (p.distance_m || 0) / 1000;
        const cls = classifyRoad(p.street_name);
        // Offset coordinates to the right of travel direction
        // so opposite-direction edges on the same road separate visually
        const shifted = {
          type: f.type,
          properties: f.properties,
          geometry: {
            type: f.geometry.type,
            coordinates: offsetCoords(f.geometry.coordinates, OFFSET_METERS),
          },
          _origCoords: f.geometry.coordinates,
        };
        layers[cls].push(shifted);
      });

      edgesLayer = L.layerGroup();

      for (const cls of ['local', 'major', 'expressway']) {
        if (layers[cls].length === 0) continue;
        L.geoJSON({ type: 'FeatureCollection', features: layers[cls] }, {
          style: () => ROAD_STYLES[cls],
          onEachFeature: (feature, layer) => {
            layer.on('click', function(e) {
              // Use original unshifted coords for detail/highlight
              const orig = Object.assign({}, feature, {
                geometry: { type: 'LineString', coordinates: feature._origCoords || feature.geometry.coordinates }
              });
              onEdgeClick(e, orig);
            });
            layer.on('mouseover', function() {
              this.setStyle({ weight: this.options.weight + 2, opacity: 1 });
            });
            layer.on('mouseout', function() {
              this.setStyle(ROAD_STYLES[classifyRoad(feature.properties.street_name)]);
            });
          }
        }).addTo(edgesLayer);
      }

      edgesLayer.addTo(map);

      document.getElementById('s-edges-vis').textContent = data.features.length.toLocaleString();
      document.getElementById('s-streets-vis').textContent = streets.size.toLocaleString();
      document.getElementById('s-km-vis').textContent = totalKm.toFixed(1);
    })
    .catch(err => {
      loadingBar.classList.remove('active');
      if (err.name !== 'AbortError') console.error('Failed to load edges:', err);
    });
}

// Debounce to avoid hammering during pan/zoom
let loadTimer = null;
function scheduleLoad() {
  if (loadTimer) clearTimeout(loadTimer);
  loadTimer = setTimeout(loadEdges, 200);
}

map.on('moveend', scheduleLoad);
map.on('zoomend', scheduleLoad);

// ── Download full GeoJSON ──────────────────────────────────────────
function downloadGeoJSON() {
  const btn = document.getElementById('download-btn');
  btn.disabled = true; btn.textContent = 'Generating...';
  fetch('/api/edges')
    .then(r => r.json())
    .then(data => {
      const blob = new Blob([JSON.stringify(data)], { type: 'application/geo+json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = 'singapore_roads.geojson'; a.click();
      URL.revokeObjectURL(url);
      btn.disabled = false; btn.textContent = 'Download Full GeoJSON';
    })
    .catch(err => { console.error(err); btn.disabled = false; btn.textContent = 'Download Full GeoJSON'; });
}

// ── Initial load ─────────────────────────────────────────────────────
fetch('/api/stats')
  .then(r => r.json())
  .then(stats => {
    document.getElementById('s-edges-total').textContent = stats.edges.toLocaleString();
    document.getElementById('s-nodes-total').textContent = stats.nodes.toLocaleString();
    if (stats.routes_done != null)
      document.getElementById('s-routes-done').textContent = stats.routes_done.toLocaleString();
    if (stats.routes_no_route != null)
      document.getElementById('s-routes-noroute').textContent = stats.routes_no_route.toLocaleString();
    if (stats.routes_error != null)
      document.getElementById('s-routes-error').textContent = stats.routes_error.toLocaleString();
  });

// Show zoom hint or load edges on initial view
loadEdges();
</script>
</body>
</html>
"""


class MapHandler(BaseHTTPRequestHandler):
    """HTTP request handler serving the map page and JSON API."""

    db: Database  # set on the class before serving

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._send_html(HTML_PAGE)
        elif path == "/api/edges":
            bbox = params.get("bbox", [None])[0]
            self._send_edges_geojson(bbox)
        elif path == "/api/nodes":
            self._send_nodes_geojson()
        elif path == "/api/stats":
            self._send_stats()
        else:
            self.send_error(404)

    def _send_html(self, html: str) -> None:
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj: dict | list) -> None:
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_edges_geojson(self, bbox: str | None = None) -> None:
        if bbox:
            try:
                parts = [float(x) for x in bbox.split(",")]
                min_lat, min_lon, max_lat, max_lon = parts
                edge_iter = self.db.iter_edges_in_bbox(min_lat, min_lon, max_lat, max_lon)
            except (ValueError, IndexError):
                self.send_error(400, "Invalid bbox format. Use: min_lat,min_lon,max_lat,max_lon")
                return
        else:
            edge_iter = self.db.iter_all_edges()

        features = []
        for edge in edge_iter:
            geom = edge["geometry"]
            if geom:
                coords = [[pt[1], pt[0]] for pt in geom]
            else:
                coords = [
                    [edge["from_lon"], edge["from_lat"]],
                    [edge["to_lon"], edge["to_lat"]],
                ]
            features.append({
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coords},
                "properties": {
                    "from_node": edge["from_node"],
                    "to_node": edge["to_node"],
                    "street_name": edge["street_name"],
                    "distance_m": edge["distance_m"],
                    "time_s": edge["time_s"],
                    "turn_direction": edge["turn_direction"],
                    "bearing_start": edge["bearing_start"],
                    "bearing_end": edge["bearing_end"],
                },
            })
        self._send_json({"type": "FeatureCollection", "features": features})

    def _send_nodes_geojson(self) -> None:
        features = []
        for node in self.db.iter_all_nodes():
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [node["lon"], node["lat"]]},
                "properties": {"coord_str": node["coord_str"]},
            })
        self._send_json({"type": "FeatureCollection", "features": features})

    def _send_stats(self) -> None:
        self._send_json({
            "nodes": self.db.count_nodes(),
            "edges": self.db.count_edges(),
            "routes_done": self.db.count_pairs("done"),
            "routes_no_route": self.db.count_pairs("no_route"),
            "routes_error": self.db.count_pairs("error"),
        })

    def log_message(self, format, *args) -> None:
        log.info(format, *args)


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def run_server(host: str = "0.0.0.0", port: int = 8080, db_path: Path = DB_PATH) -> None:
    """Start the map server."""
    db = Database(db_path)
    MapHandler.db = db

    log.info(
        "Serving map at http://%s:%d  (%d nodes, %d edges)",
        host, port, db.count_nodes(), db.count_edges(),
    )

    server = ThreadedHTTPServer((host, port), MapHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")
    finally:
        server.server_close()
        db.close()
