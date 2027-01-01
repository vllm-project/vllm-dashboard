"""Deterministic failure signatures of ROCm CI jobs (pure).

Which single log line, or job-event text, tells that a job failed for an
infrastructure reason. A port of the signature set the rules were replayed
with (`signatures_v5.py`, itself an unchanged copy of v2 to v4): the same
patterns, regions, field checks and statuses. Patterns, regions and fields
were frozen before the held-out logs were read (frozen copy sha256
cb1f5826...d52fe); only the statuses were set from that measurement, and the
round-3 lines (`dns_resolver_lookup`, `registry_daemon_request`) and the
runner lines that were never seen were added after it.

`POSTING` signatures may open a rule-I incident from one job; the others
only inform the "look at" line. The runner lines are printed by
`.buildkite/` scripts: keep them in step with the runner.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from alerting.rocm.model import JobAttempt, LogExcerpt

_I = re.IGNORECASE

SKIP_LINE = re.compile(r"^Running \d+ items in this shard:")
MAX_LINE = 2000
PRE_TEST_MAX_LINES = 1200

DPX_QUEUE = r"dpx"
GATE_QUEUE = r"^amd-(?:cpu|zen)"
GPU_QUEUE = r"^amd_"

UNMISTAKABLE = "unmistakable"
ROUND3 = "unmistakable_round3"
RUNNER_UNSEEN = "runner_unseen"
SUPPORTING = "supporting"
UNTESTED = "untested"
POSTING = frozenset({UNMISTAKABLE, ROUND3, RUNNER_UNSEEN})

# Classes of rule I: an incident holds one class.
CREDENTIALS = "credentials"
DOCKER_HUB = "docker-hub"
DNS = "dns"
HARDWARE = "hardware"
PODS = "pods"
HUGGING_FACE = "hugging-face"

# Field rows and the structural runner stop (no regex).
POD_NEVER_STARTED = "pod_never_started"
CONTAINERS_NEVER_CONNECTED = "containers_never_connected"
PRE_TEST_STOP = "pre_test_stop"

_CLASS_PREFIXES = (
    (CREDENTIALS, ("agent_api_permission", "checkout_credentials")),
    (DOCKER_HUB, ("registry_",)),
    (DNS, ("dns_",)),
    (
        HARDWARE,
        ("dpx_", "hf_home_rootfs", "rocminfo_failed", "preflight_gpu_count", PRE_TEST_STOP),
    ),
    (PODS, ("stack_", POD_NEVER_STARTED, CONTAINERS_NEVER_CONNECTED)),
    (HUGGING_FACE, ("hf_hub_",)),
)

# A job whose last attempt matched one of these never ran its tests, so it is
# not a failure of its test group (rule K).
_TESTS_NEVER_RAN = (
    "dpx_",
    CONTAINERS_NEVER_CONNECTED,
    "stack_",
    POD_NEVER_STARTED,
    "hf_home_rootfs",
    "rocminfo_failed",
    "preflight_gpu_count",
)

LOOK_AT = {
    CREDENTIALS: "the pipeline",
    DOCKER_HUB: "the pipeline",
    DNS: "the pipeline",
    HARDWARE: "the hardware",
    PODS: "the pool's Kubernetes nodes or the image",
    HUGGING_FACE: "the CI's Hugging Face quota, or the Hub",
}


def class_of(name: str) -> str | None:
    for cls, prefixes in _CLASS_PREFIXES:
        if name.startswith(prefixes):
            return cls
    return None


def tests_never_ran(name: str | None) -> bool:
    return bool(name) and name.startswith(_TESTS_NEVER_RAN)  # type: ignore[union-attr]


@dataclass(frozen=True)
class Signature:
    name: str
    regex: re.Pattern[str]
    where: tuple[str, int | None]
    action: str
    status: str = SUPPORTING
    exits: frozenset[int] | None = None
    signal_reasons: frozenset[str | None] | None = None
    queue: str | None = None
    keep: bool = field(default=False)


def _sig(
    name: str,
    regex: str,
    where: tuple[str, int | None],
    action: str,
    *,
    status: str = SUPPORTING,
    exits: Iterable[int] | None = None,
    signal_reasons: Iterable[str | None] | None = None,
    queue: str | None = None,
    flags: int = 0,
) -> Signature:
    return Signature(
        name=name,
        regex=re.compile(regex, flags),
        where=where,
        action=action,
        status=status,
        exits=frozenset(exits) if exits is not None else None,
        signal_reasons=frozenset(signal_reasons) if signal_reasons is not None else None,
        queue=queue,
    )


LOG_SIGNATURES: tuple[Signature, ...] = (
    _sig(
        "agent_api_permission",
        r"buildkite-agent: fatal: .*\b40[13] (?:Forbidden|Unauthorized)\b.*missing required permissions (\w+)",
        ("tail", 40),
        "the agent token lacks the permission {m1} (cluster or queue token settings)",
        status=UNMISTAKABLE,
        exits={1},
    ),
    _sig(
        "agent_fatal_other",
        r"^buildkite-agent: fatal: (?!.*missing required permissions)(?!failed to upload artifacts)",
        ("tail", 40),
        "a buildkite-agent call failed",
        status=UNTESTED,
    ),
    _sig(
        "artifact_upload_expired",
        r"buildkite-agent: fatal: failed to upload artifacts: .*\b403 Forbidden\b",
        ("tail", 40),
        "an artifact upload outlived its upload URL",
        exits={1},
    ),
    _sig(
        "registry_token_5xx",
        r"^(?:#\d+ )?ERROR: .*failed to fetch oauth token: unexpected status from \w+ request to https://auth\.docker\.io/token: (5\d\d)",
        ("tail", 60),
        "Docker Hub's token service answered {m1}",
        status=UNMISTAKABLE,
        queue=GATE_QUEUE,
    ),
    _sig(
        "registry_request_failed",
        r"^(?:#\d+ )?ERROR: .*failed to do request: (?:Head|Get|Post|Put|Patch) \"https://[^\"/]*docker\.io/",
        ("tail", 60),
        "the builder cannot reach Docker Hub",
        status=UNMISTAKABLE,
        queue=GATE_QUEUE,
    ),
    _sig(
        "registry_tls_intercept",
        r"tls: failed to verify certificate: x509: certificate is valid for .* not ",
        ("tail", 60),
        "the registry address resolves to a host with another certificate (DNS or proxy on the build node)",
        status=UNMISTAKABLE,
        queue=GATE_QUEUE,
    ),
    _sig(
        "registry_push_failed",
        r"^ERROR: (?:target \S+: )?failed to solve: failed to push \S+: (.{0,80})",
        ("tail", 60),
        "pushing the built image to Docker Hub failed ({m1})",
        status=UNMISTAKABLE,
        queue=GATE_QUEUE,
        exits={1},
    ),
    _sig(
        "registry_unexpected_5xx",
        r"^(?:#\d+ )?ERROR: .*unexpected status from (?:HEAD|GET|POST|PUT|PATCH) request to https://(?!auth\.docker\.io/token)\S+: (5\d\d|429)",
        ("tail", 60),
        "the registry answered {m1}",
        status=UNTESTED,
        queue=GATE_QUEUE,
    ),
    _sig(
        "registry_error_buildsh",
        r"registry error for |toomanyrequests|pull access denied|unauthorized: authentication required",
        ("tail", 60),
        "the registry refused the request",
        status=UNTESTED,
        queue=GATE_QUEUE,
        flags=_I,
    ),
    _sig(
        "builder_cache_corrupt",
        r"failed to compute cache key: .*lstat /var/lib/buildkit/.*no such file or directory|ERROR: lstat /var/lib/buildkit/\S+: no such file or directory",
        ("tail", 60),
        "BuildKit state on the build node is damaged",
        status=UNTESTED,
        queue=GATE_QUEUE,
        flags=_I,
    ),
    _sig(
        "docker_daemon",
        r"Cannot connect to the Docker daemon|error during connect: ",
        ("any", None),
        "Docker is not running on the build node",
        status=UNTESTED,
        queue=GATE_QUEUE,
        flags=_I,
    ),
    _sig(
        CONTAINERS_NEVER_CONNECTED,
        r"^Error running job: timed out waiting \d+m\d+s for all containers to connect",
        ("last", 5),
        "the job's containers never started (the test image could not be pulled)",
        status=UNMISTAKABLE,
        exits={-1},
        signal_reasons={"PROCESS_RUN_ERROR"},
    ),
    _sig(
        "dns_github",
        r"fatal: unable to access 'https://github\.com/[^']*': Could not resolve host: github\.com",
        ("any", None),
        "the node cannot resolve github.com",
        status=UNMISTAKABLE,
        exits={128},
    ),
    _sig(
        "dns_other",
        r"Could not resolve host: (?!github\.com)\S+|Temporary failure in name resolution|\bNameResolutionError\b|\bEAI_AGAIN\b",
        ("tail", 200),
        "name resolution failed on the node",
        status=UNTESTED,
        flags=_I,
    ),
    _sig(
        "hf_hub_rate_limit",
        r"429 Too Many Requests: you have reached your '\w+' rate limit|you hit the quota of \d+ api requests per ",
        ("any", None),
        "the CI's Hugging Face account is rate limited (quota shared by every job)",
        status=UNMISTAKABLE,
        queue=GPU_QUEUE,
    ),
    _sig(
        "hf_hub_5xx",
        r"Server error '(5\d\d) [^']*' for url 'https://huggingface\.co/",
        ("any", None),
        "Hugging Face Hub answered {m1} (external outage)",
        status=UNMISTAKABLE,
        queue=GPU_QUEUE,
    ),
    _sig(
        "hf_hub_failed_test",
        r"^(?:FAILED|ERROR) \S+ - .*(?:HfHubHTTPError|LocalEntryNotFoundError|We couldn't connect to 'https://huggingface\.co')",
        ("tail", 400),
        "a test failed on a Hugging Face Hub error",
        queue=GPU_QUEUE,
    ),
    _sig(
        "checkout_credentials",
        r"fatal: could not read Username for 'https://github\.com': terminal prompts disabled",
        ("checkout", None),
        "GitHub refused the anonymous clone (rate limit or outage), or the node's mirror is missing",
        status=UNMISTAKABLE,
        exits={128},
    ),
    _sig(
        "checkout_failed",
        r"🚨 Error: (?:cloning git repository|fetching commit|checking out)",
        ("last", 12),
        "the checkout failed",
        exits={128},
    ),
    _sig(
        "checkout_transport",
        r"error: RPC failed|fatal: early EOF|fetch-pack: unexpected disconnect|fatal: the remote end hung up unexpectedly",
        ("checkout", None),
        "the clone was cut (network between the node and GitHub)",
        exits={128},
        flags=_I,
    ),
    _sig(
        "dpx_gpu_collision",
        r"^DPX GPU collision(?::| on) (/dev/dri/renderD\d+)",
        ("pre_test", None),
        "the node gave GPU partition {m1} to two CI jobs at once (device plugin or scheduler)",
        status=UNMISTAKABLE,
        queue=DPX_QUEUE,
        exits={1, 134},
    ),
    _sig(
        "dpx_render_device_count",
        r"^DPX: expected exactly (?:one|\d+) render device(?:\(s\))?, found (\d+)",
        ("pre_test", None),
        "the DPX pod sees {m1} render devices instead of its own partition (device plugin)",
        status=UNMISTAKABLE,
        queue=DPX_QUEUE,
        exits={1},
    ),
    _sig(
        "dpx_not_chardev",
        r"^DPX: \S+ is not a character device",
        ("pre_test", None),
        "the node exposes no usable render device to the pod",
        status=RUNNER_UNSEEN,
        queue=DPX_QUEUE,
        exits={1},
    ),
    _sig(
        "hf_home_rootfs",
        r"^HF_HOME is on rootfs",
        ("pre_test", None),
        "the node has no model-cache mount",
        status=RUNNER_UNSEEN,
        queue=GPU_QUEUE,
        exits={1},
    ),
    _sig(
        "preflight_gpu_count",
        r"preflight: expected \d+ ROCm GPU\(s\), found (\d+)",
        ("pre_test", None),
        "the node shows {m1} GPUs to the job (or the image's torch build is broken)",
        status=RUNNER_UNSEEN,
        queue=GPU_QUEUE,
        exits={1},
    ),
    _sig(
        "rocminfo_failed",
        r"^ROCk module is NOT loaded",
        ("pre_test", None),
        "the GPU kernel driver is not loaded on the node",
        status=RUNNER_UNSEEN,
        queue=GPU_QUEUE,
        exits={1},
    ),
    _sig(
        "gpu_no_device",
        r"No HIP GPUs are available|no ROCm-capable device is detected|hipErrorNoDevice|unable to open /dev/kfd",
        ("any", None),
        "the node has no usable GPU device",
        status=UNTESTED,
        queue=GPU_QUEUE,
        flags=_I,
    ),
    _sig(
        "gpu_hang",
        r"HW Exception by GPU node-\d+ .*reason\s*:\s*GPU Hang",
        ("any", None),
        "GPU hang on the node",
        queue=GPU_QUEUE,
        exits={134},
        flags=_I,
    ),
    _sig(
        "gpu_memory_not_free",
        r"Memory of devices devices=\[[^\]]*\] not free after dur_s=",
        ("tail", 400),
        "GPU memory on the node stays occupied",
        queue=GPU_QUEUE,
        exits={1},
    ),
    _sig(
        "container_stopped_communicating",
        r"One or more containers connected to the agent, but then stopped communicating without exiting normally",
        ("last", 6),
        "the job's container vanished (out-of-memory kill or eviction)",
    ),
    _sig(
        "cgroup_oom_kills",
        r"^Cgroup OOM kills\s+\|\s+([1-9]\d*)",
        ("tail", 40),
        "the job's container was out-of-memory killed {m1} time(s)",
        status=UNTESTED,
        queue=GPU_QUEUE,
    ),
    _sig(
        "host_oom",
        r"\bOOMKilled\b|Out of memory: Killed process|oom-kill:|oom_reaper",
        ("tail", 200),
        "out-of-memory kill on the node",
        status=UNTESTED,
    ),
    _sig(
        "disk_full",
        r"No space left on device|\bENOSPC\b|Disk quota exceeded",
        ("tail", 200),
        "a disk on the node is full",
        status=UNTESTED,
        flags=_I,
    ),
    _sig(
        "dns_resolver_lookup",
        r"dial tcp: lookup (\S+) on \d{1,3}(?:\.\d{1,3}){3}:53: ",
        ("tail", 60),
        "the build node's resolver could not look up {m1}",
        status=ROUND3,
        queue=GATE_QUEUE,
    ),
    _sig(
        "registry_daemon_request",
        r"Error response from daemon: (?:Head|Get) \"https://registry-1\.docker\.io/[^\"]*\": "
        r"(?:dial tcp|Get \"https://auth\.docker\.io/token|net/http: |read tcp|EOF|context deadline exceeded|TLS handshake)",
        ("tail", 60),
        "the Docker daemon on the build node cannot reach Docker Hub",
        status=ROUND3,
        queue=GATE_QUEUE,
    ),
)

EVENT_SIGNATURES: tuple[Signature, ...] = (
    _sig(
        "stack_image_pull",
        r"The following containers could not be created or their images could not be pulled:|Image pull failure; the job will fail once the agent times out",
        ("events", None),
        "pods cannot pull their images (registry, pull limits, or the job-token secret)",
        status=UNMISTAKABLE,
        exits={-1},
        signal_reasons={"STACK_ERROR", "PROCESS_RUN_ERROR"},
    ),
    _sig(
        "stack_pending_unschedulable",
        r"The pod has been in Pending state for \d+m\d+s without starting",
        ("events", None),
        "no node could take the pod (capacity, taints or scheduling gates of the pool)",
        status=UNMISTAKABLE,
        exits={-1},
        signal_reasons={"STACK_ERROR"},
    ),
    _sig(
        "stack_pod_failed_before_agent",
        r"The Kubernetes pod failed before the buildkite-agent acquired this Buildkite job",
        ("events", None),
        "pods of this pool die before the agent starts (node provisioning or eviction)",
        status=UNMISTAKABLE,
        exits={-1},
        signal_reasons={"STACK_ERROR"},
    ),
    _sig(
        "stack_init_container_failed",
        r"The following init containers failed:",
        ("events", None),
        "the agent's init container was killed on the node",
        status=UNMISTAKABLE,
        exits={-1},
        signal_reasons={"STACK_ERROR"},
    ),
)

FIELD_ACTIONS = {
    POD_NEVER_STARTED: "the job's pod never started",
    CONTAINERS_NEVER_CONNECTED: "the job's containers never connected (image pull)",
    PRE_TEST_STOP: "the runner stopped the job before its tests, with no known line",
}

# Lines worth keeping from anywhere in a log: the `any` signatures.
KEEP_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    s.regex for s in LOG_SIGNATURES if s.where[0] == "any"
)

# A pytest result line: `FAILED tests/x.py::test_y[a - b] - KeyError: ...`.
# The id names a .py file (its parameters may hold spaces) or has `::`, so
# vLLM's own `ERROR 12-26 06:07:11 [...]` log lines never read as a test.
_TEST_ID = re.compile(r"^(?:FAILED|ERROR) (\S+?\.py(?:::[^\s\[:]+)*(?:\[[^\]]*\])?|\S+::\S+)(?=\s|$)(?: - (.*\S))?")
# A command's own error line: `ERROR: ...` (also BuildKit's `#38 5.5 ERROR:`),
# `fatal: ...`, or a Python exception (`RuntimeError: ...`).
_ERROR_LINE = re.compile(
    r"^(?:#\d+ [\d.]+\s+)?(?:(?:ERROR|Error|error|FATAL|Fatal|fatal)\b|[\w.]*(?:Error|Exception):)"
)


@dataclass(frozen=True)
class Match:
    name: str
    status: str
    line: str
    action: str
    fields_ok: bool

    @property
    def posting(self) -> bool:
        return self.status in POSTING and self.fields_ok

    @property
    def cls(self) -> str | None:
        return class_of(self.name)


def fields_agree(sig: Signature, job: JobAttempt) -> bool:
    if sig.exits is not None and job.exit_status not in sig.exits:
        return False
    if sig.signal_reasons is not None and job.signal_reason not in sig.signal_reasons:
        return False
    if sig.queue is not None and not re.search(sig.queue, job.queue or ""):
        return False
    return True


def usable(line: str) -> bool:
    return bool(line) and len(line) <= MAX_LINE and not SKIP_LINE.match(line)


def _span(where: tuple[str, int | None], excerpt: LogExcerpt) -> tuple[int, int]:
    kind, arg = where
    n = excerpt.line_count
    cmd, test, end = excerpt.cmd_index, excerpt.test_index, excerpt.end_index
    if kind == "any":
        return 0, n
    if kind == "checkout":
        return 0, cmd if cmd is not None else n
    if kind == "pre_test":
        if cmd is None:
            return 0, 0
        stop = test if test is not None else min(n, cmd + 1 + PRE_TEST_MAX_LINES)
        if end is not None:
            stop = min(stop, end)
        return cmd + 1, stop
    if kind == "tail":
        assert arg is not None
        if end is not None:
            return max(0, end - arg), min(n, end + 3)
        return max(0, n - arg), n
    if kind == "last":
        assert arg is not None
        return max(0, n - arg), n
    raise ValueError(kind)


def match_log(
    job: JobAttempt, excerpt: LogExcerpt, signatures: Sequence[Signature] = LOG_SIGNATURES
) -> tuple[Match, ...]:
    """Every signature found in a job's log excerpt, first line each."""
    lines = excerpt.numbered()
    out = []
    for sig in signatures:
        a, b = _span(sig.where, excerpt)
        for index, text in lines:
            if index < a or index >= b or not usable(text):
                continue
            found = sig.regex.search(text)
            if found:
                m1 = found.group(1) if found.groups() and found.group(1) else ""
                out.append(
                    Match(
                        name=sig.name,
                        status=sig.status,
                        line=text[:300],
                        action=sig.action.format(m1=m1),
                        fields_ok=fields_agree(sig, job),
                    )
                )
                break
    return tuple(out)


