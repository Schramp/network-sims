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

-- v2: implementation registry (runners report their adapter's /info) and area simulations.
CREATE TABLE IF NOT EXISTS implementation (
  implementation text NOT NULL,
  version        text NOT NULL,
  info           jsonb NOT NULL,                 -- ComponentInfo
  last_seen      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (implementation, version)
);

CREATE TABLE IF NOT EXISTS area (
  area_id    text PRIMARY KEY,                   -- sha256 of the canonical area request
  name       text NOT NULL,
  request    jsonb NOT NULL,                     -- AreaRequest
  plan       jsonb NOT NULL,                     -- dataset, analysis CRS, grid, implementation
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS area_job (
  area_id    text NOT NULL REFERENCES area (area_id),
  job_id     text NOT NULL,
  source     jsonb NOT NULL,                     -- site id, x/y in analysis CRS, height, frequency
  cells      jsonb NOT NULL,                     -- Cell[] served by this radio source
  PRIMARY KEY (area_id, job_id)
);

INSERT INTO schema_version (version) VALUES (2) ON CONFLICT DO NOTHING;

-- v3: human-readable job label (not part of the job id; the latest non-empty label wins).
ALTER TABLE job ADD COLUMN IF NOT EXISTS label text;
CREATE INDEX IF NOT EXISTS job_type_status ON job (type, status, updated_at DESC);

INSERT INTO schema_version (version) VALUES (3) ON CONFLICT DO NOTHING;
