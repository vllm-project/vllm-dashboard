-- ROCm CI alerts (alerting/docs/rocm.md): one Slack thread per problem in the
-- ROCm channel, fed by Buildkite, ClickHouse and the dashboard's snapshots.
-- The outbox gains thread replies and in-place edits; the worker's state
-- lives in the tables below. Counts are computed from the two ledgers on
-- every evaluation, never stored.
ALTER TABLE alerting_notification_outbox
    DROP CONSTRAINT IF EXISTS alerting_notification_outbox_path_check;
ALTER TABLE alerting_notification_outbox
    ADD CONSTRAINT alerting_notification_outbox_path_check
    CHECK (alert_path IN (
        'fast_ci', 'full_ci', 'main_ci', 'infra', 'selector', 'triage', 'rocm'
    ));

-- A reply posts in the Slack thread of `thread_parent`'s message; an edit
-- updates `edit_of`'s message in place. Both wait until that delivery is
-- settled; existing paths leave both NULL. The lease looks the target up by
-- its primary key, so no index is needed.
ALTER TABLE alerting_notification_outbox
    ADD COLUMN IF NOT EXISTS thread_parent text,
    ADD COLUMN IF NOT EXISTS edit_of text;

-- One ROCm job attempt of pipeline `ci` that failed or never started. Passes
-- live only in group results. Logs are never stored: only the one matched
-- line, cut to 300 characters.
CREATE TABLE IF NOT EXISTS alerting_rocm_attempts (
    job_uuid      text PRIMARY KEY,
    build_number  bigint NOT NULL,
    branch        text NOT NULL,
    -- main:<build>, pr:<number> or branch:<name>; see alerting/CONTEXT.md.
    unit          text NOT NULL,
    is_main       boolean NOT NULL,
    source        text NOT NULL CHECK (source IN ('otel', 'graphql', 'fivetran')),
    step_key      text,
    label         text NOT NULL,
    grp           text NOT NULL,
    queue         text NOT NULL,
    pool          text NOT NULL,
    created_at    timestamptz,
    runnable_at   timestamptz,
    started_at    timestamptz,
    finished_at   timestamptz NOT NULL,
    state         text NOT NULL,
    exit_status   integer,
    signal_reason text,
    soft_failed   boolean NOT NULL DEFAULT false,
    retried       boolean,
    retry_type    text,
    retry_source  text,
    retries_count integer,
    -- Automatic retry rules of the job ([{exit_status, signal_reason, limit}]).
    retry_rules   jsonb,
    -- NULL until known.
    stays_failed  boolean,
    node          text,
    enriched_at   timestamptz,
    read_status   text NOT NULL DEFAULT 'none'
        CHECK (read_status IN ('none', 'pending', 'read', 'not_read', 'skipped')),
    read_attempts integer NOT NULL DEFAULT 0,
    events_read   boolean NOT NULL DEFAULT false,
    signature     text,
    signature_class text,
    line          text CHECK (length(line) <= 300),
    event_text    text CHECK (length(event_text) <= 500),
    -- When a later attempt of the same job passed.
    recovered_at  timestamptz,
    observed_at   timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS alerting_rocm_attempts_finished_idx
    ON alerting_rocm_attempts (finished_at DESC);
CREATE INDEX IF NOT EXISTS alerting_rocm_attempts_grp_idx
    ON alerting_rocm_attempts (grp, finished_at DESC);
CREATE INDEX IF NOT EXISTS alerting_rocm_attempts_pool_idx
    ON alerting_rocm_attempts (pool, finished_at DESC);
CREATE INDEX IF NOT EXISTS alerting_rocm_attempts_pending_idx
    ON alerting_rocm_attempts (finished_at)
    WHERE read_status = 'pending' OR enriched_at IS NULL;

-- One group's result on one build (rules K, F, W and R). A build can hold
-- both: it failed the group, and a manual retry later passed it.
CREATE TABLE IF NOT EXISTS alerting_rocm_group_results (
    grp          text NOT NULL,
    build_number bigint NOT NULL,
    unit         text NOT NULL,
    is_main      boolean NOT NULL,
    result       text NOT NULL CHECK (result IN ('failed', 'passed')),
    tests_ran    boolean NOT NULL,
    at           timestamptz NOT NULL,
    PRIMARY KEY (grp, build_number, result)
);

CREATE INDEX IF NOT EXISTS alerting_rocm_group_results_at_idx
    ON alerting_rocm_group_results (grp, at DESC);
CREATE INDEX IF NOT EXISTS alerting_rocm_group_results_main_idx
    ON alerting_rocm_group_results (grp, at DESC)
    WHERE is_main;

-- One Slack thread per problem. Its ids are assigned by the engine, so a
-- retried evaluation reproduces them. The Slack ts lives on the root's
-- outbox row (`root_delivery_id`).
CREATE TABLE IF NOT EXISTS alerting_rocm_threads (
    thread_uid       text PRIMARY KEY,
    thread_key       text NOT NULL,
    class            text,
    subject          text NOT NULL,
    status           text NOT NULL CHECK (status IN ('open', 'resolved')),
    tier             text NOT NULL CHECK (tier IN ('P2', 'P1', 'P0')),
    peak_tier        text NOT NULL CHECK (peak_tier IN ('P2', 'P1', 'P0')),
    opened_at        timestamptz NOT NULL,
    resolved_at      timestamptz,
    reopened_at      timestamptz,
    -- Page once per open stretch: set at the first P0, cleared on reopen.
    paged_at         timestamptz,
    re_mentioned_at  timestamptz,
    root_delivery_id text NOT NULL,
    root_mode        text NOT NULL CHECK (root_mode IN ('live', 'shadow')),
    reply_seq        integer NOT NULL DEFAULT 0,
    edit_seq         integer NOT NULL DEFAULT 0,
    members          jsonb NOT NULL DEFAULT '{}'::jsonb,
    details          jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CHECK (
        (status = 'open' AND resolved_at IS NULL)
        OR (status = 'resolved' AND resolved_at IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS alerting_rocm_threads_open_key_idx
    ON alerting_rocm_threads (thread_key)
    WHERE status = 'open';
CREATE INDEX IF NOT EXISTS alerting_rocm_threads_history_idx
    ON alerting_rocm_threads (status, (COALESCE(resolved_at, opened_at)) DESC);

-- What a rule must remember between evaluations: streak starts, incidents,
-- ladder state, stall spans. At most one open episode per rule and subject.
CREATE TABLE IF NOT EXISTS alerting_rocm_episodes (
    episode_uid      text PRIMARY KEY,
    rule             text NOT NULL,
    subject          text NOT NULL,
    thread_uid       text REFERENCES alerting_rocm_threads (thread_uid),
    status           text NOT NULL CHECK (status IN ('open', 'ended')),
    tier             text CHECK (tier IN ('P2', 'P1', 'P0')),
    started_at       timestamptz NOT NULL,
    ended_at         timestamptz,
    last_evidence_at timestamptz NOT NULL,
    details          jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CHECK (
        (status = 'open' AND ended_at IS NULL)
        OR (status = 'ended' AND ended_at IS NOT NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS alerting_rocm_episodes_open_idx
    ON alerting_rocm_episodes (rule, subject)
    WHERE status = 'open';
CREATE INDEX IF NOT EXISTS alerting_rocm_episodes_ended_idx
    ON alerting_rocm_episodes (ended_at)
    WHERE status = 'ended';

-- One daily message per UTC day: P2 lines, edited as they arrive.
CREATE TABLE IF NOT EXISTS alerting_rocm_day_messages (
    day              date PRIMARY KEY,
    root_delivery_id text NOT NULL,
    root_mode        text NOT NULL CHECK (root_mode IN ('live', 'shadow')),
    lines            jsonb NOT NULL DEFAULT '[]'::jsonb,
    summary          jsonb,
    edit_seq         integer NOT NULL DEFAULT 0,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

-- The single state row: read cursors, the last waiting set, cached gate
-- statistics, the GraphQL point budget, and the monitor's own health, which
-- the dashboard's queue poll can read (rule M).
CREATE TABLE IF NOT EXISTS alerting_rocm_state (
    id                  smallint PRIMARY KEY CHECK (id = 1),
    version             integer NOT NULL,
    otel_cursor         timestamptz,
    fivetran_cursor     timestamptz,
    waiting             jsonb NOT NULL DEFAULT '{}'::jsonb,
    gate_stats          jsonb,
    budget              jsonb NOT NULL DEFAULT '{}'::jsonb,
    bootstrap_done_at   timestamptz,
    last_eval_at        timestamptz,
    last_good_at        timestamptz,
    last_log_read_ok_at timestamptz,
    delivery_mode       text NOT NULL DEFAULT 'shadow'
        CHECK (delivery_mode IN ('live', 'shadow')),
    health              jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at          timestamptz NOT NULL DEFAULT now()
);

-- These tables are reachable only through trusted server-side connections.
ALTER TABLE public.alerting_rocm_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alerting_rocm_group_results ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alerting_rocm_threads ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alerting_rocm_episodes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alerting_rocm_day_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alerting_rocm_state ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    api_role name;
    protected_tables constant text :=
        'public.alerting_rocm_attempts, public.alerting_rocm_group_results, public.alerting_rocm_threads, public.alerting_rocm_episodes, public.alerting_rocm_day_messages, public.alerting_rocm_state';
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
