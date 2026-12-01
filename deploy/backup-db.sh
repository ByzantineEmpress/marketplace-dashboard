#!/usr/bin/env bash
#
# Nightly SQLite backup with integrity verification, optional `age` public-key
# encryption (X25519 + ChaCha20-Poly1305), rotation, and a safe off-host S3 copy.
#
# Configure optional settings in /etc/default/marketplace-backup (chmod 0600):
#   AGE_RECIPIENT="age1..."               # Public key ONLY (server cannot decrypt!)
#   OFFSITE_S3_URI="s3://my-backups/marketplace/"
#   KEEP_DAYS=14
#
# Install (on the Lightsail instance, from the repo root):
#   sudo cp deploy/backup-db.sh /usr/local/bin/marketplace-backup
#   sudo chmod 0750 /usr/local/bin/marketplace-backup
#   sudo cp deploy/marketplace-backup.service /etc/systemd/system/
#   sudo cp deploy/marketplace-backup.timer   /etc/systemd/system/
#   sudo systemctl daemon-reload
#   sudo systemctl enable --now marketplace-backup.timer

set -euo pipefail
umask 077

REPO_DIR="${REPO_DIR:-/opt/marketplace-dashboard}"
DB_PATH="${DB_PATH:-$REPO_DIR/data/marketplace.db}"
# Stored OUTSIDE ./data so the web container cannot read, corrupt, delete, or
# plant symlinks inside the backup directory.
BACKUP_DIR="${BACKUP_DIR:-/var/backups/marketplace-dashboard}"
KEEP_DAYS="${KEEP_DAYS:-14}"
AGE_RECIPIENT="${AGE_RECIPIENT:-}"
OFFSITE_S3_URI="${OFFSITE_S3_URI:-}"

log() { printf '%s  %s\n' "$(date -Is)" "$*"; }

if [[ ! -f "$DB_PATH" ]]; then
    log "ERROR: database not found at $DB_PATH"
    exit 1
fi

install -d -m 0700 "$BACKUP_DIR"
STAMP="$(date +%Y-%m-%dT%H%M%S)"
RAW_TARGET="$BACKUP_DIR/marketplace-$STAMP.db"
FINAL_TARGET="$RAW_TARGET"

# Open the source DB in read-only URI mode so running as root never creates
# root-owned -wal/-shm files inside the container's data directory.
if command -v python3 >/dev/null 2>&1; then
    python3 - "$DB_PATH" "$RAW_TARGET" <<'PY'
import sqlite3, sys
src_uri = f"file:{sys.argv[1]}?mode=ro"
src = sqlite3.connect(src_uri, uri=True)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
src.close(); dst.close()
PY
elif command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 -readonly "$DB_PATH" ".backup '$RAW_TARGET'"
else
    log "ERROR: neither python3 nor sqlite3 is available"
    exit 1
fi

if [[ ! -s "$RAW_TARGET" ]]; then
    log "ERROR: backup is empty: $RAW_TARGET"
    exit 1
fi
chmod 0600 "$RAW_TARGET"
log "backup written: $RAW_TARGET ($(du -h "$RAW_TARGET" | cut -f1))"

# Verify snapshot integrity before encrypting / shipping off-host.
if command -v python3 >/dev/null 2>&1; then
    INTEGRITY="$(python3 -c "
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
print(db.execute('PRAGMA integrity_check').fetchone()[0])
db.close()
" "$RAW_TARGET")"
elif command -v sqlite3 >/dev/null 2>&1; then
    INTEGRITY="$(sqlite3 "$RAW_TARGET" 'PRAGMA integrity_check;')"
fi
if [[ -n "${INTEGRITY:-}" ]]; then
    if [[ "$INTEGRITY" != "ok" ]]; then
        log "ERROR: integrity check failed on $RAW_TARGET: $INTEGRITY"
        rm -f "$RAW_TARGET"
        exit 1
    fi
    log "integrity check: ok"
fi

# Encrypt with `age` (X25519 + ChaCha20-Poly1305) when AGE_RECIPIENT is set.
# Only the public key lives on the server, so even root compromise cannot
# decrypt historical backups.
if [[ -n "$AGE_RECIPIENT" ]]; then
    if ! command -v age >/dev/null 2>&1; then
        log "ERROR: AGE_RECIPIENT is set but 'age' binary is not installed"
        rm -f "$RAW_TARGET"
        exit 1
    fi
    ENC_TARGET="${RAW_TARGET}.age"
    age -r "$AGE_RECIPIENT" -o "$ENC_TARGET" "$RAW_TARGET"
    chmod 0600 "$ENC_TARGET"
    rm -f "$RAW_TARGET"
    FINAL_TARGET="$ENC_TARGET"
    log "encrypted backup: $FINAL_TARGET ($(du -h "$FINAL_TARGET" | cut -f1))"
fi

# Safe off-host S3 copy (no eval).
if [[ -n "$OFFSITE_S3_URI" ]]; then
    if aws s3 cp --only-show-errors "$FINAL_TARGET" "$OFFSITE_S3_URI"; then
        log "off-host copy succeeded -> $OFFSITE_S3_URI"
    else
        log "WARNING: off-host copy failed"
    fi
fi

# Rotate both encrypted and unencrypted snapshots.
find "$BACKUP_DIR" \( -name 'marketplace-*.db' -o -name 'marketplace-*.db.age' \) \
    -type f -mtime "+$KEEP_DAYS" -print -delete \
    | while read -r old; do log "pruned $old"; done

log "done"
