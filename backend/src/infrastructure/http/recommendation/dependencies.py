from typing import Annotated

from fastapi import Depends

from application.recommendation.repository import IRecommendationRepository
from application.recommendation.service import RecommendationService
from infrastructure.environment.settings import settings
from infrastructure.persistence.neo4j.connection import get_neo4j_driver
from infrastructure.persistence.neo4j.recommendation_repository import (
    Neo4jRecommendationRepository,
)


def get_recommendation_repository() -> IRecommendationRepository:
    return Neo4jRecommendationRepository(
        driver=get_neo4j_driver(),
        database=settings.neo4j.database,
    )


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
