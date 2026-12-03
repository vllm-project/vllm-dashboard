"""Non-interactive entry point for timer-driven alerting consumers."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from alerting.commands import ScheduledCommand
from alerting.daily_summary import CLUSTERS
from alerting.ports import Clock, DeliveryMode
from alerting.postgres import (
    build_daily_summary_runtime,
    build_fast_ci_runtime,
    build_full_ci_analysis_runtime,
    build_full_ci_runtime,
    build_infra_runtime,
    build_main_ci_analysis_runtime,
    build_main_ci_backstop_runtime,
    build_main_ci_runtime,
    build_pr_security_runtime,
    build_selector_health_runtime,
)
from alerting.runtime import AlertingRuntime, ProcessStatus
from alerting.slack import SlackDeliveryPort

# Read by deploy/aws/bin/notify-failure; keep the two paths in step.
FAILURE_DIR = Path("/run/alerting/failures")


class SystemClock:
    """UTC wall clock used by production workers."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


def _required_environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"required environment variable is missing: {name}")
    return value


def _slack() -> SlackDeliveryPort:
    # Both alert paths post through the bot token; no webhook destinations.
    return SlackDeliveryPort(
        bot_token=os.environ.get("SLACK_BOT_TOKEN"),
        webhook_urls={},
    )


def _delivery_mode() -> DeliveryMode:
    raw = os.environ.get("ALERTING_DELIVERY_MODE", DeliveryMode.SHADOW.value)
    try:
        return DeliveryMode(raw)
    except ValueError as exc:
        raise RuntimeError("ALERTING_DELIVERY_MODE must be 'shadow' or 'live'") from exc


def _quarantine_live_clusters() -> frozenset[str]:
    """The clusters QUARANTINE_LIVE_CLUSTERS (comma-separated) puts live.

    Every other cluster stays in dry run: its quarantines are recorded and
    posted as 'would', and its actuator only logs them. Unset is all dry run.
    """
    if os.environ.get("QUARANTINE_MODE", "dry_run") != "dry_run":
        # Replaced so no pool goes live by a worker-wide switch.
        raise RuntimeError(
            "QUARANTINE_MODE is replaced by QUARANTINE_LIVE_CLUSTERS, e.g. 'h100'"
        )
    raw = os.environ.get("QUARANTINE_LIVE_CLUSTERS", "")
    clusters = frozenset(name.strip() for name in raw.split(",") if name.strip())
    unknown = clusters - set(CLUSTERS)
    if unknown:
        raise RuntimeError(
            f"QUARANTINE_LIVE_CLUSTERS has unknown clusters: {sorted(unknown)}"
        )
    return clusters


