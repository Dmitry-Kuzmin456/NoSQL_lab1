import logging
from typing import Any
from uuid import UUID

from neo4j import Driver, RoutingControl
from neo4j.exceptions import ServiceUnavailable, SessionExpired

from application.product.dto import ProductFilterDto
from application.recommendation.dto import RecommendedProductDto
from application.recommendation.repository import IRecommendationRepository

logger = logging.getLogger(__name__)

_COMMON_NEIGHBORS = """
UNWIND $product_ids AS product_id
MATCH (source:Product {id: product_id})
MATCH (source)-[link:CO_PURCHASED|NEXT_PRODUCT]-(candidate:Product)
WHERE (type(link) = 'CO_PURCHASED' OR startNode(link) = source)
  AND NOT candidate.id IN $product_ids
WITH candidate, count(DISTINCT source) AS matched,
     sum(coalesce(link.co_count, link.weight, 1.0)) AS score
WHERE matched = size($product_ids)
RETURN candidate.id AS product_id, score
ORDER BY score DESC, product_id
LIMIT $limit
"""

_USER_RECOMMENDATIONS = """
CALL () {
    MATCH (p:Product)
    {product_filter}
    RETURN p, true AS eligible, 0.0 AS score

    UNION ALL

    MATCH (user:User {id: $user_id})
    WITH user,
         COLLECT {
             MATCH (user)-[:INTERESTED_IN]->(product:Product)
             RETURN DISTINCT product
         } AS interests,
         COLLECT {
             MATCH history = (user)-[:LAST_ACTION]->(:Action)
                 -[:PREV_ACTION*0..9]->(:Action)-[target:TARGETS]->(product:Product)
             WHERE coalesce(target.action_weight, 1.0) > 0
             WITH product,
                  max(toFloat(coalesce(target.action_weight, 1.0)) / (length(history) - 1)) AS score
             RETURN {product: product, score: score}
         } AS recent
    CALL (user, interests, recent) {
        UNWIND recent AS entry
        WITH entry.product AS seed, entry.score AS seed_score
        MATCH path = (seed)
            ((source:Product)-[step:CO_PURCHASED|NEXT_PRODUCT]-(destination:Product)
             WHERE type(step) = 'CO_PURCHASED' OR startNode(step) = source){1,3}
            (candidate:Product)
        WHERE candidate <> seed
        WITH seed, seed_score, candidate, min(length(path)) AS distance
        RETURN candidate, sum(seed_score / distance) AS score

        UNION ALL

        MATCH (user)-[:INTERESTED_IN]->(shared:Product)<-[:INTERESTED_IN]-(peer:User)
        WHERE peer <> user
        WITH peer, count(DISTINCT shared) AS intersection
        WITH intersection, COLLECT {
            MATCH (peer)-[:INTERESTED_IN]->(product:Product)
            RETURN DISTINCT product
        } AS peer_interests
        WITH peer_interests,
             toFloat(intersection) / (size(interests) + size(peer_interests) - intersection)
             AS similarity
        UNWIND peer_interests AS candidate
        WITH candidate, similarity
        WHERE NOT candidate IN interests
        RETURN candidate, sum(similarity) AS score

        UNION ALL

        UNWIND interests + [entry IN recent | entry.product] AS seed
        MATCH (seed)-[:IN_SEGMENT]->(:CategorySegment)<-[:IN_SEGMENT]-(candidate:Product)
        WHERE candidate <> seed
        RETURN DISTINCT candidate, 0.1 AS score
    }
    RETURN candidate AS p, false AS eligible, score
}
WITH p, sum(score) AS score, count(CASE WHEN eligible THEN 1 END) AS matches
WHERE matches > 0
RETURN p.id AS product_id, score
ORDER BY score DESC, CASE WHEN score = 0 THEN coalesce(p.orders_count, 0) END DESC,
         product_id
SKIP $offset
LIMIT $limit
"""


def build_user_recommendations_query(
    filters: ProductFilterDto,
) -> tuple[str, dict[str, Any]]:
    conditions = []
    parameters: dict[str, Any] = {}
    if filters.min_price is not None:
        conditions.append("p.price >= $min_price")
        parameters["min_price"] = float(filters.min_price)
    if filters.max_price is not None:
        conditions.append("p.price <= $max_price")
        parameters["max_price"] = float(filters.max_price)
    if filters.in_stock_only:
        conditions.append("p.quantity > 0")
    if filters.query and (query := filters.query.strip()):
        conditions.append(
            "(toLower(p.name) CONTAINS $search_text OR "
            "toLower(coalesce(p.description, '')) CONTAINS $search_text)"
        )
        parameters["search_text"] = query.lower()
    if filters.category_ids:
        conditions.append(
            "EXISTS { MATCH (p)-[:IN_SEGMENT]->(s:CategorySegment) "
            "WHERE s.category_id IN $category_ids }"
        )
        parameters["category_ids"] = [
            str(category_id) for category_id in filters.category_ids
        ]
    if (created_from := filters.created_from_inclusive) is not None:
        conditions.append("p.created_at >= $created_from")
        parameters["created_from"] = created_from
    if (created_to := filters.created_to_exclusive) is not None:
        conditions.append("p.created_at < $created_to")
        parameters["created_to"] = created_to
    where = "WHERE " + "\n      AND ".join(conditions) if conditions else ""
    return _USER_RECOMMENDATIONS.replace("{product_filter}", where), parameters


class Neo4jRecommendationRepository(IRecommendationRepository):
    def __init__(self, driver: Driver, database: str) -> None:
        self._driver = driver
        self._database = database

    def get_user_recommendations(
        self,
        user_id: UUID,
        limit: int = 50,
        offset: int = 0,
        filter_dto: ProductFilterDto | None = None,
    ) -> list[RecommendedProductDto] | None:
        query, parameters = build_user_recommendations_query(
            filter_dto or ProductFilterDto()
        )
        return self._read(
            query, user_id=str(user_id), limit=limit, offset=offset, **parameters
        )

    def find_common_neighbors(
        self, product_ids: list[UUID], limit: int = 10
    ) -> list[RecommendedProductDto]:
        if not product_ids:
            return []
        return (
            self._read(
                _COMMON_NEIGHBORS,
                product_ids=[
                    str(product_id) for product_id in dict.fromkeys(product_ids)
                ],
                limit=limit,
            )
            or []
        )

    def _read(
        self, query: str, **parameters: Any
    ) -> list[RecommendedProductDto] | None:
        try:
            records, _, _ = self._driver.execute_query(
                query,
                parameters_=parameters,
                database_=self._database,
                routing_=RoutingControl.READ,
            )
        except (ServiceUnavailable, SessionExpired) as exc:
            logger.warning("Граф рекомендаций недоступен: %s", exc)
            return None

        return [
            RecommendedProductDto(
                product_id=UUID(record["product_id"]), score=float(record["score"])
            )
            for record in records
        ]
