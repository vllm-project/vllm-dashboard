"""What each rule reports on one evaluation (pure).

A rule returns `Finding`s: one per subject whose condition holds, or that
held and has just stopped. The board (`threads`) turns findings into
episodes, Slack threads and actions.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from alerting.rocm.model import (
    BuildLink,
    Code,
    Line,
    PullLink,
    Segment,
    Strong,
    Text,
    Tier,
)

# Rules, in the order they are applied within one evaluation.
RULE_ORDER = ("W", "K", "F", "R", "I", "U", "N", "Q", "H", "S", "SP", "A", "B", "C")


@dataclass(frozen=True)
class Note:
    """A reply posted once per episode (by `id`)."""

    id: str
    text: str
    lines: tuple[Line, ...] = ()


@dataclass(frozen=True)
class Finding:
    """One subject of one rule on this evaluation.

    `tier` is the highest tier the subject has reached in its current
    stretch (None: nothing to show yet). `at` is when that tier was reached
    (event time). `key` is the thread key (`tests`, `pipeline`,
    `pool:<pool>`, `<key>/<class>`, `hub`, `capacity:<pool>`).
    """

    rule: str
    subject: str
    key: str
    tier: Tier | None
    at: datetime
    holds: bool
    started_at: datetime
    title: str
    lines: tuple[Line, ...] = ()
    groups: frozenset[str] = frozenset()
    pool: str | None = None
    end_at: datetime | None = None
    end_reason: str | None = None
    notes: tuple[Note, ...] = ()
    day_lines: tuple[tuple[str, str], ...] = ()
    # Visible only as a day line (a pods incident on one build).
    day_only: bool = False
    # A new streak inside an episode that is still held (rule K).
    streak: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)
    # Rule-I incident class and the thread it may join (K on amd-cpu).
    cls: str | None = None
    join_key: str | None = None


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


def hhmm(value: datetime | None) -> str:
    return value.strftime("%m-%d %H:%M") if value is not None else "-"


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def text(*parts: str | Segment) -> Line:
    return tuple(Text(p) if isinstance(p, str) else p for p in parts)


# ---------------------------------------------------------------------------
# Segments to and from JSON (episodes store their last message)
# ---------------------------------------------------------------------------


def segment_json(part: Segment) -> list[Any]:
    if isinstance(part, Text):
        return ["t", part.text]
    if isinstance(part, Strong):
        return ["s", part.text]
    if isinstance(part, Code):
        return ["c", part.text]
    if isinstance(part, BuildLink):
        return ["b", part.build_number, part.label, part.job_uuid]
    return ["p", part.number, part.label]


def segment_from(raw: Sequence[Any]) -> Segment | None:
    try:
        kind = raw[0]
        if kind == "t":
            return Text(str(raw[1]))
        if kind == "s":
            return Strong(str(raw[1]))
        if kind == "c":
            return Code(str(raw[1]))
        if kind == "b":
            return BuildLink(int(raw[1]), str(raw[2]), raw[3] if isinstance(raw[3], str) else None)
        if kind == "p":
            return PullLink(int(raw[1]), raw[2] if isinstance(raw[2], str) else None)
    except (IndexError, TypeError, ValueError):
        return None
    return None


def lines_json(lines: Iterable[Line]) -> list[list[list[Any]]]:
    return [[segment_json(part) for part in line] for line in lines]


def lines_from(raw: Any) -> tuple[Line, ...]:
    if not isinstance(raw, list):
        return ()
    out = []
    for line in raw:
        if isinstance(line, list):
            parts = tuple(p for p in (segment_from(x) for x in line if isinstance(x, list)) if p)
            out.append(parts)
    return tuple(out)
