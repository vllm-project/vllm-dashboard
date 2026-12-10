"""Tests for the stdlib Anthropic Messages API client (Opus 5.5)."""

from __future__ import annotations

import json
from typing import Any, Mapping

import pytest

from alerting.anthropic import (
    AnthropicHttpResponse,
    AnthropicPRJudge,
    AnthropicTransientError,
    UrllibAnthropicTransport,
    _NoRedirectHandler,
)


class FakeTransport:
    def __init__(self, response: AnthropicHttpResponse | Exception) -> None:
        self._response = response
        self.calls: list[dict[str, Any]] = []

    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout_seconds: float,
    ) -> AnthropicHttpResponse:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout_seconds": timeout_seconds,
            }
        )
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def _ok_body(text: str, model: str = "claude-opus-5-5-20261101") -> bytes:
    return json.dumps(
        {"model": model, "content": [{"type": "text", "text": text}]}
    ).encode("utf-8")


def test_judge_sends_opus_5_5_medium_effort_and_parses_verdict() -> None:
    transport = FakeTransport(
        AnthropicHttpResponse(
            status=200,
            body=_ok_body(
                '{"verdict": "confirmed_attack", "reason": "Downloads cryptominer from bare IP."}'
            ),
        )
    )
    judge = AnthropicPRJudge(
        api_key="sk-ant-test",
        base_url="https://api.anthropic.com/",
        transport=transport,
    )

    result = judge.judge(system_prompt="sys", user_prompt="diff")

    assert result.verdict == "confirmed_attack"
    assert result.reason == "Downloads cryptominer from bare IP."
    assert result.model == "claude-opus-5-5-20261101"
    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["url"] == "https://api.anthropic.com/v1/messages"
    assert call["timeout_seconds"] == 120.0
    assert call["headers"] == {
        "x-api-key": "sk-ant-test",
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    assert call["payload"] == {
        "model": "claude-opus-5-5",
        "max_tokens": 1024,
        "system": "sys",
        "messages": [{"role": "user", "content": "diff"}],
        "output_config": {"effort": "medium"},
    }


def test_judge_handles_needs_review_and_ignores_non_text_content_blocks() -> None:
    body = json.dumps(
        {
            "content": [
                {"type": "thinking", "text": "ignored"},
                "not-a-dict",
                {"type": "text", "text": '{"verdict": "needs_review", "reason": "  Check pin.  "}'},
            ]
        }
    ).encode("utf-8")
    transport = FakeTransport(AnthropicHttpResponse(status=200, body=body))
    judge = AnthropicPRJudge(api_key="sk-ant-test", transport=transport)

    result = judge.judge(system_prompt="sys", user_prompt="diff")
    assert result.verdict == "needs_review"
    assert result.reason == "Check pin."
    assert result.model == "claude-opus-5-5"


def test_no_redirect_handler_refuses_redirects() -> None:
    handler = _NoRedirectHandler()
    with pytest.raises(AnthropicTransientError, match="302"):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.test")  # type: ignore[arg-type]


def test_judge_strips_markdown_json_fences() -> None:
    transport = FakeTransport(
        AnthropicHttpResponse(
            status=200,
            body=_ok_body('```json\n{"verdict": "benign", "reason": "Normal test fix."}\n```'),
        )
    )
    judge = AnthropicPRJudge(api_key="sk-ant-test", transport=transport)

    result = judge.judge(system_prompt="sys", user_prompt="diff")
    assert result.verdict == "benign"
    assert result.reason == "Normal test fix."


@pytest.mark.parametrize("status", [199, 300, 401, 429, 500, 503])
def test_judge_raises_transient_error_on_http_failure(status: int) -> None:
    transport = FakeTransport(
        AnthropicHttpResponse(status=status, body=b'{"error": "unavailable"}')
    )
    judge = AnthropicPRJudge(api_key="sk-ant-test", transport=transport)

    with pytest.raises(AnthropicTransientError, match=f"HTTP {status}"):
        judge.judge(system_prompt="sys", user_prompt="diff")


@pytest.mark.parametrize(
    "raw_body",
    [
        b"not json",
        b"[]",
        json.dumps({"content": []}).encode("utf-8"),
        _ok_body("not json verdict"),
        _ok_body('{"verdict": [], "reason": "bad"}'),
        _ok_body('{"verdict": {"a": 1}, "reason": "bad"}'),
        _ok_body('{"verdict": "unknown", "reason": "bad"}'),
        _ok_body('{"verdict": "benign", "reason": "   "}'),
    ],
)
def test_judge_raises_transient_error_on_malformed_response(raw_body: bytes) -> None:
    transport = FakeTransport(AnthropicHttpResponse(status=200, body=raw_body))
    judge = AnthropicPRJudge(api_key="sk-ant-test", transport=transport)

    with pytest.raises(AnthropicTransientError):
        judge.judge(system_prompt="sys", user_prompt="diff")


def test_judge_rejects_empty_key_bad_effort_and_non_https_url() -> None:
    with pytest.raises(ValueError, match="API key"):
        AnthropicPRJudge(api_key="   ")
    with pytest.raises(ValueError, match="effort"):
        AnthropicPRJudge(api_key="sk-ant-test", effort="extreme")
    with pytest.raises(ValueError, match="HTTPS"):
        AnthropicPRJudge(api_key="sk-ant-test", base_url="http://api.anthropic.com")


def test_urllib_transport_rejects_non_https_url() -> None:
    transport = UrllibAnthropicTransport()
    with pytest.raises(ValueError, match="HTTPS"):
        transport.post(
            "http://example.com/v1/messages",
            headers={},
            payload={},
            timeout_seconds=1.0,
        )
