"""
main.py - The FastAPI web app.

Endpoints:
- GET  /health           -> is the service up?
- POST /reviews          -> a developer sends a PR link; returns the review as JSON.
                            Protected by a Bearer token (API_AUTH_TOKEN).
- POST /webhooks/github  -> GitHub calls this when a PR is opened or updated.
                            Protected by an HMAC signature (GITHUB_WEBHOOK_SECRET).

Run locally with:
    uvicorn app.main:app --reload
"""

import hashlib
import hmac
import logging
from contextlib import asynccontextmanager

import anthropic
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.agent import AgentError, ReviewAgent
from app.config import Settings, get_settings
from app.github_client import GitHubClient, GitHubError
from app.schemas import HealthResponse, ReviewRequest, ReviewResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("code-review-agent")

# PR webhook actions that should trigger a review.
REVIEW_ACTIONS = {"opened", "reopened", "synchronize"}  # synchronize = new commits pushed

bearer_scheme = HTTPBearer(auto_error=False)


def build_agent(settings: Settings) -> ReviewAgent:
    """Create the real agent with real Claude and GitHub clients."""
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    github = GitHubClient(settings.github_token)
    return ReviewAgent(client, github, settings.claude_model, settings.max_agent_steps)


def verify_github_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Check GitHub's X-Hub-Signature-256 header.

    GitHub signs the raw request body with HMAC-SHA256 using the shared secret.
    If our own signature matches, the request really came from GitHub and wasn't
    modified. compare_digest avoids leaking information through timing.
    """
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def run_review_and_post(agent: ReviewAgent, pr_url: str) -> None:
    """Background job for webhooks: review the PR and post comments to GitHub."""
    try:
        result = agent.review(pr_url, post_comments=True)
        logger.info(
            "Webhook review of %s done: verdict=%s, %d comments posted",
            pr_url, result.verdict, result.posted_comments,
        )
    except Exception:  # Nobody is waiting for this response, so log the failure.
        logger.exception("Webhook review of %s failed", pr_url)


def create_app(agent: ReviewAgent | None = None, settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI app.

    Tests pass in settings and an agent with fake Claude/GitHub clients.
    In production both are None and are built at startup from the environment.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Runs once when the server starts. Fails fast if a token is missing.
        app.state.settings = settings or get_settings()
        app.state.agent = agent or build_agent(app.state.settings)
        yield

    app = FastAPI(
        title="AI Code Review Agent",
        description="Reviews GitHub pull requests for bugs, security, and performance using Claude.",
        version="1.0.0",
        lifespan=lifespan,
    )

    def require_api_token(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    ) -> None:
        """Dependency: reject requests without the right Bearer token."""
        expected = request.app.state.settings.api_auth_token
        if credentials is None or not hmac.compare_digest(credentials.credentials, expected):
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing API token.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        """Simple liveness check."""
        return HealthResponse(status="ok")

    # A plain `def` (not async) so FastAPI runs it in a thread pool and the
    # slow GitHub/Claude calls don't block other requests.
    @app.post(
        "/reviews",
        response_model=ReviewResponse,
        dependencies=[Depends(require_api_token)],
    )
    def create_review(body: ReviewRequest, request: Request) -> ReviewResponse:
        """Review a pull request by URL and return structured comments."""
        try:
            return request.app.state.agent.review(body.pr_url, body.post_comments)
        except GitHubError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except AgentError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except anthropic.RateLimitError as exc:
            raise HTTPException(status_code=429, detail="Claude API rate limit reached, try again shortly.") from exc
        except anthropic.APIConnectionError as exc:
            raise HTTPException(status_code=503, detail="Could not reach the Claude API.") from exc
        except anthropic.APIStatusError as exc:
            logger.error("Claude API error %s: %s", exc.status_code, exc.message)
            raise HTTPException(status_code=502, detail="Claude API returned an error.") from exc

    @app.post("/webhooks/github", status_code=202)
    async def github_webhook(
        request: Request,
        response: Response,
        background_tasks: BackgroundTasks,
        x_github_event: str | None = Header(default=None),
        x_hub_signature_256: str | None = Header(default=None),
    ) -> dict:
        """Receive GitHub webhook events and start a review for new/updated PRs.

        GitHub expects a reply within 10 seconds, but a review takes longer,
        so we answer 202 Accepted right away and review in the background.
        """
        body = await request.body()  # Raw bytes: the signature covers these exactly.
        secret = request.app.state.settings.github_webhook_secret
        if not verify_github_signature(secret, body, x_hub_signature_256):
            raise HTTPException(status_code=401, detail="Invalid webhook signature.")

        if x_github_event == "ping":  # Sent once when the webhook is created.
            response.status_code = 200
            return {"status": "pong"}

        payload = await request.json()
        action = payload.get("action")
        if x_github_event != "pull_request" or action not in REVIEW_ACTIONS:
            response.status_code = 200
            return {"status": "ignored", "event": x_github_event, "action": action}

        pr_url = payload["pull_request"]["html_url"]
        background_tasks.add_task(run_review_and_post, request.app.state.agent, pr_url)
        logger.info("Queued review for %s (action=%s)", pr_url, action)
        return {"status": "accepted", "pr_url": pr_url}

    return app


# The app object uvicorn serves.
app = create_app()
