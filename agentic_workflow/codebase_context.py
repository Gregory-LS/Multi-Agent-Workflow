"""Build a compact, agent-friendly snapshot of the repository.

This gives the orchestrator, worker, reviewer, and chat agent real visibility
into the codebase so they can judge completeness and integration — not just
read ticket titles.

Both GitHubClient and GitLabClient expose:
  - get_repository_tree(branch) -> [{path, size, ...}, ...]
  - get_file_content(path, ref)  -> str | None
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Files that give the fastest sense of "what is this project".
_AUTO_READ = (
    "README.md", "PROJECT.md", "TASK.md", "requirements.txt", "pyproject.toml",
    "package.json", "Makefile", "Cargo.toml", "go.mod", ".env.example",
    "docker-compose.yml",
)

# Skip noise directories when listing files.
_SKIP_PREFIXES = (
    ".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__",
    ".next", "target", ".idea", ".vscode",
)


async def list_source_files(client: Any, ref: str = "main", limit: int = 400) -> list[str]:
    """Return the repo's source file paths (blobs) from the default branch."""
    try:
        tree = await client.get_repository_tree(ref)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not list repo tree: %s", exc)
        return []
    paths: list[str] = []
    for item in tree or []:
        # Both clients tag blob entries with "type": "blob".
        if item.get("type") not in (None, "blob"):
            continue
        path = str(item.get("path", "") or "")
        low = path.lower()
        if not path or path.endswith("/"):
            continue
        if any(low.startswith(prefix) for prefix in _SKIP_PREFIXES):
            continue
        paths.append(path)
    return paths[:limit]


async def gather_file_contents(
    client: Any,
    paths: list[str],
    ref: str = "main",
    per_file_limit: int = 8000,
    total_limit: int = 60000,
) -> dict[str, str]:
    """Fetch the contents of the given paths. Caps each file and the total."""
    out: dict[str, str] = {}
    used = 0
    for path in paths:
        try:
            content = await client.get_file_content(path, ref=ref)
        except Exception:  # noqa: BLE001
            content = None
        if not content:
            continue
        if len(content) > per_file_limit:
            content = content[:per_file_limit] + f"\n<!-- ...truncated {len(content) - per_file_limit} chars... -->"
        if used + len(content) > total_limit:
            out[path] = "(skipped — context budget reached)"
            break
        out[path] = content
        used += len(content)
    return out


async def build_codebase_snapshot(
    client: Any,
    ref: str = "main",
    extra_files: list[str] | None = None,
    limit: int = 400,
) -> str:
    """Build a compact markdown snapshot of the repo for agent prompts.

    Includes:
      - the file tree (paths only)
      - contents of key/config files (README, PROJECT.md, requirements, …)
      - contents of any ``extra_files`` the agent specifically needs
    """
    paths = await list_source_files(client, ref, limit)
    if extra_files:
        for p in extra_files:
            if p not in paths:
                paths.append(p)

    to_read = [p for p in _AUTO_READ if p in paths] + [p for p in (extra_files or []) if p in paths]
    contents = await gather_file_contents(client, to_read, ref=ref)

    if not paths:
        return "(No files found in repository — this may be an empty repo.)"

    parts: list[str] = []
    parts.append("## REPOSITORY FILE LAYOUT\n```")
    parts.append("\n".join(paths))
    parts.append("```\n")

    if contents:
        parts.append("## REPO FILE CONTENTS (key / config / requested files)\n")
        for path, text in contents.items():
            parts.append(f"--- File: {path} ---\n{text}\n--- End: {path} ---")

    return "\n".join(parts)