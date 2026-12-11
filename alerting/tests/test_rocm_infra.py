"""Rules I, U and N and the P2 lines `pods`, `agents`, `gpu` and `node`
through the real engine (docs/rocm-rules.md)."""

from __future__ import annotations

from datetime import timedelta

from alerting.rocm.simulator import END, World, at, gate, job, passed, pr_branch

T = at("2026-10-08T17:01:00")
DPX = "amd_mi355_dpx"
COLLISION = "DPX GPU collision: /dev/dri/renderD160 (e2-a0) is already locked by another CI job; refusing to start tests."
PERMISSION = (
    "buildkite-agent: fatal: failed to set meta-data: PUT https://agent.buildkite.com/v3/jobs/x/data/set:"
    " 403 Forbidden: missing required permissions write_build_metadata"
)


def m(n: float) -> timedelta:
    return timedelta(minutes=n)


def dpx_log(exit_status: int = 1) -> list[str]:
    return ["~~~ Running commands", "$ runner checks", COLLISION, END.format(exit_status)]


def dpx(when, unit: int, group: str = ":amd: (MI355 DPX) LoRA", **kw):  # type: ignore[no-untyped-def]
    return job(when, group=group, queue=DPX, branch=pr_branch(unit), pr=unit, seconds=20, **kw)


def test_one_infrastructure_line_posts_its_own_p2_message_at_once() -> None:
    w = World(T)
    w.add(dpx(T + m(3), 1, retried=True, retry_type="automatic"), log=dpx_log())
    w.run(T + m(10))
    assert [s[1:5] for s in w.slack()] == [("post", "pool:MI355-DPX/hardware", "", "P2")]
    assert w.slack()[0][0] == "10-08 17:05"


def test_the_incident_rises_to_p1_when_a_job_with_the_line_stays_failed() -> None:
    w = World(T)
    w.add(dpx(T + m(3), 1, retried=True, retry_type="automatic"), log=dpx_log())
    w.add(dpx(T + m(9), 2), log=dpx_log())
    w.run(T + m(14))
    assert [s[1:5] for s in w.slack()] == [
        ("post", "pool:MI355-DPX/hardware", "", "P2"),
        ("reply", "pool:MI355-DPX/hardware", "B", "P1"),
    ]


def test_a_second_build_alone_does_not_raise_an_incident() -> None:
    w = World(T)
    for i in range(4):
        first = dpx(T + m(3 + i), i, retried=True, retry_type="automatic")
        w.add(first, log=dpx_log())
        w.passes.append(passed(first, T + m(8 + i), retry_of=True))
    w.run(T + m(20))
    assert [s[4] for s in w.slack()] == ["P2"]


def test_an_incident_whose_jobs_all_recover_is_edited_and_resolves_after_60_minutes() -> None:
    w = World(T)
    first = dpx(T + m(3), 1, retried=True, retry_type="automatic")
    w.add(first, log=dpx_log())
    w.passes.append(passed(first, T + m(6), retry_of=True))
    w.run(T + m(70))
    edits = w.slack(edits=True)
    assert any(kind == "update" and "resolved" in title for _, kind, _, _, _, title in edits)
    assert edits[-1][0] == "10-08 18:05"
    root = [a for _, a in w.actions if a.delivery_id.endswith(":e00001")][0]
    assert any("Recovered by retry" in str(part) for line in root.message.lines for part in line)


def test_the_ladder_pages_at_10_counted_jobs_from_2_units_and_2_groups() -> None:
    w = World(T)
    for i in range(10):
        w.add(dpx(T + m(3 + i), i % 5, group=f":amd: (MI355 DPX) G{i % 4}"), log=dpx_log())
    w.run(T + m(20))
    assert w.pages() == [("10-08 17:13", "pool:MI355-DPX/hardware")]


