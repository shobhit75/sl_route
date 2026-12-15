-- PostgreSQL + pgvector schema mirroring engine/store.py (SQLite runtime). NOT executed by the test suite:
-- the runtime default is SQLite; this is the production target. Validate with `make pg-check` against a pgvector instance.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE documents (
  id text PRIMARY KEY, tenant_id text NOT NULL, source_ref text NOT NULL, title text NOT NULL, kind text NOT NULL,
  content_hash text NOT NULL, access_roles text[] NOT NULL CHECK (cardinality(access_roles) > 0),  -- deny by default
  attrs jsonb NOT NULL DEFAULT '{}', retention_until timestamptz, revoked boolean NOT NULL DEFAULT false,
  deleted_at timestamptz, version int NOT NULL DEFAULT 1, updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, source_ref)
);
CREATE TABLE chunks (
  id text PRIMARY KEY, doc_id text NOT NULL REFERENCES documents(id) ON DELETE CASCADE, tenant_id text NOT NULL,
  ord int NOT NULL, text text NOT NULL, embedding vector(256) NOT NULL, embed_version text NOT NULL,
  revoked boolean NOT NULL DEFAULT false, deleted_at timestamptz
);
CREATE INDEX chunks_tenant_ver ON chunks (tenant_id, embed_version);
CREATE INDEX chunks_embedding_hnsw ON chunks USING hnsw (embedding vector_cosine_ops);

-- Defence in depth: even a buggy query cannot cross tenants. The app sets `SET app.tenant_id = '<tenant>'` per connection.
ALTER TABLE documents ENABLE ROW LEVEL SECURITY; ALTER TABLE documents FORCE ROW LEVEL SECURITY;
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;    ALTER TABLE chunks FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON documents USING (tenant_id = current_setting('app.tenant_id', true));
CREATE POLICY tenant_isolation ON chunks    USING (tenant_id = current_setting('app.tenant_id', true));

-- Reference retrieval query (role + lifecycle filtering BEFORE similarity ordering):
--   SELECT c.id, c.text, 1 - (c.embedding <=> $1) AS score
--   FROM chunks c JOIN documents d ON d.id = c.doc_id
--   WHERE c.tenant_id = current_setting('app.tenant_id') AND c.embed_version = $2
--     AND c.deleted_at IS NULL AND d.deleted_at IS NULL AND NOT c.revoked AND NOT d.revoked
--     AND (d.retention_until IS NULL OR d.retention_until > now())
--     AND ($3 = ANY (d.access_roles) OR '*' = ANY (d.access_roles))
--   ORDER BY c.embedding <=> $1 LIMIT $4;

CREATE TABLE ai_requests (  -- metadata only: hashes, versions, tokens; never prompt/response content
  correlation_id text NOT NULL, tenant_id text NOT NULL, user_id text NOT NULL, role text NOT NULL, route text NOT NULL,
  prompt_id text, prompt_version text, prompt_hash text, provider text, model text, status text NOT NULL,
  degraded boolean NOT NULL DEFAULT false, attempts int NOT NULL DEFAULT 1, latency_ms double precision,
  prompt_tokens int, completion_tokens int, error_code text, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ai_requests_corr ON ai_requests (correlation_id);
CREATE TABLE audit_events (
  id text PRIMARY KEY, ts timestamptz NOT NULL DEFAULT now(), correlation_id text, tenant_id text, actor text,
  event text NOT NULL, detail jsonb NOT NULL DEFAULT '{}'
);
-- Audit log is append-only for the application role:
REVOKE UPDATE, DELETE ON audit_events FROM PUBLIC;
