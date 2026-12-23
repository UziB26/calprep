"""Provider-agnostic AsyncOpenAI LLM client with Spark by Elenjical telemetry & streaming."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import uuid
from collections.abc import AsyncIterable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI
from pydantic import BaseModel, ValidationError

from app.config import Settings

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

PROMPT_VERSION = "1.0.0"
CLIENT_NAME = "calprep"

FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass
class LLMResponse:
    content: str
    reasoning_content: str = ""
    usage: TokenUsage = field(default_factory=TokenUsage)
    provider: str = "spark"
    model: str = "ornith-1.5-35b"
    trace_id: str = ""


def extract_json_text(raw_text: str) -> str:
    """Extract JSON payload using reverse fenced-block scanning with balanced-brace fallback.

    Scanning fenced blocks in reverse ensures any preamble or earlier examples in model
    output are skipped in favor of the final JSON object.
    """
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty LLM response; no JSON found.")

    # 1. Reverse scan all markdown fenced code blocks
    fenced_blocks = FENCED_JSON_RE.findall(text)
    for block in reversed(fenced_blocks):
        candidate = block.strip()
        if not candidate:
            continue
        try:
            json.loads(candidate)
            return candidate
        except json.JSONDecodeError:
            continue

    # 2. Try parsing the entire text directly
    try:
        json.loads(text)
        return text
    except json.JSONDecodeError:
        pass

    # 3. Reverse balanced-brace scan for the last valid JSON object/array
    for closing, opening in (("}", "{"), ("]", "[")):
        end_idx = text.rfind(closing)
        while end_idx != -1:
            depth = 0
            in_string = False
            escape = False
            for idx in range(end_idx, -1, -1):
                ch = text[idx]
                if escape:
                    escape = False
                    continue
                if ch == "\\":
                    escape = True
                    continue
                if ch == '"':
                    in_string = not in_string
                    continue
                if in_string:
                    continue
                if ch == closing:
                    depth += 1
                elif ch == opening:
                    depth -= 1
                    if depth == 0:
                        candidate = text[idx : end_idx + 1]
                        try:
                            json.loads(candidate)
                            return candidate
                        except json.JSONDecodeError:
                            break
            end_idx = text.rfind(closing, 0, end_idx)

    raise ValueError(f"Could not extract valid JSON from LLM output: {text[:200]!r}")


def _extract_reasoning_from_delta(delta: Any) -> str:
    """Safely extract reasoning_content from an OpenAI-compatible streaming delta."""
    val = getattr(delta, "reasoning_content", None)
    if isinstance(val, str):
        return val
    extra = getattr(delta, "model_extra", None)
    if isinstance(extra, dict) and isinstance(extra.get("reasoning_content"), str):
        return extra["reasoning_content"]
    if isinstance(delta, dict) and isinstance(delta.get("reasoning_content"), str):
        return delta["reasoning_content"]
    return ""


def _extract_content_from_delta(delta: Any) -> str:
    val = getattr(delta, "content", None)
    if isinstance(val, str):
        return val
    if isinstance(delta, dict) and isinstance(delta.get("content"), str):
        return delta["content"]
    return ""


async def reassemble_sse_stream(
    stream: AsyncIterable[Any],
    *,
    provider: str = "spark",
    model: str = "ornith-1.5-35b",
    trace_id: str = "",
) -> LLMResponse:
    """Reassemble delta.content, reasoning_content, and token usage from an SSE stream."""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    usage = TokenUsage()

    async for chunk in stream:
        chunk_usage = getattr(chunk, "usage", None)
        if chunk_usage is None and isinstance(chunk, dict):
            chunk_usage = chunk.get("usage")
        if chunk_usage is not None:
            if isinstance(chunk_usage, dict):
                usage.prompt_tokens = int(chunk_usage.get("prompt_tokens") or usage.prompt_tokens)
                usage.completion_tokens = int(
                    chunk_usage.get("completion_tokens") or usage.completion_tokens
                )
                usage.total_tokens = int(chunk_usage.get("total_tokens") or usage.total_tokens)
            else:
                usage.prompt_tokens = int(
                    getattr(chunk_usage, "prompt_tokens", 0) or usage.prompt_tokens
                )
                usage.completion_tokens = int(
                    getattr(chunk_usage, "completion_tokens", 0) or usage.completion_tokens
                )
                usage.total_tokens = int(
                    getattr(chunk_usage, "total_tokens", 0) or usage.total_tokens
                )

        choices = getattr(chunk, "choices", None)
        if choices is None and isinstance(chunk, dict):
            choices = chunk.get("choices")
        if not choices:
            continue

        first_choice = choices[0]
        delta = getattr(first_choice, "delta", None)
        if delta is None and isinstance(first_choice, dict):
            delta = first_choice.get("delta")
        if delta is None:
            continue

        content_piece = _extract_content_from_delta(delta)
        if content_piece:
            content_parts.append(content_piece)

        reasoning_piece = _extract_reasoning_from_delta(delta)
        if reasoning_piece:
            reasoning_parts.append(reasoning_piece)

    return LLMResponse(
        content="".join(content_parts),
        reasoning_content="".join(reasoning_parts),
        usage=usage,
        provider=provider,
        model=model,
        trace_id=trace_id,
    )


class AsyncLLMClient:
    """Provider-agnostic AsyncOpenAI wrapper with Spark by Elenjical telemetry & retry policy."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: AsyncOpenAI | None = None,
        max_retry_attempts: int = 3,
        base_backoff_seconds: float = 1.0,
    ) -> None:
        self.settings = settings
        self.provider = settings.resolved_provider
        self.model = settings.resolved_model
        self.base_url = settings.resolved_base_url
        self.stream_enabled = settings.resolved_stream
        self.max_retry_attempts = max_retry_attempts
        self.base_backoff_seconds = base_backoff_seconds

        self._client = client or AsyncOpenAI(
            api_key=settings.resolved_api_key or "not-configured",
            base_url=self.base_url,
            timeout=settings.LLM_TIMEOUT_SECONDS,
            max_retries=0,
        )

    def build_headers(self, stage: str, trace_id: str | None = None) -> dict[str, str]:
        """Build provider headers; injects X-Elenjical-* telemetry headers for Spark."""
        if self.provider != "spark":
            return {}
        return {
            "X-Elenjical-Client": CLIENT_NAME,
            "X-Elenjical-Prompt": f"{CLIENT_NAME}:{stage}",
            "X-Elenjical-Prompt-Version": PROMPT_VERSION,
            "X-Elenjical-Trace": trace_id or str(uuid.uuid4()),
        }

    def _compute_retry_delay(self, attempt: int, exc: Exception) -> float:
        """Honor Retry-After header when present, otherwise use jittered exponential backoff."""
        if isinstance(exc, APIStatusError) and exc.response is not None:
            retry_after = exc.response.headers.get("retry-after") or exc.response.headers.get(
                "Retry-After"
            )
            if retry_after:
                try:
                    return max(0.1, float(retry_after))
                except ValueError:
                    pass
        base = self.base_backoff_seconds * (2**attempt)
        jitter = random.uniform(0.0, base * 0.4)
        return base + jitter

    def _should_retry(self, exc: Exception) -> bool:
        if isinstance(exc, (APIConnectionError, APITimeoutError)):
            return True
        if isinstance(exc, APIStatusError):
            return exc.status_code == 429 or exc.status_code >= 500
        return False

    async def _create_completion(
        self,
        messages: list[dict[str, str]],
        *,
        stage: str,
        trace_id: str,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        headers = self.build_headers(stage=stage, trace_id=trace_id)

        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": self.stream_enabled,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if headers:
            kwargs["extra_headers"] = headers
        if self.provider == "spark" and self.settings.LLM_REASONING_EFFORT:
            kwargs["extra_body"] = {"reasoning_effort": self.settings.LLM_REASONING_EFFORT}
        if self.stream_enabled:
            kwargs["stream_options"] = {"include_usage": True}

        last_exc: Exception | None = None
        for attempt in range(self.max_retry_attempts + 1):
            try:
                response = await self._client.chat.completions.create(**kwargs)
                if self.stream_enabled:
                    return await reassemble_sse_stream(
                        response,
                        provider=self.provider,
                        model=self.model,
                        trace_id=trace_id,
                    )

                choice = response.choices[0]
                msg = choice.message
                content = msg.content or ""
                reasoning = _extract_reasoning_from_delta(msg)
                usage = TokenUsage()
                if getattr(response, "usage", None):
                    usage = TokenUsage(
                        prompt_tokens=int(response.usage.prompt_tokens or 0),
                        completion_tokens=int(response.usage.completion_tokens or 0),
                        total_tokens=int(response.usage.total_tokens or 0),
                    )
                return LLMResponse(
                    content=content,
                    reasoning_content=reasoning,
                    usage=usage,
                    provider=self.provider,
                    model=self.model,
                    trace_id=trace_id,
                )
            except Exception as exc:
                last_exc = exc
                if attempt >= self.max_retry_attempts or not self._should_retry(exc):
                    raise
                delay = self._compute_retry_delay(attempt, exc)
                logger.warning(
                    "LLM request failed (provider=%s, stage=%s, attempt=%d): %s. Retrying in %.2fs",
                    self.provider,
                    stage,
                    attempt + 1,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)

        assert last_exc is not None
        raise last_exc

    async def complete_text(
        self,
        messages: list[dict[str, str]],
        *,
        stage: str,
        trace_id: str | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        """Run a text completion request with retry/backoff and Spark telemetry."""
        effective_trace = trace_id or str(uuid.uuid4())
        return await self._create_completion(
            messages=messages,
            stage=stage,
            trace_id=effective_trace,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def complete_structured(
        self,
        messages: list[dict[str, str]],
        *,
        response_model: type[T],
        json_template: str,
        stage: str,
        trace_id: str | None = None,
        temperature: float = 0.15,
    ) -> tuple[T, LLMResponse]:
        """Request a structured Pydantic v2 model with 1 automatic format-repair retry."""
        effective_trace = trace_id or str(uuid.uuid4())
        llm_resp = await self._create_completion(
            messages=messages,
            stage=stage,
            trace_id=effective_trace,
            temperature=temperature,
        )

        try:
            json_str = extract_json_text(llm_resp.content)
            parsed = response_model.model_validate_json(json_str)
            return parsed, llm_resp
        except (ValueError, ValidationError) as first_err:
            logger.info(
                "Structured output validation failed (stage=%s); attempting format repair: %s",
                stage,
                first_err,
            )
            repair_messages = [
                *messages,
                {"role": "assistant", "content": llm_resp.content},
                {
                    "role": "user",
                    "content": (
                        "Your previous output could not be parsed into the required JSON.\n"
                        f"Error: {first_err}\n\n"
                        "Respond with ONLY one valid JSON object in a ```json fenced block "
                        "matching this exact shape and field types:\n"
                        f"```json\n{json_template}\n```"
                    ),
                },
            ]
            repaired_resp = await self._create_completion(
                messages=repair_messages,
                stage=stage,
                trace_id=effective_trace,
                temperature=0.0,
            )
            json_str = extract_json_text(repaired_resp.content)
            parsed = response_model.model_validate_json(json_str)
            return parsed, repaired_resp

    async def health_check(self) -> LLMResponse:
        """Perform a lightweight live connectivity check against the configured LLM."""
        return await self.complete_text(
            messages=[
                {"role": "system", "content": "Reply with exactly: OK"},
                {"role": "user", "content": "Health check"},
            ],
            stage="healthcheck",
            temperature=0.0,
            max_tokens=16,
        )

    async def close(self) -> None:
        await self._client.close()
