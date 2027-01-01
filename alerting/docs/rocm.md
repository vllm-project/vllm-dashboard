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

It also watches the two queues of the `perf-eval` pipeline,
`mi355_perf_eval` and `mi300_perf_eval` (nightly and release-candidate
benchmarks, one Kubernetes pod per job). From 2026-12-24 09:40 to 12-25
14:12 nothing started on `mi355_perf_eval`, so the v0.36.0rc2 ROCm candidate
got no MI355 results, and from 12-12 to 12-17 no MI355 job could pull its
image; nothing alerted. Those queues are pools of their own (`MI355-PERF`,
`MI300-PERF`) for a few pool rules, at P1 at most; their jobs never count
for `ci`'s rules.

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
     cursor (ROCm jobs of `ci` and perf-eval's jobs on its queues, every
     outcome, plus starts of any pipeline on ROCm GPU and perf-eval queues);
     the Fivetran `buildkite.build_job` rows of those jobs that ended
     without starting (5 to 25 minutes late; no span exists for them); the
     newest 30 jobs of the two gate steps, the gate jobs of
     main's 4 newest builds, and every unfinished job (oldest 50) of the
     concurrency group of main's `refresh-rocm-base-amd` (learned from those
     builds, else from main's 20 newest; the read fails without it), read by the job's
     own state (GraphQL; main runs its gate step one build at a time, so
     while a gate job runs or waits, later main builds queue behind it,
     earlier main builds keep running their tests for hours, and pull
     requests push it out of the newest 30 within minutes); the waiting
     jobs of `amd-cpu` every evaluation and of the GPU queues (the listed
     ones, then any other `amd_` queue of the ledger), then the two
     perf-eval queues, every 10 minutes (GraphQL,
     scheduled/reserved/assigned/accepted, with `runnableAt` and pipeline);
     peak agent counts per queue over 30 minutes from `queue_snapshots` and
     busy agents over 135 minutes from `buildkite_agent_snapshots` (both
     written by the dashboard's queue poll, both also of the perf-eval
     queues); and, hourly, 30-day duration statistics of the gate steps.
   - Follow-up phase: GraphQL details of new failures and of watched jobs
     that left a waiting set without a span (exit status, signal reason,
     retry rules, pull request, node), at most 200 per evaluation; job logs
     of started failures of `ci` (perf-eval logs are not read), gate jobs
     first, at most 40 logs and 400 MB per
     evaluation and 64 MB per log, streamed so a log is never held whole;
     agent-stack event texts of jobs that never started, three per pool;
     and whatever the rules ask for (`ReadHints`: pass checks of a build's
     steps, the running gate job's log, and the state of builds whose jobs
     wait for an automatic retry that has not shown, at most 20 per
     evaluation, about 1 point each).
3. **Evaluate** (`rocm/engine.py`, pure): merge the reads into the attempts
   ledger, advance the cursors, decide whether the evaluation is **good**
   (every required read returned completely, the newest job span of `ci`
   is under 15 minutes old unless Buildkite shows no newer finish of `ci`,
   and the queue snapshots are under 15 minutes old), then call the rules:
   `monitor` on
   every evaluation, `evaluate` only on a good one, so nothing but the
   monitor's own alert fires, rises or resolves on bad data. The perf-eval
   waiting scans are not required reads: one that fails or is deferred
   never makes an evaluation not good, so perf-eval never holds back `ci`'s
   alerts. The state row keeps, per queue, whether its last scan was
   complete; while a perf-eval queue's was not, rules A and S per pool
   leave that pool's open episodes as they stand (nothing fires, rises or
   ends on the jobs kept from an earlier scan). A perf-eval queue that no
   scan has read for 60 minutes is a P2 line (*Unread queue*), not the
   monitor's alert: `ci` is still checked.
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
characters at most; logs are never stored). It keeps perf-eval's attempts
on its queues the same way, in the pools `MI355-PERF` and `MI300-PERF` (the
pipeline is not a column; the queue gives it). The rules split them off
before anything else: the ci rules (K, F, R, W, N, S, B, C, and the P2
lines but *Pods*) never see them; rules I and U, and the waiting rules A and
S per pool, do.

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
- The first body line of an alert says where it happened: the job that
  triggered it, linked (`build N` to the job's anchor on its Buildkite
  build), with its pull request or branch, label and how it ended; for a
  queue alert the longest waiting job (`Longest wait:`; when that job has
  no known build, as a wait kept from before builds were stored, the
  oldest waiting job that has one, as `Oldest linked wait:`), for "nothing
  starts" the oldest waiting build. Pools are named as job labels name
  them (`MI355 DPX`), never by a thread key, and other open threads by
  their titles. A title about a pool's pods, hardware, agents or capacity
  names the pool near its start (`look at the hardware: MI355 DPX, ...`),
  where a cut header still shows it. Thread messages say in words how many jobs on how many
  pull requests or main builds failed this way and how they ended, and
  what pages; no job is shown twice in one message.
