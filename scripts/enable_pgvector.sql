-- Run in DBeaver against the jobpilot database using the postgres administrator.
-- Extension setup and a table-free retrieval smoke check; no business rows change.
DO $$
BEGIN
    IF current_database() <> 'jobpilot' THEN
        RAISE EXCEPTION 'Connect to the jobpilot database before enabling vector. Current database: %', current_database();
    END IF;
    EXECUTE 'CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public';
END
$$;

SELECT extversion AS pgvector_version
FROM pg_extension
WHERE extname = 'vector';

WITH samples(id, embedding) AS (
    VALUES ('first', '[1,0,0]'::vector), ('second', '[0,1,0]'::vector)
)
SELECT id, embedding <=> '[0.9,0.1,0]'::vector AS cosine_distance
FROM samples
ORDER BY cosine_distance;
-- Expected first result: first. These are query-local values, not a saved table.
