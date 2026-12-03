#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."

dir=measurements/partition-lookup
BUCKET=11688
EVENT_TYPE=UPDATE_PRODUCT
PAYLOAD_BYTES="${PAYLOAD_BYTES:-0}"
SAMPLES="${SAMPLES:-500}"
WARMUP="${WARMUP:-100}"
CLUSTER_WARMUP="${CLUSTER_WARMUP:-1500}"

read -r -a SIZES <<< "${SIZES:-100 500 1000 5000 10000 50000 100000 200000 300000}"

run_python() {
  if docker compose ps --status running --services | grep -qx backend; then
    docker compose exec -T \
      -e CASSANDRA__KEYSPACE=store \
      -e CASSANDRA__CONSISTENCY_LEVEL=QUORUM \
      backend /app/.venv/bin/python - "$@" < "$dir/measure.py"
  else
    docker compose run --rm --no-deps -T \
      -e CASSANDRA__KEYSPACE=store \
      -e CASSANDRA__CONSISTENCY_LEVEL=QUORUM \
      backend /app/.venv/bin/python - "$@" < "$dir/measure.py"
  fi
}

flush_and_compact() {
  for node in cassandra1 cassandra2 cassandra3; do
    docker compose exec -T "$node" nodetool flush store events_by_type
    docker compose exec -T "$node" nodetool compact store events_by_type
  done
}

invalidate_caches() {
  for node in cassandra1 cassandra2 cassandra3; do
    docker compose exec -T "$node" nodetool invalidatekeycache >/dev/null
    docker compose exec -T "$node" nodetool invalidaterowcache >/dev/null
  done
}

partition_stats() {
  docker compose exec -T cassandra1 sh -c \
    '/opt/cassandra/tools/bin/sstablepartitions --csv --min-rows 1 /var/lib/cassandra/data/store/events_by_type-*' |
    awk -F, -v ev="$EVENT_TYPE" -v b="$BUCKET" '
      FNR == 1 { next }
      {
        split($1, key, ":")
        gsub(/"/, "", key[1])
        gsub(/"/, "", key[2])
        if (key[1] == ev && key[2] == b) {
          rows += $6
          bytes += $5
        }
      }
      END { print rows + 0 "," bytes + 0 }
    '
}

echo "[run] Clearing partition ($EVENT_TYPE, $BUCKET)..." >&2
run_python clear
flush_and_compact

out="$dir/results.csv"
echo "rows,size_bytes,attempts,found,errors,median_ms,mean_ms,p95_ms" > "$out"

prev=0
warmed=0
for size in "${SIZES[@]}"; do
  echo "[run] Growing partition ($EVENT_TYPE, $BUCKET): $prev -> $size rows..." >&2
  run_python grow --start "$prev" --end "$size" --payload-bytes "$PAYLOAD_BYTES"
  flush_and_compact

  stats="$(partition_stats)"
  actual_rows="${stats%,*}"
  size_bytes="${stats#*,}"
  if [[ "$actual_rows" != "$size" ]]; then
    echo "Expected $size rows in SSTable for ($EVENT_TYPE, $BUCKET), got $actual_rows" >&2
    exit 1
  fi

  if [[ "$warmed" == "0" && "$CLUSTER_WARMUP" -gt 0 ]]; then
    echo "[run] Cluster JVM warmup ($CLUSTER_WARMUP QUORUM lookups on $size rows)..." >&2
    run_python bench --size "$size" --samples "$CLUSTER_WARMUP" --warmup 0 >/dev/null
    warmed=1
  fi

  invalidate_caches
  echo "[run] Benchmarking $size rows ($size_bytes bytes, CL=QUORUM, warmup=$WARMUP, samples=$SAMPLES)..." >&2
  bench_line="$(run_python bench --size "$size" --samples "$SAMPLES" --warmup "$WARMUP")"
  echo "${actual_rows},${size_bytes},${bench_line}" >> "$out"

  prev="$size"
done

echo "$out"
