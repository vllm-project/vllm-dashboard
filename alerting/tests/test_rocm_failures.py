"""Rules K, F, R and W through the real engine, at and around each threshold
(docs/rocm-rules.md)."""

from __future__ import annotations

from datetime import datetime, timedelta

from alerting.rocm.simulator import World, at, gate, job, passed, pr_branch, scan_job

from alerting.rocm.model import RetryRule

T = at("2026-11-02T00:01:00")
GROUP = ":amd: (MI300) LoRA"


def h(n: float) -> timedelta:
    return timedelta(hours=n)


def m(n: float) -> timedelta:
    return timedelta(minutes=n)


def fail(when, unit: int | None = None, **kw):  # type: ignore[no-untyped-def]
    """A failure on main (unit None) or on pull request `unit`."""
    if unit is None:
        return job(when, group=kw.pop("group", GROUP), **kw)
    return job(when, group=kw.pop("group", GROUP), branch=pr_branch(unit), pr=90000 + unit, **kw)


def run(world: World, hours: float = 8) -> World:
    world.run(T + h(hours))
    return world


# ---------------------------------------------------------------------------
# K
# ---------------------------------------------------------------------------


def test_a_pull_request_failing_its_own_tests_on_many_rebuilds_never_alerts() -> None:
    w = World(T)
    for i in range(12):
        w.add(fail(T + m(20 * i + 10), unit=1))
    run(w)
    assert w.slack() == [] and w.day_lines() == []


def test_k_gives_a_p2_line_at_3_a_p1_thread_at_5_and_a_plain_count_reply_at_10() -> None:
    w = World(T)
    w.add(fail(T + m(10)), fail(T + m(20), unit=7))
    run(w, 1)
    assert w.day_lines() == []
    w.add(fail(T + h(1) + m(10), unit=8))
    run(w, 2)
    assert [line.split(" ", 1)[1] for line in w.day_lines()] == [
        f"count: {GROUP} failed on 3 pull requests or main builds since its last pass"
    ]
    assert w.slack() == []
    w.add(fail(T + h(2) + m(10), unit=1), fail(T + h(2) + m(30), unit=2))
    run(w, 3)
    assert w.slack() == [
        ("11-02 02:31", "post", "tests", "", "P1", f"look at {GROUP}: failed its tests on 5 pull requests or main builds"),
    ]
    for i in range(5):
        w.add(fail(T + h(3) + m(10 * i + 5), unit=10 + i))
    run(w, 5)
    assert w.slack()[1:] == [("11-02 03:47", "reply", "tests", "", "P1", f"{GROUP}: count 10")]
    assert w.pages() == []


def test_k_counts_four_units_as_no_p1() -> None:
    w = World(T)
    w.add(fail(T + m(10)), fail(T + m(20)), fail(T + m(30), unit=1), fail(T + m(40), unit=2))
    run(w, 2)
    assert w.slack() == [] and len(w.day_lines()) == 1


def test_an_amd_cpu_group_pages_at_10() -> None:
    w = World(T)
    for i in range(10):
        w.add(gate(T + m(10 + 6 * i), unit=None) if False else gate(T + m(10 + 6 * i), branch=pr_branch(i), pr=90000 + i))
    run(w, 2)
    s = w.slack()
    assert s[0][1:5] == ("post", "pipeline", "", "P1")
    assert s[1][1:5] == ("reply", "pipeline", "B@", "P0")
    assert s[1][0] == "11-02 01:05"
    assert w.pages() == [("11-02 01:05", "pipeline")]


def test_a_pass_on_any_branch_resets_the_count() -> None:
    w = World(T)
    first = fail(T + m(10))
    w.add(first, fail(T + m(20), unit=1))
    w.passes.append(passed(first, T + m(25), build=555, branch=pr_branch(9)))
    w.add(fail(T + m(30), unit=2), fail(T + m(40), unit=3))
    run(w, 2)
    assert w.day_lines() == []


def test_a_failed_build_counts_for_96_hours() -> None:
    w = World(T)
    w.add(fail(T + m(10)), fail(T + m(20)))
    w.add(fail(T + h(96) + m(15)))
    run(w, 97)
    assert w.day_lines() == []
    w2 = World(T)
    w2.add(fail(T + m(10)), fail(T + m(20)), fail(T + h(95)))
    run(w2, 96)
    assert len(w2.day_lines()) == 1


