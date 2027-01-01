"""Rules I, U and N and the P2 lines `pods`, `agents`, `gpu` and `node`
through the real engine (docs/rocm-rules.md)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from alerting.rocm import render
from alerting.rocm.simulator import END, World, at, gate, job, passed, pr_branch

T = at("2026-10-08T17:01:00")
BK = "https://buildkite.com/vllm/ci/builds"
GH = "https://github.com/vllm-project/vllm/pull"


def uid(n: int) -> str:
    """A job uuid the simulator's own counter never makes."""
    return f"22222222-0000-4000-8000-{n:012d}"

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
    assert w.slack() == [] and [line.split(" · ")[0] for line in w.day_lines()] == ["17:05 Pods"]
    assert w.day_lines()[0].endswith(" · waiting for its automatic retry")
    w.add(job(T + m(11), queue="amd_mi300_1", seconds=None, exit_status=-1, signal="STACK_ERROR", retried=True, retry_type="automatic"))
    w.run(T + m(14))
    assert [s[1:5] for s in w.slack()] == [("post", "pool:MI300/pods", "", "P2")]
    # The posted line says where the incident went.
    assert w.day_lines()[0].endswith(" · a second build was hit: now its own message")


def test_retry_failed_without_the_line_raises_the_incident_and_says_it_stayed_failed() -> None:
    """The lead line shows the attempt with the line, the count line that
    its job stayed failed; no row repeats the job."""
    w = World(T)
    first = dpx(T + m(3), 1, retried=True, retry_type="automatic")
    w.add(first, log=dpx_log())
    retry = job(T + m(15), group=first.label, queue=DPX, build=first.build_number, branch=first.branch, pr=1)
    w.add(retry)
    w.run(T + m(20))
    s = w.slack()
    assert [x[4] for x in s] == ["P2", "P1"]
    root = [a for _, a in w.actions if ":e" in a.delivery_id][-1]
    lines = [render.plain(line) for line in root.message.lines]
    assert lines[1] == "1 job on 1 pull request failed this way and stayed failed."
    assert sum(first.label in line for line in lines) == 1


