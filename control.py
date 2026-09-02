"""Mission Control — manage the multi-agent workflow via a web UI."""
from __future__ import annotations
import json, os, re, signal, subprocess, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import httpx
from dotenv import load_dotenv
ROOT=Path(__file__).resolve().parent; load_dotenv(ROOT/".env")
H=os.getenv("HOST","localhost"); P=int(os.getenv("PORT","8787"))
GU=(os.getenv("GITHUB_URL")or"https://api.github.com").rstrip("/")
GT=os.getenv("GITHUB_TOKEN",""); GR=os.getenv("GITHUB_REPO","")
SF=ROOT/"agent_status.json"; PF=ROOT/"agent_pause.flag"
LF=Path(os.getenv("BUILD_LOG","/tmp/supervisor_ui.log"))
_H={"Authorization":f"Bearer {GT}","Accept":"application/vnd.github+json"}
def _gh(m,p,pl=None,pr=None):
    with httpx.Client(timeout=30,headers=_H) as c:
        r=c.request(m,f"{GU}{p}",json=pl,params=pr)
        if r.status_code>=400:raise RuntimeError(f"GH {m} {p}->{r.status_code}: {r.text[:200]}")
        return None if r.status_code in(204,204)or not r.content else r.json()
def _rp():return f"/repos/{urllib.parse.quote(GR,safe='/')}"
def _ps(n):
    try:return subprocess.run(["pgrep","-f",n],capture_output=True,text=True,timeout=5).returncode==0
    except:return False
def _sup():
    s={}
    if SF.exists():
        try:s=json.loads(SF.read_text("utf-8"))
        except:s={"status":"unknown"}
    return {"status":s.get("status","unknown"),"running":_ps("supervisor.py")or _ps("_run_build.py"),"paused":PF.exists(),"remaining":s.get("remaining",0),"prs":s.get("prs",0)}
def _iss():
    o=[]
    for i in(_gh("GET",f"{_rp()}/issues",pr={"state":"open","per_page":100})or[]):
        if"pull_request"in i:continue
        l=[x.get("name")for x in(i.get("labels")or[])]
        st=next((x for x in("todo","in_progress","done","blocked")if x in l),"todo")
        w=next((x for x in[f"worker-{i}"for i in range(1,6)]if x in l),"")
        o.append({"iid":i.get("number"),"title":i.get("title",""),"state":st,"worker":w,"html_url":i.get("html_url","")})
    return o
def _prs():
    return[{"number":p.get("number"),"title":p.get("title",""),"branch":(p.get("head")or{}).get("ref",""),"mergeable":p.get("mergeable"),"html_url":p.get("html_url","")}for p in(_gh("GET",f"{_rp()}/pulls",pr={"state":"open","per_page":100})or[])]
def _mrg(n):_gh("PUT",f"{_rp()}/pulls/{n}/merge",pl={"merge_method":"merge"})
def _cls(n):_gh("PATCH",f"{_rp()}/pulls/{n}",pl={"state":"closed"})
def _tkt(t,d,w):
    lb=["todo"]
    if w and w!="any":lb.append(w)
    return _gh("POST",f"{_rp()}/issues",pl={"title":t.strip(),"body":d.strip()+"\n\n---\nFrom Mission Control.","labels":lb})
def _cmt(i,b):return _gh("POST",f"{_rp()}/issues/{i}/comments",pl={"body":b})
def _req():
    RF=[os.getenv("TASK_FILE","PROJECT.md")]
    f=[x for x in RF if(ROOT/x).exists()];c=f[0]if f else None
    return{"files":f,"current":c,"content":(ROOT/c).read_text("utf-8")if c else ""}
def _sav_req(n,c):(ROOT/(os.path.basename((n or"PROJECT.md").strip())or"PROJECT.md")).write_text(c,"utf-8")
def _start():
    py=ROOT/".venv"/"bin"/"python"
    if _ps("supervisor.py")or _ps("_run_build.py"):return{"ok":False,"message":"A build is already running. See the log below."}
    LF.parent.mkdir(parents=True,exist_ok=True)
    p=subprocess.Popen([str(py),str(ROOT/"_run_build.py"),"--force"],cwd=ROOT,stdout=LF.open("ab"),stderr=subprocess.STDOUT,start_new_session=True,close_fds=True)
    time.sleep(0.5)
    if p.poll()is not None:return{"ok":False,"message":f"Build exited early (rc={p.returncode}). See {LF}."}
    return{"ok":True,"message":f"Build started (pid {p.pid})."}
