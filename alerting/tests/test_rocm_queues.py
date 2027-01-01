"""Rules Q, H, S, S per pool, A, B and C through the real engine (docs/rocm-rules.md)."""

from __future__ import annotations

from datetime import timedelta

from alerting.rocm.simulator import World, at, gate, scan_job

from alerting.rocm.model import GateStats, JobStart, JobState, PoolAgents

T = at("2026-12-04T00:01:00")


def m(n: float) -> timedelta:
    return timedelta(minutes=n)


# ---------------------------------------------------------------------------
# Q
# ---------------------------------------------------------------------------


def test_q_is_p1_over_60_minutes_and_pages_over_120() -> None:
    w = World(T)
    w.wait(scan_job("amd-cpu", T - m(50), build=107942), T + m(200))
    w.run(T + m(9))
    assert w.slack() == []
    w.run(T + m(12))
    assert [s[1:5] for s in w.slack()] == [("post", "pipeline", "", "P1")]
    # "More than 60 minutes": 60 exactly at 00:11 is not yet.
    assert w.slack()[0][0] == "12-04 00:13"
    w.run(T + m(75))
    assert w.slack()[1][:5] == ("12-04 01:13", "reply", "pipeline", "B@", "P0")


def test_q_ignores_other_pipelines() -> None:
    w = World(T)
    w.wait(scan_job("amd-cpu", T - m(200), pipeline="amd-ci"), T + m(60))
    w.run(T + m(10))
    assert w.slack() == []


def test_q_ends_and_the_thread_resolves_30_minutes_later() -> None:
    w = World(T)
    w.wait(scan_job("amd-cpu", T - m(65)), T + m(10))
    w.run(T + m(50))
    kinds = [s[1] for s in w.slack(edits=True)]
    assert kinds[0] == "post" and "update" in kinds and kinds[-1] == "reply"
    assert w.slack()[-1][5].startswith("Resolved after")


# ---------------------------------------------------------------------------
# H
# ---------------------------------------------------------------------------


def main_gate(build: int, created, **kw):  # type: ignore[no-untyped-def]
    g = gate(created + m(500), build=build, branch="main")
    from dataclasses import replace

    return replace(g, created_at=created, runnable_at=kw.get("runnable"), started_at=kw.get("started"), finished_at=kw.get("finished"), state=kw.get("state", JobState.PASSED))


def test_h_is_p1_60_minutes_after_the_gate_job_was_created_and_never_more() -> None:
    w = World(T)
    w.gate_jobs.append(main_gate(107942, T - m(55), runnable=T - m(54)))
    w.run(T + m(300))
    s = w.slack()
    assert s[0][:5] == ("12-04 00:07", "post", "pipeline", "", "P1")
    assert all(x[4] != "P0" for x in s)


def test_h_neither_ends_nor_announces_again_when_mains_gate_read_fails_for_one_evaluation() -> None:
    """main's newest builds have no gate job yet (their pipeline upload still
    runs): the main gate read fails instead of coming back empty, the
    evaluation is not good, and H keeps its episode."""
    w = World(T)
    w.gate_jobs.append(main_gate(107942, T - m(55), runnable=T - m(54), started=T - m(53), state=JobState.RUNNING))
    w.run(T + m(39))
    w.bad = True
    w.run(T + m(41))
    w.bad = False
    w.run(T + m(120))
    assert [s[:5] for s in w.slack()] == [("12-04 00:07", "post", "pipeline", "", "P1")]


def test_h_says_nothing_is_running_while_the_gate_job_waits_for_an_agent() -> None:
    w = World(T)
    w.gate_jobs.append(main_gate(107942, T - m(55), runnable=T - m(54)))
    w.run(T + m(8))
    root = w.actions[-1][1] if w.actions else None
    texts = [str(p) for _, a in w.actions for line in a.message.lines for p in line]
    assert any("Nothing is running: the gate job of build 107942 has waited 60 min for an amd-cpu agent" in t for t in texts)
    assert root is not None


def test_h_reports_a_running_gate_job_with_its_pass_statistics() -> None:
    w = World(T)
    w.gate_stats = (GateStats("refresh-rocm-base-amd", 100, 1200, 2400, 3000, T),)
    w.gate_jobs.append(main_gate(107942, T - m(55), runnable=T - m(54), started=T - m(53)))
    w.run(T + m(8))
    texts = [str(p) for _, a in w.actions for line in a.message.lines for p in line]
    assert any(
        "Gate job of build 107942 has been running 59 min. Passes of this step in the last 30 days: median 20, 95% under 40, longest 50 min; limit 540 min. Longer than any pass" in t
        for t in texts
    )


