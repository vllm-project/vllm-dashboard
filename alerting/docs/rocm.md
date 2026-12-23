# ROCm CI alerts

## Why it exists

ROCm jobs of the `ci` pipeline run on AMD queues: the gate queue `amd-cpu`
(the steps that build the ROCm stack and test image) and the GPU queues
`amd_mi250*`, `amd_mi300*` and `amd_mi355*`. On 2026-12-08 the gate step
"Ensure ROCm stack + runtime" failed on 23 builds (9 of them main) for about
2 hours 15 minutes after its agent lost a Buildkite permission, no AMD job
could start, and nothing said so. This path watches every branch of `ci`
for problems like that and posts them, one Slack thread per problem, to a
channel of its own.

**Status.** The path ships in shadow with no channel set. The rules are
`RocmRules` (`rocm/rules.py`); what they alert on is in
[rocm-rules.md](./rocm-rules.md).

## How it works

`alerting-rocm.timer` runs `run-worker rocm` every two minutes on odd
minutes (Main CI polls on even ones). One run is one evaluation:

1. **Load** the state from Postgres (`PostgresRocmStore.load`): the attempts
   ledger and group results of the last 96 hours, open and recent threads
   and episodes, the last two daily messages, and the state row.
2. **Read** (`rocm/sources.py`), in two phases. Every read returns a
   `SourceHealth`; none raises.
   - First phase: ClickHouse `ci.otel_spans` job spans received since the
     cursor (ROCm jobs of `ci`, every outcome, plus starts of any pipeline on
     ROCm GPU queues); the Fivetran `buildkite.build_job` rows of ROCm jobs
     that ended without starting (5 to 25 minutes late; no span exists for
     them); the newest 30 jobs of the two gate steps, the gate jobs of
     main's 4 newest builds, and every unfinished job (oldest 50) of the
     concurrency group of main's `refresh-rocm-base-amd` (learned from those
     builds, else from main's 20 newest; the read fails without it), read by the job's
     own state (GraphQL; main runs its gate step one build at a time, so
     while a gate job runs or waits, later main builds queue behind it,
     earlier main builds keep running their tests for hours, and pull
     requests push it out of the newest 30 within minutes); the waiting
     jobs of `amd-cpu` every evaluation and of the GPU queues every 10
     minutes (GraphQL, scheduled/reserved/assigned/accepted, with
     `runnableAt` and pipeline); peak agent counts per queue over 30 minutes
     from `queue_snapshots` and busy agents over 135 minutes from
     `buildkite_agent_snapshots` (both written by the dashboard's queue poll);
     and, hourly, 30-day duration statistics of the gate steps.
   - Follow-up phase: GraphQL details of new failures and of `ci` jobs that
     left a waiting set without a span (exit status, signal reason, retry
     rules, pull request, node), at most 200 per evaluation; job logs of
     started failures, gate jobs first, at most 40 logs and 400 MB per
     evaluation and 64 MB per log, streamed so a log is never held whole;
     agent-stack event texts of jobs that never started, three per pool;
     and whatever the rules ask for (`ReadHints`: pass checks of a build's
     steps, the running gate job's log, and the state of builds whose jobs
     wait for an automatic retry that has not shown, at most 20 per
     evaluation, about 1 point each).
3. **Evaluate** (`rocm/engine.py`, pure): merge the reads into the attempts
   ledger, advance the cursors, decide whether the evaluation is **good**
   (every required read returned completely, the newest job span is under
   15 minutes old unless Buildkite shows no newer finish, and the queue
   snapshots are under 15 minutes old), then call the rules: `monitor` on
   every evaluation, `evaluate` only on a good one, so nothing but the
   monitor's own alert fires, rises or resolves on bad data.
4. **Render** (`rocm/render.py`, pure) the rules' actions as outbox intents.
5. **Commit** in one Postgres transaction: the state row (fenced by its
   version), ledger and thread upserts, outbox rows, and the execution's
   completion. A failed commit leaves nothing; the retry reproduces the
   same ids, so delivery stays exactly-once.
6. **Dispatch** live `rocm` outbox rows (three rounds, so a reply can follow
   its new root in the same run).

Failures that finished more than 2 hours before an evaluation are recorded
but neither enriched nor read. That keeps the first evaluation, which
backfills 96 hours, and the one after an outage, from spending the budget
on history.

## Inputs to the rules

`Evaluation` carries the time, the state with this evaluation's reads
merged into the ledger, the raw `Observations`, whether the evaluation is
good (and why not), whether it is live, and whether it is the first good one
on an empty state (`bootstrap`: no thread for evidence older than 30
minutes). The ledger keeps one `AttemptRow` per ROCm attempt of `ci` that
failed (not soft-failed) or ended without starting, with its unit
(`main:<build>`, `pr:<number>` or `branch:<name>`), group (the step key on
`amd-cpu`, else the job label without its shard suffix), pool, read status
and, once the rules set them, its signature and matched line (300
characters at most; logs are never stored).

The rules return a `RuleOutcome`: rows to upsert (attempts, group results,
threads, episodes, daily messages) and actions:

| Action | Slack | Outbox |
|---|---|---|
| `Post` | a new top-level message: a thread's root or a daily message | `rocm:<thread>:root` |
| `Reply` | a reply in the root's thread; `broadcast` also sends it to the channel (`reply_broadcast`) | `rocm:<thread>:r<seq>`, `thread_parent` = the root |
| `Edit` | `chat.update` of the root | `rocm:<thread>:e<seq>`, `edit_of` = the root |

The engine refuses the group mention on anything below P0.

## Slack

- `SLACK_CI_ROCM_ALERT_CHANNEL`: optional override of the channel ID; the
  default is `C0CRPQ4L7FW` (`#rocm-ci-alerts`).
- `SLACK_CI_ROCM_PAGE_GROUP`: optional override of the user group ID that P0
  alerts mention as `<!subteam^ID>`; the default is `S0CRR5R452R`
  (`@rocm-ci-maintainers`). An ID that is not a Slack group ID leaves the handle
  as plain text, which notifies nobody. Group members
  must also be in the channel to see the alerts (it is private).
- `SLACK_CI_ROCM_OWNER` (optional): who the monitor alert mentions, a Slack
  user ID (`U…`) or user group ID (`S…`); the default is the
  `@rocm-ci-maintainers` group.
- The bot (`SLACK_BOT_TOKEN`, `chat:write`) must be invited to the channel.
- Live check: `ROCM_SLACK_LIVE_TEST=1 SLACK_BOT_TOKEN=... uv run --extra dev pytest
  tests/test_rocm_slack_live.py` posts a P2 message and a thread reply (no
  group mention), edits the first, reads both back from the channel history and
  deletes them. Reading history needs `groups:history` for a private channel
  (`channels:history` for a public one). Skipped unless both are set.
- Every message starts with `ROCM P<n> · <title>`, in a header and in
  `text`. The group mention (`<!subteam^ID>`) goes at the start of `text` and
  of the first section, never the header, and only on a P0. No payload sets
  `link_names`.
- Every Buildkite or pull-request string (job labels, branches, log lines,
  event texts) is escaped, so it cannot mention or link. Links are built
  only from build numbers, job uuids and pull-request numbers.
- A reply waits in the outbox until its root is delivered, without using
  attempts. If the root never posted (dead-lettered, or shadow), the reply
  posts top-level without `reply_broadcast`, and an edit is dead-lettered.
  A newer edit of the same message supersedes a pending older one.

Not verified: that a group mention in a `reply_broadcast` reply notifies the
group's members. Test it in the channel before going live.

## Budgets

- GraphQL: at most 2,000 complexity points per evaluation and 5,000 per
  rolling 5 minutes (from `RateLimit-Complexity-Actual`, else an estimate),
  kept in the state row across evaluations. A read that would pass the
  budget is deferred to the next evaluation; a deferred required read makes
  the evaluation not good. One live check on 2026-12-10 cost 273 points for
  the gate feed, 4 for an empty `amd-cpu` scan, 80 for 19 waiting jobs on
  one GPU queue, 45 for 5 job lookups, 19 for 2 jobs' events and 21 for a
  pass check; main's gate jobs cost 98 points (95 for the 4 newest builds
  with their concurrency group, 3 for the unfinished jobs of that group;
  measured once, 2026-12-10, with no unfinished main gate job); learning
  the group from main's 20 newest builds, only when the 4 newest have no
  gate job, cost 101 points. At most 30 pass checks per evaluation.
