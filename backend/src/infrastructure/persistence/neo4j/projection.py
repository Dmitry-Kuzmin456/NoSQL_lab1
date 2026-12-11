from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC
from threading import Lock
from typing import Any
from uuid import UUID

from application.cart.repository import ICartRepository
from application.category.repository import ICategoryRepository
from application.event_bus import IEventBus
from application.favourites.repository import IFavouritesRepository
from application.order.repository import IOrderRepository
from application.product.dto import ProductFilterDto, ProductSortBy
from application.product.repository import IProductRepository
from application.user.repository import IUserRepository
from domain.history import OperationEvent
from domain.history import OperationType as Operation
from domain.order import OrderStatus
from domain.product import Product
from domain.user import User

from .projection_repository import Neo4jProjectionRepository, ProjectionChanges

_PRODUCT_EVENTS = {
    Operation.CREATE_PRODUCT,
    Operation.UPDATE_PRODUCT,
    Operation.DELETE_PRODUCT,
    Operation.ASSIGN_PRODUCT_CATEGORY,
    Operation.REMOVE_PRODUCT_CATEGORY,
    Operation.RESERVE_STOCK,
    Operation.RESTORE_STOCK,
}
_CATEGORY_EVENTS = {
    Operation.CREATE_CATEGORY,
    Operation.UPDATE_CATEGORY,
    Operation.DELETE_CATEGORY,
}
_ATTACHMENT_EVENTS = {
    Operation.UPLOAD_ATTACHMENT,
    Operation.UPDATE_ATTACHMENT,
    Operation.DELETE_ATTACHMENT,
}
_ORDER_EVENTS = {
    Operation.CREATE_ORDER,
    Operation.APPROVE_ORDER,
    Operation.CANCEL_ORDER,
    Operation.REJECT_ORDER,
}
_INTERACTION_EVENTS = {
    Operation.ADD_CART_ITEM,
    Operation.UPDATE_CART_ITEM,
    Operation.REMOVE_CART_ITEM,
    Operation.CLEAR_CART,
    Operation.ADD_FAVOURITE,
    Operation.REMOVE_FAVOURITE,
    Operation.CLEAR_FAVOURITES,
    Operation.CHECKOUT,
}
_POSITIVE_EVENTS = {
    Operation.ADD_CART_ITEM,
    Operation.UPDATE_CART_ITEM,
    Operation.ADD_FAVOURITE,
    Operation.CREATE_ORDER,
}
_DELETE_USER_EVENTS = {Operation.DELETE_ACCOUNT, Operation.ADMIN_DELETE_USER}


@dataclass(frozen=True)
class InterestProfile:
    user: User
    cart: set[UUID]
    favourites: set[UUID]
    purchases: Counter[UUID]

    @property
    def product_ids(self) -> set[UUID]:
        return self.cart | self.favourites | self.purchases.keys()

    def rows(self) -> list[dict[str, Any]]:
        return [
            {
                "product_id": str(product_id),
                "in_cart": product_id in self.cart,
                "favourited": product_id in self.favourites,
                "purchased_count": self.purchases[product_id],
                "score": (product_id in self.cart)
                + (product_id in self.favourites)
                + self.purchases[product_id],
            }
            for product_id in self.product_ids
        ]


