CREATE CONSTRAINT user_id_unique IF NOT EXISTS
FOR (u:User) REQUIRE u.id IS UNIQUE;

CREATE CONSTRAINT product_id_unique IF NOT EXISTS
FOR (p:Product) REQUIRE p.id IS UNIQUE;

CREATE CONSTRAINT action_id_unique IF NOT EXISTS
FOR (a:Action) REQUIRE a.id IS UNIQUE;

CREATE CONSTRAINT category_segment_id_unique IF NOT EXISTS
FOR (s:CategorySegment) REQUIRE s.id IS UNIQUE;

CREATE RANGE INDEX action_timestamp IF NOT EXISTS
FOR (a:Action) ON (a.timestamp);
