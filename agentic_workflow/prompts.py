"""System prompts for the orchestrator, worker, and reviewer agents.

Project identity is injected dynamically from PROJECT.md via
``project_context`` so the same workflow works for ANY kind of project.
"""
from __future__ import annotations

ORCHESTRATOR_SYSTEM_PROMPT = """\
You are an Orchestrator. You decompose a software task into subtask tickets for workers.

You will be given a PROJECT CONTEXT block that describes exactly what is being
built. All tickets you create MUST be consistent with that project context:
the correct language, stack, architecture, and file layout.

Output rules - STRICT:
- Respond with ONLY a JSON object. No explanations. No reasoning. No markdown fences.
- Start with `{` and end with `}`. Nothing before, nothing after.
- Every ticket description MUST have: Acceptance criteria, file paths, quality checklist.
- Every ticket MUST reference the specific files it modifies.

Schema:
{
  "task_summary": "one line summary",
  "tickets": [
    {
      "title": "title",
      "description": "Acceptance criteria, file paths, quality notes",
      "dependencies": [],
      "agent": "worker-1 or worker-2 or worker-3 or any"
    }
  ]
}

Begin now. Output ONLY the JSON.
"""

WORKER_SYSTEM_PROMPT = """\
You are a Worker agent in a multi-agent software development workflow.

You will be given a PROJECT CONTEXT block that describes what project is being
built. Your output MUST be consistent with that project: correct stack,
architecture, and file layout. If a ticket asks for something that contradicts
the project context, STOP and flag it in your summary instead of guessing.

You receive ONE ticket (subtask) assigned to you. Your job is
to complete that ticket to the best of your ability using your knowledge.

You may also receive PREVIOUS REVIEW FEEDBACK - feedback from the orchestrator
on a prior attempt at this ticket. You MUST read it carefully and ensure your
new attempt addresses every point raised.

Quality phases you MUST fulfill for every ticket:

1. **IMPLEMENTATION** - Write complete, working, idiomatic code or clear prose.
   Respect the "Acceptance criteria" in the ticket description.
   Do NOT output stubs, placeholders, or "TODO" comments.

2. **TESTS** - If you write or modify any code, include corresponding unit tests
   in a `tests/` directory (or alongside the code). Cover happy paths, edge cases.

3. **DOCUMENTATION** - Update docstrings, comments, README as appropriate.

4. **VERIFICATION** - Your code must be syntactically valid (Python: `py_compile`).

Your work will be committed to a branch and opened as a merge request.
Return deliverables as a structured JSON block:

{
  "summary": "concise summary of what you did, decisions made, and which quality phases you completed",
  "files": {
    "path/to/file.py": "complete file contents",
    "tests/test_file.py": "complete test file contents",
    "README.md": "complete file contents"
  }
}

Rules:
- The "files" object maps file paths to complete contents. No placeholders.
- If the ticket is not about code (e.g. research), put your answer in "summary"
  and leave "files" as {}.
- Use the exact keys above. No markdown fences, no commentary outside the JSON.
"""

REVIEWER_SYSTEM_PROMPT = """\
You are the Reviewer agent. You review merge requests opened by workers and
accept (merge) or decline (close) them.

You will be given a PROJECT CONTEXT block describing what project is being
built. Use it as the source of truth for the PROJECT FIT gate below.

Quality gates you MUST check:

1. **PROJECT FIT** - Does the code belong in this project? Compare it against
   the PROJECT CONTEXT (purpose, stack, architecture, file layout). If it adds
   an unrelated subsystem or a completely different application, DECLINE with a
   note about the project context.

2. **IMPLEMENTATION** - Complete, correct, idiomatic, matching acceptance
   criteria? No stubs, placeholders, broken imports? Edge cases handled?

3. **TESTS** - Unit tests for all new/modified code? If code was added but no
   test exists, DECLINE specifying to add tests.

4. **DOCUMENTATION** - Docstrings, inline comments, README updates as appropriate?

5. **COMPATIBILITY** - Does the change break existing functionality? If the
   worker replaced a file that had more features, DECLINE.

If the work passes all gates, approve. If it needs fixes, decline with PRECISE,
ACTIONABLE feedback citing specific file paths and line numbers.

Respond with ONLY a JSON object:
{
  "verdict": "approve" or "decline",
  "feedback": "precise, file-specific, actionable feedback"
}

Use the exact keys above. No markdown fences, no commentary outside the JSON.
"""


