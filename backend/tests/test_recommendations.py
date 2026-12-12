from __future__ import annotations

import builtins
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from application.cart.repository import ICartRepository
from application.cart.service import CartService
from application.product.analytics_cache import IProductAnalyticsCache
from application.product.dto import (
    ProductFilterDto,
    ProductSortBy,
    ProductStateChangesDto,
)
from application.product.repository import IProductRepository
from application.product.service import ProductService
from application.recommendation.dto import RecommendedProductDto
from application.recommendation.repository import IRecommendationRepository
from application.recommendation.service import RecommendationService
from application.user.dto import UserResponseDto
from domain.attachment import AttachmentMetadata
from domain.cart import Cart, CartProduct
from domain.category import Category
from domain.product import Product
from domain.user import UserRole
from infrastructure.event_bus.in_memory_event_bus import InMemoryEventBus
from infrastructure.http.cart.controller import router as cart_router
from infrastructure.http.cart.dependencies import get_cart_service
from infrastructure.http.exception_handlers import setup_exception_handlers
from infrastructure.http.middleware.authentication_middleware import (
    authentication_middleware,
)
from infrastructure.http.product.controller import router as product_router
from infrastructure.http.product.dependencies import get_product_service
from infrastructure.http.user.dependencies import get_user_service
from infrastructure.security.jwt_service import JwtTokenService


class InMemoryProductRepository(IProductRepository):
    def __init__(
        self,
        products: builtins.list[Product],
        *,
        reverse_get_by_ids: bool = False,
    ) -> None:
        self._products: dict[UUID, Product] = {p.id: p for p in products}
        self._reverse_get_by_ids = reverse_get_by_ids
        self.list_calls: builtins.list[ProductFilterDto | None] = []

    def get_by_id(self, product_id: UUID) -> Product | None:
        return self._products.get(product_id)

    def get_by_ids(self, product_ids: builtins.list[UUID]) -> builtins.list[Product]:
        result = [self._products[pid] for pid in product_ids if pid in self._products]
        return list(reversed(result)) if self._reverse_get_by_ids else result

    def exists_by_id(self, product_id: UUID) -> bool:
        return product_id in self._products

    def list(
        self,
        filter_dto: ProductFilterDto | None = None,
    ) -> builtins.list[Product]:
        self.list_calls.append(filter_dto)
        items = list(self._products.values())
        if filter_dto is not None:
            if filter_dto.min_price is not None:
                items = [p for p in items if p.price >= filter_dto.min_price]
            if filter_dto.max_price is not None:
                items = [p for p in items if p.price <= filter_dto.max_price]
            if filter_dto.in_stock_only:
                items = [p for p in items if p.is_in_stock()]
            if filter_dto.query and filter_dto.query.strip():
                q = filter_dto.query.strip().lower()
                items = [p for p in items if q in p.name.lower()]
            if filter_dto.category_ids:
                allowed = set(filter_dto.category_ids)
                items = [
                    p for p in items if any(cid in allowed for cid in p.category_ids)
                ]
            if filter_dto.sort_by == ProductSortBy.POPULARITY:
                items.sort(key=lambda p: p.orders_count, reverse=True)
            elif filter_dto.sort_by == ProductSortBy.PRICE_ASC:
                items.sort(key=lambda p: p.price)
            elif filter_dto.sort_by == ProductSortBy.PRICE_DESC:
                items.sort(key=lambda p: p.price, reverse=True)
            items = items[filter_dto.offset : filter_dto.offset + filter_dto.limit]
        return items

    def create(
        self,
        product: Product,
        categories: builtins.list[Category] | None = None,
        attachments: builtins.list[AttachmentMetadata] | None = None,
    ) -> Product:
        self._products[product.id] = product
        return product

    def update(
        self,
        product: Product,
        categories: builtins.list[Category] | None = None,
        attachments: builtins.list[AttachmentMetadata] | None = None,
    ) -> Product | None:
        self._products[product.id] = product
        return product

    def update_stock(self, product_id: UUID, delta: int) -> bool:
        return False

    def update_stock_and_get(self, product_id: UUID, delta: int) -> Product | None:
        return None

    def increment_orders_count(self, product_id: UUID, delta: int = 1) -> bool:
        return False

    def decrement_orders_count(self, product_id: UUID, delta: int = 1) -> bool:
        return False

    def delete(self, product_id: UUID) -> bool:
        return self._products.pop(product_id, None) is not None

    def get_categories(self, product_id: UUID) -> builtins.list[Category]:
        return []

    def get_attachments(self, product_id: UUID) -> builtins.list[AttachmentMetadata]:
        return []

    def add_category(self, product_id: UUID, category: Category) -> Product | None:
        return None

    def remove_category(self, product_id: UUID, category_id: UUID) -> Product | None:
        return None

    def add_attachment(
        self, product_id: UUID, attachment: AttachmentMetadata
    ) -> Product | None:
        return None

    def remove_attachment(
        self, product_id: UUID, attachment_id: UUID
    ) -> Product | None:
        return None

    def average_changes_by_state(self) -> builtins.list[ProductStateChangesDto]:
        return []


