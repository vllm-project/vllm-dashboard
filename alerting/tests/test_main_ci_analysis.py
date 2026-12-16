"""Main CI analysis sidecar behavior through the scheduled-command seam."""

from __future__ import annotations

import http.client
import io
import json
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from alerting.analyzer import AnalyzerError, PullRequestRef
from alerting.commands import ScheduledCommand
from alerting.main_ci import MainCIJobObservation
from alerting.main_ci_analysis import (
    ACTION_CHAR_LIMIT,
    ANALYSES_PER_TICK,
    JOB_LOG_BYTE_LIMIT,
    SUMMARY_CHAR_LIMIT,
    BuildkiteJobLogClient,
    BuildkiteStackErrorClient,
    MainCIAnalysisHandler,
    MainCIAnalysisTarget,
    MainCIJobAnalysis,
    read_analysis,
)
from alerting.memory import (
    FixedClock,
    InMemoryAutomationExecutionStore,
    InMemoryMainCIAnalysisStore,
    InMemoryMainCIStore,
    InMemoryOutboxStore,
    RecordingSlackPort,
)
from alerting.ports import DeliveryMode
from alerting.runtime import AlertingRuntime, ProcessStatus

START = datetime(2026, 8, 29, 10, 0, tzinfo=timezone.utc)

VALID_PAYLOAD: dict[str, Any] = {
    "classification": "infra",
    "confidence": "high",
    "summary": "The runner lost its GPU agent before the test binary started.",
    "evidence_urls": ["https://buildkite.com/vllm/ci/builds/101#job-2"],
    "recommended_action": "Re-run the job on a fresh agent.",
    "suspected_fix_prs": [
        {
            "url": "https://github.com/vllm-project/vllm/pull/123",
            "number": 123,
            "title": "Guard against agent loss",
        }
    ],
}


def observation(
    *,
    build_number: int,
    state: str,
    minutes: int,
    job_name: str = "GPU correctness",
) -> MainCIJobObservation:
    job_id = f"job-{build_number}-{state}"
    return MainCIJobObservation(
        job_key=f"step:gpu-test|name:{job_name}",
        job_id=job_id,
        job_name=job_name,
        job_url=f"https://buildkite.com/vllm/ci/builds/{build_number}#{job_id}",
        state=state,
        finished_at=START + timedelta(minutes=minutes),
        build_id=f"build-{build_number}",
        build_number=build_number,
        build_url=f"https://buildkite.com/vllm/ci/builds/{build_number}",
        commit_sha=f"commit-{build_number}",
    )


class FixtureLogs:
    def __init__(self, text: str = "log tail with the error") -> None:
        self.text = text
        self.calls: list[tuple[int, str]] = []

    def job_log_text(self, *, build_number: int, job_id: str) -> str:
        self.calls.append((build_number, job_id))
        return self.text


class FixtureStackErrors:
    def __init__(self, detail: str | None = "pod stayed Pending") -> None:
        self.detail = detail
        self.fail = False
        self.calls: list[tuple[int, str]] = []

    def stack_error_detail(self, *, build_number: int, job_id: str) -> str | None:
        self.calls.append((build_number, job_id))
        if self.fail:
            raise AnalyzerError("scripted job list failure")
        return self.detail


class FixtureGitHub:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.token_expires_at: datetime | None = None

    def pull_for_commit(self, commit_sha: str) -> PullRequestRef | None:
        self.calls.append(commit_sha)
        return PullRequestRef(
            number=123,
            url="https://github.com/vllm-project/vllm/pull/123",
            title="Guard against agent loss",
        )

    def find_merged_revert(self, pr_number: int) -> PullRequestRef | None:
        return None


class FixtureRunner:
    """Records each invocation and writes a scripted analysis.json."""

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.payload = VALID_PAYLOAD if payload is None else payload
        self.runs: list[dict[str, Any]] = []
        self._failures = 0

    def fail_next(self, count: int = 1) -> None:
        self._failures += count

    def run(self, working_dir: Path, *, instructions: str, prompt: str) -> None:
        if self._failures > 0:
            self._failures -= 1
            raise AnalyzerError("scripted runner failure")
        context = json.loads((working_dir / "context.json").read_text())
        self.runs.append(
            {
                "context": context,
                "log": (working_dir / "job_log.txt").read_text(),
                "instructions": instructions,
                "prompt": prompt,
            }
        )
        if self.payload is not None:
            (working_dir / "analysis.json").write_text(json.dumps(self.payload))


