"""
tools.py - The 3 tools Claude can call, and their definitions.

Tool calling works like this:
- We describe each tool to Claude (name, description, JSON input schema).
- Claude decides when to call a tool and with what input.
- OUR code runs the tool and sends the result back to Claude.

Tools:
1. get_pr_diff          - The PR's title, description, and diff (with line numbers).
2. analyze_code         - Fast rule-based checks on one file's added lines.
3. post_review_comment  - Posts one line comment on the PR in GitHub.

A ReviewToolbox is created for each review, so tools always act on that
one pull request: Claude can't point them at a different repository.
"""

import re
from dataclasses import dataclass

from app.github_client import ChangedFile, GitHubClient, PullRequest

MAX_PATCH_CHARS = 12_000  # Per file: very large diffs are cut to keep requests small.
MAX_TOTAL_CHARS = 150_000  # Whole PR.
MAX_BODY_CHARS = 4_000  # PR description.

SEVERITIES = ["critical", "major", "minor"]
CATEGORIES = ["bug", "security", "performance"]


# ---------------------------------------------------------------------------
# Tool definitions (what Claude sees)
# ---------------------------------------------------------------------------

GET_PR_DIFF = {
    "name": "get_pr_diff",
    "description": (
        "Get the pull request under review: title, description, and the diff of "
        "every changed file. Each diff line is prefixed with its line number in "
        "the NEW file ('+' added, ' ' unchanged context, '-' removed lines have no "
        "number). Only numbered lines can receive review comments. Call this first."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    },
}

ANALYZE_CODE = {
    "name": "analyze_code",
    "description": (
        "Run fast rule-based checks on the lines ADDED to one file in this pull "
        "request: hardcoded secrets, injection risks, unsafe deserialization, "
        "disabled TLS checks, bare excepts, mutable default arguments, debug "
        "statements, database/HTTP calls inside loops, and similar. Returns "
        "findings with line numbers. Findings are hints that can be false "
        "positives: confirm each one by reading the code before reporting it."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path of a changed file, exactly as shown by get_pr_diff.",
            },
        },
        "required": ["file_path"],
        "additionalProperties": False,
    },
}

POST_REVIEW_COMMENT = {
    "name": "post_review_comment",
    "description": (
        "Post one review comment on a specific line of the pull request in GitHub. "
        "The line must be a numbered line in get_pr_diff output for that file. "
        "Only post real, confirmed issues; one comment per issue. Write like a "
        "senior reviewer: say what is wrong, why it matters, and how to fix it."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path, exactly as in get_pr_diff."},
            "line": {"type": "integer", "description": "Line number in the new file."},
            "severity": {"type": "string", "enum": SEVERITIES},
            "category": {"type": "string", "enum": CATEGORIES},
            "body": {"type": "string", "description": "The comment text (Markdown)."},
        },
        "required": ["path", "line", "severity", "category", "body"],
        "additionalProperties": False,
    },
}


# ---------------------------------------------------------------------------
# Tool 1: get_pr_diff
# ---------------------------------------------------------------------------


def format_file_diff(changed: ChangedFile) -> str:
    """Rewrite a patch so every line shows its new-file line number."""
    if not changed.patch:
        return "(no text diff: binary file or diff too large)"

    numbers = iter(changed.lines)  # parse_patch() order matches '+'/' ' lines below
    out = []
    for raw in changed.patch.splitlines():
        if raw.startswith("@@"):
            out.append(raw)
        elif raw.startswith(("+", " ")):
            out.append(f"{next(numbers).new_line:>5} {raw[0]} {raw[1:]}")
        elif raw.startswith("-"):
            out.append(f"      - {raw[1:]}")
    text = "\n".join(out)
    if len(text) > MAX_PATCH_CHARS:
        text = text[:MAX_PATCH_CHARS] + "\n... (diff truncated)"
    return text