def test_the_gate_403_line_is_p1_at_once_because_exit_1_has_no_automatic_retry() -> None:
    from alerting.rocm.model import RetryRule

    rules = (RetryRule("75", None, 2), RetryRule("-1", None, 2), RetryRule("-10", None, 2))
    w = World(at("2026-12-08T21:27:00"))
    w.add(gate(at("2026-12-08T21:29:23"), branch=pr_branch(1), pr=1, rules=rules), log=["~~~ Running commands", PERMISSION, END.format(1)])
    w.run(at("2026-12-08T21:33:00"))
    assert w.slack() == [
        ("12-08 21:31", "post", "pipeline/credentials", "", "P1",
         "look at the pipeline: the agent token lacks the permission write_build_metadata (cluster or queue token settings)"),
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
    """The line links the newest builds once each, with how many of their
    jobs lost an agent. Written at 17:09 with one retry still to run, it is
    rewritten in place when that retry passes."""
    w = World(T)
    for i, (unit, build) in enumerate(((0, 530000), (1, 530001), (0, 530002), (1, 530003), (1, 530003))):
        first = lost(T + m(3 + i), unit, group=f":amd: (MI355) G{i}", retried=True, retry_type="automatic",
                     node=f"node-{i}", build=build, job_uuid=uid(i))
        w.add(first)
        w.passes.append(passed(first, T + m(5 + i), retry_of=True))
    w.run(T + m(8))
    assert w.day_lines()[-1].endswith(" · 4 recovered by retry, 1 waiting for a retry")
    w.run(T + m(20))
    assert w.slack() == []
    assert [line for line in w.day_mrkdwn() if " *Agents* " in line] == [
        f"17:09 *Agents* · MI355 · 5 jobs lost their agent (exit -1) in 30 min on 4 builds · <{BK}/530003#{uid(4)}|build"
        f" 530003> (<{GH}/1|PR #1>, 2 jobs), <{BK}/530002#{uid(2)}|build 530002> (<{GH}/0|PR #0>),"
        f" <{BK}/530001#{uid(1)}|build 530001> (<{GH}/1|PR #1>) and 1 earlier build · nodes: node-0, node-1, node-2"
        " and 2 more · 5 recovered by retry"
    ]


def test_an_agents_line_counts_jobs_whose_retry_never_ran() -> None:
    """2026-10-07, MI300: builds canceled before the automatic retries of
    their lost-agent jobs started. Those jobs are settled without a retry,
    and the line says so instead of leaving them out of its outcome."""
    w = World(T, followups=True)
    for i in range(5):
        first = lost(T + m(3 + i), i % 2, group=f":amd: (MI355) G{i}", retried=True, retry_type="automatic",
                     node=f"node-{i}", build=560000 + i % 2, job_uuid=uid(60 + i))
        w.add(first)
        if i < 3:
            w.passes.append(passed(first, T + m(10 + i), retry_of=True))
    w.builds_done[560000] = T + m(9)
    w.builds_done[560001] = T + m(9)
    w.run(T + m(40))
    agents = [line for line in w.day_lines() if " Agents · " in line]
    assert len(agents) == 1 and agents[0].endswith(" · 3 recovered by retry, 2 never retried")


def test_a_node_line_needs_3_jobs_from_2_sources_in_24_hours() -> None:
    w = World(T)
    for i in range(3):
        first = lost(T + m(3 + 60 * i), i % 2, retried=True, retry_type="automatic", node="node-77", build=540000 + i,
                     job_uuid=uid(10 + i))
        w.add(first)
        w.passes.append(passed(first, T + m(10 + 60 * i), retry_of=True))
    w.run(T + m(140))
    assert w.day_mrkdwn() == [
        "19:05 *Node* · node-77 · MI355 · 3 lost agents, GPU faults or runner stops in 24 h from 2 pull-request authors"
        f" · <{BK}/540002#{uid(12)}|build 540002> (<{GH}/0|PR #0>), <{BK}/540001#{uid(11)}|build 540001>"
        f" (<{GH}/1|PR #1>), <{BK}/540000#{uid(10)}|build 540000> (<{GH}/0|PR #0>) · exit -1 ×3"
    ]


def test_gpu_faults_from_3_sources_on_a_pool_are_a_gpu_line() -> None:
    w = World(T)
    for i in range(3):
        w.add(job(T + m(3 + 20 * i), queue="amd_mi300_1", branch=pr_branch(i), pr=61000 + i, exit_status=134,
                  node=f"n{i}", build=550000 + i, job_uuid=uid(20 + i), group=f":amd: (MI300) G{i}"))
    w.run(T + m(50))
    assert w.day_mrkdwn() == [
        f"17:45 *GPU* · MI300 · GPU-fault exits in 3 h from 3 pull-request authors: exit 134 ×3 · <{BK}/550002#{uid(22)}|build"
        f" 550002> (<{GH}/61002|PR #61002>), <{BK}/550001#{uid(21)}|build 550001> (<{GH}/61001|PR #61001>),"
        f" <{BK}/550000#{uid(20)}|build 550000> (<{GH}/61000|PR #61000>) · nodes: n0, n1, n2"
    ]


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
        "Pods · 3 jobs: :amd: (MI355 DPX) G0, :amd: (MI355 DPX) G1, :amd: (MI355 DPX) G2 · MI355 DPX · main build 555"
        " · never started: exit -1, STACK_ERROR after 1 min · recovered by retry at 10:08 UTC"
    ]
    day_edits = [a for _, a in w.actions if ":day:" in a.delivery_id and ":e" in a.delivery_id]
    assert "recovered by retry at 10:08 UTC" in render.plain(day_edits[-1].message.lines[-1])


def test_the_pods_line_links_the_job_says_what_its_events_showed_and_links_the_passing_retry() -> None:
    """Main build 113163 (2026-12-25): a DPX job's pod could not pull its
    image; its automatic retry passed at 19:28."""
    w = World(at("2026-12-25T19:01:00"))
    first = job(at("2026-12-25T19:14:03"), queue=DPX, build=113163, seconds=None, exit_status=-1, signal="STACK_ERROR",
                retried=True, retry_type="automatic", job_uuid=uid(30), runnable=at("2026-12-25T19:12:55"),
                group=":amd: (MI355 DPX) Language Models (Extended Generation) Shard 2/3")
    w.add(first)
    w.events[first.job_uuid] = (
        "K8s Job created successfully, waiting for Agent to start...",
        "The following containers could not be created or their images could not be pulled:\n| container-0 |",
    )
    w.passes.append(replace(passed(first, at("2026-12-25T19:28:16"), retry_of=True), job_uuid=uid(31)))
    w.run(at("2026-12-25T19:40:00"))
    assert w.slack() == []
    assert w.day_mrkdwn() == [
        "19:15 *Pods* · :amd: (MI355 DPX) Language Models (Extended Generation) Shard 2/3 · MI355 DPX"
        f" · <{BK}/113163#{uid(30)}|main build 113163> · never started: exit -1, STACK_ERROR after 1 min · pods cannot pull"
        " their images (registry, pull limits, or the job-token secret): `The following containers could not be"
        f" created or their images could not be pulled:` · recovered by <{BK}/113163#{uid(31)}|retry> at 19:28 UTC"
    ]


