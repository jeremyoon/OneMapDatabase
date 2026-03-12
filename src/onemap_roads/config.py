"""Paths, API config, rate limits, and sampling parameters."""

from pathlib import Path

# ── Paths ──────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
GEOJSON_PATH = DATA_DIR / "singapore_buildings_20260303.geojson"
DB_PATH = DATA_DIR / "roads.db"
EXPORT_DIR = DATA_DIR / "export"

# ── OneMap API ─────────────────────────────────────────────────────────
TOKEN_URL = "https://www.onemap.gov.sg/api/auth/post/getToken"
ROUTE_URL = "https://www.onemap.gov.sg/api/public/routingsvc/route"
ROUTE_PARAMS_BASE = {
    "routeType": "drive",
}
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.onemap.gov.sg/",
    "Accept": "application/json",
}
TOKEN_TTL_S = 259200  # 3 days, but we refresh early

# ── Rate Limiting ──────────────────────────────────────────────────────
INITIAL_RATE = 80          # requests per minute
MAX_RATE = 300
MIN_RATE = 5
CONCURRENCY = 10           # max in-flight requests
RATE_INCREASE_FACTOR = 1.10
RATE_DECREASE_FACTOR = 0.50
RATE_STABLE_WINDOW_S = 60  # seconds without error before increasing

# ── Retry ──────────────────────────────────────────────────────────────
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 2.0   # seconds

# ── Sampling ───────────────────────────────────────────────────────────
GRID_CELL_KM = 1.0
PHASE1_ROUTES = 2500
PHASE2_ANCHOR_COUNT = 25
PHASE2_ROUTES = 400
PHASE3_BATCH_SIZE = 200
PHASE3_PLATEAU_THRESHOLD = 0.01  # new_edges / total_edges
PHASE4_PAIRS_PER_CELL = 8        # intra-cell short routes per cell
PHASE4_BATCH_SIZE = 300
PHASE4_PLATEAU_THRESHOLD = 0.005
PHASE4_MAX_ROUNDS = 15
PHASE4_CELL_SATURATION_EDGES = 50  # skip cells with >= this many edges
MAX_ROUTES_DEFAULT = 50000

# ── Persistence ────────────────────────────────────────────────────────
COMMIT_BATCH_SIZE = 100
