# Agentic Workflow

Orchestrate multiple AI agents through [OpenRouter](https://openrouter.ai) and GitHub or GitLab tickets.

A **powerful orchestrator agent** decomposes your main task into subtasks, creates a **GitHub issue or GitLab issue per subtask** (a "ticket"), and assigns them to worker agents. **Worker agents** (cheaper/faster models) poll their assigned tickets, work on them, **commit their changes to their own branch**, and **open a pull request / merge request** for the orchestrator to review. The orchestrator (acting as reviewer) **accepts or declines** each PR/MR, posting feedback as a comment.

```
┌─────────────────────────────────────────────────────────────┐
│  You: "Build a REST API for a todo app"                     │
└──────────────────────────┬──────────────────────────────────┘
                           ▼
┌─────────────────────────────────────────────────────────────┐
│  ORCHESTRATOR (strong model, e.g. deepseek-v4-pro)          │
│  • Reads the task, plans subtasks                           │
│  • Creates issues (tickets) with labels + assignees         │
└──────────────────────────┬──────────────────────────────────┘
                           ▼
┌──────────────┐  ┌──────────────┐  ┌──────────────┐
│  WORKER 1    │  │  WORKER 2    │  │  WORKER 3    │
│  (cheap LLM) │  │  (cheap LLM) │  │  (cheap LLM) │
│  polls its   │  │  polls its   │  │  polls its   │
│  tickets     │  │  tickets     │  │  tickets     │
└──────┬───────┘  └──────┬───────┘  └──────┬───────┘
       │                 │                 │
       ▼                 ▼                 ▼
  commits to its     commits to its     commits to its
  own branch        own branch        own branch
       │                 │                 │
       └──────────────┬──┴──┬──────────────┘
                      ▼     ▼
              Pull/Merge requests opened
                      ▼
┌─────────────────────────────────────────────────────────────┐
│  ORCHESTRATOR (as REVIEWER)                                 │
│  • Reviews each PR/MR's diff                                │
│  • Accepts (merges) or declines (closes) with feedback      │
└─────────────────────────────────────────────────────────────┘
```

## Features

- **Orchestrator agent** — a strong model that plans and divides your task into parallelizable subtasks, then creates issues with labels and assignees.
- **Worker agents** — cheaper/faster models that claim tickets, work on them, **commit files to their own branch**, and **open a PR/MR**.
- **Reviewer agent** — the orchestrator reviews each PR/MR's diff and **accepts (merges) or declines (closes)** it, posting feedback as a comment.
- **Label-based state machine** — `todo` → `in_progress` → `done` (+ `blocked` if a worker fails).
- **Model fallbacks** — if the primary model is down, falls back to a configured list.
- **Git provider support** — works with **GitHub** or **GitLab** (configurable via `GIT_PROVIDER`).
- **Run modes** — one-shot `run`, single `agent`, concurrent `daemon`, one-command `go`, `review`, and `status` inspection.

## Requirements

- Python 3.10+
- An [OpenRouter API key](https://openrouter.ai/keys)
- A **GitHub** or **GitLab** token with appropriate permissions:
  - **GitHub**: [Personal Access Token](https://github.com/settings/tokens) with `repo` scope
  - **GitLab**: [Personal Access Token](https://gitlab.com/-/profile/personal_access_tokens) with `api` scope + repo write access
- A GitHub repo or GitLab project where tickets will be created

## Setup

```bash
# 1. Create a virtual environment
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure
cp .env.example .env
# ... edit .env with your keys, models, and Git provider ...
```

## Configuration

Edit `.env` and set:

| Variable | Description |
|---|---|
| `OPENROUTER_API_KEY` | OpenRouter API key |
| `ORCHESTRATOR_MODEL` | Model for orchestrator + reviewer (default: `deepseek/deepseek-v4-pro`) |
| `ORCHESTRATOR_FALLBACK_MODELS` | Comma-separated fallbacks |
| `WORKER_MODEL` | Model for workers (default: `deepseek/deepseek-v4-flash`) |
| `WORKER_FALLBACK_MODELS` | Comma-separated fallbacks |
| `GIT_PROVIDER` | `github` or `gitlab` (default: `github`) |

**For GitHub:**
| Variable | Description |
|---|---|
| `GITHUB_TOKEN` | GitHub PAT with `repo` scope |
| `GITHUB_URL` | `https://api.github.com` or your Enterprise Server |
| `GITHUB_REPO` | `owner/repo` where tickets/PRs are created |

**For GitLab:**
| Variable | Description |
|---|---|
| `GITLAB_TOKEN` | GitLab PAT with `api` scope |
| `GITLAB_URL` | `https://gitlab.com` or self-hosted base URL |
| `GITLAB_PROJECT` | `group/project` where tickets are created |

## Usage

```bash
# ONE COMMAND: orchestrate, run all workers, review PRs/MRs, print summary
python -m agentic_workflow go "Build a REST API for a todo app"

# Run the full workflow: orchestrator creates tickets only
python -m agentic_workflow run "Build a REST API for a todo app"

# Run a single worker agent (polls its assigned tickets)
python -m agentic_workflow agent --name worker-1

# Run all workers concurrently (daemon mode)
python -m agentic_workflow daemon

# Review all open PRs/MRs (accept/decline)
python -m agentic_workflow review

# Inspect ticket status
python -m agentic_workflow status
```

### How it works

1. **`go`** — the orchestrator reads your task, plans subtasks, and creates one issue per subtask. Each issue gets:
   - a `todo` label (state)
   - a `worker-N` label (assignment)
   - a description with the subtask brief and dependencies
   - a comment linking to the parent orchestration issue
2. **Workers** — each worker polls for issues labeled with its name and `todo`, claims them (`in_progress`), calls its model with the ticket content, and gets back a structured JSON block of files + summary. The worker:
   - creates a branch `agentic/worker-N/ticket-<iid>/<slug>` from the default branch
   - commits the files to that branch
   - opens a PR (GitHub) or MR (GitLab) into the default branch
   - posts the PR/MR URL + summary as a comment on the ticket
   - marks the ticket `done` (or `blocked` on failure)
3. **`go` (continued)** — once all tickets are done/blocked, the orchestrator (as reviewer) reviews each open PR/MR:
   - fetches the PR/MR's diff
   - asks the strong model to approve or decline
   - **merges** approved PRs/MRs, **closes** declined ones
   - posts review feedback as a comment on the PR/MR
4. **`status`** — prints a table of all tickets and their states.

## Project layout

```
agentic_workflow/
├── __init__.py
├── __main__.py          # CLI entry point
├── cli.py               # typer commands: go / run / agent / daemon / review / status
├── config.py            # env-based settings (supports github + gitlab)
├── llm.py               # OpenRouter client (async, retries, fallbacks)
├── gitlab_client.py     # GitLab issues / labels / notes / branches / commits / MRs API
├── github_client.py     # GitHub issues / labels / comments / branches / commits / PRs API
├── orchestrator.py      # task division agent
├── worker.py            # worker agent loop (commits + opens PRs/MRs)
├── reviewer.py          # PR/MR review agent (accept/decline)
└── prompts.py           # system prompts for orchestrator, workers, reviewer
```

## Notes & limitations

- Workers return **structured JSON** (files + summary) that the system commits to a branch and opens as a PR/MR. If a worker doesn't return valid JSON, the raw text is posted as a comment instead (no PR/MR is opened).
- The orchestrator assigns tickets round-robin across `NUM_WORKERS`; you can also pre-assign by mentioning a worker in the task.
- Label creation is idempotent (labels are created if missing).
- This is a foundation — extend `worker.py` with tool access (shell, tests) behind the same ticket interface when you're ready.