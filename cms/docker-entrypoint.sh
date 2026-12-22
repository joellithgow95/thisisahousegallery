#!/bin/sh
# Pull the latest database from the bucket, migrate it, then run the CMS under
# `litestream replicate`, which streams every change back to the bucket and
# syncs once more when the CMS exits.
#
# The bucket is the source of truth. A local copy left from an earlier run may
# be stale (someone edited from another machine since), so it is set aside as
# cms.db.prev-<time> and replaced. Run one copy of the CMS at a time.
set -eu

DB=/data/cms.db
TMP=/data/.restore.db

rm -f "$TMP" "$TMP-wal" "$TMP-shm"
litestream restore -if-replica-exists -o "$TMP" "$DB"

if [ -f "$TMP" ]; then
  if [ -f "$DB" ]; then
    prev="$DB.prev-$(date +%Y%m%d-%H%M%S)"
    mv "$DB" "$prev"
    for s in wal shm; do [ ! -f "$DB-$s" ] || mv "$DB-$s" "$prev-$s"; done
    echo "set aside the local copy as $prev"
  fi
  mv "$TMP" "$DB"
  echo "restored $DB from the replica"
elif [ -f "$DB" ]; then
  echo "no replica yet: the local $DB will seed it"
elif [ "${CMS_ALLOW_EMPTY:-}" = "1" ]; then
  echo "no replica and no local database: starting empty (CMS_ALLOW_EMPTY=1)"
else
  echo "no replica and no $DB. Check the AWS credentials and litestream.yml," >&2
  echo "or put a seed cms.db in ./data, or set CMS_ALLOW_EMPTY=1." >&2
  exit 1
fi

alembic upgrade head
exec litestream replicate -exec "$*"
