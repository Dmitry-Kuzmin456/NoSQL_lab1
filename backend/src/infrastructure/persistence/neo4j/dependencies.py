from functools import cache

from infrastructure.environment.settings import settings
from infrastructure.event_bus.dependencies import get_event_bus
from infrastructure.http.cart.dependencies import get_cart_repository
from infrastructure.http.favourites.dependencies import get_favourites_repository
from infrastructure.http.order.dependencies import get_order_repository
from infrastructure.http.product.category.dependencies import get_category_repository
from infrastructure.http.product.dependencies import get_product_repository
from infrastructure.http.user.dependencies import get_user_repository

from .connection import get_neo4j_driver
from .projection import Neo4jProjection
from .projection_repository import Neo4jProjectionRepository


@cache
def get_neo4j_projection() -> Neo4jProjection:
    return Neo4jProjection(
        Neo4jProjectionRepository(get_neo4j_driver, settings.neo4j.database),
        get_event_bus(),
        get_product_repository(),
        get_category_repository(),
        get_user_repository(),
        get_cart_repository(),
        get_favourites_repository(),
        get_order_repository(),
        shared_categories=settings.app_version >= 2,
    )
