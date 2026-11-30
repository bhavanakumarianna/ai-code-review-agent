"""
test_tools.py - Tests for get_pr_diff, analyze_code, and post_review_comment.
"""

import pytest

from app.github_client import ChangedFile, PullRequestRef, parse_patch
from app.tools import ReviewToolbox, ToolError, analyze_code


@pytest.fixture
def pr(fake_github):
    return fake_github.client().get_pull_request(PullRequestRef("acme", "shop", 7))


def make_toolbox(fake_github, pr, allow_posting=True):
    return ReviewToolbox(fake_github.client(), pr, allow_posting=allow_posting)


# --- get_pr_diff -------------------------------------------------------------


def test_get_pr_diff_numbers_new_lines(fake_github, pr):
    result = make_toolbox(fake_github, pr).run("get_pr_diff", {})

    assert result["title"] == "Add order lookup"
    db_diff = next(f["diff"] for f in result["files"] if f["path"] == "app/db.py")
    assert '    4 + API_KEY = "demo-key-not-real-1234"' in db_diff
    assert "    6   def get_user(conn, user_id):" in db_diff
    assert "      - " in db_diff  # removed lines have no number

    png = next(f for f in result["files"] if f["path"] == "logo.png")
    assert "binary" in png["diff"]


# --- analyze_code ------------------------------------------------------------


def findings_by_rule(result):
    return {f["rule"]: f["line"] for f in result["findings"]}


def test_analyze_code_finds_security_and_performance_issues(fake_github, pr):
    result = make_toolbox(fake_github, pr).run("analyze_code", {"file_path": "app/db.py"})
    rules = findings_by_rule(result)

    assert rules["hardcoded_secret"] == 4
    assert rules["sql_injection"] == 7
    assert rules["call_in_loop"] == 11
    assert result["added_lines"] == 9


def test_analyze_code_finds_debug_statement(fake_github, pr):
    result = make_toolbox(fake_github, pr).run("analyze_code", {"file_path": "app/utils.py"})
    assert findings_by_rule(result) == {"debug_statement": 11}


def test_analyze_code_ignores_context_lines():
    # The secret is only on a context line (unchanged), so it isn't flagged.
    patch = '@@ -1,2 +1,3 @@\n PASSWORD = "hunter2hunter2"\n+x = 1\n y = 2'
    result = analyze_code(ChangedFile("a.py", "modified", patch, parse_patch(patch)))
    assert result["findings"] == []


def test_analyze_code_loop_detection_stops_after_loop_ends():
    patch = (
        "@@ -0,0 +1,4 @@\n"
        "+for item in items:\n"
        "+    total += item\n"
        "+result = db.execute('SELECT 1')\n"
        "+done = True"
    )
    result = analyze_code(ChangedFile("a.py", "added", patch, parse_patch(patch)))
    assert "call_in_loop" not in findings_by_rule(result)


def test_analyze_code_rejects_unchanged_file(fake_github, pr):
    with pytest.raises(ToolError, match="not changed in this PR"):
        make_toolbox(fake_github, pr).run("analyze_code", {"file_path": "README.md"})


# --- post_review_comment ---------------------------------------------------------


def post(toolbox, **overrides):
    comment = {
        "path": "app/db.py",
        "line": 7,
        "severity": "critical",
        "category": "security",
        "body": "Use a parameterized query.",
    }
    comment.update(overrides)
    return toolbox.run("post_review_comment", comment)


def test_post_review_comment_posts_to_github(fake_github, pr):
    toolbox = make_toolbox(fake_github, pr)
    result = post(toolbox)

    assert result["posted"] is True
    assert toolbox.posted[0]["line"] == 7
    sent = fake_github.posted_comments[0]
    assert sent["path"] == "app/db.py"
    assert sent["body"].startswith("**Critical · security**")


def test_post_review_comment_rejects_line_outside_diff(fake_github, pr):
    with pytest.raises(ToolError, match="not part of the diff"):
        post(make_toolbox(fake_github, pr), line=500)
    assert fake_github.posted_comments == []


def test_post_review_comment_rejects_duplicates(fake_github, pr):
    toolbox = make_toolbox(fake_github, pr)
    post(toolbox)
    with pytest.raises(ToolError, match="already posted"):
        post(toolbox)


def test_posting_tool_hidden_and_blocked_when_not_allowed(fake_github, pr):
    toolbox = make_toolbox(fake_github, pr, allow_posting=False)

    assert [t["name"] for t in toolbox.definitions] == ["get_pr_diff", "analyze_code"]
    with pytest.raises(ToolError, match="Unknown tool"):
        post(toolbox)
