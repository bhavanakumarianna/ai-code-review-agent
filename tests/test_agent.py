"""
test_agent.py - Tests for the Claude tool-calling loop (fake Claude, fake GitHub).
"""

import json

import pytest

from app.agent import AgentError, ReviewAgent
from tests.conftest import PR_URL, SQL_COMMENT, FakeClaudeClient, final_review, reply, text, tool_use


def make_agent(fake_github, replies, max_steps=15):
    claude = FakeClaudeClient(replies)
    return ReviewAgent(claude, fake_github.client(), "claude-opus-5-5", max_steps), claude


def test_agent_reads_diff_analyzes_posts_and_returns_review(fake_github):
    agent, claude = make_agent(
        fake_github,
        [
            reply("tool_use", tool_use("t1", "get_pr_diff", {})),
            # Two tools in one turn (parallel tool calls).
            reply(
                "tool_use",
                tool_use("t2", "analyze_code", {"file_path": "app/db.py"}),
                tool_use("t3", "analyze_code", {"file_path": "app/utils.py"}),
            ),
            reply("tool_use", tool_use("t4", "post_review_comment", SQL_COMMENT)),
            final_review(),
        ],
    )

    result = agent.review(PR_URL, post_comments=True)

    assert result.verdict == "request_changes"
    assert result.comments[0].line == 7
    assert result.posted_comments == 1
    assert len(fake_github.posted_comments) == 1

    # Both parallel results go back in ONE user message, matched by id.
    results = claude.calls[2]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t2", "t3"]
    assert json.loads(results[0]["content"])["file_path"] == "app/db.py"


def test_agent_does_not_offer_posting_when_disabled(fake_github):
    agent, claude = make_agent(fake_github, [final_review()])

    result = agent.review(PR_URL, post_comments=False)

    tool_names = {t["name"] for t in claude.calls[0]["tools"]}
    assert tool_names == {"get_pr_diff", "analyze_code"}
    assert "Do not post anything" in claude.calls[0]["messages"][0]["content"]
    assert result.posted_comments == 0


def test_agent_reports_tool_errors_to_claude(fake_github):
    agent, claude = make_agent(
        fake_github,
        [
            reply("tool_use", tool_use("t1", "post_review_comment", {**SQL_COMMENT, "line": 999})),
            final_review(),
        ],
    )
    agent.review(PR_URL, post_comments=True)

    error = claude.calls[1]["messages"][-1]["content"][0]
    assert error["is_error"] is True
    assert "not part of the diff" in error["content"]


def test_agent_stops_after_max_steps(fake_github):
    endless = [reply("tool_use", tool_use(f"t{i}", "get_pr_diff", {})) for i in range(2)]
    agent, _ = make_agent(fake_github, endless, max_steps=2)

    with pytest.raises(AgentError, match="did not finish within 2 steps"):
        agent.review(PR_URL, post_comments=False)


@pytest.mark.parametrize("stop_reason, message", [("refusal", "declined"), ("max_tokens", "token limit")])
def test_agent_raises_on_refusal_or_truncation(fake_github, stop_reason, message):
    agent, _ = make_agent(fake_github, [reply(stop_reason, text(""))])

    with pytest.raises(AgentError, match=message):
        agent.review(PR_URL, post_comments=False)


def test_agent_raises_on_invalid_final_json(fake_github):
    agent, _ = make_agent(fake_github, [reply("end_turn", text("looks good to me"))])

    with pytest.raises(AgentError, match="not valid JSON"):
        agent.review(PR_URL, post_comments=False)
