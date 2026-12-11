# -*- coding: utf-8 -*-
"""首包后静默：先同账号、同模型自动重试一次，并标记 auto_retry。

用真实网关 + mock 上游：第一次请求发完响应头和 role 帧后停住（无正文），
idle timeout 设成 1 秒；第二次请求返回完整内容。断言：
1. 客户端收到完整内容，而不是 502；
2. 重试换了账号（第二个账号），模型不变；
3. usage 行带 auto_retry=True；
4. 面板在模型后渲染「上游中断自动重试」标识。
"""
import base64
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)
import _lifecycle as life  # noqa: E402
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-stream-abort-retry-")
ACCOUNTS = os.environ["ACCOUNTS_DIR"]; USAGE_DIR = os.environ["WB_PROXY_USAGE_DIR"]
os.environ["HOME"] = _TMP.name; os.environ["USERPROFILE"] = _TMP.name
os.environ["WB_PROXY_KEY"] = "TESTKEY"
MODEL = "deepseek-v4.1-flash"


def jwt(uid):
    def seg(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return seg({"alg": "none", "typ": "JWT"}) + "." + seg(
        {"uid": uid, "exp": int(time.time()) + 86400 * 30}) + ".x"


for i in (1, 2):
    uid = "acct-abort-%d" % i
    with open(os.path.join(ACCOUNTS, uid + ".json"), "w", encoding="utf-8") as fh:
        json.dump({"uid": uid, "accessToken": jwt(uid), "refreshToken": "",
                   "expiresAt": int(time.time()) + 86400 * 30, "realm": "intl",
                   "domain": "www.workbuddy.ai", "platform": "CLI",
                   "product": "workbuddy", "enabled": True}, fh)
with open(os.path.join(ACCOUNTS, "settings.json"), "w", encoding="utf-8") as fh:
    json.dump({"upstream": {"header_timeout_seconds": 5, "idle_timeout_seconds": 300,
                            "body_timeout_seconds": 1}}, fh)

UP_PORT = life.free_port(); CALLS = {"n": 0, "uids": []}; MODE = {"v": "same"}


def jwt_uid(auth):
    token = (auth or "").split()[-1]
    seg = token.split(".")[1] if "." in token else ""
    seg += "=" * (-len(seg) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(seg)).get("uid")
    except Exception:
        return ""


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length: self.rfile.read(length)
        if self.path.endswith("/chat/completions"):
            CALLS["n"] += 1
            CALLS["uids"].append(jwt_uid(self.headers.get("Authorization") or ""))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if ((MODE["v"] == "same" and CALLS["n"] == 1)
                    or (MODE["v"] == "switch" and CALLS["n"] in (1, 2))):
                # 只发 role 帧，没有正文；然后停住 > idle timeout。
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n')
                self.wfile.flush()
                time.sleep(3.0)
                self.close_connection = True
                return
            self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":"Hello after abort retry"}}]}\n\n')
            self.wfile.write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n')
            self.wfile.write(b'data: [DONE]\n\n')
            self.wfile.flush()
            self.close_connection = True
            return
        payload = b'{"data":{}}'
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload))); self.end_headers()
        self.wfile.write(payload)
    def do_GET(self): self.do_POST()


upstream = ThreadingHTTPServer(("127.0.0.1", UP_PORT), Mock)
threading.Thread(target=upstream.serve_forever, daemon=True).start()

import wb_identity  # noqa: E402
import wb_proxy as P  # noqa: E402
_ENDPOINTS = dict(wb_identity._ENDPOINTS)
for key in list(_ENDPOINTS):
    _ENDPOINTS[key] = ("http://127.0.0.1:%d" % UP_PORT, _ENDPOINTS[key][1])
wb_identity._ENDPOINTS.update(_ENDPOINTS)

GW_PORT = life.free_port()
class Args(object):
    host="127.0.0.1"; port=GW_PORT; api_key="TESTKEY"
    system_prompt="You are a helpful assistant."; user_agent=None
    usage_dir=USAGE_DIR; accounts_dir=ACCOUNTS; import_desktop=False
    lan=False; panel_password=None; info=None
P._apply_cli_overrides(Args()); P._bootstrap_runtime(Args())
gateway = ThreadingHTTPServer(("127.0.0.1", GW_PORT), P.Handler)
threading.Thread(target=gateway.serve_forever, daemon=True).start()

PASS=FAIL=0
def check(label, ok, detail=""):
    global PASS,FAIL
    if ok: PASS+=1; print("  [PASS] "+label)
    else: FAIL+=1; print("  [FAIL] "+label+"  "+str(detail))

url="http://127.0.0.1:%d/v1/chat/completions"%GW_PORT
req=urllib.request.Request(url, data=json.dumps({"model":MODEL,"stream":True,
    "messages":[{"role":"user","content":"hi"}]}).encode(), method="POST")
req.add_header("Content-Type","application/json"); req.add_header("Authorization","Bearer TESTKEY")
try:
    with urllib.request.urlopen(req, timeout=20) as r:
        raw=r.read().decode("utf-8","replace"); status=r.status
except Exception as e:
    raw=str(e); status=0

check("HTTP 200", status==200, status)
check("客户端收到完整内容", "Hello after abort retry" in raw, raw[:120])
check("上游被调用两次", CALLS["n"]==2, CALLS["n"])

rows=[]
path=os.path.join(USAGE_DIR,"usage.jsonl")
if os.path.exists(path):
    for line in open(path,encoding="utf-8",errors="replace"):
        try: rows.append(json.loads(line))
        except Exception: pass
row=rows[-1] if rows else {}
check("usage 行标记 auto_retry", row.get("auto_retry") is True, row)
first_uid = CALLS["uids"][0] if CALLS["uids"] else ""
check("同账号重试", bool(first_uid)
      and str(row.get("account","")) == first_uid
      and CALLS["uids"][1] == first_uid, (first_uid, CALLS["uids"], row.get("account")))
check("模型未变", (row.get("requested_model")==MODEL
                    or str(row.get("model","")).startswith(MODEL)), row.get("model"))
check("没有多记一条失败", not any(r.get("outcome")=="upstream_aborted" for r in rows), rows)

html=open(os.path.join(ROOT,"dashboard.html"),encoding="utf-8").read()
check("面板有「上游中断自动重试」标识", "上游中断自动重试" in html)
# 第二段：同账号也超时，网关应再换账号同模型重试。
MODE["v"] = "switch"; CALLS["n"] = 0; CALLS["uids"] = []
try:
    with urllib.request.urlopen(req, timeout=20) as r:
        raw2 = r.read().decode("utf-8","replace"); st2 = r.status
except Exception as e:
    raw2 = str(e); st2 = 0
check("换号阶段 HTTP 200", st2 == 200, st2)
check("换号阶段内容完整", "Hello after abort retry" in raw2, raw2[:120])
check("换号阶段调用三次", CALLS["n"] == 3, CALLS["n"])
rows2=[]
if os.path.exists(path):
    for line in open(path,encoding="utf-8",errors="replace"):
        try: rows2.append(json.loads(line))
        except Exception: pass
row2 = rows2[-1] if rows2 else {}
switch_first_uid = CALLS["uids"][0] if CALLS["uids"] else ""
check("换号后账号不同", bool(switch_first_uid)
      and str(row2.get("account","")) != switch_first_uid
      and str(row2.get("account","")) == CALLS["uids"][-1],
      (switch_first_uid, CALLS["uids"], row2.get("account")))
check("换号阶段 auto_retry", row2.get("auto_retry") is True, row2)
print("PASS=%d FAIL=%d"%(PASS,FAIL))
sys.exit(1 if FAIL else 0)