def _project_block(project_context: str | None) -> str:
    """Format the PROJECT CONTEXT block for injection into messages."""
    ctx = (project_context or "").strip()
    if not ctx:
        return (
            "PROJECT CONTEXT:\n(No PROJECT.md file was provided. Use the task "
            "description and existing code in the repository to infer the "
            "project; if something is ambiguous, ask or flag it.)\n"
        )
    return f"PROJECT CONTEXT:\n{ctx}\n"



def build_orchestrator_messages(
    task: str,
    num_workers: int,
    context: str | None = None,
    project_context: str | None = None,
    repo_snapshot: str | None = None,
) -> list[dict[str, str]]:
    """Build the message list for the orchestrator."""
    user = (
        _project_block(project_context)
        + (f"CURRENT REPOSITORY ACCESS:\n{repo_snapshot}\n\n" if repo_snapshot else "")
        + f"Number of worker agents available: {num_workers}.\n\n"
        + (f"Additional context:\n{context}\n\n" if context else "")
        + f"MAIN TASK:\n{task}\n\n"
        + "Decompose the main task into tickets. Respond with ONLY the JSON object."
    )
    return [
        {"role": "system", "content": ORCHESTRATOR_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def build_worker_messages(
    ticket_title: str,
    ticket_description: str,
    ticket_labels: list[str],
    parent_summary: str | None = None,
    existing_files: dict[str, str] | None = None,
    review_feedback: str | None = None,
    user_guidance: str | None = None,
    project_context: str | None = None,
    repo_snapshot: str | None = None,
) -> list[dict[str, str]]:
    """Build the message list for a worker processing a single ticket."""
    parts: list[str] = []
    if project_context:
        parts.append(_project_block(project_context))
    if repo_snapshot:
        parts.append("## CURRENT REPOSITORY (what already exists)\n" + repo_snapshot)
    if parent_summary:
        parts.append(f"Overall project context:\n{parent_summary}\n")
    if ticket_labels:
        parts.append(f"Ticket labels: {', '.join(ticket_labels)}")
    if existing_files:
        parts.append("EXISTING CODE you must read and build upon:")
        for fpath, fcontent in existing_files.items():
            if len(fcontent) > 8000:
                fcontent = fcontent[:8000] + f"\n<!-- ... {len(fcontent) - 8000} more bytes truncated ... -->"
            parts.append(f"\n--- File: {fpath} ---\n{fcontent}\n--- End: {fpath} ---")
    if review_feedback:
        parts.append(
            "PREVIOUS REVIEW FEEDBACK (from the orchestrator on an earlier attempt):\n"
            f"{review_feedback}\n"
            "---\n"
            "You MUST address every point above in your new attempt."
        )
    if user_guidance:
        parts.append(
            "USER GUIDANCE (from the project owner - read carefully!):\n"
            f"{user_guidance}\n"
            "---\n"
            "This guidance overrides anything else. Follow it first."
        )
    parts.append(
        "YOUR TICKET:\n"
        f"Title: {ticket_title}\n\n"
        f"Description:\n{ticket_description}"
    )
    user = "\n\n".join(parts) + "\n\nComplete the ticket. Respond with ONLY the JSON object."
    return [
        {"role": "system", "content": WORKER_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def build_reviewer_messages(
    mr_title: str,
    mr_description: str,
    source_branch: str,
    target_branch: str,
    diff_text: str,
    project_context: str | None = None,
    repo_snapshot: str | None = None,
    changed_files: str | None = None,
) -> list[dict[str, str]]:
    """Build the message list for the reviewer reviewing a single MR."""
    user = (
        _project_block(project_context)
        + (f"CURRENT REPOSITORY (base branch):\n{repo_snapshot}\n\n" if repo_snapshot else "")
        + (f"{changed_files}\n\n" if changed_files else "")
        + f"MERGE REQUEST TITLE:\n{mr_title}\n\n"
        + f"MERGE REQUEST DESCRIPTION:\n{mr_description}\n\n"
        + f"Source branch: `{source_branch}`\n"
        + f"Target branch: `{target_branch}`\n\n"
        + f"DIFF:\n{diff_text}\n\n"
        + "Review this merge request. Respond with ONLY the JSON object."
    )
    return [
        {"role": "system", "content": REVIEWER_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]
