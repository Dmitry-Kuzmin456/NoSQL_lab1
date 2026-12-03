"""Measure single-row random read throughput and latency vs. partition skew (hot_pct) with RF=1."""

import argparse
import csv
import hashlib
import multiprocessing as mp
import os
import random
import sys
from datetime import UTC, datetime, timedelta
from math import ceil
from statistics import median
from threading import BoundedSemaphore, Event, Lock
from time import perf_counter
from uuid import UUID

from cassandra import ConsistencyLevel
from cassandra.concurrent import execute_concurrent_with_args
from cassandra.util import uuid_from_time
from infrastructure.persistence.cassandra.connection import get_cassandra_session

KEYSPACE = "skew_lab"
DAY = 86_400
BASE_DATE = datetime(2003, 1, 1, 0, 0, 0, tzinfo=UTC)
TEST_ID = UUID("00000000-0000-4000-8000-000000000002")
DEFAULT_HOT_LEVELS = (0, 20, 40, 60, 80, 100)
EVENT_TYPES = (
    "UPDATE_PRODUCT",
    "CREATE_PRODUCT",
    "DELETE_PRODUCT",
    "RESERVE_STOCK",
    "RESTORE_STOCK",
    "UPLOAD_ATTACHMENT",
    "UPDATE_ATTACHMENT",
    "DELETE_ATTACHMENT",
    "ASSIGN_PRODUCT_CATEGORY",
    "REMOVE_PRODUCT_CATEGORY",
)

TABLE_DDL = """
CREATE TABLE {keyspace}.{table} (
    event_type text,
    bucket bigint,
    event_id timeuuid,
    entity_type text,
    entity_id uuid,
    user_id uuid,
    timestamp timestamp,
    details text,
    PRIMARY KEY ((event_type, bucket), event_id)
) WITH CLUSTERING ORDER BY (event_id DESC)
"""

# Per-worker state initialized inside forked worker processes.
_WORKER_SESSION = None
_WORKER_STMTS: dict[int, object] = {}


def table_name_for(hot_pct: int) -> str:
    return f"events_hot_{hot_pct}"


