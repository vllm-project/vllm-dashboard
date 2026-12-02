-- Allow 'resolve_requested' in alerting_infra_alerts_quarantine_stage_check.
--
-- Migration 0030 listed the six initial quarantine stages. Later, the
-- operator resolve flow (src/lib/quarantine-actions.ts) added
-- 'resolve_requested' so a non-forced resolve waits for one fresh clean
-- reading before moving to 'resolving', but the CHECK constraint was never
-- widened — causing Postgres 23514 (check_violation) / HTTP 500 on every
-- non-forced resolve of a live quarantine.
--
-- DROP + ADD NOT VALID + VALIDATE keeps the migration replayable and avoids
-- holding ACCESS EXCLUSIVE across a full table scan.
ALTER TABLE alerting_infra_alerts
    DROP CONSTRAINT IF EXISTS alerting_infra_alerts_quarantine_stage_check,
    ADD CONSTRAINT alerting_infra_alerts_quarantine_stage_check
        CHECK (
            alert_type <> 'quarantine'
            OR (
                -- IS NOT NULL first: a missing stage would make IN unknown,
                -- and a CHECK passes on unknown.
                details->>'stage' IS NOT NULL
                AND details->>'stage' IN (
                    'would', 'held', 'quarantining', 'quarantined',
                    'resolve_requested', 'resolving', 'resolved'
                )
                AND (status = 'resolved') = (details->>'stage' = 'resolved')
            )
        ) NOT VALID;

ALTER TABLE alerting_infra_alerts
    VALIDATE CONSTRAINT alerting_infra_alerts_quarantine_stage_check;