def test_jobs_whose_tests_never_ran_do_not_count_for_a_gpu_group() -> None:
    w = World(T)
    w.add(
        fail(T + m(10), seconds=None, exit_status=-1, signal="STACK_ERROR"),
        fail(T + m(20), exit_status=-1),
        fail(T + m(30), exit_status=128),
    )
    dpx = fail(T + m(40), queue="amd_mi355_dpx", group=GROUP, seconds=20)
    w.add(dpx, log=["~~~ Running commands", "DPX GPU collision: /dev/dri/renderD128 (e2-a0) is already locked", "🚨 Error: The command exited with status 1"])
    run(w, 2)
    assert not any(line.split(" ", 2)[1] == "count:" for line in w.day_lines())


def test_never_started_gate_jobs_count_for_the_gate_step() -> None:
    w = World(T)
    for i in range(3):
        w.add(gate(T + m(10 + i), seconds=None, exit_status=-1, signal="STACK_ERROR", branch=pr_branch(i), pr=i))
    run(w, 1)
    # The pods incident of the gate queue holds these jobs, so the count
    # joins its thread as a plain reply instead of a day line.
    assert [s[1:5] for s in w.slack()] == [("post", "pipeline/pods", "", "P1"), ("reply", "pipeline/pods", "", "P2")]
    assert "failed on 3 pull requests or main builds" in w.slack()[1][5]


def test_a_runner_stop_without_a_known_line_counts_for_k() -> None:
    stop = ["~~~ Running commands", "$ python -c 'import vllm'", "ImportError: x", "🚨 Error: The command exited with status 1"]
    w = World(T)
    for i in range(3):
        w.add(fail(T + m(10 + 10 * i), seconds=30), log=stop)
    run(w, 1)
    assert any("count:" in line for line in w.day_lines())


def test_a_job_recovered_by_its_automatic_retry_is_not_a_failure() -> None:
    w = World(T)
    for i in range(3):
        first = fail(T + m(10 + 10 * i), retried=True, retry_type="automatic")
        w.add(first)
        w.passes.append(passed(first, T + m(15 + 10 * i), retry_of=True))
    run(w, 1)
    assert w.day_lines() == []


def test_a_failure_with_a_pending_automatic_retry_waits_for_it() -> None:
    rule = (RetryRule("1", None, 2),)
    w = World(T)
    for i in range(3):
        w.add(fail(T + m(10 + i), rules=rule))
    w.run(T + m(20))
    assert w.day_lines() == []
    w.run(T + m(30))
    assert len(w.day_lines()) == 1


def test_a_manual_retry_does_not_undo_a_job_that_stayed_failed() -> None:
    w = World(T)
    first = fail(T + m(10))
    w.add(first, fail(T + m(20)), fail(T + m(30)))
    w.add(fail(T + m(50), build=first.build_number, job_uuid=None))  # a manual retry that fails again
    run(w, 1)
    assert len(w.day_lines()) == 1


# ---------------------------------------------------------------------------
# F
# ---------------------------------------------------------------------------


def _f_world(units: int, mains: int, *, passes_between: bool = True) -> World:
    w = World(T)
    when = T + m(10)
    for i in range(mains):
        f = fail(when)
        w.add(f)
        if passes_between:
            w.passes.append(passed(f, when + m(5), build=f.build_number + 1000))
        when += h(2)
    for i in range(units - mains):
        f = fail(when, unit=i)
        w.add(f)
        if passes_between:
            w.passes.append(passed(f, when + m(5), build=f.build_number + 1000, branch="main"))
        when += h(2)
    run(w, 24)
    return w


def test_f_fires_at_5_units_with_2_main_builds_in_24_hours_even_with_passes_between() -> None:
    w = _f_world(5, 2)
    assert [s[1:5] for s in w.slack()] == [("post", "tests", "", "P1")]
    assert "failing often" in w.slack()[0][5]


def test_f_needs_5_units() -> None:
    assert _f_world(4, 2).slack() == []


def test_f_needs_2_main_builds() -> None:
    assert _f_world(5, 1).slack() == []


