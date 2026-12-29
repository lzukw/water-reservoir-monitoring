#!/bin/bash
# Starts a redis-server for local testing:
#   - listens on ALL interfaces (IPv4 0.0.0.0 and IPv6 ::), port 6379 (or the port given as 1st argument)
#   - no password and protected-mode disabled (NO protection - only use in a trusted LAN!)
#   - no persistence (nothing is written to disk)
#   - no configuration files are read or modified - all settings are passed as command-line arguments
# The server is stopped automatically when this script is interrupted (Ctrl+C) or killed (SIGTERM/SIGINT).
#
# Usage: ./010_start_test-redis-server.sh [port] [yes|no-dummy]
#   2nd argument (default "yes"): populate dummy data (cam:0..2, water-level,
#   water-meter). Pass "no-dummy" for tests that need a clean redis
#   (e.g. 040_test_water_meter_module.py).

set -u

PORT="${1:-6379}"
DUMMY_DATA="${2:-yes}"

if ! command -v redis-server >/dev/null 2>&1; then
    echo "ERROR: 'redis-server' was not found - redis-server is not installed."
    echo
    echo "Install it on Debian 13 (trixie) with apt:"
    echo "    sudo apt update"
    echo "    sudo apt install -y redis-server"
    echo
    echo "The package automatically enables and starts a systemd-service 'redis-server',"
    echo "which occupies port 6379 with its own (protected) configuration."
    echo "Disable and stop that service, so it does not conflict with this test-server:"
    echo "    sudo systemctl disable --now redis-server"
    echo
    echo "Then run this script again."
    exit 1md
fi

# Start in foreground (as background job of this script), all settings via CLI args only.
redis-server \
    --bind 0.0.0.0 :: \
    --protected-mode no \
    --port "$PORT" \
    --save "" \
    --appendonly no \
    --daemonize no &
REDIS_PID=$!

cleanup() {
    trap - INT TERM EXIT
    if [ -n "${REDIS_PID:-}" ] && kill -0 "$REDIS_PID" 2>/dev/null; then
        echo
        echo "Stopping redis-server (pid $REDIS_PID)..."
        kill "$REDIS_PID" 2>/dev/null
        wait "$REDIS_PID" 2>/dev/null
    fi
}
trap cleanup INT TERM EXIT

echo "redis-server started (pid $REDIS_PID):"
echo "  - listening on ALL interfaces (0.0.0.0 and ::), port $PORT"
echo "  - protected-mode no, no password (unprotected - trusted LAN only!)"
echo "  - persistence off (nothing written to disk)"

# Wait for redis to be ready
echo "Waiting for redis-server to be ready..."
for i in $(seq 1 30); do
    if redis-cli -p "$PORT" ping >/dev/null 2>&1; then
        break
    fi
    sleep 0.2
done

# Populate with dummy data (skipped when disabled via 2nd argument)
if [ "$DUMMY_DATA" = "yes" ]; then
echo "Populating dummy data..."
python3 - "$PORT" <<'EOF'
import sys
import random
from datetime import UTC, datetime

port = int(sys.argv[1])

try:
    import redis
    import cv2
    import numpy as np
except ImportError as e:
    print(f"WARNING: Required Python packages not available: {e}")
    print("Skipping dummy data population.")
    print("Install with: pip install redis opencv-python numpy")
    sys.exit(0)

r = redis.Redis(host="127.0.0.1", port=port)
timestamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

# Camera images: solid color JPEGs with random colors
for cam in range(3):
    color = (random.randint(0, 255), random.randint(0, 255), random.randint(0, 255))
    img = np.full((480, 640, 3), color, dtype=np.uint8)
    _, encoded = cv2.imencode(".jpg", img)
    r.hset(f"cam:{cam}", mapping={"timestamp": timestamp, "value": encoded.tobytes()})
    print(f"  cam:{cam} -> color RGB{color}")

# Water level
r.hset("water-level", mapping={"timestamp": timestamp, "value": 1.23})
print(f"  water-level -> 1.23")

# Water meter
r.hset("water-meter", mapping={"timestamp": timestamp, "value": 5000})
print(f"  water-meter -> 5000")

print(f"Dummy data stored with timestamp: {timestamp}")
EOF
else
echo "Skipping dummy data population (disabled via 2nd argument '$DUMMY_DATA')."
fi

echo "Press Ctrl+C (or send SIGINT/SIGTERM to this script) to stop the server."

wait "$REDIS_PID"
