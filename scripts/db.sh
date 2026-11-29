#!/usr/bin/env bash
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BIN="$ROOT/.local/postgresql/bin"
DATA="$ROOT/.local/postgresql/data"
ADMIN_PASSFILE="$ROOT/.local/postgresql/admin.pgpass"
LOG="$ROOT/.local/postgresql/server.log"
ACTION="${1:-status}"

if [[ ! -x "$BIN/pg_ctl" ]]; then
    printf 'PostgreSQL is not installed. Run: bash scripts/install-postgres.sh\n' >&2
    exit 1
fi

if [[ ! -f "$ROOT/.env" ]]; then
    if [[ "$ACTION" != setup ]]; then
        printf 'Local credentials are not configured. Run: bash scripts/db.sh setup\n' >&2
        exit 1
    fi
    PASSWORD="$(/opt/homebrew/opt/openssl@3/bin/openssl rand -hex 32)"
    printf 'PGHOST=127.0.0.1\nPGPORT=55432\nPGDATABASE=csc_calibration\nPGUSER=csc_app\nPGPASSWORD=%s\n' \
        "$PASSWORD" >"$ROOT/.env"
    unset PASSWORD
fi

set -a
source "$ROOT/.env"
set +a

if [[ "$PGHOST" != 127.0.0.1 || "$PGDATABASE" != csc_calibration || "$PGUSER" != csc_app ||
      ! "$PGPORT" =~ ^[0-9]+$ || "$PGPORT" -lt 1024 || "$PGPORT" -gt 65535 ||
      ! "$PGPASSWORD" =~ ^[a-f0-9]{64}$ ]]; then
    printf 'Invalid local .env: use localhost, port 1024-65535, project database/user and the generated password.\n' >&2
    exit 1
fi

start() {
    if [[ ! -f "$DATA/PG_VERSION" ]]; then
        printf 'Database cluster is not initialized. Run: bash scripts/db.sh setup\n' >&2
        exit 1
    fi
    if "$BIN/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then
        printf 'Project PostgreSQL is already running.\n'
    else
        "$BIN/pg_ctl" -D "$DATA" -l "$LOG" -w -t 60 start
    fi
}

admin() {
    env -u PGPASSWORD PGPASSFILE="$ADMIN_PASSFILE" PGUSER=csc_admin \
        "$BIN/psql" -X --set=ON_ERROR_STOP=1 "$@"
}

case "$ACTION" in
    setup)
        if [[ ! -f "$DATA/PG_VERSION" ]]; then
            if [[ -e "$ADMIN_PASSFILE" ]]; then
                printf 'Admin credentials exist without an initialized cluster; inspect before retrying.\n' >&2
                exit 1
            fi
            ADMIN_PASSWORD="$(/opt/homebrew/opt/openssl@3/bin/openssl rand -hex 32)"
            PASSWORD_FILE="$(mktemp "$ROOT/.local/postgresql/init-password.XXXXXX")"
            trap 'rm -f "$PASSWORD_FILE"' EXIT
            printf '%s\n' "$ADMIN_PASSWORD" >"$PASSWORD_FILE"
            "$BIN/initdb" -D "$DATA" --username=csc_admin \
                --pwfile="$PASSWORD_FILE" --auth-local=scram-sha-256 \
                --auth-host=scram-sha-256 --encoding=UTF8 --locale=C
            printf '127.0.0.1:%s:*:csc_admin:%s\n' "$PGPORT" "$ADMIN_PASSWORD" >"$ADMIN_PASSFILE"
            unset ADMIN_PASSWORD
            rm -f "$PASSWORD_FILE"
            trap - EXIT
            cat >>"$DATA/postgresql.conf" <<EOF

# Project-local development settings.
listen_addresses = '127.0.0.1'
port = $PGPORT
unix_socket_directories = ''
password_encryption = 'scram-sha-256'
timezone = 'UTC'
EOF
        fi
        if [[ ! -f "$ADMIN_PASSFILE" ]]; then
            printf 'Project admin credentials are missing: %s\n' "$ADMIN_PASSFILE" >&2
            exit 1
        fi
        start
        CSC_APP_PASSWORD="$PGPASSWORD" admin -d postgres <<'SQL'
\getenv app_password CSC_APP_PASSWORD
SELECT format('CREATE ROLE csc_app WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD %L', :'app_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'csc_app')
\gexec
SELECT 'CREATE DATABASE csc_calibration OWNER csc_admin'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'csc_calibration')
\gexec
REVOKE ALL ON DATABASE csc_calibration FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE csc_calibration TO csc_app;
\connect csc_calibration
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO csc_app;
SQL
        "$BIN/psql" -X --set=ON_ERROR_STOP=1 -c \
            'SELECT current_database(), current_user, version();'
        ;;
    start)
        start
        "$BIN/psql" -X --set=ON_ERROR_STOP=1 -c 'SELECT current_database(), current_user;'
        ;;
    stop)
        "$BIN/pg_ctl" -D "$DATA" -w -t 60 -m fast stop
        ;;
    status)
        "$BIN/pg_ctl" -D "$DATA" status
        "$BIN/pg_isready"
        "$BIN/psql" -X --set=ON_ERROR_STOP=1 -c 'SELECT current_database(), current_user;'
        ;;
    psql)
        "$BIN/psql" -X --set=ON_ERROR_STOP=1
        ;;
    *)
        printf 'Usage: bash scripts/db.sh {setup|start|stop|status|psql}\n' >&2
        exit 1
        ;;
esac
