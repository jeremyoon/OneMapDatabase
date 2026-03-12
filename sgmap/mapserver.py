"""HTTP server hosting OneMap base map with scraped road network overlay.

Standalone module — reads roads.db directly with raw SQL.

Usage:
    python3 src/mapserver.py                 # default 0.0.0.0:8080
    python3 src/mapserver.py --port 9090     # custom port
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs

log = logging.getLogger(__name__)

ROADS_DB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "roads.db",
)

BUILDINGS_DB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "buildings.db",
)


class BuildingsDB:
    """Thin read-only wrapper around buildings.db (thread-safe via per-call connections)."""

    def __init__(self, path: str = BUILDINGS_DB_PATH):
        self.path = path
        self._uri = f"file:{path}?mode=ro"
        conn = sqlite3.connect(self._uri, uri=True)
        self._n_buildings = conn.execute("SELECT count(*) FROM buildings").fetchone()[0]
        # Check if polygon_json column exists
        cols = [r[1] for r in conn.execute("PRAGMA table_info(buildings)").fetchall()]
        self._has_polygons = "polygon_json" in cols
        conn.close()

    def _conn(self):
        return sqlite3.connect(self._uri, uri=True)

    @property
    def has_polygons(self):
        return self._has_polygons

    def count_buildings(self):
        return self._n_buildings

    def get_buildings_in_bbox(self, min_lat, min_lon, max_lat, max_lon):
        conn = self._conn()
        try:
            if self._has_polygons:
                rows = conn.execute("""
                    SELECT building_name, block, road, postal_code, height,
                           latitude, longitude, land_use, polygon_json
                    FROM buildings
                    WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?
                """, (min_lat, max_lat, min_lon, max_lon)).fetchall()
                return [
                    {
                        "building_name": r[0], "block": r[1], "road": r[2],
                        "postal_code": r[3], "height": r[4],
                        "lat": r[5], "lon": r[6], "land_use": r[7],
                        "polygon_json": r[8],
                    }
                    for r in rows
                ]
            else:
                rows = conn.execute("""
                    SELECT building_name, block, road, postal_code, height,
                           latitude, longitude, land_use
                    FROM buildings
                    WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?
                """, (min_lat, max_lat, min_lon, max_lon)).fetchall()
                return [
                    {
                        "building_name": r[0], "block": r[1], "road": r[2],
                        "postal_code": r[3], "height": r[4],
                        "lat": r[5], "lon": r[6], "land_use": r[7],
                        "polygon_json": None,
                    }
                    for r in rows
                ]
        finally:
            conn.close()

    def close(self):
        pass


class RoadsDB:
    """Thin read-only wrapper around roads.db (thread-safe via per-call connections)."""

    def __init__(self, path: str = ROADS_DB_PATH):
        self.path = path
        self._uri = f"file:{path}?mode=ro"
        # Cache counts at startup (called from main thread)
        conn = sqlite3.connect(self._uri, uri=True)
        self._n_nodes = conn.execute("SELECT count(*) FROM nodes").fetchone()[0]
        self._n_edges = conn.execute("SELECT count(*) FROM edges").fetchone()[0]
        try:
            self._pairs = {
                status: conn.execute(
                    "SELECT count(*) FROM queried_pairs WHERE status = ?", (status,)
                ).fetchone()[0]
                for status in ("done", "no_route", "error")
            }
        except sqlite3.OperationalError:
            self._pairs = {"done": 0, "no_route": 0, "error": 0}
        conn.close()

    def _conn(self):
        return sqlite3.connect(self._uri, uri=True)

    def count_nodes(self):
        return self._n_nodes

    def count_edges(self):
        return self._n_edges

    def count_pairs(self, status: str) -> int:
        return self._pairs.get(status, 0)

    def get_edges_in_bbox(self, min_lat, min_lon, max_lat, max_lon):
        conn = self._conn()
        try:
            rows = conn.execute("""
                SELECT e.from_node, e.to_node, e.street_name,
                       e.distance_m, e.time_s, e.bearing_start, e.bearing_end,
                       e.turn_direction, e.geometry,
                       n1.lat, n1.lon, n2.lat, n2.lon
                FROM edges e
                JOIN nodes n1 ON e.from_node = n1.coord_str
                JOIN nodes n2 ON e.to_node = n2.coord_str
                WHERE n1.lat BETWEEN ? AND ? AND n1.lon BETWEEN ? AND ?
            """, (min_lat, max_lat, min_lon, max_lon)).fetchall()
            return [self._edge_row(r) for r in rows]
        finally:
            conn.close()

    def get_all_edges(self):
        conn = self._conn()
        try:
            rows = conn.execute("""
                SELECT e.from_node, e.to_node, e.street_name,
                       e.distance_m, e.time_s, e.bearing_start, e.bearing_end,
                       e.turn_direction, e.geometry,
                       n1.lat, n1.lon, n2.lat, n2.lon
                FROM edges e
                JOIN nodes n1 ON e.from_node = n1.coord_str
                JOIN nodes n2 ON e.to_node = n2.coord_str
            """).fetchall()
            return [self._edge_row(r) for r in rows]
        finally:
            conn.close()

    def get_all_nodes(self):
        conn = self._conn()
        try:
            rows = conn.execute("SELECT coord_str, lat, lon FROM nodes").fetchall()
            return [{"coord_str": r[0], "lat": r[1], "lon": r[2]} for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _edge_row(row):
        return {
            "from_node": row[0], "to_node": row[1], "street_name": row[2],
            "distance_m": row[3], "time_s": row[4],
            "bearing_start": row[5], "bearing_end": row[6],
            "turn_direction": row[7],
            "geometry": json.loads(row[8]) if row[8] else None,
            "from_lat": row[9], "from_lon": row[10],
            "to_lat": row[11], "to_lon": row[12],
        }

    def close(self):
        pass


def _edge_to_feature(edge):
    geom = edge["geometry"]
    if geom:
        coords = [[pt[1], pt[0]] for pt in geom]
    else:
        coords = [
            [edge["from_lon"], edge["from_lat"]],
            [edge["to_lon"], edge["to_lat"]],
        ]
    return {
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
    }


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
  <div class="stat"><span>Total buildings</span><span class="val" id="s-buildings-total">-</span></div>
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
let buildingsLayer = null;
let buildingsFetchCtrl = null;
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

// ── Buildings layer ──────────────────────────────────────────────────
const LAND_USE_COLORS = {
  'RESIDENTIAL': '#f4a261',
  'COMMERCIAL': '#e76f51',
  'COMMERCIAL & RESIDENTIAL': '#e9967a',
  'EDUCATIONAL INSTITUTION': '#8ecae6',
  'HEALTH & MEDICAL CARE': '#ff6b6b',
  'PLACE OF WORSHIP': '#dda0dd',
  'HOTEL': '#ffb703',
  'CIVIC & COMMUNITY INSTITUTION': '#a8dadc',
  'TRANSPORT FACILITIES': '#bbb',
  'PARK': '#6b8e23',
  'SPORTS & RECREATION': '#2a9d8f',
  'RESERVE SITE': '#d4d4d4',
  'BUSINESS 1': '#457b9d',
  'BUSINESS 2': '#5a8fad',
  'BUSINESS 1 - WHITE': '#7eb3cc',
  'BUSINESS 2 - WHITE': '#8ec4dd',
};
const DEFAULT_BLDG_COLOR = '#c4b5a0';

function getBuildingColor(landUse) {
  if (!landUse) return DEFAULT_BLDG_COLOR;
  return LAND_USE_COLORS[landUse.toUpperCase()] || DEFAULT_BLDG_COLOR;
}

function clearBuildings() {
  if (buildingsLayer) { map.removeLayer(buildingsLayer); buildingsLayer = null; }
}

function loadBuildings() {
  const zoom = map.getZoom();
  if (zoom < MIN_ZOOM) { clearBuildings(); return; }

  if (buildingsFetchCtrl) buildingsFetchCtrl.abort();
  buildingsFetchCtrl = new AbortController();

  const b = map.getBounds();
  const bbox = b.getSouth() + ',' + b.getWest() + ',' + b.getNorth() + ',' + b.getEast();

  fetch('/api/buildings?bbox=' + encodeURIComponent(bbox), { signal: buildingsFetchCtrl.signal })
    .then(r => r.json())
    .then(data => {
      clearBuildings();
      if (!data.features || data.features.length === 0) return;

      buildingsLayer = L.geoJSON(data, {
        style: function(feature) {
          return {
            color: '#555',
            weight: 0.5,
            fillColor: getBuildingColor(feature.properties.land_use),
            fillOpacity: 0.55,
          };
        },
        pointToLayer: function(feature, latlng) {
          return L.circleMarker(latlng, { radius: 3 });
        },
        onEachFeature: function(feature, layer) {
          const p = feature.properties;
          const parts = [];
          if (p.building_name && p.building_name !== 'NIL') parts.push('<b>' + p.building_name + '</b>');
          if (p.block && p.block !== 'NIL') parts.push('Block ' + p.block);
          if (p.road && p.road !== 'NIL') parts.push(p.road);
          if (p.postal_code && p.postal_code !== 'NIL') parts.push('S(' + p.postal_code + ')');
          if (p.height) parts.push('Height: ' + p.height.toFixed(1) + 'm');
          if (p.land_use) parts.push('<i>' + p.land_use + '</i>');
          if (parts.length > 0) {
            layer.bindTooltip(parts.join('<br>'), { sticky: true, direction: 'top' });
          }
        }
      });
      // Add buildings below roads
      buildingsLayer.addTo(map);
      if (edgesLayer) edgesLayer.bringToFront();
    })
    .catch(err => { if (err.name !== 'AbortError') console.error('Buildings:', err); });
}

// Debounce to avoid hammering during pan/zoom
let loadTimer = null;
function scheduleLoad() {
  if (loadTimer) clearTimeout(loadTimer);
  loadTimer = setTimeout(function() { loadEdges(); loadBuildings(); }, 200);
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
    if (stats.buildings != null)
      document.getElementById('s-buildings-total').textContent = stats.buildings.toLocaleString();
  });

// Show zoom hint or load edges on initial view
loadEdges();
loadBuildings();
</script>
</body>
</html>
"""


