# ROCm alert rules

What the ROCm path (`alerting/rocm/`, `RocmRules`) alerts on, in plain
words. How the path reads, stores and delivers is in [rocm.md](./rocm.md).
Every number below was replayed on nine weeks of `ci` history
(2026-10-05 to 2026-12-09) before it was set; the perf-eval queues (items 20
and 21) on 30 days of perf-eval history (2026-11-25 to 2026-12-25), see
[Perf-eval queues](#perf-eval-queues).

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
    When it resolves, the message keeps what was wrong. A perf-eval queue
    that cannot be scanned is not this: `ci` is still checked (item 19,
    *Unread queue*).
19. **Out of the ordinary:** unusual signs that need nothing now each get a
    P2 line in the daily message, named by its kind: *Count* (a group's
    first count of 3), *Agents* (a burst of lost agents on a pool), *GPU*
    (GPU-fault exits from several authors), *Node* (a node that keeps
    losing jobs), *Flaky* (a group that keeps passing on its automatic
    retry), *Gate* (a gate step failed on main with no known line, once per
    build), *New exit* (an exit status not seen for 14 days), *Pods* (pods
    that never started on one build), *Unread queue* (a perf-eval queue
    whose waiting scan failed or was deferred every time for 60 minutes:
    `ci` is still checked, and item 20 holds for that pool until a scan
    reads it; a line each day it lasts, the last one saying when it was
    read again). Each line about jobs links the build and job,
    names the pull request or branch when not main, says how the job ended
    and what its log showed, and, when known, what happened next.

20. **Perf-eval queue not running anything:** a perf-eval queue
    (`mi355_perf_eval`, `mi300_perf_eval`) with no agents while a perf-eval
    job has waited 30 minutes gives P1; when a job has waited 2 hours with
    no job starting on the queue since, the same thread says the pool
    stopped; it ends when a job starts on the queue (or it has agents again
    at two scans in a row), or when no job waits 30 minutes; look at the
    queue's Kubernetes nodes and the agent stack.
21. **Perf-eval pods:** perf-eval jobs whose pods never start or whose
    containers never connect (an image that cannot be pulled) give a day
    line (a P2 message when a second build is hit), and P1 when such a job
    stays failed after its automatic retries; 10 such attempts from 2 or
    more builds within 30 minutes give P1 (item 9); look at the image or
    the pool's nodes. The pool keeps one thread for this across nightly
    builds: it reopens when the problem comes back within 48 hours.

A pull request that breaks its own tests never alerts: it is one unit.
Perf-eval never pages, and its jobs never count for items 1 to 19. Its
queue scans are not required reads and run after every `ci` scan, so one
that fails or is deferred never holds back items 1 to 19; one that keeps
failing for 60 minutes is an *Unread queue* line (item 19), never item 18
or a mention.

## What Slack shows

One channel; each problem is one thread. Its first message is new in the
channel; later news is a reply in the thread, also sent to the channel when
the problem gets worse, when a P0 arrives in a thread already at P0, when
the thread reopens at P1 or higher, when a new infrastructure incident
joins a still-open thread of its kind, or when a test group new to a tests
thread joins it. The first line of every message is
`ROCM P<n> · look at <where>: <what>`; when the problem is a pool's (its
pods, hardware, agents or capacity), `<what>` names the pool near its start
(`look at the hardware: MI355 DPX, ...`, `look at the pool's Kubernetes
nodes or the image: MI355 perf-eval, ...`, `look at the pool's agents: jobs
on MI355 lose their agent`), so a cut header or a notification still says
which. The root is edited in place as the
evidence grows (edits notify nobody). A thread resolves 30 quiet minutes
after its last condition ended (the root is edited "resolved" and one reply
gives the duration, peak tier and what ended it), and reopens if the same
problem comes back within 6 hours; infrastructure-line threads never reopen,
except on a perf-eval pool, where every thread reopens within 48 hours.

Thread keys: `pipeline` (Q, H, S, and gate-step counts),
`pipeline/<class>`, `pool:<pool>/<class>` and `hub` (infrastructure lines,
one incident per key and class; a gate-step count joins the incident that
holds its failed jobs), `pool:<pool>` (lost agents, pool stopped; on a
perf-eval pool also A), `capacity:<pool>` (A, B, C), `tests` (counts, F, R
and W; a group joins the many-groups thread that lists it, a thread with the
same tests, or a thread of its pool that took a group under 2 hours ago),
and `monitor`.

