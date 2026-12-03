#!/usr/bin/env bash
set -euo pipefail
umask 077

cd "$(dirname "${BASH_SOURCE[0]}")/.."
pilot_home="${MEZZ_PILOT_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/daphne-mezzanine-qaqc}"
export MEZZ_PILOT_HOME="$pilot_home"
venv="$pilot_home/venv-3.12"
pgdata="$pilot_home/postgres"
export MEZZ_DB_SOCKET="$pilot_home/socket"
export MEZZ_DB_PORT="${MEZZ_PG_PORT:-55451}"
export MEZZ_TIMEZONE="${MEZZ_TIMEZONE:-America/Asuncion}"
export MEZZ_DB_NAME="${MEZZ_DB_NAME:-daphne_mezz_pilot}"
unset MEZZ_DATABASE_URL

dependencies() {
    mkdir -p "$pilot_home"
    if [[ ! -x "$venv/bin/python" ]]; then
        python3.12 -m venv "$venv"
    fi
    "$venv/bin/python" -m pip --disable-pip-version-check install -r requirements.txt
}

start_postgres() {
    mkdir -p "$MEZZ_DB_SOCKET"
    if ! pg_ctl -D "$pgdata" status >/dev/null 2>&1; then
        pg_ctl -D "$pgdata" -l "$pilot_home/postgres.log" \
            -o "-c listen_addresses= -k '$MEZZ_DB_SOCKET' -p $MEZZ_DB_PORT" -w start
    fi
}

require_initialized() {
    if [[ ! -f "$pgdata/PG_VERSION" || ! -x "$venv/bin/python" ]]; then
        printf '%s\n' 'Inicializa el banco con bash scripts/local.sh init.' >&2
        exit 1
    fi
}

create_database() {
    local name="$1"
    if [[ ! "$name" =~ ^[a-z][a-z0-9_]{0,62}$ ]]; then
        printf '%s\n' 'Nombre inválido para la base del piloto.' >&2
        exit 1
    fi
    if [[ $(psql -h "$MEZZ_DB_SOCKET" -p "$MEZZ_DB_PORT" -d postgres -Atc \
        "SELECT 1 FROM pg_database WHERE datname = '$name'") != 1 ]]; then
        createdb -h "$MEZZ_DB_SOCKET" -p "$MEZZ_DB_PORT" "$name"
    fi
}

case "${1:-}" in
    init)
        command -v initdb >/dev/null || {
            printf '%s\n' 'El piloto requiere el paquete postgresql-server.' >&2
            exit 1
        }
        dependencies
        if [[ ! -f "$pgdata/PG_VERSION" ]]; then
            initdb -D "$pgdata" --auth-local=peer --auth-host=scram-sha-256 --encoding=UTF8 --locale=C.UTF-8
        fi
        start_postgres
        create_database "$MEZZ_DB_NAME"
        "$venv/bin/python" -m app.migrate
        ;;
    central-init|central-serve)
        require_initialized
        start_postgres
        export MEZZ_DB_NAME="${MEZZ_CENTRAL_DB_NAME:-daphne_mezz_central}"
        if [[ "$1" == central-init ]]; then
            create_database "$MEZZ_DB_NAME"
            "$venv/bin/python" -m app.central
        else
            exec "$venv/bin/python" -m uvicorn app.central:create_app --factory \
                --host 127.0.0.1 --port "${MEZZ_CENTRAL_PORT:-8027}"
        fi
        ;;
    sync-once|sync-watch)
        require_initialized
        start_postgres
        if [[ "$1" == sync-watch ]]; then
            exec "$venv/bin/python" -m app.sync --watch "${@:2}"
        fi
        "$venv/bin/python" -m app.sync
        ;;
    operator)
        require_initialized
        start_postgres
        "$venv/bin/python" -m app.auth "${@:2}"
        ;;
    verify-sync|verify-qc)
        require_initialized
        start_postgres
        pattern=test_sync_pilot.py
        if [[ "$1" == verify-qc ]]; then
            pattern=test_qc_pilot.py
        fi
        "$venv/bin/python" -m unittest discover -s tests -p "$pattern" -v
        ;;
    demo)
        require_initialized
        start_postgres
        "$venv/bin/python" -m app.demo
        ;;
    serve)
        require_initialized
        start_postgres
        exec "$venv/bin/python" -m uvicorn app.application:create_app --factory \
            --host 127.0.0.1 --port "${MEZZ_WEB_PORT:-8000}"
        ;;
    stop)
        if [[ -f "$pgdata/PG_VERSION" ]] && pg_ctl -D "$pgdata" status >/dev/null 2>&1; then
            pg_ctl -D "$pgdata" -m fast -w stop
        fi
        ;;
    *)
        printf '%s\n' 'Uso: bash scripts/local.sh {init|demo|serve|operator|central-init|central-serve|sync-once|sync-watch|verify-sync|verify-qc|stop}' >&2
        exit 2
        ;;
esac
