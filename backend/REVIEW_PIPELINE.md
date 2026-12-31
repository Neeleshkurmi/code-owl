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

## API

Every endpoint needs `Authorization: Bearer <login token>`, except where noted.
"Paid" endpoints answer 402 until the account has added credits once.

| Endpoint | What it does |
|---|---|
| `GET /api/v1/auth/github/login`, `/github/callback`, `POST /api/v1/auth/token` | Open: log in with GitHub and get the token |
| `GET /api/v1/auth/me` | The logged-in user |
| `GET /api/v1/installations` | Accounts where the user installed Code Owl, and the install link |
| `GET /api/v1/repositories` | Paid: repositories Code Owl is installed on, fresh from GitHub |
| `GET /api/v1/repositories/{id}` | Paid: one repository |
| `GET /api/v1/repositories/{id}/pull-requests` | Paid: its pull requests, with review status and number of findings |
| `GET /api/v1/repositories/{id}/reviews?pull_request=5` | Paid: its reviews with every finding |
| `GET /api/v1/billing` | Balances, credit packs and prices |
| `GET /api/v1/billing/history` | Every change of the balance |
| `POST /api/v1/billing/orders` | Start a payment: `{"credits": 50}` |
| `POST /api/v1/billing/verify` | Finish it with the three values from Razorpay's checkout |
| `POST /api/v1/billing/webhook` | Razorpay's signature instead of a login |
| `POST /api/v1/webhooks/github` | GitHub's signature instead of a login |
| `GET /metrics` on the API and the worker | `METRICS_TOKEN` instead of a login |
| `GET /`, `/health` | Status |

`/docs` and `/openapi.json` are turned off. Users see their own GitHub account and
the organisations they administer; plain members see nothing of an organisation,
because they may not have access to all of its repositories.

## Credits

A review costs `CREDITS_PER_REVIEW`, taken before the first model call. Without
enough credits there is no model call, and the pull request gets one comment that
says why. Failed, incomplete and empty reviews are refunded. Credits belong to the
GitHub account that installed the App, so they survive a reinstall.

`BILLING_REQUIRED=false` turns all of this off: reviews are free and no endpoint
answers 402. It is on unless you set it.

To take payments, create API keys in Razorpay, turn on automatic capture, and add a
webhook for `order.paid` to `https://<api>/api/v1/billing/webhook`. To add credits
without a payment: `python -m app.grant_credits <github login> 50`.

## Run it

Copy `example.env` to `.env`, fill it in, then:

```bash
docker compose build api      # the other services use the same image
docker compose up --no-build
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
| Webhook response time in that burst of 150 | p99 334 ms | same file |
| Prompt tokens saved on a re-review | 62.4% overall, 70.2% median | [tokens.json](results/tokens.json) |
| Four complete reviews of a small real pull request (hosted `gpt-oss-120b`) | 18, 30, 44 and 44 s from webhook to finish, $0.001 to $0.002 each | [code-owl-test #2](https://github.com/Neeleshkurmi/code-owl-test/pull/2) |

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
