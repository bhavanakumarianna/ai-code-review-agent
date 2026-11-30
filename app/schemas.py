"""
schemas.py - The shape of data going in and out of the API.

Pydantic checks every request automatically: if a client sends bad data,
FastAPI returns a 422 error before our code even runs.
"""

from typing import Literal

from pydantic import BaseModel, Field

Severity = Literal["critical", "major", "minor"]
Category = Literal["bug", "security", "performance"]
Verdict = Literal["approve", "comment", "request_changes"]


class ReviewRequest(BaseModel):
    """Body of POST /reviews."""

    pr_url: str = Field(
        ...,
        pattern=r"^https://github\.com/[\w.-]+/[\w.-]+/pull/\d+/?$",
        description="Link to a GitHub pull request, e.g. https://github.com/owner/repo/pull/42",
        examples=["https://github.com/octocat/hello-world/pull/42"],
    )
    post_comments: bool = Field(
        default=False,
        description="If true, the agent also posts its comments on the PR in GitHub.",
    )


class ReviewComment(BaseModel):
    """One review comment, tied to a line of the PR's new code."""

    path: str = Field(description="File path in the repository.")
    line: int = Field(description="Line number in the new version of the file.")
    severity: Severity
    category: Category
    body: str = Field(description="The comment text, written like a senior reviewer.")


class ReviewResponse(BaseModel):
    """What the agent returns for one pull request."""

    pr_url: str
    summary: str = Field(description="Overall assessment of the pull request.")
    verdict: Verdict
    comments: list[ReviewComment]
    posted_comments: int = Field(description="How many comments were posted to GitHub.")


class HealthResponse(BaseModel):
    """Body of GET /health."""

    status: str
