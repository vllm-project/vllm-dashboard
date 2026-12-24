# ROCm alert rules

What the ROCm path (`alerting/rocm/`, `RocmRules`) alerts on, in plain
words. How the path reads, stores and delivers is in [rocm.md](./rocm.md).
Every number below was replayed on nine weeks of `ci` history
(2026-10-05 to 2026-12-09) before it was set.

## Tiers

- **P0** mentions `@rocm-ci-maintainers`: act now. A thread pages once, when it first
  reaches P0, and again only if it resolves and later reopens at P0. Every
  thread decides this alone, even when two threads are about one outage.
- **P1** is a message without a mention: someone should look today.
- **P2** is a line in the daily message, or, for an infrastructure line, a
  message of its own; nothing is needed now.

## Words

- **Pull requests or main builds** (a *unit*): a pull request counts once
  however often it is rebuilt; every main build counts on its own. A
  failure counts for 96 hours.
- A job **stays failed** when its last automatic attempt failed, whatever
  the reason. Whether Buildkite retries an exit status automatically is read
  from the job's own retry rules, not assumed.
- A **group** is a gate-queue step (`amd-cpu`: "Ensure ROCm stack +
  runtime", "Build ROCm test image", "Build Zen CPU image") or a GPU test
  group (the job label without its shard suffix; the hardware is part of the
  name).
- A **pass** of a group on a build: every job of the group there finished,
  at least one passed, none stands failed.

## The alerts, one sentence each

1. **Gate step failing:** "Ensure ROCm stack + runtime" or "Build ROCm test
   image" failing on 3, 5 or 10 pull requests or main builds with no pass on
   any branch in between gives a P2 line, P1, then `@rocm-ci-maintainers`; look at the
   pipeline or the image build.
2. **Zen CPU image failing:** "Build Zen CPU image" has the same counts and
   blocks only the Zen CPU tests (today it is soft-fail, so it cannot fire).
3. **Test group failing:** a GPU test group failing its tests on 3 or 5
   pull requests or main builds with no pass on any branch in between gives
   a P2 line, then P1, and it stays P1 at 10; look at its failing tests.
4. **Test group failing often:** a GPU test group failing its tests on 5
   pull requests or main builds in 24 hours, 2 of them main builds, gives
   P1 even if it passed in between (main builds already in an open "many
   test groups" alert do not count).
5. **Test group red on main:** a GPU test group failing its tests on 3 main
   builds in a row, with no main pass in between, gives P1.
6. **Many test groups broken:** 10 or more GPU test groups failing on one
   main build gives `@rocm-ci-maintainers`; look at that main commit.
7. **Infrastructure line:** a job whose log shows a line only
   infrastructure causes (the agent's 403, Docker Hub, DNS, GitHub
   credentials, DPX devices, GPU or driver checks, Hugging Face limits), or
   jobs that keep stopping before their tests with no known line, give a P2
   message at once and P1 when such a job stays failed; 10 such failed jobs
   from 2 or more pull requests or main builds and 2 or more groups give
   `@rocm-ci-maintainers` (a job not read yet counts only once 3 jobs from 2 groups,
   and a job of its own group, show the line; Hugging Face stops at P1).
8. **Pods that never start:** a day line, a P2 message when a second build
   is hit, P1 when such a job stays failed, and `@rocm-ci-maintainers` on the same
   ladder as item 7; look at the pool's Kubernetes nodes or the image.
9. **Pool not starting jobs:** 10 attempts on one GPU pool, from 2 or more
   builds, each within 30 minutes of the one before, that never start or
   never connect their containers give P1.
10. **Pool stopped:** a `ci` job on a GPU pool that has waited 2 hours, with
    no job of any pipeline starting on that pool since it became runnable,
    gives `@rocm-ci-maintainers`.
11. **Agents lost:** jobs on one GPU pool that lose their agent with no
    known cause and stay failed, from 3 different authors or main within 30
    minutes, give P1; 10 such jobs from 2 or more units and 2 or more groups
    give `@rocm-ci-maintainers`.
12. **Gate queue waiting:** a `ci` job on `amd-cpu` waiting more than 60
    minutes gives P1, more than 120 minutes `@rocm-ci-maintainers`.
13. **Main held:** main's "Ensure ROCm stack + runtime" job created 60 or
    more minutes ago and not finished gives P1, never more, with a line
    saying what is probably going on (a later main build passed; the job
    has been running N minutes against its 30-day passes, and what its log
    is doing; it waits for an agent; the step failed).
14. **Nothing starts:** no ROCm GPU job of `ci` starting for 2 hours, while
    3 builds created in that time have each waited an hour, gives
    `@rocm-ci-maintainers`; quiet while a gate job of main runs or ended under 30
    minutes ago.
15. **No agents:** a GPU pool with no agents while a `ci` job has waited 30
    minutes gives `@rocm-ci-maintainers`.
16. **Under half the agents:** a GPU queue under half its capacity while 3
    `ci` jobs have waited 30 minutes gives P1, under a quarter `@rocm-ci-maintainers`
    (queues that mix GPU sizes are skipped).
17. **Long wait:** a `ci` job on a GPU pool waiting 90 minutes gives P1.
18. **Monitor down:** no good evaluation for 60 minutes, or logs that wait
    to be read failing to load for 60 minutes, gives a P1 that mentions
    `@rocm-ci-maintainers` (`SLACK_CI_ROCM_OWNER` can name a user or another group).
    When it resolves, the message keeps what was wrong.
19. **Out of the ordinary:** unusual signs that need nothing now each get a
    P2 line in the daily message: a group's first count of 3, bursts of lost
    agents, GPU faults from several authors, a node that keeps losing jobs,
    a flaky group, a gate failure on main with no known line, a new exit
    status, pods that never started on one build.

A pull request that breaks its own tests never alerts: it is one unit.

## What Slack shows

One channel; each problem is one thread. Its first message is new in the
channel; later news is a reply in the thread, also sent to the channel when
the problem gets worse, when a P0 arrives in a thread already at P0, when
the thread reopens at P1 or higher, when a new infrastructure incident
joins a still-open thread of its kind, or when a test group new to a tests
thread joins it. The first line of every message is
`ROCM P<n> · look at <where>: <what>`. The root is edited in place as the
evidence grows (edits notify nobody). A thread resolves 30 quiet minutes
after its last condition ended (the root is edited "resolved" and one reply
gives the duration, peak tier and what ended it), and reopens if the same
problem comes back within 6 hours; infrastructure-line threads never reopen.

Thread keys: `pipeline` (Q, H, S, and gate-step counts),
`pipeline/<class>`, `pool:<pool>/<class>` and `hub` (infrastructure lines,
one incident per key and class; a gate-step count joins the incident that
holds its failed jobs), `pool:<pool>` (lost agents, pool stopped),
`capacity:<pool>` (A, B, C), `tests` (counts, F, R and W; a group joins the
many-groups thread that lists it, a thread with the same tests, or a thread
of its pool that took a group under 2 hours ago), and `monitor`.

Each UTC day has one daily message, posted at 00:05 (or with the day's
first P2 line) with yesterday's summary and "monitor ok", and edited as P2
lines arrive. No daily message means the monitor is not running.

## Readings taken in the code

Where the rule text left a choice, the code reads it as follows.

- **Stays failed** comes from the job's `retryRules`: an attempt whose exit
  status and signal reason a rule with retries left covers waits up to 10
  minutes for its retry; otherwise it stays failed when it finishes. A
  later attempt of a job that Buildkite had not retried when it was read is
  a manual retry. An automatic retry that never shows (its build was
  canceled before it started, so no span or row exists) is taken as never
  run once its build has finished for 15 minutes (the build's state is read
  while the job waits), or 12 hours after the attempt it retried if that
  read keeps failing: the job is settled and does not stay failed. A retry
  that fails later still counts.
- **A GPU failure counts for K, F and R** once its log is read (or marked
  not read after three tries): until then it is not known whether its tests
  ran.
- **A pass** is taken from a Buildkite pass check of the build when one was
  read, each job by its latest attempt (attempts with `retried` are
  skipped). Without a check the ledger knows only failed jobs, so it gives
  a pass only for a label with no shard part, only on a good evaluation,
  and only when no job of the group on that build stands failed.
- **Pass checks** are asked for only where the ledger cannot decide: a
  passed shard of a group with a failure after its last pass, or a main
  failure after main's last pass (section 11 #3b). A request is kept in rule
  memory until a check of that build is read or it leaves the 96 hours,
  main builds first, then the longest waiting, at most 30 per evaluation; a
  check over the point budget waits for the next evaluation. A pass span
  already covered by a check is not asked for again when the read overlap
  presents it. A check is a required read until it has failed to load 3
  times; after that it is still asked for, last and not required, so a
  missing check means no pass yet instead of every evaluation not being
  good. K and R threads of its groups then say "Pass check of build N
  failed to load ... times: counted as no pass yet".
- **Rule-I, U and N incidents** keep their identity: a chain that overlaps
  an open incident's member jobs or time range continues it, so a row that
  arrives late with an earlier finish (Fivetran lag, a retry known later)
  neither renames nor re-announces it.
- **A pods day line** is rewritten in place (count of jobs, "recovered by
  retry at") on whichever loaded day holds it.
- **Rule H's log ending** comes from the running gate job's log, read on the
  evaluation where H fires and every 10 minutes after (or when another job
  runs); the last read is kept in the episode between reads.
- **Rule S counts builds**, each by its first gate job, not gate jobs, and
  keeps the builds it saw since the last GPU start (newest 100) in rule
  memory: one gate read shows only the newest 30 gate jobs, which at 20
  builds an hour are all under 60 minutes old.
- **Main's gate read** learns main's concurrency group from the gate jobs of
  main's 4 newest builds, else from its 20 newest; with none, the read fails
  and the evaluation is not good, so H and S keep their state rather than
  end on an incomplete read.
- **Rule M for failing reads:** besides 60 minutes with logs waiting and no
  read succeeding, M fires when, since the first failed read after the last
  successful one, reads of 2+ jobs (job events: 2+ evaluations) have failed,
  none succeeded, and the failures themselves span 60 minutes (section 10:
  "have failed for 60 minutes"). A short burst of failures that stops never
  fires. Each job stops waiting after three failed tries, so sparse
  failures no longer reset the clock; a successful read does. One job whose
  log cannot be read is not enough; failures that stop for 60 minutes end
  it.
- **Sources** (rule N, P2 lines): main, a fork owner (the `owner:` prefix of
  the branch), or a branch.
- **A GPU test group** drops `Shard N` or `Shard N/M` wherever it appears in
  the label (also before a size tag such as `(mi355_2)`).
- **Rule F and many-groups builds:** a main build in an open many-groups
  thread does not count toward F firing; once F has fired, it ends only
  when its failures age out of the 24 hours.
- **Rule W** fires once per main build; the thread's list grows as more
  groups fail on that build.
- **Never started** follows the text: no start time and exit -1 or signal
  reason `STACK_ERROR`. A job that expired waiting is not a pods line.
- **"Retry failed without the line"** edits the incident's message; it
  adds no reply.
- **Rule S per pool and rule S** need a known last start; on a fresh state
  they count from the first evaluation.
- **Rules A, B, C end** after two scans of the pool in a row with no `ci`
  job waiting 30 minutes (GPU queues are scanned every 10 minutes).
- **A node line** stays a daily line even when the pool had an `agents` or
  `gpu` line in the last 6 hours.
- **Bootstrap:** on an empty state, conditions whose evidence is older than
  30 minutes are recorded silently; they post only when they rise later.

## Not alerted on purpose

A single GPU test group never pages (counts, F, R, the ladder and rule N
all need more). A failure whose automatic retry passed is not alerted,
except through rule I (a P2 message edited "recovered by retry"), rule U
and the P2 lines. A stack rebuild on main is P1 (rule H), never a page.
Waiting on `amd-cpu` under 60 minutes, rules A, B and C on `amd-cpu`,
`rocm-image-cache-check`, canceled and soft-failed jobs, other pipelines
and `amd-zen5-cpu` are ignored. Supporting lines (GPU hang, GPU memory not
free, artifact uploads) only inform the "look at" line.
