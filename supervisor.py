"""Supervisor: continuous agent workflow runner with ZERO worker downtime.
Usage: python supervisor.py [--watch] [--force]
"""
from __future__ import annotations
import asyncio, json, logging, os, sys, time, base64, re
from pathlib import Path
from typing import Any
from dotenv import load_dotenv
import httpx
from agentic_workflow.config import Settings
from agentic_workflow.github_client import GitHubClient
from agentic_workflow.orchestrator import LABEL_BLOCKED, LABEL_DONE, LABEL_IN_PROGRESS, LABEL_TODO, WORKER_LABEL_PREFIX, Orchestrator
from agentic_workflow.reviewer import Reviewer
from agentic_workflow.worker import BRANCH_PREFIX, Worker, _RESULT_TAG_RE

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")
load_dotenv(Path(__file__).with_name(".env"))
_STATE_LABELS = {LABEL_TODO, LABEL_IN_PROGRESS, LABEL_DONE, LABEL_BLOCKED}
STATUS_FILE = Path(__file__).with_name("agent_status.json")
PAUSE_FILE = Path(__file__).with_name("agent_pause.flag")
STATE_FILE = Path(__file__).with_name("agent_state.json")


def _settings() -> Settings:
    s = Settings(git_provider="github", openrouter_api_key=os.getenv("OPENROUTER_API_KEY", ""),
                 github_token=os.getenv("GITHUB_TOKEN", ""), github_url=os.getenv("GITHUB_URL", ""),
                 github_repo=os.getenv("GITHUB_REPO", ""), num_workers=int(os.getenv("NUM_WORKERS", "3")),
                 poll_interval_seconds=int(os.getenv("POLL_INTERVAL_SECONDS", "20")),
                 max_retries=int(os.getenv("MAX_RETRIES", "3")), force_new=False)
    s.validate(); return s


def _is_ticket(i): return "pull_request" not in i and bool(set(i.get("labels") or []) & _STATE_LABELS)
def _load_state(): r = STATE_FILE; return json.loads(r.read_text("utf-8")) if r.exists() else {}
def _save_state(d): STATE_FILE.write_text(json.dumps(d, indent=2), "utf-8")
def _write_status(d): STATUS_FILE.write_text(json.dumps(d, indent=2, ensure_ascii=False, default=str), "utf-8")


