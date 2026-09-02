"""Orchestrator agent: decomposes a main task into GitLab tickets."""

from __future__ import annotations

import logging
from typing import Any

from .config import Settings
from .gitlab_client import GitLabClient
from .llm import LLMError, complete_json
from .prompts import build_orchestrator_messages

logger = logging.getLogger(__name__)

# State labels used across the workflow.
LABEL_TODO = "todo"
LABEL_IN_PROGRESS = "in_progress"
LABEL_DONE = "done"
LABEL_BLOCKED = "blocked"
WORKER_LABEL_PREFIX = "worker-"

# Colors for GitLab labels.
COLOR_TODO = "#F0AD4E"
COLOR_IN_PROGRESS = "#428BCA"
COLOR_DONE = "#5CB85C"
COLOR_BLOCKED = "#D9534F"
COLOR_WORKER = "#5B2C6F"
COLOR_ORCHESTRATION = "#888888"


class Orchestrator:
    """Plans a task and creates one GitLab issue per subtask."""

    def __init__(self, settings: Settings, gitlab: GitLabClient) -> None:
        self.settings = settings
        self.gitlab = gitlab

    async def _ensure_labels(self, num_workers: int) -> None:
        """Create all state + worker labels if missing."""
        await self.gitlab.ensure_label(LABEL_TODO, COLOR_TODO)
        await self.gitlab.ensure_label(LABEL_IN_PROGRESS, COLOR_IN_PROGRESS)
        await self.gitlab.ensure_label(LABEL_DONE, COLOR_DONE)
        await self.gitlab.ensure_label(LABEL_BLOCKED, COLOR_BLOCKED)
        await self.gitlab.ensure_label(
            self.settings.orchestration_label, COLOR_ORCHESTRATION
        )
        for i in range(1, num_workers + 1):
            await self.gitlab.ensure_label(f"{WORKER_LABEL_PREFIX}{i}", COLOR_WORKER)

    async def _find_open_orchestration(self) -> dict[str, Any] | None:
        """Return the most recent open issue with the orchestration label, if any."""
        issues = await self.gitlab.list_issues(labels=self.settings.orchestration_label)
        return issues[0] if issues else None

    async def _codebase_snapshot(self) -> str:
        """Fetch a snapshot of the current repository for the orchestrator's context."""
        try:
            from .codebase_context import build_codebase_snapshot
            from .github_client import GitHubClient
            if isinstance(self.gitlab, GitHubClient):
                project = await self.gitlab.get_project()
                default_branch = project.get("default_branch", "main")
            else:
                default_branch = "main"
            return await build_codebase_snapshot(self.gitlab, ref=default_branch)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not build codebase snapshot: %s", exc)
            return "(Repository snapshot unavailable.)"

    @staticmethod
    def _project_context() -> str:
        """Project identity from PROJECT.md, injected into agent prompts."""
        try:
            from .config import get_project_context
            return get_project_context()
        except Exception:
            return ""

    async def run(self, task: str, context: str | None = None) -> list[dict[str, Any]]:
        """Decompose ``task`` and create tickets. Returns the created issues."""
        settings = self.settings
        await self._ensure_labels(settings.num_workers)

        if settings.force_new:
            # Close all existing open issues so we start fresh.
            logger.info("force_new=True — cleaning up all existing open issues")
            existing_all = await self.gitlab.list_issues(state="opened")
            for issue in existing_all or []:
                iid = issue.get("iid")
                if iid:
                    try:
                        await self.gitlab.close_issue(iid)
                        logger.info("Closed existing issue #%s", iid)
                    except Exception as exc:
                        logger.warning("Could not close issue #%s: %s", iid, exc)
        else:
            existing = await self._find_open_orchestration()
            if existing is not None:
                raise RuntimeError(
                    f"An open orchestration issue already exists: #{existing['iid']} "
                    f"'{existing['title']}'. Set FORCE_NEW=true to create a new one."
                )

        logger.info("Orchestrator: decomposing task with %s", settings.orchestrator_model)
        repo_snapshot = await self._codebase_snapshot()
        plan = await complete_json(
            build_orchestrator_messages(
                task, settings.num_workers, context,
                project_context=self._project_context(),
                repo_snapshot=repo_snapshot,
            ),
            models=settings.orchestrator_models,
            api_key=settings.openrouter_api_key,
            max_retries=settings.max_retries,
            # DeepSeek is a reasoning model and uses many tokens for chain-of-
            # thought before the JSON. Give it plenty of room.
            max_tokens=40000,
            json_mode=False,
        )

        tickets = plan.get("tickets")
        if not isinstance(tickets, list) or not tickets:
            raise RuntimeError(
                f"Orchestrator returned no tickets. Raw plan: {plan!r}"
            )

        # Create the parent orchestration issue.
        parent = await self.gitlab.create_issue(
            title=f"[Orchestration] {plan.get('task_summary', task[:80])}",
            description=(
                f"**Main task:**\n{task}\n\n"
                f"**Plan:**\n{plan.get('task_summary', '')}\n\n"
                "This issue tracks the overall orchestration. Subtasks are separate tickets."
            ),
            labels=[settings.orchestration_label],
        )
        logger.info("Created orchestration issue #%s", parent["iid"])

        created: list[dict[str, Any]] = []
        for idx, ticket in enumerate(tickets, start=1):
            title = str(ticket.get("title", "")).strip()
            if not title:
                logger.warning("Skipping ticket with empty title: %r", ticket)
                continue
            description = str(ticket.get("description", "")).strip()
            deps = ticket.get("dependencies") or []
            agent_hint = str(ticket.get("agent", "any")).strip().lower()

            # Resolve worker assignment: explicit hint or round-robin.
            worker_index = self._resolve_worker(agent_hint, idx, settings.num_workers)
            worker_label = f"{WORKER_LABEL_PREFIX}{worker_index}"

            body = self._build_ticket_description(
                description=description,
                deps=deps,
                worker_label=worker_label,
                parent_iid=parent["iid"],
                parent_title=parent["title"],
            )

            try:
                issue = await self.gitlab.create_issue(
                    title=title,
                    description=body,
                    labels=[LABEL_TODO, worker_label],
                )
            except Exception as exc:  # noqa: BLE001 - surface a clear, non-silent error
                logger.error("Failed to create ticket #%d '%s': %s", idx, title, exc)
                raise RuntimeError(
                    f"Failed to create ticket #{idx} ('{title}') on the git host: {exc}"
                ) from exc
            created.append(issue)
            logger.info("Created ticket #%s -> %s", issue["iid"], title)

        return created

    @staticmethod
    def _resolve_worker(agent_hint: str, idx: int, num_workers: int) -> int:
        """Map an agent hint to a worker index (1-based)."""
        if agent_hint.startswith(WORKER_LABEL_PREFIX):
            try:
                n = int(agent_hint[len(WORKER_LABEL_PREFIX):])
                if 1 <= n <= num_workers:
                    return n
            except ValueError:
                pass
        # Round-robin fallback.
        return ((idx - 1) % num_workers) + 1

    @staticmethod
    def _build_ticket_description(
        description: str,
        deps: list[str],
        worker_label: str,
        parent_iid: int,
        parent_title: str,
    ) -> str:
        lines = [
            f"**Assigned to:** `{worker_label}`",
            f"**Parent:** #{parent_iid} — {parent_title}",
        ]
        if deps:
            lines.append(f"**Dependencies:** {', '.join(str(d) for d in deps)}")
        lines.append("")
        lines.append(description or "_No description provided._")
        lines.append("")
        lines.append("---")
        lines.append("_Automated ticket created by the Orchestrator agent._")
        return "\n".join(lines)