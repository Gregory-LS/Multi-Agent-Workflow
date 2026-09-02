"""Reviewer agent: the orchestrator reviews worker merge requests and accepts/declines them."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from .config import Settings
from .gitlab_client import GitLabClient
from .llm import complete_json
from .prompts import build_reviewer_messages
from .worker import BRANCH_PREFIX

logger = logging.getLogger(__name__)


class Reviewer:
    """Reviews open merge requests opened by workers and merges or closes them."""

    def __init__(self, settings: Settings, gitlab: GitLabClient) -> None:
        self.settings = settings
        self.gitlab = gitlab

    async def review_all(self) -> list[dict[str, Any]]:
        """Review every open MR from a worker branch. Returns a list of review outcomes.

        Each MR is reviewed independently (try/except per MR) so a single
        problematic PR — e.g. one with a merge conflict or a transient LLM
        failure — cannot block the other PRs from being reviewed. This is what
        keeps every worker's finished work moving through review with zero
        pipeline stalls.
        """
        mrs = await self.gitlab.list_merge_requests(state="opened")
        outcomes: list[dict[str, Any]] = []
        for mr in mrs:
            source = mr.get("source_branch", "")
            if not source.startswith(BRANCH_PREFIX):
                logger.info(
                    "Reviewer: skipping MR !%s (source branch '%s' not from a worker)",
                    mr.get("iid"), source,
                )
                continue
            try:
                outcome = await self.review_one(mr)
                outcomes.append(outcome)
            except Exception as exc:  # noqa: BLE001 - keep reviewing the other PRs
                logger.warning(
                    "Reviewer: could not process MR !%s (%s): %s",
                    mr.get("iid"), source, exc,
                )
        return outcomes

    async def review_one(self, mr: dict[str, Any]) -> dict[str, Any]:
        """Review a single MR: fetch its diff, ask the orchestrator model, act."""
        mr_iid = int(mr.get("iid") or mr.get("number"))
        title = mr.get("title", "")
        description = mr.get("description", "")
        source_branch = mr.get("source_branch", "")
        target_branch = mr.get("target_branch", "")

        logger.info("Reviewer: reviewing MR !%s: %s", mr_iid, title)

        # Bring the PR branch up to date with the latest target branch BEFORE
        # reviewing. Parallel workers each branched from main; once an earlier
        # PR merges, later PRs go stale and would otherwise 405 with conflicts
        # even though their work touched different files. Syncing first makes
        # those PRs merge cleanly instead of stalling the pipeline.
        await self._sync_pr_branch(mr_iid)

        changes = await self.gitlab.get_merge_request_changes(mr_iid)
        diffs = changes.get("changes", [])

        # Build a compact diff summary for the model.
        diff_text = self._format_diffs(diffs)

        # Reviewer needs the FULL contents of the changed files (not just the
        # diff hunks) to judge completeness — plus a repo snapshot for context.
        repo_snapshot = await self._codebase_snapshot()
        changed_files_text = await self._changed_files_content(diffs, source_branch)

        messages = build_reviewer_messages(
            mr_title=title,
            mr_description=description,
            source_branch=source_branch,
            target_branch=target_branch,
            diff_text=diff_text,
            project_context=self._project_context(),
            repo_snapshot=repo_snapshot,
            changed_files=changed_files_text,
        )

        decision = await complete_json(
            messages,
            models=self.settings.orchestrator_models,
            api_key=self.settings.openrouter_api_key,
            max_retries=self.settings.max_retries,
        )

        verdict = str(decision.get("verdict", "decline")).strip().lower()
        feedback = str(decision.get("feedback", "")).strip()

        if verdict in ("approve", "accept", "merge"):
            try:
                await self.gitlab.merge_merge_request(mr_iid)
                result = "merged"
                logger.info("Reviewer: MERGED MR !%s", mr_iid)
            except Exception as exc:  # noqa: BLE001 - e.g. merge conflict
                # If the merge failed because the branch went stale (a *later*
                # PR merging can never affect this one, but concurrent PRs and
                # the time between review and merge can), sync once more and
                # retry before giving up. Only a genuine overlapping conflict
                # falls through to being declined → fix ticket.
                logger.warning(
                    "Reviewer: MR !%s merge attempt failed (%s) — syncing branch and retrying",
                    mr_iid, exc,
                )
                try:
                    await self._sync_pr_branch(mr_iid)
                    await asyncio.sleep(2)  # let mergeability recompute
                    await self.gitlab.merge_merge_request(mr_iid)
                    result = "merged"
                    logger.info("Reviewer: MERGED MR !%s after branch sync", mr_iid)
                except Exception as exc2:  # noqa: BLE001 - genuine conflict remains
                    # A PR that cannot be merged even after syncing should be
                    # declined so the supervisor can create a fix ticket with
                    # this feedback — otherwise it sits open forever.
                    logger.warning(
                        "Reviewer: MR !%s still cannot be merged (%s) — treating as declined",
                        mr_iid, exc2,
                    )
                    try:
                        await self.gitlab.close_merge_request(mr_iid)
                    except Exception as close_exc:  # noqa: BLE001
                        logger.warning("Reviewer: could not close MR !%s: %s", mr_iid, close_exc)
                    feedback = (feedback + "\n\n").strip() if feedback else ""
                    feedback += (
                        f"(The PR could not be merged automatically: {exc2}. "
                        "Rebase onto the latest default branch and fix any conflicts, "
                        "then resubmit.)"
                    )
                    result = "declined"
                    logger.info("Reviewer: DECLINED MR !%s (unmergeable after sync)", mr_iid)
        else:
            await self.gitlab.close_merge_request(mr_iid)
            result = "declined"
            logger.info("Reviewer: DECLINED MR !%s", mr_iid)

        # Post the review feedback as a comment on the MR.
        comment = (
            f"## Orchestrator review — {result.upper()}\n\n"
            f"**Verdict:** {verdict}\n\n"
            f"**Feedback:**\n{feedback or '_No feedback provided._'}"
        )
        await self.gitlab.add_mr_note(mr_iid, comment)

        # Also post the feedback to the linked ISSUE/TICKET so the worker can
        # read it on retry. Extract the ticket IID from the MR description
        # (format: "**Ticket:** #N"); fall back to the source branch
        # (agentic/<worker>/ticket-N/...) so feedback is never lost just
        # because the description body wasn't populated.
        ticket_iid = self._parse_ticket_iid(description)
        if ticket_iid is None and source_branch:
            m = re.search(r"ticket-(\d+)", source_branch)
            if m:
                ticket_iid = int(m.group(1))
        if ticket_iid is not None:
            ticket_note = (
                f"## Review feedback ({result})\n\n"
                f"The orchestrator reviewed the PR (`!{mr_iid}`) for this ticket.\n\n"
                f"**Verdict:** {verdict}\n\n"
                f"**Feedback:**\n{feedback or '_No feedback provided._'}\n\n"
                f"---\n_If declined: the worker must address this feedback on the next attempt._"
            )
            try:
                await self.gitlab.add_note(ticket_iid, ticket_note)
                logger.info(
                    "Reviewer: posted feedback to ticket #%s for MR !%s",
                    ticket_iid, mr_iid,
                )
            except Exception as exc:
                logger.warning(
                    "Could not post feedback to ticket #%s: %s", ticket_iid, exc,
                )

        # 🔁 Clean up the worker branch after merge or decline.
        if source_branch:
            try:
                await self.gitlab.delete_branch(source_branch)
                logger.info("Reviewer: deleted branch '%s' after %s", source_branch, result)
            except Exception as exc:
                logger.warning("Reviewer: could not delete branch '%s': %s", source_branch, exc)

        return {
            "mr_iid": mr_iid,
            "title": title,
            "verdict": verdict,
            "result": result,
            "feedback": feedback,
        }

    async def _sync_pr_branch(self, mr_iid: int, max_wait: float = 20.0) -> bool:
        """Bring a PR branch up to date with its target branch.

        Workers open PRs from ``main`` independently, in parallel. The moment
        one PR merges, the other PRs' branches are based on an older ``main``.
        GitHub then refuses to merge them with 405 "Pull Request has merge
        conflicts" — even though the changed files don't overlap. This method
        calls the platform's "update branch" (GitHub) / "rebase" (GitLab) API
        so the PR branch tracks the latest target branch, resolving stale-branch
        conflicts automatically.

        Returns True if the sync was attempted or the PR mergeability is
        unknown/unavailable; False only if the sync raised (genuine conflict).
        """
        updater = getattr(self.gitlab, "update_merge_request_branch", None)
        if updater is None:
            return True  # platform doesn't expose it — let merge attempt handle it
        try:
            await updater(mr_iid)
            logger.info("Reviewer: synced MR !%s branch to latest target", mr_iid)
        except Exception as exc:  # noqa: BLE001 - genuine conflict or unsupported
            logger.warning(
                "Reviewer: could not sync MR !%s branch (%s) — genuine conflict likely",
                mr_iid, exc,
            )
            return False
        # GitHub computes mergeability asynchronously; give it a moment so a
        # JUST-synced branch isn't judged stale by a cached mergeability state.
        await asyncio.sleep(min(3.0, max_wait))
        return True

    @staticmethod
    def _project_context() -> str:
        """Project identity from PROJECT.md, injected into reviewer prompts."""
        try:
            from .config import get_project_context
            return get_project_context()
        except Exception:
            return ""

    async def _codebase_snapshot(self) -> str:
        """Fetch a snapshot of the repository (default branch) for context."""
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
            logger.warning("Reviewer: could not build repo snapshot: %s", exc)
            return "(Repository snapshot unavailable.)"

    async def _changed_files_content(
        self, diffs: list[dict[str, Any]], source_branch: str
    ) -> str:
        """Fetch the full current contents of the changed files from the PR branch.

        The diff shows hunks; the reviewer also needs the complete files to judge
        whether the implementation is finished and correct.
        """
        changed_paths: list[str] = []
        for change in diffs or []:
            new_path = change.get("new_path", "") or change.get("old_path", "")
            if new_path:
                changed_paths.append(new_path)
        if not changed_paths:
            return "(No file paths available in the changed files.)"

        try:
            from .codebase_context import gather_file_contents
            contents = await gather_file_contents(
                self.gitlab, changed_paths, ref=source_branch or "main",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reviewer: could not fetch changed files: %s", exc)
            return "(Could not fetch changed file contents.)"

        if not contents:
            return "(Changed files could not be read from the branch.)"

        parts = ["## FULL CONTENTS OF CHANGED FILES (from PR branch)"]
        for path, text in contents.items():
            parts.append(f"--- File: {path} ---\n{text}\n--- End: {path} ---")
        return "\n\n".join(parts)

    @staticmethod
    def _parse_ticket_iid(description: str) -> int | None:
        """Extract the ticket IID from the MR description.

        Worker MR descriptions contain:  **Ticket:** #42
        """
        match = re.search(r"\*\*Ticket:\*\*\s*#?(\d+)", description)
        if match:
            return int(match.group(1))
        return None

    @staticmethod
    def _format_diffs(diffs: list[dict[str, Any]]) -> str:
        """Format GitLab MR changes into a compact text diff for the model."""
        if not diffs:
            return "_No file changes found._"

        parts: list[str] = []
        for change in diffs:
            old_path = change.get("old_path", "")
            new_path = change.get("new_path", "")
            path = new_path or old_path
            diff = change.get("diff", "")
            parts.append(f"### {path}\n```diff\n{diff}\n```")
        return "\n\n".join(parts)