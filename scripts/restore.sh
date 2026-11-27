#!/bin/bash
# ==============================================================================
# FINOVO DISASTER RECOVERY & RESTORE SCRIPT
# ==============================================================================
# Restores a database dump (.sql or .sql.gz) and optional media archive (.tar.gz)
# into the active Docker production containers.
#
# Usage:
#   ./scripts/restore.sh <backup.sql.gz|backup.sql> [media.tar.gz] [-y]
#
# Examples:
#   ./scripts/restore.sh /tmp/finovo_db_20261118_030001.sql.gz
#   ./scripts/restore.sh /tmp/finovo_db_20261118_030001.sql.gz /tmp/finovo_media_20261118_030001.tar.gz -y
# ==============================================================================

set -eo pipefail

AUTO_CONFIRM=false
ARGS=()
for arg in "$@"; do
    case "$arg" in
        -y|--yes) AUTO_CONFIRM=true ;;
        *) ARGS+=("$arg") ;;
    esac
done

BACKUP_FILE="${ARGS[0]:-}"
MEDIA_FILE="${ARGS[1]:-}"
PROJECT_DIR="${FINOVO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.prod.yml"

# Load .env — checks project root first (matches docker-compose.prod.yml), then backend/.env
ENV_FILE=""
if [ -f "$PROJECT_DIR/.env" ]; then
    ENV_FILE="$PROJECT_DIR/.env"
elif [ -f "$PROJECT_DIR/backend/.env" ]; then
    ENV_FILE="$PROJECT_DIR/backend/.env"
fi

if [ -n "$ENV_FILE" ]; then
    set -a
    eval "$(grep -v '^#' "$ENV_FILE" | grep -v '^\s*$' | sed -e 's/\r$//' -e 's/^/export /')" 2>/dev/null || true
    set +a
fi

POSTGRES_USER="${POSTGRES_USER:-postgres}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-}"
POSTGRES_DB="${POSTGRES_DB:-investment_db}"

if [ -z "$BACKUP_FILE" ] || [ ! -f "$BACKUP_FILE" ]; then
    echo "Usage: $0 <path_to_backup_file.sql.gz|sql> [path_to_media_archive.tar.gz] [-y]"
    echo "Example: $0 /var/backups/finovo/db/finovo_db_20261118_030001.sql.gz"
    exit 1
fi

# Auto-detect matching media archive from DB timestamp if not explicitly provided
if [ -z "$MEDIA_FILE" ]; then
    TIMESTAMP=$(basename "$BACKUP_FILE" | sed -nE 's/.*finovo_db_([0-9]+_[0-9]+)\.sql(\.gz)?/\1/p' || true)
    if [ -n "$TIMESTAMP" ]; then
        POSSIBLE_MEDIA_PATHS=(
            "$(dirname "$BACKUP_FILE")/../media/finovo_media_${TIMESTAMP}.tar.gz"
            "$(dirname "$BACKUP_FILE")/finovo_media_${TIMESTAMP}.tar.gz"
            "/var/backups/finovo/media/finovo_media_${TIMESTAMP}.tar.gz"
            "$PROJECT_DIR/backups/media/finovo_media_${TIMESTAMP}.tar.gz"
        )
        for p in "${POSSIBLE_MEDIA_PATHS[@]}"; do
            if [ -f "$p" ]; then
                MEDIA_FILE="$p"
                break
            fi
        done
    fi
fi

echo "=================================================="
echo "WARNING: This will overwrite current database and restore media!"
echo "Database Backup: $BACKUP_FILE"
if [ -n "$MEDIA_FILE" ] && [ -f "$MEDIA_FILE" ]; then
    echo "Media Archive:   $MEDIA_FILE"
else
    echo "Media Archive:   [None — DB only]"
fi
echo "=================================================="

if [ "$AUTO_CONFIRM" = false ]; then
    read -p "Proceed with restore? (y/N): " CONFIRM
    if [[ "$CONFIRM" != "y" && "$CONFIRM" != "Y" ]]; then
        echo "Restore aborted."
        exit 0
    fi
fi

# Ensure db container is running and media volume exists with Compose labels
docker compose -f "$COMPOSE_FILE" up -d db
docker compose -f "$COMPOSE_FILE" create backend >/dev/null 2>&1 || true
DB_CONTAINER=$(docker compose -f "$COMPOSE_FILE" ps -q db)