def test_f_does_not_count_main_builds_of_an_open_many_groups_thread() -> None:
    w = World(T)
    build = 200000
    groups = [f":amd: (MI300) G{i}" for i in range(10)]
    for i, g in enumerate(groups):
        w.add(job(T + m(10 + i), group=g, build=build))
    second = 200001
    for i, g in enumerate(groups):
        w.add(job(T + m(40 + i), group=g, build=second))
    for u in range(3):
        f = job(T + h(1) + m(10 * u), group=groups[0], branch=pr_branch(u), pr=u)
        w.add(f)
    w.passes += [passed(job(T, group=groups[0]), T + m(30), build=300000, branch=pr_branch(7))]
    run(w, 4)
    assert not any("failing often" in s[5] for s in w.slack())


# ---------------------------------------------------------------------------
# R
# ---------------------------------------------------------------------------


def test_r_fires_at_3_main_failures_in_a_row_even_with_pull_request_passes_between() -> None:
    w = World(T)
    for i in range(3):
        f = fail(T + h(12 * i) + m(10))
        w.add(f)
        w.passes.append(passed(f, T + h(12 * i) + m(30), build=f.build_number + 5000, branch=pr_branch(i)))
    run(w, 30)
    assert [s[1:5] for s in w.slack()] == [("post", "tests", "", "P1")]
    assert "red on main (3 main builds in a row)" in w.slack()[0][5]


def test_r_resets_at_a_main_pass() -> None:
    w = World(T)
    f1, f2 = fail(T + m(10)), fail(T + h(12))
    w.add(f1, f2)
    w.passes.append(passed(f2, T + h(13), build=f2.build_number + 1))
    w.add(fail(T + h(24)))
    run(w, 30)
    assert w.slack() == []


def test_r_skips_a_main_build_that_failed_only_for_infrastructure() -> None:
    w = World(T)
    w.add(fail(T + m(10)), fail(T + h(10), exit_status=-1), fail(T + h(12)), fail(T + h(24)))
    run(w, 30)
    assert [s[5] for s in w.slack()] == [f"look at {GROUP}: red on main (3 main builds in a row)"]


# ---------------------------------------------------------------------------
# W
# ---------------------------------------------------------------------------


def _wide(w: World, build: int, n: int, start) -> None:  # type: ignore[no-untyped-def]
    for i in range(n):
        w.add(job(start + m(i), group=f":amd: (MI355) G{i}", queue="amd_mi355_1", build=build))


def test_w_pages_at_10_groups_on_one_main_build() -> None:
    w = World(T)
    _wide(w, 400000, 10, T + m(10))
    run(w, 1)
    assert w.slack()[0][1:5] == ("post", "tests", "@", "P0")
    assert w.slack()[0][0] == "11-02 00:21"


def test_w_does_not_count_groups_whose_jobs_never_started_or_lost_their_agent() -> None:
    """W counts only jobs whose tests may have run: 10 groups on one main
    build that each lost their agent on a different node are no page."""
    w = World(T)
    for i in range(10):
        w.add(job(T + m(10 + i), group=f":amd: (MI355) G{i}", queue="amd_mi355_1", build=400000, exit_status=-1, node=f"node-{i:02d}"))
    for i in range(10):
        w.add(job(T + m(10 + i), group=f":amd: (MI355) H{i}", queue="amd_mi355_1", build=400001, exit_status=-1, seconds=None))
    run(w, 1)
    assert w.pages() == [] and not any("broken at once" in s[5] for s in w.slack())


def test_w_does_not_fire_at_9_groups() -> None:
    w = World(T)
    _wide(w, 400000, 9, T + m(10))
    run(w, 1)
    assert not any(s[4] == "P0" for s in w.slack())


def test_a_later_main_build_with_10_groups_is_a_reply_also_sent_without_a_second_page() -> None:
    w = World(T)
    _wide(w, 400000, 10, T + m(10))
    _wide(w, 400001, 10, T + h(2))
    run(w, 3)
    p0 = [s for s in w.slack() if s[4] == "P0"]
    assert [s[1:4] for s in p0] == [("post", "tests", "@"), ("reply", "tests", "B")]


