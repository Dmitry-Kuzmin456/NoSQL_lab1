from abc import ABC, abstractmethod
from uuid import UUID

from application.product.dto import ProductFilterDto

from .dto import RecommendedProductDto


class IRecommendationRepository(ABC):
    """Интерфейс графового репозитория рекомендаций (Neo4j)."""

    @abstractmethod
    def get_user_recommendations(
        self,
        user_id: UUID,
        limit: int = 50,
        offset: int = 0,
        filter_dto: ProductFilterDto | None = None,
    ) -> list[RecommendedProductDto] | None:
        """Получить персональные рекомендации товаров для пользователя.
        Возвращает товары в порядке убывания score (сортировка и пагинация
        выполняются на стороне Neo4j). Учитывает расширение по цепочке недавних
        действий пользователя (сопутствующие товары и переходы с затуханием по
        удалённости), сходство пользователей по коэффициенту Жаккара и ценовые
        сегменты категорий для холодного старта. None означает недоступность графа.
        """
        raise NotImplementedError

    @abstractmethod
    def find_common_neighbors(
        self,
        product_ids: list[UUID],
        limit: int = 10,
    ) -> list[RecommendedProductDto]:
        """Найти общих соседей для списка товаров в графе (совместные покупки / переходы).
        Возвращает товары в порядке убывания score (сортировка выполняется на стороне Neo4j).
        """
        raise NotImplementedError