- Every Buildkite or pull-request string (job labels, branches, log lines,
  event texts) is escaped, and every section is `verbatim`, so Slack
  neither parses a name nor links a bare URL in it: such a string cannot
  mention or link. Links are built only from build numbers, job uuids,
  pull-request numbers and the slugs of `ci` and `perf-eval`; a perf-eval
  build reads `perf-eval build N`.
- Slack refuses a message whose blocks hold more than about 12,000
  characters of text (`msg_blocks_too_long`, not documented). A body stops
  at the last whole line under 10,000 characters and says how many lines it
  left out.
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
  the evaluation not good. The perf-eval scans come after every scan of
  ci's (also an unlisted `amd_` queue of the ledger), so they are the first
  scans deferred, and they are not required. One live check on 2026-12-10 cost 273 points for
  the gate feed, 4 for an empty `amd-cpu` scan, 80 for 19 waiting jobs on
  one GPU queue, 45 for 5 job lookups, 19 for 2 jobs' events and 21 for a
  pass check; main's gate jobs cost 98 points (95 for the 4 newest builds
  with their concurrency group, 3 for the unfinished jobs of that group;
  measured once, 2026-12-10, with no unfinished main gate job); learning
  the group from main's 20 newest builds, only when the 4 newest have no
  gate job, cost 101 points. At most 30 pass checks per evaluation. The
  perf-eval queues add two waiting scans every 10 minutes (4 points each
  when empty, measured 2026-12-26), lookups of their jobs that start or
  fail (about 5 points a job; a ROCm nightly has 14 jobs, up to 3 attempts
  each), and events of their jobs that never started, three per pool.
- REST: at most 40 log reads per evaluation.
- ClickHouse: three queries per evaluation at most (spans, Fivetran, and
  the hourly statistics).

## Tables (migration 0054)

| Table | Holds | Retention |
|---|---|---|
| `alerting_rocm_attempts` | failed and never-started ROCm attempts of `ci`, and of perf-eval on its queues | 15 days |
| `alerting_rocm_group_results` | one group's result per build | 15 days |
| `alerting_rocm_threads` | one row per Slack thread | 180 days after resolve |
| `alerting_rocm_episodes` | what a rule remembers between evaluations | 180 days after end |
| `alerting_rocm_day_messages` | one daily message per UTC day; `lines` are JSON segment lists (rows written before lines had segments hold plain strings, which read as text) | 180 days |
| `alerting_rocm_state` | cursors, waiting set (each job's queue, runnable time, build, branch and label; whether each queue's last scan was complete), budget, the monitor's health | one row |

The outbox gains `thread_parent` and `edit_of`. Apply migration 0054
before deploying this code: the outbox lease of every path reads the new
columns.

## The daily message

