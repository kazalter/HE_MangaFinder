#!/usr/bin/env bash
set -euo pipefail

# Archive historical SQLite backup snapshots from SSD ./data/backups to HDD storage,
# keeping the newest N snapshots locally for rapid rollback.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOURCE_DIR="${MANGAFINDER_BACKUPS_DIR:-$ROOT_DIR/data/backups}"
ARCHIVE_DIR="${MANGAFINDER_BACKUP_ARCHIVE_DIR:-/mnt/hdd/backups/mangafinder}"
KEEP_LOCAL="${MANGAFINDER_KEEP_LOCAL_BACKUPS:-1}"

if [[ ! -d "$SOURCE_DIR" ]]; then
  echo "Source backups directory does not exist: $SOURCE_DIR" >&2
  exit 1
fi

if [[ ! "$KEEP_LOCAL" =~ ^[0-9]+$ ]]; then
  echo "MANGAFINDER_KEEP_LOCAL_BACKUPS must be a non-negative integer" >&2
  exit 1
fi

mkdir -p "$ARCHIVE_DIR"
chmod 700 "$ARCHIVE_DIR"

# Collect top-level backup entries (snapshot directories and standalone .db dumps;
# SQLite -shm/-wal sidecars travel alongside their parent .db file).
mapfile -t entries < <(
  find "$SOURCE_DIR" -mindepth 1 -maxdepth 1     ! -name '*.db-shm' ! -name '*.db-wal'     -printf '%T@	%f
'   | sort -nr   | cut -f2-
)

total="${#entries[@]}"
if (( total <= KEEP_LOCAL )); then
  echo "Nothing to archive ($total backup entries <= keep=$KEEP_LOCAL)."
  exit 0
fi

moved=0
for (( i = KEEP_LOCAL; i < total; i++ )); do
  name="${entries[$i]}"
  src="$SOURCE_DIR/$name"
  dst="$ARCHIVE_DIR/$name"
  if [[ -e "$dst" ]]; then
    echo "Skip existing archive entry: $dst"
    continue
  fi
  mv -- "$src" "$dst"
  if [[ "$name" == *.db ]]; then
    for sidecar in "${src}-shm" "${src}-wal"; do
      if [[ -e "$sidecar" ]]; then
        mv -- "$sidecar" "$ARCHIVE_DIR/$(basename "$sidecar")"
      fi
    done
  fi
  echo "Archived: $name -> $ARCHIVE_DIR/"
  (( moved += 1 ))
done

echo "Done: archived $moved backup(s) to $ARCHIVE_DIR (kept $KEEP_LOCAL newest locally)."
