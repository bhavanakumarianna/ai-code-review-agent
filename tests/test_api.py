"""
test_api.py - Tests for the HTTP endpoints: auth, reviews, and the webhook.
"""

import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app.agent import ReviewAgent
from app.main import create_app
from tests.conftest import PR_URL, SQL_COMMENT, FakeClaudeClient, final_review, reply, tool_use

AUTH = {"Authorization": "Bearer test-api-token"}


@pytest.fixture
def make_client(fake_github, settings):
    """Build a TestClient whose agent uses fake Claude replies and fake GitHub."""

    def _make(replies=()):
        agent = ReviewAgent(FakeClaudeClient(list(replies)), fake_github.client(), "claude-opus-5-5")
        return TestClient(create_app(agent=agent, settings=settings))

    return _make


def sign(body: bytes, secret: str = "test-webhook-secret") -> str:
    """Create the X-Hub-Signature-256 header the way GitHub does."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def send_webhook(client, event: str, payload: dict, signature: str | None = None):
    body = json.dumps(payload).encode()
    return client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-Hub-Signature-256": signature or sign(body),
            "Content-Type": "application/json",
        },
    )


# --- /health -----------------------------------------------------------------


def test_health(make_client):
    with make_client() as client:
        assert client.get("/health").json() == {"status": "ok"}


# --- POST /reviews -------------------------------------------------------------


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token"}])
def test_reviews_requires_api_token(make_client, headers):
    with make_client() as client:
        response = client.post("/reviews", json={"pr_url": PR_URL}, headers=headers)
    assert response.status_code == 401


def test_reviews_returns_structured_review(make_client):
    with make_client([final_review()]) as client:
        response = client.post("/reviews", json={"pr_url": PR_URL}, headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {
        "pr_url": PR_URL,
        "summary": "Introduces a SQL injection.",
        "verdict": "request_changes",
        "comments": [SQL_COMMENT],
        "posted_comments": 0,
    }


def test_reviews_rejects_non_pr_url(make_client):
    with make_client() as client:
        response = client.post("/reviews", json={"pr_url": "https://github.com/acme/shop"}, headers=AUTH)
    assert response.status_code == 422


def test_reviews_returns_502_when_github_fails(make_client):
    with make_client() as client:
        response = client.post(
            "/reviews", json={"pr_url": "https://github.com/acme/missing/pull/1"}, headers=AUTH
        )
    assert response.status_code == 502
    assert "404" in response.json()["detail"]


# --- POST /webhooks/github ---------------------------------------------------------


def test_webhook_rejects_bad_signature(make_client):
    with make_client() as client:
        response = send_webhook(client, "ping", {"zen": "hi"}, signature="sha256=" + "0" * 64)
    assert response.status_code == 401


def test_webhook_answers_ping(make_client):
    with make_client() as client:
        response = send_webhook(client, "ping", {"zen": "hi"})
    assert response.status_code == 200
    assert response.json() == {"status": "pong"}


def test_webhook_ignores_other_actions(make_client, fake_github):
    with make_client() as client:
        response = send_webhook(client, "pull_request", {"action": "closed", "pull_request": {"html_url": PR_URL}})
    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    assert fake_github.requests == []  # no review started


def test_webhook_opened_pr_triggers_review_and_posts_comments(make_client, fake_github):
    replies = [
        reply("tool_use", tool_use("t1", "get_pr_diff", {})),
        reply("tool_use", tool_use("t2", "post_review_comment", SQL_COMMENT)),
        final_review(),
    ]
    with make_client(replies) as client:
        response = send_webhook(client, "pull_request", {"action": "opened", "pull_request": {"html_url": PR_URL}})

    assert response.status_code == 202
    assert response.json() == {"status": "accepted", "pr_url": PR_URL}
    # TestClient runs background tasks before returning, so the review is done.
    assert len(fake_github.posted_comments) == 1
    assert fake_github.posted_comments[0]["line"] == 7
