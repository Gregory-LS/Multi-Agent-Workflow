"""Re-queue stranded tickets that have a worker label but no state label.

After the retry-bug incident, declined tickets were left with only
['worker-N'] labels — invisible to workers. This adds the `todo` label back.
Run:  .venv/bin/python _requeue_limbo.py
"""
from __future__ import annotations

import asyncio

from agentic_workflow.cli import _git_client
from agentic_workflow.config import get_settings
from agentic_workflow.orchestrator import (
    LABEL_BLOCKED,
    LABEL_DONE,
    LABEL_IN_PROGRESS,
    LABEL_TODO,
    WORKER_LABEL_PREFIX,
)

_STATE = {LABEL_TODO, LABEL_IN_PROGRESS, LABEL_DONE, LABEL_BLOCKED}


async def main() -> None:
    settings = get_settings()
    git = _git_client(settings)
    issues = await git.list_issues(state="opened")
    requeued = 0
    for issue in issues:
        if "pull_request" in issue:
            continue  # GitHub PR wrapper issue, not a ticket
        labels = set(issue.get("labels") or [])
        has_worker = any(str(l).startswith(WORKER_LABEL_PREFIX) for l in labels)
        has_state = bool(labels & _STATE)
        if has_worker and not has_state:
            iid = int(issue["iid"])
            await git.add_labels(iid, [LABEL_TODO])
            print(f"  requeued #{iid} -> todo  ({issue['title'][:60]})")
            requeued += 1
    print(f"Done. Requeued {requeued} ticket(s).")


if __name__ == "__main__":
    asyncio.run(main())