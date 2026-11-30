"""
conftest.py - Shared test helpers (pytest loads this automatically).

Tests must run offline and for free, so we fake the two outside services:
- GitHub -> FakeGitHub, plugged into httpx with MockTransport. The real
            GitHubClient code (URLs, headers, pagination, parsing) still runs.
- Claude -> FakeClaudeClient, which returns pre-scripted replies.
"""

import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.github_client import GITHUB_API, GitHubClient

PR_URL = "https://github.com/acme/shop/pull/7"
HEAD_SHA = "abc123"

# A diff with a hardcoded secret, SQL injection, and a query inside a loop.
# New-file line numbers are noted on the right.
DB_PATCH = """\
@@ -1,4 +1,11 @@
 import sqlite3
-
+import pickle
+
+API_KEY = "demo-key-not-real-1234"
+
 def get_user(conn, user_id):
-    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
+    return conn.execute(f"SELECT * FROM users WHERE id = {user_id}")
+
+def get_orders(conn, user_ids):
+    for uid in user_ids:
+        conn.execute("SELECT id FROM orders WHERE user_id = ?", (uid,))"""
#   line 1  import sqlite3            (context)
#   line 2  import pickle             (added)
#   line 4  API_KEY = ...             (added)
#   line 6  def get_user(...)         (context)
#   line 7  return conn.execute(f...) (added)
#   line 9  def get_orders(...)       (added)
#   line 10 for uid in user_ids:      (added)
#   line 11 conn.execute(...)         (added, inside the loop)

# A second file whose hunk starts at line 10.
UTILS_PATCH = """\
@@ -10,2 +10,3 @@ def helper():
     x = 1
+    print(x)
     return x"""
#   line 10 context, line 11 added print, line 12 context


class FakeGitHub:
    """In-memory GitHub API: serves one PR and records posted comments."""

    def __init__(self, files=None):
        self.files = files if files is not None else [
            {"filename": "app/db.py", "status": "modified", "patch": DB_PATCH},
            {"filename": "app/utils.py", "status": "modified", "patch": UTILS_PATCH},
            {"filename": "logo.png", "status": "added"},  # binary: no patch
        ]
        self.posted_comments: list[dict] = []
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        base = "/repos/acme/shop/pulls/7"

        if request.method == "GET" and path == base:
            return httpx.Response(200, json={
                "title": "Add order lookup",
                "body": "Adds get_orders.",
                "head": {"sha": HEAD_SHA},
            })
        if request.method == "GET" and path == f"{base}/files":
            page = int(request.url.params.get("page", "1"))
            start = (page - 1) * 100
            return httpx.Response(200, json=self.files[start:start + 100])
        if request.method == "POST" and path == f"{base}/comments":
            comment = json.loads(request.content)
            self.posted_comments.append(comment)
            number = len(self.posted_comments)
            return httpx.Response(201, json={"html_url": f"{PR_URL}#discussion_r{number}"})
        return httpx.Response(404, json={"message": "Not Found"})

    def client(self) -> GitHubClient:
        http = httpx.Client(base_url=GITHUB_API, transport=httpx.MockTransport(self.handler))
        return GitHubClient("test-github-token", http=http)


# --- Helpers to build fake Claude responses ---------------------------------


def tool_use(block_id: str, name: str, tool_input: dict) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=block_id, name=name, input=tool_input)


def text(value: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=value)


def reply(stop_reason: str, *blocks) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop_reason, content=list(blocks))


SQL_COMMENT = {
    "path": "app/db.py",
    "line": 7,
    "severity": "critical",
    "category": "security",
    "body": "SQL injection: user_id is interpolated into the query. Use a parameter.",
}


def final_review(**overrides) -> SimpleNamespace:
    review = {"summary": "Introduces a SQL injection.", "verdict": "request_changes", "comments": [SQL_COMMENT]}
    review.update(overrides)
    return reply("end_turn", text(json.dumps(review)))


class FakeClaudeClient:
    """Mimics client.beta.messages.create(), returning scripted replies in order."""

    def __init__(self, replies: list):
        self._replies = list(replies)
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        if not self._replies:
            raise AssertionError("FakeClaudeClient ran out of scripted replies")
        return self._replies.pop(0)


# --- Fixtures ---------------------------------------------------------------


@pytest.fixture
def fake_github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def settings() -> Settings:
    return Settings(
        anthropic_api_key="test-anthropic-key",
        github_token="test-github-token",
        github_webhook_secret="test-webhook-secret",
        api_auth_token="test-api-token",
        claude_model="claude-opus-5-5",
        max_agent_steps=15,
    )
