"""ROCm queue capacity limits (pure).

A copy of `QUEUE_CAPACITY` in `src/lib/queue-capacity.ts`;
`tests/test_rocm_pools_sync.py` fails when the two differ.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Allocation:
    id: str
    family: str
    max_in_flight: int
    gpus_per_job: int | None
    queues: tuple[str, ...]


def _sized(
    family: str, prefix: str, limits: tuple[int, int, int, int], unified: bool
) -> tuple[Allocation, ...]:
    rows = []
    for gpus, limit in zip((1, 2, 4, 8), limits):
        allocation_id = f"{prefix}_{gpus}"
        queues = (prefix,) if not unified else (prefix, allocation_id)
        rows.append(Allocation(allocation_id, family, limit, gpus, queues))
    return tuple(rows)


QUEUE_CAPACITY: tuple[Allocation, ...] = (
    *_sized("MI250", "amd_mi250", (78, 24, 16, 2), unified=False),
    Allocation("amd-cpu", "AMD CPU", 30, None, ("amd-cpu",)),
    *_sized("MI300", "amd_mi300", (192, 30, 15, 2), unified=True),
    Allocation("amd_mi300_dpx", "MI300", 120, None, ("amd_mi300_dpx",)),
    Allocation("mi300_perf_eval", "MI300", 1, 8, ("mi300_perf_eval",)),
    *_sized("MI355", "amd_mi355", (56, 28, 36, 4), unified=True),
    Allocation("amd_mi355_dpx", "MI355", 240, None, ("amd_mi355_dpx",)),
    Allocation("mi355_perf_eval", "MI355", 3, 8, ("mi355_perf_eval",)),
    Allocation("amd_gfx1151", "Other ROCm", 3, 1, ("amd_gfx1151",)),
    Allocation("amd_gfx1201", "Other ROCm", 3, 1, ("amd_gfx1201",)),
)


def allocations(queue: str) -> tuple[Allocation, ...]:
    return tuple(row for row in QUEUE_CAPACITY if queue in row.queues)


def queue_limit(queue: str) -> int | None:
    """Most jobs the queue's allocations hold at once; None when unknown."""
    rows = allocations(queue)
    return sum(row.max_in_flight for row in rows) if rows else None


def mixed_size(queue: str) -> bool:
    """A unified queue drawing on several GPU sizes of one pool."""
    return len(allocations(queue)) > 1
