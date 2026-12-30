# Review pipeline

```mermaid
flowchart LR
    GH[GitHub] -->|webhook| API[API: verify, dedupe, queue]
    API --> S[(Redis Stream)]
    S --> H[Pick changed hunks]
    subgraph Worker
        H --> C[Add callers and definitions]
        C --> B[Bug agent]
        C --> X[Security agent]
        C --> P[Performance agent]
        B --> M[Merge and filter]
        X --> M
        P --> M
    end
    C <--> V[(ChromaDB)]
    M -->|one review| GH
    M --> DB[(Postgres)]
```

## How it stays correct

| Problem | What happens |
|---|---|
| GitHub sends the same delivery again | The delivery ID and the job are written in one Redis script, so it is queued once |
| A worker dies during a review | The job goes idle and another worker claims it after 60 seconds |
| A worker dies just after posting | The review carries a hidden run ID; the retry finds it and does not post again |
| Two pushes arrive close together | One review runs at a time per pull request, always on the latest commit |
| A job keeps failing | After 3 attempts it moves to the `codeowl:jobs:dead` stream, and GitHub can redeliver it |
| The API or Redis was down | `worker.redeliver` asks GitHub to resend failed deliveries, up to 4 attempts each |
| ChromaDB or one agent is down | The review goes ahead without it; a missing agent is named in the summary, and the next push is reviewed from the last complete review |

## Who can call what

| Endpoint | Needs |
|---|---|
| `/`, `/health`, `/api/v1/repositories`, `/api/v1/auth/me` | A login token |
| `/api/v1/webhooks/github` | GitHub's webhook signature |
| `/metrics` on the API and the worker | `METRICS_TOKEN` |
| `/api/v1/auth/github/login`, `/callback`, `/token` | Open: this is how a user logs in |
| `/docs`, `/openapi.json` | Turned off |

Users see only repositories of their own GitHub account. Repositories of an
organisation stay hidden until login links users to installations.

## Run it

Copy `example.env` to `.env`, fill it in, then:

```bash
docker compose up --build
```

No GPU is needed: the model is hosted (`OPENAI_BASE_URL`, `OPENAI_API_KEY`) and
the codebase index runs on the CPU. To send a real pull request to this computer:
`docker compose exec api python -m eval.send_pr owner/repo 12`

API on port 8000, Grafana on 3001 (user `admin`, password `GRAFANA_PASSWORD`).
More workers:
`docker compose up --scale worker=3`.

With a dedicated GPU, a local model works too: `ollama pull qwen2.5-coder:7b`, then
set `LLM_BACKEND=ollama`, `LLM_MODEL=qwen2.5-coder:7b` and `OLLAMA_NUM_PARALLEL=3`
(or the three agents wait for each other).

**Before you deploy an update:** run `alembic upgrade head` first. The API and the
Vercel worker need only `requirements.txt`. Codebase context needs
`requirements-worker.txt`, so it is off on Vercel.

## Measured results

| What | Result | File |
|---|---|---|
| 50 pull requests at once, 3 deliveries each, one worker killed | 50 reviews, 0 duplicates, 0 errors | [loadtest.json](results/loadtest.json) |
| Webhook response time in that burst of 150 | p99 393 ms | same file |
| Prompt tokens saved on a re-review | 62.4% overall, 70.2% median | [tokens.json](results/tokens.json) |
| Three complete reviews of a small real pull request (hosted `gpt-oss-120b`) | 18, 30 and 44 s from webhook to finish, about $0.001 each | [code-owl-test #2](https://github.com/Neeleshkurmi/code-owl-test/pull/2) |

The load test uses a fake GitHub and a fake model, so it measures the service and
not review quality or model speed. The token result replays this repository's own
history as 4-commit pull requests, with estimated token counts.

**Not measured yet:** relevant comments, false positives, and p95 review time on a
real model. They need your model and hand-made labels, as below.

## Measure review quality

Run these where the model runs, inside the `backend` folder:

```bash
pip install -r requirements-dev.txt

# 1. Is the model fast enough? Times a 500-line diff.
python -m eval.bench

# 2. Pick 50 test and 10 tuning pull requests from public repositories.
python -m eval.collect owner/repo owner/repo owner/repo

# 3. Adjust prompts and CONFIDENCE_* on the tuning set only, then delete
#    eval/data/results-*.jsonl.
python -m eval.run agents --split tune

# 4. Review the 50 with each version. Needs ChromaDB for the last two.
python -m eval.run baseline
python -m eval.run rag
python -m eval.run agents

# 5. Fill in the "relevant" column of eval/data/labels.csv, then score.
python -m eval.label
python -m eval.report --out results/evaluation.json
```

`baseline` to `rag` shows what codebase context adds. `rag` to `agents` shows what
the three agents and the filter change. Report the numbers you get, with the
interval: 50 pull requests give a rough figure, not an exact one.

Repeat the other measurements:

```bash
python -m loadtest.run --postgres postgresql+asyncpg://user:pass@localhost/codeowl_load --redis redis://localhost:6379/14 --out results/loadtest.json
python -m eval.replay .. --ref main --out results/tokens.json
```

## Tests

`pytest` needs Redis and Postgres. `TEST_DATABASE_URL` and `TEST_REDIS_URL` say
where. It wipes both, so use databases made for testing.

## Known limits

- Callers are found by name, not by type, so two functions with the same name are
  mixed up. Names defined in 4 or more places are ignored.
- Python, JavaScript and TypeScript are split into functions. Other languages get
  similar-code search only.
- The index follows the base commit of the latest review. Pull requests with
  different bases share it.
- Token budgets use an estimate of 3 bytes per token, not the model's tokenizer.
