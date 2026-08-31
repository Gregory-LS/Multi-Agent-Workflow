"""Dashboard: simple web UI for the agent supervisor.

Usage: python dashboard.py [--port 8787]
Opens http://localhost:8787 showing live agent status.
"""
from __future__ import annotations
import json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(sys.argv[sys.argv.index("--port")+1]) if "--port" in sys.argv else 8787
STATUS_FILE = Path(__file__).with_name("agent_status.json")

HTML = """<!DOCTYPE html><html lang="en" data-theme="dark"><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Agentic Workflow - Dashboard</title>
<style>
:root{--bg:#1a1a2e;--sf:#16213e;--tx:#e0e0e0;--t2:#a0a0b0;--bd:#2a2a4a;--ac:#4a9eff;--r:8px;--fn:system-ui,sans-serif}
body{font:14px/1.5 var(--fn);background:var(--bg);color:var(--tx);margin:20px;max-width:800px;margin:20px auto}
h1{font-size:20px;margin-bottom:8px;color:var(--ac)}h2{font-size:16px;margin:16px 0 8px}
.card{background:var(--sf);border:1px solid var(--bd);border-radius:var(--r);padding:16px;margin-bottom:12px}
.row{display:flex;gap:16px;flex-wrap:wrap}.badge{display:inline-block;padding:4px 10px;border-radius:12px;font-size:12px;background:var(--ac);color:#fff;margin:2px}
.badge.green{background:var(--success)}.badge.red{background:var(--err)}.badge.yellow{background:var(--warn)}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:8px 10px;text-align:left;border-bottom:1px solid var(--bd)}
th{color:var(--t2);font-size:11px;font-weight:600;text-transform:uppercase}
.status{display:flex;align-items:center;gap:8px;margin-bottom:4px}.dot{width:10px;height:10px;border-radius:50%;display:inline-block}.dot.green{background:var(--success)}.dot.red{background:var(--err)}.dot.yellow{background:var(--warn)}
.hid{display:none}
</style>
</head><body>
<h1>&#9881; Agentic Workflow Dashboard</h1>
<div class=card id=summary><h2>Status</h2><div id=statusLine>Loading...</div></div>
<div class=card id=ticketsCard><h2>Tickets</h2><table><thead><tr><th>ID</th><th>Title</th><th>State</th><th>Labels</th></tr></thead><tbody id=ticketsBody></tbody></table></div>
<div class=card id=prsCard><h2>Open PRs</h2><table><thead><tr><th>#</th><th>Title</th><th>Branch</th><th>Status</th></tr></thead><tbody id=prsBody></tbody></table></div>
<script>
const API='https://api.github.com/repos/Gregory-LS/AI_Agent_Chat_Application';
const TOKEN='__TOKEN__';
async function fetchJson(url){const r=await fetch(url,{headers:{Authorization:'Bearer '+TOKEN,Accept:'application/vnd.github+json'}});return r.json()}
async function refresh(){try{const status=await fetch('/status').then(r=>r.json()).catch(()=>({}));document.getElementById('statusLine').innerHTML='Supervisor: <strong>'+(status.status||'unknown')+'</strong> | Workers: '+(status.workers||'?')+' | Remain: '+(status.remaining||0)+' | PRs: '+(status.prs||0)+' | Last: '+(status.time?new Date(status.time*1000).toLocaleTimeString():'?')
const issues=await fetchJson(API+'/issues?state=open&per_page=20');document.getElementById('ticketsBody').innerHTML=issues.filter(i=>i.labels.some(l=>['todo','in_progress','done','blocked'].includes(l.name||l))).map(i=>'<tr><td>#'+i.number+'</td><td>'+esc(i.title)+'</td><td>'+(i.labels.find(l=>['todo','in_progress','done','blocked'].includes(l.name||l))?.name||'')+'</td><td>'+(i.labels||[]).map(l=>'<span class=badge>'+esc(l.name||l)+'</span>').join('')+'</td></tr>').join('')
const prs=await fetchJson(API+'/pulls?state=open&per_page=20');document.getElementById('prsBody').innerHTML=prs.map(p=>'<tr><td>#'+p.number+'</td><td>'+esc(p.title)+'</td><td>'+esc(p.head.ref)+'</td><td><span class="badge '+(p.mergeable?'green':'yellow')+'">'+(p.mergeable?'mergeable':'pending')+'</span></td></tr>').join('')
}catch(e){document.getElementById('statusLine').textContent='Error: '+e.message}}
function esc(s){const d=document.createElement('div');d.textContent=s;return d.innerHTML}
setInterval(refresh,5000);refresh()
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/status":
            data = {}
            try:
                data = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                data = {"status": "unknown"}
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            token = os.getenv("GITHUB_TOKEN", "")
            page = HTML.replace("__TOKEN__", token)
            body = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


def run() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Dashboard: http://127.0.0.1:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")


if __name__ == "__main__":
    run()