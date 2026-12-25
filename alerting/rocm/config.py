"""Scope, naming and budgets of the ROCm alert path (pure).

Rule thresholds join `Config` with the rules; what is here decides what is a
ROCm job, how jobs group into groups, units and pools, and how much the
evaluation may read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

ORGANIZATION = "vllm"
PIPELINE = "ci"

GATE_QUEUE = "amd-cpu"
# Zen CPU tests run on their own queue and are out of scope.
IGNORED_QUEUES = frozenset({"amd-zen5-cpu"})
GATE_STEPS = ("refresh-rocm-base-amd", "image-build-amd")
# Groups on the gate queue: the gate steps, the retired base step, and the
# Zen CPU image build.
AMD_CPU_STEPS = frozenset({*GATE_STEPS, "ensure-ci-base-amd", "zen-cpu-image"})
IGNORED_STEPS = frozenset({"rocm-image-cache-check"})

GPU_POOLS = ("MI250", "MI300", "MI300-DPX", "MI355", "MI355-DPX")
# The ROCm GPU queues the waiting scan covers; GPU queues of ledger rows of
# the look-back join them.
GPU_QUEUES = (
    "amd_mi250",
    "amd_mi250_1",
    "amd_mi250_2",
    "amd_mi250_4",
    "amd_mi250_8",
    "amd_mi300",
    "amd_mi300_1",
    "amd_mi300_2",
    "amd_mi300_4",
    "amd_mi300_8",
    "amd_mi300_dpx",
    "amd_mi355",
    "amd_mi355_1",
    "amd_mi355_2",
    "amd_mi355_4",
    "amd_mi355_8",
    "amd_mi355_dpx",
)
GATE_POOL = "amd-cpu"
OTHER_POOL = "other"

# "Shard 2/4" or "Shard 2", at the end or before a size tag ("Shard 1 (mi355_2)").
_SHARD_SUFFIX = re.compile(r"(?i)\s+shard\s+\d+(?:/\d+)?(?=\s|$)")


@dataclass(frozen=True)
class Config:
    """Cadences, look-backs and read budgets of one evaluation."""

    evaluation_interval: timedelta = timedelta(minutes=2)
    # Failures that finished longer ago than this are recorded but neither
    # enriched nor read: the first evaluation's 96-hour backfill, or the
    # backlog after a long outage.
    read_horizon: timedelta = timedelta(hours=2)
    # Freshness of a good evaluation: the newest job data is under this old,
    # or no ROCm job finished since.
    max_data_age: timedelta = timedelta(minutes=15)
    # Reads overlap the previous cursor; ledger upserts make overlap harmless.
    otel_overlap: timedelta = timedelta(minutes=10)
    # Fivetran lags 5 to 25 minutes behind Buildkite.
    fivetran_overlap: timedelta = timedelta(minutes=40)
    # How far back an empty state backfills: rule K's 96-hour window.
    lookback: timedelta = timedelta(hours=96)
    # Recent history loaded with the state (resolved threads, ended episodes).
    history: timedelta = timedelta(hours=24)
    gpu_scan_interval: timedelta = timedelta(minutes=10)
    gate_stats_interval: timedelta = timedelta(hours=1)
    # GraphQL complexity points: per evaluation, and per rolling window.
    points_per_evaluation: int = 2000
    points_per_window: int = 5000
    points_window: timedelta = timedelta(minutes=5)
    enrich_batch: int = 25
    enrich_per_evaluation: int = 200
    waiting_page_size: int = 100
    waiting_max_pages: int = 3
    events_per_pool: int = 3
    logs_per_evaluation: int = 40
    log_bytes_per_evaluation: int = 400 * 1024 * 1024
    log_bytes_per_job: int = 64 * 1024 * 1024
    # A log that fails this many reads in a row is marked not read.
    log_read_attempts: int = 3


def is_rocm_queue(queue: str | None) -> bool:
    """A ROCm job's queue: the gate queue, or any `amd_` queue."""
    if not queue or queue in IGNORED_QUEUES:
        return False
    return queue == GATE_QUEUE or queue.startswith("amd_")


