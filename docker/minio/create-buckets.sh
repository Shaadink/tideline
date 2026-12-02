#!/bin/sh
# Create TIDELINE buckets. Idempotent. Evidence bucket gets object-lock style retention
# (WORM, feature R3) and versioning; the lake keeps versioning for Delta time travel.
set -eu

mc alias set local http://minio:9000 "${MINIO_ROOT_USER}" "${MINIO_ROOT_PASSWORD}"

make_bucket() {
  name="$1"
  if mc ls "local/${name}" >/dev/null 2>&1; then
    echo "bucket exists: ${name}"
  else
    mc mb --ignore-existing "local/${name}"
    echo "created bucket: ${name}"
  fi
}

make_bucket tideline-lake
make_bucket tideline-quarantine
make_bucket tideline-proof
make_bucket tideline-backups

# Evidence packs are write-once-read-many: create with object lock, then set retention.
if mc ls local/tideline-evidence >/dev/null 2>&1; then
  echo "bucket exists: tideline-evidence"
else
  mc mb --with-lock local/tideline-evidence
  mc retention set --default COMPLIANCE 365d local/tideline-evidence
  echo "created bucket: tideline-evidence (COMPLIANCE lock, 365d)"
fi

mc version enable local/tideline-lake
mc version enable local/tideline-proof

# Lifecycle: quarantine purges after 30 days (D-009).
cat > /tmp/quarantine-lifecycle.json <<JSON
{
  "Rules": [
    {
      "ID": "purge-quarantine-30d",
      "Status": "Enabled",
      "Expiration": { "Days": 30 },
      "Filter": { "Prefix": "quarantine/" }
    }
  ]
}
JSON
mc ilm import local/tideline-quarantine < /tmp/quarantine-lifecycle.json || true

echo "--- buckets ---"
mc ls local