Each UTC day has one message of P2 lines, posted at 00:05 or with the day's
first line and edited as lines arrive. A line is one event, in this order:
the time it was first written, the kind in bold (*Gate*, *Pods*, *Flaky*,
*Count*, *New exit*, *Agents*, *GPU*, *Node*, *Unread queue*), the step or group label or
the pool or node, links to the build and job (up to three builds, newest
first, each linked to its newest job there), the pull request or branch
when not main, the key fact (exit status, signal reason, how long the job
ran, the log or job-event line read, as code), and the outcome when known
("stayed failed after 1 automatic retry", "recovered by retry at 19:28 UTC"
with `retry` linked to the passing retry). For example:

```text
05:25 *Gate* · :docker: Build ROCm test image · amd-cpu · <main build 112903> · exit 1 after 6 min
  · no known infrastructure line, log: `ERROR: target test-smoke: failed to solve: process "/bin/bash -c
  pip install ...` · stayed failed after 1 automatic retry
19:15 *Pods* · :amd: (MI355 DPX) Language Models (Extended Generation) Shard 2/3 · MI355 DPX
  · <main build 113163> · never started: exit -1, STACK_ERROR after 1 min · pods cannot pull their
  images (...): `The following containers could not be created ...` · recovered by <retry> at 19:28 UTC
18:39 *Count* · :amd: (MI355 DPX) V1 Executor + Worker · MI355 DPX · failed its tests on 3 pull
  requests or main builds since its last pass · <build 113236> (<PR #65880>), <main build 113237>,
  <build 113235> (<PR #77578>) · newest: exit 1 after 14 min · `failed: tests/v1/worker/
  test_late_interaction_runner.py::test_score_flash_matches_fp64_oracle - KeyError: torch.float64`
```

The *Count* line names no pass, because the newest recorded pass can be
hours older than the real one, or missing. A group's passes are recorded
only while it has a failure in the look-back. A sharded group's
(`Shard k/N`) are recorded only through pass checks, which are asked for
only until a pass follows its newest failure (after a main failure, until
a main pass does). The count is the same either way, since no failure
falls between those passes. Without a recorded pass the line says the
count covers the look-back (96 h) at most.

The log line read for a job without a known infrastructure line is, in
this order: a supporting line whose fields agree with the job (then the
line drops "no known infrastructure line"), failing test ids (with
pytest's reason when one test failed), the command's last error line
before Buildkite's end marker, or its last line there; never a
signature's name (rows stored with one load without it).

Every line has an id (`gate:<build>`, `pods:<incident>`, `count:<episode>`,
...). An id is posted once: a line offered again, on the same day or the
next (a gate line is offered while its failure is under 24 hours old), is
rewritten in place when its text changed and otherwise left alone; the time
it was first written stays. An update of a line whose day is no longer
loaded (older than yesterday) is dropped, not posted again. An *Agents*
line is offered again as its jobs settle (recovered by retry, stayed
failed), for 24 hours at most. An *Unread queue* line
(`scan:<queue>:<since>:<day>`) is written when a perf-eval queue's waiting
scan has failed, been deferred or been cut off for 60 minutes (2+ scans,
none complete), says why (the first error as code, or the point budget),
gets a new line each UTC day it lasts, and the last one is rewritten "read
again at HH:MM UTC" when a scan completes; the streak is kept in `T:track`
(`perf_scans`). The message shows the newest lines, at most 60
and at most 9,000 characters of them, and says how many earlier ones it
leaves out; all of them stay in the table. The passing retry of a job that
never started, or of a gate job, is kept in rule memory for 26 hours
(`retries` in the `T:track` episode) from the pass that recovered it; a pass
read only by evaluations that were not good leaves `retry` unlinked.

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
R, W; `infra.py`: I, U, N; `queues.py`: Q, H, S, S per pool, A, B, C; on
the perf-eval pools only A, S per pool, U and I's pods lines, at P1 at
most, and the *Unread queue* line), which return findings, and the board (`threads.py`) turns findings
into episodes,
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
