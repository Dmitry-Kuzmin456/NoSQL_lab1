"""Загрузить связанные демоданные во все хранилища магазина."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from neo4j import ManagedTransaction

from domain.category import Category
from domain.favourites import FavouriteProduct
from domain.history import OperationEvent, OperationType
from domain.order import Order, OrderStatus, ProductSnapshot
from domain.product import Product
from domain.user import User, UserRole
from infrastructure.environment.settings import settings
from infrastructure.http.history.dependencies import get_history_repository
from infrastructure.http.product.dependencies import (
    get_product_analytics_cache,
    get_product_repository,
)
from infrastructure.persistence.couchdb.client import get_couchdb_client
from infrastructure.persistence.neo4j.connection import get_neo4j_driver
from infrastructure.persistence.postgres.order_repository import PostgresOrderRepository
from infrastructure.persistence.postgres.teacher_repository import (
    PostgresTeacherRepository,
)
from infrastructure.persistence.postgres.user_repository import PostgresUserRepository
from infrastructure.persistence.riak.cart_repository import RiakCartRepository
from infrastructure.persistence.riak.favourites_repository import (
    RiakFavouritesRepository,
)
from infrastructure.persistence.riak.order_counter_repository import (
    RiakOrderCounterRepository,
)
from infrastructure.security.password_hasher import BcryptPasswordHasher

PASSWORD = "DemoStore2026!"
ACCOUNTS = (
    ("student", "Демо-студент", UserRole.STUDENT),
    ("peer", "Другой демо-студент", UserRole.STUDENT),
    ("teacher", "Демо-преподаватель", UserRole.TEACHER),
    ("admin", "Демо-администратор", UserRole.ADMIN),
)


def demo_id(key: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"nosql-lab4/demo/{key}")


def seed_catalog() -> dict[int, Product]:
    dataset = json.loads(Path(__file__).with_name("products_seed.json").read_text())
    categories = {
        slug: Category(
            id=UUID(row["id"]),
            name=row["name"],
            slug=row["slug"],
            description=row["description"],
        )
        for slug, row in dataset["categories"].items()
    }
    repository = get_product_repository()
    client = get_couchdb_client()
    analytics_cache = get_product_analytics_cache()
    products = {}
    for row in dataset["products"]:
        product_id = UUID(row["id"])
        product = repository.get_by_id(product_id)
        if product is None:
            product = repository.create(
                Product(
                    id=product_id,
                    name=row["name"],
                    description=row["description"],
                    price=Decimal(row["price"]),
                    quantity=row["quantity"],
                    created_at=datetime.fromisoformat(row["created_at"]),
                    orders_count=row["orders_count"],
                ),
                categories=[categories[slug] for slug in row["categories"]],
            )
            for _ in range(row.get("changes", 0)):
                client.mutate_doc(
                    settings.couchdb.products_db, str(product_id), lambda _: True
                )
        products[int(row["id"].rsplit("-", 1)[-1])] = product
    analytics_cache.invalidate()
    print(f"CouchDB: {len(products)} товаров", flush=True)
    return products


def seed_accounts() -> dict[str, User]:
    repository = PostgresUserRepository()
    password_hash = BcryptPasswordHasher().hash(PASSWORD)
    users = {}
    for key, name, role in ACCOUNTS:
        user_id = demo_id(f"user/{key}")
        user = repository.get_by_id(user_id)
        if user is None:
            user = repository.save(
                User(
                    id=user_id,
                    name=name,
                    email=f"{key}.seed@example.com",
                    password_hash=password_hash,
                    role=role,
                )
            )
        users[key] = user
    PostgresTeacherRepository().assign_student(users["teacher"].id, users["student"].id)
    return users


def seed_orders(user: User, products: list[Product]) -> datetime:
    repository = PostgresOrderRepository()
    counters = RiakOrderCounterRepository()
    orders = []
    now = datetime.now(UTC) - timedelta(minutes=10)
    for product in products:
        order_id = demo_id(f"order/{user.id}/{product.id}")
        order = repository.get_by_id(order_id)
        if order is None:
            order = repository.save(
                Order(
                    id=order_id,
                    user_id=user.id,
                    product_id=product.id,
                    quantity=1,
                    unit_price=product.price,
                    product_snapshot=ProductSnapshot.from_product(product),
                    status=OrderStatus.APPROVED,
                    created_at=now,
                )
            )
        orders.append(order)
    missing_count = len(repository.get_by_user_id(user.id)) - counters.get_by_user_id(
        user.id
    )
    if missing_count > 0:
        counters.increment(user.id, missing_count)
    return min(order.created_at for order in orders)


def demo_event(
    index: int, user: User, action: OperationType, product: Product, start: datetime
) -> OperationEvent:
    timestamp = start + timedelta(seconds=index)
    # Cassandra хранит идентификатор события как timeuuid и извлекает из него время курсора.
    gregorian_epoch = datetime(1582, 10, 15, tzinfo=UTC)
    elapsed = timestamp - gregorian_epoch
    ticks = (
        (elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds
    ) * 10
    event_id = UUID(
        fields=(
            ticks & 0xFFFFFFFF,
            (ticks >> 32) & 0xFFFF,
            ticks >> 48,
            0,
            index,
            demo_id("history").node,
        ),
        version=1,
    )
    return OperationEvent(
        id=event_id,
        user_id=user.id,
        action=action,
        target_id=product.id,
        timestamp=timestamp,
        details={"new_quantity": 1} if action == OperationType.ADD_CART_ITEM else {},
    )


def seed_graph(
    tx: ManagedTransaction,
    users: list[dict],
    products: list[dict],
    events: list[dict],
    recorded_purchases: list[str],
    shared_cart_products: list[str],
) -> None:
    tx.run(
        """
        UNWIND $users AS row
        MERGE (u:User {id: row.id})
        SET u.name = row.name
        """,
        users=users,
    ).consume()
    tx.run(
        """
        UNWIND $products AS row
        MERGE (p:Product {id: row.id})
        SET p += row.properties
        WITH p, row
        UNWIND row.segments AS segment
        MERGE (s:CategorySegment {id: segment.id})
        SET s += segment
        MERGE (p)-[:IN_SEGMENT]->(s)
        """,
        products=products,
    ).consume()
    tx.run(
        """
        UNWIND $events AS row
        MATCH (u:User {id: row.user_id}), (p:Product {id: row.product_id})
        MERGE (a:Action {id: row.id})
        ON CREATE SET a.action_type = row.action_type,
                      a.timestamp = datetime(row.timestamp), a.trace_code = row.id
        MERGE (a)-[:TARGETS]->(p)
        MERGE (u)-[interest:INTERESTED_IN]->(p)
        ON CREATE SET interest.score = 1, interest.purchased_count = 0,
                      interest.favourited = row.favourited, interest.in_cart = row.in_cart
        WITH u, p, a, row
        OPTIONAL MATCH (prev:Action {id: row.previous_id})-[:TARGETS]->(previous:Product)
        FOREACH (_ IN CASE WHEN prev IS NULL THEN [] ELSE [1] END |
            MERGE (a)-[:PREV_ACTION]->(prev)
            MERGE (previous)-[transition:NEXT_PRODUCT]->(p)
            ON CREATE SET transition.weight = 1
        )
        WITH u, a, row
        WHERE row.latest AND NOT EXISTS { MATCH (u)-[:LAST_ACTION]->(:Action) }
        MERGE (u)-[:LAST_ACTION]->(a)
        """,
        events=events,
    ).consume()
    pairs = list(combinations(sorted(recorded_purchases), 2))
    tx.run(
        """
        UNWIND $pairs AS pair
        MATCH (a:Product {id: pair[0]}), (b:Product {id: pair[1]})
        MERGE (a)-[purchase:CO_PURCHASED]->(b)
        ON CREATE SET purchase.co_count = 1
        """,
        pairs=pairs,
    ).consume()
    tx.run(
        """
        MATCH (peer:User {id: $peer_id})
        UNWIND $purchases AS product_id
        MATCH (p:Product {id: product_id})
        MERGE (peer)-[interest:INTERESTED_IN]->(p)
        ON CREATE SET interest.score = 1, interest.purchased_count = 1,
                      interest.favourited = false, interest.in_cart = false
        """,
        peer_id=users[1]["id"],
        purchases=recorded_purchases,
    ).consume()
    tx.run(
        """
        UNWIND $cart AS id
        MATCH (p:Product {id: id})
        MATCH (u:User {id: $student_id})-[interest:INTERESTED_IN]->(p)
        SET interest.in_cart = true
        """,
        student_id=users[0]["id"],
        cart=shared_cart_products,
    ).consume()


def main() -> None:
    products = seed_catalog()
    users = seed_accounts()
    student, peer = users["student"], users["peer"]
    laptop, keyboard, monitor, book = (products[i] for i in (1, 8, 15, 3))
    peer_purchase = [laptop, monitor, keyboard]
    started = seed_orders(student, [book])
    seed_orders(peer, peer_purchase)
    print(
        "PostgreSQL: 4 пользователя, преподаватель со студентом, 4 заказа", flush=True
    )

    carts = RiakCartRepository()
    favourites = RiakFavouritesRepository()
    cart = carts.get_by_user_id(student.id)
    for product in (laptop, monitor):
        if cart is None or not cart.has_product(product.id):
            carts.set_item_quantity(student.id, product.id, 1)
    saved_favourites = favourites.get_by_user_id(student.id)
    if saved_favourites is None or not saved_favourites.has_product(book.id):
        favourites.add_item(student.id, FavouriteProduct(book.id, student.id))
    print("Riak: корзина, избранное и счётчики заказов", flush=True)

    events = [
        demo_event(1, student, OperationType.ADD_CART_ITEM, laptop, started),
        demo_event(2, student, OperationType.ADD_CART_ITEM, monitor, started),
        demo_event(3, student, OperationType.ADD_FAVOURITE, book, started),
    ]
    history = get_history_repository()
    for event in events:
        history.add_event(event)
    print(f"Cassandra: {len(events)} событий истории", flush=True)

    repository = get_product_repository()
    product_rows = []
    for product in products.values():
        tier = (
            "budget"
            if product.price < 5000
            else "standard"
            if product.price < 30000
            else "premium"
        )
        product_rows.append(
            {
                "id": str(product.id),
                "properties": {
                    "name": product.name,
                    "description": product.description,
                    "price": float(product.price),
                    "quantity": product.quantity,
                    "orders_count": product.orders_count,
                    "created_at": product.created_at,
                },
                "segments": [
                    {
                        "id": f"{c.id}:{tier}",
                        "category_id": str(c.id),
                        "category_name": c.name,
                        "price_tier": tier,
                    }
                    for c in repository.get_categories(product.id)
                ],
            }
        )
    event_rows = [
        {
            "id": str(event.id),
            "user_id": str(event.user_id),
            "product_id": str(event.target_id),
            "action_type": event.action.value,
            "timestamp": event.timestamp.isoformat(),
            "previous_id": str(events[index - 1].id) if index else None,
            "latest": index == len(events) - 1,
            "favourited": event.action == OperationType.ADD_FAVOURITE,
            "in_cart": event.action == OperationType.ADD_CART_ITEM,
        }
        for index, event in enumerate(events)
    ]
    with (
        get_neo4j_driver() as driver,
        driver.session(database=settings.neo4j.database) as session,
    ):
        session.execute_write(
            seed_graph,
            [{"id": str(user.id), "name": user.name} for user in users.values()],
            product_rows,
            event_rows,
            [str(product.id) for product in peer_purchase],
            [str(laptop.id), str(monitor.id)],
        )
    print("Neo4j: товары, пользователи, действия и связи для рекомендаций")
    print(f"Для проверки войдите как {student.email}, пароль {PASSWORD}.")
    print("В корзине с ноутбуком и монитором должна появиться механическая клавиатура.")


if __name__ == "__main__":
    main()
