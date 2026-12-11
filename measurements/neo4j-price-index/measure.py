"""Замер запроса рекомендуемых товаров с диапазоном цен."""

import argparse
import csv
import json
import os
import platform
from collections.abc import Iterator
from decimal import Decimal
from math import ceil
from pathlib import Path
from statistics import median
from time import perf_counter_ns, sleep
from typing import Any
from urllib.parse import urlparse

from application.product.dto import ProductFilterDto
from infrastructure.persistence.neo4j.recommendation_repository import (
    build_user_recommendations_query,
)
from neo4j import GraphDatabase, Session
from neo4j.exceptions import ServiceUnavailable

DIRECTORY = Path(__file__).resolve().parent
CREATE_INDEX = "CREATE RANGE INDEX product_price FOR (p:Product) ON (p.price)"
SHARES = (1, 10)
LIMIT = 20


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--products", type=int, nargs="+", default=[1000, 10000, 50000])
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--runs", type=int, default=30)
    parser.add_argument("--output", type=Path, default=DIRECTORY / "results")
    args = parser.parse_args()
    if any(size < 1000 or size % 100 for size in args.products):
        parser.error("--products: размеры должны быть кратны 100 и не меньше 1000")
    if args.warmup < 0 or args.runs < 1:
        parser.error("--warmup должен быть неотрицательным, --runs положительным")
    return args


def operators(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("children", []):
        yield from operators(child)


def measure(
    session: Session, size: int, share: int, warmup: int, runs: int, indexed: bool
) -> tuple[dict, list[dict], dict, list[tuple]]:
    min_price = size // 2
    candidates = size * share // 100
    max_price = min_price + candidates - 1
    query, parameters = build_user_recommendations_query(
        ProductFilterDto(min_price=Decimal(min_price), max_price=Decimal(max_price))
    )
    parameters.update(user_id="benchmark-user", offset=0, limit=LIMIT)

    for _ in range(warmup):
        session.run(query, parameters).consume()
    timings = []
    for _ in range(runs):
        started = perf_counter_ns()
        session.run(query, parameters).consume()
        timings.append((perf_counter_ns() - started) / 1_000_000)

    result = session.run("PROFILE " + query, parameters)
    page = [(row["product_id"], row["score"]) for row in result]
    plan = result.consume().profile
    steps = list(operators(plan))
    access = next(
        step
        for step in steps
        if "p:Product" in step["args"].get("Details", "")
        and any(
            kind in step["operatorType"] for kind in ("NodeByLabelScan", "NodeIndex")
        )
    )
    in_range = range(min_price, max_price + 1)
    if len(page) != min(LIMIT, candidates) or len(
        {product for product, _ in page}
    ) != len(page):
        raise RuntimeError(f"Некорректный размер страницы: {page}")
    if any(
        int(product.removeprefix("product-")) not in in_range for product, _ in page
    ):
        raise RuntimeError(f"Товар за пределами диапазона цен: {page}")
    expected_scores = [
        (f"product-{min_price + offset}", score)
        for offset, score in ((2, 1.0), (1, 0.5), (3, 0.1))
    ]
    if page[:3] != expected_scores:
        raise RuntimeError(
            f"Три сигнала рекомендаций дали неожиданный результат: {page[:3]}"
        )
    if access["rows"] != (size if "Scan" in access["operatorType"] else candidates):
        raise RuntimeError(f"Неожиданное количество строк оператора: {access}")

    group = {
        "products": size,
        "range_pct": share,
        "mode": "with_index" if indexed else "without_index",
    }
    summary = {
        **group,
        "eligible_products": candidates,
        "runs": runs,
        "median_ms": round(median(timings), 3),
        "p95_ms": round(sorted(timings)[ceil(runs * 0.95) - 1], 3),
        "access_operator": access["operatorType"].split("@")[0],
        "access_rows": access["rows"],
        "db_hits": sum(step.get("dbHits", 0) for step in steps),
        "expand_rows": sum(
            step["rows"] for step in steps if "Expand(" in step["operatorType"]
        ),
        "returned_products": len(page),
    }
    samples = [
        {**group, "run": index, "latency_ms": round(ms, 3)}
        for index, ms in enumerate(timings, 1)
    ]
    return summary, samples, {**group, "parameters": parameters, "plan": plan}, page


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    args = parse_args()
    uri = os.environ.get("BENCHMARK_URI", "")
    if urlparse(uri).hostname != "127.0.0.1" or not os.environ.get(
        "BENCHMARK_PASSWORD"
    ):
        raise SystemExit("Запустите run.sh для создания отдельной тестовой базы.")

    seed = (DIRECTORY / "seed.cypher").read_text(encoding="utf-8")
    signals = (DIRECTORY / "signals.cypher").read_text(encoding="utf-8")
    results, samples, profiles = [], [], []
    with GraphDatabase.driver(
        uri, auth=("neo4j", os.environ["BENCHMARK_PASSWORD"]), connection_timeout=2
    ) as driver:
        for attempt in range(60):
            try:
                driver.verify_connectivity()
                break
            except ServiceUnavailable:
                if attempt == 59:
                    raise
                sleep(1)
        with driver.session(database="neo4j") as session:
            if session.run("MATCH (n) RETURN count(n) AS total").single(strict=True)[
                "total"
            ]:
                raise SystemExit("Для эксперимента требуется пустая база Neo4j.")
            server = session.run(
                "CALL dbms.components() YIELD versions, edition RETURN versions, edition"
            ).single(strict=True)
            schema = DIRECTORY.parent.parent / "backend/scripts/init_neo4j.cypher"
            for statement in schema.read_text(encoding="utf-8").split(";"):
                if statement.strip().startswith("CREATE CONSTRAINT"):
                    session.run(statement).consume()
            for size in args.products:
                session.run("DROP INDEX product_price IF EXISTS").consume()
                session.run("MATCH (n) DETACH DELETE n").consume()
                session.run(seed, products=size).consume()
                session.run(signals, middle=size // 2).consume()
                baseline = {}
                for indexed in (False, True):
                    if indexed:
                        session.run(CREATE_INDEX).consume()
                        session.run("CALL db.awaitIndexes(60)").consume()
                    for share in SHARES:
                        summary, group_samples, profile, page = measure(
                            session, size, share, args.warmup, args.runs, indexed
                        )
                        if indexed and baseline[share] != page:
                            raise RuntimeError(
                                "Индекс изменил состав или порядок результата"
                            )
                        baseline[share] = page
                        results.append(summary)
                        samples.extend(group_samples)
                        profiles.append(profile)
                        print(summary, flush=True)

    args.output.mkdir(parents=True, exist_ok=True)
    write_csv(args.output / "summary.csv", results)
    write_csv(args.output / "latency.csv", samples)
    query, _ = build_user_recommendations_query(
        ProductFilterDto(min_price=Decimal(0), max_price=Decimal(1))
    )
    metadata = {
        "neo4j": dict(server),
        "image_id": os.environ.get("BENCHMARK_IMAGE"),
        "client_platform": platform.platform(),
        "python": platform.python_version(),
        "warmup": args.warmup,
        "runs": args.runs,
        "query": query.strip(),
        "profiles": profiles,
    }
    (args.output / "profiles.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