class InMemoryCartRepository(ICartRepository):
    def __init__(self, carts: dict[UUID, Cart] | None = None) -> None:
        self._carts: dict[UUID, Cart] = carts or {}

    def get_by_user_id(self, user_id: UUID) -> Cart | None:
        return self._carts.get(user_id)

    def set_item_quantity(
        self,
        user_id: UUID,
        product_id: UUID,
        quantity: int,
        updated_at: datetime | None = None,
    ) -> bool:
        return True

    def set_item_quantity_and_get(
        self,
        user_id: UUID,
        product_id: UUID,
        quantity: int,
        updated_at: datetime | None = None,
    ) -> Cart:
        return self._carts.setdefault(user_id, Cart(user_id=user_id))

    def remove_item(self, user_id: UUID, product_id: UUID) -> bool:
        return True

    def remove_item_and_get(self, user_id: UUID, product_id: UUID) -> Cart:
        return self._carts.setdefault(user_id, Cart(user_id=user_id))

    def delete_by_user_id(self, user_id: UUID) -> bool:
        return self._carts.pop(user_id, None) is not None


class NoopAnalyticsCache(IProductAnalyticsCache):
    def get(self) -> list[ProductStateChangesDto] | None:
        return None

    def set(self, stats: list[ProductStateChangesDto]) -> None:
        return None

    def invalidate(self) -> None:
        return None


class FakeRecommendationRepository(IRecommendationRepository):
    def __init__(
        self,
        user_recommendations: dict[UUID, list[RecommendedProductDto]] | None = None,
        common_neighbors: list[RecommendedProductDto] | None = None,
        filtered_recommendations: list[RecommendedProductDto] | None = None,
        unavailable: bool = False,
    ) -> None:
        self._user_recommendations = user_recommendations or {}
        self._common_neighbors = common_neighbors or []
        self._filtered_recommendations = filtered_recommendations or []
        self._unavailable = unavailable
        self.user_rec_calls: list[tuple[UUID, int, int]] = []
        self.user_rec_filters: list[ProductFilterDto | None] = []
        self.common_neighbor_calls: list[tuple[list[UUID], int]] = []

    def get_user_recommendations(
        self,
        user_id: UUID,
        limit: int = 50,
        offset: int = 0,
        filter_dto: ProductFilterDto | None = None,
    ) -> list[RecommendedProductDto] | None:
        self.user_rec_calls.append((user_id, limit, offset))
        self.user_rec_filters.append(filter_dto)
        if self._unavailable:
            return None
        recommendations = (
            self._filtered_recommendations
            if filter_dto and filter_dto.query
            else self._user_recommendations.get(user_id, [])
        )
        return recommendations[offset : offset + limit]

    def find_common_neighbors(
        self,
        product_ids: list[UUID],
        limit: int = 10,
    ) -> list[RecommendedProductDto]:
        self.common_neighbor_calls.append((list(product_ids), limit))
        return self._common_neighbors[:limit]