def _runtime(
    consumer: str,
    clock: Clock,
    delivery_mode: DeliveryMode,
) -> AlertingRuntime:
    database_url = _required_environment("DATABASE_URL")
    if consumer == "fast-ci":
        return build_fast_ci_runtime(
            database_url=database_url,
            clickhouse_url=_required_environment("CLICKHOUSE_URL"),
            clickhouse_user=_required_environment("CLICKHOUSE_READ_USER"),
            clickhouse_password=_required_environment("CLICKHOUSE_READ_PASSWORD"),
            slack=_slack(),
            clock=clock,
            delivery_mode=delivery_mode,
        )
    if consumer == "full-ci":
        return build_full_ci_runtime(
            database_url=database_url,
            buildkite_token=_required_environment("BUILDKITE_TOKEN"),
            slack=_slack(),
            clock=clock,
            delivery_mode=delivery_mode,
        )
    if consumer == "full-ci-analyze":
        return build_full_ci_analysis_runtime(
            database_url=database_url,
            buildkite_token=_required_environment("BUILDKITE_TOKEN"),
            github_token=_required_environment("GITHUB_TOKEN"),
            checkpoint_bucket=_required_environment("ALERTING_CHECKPOINT_BUCKET"),
            kimi_api_key=_required_environment("KIMI_FULL_CI_API_KEY"),
            kimi_base_url=_required_environment("KIMI_FULL_CI_BASE_URL"),
            kimi_model=_required_environment("KIMI_FULL_CI_MODEL"),
            kimi_timeout_seconds=int(os.environ.get("KIMI_TIMEOUT_SECONDS", "3600")),
            kimi_max_turns=int(os.environ.get("KIMI_MAX_TURNS", "200")),
            kimi_reasoning_effort=os.environ.get("KIMI_REASONING_EFFORT", "low"),
            # Full CI triage calls can legitimately think for several minutes;
            # the default 300s read timeout killed a 24-minute analysis once.
            kimi_request_timeout_seconds=float(
                os.environ.get("KIMI_REQUEST_TIMEOUT_SECONDS", "900")
            ),
            slack=_slack(),
            clock=clock,
            delivery_mode=delivery_mode,
            operator_destination=os.environ.get("ALERTING_FAILURE_SLACK_DESTINATION"),
        )
    if consumer == "main-ci":
        return build_main_ci_runtime(
            database_url=database_url,
            buildkite_token=_required_environment("BUILDKITE_TOKEN"),
            slack=_slack(),
            clock=clock,
            delivery_mode=delivery_mode,
        )
    if consumer == "main-ci-backstop":
        return build_main_ci_backstop_runtime(
            database_url=database_url,
            buildkite_token=_required_environment("BUILDKITE_TOKEN"),
            slack=_slack(),
            clock=clock,
            delivery_mode=delivery_mode,
        )
    if consumer == "infra":
        # kubectl node-list sources are optional: the worker's security group
        # allows only 443/5432/6543 egress, so cluster API servers (6443) may
        # be unreachable. Unset = skip the source; set-but-failing still
        # fails the scan closed so misconfiguration is loud. Coverage without
        # kubectl is preserved transitively: the control-plane scrapers report
        # every cluster node, and a dead scraper silences (and alerts) all of
        # them.
        kubeconfigs = [
            path
            for name in (
                "GPU_REPORTER_KUBECONFIG_H100",
                "GPU_REPORTER_KUBECONFIG_DGX",
            )
            if (path := os.environ.get(name))
        ]
        return build_infra_runtime(
            database_url=database_url,
            kubeconfigs=kubeconfigs,
            slack=_slack(),
            clock=clock,
            delivery_mode=delivery_mode,
            quarantine_live_clusters=_quarantine_live_clusters(),
            # Optional like the kubeconfigs: unset skips the job-failure
            # trigger, and its fetch failing never fails the scan.
            buildkite_token=os.environ.get("BUILDKITE_TOKEN"),
            # Quarantine events that need a person go here too: the same DM
            # the worker-failure alert uses.
            operator_destination=os.environ.get("ALERTING_FAILURE_SLACK_DESTINATION"),
        )
    if consumer == "daily-summary":
        # The infra alert channel; a DM to the worker-failure destination if unset.
        return build_daily_summary_runtime(
            database_url=database_url,
            destination=os.environ.get("SLACK_CI_INFRA_ALERT_CHANNEL")
            or _required_environment("ALERTING_FAILURE_SLACK_DESTINATION"),
            slack=_slack(),
            clock=clock,
            delivery_mode=delivery_mode,
            quarantine_live_clusters=_quarantine_live_clusters(),
        )
    if consumer in ("selector-health", "selector-health-pr"):
        # Posts to the infra alert channel (SLACK_CI_INFRA_ALERT_CHANNEL, else
        # the shared alert channel). The PR scan reads only PR decisions.
        return build_selector_health_runtime(
            database_url=database_url,
            buildkite_token=_required_environment("BUILDKITE_TOKEN"),
            slack=_slack(),
            clock=clock,
            delivery_mode=delivery_mode,
            ingest_full_runs=consumer == "selector-health",
        )
    if consumer == "main-ci-analyze":
        return build_main_ci_analysis_runtime(
            database_url=database_url,
            buildkite_token=_required_environment("BUILDKITE_TOKEN"),
            github_token=_required_environment("GITHUB_TOKEN"),
            kimi_api_key=_required_environment("KIMI_API_KEY"),
            kimi_base_url=os.environ.get(
                "KIMI_BASE_URL", "https://api2.inferact.dev/v1"
            ),
            kimi_model=os.environ.get("KIMI_MODEL", "moonshotai/Kimi-K3"),
            # Main CI analysis is intentionally independent of the shared
            # KIMI_REASONING_EFFORT / KIMI_TIMEOUT_SECONDS so its latency and
            # reasoning budget stay independently bounded.
            # The per-job budget matches the ten-minute timer cadence; the
            # 30-minute execution lease still fences retries.
            kimi_timeout_seconds=int(
                os.environ.get("KIMI_MAIN_CI_TIMEOUT_SECONDS", "600")
            ),
            kimi_reasoning_effort=os.environ.get(
                "KIMI_MAIN_CI_REASONING_EFFORT", "high"
            ),
            slack=_slack(),
            clock=clock,
        )
    if consumer == "pr-security":
        alert_channel = (
            os.environ.get("SLACK_PR_SECURITY_ALERT_CHANNEL")
            or os.environ.get("SLACK_CI_ALERT_CHANNEL")
            or _required_environment("ALERTING_FAILURE_SLACK_DESTINATION")
        )
        review_channel = (
            os.environ.get("SLACK_PR_SECURITY_REVIEW_CHANNEL")
            or _required_environment("ALERTING_FAILURE_SLACK_DESTINATION")
        )
        return build_pr_security_runtime(
            database_url=database_url,
            github_token=(
                os.environ.get("GITHUB_PR_SECURITY_TOKEN")
                or _required_environment("GITHUB_TOKEN")
            ),
            buildkite_token=_required_environment("BUILDKITE_TOKEN"),
            buildkite_write_token=os.environ.get("BUILDKITE_PR_SECURITY_WRITE_TOKEN"),
            anthropic_api_key=_required_environment("ANTHROPIC_API_KEY"),
            anthropic_model=os.environ.get(
                "ANTHROPIC_PR_SECURITY_MODEL", "claude-opus-5-5"
            ),
            anthropic_effort=os.environ.get(
                "ANTHROPIC_PR_SECURITY_EFFORT", "medium"
            ),
            anthropic_base_url=os.environ.get(
                "ANTHROPIC_BASE_URL", "https://api.anthropic.com"
            ),
            alert_channel=alert_channel,
            review_channel=review_channel,
            slack=_slack(),
            clock=clock,
            delivery_mode=delivery_mode,
            watched_repos_raw=os.environ.get("PR_SECURITY_WATCHED_REPOS"),
            watched_pipelines_raw=os.environ.get("PR_SECURITY_WATCHED_PIPELINES"),
        )
    raise ValueError(f"unknown consumer: {consumer}")


