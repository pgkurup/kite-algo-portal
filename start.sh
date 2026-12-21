#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/algo-trading/kite-algo-portal"
MODE="${1:-}"

cd "$APP_DIR"

echo "1. Removing Podman-specific user settings from compose.yaml..."
sed -i '/^[[:space:]]*userns_mode:[[:space:]]*keep-id[[:space:]]*$/d' compose.yaml
sed -i '/^[[:space:]]*user:[[:space:]]*"1000:1000"[[:space:]]*$/d' compose.yaml

echo "2. Rebuilding and restarting Docker containers..."
if [[ "$MODE" == "mock" ]]; then
  echo "   -> Starting WITH mock container enabled..."
  docker compose --profile mock up -d --build --force-recreate --remove-orphans
else
  echo "   -> Starting WITHOUT mock container..."
  docker compose up -d --build --force-recreate --remove-orphans
fi

echo "3. Cleaning up dangling images..."
docker image prune -f

echo "4. Current container status:"
docker ps --filter "name=kite-"