def test_h_says_only_this_build_is_stuck_when_a_later_main_build_passed() -> None:
    w = World(T)
    w.gate_jobs.append(main_gate(107942, T - m(55), runnable=T - m(54)))
    w.gate_jobs.append(main_gate(107950, T - m(40), runnable=T - m(40), started=T - m(39), finished=T - m(10)))
    w.run(T + m(8))
    texts = [str(p) for _, a in w.actions for line in a.message.lines for p in line]
    assert any("Only build 107942 is stuck: 1 later main builds have passed the gate step" in t for t in texts)


REBUILD = ("~~~ Running commands", "--- :docker: Building rocm-base as rocm/vllm-dev:base-abc", "#5 building")


def _texts(w: World, *, since=None):  # type: ignore[no-untyped-def]
    """Every message of the pipeline thread, as one string each."""
    return [
        (t, " ".join(str(p) for line in a.message.lines for p in line))
        for t, a in w.actions
        if ":day:" not in a.delivery_id and (since is None or t >= since)
    ]


def _running_main_gate(w: World, log: tuple[str, ...]) -> None:
    w.gate_stats = (GateStats("refresh-rocm-base-amd", 100, 1200, 2400, 3000, T),)
    g = main_gate(107942, T - m(55), runnable=T - m(54), started=T - m(53))
    w.gate_jobs.append(g)
    w.logs[g.job_uuid] = log


def test_h_names_a_stack_rebuild_from_its_first_post_and_keeps_it_between_reads() -> None:
    w = World(T, followups=True)
    _running_main_gate(w, REBUILD)
    w.run(T + m(40))
    messages = _texts(w)
    assert messages and messages[0][0] == T + m(6)
    assert all("Probably a stack rebuild." in body for _, body in messages)


def test_h_says_when_the_gate_job_waits_for_another_build_to_push_the_image() -> None:
    w = World(T, followups=True)
    _running_main_gate(w, ("~~~ Running commands", "--- :hourglass: Waiting for main's build to push the image"))
    w.run(T + m(8))
    assert all("Waiting for another build to push the image." in body for _, body in _texts(w))


def test_h_quotes_the_last_line_when_the_log_shows_no_build_step() -> None:
    w = World(T, followups=True)
    _running_main_gate(w, ("~~~ Running commands", "pulling rocm/vllm-dev:base"))
    w.run(T + m(8))
    assert all("No build step in the log; last line at ?: pulling rocm/vllm-dev:base" in body for _, body in _texts(w))


def test_h_says_the_gate_step_failed_when_nothing_runs_or_waits() -> None:
    w = World(T)
    w.gate_jobs.append(main_gate(107942, T - m(55)))
    w.gate_jobs.append(main_gate(107930, T - m(90), runnable=T - m(90), started=T - m(89), finished=T - m(70), state=JobState.FAILED))
    w.run(T + m(8))
    assert any("Nothing is running: the gate step failed on build 107930" in body for _, body in _texts(w))


def test_h_says_undetermined_when_no_row_holds() -> None:
    w = World(T)
    w.gate_jobs.append(main_gate(107942, T - m(55)))
    w.run(T + m(8))
    assert any("Undetermined: gate job state waiting" in body for _, body in _texts(w))


# ---------------------------------------------------------------------------
# S
# ---------------------------------------------------------------------------


def _builds(w: World, n: int, start) -> None:  # type: ignore[no-untyped-def]
    for i in range(n):
        w.gate_jobs.append(main_gate(108000 + i, start + m(i), started=start + m(i) + m(1), finished=start + m(i) + m(5)) if False else
                           _pr_gate(108000 + i, start + m(i)))


def _pr_gate(build: int, created):  # type: ignore[no-untyped-def]
    from dataclasses import replace

    g = gate(created + m(5), build=build, branch="author-01:x", pr=build)
    return replace(g, created_at=created, started_at=created + m(1), finished_at=created + m(5), state=JobState.PASSED)


def test_s_pages_when_no_gpu_job_starts_for_2_hours_and_3_builds_wait_an_hour() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T + m(1)))
    _builds(w, 3, T + m(10))
    w.run(T + m(119))
    assert w.pages() == []
    w.run(T + m(130))
    assert w.pages() == [("12-04 02:03", "pipeline")]


