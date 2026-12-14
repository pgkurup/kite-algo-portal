#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/algo-trading/kite-algo-portal"

cd "$APP_DIR"

echo "1. Removing Podman-specific user settings from compose.yaml..."
sed -i '/^[[:space:]]*userns_mode:[[:space:]]*keep-id[[:space:]]*$/d' compose.yaml
sed -i '/^[[:space:]]*user:[[:space:]]*"1000:1000"[[:space:]]*$/d' compose.yaml

echo "2. Rebuilding and restarting Docker containers..."
docker compose up -d --build --force-recreate --remove-orphans

echo "3. Cleaning up dangling images..."
docker image prune -f

echo "4. Current container status:"
docker ps --filter "name=kite-"
