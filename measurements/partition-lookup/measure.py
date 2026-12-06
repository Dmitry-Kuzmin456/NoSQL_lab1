"""Grow a single partition and measure random clustering-key lookups at QUORUM."""

import argparse
import csv
import random
import sys
from datetime import UTC, datetime, timedelta
from math import ceil
from statistics import mean, median
from time import perf_counter
from uuid import UUID

from cassandra import ConsistencyLevel, DriverException
from cassandra.cluster import NoHostAvailable
from cassandra.concurrent import execute_concurrent_with_args
from cassandra.util import uuid_from_time
from infrastructure.persistence.cassandra.connection import get_cassandra_session

EVENT_TYPE = "UPDATE_PRODUCT"
DAY = 86_400
BASE_DATE = datetime(2002, 1, 1, 0, 0, 0, tzinfo=UTC)
BUCKET = int(BASE_DATE.timestamp()) // DAY
TEST_ID = UUID("00000000-0000-4000-8000-000000000001")


def event_id_for(index: int) -> tuple[datetime, UUID]:
    """Deterministically generate (timestamp, timeuuid) for row index inside the partition."""
    ts = BASE_DATE + timedelta(microseconds=index)
    return ts, uuid_from_time(ts, node=1, clock_seq=1)


def build_payload(payload_bytes: int) -> str:
    """Build JSON string payload for the details column."""
    if payload_bytes <= 0:
        return "{}"
    pad = max(0, payload_bytes - 10)
    return '{"p":"' + ("x" * pad) + '"}'


def run_clear() -> None:
    """Delete the experiment partition with ConsistencyLevel.ALL."""
    session = get_cassandra_session()
    try:
        stmt = session.prepare(
            "DELETE FROM events_by_type WHERE event_type = ? AND bucket = ?"
        )
        stmt.consistency_level = ConsistencyLevel.ALL
        session.execute(stmt, (EVENT_TYPE, BUCKET))
    finally:
        session.cluster.shutdown()


def run_grow(start: int, end: int, payload_bytes: int, concurrency: int) -> None:
    """Append rows [start, end) into the single experiment partition at QUORUM."""
    payload = build_payload(payload_bytes)
    session = get_cassandra_session()
    try:
        insert_stmt = session.prepare(
            "INSERT INTO events_by_type "
            "(event_type, bucket, event_id, entity_type, entity_id, user_id, timestamp, details) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        )
        insert_stmt.consistency_level = ConsistencyLevel.QUORUM

        def row_params():
            for i in range(start, end):
                ts, eid = event_id_for(i)
                yield (EVENT_TYPE, BUCKET, eid, "PRODUCT", TEST_ID, TEST_ID, ts, payload)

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
            f"[grow] bucket={BUCKET} +{inserted} rows -> {end} total "
            f"({elapsed:.2f}s, {inserted / elapsed:.0f} rows/s)",
            file=sys.stderr,
        )
    finally:
        session.cluster.shutdown()


def run_bench(size: int, samples: int, warmup: int) -> None:
    """Measure random point-lookup latency inside the single partition at QUORUM."""
    session = get_cassandra_session()
    try:
        select_stmt = session.prepare(
            "SELECT event_type, bucket, event_id, entity_type, entity_id, user_id, timestamp, details "
            "FROM events_by_type "
            "WHERE event_type = ? AND bucket = ? AND event_id = ?"
        )
        select_stmt.consistency_level = ConsistencyLevel.QUORUM

        warm_rng = random.Random(1000 + size)
        for _ in range(warmup):
            _, eid = event_id_for(warm_rng.randrange(size))
            row = session.execute(select_stmt, (EVENT_TYPE, BUCKET, eid)).one()
            if row is None or row.event_id != eid:
                raise RuntimeError(f"Warmup lookup failed for size={size} eid={eid}")

        rng = random.Random(42 + size)
        if size >= samples:
            indices = rng.sample(range(size), samples)
        else:
            indices = [rng.randrange(size) for _ in range(samples)]
        target_ids = [event_id_for(i)[1] for i in indices]

        times: list[float] = []
        found = 0
        errors = 0
        for eid in target_ids:
            started = perf_counter()
            try:
                row = session.execute(select_stmt, (EVENT_TYPE, BUCKET, eid)).one()
            except (DriverException, NoHostAvailable):
                errors += 1
                continue
            times.append((perf_counter() - started) * 1000)
            if row is not None and row.event_id == eid:
                found += 1

        times.sort()
        p95 = times[ceil(0.95 * len(times)) - 1] if times else ""
        output = csv.writer(sys.stdout, lineterminator="\n")
        output.writerow([
            samples,
            found,
            errors,
            round(median(times), 3) if times else "",
            round(mean(times), 3) if times else "",
            round(p95, 3) if times else "",
        ])
    finally:
        session.cluster.shutdown()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("clear", help="Delete the experiment partition")

    grow_p = sub.add_parser("grow", help="Insert rows [start, end) into the partition")
    grow_p.add_argument("--start", type=int, required=True)
    grow_p.add_argument("--end", type=int, required=True)
    grow_p.add_argument("--payload-bytes", type=int, default=0)
    grow_p.add_argument("--concurrency", type=int, default=64)

    bench_p = sub.add_parser("bench", help="Benchmark random point lookups at QUORUM")
    bench_p.add_argument("--size", type=int, required=True)
    bench_p.add_argument("--samples", type=int, default=500)
    bench_p.add_argument("--warmup", type=int, default=100)

    return parser.parse_args(argv)


def main() -> None:
    args = parse_args(sys.argv[1:])
    if args.command == "clear":
        run_clear()
    elif args.command == "grow":
        run_grow(args.start, args.end, args.payload_bytes, args.concurrency)
    elif args.command == "bench":
        run_bench(args.size, args.samples, args.warmup)


if __name__ == "__main__":
    main()
