"""Zero-dependency local web control panel (http://127.0.0.1:8765)."""
from __future__ import annotations

import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Career Automation</title>
<style>
:root{--bg:#f4f7fb;--card:#ffffff;--border:#e2e8f0;--text:#0f172a;--muted:#64748b;--primary:#2563eb;--primary-hover:#1d4ed8;--soft-blue:#eff6ff;--soft-green:#ecfdf5;--green:#059669;--soft-amber:#fffbeb;--amber:#b45309;--soft-red:#fef2f2;--red:#dc2626}
*{box-sizing:border-box}
body{margin:0;font-family:Inter,system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--text);line-height:1.45}
.wrap{max-width:1080px;margin:0 auto;padding:24px 20px 40px}
.header{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;margin-bottom:18px}
.title-group h1{font-size:22px;font-weight:700;margin:0;letter-spacing:-0.02em}
.title-group p{margin:4px 0 0;font-size:13px;color:var(--muted)}
.pills{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.pill{font-size:12px;font-weight:600;padding:5px 10px;border-radius:999px;background:var(--card);border:1px solid var(--border);color:var(--muted)}
.pill.on{background:var(--soft-green);border-color:#a7f3d0;color:var(--green)}
.pill.running{background:var(--soft-amber);border-color:#fde68a;color:var(--amber)}
.guide{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:16px}
.step{background:var(--soft-blue);border:1px solid #bfdbfe;border-radius:10px;padding:12px 14px;font-size:12.5px}
.step b{display:block;color:#1e40af;margin-bottom:3px;font-size:13px}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px 16px;box-shadow:0 1px 2px rgba(15,23,42,.04)}
.card b{display:block;font-size:26px;font-weight:700;color:var(--primary);line-height:1.2}
.card span{font-size:12px;color:var(--muted);font-weight:500}
.panel{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:18px;margin-bottom:16px;box-shadow:0 1px 2px rgba(15,23,42,.04)}
.panel-head{display:flex;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:12px}
.panel-head h2{font-size:15px;font-weight:650;margin:0}
.panel-head small{font-size:12px;color:var(--muted)}
.controls{display:flex;flex-wrap:wrap;gap:14px 20px;align-items:center;margin-bottom:14px}
label{font-size:13px;font-weight:500;color:var(--text);display:inline-flex;align-items:center;gap:6px;cursor:pointer}
input[type=number]{width:68px;background:#f8fafc;color:var(--text);border:1px solid var(--border);border-radius:8px;padding:5px 8px;font-size:13px;font-weight:600}
input[type=checkbox]{accent-color:var(--primary);width:15px;height:15px;cursor:pointer}
.actions{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
button{background:var(--primary);color:#fff;border:0;border-radius:8px;padding:9px 16px;font-size:13.5px;font-weight:600;cursor:pointer;transition:background .15s}
button:hover:not(:disabled){background:var(--primary-hover)}
button.alt{background:#f1f5f9;color:var(--text);border:1px solid var(--border)}
button.alt:hover:not(:disabled){background:#e2e8f0}
button:disabled{opacity:.5;cursor:not-allowed}
#status{font-size:13px;font-weight:600;color:var(--amber)}
pre{background:#f8fafc;color:#1e293b;border:1px solid var(--border);border-radius:8px;padding:12px;height:250px;overflow:auto;font-size:12px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;margin:0;white-space:pre-wrap}
textarea{width:100%;background:#f8fafc;color:var(--text);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:13px;font-family:inherit;resize:vertical}
textarea:focus,input[type=number]:focus{outline:2px solid #93c5fd;border-color:var(--primary)}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:14px}
table{width:100%;border-collapse:collapse;font-size:12.5px}
td,th{padding:7px 6px;text-align:left;border-bottom:1px solid #f1f5f9}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;background:#f1f5f9;color:var(--muted)}
.badge.sent{background:var(--soft-green);color:var(--green)}
.badge.queued{background:var(--soft-blue);color:var(--primary)}
.badge.failed{background:var(--soft-red);color:var(--red)}
@media (max-width:780px){.guide,.cards,.cols{grid-template-columns:1fr}}
</style></head><body><div class="wrap">
<div class="header">
  <div class="title-group">
    <h1>Career Automation</h1>
    <p>Personalized LinkedIn outreach &amp; cold-emailing powered by your resume and AGENTS.md</p>
  </div>
  <div class="pills">
    <span class="pill on">LinkedIn Post Scraper: ON</span>
    <span class="pill on">AI Personalization: ON</span>
    <span class="pill" id="mode_pill">Idle</span>
  </div>
</div>

<div class="guide">
  <div class="step"><b>1. Connect LinkedIn (once)</b>Click <em>Log in to LinkedIn</em> if your session isn't saved yet.</div>
  <div class="step"><b>2. Add or Scrape Leads</b>Paste hiring emails below, or let LinkedIn Post Scraper find them automatically.</div>
  <div class="step"><b>3. Preview or Send</b>Keep <em>Dry-run</em> checked to preview personalized messages, or uncheck to send live.</div>
</div>

<div class="cards">
  <div class="card"><b id="s_emails_today">-</b><span>Emails sent today</span></div>
  <div class="card"><b id="s_queued">-</b><span>Emails queued in DB</span></div>
  <div class="card"><b id="s_linkedin_today">-</b><span>LinkedIn DMs sent today</span></div>
  <div class="card"><b id="s_total">-</b><span>Total contacted (all time)</span></div>
</div>

<div class="panel">
  <div class="panel-head">
    <h2>Run Controls</h2>
    <small>Configure daily targets and choose which pipelines to run</small>
  </div>
  <div class="controls">
    <label>LinkedIn DMs <input type="number" id="li_count" min="0" max="100"></label>
    <label>Email limit <input type="number" id="em_limit" min="0" max="200"></label>
    <label><input type="checkbox" id="run_email" checked> Hiring emailer</label>
    <label><input type="checkbox" id="run_li" checked> LinkedIn messenger</label>
    <label><input type="checkbox" id="dry" checked> Dry-run (safe preview)</label>
  </div>
  <div class="actions">
    <button id="runbtn">&#9654; Run Daily Automation</button>
    <button class="alt" id="loginbtn">Log in to LinkedIn</button>
    <span id="status"></span>
  </div>
</div>

<div class="panel">
  <div class="panel-head">
    <h2>Live Activity Log</h2>
    <small>Real-time output from discovery, personalization, and sending</small>
  </div>
  <pre id="log"></pre>
</div>

<div class="panel">
  <div class="panel-head">
    <h2>Import / Paste Hiring Emails</h2>
    <small>Paste ChatGPT tables, CSVs, or plain email lists &mdash; sends up to 50/day via Gmail &amp; queues the rest</small>
  </div>
  <textarea id="paste_box" rows="5" placeholder="Paste hiring emails here (e.g. hr@company.com, or a ChatGPT table)..."></textarea>
  <div class="actions" style="margin-top:12px">
    <button id="pastesendbtn">&#9993; Paste &amp; Send Now via Gmail</button>
    <button class="alt" id="importbtn">+ Verify &amp; Add to Queue</button>
  </div>
</div>

<div class="cols">
  <div class="panel"><div class="panel-head"><h2>Recent Companies</h2><small>Email outreach</small></div><table id="t_c"></table></div>
  <div class="panel"><div class="panel-head"><h2>Recent LinkedIn</h2><small>Direct messages</small></div><table id="t_l"></table></div>
</div>
</div><script>
const $=id=>document.getElementById(id);let inited=false;
function rows(t,items,keys,statusKey){t.textContent='';for(const it of items){const tr=t.insertRow();
for(const k of keys){const td=tr.insertCell();const v=it[k]||'';
if(k===statusKey&&v){const sp=document.createElement('span');sp.className='badge '+v.toLowerCase();sp.textContent=v;td.appendChild(sp)}
else{td.textContent=v}}}}
async function poll(){try{const s=await (await fetch('/api/state')).json();
if(!inited){$('li_count').value=s.defaults.linkedin_count;$('em_limit').value=s.defaults.email_limit;inited=true}
$('s_emails_today').textContent=s.stats.emails_today;$('s_queued').textContent=s.stats.emails_queued;
$('s_linkedin_today').textContent=s.stats.linkedin_today;$('s_total').textContent=s.stats.emails_total+s.stats.linkedin_total;
const l=$('log');const atEnd=l.scrollTop+l.clientHeight>=l.scrollHeight-20;l.textContent=s.log.join('\n');if(atEnd)l.scrollTop=l.scrollHeight;
$('runbtn').disabled=s.running;$('loginbtn').disabled=s.running;$('importbtn').disabled=s.running;$('pastesendbtn').disabled=s.running;
$('status').textContent=s.running?'Running...':'';
const mp=$('mode_pill');mp.textContent=s.running?'Running...':'Idle';mp.className='pill'+(s.running?' running':'');
rows($('t_c'),s.recent.companies,['company_name','hr_email','status'],'status');rows($('t_l'),s.recent.linkedin,['full_name','status','sent_at'],'status');
}catch(e){}}
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'X-Requested-With':'ui','Content-Type':'application/json'},body:JSON.stringify(b||{})});poll();return r.ok}
$('runbtn').onclick=()=>post('/api/run',{linkedin_count:+$('li_count').value,email_limit:+$('em_limit').value,
run_email:$('run_email').checked,run_linkedin:$('run_li').checked,dry_run:$('dry').checked});
$('loginbtn').onclick=()=>post('/api/login');
$('pastesendbtn').onclick=async()=>{if(await post('/api/paste_and_send',{text:$('paste_box').value,email_limit:+$('em_limit').value}))$('paste_box').value=''};
$('importbtn').onclick=async()=>{if(await post('/api/import',{text:$('paste_box').value}))$('paste_box').value=''};
setInterval(poll,2000);poll();
</script></body></html>"""


def serve(config, db, run_fn, login_fn, port: int = 8765, open_browser: bool = True,
          import_fn=None) -> None:
    state = {"running": False, "log": []}
    lock = threading.Lock()

    def log(msg):
        with lock:
            state["log"].append(str(msg))
            del state["log"][:-400]

    def start(target, *args):
        with lock:
            if state["running"]:
                return False
            state["running"] = True
            state["log"].clear()

        def work():
            try:
                target(*args)
            except Exception as e:
                log(f"[ERROR] {e}")
            finally:
                state["running"] = False
        threading.Thread(target=work, daemon=True).start()
        return True

    def paste_and_send(text: str, email_limit) -> None:
        if text.strip() and import_fn:
            import_fn(text, log)
        if db.count_queued_emails() <= 0:
            log("No valid emails in queue to send. Paste emails above and try again.")
            return
        run_fn(dict(email_limit=email_limit, linkedin_count=0, dry_run=False,
                    only_email=True, only_linkedin=False), log)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _host_ok(self):
            return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, "{}")
            if self.path == "/api/state":
                with lock:
                    payload = {
                        "running": state["running"], "log": list(state["log"]),
                        "stats": db.get_dashboard_stats(), "recent": db.get_recent_activity(12),
                        "defaults": {"linkedin_count": config.linkedin.default_count,
                                     "email_limit": config.email.daily_limit},
                    }
                return self._send(200, json.dumps(payload))
            if self.path in ("/", "/index.html"):
                return self._send(200, PAGE, "text/html")
            self._send(404, "{}")

        def do_POST(self):
            if not self._host_ok() or self.headers.get("X-Requested-With") != "ui":
                return self._send(403, "{}")
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._send(400, "{}")
            if self.path == "/api/run":
                ok = start(run_fn, dict(
                    email_limit=body.get("email_limit"), linkedin_count=body.get("linkedin_count"),
                    dry_run=bool(body.get("dry_run", True)),
                    only_email=not body.get("run_linkedin", True),
                    only_linkedin=not body.get("run_email", True)), log)
                return self._send(200 if ok else 409, json.dumps({"started": ok}))
            if self.path == "/api/login":
                ok = start(login_fn, log)
                return self._send(200 if ok else 409, json.dumps({"started": ok}))
            if self.path == "/api/import" and import_fn:
                text = str(body.get("text") or "")
                if not text.strip():
                    return self._send(400, json.dumps({"started": False}))
                ok = start(import_fn, text, log)
                return self._send(200 if ok else 409, json.dumps({"started": ok}))
            if self.path == "/api/paste_and_send":
                text = str(body.get("text") or "")
                if not text.strip() and db.count_queued_emails() <= 0:
                    return self._send(400, json.dumps({"started": False}))
                ok = start(paste_and_send, text, body.get("email_limit"))
                return self._send(200 if ok else 409, json.dumps({"started": ok}))
            self._send(404, "{}")

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}"
    print(f"Control panel running at {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