def seed_alert(
    store: InMemoryMainCIStore,
    executions: InMemoryAutomationExecutionStore,
    *,
    build_number: int = 101,
    state: str = "failed",
    minutes: int = 1,
    job_name: str = "GPU correctness",
) -> None:
    command = ScheduledCommand(
        command_type="main_ci_reconcile",
        target_time=START + timedelta(minutes=minutes + 1),
    )
    executions.claim(
        command,
        now=START,
        lease_until=START + timedelta(minutes=30),
    )
    store.commit_main_ci_scan(
        command=command,
        observations=[
            observation(
                build_number=build_number,
                state=state,
                minutes=minutes,
                job_name=job_name,
            )
        ],
        scanned_through=START + timedelta(minutes=minutes + 1),
        now=START,
        delivery_mode=DeliveryMode.SHADOW,
    )


def fixture() -> tuple[
    AlertingRuntime,
    InMemoryAutomationExecutionStore,
    InMemoryMainCIStore,
    InMemoryMainCIAnalysisStore,
    FixtureLogs,
    FixtureRunner,
]:
    clock = FixedClock(START)
    executions = InMemoryAutomationExecutionStore()
    main_ci = InMemoryMainCIStore(executions=executions, outbox=InMemoryOutboxStore())
    store = InMemoryMainCIAnalysisStore(main_ci=main_ci)
    logs = FixtureLogs()
    runner = FixtureRunner()
    runtime = AlertingRuntime(
        executions=executions,
        outbox=InMemoryOutboxStore(),
        slack=RecordingSlackPort(),
        clock=clock,
        handlers={
            "main_ci_analyze": MainCIAnalysisHandler(
                store=store,
                logs=logs,
                github=FixtureGitHub(),
                runner=runner,
                clock=clock,
                model_version="moonshotai/Kimi-K3",
            )
        },
    )
    return runtime, executions, main_ci, store, logs, runner


def analyze(runtime: AlertingRuntime, target: datetime = START) -> None:
    result = runtime.process_command(
        ScheduledCommand(command_type="main_ci_analyze", target_time=target)
    )
    assert result.status is ProcessStatus.COMPLETED


def test_open_alert_is_analyzed_and_the_sidecar_row_is_stored() -> None:
    runtime, executions, main_ci, store, logs, runner = fixture()
    seed_alert(main_ci, executions)

    analyze(runtime)

    assert logs.calls == [(101, "job-101-failed")]
    assert len(runner.runs) == 1
    run = runner.runs[0]
    assert "CI triage analyst" in run["instructions"]
    assert "job-101-failed" in run["prompt"]
    assert run["context"]["failure"]["buildkite_job_id"] == "job-101-failed"
    assert run["context"]["pull_request"]["number"] == 123
    assert run["log"] == "log tail with the error"
    (analysis,) = store.analyses()
    assert analysis.alert_id == 1
    assert analysis.analyzed_failure_job_id == "job-101-failed"
    assert analysis.classification == "infra"
    assert analysis.model_version == "moonshotai/Kimi-K3"


def stack_error_fixture(
    log_text: str,
) -> tuple[
    AlertingRuntime,
    InMemoryMainCIAnalysisStore,
    FixtureStackErrors,
    FixtureRunner,
]:
    clock = FixedClock(START)
    executions = InMemoryAutomationExecutionStore()
    main_ci = InMemoryMainCIStore(executions=executions, outbox=InMemoryOutboxStore())
    store = InMemoryMainCIAnalysisStore(main_ci=main_ci)
    stack_errors = FixtureStackErrors()
    runner = FixtureRunner()
    runtime = AlertingRuntime(
        executions=executions,
        outbox=InMemoryOutboxStore(),
        slack=RecordingSlackPort(),
        clock=clock,
        handlers={
            "main_ci_analyze": MainCIAnalysisHandler(
                store=store,
                logs=FixtureLogs(log_text),
                stack_errors=stack_errors,
                github=FixtureGitHub(),
                runner=runner,
                clock=clock,
                model_version="moonshotai/Kimi-K3",
            )
        },
    )
    seed_alert(main_ci, executions)
    return runtime, store, stack_errors, runner


def test_job_with_no_log_gets_the_stack_error_detail_in_its_context() -> None:
    runtime, store, stack_errors, runner = stack_error_fixture("\n")

    analyze(runtime)

    assert stack_errors.calls == [(101, "job-101-failed")]
    failure = runner.runs[0]["context"]["failure"]
    assert failure["stack_error_detail"] == "pod stayed Pending"
    assert len(store.analyses()) == 1


