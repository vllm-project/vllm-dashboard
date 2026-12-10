# Alert Production

This bounded context produces durable vLLM CI alert history for Full CI
comparisons, Fast CI fast-failure signals, exact Main CI job failure
episodes, infra health, CI selector recording health, and ROCm CI health. It
processes scheduled reconciliation commands idempotently against Postgres as
the system of record and delivers Slack notifications through a
transactional outbox. The dashboard application in this repository reads its
records but does not own ingestion.

## Design

The package uses vertical domain slices rather than layer-only folders:

- `commands.py` defines the scheduled-command value object shared by all
  slices.
- `fast_ci.py`, `full_ci.py`, `main_ci.py`, `infra.py`, and
  `selector_health.py` keep each signal's
  domain records, reconciliation behavior, source port, and source adapter
  together.
- `runtime.py` exposes the small application interface:
  `process_command` and `dispatch_due_notifications`.
- `ports.py` defines infrastructure seams used by the runtime.
- `postgres.py` and `memory.py` are production and test adapters at those
  seams.

This keeps behavior local while allowing external systems to be replaced in
tests. Domain language is recorded in [`CONTEXT.md`](./CONTEXT.md), and the
repository-level relationship with the dashboard is recorded in
[`CONTEXT-MAP.md`](../CONTEXT-MAP.md).

## Alert reference

End-to-end docs per alert type produced here:

- [Fast CI failure alerts](./docs/fast-ci.md)
- [Full CI comparison alerts](./docs/full-ci.md)
- [Main CI job failure alerts](./docs/main-ci.md)
- [Infra health alerts](./docs/infra.md)
- [CI selector health alerts](./docs/selector-health.md)
- [ROCm CI alerts](./docs/rocm.md), with the rules in plain language in
  [ROCm alert rules](./docs/rocm-rules.md)

Queue-wait alerting is owned by the dashboard context:
[`docs/alerts/queue-wait.md`](../docs/alerts/queue-wait.md).

## Layout

- `commands.py` — the command model; a command is a reconciliation
  wake-up from a scheduler tick, identified by a deterministic idempotency key
  (`command_type` + UTC target time). Commands carry no credentials, logs,
  model output, or Slack payloads.
- `ports.py` — protocols between the runtime and infrastructure
  (execution store, notification outbox, Slack, clock), plus the record types.
- `runtime.py` — `AlertingRuntime`: `process_command` (claim → handler
  → complete, with lease-based mutual exclusion and retry-after-failure) and
  `dispatch_due_notifications` (lease due outbox rows, deliver, record state).
- `fast_ci.py` — the Fast CI ClickHouse query adapter, scan handler,
  preserved Slack renderer, and event records. A scan reads from the durable
  cursor with a 15-minute safety overlap and commits new job IDs, notification
  batches, cursor advancement, and execution completion atomically.
- `full_ci.py` — the Buildkite query adapter, Full CI run and
  job-outcome records, and chronological reconciliation handler. Analyzer
  invocation remains outside this ingest-only slice.
- `main_ci.py` — the two-minute Buildkite main-branch poller and exact-job
  lifecycle. It excludes builds with `TORCH_NIGHTLY=1` or the scheduled message
  `Full CI run torch nightly` from both polling and backstop reconciliation,
  including passing outcomes. Other nightly/full CI builds remain eligible.
  It ignores soft/non-command/non-terminal jobs, protects newer
  outcomes from older builds finishing late, and resolves only on a positive
  pass. Retried executions are fetched alongside originals (`include_retried_jobs`),
  retried-out executions that lack a step key inherit it from the same-named
  job in the build, and a pass that fell behind the scan window still
  resolves when its build is fetched. An hourly backstop sweep
  (`main_ci_backstop`) additionally reconciles every active build and every
  build finished in the last 48 hours with no per-job window — so a failure
  the poller missed entirely (a job that failed long before its build
  finished) still opens an alert within an hour — and re-checks every open
  alert against the build where it last failed, so a retry pass missed by
  the windowed poller resolves within an hour. The sweep never advances the
  poller's scan cursor; the outcome order guard keeps reprocessing
  idempotent. It writes raw lifecycle and Buildkite evidence only;
  Sherlock's diagnosis remains in Slack.
- `infra.py` — the five-minute infra health scan. It reconciles the
  expected-host set (Kubernetes node names from each cluster, GPU-queue
  Buildkite agent hostnames, and hostnames seen recently in gpu_snapshots)
  against the latest reported telemetry. An unreporting episode opens only
  after the silence sustains across the configured consecutive scans and
  resolves on the first fresh report; a host absent from every expected
  source and silent for seven days is auto-retired. Disk-usage episodes are
  keyed by the shared (fstype, device) group rather than hostname, so an
  NFS volume mounted by many hosts pages once, and GPU temperature episodes
  are keyed per host and GPU. RAM, load, and network are display-only and
  never alert. Every episode sends
  exactly two Slack messages (open and resolve) through the outbox, and the
  wording always says a host stopped reporting, never that it is down.
