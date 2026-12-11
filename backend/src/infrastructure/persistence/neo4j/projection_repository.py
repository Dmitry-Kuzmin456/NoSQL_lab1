from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from itertools import combinations
from typing import Any
from uuid import UUID

from neo4j import Driver, ManagedTransaction

from domain.history import OperationEvent
from domain.user import User

_UPSERT_PRODUCTS = """
UNWIND $products AS row
MERGE (product:Product {id: row.id})
SET product += row.properties
WITH product, row
CALL (product, row) {
    MATCH (product)-[link:IN_SEGMENT]->(segment:CategorySegment)
    WHERE NOT segment.id IN [item IN row.segments | item.id]
    DELETE link
    WITH segment
    WHERE NOT EXISTS { MATCH (:Product)-[:IN_SEGMENT]->(segment) }
    DELETE segment
}
UNWIND row.segments AS item
MERGE (segment:CategorySegment {id: item.id})
SET segment += item
MERGE (product)-[:IN_SEGMENT]->(segment)
"""

_UPSERT_INTERESTS = """
MATCH (user:User {id: $user_id})
CALL (user) {
    MATCH (user)-[interest:INTERESTED_IN]->(product:Product)
    WHERE NOT product.id IN [item IN $interests | item.product_id]
    DELETE interest
}
UNWIND $interests AS item
MATCH (product:Product {id: item.product_id})
MERGE (user)-[interest:INTERESTED_IN]->(product)
SET interest.in_cart = item.in_cart,
    interest.favourited = item.favourited,
    interest.purchased_count = item.purchased_count,
    interest.score = item.score
"""

_DELETE_USER = """
MATCH (user:User {id: $id})
CALL (user) {
    MATCH (user)-[:LAST_ACTION]->(:Action)-[:PREV_ACTION*0..]->(action:Action)
    WITH DISTINCT action
    DETACH DELETE action
}
DETACH DELETE user
"""

_UPSERT_ACTION = """
MERGE (action:Action {id: $id})
ON CREATE SET action.timestamp = $timestamp, action.action_type = $action_type,
              action.trace_code = $id
SET action.projected = coalesce(action.projected, false)
RETURN action.projected AS projected
"""


@dataclass(frozen=True)
class ProjectionChanges:
    event: OperationEvent
    actor: User | None
    products: list[dict[str, Any]]
    interest_user: User | None
    interests: list[dict[str, Any]]
    targets: list[str]
    checkout_products: set[UUID]
    action_weight: float
    deleted_user_id: UUID | None
    deleted_product_id: UUID | None
    renamed_category: tuple[str, str] | None


