-- A left join distinguishes an empty result from an incompatible index.
SELECT i.index_version, c.document_id, c.version, c.chunk_id, c.scope,
       c.tenant_id, c.source_kind, c.title, c.text, c.terms,
       1 - (c.embedding <=> %(vector)s::vector) AS dense_score,
       tsvector_to_array(to_tsvector('russian', %(query)s)) AS query_terms
FROM rag_index i
LEFT JOIN knowledge_chunks c
    ON c.scope = 'public' AND c.tenant_id IS NULL
   AND (%(note_pattern)s::text IS NULL
        OR (c.title || ' ' || c.text) ~* %(note_pattern)s)
WHERE i.encoder = %(encoder)s
ORDER BY dense_score DESC, c.chunk_id
LIMIT %(pool_size)s
