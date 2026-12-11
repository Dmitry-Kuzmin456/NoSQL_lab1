#!/usr/bin/env bash
set -euo pipefail

directory="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
backend="$(cd "$directory/../../backend" && pwd)"
image="${NEO4J_IMAGE:-neo4j:5.26-community}"
password="$(python3 -c 'import secrets; print(secrets.token_hex(18))')"

if [[ -x "$backend/.venv/bin/python" ]]; then
    python_command=("$backend/.venv/bin/python")
else
    python_command=(uv run --locked --project "$backend" python)
fi

container_id="$(docker run --rm -d \
    --cpus=2 --memory=2g \
    -p 127.0.0.1::7687 \
    -e "NEO4J_AUTH=neo4j/$password" \
    -e 'NEO4J_PLUGINS=["graph-data-science"]' \
    -e 'NEO4J_dbms_security_procedures_unrestricted=gds.*' \
    -e NEO4J_server_memory_heap_initial__size=256m \
    -e NEO4J_server_memory_heap_max__size=512m \
    -e NEO4J_server_memory_pagecache_size=128m \
    "$image")"
trap 'docker stop --time 15 "$container_id" >/dev/null' EXIT

port="$(docker port "$container_id" 7687/tcp | cut -d: -f2)"
PYTHONPATH="$backend/src${PYTHONPATH:+:$PYTHONPATH}" \
BENCHMARK_URI="bolt://127.0.0.1:$port" \
BENCHMARK_PASSWORD="$password" \
BENCHMARK_IMAGE="$(docker inspect --format '{{.Image}}' "$container_id")" \
    "${python_command[@]}" "$directory/measure.py" "$@"