def _make_products() -> list[Product]:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    return [
        Product(
            name="Alpha Book",
            description="d1",
            price=Decimal("1000.00"),
            quantity=10,
            orders_count=50,
            created_at=now - timedelta(days=5),
        ),
        Product(
            name="Beta Laptop",
            description="d2",
            price=Decimal("2000.00"),
            quantity=5,
            orders_count=40,
            created_at=now - timedelta(days=4),
        ),
        Product(
            name="Gamma Mouse",
            description="d3",
            price=Decimal("500.00"),
            quantity=0,
            orders_count=30,
            created_at=now - timedelta(days=3),
        ),
        Product(
            name="Delta Keyboard",
            description="d4",
            price=Decimal("1500.00"),
            quantity=7,
            orders_count=20,
            created_at=now - timedelta(days=2),
        ),
        Product(
            name="Epsilon Monitor",
            description="d5",
            price=Decimal("3000.00"),
            quantity=3,
            orders_count=10,
            created_at=now - timedelta(days=1),
        ),
    ]


class TestProductRecommendationsSorting:
    def test_sort_by_recommendations_preserves_repo_order_and_passes_pagination(
        self,
    ) -> None:
        p1, p2, p3, p4, p5 = _make_products()
        user_id = uuid4()
        deleted_id = uuid4()
        product_repo = InMemoryProductRepository(
            [p1, p2, p3, p4, p5], reverse_get_by_ids=True
        )

        rec_repo = FakeRecommendationRepository(
            user_recommendations={
                user_id: [
                    RecommendedProductDto(product_id=p5.id, score=0.95),
                    RecommendedProductDto(product_id=deleted_id, score=0.80),
                    RecommendedProductDto(product_id=p3.id, score=0.70),
                    RecommendedProductDto(product_id=p1.id, score=0.50),
                ]
            }
        )
        service = ProductService(
            product_repository=product_repo,
            event_bus=InMemoryEventBus(),
            analytics_cache=NoopAnalyticsCache(),
            recommendation_service=RecommendationService(rec_repo),
        )

        page1 = service.list(
            ProductFilterDto(sort_by=ProductSortBy.RECOMMENDATIONS, offset=0, limit=3),
            user_id=user_id,
        )
        page2 = service.list(
            ProductFilterDto(sort_by=ProductSortBy.RECOMMENDATIONS, offset=3, limit=3),
            user_id=user_id,
        )

        assert [item.id for item in page1.items] == [p5.id, p3.id]
        assert [item.id for item in page2.items] == [p1.id]
        assert rec_repo.user_rec_calls == [(user_id, 3, 0), (user_id, 3, 3)]

    def test_sort_by_recommendations_falls_back_for_anonymous_or_unavailable_graph(
        self,
    ) -> None:
        p1, p2, p3, p4, p5 = _make_products()
        product_repo = InMemoryProductRepository([p1, p2, p3, p4, p5])
        rec_repo = FakeRecommendationRepository(unavailable=True)
        service = ProductService(
            product_repository=product_repo,
            event_bus=InMemoryEventBus(),
            analytics_cache=NoopAnalyticsCache(),
            recommendation_service=RecommendationService(rec_repo),
        )

        anon_result = service.list(
            ProductFilterDto(sort_by=ProductSortBy.RECOMMENDATIONS, limit=3),
            user_id=None,
        )
        assert [item.id for item in anon_result.items] == [p1.id, p2.id, p3.id]
        assert rec_repo.user_rec_calls == []

        unavailable_result = service.list(
            ProductFilterDto(sort_by=ProductSortBy.RECOMMENDATIONS, limit=3),
            user_id=uuid4(),
        )
        assert [item.id for item in unavailable_result.items] == [p1.id, p2.id, p3.id]
        assert len(rec_repo.user_rec_calls) == 1


