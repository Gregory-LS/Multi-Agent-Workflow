# Build: Claude-Style Web Chat App (OpenRouter)

## Repo context
- Target repo: `Gregory-LS/AI_Agent_Chat_Application` (GitHub), default branch `main`.
- `main` currently contains ONLY a seed `README.md` (an initial commit). There is no other code.
- This is a FROM-SCRATCH build: do not expect or reference any existing files or packages.
- The app will run locally on the user's machine (Python 3.12, Windows). Everything must work with only `httpx` as a third-party Python dependency (`pip install httpx`), plus the standard library. No Node/npm, no build step, no TypeScript, no frameworks.

## App statement (matches the repo description)
"A chat application where users can access all OpenRouter agents/models, and can create custom 'skills' that shape how the assistant responds."

## Architecture (workers MUST follow this exactly)
- `server.py` — Python 3 standard library + httpx backend:
  - Serves the static frontend from `static/`.
  - Proxies OpenRouter: `POST /api/chat` (streams SSE tokens), `GET /api/models` (proxies OpenRouter `/api/v1/models`), `GET /api/balance` (optional).
  - Reads the API key from the `OPENROUTER_API_KEY` environment variable; a settings UI can overwrite it and the server persists it to `data/config.json` (server-side only — the key MUST NEVER be sent to the browser).
  - Persists conversations as JSON files under `data/conversations/` and skills under `data/skills.json`. Data endpoints: list/get/create/update/delete conversation, search conversations, export/import.
  - Handles multimodal requests: images uploaded by the user are sent to OpenRouter as content blocks (image_url or base64 image block, whichever the server can reliably emit), text/code/markdown files are inlined as text. Validate attachment sizes/types.
  - Streams responses using SSE so the frontend shows tokens as they arrive; also streams `message.reasoning` first (if present) then the answer.
  - Simple token counting for display (approximate) and passes through OpenRouter `usage` when available.
- `static/index.html` — single-page app markup (view shells, sidebar, chat area, drawers, modals).
- `static/styles.css` — Claude-style modern UI. Light + dark theme (toggled, auto-detect, persisted). Clean typography, soft grays, accent color, rounded cards, smooth micro-animations, fully responsive (3-pane on desktop, collapses to hamburger on mobile).
- `static/app.js` — vanilla JS, no frameworks. State management, streaming fetch (ReadableStream), rendering, model picker, skills, sidebar, settings, keyboard shortcuts.
- `README.md` — replace the seed README with real docs: what it is, features, how to run (`pip install httpx`, `set OPENROUTER_API_KEY=sk-...`, `python server.py`, open http://localhost:8000), configuration, and file layout.
- No other files/packages. All code must be complete and runnable — NO stubs, NO placeholders, NO "TODO", NO fake CSS.

## Feature checklist (acceptance criteria)
### 1. Chat core
- Message bubbles (user right, assistant left), avatars, timestamps.
- Streaming responses with a stop button; abort mid-stream; connection error handling with retry.
- Regenerate last assistant message; edit and resend a user message; delete messages.
- Copy message text, copy as Markdown.
- Markdown rendering for assistant replies (headings, lists, tables, links, blockquotes) with syntax-highlighted code blocks and a per-block copy button + language label.
- Per-message metadata line: model used, latency, approximate tokens (prompt/completion), shown subtly.
- Empty-state welcome screen with suggestion chips and a shortcut to pick a model.

### 2. Model picker (OpenRouter)
- `GET /api/models` returns OpenRouter models; UI groups them by provider, searchable, shows context window size and pricing (per 1M tokens) from OpenRouter metadata.
- Select model per conversation; default model persisted in settings.
- Favorites (star) persisted locally; "recently used" section.
- Advanced panel per chat: `reasoning/thinking` toggle (uses `:thinking` variant or OpenRouter reasoning param where supported), temperature/creativity slider, max tokens input.
- Show which model each message used.

### 3. Skills (signature feature — the repo is about this)
- A skills drawer/panel next to the chat: list of available skills with name, one-line description, and an enable toggle per chat.
- Built-in starter skills (worker-created, fully written): `Code Review`, `Write Unit Tests`, `Refactor`, `Explain Like I'm 5`, `Regex Builder`, `SQL Assistant`, `Summarize This`.
- Users can CREATE, EDIT, DELETE, and reorder their own skills in the drawer (name, description, and a "system instructions" prompt block that gets injected into the system message when the skill is enabled for a chat).
- Advanced (lower priority, only if cleanly implementable): a skill may specify its own default model; a skill may be marked "auto-run" to note usage.
- Skills persist server-side in `data/skills.json`.

### 4. Conversation sidebar
- "New chat" button; list of conversations (title auto-set from first message or "New chat"), latest on top.
- Rename, delete (with confirm), archive/unarchive.
- Search conversations by title or content.
- Server-side persistence (survives refresh/restart). Selecting a conversation loads it.

### 5. Attachments
- Upload or paste images (PNG/JPEG/WebP/GIF ≤ ~4 MB each) → sent to a vision-capable model as content blocks; show thumbnail in the message composer.
- Upload text/code/Markdown files (≤ ~500 KB) → inlined as text context with a label.
- Unsupported/binary/oversized files → clear error message, not a crash.

### 6. Extras (nice-to-have, implement if time allows — do NOT delay core features for these)
- Export conversation as Markdown or JSON; import JSON backup.
- Saved system-prompt presets (one-click insert into a System Prompt box).
- Token usage summary in conversation metadata.
- Keyboard shortcuts: `Ctrl+Enter` / `Cmd+Enter` send, `Esc` stop, `Ctrl+K` new chat, `Ctrl+F` search, `Ctrl+,` settings.
- System prompt visibility: a collapsible "System prompt" section per chat showing exactly what will be sent (built-in system prompt + enabled skills + user system prompt).

### 7. Polish
- Loading/skeleton states, empty states, tooltips, focus rings, aria labels, prefers-reduced-motion respected.
- Error toasts for API failures with the actual OpenRouter error message.
- The whole app must look cohesive and genuinely "Claude-like" (sidebar + conversation + composer, compact header, subtle borders).

## Cross-cutting constraints
- Keep each file cohesive; do not duplicate logic between files.
- API key handling: server-side only. Default to env var; allow override via settings UI.
- The server must handle JSON carefully and return meaningful error JSON on failure (e.g., invalid key, upstream 429/5xx, context too long).
- Windows-friendly paths; use `utf-8` for all file I/O.
- Security basics: no shell execution from user input; validate paths when listing/loading conversation files; basic request size limits; no CORS dependency (same-origin).