#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCENARIO="${1:-}"

if [[ -z "$SCENARIO" || ! "$SCENARIO" =~ ^[123]$ ]]; then
  echo "Usage: $0 <1|2|3>"
  echo "  1  bad_commit   - Trigger HTTP 500 spike (ZeroDivisionError in /checkout)"
  echo "  2  oom_kill     - Exhaust 64MB mem_limit via /leak until OOMKilled (exit 137)"
  echo "  3  config_drift - Boot checkout-api missing STRIPE_WEBHOOK_SECRET (crash loop)"
  exit 1
fi

wait_for_api() {
  echo "Waiting for checkout-api on http://localhost:8000/health ..."
  for _ in $(seq 1 30); do
    if curl -fsS http://localhost:8000/health >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  echo "checkout-api did not become healthy in time" >&2
  return 1
}

cd "$SCRIPT_DIR"

case "$SCENARIO" in
  1)
    echo "[Scenario 1: bad_commit] Starting checkout-api + Prometheus..."
    REQUIRE_WEBHOOK_SECRET=false CHECKOUT_RESTART_POLICY=no docker compose up -d --build
    wait_for_api
    echo "Warming baseline traffic (/checkout?promo_items=2)..."
    for _ in $(seq 1 5); do
      curl -fsS "http://localhost:8000/checkout?total=120&promo_items=2" >/dev/null || true
      sleep 0.3
    done
    echo "Triggering HTTP 500 spike (/checkout?promo_items=0)..."
    for _ in $(seq 1 25); do
      curl -s -o /dev/null -w "%{http_code} " "http://localhost:8000/checkout?total=120&promo_items=0" || true
      sleep 0.2
    done
    echo ""
    echo "Scenario 1 active. Run faultline-mcp --repo .. --prom-url http://localhost:9090"
    ;;
  2)
    echo "[Scenario 2: oom_kill] Starting checkout-api (64MB limit) + Prometheus..."
    REQUIRE_WEBHOOK_SECRET=false CHECKOUT_RESTART_POLICY=no docker compose up -d --build
    wait_for_api
    echo "Triggering memory leak until kernel OOMKill (exit code 137)..."
    for step in $(seq 1 6); do
      echo "  Allocation step $step (+20MB)..."
      curl -s "http://localhost:8000/leak?mb=20" || break
      echo ""
      sleep 1
    done
    docker ps -a --filter "name=checkout-api"
    echo "Scenario 2 active. Inspect with faultline-mcp!"
    ;;
  3)
    echo "[Scenario 3: config_drift] Starting checkout-api missing STRIPE_WEBHOOK_SECRET..."
    REQUIRE_WEBHOOK_SECRET=true CHECKOUT_RESTART_POLICY="on-failure:7" docker compose up -d --build
    sleep 6
    docker ps -a --filter "name=checkout-api"
    echo "Scenario 3 active. Compare checkout-api env against demo/.env.example via diff_env_configs!"
    ;;
esac
