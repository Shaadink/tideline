#!/bin/sh
# Create the TIDELINE buckets in the local object store. Idempotent: every command is safe to
# run again, so `make up-core` on an existing volume changes nothing.
#
# This replaced the MinIO version in module 11 (D-094): MinIO's images stopped being pullable
# without a login, so the local S3 store is SeaweedFS. What that costs us is written down here
# rather than quietly dropped:
#
#   * versioning and object-lock (WORM for evidence packs, feature R3) are S3 API calls -
#     PutBucketVersioning and PutObjectLockConfiguration - not `weed shell` commands, so they are
#     applied by the lake module through the S3 API and not here;
#   * the quarantine 30-day purge is enforced by `tideline.ingest.quarantine` itself, which is
#     where the rule belongs anyway: a lifecycle policy on one store is not a guarantee when the
#     same code runs against ADLS in Azure.
set -eu

MASTER="${SEAWEED_MASTER:-seaweedfs:9333}"

# The master takes a few seconds to elect itself leader; the shell cannot create anything before
# then, so wait rather than fail the first time.
attempt=0
until printf 'cluster.check\n' | weed shell -master="$MASTER" >/dev/null 2>&1; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 45 ]; then
    echo "seaweedfs master $MASTER did not become ready" >&2
    exit 1
  fi
  sleep 2
done

for bucket in tideline-lake tideline-quarantine tideline-proof tideline-backups tideline-evidence; do
  printf 's3.bucket.create -name %s\n' "$bucket" | weed shell -master="$MASTER" 2>&1 |
    grep -v '^\.\?master' || true
done

echo "--- buckets ---"
printf 's3.bucket.list\n' | weed shell -master="$MASTER" 2>&1 | grep 'tideline-' || true
