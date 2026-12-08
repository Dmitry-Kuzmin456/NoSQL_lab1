from functools import cache
from typing import Annotated
from uuid import UUID

from fastapi import Depends

from application.recommendation.dto import RecommendedProductDto
from application.recommendation.repository import IRecommendationRepository
from application.recommendation.service import RecommendationService


class _NoopRecommendationRepository(IRecommendationRepository):
    """Временная заглушка до подключения реализации графового репозитория (Neo4j)."""

    def get_user_recommendations(
        self,
        user_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RecommendedProductDto]:
        return []

    def find_common_neighbors(
        self,
        product_ids: list[UUID],
        limit: int = 10,
    ) -> list[RecommendedProductDto]:
        return []


@cache
def get_recommendation_repository() -> IRecommendationRepository:
    """Вернуть графовый репозиторий рекомендаций (Neo4j)."""
    return _NoopRecommendationRepository()


RecommendationRepositoryDep = Annotated[
    IRecommendationRepository,
    Depends(get_recommendation_repository),
]


def get_recommendation_service(
    recommendation_repository: RecommendationRepositoryDep,
) -> RecommendationService:
    return RecommendationService(
        recommendation_repository=recommendation_repository,
    )


RecommendationServiceDep = Annotated[
    RecommendationService,
    Depends(get_recommendation_service),
]