def pool_of(queue: str) -> str:
    """The pool a ROCm queue draws on; `other` for an unlisted `amd_` queue."""
    if queue == GATE_QUEUE:
        return GATE_POOL
    if queue.startswith("amd_mi250"):
        return "MI250"
    if queue == "amd_mi300_dpx":
        return "MI300-DPX"
    if queue.startswith("amd_mi300"):
        return "MI300"
    if queue == "amd_mi355_dpx":
        return "MI355-DPX"
    if queue.startswith("amd_mi355"):
        return "MI355"
    return OTHER_POOL


def group_of(*, label: str, queue: str, step_key: str | None) -> str:
    """Gate-queue groups are their step key; GPU test groups are the job
    label without its shard part (the hardware is part of the label)."""
    if queue == GATE_QUEUE and step_key:
        return step_key
    return " ".join(_SHARD_SUFFIX.sub("", label.strip()).split())


def is_shard(label: str) -> bool:
    """One shard of a group that runs as several jobs on a build."""
    return _SHARD_SUFFIX.search(label) is not None


def is_main(branch: str) -> bool:
    return branch == "main"


def unit_of(*, branch: str, build_number: int, pull_request: int | None) -> str:
    """One main build, one pull request with all its builds, or one other
    branch with all its builds."""
    if is_main(branch):
        return f"main:{build_number}"
    if pull_request is not None:
        return f"pr:{pull_request}"
    return f"branch:{branch}"


def in_scope(*, pipeline: str, queue: str | None, step_key: str | None) -> bool:
    """A command job the ROCm rules count: pipeline `ci`, a ROCm queue, and
    not an ignored step."""
    return (
        pipeline == PIPELINE
        and is_rocm_queue(queue)
        and (step_key is None or step_key not in IGNORED_STEPS)
    )


@dataclass(frozen=True)
class Params:
    """The rule thresholds of docs/rocm-rules.md."""

    # Rule K: units with a failed build since the group's last pass.
    k_p2: int = 3
    k_p1: int = 5
    k_p0: int = 10
    # A failed build counts this long (K, R, red on main).
    look_back: timedelta = timedelta(hours=96)
    # Rule F: units and main builds within the window.
    f_units: int = 5
    f_main: int = 2
    f_window: timedelta = timedelta(hours=24)
    # Rule R: main failures in a row.
    r_runs: int = 3
    # Rule W: GPU test groups failed on one main build.
    w_groups: int = 10
    # Rule I: incidents and the ladder.
    quiet: timedelta = timedelta(minutes=30)
    ladder_jobs: int = 10
    ladder_units: int = 2
    ladder_groups: int = 2
    ladder_reads: int = 3
    stand_in_seconds: int = 45
    stop_units: int = 2
    stop_node_jobs: int = 3
    # Rule U: never-started attempts on one pool.
    u_attempts: int = 10
    u_builds: int = 2
    # Rule N: lost agents.
    n_sources: int = 3
    n_window: timedelta = timedelta(minutes=30)
    n_p0_jobs: int = 10
    # Rule Q: gate-queue wait.
    q_p1: timedelta = timedelta(minutes=60)
    q_p0: timedelta = timedelta(minutes=120)
    # Rule H: main's gate job open this long.
    h_after: timedelta = timedelta(minutes=60)
    h_log_every: timedelta = timedelta(minutes=10)
    # Rule S: nothing starts.
    s_gap: timedelta = timedelta(minutes=120)
    s_builds: int = 3
    s_build_age: timedelta = timedelta(minutes=60)
    s_gate_grace: timedelta = timedelta(minutes=30)
    # Rule S per pool.
    sp_wait: timedelta = timedelta(minutes=120)
    # Rules A, B and C.
    ab_wait: timedelta = timedelta(minutes=30)
    b_jobs: int = 3
    c_wait: timedelta = timedelta(minutes=90)
    capacity_quiet_scans: int = 2
    # Threads.
    reopen: timedelta = timedelta(hours=6)
    join: timedelta = timedelta(hours=2)
    # Rule M.
    monitor_after: timedelta = timedelta(minutes=20)
    # The daily message is posted at this time of the UTC day at the latest.
    day_post: timedelta = timedelta(minutes=5)
    # Bootstrap: no thread for evidence older than this.
    bootstrap_quiet: timedelta = timedelta(minutes=30)
