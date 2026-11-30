"""
config.py - All settings in one place.

Settings come from environment variables. In local development they are
loaded from a .env file (see .env.example). Tokens are NEVER written in
code: they are only read from the environment.
"""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

# Read variables from .env (if the file exists) into the process environment.
# Variables that are already set (e.g. passed to Docker with --env-file) win.
load_dotenv()

REQUIRED_VARIABLES = (
    "ANTHROPIC_API_KEY",
    "GITHUB_TOKEN",
    "GITHUB_WEBHOOK_SECRET",
    "API_AUTH_TOKEN",
)


@dataclass(frozen=True)
class Settings:
    """Plain container for configuration values."""

    anthropic_api_key: str
    github_token: str
    github_webhook_secret: str
    api_auth_token: str
    claude_model: str
    max_agent_steps: int


def get_settings() -> Settings:
    """Build Settings from the environment. Fails fast if a token is missing."""
    missing = [name for name in REQUIRED_VARIABLES if not os.getenv(name)]
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}. "
            "Copy .env.example to .env and fill them in."
        )
    return Settings(
        anthropic_api_key=os.environ["ANTHROPIC_API_KEY"],
        github_token=os.environ["GITHUB_TOKEN"],
        github_webhook_secret=os.environ["GITHUB_WEBHOOK_SECRET"],
        api_auth_token=os.environ["API_AUTH_TOKEN"],
        claude_model=os.getenv("CLAUDE_MODEL", "claude-opus-5-5"),
        max_agent_steps=int(os.getenv("MAX_AGENT_STEPS", "15")),
    )
