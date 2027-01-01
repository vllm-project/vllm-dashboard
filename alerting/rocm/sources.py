"""Reads of one ROCm evaluation: Buildkite GraphQL and logs, ClickHouse.

Every read returns its data plus a `SourceHealth`; none raises into the
engine. The Buildkite token only ever travels in an Authorization header to
graphql.buildkite.com or api.buildkite.com, and no error message carries it.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, cast

from alerting.fast_ci import WarehouseQueryPort, _sql_timestamp
from alerting.rocm import config
from alerting.rocm.config import Config
from alerting.rocm.logscan import LogScanner
from alerting.rocm.model import (
    AttemptSource,
    Budget,
    BuildState,
    FollowupPlan,
    GateStats,
    JobAttempt,
    JobEvents,
    JobStart,
    JobState,
    LogRead,
    LogRequest,
    Observations,
    PassCheck,
    PassCheckRequest,
    PoolAgents,
    ReadPlan,
    RetryRule,
    RunningAgent,
    SourceHealth,
    WaitingJob,
    WaitingScan,
)
from alerting.slack import HttpResponse, HttpTransport, UrllibHttpTransport

GRAPHQL_URL = "https://graphql.buildkite.com/v1"
_LOG_URL = (
    "https://api.buildkite.com/v2/organizations/{org}/pipelines/{pipeline}"
    "/builds/{build}/jobs/{job}/log"
)
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_TRANSIENT = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_SECONDS = 10.0
_ERROR_CHARS = 300
_LOG_CHUNK_BYTES = 1 << 20

# Waiting to start: queued for an agent, reserved by the agent stack's
# Kubernetes scheduler, or handed to an agent that has not begun it.
WAITING_STATES = ("SCHEDULED", "RESERVED", "ASSIGNED", "ACCEPTED")
# Estimates, used for the budget check before a query and when a response
# carries no RateLimit-Complexity-Actual header (v2 probes measured 4 to 5
# points per enriched job, 204 per 100 waiting jobs, about 13 per job of
# events, 11 per pass check, 73 per 10 jobs of one step).
_POINTS_PER_JOB = 5
_POINTS_PER_EVENTS = 13
_POINTS_PER_WAITING_PAGE = 210
_POINTS_PASS_CHECK = 15
_POINTS_PER_BUILD = 2
_POINTS_GATE_FEED = 230
_POINTS_MAIN_GATE = 120
_POINTS_MAIN_GATE_OPEN = 60
_POINTS_MAIN_GROUP = 100
GATE_REFRESH = "refresh-rocm-base-amd"


class SourceError(Exception):
    """A read failed; the message never contains a credential."""


class BudgetExceeded(SourceError):
    """The GraphQL point budget would be exceeded; retry next evaluation."""


def _short(text: str) -> str:
    return text if len(text) <= _ERROR_CHARS else text[:_ERROR_CHARS] + "…"


# ---------------------------------------------------------------------------
# GraphQL with a point budget
# ---------------------------------------------------------------------------


class PointBudget:
    """GraphQL complexity points: a cap per evaluation and per rolling window.

    `spent` comes from the state row, so the window spans evaluations.
    """

    def __init__(self, *, spent: Budget, now: datetime, cfg: Config) -> None:
        self._now = now
        self._window = cfg.points_window
        self._per_evaluation = cfg.points_per_evaluation
        self._per_window = cfg.points_per_window
        self._entries = [
            (at, points) for at, points in spent.spent if at > now - self._window
        ]
        # Both read phases of one evaluation record at its `now`.
        self.used = sum(points for at, points in self._entries if at == now)

    def window_used(self) -> int:
        return sum(points for _, points in self._entries)

    def reserve(self, estimate: int) -> None:
        if self.used + estimate > self._per_evaluation:
            raise BudgetExceeded(
                f"GraphQL budget: {self.used} of {self._per_evaluation} points "
                "spent this evaluation"
            )
        if self.window_used() + estimate > self._per_window:
            raise BudgetExceeded(
                f"GraphQL budget: {self.window_used()} of {self._per_window} points "
                "spent in the window"
            )

    def record(self, points: int) -> None:
        self.used += points
        self._entries.append((self._now, points))

    def snapshot(self) -> Budget:
        return Budget(spent=tuple(self._entries))


class BuildkiteGraphQLClient:
    """Read-only POSTs to Buildkite's GraphQL API, within a point budget."""

    def __init__(
        self,
        *,
        token: str,
        budget: PointBudget,
        transport: HttpTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        attempts: int = 3,
    ) -> None:
        self._token = token
        self._budget = budget
        self._transport = transport or UrllibHttpTransport(timeout_seconds=60.0)
        self._sleep = sleep
        self._attempts = attempts

    @property
    def budget(self) -> PointBudget:
        return self._budget

    def query(
        self, document: str, variables: Mapping[str, Any], *, estimate: int
    ) -> dict[str, Any]:
        self._budget.reserve(estimate)
        response: HttpResponse | None = None
        for attempt in range(self._attempts):
            try:
                response = self._transport.post(
                    GRAPHQL_URL,
                    headers={
                        "Authorization": f"Bearer {self._token}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "User-Agent": "vllm-ci-alerting-rocm/1.0",
                    },
                    payload={"query": document, "variables": dict(variables)},
                )
            except (OSError, http.client.HTTPException) as exc:
                if attempt + 1 < self._attempts:
                    self._sleep(2.0)
                    continue
                raise SourceError(f"GraphQL request failed: {type(exc).__name__}") from None
            if response.status in _TRANSIENT and attempt + 1 < self._attempts:
                self._sleep(_retry_after(response.headers))
                continue
            break
        assert response is not None
        self._budget.record(_points(response.headers, estimate))
        if not 200 <= response.status < 300:
            raise SourceError(
                f"GraphQL HTTP {response.status}: "
                + _short(response.body.decode("utf-8", errors="replace"))
            )
        try:
            body = json.loads(response.body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise SourceError("GraphQL returned an invalid response") from None
        if not isinstance(body, dict):
            raise SourceError("GraphQL returned an invalid response")
        errors = body.get("errors")
        if errors:
            # A partial answer is not a complete read.
            messages = "; ".join(
                str(error.get("message", "")) if isinstance(error, dict) else str(error)
                for error in (errors if isinstance(errors, list) else [errors])
            )
            raise SourceError("GraphQL errors: " + _short(messages))
        data = body.get("data")
        if not isinstance(data, dict):
            raise SourceError("GraphQL returned no data")
        return cast(dict[str, Any], data)


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _retry_after(headers: Mapping[str, str]) -> float:
    raw = _header(headers, "retry-after")
    try:
        seconds = float(raw) if raw is not None else 2.0
    except ValueError:
        seconds = 2.0
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER_SECONDS)


