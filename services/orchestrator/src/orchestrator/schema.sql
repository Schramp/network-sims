-- Work queue (docs/contracts.md section 5). Idempotent: applied at every start.
CREATE TABLE IF NOT EXISTS schema_version (version int PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE IF NOT EXISTS job (
  job_id         text PRIMARY KEY,               -- sha256:... = job_id(request, implementation, version)
  type           text NOT NULL,
  implementation text NOT NULL,
  version        text NOT NULL,
  request        jsonb NOT NULL,                 -- JobRequest
  view_ids       text[] NOT NULL DEFAULT '{}',   -- terrain views used (cache-aware claiming)
  priority       smallint NOT NULL,              -- 0 interactive, 1 batch
  status         text NOT NULL CHECK (status IN ('queued','running','done','failed','cancelled')),
  attempt        int NOT NULL DEFAULT 0,
  lease_id       uuid,
  lease_expires  timestamptz,
  worker_id      text,
  progress       real NOT NULL DEFAULT 0,
  result         jsonb,                          -- JobResult
  error          jsonb,                          -- JobError
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS job_claim ON job (type, implementation, version, priority, created_at) WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS job_lease ON job (lease_expires) WHERE status = 'running';

INSERT INTO schema_version (version) VALUES (1) ON CONFLICT DO NOTHING;