if [ -z "$DB_CONTAINER" ]; then
    echo "[ERROR] Database container failed to start."
    exit 1
fi

# Stop app workers during restore to prevent active DB locks
echo "[1/4] Stopping backend & Celery workers..."
docker compose -f "$COMPOSE_FILE" stop backend celery_worker celery_beat >/dev/null 2>&1 || true

# Ensure finovo_admin role exists and reset database cleanly
echo "[2/4] Resetting & restoring PostgreSQL database..."
docker exec -e PGPASSWORD="$POSTGRES_PASSWORD" "$DB_CONTAINER" psql -U "$POSTGRES_USER" -d postgres -c \
    "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'finovo_admin') THEN CREATE ROLE finovo_admin WITH SUPERUSER LOGIN; END IF; END \$\$;" >/dev/null

docker exec -e PGPASSWORD="$POSTGRES_PASSWORD" "$DB_CONTAINER" psql -U "$POSTGRES_USER" -d postgres -c \
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$POSTGRES_DB' AND pid <> pg_backend_pid();" >/dev/null
docker exec -e PGPASSWORD="$POSTGRES_PASSWORD" "$DB_CONTAINER" psql -U "$POSTGRES_USER" -d postgres -c \
    "DROP DATABASE IF EXISTS \"$POSTGRES_DB\";" >/dev/null
docker exec -e PGPASSWORD="$POSTGRES_PASSWORD" "$DB_CONTAINER" psql -U "$POSTGRES_USER" -d postgres -c \
    "CREATE DATABASE \"$POSTGRES_DB\";" >/dev/null

if [[ "$BACKUP_FILE" == *.gz ]]; then
    gunzip -c "$BACKUP_FILE" | docker exec -i -e PGPASSWORD="$POSTGRES_PASSWORD" "$DB_CONTAINER" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null
else
    cat "$BACKUP_FILE" | docker exec -i -e PGPASSWORD="$POSTGRES_PASSWORD" "$DB_CONTAINER" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null
fi
echo "  -> Database restored."

# Restore media files if archive is available
if [ -n "$MEDIA_FILE" ] && [ -f "$MEDIA_FILE" ]; then
    echo "[3/4] Restoring media & fixing Nginx permissions..."
    MEDIA_DIR_ABS="$(cd "$(dirname "$MEDIA_FILE")" && pwd)"
    MEDIA_BASE="$(basename "$MEDIA_FILE")"

    BACKEND_CONTAINER=$(docker compose -f "$COMPOSE_FILE" ps -aq backend | head -n 1 || true)
    MEDIA_VOLUME=""
    if [ -n "$BACKEND_CONTAINER" ]; then
        MEDIA_VOLUME=$(docker inspect "$BACKEND_CONTAINER" --format '{{range .Mounts}}{{if eq .Destination "/app/media"}}{{.Name}}{{end}}{{end}}' 2>/dev/null || true)
    fi
    if [ -z "$MEDIA_VOLUME" ]; then
        MEDIA_VOLUME=$(docker volume ls -q | grep -E "(${PROJECT_DIR##*/}|finovo).*media_data" | head -n 1 || echo "${PROJECT_DIR##*/}_media_data")
    fi

    docker run --rm \
        -v "$MEDIA_VOLUME":/media_dest \
        -v "$MEDIA_DIR_ABS":/media_source:ro \
        alpine sh -c "tar -xzf \"/media_source/$MEDIA_BASE\" -C /media_dest && chmod -R 755 /media_dest"
    echo "  -> Media restored to volume: $MEDIA_VOLUME"
else
    echo "[3/4] Skipping media restore (no media archive provided)."
fi

# Bring all services back up (entrypoint.sh automatically runs migrations)
echo "[4/4] Starting services & running migrations..."
docker compose -f "$COMPOSE_FILE" up -d
docker compose -f "$COMPOSE_FILE" restart nginx >/dev/null

echo "=================================================="
echo "[SUCCESS] Restore completed!"
echo "Database: $BACKUP_FILE"
if [ -n "$MEDIA_FILE" ] && [ -f "$MEDIA_FILE" ]; then
    echo "Media:    $MEDIA_FILE"
fi
echo "=================================================="
