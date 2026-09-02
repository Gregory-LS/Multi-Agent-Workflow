"""Configuration loaded from environment variables (via .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the project root (parent of the package directory).
load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _env_list(name: str, default: str = "") -> list[str]:
    """Read a comma-separated env var into a list of non-empty strings."""
    raw = os.getenv(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    """All runtime settings, resolved from environment variables."""

    # --- OpenRouter ---
    openrouter_api_key: str = field(
        default_factory=lambda: os.getenv("OPENROUTER_API_KEY", "")
    )
    orchestrator_model: str = field(
        default_factory=lambda: os.getenv(
            "ORCHESTRATOR_MODEL", "deepseek/deepseek-v4-pro"
        )
    )
    orchestrator_fallbacks: list[str] = field(
        default_factory=lambda: _env_list(
            "ORCHESTRATOR_FALLBACK_MODELS",
            "anthropic/claude-sonnet-4,openai/gpt-4o",
        )
    )
    worker_model: str = field(
        default_factory=lambda: os.getenv("WORKER_MODEL", "deepseek/deepseek-v4-flash")
    )
    worker_fallbacks: list[str] = field(
        default_factory=lambda: _env_list(
            "WORKER_FALLBACK_MODELS",
            "deepseek/deepseek-chat,openrouter/auto",
        )
    )

    # --- Git provider (github | gitlab) ---
    git_provider: str = field(
        default_factory=lambda: os.getenv("GIT_PROVIDER", "github").lower()
    )

    # --- GitLab ---
    gitlab_token: str = field(default_factory=lambda: os.getenv("GITLAB_TOKEN", ""))
    gitlab_url: str = field(
        default_factory=lambda: os.getenv("GITLAB_URL", "https://gitlab.com")
    )
    gitlab_project: str = field(
        default_factory=lambda: os.getenv("GITLAB_PROJECT", "")
    )

    # --- GitHub ---
    github_token: str = field(default_factory=lambda: os.getenv("GITHUB_TOKEN", ""))
    github_url: str = field(
        default_factory=lambda: os.getenv("GITHUB_URL", "https://api.github.com")
    )
    github_repo: str = field(
        default_factory=lambda: os.getenv("GITHUB_REPO", "")
    )

    # --- Workflow ---
    num_workers: int = field(
        default_factory=lambda: int(os.getenv("NUM_WORKERS", "3"))
    )
    poll_interval_seconds: int = field(
        default_factory=lambda: int(os.getenv("POLL_INTERVAL_SECONDS", "20"))
    )
    max_retries: int = field(
        default_factory=lambda: int(os.getenv("MAX_RETRIES", "3"))
    )
    force_new: bool = field(
        default_factory=lambda: os.getenv("FORCE_NEW", "false").lower() in ("1", "true", "yes")
    )
    orchestration_label: str = field(
        default_factory=lambda: os.getenv("ORCHESTRATION_LABEL", "orchestration")
    )

    # --- Derived ---
    @property
    def orchestrator_models(self) -> list[str]:
        """Primary + fallback models for the orchestrator."""
        return [self.orchestrator_model, *self.orchestrator_fallbacks]

    @property
    def worker_models(self) -> list[str]:
        """Primary + fallback models for workers."""
        return [self.worker_model, *self.worker_fallbacks]

    def validate(self) -> None:
        """Raise a clear error if required configuration is missing."""
        missing: list[str] = []
        if not self.openrouter_api_key:
            missing.append("OPENROUTER_API_KEY")

        if self.git_provider == "gitlab":
            if not self.gitlab_token:
                missing.append("GITLAB_TOKEN")
            if not self.gitlab_project:
                missing.append("GITLAB_PROJECT")
        elif self.git_provider == "github":
            if not self.github_token:
                missing.append("GITHUB_TOKEN")
            if not self.github_repo:
                missing.append("GITHUB_REPO")
        else:
            raise RuntimeError(
                f"Invalid GIT_PROVIDER '{self.git_provider}'. "
                "Use 'github' or 'gitlab'."
            )

        if missing:
            raise RuntimeError(
                "Missing required environment variables: "
                + ", ".join(missing)
                + ". Copy .env.example to .env and fill in your values."
            )


def get_settings() -> Settings:
    """Return the (cached) application settings."""
    if not hasattr(get_settings, "_cache"):
        get_settings._cache = Settings()  # type: ignore[attr-defined]
    return get_settings._cache  # type: ignore[attr-defined]


_PROJECT_FILE = Path(__file__).resolve().parent.parent / "PROJECT.md"


def get_project_context() -> str:
    """Return the project identity text from PROJECT.md.

    This is injected into every agent prompt so all agents (orchestrator,
    worker, reviewer) know what project they are working on and never drift
    into building the wrong thing.

    Returns an empty string when PROJECT.md does not exist — callers should
    fall back to a sensible default in that case.
    """
    try:
        if _PROJECT_FILE.exists():
            text = _PROJECT_FILE.read_text(encoding="utf-8").strip()
            if text:
                return text
    except OSError:
        pass
    return ""