#!/usr/bin/env bash
set -euo pipefail
umask 077

cd "$(dirname "${BASH_SOURCE[0]}")/.."
config="${MEZZ_SYNC_SITES_FILE:?Indica el JSON privado de las sedes de prueba}"
[[ -r "$config" ]]
export MEZZ_SYNC_SITES_FILE="$(realpath -- "$config")"
web_port="${MEZZ_CENTRAL_PORT:-8027}"
if ! [[ "$web_port" =~ ^[0-9]{4,5}$ ]] || ! (( 10#$web_port >= 1024 && 10#$web_port <= 65535 )); then
    printf '%s\n' 'Selecciona un puerto de prueba entre 1024 y 65535.' >&2
    exit 2
fi

image=docker.io/library/postgres:17
[[ "$(podman info --format '{{.Host.Security.Rootless}}')" == true ]]
podman image exists "$image"

runtime="$(mktemp -d /tmp/daphne-mezz-central.XXXXXXXX)"
container="daphne-mezz-${runtime##*.}"
secret="$container-password"
server_pid=""
secret_created=0
container_started=0

cleanup() {
    local failed=0
    if [[ -n "$server_pid" ]]; then
        kill "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
    fi
    if (( container_started )); then
        podman rm -f "$container" >/dev/null 2>&1 || ! podman container exists "$container" || failed=1
    fi
    if (( secret_created )); then
        podman secret rm "$secret" >/dev/null || failed=1
    fi
    rm -rf -- "$runtime" || failed=1
    return "$failed"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
printf 'CENTRAL_RUNTIME %s %s\n' "$runtime" "$container"

python3 -m venv "$runtime/venv"
python="$runtime/venv/bin/python"
"$python" -m pip --disable-pip-version-check install -q --timeout 10 --retries 1 -r requirements.txt
"$python" -c 'from secrets import token_urlsafe; print(token_urlsafe(32))' > "$runtime/db-password"
podman secret create "$secret" "$runtime/db-password" >/dev/null
secret_created=1
podman run --detach --rm --pull=never --name "$container" \
    --publish 127.0.0.1::5432 \
    --secret "$secret,type=mount,target=pg-password,mode=0444" \
    --tmpfs /var/lib/postgresql/data:rw,size=256m \
    --env POSTGRES_USER=daphne_pilot --env POSTGRES_DB=daphne_pilot \
    --env POSTGRES_PASSWORD_FILE=/run/secrets/pg-password \
    "$image" >/dev/null
container_started=1
address="$(podman port "$container" 5432/tcp)"
[[ "$address" =~ ^127\.0\.0\.1:[0-9]{1,5}$ ]]
password="$(<"$runtime/db-password")"
export MEZZ_DATABASE_URL="postgresql+psycopg://daphne_pilot:$password@$address/daphne_pilot"
unset password
export MEZZ_EVIDENCE_DIR="$runtime/evidence"

"$python" - <<'PY'
import os
import time

import psycopg

url = os.environ["MEZZ_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
for _ in range(45):
    try:
        with psycopg.connect(url, connect_timeout=1) as db:
            db.execute("SELECT 1")
        break
    except psycopg.OperationalError:
        time.sleep(1)
else:
    raise SystemExit("PostgreSQL de prueba no quedó disponible.")
PY
"$python" -m app.central
"$python" -m uvicorn app.central:create_app --factory --host 127.0.0.1 --port "$web_port" \
    --no-access-log > "$runtime/central.log" 2>&1 &
server_pid=$!

ready=0
for _ in {1..30}; do
    if ! kill -0 "$server_pid" 2>/dev/null; then
        cat "$runtime/central.log" >&2
        exit 1
    fi
    if curl --fail --silent --max-time 1 --noproxy '*' "http://127.0.0.1:$web_port/healthz" >/dev/null; then
        printf 'CENTRAL_READY %s %s\n' "$(hostname -s)" "$web_port"
        ready=1
        break
    fi
    sleep 1
done
if (( ! ready )); then
    cat "$runtime/central.log" >&2
    exit 1
fi

if [[ "${1:-}" == --stdin ]]; then
    read -r _ || true
else
    wait "$server_pid"
fi