def _pause(v):
    PF.write_text("paused","utf-8")if v else(PF.exists()and PF.unlink())
    return{"paused":PF.exists()}
def _restart_project(confirm_token=""):
    expected=os.getenv("RESTART_CONFIRM_TOKEN","")or"RESTART-ME-NOW"
    if confirm_token!=expected:
        return{"ok":False,"message":"Confirmation token required. This action is intentionally guarded."}
    try:
        for pat in("_run_build.py","supervisor.py"):
            for pid in subprocess.run(["pgrep","-f",pat],capture_output=True,text=True,timeout=5).stdout.split():
                try: os.kill(int(pid),signal.SIGTERM)
                except: pass
        time.sleep(1)
        closed=0
        for i in(_gh("GET",f"{_rp()}/issues",pr={"state":"open","per_page":100})or[]):
            try: _gh("PATCH",f"{_rp()}/issues/{i['number']}",pl={"state":"closed"}); closed+=1
            except: pass
        deleted=0
        hd={"Authorization":f"Bearer {GT}","Accept":"application/vnd.github+json"}
        with httpx.Client(timeout=30,headers=hd) as c:
            r=c.get(f"{GU}/repos/{urllib.parse.quote(GR,safe='/')}/git/refs/heads",timeout=30)
            for ref in r.json() or []:
                name=ref.get("ref","").replace("refs/heads/","")
                if name.startswith("agentic/") or "worker-" in name:
                    try: c.request("DELETE",f"{GU}/repos/{urllib.parse.quote(GR,safe='/')}/git/refs/heads/{name}",timeout=30); deleted+=1
                    except: pass
        return{"ok":True,"message":f"Complete restart: closed {closed} issues, deleted {deleted} branches."}
    except Exception as e:
        return{"ok":False,"message":f"Restart error: {e}"}
def _orch():
    try:
        issues=_gh("GET",f"{_rp()}/issues",pr={"state":"open","labels":"orchestration","per_page":5})
        if not issues:
            all_issues=_gh("GET",f"{_rp()}/issues",pr={"state":"open","per_page":100})or[]
            issues=[i for i in all_issues if str(i.get("title","")).startswith("[Orchestration]")]
        if not issues:return{"has_ticket":False}
        t=issues[0];iid=t.get("number")
        notes=_gh("GET",f"{_rp()}/issues/{iid}/comments",pr={"per_page":50})or[]
        return{"has_ticket":True,"ticket":{"iid":iid,"title":t.get("title",""),"html_url":t.get("html_url","")},"comments":[{"body":n.get("body",""),"user":(n.get("user")or{}).get("login","unknown"),"created":n.get("created_at","")}for n in notes]}
    except:return{"has_ticket":False}
def _log():
    if not LF.exists(): return "(no build log yet)"
    try: return "\n".join(LF.read_text("utf-8", errors="replace").splitlines()[-60:])
    except Exception as e: return f"(log error: {e})"


