from functools import cache

from neo4j import Driver, GraphDatabase

from infrastructure.environment.settings import settings


@cache
def get_neo4j_driver() -> Driver:
    config = settings.neo4j
    return GraphDatabase.driver(
        config.uri,
        auth=(config.user, config.password),
        connection_timeout=2.0,
        connection_acquisition_timeout=3.0,
        max_transaction_retry_time=0.0,
    )


def close_neo4j_driver() -> None:
    get_neo4j_driver().close()
    get_neo4j_driver.cache_clear()