def _points(headers: Mapping[str, str], estimate: int) -> int:
    raw = _header(headers, "ratelimit-complexity-actual")
    try:
        return int(raw) if raw is not None else estimate
    except ValueError:
        return estimate


# ---------------------------------------------------------------------------
# GraphQL queries
# ---------------------------------------------------------------------------

_JOB_FIELDS = """
  uuid label state passed softFailed exitStatus signalReason
  retried retriesCount retryType
  retryRules { automatic { exitStatus signalReason limit } }
  retrySource { ... on JobTypeCommand { uuid } }
  createdAt runnableAt startedAt finishedAt expiredAt
  agentQueryRules
  step { key }
  agent { name metaData }
  pipeline { slug }
  build { number branch pullRequest { id } }
"""

_GRAPHQL_STATES = {
    "RUNNING": JobState.RUNNING,
    "TIMING_OUT": JobState.RUNNING,
    "CANCELING": JobState.RUNNING,
    "TIMED_OUT": JobState.TIMED_OUT,
    "CANCELED": JobState.CANCELED,
    "SKIPPED": JobState.SKIPPED,
    "BROKEN": JobState.BROKEN,
    "EXPIRED": JobState.EXPIRED,
    "WAITING_FAILED": JobState.BROKEN,
    "BLOCKED_FAILED": JobState.BROKEN,
    "UNBLOCKED_FAILED": JobState.BROKEN,
}


def _graphql_state(state: Any, passed: Any) -> JobState:
    text = str(state or "").upper()
    if text == "FINISHED":
        return JobState.PASSED if passed is True else JobState.FAILED
    if text in _GRAPHQL_STATES:
        return _GRAPHQL_STATES[text]
    return JobState.WAITING if text else JobState.UNKNOWN


def _time(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value))
    except ValueError:
        return None


def _queue(rules: Any) -> str:
    for rule in rules or ():
        if isinstance(rule, str) and rule.startswith("queue="):
            return rule.split("=", 1)[1]
    return ""


def _node(agent: Any) -> str | None:
    if not isinstance(agent, dict):
        return None
    for item in agent.get("metaData") or ():
        if isinstance(item, str) and item.startswith("k8s:node="):
            return item.split("=", 1)[1]
    return None


def attempt_from_graphql(node: Mapping[str, Any]) -> JobAttempt | None:
    """A `JobTypeCommand` node as a `JobAttempt`; None if it is not one."""
    uuid = node.get("uuid")
    build = node.get("build")
    if not isinstance(uuid, str) or not isinstance(build, dict):
        return None
    number = _int(build.get("number"))
    if number is None:
        return None
    pipeline = node.get("pipeline")
    step = node.get("step")
    agent = node.get("agent")
    pull = build.get("pullRequest")
    rules = node.get("retryRules")
    source = node.get("retrySource")
    retry_rules: tuple[RetryRule, ...] | None = None
    if isinstance(rules, dict):
        retry_rules = tuple(
            RetryRule(
                exit_status=(
                    str(rule["exitStatus"]) if rule.get("exitStatus") is not None else None
                ),
                signal_reason=rule.get("signalReason"),
                limit=_int(rule.get("limit")),
            )
            for rule in rules.get("automatic") or ()
            if isinstance(rule, dict)
        )
    return JobAttempt(
        job_uuid=uuid,
        pipeline=(
            str(pipeline.get("slug")) if isinstance(pipeline, dict) else config.PIPELINE
        ),
        build_number=number,
        branch=str(build.get("branch") or ""),
        queue=_queue(node.get("agentQueryRules")),
        label=str(node.get("label") or ""),
        step_key=step.get("key") if isinstance(step, dict) else None,
        state=_graphql_state(node.get("state"), node.get("passed")),
        source=AttemptSource.GRAPHQL,
        soft_failed=node.get("softFailed") is True,
        exit_status=_int(node.get("exitStatus")),
        signal_reason=node.get("signalReason"),
        created_at=_time(node.get("createdAt")),
        runnable_at=_time(node.get("runnableAt")),
        started_at=_time(node.get("startedAt")),
        # An expired job has no finish time; it ended when it expired.
        finished_at=_time(node.get("finishedAt")) or _time(node.get("expiredAt")),
        retried=node.get("retried") if isinstance(node.get("retried"), bool) else None,
        retries_count=_int(node.get("retriesCount")),
        retry_type=str(node["retryType"]).lower() if node.get("retryType") else None,
        retry_source=source.get("uuid") if isinstance(source, dict) else None,
        retry_rules=retry_rules,
        pull_request=_int(pull.get("id")) if isinstance(pull, dict) else None,
        node=_node(agent),
        agent_name=agent.get("name") if isinstance(agent, dict) else None,
    )


def _check_uuid(uuid: str) -> str:
    if not _UUID.match(uuid):
        raise SourceError("not a Buildkite job uuid")
    return uuid


