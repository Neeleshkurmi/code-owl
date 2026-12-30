"""A stand-in for GitHub and the model, for the load test only."""

import asyncio
import json
import random
import re
import time

from fastapi import FastAPI, Request, Response

app = FastAPI()
reviews: dict[int, list[dict]] = {}
MODEL_SECONDS = (0.5, 2.0)
GITHUB_SECONDS = (0.05, 0.3)


def diff(number: int) -> str:
    lines = [f"value_{i} = load({i})" for i in range(40)]
    lines[number % 40] = f"broken_{number} = 1 / 0"
    body = "\n".join(f"+{line}" for line in lines)
    return (
        f"diff --git a/f{number}.py b/f{number}.py\n--- /dev/null\n+++ b/f{number}.py\n"
        f"@@ -0,0 +1,40 @@\n{body}\n"
    )


@app.middleware("http")
async def slow(request: Request, call_next):
    if request.url.path.startswith(("/repos", "/app/installations")):
        await asyncio.sleep(random.uniform(*GITHUB_SECONDS))
    return await call_next(request)


@app.post("/app/installations/{installation}/access_tokens", status_code=201)
async def token(installation: int):
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    return {"token": "fake", "expires_at": expires}


@app.get("/app/installations/{installation}")
async def installation(installation: int):
    return {"id": installation, "account": {"id": 1, "login": "acme", "type": "User"}}


@app.get("/repos/{owner}/{repo}/pulls/{number}")
async def pull(owner: str, repo: str, number: int):
    return {
        "id": 10_000 + number, "number": number, "title": f"PR {number}", "body": None,
        "state": "open", "html_url": f"https://github.test/{number}",
        "base": {"ref": "main", "sha": "base"}, "head": {"ref": "f", "sha": f"head{number}"},
    }  # fmt: skip


@app.get("/repos/{owner}/{repo}/compare/{spec}")
async def compare(spec: str):
    return Response(diff(int(spec.rsplit("head", 1)[1])), media_type="text/plain")


@app.get("/repos/{owner}/{repo}/pulls/{number}/reviews")
async def list_reviews(number: int):
    return reviews.get(number, [])


@app.get("/repos/{owner}/{repo}/pulls/{number}/comments")
async def list_comments(number: int):
    return [c for review in reviews.get(number, []) for c in review["comments"]]


@app.post("/repos/{owner}/{repo}/pulls/{number}/reviews")
async def post_review(number: int, request: Request):
    reviews.setdefault(number, []).append(await request.json())
    return {"id": number}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    prompt = (await request.json())["messages"][-1]["content"]
    await asyncio.sleep(random.uniform(*MODEL_SECONDS))
    path = re.search(r"--- (\S+)", prompt)[1]
    line, code = re.search(r"(\d+) \+ (broken_\d+ = 1 / 0)", prompt).groups()
    finding = {
        "file": path, "line": int(line), "evidence": code, "severity": "high",
        "message": "Always raises ZeroDivisionError", "suggestion": None, "confidence": 0.95,
    }  # fmt: skip
    return {
        "id": "x", "object": "chat.completion", "created": 0, "model": "fake",
        "choices": [{
            "index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": json.dumps({"findings": [finding]})},
        }],
        "usage": {"prompt_tokens": 900, "completion_tokens": 60, "total_tokens": 960},
    }  # fmt: skip


@app.get("/state")
async def state():
    return {number: len(items) for number, items in reviews.items()}
