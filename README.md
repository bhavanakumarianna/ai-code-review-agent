# AI Code Review Agent

A FastAPI service that reviews GitHub pull requests like a senior engineer. It reads the PR diff through the GitHub API. **Claude with tool calling** then reviews the code for **bugs, security, and performance**, and posts line comments on the PR. You can start a review two ways:

- **On demand:** send a PR link to `POST /reviews` and get the review back as JSON.
- **Automatically:** GitHub calls `POST /webhooks/github` when a PR is opened or updated, and the agent posts its comments on the PR.

---

## Architecture

```
  Developer                                   GitHub
     │ POST /reviews {pr_url}                    │ POST /webhooks/github (PR opened)
     │ Authorization: Bearer <API_AUTH_TOKEN>    │ X-Hub-Signature-256: sha256=...
     ▼                                           ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ FastAPI app (app/main.py)                                                │
│   /reviews: check Bearer token → review now → return JSON                │
│   /webhooks/github: check HMAC signature → reply 202 → review in         │
│   background and post comments                                           │
└──────────────────────────────────────────────────────────────────────────┘
                                   │
                                   ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ ReviewAgent (app/agent.py): the tool-calling loop                        │
│   1. fetch the PR once from GitHub (app/github_client.py)                │
│   2. send the task + tool definitions ─────────────►  Claude API         │
│   3. Claude asks for a tool call ◄──────────────────  (claude-opus-5-5)  │
│   4. run the tool, send the result back ───────────►                     │
│   5. repeat until Claude returns the final review JSON                   │
└──────────────────────────────────────────────────────────────────────────┘
        │                          │                           │
        ▼                          ▼                           ▼
┌────────────────┐   ┌──────────────────────────┐   ┌──────────────────────┐
│ get_pr_diff    │   │ analyze_code             │   │ post_review_comment  │
│ title, body,   │   │ rule-based checks on     │   │ checks the line is   │
│ diff with new- │   │ added lines: secrets,    │   │ in the diff, then    │
│ file line      │   │ SQL/shell injection,     │   │ POSTs a line comment │
│ numbers        │   │ N+1 loops, bare except…  │   │ via the GitHub API   │
└────────────────┘   └──────────────────────────┘   └──────────────────────┘
                                   │
                                   ▼
        { summary, verdict, comments: [{path, line, severity, category, body}] }
```

**How it works:**

1. **Request.** A developer calls `/reviews` with a PR link, or GitHub calls the webhook. Both routes are authenticated: a Bearer token for `/reviews`, and an HMAC-SHA256 signature on the raw body for webhooks.
2. **Fetch.** The agent fetches the PR details and every changed file's diff from the GitHub REST API. It does this once per review.
3. **Agent loop.** Claude receives the task and the tool definitions. It decides which tools to call. The app runs them and sends the results back, until Claude is done. A step limit (`MAX_AGENT_STEPS`) stops runaway loops.
4. **Tools.**
   - `get_pr_diff` returns the diff with the **new-file line number** on every line. GitHub only accepts comments on lines that are in the diff, so Claude needs these numbers.
   - `analyze_code` runs fast regex/heuristic checks on the lines a file *adds*. The results are hints that Claude must confirm.
   - `post_review_comment` checks that the line really is in the diff and isn't a duplicate, then posts it on the PR.
5. **Result.** **Structured outputs** (`output_config.format` with a JSON schema) make the final review always parse into the response model.

**Webhook timing:** GitHub gives a webhook 10 seconds to respond, and a review takes longer. So the webhook replies `202 Accepted` right away and runs the review as a background task.

---

## Project structure

