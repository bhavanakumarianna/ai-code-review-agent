"""
test_github_client.py - Tests for PR URL parsing, diff parsing, and GitHub calls.
"""

import pytest

from app.github_client import GitHubError, PullRequestRef, parse_patch, parse_pr_url
from tests.conftest import DB_PATCH, HEAD_SHA, UTILS_PATCH, FakeGitHub


def test_parse_pr_url():
    ref = parse_pr_url("https://github.com/acme/shop/pull/7")
    assert ref == PullRequestRef("acme", "shop", 7)
    assert ref.url == "https://github.com/acme/shop/pull/7"


@pytest.mark.parametrize(
    "url",
    ["https://github.com/acme/shop", "https://gitlab.com/acme/shop/pull/7", "not a url"],
)
def test_parse_pr_url_rejects_other_urls(url):
    with pytest.raises(ValueError):
        parse_pr_url(url)


def test_parse_patch_maps_new_file_line_numbers():
    lines = parse_patch(DB_PATCH)
    added = {line.new_line: line.text for line in lines if line.kind == "added"}

    assert added[2] == "import pickle"
    assert added[4] == 'API_KEY = "demo-key-not-real-1234"'
    assert added[7].strip().startswith("return conn.execute(f")
    assert max(added) == 11
    # Removed lines don't exist in the new file, so they get no line number.
    assert not any("WHERE id = ?" in line.text for line in lines)


def test_parse_patch_starts_at_hunk_header_line():
    lines = parse_patch(UTILS_PATCH)
    assert [(line.new_line, line.kind) for line in lines] == [
        (10, "context"),
        (11, "added"),
        (12, "context"),
    ]


def test_get_pull_request_fetches_details_and_files(fake_github):
    pr = fake_github.client().get_pull_request(parse_pr_url("https://github.com/acme/shop/pull/7"))

    assert pr.title == "Add order lookup"
    assert pr.head_sha == HEAD_SHA
    assert [f.path for f in pr.files] == ["app/db.py", "app/utils.py", "logo.png"]
    assert pr.get_file("logo.png").patch == ""  # binary file has no diff
    # The token is sent in the Authorization header.
    assert fake_github.requests[0].headers["Authorization"] == "Bearer test-github-token"


def test_get_pull_request_follows_pagination():
    files = [{"filename": f"f{i}.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+x = 1"} for i in range(150)]
    fake = FakeGitHub(files=files)

    pr = fake.client().get_pull_request(PullRequestRef("acme", "shop", 7))

    assert len(pr.files) == 150


def test_create_review_comment_targets_head_commit_and_new_side(fake_github):
    client = fake_github.client()
    pr = client.get_pull_request(PullRequestRef("acme", "shop", 7))

    client.create_review_comment(pr, "app/db.py", 7, "SQL injection")

    assert fake_github.posted_comments == [
        {"commit_id": HEAD_SHA, "path": "app/db.py", "line": 7, "side": "RIGHT", "body": "SQL injection"}
    ]


def test_github_errors_raise_github_error(fake_github):
    with pytest.raises(GitHubError, match="404"):
        fake_github.client().get_pull_request(PullRequestRef("acme", "missing", 1))
