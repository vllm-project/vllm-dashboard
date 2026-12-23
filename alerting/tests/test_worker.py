"""Worker entry-point behavior."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from alerting import worker
from alerting.commands import ScheduledCommand
from alerting.ports import Clock, DeliveryMode
from alerting.runtime import DispatchResult, ProcessResult, ProcessStatus


class RecordingRuntime:
    def __init__(self) -> None:
        self.commands: list[ScheduledCommand] = []
        self.dispatches = 0

    def process_command(self, command: ScheduledCommand) -> ProcessResult:
        self.commands.append(command)
        return ProcessResult(command.idempotency_key, ProcessStatus.COMPLETED)

    def dispatch_due_notifications(self) -> DispatchResult:
        self.dispatches += 1
        return DispatchResult(delivered=1)


def test_timer_worker_dispatches_notifications_after_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = RecordingRuntime()
    observed_modes: list[DeliveryMode] = []

    def recording_runtime(
        consumer: str,
        clock: Clock,
        delivery_mode: DeliveryMode,
    ) -> RecordingRuntime:
        observed_modes.append(delivery_mode)
        return runtime

    monkeypatch.delenv("ALERTING_DELIVERY_MODE", raising=False)
    monkeypatch.setattr(worker, "_runtime", recording_runtime)
    monkeypatch.setattr(
        worker.SystemClock,
        "now",
        lambda self: datetime(2026, 8, 27, 19, 0, tzinfo=timezone.utc),
    )

    assert worker.main(["fast-ci"]) == 0
    assert [command.command_type for command in runtime.commands] == ["fast_ci_scan"]
    assert runtime.dispatches == 1
    assert observed_modes == [DeliveryMode.SHADOW]


def test_timer_worker_uses_explicit_live_delivery_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = RecordingRuntime()
    observed_modes: list[DeliveryMode] = []

    def recording_runtime(
        consumer: str,
        clock: Clock,
        delivery_mode: DeliveryMode,
    ) -> RecordingRuntime:
        observed_modes.append(delivery_mode)
        return runtime

    monkeypatch.setenv("ALERTING_DELIVERY_MODE", "live")
    monkeypatch.setattr(worker, "_runtime", recording_runtime)

    assert worker.main(["full-ci-analyze"]) == 0
    assert observed_modes == [DeliveryMode.LIVE]


def test_main_ci_timer_uses_its_lifecycle_reconciliation_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = RecordingRuntime()
    monkeypatch.setattr(worker, "_runtime", lambda *args: runtime)

    assert worker.main(["main-ci"]) == 0
    assert [command.command_type for command in runtime.commands] == [
        "main_ci_reconcile"
    ]


def test_main_ci_analysis_timer_uses_its_sidecar_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = RecordingRuntime()
    monkeypatch.setattr(worker, "_runtime", lambda *args: runtime)

    assert worker.main(["main-ci-analyze"]) == 0
    assert [command.command_type for command in runtime.commands] == ["main_ci_analyze"]


def test_main_ci_backstop_timer_uses_its_sweep_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = RecordingRuntime()
    monkeypatch.setattr(worker, "_runtime", lambda *args: runtime)

    assert worker.main(["main-ci-backstop"]) == 0
    assert [command.command_type for command in runtime.commands] == [
        "main_ci_backstop"
    ]


def test_infra_timer_uses_its_scan_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = RecordingRuntime()
    monkeypatch.setattr(worker, "_runtime", lambda *args: runtime)

    assert worker.main(["infra"]) == 0
    assert [command.command_type for command in runtime.commands] == ["infra_scan"]


def test_daily_summary_timer_uses_its_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = RecordingRuntime()
    monkeypatch.setattr(worker, "_runtime", lambda *args: runtime)

    assert worker.main(["daily-summary"]) == 0
    assert [command.command_type for command in runtime.commands] == [
        "daily_summary"
    ]


@pytest.mark.parametrize(
    ("summary", "expected"), [(None, "UOPS"), ("C0CHANNEL", "C0CHANNEL")]
)
def test_daily_summary_goes_to_the_failure_dm_unless_a_destination_is_set(
    monkeypatch: pytest.MonkeyPatch, summary: str | None, expected: str
) -> None:
    captured: dict[str, object] = {}

    def fake_build(**kwargs: object) -> RecordingRuntime:
        captured.update(kwargs)
        return RecordingRuntime()

    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/alerting")
    monkeypatch.setenv("ALERTING_FAILURE_SLACK_DESTINATION", "UOPS")
    if summary is None:
        monkeypatch.delenv("SLACK_CI_INFRA_ALERT_CHANNEL", raising=False)
    else:
        monkeypatch.setenv("SLACK_CI_INFRA_ALERT_CHANNEL", summary)
    monkeypatch.setenv("QUARANTINE_LIVE_CLUSTERS", "h100, h200")
    monkeypatch.setattr(worker, "build_daily_summary_runtime", fake_build)

    worker._runtime("daily-summary", worker.SystemClock(), DeliveryMode.SHADOW)

    assert captured["destination"] == expected
    assert captured["delivery_mode"] is DeliveryMode.SHADOW
    assert captured["quarantine_live_clusters"] == frozenset({"h100", "h200"})


def test_infra_runtime_passes_kubeconfigs_and_delivery_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_build(**kwargs: object) -> RecordingRuntime:
        captured.update(kwargs)
        return RecordingRuntime()

    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/alerting")
    monkeypatch.setenv("GPU_REPORTER_KUBECONFIG_H100", "/run/alerting/h100.conf")
    monkeypatch.setenv("GPU_REPORTER_KUBECONFIG_DGX", "/run/alerting/dgx.conf")
    monkeypatch.setenv("BUILDKITE_TOKEN", "bk-token")
    monkeypatch.setenv("ALERTING_FAILURE_SLACK_DESTINATION", "UOPS")
    monkeypatch.setattr(worker, "build_infra_runtime", fake_build)

    worker._runtime("infra", worker.SystemClock(), DeliveryMode.SHADOW)

    assert captured["operator_destination"] == "UOPS"
    assert captured["kubeconfigs"] == [
        "/run/alerting/h100.conf",
        "/run/alerting/dgx.conf",
    ]
    assert captured["delivery_mode"] is DeliveryMode.SHADOW
    assert captured["buildkite_token"] == "bk-token"


def test_infra_runtime_skips_kubectl_sources_without_kubeconfigs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_build(**kwargs: object) -> RecordingRuntime:
        captured.update(kwargs)
        return RecordingRuntime()

    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/alerting")
    monkeypatch.delenv("GPU_REPORTER_KUBECONFIG_H100", raising=False)
    monkeypatch.delenv("GPU_REPORTER_KUBECONFIG_DGX", raising=False)
    monkeypatch.delenv("BUILDKITE_TOKEN", raising=False)
    monkeypatch.setattr(worker, "build_infra_runtime", fake_build)

    worker._runtime("infra", worker.SystemClock(), DeliveryMode.SHADOW)

    # No kubectl sources: the worker's egress SG cannot reach the cluster
    # API servers, so kubeconfigs are optional and unset means "skip".
    assert captured["kubeconfigs"] == []
    # Likewise the job-failure trigger: no token, no trigger.
    assert captured["buildkite_token"] is None


def _set_analysis_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/alerting")
    monkeypatch.setenv("BUILDKITE_TOKEN", "bk-token")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    monkeypatch.setenv("KIMI_API_KEY", "kimi-key")
    monkeypatch.setenv("KIMI_BASE_URL", "https://shared.kimi.example/v1")
    monkeypatch.setenv("ALERTING_CHECKPOINT_BUCKET", "checkpoint-bucket")


def _capture_main_ci_analysis_kwargs(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, object]:
    captured: dict[str, object] = {}

    def fake_build(**kwargs: object) -> RecordingRuntime:
        captured.update(kwargs)
        return RecordingRuntime()

    monkeypatch.setattr(worker, "build_main_ci_analysis_runtime", fake_build)
    return captured


def _capture_full_ci_analysis_kwargs(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, object]:
    captured: dict[str, object] = {}

    def fake_build(**kwargs: object) -> RecordingRuntime:
        captured.update(kwargs)
        return RecordingRuntime()

    monkeypatch.setattr(worker, "build_full_ci_analysis_runtime", fake_build)
    return captured


def test_main_ci_analysis_defaults_to_high_effort_and_ten_minute_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_analysis_environment(monkeypatch)
    for name in (
        "KIMI_MAIN_CI_REASONING_EFFORT",
        "KIMI_MAIN_CI_TIMEOUT_SECONDS",
        "KIMI_TIMEOUT_SECONDS",
        "KIMI_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KIMI_FULL_CI_API_KEY", "full-ci-kimi-key")
    monkeypatch.setenv("KIMI_FULL_CI_BASE_URL", "https://full-ci.kimi.example/v1")
    monkeypatch.setenv("KIMI_FULL_CI_MODEL", "moonshotai/Kimi-K3.1")
    # The shared worker env must not leak into the Main CI analyzer.
    monkeypatch.setenv("KIMI_REASONING_EFFORT", "high")
    captured = _capture_main_ci_analysis_kwargs(monkeypatch)

    worker._runtime("main-ci-analyze", worker.SystemClock(), DeliveryMode.SHADOW)

    assert captured["kimi_reasoning_effort"] == "high"
    assert captured["kimi_timeout_seconds"] == 600
    assert captured["kimi_api_key"] == "kimi-key"
    assert captured["kimi_base_url"] == "https://shared.kimi.example/v1"
    assert captured["kimi_model"] == "moonshotai/Kimi-K3"


def test_main_ci_analysis_honors_dedicated_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_analysis_environment(monkeypatch)
    monkeypatch.setenv("KIMI_MAIN_CI_REASONING_EFFORT", "low")
    monkeypatch.setenv("KIMI_MAIN_CI_TIMEOUT_SECONDS", "300")
    captured = _capture_main_ci_analysis_kwargs(monkeypatch)

    worker._runtime("main-ci-analyze", worker.SystemClock(), DeliveryMode.SHADOW)

    assert captured["kimi_reasoning_effort"] == "low"
    assert captured["kimi_timeout_seconds"] == 300


@pytest.mark.parametrize(
    "missing_name",
    ["KIMI_FULL_CI_API_KEY", "KIMI_FULL_CI_BASE_URL", "KIMI_FULL_CI_MODEL"],
)
def test_full_ci_analysis_requires_its_dedicated_connection(
    monkeypatch: pytest.MonkeyPatch, missing_name: str
) -> None:
    _set_analysis_environment(monkeypatch)
    monkeypatch.setenv("KIMI_FULL_CI_API_KEY", "full-ci-kimi-key")
    monkeypatch.setenv("KIMI_FULL_CI_BASE_URL", "https://full-ci.kimi.example/v1")
    monkeypatch.setenv("KIMI_FULL_CI_MODEL", "moonshotai/Kimi-K3.1")
    monkeypatch.delenv(missing_name)

    with pytest.raises(RuntimeError, match=missing_name):
        worker._runtime("full-ci-analyze", worker.SystemClock(), DeliveryMode.SHADOW)


def test_full_ci_analysis_uses_dedicated_connection_and_shared_budget_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_analysis_environment(monkeypatch)
    monkeypatch.setenv("KIMI_FULL_CI_API_KEY", "full-ci-kimi-key")
    monkeypatch.setenv("KIMI_FULL_CI_BASE_URL", "https://full-ci.kimi.example/v1")
    monkeypatch.setenv("KIMI_FULL_CI_MODEL", "moonshotai/Kimi-K3.1")
    monkeypatch.setenv("KIMI_MODEL", "moonshotai/Kimi-K3")
    monkeypatch.delenv("KIMI_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("KIMI_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("KIMI_MAX_TURNS", raising=False)
    # Main-CI-specific overrides must not affect the Full CI analyzer.
    monkeypatch.setenv("KIMI_MAIN_CI_REASONING_EFFORT", "low")
    monkeypatch.setenv("KIMI_MAIN_CI_TIMEOUT_SECONDS", "300")
    captured = _capture_full_ci_analysis_kwargs(monkeypatch)

    worker._runtime("full-ci-analyze", worker.SystemClock(), DeliveryMode.SHADOW)

    assert captured["kimi_api_key"] == "full-ci-kimi-key"
    assert captured["kimi_base_url"] == "https://full-ci.kimi.example/v1"
    assert captured["kimi_model"] == "moonshotai/Kimi-K3.1"
    assert captured["kimi_reasoning_effort"] == "low"
    assert captured["kimi_timeout_seconds"] == 3600
    assert captured["kimi_max_turns"] == 200

    monkeypatch.setenv("KIMI_FULL_CI_BASE_URL", "https://override.kimi.example/v1")
    monkeypatch.setenv("KIMI_FULL_CI_MODEL", "full-ci-model")
    monkeypatch.setenv("KIMI_REASONING_EFFORT", "high")
    monkeypatch.setenv("KIMI_TIMEOUT_SECONDS", "900")
    monkeypatch.setenv("KIMI_MAX_TURNS", "500")
    captured.clear()

    worker._runtime("full-ci-analyze", worker.SystemClock(), DeliveryMode.SHADOW)

    assert captured["kimi_base_url"] == "https://override.kimi.example/v1"
    assert captured["kimi_model"] == "full-ci-model"
    assert captured["kimi_reasoning_effort"] == "high"
    assert captured["kimi_timeout_seconds"] == 900
    assert captured["kimi_max_turns"] == 500


class FailingRuntime(RecordingRuntime):
    def process_command(self, command: ScheduledCommand) -> ProcessResult:
        self.commands.append(command)
        return ProcessResult(
            command.idempotency_key, ProcessStatus.FAILED, error="HTTP 401: Bad credentials"
        )


def _fixed_worker(
    monkeypatch: pytest.MonkeyPatch, runtime: RecordingRuntime, tmp_path: Path
) -> None:
    monkeypatch.setattr(worker, "_runtime", lambda *_: runtime)
    monkeypatch.setattr(worker, "FAILURE_DIR", tmp_path / "failures")
    monkeypatch.setattr(
        worker.SystemClock,
        "now",
        lambda self: datetime(2026, 9, 28, 9, 43, tzinfo=timezone.utc),
    )


def test_failed_run_leaves_its_error_for_the_slack_notifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The failure DM said only "exit 1" because nothing carried the error."""
    _fixed_worker(monkeypatch, FailingRuntime(), tmp_path)
    monkeypatch.setenv("INVOCATION_ID", "abc123")

    assert worker.main(["full-ci-analyze"]) == 1

    run, error = (tmp_path / "failures" / "abc123").read_text().splitlines()
    assert run == "full_ci_analyze:2026-09-28T09:43:00.000000+00:00"
    assert error == "HTTP 401: Bad credentials"


