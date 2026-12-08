from uuid import UUID

from .dto import RecommendedProductDto
from .repository import IRecommendationRepository


class RecommendationService:
    """Сервис рекомендаций на основе графового хранилища."""

    def __init__(
        self,
        recommendation_repository: IRecommendationRepository,
    ) -> None:
        self._recommendation_repository = recommendation_repository

    def get_user_recommendations(
        self,
        user_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RecommendedProductDto]:
        """Получить персональные рекомендации товаров (ID со score) для пользователя."""
        return self._recommendation_repository.get_user_recommendations(
            user_id=user_id,
            limit=limit,
            offset=offset,
        )

    def get_common_neighbors(
        self,
        product_ids: list[UUID],
        limit: int = 10,
    ) -> list[RecommendedProductDto]:
        """Получить общих соседей для списка товаров (ID со score)."""
        if len(product_ids) < 1:
            return []
        return self._recommendation_repository.find_common_neighbors(
            product_ids=product_ids,
            limit=limit,
        )
