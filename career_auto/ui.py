"""Zero-dependency local web control panel (http://127.0.0.1:8765)."""
from __future__ import annotations

import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Career Automation</title>
<style>
body{margin:0;font-family:system-ui,sans-serif;background:#0f1220;color:#e6e8f2}
.wrap{max-width:1000px;margin:0 auto;padding:24px}
h1{font-size:22px;margin:0 0 16px}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}
.card{background:#181c30;border-radius:10px;padding:14px}
.card b{display:block;font-size:26px;color:#7aa2ff}.card span{font-size:12px;opacity:.7}
.panel{background:#181c30;border-radius:10px;padding:16px;margin-bottom:16px}
label{margin-right:16px;font-size:14px}
input[type=number]{width:70px;background:#0f1220;color:#e6e8f2;border:1px solid #2c3254;border-radius:6px;padding:4px}
button{background:#4d7cff;color:#fff;border:0;border-radius:8px;padding:10px 16px;font-size:14px;cursor:pointer;margin-right:8px}
button.alt{background:#2c3254}button:disabled{opacity:.5;cursor:not-allowed}
pre{background:#0a0c16;border-radius:8px;padding:12px;height:260px;overflow:auto;font-size:12px;margin:0}
table{width:100%;border-collapse:collapse;font-size:12px}td,th{padding:4px 6px;text-align:left;border-bottom:1px solid #2c3254}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:12px}
</style></head><body><div class="wrap">
<h1>Career Automation</h1>
<div class="cards">
<div class="card"><b id="s_emails_today">-</b><span>Emails sent today</span></div>
<div class="card"><b id="s_careers_total">-</b><span>Careers pages found</span></div>
<div class="card"><b id="s_linkedin_today">-</b><span>LinkedIn sent today</span></div>
<div class="card"><b id="s_total">-</b><span>Total contacted</span></div></div>
<div class="panel">
<label>LinkedIn people <input type="number" id="li_count" min="0" max="100"></label>
<label>Email limit <input type="number" id="em_limit" min="0" max="100"></label>
<label><input type="checkbox" id="run_email" checked> Hiring emailer</label>
<label><input type="checkbox" id="run_li" checked> LinkedIn messenger</label>
<label><input type="checkbox" id="dry" checked> Dry-run (safe preview)</label><br><br>
<button id="runbtn">&#9654; Run Daily Automation</button>
<button class="alt" id="loginbtn">Log in to LinkedIn</button><span id="status"></span></div>
<div class="panel"><pre id="log"></pre></div>
<div class="cols"><div class="panel"><b>Recent companies</b><table id="t_c"></table></div>
<div class="panel"><b>Recent LinkedIn</b><table id="t_l"></table></div></div>
</div><script>
const $=id=>document.getElementById(id);let inited=false;
function rows(t,items,keys){t.textContent='';for(const it of items){const tr=t.insertRow();
for(const k of keys){tr.insertCell().textContent=it[k]||''}}}
async function poll(){try{const s=await (await fetch('/api/state')).json();
if(!inited){$('li_count').value=s.defaults.linkedin_count;$('em_limit').value=s.defaults.email_limit;inited=true}
$('s_emails_today').textContent=s.stats.emails_today;$('s_careers_total').textContent=s.stats.careers_total;
$('s_linkedin_today').textContent=s.stats.linkedin_today;$('s_total').textContent=s.stats.emails_total+s.stats.linkedin_total;
const l=$('log');const atEnd=l.scrollTop+l.clientHeight>=l.scrollHeight-20;l.textContent=s.log.join('\n');if(atEnd)l.scrollTop=l.scrollHeight;
$('runbtn').disabled=s.running;$('loginbtn').disabled=s.running;$('status').textContent=s.running?' Running...':'';
rows($('t_c'),s.recent.companies,['company_name','hr_email','status']);rows($('t_l'),s.recent.linkedin,['full_name','status','sent_at']);
}catch(e){}}
async function post(u,b){await fetch(u,{method:'POST',headers:{'X-Requested-With':'ui','Content-Type':'application/json'},body:JSON.stringify(b||{})});poll()}
$('runbtn').onclick=()=>post('/api/run',{linkedin_count:+$('li_count').value,email_limit:+$('em_limit').value,
run_email:$('run_email').checked,run_linkedin:$('run_li').checked,dry_run:$('dry').checked});
$('loginbtn').onclick=()=>post('/api/login');
setInterval(poll,2000);poll();
</script></body></html>"""


def serve(config, db, run_fn, login_fn, port: int = 8765, open_browser: bool = True) -> None:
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