- REST: at most 40 log reads per evaluation.
- ClickHouse: three queries per evaluation at most (spans, Fivetran, and
  the hourly statistics).

## Tables (migration 0054)

| Table | Holds | Retention |
|---|---|---|
| `alerting_rocm_attempts` | failed and never-started ROCm attempts of `ci` | 15 days |
| `alerting_rocm_group_results` | one group's result per build | 15 days |
| `alerting_rocm_threads` | one row per Slack thread | 180 days after resolve |
| `alerting_rocm_episodes` | what a rule remembers between evaluations | 180 days after end |
| `alerting_rocm_day_messages` | one daily message per UTC day | 180 days |
| `alerting_rocm_state` | cursors, waiting set, budget, the monitor's health | one row |

The outbox gains `thread_parent` and `edit_of`. Apply migration 0054
before deploying this code: the outbox lease of every path reads the new
columns.

## Shadow and live

A Slack post needs both: `control/rocm.mode` set to `live` (a missing
object is written as `shadow`) and migration 0054 applied. In shadow the timer still runs and makes its reads.
`disabled` stops the timer. Export shadow payloads for review with
`vllm-alerting-cutover export-shadow --path rocm`.

## The rules

`RocmRules` implements `RuleSet`. On every evaluation `monitor` records what
the reads showed: the signature of each read log or job event
(`rocm/signatures.py`, the deterministic infrastructure lines), whether
each job stays failed (from its own retry rules) or was recovered by an
automatic retry, and each group's failed and passed builds. It also runs
rule M. On a good evaluation `evaluate` runs the rules (`failures.py`: K, F,
R, W; `infra.py`: I, U, N; `queues.py`: Q, H, S, S per pool, A, B, C), which
return findings, and the board (`threads.py`) turns findings into episodes,
threads, replies, edits, pages and the daily message. Counts are computed
from the ledgers on every evaluation; episodes keep only what a rule must
remember (the tier announced, notes sent, a streak's identity).

Rule thresholds are `config.Params`. Rule-by-rule tests are
`tests/test_rocm_failures.py`, `test_rocm_infra.py`, `test_rocm_queues.py`
and `test_rocm_threads.py`; `tests/test_rocm_e2e.py` drives the handler,
store, outbox and dispatcher over four sanitised windows of real history
(`tests/fixtures/rocm/`) and asserts the Slack calls.

## What it does not do yet

- The repeat of an unanswered P0 mention after 60 minutes, which needs a
  Slack read scope (`groups:history`) the bot may not have.
- The dashboard-side check of the monitor's last good evaluation.
- Commit messages in alerts: main's last green and first red commits are
  given as build numbers and links.