- `selector_health.py` — CI selector recording health. Twice a day it
  ingests the scheduled Full CI runs of the last 14 days (one record per run
  and component: Python and CUDA/ROCm kernel recordings and symbol maps,
  read from the collect summaries of ci-infra#881 or, before it, the collect
  logs, plus the two small kernel tables and both kernel source maps read
  whole) and every hour the selector decisions of PR builds. It opens one
  episode per recording or source map that is not whole in the latest
  completed run, per table whose usable rows dropped (`rows_degraded`), per
  recording more than 30 hours stale, per recorder that PR decisions are not
  picking up, and for selector errors on more than 5% of PR builds; each
  episode is one Slack message, edited in place on resolve.
- `rocm/` — ROCm CI alerts, one Slack thread per problem in their own
  channel. Pure modules (a test enforces that they do no I/O): `config`,
  `model`, `pools`, `logscan`, `render` and `engine` plan the reads, merge
  them into a ledger of failed ROCm attempts on every branch of `ci`, decide
  whether an evaluation is good, and turn typed actions (`Post`, `Reply`,
  `Edit`) into outbox intents; the rules are `RocmRules` (`rules.py`) over
  `signatures` (the deterministic infrastructure lines), `facts` (whether a
  job stays failed, group results), `failures` (K, F, R, W), `infra`
  (I, U, N), `queues` (Q, H, S, S per pool, A, B, C) and `threads` (routing,
  paging once per thread, resolve and reopen, the daily message).
  `sources.py` reads ClickHouse OTel spans and Fivetran rows, Buildkite
  GraphQL within a point budget, and job logs through a streaming reader
  that keeps the head and the tail; `store.py` is the Postgres state and
  `handler.py` one evaluation, committed in one transaction.
- `analyzer.py` — the Full CI analyzer compatibility adapter. It materializes
  the working files the bundled analyzer instructions expect (summary, full
  build data, previous-failure cache, agent memory hydrated from the latest
  referenced S3 checkpoint), invokes the analyzer runner non-interactively,
  validates its outputs, uploads a new immutable versioned checkpoint, and
  commits the classifications, PR attribution, rendered report, checkpoint
  reference, and Slack notification intent in one Postgres transaction per
  comparison. A fixed classification is persisted only for a positively
  observed pass, and fixing-PR attribution only for a verified merged revert.
  Any failure leaves the previous baseline authoritative and finalizes no
  outbox row.
- `kimi.py` — the analyzer runner backed by the Kimi chat-completions API. It
  runs the bundled analyzer instructions as the system message and drives an
  OpenAI-compatible tool-calling loop whose file tools are sandboxed to the
  materialized working directory; the shell tool only executes `curl`, so
  credentials stay in the server-side environment.
- `migration.py` — the read-only-by-default one-time cutover importer for the
  legacy Full CI cache, last-reported build state, analyzer memory, and Fast CI
  SQLite deduplication keys.
- `control.py` — applies durable per-path `shadow`, `live`, or `disabled`
  controls from S3 to the three systemd timers. Missing controls default to
  `shadow`.
- `cutover.py` — exports persisted shadow payloads for comparison and archives
  pending live payloads as non-deliverable shadow records during rollback.
- `postgres.py` — production execution, outbox, Fast CI, Full CI, and Main CI
  stores.
  `PostgresAlertStore.commit_scan` performs the event inserts, batch inserts,
  cursor update, and execution completion in one Postgres transaction;
  `commit_reconciliation` atomically stores ordered Full CI runs, outcomes,
  comparisons, and execution completion; `commit_main_ci_scan` atomically
  advances exact job state, opens/updates/resolves alert episodes, advances the
  cursor, and completes execution. Runtime factories wire the production
  ClickHouse and Buildkite clients.
- `slack.py` — configured incoming-webhook and bot-token delivery. It resolves
  logical webhook destinations without storing webhook secrets in Postgres,
  adds stable delivery metadata for duplicate diagnosis, classifies Slack
  responses, and exposes rate-limit retry timing.
- `memory.py` — in-memory adapters used by tests; they document the
  semantics the Postgres adapters must provide.
- `../migrations/` — repository-wide Python migration module. Alert Production
  owns its table definitions there; dashboard request handlers only read or
  write data and never mutate schema.

## One-time legacy import

Copy the four legacy state sources to the cutover host after fencing the old
automations. Preview the import first; this reads local files only:

