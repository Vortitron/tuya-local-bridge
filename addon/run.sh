#!/usr/bin/with-contenv bashio
# shellcheck shell=bash
set -euo pipefail

# Supervisor gives us a token that is good for both the REST and WebSocket APIs.
export TUYA_LOCAL_BRIDGE_DIR=/data
export HA_TOKEN="${SUPERVISOR_TOKEN}"

SCAN_SECONDS="$(bashio::config 'scan_seconds')"
HEAL_HOURS="$(bashio::config 'heal_interval_hours')"
# ingress_port: 0 in config.yaml means Supervisor picked a free host port for
# us rather than a fixed one that could collide with something else already
# using host networking (Zigbee2MQTT's default port, notably).
PORT="$(bashio::addon.ingress_port)"
bashio::log.info "Starting Tuya Local Bridge on :${PORT} (scan ${SCAN_SECONDS}s, heal every ${HEAL_HOURS}h)"

exec tuya-local-bridge --dir /data serve \
    --host 0.0.0.0 \
    --port "${PORT}" \
    --ha-url "http://supervisor/core" \
    --scan-seconds "${SCAN_SECONDS}" \
    --heal-interval-hours "${HEAL_HOURS}"