def test_a_streak_does_not_restart_when_its_pass_leaves_the_look_back() -> None:
    w = World(T)
    first = fail(T + m(5))
    w.passes.append(passed(first, T + m(10), build=777, branch=pr_branch(30)))
    for i in range(5):
        w.add(fail(T + m(20 + 10 * i), unit=40 + i))
    for d in range(1, 5):
        for i in range(3):
            w.add(fail(T + h(24 * d) + m(10 * i), unit=100 * d + i))
    run(w, 4 * 24 + 2)
    posts = [s for s in w.slack() if s[1] == "post"]
    assert len(posts) == 1
    assert sum(1 for line in w.day_lines() if "count:" in line) == 1


def test_an_open_f_episode_is_not_ended_by_a_many_groups_thread_on_its_main_build() -> None:
    w = World(T)
    when = T + m(10)
    for i in range(3):
        w.add(fail(when + h(i), unit=i))
    w.add(fail(when + h(3)))
    build = 410000
    w.add(fail(when + h(4), build=build))
    run(w, 5)
    assert [s[5] for s in w.slack() if "failing often" in s[5]]
    _wide(w, build, 10, T + h(5) + m(10))
    w.add(fail(T + h(6), unit=9))
    run(w, 7)
    assert sum(1 for s in w.slack() if "failing often" in s[5]) == 1


def test_shards_count_as_one_group_also_before_a_size_tag() -> None:
    from alerting.rocm.config import group_of

    a = group_of(label=":amd: (MI355) MoRIIO WRITE P/D E2E Shard 1 (mi355_2)", queue="amd_mi355_2", step_key=None)
    b = group_of(label=":amd: (MI355) MoRIIO WRITE P/D E2E Shard 2 (mi355_2)", queue="amd_mi355_2", step_key=None)
    assert a == b == ":amd: (MI355) MoRIIO WRITE P/D E2E (mi355_2)"
    assert group_of(label=":amd: (MI355 DPX) Sharded RDT", queue="amd_mi355_dpx", step_key=None) == ":amd: (MI355 DPX) Sharded RDT"


def test_a_group_failing_on_the_build_after_the_many_groups_post_is_on_its_list() -> None:
    w = World(T)
    build = 420000
    _wide(w, build, 10, T + m(10))
    late = ":amd: (MI355) Late"
    w.add(job(T + m(40), group=late, queue="amd_mi355_1", build=build))
    w.add(job(T + h(1), group=late, queue="amd_mi355_1"), job(T + h(2), group=late, queue="amd_mi355_1"))
    run(w, 3)
    red = [s for s in w.slack() if "red on main" in s[5]]
    assert [s[1:4] for s in red] == [("reply", "tests", "")]


def test_a_many_groups_alert_fires_once_per_main_build() -> None:
    w = World(T)
    build = 430000
    _wide(w, build, 10, T + m(10))
    first = job(T + m(10), group=":amd: (MI355) G0", queue="amd_mi355_1")
    w.passes.append(passed(first, T + h(1), build=430001))
    w.add(job(T + h(2), group=":amd: (MI355) G0", queue="amd_mi355_1"))
    run(w, 4)
    assert sum(1 for s in w.slack() if "broken at once" in s[5]) == 1


def test_a_group_failing_on_the_build_after_the_many_groups_alert_ended_is_still_listed() -> None:
    w = World(T)
    build = 440000
    _wide(w, build, 10, T + m(10))
    for i in range(10):
        f = job(T + m(10 + i), group=f":amd: (MI355) G{i}", queue="amd_mi355_1")
        w.passes.append(passed(f, T + m(30), build=440001))
    late = ":amd: (MI355) Late"
    w.add(job(T + m(50), group=late, queue="amd_mi355_1", build=build))
    # The many-groups alert ended at 00:31; its thread stays open until 01:01.
    w.add(job(T + m(54), group=late, queue="amd_mi355_1"), job(T + m(58), group=late, queue="amd_mi355_1"))
    run(w, 3)
    red = [s for s in w.slack() if "red on main" in s[5]]
    assert [s[1:4] for s in red] == [("reply", "tests", "")]