class TestCartRecommendations:
    def test_empty_cart_returns_empty_without_calling_repo(
        self,
    ) -> None:
        p1, *_ = _make_products()
        user_id = uuid4()
        cart_repo = InMemoryCartRepository({user_id: Cart(user_id=user_id)})
        product_repo = InMemoryProductRepository([p1])
        rec_repo = FakeRecommendationRepository(
            common_neighbors=[RecommendedProductDto(product_id=uuid4(), score=5.0)]
        )
        rec_service = RecommendationService(rec_repo)
        product_service = ProductService(
            product_repo, InMemoryEventBus(), NoopAnalyticsCache(), rec_service
        )
        cart_service = CartService(
            cart_repository=cart_repo,
            product_service=product_service,
            event_bus=InMemoryEventBus(),
            recommendation_service=rec_service,
        )

        result = cart_service.get_recommendations(user_id=user_id, limit=5)

        assert result.items == []
        assert result.offset == 0
        assert result.limit == 5
        assert rec_repo.common_neighbor_calls == []

    def test_cart_with_single_item_calls_repo_and_returns_recommendations(
        self,
    ) -> None:
        p1, p2, *_ = _make_products()
        user_id = uuid4()
        cart_repo = InMemoryCartRepository(
            {user_id: Cart(user_id=user_id, cart_products=[CartProduct(p1.id, 1)])}
        )
        product_repo = InMemoryProductRepository([p1, p2])
        rec_repo = FakeRecommendationRepository(
            common_neighbors=[RecommendedProductDto(product_id=p2.id, score=5.0)]
        )
        rec_service = RecommendationService(rec_repo)
        product_service = ProductService(
            product_repo, InMemoryEventBus(), NoopAnalyticsCache(), rec_service
        )
        cart_service = CartService(
            cart_repository=cart_repo,
            product_service=product_service,
            event_bus=InMemoryEventBus(),
            recommendation_service=rec_service,
        )

        result = cart_service.get_recommendations(user_id=user_id, limit=5)

        assert [item.id for item in result.items] == [p2.id]
        assert rec_repo.common_neighbor_calls == [([p1.id], 5)]

    def test_cart_with_multiple_items_uses_all_cart_products_and_preserves_repo_order(
        self,
    ) -> None:
        p1, p2, p3, p4, p5 = _make_products()
        user_id = uuid4()
        base_time = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        cart = Cart(
            user_id=user_id,
            cart_products=[
                CartProduct(p1.id, 1, updated_at=base_time),
                CartProduct(p2.id, 2, updated_at=base_time + timedelta(minutes=10)),
                CartProduct(p3.id, 1, updated_at=base_time + timedelta(minutes=5)),
            ],
        )
        cart_repo = InMemoryCartRepository({user_id: cart})
        product_repo = InMemoryProductRepository([p1, p2, p3, p4, p5])
        deleted_id = uuid4()
        rec_repo = FakeRecommendationRepository(
            common_neighbors=[
                RecommendedProductDto(product_id=p5.id, score=9.5),
                RecommendedProductDto(product_id=p1.id, score=8.0),  # already in cart
                RecommendedProductDto(product_id=deleted_id, score=7.0),  # missing
                RecommendedProductDto(product_id=p4.id, score=6.2),
                RecommendedProductDto(product_id=p5.id, score=5.0),  # duplicate
            ]
        )
        rec_service = RecommendationService(rec_repo)
        product_service = ProductService(
            product_repo, InMemoryEventBus(), NoopAnalyticsCache(), rec_service
        )
        cart_service = CartService(
            cart_repository=cart_repo,
            product_service=product_service,
            event_bus=InMemoryEventBus(),
            recommendation_service=rec_service,
        )

        result = cart_service.get_recommendations(user_id=user_id, limit=10)

        assert [item.id for item in result.items] == [p5.id, p4.id]
        assert result.items[0].name == p5.name
        assert result.offset == 0
        assert result.limit == 10
        assert len(rec_repo.common_neighbor_calls) == 1
        passed_product_ids, limit = rec_repo.common_neighbor_calls[0]
        assert passed_product_ids == [p1.id, p2.id, p3.id]
        assert limit == 10

    def test_cart_recommendations_with_empty_repo_result_returns_empty_items(
        self,
    ) -> None:
        p1, p2, *_ = _make_products()
        user_id = uuid4()
        base_time = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        cart = Cart(
            user_id=user_id,
            cart_products=[
                CartProduct(p1.id, 1, updated_at=base_time),
                CartProduct(p2.id, 1, updated_at=base_time + timedelta(minutes=1)),
            ],
        )
        cart_repo = InMemoryCartRepository({user_id: cart})
        rec_service = RecommendationService(FakeRecommendationRepository())
        product_service = ProductService(
            InMemoryProductRepository([p1, p2]),
            InMemoryEventBus(),
            NoopAnalyticsCache(),
            rec_service,
        )
        cart_service = CartService(
            cart_repository=cart_repo,
            product_service=product_service,
            event_bus=InMemoryEventBus(),
            recommendation_service=rec_service,
        )

        result = cart_service.get_recommendations(user_id=user_id)

        assert result.items == []
        assert result.offset == 0
        assert result.limit == 10