class Neo4jProjection:
    """Проекция каталога и действий из основных хранилищ."""

    def __init__(
        self,
        repository: Neo4jProjectionRepository,
        event_bus: IEventBus,
        products: IProductRepository,
        categories: ICategoryRepository,
        users: IUserRepository,
        carts: ICartRepository,
        favourites: IFavouritesRepository,
        orders: IOrderRepository,
        *,
        shared_categories: bool,
    ) -> None:
        self._repository = repository
        self._products = products
        self._categories = categories
        self._users = users
        self._carts = carts
        self._favourites = favourites
        self._orders = orders
        self._shared_categories = shared_categories
        self._lock = Lock()
        event_bus.subscribe(OperationEvent, self.handle_event)

    def sync_catalog(self) -> None:
        batch_size = 100
        offset = 0
        while True:
            with self._lock:
                products = self._products.list(
                    ProductFilterDto(
                        sort_by=ProductSortBy.NEWEST, offset=offset, limit=batch_size
                    )
                )
                if products:
                    self._repository.upsert_products(self._product_rows(products))
            if len(products) < batch_size:
                return
            offset += len(products)

    def handle_event(self, event: OperationEvent) -> None:
        # Снимки исходных данных и запись графа идут последовательно внутри процесса.
        with self._lock:
            actor = self._users.get_by_id(event.user_id)
            order = (
                self._orders.get_by_id(event.target_id)
                if event.action in _ORDER_EVENTS and event.target_id is not None
                else None
            )
            checkout_products = (
                {
                    UUID(product_id)
                    for product_id in event.details.get("product_ids", [])
                }
                if event.action == Operation.CHECKOUT
                else set()
            )
            targets = set(checkout_products)
            if order is not None:
                targets.add(order.product_id)
            elif event.action in _CATEGORY_EVENTS | _ATTACHMENT_EVENTS:
                targets.add(UUID(event.details["product_id"]))
            elif (
                event.action in _PRODUCT_EVENTS | _INTERACTION_EVENTS
                and event.target_id
            ):
                targets.add(event.target_id)

            profile = None
            if order is not None:
                owner = (
                    actor
                    if order.user_id == event.user_id
                    else self._users.get_by_id(order.user_id)
                )
                if owner is not None:
                    profile = self._profile(owner)
            elif actor is not None and event.action in _INTERACTION_EVENTS:
                profile = self._profile(actor)

            product_ids = targets | (
                profile.product_ids if profile is not None else set()
            )
            deleted_product = (
                event.target_id if event.action == Operation.DELETE_PRODUCT else None
            )
            if deleted_product is not None:
                product_ids.discard(deleted_product)
            products = self._product_rows(
                product
                for product_id in sorted(product_ids)
                if (product := self._products.get_by_id(product_id)) is not None
            )
            existing_ids = {row["id"] for row in products}
            self._repository.apply(
                ProjectionChanges(
                    event=event,
                    actor=actor,
                    products=products,
                    interest_user=profile.user if profile is not None else None,
                    interests=profile.rows() if profile is not None else [],
                    targets=sorted(existing_ids.intersection(map(str, targets))),
                    checkout_products=checkout_products,
                    action_weight=1.0 if event.action in _POSITIVE_EVENTS else 0.0,
                    deleted_user_id=(event.target_id or event.user_id)
                    if event.action in _DELETE_USER_EVENTS
                    else None,
                    deleted_product_id=deleted_product,
                    renamed_category=self._category_rename(event, products),
                )
            )

    def _category_rename(
        self, event: OperationEvent, products: list[dict[str, Any]]
    ) -> tuple[str, str] | None:
        if event.action != Operation.UPDATE_CATEGORY or not self._shared_categories:
            return None
        category_id = str(event.target_id)
        return next(
            (
                (category_id, segment["category_name"])
                for row in products
                for segment in row["segments"]
                if segment["category_id"] == category_id
            ),
            None,
        )

    def _profile(self, user: User) -> InterestProfile:
        cart = self._carts.get_by_user_id(user.id)
        favourites = self._favourites.get_by_user_id(user.id)
        purchases: Counter[UUID] = Counter()
        for order in self._orders.get_by_user_id(user.id):
            if order.status in {OrderStatus.CREATED, OrderStatus.APPROVED}:
                purchases[order.product_id] += order.quantity
        return InterestProfile(
            user=user,
            cart={item.product_id for item in cart.cart_products} if cart else set(),
            favourites={item.product_id for item in favourites.products}
            if favourites
            else set(),
            purchases=purchases,
        )

    def _product_rows(self, products: Iterable[Product]) -> list[dict[str, Any]]:
        rows = []
        for product in products:
            created_at = product.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            tier = (
                "budget"
                if product.price < 5000
                else "standard"
                if product.price < 30000
                else "premium"
            )
            rows.append(
                {
                    "id": str(product.id),
                    "properties": {
                        "name": product.name,
                        "description": product.description,
                        "price": float(product.price),
                        "quantity": product.quantity,
                        "orders_count": product.orders_count,
                        "created_at": created_at,
                    },
                    "segments": [
                        {
                            "id": f"{category.id}:{tier}",
                            "category_id": str(category.id),
                            "category_name": category.name,
                            "price_tier": tier,
                        }
                        for category_id in product.category_ids
                        if (
                            category := self._categories.get_by_id(
                                product.id, category_id
                            )
                        )
                        is not None
                    ],
                }
            )
        return rows
