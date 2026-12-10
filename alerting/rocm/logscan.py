"""Streaming reduction of one Buildkite job log to a `LogExcerpt` (pure).

The log is never held whole: chunks are split into lines as they arrive, and
only the head (to the end of the runner's pre-test checks), the last lines,
and lines matching keep patterns survive. Kept lines are cleaned like the
signature tables expect and have credentials redacted, since a matched line
is stored and posted.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone

from alerting.rocm.model import LogExcerpt

CMD_MARKER = "~~~ Running commands"
TEST_MARKER = re.compile(r"^--- Test log\b")
END_MARKER = re.compile(r"🚨 Error: |user command error: |The command exited with status -?\d+")
SECTION_MARKER = "--- "
# The runner's own output before the tests (280 to 700 lines seen).
PRE_TEST_MAX_LINES = 1200
# Bootstrap and checkout output before `~~~ Running commands`.
CHECKOUT_MAX_LINES = 1500
TAIL_LINES = 400
KEPT_MAX_LINES = 50
# Longer lines are cut to one character over, so a signature's `usable`
# check (at most 2,000 characters) still refuses them.
LINE_MAX_CHARS = 2000
# A raw line without a newline is dropped past this size.
RAW_LINE_MAX_BYTES = 256 * 1024

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_BK_TS = re.compile(r"\x1b_bk;t=(\d{10,19})\x07")
_REDACTIONS = (
    # Before the `authorization:` rule, which would hide the scheme word.
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9+/_.~=-]{12,}"), r"\1 [REDACTED]"),
    (re.compile(r"://[^/\s:@]+:[^/\s@]+@"), "://[REDACTED]@"),
    (
        re.compile(
            r"([?&](?:X-Amz-[A-Za-z-]+|Signature|sig|token|access_token|key|Expires"
            r"|AWSAccessKeyId|Policy|Key-Pair-Id|se|sp|sv|st)=)[^&\s\"']+"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}|\bgithub_pat_[A-Za-z0-9_]{16,}"), "[REDACTED]"),
    (re.compile(r"\bbk[a-z]{1,6}_[A-Za-z0-9]{16,}"), "[REDACTED]"),
    (re.compile(r"\b(?:xox[a-z]|xapp)-[A-Za-z0-9-]{12,}"), "[REDACTED]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"), "[REDACTED]"),
    (
        re.compile(r"(?i)\b(authorization|password|passwd|secret|api[_-]?key)(\s*[:=]\s*)\S+"),
        r"\1\2[REDACTED]",
    ),
    (
        re.compile(r"\b([A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY))(\s*[:=]\s*)\S+"),
        r"\1\2[REDACTED]",
    ),
)


def redact(line: str) -> str:
    for pattern, replacement in _REDACTIONS:
        line = pattern.sub(replacement, line)
    return line


class LogScanner:
    """Feed raw byte chunks, then call `excerpt()`."""

    def __init__(self, *, keep: Sequence[re.Pattern[str]] = ()) -> None:
        self._keep = tuple(keep)
        self._pending = bytearray()
        self._dropping = False
        self._count = 0
        self._head: list[str] = []
        self._head_open = True
        self._pre_test: list[str] = []
        self._tail: deque[str] = deque(maxlen=TAIL_LINES)
        self._kept: list[tuple[int, str]] = []
        self._cmd: int | None = None
        self._test: int | None = None
        self._end: int | None = None
        self._section: str | None = None
        self._stamp: float | None = None
        self._last_at: float | None = None
        self.bytes_read = 0

    def feed(self, chunk: bytes) -> None:
        self.bytes_read += len(chunk)
        start = 0
        while True:
            newline = chunk.find(b"\n", start)
            if newline < 0:
                self._buffer(chunk[start:])
                return
            self._buffer(chunk[start:newline])
            if not self._dropping:
                self._line(bytes(self._pending))
            self._pending.clear()
            self._dropping = False
            start = newline + 1

    def _buffer(self, piece: bytes) -> None:
        if self._dropping:
            return
        self._pending += piece
        if len(self._pending) > RAW_LINE_MAX_BYTES:
            # Keep the start of a runaway line; the rest is dropped.
            self._line(bytes(self._pending[:RAW_LINE_MAX_BYTES]))
            self._pending.clear()
            self._dropping = True

    def _line(self, raw: bytes) -> None:
        # Postgres text and jsonb reject NUL; a log line may carry one.
        text = raw.decode("utf-8", errors="replace").replace("\x00", "")
        stamps = _BK_TS.findall(text)
        if stamps:
            value = int(stamps[-1])
            while value > 10**13:
                value //= 1000
            self._stamp = value / 1000.0 if value > 10**11 else float(value)
            text = _BK_TS.sub("", text)
        text = _ANSI.sub("", text)
        if "\r" in text:
            parts = [part for part in text.split("\r") if part.strip()]
            text = parts[-1] if parts else ""
        text = text.rstrip()
        if not text:
            return
        if len(text) > LINE_MAX_CHARS:
            text = text[: LINE_MAX_CHARS + 1]
        index = self._count
        self._count += 1
        self._last_at = self._stamp
        self._markers(index, text)
        # Redaction runs once, in excerpt(), over the few lines kept.
        if self._head_open:
            self._head.append(text)
            # The head ends with `~~~ Running commands` or at its cap.
            self._head_open = self._cmd is None and index + 1 < CHECKOUT_MAX_LINES
        if self._in_pre_test(index):
            self._pre_test.append(text)
        if self._keep and len(self._kept) < KEPT_MAX_LINES:
            if any(pattern.search(text) for pattern in self._keep):
                self._kept.append((index, text))
        self._tail.append(text)

    def _in_pre_test(self, index: int) -> bool:
        """From `~~~ Running commands` through `--- Test log`, the end
        marker, or the cap, whichever comes first."""
        if self._cmd is None or index > self._cmd + PRE_TEST_MAX_LINES:
            return False
        closed_at = min(
            (mark for mark in (self._test, self._end) if mark is not None),
            default=None,
        )
        return closed_at is None or index <= closed_at

    def _markers(self, index: int, text: str) -> None:
        if self._cmd is None and text.startswith(CMD_MARKER):
            # The end marker counts from the commands on, as the signature
            # regions do; one seen during checkout is forgotten.
            self._cmd = index
            self._end = None
        elif (
            self._cmd is not None
            and self._test is None
            and index <= self._cmd + PRE_TEST_MAX_LINES
            and TEST_MARKER.match(text)
        ):
            self._test = index
        if self._end is None and END_MARKER.search(text):
            self._end = index
        if text.startswith(SECTION_MARKER):
            self._section = text

    def excerpt(self) -> LogExcerpt:
        if self._pending and not self._dropping:
            self._line(bytes(self._pending))
            self._pending.clear()
        tail = tuple(redact(line) for line in self._tail)
        return LogExcerpt(
            head=tuple(redact(line) for line in self._head),
            checkout_complete=self._head_open or (
                self._cmd is not None and self._cmd < len(self._head)
            ),
            pre_test=tuple(redact(line) for line in self._pre_test),
            tail=tail,
            tail_start=self._count - len(tail),
            kept=tuple((index, redact(line)) for index, line in self._kept),
            line_count=self._count,
            cmd_index=self._cmd,
            test_index=self._test,
            end_index=self._end,
            last_section=redact(self._section) if self._section else None,
            last_line_at=(
                datetime.fromtimestamp(self._last_at, timezone.utc)
                if self._last_at is not None
                else None
            ),
        )


def scan(chunks: Iterable[bytes], *, keep: Sequence[re.Pattern[str]] = ()) -> LogExcerpt:
    scanner = LogScanner(keep=keep)
    for chunk in chunks:
        scanner.feed(chunk)
    return scanner.excerpt()