def scheduled_command(consumer: str, target_time: datetime) -> ScheduledCommand:
    """Create one minute-stable reconciliation command for a timer wake-up."""
    if target_time.tzinfo is None:
        raise ValueError("target_time must be timezone-aware")
    command_types = {
        "fast-ci": "fast_ci_scan",
        "full-ci": "full_ci_reconcile",
        "full-ci-analyze": "full_ci_analyze",
        "main-ci": "main_ci_reconcile",
        "main-ci-backstop": "main_ci_backstop",
        "main-ci-analyze": "main_ci_analyze",
        "infra": "infra_scan",
        "daily-summary": "daily_summary",
        "selector-health": "selector_health_scan",
        "selector-health-pr": "selector_health_pr_scan",
        "pr-security": "pr_security_scan",
    }
    try:
        command_type = command_types[consumer]
    except KeyError as exc:
        raise ValueError(f"unknown consumer: {consumer}") from exc
    target = target_time.astimezone(timezone.utc).replace(second=0, microsecond=0)
    return ScheduledCommand(command_type=command_type, target_time=target)


def main(arguments: Sequence[str] | None = None) -> int:
    args = list(arguments if arguments is not None else sys.argv[1:])
    if len(args) != 1 or args[0] not in {
        "fast-ci",
        "full-ci",
        "full-ci-analyze",
        "main-ci",
        "main-ci-backstop",
        "main-ci-analyze",
        "infra",
        "daily-summary",
        "selector-health",
        "selector-health-pr",
        "pr-security",
    }:
        return 2

    consumer = args[0]
    clock = SystemClock()
    try:
        runtime = _runtime(consumer, clock, _delivery_mode())
        result = runtime.process_command(scheduled_command(consumer, clock.now()))
        runtime.dispatch_due_notifications()
    except Exception as exc:
        _record_failure(consumer, f"{type(exc).__name__}: {exc}")
        raise
    if result.status is ProcessStatus.FAILED:
        _record_failure(result.idempotency_key, result.error or "unknown error")
        return 1
    return 0


def _record_failure(run: str, error: str) -> None:
    """Leave the error where the unit's OnFailure= Slack notifier reads it.

    Worker output is discarded, the notifier cannot read the journal, and it
    must not need the database, so without this file the Slack message could
    only say that the unit failed. systemd names each run with INVOCATION_ID
    and hands the same ID to the notifier, so a later run cannot overwrite
    the message about this one.
    """
    invocation = os.environ.get("INVOCATION_ID")
    if not invocation:
        return  # not started by systemd; nothing will read it
    try:
        FAILURE_DIR.mkdir(parents=True, exist_ok=True)
        (FAILURE_DIR / invocation).write_text(f"{run}\n{error[:1500]}\n")
    except OSError:
        pass  # the notifier says the error was not recorded


if __name__ == "__main__":
    raise SystemExit(main())
