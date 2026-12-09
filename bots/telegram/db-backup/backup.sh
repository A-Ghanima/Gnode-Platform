#!/bin/sh
set -eu
# Fail the whole script if any stage of a pipeline fails (a failed
# mysqldump must not "succeed" through gzip).
set -o pipefail

TIMESTAMP=$(date +%Y%m%dT%H%M%S)
mkdir -p "$BACKUP_DIR"

# Fail closed: never produce a plaintext backup. BACKUP_AGE_RECIPIENT is
# an age public key (age1...); only the matching private key can decrypt.
if [ -z "${BACKUP_AGE_RECIPIENT:-}" ]; then
  echo "ERROR: BACKUP_AGE_RECIPIENT is not set; refusing to create an unencrypted backup." >&2
  exit 1
fi

encrypt() {
  # encrypt <input-file> -> <input-file>.age, then remove the plaintext
  age -r "$BACKUP_AGE_RECIPIENT" -o "$1.age" "$1"
  rm -f "$1"
}

echo "Starting backups at $TIMESTAMP"

# Nextcloud MariaDB. Password via MYSQL_PWD so it never appears in the
# process list; no --ssl=false.
echo "Backing up Nextcloud database..."
MYSQL_PWD="$NEXTCLOUD_DB_PASSWORD" mysqldump --no-defaults --single-transaction \
  -h "$NEXTCLOUD_DB_HOST" \
  -u "$NEXTCLOUD_DB_USER" \
  "$NEXTCLOUD_DB_NAME" \
  | gzip > "$BACKUP_DIR/nextcloud-db-$TIMESTAMP.sql.gz"
encrypt "$BACKUP_DIR/nextcloud-db-$TIMESTAMP.sql.gz"
echo "Nextcloud DB done."

# Vaultwarden SQLite: use the online backup API for a consistent copy
# instead of cp-ing a live database file.
echo "Backing up Vaultwarden..."
sqlite3 /vaultwarden-data/db.sqlite3 ".backup '$BACKUP_DIR/vaultwarden-$TIMESTAMP.sqlite3'"
gzip "$BACKUP_DIR/vaultwarden-$TIMESTAMP.sqlite3"
encrypt "$BACKUP_DIR/vaultwarden-$TIMESTAMP.sqlite3.gz"
echo "Vaultwarden done."

echo "All backups complete (age-encrypted)."
