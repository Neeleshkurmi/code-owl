import json

import httpx
import pytest

from app.core.config import settings
from app.services import llm


ANSWER = {
    "id": "1", "object": "chat.completion", "created": 1, "model": "m",
    "choices": [{"index": 0, "finish_reason": "stop",
                 "message": {"role": "assistant", "content": '{"findings": []}'}}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
}  # fmt: skip


def answer(content):
    choice = {**ANSWER["choices"][0], "message": {"role": "assistant", "content": content}}
    return httpx.Response(200, json={**ANSWER, "choices": [choice]})


def chat(monkeypatch, *replies):
    """A ChatLLM whose endpoint gives these replies in order."""
    sent, waiting = [], list(replies)

    def reply(request):
        sent.append(json.loads(request.content))
        return waiting.pop(0)

    client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    from langchain_openai import ChatOpenAI

    monkeypatch.setattr(
        "langchain_openai.ChatOpenAI",
        lambda **options: ChatOpenAI(http_async_client=client, **options),
    )
    monkeypatch.setattr(settings, "llm_backend", "openai")
    monkeypatch.setattr(llm, "BUSY_WAITS", (0, 0))
    return llm.ChatLLM(), sent


def refused(code):
    return httpx.Response(402, json={"error": {"code": 402, "message": code}})


async def test_hosted_calls_limit_the_answer(monkeypatch):
    """Without a limit OpenRouter reserves credit for the longest answer."""
    model, sent = chat(monkeypatch, httpx.Response(200, json=ANSWER))
    output, usage = await model.review("bugs", "system", "prompt")
    assert output.findings == [] and usage.prompt_tokens == 5
    assert sent[0]["max_tokens"] == 4000 and "max_completion_tokens" not in sent[0]


async def test_waits_when_parallel_calls_use_up_the_credit(monkeypatch):
    busy = refused("in_flight_budget_exhausted")
    model, sent = chat(monkeypatch, busy, busy, httpx.Response(200, json=ANSWER))
    output, _ = await model.review("bugs", "system", "prompt")
    assert output.findings == [] and len(sent) == 3


async def test_an_empty_account_fails_at_once(monkeypatch):
    model, sent = chat(monkeypatch, refused("Insufficient credits"))
    with pytest.raises(Exception, match="Insufficient"):
        await model.review("bugs", "system", "prompt")
    assert len(sent) == 1


async def test_accepts_a_bare_list(monkeypatch):
    found = {"file": "a.py", "line": 1, "evidence": "x", "severity": "high",
             "message": "m", "confidence": 0.9}  # fmt: skip
    model, sent = chat(monkeypatch, answer(json.dumps([found])))
    output, _ = await model.review("bugs", "system", "prompt")
    assert output.findings[0].message == "m" and len(sent) == 1


async def test_asks_again_after_invalid_output(monkeypatch):
    model, sent = chat(monkeypatch, answer('{"findings": 3}'), answer('{"findings": []}'))
    output, _ = await model.review("bugs", "system", "prompt")
    assert output.findings == [] and len(sent) == 2


async def test_gives_up_after_two_invalid_answers(monkeypatch):
    model, sent = chat(monkeypatch, answer('{"findings": 3}'), answer('"no"'))
    with pytest.raises(llm.InvalidOutput):
        await model.review("bugs", "system", "prompt")
