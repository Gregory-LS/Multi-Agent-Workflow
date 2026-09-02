# Project

Edit this file with your project's description. This is the **single source of
truth** — it is read by the orchestrator, worker, and reviewer agents to
understand what they are building.

## What this project is

A Claude-style AI chat web application. Users talk to AI models through
OpenRouter in a clean chat interface.

## File layout (build at the ROOT, not a subfolder)

The application files live at the repository root:

- `server.py` — Python backend (stdlib http.server + httpx). Serves the static
  frontend, proxies OpenRouter (streaming SSE chat, model list, balance),
  persists conversations/skills/config under `data/`, handles attachments.
- `static/index.html` — single-page app markup (sidebar, chat area, composer,
  drawers, modals, settings).
- `static/styles.css` — Claude-style modern UI. Light + dark theme, responsive.
- `static/app.js` — vanilla JS: state, streaming fetch, model picker, skills,
  conversation management, keyboard shortcuts.
- `README.md`, `requirements.txt` — docs + dependencies (`httpx`).

## What it is NOT

- NOT an e-commerce, game, or social app
- NOT a backend-only service — this is a full-stack chat web app
- No build step: vanilla JS/CSS/HTML + Python stdlib, no Node/npm

## Rules for every agent

1. Create/modify files at the repo **root** (e.g. write `server.py`, never
   `_app/server.py` or `subdir/server.py`). The repo root IS the app.
2. Keep using the existing stack: stdlib http.server + httpx + vanilla JS.
3. Read existing files before changing them; build on what's there.
4. Include tests in `tests/` and document changes.
5. The final decision on scope always belongs to the user.