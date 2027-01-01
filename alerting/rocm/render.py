"""Slack rendering of ROCm actions (pure).

The only place ROCm text becomes mrkdwn. Every Buildkite or pull-request
string is escaped, so `<!channel>`, `<!subteam^…>`, `<@U…>` or `<https://…|…>` inside a job
label, branch or log line shows as text, and sections are verbatim, so Slack
neither links a bare URL nor parses a name there; links are built only from
build numbers, job uuids, pull-request numbers and the slugs of `ci` and
`perf-eval`. The group mention
(@rocm-ci-maintainers) and the owner mention are added here and nowhere else, at the start of `text` (what Slack
notifies with) and of the first section; a header cannot mention.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from alerting.fast_ci import ROCM_PAGE_GROUP_HANDLE, _slack_escape, _slack_label
from alerting.ports import AlertPath, DeliveryMode, DestinationMode, NotificationIntent
from alerting.rocm import config
from alerting.rocm.model import (
    Action,
    BuildLink,
    Code,
    Edit,
    Line,
    Mention,
    Message,
    Post,
    PullLink,
    Reply,
    Segment,
    Strong,
    Text,
    Tier,
)
from alerting.slack import HEADER_LIMIT, header_block, section_blocks

SOURCE = "ROCM"
UNSET_DESTINATION = "unset"
CODE_LIMIT = 200
TITLE_LIMIT = 300
# Slack refuses a message whose blocks hold more than about 12,000
# characters of text in all (`msg_blocks_too_long`, not documented); the
# body stops at the last whole line under this.
BODY_LIMIT = 10_000
_ICONS = {Tier.P0: "🚨", Tier.P1: "⚠️", Tier.P2: "🔹"}
# Links go only to builds of these pipelines.
_PIPELINES = frozenset({config.PIPELINE, config.PERF_PIPELINE})
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SLACK_USER = re.compile(r"^[UW][A-Z0-9]{2,}$")
_SLACK_GROUP = re.compile(r"^S[A-Z0-9]{2,}$")


def _one_line(value: str, limit: int) -> str:
    text = " ".join(str(value).replace("\x00", "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def segment(part: Segment) -> str:
    if isinstance(part, Text):
        return _slack_label(part.text.replace("\x00", ""))
    if isinstance(part, Strong):
        return f"*{_slack_label(_one_line(part.text, TITLE_LIMIT)).replace('*', '')}*"
    if isinstance(part, Code):
        body = _slack_escape(_one_line(part.text, CODE_LIMIT)).replace("`", "'")
        return f"`{body}`"
    if isinstance(part, BuildLink):
        number = int(part.build_number)
        label = _slack_label(_one_line(part.label, TITLE_LIMIT))
        if part.pipeline not in _PIPELINES:
            return label
        url = f"https://buildkite.com/{config.ORGANIZATION}/{part.pipeline}/builds/{number}"
        if part.job_uuid is not None and _UUID.match(part.job_uuid):
            url += f"#{part.job_uuid}"
        return f"<{url}|{label}>"
    if not isinstance(part, PullLink):
        raise TypeError(f"unknown segment {type(part).__name__}")
    number = int(part.number)
    label = part.label if part.label is not None else f"#{number}"
    return (
        f"<https://github.com/vllm-project/vllm/pull/{number}"
        f"|{_slack_label(_one_line(label, TITLE_LIMIT))}>"
    )


def line(parts: Line) -> str:
    return "".join(segment(part) for part in parts)


def plain(parts: Line) -> str:
    """A line as it reads in Slack, without formatting or link targets."""
    out = []
    for part in parts:
        if isinstance(part, (Text, Strong)):
            out.append(part.text)
        elif isinstance(part, Code):
            out.append(f"`{_one_line(part.text, CODE_LIMIT)}`")
        elif isinstance(part, BuildLink):
            out.append(part.label)
        elif isinstance(part, PullLink):
            out.append(part.label if part.label is not None else f"#{part.number}")
    return "".join(out)


def _fit(lines: list[str], limit: int) -> str:
    kept: list[str] = []
    size = 0
    for index, text in enumerate(lines):
        size += len(text) + 1
        if size > limit:
            kept.append(f"… {len(lines) - index} more lines not shown")
            break
        kept.append(text)
    return "\n".join(kept)


def _mention(message: Message, owner: str | None, group: str | None) -> str | None:
    if message.mention is Mention.GROUP:
        if group and _SLACK_GROUP.match(group):
            return f"<!subteam^{group}>"
        # Without the group ID the handle is plain text and notifies nobody.
        return f"@{ROCM_PAGE_GROUP_HANDLE}"
    if message.mention is Mention.OWNER and owner:
        if _SLACK_USER.match(owner):
            return f"<@{owner}>"
        if _SLACK_GROUP.match(owner):
            return f"<!subteam^{owner}>"
    return None


def render(
    message: Message, *, owner: str | None = None, group: str | None = None
) -> dict[str, Any]:
    """A `text` plus Block Kit payload: header, then the body sections."""
    source = f"{SOURCE} {message.tier.value}" if message.tier is not None else SOURCE
    if message.resolved:
        icon = "✅"
    else:
        icon = _ICONS[message.tier] if message.tier is not None else "📋"
    title = _slack_label(_one_line(message.title, TITLE_LIMIT))
    body = _fit([line(parts) for parts in message.lines], BODY_LIMIT - len(title))
    first = f"{source} · {title}"
    header = f"{icon} {source} · {_one_line(message.title, TITLE_LIMIT)}"
    section_text = body
    if len(header) > HEADER_LIMIT:
        # The header is cut; the whole first line opens the body.
        section_text = f"{first}\n{body}" if body else first
    text = f"{first}\n{body}" if body else first
    sections = section_blocks(section_text) if section_text.strip() else []
    mention = _mention(message, owner, group)
    if mention is not None:
        text = f"{mention} {text}"
        if sections:
            sections[0]["text"]["text"] = f"{mention} {sections[0]['text']['text']}"
        else:
            sections = [{"type": "section", "text": {"type": "mrkdwn", "text": mention}}]
    for section in sections:
        # Slack links bare URLs and parses names in block text unless it is
        # verbatim; links and the mention here are written out, so nothing
        # from Buildkite can become one.
        section["text"]["verbatim"] = True
    return {"text": text, "blocks": [header_block(header), *sections]}


def intents(
    actions: Sequence[Action],
    *,
    channel: str | None,
    mode: DeliveryMode,
    owner: str | None = None,
    group: str | None = None,
) -> list[NotificationIntent]:
    """Outbox intents for actions; without a channel everything is shadow."""
    live = mode is DeliveryMode.LIVE and bool(channel)
    destination = channel if channel else UNSET_DESTINATION
    out: list[NotificationIntent] = []
    for action in actions:
        payload = render(action.message, owner=owner, group=group)
        thread_parent = edit_of = None
        if isinstance(action, Post):
            payload.update(unfurl_links=False, unfurl_media=False)
        elif isinstance(action, Reply):
            payload.update(unfurl_links=False, unfurl_media=False)
            thread_parent = action.parent
            if action.broadcast:
                payload["reply_broadcast"] = True
        elif isinstance(action, Edit):
            edit_of = action.target
        out.append(
            NotificationIntent(
                delivery_id=action.delivery_id,
                alert_ref=action.alert_ref,
                alert_path=AlertPath.ROCM,
                delivery_mode=DeliveryMode.LIVE if live else DeliveryMode.SHADOW,
                destination_mode=DestinationMode.BOT_TOKEN,
                destination=destination,
                payload=payload,
                thread_parent=thread_parent,
                edit_of=edit_of,
            )
        )
    return out