def test_the_pods_line_links_the_retry_of_a_job_whose_containers_never_connected() -> None:
    """Build 93135 (2026-10-06): the job started, but its containers never
    connected; its automatic retry passed at 17:49."""
    w = World(at("2026-10-06T17:01:00"))
    first = job(at("2026-10-06T17:33:00"), build=93135, branch=pr_branch(60207), pr=60207, seconds=720,
                exit_status=-1, signal="PROCESS_RUN_ERROR", retried=True, retry_type="automatic", job_uuid=uid(40),
                group=":amd: (MI300) PyTorch Compilation")
    w.add(first)
    w.passes.append(replace(passed(first, at("2026-10-06T17:49:00"), retry_of=True), job_uuid=uid(41)))
    w.run(at("2026-10-06T18:00:00"))
    assert w.slack() == []
    [line] = w.day_mrkdwn()
    assert line.endswith(
        " · the job's containers never connected (image pull)"
        f" · recovered by <{BK}/93135#{uid(41)}|retry> at 17:49 UTC"
    )


def test_a_pods_thread_on_unlisted_queues_names_each_queue() -> None:
    w = World(T)
    for i, queue in enumerate(("amd_gfx1201", "amd_gfx1151")):
        w.add(job(T + m(3 + i), queue=queue, branch=pr_branch(i + 1), pr=i + 1, seconds=None, exit_status=-1,
                  signal="STACK_ERROR", group=f":amd: (gfx) G{i}"))
    w.run(T + m(10))
    [title] = {
        a.message.title for _, a in w.actions if a.delivery_id.endswith(":root") and ":day:" not in a.delivery_id
    }
    assert title.startswith("look at the pool's Kubernetes nodes or the image: amd_gfx1201 and amd_gfx1151, ")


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


# ---------------------------------------------------------------------------
# Perf-eval pools
# ---------------------------------------------------------------------------


def _perf_attempt(finished, label: str, build: int = 911, **kw):  # type: ignore[no-untyped-def]
    return job(finished, group=label, queue="mi355_perf_eval", build=build, seconds=900, exit_status=-1,
               signal="PROCESS_RUN_ERROR", node=None, pipeline="perf-eval", **kw)


def test_perf_eval_pods_that_never_connect_are_a_day_line_then_p1_and_never_counted() -> None:
    """The 2026-12-12 shape (perf-eval build 911): the ROCm release image
    could not be pulled, so every attempt timed out waiting 15 minutes for
    its containers and was retried. A day line at once, P1 when a job stays
    failed after its retries, never a page, and nothing for ci's counts."""
    w = World(at("2026-12-12T06:09:00"))
    start = w.now
    for label in (":amd: kimi_k3-mi355x", ":amd: glm_5_2-mi355x"):
        w.add(_perf_attempt(start + m(15), label, retried=True, retry_type="automatic"))
        w.add(_perf_attempt(start + m(31), label, retried=True, retry_type="automatic"))
        w.add(_perf_attempt(start + m(47), label))
    w.run(start + m(20))
    assert w.slack() == []
    assert w.day_mrkdwn() == [
        "06:25 *Pods* · 2 jobs: :amd: kimi_k3-mi355x, :amd: glm_5_2-mi355x · MI355 perf-eval"
        f" · <https://buildkite.com/vllm/perf-eval/builds/911#{w.attempts[0].job_uuid}|perf-eval build 911>"
        " · exit -1, PROCESS_RUN_ERROR after 15 min · the job's containers never connected (image pull)"
        " · waiting for its automatic retry"
    ]
    w.run(start + m(60))
    assert [s[:5] for s in w.slack()] == [("12-12 06:57", "post", "pool:MI355-PERF/pods", "", "P1")]
    root = next(a for _, a in w.actions if a.delivery_id.endswith(":root") and ":day:" not in a.delivery_id)
    assert [render.plain(line) for line in root.message.lines[:3]] == [
        "perf-eval build 911 · :amd: kimi_k3-mi355x · MI355 perf-eval · exit -1, PROCESS_RUN_ERROR after 15 min"
        " · from the job's fields: the job's containers never connected (image pull)",
        "2 jobs on 1 perf-eval build failed this way: 2 stayed failed.",
        "A perf-eval problem stops at P1: no merge waits on perf-eval.",
    ]
    assert w.day_lines()[0].endswith(" · the job's containers never connected (image pull) · stayed failed: now a P1 thread")
    assert w.pages() == [] and w.state.group_results == ()


