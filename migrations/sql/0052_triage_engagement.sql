-- Durable routing context and actor-attributed engagement. Never infer that a
-- recipient acted merely because somebody closed their assigned issue.
CREATE TABLE triage_routing_history (
    assignment_id bigint PRIMARY KEY,
    item_key text NOT NULL,
    maintainer text NOT NULL,
    assigned_at timestamptz NOT NULL,
    snapshot jsonb NOT NULL,
    captured_at timestamptz NOT NULL DEFAULT now(),
    historical boolean NOT NULL DEFAULT false,
    deleted_at timestamptz
);
CREATE INDEX triage_routing_history_item ON triage_routing_history (item_key, lower(maintainer), assigned_at);

CREATE FUNCTION triage_capture_routing() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO triage_routing_history (assignment_id, item_key, maintainer, assigned_at, snapshot)
    SELECT NEW.id, NEW.item_key, NEW.maintainer, NEW.assigned_at,
           jsonb_build_object('assignment', to_jsonb(NEW), 'title', i.title,
             'files', i.files, 'facets', e.facets, 'scoring_version', s.scoring_version,
             'band', s.band, 'rules', m.rules)
    FROM triage_items i
    LEFT JOIN triage_scores s USING (item_key)
    LEFT JOIN triage_extractions e ON e.id = s.extraction_id
    LEFT JOIN triage_maintainers m ON m.github_login = NEW.maintainer
    WHERE i.item_key = NEW.item_key
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END $$;
CREATE TRIGGER triage_capture_routing AFTER INSERT ON triage_assignments
    FOR EACH ROW EXECUTE FUNCTION triage_capture_routing();

-- Undo can remove a just-created reassignment. Keep it for audit, but never
-- attribute future responses to that deleted routing episode.
CREATE FUNCTION triage_capture_routing_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE triage_routing_history SET deleted_at = now() WHERE assignment_id = OLD.id;
    RETURN OLD;
END $$;
CREATE TRIGGER triage_capture_routing_delete BEFORE DELETE ON triage_assignments
    FOR EACH ROW EXECUTE FUNCTION triage_capture_routing_delete();

-- Existing context is only what survives today, not a reconstruction of the
-- original scoring/rules. Mark it explicitly and do not copy today's facets.
INSERT INTO triage_routing_history (assignment_id, item_key, maintainer, assigned_at, snapshot, historical)
SELECT a.id, a.item_key, a.maintainer, a.assigned_at,
       jsonb_build_object('assignment', to_jsonb(a), 'title', i.title), true
FROM triage_assignments a JOIN triage_items i USING (item_key);

CREATE TABLE triage_engagement_events (
    event_key text PRIMARY KEY,
    item_key text NOT NULL,
    actor text NOT NULL,
    kind text NOT NULL,
    source text NOT NULL CHECK (source IN ('github', 'dashboard', 'slack', 'cli')),
    occurred_at timestamptz NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now(),
    evidence_url text,
    detail jsonb NOT NULL DEFAULT '{}',
    undone_at timestamptz
);
CREATE INDEX triage_engagement_actor_item ON triage_engagement_events (lower(actor), item_key, occurred_at);

CREATE FUNCTION triage_capture_action() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO triage_engagement_events
        (event_key, item_key, actor, kind, source, occurred_at, detail, undone_at)
    VALUES ('action:' || NEW.id, NEW.item_key, NEW.actor, NEW.action, NEW.source,
            NEW.created_at, jsonb_build_object('assignment_id', NEW.assignment_id,
                                             'target', NEW.target, 'note', NEW.note), NEW.undone_at)
    ON CONFLICT (event_key) DO UPDATE SET undone_at = EXCLUDED.undone_at;
    RETURN NEW;
END $$;
CREATE TRIGGER triage_capture_action AFTER INSERT OR UPDATE OF undone_at ON triage_actions
    FOR EACH ROW EXECUTE FUNCTION triage_capture_action();
INSERT INTO triage_engagement_events
    (event_key, item_key, actor, kind, source, occurred_at, detail, undone_at)
SELECT 'action:' || id, item_key, actor, action, source, created_at,
       jsonb_build_object('assignment_id', assignment_id, 'target', target, 'note', note), undone_at
FROM triage_actions;

-- Links record only assignments actually visible in a message, per part.
-- A queued or shadow message is NOT evidence that anyone received it.
CREATE TABLE triage_delivery_items (
    delivery_id text NOT NULL,
    assignment_id bigint NOT NULL REFERENCES triage_routing_history (assignment_id),
    PRIMARY KEY (delivery_id, assignment_id)
);
CREATE TABLE triage_engagement_sync (
    item_key text PRIMARY KEY,
    attempted_at timestamptz NOT NULL,
    checked_at timestamptz,
    error text
);

CREATE VIEW triage_engagement_attribution AS
SELECT e.*, h.assignment_id, h.maintainer, h.assigned_at, h.snapshot, h.historical,
       d.delivered_at,
       e.occurred_at - h.assigned_at AS time_after_routing,
       e.occurred_at - d.delivered_at AS time_after_delivery
FROM triage_engagement_events e
-- Choose one routing episode: don't count an event once for every re-route.
JOIN LATERAL (
    SELECT * FROM triage_routing_history h
    WHERE h.item_key = e.item_key AND lower(h.maintainer) = lower(e.actor)
      AND h.assigned_at <= e.occurred_at
      AND (h.deleted_at IS NULL OR h.deleted_at > e.occurred_at)
    ORDER BY h.assigned_at DESC, h.assignment_id DESC LIMIT 1
) h ON true
LEFT JOIN LATERAL (
    SELECT min((CASE WHEN o.slack_ts ~ '^[0-9]+\.[0-9]+$' THEN to_timestamp(o.slack_ts::double precision) END)) AS delivered_at
    FROM triage_delivery_items di
    JOIN alerting_notification_outbox o USING (delivery_id)
    WHERE di.assignment_id = h.assignment_id AND o.delivery_mode = 'live'
      AND o.status = 'delivered' AND o.slack_ts ~ '^[0-9]+\.[0-9]+$'
      AND (CASE WHEN o.slack_ts ~ '^[0-9]+\.[0-9]+$' THEN to_timestamp(o.slack_ts::double precision) END) <= e.occurred_at
) d ON true;

ALTER TABLE triage_routing_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE triage_engagement_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE triage_delivery_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE triage_engagement_sync ENABLE ROW LEVEL SECURITY;
DO $$ DECLARE api_role name;
BEGIN
    FOREACH api_role IN ARRAY ARRAY['anon'::name, 'authenticated'::name] LOOP
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON triage_routing_history, triage_engagement_events, '
                'triage_delivery_items, triage_engagement_sync, triage_engagement_attribution FROM %I', api_role);
        END IF;
    END LOOP;
END $$;