class MapHandler(BaseHTTPRequestHandler):
    """HTTP request handler serving the map page and JSON API."""

    db: RoadsDB  # set on the class before serving
    bdb: BuildingsDB | None = None  # set on the class before serving

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._send(HTML_PAGE.encode(), "text/html; charset=utf-8")
        elif path == "/api/edges":
            bbox = params.get("bbox", [None])[0]
            self._send_edges(bbox)
        elif path == "/api/buildings":
            bbox = params.get("bbox", [None])[0]
            self._send_buildings(bbox)
        elif path == "/api/nodes":
            self._send_nodes()
        elif path == "/api/stats":
            stats = {
                "nodes": self.db.count_nodes(),
                "edges": self.db.count_edges(),
                "routes_done": self.db.count_pairs("done"),
                "routes_no_route": self.db.count_pairs("no_route"),
                "routes_error": self.db.count_pairs("error"),
            }
            if self.bdb:
                stats["buildings"] = self.bdb.count_buildings()
            self._send_json(stats)
        else:
            self.send_error(404)

    def _send(self, body: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj):
        self._send(json.dumps(obj).encode(), "application/json")

    def _send_edges(self, bbox):
        if bbox:
            try:
                parts = [float(x) for x in bbox.split(",")]
                edges = self.db.get_edges_in_bbox(*parts)
            except (ValueError, IndexError):
                self.send_error(400, "Invalid bbox format. Use: min_lat,min_lon,max_lat,max_lon")
                return
        else:
            edges = self.db.get_all_edges()
        features = [_edge_to_feature(e) for e in edges]
        self._send_json({"type": "FeatureCollection", "features": features})

    def _send_nodes(self):
        nodes = self.db.get_all_nodes()
        features = [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [n["lon"], n["lat"]]},
                "properties": {"coord_str": n["coord_str"]},
            }
            for n in nodes
        ]
        self._send_json({"type": "FeatureCollection", "features": features})

    def _send_buildings(self, bbox):
        if not self.bdb:
            self._send_json({"type": "FeatureCollection", "features": []})
            return
        if not bbox:
            self.send_error(400, "bbox parameter required for buildings")
            return
        try:
            parts = [float(x) for x in bbox.split(",")]
            buildings = self.bdb.get_buildings_in_bbox(*parts)
        except (ValueError, IndexError):
            self.send_error(400, "Invalid bbox format")
            return
        features = []
        for b in buildings:
            pj = b["polygon_json"]
            if pj:
                coords = json.loads(pj)
                # Swap to [lon, lat] — already in [lon, lat] from GeoJSON source
                geom = {"type": "Polygon", "coordinates": coords}
            else:
                # Fallback: point marker
                geom = {"type": "Point", "coordinates": [b["lon"], b["lat"]]}
            features.append({
                "type": "Feature",
                "geometry": geom,
                "properties": {
                    "building_name": b["building_name"],
                    "block": b["block"],
                    "road": b["road"],
                    "postal_code": b["postal_code"],
                    "height": b["height"],
                    "land_use": b["land_use"],
                },
            })
        self._send_json({"type": "FeatureCollection", "features": features})

    def log_message(self, fmt, *args):
        log.info(fmt, *args)


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def run_server(host="0.0.0.0", port=8080):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    db = RoadsDB()
    MapHandler.db = db
    bdb = None
    if os.path.exists(BUILDINGS_DB_PATH):
        bdb = BuildingsDB()
        MapHandler.bdb = bdb
        log.info("Buildings DB: %d buildings (polygons: %s)", bdb.count_buildings(), bdb.has_polygons)
    log.info("Map server at http://%s:%d (%d nodes, %d edges)", host, port, db.count_nodes(), db.count_edges())
    server = ThreadedHTTPServer((host, port), MapHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    args = p.parse_args()
    run_server(args.host, args.port)
