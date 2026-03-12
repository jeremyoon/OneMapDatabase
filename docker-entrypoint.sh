#!/bin/sh
# Start HTTP map server in background
python3 src/mapserver.py --port 8080 &

# Start MCP server in foreground
exec python3 src/server.py sse