def test_s_stays_quiet_while_a_gate_job_of_main_runs_or_ended_under_30_minutes_ago() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T + m(1)))
    _builds(w, 3, T + m(10))
    w.gate_jobs.append(main_gate(107999, T + m(20), started=T + m(21), finished=T + m(110), state=JobState.FAILED))
    w.run(T + m(138))
    assert w.pages() == []
    w.run(T + m(142))
    assert w.pages() == [("12-04 02:21", "pipeline")]


def test_s_needs_starts_of_ci_only() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T + m(1)))
    w.starts += [JobStart("amd_mi300_1", "amd-ci", T + m(60 + i)) for i in range(5)]
    _builds(w, 3, T + m(10))
    w.run(T + m(130))
    assert w.pages() == [("12-04 02:03", "pipeline")]


def test_s_waits_30_minutes_after_a_main_gate_job_that_left_the_reads_when_it_ended() -> None:
    """Only unfinished and the newest main gate jobs are read: a stack
    rebuild that just ended is gone from the reads, and S still waits."""
    w = World(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T + m(1)))
    _builds(w, 3, T + m(10))
    rebuild = main_gate(107942, T + m(4), runnable=T + m(4), started=T + m(5))
    w.gate_jobs.append(rebuild)
    w.run(T + m(124))
    w.gate_jobs.remove(rebuild)
    w.run(T + m(152))
    assert w.pages() == []
    w.run(T + m(160))
    assert w.pages() == [("12-04 02:35", "pipeline")]


def test_s_counts_builds_not_their_gate_jobs() -> None:
    """Two builds with two gate jobs each are 2 builds: S needs 3."""
    from dataclasses import replace

    w = World(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T + m(1)))
    for i in range(2):
        for k, step in enumerate(("refresh-rocm-base-amd", "image-build-amd")):
            g = _pr_gate(108000 + i, T + m(10 + i) + timedelta(seconds=k))
            w.gate_jobs.append(replace(g, step_key=step, job_uuid=f"{g.job_uuid}-{k}"))
    w.run(T + m(140))
    assert w.pages() == []


class _Newest30(World):
    """The gate read as sources.py makes it: the newest 30 gate jobs on every
    branch (main's own read is not modelled; main is quiet here)."""

    def _gate_view(self, now):  # type: ignore[no-untyped-def]
        seen = sorted(super()._gate_view(now), key=lambda g: g.created_at or T, reverse=True)
        return seen[:30]


def test_s_counts_builds_from_earlier_reads_when_the_newest_30_gate_jobs_are_all_young() -> None:
    """At 20 builds an hour, two gate jobs each, no build 60 minutes old is
    in one read: S counts the builds it saw on earlier evaluations."""
    from dataclasses import replace

    w = _Newest30(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T + m(1)))
    for i in range(100):
        for k, step in enumerate(("refresh-rocm-base-amd", "image-build-amd")):
            g = _pr_gate(108000 + i, T + m(3 * i))
            w.gate_jobs.append(replace(g, step_key=step, job_uuid=f"{g.job_uuid}-{k}"))
    w.run(T + m(130))
    assert w.pages() == [("12-04 02:03", "pipeline")]


def test_h_holds_and_s_stays_quiet_behind_a_running_main_gate_job_while_older_main_builds_run_tests() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T + m(1)))
    for i in range(8):
        w.gate_jobs.append(main_gate(107900 + i, T - m(300 - i), runnable=T - m(300 - i), started=T - m(299 - i), finished=T - m(280 - i)))
    w.gate_jobs.append(main_gate(107942, T + m(5), runnable=T + m(5), started=T + m(6)))
    w.gate_jobs.append(main_gate(107950, T + m(10)))
    _builds(w, 3, T + m(10))
    w.run(T + m(150))
    assert [s[1:5] for s in w.slack()][:1] == [("post", "pipeline", "", "P1")]
    assert "main held" in w.slack()[0][5] and w.pages() == []


# ---------------------------------------------------------------------------
# S per pool
# ---------------------------------------------------------------------------


def test_a_pool_where_nothing_started_since_a_job_became_runnable_pages_at_2_hours() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi355_4", "amd-ci", T + m(1)))
    w.wait(scan_job("amd_mi355_4", T + m(5)), T + m(500))
    w.run(T + m(126))
    assert w.pages() == [("12-04 02:07", "pool:MI355")]


