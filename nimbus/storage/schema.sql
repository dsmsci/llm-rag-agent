CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS domain;

CREATE TABLE IF NOT EXISTS dialogs (
  space text NOT NULL,
  tenant_id text NOT NULL,
  user_id text NOT NULL,
  session text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (space, tenant_id, user_id, session)
);

CREATE TABLE IF NOT EXISTS agent_requests (
  request_id text PRIMARY KEY,
  space text NOT NULL,
  tenant_id text NOT NULL,
  user_id text NOT NULL,
  session text NOT NULL,
  idempotency_key text NOT NULL,
  body_hash text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  status text NOT NULL CHECK (status IN ('running','completed','failed','cancelled')),
  trace jsonb NOT NULL,
  response jsonb,
  FOREIGN KEY (space,tenant_id,user_id,session)
    REFERENCES dialogs(space,tenant_id,user_id,session),
  UNIQUE (space,tenant_id,user_id,idempotency_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS single_writer ON agent_requests(space,tenant_id,user_id,session)
  WHERE status='running';

CREATE TABLE IF NOT EXISTS messages (
  request_id text PRIMARY KEY REFERENCES agent_requests,
  memory_epoch text NOT NULL,
  question text NOT NULL,
  answer text NOT NULL
);

-- One immutable snapshot is visible to an ordinary search at a time.
CREATE TABLE IF NOT EXISTS rag_index (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    index_version text NOT NULL,
    encoder text NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_chunks (
    document_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    chunk_id text NOT NULL,
    scope text NOT NULL CHECK (scope = 'public'),
    tenant_id text CHECK (tenant_id IS NULL),
    source_kind text NOT NULL,
    title text NOT NULL,
    text text NOT NULL,
    terms text[] NOT NULL,
    start_char integer NOT NULL CHECK (start_char >= 0),
    end_char integer NOT NULL,
    embedding vector(1024) NOT NULL,
    PRIMARY KEY (document_id, version, chunk_id),
    CHECK (end_char - start_char = length(text))
);

CREATE TABLE IF NOT EXISTS memory_facts (
    space text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    memory_key text NOT NULL,
    memory_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    value text,
    version integer NOT NULL DEFAULT 1,
    deleted boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (space, tenant_id, user_id, memory_key),
    CHECK (deleted = (value IS NULL))
);

-- A stale vector cannot supply the actual value of a fact.
CREATE TABLE IF NOT EXISTS memory_index (
    memory_id uuid PRIMARY KEY REFERENCES memory_facts ON DELETE CASCADE,
    version integer NOT NULL,
    encoder text NOT NULL,
    embedding vector(1024) NOT NULL
);

-- Tables owned by the HTTP service. Only immutable service identifiers are
-- shared across runs. A space contains its own complete copy of the state.
CREATE TABLE IF NOT EXISTS domain.accounts (
    space text NOT NULL,
    tenant_id text NOT NULL,
    name text NOT NULL,
    plan text NOT NULL,
    region text NOT NULL,
    storage_used_gib integer NOT NULL,
    storage_limit_gib integer NOT NULL,
    PRIMARY KEY (space, tenant_id)
);

CREATE TABLE IF NOT EXISTS domain.statuses (
    space text NOT NULL,
    service_id text NOT NULL,
    region text NOT NULL,
    status text NOT NULL,
    incident_id text,
    description text NOT NULL,
    PRIMARY KEY (space, service_id, region)
);

CREATE TABLE IF NOT EXISTS domain.tickets (
    space text NOT NULL,
    ticket_id text NOT NULL,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    service_id text NOT NULL,
    subject text NOT NULL,
    description text NOT NULL,
    priority text NOT NULL,
    status text NOT NULL,
    proposal_id text,
    PRIMARY KEY (space, ticket_id),
    UNIQUE (space, proposal_id),
    FOREIGN KEY (space, tenant_id) REFERENCES domain.accounts
);

-- Agent state. A proposal is immutable: edits require a fresh proposal_id.
CREATE TABLE IF NOT EXISTS proposals (
    space text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    session text NOT NULL,
    proposal_id text NOT NULL,
    draft jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('pending', 'superseded', 'confirmed')),
    PRIMARY KEY (space, proposal_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_pending_proposal
    ON proposals (space, tenant_id, user_id, session) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS action_confirmations (
    space text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    idempotency_key text NOT NULL,
    proposal_id text NOT NULL,
    PRIMARY KEY (space, tenant_id, user_id, idempotency_key),
    FOREIGN KEY (space, proposal_id) REFERENCES proposals
);
