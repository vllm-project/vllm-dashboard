-- Digest-owner projection maintained by the routing worker. The restricted
-- extractor can refresh owner relevance without access to assignments/actions.
ALTER TABLE triage_scores
    ADD COLUMN IF NOT EXISTS digest_owners text[] NOT NULL DEFAULT '{}';