def test_a_pool_stop_holds_after_its_jobs_leave_and_ends_when_a_job_starts_on_the_pool() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi355_4", "amd-ci", T + m(1)))
    w.wait(scan_job("amd_mi355_4", T + m(5)), T + m(150))
    w.starts.append(JobStart("amd_mi355_8", "amd-ci", T + m(200)))
    w.run(T + m(260))
    pool = [s[:2] for s in w.slack() if s[2] == "pool:MI355"]
    assert pool == [("12-04 02:07", "post"), ("12-04 03:51", "reply")]


def test_a_job_that_waits_while_other_jobs_of_its_pool_start_is_not_a_pool_stop() -> None:
    """The 10-18 05:25 shape: jobs of the same pool started after the waiting
    job became runnable, so the pool did not stop (that is rule C)."""
    w = World(T)
    w.wait(scan_job("amd_mi355_4", T + m(5)), T + m(500))
    w.starts.append(JobStart("amd_mi355_4", "ci", T + m(30)))
    w.run(T + m(200))
    assert all(s[2] != "pool:MI355" for s in w.slack())
    assert any(s[2] == "capacity:MI355" and s[4] == "P1" for s in w.slack())


# ---------------------------------------------------------------------------
# A, B, C
# ---------------------------------------------------------------------------


def test_c_is_p1_when_a_ci_job_waits_90_minutes_on_a_gpu_queue() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T + m(100)))
    w.wait(scan_job("amd_mi300_1", T - m(85)), T + m(60))
    w.run(T + m(3))
    assert w.slack() == []
    w.run(T + m(7))
    assert [s[1:5] for s in w.slack()] == [("post", "capacity:MI300", "", "P1")]


def test_c_does_not_run_on_the_gate_queue() -> None:
    w = World(T)
    w.wait(scan_job("amd-cpu", T - m(55)), T + m(1))
    w.run(T + m(10))
    assert all(not s[2].startswith("capacity") for s in w.slack())


def test_a_pages_when_a_pool_has_no_agents_and_a_ci_job_waited_30_minutes() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi250", "ci", T + m(1)))
    w.agents = [PoolAgents("amd_mi250", 0, 0, 0, 6, T)]
    w.wait(scan_job("amd_mi250", T - m(31)), T + m(60))
    w.run(T + m(3))
    assert w.pages() == [("12-04 00:01", "capacity:MI250")]


def test_b_is_p1_under_half_the_agents_with_3_jobs_waiting_and_p0_under_a_quarter() -> None:
    def world(agents: int) -> World:
        w = World(T)
        w.starts.append(JobStart("amd_mi300_1", "ci", T + m(1)))
        w.agents = [PoolAgents("amd_mi300_1", agents, agents, agents, 6, T)]
        for i in range(3):
            w.wait(scan_job("amd_mi300_1", T - m(31 + i)), T + m(60))
        w.run(T + m(1))
        return w

    assert [s[4] for s in world(95).slack()] == ["P1"]  # limit 192
    assert world(96).slack() == []
    assert world(47).pages() == [("12-04 00:01", "capacity:MI300")]


def test_b_skips_mixed_size_queues() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi300", "ci", T + m(1)))
    w.agents = [PoolAgents("amd_mi300", 1, 1, 1, 6, T)]
    for i in range(3):
        w.wait(scan_job("amd_mi300", T - m(31 + i)), T + m(60))
    w.run(T + m(1))
    assert w.slack() == []


# ---------------------------------------------------------------------------
# Perf-eval pools
# ---------------------------------------------------------------------------

PERF = "mi355_perf_eval"
PERF_URL = "https://buildkite.com/vllm/perf-eval/builds"


def perf_job(runnable, *, build: int = 1001, label: str = ":amd: kimi_k3-mi355x"):  # type: ignore[no-untyped-def]
    return scan_job(PERF, runnable, build=build, label=label, pipeline="perf-eval")