def match_events(job: JobAttempt, texts: Iterable[str]) -> tuple[Match, ...]:
    out = []
    texts = tuple(texts)
    for sig in EVENT_SIGNATURES:
        for text in texts:
            if sig.regex.search(text or ""):
                out.append(
                    Match(
                        name=sig.name,
                        status=sig.status,
                        line=(text or "").strip().split("\n")[0][:300],
                        action=sig.action.format(m1=""),
                        fields_ok=fields_agree(sig, job),
                    )
                )
                break
    return tuple(out)


def failed_before_tests(job: JobAttempt, excerpt: LogExcerpt) -> bool:
    """A GPU job whose command ended with an error before `--- Test log`.
    Supporting only: a pull request that breaks `import vllm` does this too."""
    if not re.search(GPU_QUEUE, job.queue or ""):
        return False
    cmd, test, end = excerpt.cmd_index, excerpt.test_index, excerpt.end_index
    return cmd is not None and end is not None and test is None and end - cmd <= PRE_TEST_MAX_LINES


def first_posting(matches: Iterable[Match]) -> Match | None:
    return next((m for m in matches if m.posting), None)


def failing_tests(excerpt: LogExcerpt, limit: int = 3) -> tuple[str, ...]:
    """Test ids of `FAILED`/`ERROR` lines in the tail, in order, at most `limit`."""
    out: list[str] = []
    for line in excerpt.tail:
        found = _TEST_ID.match(line)
        if found and found.group(1) not in out:
            out.append(found.group(1))
            if len(out) >= limit:
                break
    return tuple(out)


