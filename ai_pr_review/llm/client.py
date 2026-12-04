"""Multi-provider LLM router.

Usage:
    response = asyncio.run(call_llm(request))
    response.emit_stderr(request.model_id)
    print(response.text)
"""

from __future__ import annotations

import dataclasses
import sys
from typing import Any

from ai_pr_review.credential_redaction import redact_credentials

from ._config import resolve_prompt_caching
from ._http import LLMContentError, LLMContextLengthError, LLMError, LLMTransientError
from .base import LLMRequest, LLMResponse

# Exit code for a provider "prompt is too long" rejection (#1056). agents/dispatch.py
# and orchestrate.py read it from FailedAgent.exit_code.
EXIT_PROMPT_TOO_LONG = 4


async def call_llm(req: LLMRequest, provider: str) -> LLMResponse:
    """Dispatch to the correct provider and return an LLMResponse.

    Exit codes:
      SystemExit(1) — permanent error
      SystemExit(2) — transient (retries exhausted)
      SystemExit(3) — content filter
      SystemExit(4) - the provider rejected the prompt as too long (#1056)
    """
    try:
        return await _dispatch(_redact_request(req), provider)
    except LLMContentError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(3) from exc
    except LLMContextLengthError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_PROMPT_TOO_LONG) from exc
    except LLMTransientError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except LLMError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def _redact_value(value: Any) -> Any:
    """Redact the text in a message turn: strings under ``text`` and ``content`` keys."""
    if isinstance(value, str):
        return redact_credentials(value)
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact_value(v) if k in ("text", "content") else v for k, v in value.items()}
    return value


def _redact_message(message: dict[str, Any]) -> dict[str, Any]:
    # An assistant turn must go back to the provider exactly as it came.
    if message.get("role") == "assistant":
        return message
    return _redact_value(message)  # type: ignore[no-any-return]


def _redact_request(req: LLMRequest) -> LLMRequest:
    """Return a copy of *req* with git credential material redacted from every prompt field.

    This is the one choke point for text sent to a model. It runs on every call, so
    context snippets, the manifest, the diff and tool results are all covered.
    """
    return dataclasses.replace(
        req,
        system_prompt=redact_credentials(req.system_prompt),
        user_message=redact_credentials(req.user_message),
        system_prefix=redact_credentials(req.system_prefix),
        cache_blocks=tuple(redact_credentials(b) for b in req.cache_blocks),
        messages=tuple(_redact_message(m) for m in req.messages),
    )


async def _dispatch(req: LLMRequest, provider: str) -> LLMResponse:
    if provider == "anthropic":
        from . import anthropic

        caching = resolve_prompt_caching(provider)
        return await anthropic.call(req, caching=caching)

    if provider in ("openai", "openai-compatible"):
        from . import openai

        return await openai.call(req, provider=provider)

    if provider == "google":
        from . import google

        return await google.call(req)

    if provider == "bedrock-proxy":
        from . import bedrock

        return await bedrock.call(req)

    raise LLMError(
        f"Unknown AI_PROVIDER '{provider}'. "
        "Valid values: anthropic | openai | openai-compatible | google | bedrock-proxy"
    )
