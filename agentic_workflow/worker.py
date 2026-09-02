"""Worker agent: polls GitLab for assigned tickets, works them, commits to a branch, opens an MR."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

from .config import Settings
from .gitlab_client import GitLabClient
from .llm import complete, complete_json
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
        # When someone creates work for this worker (e.g. a fix ticket), they
        # can set this event so an idle worker stops sleeping and polls NOW.
        self.wake = asyncio.Event()
        # Optional callable returning True while the build is paused.
        self.pause_check = None

    def wake_up(self) -> None:
        """Tell a sleeping worker to re-poll immediately (new work available)."""
        self.wake.set()

    async def _maybe_pause(self) -> bool:
        if self.pause_check and self.pause_check():
            await asyncio.sleep(1)
            return True
        return False

    # ------------------------------------------------------------------ loop

    async def run_forever(self, one_shot: bool = False) -> None:
        """Continuously claim + work tickets with ZERO idle gap.

        Each pass claims the NEXT ticket immediately after finishing the
        previous one (no supervisor round-trip, no gather barrier). The worker
        only sleeps when there is genuinely nothing left for it, and it can be
        woken instantly via ``wake_up()`` when new work (e.g. a fix ticket) is
        created. This is what eliminates worker downtime.
        """
        await self.gitlab.ensure_label(self.worker_label)
        logger.info("Worker '%s' started (label=%s)", self.name, self.worker_label)
        while True:
            if await self._maybe_pause():
                continue
            try:
                worked = await self.run_once()
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                logger.exception("Worker '%s' pass failed: %s", self.name, exc)
                worked = 0
            if one_shot:
                return
            if worked == 0:
                # No work for us right now. Sleep until wake-up signals new
                # work, or the poll interval elapses, whichever comes first.
                try:
                    await asyncio.wait_for(self.wake.wait(),
                                           timeout=self.settings.poll_interval_seconds)
                except asyncio.TimeoutError:
                    pass
                self.wake.clear()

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

        # Fetch existing files referenced in the ticket description.
        existing_files = self._parse_existing_file_refs(description)
        existing_contents = await self._fetch_existing_files(existing_files)

        # Fetch a repo-wide snapshot so the worker knows the full layout,
        # even when the ticket only references a few files.
        repo_snapshot = await self._codebase_snapshot()

        # Fetch previous review feedback from issue notes (if this is a retry).
        review_feedback = await self._fetch_review_feedback(iid)

        # Fetch user guidance from the orchestration ticket.
        user_guidance = await self._fetch_orchestration_guidance()

        messages = build_worker_messages(
            ticket_title=ticket.get("title", ""),
            ticket_description=description,
            ticket_labels=ticket.get("labels", []),
            parent_summary=parent_summary,
            existing_files=existing_contents,
            review_feedback=review_feedback,
            user_guidance=user_guidance,
            project_context=self._project_context(),
            repo_snapshot=repo_snapshot,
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

        # Create the branch from the default branch. On a retry the branch
        # already exists with stale content from the declined attempt — delete
        # it first so the new work is based on the CURRENT default branch.
        try:
            await self.gitlab.delete_branch(branch)
            logger.info("Deleted stale branch %s (retry)", branch)
        except Exception:  # noqa: BLE001 - did not exist, that's fine
            pass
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

        mr = await self._create_or_reuse_merge_request(
            branch=branch,
            target_branch=default_branch,
            iid=iid,
            title=ticket.get("title", ""),
            summary=summary,
            files=files,
        )
        logger.info(
            "Worker '%s' opened/reused MR !%s for ticket #%s",
            self.name, mr.get("iid"), iid,
        )
        return str(mr.get("web_url", ""))

    async def _create_or_reuse_merge_request(
        self,
        *,
        branch: str,
        target_branch: str,
        iid: int,
        title: str,
        summary: str,
        files: dict[str, str],
    ) -> dict[str, Any]:
        """Open a merge request, or reuse an existing open one for ``branch``.

        When a ticket is retried the worker uses the exact same branch name, so
        opening a second PR fails with GitHub's 422 "A pull request already
        exists". Instead of failing, look for the already-open PR and reuse it.
        """
        description = (
            f"**Ticket:** #{iid}\n\n"
            f"**Worker:** `{self.name}`\n\n"
            f"**Summary:**\n{summary}\n\n"
            f"**Files:**\n"
            + "\n".join(f"- `{path}`" for path in files)
        )
        pr_title = f"Resolve #{iid}: {title}"

        try:
            return await self.gitlab.create_merge_request(
                source_branch=branch,
                target_branch=target_branch,
                title=pr_title,
                description=description,
            )
        except Exception as exc:  # noqa: BLE001 - fall back to reuse
            logger.warning(
                "create_merge_request failed (%s); looking for an existing open MR on '%s'",
                exc, branch,
            )
        try:
            existing = await self.gitlab.list_merge_requests(state="opened")
        except Exception as exc:  # noqa: BLE001
            logger.error("Could not list merge requests to reuse one: %s", exc)
            raise
        for mr in existing or []:
            if mr.get("source_branch") == branch:
                logger.info("Reusing existing open MR !%s for branch '%s'", mr.get("iid"), branch)
                return mr
        raise RuntimeError(
            f"No existing MR found for branch '{branch}' after "
            "create_merge_request failed."
        )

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

    @staticmethod
    def _parse_existing_file_refs(description: str) -> list[str]:
        """Parse existing file paths from the ticket description.

        Two sources:
        1. An explicit line:  EXISTING FILES: path1, path/to/file2, ...
        2. Backticked code-file paths anywhere, e.g. `server.py`.
        """
        refs: list[str] = []
        match = re.search(
            r"EXISTING\s+FILES:\s*(.+)",
            description,
            re.IGNORECASE,
        )
        if match:
            refs += [
                p.strip()
                for p in match.group(1).split(",")
                if p.strip() and not p.strip().startswith("(")
            ]
        refs += re.findall(
            r"`([\w./\-]+\.(?:py|js|html|css|json|md|toml|yml|yaml|sh))`",
            description,
        )
        # Dedupe, preserve order, normalise leading "./".
        seen: set[str] = set()
        out: list[str] = []
        for ref in refs:
            ref = ref.strip().lstrip("./")
            if ref and ref not in seen:
                seen.add(ref)
                out.append(ref)
        return out

    async def _fetch_existing_files(self, paths: list[str]) -> dict[str, str]:
        """Fetch the contents of files from the default branch of the repo.

        Returns a dict mapping file path -> content (or path -> error message).
        """
        if not paths:
            return {}

        try:
            project = await self.gitlab.get_project()
        except Exception:
            logger.warning("Could not fetch project info for existing files")
            return {}

        default_branch = project.get("default_branch", "main")
        contents: dict[str, str] = {}

        for path in paths:
            try:
                content = await self.gitlab.get_file_content(path, ref=default_branch)
                if content is not None:
                    contents[path] = content
                    logger.info("Fetched existing file: %s", path)
            except Exception as exc:
                logger.warning("Could not fetch existing file %s: %s", path, exc)
                contents[path] = f"<!-- ERROR: could not fetch {path}: {exc} -->"

        return contents

    @staticmethod
    def _project_context() -> str:
        """Project identity from PROJECT.md, injected into worker prompts."""
        try:
            from .config import get_project_context
            return get_project_context()
        except Exception:
            return ""

    async def _codebase_snapshot(self) -> str:
        """Fetch a snapshot of the repository for the worker's context."""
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
            logger.warning("Worker: could not build repo snapshot: %s", exc)
            return "(Repository snapshot unavailable.)"

    @staticmethod
    def _review_feedback_tag_re() -> re.Pattern:
        return re.compile(
            r"^## Review feedback \((merged|declined)\)\s*$",
            re.MULTILINE | re.IGNORECASE,
        )

    async def _fetch_review_feedback(self, iid: int) -> str | None:
        """Read issue notes for review feedback posted by the orchestrator.

        Returns the most recent feedback as a formatted string, or None.
        """
        try:
            notes = await self.gitlab.list_notes(iid)
        except Exception:
            logger.warning("Could not fetch notes for ticket #%s", iid)
            return None

        tag_re = self._review_feedback_tag_re()
        latest: str | None = None
        latest_ts: str = ""

        for note in notes or []:
            body = str(note.get("body", ""))
            if tag_re.search(body):
                ts = str(note.get("created_at") or "")
                if ts >= latest_ts:
                    latest = body
                    latest_ts = ts

        if latest:
            logger.info("Found review feedback for ticket #%s", iid)
        return latest

    async def _fetch_orchestration_guidance(self) -> str | None:
        """Fetch the most recent user-guidance comment from the orchestration ticket."""
        try:
            issues = await self.gitlab.list_issues(
                labels=self.settings.orchestration_label, state="opened",
            )
        except Exception:
            return None
        if not issues:
            return None
        orch_iid = int(issues[0]["iid"])
        try:
            notes = await self.gitlab.list_notes(orch_iid)
        except Exception:
            return None
        guidances: list[str] = []
        for note in notes or []:
            body = str(note.get("body", ""))
            if body.startswith("## 🧑 User Guidance") or body.startswith("## User Guidance"):
                guidances.append(body)
        if guidances:
            latest = guidances[-1]
            logger.info("Found user guidance for orchestration #%s", orch_iid)
            return latest
        return None