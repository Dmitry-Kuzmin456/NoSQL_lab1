MATCH (seed:Product {id: 'product-1'}),
      (next:Product {id: 'product-2'}),
      (shared:Product {id: 'product-3'}),
      (peer_item:Product {id: 'product-' + toString($middle + 1)}),
      (related:Product {id: 'product-' + toString($middle + 2)}),
      (segment_item:Product {id: 'product-' + toString($middle + 3)})
CREATE (user:User {id: 'benchmark-user'})-[:LAST_ACTION]->(last:Action)
          -[:TARGETS {action_weight: 2.0}]->(seed),
       (last)-[:PREV_ACTION]->(:Action)-[:TARGETS {action_weight: 0.0}]->(seed),
       (user)-[:INTERESTED_IN]->(shared)<-[:INTERESTED_IN]-(:User)
          -[:INTERESTED_IN]->(peer_item),
       (seed)-[:NEXT_PRODUCT {weight: 1.0}]->(next)
          -[:CO_PURCHASED {co_count: 2}]->(related),
       (seed)-[:IN_SEGMENT]->(:CategorySegment)<-[:IN_SEGMENT]-(segment_item)
