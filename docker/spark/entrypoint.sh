#!/usr/bin/env bash
# TIDELINE Spark entrypoint. Builds a writable Spark config from the environment, then execs the
# command it was given.
#
# The image runs as a non-root user and ${SPARK_HOME}/conf is not writable, which is right: a
# container that can rewrite its own configuration is a container whose configuration nobody can
# predict. So the generated configuration goes in a writable directory and SPARK_CONF_DIR points
# at it, which is the interface Spark documents for exactly this. SPARK_CONF_DIR comes from the
# image rather than being exported here, so a job started with `docker exec` sees it too (D-104).
set -euo pipefail

: "${TIDELINE_S3_ENDPOINT:=http://seaweedfs:8333}"
: "${TIDELINE_S3_ACCESS_KEY:=tideline}"
: "${TIDELINE_S3_SECRET_KEY:=tideline-dev-secret}"
: "${TIDELINE_KAFKA_BOOTSTRAP:=redpanda:9092}"

IMAGE_CONF="${SPARK_HOME:-/opt/spark}/conf"
RUN_CONF="${SPARK_CONF_DIR:-/work/conf}"

mkdir -p "${RUN_CONF}"
# Copy what the image shipped, so a value set in spark-defaults.conf is not lost by being
# overridden here, and drop only the three keys this script owns.
if [ -f "${IMAGE_CONF}/spark-defaults.conf" ]; then
  grep -v '^spark\.hadoop\.fs\.s3a\.\(endpoint\|access\.key\|secret\.key\)[[:space:]]' \
    "${IMAGE_CONF}/spark-defaults.conf" > "${RUN_CONF}/spark-defaults.conf"
else
  : > "${RUN_CONF}/spark-defaults.conf"
fi
for name in log4j2.properties metrics.properties spark-env.sh; do
  if [ -f "${IMAGE_CONF}/${name}" ] && [ ! -e "${RUN_CONF}/${name}" ]; then
    cp "${IMAGE_CONF}/${name}" "${RUN_CONF}/${name}"
  fi
done

{
  echo "spark.hadoop.fs.s3a.endpoint ${TIDELINE_S3_ENDPOINT}"
  echo "spark.hadoop.fs.s3a.access.key ${TIDELINE_S3_ACCESS_KEY}"
  echo "spark.hadoop.fs.s3a.secret.key ${TIDELINE_S3_SECRET_KEY}"
} >> "${RUN_CONF}/spark-defaults.conf"

export TIDELINE_KAFKA_BOOTSTRAP

echo "tideline-spark ready: conf=${SPARK_CONF_DIR} kafka=${TIDELINE_KAFKA_BOOTSTRAP} s3=${TIDELINE_S3_ENDPOINT}" >&2

exec "$@"
