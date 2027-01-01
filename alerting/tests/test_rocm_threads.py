"""Threads, paging, lifecycle, the daily message and rule M through the real
engine (docs/rocm-rules.md, "What Slack shows")."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import timedelta

import pytest

from alerting.rocm.simulator import END, World, at, gate, job, passed, pr_branch, scan_job

from alerting.rocm import render
from alerting.rocm.config import Params
from alerting.rocm.model import Edit, JobStart, JobState, Mention, Post, Reply, Tier

T = at("2026-12-08T21:01:00")
PERMISSION = (
    "buildkite-agent: fatal: failed to set meta-data: PUT https://agent.buildkite.com/v3/jobs/x/data/set:"
    " 403 Forbidden: missing required permissions write_build_metadata"
)

# The monitor tests below use the 20 minutes they were written for; the
# default is 60 (test_rule_m_waits_60_minutes_by_default).
M20 = Params(monitor_after=timedelta(minutes=20))


def m(n: float) -> timedelta:
    return timedelta(minutes=n)


def h(n: float) -> timedelta:
    return timedelta(hours=n)


def test_two_threads_of_one_outage_page_on_their_own() -> None:
    """12-08: the gate step at 10 pages in `pipeline/credentials`, and rule S
    opens `pipeline` at P0 and pages there too (one page per thread)."""
    w = World(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T))
    for i in range(10):
        g = gate(T + m(5 + 7 * i), branch=pr_branch(i), pr=i)
        w.add(g, log=["~~~ Running commands", PERMISSION, END.format(1)])
        w.gate_jobs.append(g)
    w.run(T + m(140))
    # The last GPU start was 21:01, so nothing has started for 2 hours at 23:01.
    assert w.pages() == [("12-08 22:09", "pipeline/credentials"), ("12-08 23:01", "pipeline")]


def test_a_p0_in_a_thread_already_at_p0_is_also_sent_without_a_second_page() -> None:
    w = World(T)
    w.starts.append(JobStart("amd_mi300_1", "ci", T - m(10)))
    w.wait(scan_job("amd-cpu", T - m(130)), T + m(400))
    for i in range(3):
        w.gate_jobs.append(replace(gate(T + m(8 + i), branch=pr_branch(i), pr=1000 + i, build=1000 + i), created_at=T + m(3 + i), state=JobState.WAITING, finished_at=None, started_at=None))
    w.run(T + m(130))
    p0 = [s for s in w.slack() if s[4] == "P0"]
    assert [s[1:4] for s in p0] == [("post", "pipeline", "@"), ("reply", "pipeline", "B")]


def test_a_thread_that_resolves_and_reopens_at_p0_pages_again() -> None:
    w = World(T)
    w.wait(scan_job("amd-cpu", T - m(125)), T + m(10))
    w.wait(scan_job("amd-cpu", T + m(60)), T + m(300))
    w.run(T + m(190))
    s = w.slack()
    assert [x[0] for x in s if x[5].startswith("resolved:")] == []
    assert w.pages() == [("12-08 21:01", "pipeline"), ("12-09 00:03", "pipeline")]
    reopened = [x for x in s if x[5].startswith("reopened:")]
    assert reopened and reopened[0][3] == "B"
    assert len({a.delivery_id.rsplit(":", 1)[0] for _, a in w.actions if ":day:" not in a.delivery_id}) == 1


def test_a_reopen_at_p1_is_also_sent_to_the_channel() -> None:
    w = World(T)
    w.wait(scan_job("amd-cpu", T - m(65)), T + m(10))
    w.wait(scan_job("amd-cpu", T + m(60)), T + m(200))
    w.run(T + m(130))
    reopened = [x for x in w.slack() if x[5].startswith("reopened:")]
    assert [x[1:5] for x in reopened] == [("reply", "pipeline", "B", "P1")]


def test_a_thread_resolves_30_minutes_after_its_last_episode_ended() -> None:
    w = World(T)
    w.wait(scan_job("amd-cpu", T - m(65)), T + m(10))
    w.run(T + m(60))
    resolved = [x for x in w.slack(edits=True) if x[1] == "update" and x[5].startswith("resolved:")]
    # The job left the queue at 21:11; 30 quiet minutes later.
    assert resolved and resolved[0][0] == "12-08 21:41"


def test_the_daily_message_is_posted_at_00_05_and_edited_as_lines_arrive() -> None:
    w = World(at("2026-12-09T00:01:00"))
    w.run(at("2026-12-09T00:04:00"))
    assert w.slack(days=True) == []
    w.run(at("2026-12-09T00:06:00"))
    day = w.slack(days=True)
    assert [d[1] for d in day] == ["post"] and day[0][5] == "daily message 2026-12-09: 0 P2 lines"
    w.add(job(at("2026-12-09T00:10:00")), job(at("2026-12-09T00:11:00"), branch=pr_branch(1), pr=1), job(at("2026-12-09T00:12:00"), branch=pr_branch(2), pr=2))
    w.run(at("2026-12-09T00:14:00"))
    day = w.slack(days=True, edits=True)
    assert [d[1] for d in day] == ["post", "update"] and day[1][5] == "daily message 2026-12-09: 1 P2 line"
    post = [a for _, a in w.actions if isinstance(a, Post) and ":day:" in a.delivery_id][0]
    assert "Monitor ok." in str(post.message.lines[0])


def test_a_shadow_born_thread_gets_a_live_root_on_its_next_change() -> None:
    w = World(T, live=False)
    w.wait(scan_job("amd-cpu", T - m(65)), T + m(300))
    w.run(T + m(10))
    assert w.state.threads[0].root_mode == "shadow"
    w.live = True
    w.run(T + m(30))
    assert not any(":root1" in a.delivery_id for _, a in w.actions if ":day:" not in a.delivery_id)
    w.run(T + m(60))
    roots = [a.delivery_id.rsplit(":", 1)[1] for _, a in w.actions if isinstance(a, Post) and ":day:" not in a.delivery_id]
    assert roots == ["root", "root1"]
    reply = [a for _, a in w.actions if isinstance(a, Reply)][-1]
    assert reply.parent.endswith(":root1") and reply.message.mention is Mention.GROUP


def test_bootstrap_opens_no_thread_for_evidence_older_than_30_minutes() -> None:
    w = World(T)
    for i in range(6):
        w.attempts.append(job(T - m(200 - i), branch=pr_branch(i), pr=i))
    w._fed = T - timedelta(hours=96)
    w.run(T + m(10))
    assert w.slack() == []


def test_rule_m_posts_after_20_minutes_without_a_good_evaluation_and_mentions_the_owner_only() -> None:
    w = World(T, params=M20)
    w.run(T)
    w.bad = True
    w.run(T + m(18))
    assert w.slack() == []
    w.run(T + m(22))
    posts = [a for _, a in w.actions if isinstance(a, Post) and "monitor" in a.delivery_id]
    assert len(posts) == 1 and posts[0].message.mention is Mention.OWNER and posts[0].message.tier is Tier.P1
    payload = render.render(posts[0].message, owner="U0123ABC")
    assert payload["text"].startswith("<@U0123ABC> ROCM P1 · look at the ROCm alert worker")
    assert "<!subteam" not in payload["text"]
    w.bad = False
    w.run(T + m(26))
    assert [x[1] for x in w.slack(edits=True) if x[2].startswith("monitor")][-2:] == ["update", "reply"]


def test_the_first_line_names_the_tier_and_where_to_look() -> None:
    w = World(T)
    w.wait(scan_job("amd-cpu", T - m(125)), T + m(300))
    w.run(T + m(1))
    post = [a for _, a in w.actions if isinstance(a, Post) and ":day:" not in a.delivery_id][0]
    payload = render.render(post.message, group="S0ROCMCI")
    assert payload["text"].startswith("<!subteam^S0ROCMCI> ROCM P0 · look at the gate agents: ci jobs wait on the gate queue (amd-cpu)")
    assert "subteam" not in payload["blocks"][0]["text"]["text"]


def test_hostile_labels_and_log_lines_cannot_mention_or_link() -> None:
    w = World(T)
    hostile = "<!channel> <!subteam^S0EVIL> <@U999> <https://evil.example|click>"
    for i in range(5):
        w.add(job(T + m(3 + i), group=f":amd: (MI300) {hostile}", branch=pr_branch(i), pr=i), log=["~~~ Running commands", "--- Test log", f"FAILED tests/x.py::t - {hostile}", END.format(1)])
    w.run(T + m(12))
    texts = [render.render(a.message)["text"] for _, a in w.actions]
    assert texts and all("<!channel>" not in t and "<!subteam" not in t and "<@U999>" not in t and "<https://evil" not in t for t in texts)


def test_rule_m_posts_when_logs_waiting_to_be_read_fail_for_20_minutes() -> None:
    w = World(T, params=M20)
    stuck = job(T + m(3))
    w.add(stuck)
    w.unreadable.add(stuck.job_uuid)
    w.run(T + m(21))
    assert not any("monitor" in a.delivery_id for _, a in w.actions)
    w.run(T + m(25))
    posts = [a for _, a in w.actions if isinstance(a, Post) and "monitor" in a.delivery_id]
    assert len(posts) == 1 and "failed to load" in str(posts[0].message.lines)


class _ReReads(World):
    """Reads every pending log again on each evaluation, as the handler does,
    so a job whose reads keep failing stops waiting after 3 tries."""

    def _follow_up(self, state, obs):  # type: ignore[no-untyped-def]
        from alerting.rocm.model import LogRead, ReadStatus

        obs = super()._follow_up(state, obs)
        have = {read.job_uuid for read in obs.logs}
        again = tuple(
            LogRead(r.job_uuid, r.attempt.build_number, False, error="401")
            for r in state.attempts
            if r.read_status is ReadStatus.PENDING and r.job_uuid not in have
        )
        return replace(obs, logs=obs.logs + again)


def test_rule_m_posts_when_every_log_read_fails_also_with_failures_8_minutes_apart() -> None:
    """Between failures no log waits (each job stops after 3 tries), yet no
    read has succeeded for 20 minutes."""
    w = _ReReads(T, followups=True, params=M20)
    for i in range(8):
        stuck = job(T + m(3 + 8 * i), branch=pr_branch(i), pr=95000 + i)
        w.add(stuck)
        w.unreadable.add(stuck.job_uuid)
    w.run(T + m(21))
    assert not any("monitor" in a.delivery_id for _, a in w.actions)
    w.run(T + m(31))
    posts = [a for _, a in w.actions if isinstance(a, Post) and "monitor" in a.delivery_id]
    assert len(posts) == 1 and "log reads have failed since 12-08 21:05" in str(posts[0].message.lines)


def test_rule_m_ignores_one_failed_log_read_that_a_later_read_follows() -> None:
    w = _ReReads(T, followups=True, params=M20)
    stuck = job(T + m(3), branch=pr_branch(1), pr=95001)
    w.add(stuck)
    w.unreadable.add(stuck.job_uuid)
    w.add(job(T + m(30), branch=pr_branch(2), pr=95002))
    w.run(T + m(60))
    assert not any("monitor" in a.delivery_id for _, a in w.actions)


def test_rule_m_posts_when_job_event_reads_keep_failing() -> None:
    from alerting.rocm.model import SourceHealth

    class EventsDown(World):
        def _follow_up(self, state, obs):  # type: ignore[no-untyped-def]
            obs = super()._follow_up(state, obs)
            if (obs.now - T) % m(8) == timedelta(0):
                failed = SourceHealth("events", ok=False, required=False, error="HTTPError: 502")
                return replace(obs, health=(*obs.health, failed))
            return obs

    w = EventsDown(T, followups=True, params=M20)
    w.run(T + m(26))
    posts = [a for _, a in w.actions if isinstance(a, Post) and "monitor" in a.delivery_id]
    assert len(posts) == 1 and "job event reads have failed since 12-08 21:01" in str(posts[0].message.lines)


def _monitor(w: World) -> list[tuple[str, str, str | None]]:
    return [(when, kind, tier) for when, kind, key, _, tier, _ in w.slack(edits=True) if key == "monitor"]


def _unreadable_every_8_minutes(w: World, jobs: int) -> None:
    for i in range(jobs):
        stuck = job(T + m(3 + 8 * i), branch=pr_branch(i), pr=95000 + i)
        w.add(stuck)
        w.unreadable.add(stuck.job_uuid)


def test_rule_m_stays_quiet_after_a_short_burst_of_failed_log_reads() -> None:
    """Two jobs whose logs fail from 21:05 to 21:09, then nothing to read:
    the failures never span 20 minutes."""
    w = _ReReads(T, followups=True, params=M20)
    for i in range(2):
        stuck = job(T + m(3), branch=pr_branch(i), pr=95000 + i)
        w.add(stuck)
        w.unreadable.add(stuck.job_uuid)
    w.run(T + m(60))
    assert _monitor(w) == []


def test_rule_m_stays_quiet_after_a_short_burst_of_failed_job_event_reads() -> None:
    from alerting.rocm.model import SourceHealth

    class EventsBlip(World):
        def _follow_up(self, state, obs):  # type: ignore[no-untyped-def]
            obs = super()._follow_up(state, obs)
            if obs.now <= T + m(2):
                failed = SourceHealth("events", ok=False, required=False, error="HTTPError: 502")
                return replace(obs, health=(*obs.health, failed))
            return obs

    w = EventsBlip(T, followups=True, params=M20)
    w.run(T + m(60))
    assert _monitor(w) == []


def test_rule_m_counts_from_the_first_failed_log_read_after_a_successful_one() -> None:
    w = _ReReads(T, followups=True, params=M20)
    _unreadable_every_8_minutes(w, 6)
    w.add(job(T + m(12), branch=pr_branch(50), pr=95050))
    w.run(T + m(35))
    assert _monitor(w) == []
    w.run(T + m(37))
    posts = [a for _, a in w.actions if isinstance(a, Post) and "monitor" in a.delivery_id]
    assert len(posts) == 1 and "log reads have failed since 12-08 21:15" in str(posts[0].message.lines)


def test_rule_m_ends_20_minutes_after_failed_log_reads_stop() -> None:
    w = _ReReads(T, followups=True, params=M20)
    _unreadable_every_8_minutes(w, 4)
    w.run(T + m(60))
    assert _monitor(w) == [("12-08 21:25", "post", "P1"), ("12-08 21:53", "update", "P1"), ("12-08 21:53", "reply", None)]


# ---------------------------------------------------------------------------
# Where a tests finding posts (docs/rocm-rules.md)
# ---------------------------------------------------------------------------

LORA = ":amd: (MI300) LoRA"


def _k5(w: World, grp: str, start, base: int, *, queue: str = "amd_mi300_1", main_first: bool = False) -> None:  # type: ignore[no-untyped-def]
    """`grp` fails on 5 units 10 minutes apart: a K P1."""
    for i in range(5):
        if main_first and i == 0:
            w.add(job(start, group=grp, queue=queue, build=base))
        else:
            w.add(job(start + m(10 * i), group=grp, queue=queue, branch=pr_branch(base % 100 + i), pr=base + i, build=base + i))


def _tests(w: World) -> list[tuple[str, str, str, str | None]]:
    return [(when, kind, flags, tier) for when, kind, key, flags, tier, _ in w.slack() if key == "tests"]


def test_the_same_tests_on_other_hardware_join_the_thread_also_sent() -> None:
    w = World(T)
    _k5(w, LORA, T + m(5), 70000)
    _k5(w, ":amd: (MI355) LoRA", T + h(3), 71000, queue="amd_mi355_1")
    w.run(T + h(5))
    assert _tests(w) == [("12-08 21:47", "post", "", "P1"), ("12-09 00:41", "reply", "B", "P1")]


def test_another_group_of_the_pool_within_2_hours_joins_the_thread_also_sent() -> None:
    w = World(T)
    _k5(w, LORA, T + m(5), 70000)
    _k5(w, ":amd: (MI300) Kernels", T + m(70), 72000)
    w.run(T + h(3))
    assert _tests(w) == [("12-08 21:47", "post", "", "P1"), ("12-08 22:51", "reply", "B", "P1")]


def test_a_group_firing_again_within_6_hours_reopens_its_own_thread() -> None:
    w = World(T)
    _k5(w, LORA, T + m(5), 70000)
    w.passes.append(passed(job(T + h(1), group=LORA, branch=pr_branch(90), pr=99990, build=79990), T + h(1)))
    _k5(w, LORA, T + h(3), 73000)
    w.run(T + h(6))
    s = [x for x in w.slack() if x[2] == "tests"]
    assert [x[:5] for x in s] == [
        ("12-08 21:47", "post", "tests", "", "P1"),
        ("12-08 22:31", "reply", "tests", "", None),
        ("12-09 00:41", "reply", "tests", "B", "P1"),
    ]
    assert s[-1][5].startswith("reopened: ")


def test_a_tests_thread_with_main_in_its_count_stays_open_until_main_passes() -> None:
    """Section 3: a pull request pass ends the count, but main is still red."""
    w = World(T)
    _k5(w, LORA, T + m(5), 70000, main_first=True)
    w.passes.append(passed(job(T + h(1), group=LORA, branch=pr_branch(90), pr=99990, build=79990), T + h(1)))
    w.passes.append(passed(job(T + h(4), group=LORA, build=80000), T + h(4)))
    w.run(T + h(6))
    assert _tests(w) == [("12-08 21:47", "post", "", "P1"), ("12-09 01:31", "reply", "", None)]


def test_monitor_promotes_an_ongoing_shadow_outage_once() -> None:
    w = World(T, live=False, params=M20)
    w.run(T)
    w.bad = True
    w.run(T + m(22))
    shadow = next(a for _, a in w.actions if "monitor" in a.delivery_id)
    w.actions.clear()
    w.live = True
    w.run(T + m(52))
    w.bad = False
    w.run(T + m(56))
    root, edit, reply = [a for _, a in w.actions if "monitor" in a.delivery_id]
    assert isinstance(root, Post) and root.delivery_id != shadow.delivery_id
    assert root.message.mention is Mention.OWNER
    assert isinstance(edit, Edit) and edit.target == root.delivery_id
    assert isinstance(reply, Reply) and reply.parent == root.delivery_id


def test_monitor_recovery_on_cutover_does_not_announce_an_unposted_outage() -> None:
    w = World(T, live=False, params=M20)
    w.run(T)
    w.bad = True
    w.run(T + m(22))
    w.actions.clear()
    w.live = True
    w.bad = False
    w.run(T + m(26))
    assert not _monitor(w)
    assert not any(t.thread_key == "monitor" and t.resolved_at is None for t in w.state.threads)


def test_daily_summary_gets_one_live_root_and_subsequent_edits_target_it() -> None:
    w = World(T, live=False)
    w.run(T)
    shadow = w.state.days[0]
    w.actions.clear()
    w.live = True
    w.add(job(T + m(10)), *(job(T + m(i * 10), branch=pr_branch(i), pr=i) for i in (2, 3)))
    w.run(T + m(50))
    root, edit = [a for _, a in w.actions if ":day:" in a.delivery_id]
    assert isinstance(root, Post) and root.delivery_id != shadow.root_delivery_id
    assert isinstance(edit, Edit) and edit.target == root.delivery_id
    assert w.state.days[0].root_mode == "live"


def test_rule_m_waits_60_minutes_by_default() -> None:
    w = World(T)
    w.run(T)
    w.bad = True
    w.run(T + m(58))
    assert not any("monitor" in a.delivery_id for _, a in w.actions)
    w.run(T + m(62))
    assert [a for _, a in w.actions if isinstance(a, Post) and "monitor" in a.delivery_id]


def test_rule_m_keeps_its_reasons_when_it_resolves() -> None:
    w = World(T, params=M20)
    w.run(T)
    w.bad = True
    w.run(T + m(22))
    w.bad = False
    w.run(T + m(26))
    edit = [a for _, a in w.actions if isinstance(a, Edit) and "monitor" in a.delivery_id][-1]
    lines = [str(line) for line in edit.message.lines]
    assert "Resolved after" in lines[0] and any("It was: no good evaluation since" in line for line in lines[1:])


def test_a_long_day_shows_its_newest_lines_within_slack_limits() -> None:
    """Slack refuses a message whose blocks hold more than about 12,000
    characters of text. With every line linked, a busy day shows the newest
    lines that fit and says how many it leaves out."""
    start = at("2026-12-09T00:01:00")
    w = World(start)
    for i in range(80):
        w.add(gate(start + m(10 + 10 * i), build=700000 + i, rules=()))
    w.run(start + h(15))
    day = [a for _, a in w.actions if ":day:" in a.delivery_id][-1]
    payload = render.render(day.message)
    sections = [block["text"]["text"] for block in payload["blocks"][1:]]
    body = "\n".join(sections)

    stored = w.state.days[0].lines
    assert len(stored) > 80 and day.message.title == f"daily message 2026-12-09: {len(stored)} P2 lines"
    assert sum(len(text) for text in sections) < 10_000 and len(payload["blocks"]) < 50
    hidden = re.search(r"(\d+) earlier lines are not shown; the newest (\d+) are\.", body)
    assert hidden is not None and int(hidden.group(1)) + int(hidden.group(2)) == len(stored)
    assert body.splitlines()[-1] == render.line(stored[-1])


def test_a_line_rewritten_after_its_day_is_no_longer_loaded_is_not_posted_again() -> None:
    """A pods line posted on 12-25 whose jobs settle on 12-27: the store
    loads only yesterday and today, so the update is dropped instead of
    becoming a new line in the 12-27 message."""
    from datetime import date

    from alerting.rocm.findings import Finding, lines_json
    from alerting.rocm.model import DayMessageRow, EpisodeRow, Strong, Text
    from alerting.rocm.threads import Board

    now, started = at("2026-12-27T09:00:00"), at("2026-12-25T22:00:00")
    posted = (Strong("Pods"), Text(" · MI355 perf-eval · waiting for its automatic retry"))
    settled = (Strong("Pods"), Text(" · MI355 perf-eval · recovered by retry at 08:58 UTC"))
    ep = EpisodeRow("I:x", "I", "x", "open", started, started, details={"day": ["pods:x"], "day_text": {"pods:x": lines_json([posted])[0]}})
    yesterday = DayMessageRow(date(2026, 12, 26), "r26", "live", (), {"ids": [], "at": {}})
    board = Board(now=now, threads=[], episodes=[ep], days=[yesterday], params=Params(), live=True, bootstrap=False)
    finding = Finding(rule="I", subject="x", key="pool:MI355-PERF/pods", tier=Tier.P2, at=now, holds=True, started_at=started,
                      title="t", day_lines=(("pods:x", settled),), day_only=True, pool="MI355-PERF", cls="pods")
    board.apply([finding])
    assert [render.plain(line) for day in board.days.values() for line in day.lines] == []


@pytest.mark.parametrize("how", ["fails", "is deferred"])
def test_a_perf_eval_queue_that_cannot_be_scanned_is_a_quiet_day_line_not_rule_m(how: str) -> None:
    """Perf-eval scans are not required reads, so ci is still checked: a
    perf-eval queue that cannot be scanned for 60 minutes is a P2 line
    saying so and why, never rule M's "nothing is being checked" and never
    a mention; the line says when a scan reads the queue again."""
    w = World(T)
    w.wait(scan_job("mi355_perf_eval", T + m(500), pipeline="perf-eval"), T + m(600))
    (w.failed_scans if how == "fails" else w.deferred_scans).add("mi355_perf_eval")
    w.run(T + m(58))
    assert w.day_lines() == []
    w.run(T + m(90))
    w.failed_scans.clear()
    w.deferred_scans.clear()
    w.run(T + m(100))

    assert w.slack() == []
    assert {a.message.mention for _, a in w.actions} == {Mention.NONE}
    why = "failed · `SourceError: 502`" if how == "fails" else "was deferred (GraphQL point budget)"
    assert w.day_lines() == [
        f"22:01 Unread queue · MI355 perf-eval · every waiting scan since 21:01 UTC {why} · ci is still"
        " checked; this pool's no-agents and pool-stopped alerts hold until it is read · read again at 22:33 UTC"
    ]


def test_a_perf_eval_queue_unread_past_midnight_is_said_again_the_next_day() -> None:
    """A queue that stays unread gets a line in each day's message, so a
    lasting failure is not said once and forgotten; only the newest line
    says when a scan read it again."""
    start = at("2026-12-08T22:31:00")
    w = World(start)
    w.wait(scan_job("mi355_perf_eval", start + h(50), pipeline="perf-eval"), start + h(60))
    w.failed_scans.add("mi355_perf_eval")
    w.run(start + m(120))
    w.failed_scans.clear()
    w.run(start + m(130))

    days = sorted(w.state.days, key=lambda d: d.day)
    lines = [(d.day.isoformat(), render.plain(line)) for d in days for line in d.lines]
    assert [(day, line.split(" failed")[0]) for day, line in lines] == [
        ("2026-12-08", "23:31 Unread queue · MI355 perf-eval · every waiting scan since 22:31 UTC"),
        ("2026-12-09", "00:01 Unread queue · MI355 perf-eval · every waiting scan since 12-08 22:31 UTC"),
    ]
    assert lines[0][1].endswith("hold until it is read") and lines[1][1].endswith("read again at 00:33 UTC")