def test_one_test_group_never_pages_through_the_ladder() -> None:
    w = World(T)
    for i in range(12):
        w.add(dpx(T + m(3 + i), i), log=dpx_log())
    w.run(T + m(20))
    assert w.pages() == [] and max(s[4] or "" for s in w.slack()) == "P1"


def test_one_pull_request_never_pages_through_the_ladder() -> None:
    w = World(T)
    for i in range(12):
        w.add(dpx(T + m(3 + i), 7, group=f":amd: (MI355 DPX) G{i}"), log=dpx_log())
    w.run(T + m(20))
    assert w.pages() == []


def test_unread_stand_ins_count_only_after_reads_from_their_own_group() -> None:
    """Scenario 8e: one read job of one group plus 9 unread fast failures of
    another group stay at P1 until a job of the second group is read."""
    w = World(T)
    w.add(dpx(T + m(3), 1, group=":amd: (MI355 DPX) A"), log=dpx_log())
    w.add(dpx(T + m(3), 2, group=":amd: (MI355 DPX) C"), log=dpx_log())
    w.add(dpx(T + m(3), 3, group=":amd: (MI355 DPX) C"), log=dpx_log())
    stand = [dpx(T + m(5 + i), 10 + i, group=":amd: (MI355 DPX) B") for i in range(8)]
    for s in stand:
        w.add(s)
        w.unreadable.add(s.job_uuid)
    w.run(T + m(14))
    assert w.pages() == []
    late = dpx(T + m(15), 30, group=":amd: (MI355 DPX) B")
    w.add(late, log=dpx_log())
    w.run(T + m(16))
    assert w.pages() == [("10-08 17:17", "pool:MI355-DPX/hardware")]


def test_unread_stand_ins_never_open_an_incident_on_their_own() -> None:
    """A stand-in only joins an open incident: unread fast failures 2.5 hours
    after the last read job of their shape post nothing."""
    w = World(T)
    w.add(dpx(T + m(3), 1, group=":amd: (MI355 DPX) A"), log=dpx_log())
    for i in range(3):
        s = dpx(T + m(150 + i), 10 + i, group=":amd: (MI355 DPX) B")
        w.add(s)
        w.unreadable.add(s.job_uuid)
    w.run(T + m(156))
    assert [x[:3] for x in w.slack() if x[1] == "post"] == [("10-08 17:05", "post", "pool:MI355-DPX/hardware")]


def test_a_hugging_face_incident_stops_at_p1() -> None:
    hf = "429 Too Many Requests: you have reached your 'api' rate limit."
    w = World(T)
    for i in range(14):
        w.add(
            job(T + m(3 + i), group=f":amd: (MI300) G{i % 5}", branch=pr_branch(i), pr=i),
            log=["~~~ Running commands", "--- Test log", hf, END.format(1)],
        )
    w.run(T + m(20))
    assert {s[2] for s in w.slack()} == {"hub"} and w.pages() == []
    assert max(s[4] or "" for s in w.slack()) == "P1"


def test_a_pods_incident_is_a_day_line_until_a_second_build_or_p1() -> None:
    w = World(T)
    first = job(T + m(3), queue="amd_mi300_1", seconds=None, exit_status=-1, signal="STACK_ERROR", retried=True, retry_type="automatic")
    w.add(first)
    w.passes.append(passed(first, T + m(20), retry_of=True))
    w.run(T + m(10))
    assert w.slack() == [] and any("pods:" in line for line in w.day_lines())
    w.add(job(T + m(11), queue="amd_mi300_1", seconds=None, exit_status=-1, signal="STACK_ERROR", retried=True, retry_type="automatic"))
    w.run(T + m(14))
    assert [s[1:5] for s in w.slack()] == [("post", "pool:MI300/pods", "", "P2")]


