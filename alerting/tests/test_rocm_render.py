"""ROCm Slack rendering: the header, mentions only where allowed, and no
way for a job label, branch or log line to mention or link."""

import json
import re
from datetime import timedelta

import pytest

from alerting.ports import AlertPath, DeliveryMode
from alerting.rocm import render
from alerting.rocm.model import (
    BuildLink,
    Code,
    Edit,
    Mention,
    Message,
    Post,
    PullLink,
    Reply,
    Strong,
    Text,
    Tier,
)
from alerting.slack import HEADER_LIMIT, SECTION_LIMIT

HOSTILE = "<!channel> <@U123ABC> <https://evil.example|click> `x` | & *bold*"


def _all_text(payload: dict[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def test_the_first_line_says_the_tier_and_where_to_look() -> None:
    payload = render.render(
        Message(
            title="look at the pipeline: Ensure ROCm stack + runtime failed on 5 builds",
            tier=Tier.P1,
            lines=((Text("count "), Strong("5")),),
        )
    )

    assert payload["text"].startswith(
        "ROCM P1 · look at the pipeline: Ensure ROCm stack + runtime failed on 5 builds\n"
    )
    header = payload["blocks"][0]
    assert header["type"] == "header"
    assert header["text"]["text"].startswith("⚠️ ROCM P1 · look at the pipeline")
    assert payload["blocks"][1]["text"]["text"] == "count *5*"


def test_hostile_strings_cannot_mention_or_link() -> None:
    payload = render.render(
        Message(
            title=HOSTILE,
            tier=Tier.P2,
            lines=(
                (Text(HOSTILE),),
                (Code(HOSTILE + "\nsecond line"),),
                (Strong(HOSTILE),),
                (BuildLink(109251, HOSTILE, job_uuid="not-a-uuid"),),
                (PullLink(61733, HOSTILE),),
            ),
        )
    )
    mrkdwn = payload["text"] + "".join(
        block["text"]["text"] for block in payload["blocks"][1:]
    )

    assert "<!" not in mrkdwn
    assert "<@" not in mrkdwn
    assert "<https://evil" not in mrkdwn
    assert payload["text"].count("<https://") == 2
    assert "<https://buildkite.com/vllm/ci/builds/109251|" in mrkdwn
    assert "#not-a-uuid" not in mrkdwn
    assert "<https://github.com/vllm-project/vllm/pull/61733|" in mrkdwn
    code = render.segment(Code(HOSTILE + "\nsecond line"))
    assert "\n" not in code and code.startswith("`") and code.endswith("`")
    assert "link_names" not in payload


def test_group_mention_leads_text_and_first_section_never_the_header() -> None:
    payload = render.render(
        Message(title="look at the gate", tier=Tier.P0, lines=((Text("x"),),), mention=Mention.GROUP),
        group="S0ROCMCI",
    )

    assert payload["text"].startswith("<!subteam^S0ROCMCI> ROCM P0 · look at the gate")
    assert payload["blocks"][1]["text"]["text"].startswith("<!subteam^S0ROCMCI> ")
    assert "subteam" not in payload["blocks"][0]["text"]["text"]
    assert "<!channel>" not in str(payload)
    assert payload["blocks"][0]["text"]["text"].startswith("🚨 ")


def test_a_mention_without_a_body_gets_its_own_section() -> None:
    payload = render.render(Message(title="t", tier=Tier.P0, mention=Mention.GROUP), group="S0ROCMCI")

    assert payload["blocks"][1]["text"]["text"] == "<!subteam^S0ROCMCI>"


@pytest.mark.parametrize("group", [None, "", "<!channel>", "U0NOTAGROUP"])
def test_without_a_group_id_the_handle_is_plain_text(group: str | None) -> None:
    payload = render.render(Message(title="t", tier=Tier.P0, mention=Mention.GROUP), group=group)

    assert payload["text"] == "@rocm-ci-maintainers ROCM P0 · t"
    assert "<!" not in _all_text(payload)


@pytest.mark.parametrize(
    ("owner", "expected"),
    [
        ("U0OWNER1", "<@U0OWNER1> "),
        ("S0CRR5R452R", "<!subteam^S0CRR5R452R> "),
        ("<!channel>", ""),
        (None, ""),
    ],
)
def test_the_owner_mention_needs_a_slack_user_or_group_id(owner: str | None, expected: str) -> None:
    payload = render.render(
        Message(title="monitor down", tier=Tier.P1, mention=Mention.OWNER), owner=owner
    )

    assert payload["text"] == f"{expected}ROCM P1 · monitor down"
    assert "<!channel>" not in _all_text(payload)


def test_long_titles_keep_the_full_first_line_in_the_body() -> None:
    title = "look at " + "x" * 200
    payload = render.render(Message(title=title, tier=Tier.P1, lines=((Text("body"),),)))

    assert len(payload["blocks"][0]["text"]["text"]) == HEADER_LIMIT
    assert payload["blocks"][1]["text"]["text"].startswith("ROCM P1 · look at xxx")


def test_long_bodies_split_into_sections_under_the_limit() -> None:
    lines = tuple((Text("y" * 100),) for _ in range(100))
    payload = render.render(Message(title="t", tier=Tier.P2, lines=lines))

    sections = payload["blocks"][1:]
    assert len(sections) > 1
    assert all(len(block["text"]["text"]) <= SECTION_LIMIT for block in sections)


def test_resolved_and_day_messages_have_their_own_icons() -> None:
    resolved = render.render(Message(title="Resolved: gate", tier=Tier.P1, resolved=True))
    day = render.render(Message(title="ROCm CI on 2026-12-10"))

    assert resolved["blocks"][0]["text"]["text"].startswith("✅ ROCM P1 · ")
    assert day["blocks"][0]["text"]["text"] == "📋 ROCM · ROCm CI on 2026-12-10"
    assert day["text"] == "ROCM · ROCm CI on 2026-12-10"


def _actions() -> list[Post | Reply | Edit]:
    message = Message(title="t", tier=Tier.P1)
    return [
        Post("rocm:a:root", "a", message),
        Reply("rocm:a:r00001", "a", "rocm:a:root", message, broadcast=True),
        Reply("rocm:a:r00002", "a", "rocm:a:root", message),
        Edit("rocm:a:e00001", "a", "rocm:a:root", message),
    ]


def test_actions_become_threaded_outbox_intents() -> None:
    post, broadcast, reply, edit = render.intents(
        _actions(), channel="C0ROCM", mode=DeliveryMode.LIVE
    )

    assert all(i.alert_path is AlertPath.ROCM for i in (post, broadcast, reply, edit))
    assert all(i.delivery_mode is DeliveryMode.LIVE for i in (post, broadcast, reply, edit))
    assert all(i.destination == "C0ROCM" for i in (post, broadcast, reply, edit))
    assert (post.thread_parent, post.edit_of) == (None, None)
    assert post.payload["unfurl_links"] is False
    assert broadcast.thread_parent == "rocm:a:root"
    assert broadcast.payload["reply_broadcast"] is True
    assert "reply_broadcast" not in reply.payload
    assert (edit.edit_of, edit.thread_parent) == ("rocm:a:root", None)
    assert "unfurl_links" not in edit.payload


@pytest.mark.parametrize(
    ("channel", "mode"),
    [(None, DeliveryMode.LIVE), ("", DeliveryMode.LIVE), ("C0ROCM", DeliveryMode.SHADOW)],
)
def test_nothing_is_live_without_both_the_channel_and_live_mode(
    channel: str | None, mode: DeliveryMode
) -> None:
    intents = render.intents(_actions(), channel=channel, mode=mode)

    assert {i.delivery_mode for i in intents} == {DeliveryMode.SHADOW}
    assert {i.destination for i in intents} == {channel or "unset"}


def test_untrusted_text_in_a_daily_line_cannot_mention_or_link() -> None:
    """A pull request controls its jobs' labels, its branch and what its
    logs print. In a daily line they stay escaped text in verbatim
    sections, so Slack neither parses a name nor links a URL there; the
    only links go to Buildkite and GitHub."""
    from alerting.rocm.simulator import END, World, at, job

    start = at("2026-11-02T00:01:00")
    label = ":amd: (MI300) <!channel> @here https://evil.example/a *x*"
    log = ["~~~ Running commands", "--- Test log", "FAILED t.py::x - <!subteam^S0EVIL> @channel https://evil.example/b", END.format(1)]
    w = World(start)
    w.add(job(start + timedelta(minutes=10), group=label, branch="a:topic", pr=70001), log=log)
    w.add(job(start + timedelta(minutes=11), group=label, branch="b:topic", pr=70002), log=log)
    w.add(job(start + timedelta(minutes=12), group=label, branch="evil:<@U0EVIL> https://evil.example/c"), log=log)
    w.run(start + timedelta(hours=1))
    day = [a for _, a in w.actions if ":day:" in a.delivery_id][-1]
    payload = render.render(day.message)
    sections = payload["blocks"][1:]
    mrkdwn = payload["text"] + "".join(block["text"]["text"] for block in sections)

    assert "*Count* · :amd: (MI300) &lt;!channel&gt; @here https://evil.example/a" in mrkdwn
    assert "<!" not in mrkdwn and "<@" not in mrkdwn
    targets = set(re.findall(r"<([^|>]*)\|", mrkdwn))
    assert targets and all(
        t.startswith(("https://buildkite.com/vllm/ci/builds/", "https://github.com/vllm-project/vllm/pull/"))
        for t in targets
    )
    assert all(block["text"]["verbatim"] is True for block in sections)


def test_a_perf_eval_build_links_to_its_own_pipeline_and_keeps_it_when_stored() -> None:
    from alerting.rocm.findings import lines_from, lines_json, segment_json

    uuid = "01a26908-1aa4-41f7-815b-ee640a8a0e5d"
    link = BuildLink(911, "perf-eval build 911", uuid, "perf-eval")

    assert render.segment(link) == f"<https://buildkite.com/vllm/perf-eval/builds/911#{uuid}|perf-eval build 911>"
    assert lines_from(json.loads(json.dumps(lines_json([(link,)])))) == ((link,),)
    # A ci link is stored as before, so stored lines and root hashes stay.
    assert segment_json(BuildLink(5, "build 5", uuid)) == ["b", 5, "build 5", uuid]
    # Links go to the two pipelines only.
    assert render.segment(BuildLink(5, "build 5", uuid, "elsewhere")) == "build 5"
