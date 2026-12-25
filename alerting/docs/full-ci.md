# Full CI comparison alerts

## What it detects

The scheduled Full CI runs — Buildkite builds on `main` whose message is
exactly `full ci run - nightly` or `full ci run - daily` — and how each run
compares to its chronological predecessor. The ingest slice
(`alerting/full_ci.py`) records every run, its job outcomes, and the
comparison link. The analysis sidecar (`alerting/analyzer.py`) then runs a
Kimi-driven agent over each pending comparison to classify every failing
NVIDIA-scope job (new / recurring / fixed; cause: infrastructure, flaky test,
test, code, unknown), attribute culprit and fixing PRs, and post the rendered
analysis report. AMD jobs remain outside that classification and are summarized
in a separate failure-only Slack message.

## Where the code lives

- `alerting/full_ci.py` — `FullCIRun` / `FullCIJobOutcome` records,
  `BuildkiteRestClient`, `BuildkiteFullCISource`,
  `FullCIReconciliationHandler` (`full_ci_reconcile`).
- `alerting/analyzer.py` — `FullCIAnalysisHandler` (`full_ci_analyze`) and
  the classification/commit logic; `alerting/kimi.py` is the runner.
- Deployment: `deploy/aws/systemd/alerting-full-ci.timer` fires at 05:00
  and 19:00 `America/Los_Angeles`; `alerting-full-ci.service` runs
  `run-worker full-ci` and then `run-worker full-ci-analyze` in one tick.
  `alerting-full-ci-retry.timer` additionally fires the analyzer hourly
  (`*:43` UTC) so a failed or still-pending analysis is retried within an
  hour instead of waiting for the next twice-daily tick; it skips while the
  scheduled run is active.

## Configuration

- `BUILDKITE_TOKEN` (source reads), `GITHUB_TOKEN` (PR attribution),
  `KIMI_FULL_CI_API_KEY`, `KIMI_FULL_CI_BASE_URL`, and
  `KIMI_FULL_CI_MODEL` set the dedicated Kimi connection (the endpoint must use HTTPS);
  `KIMI_TIMEOUT_SECONDS` (whole-analysis budget, default 3600),
  `KIMI_REQUEST_TIMEOUT_SECONDS` (single completion read timeout, default
  900), `KIMI_REASONING_EFFORT`. Transient request failures — read timeouts,
  connection errors, HTTP 429/5xx — are retried up to 3 times with 5s/15s
  backoff inside the whole-analysis budget before the analysis fails.
- `ALERTING_CHECKPOINT_BUCKET` — the S3 bucket for immutable analyzer
  checkpoints and the per-path control objects.
- Slack: `SLACK_BOT_TOKEN`; `SLACK_CHANNEL_ID` overrides the default
  channel (`C0ABTNM9L5U`).
- Control plane: S3 `control/full_ci.mode` (`shadow` default / `live` /
  `disabled`) applies to both the reconciler and the analyzer.

## When GitHub fails

PR attribution is supplementary. If a GitHub lookup fails with anything other
than 404 (an expired or revoked `GITHUB_TOKEN`, a GitHub outage), the report
still posts, ending with `⚠️ PR attribution unavailable this run: …`, and a
DM goes to `ALERTING_FAILURE_SLACK_DESTINATION`. The same destination is
warned once a day during the week before the token expires, from the
`github-authentication-token-expiration` header GitHub returns on every
response for fine-grained tokens.

## What it posts to Slack

The analyzer's NVIDIA-focused report is delivered through the outbox with
delivery ID `full-ci:<build_id>` (idempotent per build). When the same build
contains at least one failed AMD job, a second message lists only the failed
AMD jobs and ends with the AMD passed/failed counts plus a Buildkite link. Its
delivery ID is `full-ci-amd:<build_id>`, so it can retry independently without
duplicating the main report. Both notification intents are committed in the
same Postgres transaction as the report, classifications, and checkpoint
reference. The reconciler itself posts nothing; a failure leaves the
comparison pending for the next tick.

A run stays pending until 95% of its NVIDIA jobs have passed or failed. A
run that *finishes* below that gate — canceled, or its jobs cascaded off a
failed upstream step — can never clear it, so it is committed as skipped
instead: the analyzer does not run, the baseline and checkpoint carry forward
unchanged, and a short "not analyzed" notice takes the report's place under
the same delivery ID. Without this, one canceled run blocked every newer
comparison behind it.

If no analysis (report or skip) has committed for 24 hours, the analyzer
tick fails with the reason in `alerting_automation_executions.last_error`,
which triggers the unit's `OnFailure=` Slack notifier; the next successful
tick resolves that message.

## Dashboard history

Full CI comparisons and analyses are delivered to Slack only; the
dashboard's `/alerts` page does not render them (its tabs are Main CI
failures, Fast CI observations, and infra episodes).

## Tables

Reads: Buildkite REST API (builds, jobs).
Writes: `alerting_full_ci_runs`, `alerting_full_ci_job_outcomes`,
`alerting_full_ci_comparisons`, `alerting_full_ci_analyses`,
`alerting_full_ci_failure_conditions`, `alerting_analyzer_checkpoints`,
`alerting_notification_outbox`, `alerting_automation_executions`.
Legacy cutover state: `alerting_full_ci_import_baselines`.
Analyzer memory lives as immutable S3 objects referenced from
`alerting_analyzer_checkpoints`; unreferenced objects are crash debris.