def test_retry_failed_without_the_line_raises_the_incident_and_says_so() -> None:
    w = World(T)
    first = dpx(T + m(3), 1, retried=True, retry_type="automatic")
    w.add(first, log=dpx_log())
    retry = job(T + m(15), group=first.label, queue=DPX, build=first.build_number, branch=first.branch, pr=1)
    w.add(retry)
    w.run(T + m(20))
    s = w.slack()
    assert [x[4] for x in s] == ["P2", "P1"]
    root = [a for _, a in w.actions if ":e" in a.delivery_id][-1]
    assert any("Retry failed without the line: exit 1" in str(part) for line in root.message.lines for part in line)


def test_the_gate_403_line_is_p1_at_once_because_exit_1_has_no_automatic_retry() -> None:
    from alerting.rocm.model import RetryRule

    rules = (RetryRule("75", None, 2), RetryRule("-1", None, 2), RetryRule("-10", None, 2))
    w = World(at("2026-12-08T21:27:00"))
    w.add(gate(at("2026-12-08T21:29:23"), branch=pr_branch(1), pr=1, rules=rules), log=["~~~ Running commands", PERMISSION, END.format(1)])
    w.run(at("2026-12-08T21:33:00"))
    assert w.slack() == [
        ("12-08 21:31", "post", "pipeline/credentials", "", "P1",
         "look at the pipeline: credentials, the agent token lacks the permission write_build_metadata (cluster or queue token settings)"),
    ]


def test_a_resolved_rule_i_thread_never_reopens() -> None:
    w = World(T)
    w.add(dpx(T + m(3), 1), log=dpx_log())
    w.add(dpx(T + m(130), 2), log=dpx_log())
    w.run(T + m(140))
    posts = [s for s in w.slack() if s[1] == "post"]
    assert [p[2] for p in posts] == ["pool:MI355-DPX/hardware"] * 2
    assert len({a.delivery_id for _, a in w.actions if a.delivery_id.endswith(":root")} - {""}) >= 2


def test_runner_stops_without_a_line_need_two_units_on_a_pool() -> None:
    stop = ["~~~ Running commands", "$ python -c 'import vllm'", "ImportError: x", END.format(1)]
    w = World(T)
    w.add(job(T + m(3), queue="amd_mi355_1", branch=pr_branch(1), pr=1, seconds=30), log=stop)
    w.add(job(T + m(4), queue="amd_mi355_1", branch=pr_branch(1), pr=1, seconds=30, group="other"), log=stop)
    w.run(T + m(8))
    assert w.slack() == []
    w.add(job(T + m(9), queue="amd_mi355_1", branch=pr_branch(2), pr=2, seconds=30), log=stop)
    w.run(T + m(12))
    assert [s[2] for s in w.slack()] == ["pool:MI355/hardware"]


# ---------------------------------------------------------------------------
# U
# ---------------------------------------------------------------------------


def _never(w: World, n: int, *, builds: int, gap: float = 2) -> None:
    for i in range(n):
        w.add(job(T + m(3 + gap * i), queue="amd_mi355_dpx", build=500000 + i % builds, seconds=None, exit_status=-1, signal="STACK_ERROR", retried=True, retry_type="automatic"))


def test_u_fires_at_10_never_started_attempts_on_2_builds() -> None:
    w = World(T)
    _never(w, 10, builds=2)
    w.run(T + m(30))
    rules = [s for s in w.slack() if s[4] == "P1"]
    assert rules and rules[0][2] == "pool:MI355-DPX/pods" and "not starting jobs" in rules[0][5]
    assert rules[0][0] == "10-08 17:23"


def test_u_needs_2_builds_and_10_attempts() -> None:
    w = World(T)
    _never(w, 12, builds=1)
    w.run(T + m(30))
    assert not any("not starting jobs" in s[5] for s in w.slack())
    w2 = World(T)
    _never(w2, 9, builds=3)
    w2.run(T + m(30))
    assert not any("not starting jobs" in s[5] for s in w2.slack())


def test_u_chains_break_after_30_quiet_minutes() -> None:
    w = World(T)
    _never(w, 10, builds=2, gap=31)
    w.run(T + m(330))
    assert not any("not starting jobs" in s[5] for s in w.slack())


