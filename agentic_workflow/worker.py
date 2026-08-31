"""Worker agent: polls GitLab for assigned tickets, works them, commits to a branch, opens an MR."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from .config import Settings
from .gitlab_client import GitLabClient
from .llm import complete
from .orchestrator import (
    LABEL_BLOCKED,
    LABEL_DONE,
    LABEL_IN_PROGRESS,
    LABEL_TODO,
    WORKER_LABEL_PREFIX,
)
from .prompts import build_worker_messages

logger = logging.getLogger(__name__)

# Match a comment tag we leave when a worker has already processed a ticket.
_RESULT_TAG_RE = re.compile(r"^## Worker result.*$", re.MULTILINE)

# Branch name prefix for worker branches.
BRANCH_PREFIX = "agentic/"


class Worker:
    def __init__(self, name: str, settings: Settings, gitlab: GitLabClient) -> None:
        self.name = name
        self.settings = settings
        self.gitlab = gitlab
        # name is already e.g. "worker-1" — don't double-prefix.
        self.worker_label = name

    # ------------------------------------------------------------------ loop

    async def run_forever(self, one_shot: bool = False) -> None:
        """Poll for tickets until interrupted (or one pass if ``one_shot``)."""
        await self.gitlab.ensure_label(self.worker_label)
        logger.info("Worker '%s' started (label=%s)", self.name, self.worker_label)
        while True:
            try:
                processed = await self.run_once()
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                logger.exception("Worker '%s' pass failed: %s", self.name, exc)
                processed = 0
            if one_shot:
                return
            if processed == 0:
                await asyncio.sleep(self.settings.poll_interval_seconds)

    async def run_once(self) -> int:
        """Handle one polling pass. Returns number of tickets processed."""
        issues = await self.gitlab.list_issues(
            labels=f"{self.worker_label},{LABEL_TODO}"
        )
        ticket = next(
            (i for i in issues if self._is_assignee(i)), None
        )
        if ticket is None:
            logger.debug("Worker '%s': no tickets queued", self.name)
            return 0

        iid = int(ticket["iid"])
        logger.info(
            "Worker '%s' claiming ticket #%s: %s", self.name, iid, ticket["title"]
        )
        await self.gitlab.add_labels(iid, [LABEL_IN_PROGRESS])
        await self.gitlab.remove_labels(
            iid, [LABEL_TODO]
        )

        try:
            await self._work_and_report(ticket)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Worker '%s' failed ticket #%s", self.name, iid)
            await self.gitlab.remove_labels(iid, [LABEL_IN_PROGRESS])
            await self.gitlab.add_labels(iid, [LABEL_BLOCKED])
            await self.gitlab.add_note(
                iid,
                f"## Worker result ({self.name}) — FAILED\n\n```\n{exc}\n```\n\n"
                f"@{self.name} failed to complete this ticket.",
            )
        finally:
            pass
        return 1

    def _is_assignee(self, issue: dict[str, Any]) -> bool:
        """A ticket is ours if it has our worker label and the todo label."""
        labels = set(issue.get("labels") or [])
        return self.worker_label in labels and LABEL_TODO in labels

    # ------------------------------------------------------------------ work

    async def _work_and_report(self, ticket: dict[str, Any]) -> None:
        iid = int(ticket["iid"])
        description = ticket.get("description", "")
        parent_summary = self._extract_parent_summary(description)

        messages = build_worker_messages(
            ticket_title=ticket.get("title", ""),
            ticket_description=description,
            ticket_labels=ticket.get("labels", []),
            parent_summary=parent_summary,
        )

        logger.info(
            "Worker '%s' asking %s", self.name, self.settings.worker_model
        )
        result = await complete(
            messages,
            models=self.settings.worker_models,
            api_key=self.settings.openrouter_api_key,
            max_retries=self.settings.max_retries,
        )

        # Try to parse structured output (files + summary). Fall back to plain text.
        files, summary = self._parse_worker_output(result)

        if files:
            mr_url = await self._commit_and_open_mr(ticket, files, summary)
            comment_body = (
                f"## Worker result ({self.name})\n\n"
                f"**Summary:** {summary}\n\n"
                f"**Merge request:** {mr_url}\n\n"
                f"**Files changed:**\n"
                + "\n".join(f"- `{path}`" for path in files)
            )
        else:
            comment_body = f"## Worker result ({self.name})\n\n" + result.strip()

        await self.gitlab.add_note(iid, comment_body)

        await self.gitlab.remove_labels(iid, [LABEL_IN_PROGRESS])
        await self.gitlab.add_labels(iid, [LABEL_DONE])
        logger.info("Worker '%s' completed ticket #%s", self.name, iid)

    # ------------------------------------------------------------------ git

    async def _commit_and_open_mr(
        self,
        ticket: dict[str, Any],
        files: dict[str, str],
        summary: str,
    ) -> str:
        """Create a branch, commit the worker's files, and open a merge request.

        Returns the MR web URL.
        """
        iid = int(ticket["iid"])
        project = await self.gitlab.get_project()
        default_branch = project.get("default_branch", "main")

        # Sanitize the ticket title into a branch slug.
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", ticket.get("title", "")).strip("-").lower()
        branch = f"{BRANCH_PREFIX}{self.name}/ticket-{iid}/{slug or 'work'}"
        # GitLab branch names have a 255-char limit.
        branch = branch[:255].rstrip("-")

        # Create the branch from the default branch.
        try:
            await self.gitlab.create_branch(branch, default_branch)
        except Exception as exc:  # noqa: BLE001
            # Branch may already exist from a previous attempt — that's fine.
            logger.warning("Branch create (may already exist): %s", exc)

        # Build commit actions.
        actions: list[dict[str, Any]] = []
        for path, content in files.items():
            # Normalise path separators for GitLab.
            path = path.replace("\\", "/").lstrip("/")
            actions.append(
                {
                    "action": "create",
                    "file_path": path,
                    "content": content,
                }
            )

        commit_message = (
            f"[{self.name}] Ticket #{iid}: {ticket.get('title', '')}\n\n{summary}"
        )
        await self.gitlab.create_commit(branch, commit_message, actions)

        mr = await self.gitlab.create_merge_request(
            source_branch=branch,
            target_branch=default_branch,
            title=f"Resolve #{iid}: {ticket.get('title', '')}",
            description=(
                f"**Ticket:** #{iid}\n\n"
                f"**Worker:** `{self.name}`\n\n"
                f"**Summary:**\n{summary}\n\n"
                f"**Files:**\n"
                + "\n".join(f"- `{path}`" for path in files)
            ),
        )
        logger.info(
            "Worker '%s' opened MR !%s for ticket #%s",
            self.name, mr.get("iid"), iid,
        )
        return str(mr.get("web_url", ""))

    # ------------------------------------------------------------------ parsing

    @staticmethod
    def _parse_worker_output(text: str) -> tuple[dict[str, str], str]:
        """Parse the worker's response into (files, summary).

        The worker is prompted to return a JSON block like:

            ```json
            {
              "summary": "what was done",
              "files": {
                "path/to/file.py": "file contents",
                "README.md": "..."
              }
            }
            ```

        If no valid JSON is found, returns ({}, text) so the caller falls back
        to posting the raw text as a comment.
        """
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            # Try to extract a ```json ... ``` fence.
            match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
            if not match:
                return {}, text
            try:
                data = json.loads(match.group(1))
            except json.JSONDecodeError:
                return {}, text

        if not isinstance(data, dict):
            return {}, text

        files_raw = data.get("files")
        if not isinstance(files_raw, dict) or not files_raw:
            return {}, text

        files: dict[str, str] = {}
        for path, content in files_raw.items():
            if isinstance(path, str) and isinstance(content, str):
                files[path] = content

        if not files:
            return {}, text

        summary = str(data.get("summary", "")).strip() or "No summary provided."
        return files, summary

    @staticmethod
    def _extract_parent_summary(description: str) -> str | None:
        """Pull the parent orchestration title out of the ticket description."""
        match = re.search(
            r"\*\*Parent:\*\*\s*#?(\d+)\s*[—-]\s*(.+)", description
        )
        if match:
            return f"Parent orchestration ticket: {match.group(2).strip()}"
        return None