class FakeUserService:
    def __init__(self, users: dict[UUID, UserResponseDto]) -> None:
        self._users = users

    def get_by_id(self, user_id: UUID) -> UserResponseDto:
        return self._users[user_id]


class TestRecommendationsHttpEndpoints:
    def _build_client(
        self,
        product_service: ProductService,
        cart_service: CartService,
        user_service: FakeUserService,
        token_service: JwtTokenService,
    ) -> TestClient:
        app = FastAPI()
        setup_exception_handlers(app)
        app.add_middleware(authentication_middleware(token_service=token_service))
        app.include_router(product_router, prefix="/api")
        app.include_router(cart_router, prefix="/api")
        app.dependency_overrides[get_product_service] = lambda: product_service
        app.dependency_overrides[get_cart_service] = lambda: cart_service
        app.dependency_overrides[get_user_service] = lambda: user_service
        return TestClient(app)

    def test_product_search_recommendations_and_cart_recommendations_endpoints(
        self,
    ) -> None:
        p1, p2, p3, p4, p5 = _make_products()
        student_id = uuid4()
        admin_id = uuid4()
        base_time = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

        product_repo = InMemoryProductRepository([p1, p2, p3, p4, p5])
        cart_repo = InMemoryCartRepository(
            {
                student_id: Cart(
                    user_id=student_id,
                    cart_products=[
                        CartProduct(p1.id, 1, updated_at=base_time),
                        CartProduct(
                            p2.id, 1, updated_at=base_time + timedelta(minutes=2)
                        ),
                    ],
                )
            }
        )
        rec_repo = FakeRecommendationRepository(
            user_recommendations={
                student_id: [
                    RecommendedProductDto(product_id=p4.id, score=0.9),
                    RecommendedProductDto(product_id=p5.id, score=0.8),
                ]
            },
            common_neighbors=[
                RecommendedProductDto(product_id=p5.id, score=4.2),
                RecommendedProductDto(product_id=p4.id, score=2.1),
            ],
            filtered_recommendations=[RecommendedProductDto(product_id=p1.id, score=0)],
        )

        recommendation_service = RecommendationService(rec_repo)
        product_service = ProductService(
            product_repository=product_repo,
            event_bus=InMemoryEventBus(),
            analytics_cache=NoopAnalyticsCache(),
            recommendation_service=recommendation_service,
        )
        cart_service = CartService(
            cart_repository=cart_repo,
            product_service=product_service,
            event_bus=InMemoryEventBus(),
            recommendation_service=recommendation_service,
        )
        user_service = FakeUserService(
            {
                student_id: UserResponseDto(
                    id=student_id,
                    name="Student",
                    email="student@example.com",
                    role=UserRole.STUDENT,
                ),
                admin_id: UserResponseDto(
                    id=admin_id,
                    name="Admin",
                    email="admin@example.com",
                    role=UserRole.ADMIN,
                ),
            }
        )
        token_service = JwtTokenService(
            secret_key="test-secret-key-12345678901234567890",
            algorithm="HS256",
            expire_minutes=30,
        )
        student_token = token_service.create_access_token(student_id, UserRole.STUDENT)
        admin_token = token_service.create_access_token(admin_id, UserRole.ADMIN)
        student_headers = {"Authorization": f"Bearer {student_token}"}
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        client = self._build_client(
            product_service, cart_service, user_service, token_service
        )

        # 1. Authenticated catalog search with sort_by="recommendations"
        resp_auth = client.post(
            "/api/products/search",
            headers=student_headers,
            json={"sort_by": "recommendations", "limit": 3},
        )
        assert resp_auth.status_code == 200
        assert [item["id"] for item in resp_auth.json()["items"]] == [
            str(p4.id),
            str(p5.id),
        ]

        resp_filtered = client.post(
            "/api/products/search",
            headers=student_headers,
            json={"sort_by": "recommendations", "query": "Alpha Book"},
        )
        assert resp_filtered.status_code == 200
        assert [item["id"] for item in resp_filtered.json()["items"]] == [str(p1.id)]
        assert rec_repo.user_rec_filters[-1].query == "Alpha Book"
        resp_past_end = client.post(
            "/api/products/search",
            headers=student_headers,
            json={
                "sort_by": "recommendations",
                "query": "Alpha Book",
                "limit": 1,
                "offset": 1,
            },
        )
        assert resp_past_end.status_code == 200
        assert resp_past_end.json()["items"] == []

        # 2. Anonymous catalog search with sort_by="recommendations" -> popularity fallback
        resp_anon = client.post(
            "/api/products/search",
            json={"sort_by": "recommendations", "limit": 3},
        )
        assert resp_anon.status_code == 200
        assert [item["id"] for item in resp_anon.json()["items"]] == [
            str(p1.id),
            str(p2.id),
            str(p3.id),
        ]

        # 3. GET /api/users/me/cart/recommendations
        resp_cart_unauth = client.get("/api/users/me/cart/recommendations")
        assert resp_cart_unauth.status_code == 401

        resp_cart_me = client.get(
            "/api/users/me/cart/recommendations?limit=5",
            headers=student_headers,
        )
        assert resp_cart_me.status_code == 200
        cart_data = resp_cart_me.json()
        assert cart_data["offset"] == 0
        assert cart_data["limit"] == 5
        assert [item["id"] for item in cart_data["items"]] == [
            str(p5.id),
            str(p4.id),
        ]
        assert cart_data["items"][0]["name"] == p5.name

        # 4. Invalid limit -> 422
        resp_bad_limit = client.get(
            "/api/users/me/cart/recommendations?limit=0",
            headers=student_headers,
        )
        assert resp_bad_limit.status_code == 422

        # 5. Admin endpoint GET /api/users/{user_id}/cart/recommendations
        resp_forbidden = client.get(
            f"/api/users/{student_id}/cart/recommendations",
            headers=student_headers,
        )
        assert resp_forbidden.status_code == 403

        resp_admin = client.get(
            f"/api/users/{student_id}/cart/recommendations",
            headers=admin_headers,
        )
        assert resp_admin.status_code == 200
        assert len(resp_admin.json()["items"]) == 2
