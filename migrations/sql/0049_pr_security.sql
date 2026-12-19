-- PR & Buildkite security watcher state: per-head verdicts, maintainer
-- allowlists, Buildkite abuse signals, and scan cursors across watched
-- vllm-project repositories and pipelines.
ALTER TABLE alerting_notification_outbox
    DROP CONSTRAINT IF EXISTS alerting_notification_outbox_path_check;
ALTER TABLE alerting_notification_outbox
    ADD CONSTRAINT alerting_notification_outbox_path_check
    CHECK (
        alert_path IN (
            'fast_ci',
            'full_ci',
            'main_ci',
            'infra',
            'selector',
            'triage',
            'pr_security'
        )
    );

CREATE TABLE IF NOT EXISTS alerting_pr_security_cursors (
    cursor_key   text PRIMARY KEY,
    cursor_value timestamptz NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS alerting_pr_security_heads (
    repo               text NOT NULL,
    pr_number          integer NOT NULL,
    head_sha           text NOT NULL,
    base_sha           text NOT NULL,
    author             text NOT NULL,
    author_association text NOT NULL,
    risk_gate          text NOT NULL CHECK (risk_gate IN ('skip', 'scan')),
    verdict            text NOT NULL
        CHECK (verdict IN ('benign', 'needs_review', 'confirmed_attack')),
    reason             text NOT NULL,
    red_flags          text[] NOT NULL DEFAULT '{}',
    closed_pr          boolean NOT NULL DEFAULT false,
    cancelled_gha_runs integer NOT NULL DEFAULT 0,
    gha_cancel_pending boolean NOT NULL DEFAULT false,
    alert_delivery_id  text,
    evaluated_at       timestamptz NOT NULL,
    updated_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, pr_number, head_sha)
);

CREATE INDEX IF NOT EXISTS alerting_pr_security_heads_commit_idx
    ON alerting_pr_security_heads (head_sha);

CREATE INDEX IF NOT EXISTS alerting_pr_security_heads_pr_latest_idx
    ON alerting_pr_security_heads (repo, pr_number, evaluated_at DESC);

CREATE TABLE IF NOT EXISTS alerting_pr_security_allowlist (
    repo         text NOT NULL,
    pr_number    integer NOT NULL,
    reopened_by  text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, pr_number)
);

CREATE TABLE IF NOT EXISTS alerting_pr_security_buildkite_signals (
    pipeline_slug     text NOT NULL,
    build_number      integer NOT NULL,
    commit_sha        text NOT NULL,
    severity          text NOT NULL
        CHECK (severity IN ('none', 'soft_anomaly', 'hard_evidence')),
    reason            text NOT NULL,
    cancelled         boolean NOT NULL DEFAULT false,
    alert_delivery_id text,
    observed_at       timestamptz NOT NULL,
    updated_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (pipeline_slug, build_number)
);

CREATE INDEX IF NOT EXISTS alerting_pr_security_bk_commit_idx
    ON alerting_pr_security_buildkite_signals (commit_sha);

-- These tables are reachable only through trusted server-side connections.
ALTER TABLE public.alerting_pr_security_cursors ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alerting_pr_security_heads ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alerting_pr_security_allowlist ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alerting_pr_security_buildkite_signals ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    api_role name;
    protected_tables constant text :=
        'public.alerting_pr_security_cursors, public.alerting_pr_security_heads, public.alerting_pr_security_allowlist, public.alerting_pr_security_buildkite_signals';
BEGIN
    FOREACH api_role IN ARRAY ARRAY['anon'::name, 'authenticated'::name]
    LOOP
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON TABLE %s FROM %I',
                protected_tables,
                api_role
            );
        END IF;
    END LOOP;
END;
$$;