```bash
uv run --extra aws --extra postgres vllm-alerting-import \
  --failure-cache /path/to/.logs/failed_tests_cache.json \
  --reported-builds /path/to/.logs/last_reported_builds.txt \
  --analyzer-memory /path/to/vllm-ci-failure-analyzer \
  --fast-ci-state /path/to/state.sqlite3
```

Set `DATABASE_URL`, `BUILDKITE_TOKEN`, and `ANALYZER_CHECKPOINT_BUCKET`, then
repeat with `--apply --confirm-target HOST:PORT/DATABASE`. The importer fetches
the Full CI build named by the failure cache and verifies its commit while
preserving the last-reported build list independently. This handles a legacy
run that updated analyzer state but failed Slack delivery before updating the
reported-build file. It uploads analyzer memory as the initial immutable S3
checkpoint and commits all Postgres references and successfully alerted Fast
CI job IDs in one transaction. Temporary SQLite reservations remain eligible
for the new scanner. A failed Postgres commit can leave an unreferenced S3
object; it does not change the authoritative baseline. Re-running the same
import is idempotent, while different Full CI baseline data is rejected.

## Shadow mode and cutover

Every notification intent records its alert path and whether it was rendered
in `shadow` or `live` mode. Dispatch leasing selects only live records for the
runtime's own path, so a Fast CI cutover cannot release Full CI output and a
later mode change cannot release historical shadow output.

The ROCm path (`rocm`) is inert by default and has no cutover: it posts only
when `control/rocm.mode` is `live` and the worker secret sets
`SLACK_CI_ROCM_ALERT_CHANNEL` (the channel ID). Either one missing renders
every intent in shadow, with destination `unset`. `SLACK_CI_ROCM_OWNER`
(optional) is the Slack user ID the monitor alert mentions. Review shadow
output with `vllm-alerting-cutover export-shadow --path rocm`; see
[`docs/rocm.md`](./docs/rocm.md#shadow-and-live).

Use [`deploy/aws/cutover-wizard.sh`](../deploy/aws/cutover-wizard.sh) for both
cutover and rollback. It keeps control metadata under the checkpoint bucket,
requires confirmation before each external change, fences the old path before
enabling the new path, and preserves Postgres and S3 baselines on rollback.

## Extension points (later tickets)

- `FastCIScanHandler` registers as `fast_ci_scan`,
  `FullCIReconciliationHandler` registers as `full_ci_reconcile`, and
  `FullCIAnalysisHandler` registers as `full_ci_analyze`, while
  `MainCIReconciliationHandler` registers as `main_ci_reconcile`,
  `MainCIBackstopHandler` registers as `main_ci_backstop`, and
  `MainCIAnalysisHandler` registers as `main_ci_analyze`. Workers expose them
  as the `fast-ci`, `full-ci`, `full-ci-analyze`, `main-ci`,
  `main-ci-backstop`, and
  `main-ci-analyze` consumers, and `InfraScanHandler` registers as
  `infra_scan` on the `infra` consumer, and `SelectorHealthHandler` registers
  as `selector_health_scan` on `selector-health` and as
  `selector_health_pr_scan` on `selector-health-pr`, so the
  long-running LLM analysis never blocks ingest. The Main CI analysis consumer
  writes only the `alerting_main_ci_job_analysis` sidecar table; the
  deterministic alert lifecycle stays owned by `main_ci_reconcile`.
  `RocmEvaluationHandler` registers as `rocm_evaluate` on the `rocm`
  consumer.
- The Postgres adapters must mark an execution complete in the same
  transaction that commits the handler's durable effects, and lease outbox
  rows with `FOR UPDATE SKIP LOCKED`. Connect with prepared statements
  disabled (psycopg `prepare_threshold=None`) if pointed at the Supavisor
  transaction pooler, and keep pools small — the dashboard's pool is capped
  at 3 connections.
- An outbox row with `thread_parent` is a Slack thread reply and one with
  `edit_of` an in-place edit; either waits until its target row is
  delivered, dead-lettered or shadow, and a newer edit supersedes a pending
  older one. Rows of the other paths leave both empty.
- Dispatcher retries use bounded exponential backoff with jitter. Slack
  `Retry-After` values override that delay, while permanent configuration and
  payload errors move notification intents to dead-letter state.

## Development

```bash
cd alerting
uv sync --extra dev
uv run pytest
uv run mypy __init__.py analyzer.py commands.py control.py cutover.py daily_summary.py fast_ci.py full_ci.py infra.py kimi.py main_ci.py main_ci_analysis.py memory.py migration.py ports.py postgres.py retention.py runtime.py selector_health.py slack.py worker.py rocm tests
uv run ruff check .
```