# ---------------------------------------------------------------------------
# N
# ---------------------------------------------------------------------------


def lost(when, unit: int, group: str = ":amd: (MI355) G", **kw):  # type: ignore[no-untyped-def]
    return job(when, group=group, queue="amd_mi355_1", branch=pr_branch(unit), pr=unit, exit_status=-1, **kw)


def test_n_is_p1_at_3_sources_within_30_minutes() -> None:
    w = World(T)
    w.add(lost(T + m(3), 1), lost(T + m(5), 2))
    w.run(T + m(8))
    assert w.slack() == []
    w.add(lost(T + m(9), 3))
    w.run(T + m(12))
    assert [s[1:5] for s in w.slack()] == [("post", "pool:MI355", "", "P1")]


def test_n_pages_at_10_jobs_from_2_units_and_2_groups() -> None:
    w = World(T)
    for i in range(10):
        w.add(lost(T + m(3 + i), i % 4, group=f":amd: (MI355) G{i % 3}"))
    w.run(T + m(20))
    assert w.pages() == [("10-08 17:13", "pool:MI355")]


def test_n_of_one_group_stays_p1() -> None:
    w = World(T)
    for i in range(12):
        w.add(lost(T + m(3 + i), i))
    w.run(T + m(20))
    assert w.pages() == []


def test_lost_agents_that_the_retry_recovered_are_an_agents_line_only() -> None:
    w = World(T)
    for i in range(5):
        first = lost(T + m(3 + i), i % 2, retried=True, retry_type="automatic", node=f"node-{i}")
        w.add(first)
        w.passes.append(passed(first, T + m(10 + i), retry_of=True))
    w.run(T + m(20))
    assert w.slack() == []
    assert any(" agents: MI355: 5 lost agents in 30 min on 5 builds" in line for line in w.day_lines())


def test_a_node_line_needs_3_jobs_from_2_sources_in_24_hours() -> None:
    w = World(T)
    for i in range(3):
        first = lost(T + m(3 + 60 * i), i % 2, retried=True, retry_type="automatic", node="node-77")
        w.add(first)
        w.passes.append(passed(first, T + m(10 + 60 * i), retry_of=True))
    w.run(T + m(140))
    assert any(" node: node-77: 3 lost agents" in line for line in w.day_lines())


def test_gpu_faults_from_3_sources_on_a_pool_are_a_gpu_line() -> None:
    w = World(T)
    for i in range(3):
        w.add(job(T + m(3 + 20 * i), queue="amd_mi300_1", branch=pr_branch(i), pr=i, exit_status=134, node=f"n{i}"))
    w.run(T + m(50))
    assert any(" gpu: MI300: GPU-fault exits from 3 sources in 3 h" in line for line in w.day_lines())


# ---------------------------------------------------------------------------
# Incident identity, day lines and unseen retries
# ---------------------------------------------------------------------------


def _pods(when, build: int, group: str, **kw):  # type: ignore[no-untyped-def]
    return job(when, queue="amd_mi300_1", build=build, seconds=None, exit_status=-1, signal="STACK_ERROR", group=group, **kw)


def test_a_row_that_arrives_late_with_an_earlier_finish_stays_in_its_incident() -> None:
    """Fivetran rows come 5-25 minutes late: the incident keeps its thread
    and is not announced again."""
    w = World(at("2026-11-07T09:51:00"))
    start = w.now
    for i in range(3):
        w.add(_pods(start + m(10 + i), 700 + i % 2, f":amd: (MI300) G{i}"))
    late = _pods(start + m(7), 702, ":amd: (MI300) G9")
    w.add(late)
    w.arrivals[late.job_uuid] = start + m(29)
    w.run(start + m(60))
    assert [s[1:5] for s in w.slack()] == [("post", "pool:MI300/pods", "", "P1")]
    assert len([e for e in w.state.episodes if e.rule == "I"]) == 1


