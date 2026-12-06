#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."

dir=measurements/data-skew
ROWS="${ROWS:-30000}"
PARTITIONS="${PARTITIONS:-600}"
WORKERS="${WORKERS:-4}"
CLIENTS="${CLIENTS:-96}"
WARMUP_READS="${WARMUP_READS:-10000}"
READS="${READS:-30000}"
ROUNDS="${ROUNDS:-5}"
CPU_PERIOD="${CPU_PERIOD:-10000}"
CPU_QUOTA="${CPU_QUOTA:-2500}"
KEEP_KEYSPACE="${KEEP_KEYSPACE:-0}"

read -r -a HOT_LEVELS <<< "${HOT_LEVELS:-0 20 40 60 80 100}"
TOTAL_CPUS="$(docker info --format '{{.NCPU}}')"
ALL_CPUS="0-$((TOTAL_CPUS - 1))"

run_python() {
  if docker compose ps --status running --services | grep -qx backend; then
    docker compose exec -T \
      -e CASSANDRA__KEYSPACE=store \
      -e CASSANDRA__CONSISTENCY_LEVEL=ONE \
      backend /app/.venv/bin/python - "$@" < "$dir/measure.py"
  else
    docker compose run --rm --no-deps -T \
      -e CASSANDRA__KEYSPACE=store \
      -e CASSANDRA__CONSISTENCY_LEVEL=ONE \
      backend /app/.venv/bin/python - "$@" < "$dir/measure.py"
  fi
}

pin_cassandra_cpus() {
  docker update --cpuset-cpus 1 --cpu-period "$CPU_PERIOD" --cpu-quota "$CPU_QUOTA" cassandra1 >/dev/null
  docker update --cpuset-cpus 2 --cpu-period "$CPU_PERIOD" --cpu-quota "$CPU_QUOTA" cassandra2 >/dev/null
  docker update --cpuset-cpus 3 --cpu-period "$CPU_PERIOD" --cpu-quota "$CPU_QUOTA" cassandra3 >/dev/null
}

restore_cassandra_cpus() {
  docker update --cpuset-cpus "$ALL_CPUS" --cpu-period "$CPU_PERIOD" --cpu-quota -1 cassandra1 cassandra2 cassandra3 >/dev/null
}