def get_pr_diff(pr: PullRequest) -> dict:
    """Return the PR description and line-numbered diffs, within a size budget."""
    files, budget, skipped = [], MAX_TOTAL_CHARS, []
    for changed in pr.files:
        diff = format_file_diff(changed)
        if len(diff) > budget:
            skipped.append(changed.path)
            continue
        budget -= len(diff)
        files.append({"path": changed.path, "status": changed.status, "diff": diff})

    return {
        "title": pr.title,
        "description": pr.body[:MAX_BODY_CHARS],
        "files": files,
        "files_skipped_for_size": skipped,
    }


# ---------------------------------------------------------------------------
# Tool 2: analyze_code (rule-based checks on added lines)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    id: str
    category: str
    severity: str
    pattern: re.Pattern
    message: str


def _rule(id, category, severity, pattern, message, flags=0) -> Rule:
    return Rule(id, category, severity, re.compile(pattern, flags), message)


RULES = [
    # --- Security ---
    _rule("hardcoded_secret", "security", "critical",
          r"(password|passwd|secret|api_?key|token|access_key)\w*\s*[:=]\s*[\"'][^\"'\s]{8,}[\"']",
          "Possible hardcoded secret; load it from the environment or a secret manager.", re.I),
    _rule("private_key", "security", "critical",
          r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "Private key committed to the repository."),
    _rule("eval_exec", "security", "major",
          r"\b(eval|exec)\s*\(", "eval/exec on dynamic input can execute arbitrary code."),
    _rule("sql_injection", "security", "critical",
          r"(execute|executemany|raw|query)\s*\(\s*f[\"']|[\"']\s*(select|insert|update|delete)\b[^\"']*[\"']\s*(\+|%\s)",
          "SQL built with string formatting; use parameterized queries.", re.I),
    _rule("shell_injection", "security", "major",
          r"shell\s*=\s*True|os\.system\s*\(", "Shell command execution; risk of command injection."),
    _rule("unsafe_deserialization", "security", "major",
          r"pickle\.loads?\s*\(|yaml\.load\s*\((?!.*SafeLoader)",
          "Deserializing untrusted data can execute code; use safe loaders."),
    _rule("tls_verify_disabled", "security", "major",
          r"verify\s*=\s*False|rejectUnauthorized\s*:\s*false",
          "TLS certificate verification disabled."),
    _rule("weak_hash", "security", "minor",
          r"\b(md5|sha1)\s*\(", "MD5/SHA1 are weak; don't use them for passwords or signatures.", re.I),
    # --- Bugs ---
    _rule("bare_except", "bug", "minor",
          r"^\s*except\s*:", "Bare except hides real errors (and catches KeyboardInterrupt)."),
    _rule("mutable_default_arg", "bug", "major",
          r"def \w+\(.*=\s*(\[\]|\{\}|set\(\))",
          "Mutable default argument is shared between calls."),
    _rule("none_comparison", "bug", "minor",
          r"[!=]=\s*None\b", "Compare to None with 'is' / 'is not'."),
    _rule("debug_statement", "bug", "minor",
          r"\bprint\s*\(|console\.log\s*\(|\bdebugger;|breakpoint\s*\(\)|pdb\.set_trace",
          "Debug statement left in code."),
    _rule("todo_marker", "bug", "minor",
          r"\b(TODO|FIXME|HACK)\b", "Unfinished work marker."),
    # --- Performance ---
    _rule("select_star", "performance", "minor",
          r"select\s+\*\s+from", "SELECT * fetches unused columns.", re.I),
    _rule("sleep_call", "performance", "minor",
          r"\btime\.sleep\s*\(|Thread\.sleep\s*\(", "Blocking sleep in application code."),
]

LOOP_START_RE = re.compile(r"^(\s*)(for|while)\b.*:\s*$|^(\s*)(for|while)\s*\(.*\)\s*\{?\s*$")
EXPENSIVE_CALL_RE = re.compile(
    r"\.(objects\.(get|filter)|execute|query|fetch\w*)\s*\(|requests\.(get|post|put|delete)\s*\(|\bfetch\s*\(|httpx\.\w+\s*\(",
)


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip())


