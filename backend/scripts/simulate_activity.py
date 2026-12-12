"""Имитация активности пользователей через HTTP API магазина.

Скрипт работает исключительно по HTTP (без прямых подключений к БД),
поэтому все хранилища (PostgreSQL, Riak, CouchDB, Cassandra, Neo4j)
обновляются через стандартную бизнес-логику бэкенда.

Сценарий формирует 4 полностью непересекающихся тематических кластера по 6 товаров
(ровно 2 полных ряда карточек на главной странице):
  1. IT и электроника (dev.demo@example.com)
  2. Спорт и одежда (sport.demo@example.com)
  3. Книги и учёба (study.demo@example.com)
  4. Дом и бытовая техника (home.demo@example.com)

Дополнительно создаются:
  - одиночные покупатели популярных товаров, чтобы общий рейтинг «По популярности»
    состоял из разнородных товаров всех 4 категорий (для максимального контраста
    при переключении «Рекомендуемые» <-> «По популярности» на фронтенде);
  - новый пользователь без активности (newbie.demo@example.com) для сравнения;
  - преподаватель (teacher.sim@example.com) и администратор (admin.sim@example.com).
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = os.environ.get("API_BASE_URL", "http://127.0.0.1:8000/api")
DEFAULT_PASSWORD = os.environ.get("SIM_PASSWORD", "DemoStore2026!")
DEFAULT_TIMEOUT = 120.0
MIN_REMAINING_STOCK = 15

# Дополнительные товары (создаются через POST /api/products),
# чтобы в каждом из 4 кластеров было ровно по 6 тематических товаров (2 полных ряда на главной).
EXTRA_PRODUCTS: dict[int, dict[str, Any]] = {
    21: {
        "id": "a1000000-0000-4000-8000-000000000021",
        "name": "Книга «Чистый код»",
        "description": "Руководство по написанию читаемого и поддерживаемого кода",
        "price": "1490.00",
        "quantity": 25,
        "categories": ["books"],
    },
    22: {
        "id": "a1000000-0000-4000-8000-000000000022",
        "name": "«Проектирование высоконагруженных систем»",
        "description": "Архитектура распределённых баз данных и отказоустойчивых сервисов",
        "price": "2190.00",
        "quantity": 20,
        "categories": ["books"],
    },
    23: {
        "id": "a1000000-0000-4000-8000-000000000023",
        "name": "«Грокаем алгоритмы»",
        "description": "Иллюстрированное пособие по алгоритмам и структурам данных",
        "price": "1190.00",
        "quantity": 30,
        "categories": ["books"],
    },
    24: {
        "id": "a1000000-0000-4000-8000-000000000024",
        "name": "Плед хлопковый",
        "description": "Мягкий плед 150×200 см для уютного дома",
        "price": "2290.00",
        "quantity": 18,
        "categories": ["home"],
    },
}


@dataclass(frozen=True)
class PeerScenario:
    key: str
    name: str
    checkouts: tuple[tuple[int, ...], ...]
    favourites: tuple[int, ...] = ()
    approve_orders: bool = True


@dataclass(frozen=True)
class PopularityBoosterScenario:
    """Покупатель одного конкретного товара для формирования разнородного топа популярности.

    Покупает строго один товар одиночными заказами (POST /users/me/orders), поэтому
    повышает его orders_count, не создавая перекрёстных рёбер CO_PURCHASED/NEXT_PRODUCT.
    """

    key: str
    name: str
    product_num: int
    order_count: int


@dataclass(frozen=True)
class DemoScenario:
    key: str
    name: str
    cluster_title: str
    cart: tuple[int, ...]
    favourites: tuple[int, ...] = ()


# 4 полностью непересекающихся кластера (по 6 товаров в каждом = 24 товара):
#   IT (компьютеры + электроника): 1, 15, 8, 2, 16, 9
#   Спорт и одежда:                7, 14, 20, 5, 12, 19
#   Книги и учёба:                 3, 10, 21, 22, 23, 17
#   Дом и бытовая техника:         4, 11, 6, 18, 13, 24
PEER_SCENARIOS: tuple[PeerScenario, ...] = (
    # Кластер 1: Компьютеры и электроника
    PeerScenario(
        key="peer.dev1",
        name="Артём Соколов",
        checkouts=((1, 15, 8, 2, 16),),
        favourites=(8, 9),
    ),
    PeerScenario(
        key="peer.dev2",
        name="Виктор Морозов",
        checkouts=((1, 15, 8, 2, 9),),
        favourites=(8, 16),
    ),
    PeerScenario(
        key="peer.dev3",
        name="Кирилл Волков",
        checkouts=((1, 15, 8, 16, 9),),
        favourites=(2,),
        approve_orders=False,  # Оставим в CREATED для наглядности в админке
    ),
    # Кластер 2: Спорт и одежда
    PeerScenario(
        key="peer.sport1",
        name="Ольга Смирнова",
        checkouts=((7, 14, 20, 5, 12),),
        favourites=(20, 19),
    ),
    PeerScenario(
        key="peer.sport2",
        name="Анна Кузнецова",
        checkouts=((7, 14, 20, 5, 19),),
        favourites=(20, 12),
    ),
    PeerScenario(
        key="peer.sport3",
        name="Павел Лебедев",
        checkouts=((7, 14, 20, 12, 19),),
        favourites=(5,),
    ),
    # Кластер 3: Книги и учёба
    PeerScenario(
        key="peer.study1",
        name="Никита Орлов",
        checkouts=((3, 10, 21, 22, 23),),
        favourites=(21, 17),
    ),
    PeerScenario(
        key="peer.study2",
        name="София Новикова",
        checkouts=((3, 10, 21, 22, 17),),
        favourites=(21, 23),
    ),
    PeerScenario(
        key="peer.study3",
        name="Игорь Петров",
        checkouts=((3, 10, 21, 23, 17),),
        favourites=(22,),
    ),
    # Кластер 4: Дом и бытовая техника
    PeerScenario(
        key="peer.home1",
        name="Наталья Фёдорова",
        checkouts=((4, 11, 6, 18, 13),),
        favourites=(6, 24),
    ),
    PeerScenario(
        key="peer.home2",
        name="Татьяна Павлова",
        checkouts=((4, 11, 6, 18, 24),),
        favourites=(6, 13),
    ),
    PeerScenario(
        key="peer.home3",
        name="Сергей Николаев",
        checkouts=((4, 11, 6, 13, 24),),
        favourites=(18,),
    ),
)

# 6 одиночных покупателей, которые поднимают по 1–2 базовых товара из КАЖДОЙ категории
# в общий топ «По популярности», чтобы переключение «Рекомендуемые» <-> «По популярности»
# полностью перестраивало первые 2 ряда карточек на фронтенде.
POPULARITY_BOOSTERS: tuple[PopularityBoosterScenario, ...] = (
    PopularityBoosterScenario("pop.kettle", "Покупатель чайников", 4, 5),
    PopularityBoosterScenario("pop.laptop", "Покупатель ноутбуков", 1, 5),
    PopularityBoosterScenario("pop.dumbbells", "Покупатель гантелей", 7, 5),
    PopularityBoosterScenario("pop.dbbook", "Покупатель учебников", 3, 5),
    PopularityBoosterScenario("pop.grinder", "Покупатель кофемолок", 11, 4),
    PopularityBoosterScenario("pop.yogamat", "Покупатель ковриков", 14, 4),
)

DEMO_SCENARIOS: tuple[DemoScenario, ...] = (
    DemoScenario(
        key="dev.demo",
        name="Алексей (Компьютеры и электроника)",
        cluster_title="Компьютеры и электроника",
        cart=(1, 15),
        favourites=(1,),
    ),
    DemoScenario(
        key="sport.demo",
        name="Мария (Спорт и одежда)",
        cluster_title="Спорт и одежда",
        cart=(7, 14),
        favourites=(7,),
    ),
    DemoScenario(
        key="study.demo",
        name="Дмитрий (Книги и учёба)",
        cluster_title="Книги и учёба",
        cart=(3, 10),
        favourites=(),  # Избранное №3 добавит преподаватель
    ),
    DemoScenario(
        key="home.demo",
        name="Елена (Дом и бытовая техника)",
        cluster_title="Дом и бытовая техника",
        cart=(4, 11),
        favourites=(4,),
    ),
)

NEWBIE_KEY = "newbie.demo"
NEWBIE_NAME = "Иван (Новый пользователь без активности)"

TEACHER_STUDENT_KEYS: tuple[str, ...] = (
    "study.demo",
    "peer.study1",
    "peer.study2",
    "peer.study3",
)
TEACHER_RECOMMENDED_PRODUCT_NUM = 3  # Учебник по базам данных


class ApiError(RuntimeError):
    def __init__(self, status: int, method: str, path: str, detail: str) -> None:
        self.status = status
        self.method = method
        self.path = path
        self.detail = detail
        super().__init__(f"HTTP {status} {method} {path}: {detail}")


class ApiClient:
    """Минималистичный HTTP-клиент на стандартной библиотеке Python."""

    total_requests: int = 0

    def __init__(self, base_url: str, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookie_jar)
        )
        self._access_token: str | None = None

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"

        data = (
            json.dumps(body, ensure_ascii=False).encode("utf-8")
            if body is not None
            else None
        )
        req = urllib.request.Request(url, data=data, method=method.upper())
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self._access_token:
            req.add_header("Authorization", f"Bearer {self._access_token}")

        ApiClient.total_requests += 1
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                self._capture_tokens(resp.headers.get_all("Set-Cookie") or [])
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise ApiError(exc.code, method.upper(), path, detail) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"Не удалось подключиться к {self.base_url}: {exc.reason}"
            ) from exc

        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def _capture_tokens(self, set_cookie_headers: list[str]) -> None:
        for header in set_cookie_headers:
            cookie = SimpleCookie()
            cookie.load(header)
            if "access_token" in cookie:
                morsel = cookie["access_token"]
                self._access_token = morsel.value or None

    def register_and_login(
        self,
        *,
        name: str,
        email: str,
        password: str,
        role: str = "STUDENT",
    ) -> dict[str, Any]:
        try:
            self.request(
                "POST",
                "/users/register",
                body={
                    "name": name,
                    "email": email,
                    "password": password,
                    "role": role,
                },
            )
        except ApiError as exc:
            if exc.status != 409:
                raise
        user: dict[str, Any] = self.request(
            "POST",
            "/auth/login",
            body={"email": email, "password": password},
        )
        return user


def make_email(key: str, prefix: str) -> str:
    return f"{prefix}{key}@example.com"


def load_seed_dataset() -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
    dataset_path = Path(__file__).with_name("products_seed.json")
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    categories: dict[str, dict[str, Any]] = dataset["categories"]
    products_by_num: dict[int, dict[str, Any]] = {
        int(row["id"].rsplit("-", 1)[-1]): row for row in dataset["products"]
    }
    products_by_num.update(EXTRA_PRODUCTS)
    return categories, products_by_num


def fetch_all_products(client: ApiClient) -> list[dict[str, Any]]:
    products: list[dict[str, Any]] = []
    offset = 0
    page_size = 100
    while True:
        page = client.request(
            "POST",
            "/products/search",
            body={"sort_by": "newest", "offset": offset, "limit": page_size},
        )
        items = page.get("items", []) if isinstance(page, dict) else []
        products.extend(items)
        if len(items) < page_size:
            break
        offset += len(items)
    return products


def compute_planned_consumption() -> Counter[int]:
    consumed: Counter[int] = Counter()
    for peer in PEER_SCENARIOS:
        for bundle in peer.checkouts:
            for product_num in bundle:
                consumed[product_num] += 1
    for booster in POPULARITY_BOOSTERS:
        consumed[booster.product_num] += booster.order_count
    return consumed


def ensure_catalog_ready(
    admin: ApiClient,
    categories: dict[str, dict[str, Any]],
    seed_products: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """Гарантирует наличие всех 24 товаров и достаточного остатка через HTTP."""
    existing_list = fetch_all_products(admin)
    by_id = {item["id"]: item for item in existing_list}
    by_name = {item["name"]: item for item in existing_list}
    planned = compute_planned_consumption()

    catalog: dict[int, dict[str, Any]] = {}
    created_count = 0
    restored_count = 0

    for num, row in sorted(seed_products.items()):
        product = by_id.get(row["id"]) or by_name.get(row["name"])
        target_stock = planned[num] + MIN_REMAINING_STOCK

        if product is None:
            initial_qty = max(int(row["quantity"]), target_stock)
            product = admin.request(
                "POST",
                "/products",
                body={
                    "name": row["name"],
                    "description": row["description"],
                    "price": row["price"],
                    "quantity": initial_qty,
                    "categories": [
                        {
                            "id": categories[slug]["id"],
                            "name": categories[slug]["name"],
                            "slug": categories[slug]["slug"],
                            "description": categories[slug]["description"],
                        }
                        for slug in row["categories"]
                    ],
                },
            )
            created_count += 1
        else:
            current_qty = int(product["quantity"])
            if current_qty < target_stock:
                delta = target_stock - current_qty
                product = admin.request(
                    "POST",
                    f"/products/{product['id']}/restore",
                    body={"amount": delta},
                )
                restored_count += 1

        catalog[num] = product

    print(
        f"[Каталог] Готово товаров: {len(catalog)} "
        f"(создано: {created_count}, пополнено на складе: {restored_count})",
        flush=True,
    )
    return catalog


def simulate_peer(
    base_url: str,
    timeout: float,
    password: str,
    prefix: str,
    scenario: PeerScenario,
    catalog: dict[int, dict[str, Any]],
    admin: ApiClient,
    force_repeat: bool,
) -> dict[str, Any]:
    email = make_email(scenario.key, prefix)
    client = ApiClient(base_url, timeout=timeout)
    user = client.register_and_login(
        name=scenario.name,
        email=email,
        password=password,
        role="STUDENT",
    )

    existing_orders = client.request(
        "POST",
        "/users/me/orders/search",
        body={"limit": 50, "offset": 0},
    )
    already_ordered = bool(existing_orders.get("items"))

    created_order_ids: list[str] = []
    if not already_ordered or force_repeat:
        client.request("DELETE", "/users/me/cart")
        for bundle in scenario.checkouts:
            for product_num in bundle:
                product_id = catalog[product_num]["id"]
                client.request(
                    "PATCH",
                    f"/users/me/cart/items/{product_id}",
                    body={"quantity": 1},
                )
            checkout_res = client.request("POST", "/users/me/checkout")
            for order in checkout_res.get("orders", []):
                created_order_ids.append(order["id"])

        if scenario.approve_orders and created_order_ids:
            admin.request("POST", f"/orders/{created_order_ids[0]}/approve")

    for product_num in scenario.favourites:
        product_id = catalog[product_num]["id"]
        client.request("POST", "/users/me/favourites", body={"product_id": product_id})

    status_note = (
        f"заказов оформлено: {len(created_order_ids)}"
        if created_order_ids
        else "заказы уже были ранее"
    )
    print(f"  - {scenario.name} ({email}): {status_note}", flush=True)
    return user


def simulate_popularity_booster(
    base_url: str,
    timeout: float,
    password: str,
    prefix: str,
    scenario: PopularityBoosterScenario,
    catalog: dict[int, dict[str, Any]],
    force_repeat: bool,
) -> None:
    email = make_email(scenario.key, prefix)
    client = ApiClient(base_url, timeout=timeout)
    client.register_and_login(
        name=scenario.name,
        email=email,
        password=password,
        role="STUDENT",
    )

    existing_orders = client.request(
        "POST",
        "/users/me/orders/search",
        body={"limit": 50, "offset": 0},
    )
    existing_count = len(existing_orders.get("items", []))
    needed = (
        scenario.order_count
        if force_repeat
        else max(0, scenario.order_count - existing_count)
    )

    product = catalog[scenario.product_num]
    for _ in range(needed):
        client.request(
            "POST",
            "/users/me/orders",
            body={"product_id": product["id"], "quantity": 1},
        )
    note = f"+{needed} заказов" if needed else "уже учтено"
    print(f"  - {product['name']} ({email}): {note}", flush=True)


def simulate_teacher(
    base_url: str,
    timeout: float,
    password: str,
    prefix: str,
    student_ids: list[str],
    recommended_product_id: str,
) -> tuple[str, dict[str, Any]]:
    email = make_email("teacher.sim", prefix)
    client = ApiClient(base_url, timeout=timeout)
    teacher = client.register_and_login(
        name="Профессор Смирнов",
        email=email,
        password=password,
        role="TEACHER",
    )

    attached = 0
    for student_id in student_ids:
        try:
            client.request(
                "POST",
                "/users/me/teacher/students",
                body={"student_id": student_id},
            )
            attached += 1
        except ApiError as exc:
            if exc.status != 409:
                raise

    batch_res = client.request(
        "POST",
        "/users/me/teacher/students/favourites",
        body={"product_id": recommended_product_id},
    )
    print(
        f"[Преподаватель] {email}: прикреплено новых учеников={attached}, "
        f"рекомендовано в избранное ученикам={batch_res.get('affected_students', 0)}",
        flush=True,
    )
    return email, teacher


def setup_demo_user(
    base_url: str,
    timeout: float,
    password: str,
    prefix: str,
    scenario: DemoScenario,
    catalog: dict[int, dict[str, Any]],
) -> tuple[str, ApiClient, dict[str, Any]]:
    email = make_email(scenario.key, prefix)
    client = ApiClient(base_url, timeout=timeout)
    user = client.register_and_login(
        name=scenario.name,
        email=email,
        password=password,
        role="STUDENT",
    )

    # Приводим корзину и избранное к чистому демонстрационному состоянию
    client.request("DELETE", "/users/me/cart")
    for product_num in scenario.favourites:
        client.request(
            "POST",
            "/users/me/favourites",
            body={"product_id": catalog[product_num]["id"]},
        )
    for product_num in scenario.cart:
        client.request(
            "PATCH",
            f"/users/me/cart/items/{catalog[product_num]['id']}",
            body={"quantity": 1},
        )
    return email, client, user


def setup_newbie_user(
    base_url: str,
    timeout: float,
    password: str,
    prefix: str,
) -> tuple[str, ApiClient]:
    email = make_email(NEWBIE_KEY, prefix)
    client = ApiClient(base_url, timeout=timeout)
    client.register_and_login(
        name=NEWBIE_NAME,
        email=email,
        password=password,
        role="STUDENT",
    )
    return email, client


def format_product_line(product: dict[str, Any]) -> str:
    cats = ", ".join(c["name"] for c in product.get("categories", []))
    return f"{product['name']} [{cats}]" if cats else str(product["name"])


def print_recommendations_report(
    base_url: str,
    timeout: float,
    password: str,
    admin_email: str,
    teacher_email: str,
    newbie_email: str,
    newbie_client: ApiClient,
    demo_sessions: list[tuple[DemoScenario, str, ApiClient]],
) -> None:
    pop_client = ApiClient(base_url, timeout=timeout)
    pop_res = pop_client.request(
        "POST",
        "/products/search",
        body={"sort_by": "popularity", "limit": 50, "offset": 0},
    )
    pop_items: list[dict[str, Any]] = pop_res.get("items", [])
    pop_rank = {item["id"]: idx + 1 for idx, item in enumerate(pop_items)}

    newbie_res = newbie_client.request(
        "POST",
        "/products/search",
        body={"sort_by": "recommendations", "limit": 6, "offset": 0},
    )

    print("\n" + "=" * 78)
    print("ПРОВЕРКА РЕКОМЕНДАЦИЙ ЧЕРЕЗ HTTP API (ПЕРВЫЕ 2 РЯДА НА ФРОНТЕНДЕ = ТОП-6)")
    print("=" * 78)
    print(f"Новый пользователь без активности ({newbie_email}) / «По популярности»:")
    for idx, item in enumerate(newbie_res.get("items", []), start=1):
        print(f"  {idx}. {format_product_line(item)}")

    any_cart_recs = False
    for scenario, email, client in demo_sessions:
        home_res = client.request(
            "POST",
            "/products/search",
            body={"sort_by": "recommendations", "limit": 6, "offset": 0},
        )
        cart_res = client.request("GET", "/users/me/cart")
        cart_rec_res = client.request(
            "GET",
            "/users/me/cart/recommendations",
            query={"limit": 6},
        )

        home_items: list[dict[str, Any]] = home_res.get("items", [])
        cart_items = [
            item["product"]["name"]
            for item in cart_res.get("items", [])
            if item.get("product")
        ]
        cart_recs: list[dict[str, Any]] = cart_rec_res.get("items", [])
        if cart_recs:
            any_cart_recs = True

        print("\n" + "-" * 78)
        print(f"Аккаунт: {email}  |  Пароль: {password}")
        print(f"Профиль: {scenario.name}")
        print(f"В корзине сейчас: {', '.join(cart_items) or 'пусто'}")
        print("Главная страница («Рекомендуемые», первые 2 ряда = 6 карточек):")
        for idx, item in enumerate(home_items, start=1):
            pr = pop_rank.get(item["id"])
            rank_hint = f" (в популярности #{pr})" if pr is not None else ""
            print(f"  {idx}. {format_product_line(item)}{rank_hint}")
        print("Корзина («Подойдёт сразу к вашим товарам»):")
        if cart_recs:
            for idx, item in enumerate(cart_recs, start=1):
                print(f"  {idx}. {format_product_line(item)}")
        else:
            print("  (пусто)")

    if not any_cart_recs:
        print(
            "\n[ВНИМАНИЕ] Рекомендации в корзине пусты у всех демо-аккаунтов. "
            "Проверьте, что контейнер Neo4j запущен и доступен бэкенду.",
            file=sys.stderr,
        )

    print("\n" + "=" * 78)
    print("ДОПОЛНИТЕЛЬНЫЕ АККАУНТЫ")
    print("=" * 78)
    print(f"Новый покупатель : {newbie_email}  |  Пароль: {password}")
    print(f"Администратор    : {admin_email}  |  Пароль: {password}")
    print(f"Преподаватель    : {teacher_email}  |  Пароль: {password}")
    print(f"Всего выполнено HTTP-запросов: {ApiClient.total_requests}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Создаёт пользователей и имитирует покупки/избранное/корзину через HTTP API "
            "для наглядной демонстрации рекомендаций на главной и в корзине."
        )
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Базовый URL API (по умолчанию: {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--password",
        default=DEFAULT_PASSWORD,
        help="Пароль для создаваемых аккаунтов",
    )
    parser.add_argument(
        "--email-prefix",
        default="",
        help=(
            "Необязательный префикс email (например, 'v2.'), чтобы создать "
            "новую волну пользователей без пересечения с предыдущими"
        ),
    )
    parser.add_argument(
        "--force-repeat",
        action="store_true",
        help="Повторять покупки похожих пользователей, даже если заказы уже есть",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"Таймаут одного HTTP-запроса в секундах (по умолчанию: {DEFAULT_TIMEOUT})",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    base_url = args.base_url.rstrip("/")

    health_client = ApiClient(base_url, timeout=args.timeout)
    try:
        health = health_client.request("GET", "/health")
    except Exception as exc:  # noqa: BLE001
        print(
            f"Ошибка проверки доступности API ({base_url}/health): {exc}",
            file=sys.stderr,
        )
        return 1
    print(f"[API] Доступен {base_url} (health={health})", flush=True)

    categories, seed_products = load_seed_dataset()

    admin_email = make_email("admin.sim", args.email_prefix)
    admin = ApiClient(base_url, timeout=args.timeout)
    admin.register_and_login(
        name="Администратор симуляции",
        email=admin_email,
        password=args.password,
        role="ADMIN",
    )
    print(f"[Администратор] Авторизован: {admin_email}", flush=True)

    catalog = ensure_catalog_ready(admin, categories, seed_products)

    print(
        "[Активность покупателей] Имитация совместных покупок и избранного:", flush=True
    )
    users_by_key: dict[str, dict[str, Any]] = {}
    for peer in PEER_SCENARIOS:
        users_by_key[peer.key] = simulate_peer(
            base_url=base_url,
            timeout=args.timeout,
            password=args.password,
            prefix=args.email_prefix,
            scenario=peer,
            catalog=catalog,
            admin=admin,
            force_repeat=args.force_repeat,
        )

    print(
        "[Фон популярности] Формирование разнородного топа «По популярности»:",
        flush=True,
    )
    for booster in POPULARITY_BOOSTERS:
        simulate_popularity_booster(
            base_url=base_url,
            timeout=args.timeout,
            password=args.password,
            prefix=args.email_prefix,
            scenario=booster,
            catalog=catalog,
            force_repeat=args.force_repeat,
        )

    print("[Демо-аккаунты] Настройка корзин и избранного:", flush=True)
    demo_sessions: list[tuple[DemoScenario, str, ApiClient]] = []
    for scenario in DEMO_SCENARIOS:
        email, client, user = setup_demo_user(
            base_url=base_url,
            timeout=args.timeout,
            password=args.password,
            prefix=args.email_prefix,
            scenario=scenario,
            catalog=catalog,
        )
        users_by_key[scenario.key] = user
        demo_sessions.append((scenario, email, client))
        print(f"  - {scenario.name} ({email})", flush=True)

    newbie_email, newbie_client = setup_newbie_user(
        base_url=base_url,
        timeout=args.timeout,
        password=args.password,
        prefix=args.email_prefix,
    )
    print(f"  - {NEWBIE_NAME} ({newbie_email})", flush=True)

    teacher_student_ids = [users_by_key[key]["id"] for key in TEACHER_STUDENT_KEYS]
    teacher_email, _ = simulate_teacher(
        base_url=base_url,
        timeout=args.timeout,
        password=args.password,
        prefix=args.email_prefix,
        student_ids=teacher_student_ids,
        recommended_product_id=catalog[TEACHER_RECOMMENDED_PRODUCT_NUM]["id"],
    )

    print_recommendations_report(
        base_url=base_url,
        timeout=args.timeout,
        password=args.password,
        admin_email=admin_email,
        teacher_email=teacher_email,
        newbie_email=newbie_email,
        newbie_client=newbie_client,
        demo_sessions=demo_sessions,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
