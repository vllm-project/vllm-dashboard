"""`rocm/pools.py` copies the dashboard's capacity table; a limit changed on
one side only must fail here."""

import re
from pathlib import Path

from alerting.rocm import pools

CAPACITY_TS = Path(__file__).parents[2] / "src" / "lib" / "queue-capacity.ts"
_SIZED = re.compile(
    r'\.\.\.sized\("([^"]+)", "([^"]+)", \[(\d+), (\d+), (\d+), (\d+)\], '
    r"\(\w*\) => \[([^\]]*)\]\)"
)
_ALLOCATION = re.compile(r'^\s*allocation\("([^"]+)", "([^"]+)", (\d+), (null|\d+)', re.M)


Row = tuple[str, str, int, int | None, tuple[str, ...]]


def _typescript_rows() -> list[Row]:
    text = CAPACITY_TS.read_text()
    table = text[text.index("export const QUEUE_CAPACITY") :]
    table = table[: table.index("];")]
    rows: list[Row] = []
    for line in table.splitlines():
        sized = _SIZED.search(line)
        if sized:
            family, prefix = sized.group(1), sized.group(2)
            limits = [int(sized.group(index)) for index in range(3, 7)]
            queues = sized.group(7)
            for gpus, limit in zip((1, 2, 4, 8), limits):
                allocation_id = f"{prefix}_{gpus}"
                names = tuple(
                    allocation_id if q.strip() == "id" else q.strip().strip('"')
                    for q in queues.split(",")
                )
                rows.append((allocation_id, family, limit, gpus, names))
            continue
        allocation = _ALLOCATION.match(line)
        if allocation:
            allocation_id, family, limit_text, gpus_text = allocation.groups()
            rows.append(
                (
                    allocation_id,
                    family,
                    int(limit_text),
                    None if gpus_text == "null" else int(gpus_text),
                    (allocation_id,),
                )
            )
    return rows


def test_capacity_limits_match_the_dashboard() -> None:
    ours = [
        (row.id, row.family, row.max_in_flight, row.gpus_per_job, row.queues)
        for row in pools.QUEUE_CAPACITY
    ]

    assert ours == _typescript_rows()


def test_unified_queues_sum_their_sizes_and_are_mixed_size() -> None:
    assert pools.queue_limit("amd_mi300") == 192 + 30 + 15 + 2
    assert pools.queue_limit("amd_mi300_1") == 192
    assert pools.mixed_size("amd_mi355") and not pools.mixed_size("amd_mi355_dpx")
    assert pools.queue_limit("amd_unknown") is None