def _orch_chat(msg_str):
    dotenv = __import__("dotenv"); dotenv.load_dotenv(ROOT / ".env")
    api_key = os.getenv("OPENROUTER_API_KEY", "")
    if not api_key: raise RuntimeError("OPENROUTER_API_KEY not set")
    issues = _gh("GET", f"{_rp()}/issues", pr={"state":"open","per_page":100}) or []
    prs = _gh("GET", f"{_rp()}/pulls", pr={"state":"open","per_page":100}) or []
    orch_all = _gh("GET", f"{_rp()}/issues", pr={"labels":"orchestration","state":"open","per_page":5})
    orch_iid = orch_all[0].get("number") if orch_all else None
    conversation = []
    if orch_iid:
        for n in (_gh("GET", f"{_rp()}/issues/{orch_iid}/comments", pr={"per_page":50}) or []):
            body = str(n.get("body",""))
            if body.startswith(("## Progress","## Orchestrator review")): continue
            if "## Orchestrator Chat" in body and "**Response:**" in body:
                conversation.append({"role":"assistant","content":body.split("**Response:**",1)[-1].strip()})
            elif body.startswith(("User Guidance","## User Guidance")):
                conversation.append({"role":"user","content":body})
            elif not body.startswith("#"):
                conversation.append({"role":"user","content":body})
    tsum = []; psum = []
    for i in issues:
        if "pull_request" in i: continue
        l = [x.get("name") for x in (i.get("labels") or [])]
        st = next((x for x in ("todo","in_progress","done","blocked") if x in l), "todo")
        w = next((x for x in [f"worker-{x}" for x in range(1,6)] if x in l), "")
        tsum.append(f"  #{i['number']} [{st}] {w} {i['title'][:60]}")
    for pr in prs:
        src = (pr.get("head") or {}).get("ref","") or pr.get("source_branch","")
        psum.append(f"  !{pr['number']} {pr['title'][:50]} ({src[:30]})")
    status = _sup()
    sup = f"running:{status['running']} paused:{status['paused']} remaining:{status['remaining']} prs:{status['prs']}"
    repo_snapshot = ""
    try:
        import asyncio
        from agentic_workflow.codebase_context import build_codebase_snapshot
        from agentic_workflow.cli import _git_client
        from agentic_workflow.config import get_settings
        from agentic_workflow.github_client import GitHubClient
        s2 = get_settings(); g2 = _git_client(s2)
        if isinstance(g2, GitHubClient):
            proj = asyncio.run(g2.get_project()); ref = proj.get("default_branch","main")
        else: ref = "main"
        repo_snapshot = asyncio.run(build_codebase_snapshot(g2, ref=ref))
    except Exception as exc:
        repo_snapshot = f"(Could not load repository snapshot: {exc})"

    system_prompt = "".join([
        "You are the Orchestrator - a senior project manager AI overseeing 3 worker agents.\n",
        "You are responding directly to the human user who manages this system.\n\n",
        "ABOUT YOUR CAPABILITIES:\n",
        "- You ARE the real orchestrator. You can READ the repository AND you can CREATE REAL GitHub tickets when the user asks you to build something.\n",
        "- When you create tickets, the system ACTUALLY runs your decomposition and files issues on GitHub with worker assignments.\n",
        "- If the user asks you to create tickets, make a task, start a build, or break a feature down and do it,\n",
        "  begin your reply with the exact line: @@ACTION@@ create_tickets\n",
        "  (then a newline, then your normal reply). The task to decompose is the user's own message.\n",
        "- For any other question (status, code, plans, priorities), begin your reply with: @@ACTION@@ none\n",
        "- You CAN report which tickets exist, their status, what workers are doing, what code exists, and recommend next steps.\n",
        "- NEVER claim you performed an action you did not perform.\n\n",
        "STYLE: no sir/boss. Professional, direct, honest. Final decision is always the user's.\n",
        f"STATE: {sup}\n",
        f"TICKETS ({len(tsum)}):\n", ("\n".join(tsum) if tsum else "  none"), "\n",
        f"PRs ({len(psum)}):\n", ("\n".join(psum) if psum else "  none"), "\n",
        "REPO:\n", repo_snapshot, "\n",
        "Use repo state to answer questions. Never invent file contents you cannot see. Be concise.",
    ])
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(conversation[-10:])
    messages.append({"role": "user", "content": f"USER: {msg_str}"})
    models = [os.getenv("ORCHESTRATOR_MODEL", "deepseek/deepseek-chat")]
    models += [m.strip() for m in os.getenv("ORCHESTRATOR_FALLBACK_MODELS", "").split(",") if m.strip()]
    reply = ""; last_error = ""
    for model in models:
        try:
            with httpx.Client(timeout=httpx.Timeout(180.0, connect=30.0)) as c:
                r = c.post("https://openrouter.ai/api/v1/chat/completions",
                           headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                           json={"model": model, "messages": messages, "temperature": 0.3, "max_tokens": 2000})
                if r.status_code >= 400:
                    last_error = f"HTTP {r.status_code}: {r.text[:100]}"; continue
                d = r.json()
                co = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                reply = (co if isinstance(co, str) else "".join(b.get("text", "") for b in co if isinstance(b, dict))).strip()
                if reply:
                    break
        except httpx.TimeoutException:
            last_error = "request timed out"
        except httpx.HTTPError as exc:
            last_error = f"connection error: {exc}"
        except Exception as exc:
            last_error = f"error: {exc}"
    if not reply:
        raise RuntimeError(f"All models failed. Last error: {last_error}")

    # If the orchestrator decided the user wants tickets created, ACTUALLY do it
    # using the real orchestrator pipeline, then build a reply around the result.
    marker = "@@ACTION@@ create_tickets"
    if marker in reply:
        task = reply.split(marker, 1)[1].strip()
        if not task or len(task) > 500:
            task = msg_str
        result = _orch_create_tickets(task)
        lines = result.get("lines") or []
        if result.get("ok"):
            action_note = (
                result.get("summary", "Tickets created.")
                + "\n" + ("\n".join(lines) if lines else "")
                + "\n\nThese are now open on GitHub. Say the word and I will "
                  "start the workers on them (or press Start build)."
            )
            reply = "Done. " + action_note.strip()
        else:
            reply = "I tried to create those tickets but the pipeline failed: " \
                    + result.get("summary", "unknown error")
    else:
        # Strip any residual action marker the model emitted for plain questions.
        for _tok in ("@@ACTION@@ none", "@@ACTION@@", "@@ACTION@@"):
            if _tok in reply:
                reply = reply.replace(_tok, "").strip()

    if orch_iid:
        try:
            _gh("POST", f"{_rp()}/issues/{orch_iid}/comments",
                pl={"body": f"## Orchestrator Chat\n\n**You said:**\n{msg_str}\n\n**Response:**\n{reply}\n\n---"})
        except Exception:
            pass
    return {"reply": reply, "orchestration": _orch()}