async def _supervise(settings, git, watch):
    if isinstance(git, GitHubClient): await _seed(git)
    existing = await git.list_issues(labels=settings.orchestration_label, state="opened")
    if not existing:
        print("No open orchestration. Use --force to start a new job.")
        if not watch: return
        print("--watch mode: waiting for new orchestration...")
        while True:
            await asyncio.sleep(settings.poll_interval_seconds)
            existing = await git.list_issues(labels=settings.orchestration_label, state="opened")
            if existing: print("Found orchestration!"); break

    # Heal stuck tickets
    for issue in await git.list_issues(state="opened"):
        if not _is_ticket(issue): continue
        if LABEL_IN_PROGRESS not in set(issue.get("labels") or []): continue
        iid = int(issue["iid"])
        notes = await git.list_notes(iid)
        has = any(_RESULT_TAG_RE.search(str(n.get("body", ""))) for n in notes or [])
        lbl = [LABEL_DONE] if has else [LABEL_TODO]
        await git.remove_labels(iid, [LABEL_IN_PROGRESS])
        await git.add_labels(iid, lbl)
        print(f"[heal] #{iid} -> {'done' if has else 'todo'}")

    names = [f"worker-{i}" for i in range(1, settings.num_workers + 1)]
    workers = [Worker(n, settings, git) for n in names]
    for w in workers:
        w.pause_check = PAUSE_FILE.exists
    reviewer = Reviewer(settings, git)
    state = _load_state()
    empty_polls = 0
    max_empty = 9999 if watch else 3
    print(f"Supervisor: {len(workers)} workers, {'watch' if watch else 'one-shot'} mode")
    await asyncio.sleep(settings.poll_interval_seconds)
    orch_iid = int(existing[0]["iid"])
    _last_progress_ts = 0.0
    _last_guidance_ts = ""

    async def _post_progress(msg: str) -> None:
        """Post a progress update to the orchestration ticket."""
        nonlocal _last_progress_ts
        _last_progress_ts = time.time()
        try:
            await git.add_note(orch_iid, f"## Progress\n\n{msg}\n\n---\n_Automatic update._")
        except Exception as e:
            print(f"[progress] post error: {e}")

    async def _latest_review_feedback(iid: int, prn: int | None = None) -> str:
        """Return the most recent review-feedback text for a declined PR.

        Checks the ticket's own notes first ('## Review feedback (declined)').
        If the ticket never received a note (e.g. older PRs declined before the
        reviewer started posting to tickets), falls back to the declined PR's
        own '## Orchestrator review' comment, which always carries the feedback.
        """
        tag_re = re.compile(r"^## Review feedback \((merged|declined)\)\s*$", re.MULTILINE | re.IGNORECASE)
        orch_re = re.compile(r"^## Orchestrator review\b", re.MULTILINE | re.IGNORECASE)
        latest, latest_ts = "", ""
        # Check the ticket first, then the PR (dedupe in case they're the same).
        for src_iid in dict.fromkeys([iid, prn]):
            if not src_iid:
                continue
            try:
                notes = await git.list_notes(src_iid)
            except Exception:
                continue
            for note in notes or []:
                body = str(note.get("body", ""))
                if tag_re.search(body) or orch_re.search(body):
                    ts = str(note.get("created_at") or "")
                    if ts >= latest_ts:
                        latest, latest_ts = body, ts
        return latest

    async def _handle_declined_work() -> list[str]:
        """Turn declined worker PRs into NEW fix tickets, then reassign them.

        Instead of requeueing the same ticket (which makes the worker re-read
        stale context), this creates a fresh fix ticket whose description embeds
        the reviewer's feedback/recommendations, labeled for the ORIGINAL owner
        worker so it grabs it immediately. Returns worker names to wake.
        """
        woken: list[str] = []
        try:
            closed_all = await git.list_merge_requests(state="all")
        except Exception as e:
            print(f"[fix] list closed PRs failed: {e}")
            return woken
        for pr in closed_all or []:
            src = str(pr.get("source_branch", ""))
            if not src.startswith(BRANCH_PREFIX) or pr.get("merged_at") or pr.get("state") != "closed":
                continue
            m = re.search(r"ticket-(\d+)", src)
            if not m:
                continue
            iid = int(m.group(1)); prn = pr.get("number") or pr.get("iid")
            done = set(state.get("retried_prs", []))
            if prn in done:
                continue
            try:
                t = await git.get_issue(iid)
            except Exception:
                continue
            if t.get("state") == "closed":
                done.add(prn); state["retried_prs"] = list(done); _save_state(state)
                continue
            # Resolve the attempt lineage to the ROOT ticket: if this PR was for
            # a fix ticket, its description links back to the original (#root).
            mroot = re.search(r"\*\*Original ticket:\*\*\s*#?(\d+)", str(t.get("description", "")))
            root_iid = int(mroot.group(1)) if mroot else iid
            att = state.get("attempts", {}).get(str(root_iid), 0) + 1

            # Max fix rounds per root ticket (default MAX_RETRIES=3).
            cap = settings.max_retries
            if att > cap:
                print(f"#{root_iid} max fix attempts ({att - 1}); marking BLOCKED")
                try:
                    await git.add_labels(root_iid, [LABEL_BLOCKED])
                    await git.add_note(root_iid, "Max fix rounds reached. Manual fix needed.")
                except Exception as e:
                    print(f"[fix] block warn #{root_iid}: {e}")
                done.add(prn); state["retried_prs"] = list(done); _save_state(state)
                continue

            # Find the ORIGINAL ticket for worker ownership + parent info.
            try:
                root = await git.get_issue(root_iid)
            except Exception:
                root = t
            # Worker label: prefer the root ticket's worker label, else round-robin.
            labels = set(root.get("labels") or [])
            worker_label = next((l for l in labels if l.startswith(WORKER_LABEL_PREFIX)), None)
            if not worker_label:
                wm = re.search(r"(worker-\d+)", src)
                worker_label = (
                    f"{WORKER_LABEL_PREFIX}{((root_iid - 1) % settings.num_workers) + 1}"
                    if not wm else wm.group(1)
                )

            # Pull the reviewer's feedback note off the ticket (or, if missing, the PR
            # itself) so the fix ticket carries the ACTUAL rejection reason.
            feedback = await _latest_review_feedback(iid, prn)

            title = f"FIX #{root_iid}: {str(root.get('title', '')).strip()[:80]} (round {att})"
            description = "\n".join([
                f"**Assigned to:** `{worker_label}`",
                f"**Parent:** #{orch_iid}",
                f"**Original ticket:** #{root_iid} — {root.get('title', '')}",
                "",
                "The PR for this ticket was **declined**. Address every comment from the ",
                "reviewer below, then open a new PR with the fixes.",
                "",
                "## Reviewer recommendations (must fix)",
                feedback or "_No feedback was captured — see the declined PR for details._",
                "",
                "---",
                f"_Automated fix ticket created by the supervisor (round {att}/{cap})._",
            ])
            try:
                fix = await git.create_issue(
                    title=title,
                    description=description,
                    labels=[LABEL_TODO, worker_label],
                )
            except Exception as e:
                print(f"[fix] create FAILED #{root_iid} round {att}: {e}"); continue

            state.setdefault("attempts", {})[str(root_iid)] = att
            done.add(prn); state["retried_prs"] = list(done); _save_state(state)
            try:
                await git.add_note(root_iid,
                    f"Fix round {att} opened as new ticket #{fix['iid']} (assigned to {worker_label}) "
                    f"with the reviewer's recommendations.")
            except Exception as e:
                print(f"[fix] note warn #{root_iid}: {e}")
            woken.append(worker_label)
            print(f"[fix] #{root_iid} round {att} -> new {LABEL_TODO} ticket #{fix['iid']} for {worker_label}")
        return woken

    async def _worker_runner(w: Any) -> None:
        """Run one worker continuously in its own task (self-dispatching)."""
        try:
            await w.run_forever()
        except Exception as exc:  # noqa: BLE001
            print(f"  {w.name} worker loop stopped: {exc}")

    await _post_progress("Supervisor started. Workers will pick up tickets now.")
    worker_tasks = [asyncio.create_task(_worker_runner(w)) for w in workers]
    try:
        while True:
            # Check pause file — workers also self-pause; here we just record it.
            if PAUSE_FILE.exists():
                _write_status({"status": "paused", "time": time.time()})
                print("Paused (agent_pause.flag present). Waiting for resume...")
                await asyncio.sleep(1)
                continue

            # Review any open PRs right away, then create fix tickets for any
            # declined work — and wake the owning worker so it picks up the new
            # fix ticket immediately (zero downtime after a failed PR).
            try:
                prs = [m for m in (await git.list_merge_requests(state="opened"))
                       if str(m.get("source_branch", "")).startswith(BRANCH_PREFIX)]
                if prs:
                    print(f"[review] {len(prs)} open PR(s)")
                    await reviewer.review_all()
            except Exception as e:
                print(f"[review] {e}")

            # Declined PR → NEW fix ticket (embeds reviewer recommendations),
            # labeled for the original owner worker, then wake that worker so it
            # claims the fix immediately instead of waiting for the next poll.
            try:
                woken = await _handle_declined_work()
                if woken:
                    for w in workers:
                        if w.name in woken:
                            w.wake_up()
            except Exception as e:
                print(f"[fix] {e}")

            done_chk = (await git.list_issues(state="opened"))
            remaining = [i for i in done_chk if _is_ticket(i) and (LABEL_TODO in (i.get("labels") or []) or LABEL_IN_PROGRESS in (i.get("labels") or []))]
            open_prs = [m for m in (await git.list_merge_requests(state="opened")) if str(m.get("source_branch", "")).startswith(BRANCH_PREFIX)]
            if not remaining and not open_prs:
                empty_polls += 1
                if empty_polls >= max_empty:
                    print("All work done.")
                    await _post_progress("All tickets complete! Build finished.")
                    _write_status({"status": "done", "time": time.time()})
                    for t in worker_tasks:
                        t.cancel()
                    return
            else:
                empty_polls = 0

            # Post progress update every ~3 cycles (avoid spamming the chat).
            remaining_todo = len([i for i in remaining if LABEL_TODO in (i.get("labels") or [])])
            remaining_prs = len(open_prs)
            now = time.time()
            if now - _last_progress_ts > settings.poll_interval_seconds * 3:
                total_issues = await git.list_issues(state="all") or []
                done_count = sum(1 for i in total_issues if i.get("state") == "closed" and _is_ticket(i))
                msg = (
                    f"**{done_count} tickets completed**, "
                    f"**{remaining_todo} remaining**, "
                    f"**{remaining_prs} open PRs** waiting for review."
                )
                await _post_progress(msg)

            # Check for new user guidance and acknowledge it.
            try:
                notes = await git.list_notes(orch_iid)
                for note in notes or []:
                    body = str(note.get("body", ""))
                    created = str(note.get("created_at", ""))
                    if ("User Guidance" in body or "user guidance" in body.lower()) and created > _last_guidance_ts:
                        _last_guidance_ts = created
                        await _post_progress("Received your guidance — workers will read it before their next ticket.")
                        break
            except Exception:
                pass

            _write_status({"status": "running", "remaining": len(remaining), "prs": len(open_prs), "workers": len(workers), "time": time.time()})
            await asyncio.sleep(min(3, settings.poll_interval_seconds // 4))
    except KeyboardInterrupt:
        print("\nStopped by user.")
        _write_status({"status": "stopped", "time": time.time()})
    finally:
        for t in worker_tasks:
            t.cancel()


async def _safe_once(w):
    try: return await w.run_once()
    except Exception as e: print(f"  {w.name}: {e}"); return 0


def main():
    force, watch = "--force" in sys.argv, "--watch" in sys.argv
    settings = _settings()
    from agentic_workflow.cli import _git_client
    asyncio.run(_supervise(settings, _git_client(settings), watch))


async def _seed(git):
    """Seed a minimal README only if the repo has no commits yet."""
    async with httpx.AsyncClient() as c:
        try:
            await git._request(c, "GET", f"{git._repo_path}/git/ref/heads/main"); return
        except Exception: pass
        readme = base64.b64encode(b"# Project\n\nAutomated build by the Agentic Workflow.\n").decode("ascii")
        await git._request(c, "PUT", f"{git._repo_path}/contents/README.md",
                          json={"message": "Seed README", "content": readme, "branch": "main"})


if __name__ == "__main__":
    main()