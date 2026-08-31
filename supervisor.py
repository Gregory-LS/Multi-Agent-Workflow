"""Supervisor: continuous agent workflow runner.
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
from agentic_workflow.orchestrator import LABEL_BLOCKED, LABEL_DONE, LABEL_IN_PROGRESS, LABEL_TODO, Orchestrator
from agentic_workflow.reviewer import Reviewer
from agentic_workflow.worker import BRANCH_PREFIX, Worker, _RESULT_TAG_RE

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")
load_dotenv(Path(__file__).with_name(".env"))
_STATE_LABELS = {LABEL_TODO, LABEL_IN_PROGRESS, LABEL_DONE, LABEL_BLOCKED}
STATUS_FILE = Path(__file__).with_name("agent_status.json")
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
        has = any(_RESULT_TAG_RE.search(str(n.get("body",""))) for n in notes or [])
        lbl = [LABEL_DONE] if has else [LABEL_TODO]
        await git.remove_labels(iid, [LABEL_IN_PROGRESS])
        await git.add_labels(iid, lbl)
        print(f"[heal] #{iid} -> {'done' if has else 'todo'}")

    names = [f"worker-{i}" for i in range(1, settings.num_workers + 1)]
    workers = [Worker(n, settings, git) for n in names]
    reviewer = Reviewer(settings, git)
    state = _load_state()
    empty_polls = 0
    max_empty = 9999 if watch else 3
    print(f"Supervisor: {len(workers)} workers, {'watch' if watch else 'one-shot'} mode")
    await asyncio.sleep(settings.poll_interval_seconds)
    try:
        while True:
            await asyncio.gather(*[_safe_once(w) for w in workers])
            try:
                prs = [m for m in (await git.list_merge_requests(state="opened"))
                       if str(m.get("source_branch","")).startswith(BRANCH_PREFIX)]
                if prs: print(f"[review] {len(prs)} open PR(s)"); await reviewer.review_all()
            except Exception as e: print(f"[review] {e}")

            # Retry declined work (attempt cap = 3)
            try:
                for pr in await git.list_merge_requests(state="all"):
                    src = str(pr.get("source_branch",""))
                    if not src.startswith(BRANCH_PREFIX) or pr.get("merged_at") or pr.get("state")!="closed": continue
                    m = re.search(r"ticket-(\d+)", src)
                    if not m: continue
                    iid = int(m.group(1)); prn = pr.get("number") or pr.get("iid")
                    done = set(state.get("retried_prs",[]))
                    if prn in done: continue
                    try:
                        t = await git.get_issue(iid)
                    except Exception: continue
                    if t.get("state")=="closed": done.add(prn); state["retried_prs"]=list(done); _save_state(state); continue
                    att = state.get("attempts",{}).get(str(iid),0)+1
                    if att>3: print(f"#{iid} max attempts"); await git.add_labels(iid,[LABEL_BLOCKED]); await git.add_note(iid,"Max retries. Manual fix needed."); done.add(prn); state["retried_prs"]=list(done); _save_state(state); continue
                    state.setdefault("attempts",{})[str(iid)]=att; done.add(prn); state["retried_prs"]=list(done); _save_state(state)
                    await git.remove_labels(iid,[LABEL_DONE,LABEL_IN_PROGRESS,LABEL_BLOCKED]); await git.add_labels(iid,[LABEL_TODO])
                    await git.add_note(iid,f"Retry {att}/3: previous PR declined. See closed PR for feedback.")
                    if t.get("state")=="closed": await git.update_issue(iid,state_event="reopen")
                    print(f"[retry] #{iid} attempt {att}/3 -> todo")
            except Exception as e: print(f"[retry] {e}")

            done_chk = (await git.list_issues(state="opened"))
            remaining = [i for i in done_chk if _is_ticket(i) and (LABEL_TODO in (i.get("labels") or []) or LABEL_IN_PROGRESS in (i.get("labels") or []))]
            open_prs = [m for m in (await git.list_merge_requests(state="opened")) if str(m.get("source_branch","")).startswith(BRANCH_PREFIX)]
            if not remaining and not open_prs:
                empty_polls+=1
                if empty_polls>=max_empty:
                    print("All work done."); _write_status({"status":"done","time":time.time()}); return
            else: empty_polls=0
            _write_status({"status":"running","remaining":len(remaining),"prs":len(open_prs),"workers":len(workers),"time":time.time()})
            await asyncio.sleep(settings.poll_interval_seconds)
    except KeyboardInterrupt: print("\nStopped by user."); _write_status({"status":"stopped","time":time.time()})

async def _safe_once(w):
    try: await w.run_once()
    except Exception as e: print(f"  {w.name}: {e}")

def main():
    force, watch = "--force" in sys.argv, "--watch" in sys.argv
    settings = _settings()
    from agentic_workflow.cli import _git_client
    asyncio.run(_supervise(settings, _git_client(settings), watch))
if __name__ == "__main__": main()
async def _seed(git):
    async with httpx.AsyncClient() as c:
        try:
            await git._request(c, "GET", f"{git._repo_path}/git/ref/heads/main"); return
        except Exception: pass
        readme = base64.b64encode(b"# AI Agent Chat Application\n\nA chat app for OpenRouter agents with skills.\n").decode("ascii")
        await git._request(c, "PUT", f"{git._repo_path}/contents/README.md",
                          json={"message": "Seed README", "content": readme, "branch": "main"})