def test_a_perf_eval_pool_failing_the_same_way_the_next_night_reopens_its_thread() -> None:
    """2026-12-12 to 12-17: the release image could not be pulled, so each
    nightly build failed the same way. The next night reopens the first
    night's thread (sent to the channel) instead of starting another, and
    so does a manual retry that evening; a new root only after 48 hours."""
    nights = [
        (at("2026-12-12T06:09:00"), 911),
        (at("2026-12-13T06:09:00"), 923),
        (at("2026-12-15T06:09:00"), 933),
        (at("2026-12-18T06:09:00"), 970),
    ]
    w = World(nights[0][0])
    for start, build in nights:
        for label in (":amd: kimi_k3-mi355x", ":amd: glm_5_2-mi355x"):
            w.add(_perf_attempt(start + m(15), label, build=build, retried=True, retry_type="automatic"))
            w.add(_perf_attempt(start + m(31), label, build=build, retried=True, retry_type="automatic"))
            w.add(_perf_attempt(start + m(47), label, build=build))
    w.add(_perf_attempt(at("2026-12-13T20:11:00"), ":amd: kimi_k3-mi355x", build=923))
    w.run(at("2026-12-18T08:00:00"))
    title = "look at the pool's Kubernetes nodes or the image: MI355 perf-eval, the job's containers never connected (image pull)"
    # 12-15 comes 28 hours after the thread resolved (12-14 02:41), 12-18
    # more than 48 hours after (12-15 13:27).
    assert [(s[0], s[1], s[3], s[4], s[5]) for s in w.slack() if s[4] is not None] == [
        ("12-12 06:57", "post", "", "P1", title),
        ("12-13 06:57", "reply", "B", "P1", f"reopened: {title}"),
        ("12-13 20:11", "reply", "B", "P1", f"reopened: {title}"),
        ("12-15 06:57", "reply", "B", "P1", f"reopened: {title}"),
        ("12-18 06:57", "post", "", "P1", title),
    ]


def test_pods_threads_of_two_perf_eval_pools_and_a_ci_pool_each_name_their_pool() -> None:
    """2026-12-15: MI300 perf-eval's and MI355 perf-eval's pods threads read
    the same, and like a ci pool's. A pods or hardware title names its pool
    first, as A, S, U and N do, so a cut header or a notification shows it."""
    w = World(at("2026-12-15T06:09:00"))
    start = w.now
    w.add(_perf_attempt(start + m(15), ":amd: kimi_k3-mi355x", build=933))
    w.add(replace(_perf_attempt(start + m(15), ":amd: kimi_k2_5-mi300x", build=933), queue="mi300_perf_eval"))
    w.add(job(start + m(15), group=":amd: (MI355) LoRA", queue="amd_mi355_1", seconds=None, exit_status=-1, signal="STACK_ERROR"))
    w.run(start + m(30))
    look = "look at the pool's Kubernetes nodes or the image: "
    assert sorted((s[2], s[5]) for s in w.slack() if s[1] == "post") == [
        ("pool:MI300-PERF/pods", look + "MI300 perf-eval, the job's containers never connected (image pull)"),
        ("pool:MI355-PERF/pods", look + "MI355 perf-eval, the job's containers never connected (image pull)"),
        ("pool:MI355/pods", look + "MI355, the job's pod never started"),
    ]


def test_perf_eval_jobs_that_fail_their_runs_never_count_for_ci_rules() -> None:
    """The 2026-12-02 shape: one perf-eval workload fails on five main
    builds in a row (Hugging Face cache over its disk quota). It is no ROCm
    test group: no count, no red-on-main, no line."""
    w = World(at("2026-12-02T06:01:00"))
    start = w.now
    for i in range(5):
        w.add(job(start + m(10 + 60 * i), group=":amd: kimi_k3-mi355x", queue="mi355_perf_eval", build=861 + i,
                  seconds=60, pipeline="perf-eval"))
    w.run(start + m(400))
    assert w.slack() == [] and w.day_lines() == []
    assert w.state.group_results == ()
    assert {r.pool for r in w.state.attempts} == {"MI355-PERF"}