def test_a_many_groups_alert_does_not_fire_again_days_later() -> None:
    """Its episode ends at the main pass; a day later the ended episode is no
    longer loaded, and the build must still not fire again."""
    w = World(T)
    _wide(w, 450000, 10, T + m(10))
    for i in range(10):
        w.passes.append(passed(job(T, group=f":amd: (MI355) G{i}", queue="amd_mi355_1"), T + m(40), build=450001))
    run(w, 60)
    assert sum(1 for s in w.slack() if "broken at once" in s[5]) == 1


# ---------------------------------------------------------------------------
# Passes (docs/rocm-rules.md: every job of the group finished, by its latest
# attempt)
# ---------------------------------------------------------------------------

SHARD = ":amd: (MI300) LoRA Shard {}/2"


def test_a_pass_check_counts_a_job_by_its_latest_attempt() -> None:
    """A main build whose job failed and passed on a retry passes the group,
    so two later main failures are no red on main and no count."""
    w = World(T, followups=True)
    first = fail(T + m(10), retried=True, retry_type="manual")
    w.add(first)
    w.passes.append(passed(first, T + m(40), retry_of=True))
    w.add(fail(T + h(3)), fail(T + h(6)))
    run(w, 7)
    assert w.slack() == [] and w.day_lines() == []


def _sharded_main_build(w: World, build: int, start, *, second_first: bool = False) -> None:  # type: ignore[no-untyped-def]
    one = job(start + m(10), group=SHARD.format(1), build=build, step_key="lora-1")
    two = job(start + m(5 if second_first else 25), group=SHARD.format(2), build=build, step_key="lora-2", seconds=1500)
    w.passes.append(passed(one, start + m(10)))
    w.add(two)


def test_a_passed_shard_without_a_check_is_no_pass_of_its_group() -> None:
    w = World(T)
    for i in range(3):
        _sharded_main_build(w, 400000 + i, T + h(3 * i))
    run(w, 9)
    red = [s for s in w.slack() if "red on main" in s[5]]
    assert [s[:5] for s in red] == [("11-02 06:27", "post", "tests", "", "P1")]


def test_a_pass_check_with_a_shard_running_or_failed_is_no_pass_of_its_group() -> None:
    w = World(T, followups=True)
    _sharded_main_build(w, 400000, T)  # shard 2 still running at the pass
    _sharded_main_build(w, 400001, T + h(3), second_first=True)  # shard 2 already failed
    _sharded_main_build(w, 400002, T + h(6))
    run(w, 9)
    assert any("red on main" in s[5] for s in w.slack())


def test_a_pass_check_where_every_shard_passed_resets_red_on_main() -> None:
    w = World(T, followups=True)
    w.add(job(T + m(10), group=SHARD.format(2), build=400000, step_key="lora-2"))
    for k in (1, 2):
        shard = job(T + h(3), group=SHARD.format(k), build=400001, step_key=f"lora-{k}")
        w.passes.append(passed(shard, T + h(3) + m(k)))
    w.add(job(T + h(6), group=SHARD.format(2), build=400002, step_key="lora-2"))
    w.add(job(T + h(9), group=SHARD.format(2), build=400003, step_key="lora-2"))
    run(w, 10)
    assert not any("red on main" in s[5] for s in w.slack())


def test_a_ledger_pass_seen_on_a_bad_evaluation_is_not_stored() -> None:
    w = World(T)
    f = fail(T + m(10))
    w.add(f)
    w.run(T + m(20))
    w.passes.append(passed(f, T + m(22), build=f.build_number + 1))
    w.bad = True
    w.run(T + m(24))
    assert not [g for g in w.state.group_results if g.result == "passed"]
    w.bad = False
    w.passes.append(passed(f, T + m(26), build=f.build_number + 2))
    w.run(T + m(28))
    assert [g.build_number for g in w.state.group_results if g.result == "passed"] == [f.build_number + 2]