The first body line of an alert says where to look: the job that triggered
it, linked, with its pull request or branch (for a waiting alert, the job
that has waited longest; if its build is not known, the oldest waiting job
whose build is, as "Oldest linked wait"). Messages name pools as job labels
do (`MI355 DPX`), never by a thread key, and other open threads by their
titles. An infrastructure-line thread then says in words how many jobs on
how many pull requests or main builds failed this way and how they ended,
and when it would page; no job is shown twice in one message.

Each UTC day has one daily message, posted at 00:05 (or with the day's
first P2 line) with yesterday's summary and "monitor ok", and edited as P2
lines arrive. A P2 line is posted once, even when its event is seen again
the next day. No daily message means the monitor is not running.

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
  skipped), also for a group whose failure is not settled yet. Without a
  check it comes from pass spans: a label with no shard part when its job
  passed, a `Shard k/N` group once all N shards of the build passed
  (shards read so far wait 2 hours for the rest); only on a good
  evaluation (a pass read on another waits up to 2 hours for the next good
  one), and only when no job of the group on that build stands failed
  (several parallel jobs with one label count as one job, and a failed
  one Buildkite shows as not retried stands failed). A label like
  "Shard 2" without its total still needs a check.
- **The pass memory** keeps each group's newest pass and newest main pass
  of the look-back from those spans, for every group, failing or not. A
  group with a failure stores both, so a pass seen before its failure
  settled still ends a count, and K's and R's "Last pass" and "Main's last
  pass" name the real ones. The memory starts empty: until it is 96 hours
  old, "none" reads "none since <when it began>".
- **Pass checks** are asked for a passed shard of a group with a failure
  after its last pass, or a main failure after main's last pass (section
  11 #3b); the shards' spans usually decide first, and a build whose
  groups all have a pass stored is no longer asked for. A request is kept in rule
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
- **A daily line** has an id and is posted once: an id already in today's
  or yesterday's message is not posted again. A line offered again with
  other text is rewritten in place on whichever of those days holds it: a
  pods line as its incident gains jobs, recovers ("recovered by retry at")
  or becomes a thread of its own, a gate line when a retry passes later, an
  agents line as its jobs recover or stay failed (for 24 hours). An update
  of a line whose day is no longer loaded is dropped, not posted again.
- **A gate line** is one per main build, about the earliest gate failure on
  it without a known line, written once that job's log was read (or gave
  up after three tries); until then the build waits rather than taking a
  later step's failure. It is offered for 24 hours. The first evaluation on
  an empty state records the gate failures it finds without posting them.
- **The log line quoted** for a job without a known line is a supporting
  line whose fields agree with the job (a gate line then drops "no known
  infrastructure line"), else failing test ids (with pytest's reason when
  one test failed), else the command's last error line before Buildkite's
  end marker, else its last line there; never a signature's name.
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
- **A retry that fails without the line** makes its job stay failed in
  the incident (P1); it edits the incident's message, it adds no reply.
- **Rule S per pool and rule S** need a known last start; on a fresh state
  they count from the first evaluation.
- **Rules A, B, C end** after two scans of the pool in a row with no `ci`
  job (perf-eval job, on a perf-eval pool) waiting 30 minutes (GPU and
  perf-eval queues are scanned every 10 minutes). On a perf-eval pool, whose
  jobs queue for hours on a normal night, A also ends when a job starts on
  the pool after it began, or the pool has agents again at two scans in a
  row; A there also needs no job started on the pool in the last 30
  minutes (one pod per job: a start means an agent).
- **A node line** stays a daily line even when the pool had an `agents` or
  `gpu` line in the last 6 hours.
