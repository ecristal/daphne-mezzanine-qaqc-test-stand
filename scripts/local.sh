#!/usr/bin/env bash
set -euo pipefail
umask 077

cd "$(dirname "${BASH_SOURCE[0]}")/.."
pilot_home="${MEZZ_PILOT_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/daphne-mezzanine-qaqc}"
venv="$pilot_home/venv-3.12"
pgdata="$pilot_home/postgres"
export MEZZ_DB_SOCKET="$pilot_home/socket"
export MEZZ_DB_PORT="${MEZZ_PG_PORT:-55451}"
export MEZZ_TIMEZONE="${MEZZ_TIMEZONE:-America/Asuncion}"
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
        if [[ $(psql -h "$MEZZ_DB_SOCKET" -p "$MEZZ_DB_PORT" -d postgres -Atc \
            "SELECT 1 FROM pg_database WHERE datname = 'daphne_mezz_pilot'") != 1 ]]; then
            createdb -h "$MEZZ_DB_SOCKET" -p "$MEZZ_DB_PORT" daphne_mezz_pilot
        fi
        "$venv/bin/python" -m app.migrate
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
        printf '%s\n' 'Uso: bash scripts/local.sh {init|demo|serve|stop}' >&2
        exit 2
        ;;
esac