def fetch_jobs(
    client: BuildkiteGraphQLClient, uuids: Sequence[str], *, batch: int
) -> list[JobAttempt]:
    """Jobs by uuid, `batch` aliased lookups per request."""
    found: list[JobAttempt] = []
    for start in range(0, len(uuids), batch):
        chunk = [_check_uuid(uuid) for uuid in uuids[start : start + batch]]
        variables = {f"u{index}": uuid for index, uuid in enumerate(chunk)}
        document = (
            "query("
            + ", ".join(f"$u{index}: ID!" for index in range(len(chunk)))
            + ") {\n"
            + "\n".join(
                f"j{index}: job(uuid: $u{index}) {{ ... on JobTypeCommand {{ {_JOB_FIELDS} }} }}"
                for index in range(len(chunk))
            )
            + "\n}"
        )
        data = client.query(document, variables, estimate=_POINTS_PER_JOB * len(chunk) + 5)
        for index in range(len(chunk)):
            node = data.get(f"j{index}")
            if isinstance(node, dict):
                attempt = attempt_from_graphql(node)
                if attempt is not None:
                    found.append(attempt)
    return found


_GATE_FEED = """
query($slug: ID!, $steps: [String!], $first: Int!) {
  pipeline(slug: $slug) {
    jobs(first: $first, type: [COMMAND], step: {key: $steps}, order: RECENTLY_CREATED) {
      edges { node { ... on JobTypeCommand { %s } } }
    }
  }
}
""" % _JOB_FIELDS


def fetch_gate_jobs(client: BuildkiteGraphQLClient, *, first: int = 30) -> list[JobAttempt]:
    """The newest jobs of the gate steps on every branch."""
    data = client.query(
        _GATE_FEED,
        {
            "slug": f"{config.ORGANIZATION}/{config.PIPELINE}",
            "steps": list(config.GATE_STEPS),
            "first": first,
        },
        estimate=_POINTS_GATE_FEED,
    )
    pipeline = data.get("pipeline")
    if not isinstance(pipeline, dict):
        raise SourceError("GraphQL returned no pipeline")
    return _edges(pipeline.get("jobs"))


_MAIN_GATE = """
query($slug: ID!, $steps: [String!], $first: Int!) {
  pipeline(slug: $slug) {
    newest: builds(first: $first, branch: ["main"]) {
      edges { node { jobs(first: 4, type: [COMMAND], step: {key: $steps}) {
        edges { node { ... on JobTypeCommand { concurrency { group } %s } } }
      } } }
    }
  }
}
""" % _JOB_FIELDS

# When none of main's newest builds has its gate job yet (a burst of merges
# whose pipeline upload still runs), the group is taken from more builds.
_MAIN_GROUP = """
query($slug: ID!, $step: [String!], $first: Int!) {
  pipeline(slug: $slug) {
    builds(first: $first, branch: ["main"]) {
      edges { node { jobs(first: 1, type: [COMMAND], step: {key: $step}) {
        edges { node { ... on JobTypeCommand { concurrency { group } } } }
      } } }
    }
  }
}
"""

# Every state of a job that has not finished.
_OPEN_JOB_STATES = (
    "PENDING", "WAITING", "BLOCKED", "UNBLOCKED", "LIMITING", "LIMITED",
    "PLATFORM_LIMITING", "PLATFORM_LIMITED", "RESERVED", "SCHEDULED",
    "ASSIGNED", "ACCEPTED", "RUNNING", "CANCELING", "TIMING_OUT",
)

_MAIN_GATE_OPEN = """
query($slug: ID!, $steps: [String!], $groups: [String!], $states: [JobStates!], $open: Int!) {
  pipeline(slug: $slug) {
    jobs(last: $open, type: [COMMAND], step: {key: $steps}, concurrency: {group: $groups},
         state: $states, order: RECENTLY_CREATED) {
      edges { node { ... on JobTypeCommand { %s } } }
    }
  }
}
""" % _JOB_FIELDS


def _main_group(client: BuildkiteGraphQLClient, slug: str, builds: int) -> set[str]:
    data = client.query(
        _MAIN_GROUP,
        {"slug": slug, "step": [GATE_REFRESH], "first": builds},
        estimate=_POINTS_MAIN_GROUP,
    )
    pipeline = data.get("pipeline")
    connection = pipeline.get("builds") if isinstance(pipeline, dict) else None
    if not isinstance(connection, dict):
        raise SourceError("GraphQL returned no main builds")
    groups: set[str] = set()
    for edge in connection.get("edges") or ():
        node = edge.get("node") if isinstance(edge, dict) else None
        jobs = node.get("jobs") if isinstance(node, dict) else None
        for job_edge in (jobs.get("edges") if isinstance(jobs, dict) else None) or ():
            job = job_edge.get("node") if isinstance(job_edge, dict) else None
            concurrency = job.get("concurrency") if isinstance(job, dict) else None
            group = concurrency.get("group") if isinstance(concurrency, dict) else None
            if isinstance(group, str) and group:
                groups.add(group)
    return groups


