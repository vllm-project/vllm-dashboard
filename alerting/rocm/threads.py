"""Episodes and Slack threads (pure): one problem, one thread.

The board turns the rules' findings into episodes (what a rule remembers
about one subject) and threads (what Slack shows), following docs/rocm-rules.md
sections 9 and 10:

- a new thread is a top-level message; later news is a reply, also sent to
  the channel on a rise, on a P0 in a thread already at P0, on a reopen at
  P1 or higher, on a new rule-I incident in a still-open thread of its
  class, and on a test group the tests thread does not hold yet;
- a thread mentions @rocm-ci-maintainers when it first reaches P0, and again only
  after it resolves and reopens at P0; every thread decides this alone;
- a thread resolves 30 quiet minutes after its last episode ended, and
  reopens (same key; for tests, the same group) within 6 hours, except
  rule-I threads, which never reopen; a perf-eval pool's thread, rule I's
  too, reopens within 48 hours (its problems come back with each nightly
  build);
- P2 lines go to one daily message per UTC day, posted with the day's first
  line or at 00:05, and edited as lines arrive.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

from alerting.rocm.config import Params, is_perf
from alerting.rocm.findings import (
    RULE_ORDER,
    Finding,
    hhmm,
    lines_from,
    lines_json,
    parse,
    plural,
    text,
)
from alerting.rocm.model import (
    Action,
    DayMessageRow,
    Edit,
    EpisodeRow,
    Line,
    Mention,
    Message,
    Post,
    Reply,
    Strong,
    Text,
    ThreadRow,
    ThreadStatus,
    Tier,
    day_edit_delivery_id,
    day_root_delivery_id,
    edit_delivery_id,
    reply_delivery_id,
    root_delivery_id,
)
from alerting.rocm.render import line as render_line

TRACK_RULES = frozenset({"T", "M"})
_REPLY_LINES = 4
_ROOT_MEMBER_LINES = 6
_HARDWARE = re.compile(r"^:amd:\s*")
_STAMP = re.compile(r"^(\d{2}:\d{2})(?: |$)")
# The daily message shows its newest lines: at most this many, and only as
# many as fit this much mrkdwn, under the body limit of `render` (a line
# with three linked jobs runs to about 600 characters).
DAY_LINES_SHOWN = 60
DAY_BODY_LIMIT = 9_000
# Line ids kept per day in the summary (posted once, rewritten by id).
DAY_IDS_KEPT = 500


def test_name(group: str) -> str:
    """A group's tests without the hardware, to join the same tests on
    another pool."""
    return re.sub(r"^(?::amd:\s*)?\([^)]*\)\s*", "", group)


def _rank(tier: Tier | None) -> int:
    return -1 if tier is None else tier.rank


def _tier(value: Any) -> Tier | None:
    try:
        return Tier(value) if value else None
    except ValueError:
        return None


def _hash(message: Message) -> str:
    raw = json.dumps(
        [message.title, message.tier.value if message.tier else None, lines_json(message.lines), message.resolved],
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _p2_lines(n: int) -> str:
    return f"{n} P2 line" + ("" if n == 1 else "s")


def _clipped(title: str, limit: int = 100) -> str:
    return title if len(title) <= limit else title[: limit - 1] + "…"


def _split_stamp(line: Line) -> tuple[str, Line]:
    """A stored day line's `HH:MM` and the rest; an old plain-text line is
    one `Text` that starts with its time."""
    if line and isinstance(line[0], Text):
        found = _STAMP.match(line[0].text)
        if found:
            rest = line[0].text[found.end() :]
            return found.group(1), ((Text(rest),) if rest else ()) + line[1:]
    return "", line


def _stamped(stamp: str, line: Line) -> Line:
    return ((Text(f"{stamp} "),) if stamp else ()) + line


class Board:
    """Mutable working copy of one evaluation's threads, episodes and day
    message; `outcome()` returns the rows to upsert and the actions."""

    def __init__(
        self,
        *,
        now: datetime,
        threads: Sequence[ThreadRow],
        episodes: Sequence[EpisodeRow],
        days: Sequence[DayMessageRow],
        params: Params,
        live: bool,
        bootstrap: bool,
    ) -> None:
        self.now = now
        self.p = params
        self.live = live
        self.bootstrap = bootstrap
        self.threads: dict[str, ThreadRow] = {t.thread_uid: t for t in threads}
        self.episodes: dict[str, EpisodeRow] = {e.episode_uid: e for e in episodes}
        self.days: dict[date, DayMessageRow] = {d.day: d for d in days}
        self.actions: list[Action] = []
        self._threads_changed: set[str] = set()
        self._episodes_changed: set[str] = set()
        self._days_changed: set[date] = set()
        self._touched: set[str] = set()
        self._seen: set[str] = set()
        # P2 lines offered on this evaluation: new ones, and posted ones whose
        # text may have changed (a pods line's jobs, a retry that passed).
        # An update of a line whose day is no longer loaded is dropped.
        self._day_offers: list[tuple[str, Line, bool]] = []
        self._last_uid = ""

    # ------------------------------------------------------------------
    # Episodes
    # ------------------------------------------------------------------

    def open_episodes(self) -> dict[tuple[str, str], EpisodeRow]:
        return {
            (e.rule, e.subject): e for e in self.episodes.values() if e.status == "open"
        }

    def tracker(self, rule: str, subject: str) -> EpisodeRow:
        ep = self.open_episodes().get((rule, subject))
        if ep is None:
            ep = EpisodeRow(
                episode_uid=f"{rule}:{subject}",
                rule=rule,
                subject=subject,
                status="open",
                started_at=self.now,
                last_evidence_at=self.now,
            )
        return ep

    def save_tracker(self, ep: EpisodeRow, details: dict[str, Any]) -> None:
        self._put_episode(replace(ep, details=details, last_evidence_at=self.now))

    def _put_episode(self, ep: EpisodeRow) -> None:
        self.episodes[ep.episode_uid] = ep
        self._episodes_changed.add(ep.episode_uid)

    def _put_thread(self, thread: ThreadRow) -> None:
        self.threads[thread.thread_uid] = thread
        self._threads_changed.add(thread.thread_uid)
        self._touched.add(thread.thread_uid)

    def refresh_lists(self, failed_on: Mapping[int, set[str]]) -> None:
        """A many-groups thread lists every GPU test group that failed on its
        main builds, also those that fail after its alert ended."""
        for uid, thread in list(self.threads.items()):
            if thread.status is not ThreadStatus.OPEN or not thread.details.get("wide"):
                continue
            builds = {
                int(m["subject"])
                for m in thread.members.values()
                if isinstance(m, dict) and m.get("rule") == "W" and str(m.get("subject", "")).isdigit()
            }
            listed = set(thread.details.get("wgroups", []))
            groups = listed.union(*(failed_on.get(b, set()) for b in builds))
            if groups != listed:
                self._put_thread(replace(thread, details={**thread.details, "wgroups": sorted(groups)[:500]}))

    def apply(self, findings: Iterable[Finding]) -> None:
        order = {rule: i for i, rule in enumerate(RULE_ORDER)}
        ordered = sorted(findings, key=lambda f: (f.at, order.get(f.rule, 99), f.subject))
        for finding in ordered:
            self._apply(finding)
        for (rule, subject), ep in self.open_episodes().items():
            if rule in TRACK_RULES or ep.episode_uid in self._seen:
                continue
            self._end(ep, dict(ep.details), self.now, "the condition no longer holds")
        self._lifecycle()
        self._flush_day()

    def _apply(self, f: Finding) -> None:
        ep = self.open_episodes().get((f.rule, f.subject))
        if ep is None:
            if not f.holds:
                return
            uid = f"{f.rule}:{f.subject}:{f.started_at:%Y%m%dT%H%M%S}"
            n = 1
            while uid in self.episodes:
                n += 1
                uid = f"{f.rule}:{f.subject}:{f.started_at:%Y%m%dT%H%M%S}:{n}"
            ep = EpisodeRow(
                episode_uid=uid,
                rule=f.rule,
                subject=f.subject,
                status="open",
                started_at=f.started_at,
                last_evidence_at=f.at,
                details={"silent": self.bootstrap and f.at < self.now - self.p.bootstrap_quiet},
            )
        self._seen.add(ep.episode_uid)
        d: dict[str, Any] = dict(ep.details)
        if f.streak is not None and d.get("streak") not in (None, f.streak):
            d["announced"] = None
        d["streak"] = f.streak
        d.update(f.details)
        d.update(
            title=f.title,
            lines=lines_json(f.lines),
            groups=sorted(f.groups)[:200],
            key=f.key,
            pool=f.pool,
            cls=f.cls,
        )
        announced = _tier(d.get("announced"))
        notes: list[str] = list(d.get("notes", []))
        day_ids: list[str] = list(d.get("day", []))
        silent = bool(d.get("silent"))
        if f.tier is not None and not f.day_only and _rank(f.tier) > _rank(announced):
            if not silent:
                ep = self._announce(ep, d, f, announced)
            d["announced"] = f.tier.value
        thread = self._open_thread(ep.thread_uid)
        for note in f.notes:
            if note.id in notes:
                continue
            notes.append(note.id)
            if thread is not None and not silent:
                self._reply(thread, Message(title=note.text, tier=thread.tier, lines=note.lines))
        day_text: dict[str, Any] = dict(d.get("day_text", {}))
        for line_id, line in f.day_lines:
            stored = lines_json([line])[0]
            if line_id not in day_ids:
                day_ids.append(line_id)
                if not silent:
                    self._day_offers.append((line_id, line, False))
            elif day_text.get(line_id) != stored and not silent:
                self._day_offers.append((line_id, line, True))
            day_text[line_id] = stored
        d["notes"], d["day"], d["day_text"] = notes, day_ids, day_text
        tier = _tier(d.get("announced"))
        ep = replace(
            ep,
            tier=tier,
            last_evidence_at=max(ep.last_evidence_at, min(f.at, self.now)),
            details=d,
        )
        if ep.thread_uid is not None:
            self._touched.add(ep.thread_uid)
            listed = self._open_thread(ep.thread_uid)
            if f.rule == "W" and listed is not None and not set(f.groups) <= set(listed.details.get("wgroups", [])):
                # Groups that fail on the build after the first post are on
                # the list too.
                wgroups = sorted(set(listed.details.get("wgroups", [])) | set(f.groups))[:500]
                self._put_thread(replace(listed, details={**listed.details, "wgroups": wgroups}))
        if not f.holds:
            self._end(ep, d, f.end_at or self.now, f.end_reason)
        else:
            self._put_episode(ep)

    def _end(self, ep: EpisodeRow, d: dict[str, Any], at: datetime, reason: str | None) -> None:
        d["end_reason"] = reason
        ended = max(min(at, self.now), ep.started_at)
        self._put_episode(replace(ep, status="ended", ended_at=ended, details=d))
        if ep.thread_uid is not None:
            self._touched.add(ep.thread_uid)

    # ------------------------------------------------------------------
    # Threads
    # ------------------------------------------------------------------

    def _open_thread(self, uid: str | None) -> ThreadRow | None:
        thread = self.threads.get(uid) if uid else None
        return thread if thread is not None and thread.status is ThreadStatus.OPEN else None

    def _open_by_key(self, key: str) -> list[ThreadRow]:
        return sorted(
            (t for t in self.threads.values() if t.thread_key == key and t.status is ThreadStatus.OPEN),
            key=lambda t: t.opened_at,
        )

    def _holds_group(self, thread: ThreadRow, group: str) -> bool:
        d = thread.details
        return group in d.get("groups", []) or group in d.get("wgroups", [])

    def _holding_thread(self, f: Finding) -> ThreadRow | None:
        """An open thread that already holds this group (for a count line)."""
        if f.key == "tests":
            group = next(iter(f.groups), None)
            return next(
                (t for t in self._open_by_key("tests") if group and self._holds_group(t, group)),
                None,
            )
        return self._amd_cpu_thread(f)

    def _amd_cpu_thread(self, f: Finding) -> ThreadRow | None:
        """For an amd-cpu group: the open `pipeline/<class>` incident thread
        whose jobs include the group, else an open `pipeline` thread holding
        it."""
        for thread in sorted(self.threads.values(), key=lambda t: t.opened_at):
            if thread.status is not ThreadStatus.OPEN or not thread.thread_key.startswith("pipeline/"):
                continue
            for uid in thread.members:
                ep = self.episodes.get(uid)
                if ep is not None and ep.rule == "I" and f.subject in ep.details.get("steps", []):
                    return thread
        return next(
            (t for t in self._open_by_key("pipeline") if self._holds_group(t, f.subject)), None
        )

    def _new_uid(self, key: str, subject: str) -> str:
        digest = hashlib.sha256(f"{key}|{subject}|{self.now.isoformat()}".encode()).hexdigest()[:8]
        uid = f"{key}#{self.now:%Y%m%dT%H%M}#{digest}"
        n = 1
        while uid in self.threads:
            n += 1
            uid = f"{key}#{self.now:%Y%m%dT%H%M}#{digest}{n}"
        return uid

    def _route(self, f: Finding) -> tuple[ThreadRow | None, str, str]:
        """(thread, how, key): how is `new`, `join` or `reopen`."""
        now = self.now
        if f.key == "tests":
            if f.rule == "W":
                wide = next((t for t in self._open_by_key("tests") if t.details.get("wide")), None)
                return (wide, "join", "tests") if wide else (None, "new", "tests")
            group = next(iter(f.groups))
            open_tests = self._open_by_key("tests")
            for t in open_tests:
                if t.details.get("wide") and group in t.details.get("wgroups", []):
                    return t, "join", "tests"
            name = test_name(group)
            for t in open_tests:
                if any(test_name(g) == name for g in t.details.get("groups", [])):
                    return t, "join", "tests"
            for t in open_tests:
                last = parse(t.details.get("last_join"))
                if (
                    not t.details.get("wide")
                    and t.details.get("pool") == f.pool
                    and last is not None
                    and now - last <= self.p.join
                ):
                    return t, "join", "tests"
            for t in sorted(self.threads.values(), key=lambda t: t.opened_at):
                if (
                    t.thread_key == "tests"
                    and t.status is ThreadStatus.RESOLVED
                    and t.resolved_at is not None
                    and now - t.resolved_at <= self.p.reopen
                    and group in t.details.get("groups", [])
                ):
                    return t, "reopen", "tests"
            return None, "new", "tests"
        key = f.key
        if f.rule == "K" and key == "pipeline":
            joined = self._amd_cpu_thread(f)
            if joined is not None:
                return joined, "join", joined.thread_key
        current = self._open_by_key(key)
        if current:
            return current[0], "join", key
        perf = is_perf(f.pool)
        if perf or ("/" not in key and key != "hub"):
            within = self.p.perf_reopen if perf else self.p.reopen
            resolved = sorted(
                (
                    t
                    for t in self.threads.values()
                    if t.thread_key == key
                    and t.status is ThreadStatus.RESOLVED
                    and t.resolved_at is not None
                    and now - t.resolved_at <= within
                ),
                key=lambda t: t.resolved_at,  # type: ignore[arg-type, return-value]
            )
            if resolved:
                return resolved[-1], "reopen", key
        return None, "new", key

    def _announce(
        self, ep: EpisodeRow, d: dict[str, Any], f: Finding, announced: Tier | None
    ) -> EpisodeRow:
        tier = f.tier
        assert tier is not None
        if f.day_only:
            return ep
        thread = self._open_thread(ep.thread_uid)
        if f.rule == "K" and tier is Tier.P2:
            target = thread or self._holding_thread(f)
            if target is None:
                self._day_offers.append(
                    (
                        f"count:{ep.episode_uid}:{f.streak}",
                        f.count_line or (Strong("Count"), Text(f" · {f.subject}")),
                        False,
                    )
                )
                return ep
            ep = replace(ep, thread_uid=target.thread_uid)
            target = self._member(target, ep, f, Tier.P2)
            self._reply(target, self._short(f, Tier.P2))
            return ep
        if thread is not None:
            self._rise(thread, ep, f)
            return ep
        target, how, key = self._route(f)
        if how == "new":
            self._post_new(ep, f, key)
            return replace(ep, thread_uid=self._last_uid)
        assert target is not None
        ep = replace(ep, thread_uid=target.thread_uid)
        if how == "reopen":
            target = replace(
                target,
                status=ThreadStatus.OPEN,
                resolved_at=None,
                reopened_at=self.now,
                tier=tier,
                paged_at=None,
                details={**target.details, "hash": None},
            )
            held = True
            broadcast = tier.rank >= Tier.P1.rank
            rise = False
        else:
            group = next(iter(f.groups), "")
            held = f.key == "tests" and f.rule != "W" and self._holds_group(target, group)
            rise = tier.rank > target.tier.rank
            if rise or tier is Tier.P0:
                broadcast = True
            elif f.key == "tests":
                broadcast = not held
            else:
                broadcast = f.rule == "I"
        mention = tier is Tier.P0 and target.paged_at is None
        target = self._member(target, ep, f, tier if how == "reopen" else max_tier(target.tier, tier))
        if mention:
            target = replace(target, paged_at=self.now)
        self._put_thread(target)
        message = self._short(f, tier, mention=mention)
        if how == "reopen":
            message = replace(message, title=f"reopened: {message.title}")
        self._reply(target, message, broadcast=broadcast)
        return ep

    def _rise(self, thread: ThreadRow, ep: EpisodeRow, f: Finding) -> None:
        tier = f.tier
        assert tier is not None
        if tier.rank > thread.tier.rank:
            mention = tier is Tier.P0 and thread.paged_at is None
            thread = self._member(thread, ep, f, tier)
            if mention:
                thread = replace(thread, paged_at=self.now)
            self._put_thread(thread)
            self._reply(thread, self._short(f, tier, mention=mention), broadcast=True)
        elif tier is Tier.P0:
            thread = self._member(thread, ep, f, thread.tier)
            self._put_thread(thread)
            self._reply(thread, self._short(f, tier), broadcast=True)
        elif thread.thread_key == "tests":
            thread = self._member(thread, ep, f, thread.tier)
            self._put_thread(thread)
            self._reply(thread, self._short(f, tier))
        else:
            self._put_thread(self._member(thread, ep, f, thread.tier))

    def _member(self, thread: ThreadRow, ep: EpisodeRow, f: Finding, tier: Tier) -> ThreadRow:
        members = dict(thread.members)
        members[ep.episode_uid] = {"rule": f.rule, "subject": f.subject}
        d = dict(thread.details)
        if f.rule == "W":
            d["wide"] = True
            d["wgroups"] = sorted(set(d.get("wgroups", [])) | set(f.groups))[:500]
        elif f.key == "tests":
            d["groups"] = sorted(set(d.get("groups", [])) | set(f.groups))[:200]
            d["last_join"] = self.now.isoformat()
            d.setdefault("pool", f.pool)
        elif f.rule == "K":
            d["groups"] = sorted(set(d.get("groups", [])) | set(f.groups))[:200]
        return replace(
            thread,
            members=members,
            details=d,
            tier=tier,
            peak_tier=max_tier(thread.peak_tier, tier),
        )

    def _post_new(self, ep: EpisodeRow, f: Finding, key: str) -> None:
        tier = f.tier
        assert tier is not None
        uid = self._new_uid(key, f.subject)
        thread = ThreadRow(
            thread_uid=uid,
            thread_key=key,
            subject=f.subject,
            status=ThreadStatus.OPEN,
            tier=tier,
            peak_tier=tier,
            opened_at=self.now,
            root_delivery_id=root_delivery_id(uid),
            root_mode="live" if self.live else "shadow",
            cls=f.cls,
            paged_at=self.now if tier is Tier.P0 else None,
            details={"pool": f.pool} if key == "tests" else {},
        )
        thread = self._member(thread, ep, f, tier)
        lines = list(f.lines)
        others = self._others(key, uid)
        if others:
            lines.append(others)
        earlier = self._earlier(key)
        if earlier:
            lines.append(earlier)
        message = Message(
            title=f.title,
            tier=tier,
            lines=tuple(lines),
            mention=Mention.GROUP if tier is Tier.P0 else Mention.NONE,
        )
        thread = replace(thread, details={**thread.details, "hash": _hash(replace(message, mention=Mention.NONE))})
        self._put_thread(thread)
        self.actions.append(Post(thread.root_delivery_id, f"rocm:{uid}", message))
        self._last_uid = uid

    def _others(self, key: str, uid: str) -> Line | None:
        base = key.split("/", 1)[0]
        others = [
            t
            for t in self.threads.values()
            if t.thread_uid != uid
            and t.status is ThreadStatus.OPEN
            and t.thread_key.split("/", 1)[0] == base
        ]
        if not others:
            return None
        # Each by what its root says, not by its key.
        return text(
            "Other open threads: "
            + "; ".join(
                f"{_clipped(self._root_message(t).title)} ({t.tier.value}, since {hhmm(t.opened_at)})" for t in others[:5]
            )
        )

    def _earlier(self, key: str) -> Line | None:
        if "/" not in key and key != "hub":
            return None
        old = [
            t
            for t in self.threads.values()
            if t.thread_key == key and t.status is ThreadStatus.RESOLVED
        ]
        if not old:
            return None
        last = max(old, key=lambda t: t.opened_at)
        return text(f"Earlier thread of this kind: opened {hhmm(last.opened_at)}, resolved {hhmm(last.resolved_at)}")

    def _short(self, f: Finding, tier: Tier, *, mention: bool = False) -> Message:
        return Message(
            title=f.title,
            tier=tier,
            lines=tuple(f.lines[:_REPLY_LINES]),
            mention=Mention.GROUP if mention else Mention.NONE,
        )

    def _ensure_live_root(self, thread: ThreadRow) -> ThreadRow:
        """A thread born in shadow gets a live root on its next change."""
        if not self.live or thread.root_mode == "live":
            return thread
        generation = int(thread.details.get("generation", 0)) + 1
        root = root_delivery_id(thread.thread_uid, generation)
        message = self._root_message(thread)
        message = replace(
            message,
            lines=(text(f"(open since {hhmm(thread.opened_at)})"), *message.lines),
        )
        thread = replace(
            thread,
            root_delivery_id=root,
            root_mode="live",
            details={**thread.details, "generation": generation, "hash": _hash(message)},
        )
        self._put_thread(thread)
        self.actions.append(Post(root, f"rocm:{thread.thread_uid}", message))
        return thread

    def _reply(self, thread: ThreadRow, message: Message, *, broadcast: bool = False) -> None:
        thread = self._ensure_live_root(self.threads.get(thread.thread_uid, thread))
        seq = thread.reply_seq + 1
        thread = replace(thread, reply_seq=seq)
        self._put_thread(thread)
        self.actions.append(
            Reply(
                reply_delivery_id(thread.thread_uid, seq),
                f"rocm:{thread.thread_uid}",
                thread.root_delivery_id,
                message,
                broadcast=broadcast,
            )
        )

    def _edit(self, thread: ThreadRow, message: Message) -> None:
        seq = thread.edit_seq + 1
        thread = replace(
            thread, edit_seq=seq, details={**thread.details, "hash": _hash(message)}
        )
        self._put_thread(thread)
        self.actions.append(
            Edit(
                edit_delivery_id(thread.thread_uid, seq),
                f"rocm:{thread.thread_uid}",
                thread.root_delivery_id,
                message,
            )
        )

    # ------------------------------------------------------------------
    # Lifecycle: root edits and resolves
    # ------------------------------------------------------------------

    def _members(self, thread: ThreadRow) -> list[EpisodeRow]:
        return [self.episodes[uid] for uid in thread.members if uid in self.episodes]

    def _root_message(self, thread: ThreadRow, *, resolved: bool = False) -> Message:
        members = self._members(thread)
        live = [e for e in members if e.status == "open"] or members
        lead = max(live, key=lambda e: (_rank(e.tier), e.last_evidence_at), default=None)
        if lead is None:
            return Message(title=thread.subject, tier=thread.tier, resolved=resolved)
        lines: list[Line] = list(lines_from(lead.details.get("lines")))
        for e in sorted(members, key=lambda e: e.started_at):
            if e is lead:
                continue
            state = "ended" if e.status != "open" else (e.tier.value if e.tier else "open")
            lines.append(text(f"Also: {e.details.get('title', e.subject)} ({state})"))
            if len(lines) > 40:
                break
        return Message(
            title=str(lead.details.get("title", thread.subject)),
            tier=thread.peak_tier if resolved else thread.tier,
            lines=tuple(lines[: 40 + _ROOT_MEMBER_LINES]),
            resolved=resolved,
        )

    def _lifecycle(self) -> None:
        for uid in sorted(self.threads):
            thread = self.threads[uid]
            if thread.status is not ThreadStatus.OPEN:
                continue
            members = self._members(thread)
            if not members and thread.members:
                # Its episodes ended more than a day ago (no good evaluation
                # since): nothing in the thread holds.
                self._resolve(thread, members, thread.opened_at)
                continue
            if members and all(e.status != "open" for e in members):
                last = max(e.ended_at or e.last_evidence_at for e in members)
                if self.now - last >= self.p.quiet:
                    self._resolve(thread, members, last)
                    continue
            if uid in self._touched:
                message = self._root_message(thread)
                if _hash(message) != thread.details.get("hash") and (
                    thread.root_mode == ("live" if self.live else "shadow")
                ):
                    self._edit(thread, message)

    def _resolve(self, thread: ThreadRow, members: list[EpisodeRow], last: datetime) -> None:
        reason = next(
            (e.details.get("end_reason") for e in sorted(members, key=lambda e: e.ended_at or e.started_at, reverse=True)),
            None,
        )
        duration = self.now - (thread.reopened_at or thread.opened_at)
        hours, rest = divmod(int(duration.total_seconds() // 60), 60)
        summary = f"Resolved after {hours} h {rest} min; peak {thread.peak_tier.value}" + (
            f"; ended: {reason}" if reason else ""
        )
        resolved = replace(thread, status=ThreadStatus.RESOLVED, resolved_at=self.now)
        self._put_thread(resolved)
        if self.live and thread.root_mode != "live":
            return
        message = self._root_message(resolved, resolved=True)
        message = replace(message, title=f"resolved: {message.title}", lines=(text(summary), *message.lines))
        self._edit(resolved, message)
        self._reply(self.threads[thread.thread_uid], Message(title=summary, tier=None, resolved=True))

    # ------------------------------------------------------------------
    # Daily message
    # ------------------------------------------------------------------

    def day_line(self, line_id: str, line: Line, *, update: bool = False) -> None:
        """Offer a P2 line. An `update` rewrites a posted line and is
        dropped once the day that holds it is no longer loaded."""
        self._day_offers.append((line_id, line, update))

    def _write_day(self, row: DayMessageRow, summary: dict[str, Any], *, new: bool = False) -> None:
        message = self._day_message(row.day, list(row.lines), summary)
        ref = f"rocm:day:{row.day.isoformat()}"
        promote = self.live and row.root_mode == "shadow"
        if promote:
            row = replace(row, root_mode="live", root_delivery_id=day_root_delivery_id(row.day, 1))
        if new or promote:
            self.actions.append(Post(row.root_delivery_id, ref, message))
        else:
            row = replace(row, edit_seq=row.edit_seq + 1)
            self.actions.append(Edit(day_edit_delivery_id(row.day, row.edit_seq), ref, row.root_delivery_id, message))
        self.days[row.day] = replace(row, summary=summary)
        self._days_changed.add(row.day)

    def _home(self, line_id: str) -> date | None:
        """The loaded day (today or yesterday) whose message has the line:
        a line id offered again on either day is not posted again."""
        for day in sorted(self.days, reverse=True):
            if line_id in (self.days[day].summary or {}).get("ids", ()):
                return day
        return None

    def _flush_day(self) -> None:
        today = self.now.date()
        start = datetime(today.year, today.month, today.day, tzinfo=self.now.tzinfo)
        due = self.now >= start + self.p.day_post
        work: dict[date, tuple[list[Line], dict[str, Any]]] = {}

        def working(day: date) -> tuple[list[Line], dict[str, Any]]:
            """A day's lines and summary, copied once for this flush."""
            if day not in work:
                row = self.days.get(day)
                work[day] = (list(row.lines) if row else [], dict(row.summary or {}) if row else {})
            return work[day]

        changed: set[date] = set()
        offered: set[str] = set()
        for line_id, line, update in self._day_offers:
            if line_id in offered:
                continue
            offered.add(line_id)
            home = self._home(line_id)
            if home is None and update:
                # Posted on a day no longer loaded: not posted again today.
                continue
            if home is None:
                lines, summary = working(today)
                summary["ids"] = [*summary.get("ids", []), line_id]
                summary["at"] = {**summary.get("at", {}), line_id: len(lines)}
                lines.append(_stamped(f"{self.now:%H:%M}", line))
                changed.add(today)
                continue
            # Posted already: rewrite it in place when its text changed; the
            # time it was first written stays.
            lines, summary = working(home)
            index = summary.get("at", {}).get(line_id)
            if not isinstance(index, int) or not 0 <= index < len(lines):
                continue
            stamp, old = _split_stamp(lines[index])
            if lines_json([old]) != lines_json([line]):
                lines[index] = _stamped(stamp, line)
                changed.add(home)
        for day in sorted(changed - {today}):
            lines, summary = work[day]
            self._write_day(replace(self.days[day], lines=tuple(lines)), summary)
        row = self.days.get(today)
        lines, summary = working(today)
        need_summary = due and "yesterday" not in summary
        if need_summary:
            summary["yesterday"] = self._yesterday(today)
        promote = self.live and row is not None and row.root_mode == "shadow"
        if today not in changed and not need_summary and not promote:
            return
        summary["ids"] = list(summary.get("ids", []))[-DAY_IDS_KEPT:]
        summary["at"] = {k: v for k, v in summary.get("at", {}).items() if k in set(summary["ids"])}
        if row is None:
            row = DayMessageRow(
                day=today,
                root_delivery_id=day_root_delivery_id(today),
                root_mode="live" if self.live else "shadow",
            )
            self._write_day(replace(row, lines=tuple(lines)), summary, new=True)
        else:
            self._write_day(replace(row, lines=tuple(lines)), summary)

    def _yesterday(self, today: date) -> dict[str, Any]:
        day = today - timedelta(days=1)
        opened = [t for t in self.threads.values() if t.opened_at.date() == day]
        prior = self.days.get(day)
        return {
            "day": day.isoformat(),
            "threads": len(opened),
            "p1": sum(1 for t in opened if t.peak_tier is Tier.P1),
            "p0": sum(1 for t in opened if t.peak_tier is Tier.P0),
            "pages": sum(1 for t in self.threads.values() if t.paged_at is not None and t.paged_at.date() == day),
            "lines": len(prior.lines) if prior else 0,
        }

    def _day_message(self, today: date, lines: list[Line], summary: dict[str, Any]) -> Message:
        body: list[Line] = []
        y = summary.get("yesterday")
        if isinstance(y, dict):
            body.append(
                text(
                    f"Yesterday ({y.get('day')}): {plural(int(y.get('threads', 0)), 'new thread')}"
                    f" ({y.get('p0', 0)} P0, {y.get('p1', 0)} P1), {plural(int(y.get('pages', 0)), 'page')},"
                    f" {_p2_lines(y.get('lines', 0))}. Monitor ok."
                )
            )
        # The newest lines that fit; the count of the others leads them.
        shown: list[Line] = []
        size = 0
        for line in reversed(lines[-DAY_LINES_SHOWN:]):
            size += len(render_line(line)) + 1
            if shown and size > DAY_BODY_LIMIT:
                break
            shown.append(line)
        if len(shown) < len(lines):
            body.append(text(f"{len(lines) - len(shown)} earlier lines are not shown; the newest {len(shown)} are."))
        body += reversed(shown)
        if not lines:
            body.append(text("No P2 lines yet."))
        return Message(title=f"daily message {today.isoformat()}: {_p2_lines(len(lines))}", tier=None, lines=tuple(body))

    # ------------------------------------------------------------------

    def rows(self) -> tuple[list[ThreadRow], list[EpisodeRow], list[DayMessageRow]]:
        return (
            [self.threads[uid] for uid in sorted(self._threads_changed)],
            [self.episodes[uid] for uid in sorted(self._episodes_changed)],
            [self.days[d] for d in sorted(self._days_changed)],
        )


def max_tier(a: Tier, b: Tier) -> Tier:
    return a if a.rank >= b.rank else b