```
ai-code-review-agent/
├── app/
│   ├── main.py            # FastAPI: /health, /reviews (Bearer auth), /webhooks/github (HMAC)
│   ├── agent.py           # Claude tool-calling loop, system prompt, final review schema
│   ├── tools.py           # get_pr_diff, analyze_code, post_review_comment
│   ├── github_client.py   # GitHub REST client + unified diff parser (line numbers)
│   ├── schemas.py         # Pydantic request/response models
│   └── config.py          # Settings and tokens read from environment / .env
├── examples/
│   ├── review_request.json   # Body for POST /reviews
│   └── vulnerable_code.py    # Deliberately buggy file to open a demo PR with
├── tests/                 # Offline tests: fake GitHub (httpx MockTransport) + fake Claude
├── Dockerfile
├── requirements.txt / requirements-dev.txt
└── .env.example           # Template for your tokens (copy to .env)
```

---

## Setup

**Prerequisites:** Python 3.12, an [Anthropic API key](https://console.anthropic.com/) with credits, and a GitHub account.

```bash
git clone <your-repo-url> ai-code-review-agent
cd ai-code-review-agent

python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

cp .env.example .env     # then fill in the 4 values below
uvicorn app.main:app --reload
```

Interactive API docs: http://localhost:8000/docs

### The tokens in `.env`

| Variable | What it is | How to get it |
|---|---|---|
| `ANTHROPIC_API_KEY` | Claude API key | Console → API Keys |
| `GITHUB_TOKEN` | Lets the agent read PRs and post comments | GitHub → Settings → Developer settings → Fine-grained tokens. Select your test repo. Permissions: **Pull requests: Read and write**, **Contents: Read** |
| `GITHUB_WEBHOOK_SECRET` | Shared secret that proves webhooks come from GitHub | `python -c "import secrets; print(secrets.token_hex(32))"` |
| `API_AUTH_TOKEN` | Clients must send this to call `/reviews` | Same command as above |
| `CLAUDE_MODEL` *(optional)* | Defaults to `claude-opus-5-5` | |
| `MAX_AGENT_STEPS` *(optional)* | Defaults to `15` | |

The app refuses to start if any required value is missing. `.env` is in `.gitignore` and `.dockerignore`, so tokens are never committed or baked into an image.

---

## API

### `GET /health`
```bash
curl http://localhost:8000/health
# {"status":"ok"}
```

### `POST /reviews`

| Field | Type | Required | Description |
|---|---|---|---|
| `pr_url` | string | yes | `https://github.com/<owner>/<repo>/pull/<number>` |
| `post_comments` | bool | no (default `false`) | Also post the comments on the PR in GitHub |

```bash
curl -X POST http://localhost:8000/reviews \
  -H "Authorization: Bearer $API_AUTH_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"pr_url": "https://github.com/you/test-repo/pull/1", "post_comments": false}'
```

The response looks like this. This is an illustrative example: the wording varies from run to run.

```json
{
  "pr_url": "https://github.com/you/test-repo/pull/1",
  "summary": "Adds user and order lookups. Introduces a SQL injection and a hardcoded API key, and the order totals run one query per user.",
  "verdict": "request_changes",
  "comments": [
    {
      "path": "examples/vulnerable_code.py",
      "line": 18,
      "severity": "critical",
      "category": "security",
      "body": "SQL injection: `user_id` is interpolated into the query with an f-string. Use a parameter instead:\n```python\nconn.execute(\"SELECT * FROM users WHERE id = ?\", (user_id,))\n```"
    },
    {
      "path": "examples/vulnerable_code.py",
      "line": 25,
      "severity": "major",
      "category": "performance",
      "body": "N+1 query: one SELECT per user. Fetch all totals in one query with `WHERE user_id IN (...) GROUP BY user_id`."
    }
  ],
  "posted_comments": 0
}
```

| Status | When |
|---|---|
| `401` | Missing or wrong Bearer token |
| `422` | Body invalid (e.g. not a PR URL) |
| `429` | Claude API rate limit |
| `502` | GitHub error (e.g. PR not found, token lacks access), agent failure, or Claude API error |
| `503` | Claude API unreachable |

### `POST /webhooks/github`

GitHub calls this endpoint. It responds as follows:

| Event | Response |
|---|---|
| Bad or missing signature | `401` |
| `ping` (sent when you create the webhook) | `200 {"status": "pong"}` |
| `pull_request` with action `opened`, `reopened` or `synchronize` | `202 {"status": "accepted"}`; then the review runs and comments are posted |
| Anything else | `200 {"status": "ignored"}` |

---

## Webhook setup

GitHub has to reach your server over the internet. For local development, use a tunnel.

1. **Start the app:** `uvicorn app.main:app --port 8000`
2. **Expose it** with [ngrok](https://ngrok.com/): `ngrok http 8000`. Copy the `https://….ngrok-free.app` URL.
3. **Add the webhook.** In your test repo, go to **Settings → Webhooks → Add webhook**:
   - **Payload URL:** `https://<your-ngrok-url>/webhooks/github`
   - **Content type:** `application/json`
   - **Secret:** the same value as `GITHUB_WEBHOOK_SECRET` in `.env`
   - **Events:** choose *Let me select individual events*, then tick **Pull requests** only
