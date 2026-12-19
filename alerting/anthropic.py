"""Stdlib HTTPS client for the Anthropic Messages API (Opus 5.5 verifier).

Uses Python's standard library with explicit HTTPS enforcement and redirect
refusal so API credentials are never forwarded across redirects.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_PR_SECURITY_MODEL = "claude-opus-5-5"
DEFAULT_PR_SECURITY_EFFORT = "medium"
ANTHROPIC_API_VERSION = "2023-06-01"
VALID_EFFORTS = frozenset({"low", "medium", "high"})

_CODE_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class AnthropicTransientError(RuntimeError):
    """Raised when the Anthropic API is unavailable or returns an unusable response.

    The PR security watcher treats this as an outage: it holds the PR head for
    retry on the next poll instead of misclassifying it as an attack.
    """


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        raise AnthropicTransientError(
            f"Anthropic request refused HTTP {code} redirect"
        )


@dataclass(frozen=True)
class AnthropicHttpResponse:
    status: int
    body: bytes


class AnthropicHttpTransport(Protocol):
    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout_seconds: float,
    ) -> AnthropicHttpResponse: ...


class UrllibAnthropicTransport:
    """HTTPS-only, no-redirect JSON POST transport."""

    def __init__(self) -> None:
        self._opener: OpenerDirector = build_opener(_NoRedirectHandler())

    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout_seconds: float,
    ) -> AnthropicHttpResponse:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError(f"Anthropic URL must be HTTPS with host: {url!r}")
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=dict(headers),
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=timeout_seconds) as response:
                return AnthropicHttpResponse(
                    status=int(response.status),
                    body=response.read(),
                )
        except HTTPError as exc:
            return AnthropicHttpResponse(status=int(exc.code), body=exc.read())
        except URLError as exc:
            raise AnthropicTransientError(
                f"Anthropic network error: {exc.reason}"
            ) from exc
        except TimeoutError as exc:
            raise AnthropicTransientError("Anthropic request timed out") from exc


@dataclass(frozen=True)
class JudgeVerdictResult:
    """Structured verdict parsed from the model response."""

    verdict: str
    reason: str
    model: str


class AnthropicPRJudge:
    """Calls Anthropic Messages API with Opus 5.5 (medium effort) for PR judging."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_PR_SECURITY_MODEL,
        effort: str = DEFAULT_PR_SECURITY_EFFORT,
        base_url: str = DEFAULT_ANTHROPIC_BASE_URL,
        timeout_seconds: float = 120.0,
        max_tokens: int = 1024,
        transport: AnthropicHttpTransport | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Anthropic API key must not be empty")
        if effort not in VALID_EFFORTS:
            raise ValueError(
                f"Anthropic effort must be one of {sorted(VALID_EFFORTS)}: {effort!r}"
            )
        parsed = urlparse(base_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError(f"Anthropic base_url must be HTTPS: {base_url!r}")
        self._api_key = api_key
        self._model = model
        self._effort = effort
        self._messages_url = f"{base_url.rstrip('/')}/v1/messages"
        self._timeout_seconds = timeout_seconds
        self._max_tokens = max_tokens
        self._transport = transport or UrllibAnthropicTransport()

    def judge(self, *, system_prompt: str, user_prompt: str) -> JudgeVerdictResult:
        """Send one diff + context prompt and return a structured verdict."""
        payload: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
            "output_config": {"effort": self._effort},
        }
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            "content-type": "application/json",
        }
        response = self._transport.post(
            self._messages_url,
            headers=headers,
            payload=payload,
            timeout_seconds=self._timeout_seconds,
        )
        if response.status < 200 or response.status >= 300:
            snippet = response.body.decode("utf-8", errors="replace")[:200]
            raise AnthropicTransientError(
                f"Anthropic HTTP {response.status}: {snippet}"
            )
        try:
            body = json.loads(response.body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AnthropicTransientError("Anthropic returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise AnthropicTransientError("Anthropic response must be a JSON object")
        text = _extract_text_blocks(body.get("content"))
        verdict, reason = _parse_verdict_json(text)
        returned_model = body.get("model")
        model_name = returned_model if isinstance(returned_model, str) else self._model
        return JudgeVerdictResult(verdict=verdict, reason=reason, model=model_name)


def _extract_text_blocks(content: Any) -> str:
    if not isinstance(content, list):
        raise AnthropicTransientError("Anthropic response missing content list")
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    combined = "\n".join(parts).strip()
    if not combined:
        raise AnthropicTransientError("Anthropic response contained no text blocks")
    return combined


def _parse_verdict_json(raw_text: str) -> tuple[str, str]:
    cleaned = _CODE_FENCE.sub("", raw_text.strip()).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise AnthropicTransientError(
            f"Anthropic verdict was not valid JSON: {cleaned[:120]}"
        ) from exc
    if not isinstance(parsed, dict):
        raise AnthropicTransientError("Anthropic verdict JSON must be an object")
    verdict = parsed.get("verdict")
    reason = parsed.get("reason")
    if not isinstance(verdict, str) or verdict not in {
        "benign",
        "needs_review",
        "confirmed_attack",
    }:
        raise AnthropicTransientError(f"Unexpected verdict value: {verdict!r}")
    if not isinstance(reason, str) or not reason.strip():
        raise AnthropicTransientError("Anthropic verdict missing non-empty reason")
    return verdict, reason.strip()
