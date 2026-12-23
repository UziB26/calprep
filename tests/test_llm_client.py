"""Tests for Spark auto-detection, telemetry headers, SSE chunk reassembly, and JSON extraction."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import SPARK_DEFAULT_BASE_URL, SPARK_DEFAULT_MODEL, Settings, normalize_base_url
from app.llm_client import AsyncLLMClient, extract_json_text, reassemble_sse_stream
from app.schemas import GeneratedMeetingPlan


def test_spark_auto_detection_variants() -> None:
    # 1. ej_* API key triggers Spark
    s1 = Settings(_env_file=None, LLM_API_KEY="ej_live_12345")
    assert s1.resolved_provider == "spark"
    assert s1.resolved_base_url == SPARK_DEFAULT_BASE_URL
    assert s1.resolved_model == SPARK_DEFAULT_MODEL
    assert s1.resolved_stream is True
    assert s1.provider_badge == "Spark · ornith-1.5-35b"

    # 2. ELENJICAL_API_KEY fallback triggers Spark
    s2 = Settings(_env_file=None, ELENJICAL_API_KEY="secret-elenjical")
    assert s2.resolved_provider == "spark"
    assert s2.resolved_api_key == "secret-elenjical"

    # 3. SPARK_API_KEY + ELENJICAL_API_URL without /v1 gets normalized
    s3 = Settings(
        _env_file=None,
        SPARK_API_KEY="spark-token",
        ELENJICAL_API_URL="https://spark.elenjical.com/",
    )
    assert s3.resolved_provider == "spark"
    assert s3.resolved_base_url == "https://spark.elenjical.com/v1"

    # 4. elenjical/ model prefix triggers Spark and strips prefix automatically
    s4 = Settings(_env_file=None, LLM_MODEL="elenjical/ornith-1.5-35b")
    assert s4.resolved_provider == "spark"
    assert s4.resolved_model == "ornith-1.5-35b"

    # 5. Seamless fallback to OpenAI / Gemini / Groq
    s_openai = Settings(_env_file=None, LLM_PROVIDER="openai", LLM_API_KEY="sk-abc")
    assert s_openai.resolved_provider == "openai"
    assert s_openai.resolved_stream is False
    assert s_openai.resolved_base_url == "https://api.openai.com/v1"

    s_gemini = Settings(_env_file=None, LLM_PROVIDER="gemini", LLM_API_KEY="AIza-test")
    assert s_gemini.resolved_provider == "gemini"
    assert "generativelanguage.googleapis.com" in s_gemini.resolved_base_url

    s_groq = Settings(_env_file=None, LLM_PROVIDER="groq", LLM_API_KEY="gsk_123")
    assert s_groq.resolved_provider == "groq"
    assert s_groq.resolved_base_url == "https://api.groq.com/openai/v1"


def test_normalize_base_url() -> None:
    assert normalize_base_url("https://appproxyspark-elenjicalsolutions.msappproxy.net") == (
        "https://appproxyspark-elenjicalsolutions.msappproxy.net/v1"
    )
    assert normalize_base_url("https://appproxyspark-elenjicalsolutions.msappproxy.net/v1/") == (
        "https://appproxyspark-elenjicalsolutions.msappproxy.net/v1"
    )


def test_spark_elenjical_headers() -> None:
    spark_settings = Settings(_env_file=None, SPARK_API_KEY="ej_abc")
    spark_client = AsyncLLMClient(spark_settings)
    headers = spark_client.build_headers(stage="plan-meetings", trace_id="trace-999")
    assert headers == {
        "X-Elenjical-Client": "calprep",
        "X-Elenjical-Prompt": "calprep:plan-meetings",
        "X-Elenjical-Prompt-Version": "1.0.0",
        "X-Elenjical-Trace": "trace-999",
    }

    openai_settings = Settings(_env_file=None, LLM_PROVIDER="openai", LLM_API_KEY="sk-123")
    openai_client = AsyncLLMClient(openai_settings)
    assert openai_client.build_headers(stage="plan-meetings") == {}


@pytest.mark.asyncio
async def test_sse_stream_reassembly() -> None:
    async def _fake_stream():
        # Chunk 1: reasoning content via model_extra (OpenAI SDK format for Spark/reasoning models)
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None, model_extra={"reasoning_content": "Analyzing agenda... "}
                    )
                )
            ],
            usage=None,
        )
        # Chunk 2: more reasoning + start of JSON content
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(delta=SimpleNamespace(content='{"ok": ', reasoning_content="done."))
            ],
            usage=None,
        )
        # Chunk 3: remainder of content
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="true}"))],
            usage=None,
        )
        # Chunk 4: final usage chunk (empty choices)
        yield SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45, total_tokens=165),
        )

    result = await reassemble_sse_stream(
        _fake_stream(),
        provider="spark",
        model="ornith-1.5-35b",
        trace_id="t-1",
    )
    assert result.content == '{"ok": true}'
    assert result.reasoning_content == "Analyzing agenda... done."
    assert result.usage.prompt_tokens == 120
    assert result.usage.completion_tokens == 45
    assert result.usage.total_tokens == 165


def test_reverse_fenced_json_extraction() -> None:
    raw = (
        "Here is an earlier draft:\n"
        "```json\n"
        '{"broken": true\n'
        "```\n"
        "And here is the final corrected JSON:\n"
        "```json\n"
        '{"event_uid": "e1", "priority": "high"}\n'
        "```\n"
    )
    extracted = extract_json_text(raw)
    assert extracted == '{"event_uid": "e1", "priority": "high"}'

    # Balanced-brace fallback without fences
    unfenced = 'Thinking complete. Final output: {"event_uid": "e2", "priority": "low"}'
    assert extract_json_text(unfenced) == '{"event_uid": "e2", "priority": "low"}'


@pytest.mark.asyncio
async def test_structured_completion_format_repair_retry() -> None:
    settings = Settings(
        _env_file=None, LLM_PROVIDER="openai", LLM_API_KEY="sk-test", LLM_STREAM="false"
    )

    valid_json = """```json
    {
      "event_uid": "evt-42",
      "meeting_category": "technical_review",
      "should_skip": false,
      "skip_reason": null,
      "recommended_prep_offset_days": 1,
      "prep_summary": "Review latency benchmarks.",
      "prep_items": ["Read RFC-042", "Check p99 dashboard"],
      "talking_points": ["Discuss retry queue tradeoffs"],
      "priority": "high",
      "estimated_prep_minutes": 20
    }
    ```"""

    fake_openai = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    side_effect=[
                        # First response is malformed JSON
                        SimpleNamespace(
                            choices=[
                                SimpleNamespace(message=SimpleNamespace(content="not valid json"))
                            ],
                            usage=SimpleNamespace(
                                prompt_tokens=10, completion_tokens=5, total_tokens=15
                            ),
                        ),
                        # Second response (format repair) is valid
                        SimpleNamespace(
                            choices=[SimpleNamespace(message=SimpleNamespace(content=valid_json))],
                            usage=SimpleNamespace(
                                prompt_tokens=20, completion_tokens=30, total_tokens=50
                            ),
                        ),
                    ]
                )
            )
        )
    )

    llm_client = AsyncLLMClient(settings, client=fake_openai)  # type: ignore[arg-type]
    plan, _ = await llm_client.complete_structured(
        messages=[{"role": "user", "content": "Plan this meeting"}],
        response_model=GeneratedMeetingPlan,
        json_template="{}",
        stage="plan-meetings",
    )

    assert plan.event_uid == "evt-42"
    assert plan.meeting_category == "technical_review"
    assert fake_openai.chat.completions.create.call_count == 2
