-- Latest per-GPU Kubernetes workload allocations reported by gpu-reporter-k8s.
-- Kept as current state (replaced per host+GPU on each report) rather than
-- appended to the 30-day gpu_snapshots history table.
CREATE TABLE IF NOT EXISTS gpu_allocations (
    hostname        TEXT NOT NULL,
    gpu_index       INTEGER NOT NULL CHECK (gpu_index >= 0),
    allocation_key  TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('public', 'other')),
    pod_name        TEXT,
    pipeline        TEXT,
    build_number    INTEGER CHECK (build_number IS NULL OR build_number >= 1),
    job_uuid        TEXT,
    job_url         TEXT,
    queue           TEXT,
    mem_quota_mb    DOUBLE PRECISION NOT NULL CHECK (mem_quota_mb >= 0),
    mem_used_mb     DOUBLE PRECISION CHECK (mem_used_mb IS NULL OR mem_used_mb >= 0),
    reported_at     TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (hostname, gpu_index, allocation_key)
);

CREATE INDEX IF NOT EXISTS idx_gpu_allocations_reported
    ON gpu_allocations (reported_at DESC);

ALTER TABLE gpu_allocations ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    api_role name;
BEGIN
    FOREACH api_role IN ARRAY ARRAY['anon'::name, 'authenticated'::name]
    LOOP
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON TABLE gpu_allocations FROM %I', api_role);
        END IF;
    END LOOP;
END;
$$;
