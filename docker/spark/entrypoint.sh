#!/usr/bin/env bash
# TIDELINE Spark entrypoint. Wires S3A credentials from the environment, then execs the command.
set -euo pipefail

CONF_DIR="${SPARK_HOME:-/opt/spark}/conf"
GENERATED="${CONF_DIR}/spark-env-generated.conf"

: "${TIDELINE_S3_ENDPOINT:=http://seaweedfs:8333}"
: "${TIDELINE_S3_ACCESS_KEY:=tideline}"
: "${TIDELINE_S3_SECRET_KEY:=tideline-dev-secret}"
: "${TIDELINE_KAFKA_BOOTSTRAP:=redpanda:9092}"

{
  echo "spark.hadoop.fs.s3a.endpoint ${TIDELINE_S3_ENDPOINT}"
  echo "spark.hadoop.fs.s3a.access.key ${TIDELINE_S3_ACCESS_KEY}"
  echo "spark.hadoop.fs.s3a.secret.key ${TIDELINE_S3_SECRET_KEY}"
} > "${GENERATED}" 2>/dev/null || true

if [ -w "${CONF_DIR}/spark-defaults.conf" ] && [ -f "${GENERATED}" ]; then
  grep -v '^spark.hadoop.fs.s3a.\(endpoint\|access.key\|secret.key\) ' \
    "${CONF_DIR}/spark-defaults.conf" > "${CONF_DIR}/.sd.tmp" || true
  cat "${CONF_DIR}/.sd.tmp" "${GENERATED}" > "${CONF_DIR}/spark-defaults.conf"
  rm -f "${CONF_DIR}/.sd.tmp"
fi

export TIDELINE_KAFKA_BOOTSTRAP
echo "tideline-spark ready: kafka=${TIDELINE_KAFKA_BOOTSTRAP} s3=${TIDELINE_S3_ENDPOINT}" >&2

exec "$@"