tmp_dir="$(mktemp -d)"
cleanup() {
  rm -rf "$tmp_dir"
  echo "[cleanup] Restoring unlimited CPUs ($ALL_CPUS) on cassandra1..3..." >&2
  restore_cassandra_cpus || true
  if [[ "$KEEP_KEYSPACE" != "1" ]]; then
    echo "[cleanup] Dropping temporary keyspace skew_lab..." >&2
    run_python teardown >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

flush_and_compact_keyspace() {
  for node in cassandra1 cassandra2 cassandra3; do
    (
      docker compose exec -T "$node" nodetool flush skew_lab
      docker compose exec -T "$node" nodetool compact skew_lab
    ) &
  done
  wait
}

snapshot_keyspace_stats() {
  local prefix="$1"
  for node in cassandra1 cassandra2 cassandra3; do
    docker compose exec -T "$node" nodetool tablestats skew_lab | awk -F: '
      /^[[:space:]]*Table:/ {
        gsub(/[[:space:]]/, "", $2)
        tbl = $2
      }
      /Space used \(live\)/ {
        gsub(/[[:space:]]/, "", $2)
        bytes[tbl] = $2 + 0
      }
      /Local read count/ {
        gsub(/[[:space:]]/, "", $2)
        reads[tbl] = $2 + 0
      }
      END {
        for (t in bytes) {
          print t "," (bytes[t] + 0) "," (reads[t] + 0)
        }
      }
    ' > "${tmp_dir}/${prefix}_${node}.csv" &
  done
  wait
}

stat_field() {
  local file="$1"
  local table="$2"
  local col="$3"
  awk -F, -v t="$table" -v c="$col" '$1 == t { print $c }' "$file"
}

# Ensure unlimited CPUs during Step 1 (seeding + compaction).
restore_cassandra_cpus

# Step 1: Write data for all skew levels and compact SSTables on all 3 nodes.
echo "[step 1/3] Seeding $ROWS rows ($PARTITIONS cold partitions) for hot_pct levels: ${HOT_LEVELS[*]}..." >&2
run_python seed --hot-levels "${HOT_LEVELS[@]}" --rows "$ROWS" --partitions "$PARTITIONS"
echo "[step 1/3] Flushing and compacting skew_lab on cassandra1..3..." >&2
flush_and_compact_keyspace

# Pin each Cassandra node to a dedicated core (1, 2, 3) with fine-grained 10ms CFS period.
echo "[limit] Pinning cassandra1..3 to cores 1, 2, 3 (quota=${CPU_QUOTA}/${CPU_PERIOD} us per node)..." >&2
pin_cassandra_cpus

# Step 2: Warm up reads across all skew levels.
echo "[step 2/3] Warming up reads ($WARMUP_READS random reads/table, workers=$WORKERS, clients=$CLIENTS)..." >&2
run_python warmup \
  --hot-levels "${HOT_LEVELS[@]}" \
  --rows "$ROWS" \
  --partitions "$PARTITIONS" \
  --workers "$WORKERS" \
  --clients "$CLIENTS" \
  --reads "$WARMUP_READS"

# Snapshot local read counts right after warmup (1 parallel nodetool call per node).
snapshot_keyspace_stats before

# Step 3: Measure random reads across all skew levels in interleaved rounds.
echo "[step 3/3] Measuring $READS random reads/level ($ROUNDS rounds, workers=$WORKERS, clients=$CLIENTS, quota=${CPU_QUOTA}/${CPU_PERIOD})..." >&2
run_python read \
  --hot-levels "${HOT_LEVELS[@]}" \
  --rows "$ROWS" \
  --partitions "$PARTITIONS" \
  --workers "$WORKERS" \
  --clients "$CLIENTS" \
  --reads "$READS" \
  --rounds "$ROUNDS" > "${tmp_dir}/read.csv"

# Restore unlimited CPU before final stats snapshot so nodetool finishes quickly.
restore_cassandra_cpus
snapshot_keyspace_stats after

out="$dir/results.csv"
echo "hot_pct,c1_bytes,c2_bytes,c3_bytes,c1_reads,c2_reads,c3_reads,read_ops_s,read_median_ms,read_p95_ms" > "$out"

for hot_pct in "${HOT_LEVELS[@]}"; do
  table="events_hot_${hot_pct}"
  b1="$(stat_field "${tmp_dir}/after_cassandra1.csv" "$table" 2)"
  b2="$(stat_field "${tmp_dir}/after_cassandra2.csv" "$table" 2)"
  b3="$(stat_field "${tmp_dir}/after_cassandra3.csv" "$table" 2)"

  r1_before="$(stat_field "${tmp_dir}/before_cassandra1.csv" "$table" 3)"
  r2_before="$(stat_field "${tmp_dir}/before_cassandra2.csv" "$table" 3)"
  r3_before="$(stat_field "${tmp_dir}/before_cassandra3.csv" "$table" 3)"

  r1_after="$(stat_field "${tmp_dir}/after_cassandra1.csv" "$table" 3)"
  r2_after="$(stat_field "${tmp_dir}/after_cassandra2.csv" "$table" 3)"
  r3_after="$(stat_field "${tmp_dir}/after_cassandra3.csv" "$table" 3)"

  r1=$((r1_after - r1_before))
  r2=$((r2_after - r2_before))
  r3=$((r3_after - r3_before))

  metrics="$(awk -F, -v h="$hot_pct" '$1 == h { print $2 "," $3 "," $4 }' "${tmp_dir}/read.csv")"
  echo "${hot_pct},${b1},${b2},${b3},${r1},${r2},${r3},${metrics}" >> "$out"
done

echo "$out"