def _before_end(excerpt: LogExcerpt) -> list[str]:
    """The tail's usable lines before Buildkite's end marker, last first."""
    end = excerpt.end_index
    return [
        line
        for offset, line in reversed(list(enumerate(excerpt.tail)))
        if (end is None or excerpt.tail_start + offset < end) and usable(line)
    ]


def hint(excerpt: LogExcerpt, matches: Iterable[Match]) -> str | None:
    """What a read log without a posting line shows, as the job's line in
    messages: a supporting line whose fields agree with the job, failing
    test ids, the command's last error line, or its last line before
    Buildkite's end marker. Never a signature's name: messages show it."""
    supporting = next((m for m in matches if not m.posting and m.fields_ok), None)
    if supporting is not None:
        return supporting.line[:300]
    tests = failing_tests(excerpt)
    if len(tests) == 1:
        # One failed test: pytest's reason after its id says what broke.
        reason = next(
            (result.group(2) for line in excerpt.tail if (result := _TEST_ID.match(line)) and result.group(2)),
            None,
        )
        return (f"failed: {tests[0]}" + (f" - {reason}" if reason else ""))[:300]
    if tests:
        return ("failed: " + ", ".join(tests))[:300]
    before = _before_end(excerpt)
    found = next((line for line in before if _ERROR_LINE.match(line)), None) or next(iter(before), None)
    if found is not None:
        return found[:300]
    return excerpt.tail[-1][:300] if excerpt.tail else None


def supporting(job: JobAttempt, line: str | None) -> bool:
    """Whether a job's line is one a supporting signature matches (with its
    fields): a hint of infrastructure that is not unmistakable."""
    return bool(line) and any(
        sig.status not in POSTING and sig.regex.search(line or "") and fields_agree(sig, job)
        for sig in LOG_SIGNATURES
    )


def without_name(line: str | None) -> str | None:
    """A hint stored before hints left out the signature's name
    (`gpu_no_device: #38 ...`): the line alone."""
    if line:
        name, sep, rest = line.partition(": ")
        if sep and name in by_name():
            return rest
    return line


def is_hugging_face(text: str | None) -> bool:
    return bool(text) and any(
        s.regex.search(text or "") for s in LOG_SIGNATURES if s.name.startswith("hf_hub_")
    )


def by_name() -> Mapping[str, Signature]:
    return {s.name: s for s in (*LOG_SIGNATURES, *EVENT_SIGNATURES)}