PH = (ROOT / "_control_page.html").read_text("utf-8")
JS = (ROOT / "_control_page.js").read_text("utf-8")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            p = urllib.parse.urlparse(self.path).path
            if p == "/": self._serve(200, "text/html", PH)
            elif p == "/app.js": self._serve(200, "application/javascript", JS)
            elif p == "/api/control":
                self._json(200, {"supervisor": _sup(), "tickets": _iss(), "prs": _prs(),
                                 "log": _log(), "orchestration": _orch()})
            elif p == "/api/orchestration": self._json(200, _orch())
            elif p == "/api/requirements": self._json(200, _req())
            else: self._error(404)
        except Exception as e:
            self._error(500, str(e))

    def do_POST(self):
        try:
            p = urllib.parse.urlparse(self.path).path
            b = self._body()
            if p == "/api/start": self._json(200, _start())
            elif p == "/api/pause": self._json(200, _pause((b or {}).get("paused", False)))
            elif p == "/api/tickets":
                self._json(201, _tkt(b.get("title",""), b.get("description",""), b.get("worker","any")))
            elif re.search(r"^/api/tickets/\d+/comment$", p):
                self._json(200, _cmt(int(p.split("/")[3]), (b or {}).get("body","")))
            elif re.search(r"^/api/prs/\d+/merge$", p):
                _mrg(int(p.split("/")[3])); self._json(200, {"ok": True})
            elif re.search(r"^/api/prs/\d+/close$", p):
                _cls(int(p.split("/")[3])); self._json(200, {"ok": True})
            elif p == "/api/requirements":
                _sav_req(b.get("name",""), b.get("content","")); self._json(200, {"ok": True})
            elif p == "/api/orchestration/talk":
                self._json(200, _orch_chat((b or {}).get("message","")))
            elif p == "/api/restart":
                self._json(200, _restart_project((b or {}).get("confirm","")))
            else: self._error(404)
        except Exception as e:
            self._error(500, str(e))

    def _serve(self, s, ct, data):
        self.send_response(s); self.send_header("Content-Type", ct + "; charset=utf-8")
        d = data.encode("utf-8"); self.send_header("Content-Length", str(len(d)))
        self.end_headers(); self.wfile.write(d)

    def _json(self, s, d):
        self.send_response(s); self.send_header("Content-Type", "application/json")
        e = json.dumps(d, default=str).encode("utf-8"); self.send_header("Content-Length", str(len(e)))
        self.end_headers(); self.wfile.write(e)

    def _error(self, s, msg="Not found"): self._json(s, {"error": msg})
    def _body(self):
        l = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(l).decode("utf-8")) if l else {}