- **Perf-eval scope:** jobs of the `perf-eval` pipeline on `mi355_perf_eval`
  and `mi300_perf_eval` (pools `MI355-PERF` and `MI300-PERF`, named "MI355
  perf-eval" and "MI300 perf-eval"). They are waited on, started, and kept in
  the ledger apart from `ci`'s jobs: the ci rules' views hold no perf-eval
  job. Other pipelines' jobs on those queues count only as starts. Their
  logs are not read (fields and job events decide items 20 and 21). Their
  scans are not required reads and come after every `ci` scan (the listed
  GPU queues and any other `amd_` queue of the ledger), so the point budget
  defers them first: while a perf-eval queue's last scan failed or was
  deferred, A and S per pool on its pool hold as they stand (nothing fires,
  rises or ends on the jobs kept from an earlier scan). After 60 minutes
  (2+ scans, none complete) the *Unread queue* line says so, with the cause
  (the first error, or the point budget); a new line on each UTC day it
  lasts, and the last one rewritten "read again at" when a scan completes.
- **A perf-eval rule-I incident** chains attempts up to 6 hours apart (30
  minutes on ci): retries there queue behind other hour-long jobs, one at a
  time on MI300, so one build's failure spans hours. A later incident of the
  same pool and class within 48 hours of its thread resolving reopens that
  thread (a reply also sent to the channel), so a problem that comes back
  with each nightly build stays one thread; resolved threads are loaded for
  48 hours for this.
- **Bootstrap:** on an empty state, conditions whose evidence is older than
  30 minutes are recorded silently; they post only when they rise later.

## Not alerted on purpose

A single GPU test group never pages (counts, F, R, the ladder and rule N
all need more). A failure whose automatic retry passed is not alerted,
except through rule I (a P2 message edited "recovered by retry"), rule U
and the P2 lines. A stack rebuild on main is P1 (rule H), never a page.
Waiting on `amd-cpu` under 60 minutes, rules A, B and C on `amd-cpu`,
`rocm-image-cache-check`, canceled and soft-failed jobs, other pipelines
(but perf-eval on its own queues, items 20 and 21) and `amd-zen5-cpu` are
ignored. Supporting lines (GPU hang, GPU memory not
free, artifact uploads) only inform the "look at" line.

## Perf-eval queues

The `perf-eval` pipeline runs nightly (triggered by release-v2's schedule at
06:00 UTC) and release-candidate benchmarks on two queues of its own, one
Kubernetes pod per job, so a queue shows no agents when idle. Its jobs are
not ROCm tests of `ci`; they only feed items 20 and 21. A ROCm nightly has
12 MI355 jobs and 2 MI300 jobs, each retried automatically twice; jobs wait
hours on a normal night (MI355: median 33 minutes, 90% under 286), as 12
jobs share 3 to 8 slots.

| Rule | On perf-eval | Number | Backed by |
|---|---|---|---|
| A, no agents | P1 (P0 on ci) | 30 minutes | The approved number. Replayed as the code reads it (no agent in the queue snapshots for 30 minutes): 4 episodes on MI355 in 30 days (2026-12-05, 12-09, 12-15, 12-24, each 79 minutes or more with 12 or more jobs waiting and nothing running), none on MI300. It ends when a job starts on the pool: replayed, those threads last 1 h 20 min, 1 h 20 min, 2 h 8 min and 28 h 32 min (7 h 38 min, 7 h 44 min, 5 h 42 min and 29 h 48 min when only no job waiting 30 minutes ended them, as normal queueing kept them open). |
| S per pool | P1 (P0 on ci), joins A's thread | 2 hours | The approved number; the research replayed it: 2 episodes, both real (12-15 during the image outage, 12-24 when MI355 perf-eval stopped for 28.5 hours). |
| I, pods lines | stops at P1 | 6-hour incident gap; a thread reopens within 48 hours | The approved rule (a day line, P1 when a job stays failed); the gap is the research's: 8 incidents, all from images that could not be pulled (MI300 on 12-07; MI355 on 12-12, 12-13, 12-14 twice, 12-15 and 12-17; MI300 on 12-15). Reopening within 48 hours makes MI355's six one thread (one post, five replies), so a known outage starts one thread, not one per nightly build. |
| U | P1 | 10 attempts, 2+ builds, 30 minutes | The approved numbers: the research could not back one, as U never fired in 30 days (the pods failed one build at a time). |
| B, C, N | not applied | | C (a job waiting 90 minutes) opened 26 episodes on MI355 in 30 days, nearly all normal queueing, and still 3 at 8 hours; B needs the queue's capacity, which for `mi355_perf_eval` is out of date (3 in `pools.py`, 8 since 2026-12-11); perf-eval lost 2 agents in 30 days. |

Perf-eval stops at P1 because no merge waits on it, as the research
recommended; A and S per pool page on ci's pools. For the same reason a
perf-eval queue that no scan can read for 60 minutes is an *Unread queue*
line in the daily message (item 19), the quietest form that still tells
someone, not item 18 or a P1: `ci` is still checked, only that pool's
item 20 is blind meanwhile (item 21 comes from spans and Fivetran, not the
scan), and an alert about not reading it must not outrank the alerts it
feeds. Replayed through the
engine, the set above starts 7 P1 threads in those 30 days (4 for no agents
with 2 pool stops joining them; 3 for pods: MI355's image outage of 12-12
to 12-17, reopened five times, and MI300's on 12-07 and 12-15), none in the
quiet weeks (2026-11-25 to 12-04, 12-18 to 12-23), and no page.

Not covered: a perf-eval workload failing its own runs night after night
(kimi_k3 over the Hugging Face cache's disk quota, 2026-12-02 to 12-09), and
nights when no ROCm perf-eval build was triggered at all (release-v2's ROCm
image step failed on 11-28, 11-29, 11-30 and 12-24).