def _red_on_main_with_a_sharded_main_pass(w: World, noise: int) -> None:
    """Main fails shard 1 on two builds, passes both shards on a third,
    and fails again on a fourth. `noise` other sharded groups with a
    failure each pass on pull request builds in the same minute."""
    for build in (400000, 400001):
        w.add(job(T + h(build - 399999), group=SHARD.format(1), build=build, step_key="lora"))
    for i in range(noise):
        other = ":amd: (MI300) Other{} Shard 1/2".format(i)
        w.add(job(T + m(5), group=other, branch=pr_branch(i), pr=97000 + i, build=410000 + i, step_key=f"o{i}"))
        mine = job(T + h(4), group=other, branch=pr_branch(i), pr=98000 + i, build=420000 + i, step_key=f"o{i}")
        w.passes.append(passed(mine, T + h(4) - m(0.1)))
    for k in (1, 2):
        shard = job(T + h(4), group=SHARD.format(k), build=400002, step_key="lora")
        w.passes.append(passed(shard, T + h(4) - m(0.5)))
    w.add(job(T + h(6), group=SHARD.format(1), build=400003, step_key="lora"))


def test_a_sharded_main_pass_is_checked_when_more_builds_pass_than_one_evaluation_checks() -> None:
    w = World(T, followups=True)
    _red_on_main_with_a_sharded_main_pass(w, 40)
    run(w, 8)
    assert not any("red on main" in s[5] for s in w.slack())
    assert not any("LoRA" in line for line in w.day_lines())


class _ChecksLost(World):
    """Pass checks that fail to load during `lost` (each later answered)."""

    lost: tuple[tuple[datetime, datetime], ...] = ()

    def _follow_up(self, state, obs):  # type: ignore[no-untyped-def]
        from dataclasses import replace

        obs = super()._follow_up(state, obs)
        if any(a <= obs.now < b for a, b in self.lost):
            return replace(obs, pass_checks=())
        return obs


def test_a_pass_check_not_read_is_asked_for_again_after_the_pass_left_the_reads() -> None:
    w = _ChecksLost(T, followups=True)
    w.lost = ((T + h(4) - m(2), T + h(4) + m(30)),)
    _red_on_main_with_a_sharded_main_pass(w, 0)
    run(w, 8)
    assert not any("red on main" in s[5] for s in w.slack())
    assert [g.build_number for g in w.state.group_results if g.result == "passed"] == [400002]


def _poisoned(failing: set[int]) -> World:
    """A sharded main pass on build 800002 whose pass check may always fail
    to load, then the gate step failing on 10 pull requests and a gate job
    waiting from 03:01."""
    w = World(T, followups=True, failing_checks=failing)
    dist = ":amd: (MI300) Distributed Shard {}/2"
    w.add(job(T + m(10), group=dist.format(1), build=800001, step_key="dist"))
    w.passes.append(passed(job(T + m(30), group=dist.format(1), build=800002, step_key="dist"), T + m(30)))
    for i in range(10):
        w.add(gate(T + h(1) + m(5 * i), branch=pr_branch(i + 1), pr=91000 + i, rules=()))
    w.wait(scan_job("amd-cpu", T + h(3), build=107942), T + h(12))
    return w


def test_a_pass_check_that_keeps_failing_stops_being_required_after_3_tries() -> None:
    """A check that never loads makes 3 evaluations not good, not every
    evaluation for 96 h: the gate count pages and Q fires on time."""
    w = _poisoned({800002})
    w.run(T + m(34))
    assert w.state.state.last_good_at == T + m(28)
    w.run(T + m(36))
    assert w.state.state.last_good_at == T + m(36)
    run(w, 6)
    reference = run(_poisoned(set()), 6)
    assert w.slack() == reference.slack()
    assert w.pages() == [("11-02 01:47", "pipeline")]
    assert [s[:5] for s in w.slack() if "gate queue" in s[5]] == [
        ("11-02 04:03", "reply", "pipeline", "", "P1"),
        ("11-02 05:03", "reply", "pipeline", "B", "P0"),
    ]
    assert not any("monitor" in s[2] for s in w.slack())


def test_a_pass_check_that_keeps_failing_is_named_in_the_group_ledger() -> None:
    w = World(T, followups=True, failing_checks={400001})
    w.add(job(T + m(10), group=SHARD.format(1), build=400000, step_key="lora"))
    for k in (1, 2):
        w.passes.append(passed(job(T + h(1), group=SHARD.format(k), build=400001, step_key="lora"), T + h(1) + m(k)))
    w.add(job(T + h(2), group=SHARD.format(1), build=400002, step_key="lora"))
    w.add(job(T + h(3), group=SHARD.format(1), build=400003, step_key="lora"))
    run(w, 4)
    red = [a for _, a in w.actions if "red on main" in a.message.title]
    assert red and "Pass check of build 400001 failed to load" in str(red[0].message.lines)


