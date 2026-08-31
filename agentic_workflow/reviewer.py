"""Reviewer agent: the orchestrator reviews worker merge requests and accepts/declines them."""

from __future__ import annotations

import logging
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
        """Review every open MR from a worker branch. Returns a list of review outcomes."""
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
            outcome = await self.review_one(mr)
            outcomes.append(outcome)
        return outcomes

    async def review_one(self, mr: dict[str, Any]) -> dict[str, Any]:
        """Review a single MR: fetch its diff, ask the orchestrator model, act."""
        mr_iid = int(mr.get("iid") or mr.get("number"))
        title = mr.get("title", "")
        description = mr.get("description", "")
        source_branch = mr.get("source_branch", "")
        target_branch = mr.get("target_branch", "")

        logger.info("Reviewer: reviewing MR !%s: %s", mr_iid, title)

        changes = await self.gitlab.get_merge_request_changes(mr_iid)
        diffs = changes.get("changes", [])

        # Build a compact diff summary for the model.
        diff_text = self._format_diffs(diffs)

        messages = build_reviewer_messages(
            mr_title=title,
            mr_description=description,
            source_branch=source_branch,
            target_branch=target_branch,
            diff_text=diff_text,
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
            await self.gitlab.merge_merge_request(mr_iid)
            result = "merged"
            logger.info("Reviewer: MERGED MR !%s", mr_iid)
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

        return {
            "mr_iid": mr_iid,
            "title": title,
            "verdict": verdict,
            "result": result,
            "feedback": feedback,
        }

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