def find_calls_in_loops(changed: ChangedFile) -> list[dict]:
    """Flag added lines that make a database/HTTP call inside a loop (N+1 pattern)."""
    findings = []
    loop_indents: list[int] = []
    previous_line = None
    for line in changed.lines:
        # A jump in line numbers means a new hunk: we no longer know the context.
        if previous_line is not None and line.new_line != previous_line + 1:
            loop_indents = []
        previous_line = line.new_line

        if not line.text.strip():
            continue
        indent = _indent(line.text)
        # Leaving a loop body: drop loops at the same or deeper indentation.
        loop_indents = [i for i in loop_indents if i < indent]

        if line.kind == "added" and loop_indents and EXPENSIVE_CALL_RE.search(line.text):
            findings.append({
                "rule": "call_in_loop",
                "category": "performance",
                "severity": "major",
                "line": line.new_line,
                "code": line.text.strip()[:200],
                "message": "Database/HTTP call inside a loop (N+1); batch it or move it out of the loop.",
            })
        if LOOP_START_RE.match(line.text):
            loop_indents.append(indent)
    return findings


def analyze_code(changed: ChangedFile) -> dict:
    """Run every rule against the file's added lines."""
    findings = []
    for line in changed.added_lines:
        for rule in RULES:
            if rule.pattern.search(line.text):
                findings.append({
                    "rule": rule.id,
                    "category": rule.category,
                    "severity": rule.severity,
                    "line": line.new_line,
                    "code": line.text.strip()[:200],
                    "message": rule.message,
                })
    findings.extend(find_calls_in_loops(changed))
    findings.sort(key=lambda f: f["line"])
    return {
        "file_path": changed.path,
        "added_lines": len(changed.added_lines),
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# Toolbox: runs whichever tool Claude asks for, for ONE pull request
# ---------------------------------------------------------------------------


class ToolError(Exception):
    """Raised when a tool call can't be completed (sent back to Claude as an error)."""


class ReviewToolbox:
    """Tools bound to a single pull request."""

    def __init__(self, github: GitHubClient, pr: PullRequest, allow_posting: bool):
        self.github = github
        self.pr = pr
        self.allow_posting = allow_posting
        self.posted: list[dict] = []  # Comments successfully posted to GitHub.

    @property
    def definitions(self) -> list[dict]:
        """Tool schemas sent to Claude. Posting is only offered when allowed."""
        tools = [GET_PR_DIFF, ANALYZE_CODE]
        if self.allow_posting:
            tools.append(POST_REVIEW_COMMENT)
        return tools

    def _require_file(self, path: str) -> ChangedFile:
        changed = self.pr.get_file(path)
        if changed is None:
            raise ToolError(
                f"'{path}' is not changed in this PR. Changed files: "
                + ", ".join(f.path for f in self.pr.files)
            )
        return changed

    def run(self, name: str, tool_input: dict) -> dict:
        if name == "get_pr_diff":
            return get_pr_diff(self.pr)

        if name == "analyze_code":
            return analyze_code(self._require_file(tool_input["file_path"]))

        if name == "post_review_comment" and self.allow_posting:
            return self._post_comment(**tool_input)

        raise ToolError(f"Unknown tool '{name}'")

    def _post_comment(self, path: str, line: int, severity: str, category: str, body: str) -> dict:
        changed = self._require_file(path)
        if line not in changed.commentable_lines:
            raise ToolError(
                f"Line {line} of '{path}' is not part of the diff, so GitHub won't accept "
                "a comment there. Use a numbered line from get_pr_diff."
            )
        if any(c["path"] == path and c["line"] == line for c in self.posted):
            raise ToolError(f"A comment was already posted on {path}:{line}.")

        text = f"**{severity.capitalize()} · {category}**\n\n{body}"
        result = self.github.create_review_comment(self.pr, path, line, text)
        self.posted.append({"path": path, "line": line, "url": result.get("html_url")})
        return {"posted": True, "url": result.get("html_url")}