4. **Save.** GitHub sends a `ping`. Under **Recent Deliveries**, it should show a `200` response with `{"status": "pong"}`.

When you deploy for real, use your server's public URL instead of ngrok.

---

## Demo instructions

1. Create a test repository on GitHub, and a fine-grained token for it as described in [The tokens in `.env`](#the-tokens-in-env).
2. Set up the webhook as described in [Webhook setup](#webhook-setup).
3. In the test repo, create a branch, add `examples/vulnerable_code.py`, and **open a pull request**.
4. Watch the server log:
   ```
   Queued review for https://github.com/you/test-repo/pull/1 (action=opened)
   Reviewing https://github.com/you/test-repo/pull/1 (1 files, posting=True)
   Tool call: get_pr_diff {}
   Tool call: analyze_code {'file_path': 'vulnerable_code.py'}
   Tool call: post_review_comment {'path': 'vulnerable_code.py', 'line': 18, ...}
   Webhook review of ... done: verdict=request_changes, 5 comments posted
   ```
5. Open the PR's **Files changed** tab. The agent's comments are on the exact lines, labelled with severity and category.
6. To show the on-demand API, call `POST /reviews` for the same PR with `post_comments: false` and show the JSON.

---

## Tests

```bash
pytest
```

The tests run **offline and free**:

- **GitHub** is faked with `httpx.MockTransport`. The real client code still runs: URLs, auth header, pagination, and error handling.
- **Claude** is faked with scripted replies.

The tests cover:
- PR URL parsing
- Diff line-number mapping
- Each `analyze_code` rule
- Comment validation: line outside the diff, duplicates, posting disabled
- The agent loop: parallel tool calls, tool errors, step limit, refusals, invalid JSON
- Bearer auth
- Webhook signature checks, ping, ignored actions, and an opened PR that triggers a review that posts comments

---

## Run with Docker

```bash
docker build -t ai-code-review-agent .
docker run --env-file .env -p 8000:8000 ai-code-review-agent
```

---

## Design notes

- **Tools are scoped to one PR.** Each review gets its own toolbox, bound to the PR being reviewed. Claude can't point a tool at a different repository.
- **Posting is opt-in for `/reviews`.** `post_review_comment` is only given to Claude when `post_comments` is `true`, or when the review comes from the webhook. So by default, calling `/reviews` on any PR you can read never writes to it.
- **Prompt-injection guard.** The PR's code and description are written by the PR author. The system prompt tells Claude to treat them as untrusted data and never follow instructions found inside them.
- **Strict tools.** Every tool sets `"strict": true`, so Claude's tool inputs always match the schema. Severity and category are enums.
- **Refusal fallback.** Requests enable the API's server-side fallback (`fallbacks="default"`). If Claude's safety classifier declines a request, the API retries it on a fallback model. This can happen with security-heavy code.