def test_an_n_incident_keeps_its_thread_when_an_earlier_job_is_known_to_stay_failed_later() -> None:
    from alerting.rocm.model import RetryRule

    w = World(at("2026-10-08T22:01:00"))
    start = w.now
    w.add(lost(start + m(1), 1, group=":amd: (MI355) G1", rules=(RetryRule("-1", None, 1),)))
    for i, t in enumerate((5, 6, 8)):
        w.add(lost(start + m(t), 10 + i, group=f":amd: (MI355) G{i + 2}", rules=()))
    w.run(start + m(60))
    assert [s[1:5] for s in w.slack()] == [("post", "pool:MI355", "", "P1")]
    assert len([e for e in w.state.episodes if e.rule == "N"]) == 1


def test_a_pods_day_line_is_rewritten_with_its_count_and_recovered_by_retry() -> None:
    w = World(at("2026-11-07T09:51:00"))
    start = w.now
    for i in range(3):
        a = job(start + m(3 + i), queue=DPX, build=555, seconds=None, exit_status=-1, signal="STACK_ERROR",
                retried=True, retry_type="automatic", group=f":amd: (MI355 DPX) G{i}")
        w.add(a)
        w.passes.append(passed(a, start + m(15 + i), retry_of=True))
    w.run(start + m(120))
    assert w.slack() == []
    assert [line.split(" ", 1)[1] for line in w.day_lines()] == [
        "pods: pool:MI355-DPX: 3 jobs never started on build 555; recovered by retry at 11-07 10:08"
    ]
    day_edits = [a for _, a in w.actions if ":day:" in a.delivery_id and ":e" in a.delivery_id]
    assert "recovered by retry at 11-07 10:08" in str(day_edits[-1].message.lines)


def test_an_incident_with_a_retry_that_never_ran_ends_and_a_later_one_pages_in_a_new_thread() -> None:
    """A retry canceled with its build before it started leaves no span or
    row: once the build has finished the job is settled, so its incident
    ends and resolves, and a later incident pages in a new thread."""
    w = World(T, followups=True)
    unseen = dpx(T + m(2), 50, ":amd: (MI355 DPX) G9", retried=True, retry_type="automatic")
    w.builds_done[unseen.build_number] = T + m(20)
    w.add(unseen, log=dpx_log())
    for i in range(10):
        w.add(dpx(T + m(3 + i), i % 5, f":amd: (MI355 DPX) G{i % 4}"), log=dpx_log())
    w.run(T + m(360))
    for i in range(10):
        w.add(dpx(T + m(362 + i), 20 + i % 5, f":amd: (MI355 DPX) G{i % 4}"), log=dpx_log())
    w.run(T + m(400))
    assert w.pages() == [("10-08 17:13", "pool:MI355-DPX/hardware"), ("10-08 23:13", "pool:MI355-DPX/hardware")]
    assert [s[1] for s in w.slack() if s[0] == "10-08 23:03"] == ["post"]


def test_an_automatic_retry_still_to_come_keeps_its_incident_open() -> None:
    """A gate job's retry can wait hours behind main: while its build runs,
    the incident holds and rises when the retry fails."""
    w = World(T, followups=True)
    first = gate(T + m(2), branch=pr_branch(1), pr=1, retried=True, retry_type="automatic")
    w.add(first, log=["~~~ Running commands", PERMISSION, END.format(1)])
    retry = gate(T + m(240), branch=first.branch, pr=1, build=first.build_number)
    w.add(retry, log=["~~~ Running commands", PERMISSION, END.format(1)])
    w.run(T + m(250))
    s = w.slack()
    assert s[0][1:5] == ("post", "pipeline/credentials", "", "P2")
    assert ("10-08 21:01", "reply", "pipeline/credentials", "B", "P1") in [x[:5] for x in s]
    assert not any(x[5].startswith("Resolved") for x in s)
