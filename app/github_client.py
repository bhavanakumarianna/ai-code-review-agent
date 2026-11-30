"""
github_client.py - Talks to the GitHub REST API, and parses diffs.

Three GitHub calls are used:
- GET  /repos/{owner}/{repo}/pulls/{number}          -> PR title, body, head commit
- GET  /repos/{owner}/{repo}/pulls/{number}/files    -> changed files + their diffs
- POST /repos/{owner}/{repo}/pulls/{number}/comments -> post a line comment

GitHub only accepts a line comment on a line that appears in the diff, so
parse_patch() works out which new-file line numbers each diff line maps to.
"""

import re
from dataclasses import dataclass, field

import httpx

GITHUB_API = "https://api.github.com"
PR_URL_RE = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)/?$")
HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class GitHubError(Exception):
    """Raised when a GitHub API call fails."""


@dataclass(frozen=True)
class PullRequestRef:
    """Identifies one pull request."""

    owner: str
    repo: str
    number: int

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"


def parse_pr_url(url: str) -> PullRequestRef:
    """Turn 'https://github.com/owner/repo/pull/42' into a PullRequestRef."""
    match = PR_URL_RE.match(url.strip())
    if not match:
        raise ValueError(f"Not a GitHub pull request URL: {url}")
    owner, repo, number = match.groups()
    return PullRequestRef(owner, repo, int(number))


@dataclass
class DiffLine:
    """One line of a diff, with its line number in the NEW file."""

    new_line: int
    kind: str  # "added" or "context"
    text: str


@dataclass
class ChangedFile:
    """One file changed by the pull request."""

    path: str
    status: str  # added, modified, removed, renamed, ...
    patch: str  # unified diff text ('' for binary or very large files)
    lines: list[DiffLine] = field(default_factory=list)

    @property
    def added_lines(self) -> list[DiffLine]:
        return [line for line in self.lines if line.kind == "added"]

    @property
    def commentable_lines(self) -> set[int]:
        """New-file line numbers GitHub will accept a comment on."""
        return {line.new_line for line in self.lines}


def parse_patch(patch: str) -> list[DiffLine]:
    """Walk a unified diff and record the new-file line number of each line.

    A hunk header like '@@ -10,4 +12,6 @@' means the new side starts at line 12.
    '+' lines and ' ' (context) lines advance the new-file counter.
    '-' lines only exist in the old file, so they don't.
    """
    lines: list[DiffLine] = []
    new_line = 0
    for raw in patch.splitlines():
        header = HUNK_HEADER_RE.match(raw)
        if header:
            new_line = int(header.group(1))
        elif raw.startswith("+"):
            lines.append(DiffLine(new_line, "added", raw[1:]))
            new_line += 1
        elif raw.startswith(" "):
            lines.append(DiffLine(new_line, "context", raw[1:]))
            new_line += 1
        # '-' lines and '\ No newline at end of file' don't exist in the new file.
    return lines


@dataclass
class PullRequest:
    """Everything the agent needs to know about one pull request."""

    ref: PullRequestRef
    title: str
    body: str
    head_sha: str  # The commit that review comments are attached to.
    files: list[ChangedFile]

    def get_file(self, path: str) -> ChangedFile | None:
        return next((f for f in self.files if f.path == path), None)


class GitHubClient:
    """Small wrapper around the GitHub REST API."""

    def __init__(self, token: str, http: httpx.Client | None = None):
        # Tests pass an httpx.Client with a fake transport; production uses a real one.
        self._http = http or httpx.Client(base_url=GITHUB_API, timeout=30.0)
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = self._http.request(method, path, headers=self._headers, **kwargs)
        except httpx.HTTPError as exc:
            raise GitHubError(f"Could not reach GitHub: {exc}") from exc
        if response.status_code >= 400:
            message = response.json().get("message", response.text) if response.content else ""
            raise GitHubError(f"GitHub {method} {path} failed ({response.status_code}): {message}")
        return response

    def get_pull_request(self, ref: PullRequestRef) -> PullRequest:
        """Fetch PR details and all changed files (with diffs)."""
        base = f"/repos/{ref.owner}/{ref.repo}/pulls/{ref.number}"
        pr = self._request("GET", base).json()

        # The files endpoint is paginated (max 100 per page).
        files: list[ChangedFile] = []
        page = 1
        while True:
            batch = self._request("GET", f"{base}/files", params={"per_page": 100, "page": page}).json()
            for item in batch:
                patch = item.get("patch", "")  # Missing for binary/huge files.
                files.append(ChangedFile(item["filename"], item["status"], patch, parse_patch(patch)))
            if len(batch) < 100:
                break
            page += 1

        return PullRequest(
            ref=ref,
            title=pr["title"],
            body=pr.get("body") or "",
            head_sha=pr["head"]["sha"],
            files=files,
        )

    def create_review_comment(
        self, pr: PullRequest, path: str, line: int, body: str
    ) -> dict:
        """Post a comment on one line of the PR's new code."""
        response = self._request(
            "POST",
            f"/repos/{pr.ref.owner}/{pr.ref.repo}/pulls/{pr.ref.number}/comments",
            json={
                "commit_id": pr.head_sha,
                "path": path,
                "line": line,
                "side": "RIGHT",  # RIGHT = the new version of the file
                "body": body,
            },
        )
        return response.json()
