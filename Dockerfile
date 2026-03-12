# --- Stage 1: preprocess buildings ---
FROM python:3.12-slim AS builder
WORKDIR /app
# Install build deps for fiona/geopandas
RUN apt-get update && apt-get install -y --no-install-recommends \
    gdal-bin libgdal-dev gcc g++ && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml .
RUN pip install --no-cache-dir geopandas shapely fiona pyproj scipy
COPY sgmap/ src/
COPY data/ data/
RUN python3 src/preprocess.py

# --- Stage 2: runtime ---
FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "mcp[cli]" scipy numpy uvicorn networkx
COPY sgmap/server.py src/server.py
COPY sgmap/roads.py src/roads.py
COPY sgmap/mapserver.py src/mapserver.py
COPY --from=builder /app/data/buildings.db data/buildings.db
COPY data/roads.db data/roads.db

COPY docker-entrypoint.sh .
RUN chmod +x docker-entrypoint.sh

ENV MCP_HOST=0.0.0.0
ENV MCP_PORT=8000
EXPOSE 8000 8080

CMD ["./docker-entrypoint.sh"]