class Neo4jProjectionRepository:
    """Записывает результат обработки одного события в транзакции Neo4j."""

    def __init__(self, get_driver: Callable[[], Driver], database: str) -> None:
        self._get_driver = get_driver
        self._database = database

    def apply(self, changes: ProjectionChanges) -> None:
        with self._get_driver().session(database=self._database) as session:
            session.execute_write(self._apply, changes)

    def upsert_products(self, products: list[dict[str, Any]]) -> None:
        self._get_driver().execute_query(
            _UPSERT_PRODUCTS, products=products, database_=self._database
        )

    def _apply(
        self,
        tx: ManagedTransaction,
        changes: ProjectionChanges,
    ) -> None:
        event = changes.event
        if changes.actor is not None:
            action = tx.run(
                _UPSERT_ACTION,
                id=str(event.id),
                timestamp=event.timestamp,
                action_type=event.action.value,
            ).single(strict=True)
            if action["projected"]:
                return

        if changes.deleted_user_id is not None:
            tx.run(_DELETE_USER, id=str(changes.deleted_user_id)).consume()
        if changes.deleted_product_id is not None:
            tx.run(
                """
                MATCH (p:Product {id: $id})
                OPTIONAL MATCH (p)-[:IN_SEGMENT]->(s:CategorySegment)
                WITH p, collect(s) AS segments
                DETACH DELETE p
                WITH segments
                UNWIND segments AS segment
                WITH segment
                WHERE NOT EXISTS { MATCH (:Product)-[:IN_SEGMENT]->(segment) }
                DELETE segment
                """,
                id=str(changes.deleted_product_id),
            ).consume()

        if changes.products:
            tx.run(_UPSERT_PRODUCTS, products=changes.products).consume()
        if changes.renamed_category is not None:
            category_id, name = changes.renamed_category
            tx.run(
                """
                MATCH (s:CategorySegment {category_id: $id})
                SET s.category_name = $name
                """,
                id=category_id,
                name=name,
            ).consume()
        if changes.interest_user is not None:
            self._upsert_user(tx, changes.interest_user)
            tx.run(
                _UPSERT_INTERESTS,
                user_id=str(changes.interest_user.id),
                interests=changes.interests,
            ).consume()
        if changes.actor is not None:
            self._upsert_user(tx, changes.actor)
            self._link_action(
                tx,
                event,
                changes.targets,
                changes.action_weight,
            )
            tx.run(
                """
                UNWIND $pairs AS pair
                MATCH (a:Product {id: pair[0]}), (b:Product {id: pair[1]})
                MERGE (a)-[purchase:CO_PURCHASED]->(b)
                SET purchase.co_count = coalesce(purchase.co_count, 0) + 1
                """,
                pairs=[
                    list(pair)
                    for pair in combinations(
                        sorted(map(str, changes.checkout_products)), 2
                    )
                ],
            ).consume()
            tx.run(
                "MATCH (a:Action {id: $id}) SET a.projected = true",
                id=str(event.id),
            ).consume()

    @staticmethod
    def _upsert_user(tx: ManagedTransaction, user: User) -> None:
        tx.run(
            "MERGE (u:User {id: $id}) SET u.name = $name",
            id=str(user.id),
            name=user.name,
        ).consume()

    def _link_action(
        self,
        tx: ManagedTransaction,
        event: OperationEvent,
        targets: list[str],
        weight: float,
    ) -> None:
        action_id = str(event.id)
        user_id = str(event.user_id)
        positive = weight > 0
        tx.run(
            """
            MATCH (a:Action {id: $id})
            UNWIND $targets AS target
            MATCH (p:Product {id: target})
            MERGE (a)-[link:TARGETS]->(p)
            SET link.action_weight = $weight
            """,
            id=action_id,
            targets=targets,
            weight=weight,
        ).consume()

        head = tx.run(
            """
            MATCH (:User {id: $user_id})-[:LAST_ACTION]->(head:Action)
            RETURN head.id AS id,
                   head.timestamp > $timestamp OR
                   (head.timestamp = $timestamp AND head.id > $id) AS newer
            """,
            user_id=user_id,
            timestamp=event.timestamp,
            id=action_id,
        ).single()
        following = None
        if head is not None and head["newer"]:
            previous, newer = self._insert_older_action(tx, event, head["id"])
            if positive and targets:
                following = tx.run(
                    """
                    MATCH chain = (:Action {id: $head})-[:PREV_ACTION*0..]->(:Action {id: $newer})
                    UNWIND nodes(chain) AS next_action
                    MATCH (next_action)-[link:TARGETS]->(p:Product)
                    WHERE coalesce(link.action_weight, 1.0) > 0
                    RETURN p.id AS id
                    ORDER BY next_action.timestamp, next_action.id, p.id
                    LIMIT 1
                    """,
                    head=head["id"],
                    newer=newer,
                ).single()
        else:
            previous = head["id"] if head is not None else None
            tx.run(
                """
                MATCH (u:User {id: $user_id}), (a:Action {id: $id})
                OPTIONAL MATCH (u)-[last:LAST_ACTION]->(previous:Action)
                FOREACH (_ IN CASE WHEN previous IS NULL THEN [] ELSE [1] END |
                    DELETE last
                    MERGE (a)-[:PREV_ACTION]->(previous)
                )
                MERGE (u)-[:LAST_ACTION]->(a)
                """,
                user_id=user_id,
                id=action_id,
            ).consume()

        if positive and targets:
            preceding = (
                tx.run(
                    """
                MATCH (previous:Action {id: $previous})
                MATCH path = (previous)-[:PREV_ACTION*0..]->(:Action)-[link:TARGETS]->(source:Product)
                WHERE coalesce(link.action_weight, 1.0) > 0
                RETURN source.id AS id ORDER BY length(path), source.id LIMIT 1
                """,
                    previous=previous,
                ).single()
                if previous is not None
                else None
            )
            before = preceding["id"] if preceding is not None else None
            after = following["id"] if following is not None else None
            current = targets[0]
            changes: Counter[tuple[str | None, str | None]] = Counter()
            changes[(before, current)] += 1
            changes[(current, after)] += 1
            changes[(before, after)] -= 1
            tx.run(
                """
                UNWIND $changes AS item
                MATCH (source:Product {id: item.source}), (target:Product {id: item.target})
                MERGE (source)-[transition:NEXT_PRODUCT]->(target)
                SET transition.weight = coalesce(transition.weight, 0) + item.delta
                WITH transition
                WHERE transition.weight <= 0
                DELETE transition
                """,
                changes=[
                    {"source": source, "target": target, "delta": delta}
                    for (source, target), delta in changes.items()
                    if source is not None
                    and target is not None
                    and source != target
                    and delta
                ],
            ).consume()

    @staticmethod
    def _insert_older_action(
        tx: ManagedTransaction,
        event: OperationEvent,
        head: str,
    ) -> tuple[str | None, str]:
        row = tx.run(
            """
            MATCH (head:Action {id: $head})-[:PREV_ACTION*0..]->(newer:Action)
            WHERE newer.timestamp > $timestamp OR
                  (newer.timestamp = $timestamp AND newer.id > $id)
            WITH newer ORDER BY newer.timestamp, newer.id LIMIT 1
            MATCH (a:Action {id: $id})
            OPTIONAL MATCH (newer)-[old:PREV_ACTION]->(previous:Action)
            FOREACH (_ IN CASE WHEN previous IS NULL THEN [] ELSE [1] END |
                DELETE old
                MERGE (a)-[:PREV_ACTION]->(previous)
            )
            MERGE (newer)-[:PREV_ACTION]->(a)
            RETURN previous.id AS previous, newer.id AS newer
            """,
            head=head,
            timestamp=event.timestamp,
            id=str(event.id),
        ).single(strict=True)
        return row["previous"], row["newer"]
