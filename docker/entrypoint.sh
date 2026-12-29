#!/bin/sh
set -eu

cd /app

mkdir -p /app/instance /app/static/uploads /app/static/app-files

SECRETS_FILE="/app/instance/docker-secrets.env"

generate_hex() {
    python - "$1" <<'PY'
import secrets
import sys
print(secrets.token_hex(int(sys.argv[1])))
PY
}

generate_fernet() {
    python - <<'PY'
import base64
import os
print(base64.urlsafe_b64encode(os.urandom(32)).decode())
PY
}

if [ ! -f "$SECRETS_FILE" ]; then
    {
        printf 'SESSION_SECRET=%s\n' "$(generate_hex 32)"
        printf 'SERVER_PASSWORD_KEY=%s\n' "$(generate_fernet)"
        printf 'EVE_BACKUP_KEY=%s\n' "$(generate_fernet)"
    } > "$SECRETS_FILE"
    chmod 600 "$SECRETS_FILE"
fi

set -a
. "$SECRETS_FILE"
set +a

if [ -z "${EVE_BACKUP_KEY:-}" ]; then
    EVE_BACKUP_KEY="$(generate_fernet)"
    printf 'EVE_BACKUP_KEY=%s\n' "$EVE_BACKUP_KEY" >> "$SECRETS_FILE"
fi

export SESSION_SECRET="${SESSION_SECRET:-$(generate_hex 32)}"
export SERVER_PASSWORD_KEY="${SERVER_PASSWORD_KEY:-$(generate_fernet)}"
export EVE_BACKUP_KEY
export API_PORT="${API_PORT:-5000}"
export FLASK_ENV="${FLASK_ENV:-production}"
export DISABLE_BACKGROUND_THREADS=1
export EVE_PROCESS_ROLE="${EVE_PROCESS_ROLE:-web}"

if [ -n "${DATABASE_URL:-}" ] && echo "$DATABASE_URL" | grep -qi '^postgresql'; then
    echo "Waiting for PostgreSQL..."
    until pg_isready -d "$DATABASE_URL" >/dev/null 2>&1; do
        sleep 2
    done
fi

# Single-process, file-locked schema migration (replaces init_db.py + migrations.py).
# Runs before any web/background process starts; those processes then skip the
# import-time migration path via EVE_SKIP_IMPORT_MIGRATIONS=1.
python -m panel.migrate
export EVE_SKIP_IMPORT_MIGRATIONS=1

if [ "$EVE_PROCESS_ROLE" = "background" ]; then
    exec python background_worker.py
fi

if [ "$EVE_PROCESS_ROLE" = "telegram-bot" ]; then
    exec python telegram_bot_worker.py
fi

unset DISABLE_BACKGROUND_THREADS

gunicorn_workers="${GUNICORN_WORKERS:-}"
if [ -z "$gunicorn_workers" ]; then
    memory_bytes=""
    if [ -r /sys/fs/cgroup/memory.max ]; then
        memory_bytes="$(cat /sys/fs/cgroup/memory.max 2>/dev/null || true)"
        [ "$memory_bytes" = "max" ] && memory_bytes=""
    elif [ -r /sys/fs/cgroup/memory/memory.limit_in_bytes ]; then
        memory_bytes="$(cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null || true)"
    fi
    if [ -z "$memory_bytes" ]; then
        memory_kb="$(awk '/^MemTotal:/{print $2}' /proc/meminfo 2>/dev/null || true)"
        memory_bytes="$(( ${memory_kb:-0} * 1024 ))"
    fi
    if [ "${memory_bytes:-0}" -lt 6442450944 ]; then
        gunicorn_workers=1
    elif [ "$memory_bytes" -lt 12884901888 ]; then
        gunicorn_workers=2
    else
        gunicorn_workers=3
    fi
fi

echo "Starting web role with ${gunicorn_workers} Gunicorn worker(s) and ${GUNICORN_THREADS:-4} threads."

exec gunicorn \
    --workers "$gunicorn_workers" \
    --threads "${GUNICORN_THREADS:-4}" \
    --config gunicorn_config.py \
    --timeout "${GUNICORN_TIMEOUT:-120}" \
    --graceful-timeout "${GUNICORN_GRACEFUL_TIMEOUT:-30}" \
    --bind "0.0.0.0:${API_PORT}" \
    app:app