def fetch_main_gate_jobs(
    client: BuildkiteGraphQLClient,
    *,
    builds: int = 4,
    unfinished: int = 50,
    group_builds: int = 20,
) -> list[JobAttempt]:
    """The gate jobs of main's newest builds, and every unfinished gate job
    of main's concurrency group (the oldest `unfinished` of them).

    Main runs its gate step one build at a time (one concurrency group), so
    while a stack rebuild runs or a gate job waits, later main builds queue
    behind it, earlier main builds keep running their tests, and pull
    requests flood the newest-jobs feed. Rules H and S need that job for
    hours, so it is read by its own state, not by its build's. When main's
    newest builds show no group, it is taken from its `group_builds` newest
    builds; with none there, the read fails (SourceError)."""
    slug = f"{config.ORGANIZATION}/{config.PIPELINE}"
    data = client.query(
        _MAIN_GATE,
        {"slug": slug, "steps": list(config.GATE_STEPS), "first": builds},
        estimate=_POINTS_MAIN_GATE,
    )
    pipeline = data.get("pipeline")
    connection = pipeline.get("newest") if isinstance(pipeline, dict) else None
    if not isinstance(connection, dict):
        raise SourceError("GraphQL returned no main builds")
    out: dict[str, JobAttempt] = {}
    groups: set[str] = set()
    for edge in connection.get("edges") or ():
        node = edge.get("node") if isinstance(edge, dict) else None
        if not isinstance(node, dict):
            continue
        jobs = node.get("jobs")
        out.update({a.job_uuid: a for a in _edges(jobs)})
        for job_edge in (jobs.get("edges") if isinstance(jobs, dict) else None) or ():
            job = job_edge.get("node") if isinstance(job_edge, dict) else None
            if not isinstance(job, dict) or (job.get("step") or {}).get("key") != GATE_REFRESH:
                continue
            concurrency = job.get("concurrency")
            group = concurrency.get("group") if isinstance(concurrency, dict) else None
            if isinstance(group, str) and group:
                groups.add(group)
    if not groups:
        groups = _main_group(client, slug, group_builds)
    if not groups:
        # Without the group the held and running gate jobs cannot be read:
        # an incomplete read must not look like "nothing is held".
        raise SourceError(f"no gate job with a concurrency group on main's {group_builds} newest builds")
    data = client.query(
        _MAIN_GATE_OPEN,
        {
            "slug": slug,
            "steps": list(config.GATE_STEPS),
            "groups": sorted(groups),
            "states": list(_OPEN_JOB_STATES),
            "open": unfinished,
        },
        estimate=_POINTS_MAIN_GATE_OPEN,
    )
    pipeline = data.get("pipeline")
    if not isinstance(pipeline, dict):
        raise SourceError("GraphQL returned no pipeline")
    out.update(
        {a.job_uuid: a for a in _edges(pipeline.get("jobs")) if config.is_main(a.branch)}
    )
    return list(out.values())


def _edges(connection: Any) -> list[JobAttempt]:
    if not isinstance(connection, dict):
        raise SourceError("GraphQL returned no job connection")
    attempts = []
    for edge in connection.get("edges") or ():
        node = edge.get("node") if isinstance(edge, dict) else None
        if isinstance(node, dict):
            attempt = attempt_from_graphql(node)
            if attempt is not None:
                attempts.append(attempt)
    return attempts


_WAITING = """
query($rules: [String!], $states: [JobStates!], $first: Int!, $after: String) {
  organization(slug: "%s") {
    jobs(first: $first, after: $after, type: [COMMAND], state: $states, agentQueryRules: $rules) {
      pageInfo { hasNextPage endCursor }
      edges { node { ... on JobTypeCommand {
        uuid label state createdAt runnableAt agentQueryRules
        step { key }
        pipeline { slug }
        build { number branch }
      } } }
    }
  }
}
""" % config.ORGANIZATION


def fetch_waiting(
    client: BuildkiteGraphQLClient, queue: str, *, now: datetime, cfg: Config
) -> WaitingScan:
    """The jobs of every pipeline waiting to start on one queue."""
    jobs: list[WaitingJob] = []
    after: str | None = None
    for _ in range(cfg.waiting_max_pages):
        data = client.query(
            _WAITING,
            {
                "rules": [f"queue={queue}"],
                "states": list(WAITING_STATES),
                "first": cfg.waiting_page_size,
                "after": after,
            },
            estimate=_POINTS_PER_WAITING_PAGE,
        )
        organization = data.get("organization")
        connection = organization.get("jobs") if isinstance(organization, dict) else None
        if not isinstance(connection, dict):
            raise SourceError("GraphQL returned no waiting jobs")
        for edge in connection.get("edges") or ():
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict) or not isinstance(node.get("uuid"), str):
                continue
            raw_build = node.get("build")
            build: dict[str, Any] = raw_build if isinstance(raw_build, dict) else {}
            pipeline = node.get("pipeline")
            step = node.get("step")
            number = _int(build.get("number"))
            jobs.append(
                WaitingJob(
                    job_uuid=node["uuid"],
                    pipeline=(
                        str(pipeline.get("slug")) if isinstance(pipeline, dict) else ""
                    ),
                    queue=_queue(node.get("agentQueryRules")) or queue,
                    state=str(node.get("state") or ""),
                    build_number=number if number is not None else 0,
                    branch=str(build.get("branch") or ""),
                    step_key=step.get("key") if isinstance(step, dict) else None,
                    label=str(node.get("label") or ""),
                    created_at=_time(node.get("createdAt")),
                    runnable_at=_time(node.get("runnableAt")),
                )
            )
        page = connection.get("pageInfo")
        if not isinstance(page, dict) or not page.get("hasNextPage"):
            return WaitingScan(queue=queue, scanned_at=now, jobs=tuple(jobs), complete=True)
        after = page.get("endCursor")
    return WaitingScan(queue=queue, scanned_at=now, jobs=tuple(jobs), complete=False)


def fetch_events(client: BuildkiteGraphQLClient, uuids: Sequence[str]) -> list[JobEvents]:
    """Agent-stack event texts of jobs that never started."""
    found: list[JobEvents] = []
    for start in range(0, len(uuids), 6):
        chunk = [_check_uuid(uuid) for uuid in uuids[start : start + 6]]
        document = (
            "query("
            + ", ".join(f"$u{index}: ID!" for index in range(len(chunk)))
            + ") {\n"
            + "\n".join(
                f"j{index}: job(uuid: $u{index}) {{ ... on JobTypeCommand {{ uuid "
                "events(last: 12) { edges { node { __typename "
                "... on JobEventStackError { errorDetail } "
                "... on JobEventStackNotification { message } } } } } }"
                for index in range(len(chunk))
            )
            + "\n}"
        )
        data = client.query(
            document,
            {f"u{index}": uuid for index, uuid in enumerate(chunk)},
            estimate=_POINTS_PER_EVENTS * len(chunk) + 2,
        )
        for index, uuid in enumerate(chunk):
            node = data.get(f"j{index}")
            if not isinstance(node, dict):
                continue
            texts: list[str] = []
            events = node.get("events")
            for edge in (events.get("edges") if isinstance(events, dict) else None) or ():
                event = edge.get("node") if isinstance(edge, dict) else None
                if not isinstance(event, dict):
                    continue
                text = event.get("errorDetail") or event.get("message")
                if isinstance(text, str) and text.strip():
                    texts.append(text.replace("\x00", "").strip()[:2000])
            found.append(JobEvents(job_uuid=uuid, texts=tuple(texts)))
    return found


