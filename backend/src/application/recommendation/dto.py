from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class RecommendedProductDto:
    product_id: UUID
    score: float = 0.0