def _run_complete_json(messages, models, api_key, max_retries):
    """Sync wrapper: decomposes a task with the real orchestrator LLM."""
    import asyncio
    from agentic_workflow.llm import complete_json
    return asyncio.run(complete_json(
        messages, models=models, api_key=api_key, max_retries=max_retries,
        max_tokens=40000, json_mode=False,
    ))


def _orch_create_tickets(task_text):
    """Actually create real GitHub tickets via the REAL orchestrator pipeline.

    Uses the same Orchestrator / LLM decomposition as the build pipeline so the
    user genuinely talks to (and acts through) the orchestrator from the UI.
    """
    import asyncio
    from agentic_workflow.cli import _git_client
    from agentic_workflow.config import Settings
    from agentic_workflow.orchestrator import Orchestrator

    settings = Settings(
        git_provider="github",
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", ""),
        github_token=os.getenv("GITHUB_TOKEN", ""),
        github_url=os.getenv("GITHUB_URL", ""),
        github_repo=os.getenv("GITHUB_REPO", ""),
        num_workers=int(os.getenv("NUM_WORKERS", "3")),
        force_new=False,
    )
    git = _git_client(settings)

    # Check whether an active orchestration already exists.
    orch = _gh("GET", f"{_rp()}/issues",
               pr={"state": "open", "labels": "orchestration", "per_page": 5}) or []
    if orch:
        parent_iid = orch[0].get("number")
        from agentic_workflow.orchestrator import LABEL_TODO, WORKER_LABEL_PREFIX
        from agentic_workflow.prompts import build_orchestrator_messages

        try:
            from agentic_workflow.config import get_project_context
            proj_ctx = get_project_context()
        except Exception:
            proj_ctx = ""
        plan = _run_complete_json(
            build_orchestrator_messages(
                task_text, settings.num_workers, project_context=proj_ctx,
            ),
            settings.orchestrator_models, settings.openrouter_api_key,
            settings.max_retries,
        )
        tickets = plan.get("tickets") or []
        created = []
        for idx, t in enumerate(tickets, start=1):
            title = str(t.get("title", "")).strip()
            if not title:
                continue
            desc = str(t.get("description", "")).strip()
            agent_hint = str(t.get("agent", "any")).strip().lower()
            wi = ((idx - 1) % settings.num_workers) + 1
            if agent_hint.startswith(WORKER_LABEL_PREFIX):
                try:
                    n = int(agent_hint[len(WORKER_LABEL_PREFIX):])
                    if 1 <= n <= settings.num_workers:
                        wi = n
                except ValueError:
                    pass
            body = ("**Assigned to:** `%s%d`\n**Parent:** #%d\n\n%s\n\n_Created via Orchestrator chat._"
                    % (WORKER_LABEL_PREFIX, wi, parent_iid, desc or "_No description._"))
            issue = _gh("POST", f"{_rp()}/issues",
                        pl={"title": title, "body": body,
                            "labels": [LABEL_TODO, "%s%d" % (WORKER_LABEL_PREFIX, wi)]})
            created.append(issue)
        summary = ("Filing tickets under existing orchestration #%d: created %d new ticket(s)."
                   % (parent_iid, len(created)))
        lines = ["  #%s  %s" % (t["number"], t["title"]) for t in created]
        return {"ok": True, "created": created, "summary": summary, "lines": lines}

    # No active orchestration: run the full real orchestrator (new parent + tickets).
    try:
        created = asyncio.run(Orchestrator(settings, git).run(task_text))
    except Exception as exc:
        return {"ok": False, "summary": "Orchestrator could not create tickets: %s" % exc, "lines": []}
    lines = ["  #%s  %s" % (t.get("iid"), t.get("title", "")) for t in created]
    summary = "Created a new orchestration with %d ticket(s)." % len(created)
    return {"ok": True, "created": created, "summary": summary, "lines": lines}

if __name__ == "__main__":
    print(f"Mission Control: http://{H}:{P}  (repo: {GR})")
    try:
        ThreadingHTTPServer((H, P), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")