_PASS_CHECK = """
query($slug: ID!, $steps: [String!]) {
  build(slug: $slug) {
    jobs(first: 100, type: [COMMAND], step: {key: $steps}) {
      edges { node { ... on JobTypeCommand { %s } } }
    }
  }
}
""" % _JOB_FIELDS


def fetch_pass_check(
    client: BuildkiteGraphQLClient, request: PassCheckRequest
) -> PassCheck:
    """Every job (latest attempts and their retries) of steps on one build."""
    data = client.query(
        _PASS_CHECK,
        {
            "slug": f"{config.ORGANIZATION}/{config.PIPELINE}/{int(request.build_number)}",
            "steps": list(request.step_keys),
        },
        estimate=_POINTS_PASS_CHECK,
    )
    build = data.get("build")
    if not isinstance(build, dict):
        raise SourceError("GraphQL returned no build")
    return PassCheck(
        build_number=request.build_number,
        step_keys=request.step_keys,
        jobs=tuple(_edges(build.get("jobs"))),
    )


_FINISHED_BUILD_STATES = frozenset({"PASSED", "FAILED", "CANCELED", "SKIPPED", "NOT_RUN"})


def fetch_build_states(client: BuildkiteGraphQLClient, numbers: Sequence[int]) -> list[BuildState]:
    """The state of `ci` builds, and when they finished or were canceled."""
    if not numbers:
        return []
    chosen = [int(n) for n in numbers]
    document = (
        "query {\n"
        + "\n".join(
            f'b{index}: build(slug: "{config.ORGANIZATION}/{config.PIPELINE}/{number}")'
            " { number state finishedAt canceledAt }"
            for index, number in enumerate(chosen)
        )
        + "\n}"
    )
    data = client.query(document, {}, estimate=_POINTS_PER_BUILD * len(chosen) + 1)
    out = []
    for index, number in enumerate(chosen):
        node = data.get(f"b{index}")
        if not isinstance(node, dict):
            continue
        state = str(node.get("state") or "").upper()
        ended = _time(node.get("finishedAt")) or _time(node.get("canceledAt"))
        out.append(
            BuildState(
                build_number=number,
                state=state,
                finished_at=ended if state in _FINISHED_BUILD_STATES else None,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Job logs (REST), streamed
# ---------------------------------------------------------------------------

UrlOpen = Callable[[urllib.request.Request, float], Any]


def _default_urlopen(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.urlopen(request, timeout=timeout)


class BuildkiteLogReader:
    """Streams one job's log through `LogScanner`; never holds it whole."""

    def __init__(
        self,
        *,
        token: str,
        urlopen: UrlOpen = _default_urlopen,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._token = token
        self._urlopen = urlopen
        self._timeout = timeout_seconds

    def read(
        self,
        request: LogRequest,
        *,
        max_bytes: int,
        keep: Sequence[re.Pattern[str]] = (),
    ) -> LogRead:
        try:
            url = _LOG_URL.format(
                org=config.ORGANIZATION,
                pipeline=config.PIPELINE,
                build=int(request.build_number),
                job=_check_uuid(request.job_uuid),
            )
            http_request = urllib.request.Request(
                url,
                headers={"Accept": "text/plain", "User-Agent": "vllm-ci-alerting-rocm/1.0"},
            )
            # A redirect to storage must not carry the Buildkite credential.
            http_request.add_unredirected_header("Authorization", f"Bearer {self._token}")
            scanner = LogScanner(keep=keep)
            with self._urlopen(http_request, self._timeout) as response:
                expected = response.headers.get("Content-Length")
                if expected is not None and int(expected) > max_bytes:
                    raise SourceError(f"log is {expected} bytes, over the {max_bytes} cap")
                while chunk := response.read(_LOG_CHUNK_BYTES):
                    scanner.feed(chunk)
                    if scanner.bytes_read > max_bytes:
                        raise SourceError(f"log is over the {max_bytes} byte cap")
            # A dropped connection can end a sized read quietly: a short read
            # is a failed read, never an empty log.
            if expected is not None and scanner.bytes_read != int(expected):
                raise SourceError(
                    f"log ended after {scanner.bytes_read} of {expected} bytes"
                )
            return LogRead(
                job_uuid=request.job_uuid,
                build_number=request.build_number,
                ok=True,
                excerpt=scanner.excerpt(),
                bytes_read=scanner.bytes_read,
            )
        except urllib.error.HTTPError as exc:
            error = f"log HTTP {exc.code}"
        except SourceError as exc:
            error = str(exc)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            error = f"log read failed: {type(exc).__name__}"
        return LogRead(
            job_uuid=request.job_uuid,
            build_number=request.build_number,
            ok=False,
            error=error,
        )


# ---------------------------------------------------------------------------
# ClickHouse: OTel job spans and the Fivetran Buildkite tables
# ---------------------------------------------------------------------------


def _attr(key: str) -> str:
    return f"nullIf(JSONExtractRaw(span_attributes, '{key}'), '')"


def _attr_text(key: str) -> str:
    return f"nullIf(JSONExtractString(span_attributes, '{key}'), '')"


_PERF_QUEUES_SQL = ", ".join(f"'{queue}'" for queue in config.PERF_QUEUES)
_PERF_RULES_SQL = ", ".join(f"'queue={queue}'" for queue in config.PERF_QUEUES)

# Job spans of `ci` on ROCm queues and of perf-eval on its queues (every
# outcome), plus spans of any pipeline on those GPU queues (their starts, for
# rule S per pool). The start bound prunes the table; the receive bound is
# the cursor.
OTEL_ATTEMPTS_SQL = f"""
SELECT
  job_id, step_key, job_label, build_number, pipeline_slug, agent_queue,
  agent_name, job_state, job_passed, job_soft_failed, job_exit_status,
  start_time, end_time, received_at,
  {_attr_text('buildkite.build.branch')} AS branch,
  {_attr('buildkite.job.retries_count')} AS retries_count,
  {_attr_text('buildkite.job.retry_source.job_id')} AS retry_source
FROM ci.otel_spans
WHERE span_name = 'buildkite.job'
  AND job_type = 'script'
  AND organization_slug = '{config.ORGANIZATION}'
  AND start_time >= {{start_from:DateTime64(6, 'UTC')}}
  AND received_at > {{received_after:DateTime64(6, 'UTC')}}
  AND (agent_queue = '{config.GATE_QUEUE}' OR startsWith(agent_queue, 'amd_')
       OR agent_queue IN ({_PERF_QUEUES_SQL}))
ORDER BY received_at DESC
LIMIT 1 BY trace_id, span_id
"""

OTEL_GATE_STATS_SQL = f"""
SELECT
  count() AS passes,
  quantileExact(0.5)(duration_ms) / 1000 AS median_seconds,
  quantileExact(0.95)(duration_ms) / 1000 AS p95_seconds,
  max(duration_ms) / 1000 AS longest_seconds
FROM (
  SELECT duration_ms, job_passed
  FROM ci.otel_spans
  WHERE span_name = 'buildkite.job'
    AND pipeline_slug = '{config.PIPELINE}'
    AND step_key = {{step_key:String}}
    AND start_time >= {{start_from:DateTime64(6, 'UTC')}}
  ORDER BY received_at DESC
  LIMIT 1 BY trace_id, span_id
)
WHERE job_passed = 'true'
"""

# Jobs that never started have no span; Fivetran lists them 5 to 25 minutes
# late. Exit status and signal reason come from GraphQL enrichment. Builds of
# `ci` (pipeline name `CI`) and of perf-eval (name `perf-eval`), which
# `perf` tells apart.
FIVETRAN_NEVER_STARTED_SQL = f"""
SELECT
  j.id AS job_id, j.name AS label, j.state AS state, j.soft_failed AS soft_failed,
  j.runnable_at AS runnable_at, j.finished_at AS finished_at,
  b.number AS build_number, b.branch AS branch, b.perf AS perf, q.queue AS queue
FROM buildkite.build_job AS j FINAL
INNER JOIN (
  SELECT id, number, branch,
    pipeline_id IN (SELECT id FROM buildkite.pipeline FINAL WHERE name = '{config.PERF_PIPELINE}') AS perf
  FROM buildkite.build FINAL
  WHERE NOT _fivetran_deleted
    AND pipeline_id IN (
      SELECT id FROM buildkite.pipeline FINAL WHERE name IN ('CI', '{config.PERF_PIPELINE}')
    )
    AND created_at >= {{created_from:DateTime64(6, 'UTC')}}
) AS b ON j.build_id = b.id
INNER JOIN (
  SELECT build_job_id, substring(rule, 7) AS queue
  FROM buildkite.build_job_agent_query_rule FINAL
  WHERE startsWith(rule, 'queue=amd') OR rule IN ({_PERF_RULES_SQL})
) AS q ON q.build_job_id = j.id
WHERE NOT j._fivetran_deleted
  AND j.type = 'script'
  AND j.started_at IS NULL
  AND j.state IN ('failed', 'timed_out', 'expired')
  AND j.finished_at > {{finished_after:DateTime64(6, 'UTC')}}
"""

_OTEL_STATES = {
    "timed_out": JobState.TIMED_OUT,
    "canceled": JobState.CANCELED,
}
_FIVETRAN_STATES = {
    "failed": JobState.FAILED,
    "timed_out": JobState.TIMED_OUT,
    "expired": JobState.EXPIRED,
}


def _row_time(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    text = str(value).replace("Z", "+00:00").replace(" ", "T", 1)
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _truthy(value: Any) -> bool:
    return str(value or "").lower() in {"1", "true"}


@dataclass(frozen=True)
class OtelRead:
    attempts: tuple[JobAttempt, ...]
    starts: tuple[JobStart, ...]
    newest_received: datetime | None
    newest_finished: datetime | None


def fetch_otel(
    warehouse: WarehouseQueryPort, *, received_after: datetime, start_from: datetime
) -> OtelRead:
    """ROCm job spans of `ci` and perf-eval's spans on its queues received
    after the cursor (passes, failures and cancels), and the starts of every
    pipeline's jobs on GPU queues. `newest_finished` is ci's alone: it
    decides whether the evaluation's data is fresh."""
    rows = warehouse.query(
        OTEL_ATTEMPTS_SQL,
        {
            "received_after": _sql_timestamp(received_after),
            "start_from": _sql_timestamp(start_from),
        },
    )
    attempts: list[JobAttempt] = []
    starts: list[JobStart] = []
    newest_received: datetime | None = None
    newest_finished: datetime | None = None
    for row in rows:
        received = _row_time(row.get("received_at"))
        if received is not None and (newest_received is None or received > newest_received):
            newest_received = received
        queue = str(row.get("agent_queue") or "")
        pipeline = str(row.get("pipeline_slug") or "")
        started = _row_time(row.get("start_time"))
        if started is not None and config.is_gpu_queue(queue):
            starts.append(
                JobStart(
                    queue=queue,
                    pipeline=pipeline,
                    started_at=started,
                    job_uuid=str(row.get("job_id") or "") or None,
                )
            )
        number = _int(row.get("build_number"))
        perf = config.in_perf_scope(pipeline=pipeline, queue=queue)
        if (pipeline != config.PIPELINE and not perf) or number is None or not row.get("job_id"):
            continue
        state_text = str(row.get("job_state") or "")
        if state_text == "finished":
            state = JobState.PASSED if _truthy(row.get("job_passed")) else JobState.FAILED
        else:
            state = _OTEL_STATES.get(state_text, JobState.UNKNOWN)
        finished = _row_time(row.get("end_time"))
        if not perf and finished is not None and (newest_finished is None or finished > newest_finished):
            newest_finished = finished
        attempts.append(
            JobAttempt(
                job_uuid=str(row["job_id"]),
                pipeline=pipeline,
                build_number=number,
                branch=str(row.get("branch") or ""),
                queue=queue,
                label=str(row.get("job_label") or ""),
                step_key=str(row.get("step_key") or "") or None,
                state=state,
                source=AttemptSource.OTEL,
                soft_failed=_truthy(row.get("job_soft_failed")),
                exit_status=_int(row.get("job_exit_status")),
                started_at=started,
                finished_at=finished,
                retries_count=_int(row.get("retries_count")),
                retry_source=str(row.get("retry_source") or "") or None,
                agent_name=str(row.get("agent_name") or "") or None,
            )
        )
    return OtelRead(
        attempts=tuple(attempts),
        starts=tuple(starts),
        newest_received=newest_received,
        newest_finished=newest_finished,
    )


def fetch_never_started(
    warehouse: WarehouseQueryPort, *, finished_after: datetime, created_from: datetime
) -> list[JobAttempt]:
    """Fivetran's ROCm jobs of `ci`, and perf-eval's on its queues, that
    ended without starting."""
    rows = warehouse.query(
        FIVETRAN_NEVER_STARTED_SQL,
        {
            "finished_after": _sql_timestamp(finished_after),
            "created_from": _sql_timestamp(created_from),
        },
    )
    attempts = []
    for row in rows:
        number = _int(row.get("build_number"))
        queue = str(row.get("queue") or "")
        pipeline = config.PERF_PIPELINE if _truthy(row.get("perf")) else config.PIPELINE
        if number is None or not row.get("job_id") or not config.watched(pipeline=pipeline, queue=queue):
            continue
        attempts.append(
            JobAttempt(
                job_uuid=str(row["job_id"]),
                pipeline=pipeline,
                build_number=number,
                branch=str(row.get("branch") or ""),
                queue=queue,
                label=str(row.get("label") or ""),
                step_key=None,
                state=_FIVETRAN_STATES.get(str(row.get("state") or ""), JobState.UNKNOWN),
                source=AttemptSource.FIVETRAN,
                soft_failed=_truthy(row.get("soft_failed")),
                runnable_at=_row_time(row.get("runnable_at")),
                finished_at=_row_time(row.get("finished_at")),
            )
        )
    return attempts


def fetch_gate_stats(
    warehouse: WarehouseQueryPort, *, now: datetime, step_key: str
) -> GateStats:
    rows = warehouse.query(
        OTEL_GATE_STATS_SQL,
        {"step_key": step_key, "start_from": _sql_timestamp(now - timedelta(days=30))},
    )
    row = rows[0] if rows else {}

    def number(key: str) -> float | None:
        value = row.get(key)
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    passes = _int(row.get("passes")) or 0
    return GateStats(
        step_key=step_key,
        passes=passes,
        median_seconds=number("median_seconds") if passes else None,
        p95_seconds=number("p95_seconds") if passes else None,
        longest_seconds=number("longest_seconds") if passes else None,
        computed_at=now,
    )


# ---------------------------------------------------------------------------
# One evaluation's reads
# ---------------------------------------------------------------------------


class SnapshotReader(Protocol):
    """Postgres tables the dashboard's queue poll writes."""

    def pool_agents(self, *, since: datetime) -> list[PoolAgents]: ...

    def running_agents(self, *, since: datetime) -> list[RunningAgent]: ...


class LogReader(Protocol):
    def read(
        self,
        request: LogRequest,
        *,
        max_bytes: int,
        keep: Sequence[re.Pattern[str]] = (),
    ) -> LogRead: ...


class GraphQLFactory(Protocol):
    def __call__(self, budget: PointBudget) -> BuildkiteGraphQLClient: ...


class RocmSources:
    """Runs a `ReadPlan` and then a `FollowupPlan` against the real sources."""

    def __init__(
        self,
        *,
        warehouse: WarehouseQueryPort,
        graphql: GraphQLFactory,
        logs: LogReader,
        snapshots: SnapshotReader,
        cfg: Config = Config(),
        keep_patterns: Sequence[re.Pattern[str]] = (),
    ) -> None:
        self._warehouse = warehouse
        self._graphql = graphql
        self._logs = logs
        self._snapshots = snapshots
        self._cfg = cfg
        self._keep = tuple(keep_patterns)

    def gather(self, plan: ReadPlan, *, budget: Budget) -> Observations:
        """The first phase: spans, Fivetran, gate feed, waiting scans and
        agent snapshots."""
        now = plan.now
        client = self._graphql(PointBudget(spent=budget, now=now, cfg=self._cfg))
        health: list[SourceHealth] = []
        obs = Observations(now=now)

        def run(name: str, required: bool, read: Callable[[], Any]) -> Any:
            before = client.budget.used
            try:
                result = read()
            except BudgetExceeded as exc:
                health.append(
                    SourceHealth(name, ok=not required, required=required, deferred=True, error=str(exc))
                )
                return None
            except Exception as exc:  # noqa: BLE001 — a failed read is recorded, never raised
                health.append(
                    SourceHealth(
                        name,
                        ok=False,
                        required=required,
                        points=client.budget.used - before,
                        error=_short(f"{type(exc).__name__}: {exc}"),
                    )
                )
                return None
            rows = len(result) if isinstance(result, (list, tuple)) else 1
            health.append(
                SourceHealth(
                    name, ok=True, required=required, rows=rows, points=client.budget.used - before
                )
            )
            return result

        otel = run(
            "otel",
            True,
            lambda: fetch_otel(
                self._warehouse,
                received_after=plan.otel_since,
                start_from=plan.otel_since - timedelta(hours=12),
            ),
        )
        if isinstance(otel, OtelRead):
            health[-1] = replace(
                health[-1], rows=len(otel.attempts), newest_at=otel.newest_finished
            )
            obs = replace(
                obs,
                attempts=tuple(a for a in otel.attempts if a.state is not JobState.PASSED),
                passes=tuple(a for a in otel.attempts if a.state is JobState.PASSED),
                starts=otel.starts,
                otel_through=otel.newest_received,
            )
        fivetran = run(
            "fivetran",
            True,
            lambda: fetch_never_started(
                self._warehouse,
                finished_after=plan.fivetran_since,
                created_from=plan.fivetran_since - timedelta(days=2),
            ),
        )
        if isinstance(fivetran, list):
            newest = max((a.finished_at for a in fivetran if a.finished_at), default=None)
            obs = replace(
                obs,
                attempts=obs.attempts + tuple(fivetran),
                fivetran_through=newest,
            )
        gate = run("gate_feed", True, lambda: fetch_gate_jobs(client))
        main_gate = run("main_gate", True, lambda: fetch_main_gate_jobs(client))
        if isinstance(gate, list):
            jobs = {a.job_uuid: a for a in gate}
            if isinstance(main_gate, list):
                jobs.update({a.job_uuid: a for a in main_gate})
            obs = replace(obs, gate_jobs=tuple(jobs.values()))
        scans: list[WaitingScan] = []
        for queue in plan.scan_queues:
            # A perf-eval scan that fails or is deferred never makes the
            # evaluation not good: perf-eval never changes ci's alerts.
            scan = run(
                f"waiting:{queue}",
                not config.is_perf_queue(queue),
                lambda queue=queue: fetch_waiting(client, queue, now=now, cfg=self._cfg),  # type: ignore[misc]
            )
            if isinstance(scan, WaitingScan):
                scans.append(scan)
        agents = run("agents", True, lambda: self._snapshots.pool_agents(since=plan.agents_since))
        if isinstance(agents, list):
            newest_poll = max(
                (a.newest_polled_at for a in agents if a.newest_polled_at), default=None
            )
            health[-1] = replace(health[-1], newest_at=newest_poll)
            obs = replace(obs, agents=tuple(agents))
        running = run(
            "running", True, lambda: self._snapshots.running_agents(since=plan.running_since)
        )
        if isinstance(running, list):
            obs = replace(obs, running=tuple(running))
        stats: list[GateStats] = []
        if plan.gate_stats:
            for step_key in config.GATE_STEPS:
                stat = run(
                    f"gate_stats:{step_key}",
                    False,
                    lambda step_key=step_key: fetch_gate_stats(  # type: ignore[misc]
                        self._warehouse, now=now, step_key=step_key
                    ),
                )
                if isinstance(stat, GateStats):
                    stats.append(stat)
        return replace(
            obs,
            waiting=tuple(scans),
            gate_stats=tuple(stats),
            health=tuple(health),
            budget=client.budget.snapshot(),
        )

    def follow_up(self, plan: FollowupPlan, obs: Observations) -> Observations:
        """The second phase: enrichment, logs, events, pass checks."""
        now = obs.now
        client = self._graphql(PointBudget(spent=obs.budget, now=now, cfg=self._cfg))
        health = list(obs.health)
        enrichments: list[JobAttempt] = []
        pass_checks: list[PassCheck] = []
        events: list[JobEvents] = []

        def graphql_read(name: str, required: bool, read: Callable[[], None]) -> None:
            before = client.budget.used
            try:
                read()
            except BudgetExceeded as exc:
                health.append(
                    SourceHealth(name, ok=True, required=required, deferred=True, error=str(exc))
                )
                return
            except Exception as exc:  # noqa: BLE001 — a failed read is recorded, never raised
                health.append(
                    SourceHealth(
                        name,
                        ok=False,
                        required=required,
                        points=client.budget.used - before,
                        error=_short(f"{type(exc).__name__}: {exc}"),
                    )
                )
                return
            health.append(
                SourceHealth(name, ok=True, required=required, points=client.budget.used - before)
            )

        if plan.enrich:
            graphql_read(
                "enrich",
                True,
                lambda: enrichments.extend(
                    fetch_jobs(client, plan.enrich, batch=self._cfg.enrich_batch)
                ),
            )
        for request in plan.pass_checks:
            graphql_read(
                f"pass_check:{request.build_number}",
                request.required,
                lambda request=request: pass_checks.append(  # type: ignore[misc]
                    fetch_pass_check(client, request)
                ),
            )
        if plan.events:
            graphql_read(
                "events", False, lambda: events.extend(fetch_events(client, plan.events))
            )
        builds: list[BuildState] = []
        if plan.builds:
            graphql_read(
                "builds", False, lambda: builds.extend(fetch_build_states(client, plan.builds))
            )
        logs, log_health = self._read_logs(plan.logs)
        health.extend(log_health)
        gate_log = None
        if plan.gate_log is not None:
            gate_log = self._logs.read(
                plan.gate_log, max_bytes=self._cfg.log_bytes_per_job, keep=()
            )
        return replace(
            obs,
            enrichments=tuple(enrichments),
            pass_checks=tuple(pass_checks),
            events=tuple(events),
            logs=tuple(logs),
            gate_log=gate_log,
            build_states=tuple(builds),
            health=tuple(health),
            budget=client.budget.snapshot(),
        )

    def _read_logs(
        self, requests: Sequence[LogRequest]
    ) -> tuple[list[LogRead], list[SourceHealth]]:
        reads: list[LogRead] = []
        remaining = self._cfg.log_bytes_per_evaluation
        for request in requests[: self._cfg.logs_per_evaluation]:
            if remaining <= 0:
                break
            read = self._logs.read(
                request,
                max_bytes=min(self._cfg.log_bytes_per_job, remaining),
                keep=self._keep,
            )
            remaining -= read.bytes_read
            reads.append(read)
        failed = sum(1 for read in reads if not read.ok)
        health = (
            [
                SourceHealth(
                    "logs",
                    ok=failed == 0,
                    required=False,
                    rows=len(reads),
                    deferred=len(reads) < len(requests),
                    error=f"{failed} of {len(reads)} log reads failed" if failed else None,
                )
            ]
            if requests
            else []
        )
        return reads, health
