"""Slack rendering of ROCm actions (pure).

The only place ROCm text becomes mrkdwn. Every Buildkite or pull-request
string is escaped, so `<!channel>`, `<!subteam^…>`, `<@U…>` or `<https://…|…>` inside a job
label, branch or log line shows as text; links are built only from build
numbers, job uuids and pull-request numbers. The group mention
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
_ICONS = {Tier.P0: "🚨", Tier.P1: "⚠️", Tier.P2: "🔹"}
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
        url = f"https://buildkite.com/{config.ORGANIZATION}/{config.PIPELINE}/builds/{number}"
        if part.job_uuid is not None and _UUID.match(part.job_uuid):
            url += f"#{part.job_uuid}"
        return f"<{url}|{_slack_label(_one_line(part.label, TITLE_LIMIT))}>"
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
    body = "\n".join(line(parts) for parts in message.lines)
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