def test_a_perf_eval_stall_is_one_p1_thread_and_never_pages() -> None:
    """The 2026-12-24 shape: 12 MI355 jobs of perf-eval build 1001 runnable
    at 09:40 and no pod starts. No agents while they wait 30 minutes is P1;
    the pool stop at 2 hours joins that thread; nothing pages."""
    from alerting.rocm import render
    from alerting.rocm.model import Post

    w = World(at("2026-12-24T09:01:00"))
    w.starts.append(JobStart(PERF, "perf-eval", at("2026-12-24T09:03:00")))
    w.agents = [PoolAgents(PERF, 0, 0, 0, 30, w.now)]
    jobs = [perf_job(at("2026-12-24T09:40:00"), label=f":amd: w{i}-mi355x") for i in range(12)]
    for j in jobs:
        w.wait(j, at("2026-12-25T14:11:00"))
    w.run(at("2026-12-24T12:00:00"))

    assert [s[:5] for s in w.slack()] == [
        ("12-24 10:11", "post", "pool:MI355-PERF", "", "P1"),
        ("12-24 11:41", "reply", "pool:MI355-PERF", "", "P1"),
    ]
    assert w.slack()[0][5] == "look at the pool's capacity: MI355 perf-eval, no agents while 12 perf-eval jobs waited 30+ min"
    assert "MI355 perf-eval stopped taking work" in w.slack()[1][5]
    post = next(a for _, a in w.actions if isinstance(a, Post) and ":day:" not in a.delivery_id)
    assert render.line(post.message.lines[0]).startswith(
        f"Longest wait: <{PERF_URL}/1001#{jobs[0].job_uuid}|perf-eval build 1001> · :amd: w0-mi355x · {PERF}"
    )


def test_perf_eval_jobs_queueing_behind_running_jobs_raise_nothing() -> None:
    """A normal night: 12 jobs share the slots and wait for hours while
    others start, so the long-wait rule (C) does not apply to these pools."""
    w = World(T)
    w.agents = [PoolAgents(PERF, 3, 3, 3, 30, T)]
    w.starts += [JobStart(PERF, "perf-eval", T + m(1 + 40 * i)) for i in range(10)]
    for i in range(12):
        w.wait(perf_job(T + m(5), label=f":amd: w{i}-mi355x"), T + m(5 + 30 * i))
    w.run(T + m(400))
    assert w.slack() == []


def test_perf_eval_starts_never_count_for_a_ci_pool() -> None:
    """MI355 perf-eval runs on its own pool: its jobs starting do not mean
    the ci MI355 pool takes work."""
    w = World(T)
    w.starts.append(JobStart("amd_mi355_4", "ci", T + m(1)))
    w.wait(scan_job("amd_mi355_4", T + m(5)), T + m(500))
    w.starts += [JobStart(PERF, "perf-eval", T + m(10 + 20 * i)) for i in range(8)]
    w.run(T + m(126))
    assert w.pages() == [("12-04 02:07", "pool:MI355")]


def test_a_failing_perf_eval_scan_neither_ages_old_waits_into_an_alert_nor_holds_back_ci() -> None:
    """Perf-eval scans are not required reads. While mi355_perf_eval's scan
    fails, the 12 jobs kept from its last scan (canceled since) must not
    age into a perf-eval alert, and ci's gate queue still alerts."""
    w = World(at("2026-12-24T09:01:00"))
    w.agents = [PoolAgents(PERF, 0, 0, 0, 30, w.now)]
    for i in range(12):
        w.wait(perf_job(at("2026-12-24T09:40:00"), label=f":amd: w{i}-mi355x"), at("2026-12-24T09:50:00"))
    w.wait(scan_job("amd-cpu", at("2026-12-24T09:05:00"), build=112903), at("2026-12-24T13:00:00"))
    w.run(at("2026-12-24T09:45:00"))
    w.failed_scans.add(PERF)
    w.run(at("2026-12-24T12:00:00"))
    assert [s[1:5] for s in w.slack()] == [("post", "pipeline", "", "P1"), ("reply", "pipeline", "B@", "P0")]
    # The scan has failed for over 60 minutes: a P2 line says so, not rule M.
    assert [line[:38] for line in w.day_lines()] == ["10:47 Unread queue · MI355 perf-eval ·"]


