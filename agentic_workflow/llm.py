"""Async OpenRouter client with retries and model fallbacks."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)

OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_TIMEOUT = httpx.Timeout(120.0, connect=30.0)


class LLMError(RuntimeError):
    """Raised when all models and retries are exhausted."""


async def _post_chat(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float = 0.7,
    max_tokens: int | None = None,
    json_mode: bool = False,
) -> str:
    """Call the OpenRouter chat completions endpoint. Raises on HTTP/transport errors."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/",  # OpenRouter wants a referer
        "X-Title": "Agentic Workflow",
    }

    response = await client.post(
        OPENROUTER_CHAT_URL, headers=headers, json=payload, timeout=DEFAULT_TIMEOUT
    )
    response.raise_for_status()
    data = response.json()
    return extract_content(data)


def _text_of(value: Any) -> str:
    """Coerce a provider content value (str | list of blocks | None) to text."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        pieces = []
        for block in value:
            if isinstance(block, dict):
                pieces.append(block.get("text", ""))
            elif isinstance(block, str):
                pieces.append(block)
        return "".join(pieces).strip()
    return ""


def extract_content(data: dict[str, Any]) -> str:
    """Pull usable text out of an OpenRouter chat-completion response.

    Reasoning models (e.g. ``deepseek-v4-pro``) may return ``message.content``
    as ``None`` with the answer in ``message.reasoning`` / ``message.reasoning_content``,
    and some providers return content as a list of blocks rather than a plain string.
    """
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"Unexpected OpenRouter response shape: {data!r}") from exc

    for candidate in (
        message.get("content"),
        message.get("reasoning"),
        message.get("reasoning_content"),
    ):
        text = _text_of(candidate)
        if text:
            return text

    finish = data.get("choices", [{}])[0].get("finish_reason")
    raise LLMError(
        f"Model returned empty content (finish_reason={finish!r}). "
        f"Response: {data!r}"
    )


async def complete(
    messages: list[dict[str, Any]],
    *,
    models: list[str],
    api_key: str,
    temperature: float = 0.7,
    max_tokens: int | None = None,
    max_retries: int = 3,
    validate: Callable[[str], None] | None = None,
    json_mode: bool = False,
) -> str:
    """Complete a chat with the first model that works, retrying transient failures.

    Tries each model in ``models``; for each model, retries up to ``max_retries``
    times on transient errors. If ``validate`` is given, the completion text is
    passed to it and a raised ``LLMError`` is treated as a failed attempt (so the
    retry loop and fallback models still get a chance). Returns the first
    successful completion text.
    """
    errors: list[str] = []

    async with httpx.AsyncClient() as client:
        for model in models:
            for attempt in range(1, max_retries + 1):
                try:
                    logger.info("LLM call: model=%s attempt=%d/%d", model, attempt, max_retries)
                    text = await _post_chat(
                        client,
                        api_key=api_key,
                        model=model,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        json_mode=json_mode,
                    )
                    if validate is not None:
                        validate(text)  # may raise LLMError for malformed output
                    return text
                except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                    # Don't retry 4xx auth/ratelimit-style permanent client errors beyond attempts.
                    status = getattr(exc, "response", None)
                    status_code = status.status_code if status is not None else None
                    msg = f"model={model} attempt={attempt}/{max_retries} status={status_code}: {exc}"
                    logger.warning(msg)
                    errors.append(msg)
                    if attempt < max_retries:
                        await asyncio.sleep(2**attempt)
                    else:
                        break  # move to next model
                except LLMError as exc:
                    # Structural/model-level failure (empty content, malformed JSON, ...).
                    # Don't abort the whole run — let the next attempt or a fallback model try.
                    msg = f"model={model} attempt={attempt}/{max_retries} LLM error: {exc}"
                    logger.warning(msg)
                    errors.append(msg)
                    if attempt < max_retries:
                        await asyncio.sleep(2**attempt)
                except Exception as exc:  # noqa: BLE001 - last-resort catch
                    msg = f"model={model} attempt={attempt}/{max_retries} unexpected: {exc}"
                    logger.warning(msg)
                    errors.append(msg)
                    if attempt < max_retries:
                        await asyncio.sleep(2**attempt)

    raise LLMError(
        "All OpenRouter models failed. Errors:\n" + "\n".join(errors[-10:])
    )


async def complete_json(
    messages: list[dict[str, Any]],
    *,
    models: list[str],
    api_key: str,
    temperature: float = 0.2,
    max_retries: int = 3,
    max_tokens: int = 4000,
    json_mode: bool = True,
) -> dict[str, Any]:
    """Complete and parse the response as a JSON object.

    Uses JSON-mode (``response_format``) when available, then falls back to
    extracting the first ```json ...``` fence or the whole text with json.loads.
    The parse runs inside ``complete``'s attempt loop (via ``validate``), so a
    malformed/empty/truncated response retries and falls back to the next model
    instead of silently killing the process.
    """
    def _validate(text: str) -> None:
        _parse_json_object(text)  # raises LLMError if not parseable

    response = await complete(
        messages,
        models=models,
        api_key=api_key,
        temperature=temperature,
        max_retries=max_retries,
        max_tokens=max_tokens,
        validate=_validate,
        json_mode=json_mode,
    )
    return _parse_json_object(response)


def _parse_json_object(text: Any) -> dict[str, Any]:
    if not isinstance(text, str):
        raise LLMError(
            "Model returned non-text content "
            f"({type(text).__name__}): {text!r}"
        )
    text = text.strip()
    if not text:
        raise LLMError("Model returned empty content (no JSON).")
    # Strip markdown fences if present.
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Find the first '{' and last '}' and try again.
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            data = _salvage_json_object(text[start : end + 1])
        else:
            raise LLMError(f"Model did not return JSON. Got:\n{text[:2000]}") from None

    if not isinstance(data, dict):
        raise LLMError(f"Expected a JSON object, got {type(data).__name__}: {data!r}")
    return data


def _salvage_json_object(candidate: str) -> dict[str, Any]:
    """Recover a JSON object truncated near the end (e.g. by ``max_tokens``).

    Repeatedly cut at the last comma, balance-close any dangling brackets, and
    retry — so a cut like ``{"a": [1, 2, 3`` salvages to ``{"a": [1, 2]}`` and a
    cut inside a ticket array salvages its valid prefix.
    """
    candidate = candidate.strip()
    for _ in range(50):
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            cut = candidate.rfind(",")
            prefix = candidate[:cut].rstrip() if cut != -1 else candidate
            nxt = prefix + _close_brackets(prefix)
            if nxt == candidate:
                break  # could not make progress; give up cleanly
            candidate = nxt
            continue
        if isinstance(data, dict):
            logger.warning("Recovered truncated JSON from model response")
            return data
        break
    raise LLMError(f"Model returned invalid/truncated JSON. Got:\n{candidate[:2000]}")


def _close_brackets(prefix: str) -> str:
    """Return the token string needed to balance ``prefix``'s unclosed JSON.

    Closes any dangling string first (so a cut like ``"title": "Hel`` becomes
    ``"title": "Hel"``), then appends the missing ``}``/``]``.
    """
    stack: list[str] = []
    in_string = False
    escape = False
    for ch in prefix:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]" and stack:
            stack.pop()
    closing = "".join("]" if open_ch == "[" else "}" for open_ch in reversed(stack))
    if in_string:
        closing = '"' + closing
    return closing