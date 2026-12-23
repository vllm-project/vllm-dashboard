"""The signature table: each posting line matches in its region with its
fields, and nowhere else (docs/rocm-rules.md)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from alerting.rocm import logscan, signatures
from alerting.rocm.model import AttemptSource, JobAttempt, JobState

NOW = datetime(2026, 12, 8, 21, 29, tzinfo=timezone.utc)
END = "🚨 Error: The command exited with status {}"


def attempt(queue: str = "amd_mi355_dpx", exit_status: int = 1, signal: str | None = None) -> JobAttempt:
    return JobAttempt(
        job_uuid="00000000-0000-4000-8000-000000000001",
        pipeline="ci",
        build_number=1,
        branch="main",
        queue=queue,
        label="x",
        step_key="x",
        state=JobState.FAILED,
        source=AttemptSource.GRAPHQL,
        exit_status=exit_status,
        signal_reason=signal,
        started_at=NOW,
        finished_at=NOW,
    )


def names(job: JobAttempt, lines: list[str]) -> list[str]:
    excerpt = logscan.scan([("\n".join(lines) + "\n").encode()], keep=signatures.KEEP_PATTERNS)
    return [m.name for m in signatures.match_log(job, excerpt) if m.posting]


CASES = [
    ("dpx_gpu_collision", "amd_mi355_dpx", 1, "pre", "DPX GPU collision: /dev/dri/renderD160 (e2-a0) is already locked by another CI job; refusing to start tests."),
    ("dpx_render_device_count", "amd_mi355_dpx", 1, "pre", "DPX: expected exactly one render device, found 2"),
    ("agent_api_permission", "amd-cpu", 1, "tail", "buildkite-agent: fatal: failed to set meta-data: PUT https://x: 403 Forbidden: missing required permissions write_build_metadata"),
    ("registry_push_failed", "amd-cpu", 1, "tail", "ERROR: failed to solve: failed to push rocm/vllm-ci:x: unexpected status 500"),
    ("registry_daemon_request", "amd-cpu", 1, "tail", 'Error response from daemon: Head "https://registry-1.docker.io/v2/rocm/x/manifests/y": dial tcp: i/o timeout'),
    ("dns_resolver_lookup", "amd-cpu", 1, "tail", "dial tcp: lookup auth.docker.io on 10.0.0.10:53: server misbehaving"),
    ("hf_hub_rate_limit", "amd_mi300_1", 1, "tail", "429 Too Many Requests: you have reached your 'api' rate limit."),
    ("checkout_credentials", "amd_mi300_1", 128, "checkout", "fatal: could not read Username for 'https://github.com': terminal prompts disabled"),
]


def place(where: str, line: str, exit_status: int) -> list[str]:
    if where == "checkout":
        return [line, "~~~ Running commands", END.format(exit_status)]
    if where == "pre":
        return ["~~~ Running commands", "$ checks", line, END.format(exit_status)]
    return ["~~~ Running commands", "--- Test log", "ok", line, END.format(exit_status)]


@pytest.mark.parametrize(("name", "queue", "exit_status", "where", "line"), CASES)
def test_each_posting_line_matches_in_its_region(name: str, queue: str, exit_status: int, where: str, line: str) -> None:
    assert names(attempt(queue, exit_status), place(where, line, exit_status)) == [name]


def test_a_dpx_line_after_the_test_log_marker_is_test_output_not_the_runner() -> None:
    line = CASES[0][4]
    assert names(attempt(), ["~~~ Running commands", "--- Test log", line, END.format(1)]) == []


def test_a_403_line_before_the_commands_is_not_the_job_tail() -> None:
    line = CASES[2][4]
    lines = [line] + [f"checkout {i}" for i in range(80)] + ["~~~ Running commands", "--- Test log"] + [f"t{i}" for i in range(80)] + [END.format(1)]
    assert names(attempt("amd-cpu"), lines) == []


def test_fields_must_agree() -> None:
    assert names(attempt("amd_mi355_dpx", 2), place("pre", CASES[1][4], 2)) == []
    assert names(attempt("amd_mi300_1", 1), place("tail", CASES[3][4], 1)) == []


def test_pytest_shard_manifests_are_never_searched() -> None:
    line = "Running 3 items in this shard: 429 Too Many Requests: you have reached your 'api' rate limit"
    assert names(attempt("amd_mi300_1"), place("tail", line, 1)) == []


def test_supporting_lines_never_post() -> None:
    hang = "HW Exception by GPU node-1 (Agent handle: 0x1) reason :GPU Hang"
    excerpt = logscan.scan([("\n".join(place("tail", hang, 134)) + "\n").encode()], keep=signatures.KEEP_PATTERNS)
    matches = signatures.match_log(attempt("amd_mi300_1", 134), excerpt)
    assert [m.name for m in matches] == ["gpu_hang"] and signatures.first_posting(matches) is None


def test_a_hugging_face_line_from_the_middle_of_a_long_log_is_kept() -> None:
    line = "429 Too Many Requests: you have reached your 'api' rate limit."
    lines = ["~~~ Running commands", "--- Test log", *[f"x{i}" for i in range(3000)], line, *[f"y{i}" for i in range(3000)], END.format(1)]
    assert names(attempt("amd_mi300_1"), lines) == ["hf_hub_rate_limit"]


def test_failed_before_tests_needs_a_gpu_queue_and_no_test_marker() -> None:
    lines = ["~~~ Running commands", "$ python -c 'import vllm'", END.format(1)]
    excerpt = logscan.scan([("\n".join(lines) + "\n").encode()])
    assert signatures.failed_before_tests(attempt("amd_mi300_1"), excerpt)
    assert not signatures.failed_before_tests(attempt("amd-cpu"), excerpt)
    tests = logscan.scan([("\n".join(["~~~ Running commands", "--- Test log", END.format(1)]) + "\n").encode()])
    assert not signatures.failed_before_tests(attempt("amd_mi300_1"), tests)


def test_job_event_texts_name_pods_that_never_started() -> None:
    job = replace(attempt("amd_mi355_dpx", -1, "STACK_ERROR"), started_at=None)
    text = "The pod has been in Pending state for 30m0s without starting: 0/74 nodes are available"
    assert [m.name for m in signatures.match_events(job, [text]) if m.posting] == ["stack_pending_unschedulable"]


def test_classes_and_tests_never_ran() -> None:
    assert signatures.class_of("registry_daemon_request") == signatures.DOCKER_HUB
    assert signatures.class_of("pre_test_stop") == signatures.HARDWARE
    assert signatures.class_of("pod_never_started") == signatures.PODS
    assert signatures.tests_never_ran("dpx_gpu_collision")
    assert not signatures.tests_never_ran("pre_test_stop")
    assert not signatures.tests_never_ran("hf_hub_rate_limit")
