# -*- coding: utf-8 -*-
"""非流式正文超时：同账号、同模型自动重试一次，并标记 auto_retry。"""
import base64, json, os, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
HERE=os.path.dirname(os.path.abspath(__file__)); ROOT=os.path.dirname(HERE)
sys.path.insert(0,ROOT); sys.path.insert(0,HERE)
import _lifecycle as life  # noqa: E402
from _isolated_dirs import isolated_data_dirs  # noqa: E402
_TMP=isolated_data_dirs("wb-body-timeout-retry-")
ACCOUNTS=os.environ["ACCOUNTS_DIR"]; USAGE_DIR=os.environ["WB_PROXY_USAGE_DIR"]
os.environ["HOME"]=_TMP.name; os.environ["USERPROFILE"]=_TMP.name
os.environ["WB_PROXY_KEY"]="TESTKEY"; MODEL="deepseek-v4.1-flash"
def jwt(uid):
    def seg(o):
        raw=json.dumps(o,separators=(",",":")).encode(); return base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return seg({"alg":"none","typ":"JWT"})+"."+seg({"uid":uid,"exp":int(time.time())+86400*30})+".x"
uid="acct-body-timeout"
with open(os.path.join(ACCOUNTS,uid+".json"),"w",encoding="utf-8") as fh:
    json.dump({"uid":uid,"accessToken":jwt(uid),"refreshToken":"","expiresAt":int(time.time())+86400*30,
               "realm":"intl","domain":"www.workbuddy.ai","platform":"CLI","product":"workbuddy","enabled":True},fh)
with open(os.path.join(ACCOUNTS,"settings.json"),"w",encoding="utf-8") as fh:
    json.dump({"upstream":{"header_timeout_seconds":5,"idle_timeout_seconds":300,
                           "body_timeout_seconds":1}},fh)
PORT=life.free_port(); CALLS={"n":0}
class Mock(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self,*a): pass
    def do_POST(self):
        n=int(self.headers.get("Content-Length") or 0)
        if n: self.rfile.read(n)
        if self.path.endswith("/chat/completions"):
            CALLS["n"]+=1
            self.send_response(200); self.send_header("Content-Type","text/event-stream"); self.end_headers()
            if CALLS["n"]==1:
                self.wfile.flush(); time.sleep(2.5); self.close_connection=True; return
            body=(b'data: {"choices":[{"index":0,"delta":{"content":"Hello after body retry"}}]}\n\n'
                  b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                  b'data: [DONE]\n\n')
            self.wfile.write(body); self.wfile.flush(); self.close_connection=True; return
        payload=b'{"data":{}}'; self.send_response(200); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(payload))); self.end_headers(); self.wfile.write(payload)
    def do_GET(self): self.do_POST()
up=ThreadingHTTPServer(("127.0.0.1",PORT),Mock); threading.Thread(target=up.serve_forever,daemon=True).start()
import wb_identity, wb_proxy as P  # noqa: E402
ep=dict(wb_identity._ENDPOINTS)
for k in list(ep): ep[k]=("http://127.0.0.1:%d"%PORT,ep[k][1])
wb_identity._ENDPOINTS.update(ep)
GW=life.free_port()
class Args:
    host="127.0.0.1"; port=GW; api_key="TESTKEY"; system_prompt="x"; user_agent=None
    usage_dir=USAGE_DIR; accounts_dir=ACCOUNTS; import_desktop=False; lan=False
    panel_password=None; info=None
P._apply_cli_overrides(Args()); P._bootstrap_runtime(Args())
g=ThreadingHTTPServer(("127.0.0.1",GW),P.Handler); threading.Thread(target=g.serve_forever,daemon=True).start()
PASS=FAIL=0
def check(l,c,x=""):
    global PASS,FAIL
    if c: PASS+=1; print("  [PASS] "+l)
    else: FAIL+=1; print("  [FAIL] "+l+"  "+str(x))
req=urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions"%GW,
    data=json.dumps({"model":MODEL,"stream":False,"messages":[{"role":"user","content":"hi"}]}).encode(),method="POST")
req.add_header("Content-Type","application/json"); req.add_header("Authorization","Bearer TESTKEY")
try:
    with urllib.request.urlopen(req,timeout=20) as r: raw=r.read().decode(); status=r.status
except Exception as e: raw=str(e); status=0
check("HTTP 200",status==200,status)
check("正文完整", "Hello after body retry" in raw, raw[:120])
check("上游调用两次",CALLS["n"]==2,CALLS["n"])
rows=[]
p=os.path.join(USAGE_DIR,"usage.jsonl")
if os.path.exists(p):
    for line in open(p,encoding="utf-8",errors="replace"):
        try: rows.append(json.loads(line))
        except Exception: pass
row=rows[-1] if rows else {}
check("auto_retry 标记",row.get("auto_retry") is True,row)
check("同账号",row.get("account")==uid,row.get("account"))
check("没有多记失败",not any(r.get("outcome")=="upstream_aborted" for r in rows),rows)
print("PASS=%d FAIL=%d"%(PASS,FAIL)); sys.exit(1 if FAIL else 0)