def test_a_main_failure_after_mains_last_pass_asks_for_a_sharded_main_check() -> None:
    """Section 11 #3b: a pull request passed the group after main failed it,
    so only main's streak asks for the check of main's later pass."""
    w = World(T, followups=True)
    w.add(job(T + h(1), group=SHARD.format(1), build=400000, step_key="lora"))
    for build, branch, start in ((430000, pr_branch(1), T + h(2)), (400002, "main", T + h(3))):
        for k in (1, 2):
            shard = job(start, group=SHARD.format(k), branch=branch, build=build, step_key="lora")
            w.passes.append(passed(shard, start + m(k)))
    w.add(job(T + h(4), group=SHARD.format(1), build=400003, step_key="lora"))
    w.add(job(T + h(5), group=SHARD.format(1), build=400004, step_key="lora"))
    run(w, 8)
    assert not any("red on main" in s[5] for s in w.slack())
    assert (400002, True) in {(g.build_number, g.is_main) for g in w.state.group_results if g.result == "passed"}


def test_r_ends_when_its_last_main_failure_leaves_the_look_back() -> None:
    """Section 10: R ends after the look-back without a main failure; a
    6-hour look-back here, while the store still loads 96 hours."""
    from alerting.rocm.config import Params

    w = World(T, params=Params(look_back=h(6)))
    w.add(fail(T + h(1)), fail(T + h(2)), fail(T + h(3)))
    run(w, 10)
    tests = [s for s in w.slack() if s[2] == "tests"]
    assert tests[0][:5] == ("11-02 03:01", "post", "tests", "", "P1")
    assert tests[-1][:2] == ("11-02 09:33", "reply") and "96 h without a main failure" in tests[-1][5]


# ---------------------------------------------------------------------------
# P2 lines (docs/rocm-rules.md)
# ---------------------------------------------------------------------------


def _day(w: World, kind: str) -> list[str]:
    return [line.split(" ", 1)[1] for line in w.day_lines() if line.split(" ", 2)[1] == f"{kind}:"]


def test_the_flaky_line_needs_5_builds_recovered_by_retry_in_3_hours() -> None:
    for builds, lines in ((4, []), (5, [f"flaky: {GROUP} failed then passed on retry on 5 builds in 3 h"])):
        w = World(T)
        for i in range(builds):
            f = fail(T + m(10 + i), unit=i, retried=True, retry_type="automatic")
            w.add(f)
            w.passes.append(passed(f, T + m(30 + i), retry_of=True))
        run(w, 2)
        assert _day(w, "flaky") == lines


def test_the_gate_line_is_a_main_gate_failure_without_a_known_line() -> None:
    w = World(T)
    w.add(gate(T + m(5), build=650001, rules=()))
    w.add(gate(T + m(7), build=650002, rules=()), log=["~~~ Running commands", _PERMISSION, "exit 1"])
    run(w, 1)
    assert _day(w, "gate") == ["gate: refresh-rocm-base-amd ended failed on main build 650001, exit 1, no known line"]


_PERMISSION = (
    "buildkite-agent: fatal: failed to set meta-data: PUT https://agent.buildkite.com/v3/jobs/x/data/set:"
    " 403 Forbidden: missing required permissions write_build_metadata"
)


def test_the_new_line_names_an_exit_status_unseen_for_14_days_once_seeded() -> None:
    from alerting.rocm.model import EngineState, EpisodeRow

    seeded = {"since": (T - timedelta(days=15)).isoformat(), "seen": {"1|None": (T - h(1)).isoformat()}}
    w = World(T, state=EngineState(episodes=(EpisodeRow("T:track", "T", "track", "open", T, T, details={"new": seeded}),)))
    w.add(fail(T + m(10)), fail(T + m(20), exit_status=137, signal="OOM"))
    run(w, 1)
    assert _day(w, "new") == [f"new: exit 137, signal reason OOM on {GROUP}"]
