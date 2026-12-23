"""The streaming log reader keeps what the signature regions need, from a
log it never holds whole, and never keeps a credential."""

import re

from alerting.rocm import logscan
from alerting.rocm.logscan import scan


def _log(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode()


def _chunks(data: bytes, size: int) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


def _runner_log(tests: int) -> list[str]:
    return [
        "Preparing working directory",
        "git fetch origin",
        "~~~ Running commands",
        "rocminfo: 8 agents",
        "--- Test log",
        *[f"test_{i} PASSED" for i in range(tests)],
        "🚨 Error: The command exited with status 1",
    ]


def test_regions_survive_any_chunk_border() -> None:
    data = _log(_runner_log(10))
    whole = scan([data])

    for size in (1, 3, 17, 4096):
        assert scan(_chunks(data, size)) == whole
    assert whole.cmd_index == 2
    assert whole.test_index == 4
    assert whole.end_index == 15
    assert whole.head == ("Preparing working directory", "git fetch origin", "~~~ Running commands")
    assert whole.pre_test == ("~~~ Running commands", "rocminfo: 8 agents", "--- Test log")
    assert whole.line_count == 16


def test_head_and_tail_are_kept_and_the_middle_is_dropped() -> None:
    excerpt = scan([_log(_runner_log(5000))])

    assert len(excerpt.tail) == logscan.TAIL_LINES
    assert excerpt.tail[-1].startswith("🚨 Error")
    assert excerpt.tail_start == excerpt.line_count - logscan.TAIL_LINES
    numbered = dict(excerpt.numbered())
    assert numbered[0] == "Preparing working directory"
    assert numbered[excerpt.line_count - 1].startswith("🚨 Error")
    assert 2500 not in numbered


def test_keep_patterns_save_matching_lines_from_the_middle_up_to_a_cap() -> None:
    lines = _runner_log(3000)
    lines[1500] = "429 Too Many Requests: you have reached your 'api' rate limit"
    excerpt = scan([_log(lines)], keep=[re.compile(r"429 Too Many Requests")])

    assert excerpt.kept == ((1500, lines[1500]),)
    many = scan([_log(["429 Too Many Requests"] * 80)], keep=[re.compile("429")])
    assert len(many.kept) == logscan.KEPT_MAX_LINES


def test_lines_are_cleaned_like_the_signature_tables_expect() -> None:
    raw = (
        b"\x1b_bk;t=1765400000123\x07\x1b[31mDPX GPU collision\x1b[0m\n"
        b"progress 10%\rprogress 100%\n"
        b"   \n"
        b"\x1b_bk;t=1765400060000\x07last line\n"
    )
    excerpt = scan([raw])

    assert excerpt.head == ("DPX GPU collision", "progress 100%", "last line")
    assert excerpt.last_line_at is not None
    assert excerpt.last_line_at.timestamp() == 1765400060.0


def test_credentials_never_survive_in_kept_lines() -> None:
    excerpt = scan(
        [
            _log(
                [
                    "HF_TOKEN=hf_abcdefghijklmnopqrstuvwxyz12",
                    "fetch https://user:secret@github.com/vllm-project/vllm",
                    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
                ]
            )
        ]
    )
    text = "\n".join(excerpt.head)

    assert "hf_abcdefghijklmnopqrstuvwxyz12" not in text
    assert "secret@" not in text
    assert "abcdefghijklmnopqrstuvwxyz" not in text


def test_long_lines_are_cut_so_signatures_refuse_them() -> None:
    excerpt = scan([_log(["x" * 5000, "y" * (logscan.RAW_LINE_MAX_BYTES * 2), "end"])])

    assert len(excerpt.head[0]) == logscan.LINE_MAX_CHARS + 1
    assert len(excerpt.head[1]) == logscan.LINE_MAX_CHARS + 1
    assert excerpt.head[2] == "end"


def test_the_pre_test_block_is_kept_after_a_long_checkout() -> None:
    lines = [f"checkout {i}" for i in range(logscan.CHECKOUT_MAX_LINES + 100)]
    lines += ["~~~ Running commands", "runner check", "--- Test log", "tests"]
    excerpt = scan([_log(lines)])

    assert not excerpt.checkout_complete
    assert len(excerpt.head) == logscan.CHECKOUT_MAX_LINES
    assert excerpt.pre_test == ("~~~ Running commands", "runner check", "--- Test log")
    assert excerpt.cmd_index == logscan.CHECKOUT_MAX_LINES + 100


def test_an_end_marker_before_the_commands_is_not_the_end() -> None:
    excerpt = scan(
        [
            _log(
                [
                    "The command exited with status 1",
                    "~~~ Running commands",
                    "check",
                    "user command error: exit 1",
                ]
            )
        ]
    )

    assert excerpt.end_index == 3
    assert excerpt.pre_test == ("~~~ Running commands", "check", "user command error: exit 1")


def test_the_last_section_names_what_a_running_gate_job_is_doing() -> None:
    excerpt = scan([_log(["--- :docker: Building rocm/base as ref", "step 3/40"])])

    assert excerpt.last_section == "--- :docker: Building rocm/base as ref"


def test_nul_bytes_never_reach_a_kept_line() -> None:
    """Postgres text and jsonb reject NUL: one in a log line would fail every
    commit until the job left the read horizon."""
    excerpt = scan([b"~~~ Running commands\nboom\x00bad\n"])

    assert excerpt.tail[-1] == "boombad"
    assert all("\x00" not in line for _, line in excerpt.numbered())