def test_job_with_a_log_is_not_looked_up_for_a_stack_error() -> None:
    runtime, _, stack_errors, runner = stack_error_fixture("log tail with the error")

    analyze(runtime)

    assert stack_errors.calls == []
    assert "stack_error_detail" not in runner.runs[0]["context"]["failure"]


def test_failed_stack_error_lookup_still_analyzes_the_alert() -> None:
    runtime, store, stack_errors, runner = stack_error_fixture("")
    stack_errors.fail = True

    analyze(runtime)

    assert "stack_error_detail" not in runner.runs[0]["context"]["failure"]
    assert len(store.analyses()) == 1


def test_current_analysis_is_not_recomputed() -> None:
    runtime, executions, main_ci, store, _, runner = fixture()
    seed_alert(main_ci, executions)

    analyze(runtime)
    analyze(runtime, START + timedelta(minutes=10))

    assert len(runner.runs) == 1
    assert len(store.analyses()) == 1


def test_newer_failure_marks_the_alert_pending_for_reanalysis() -> None:
    runtime, executions, main_ci, store, _, runner = fixture()
    seed_alert(main_ci, executions)
    analyze(runtime)

    seed_alert(main_ci, executions, build_number=102, minutes=6)
    analyze(runtime, START + timedelta(minutes=10))

    assert len(runner.runs) == 2
    (analysis,) = store.analyses()
    assert analysis.analyzed_failure_job_id == "job-102-failed"


def test_resolved_alerts_are_not_analyzed() -> None:
    runtime, executions, main_ci, store, _, runner = fixture()
    seed_alert(main_ci, executions)
    seed_alert(main_ci, executions, build_number=102, state="passed", minutes=6)

    analyze(runtime)

    assert runner.runs == []
    assert store.analyses() == []


def test_invalid_model_output_leaves_the_previous_analysis_authoritative() -> None:
    runtime, executions, main_ci, store, _, runner = fixture()
    seed_alert(main_ci, executions)
    analyze(runtime)
    assert len(store.analyses()) == 1

    seed_alert(main_ci, executions, build_number=102, minutes=6)
    runner.payload = {"classification": "definitely-broken"}
    analyze(runtime, START + timedelta(minutes=10))

    (analysis,) = store.analyses()
    assert analysis.analyzed_failure_job_id == "job-101-failed"


def test_runner_failure_skips_the_alert_without_failing_the_tick() -> None:
    runtime, executions, main_ci, store, _, runner = fixture()
    seed_alert(main_ci, executions)
    seed_alert(
        main_ci,
        executions,
        build_number=103,
        minutes=6,
        job_name="AMD correctness",
    )
    runner.fail_next()

    analyze(runtime)

    # The newest failure is analyzed first and scripted to fail; the older
    # open alert is still analyzed in the same tick.
    assert len(runner.runs) == 1
    (analysis,) = store.analyses()
    assert analysis.analyzed_failure_job_id == "job-101-failed"


def test_per_tick_limit_bounds_the_number_of_analyses() -> None:
    runtime, executions, main_ci, _, _, runner = fixture()
    for index in range(ANALYSES_PER_TICK + 2):
        seed_alert(
            main_ci,
            executions,
            build_number=200 + index,
            minutes=index + 1,
            job_name=f"Job {index}",
        )

    analyze(runtime)

    assert len(runner.runs) == ANALYSES_PER_TICK


def test_commit_drops_an_analysis_superseded_by_a_newer_failure() -> None:
    _, executions, main_ci, store, _, _ = fixture()
    seed_alert(main_ci, executions)
    analysis = MainCIJobAnalysis(
        alert_id=1,
        analyzed_failure_job_id="job-101-failed",
        classification="infra",
        confidence="high",
        summary="summary",
        evidence_urls=(),
        recommended_action="retry",
        suspected_fix_prs=(),
        model_version="model",
    )

    seed_alert(main_ci, executions, build_number=102, minutes=6)
    store.commit_main_ci_analysis(analysis=analysis, now=START)

    assert store.analyses() == []


def _target() -> MainCIAnalysisTarget:
    return MainCIAnalysisTarget(
        alert_id=1,
        job_key="step:gpu-test|name:GPU correctness",
        job_name="GPU correctness",
        opened_at=START,
        last_failed_at=START,
        failure_count=1,
        failure_job_id="job-101-failed",
        failure_build_number=101,
        failure_build_url="https://buildkite.com/vllm/ci/builds/101",
        failure_job_url="https://example.test/job-101",
        failure_commit_sha="commit-101",
    )


