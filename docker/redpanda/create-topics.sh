#!/usr/bin/env bash
# Create TIDELINE topics. Idempotent: re-running is a no-op.
set -euo pipefail

BROKER="redpanda:9092"
RETENTION_RAW_MS=$((7 * 24 * 60 * 60 * 1000))        # 7 days of raw AIS locally
RETENTION_QUAR_MS=$((30 * 24 * 60 * 60 * 1000))      # 30-day quarantine purge window
RETENTION_LONG_MS=$((90 * 24 * 60 * 60 * 1000))

create() {
  local name="$1" partitions="$2" retention="$3"
  if rpk topic describe "$name" --brokers "$BROKER" >/dev/null 2>&1; then
    echo "topic exists: $name"
  else
    rpk topic create "$name" \
      --brokers "$BROKER" \
      --partitions "$partitions" \
      --replicas 1 \
      --topic-config "retention.ms=$retention" \
      --topic-config "cleanup.policy=delete" \
      --topic-config "compression.type=zstd" \
      --topic-config "max.message.bytes=1048576"
    echo "created topic: $name ($partitions partitions)"
  fi
}

create "tideline.ais.raw.v1" 6 "$RETENTION_RAW_MS"
create "tideline.ais.deferred.v1" 3 "$RETENTION_RAW_MS"
create "tideline.ais.quarantine.v1" 3 "$RETENTION_QUAR_MS"
create "tideline.sanctions.assertion.v1" 3 "$RETENTION_LONG_MS"
create "tideline.alerts.v1" 3 "$RETENTION_LONG_MS"
create "tideline.webhooks.outbound.v1" 3 "$RETENTION_QUAR_MS"
create "tideline.audit.v1" 3 "$RETENTION_LONG_MS"
create "tideline.sar.detections.v1" 1 "$RETENTION_LONG_MS"

echo "--- topics ---"
rpk topic list --brokers "$BROKER"