def test_an_open_perf_eval_stall_holds_as_it_stands_while_its_scan_fails() -> None:
    """The stall was posted; then the queue's scan fails while its jobs are
    canceled. The pool-stop reply must not come from jobs kept from the last
    scan, and the thread must not end until the queue is scanned again."""
    w = World(at("2026-12-24T09:01:00"))
    w.agents = [PoolAgents(PERF, 0, 0, 0, 30, w.now)]
    for i in range(12):
        w.wait(perf_job(at("2026-12-24T09:40:00"), label=f":amd: w{i}-mi355x"), at("2026-12-24T10:20:00"))
    w.run(at("2026-12-24T10:15:00"))
    posted = [("12-24 10:11", "post", "pool:MI355-PERF", "", "P1")]
    assert [s[:5] for s in w.slack()] == posted
    w.failed_scans.add(PERF)
    w.run(at("2026-12-24T12:30:00"))
    stall = [s for s in w.slack() if s[2] == "pool:MI355-PERF"]
    assert [s[:5] for s in stall] == posted
    w.failed_scans.clear()
    w.run(at("2026-12-24T13:30:00"))
    stall = [s for s in w.slack() if s[2] == "pool:MI355-PERF"]
    assert stall[-1][:2] == ("12-24 13:03", "reply")
    assert "ended: no perf-eval job waits 30+ minutes at two scans in a row" in stall[-1][5]


def test_a_perf_eval_stall_ends_when_a_job_starts_not_when_the_queue_drains() -> None:
    """2026-12-05: build 879's 12 MI355 jobs waited with no pod from 09:20,
    pods came back at 10:40, and the jobs then queued for hours as on any
    night. The thread ends when the first job starts, not hours later when
    no job has waited 30 minutes for two scans."""
    w = World(at("2026-12-05T09:01:00"))
    w.agents = [PoolAgents(PERF, 0, 0, 0, 30, w.now)]
    back = at("2026-12-05T10:40:00")
    for i in range(12):
        w.wait(perf_job(at("2026-12-05T09:20:00"), build=879, label=f":amd: w{i}-mi355x"), back + m(40 * i))
        w.starts.append(JobStart(PERF, "perf-eval", back + m(40 * i)))
    w.run(back - m(1))
    w.agents = [PoolAgents(PERF, 1, 1, 1, 30, back)]
    w.run(at("2026-12-05T18:00:00"))
    assert [s[:5] for s in w.slack()] == [
        ("12-05 09:51", "post", "pool:MI355-PERF", "", "P1"),
        ("12-05 11:11", "reply", "pool:MI355-PERF", "", None),
    ]
    assert w.slack()[-1][5] == "Resolved after 1 h 20 min; peak P1; ended: a job started on MI355 perf-eval"


def test_the_first_line_says_longest_wait_only_when_it_is_the_longest_wait() -> None:
    """gate_queue_stall_1204 at 01:53: a wait kept from before builds were
    stored has no build to link. The first line then links the oldest wait
    that has one and says so; the next line gives the longest wait."""
    from alerting.rocm import render
    from alerting.rocm.model import Post

    w = World(T)
    w.wait(scan_job("amd-cpu", T - m(90), build=0, label="bucket job"), T + m(60))
    w.wait(scan_job("amd-cpu", T - m(70), build=107940, branch="author-08:topic"), T + m(60))
    w.run(T)
    post = next(a for _, a in w.actions if isinstance(a, Post) and ":day:" not in a.delivery_id)
    first, second = (render.plain(line) for line in post.message.lines[:2])
    assert first == "Oldest linked wait: build 107940 · author-08:topic · job · amd-cpu · waiting 70 min (runnable since 12-03 22:51)"
    assert second.startswith("2 ci jobs on amd-cpu waiting over 60 min; the longest has waited 90 min.")


def test_a_wait_kept_from_an_earlier_scan_keeps_its_branch_and_label() -> None:
    """Between GPU scans a waiting alert names its job from the last scan as
    a fresh scan does; an entry kept before branches and labels were stored
    still reads."""
    from alerting.rocm import queues, render
    from alerting.rocm.config import Params
    from alerting.rocm.context import Context
    from alerting.rocm.model import EngineState, Observations, StateRow

    runnable = (T - m(31)).isoformat()
    stored = {
        "jobs": {
            "a": ["amd_mi355_1", runnable, 107940, "main", ":amd: (MI355) LoRA"],
            "b": ["amd_mi355_1", runnable, 107941],
        }
    }
    ctx = Context(now=T, p=Params(), rows={}, jobs={}, failures={}, results={}, open={}, episodes=(), threads=(),
                  obs=Observations(now=T), state=EngineState(state=StateRow(waiting=stored)), track={})
    assert sorted(render.plain(queues.waiting_ref(w, T)) for w in queues.waiting_now(ctx)) == [
        "build 107941 · amd_mi355_1 · waiting 31 min (runnable since 12-03 23:30)",
        "main build 107940 · :amd: (MI355) LoRA · amd_mi355_1 · waiting 31 min (runnable since 12-03 23:30)",
    ]