def test_crash_outside_the_handler_is_recorded_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def broken(*_: object) -> RecordingRuntime:
        raise RuntimeError("required environment variable is missing: DATABASE_URL")

    _fixed_worker(monkeypatch, RecordingRuntime(), tmp_path)
    monkeypatch.setattr(worker, "_runtime", broken)
    monkeypatch.setenv("INVOCATION_ID", "abc123")

    with pytest.raises(RuntimeError):
        worker.main(["infra"])

    assert (tmp_path / "failures" / "abc123").read_text() == (
        "infra\nRuntimeError: required environment variable is missing: DATABASE_URL\n"
    )


def test_successful_or_unsupervised_runs_leave_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fixed_worker(monkeypatch, RecordingRuntime(), tmp_path)
    monkeypatch.setenv("INVOCATION_ID", "abc123")
    assert worker.main(["fast-ci"]) == 0

    _fixed_worker(monkeypatch, FailingRuntime(), tmp_path)
    monkeypatch.delenv("INVOCATION_ID")
    assert worker.main(["fast-ci"]) == 1

    assert not (tmp_path / "failures").exists()


def test_quarantine_live_clusters_are_read_and_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUARANTINE_MODE", raising=False)
    monkeypatch.delenv("QUARANTINE_LIVE_CLUSTERS", raising=False)
    assert worker._quarantine_live_clusters() == frozenset()
    monkeypatch.setenv("QUARANTINE_LIVE_CLUSTERS", " h100 ,,b200")
    assert worker._quarantine_live_clusters() == frozenset({"h100", "b200"})
    monkeypatch.setenv("QUARANTINE_LIVE_CLUSTERS", "h100,a100")
    with pytest.raises(RuntimeError) as unknown:
        worker._quarantine_live_clusters()
    assert str(unknown.value) == "QUARANTINE_LIVE_CLUSTERS has unknown clusters: ['a100']"