def _write_payload(tmp_path: Path, payload: Any) -> Path:
    path = tmp_path / "analysis.json"
    path.write_text(json.dumps(payload))
    return path


def test_read_analysis_accepts_the_valid_schema(tmp_path: Path) -> None:
    analysis = read_analysis(
        _write_payload(tmp_path, VALID_PAYLOAD),
        target=_target(),
        model_version="model",
    )

    assert analysis.classification == "infra"
    assert analysis.confidence == "high"
    assert analysis.suspected_fix_prs[0].number == 123
    assert analysis.evidence_urls == ("https://buildkite.com/vllm/ci/builds/101#job-2",)


@pytest.mark.parametrize(
    "patch",
    [
        {"classification": "broken"},
        {"confidence": "certain"},
        {"summary": ""},
        {"evidence_urls": "not-a-list"},
        {"evidence_urls": [42]},
        {"suspected_fix_prs": [{"number": 1}]},
        {"suspected_fix_prs": [{"url": "https://x", "number": "one"}]},
    ],
)
def test_read_analysis_rejects_out_of_schema_output(
    tmp_path: Path, patch: dict[str, Any]
) -> None:
    payload = {**VALID_PAYLOAD, **patch}

    with pytest.raises(AnalyzerError):
        read_analysis(
            _write_payload(tmp_path, payload),
            target=_target(),
            model_version="model",
        )


@pytest.mark.parametrize(
    ("key", "limit"),
    [
        ("summary", SUMMARY_CHAR_LIMIT),
        ("recommended_action", ACTION_CHAR_LIMIT),
    ],
)
def test_read_analysis_truncates_over_limit_strings(
    tmp_path: Path, key: str, limit: int
) -> None:
    over_limit = "x" * (limit + 50)
    payload = {**VALID_PAYLOAD, key: over_limit}

    analysis = read_analysis(
        _write_payload(tmp_path, payload),
        target=_target(),
        model_version="model",
    )

    value = getattr(analysis, key)
    assert len(value) == limit
    assert value == "x" * (limit - 1) + "…"


def test_read_analysis_accepts_summary_up_to_the_limit(tmp_path: Path) -> None:
    payload = {**VALID_PAYLOAD, "summary": "x" * SUMMARY_CHAR_LIMIT}

    analysis = read_analysis(
        _write_payload(tmp_path, payload),
        target=_target(),
        model_version="model",
    )

    assert analysis.summary == "x" * SUMMARY_CHAR_LIMIT


QUOTED_LOG = (
    "+++ :test_tube: Command (12/25): pytest -v -s plugins_tests/test_x.py\n"
    "  FAILED plugins_tests/test_x.py::test_offline - RuntimeError: boom  \n"
    "=== 1 failed, 4 passed in 93.61s ===\n"
)


@pytest.mark.parametrize(
    "quotes",
    [
        [],
        ["FAILED plugins_tests/test_x.py::test_offline - RuntimeError: boom"],
        [
            "=== 1 failed, 4 passed in 93.61s ===",
            "  FAILED plugins_tests/test_x.py::test_offline - RuntimeError: boom",
        ],
    ],
)
def test_read_analysis_keeps_verdict_when_quotes_are_in_the_log(
    tmp_path: Path, quotes: list[str]
) -> None:
    analysis = read_analysis(
        _write_payload(tmp_path, {**VALID_PAYLOAD, "log_quotes": quotes}),
        target=_target(),
        model_version="model",
        log_text=QUOTED_LOG,
    )

    assert (analysis.classification, analysis.confidence) == ("infra", "high")


@pytest.mark.parametrize(
    "quotes",
    [
        ["AssertionError: current_platform resolved to None."],
        ["FAILED plugins_tests/test_x.py::test_offline"],
        "FAILED plugins_tests/test_x.py::test_offline - RuntimeError: boom",
        [42],
    ],
)
def test_read_analysis_downgrades_quotes_missing_from_the_log(
    tmp_path: Path, quotes: Any
) -> None:
    """A quote the log lacks (made up, or only part of a line) keeps the
    text but drops the verdict."""
    analysis = read_analysis(
        _write_payload(tmp_path, {**VALID_PAYLOAD, "log_quotes": quotes}),
        target=_target(),
        model_version="model",
        log_text=QUOTED_LOG,
    )

    assert (analysis.classification, analysis.confidence) == ("unknown", "low")
    assert analysis.summary == VALID_PAYLOAD["summary"]


