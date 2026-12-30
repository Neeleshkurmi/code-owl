import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Protocol

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import ValidationError

from app.core import metrics
from app.core.config import settings
from app.schemas.review import AgentOutput

logger = logging.getLogger(__name__)


# Seconds between tries when the endpoint has no credit left for one more
# parallel call. Room returns as soon as the other calls finish.
BUSY_WAITS = (10, 30, 60)


def _is_busy(error: Exception) -> bool:
    """OpenRouter's 402 for too many calls at once, not for an empty account."""
    return getattr(error, "status_code", None) == 402 and "in_flight" in str(error)


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.prompt_tokens + other.prompt_tokens,
            self.completion_tokens + other.completion_tokens,
            self.seconds + other.seconds,
        )


class InvalidOutput(Exception):
    pass


class LLM(Protocol):
    async def review(self, agent: str, system: str, prompt: str) -> tuple[AgentOutput, Usage]: ...


def _chat_model():
    if settings.llm_backend == "ollama":
        from langchain_ollama import ChatOllama

        return ChatOllama(
            model=settings.llm_model,
            base_url=settings.ollama_base_url,
            temperature=0,
            # Ollama cuts longer prompts without an error, so this must stay
            # above the prompt budget plus the output.
            num_ctx=settings.ollama_num_ctx,
            num_predict=settings.max_output_tokens,
            client_kwargs={"timeout": settings.llm_timeout_seconds},
        )

    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=settings.llm_model,
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url,
        temperature=0,
        timeout=settings.llm_timeout_seconds,
        max_retries=2,
        # Without a limit OpenRouter reserves credit for the longest possible
        # answer and refuses parallel calls. Sent by hand because LangChain
        # renames max_tokens to a name that not every endpoint knows.
        extra_body={"max_tokens": settings.hosted_max_output_tokens},
    )


class ChatLLM:
    """Ollama or an OpenAI-compatible endpoint, with validated output."""

    def __init__(self):
        needed = settings.prompt_token_budget + settings.max_output_tokens
        if settings.llm_backend == "ollama" and settings.ollama_num_ctx < needed:
            raise ValueError(
                f"OLLAMA_NUM_CTX must be at least {needed} "
                "(PROMPT_TOKEN_BUDGET + MAX_OUTPUT_TOKENS)"
            )
        self.model = _chat_model().with_structured_output(
            AgentOutput, method="json_schema", include_raw=True
        )
        self.slots = asyncio.Semaphore(settings.llm_max_parallel)

    async def _call(self, agent: str, messages: list) -> tuple[dict, float]:
        for wait in (*BUSY_WAITS, None):
            try:
                async with self.slots:
                    started = time.perf_counter()
                    reply = await self.model.ainvoke(messages)
                    return reply, time.perf_counter() - started
            except Exception as error:
                if wait is None or not _is_busy(error):
                    metrics.llm_failures.labels(agent).inc()
                    raise
            logger.warning("%s agent: no room for a parallel call, waiting %s s", agent, wait)
            await asyncio.sleep(wait)
        raise AssertionError("unreachable")

    async def review(self, agent: str, system: str, prompt: str) -> tuple[AgentOutput, Usage]:
        messages = [SystemMessage(system), HumanMessage(prompt)]
        total = Usage()
        error: Exception | None = None

        # One more try when the answer does not match the schema.
        for _ in range(2):
            try:
                reply, seconds = await self._call(agent, messages)
            except ValidationError as invalid:  # The OpenAI client validates too.
                error = invalid
                logger.warning("%s agent returned invalid output", agent)
                continue
            counts = getattr(reply["raw"], "usage_metadata", None) or {}
            usage = Usage(
                counts.get("input_tokens", 0), counts.get("output_tokens", 0), seconds
            )
            total += usage
            metrics.llm_seconds.labels(agent).observe(seconds)
            metrics.llm_tokens.labels(agent, "prompt").inc(usage.prompt_tokens)
            metrics.llm_tokens.labels(agent, "completion").inc(usage.completion_tokens)

            if reply["parsed"] is not None:
                return reply["parsed"], total
            error = reply["parsing_error"]
            metrics.llm_failures.labels(agent).inc()
            logger.warning("%s agent returned invalid output", agent)

        raise InvalidOutput(str(error))


def cost_usd(usage: Usage) -> float:
    """Ollama costs GPU time; a hosted model costs tokens."""
    if settings.llm_backend == "ollama":
        # Parallel calls share the GPU, so this is an upper bound.
        return usage.seconds / 3600 * settings.gpu_usd_per_hour
    return (
        usage.prompt_tokens * settings.prompt_usd_per_million
        + usage.completion_tokens * settings.completion_usd_per_million
    ) / 1_000_000