def test_the_old_worker_wide_switch_is_refused_but_dry_run_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("QUARANTINE_LIVE_CLUSTERS", raising=False)
    monkeypatch.setenv("QUARANTINE_MODE", "dry_run")
    assert worker._quarantine_live_clusters() == frozenset()
    monkeypatch.setenv("QUARANTINE_MODE", "live")
    with pytest.raises(RuntimeError) as refused:
        worker._quarantine_live_clusters()
    assert str(refused.value) == (
        "QUARANTINE_MODE is replaced by QUARANTINE_LIVE_CLUSTERS, e.g. 'h100'"
    )


@pytest.mark.parametrize(
    "missing",
    ["CLICKHOUSE_URL", "CLICKHOUSE_READ_USER", "CLICKHOUSE_READ_PASSWORD"],
)
def test_fast_ci_requires_clickhouse_read_credentials(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    for name in ("CLICKHOUSE_URL", "CLICKHOUSE_READ_USER", "CLICKHOUSE_READ_PASSWORD"):
        monkeypatch.setenv(name, "configured")
    monkeypatch.delenv(missing)

    with pytest.raises(RuntimeError, match=missing):
        worker._runtime("fast-ci", worker.SystemClock(), DeliveryMode.SHADOW)


def test_rocm_timer_uses_its_evaluation_command(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = RecordingRuntime()
    monkeypatch.setattr(worker, "_runtime", lambda *args: runtime)

    assert worker.main(["rocm"]) == 0
    assert [command.command_type for command in runtime.commands] == ["rocm_evaluate"]


@pytest.mark.parametrize(
    ("mode", "channel", "live"),
    [
        (DeliveryMode.LIVE, "C0ROCM", True),
        (DeliveryMode.SHADOW, "C0ROCM", False),
        (DeliveryMode.LIVE, None, True),
    ],
)
def test_rocm_runtime_reads_its_channel_owner_and_mode(
    monkeypatch: pytest.MonkeyPatch, mode: DeliveryMode, channel: str | None, live: bool
) -> None:
    """The channel defaults to #rocm-ci-alerts and the variable overrides it;
    the monitor's owner defaults to the maintainers group."""
    captured: dict[str, object] = {}

    def fake_build(**kwargs: object) -> RecordingRuntime:
        captured.update(kwargs)
        return RecordingRuntime()

    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/alerting")
    monkeypatch.setenv("BUILDKITE_TOKEN", "bk-token")
    for name in ("CLICKHOUSE_URL", "CLICKHOUSE_READ_USER", "CLICKHOUSE_READ_PASSWORD"):
        monkeypatch.setenv(name, "configured")
    if channel is None:
        monkeypatch.delenv("SLACK_CI_ROCM_ALERT_CHANNEL", raising=False)
    else:
        monkeypatch.setenv("SLACK_CI_ROCM_ALERT_CHANNEL", channel)
    monkeypatch.delenv("SLACK_CI_ROCM_OWNER", raising=False)
    monkeypatch.setenv("SLACK_CI_ROCM_PAGE_GROUP", "S0ROCMCI")
    monkeypatch.setattr(worker, "build_rocm_runtime", fake_build)

    worker._runtime("rocm", worker.SystemClock(), mode)

    assert captured["channel"] == (channel or "C0CRPQ4L7FW")
    assert captured["owner"] == "S0ROCMCI"
    assert captured["group"] == "S0ROCMCI"
    assert captured["live"] is live
    assert captured["buildkite_token"] == "bk-token"


@pytest.mark.parametrize(
    "missing",
    ["BUILDKITE_TOKEN", "CLICKHOUSE_URL", "CLICKHOUSE_READ_USER", "CLICKHOUSE_READ_PASSWORD"],
)
def test_rocm_requires_buildkite_and_clickhouse_credentials(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    for name in (
        "BUILDKITE_TOKEN",
        "CLICKHOUSE_URL",
        "CLICKHOUSE_READ_USER",
        "CLICKHOUSE_READ_PASSWORD",
    ):
        monkeypatch.setenv(name, "configured")
    monkeypatch.delenv(missing)

    with pytest.raises(RuntimeError, match=missing):
        worker._runtime("rocm", worker.SystemClock(), DeliveryMode.SHADOW)