def test_read_analysis_requires_the_output_file(tmp_path: Path) -> None:
    with pytest.raises(AnalyzerError, match="no analysis.json"):
        read_analysis(
            tmp_path / "analysis.json",
            target=_target(),
            model_version="model",
        )


class _RawSocket:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def makefile(self, mode: str) -> io.BytesIO:
        return io.BytesIO(self._raw)


class StreamingLogResponse(http.client.HTTPResponse):
    """A real HTTP response that fails if the client reads the whole body."""

    def read(self, amt: int | None = None) -> bytes:
        assert amt is not None and amt > 0, "log must be read in chunks"
        return super().read(amt)


def _fetch_log(
    monkeypatch: pytest.MonkeyPatch, body: bytes, *, headers: bytes | None = None
) -> str:
    if headers is None:
        headers = b"Content-Length: %d" % len(body)
    raw = b"HTTP/1.1 200 OK\r\n" + headers + b"\r\n\r\n" + body

    def urlopen(*_: Any, **__: Any) -> StreamingLogResponse:
        response = StreamingLogResponse(_RawSocket(raw))  # type: ignore[arg-type]
        response.begin()
        return response

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return BuildkiteJobLogClient(token="t").job_log_text(
        build_number=101, job_id="job-1"
    )


def test_job_log_client_returns_a_small_log_whole_without_ansi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = _fetch_log(monkeypatch, b"step 1\n\x1b[31mERROR\x1b[0m: boom\n")

    assert text == "step 1\nERROR: boom\n"


def test_job_log_client_keeps_only_the_tail_of_an_oversized_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tail = b"y" * (JOB_LOG_BYTE_LIMIT - 5) + b"ERROR"
    text = _fetch_log(monkeypatch, b"head\n" + b"x" * (3 * JOB_LOG_BYTE_LIMIT) + tail)

    assert text == tail.decode()


def test_job_log_client_tolerates_a_tail_cut_inside_a_utf8_character(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # "✓" is 3 bytes; the cut keeps only its last two.
    tail = "✓".encode()[1:] + b"z" * (JOB_LOG_BYTE_LIMIT - 2)
    text = _fetch_log(
        monkeypatch, b"head\n" + b"x" * JOB_LOG_BYTE_LIMIT + "✓".encode()[:1] + tail
    )

    assert text.endswith("z" * (JOB_LOG_BYTE_LIMIT - 2))
    assert "x" not in text


def test_job_log_client_rejects_a_log_cut_short_by_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(AnalyzerError, match="ended after 5 of 100 bytes"):
        _fetch_log(monkeypatch, b"short", headers=b"Content-Length: 100")


def test_job_log_client_rejects_a_chunked_log_cut_short_by_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(AnalyzerError, match="fetch failed"):
        _fetch_log(
            monkeypatch,
            b"64\r\nshort",
            headers=b"Transfer-Encoding: chunked",
        )


def _fetch_stack_error(
    monkeypatch: pytest.MonkeyPatch, payload: Any, *, job_id: str = "job-1"
) -> str | None:
    requests: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, **_: Any) -> io.BytesIO:
        requests.append(request)
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    detail = BuildkiteStackErrorClient().stack_error_detail(
        build_number=101, job_id=job_id
    )
    (request,) = requests
    assert request.full_url == "https://buildkite.com/vllm/ci/builds/101/data/jobs.json"
    assert request.get_header("Authorization") is None
    return detail


def test_stack_error_client_returns_the_detail_of_the_named_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "records": [
            {"id": "job-0", "stack_error_detail": "another job's reason"},
            {
                "id": "job-1",
                "stack_error_detail": "The pod has been in Pending state for "
                "3h0m0s without starting.\n",
            },
        ]
    }

    assert _fetch_stack_error(monkeypatch, payload) == (
        "The pod has been in Pending state for 3h0m0s without starting."
    )


@pytest.mark.parametrize(
    "records",
    [
        [{"id": "job-1", "stack_error_detail": None}],
        [{"id": "job-1"}],
        [{"id": "job-0", "stack_error_detail": "another job's reason"}],
        [],
    ],
)
def test_stack_error_client_returns_none_without_a_detail_for_the_job(
    monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]]
) -> None:
    assert _fetch_stack_error(monkeypatch, {"records": records}) is None


def test_stack_error_client_rejects_a_job_list_without_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(AnalyzerError, match="has no records"):
        _fetch_stack_error(monkeypatch, {"error": "not found"})
