# 🚀 Boot Up — Agent Workflow

## What is this?

A multi-agent system that orchestrates AI workers through GitHub tickets.
You describe what you want built → the orchestrator creates tickets → workers
build them → the reviewer merges or declines → repeat until done.

---

## Start / Stop

### Start a fresh build

```bash
cd /Users/gregorys2006/Documents/Multi-Agent-Workflow/Multi-Agent-Workflow

# Full build: create tickets → workers → review → done
nohup .venv/bin/python _run_build.py --force > /tmp/supervisor_ui.log 2>&1 &
```

### Start Mission Control (web UI)

```bash
.venv/bin/python control.py
# Open http://localhost:8787
```

### Stop everything

```bash
pkill -f '_run_build.py'
pkill -f 'supervisor.py'
pkill -f 'control.py'
```

### Check what's running

```bash
ps aux | grep -E '[p]ython.*(supervisor|_run_build|control)'
```

---

## Monitor the build

| Method | Command |
|---|---|
| Mission Control UI | `http://localhost:8787` |
| Live log tail | `tail -f /tmp/supervisor_ui.log` |
| Quick status | `.venv/bin/python check_status.py` |
| Full ticket table | `.venv/bin/python -m agentic_workflow status` |
| GitHub directly | `open https://github.com/Gregory-LS/AI_Agent_Chat_Application` |

### Zero worker downtime (continuous dispatch)
- Workers run as **independent tasks**: the moment one finishes a ticket it
  immediately claims its next ticket — it never waits for the others to catch
  up, and there is no polling gap.
- When a PR is **declined**, the supervisor instantly creates a brand-new
  `FIX #<ticket>` ticket that embeds the reviewer's recommendations verbatim,
  labels it for the same worker, and **wakes that worker** so it picks up the
  fix immediately. No idle time, and no stale re-read of an old ticket.
- The rejection reason is written to **both** places: the PR always receives an
  `## Orchestrator review — DECLINED` comment with the verdict + feedback, and
  the new fix ticket embeds that same feedback under "## Reviewer
  recommendations (must fix)". If a ticket somehow never got its feedback note,
  the supervisor falls back to extracting it from the PR's own review comment —
  so the "why it failed" is never a dead-end "see the PR" placeholder.
- Max fix rounds per ticket = `MAX_RETRIES` (default 3); after the cap the
  ticket is marked `blocked` for manual review.
- A PR that **cannot be merged** (e.g. merge conflict) is declined with that
  reason appended to the feedback, so it becomes a fix ticket instead of being
  stuck as an open PR forever.

---

## Complete restart (from the UI)

If you want to **wipe the work board and start fresh**:

1. Open **Mission Control** → click the red **Restart** button in the header
2. You must confirm **twice** (it's destructive)
3. It closes all open tickets, deletes all worker branches, and stops any running build

This action is **guarded** — it can only be triggered deliberately via the UI.
It never runs automatically. The app code in the repo is left untouched.

---

## Communicate with the orchestrator

Open Mission Control → **Orchestrator Chat** panel.

### Talk to your subordinate orchestrator

Type any message and press **Send**. The orchestrator (a real AI, using your
`ORCHESTRATOR_MODEL`) responds like a project manager reporting to their boss.

You can:
- **Ask for status** — "What's the current status?" → get a live summary of
  tickets, PRs, and workers.
- **Ask about a worker** — "What is worker-2 working on?"
- **Give orders** — "Focus the backend first" / "Stop working on the README" /
  "Prioritize ticket #105". The reply explains how it will implement them, and
  your guidance is read by workers before each ticket.
- **Request a plan** — "Give me a plan to add user authentication."

Every exchange is stored as a comment on the orchestration ticket on GitHub, so
the conversation persists across restarts and shows up in the chat panel.

### The chat IS the real orchestrator (it can create real tickets)
The **chat panel** talks to the **real Orchestrator** — the same AI and pipeline
that runs the build. It can:
- Read the repository, report ticket/PR status, review code, and recommend next steps.
- **Actually create GitHub tickets** when you ask it to. It decomposes your task
  using the real orchestrator decomposition, files real issues with worker
  assignments, and links them under the active orchestration ticket.

If you ask the chat to "make tickets for X", it will call the real orchestration
pipeline, create the tickets on GitHub, and reply with the new ticket numbers —
for example: *"Filing tickets under existing orchestration #219: created 3 new
ticket(s)."* The workers can then pick them up (or press **Start build**).

The chat is honest about what it does: it either performs a real action (creates
tickets) or tells you it can't (e.g. it cannot close PRs by itself).

### Guidance vs conversation
- **Chat panel** = full conversational replies from the orchestrator AI.
- Messages containing instructions are still automatically read by workers as
  user guidance before they start new tickets.

---

## Key files

| File | Purpose |
|---|---|
| `_run_build.py` | Entry point: create tickets + run supervisor |
| `supervisor.py` | Runs workers continuously, reviews PRs, converts declines to fix tickets |
| `control.py` | Mission Control web UI |
| `agentic_workflow/` | Core: orchestrator, worker, reviewer, LLM client |
| `.env` | Config: models, GitHub token, repo |
| `TASK.md` | The build spec the orchestrator decomposes (on `--force`) |
| `PROJECT.md` | **Project identity** — injected into every agent prompt so they never build the wrong thing |

## 🎯 Setting up ANY project

This framework works with **any project**. The only thing you need to configure
is a single markdown file:

**`PROJECT.md`** — the single source of truth. Edit it with:
```markdown
# Project
What this project is (purpose, features)
Tech stack and constraints
What it is NOT (so agents don't drift off-task)
Architecture notes, file layout conventions
```

Everything here is injected into every agent prompt (orchestrator, worker,
reviewer) on every call. The reviewer's **PROJECT FIT** gate checks that every
merge request matches the project context — if it doesn't, the PR is declined
and the worker retries with feedback.

No framework code changes needed. Nothing hardcoded. The only thing that
describes the project is your `PROJECT.md`.

### Setting up a new project

```bash
# 1. Describe your project
# Edit PROJECT.md with: purpose, stack, what it is NOT, conventions

# 2. Start a fresh build (reads PROJECT.md)
.venv/bin/python _run_build.py --force

# 3. Or use a different file
TASK_FILE=my-spec.md .venv/bin/python _run_build.py --force
```

| Variable | Purpose |
|---|---|
| `TASK_FILE` | Override the spec file (default: `PROJECT.md`) |
