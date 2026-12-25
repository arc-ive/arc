-- Embeddings are 1024 numbers now (bge-m3 on Workers AI, or OpenAI asked for 1024).
-- Old vectors cannot be converted: drop the chunks. The application rebuilds them
-- from the stored documents when it starts.
DELETE FROM knowledge_chunks;
DROP INDEX IF EXISTS idx_knowledge_chunks_embedding;
ALTER TABLE knowledge_chunks ALTER COLUMN embedding TYPE vector(1024);
CREATE INDEX idx_knowledge_chunks_embedding
    ON knowledge_chunks USING hnsw (embedding vector_cosine_ops);