def row_identity(
    hot_pct: int, row_idx: int, total_rows: int, cold_partitions: int
) -> tuple[str, int, UUID, datetime]:
    """Deterministically compute (event_type, bucket, event_id, timestamp) for row_idx.

    Rows [0, hot_rows) go to one hot partition (day_offset=0).
    Rows [hot_rows, total_rows) spread evenly across cold_partitions (day_offset >= 1).
    """
    hot_rows = (total_rows * hot_pct) // 100
    if row_idx < hot_rows:
        event_type = EVENT_TYPES[0]
        day_start = BASE_DATE
        local_idx = row_idx
    else:
        cold_idx = row_idx - hot_rows
        part_idx = cold_idx % cold_partitions
        event_type = EVENT_TYPES[part_idx % len(EVENT_TYPES)]
        day_offset = 1 + (part_idx // len(EVENT_TYPES))
        day_start = BASE_DATE + timedelta(days=day_offset)
        local_idx = cold_idx // cold_partitions

    bucket = int(day_start.timestamp()) // DAY
    ts = day_start + timedelta(microseconds=local_idx)
    eid = uuid_from_time(ts, node=2, clock_seq=1)
    return event_type, bucket, eid, ts


def make_details(row_idx: int) -> str:
    """Create incompressible ~160-byte JSON details so SSTable sizes are realistic."""
    h1 = hashlib.sha256(f"a-{row_idx}".encode()).hexdigest()
    h2 = hashlib.sha256(f"b-{row_idx}".encode()).hexdigest()
    return f'{{"idx":{row_idx},"d1":"{h1}","d2":"{h2}"}}'


def pin_client_cpus() -> None:
    """Pin client worker to CPUs >= 4 so core 0 (kernel/net) and cores 1..3 (cassandra) stay isolated."""
    if not hasattr(os, "sched_setaffinity"):
        return
    avail = sorted(os.sched_getaffinity(0))
    client_cpus = {c for c in avail if c >= 4}
    if client_cpus:
        os.sched_setaffinity(0, client_cpus)


def _init_worker(hot_levels: list[int]) -> None:
    global _WORKER_SESSION, _WORKER_STMTS
    pin_client_cpus()
    session = get_cassandra_session()
    session.set_keyspace(KEYSPACE)
    stmts = {}
    for hot_pct in hot_levels:
        table = table_name_for(hot_pct)
        stmt = session.prepare(
            f"SELECT event_type, bucket, event_id, entity_type, entity_id, user_id, timestamp, details "
            f"FROM {KEYSPACE}.{table} "
            "WHERE event_type = ? AND bucket = ? AND event_id = ?"
        )
        stmt.consistency_level = ConsistencyLevel.ONE
        stmts[hot_pct] = stmt
    _WORKER_SESSION = session
    _WORKER_STMTS = stmts


def _shutdown_worker(_: int) -> None:
    global _WORKER_SESSION
    if _WORKER_SESSION is not None:
        _WORKER_SESSION.cluster.shutdown()
        _WORKER_SESSION = None


def _run_async_batch(
    args: tuple[int, int, int, int, int, int, bool],
) -> tuple[list[float], int]:
    """Execute a batch of random single-row point reads asynchronously in a worker process."""
    hot_pct, rows, cold_partitions, count, in_flight, seed, record_times = args
    session = _WORKER_SESSION
    stmt = _WORKER_STMTS[hot_pct]
    assert session is not None

    rng = random.Random(seed)
    keys = [
        row_identity(hot_pct, rng.randrange(rows), rows, cold_partitions)[:3]
        for _ in range(count)
    ]

    sem = BoundedSemaphore(in_flight)
    lock = Lock()
    done = Event()
    times: list[float] = []
    errors = 0
    remaining = count

    def on_ok(result_rows, t0: float, expected_eid: UUID) -> None:
        nonlocal errors, remaining
        elapsed_ms = (perf_counter() - t0) * 1000.0
        ok = bool(result_rows) and result_rows[0].event_id == expected_eid
        with lock:
            if ok:
                if record_times:
                    times.append(elapsed_ms)
            else:
                errors += 1
            remaining -= 1
            if remaining == 0:
                done.set()
        sem.release()

    def on_err(_exc) -> None:
        nonlocal errors, remaining
        with lock:
            errors += 1
            remaining -= 1
            if remaining == 0:
                done.set()
        sem.release()

    for key in keys:
        sem.acquire()
        t0 = perf_counter()
        future = session.execute_async(stmt, key)
        future.add_callbacks(
            callback=on_ok,
            callback_args=(t0, key[2]),
            errback=on_err,
        )

    done.wait()
    return times, errors


def run_seed(
    hot_levels: list[int], rows: int, cold_partitions: int, concurrency: int
) -> None:
    """Step 1: create RF=1 keyspace/tables and populate all skew levels."""
    session = get_cassandra_session()
    try:
        session.execute(f"DROP KEYSPACE IF EXISTS {KEYSPACE}", timeout=60.0)
        session.execute(
            f"CREATE KEYSPACE {KEYSPACE} "
            "WITH replication = {'class': 'NetworkTopologyStrategy', 'datacenter1': 1} "
            "AND durable_writes = true",
            timeout=60.0,
        )
        for hot_pct in hot_levels:
            session.execute(
                TABLE_DDL.format(keyspace=KEYSPACE, table=table_name_for(hot_pct)),
                timeout=60.0,
            )
        session.set_keyspace(KEYSPACE)

        for hot_pct in hot_levels:
            table = table_name_for(hot_pct)
            insert_stmt = session.prepare(
                f"INSERT INTO {KEYSPACE}.{table} "
                "(event_type, bucket, event_id, entity_type, entity_id, user_id, timestamp, details) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            )
            insert_stmt.consistency_level = ConsistencyLevel.ONE

            def row_params(_hot_pct: int = hot_pct):
                for i in range(rows):
                    ev, bucket, eid, ts = row_identity(
                        _hot_pct, i, rows, cold_partitions
                    )
                    yield (ev, bucket, eid, "PRODUCT", TEST_ID, TEST_ID, ts, make_details(i))

            started = perf_counter()
            results = execute_concurrent_with_args(
                session,
                insert_stmt,
                row_params(),
                concurrency=concurrency,
                results_generator=True,
                raise_on_first_error=True,
            )
            inserted = 0
            for success, result in results:
                if not success:
                    raise result
                inserted += 1
            elapsed = perf_counter() - started
            print(
                f"[step 1: seed hot={hot_pct}%] inserted {inserted} rows in {elapsed:.2f}s",
                file=sys.stderr,
            )
    finally:
        session.cluster.shutdown()


def run_warmup(
    hot_levels: list[int],
    rows: int,
    cold_partitions: int,
    workers: int,
    clients: int,
    reads: int,
) -> None:
    """Step 2: warm up reads across all skew-level tables using worker processes."""
    if reads % workers != 0 or clients % workers != 0:
        raise ValueError("reads and clients must be divisible by workers")
    per_worker_reads = reads // workers
    per_worker_inflight = clients // workers

    ctx = mp.get_context("fork")
    with ctx.Pool(
        processes=workers, initializer=_init_worker, initargs=(hot_levels,)
    ) as pool:
        try:
            for hot_pct in hot_levels:
                tasks = [
                    (
                        hot_pct,
                        rows,
                        cold_partitions,
                        per_worker_reads,
                        per_worker_inflight,
                        777 + hot_pct * 100 + w,
                        False,
                    )
                    for w in range(workers)
                ]
                started = perf_counter()
                results = pool.map(_run_async_batch, tasks)
                elapsed = perf_counter() - started
                errors = sum(err for _, err in results)
                if errors:
                    raise RuntimeError(
                        f"Warmup lookup failed for hot={hot_pct}%: {errors} errors"
                    )
                print(
                    f"[step 2: warmup hot={hot_pct}%] {reads} random reads in {elapsed:.2f}s",
                    file=sys.stderr,
                )
        finally:
            pool.map(_shutdown_worker, range(workers))


def run_read(
    hot_levels: list[int],
    rows: int,
    cold_partitions: int,
    workers: int,
    clients: int,
    reads: int,
    rounds: int,
) -> None:
    """Step 3: measure concurrent random reads across all skew levels in interleaved rounds."""
    if reads % (rounds * workers) != 0 or clients % workers != 0:
        raise ValueError(
            f"reads ({reads}) must be divisible by rounds*workers ({rounds * workers}) "
            f"and clients ({clients}) by workers ({workers})"
        )
    per_worker_round = reads // (rounds * workers)
    per_worker_inflight = clients // workers

    round_ops: dict[int, list[float]] = {h: [] for h in hot_levels}
    round_med: dict[int, list[float]] = {h: [] for h in hot_levels}
    round_p95: dict[int, list[float]] = {h: [] for h in hot_levels}

    ctx = mp.get_context("fork")
    with ctx.Pool(
        processes=workers, initializer=_init_worker, initargs=(hot_levels,)
    ) as pool:
        try:
            for r in range(rounds):
                order = list(hot_levels) if r % 2 == 0 else list(reversed(hot_levels))
                print(f"[step 3: round {r + 1}/{rounds}]", file=sys.stderr)
                for hot_pct in order:
                    tasks = [
                        (
                            hot_pct,
                            rows,
                            cold_partitions,
                            per_worker_round,
                            per_worker_inflight,
                            42 + hot_pct * 1000 + r * 100 + w,
                            True,
                        )
                        for w in range(workers)
                    ]
                    started = perf_counter()
                    results = pool.map(_run_async_batch, tasks)
                    round_elapsed = perf_counter() - started

                    errors = sum(err for _, err in results)
                    if errors:
                        raise RuntimeError(
                            f"Read errors for hot={hot_pct}% round {r + 1}: {errors}"
                        )
                    times: list[float] = []
                    for worker_times, _ in results:
                        times.extend(worker_times)
                    times.sort()
                    ops = len(times) / round_elapsed
                    med = median(times)
                    p95 = times[ceil(0.95 * len(times)) - 1]
                    round_ops[hot_pct].append(ops)
                    round_med[hot_pct].append(med)
                    round_p95[hot_pct].append(p95)
                    print(
                        f"  hot={hot_pct}%: {ops:.0f} ops/s ({round_elapsed:.2f}s, "
                        f"med={med:.2f}ms, p95={p95:.2f}ms)",
                        file=sys.stderr,
                    )
        finally:
            pool.map(_shutdown_worker, range(workers))

    output = csv.writer(sys.stdout, lineterminator="\n")
    for hot_pct in hot_levels:
        ops_s = median(round_ops[hot_pct])
        med = median(round_med[hot_pct])
        p95 = median(round_p95[hot_pct])
        print(
            f"[step 3: read hot={hot_pct}%] median of {rounds} rounds ({reads} reads): "
            f"{ops_s:.1f} ops/s, med={med:.3f}ms, p95={p95:.3f}ms",
            file=sys.stderr,
        )
        output.writerow([
            hot_pct,
            round(ops_s, 2),
            round(med, 3),
            round(p95, 3),
        ])


def run_teardown() -> None:
    """Drop the temporary RF=1 keyspace."""
    session = get_cassandra_session()
    try:
        session.execute(f"DROP KEYSPACE IF EXISTS {KEYSPACE}", timeout=60.0)
    finally:
        session.cluster.shutdown()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    seed_p = sub.add_parser("seed", help="Step 1: create RF=1 tables and write data")
    seed_p.add_argument(
        "--hot-levels", type=int, nargs="+", default=list(DEFAULT_HOT_LEVELS)
    )
    seed_p.add_argument("--rows", type=int, default=30_000)
    seed_p.add_argument("--partitions", type=int, default=600)
    seed_p.add_argument("--concurrency", type=int, default=64)

    warm_p = sub.add_parser("warmup", help="Step 2: warm up reads on all tables")
    warm_p.add_argument(
        "--hot-levels", type=int, nargs="+", default=list(DEFAULT_HOT_LEVELS)
    )
    warm_p.add_argument("--rows", type=int, default=30_000)
    warm_p.add_argument("--partitions", type=int, default=600)
    warm_p.add_argument("--workers", type=int, default=4)
    warm_p.add_argument("--clients", type=int, default=64)
    warm_p.add_argument("--reads", type=int, default=12_000)

    read_p = sub.add_parser(
        "read", help="Step 3: benchmark random reads in interleaved rounds"
    )
    read_p.add_argument(
        "--hot-levels", type=int, nargs="+", default=list(DEFAULT_HOT_LEVELS)
    )
    read_p.add_argument("--rows", type=int, default=30_000)
    read_p.add_argument("--partitions", type=int, default=600)
    read_p.add_argument("--workers", type=int, default=4)
    read_p.add_argument("--clients", type=int, default=64)
    read_p.add_argument("--reads", type=int, default=32_000)
    read_p.add_argument("--rounds", type=int, default=4)

    sub.add_parser("teardown", help="Drop temporary RF=1 keyspace")

    return parser.parse_args(argv)


def main() -> None:
    args = parse_args(sys.argv[1:])
    if args.command == "seed":
        run_seed(args.hot_levels, args.rows, args.partitions, args.concurrency)
    elif args.command == "warmup":
        run_warmup(
            args.hot_levels,
            args.rows,
            args.partitions,
            args.workers,
            args.clients,
            args.reads,
        )
    elif args.command == "read":
        run_read(
            args.hot_levels,
            args.rows,
            args.partitions,
            args.workers,
            args.clients,
            args.reads,
            args.rounds,
        )
    elif args.command == "teardown":
        run_teardown()


if __name__ == "__main__":
    main()
