# -*- coding: utf-8 -*-
"""测试用的假商汤小浣熊 (Raccoon) 上游服务。

模拟单进程版本用到的端点：
  - GET  /api/web/llm/v2/model_catalog
  - POST /api/web/llm/v2/chat/completions (SSE: 推理/工具/文本/usage/首帧报错/max_tokens 范围报错)
  - POST /api/web/llm/v2/images/gen
  - POST /api/web/llm/v2/images/edits (multipart/form-data)
  - POST /api/web/auth/v1/login_with_authorization_code
  - POST /api/web/auth/v1/refresh (支持 normal rotation 与 30 天 IAM 会话到顶短票)
  - GET  /api/web/auth/v1/user_info (支持 200901 IAM confirm required)
  - POST /api/web/auth/v1/iam/confirm
  - POST /api/web/auth/v1/devices_current_bind (支持 100002 已绑定响应)
  - POST /api/web/auth/v1/devices_current_heartbeat
  - GET  /api/web/points/v1/balance
  - GET  /api/web/points/v1/bills
  - POST /api/web/desktop/v1/login/points/grant
  - POST /api/web/mobile/v1/login/points/grant

文件名不以 `_test_` 开头，`tests/run_all.py` 不会把它当套件跑。
"""

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SAMPLE_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def make_jwt(sub="10086", exp_offset=7200, iss="https://xiaohuanxiong.com/auth",
             extra=None):
    """构造可供本地 JWT 解析器读取的测试 token（非真实签名）。"""
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode("utf-8"))
    payload = {
        "sub": str(sub),
        "user_id": str(sub),
        "iss": iss,
        "iat": int(time.time()),
        "exp": int(time.time()) + int(exp_offset),
    }
    if isinstance(extra, dict):
        payload.update(extra)
    body = _b64url(json.dumps(payload).encode("utf-8"))
    return header + "." + body + ".fakesig"


class FakeRaccoonState(object):
    def __init__(self):
        self.uid = "10086"
        self.nickname = "小浣熊测试号"
        self.device_state = "unbound"
        self.device_id = "dev-rac-001"
        self.available_points = 1234.5
        self.daily_points = 300.0
        self.monthly_points = 500.0
        self.reward_points = 400.0
        self.topup_points = 34.5

        self.requests = []
        self.last_headers = None
        self.last_chat_headers = None
        self.last_body = None
        self.last_raw_body = b""

        # 行为控制开关
        self.chat_text = "你好，我是小浣熊。"
        self.chat_reasoning = "先思考一下。"
        self.chat_tool_calls = None
        self.sse_first_frame_error = None  # 若设 dict，第一次 SSE 返回 HTTP 200 + 该错后自恢复
        self.max_tokens_range_once = False  # 第一次返回 max_tokens [1, 4096] 范围错后恢复
        self.chat_http_error = None         # (status, dict)
        self.oauth_refresh_cap = False      # True 时返回 < 300s 短票触发会话到顶
        self.refresh_error = None           # (status, dict)
        self.iam_confirm_required = False   # True 时第一次 /user_info 返回 200901
        self.iam_confirmed = False
        self.device_already_bound_error = False  # True 时 /devices_current_bind 返回 400 100002
        self.desktop_granted = True
        self.mobile_granted = True

        self.catalog_categories = [
            {
                "type": "旗舰模型",
                "models": [
                    {
                        "name": "raccoon-8c4485",
                        "display_name": "小浣熊旗舰",
                        "context_window": 131072,
                        "max_tokens": 8192,
                        "tags": ["thinking", "vision"],
                        "billing_multiplier": 1.0,
                        "visible": True,
                    },
                    {
                        "name": "sn-kimi-k3",
                        "display_name": "Kimi K3",
                        "context_window": 200000,
                        "max_tokens": 8192,
                        "tags": ["reasoning"],
                        "billing_multiplier": 0.5,
                        "billing_status": "limited_free",
                        "billing_status_note": "限免活动",
                        "visible": False,
                    },
                ],
            },
            {
                "type": "生图模型",
                "models": [
                    {
                        "name": "raccoon-image-gen",
                        "display_name": "小浣熊生图",
                        "context_window": 32768,
                        "max_tokens": 4096,
                        "tags": ["image"],
                        "billing_multiplier": 2.0,
                        "visible": True,
                    },
                ],
            },
        ]

        self.income_items = [
            {
                "biz_type": "daily_grant",
                "event_name": "桌面端每日积分",
                "points": 300,
                "created_at": "2026-12-09T09:00:00+08:00",
                "expire_at": int(time.time()) + 86400,
            },
            {
                "biz_type": "bonus",
                "event_name": "新人礼包",
                "points": 400,
                "created_at": "2026-12-08T10:00:00+08:00",
            },
        ]
        self.recent_items = [
            {
                "biz_type": "consume",
                "event_name": "对话消耗",
                "points": -12.5,
                "created_at": "2026-12-09T11:00:00+08:00",
            },
        ] + list(self.income_items)


def _make_handler(state):
    class Handler(BaseHTTPRequestHandler):

        def log_message(self, fmt, *args):
            pass

        def _send_json(self, status, obj):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_sse(self, events):
            chunks = []
            for ev in events:
                if ev == "[DONE]":
                    chunks.append(b"data: [DONE]\n\n")
                else:
                    chunks.append(
                        ("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n")
                        .encode("utf-8")
                    )
            body = b"".join(chunks)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            state.last_raw_body = raw
            state.last_headers = {k: v for k, v in self.headers.items()}
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                parsed = None
            state.last_body = parsed
            return raw, parsed

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            state.requests.append(("GET", self.path))
            state.last_headers = {k: v for k, v in self.headers.items()}

            if path == "/api/web/llm/v2/model_catalog":
                self._send_json(200, {
                    "code": 0,
                    "data": {"categories": state.catalog_categories},
                })
                return

            if path == "/api/web/auth/v1/user_info":
                if state.iam_confirm_required and not state.iam_confirmed:
                    self._send_json(400, {
                        "code": 200901,
                        "message": "iam_confirm required",
                    })
                    return
                uid_out = state.uid
                auth_hdr = str(self.headers.get("Authorization") or "")
                if auth_hdr.lower().startswith("bearer "):
                    tok = auth_hdr[7:].strip()
                    parts = tok.split(".")
                    if len(parts) >= 2:
                        try:
                            pad = "=" * ((4 - len(parts[1]) % 4) % 4)
                            claims = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8"))
                            sub = str(claims.get("sub") or "")
                            if sub and not sub.startswith("pu-") and not state.iam_confirm_required:
                                uid_out = sub
                        except Exception:
                            pass
                self._send_json(200, {
                    "code": 0,
                    "data": {
                        "id": uid_out,
                        "name": state.nickname,
                        "office_org_name": "测试组织",
                        "device_state": state.device_state,
                    },
                })
                return

            if path == "/api/web/points/v1/balance":
                self._send_json(200, {
                    "code": 0,
                    "data": {
                        "available_points": state.available_points,
                        "daily_points": state.daily_points,
                        "monthly_points": state.monthly_points,
                        "reward_points": state.reward_points,
                        "topup_points": state.topup_points,
                    },
                })
                return

            if path == "/api/web/points/v1/bills":
                items = (state.income_items if "type=income" in self.path
                         else state.recent_items)
                self._send_json(200, {
                    "code": 0,
                    "data": {"items": items},
                })
                return

            self._send_json(404, {"code": 404, "message": "not found"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            state.requests.append(("POST", self.path))
            raw, body = self._read_body()

            if path == "/api/web/auth/v1/login_with_authorization_code":
                code = str((body or {}).get("authorization_code") or "")
                if code == "bad_code":
                    self._send_json(400, {"code": "200035", "message": "invalid authorization code"})
                    return
                self._send_json(200, {
                    "code": 0,
                    "data": {
                        "user_id": state.uid,
                        "nickname": state.nickname,
                        "access_token": make_jwt(state.uid, exp_offset=7200),
                        "refresh_token": "rac-refresh-" + code,
                    },
                })
                return

            if path == "/api/web/auth/v1/refresh":
                if state.refresh_error:
                    st, obj = state.refresh_error
                    self._send_json(st, obj)
                    return
                exp_off = 120 if state.oauth_refresh_cap else 7200
                self._send_json(200, {
                    "code": 0,
                    "data": {
                        "access_token": make_jwt(state.uid, exp_offset=exp_off),
                        "refresh_token": "rac-refresh-rotated",
                    },
                })
                return

            if path == "/api/web/auth/v1/iam/confirm":
                state.iam_confirmed = True
                self._send_json(200, {"code": 0, "data": {"confirmed": True}})
                return

            if path == "/api/web/auth/v1/devices_current_bind":
                if state.device_already_bound_error:
                    self._send_json(400, {
                        "code": 100002,
                        "message": "device already bound mismatch",
                    })
                    return
                state.device_state = "bound"
                self._send_json(200, {
                    "code": 0,
                    "data": {"device_id": state.device_id, "bound": True},
                })
                return

            if path == "/api/web/auth/v1/devices_current_heartbeat":
                self._send_json(200, {"code": 0, "data": {"ok": True}})
                return

            if path == "/api/web/desktop/v1/login/points/grant":
                self._send_json(200, {
                    "code": 0,
                    "data": {"granted": bool(state.desktop_granted), "points": 300},
                })
                return

            if path == "/api/web/mobile/v1/login/points/grant":
                self._send_json(200, {
                    "code": 0,
                    "data": {"granted": bool(state.mobile_granted), "points": 100},
                })
                return

            if path == "/api/web/llm/v2/images/gen":
                prompt = str((body or {}).get("prompt") or "")
                fmt = str((body or {}).get("response_format") or "b64_json")
                item = ({"url": "https://cdn.xiaohuanxiong.com/fake-gen.png"}
                        if fmt == "url" else {"b64_json": SAMPLE_PNG_B64})
                item["revised_prompt"] = prompt
                self._send_json(200, {
                    "created": int(time.time()),
                    "data": [item],
                    "usage": {"total_tokens": 10},
                })
                return

            if path == "/api/web/llm/v2/images/edits":
                self._send_json(200, {
                    "created": int(time.time()),
                    "data": [{"b64_json": SAMPLE_PNG_B64}],
                })
                return

            if path == "/api/web/llm/v2/chat/completions":
                state.last_chat_headers = dict(state.last_headers or {})
                if state.chat_http_error:
                    st, obj = state.chat_http_error
                    self._send_json(st, obj)
                    return
                if state.max_tokens_range_once and int((body or {}).get("max_tokens") or 0) > 4096:
                    state.max_tokens_range_once = False
                    self._send_json(400, {
                        "error": {
                            "message": "max_tokens range must be [1, 4096]",
                            "type": "invalid_request_error",
                        },
                    })
                    return
                if state.sse_first_frame_error:
                    err = state.sse_first_frame_error
                    state.sse_first_frame_error = None
                    self._send_sse([err, "[DONE]"])
                    return

                model = (body or {}).get("model") or "raccoon-8c4485"
                if (body or {}).get("stream", True):
                    events = []
                    if state.chat_reasoning:
                        events.append({
                            "id": "chatcmpl-rac-1",
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [{"index": 0, "delta": {"reasoning_content": state.chat_reasoning}, "finish_reason": None}],
                        })
                    if state.chat_tool_calls:
                        events.append({
                            "id": "chatcmpl-rac-1",
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [{"index": 0, "delta": {"tool_calls": state.chat_tool_calls}, "finish_reason": "tool_calls"}],
                        })
                    else:
                        events.append({
                            "id": "chatcmpl-rac-1",
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [{"index": 0, "delta": {"content": state.chat_text}, "finish_reason": "stop"}],
                        })
                    events.append({
                        "id": "chatcmpl-rac-1",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
                    })
                    events.append("[DONE]")
                    self._send_sse(events)
                else:
                    self._send_json(200, {
                        "id": "chatcmpl-rac-sync",
                        "object": "chat.completion",
                        "model": model,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": state.chat_text}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
                    })
                return

            self._send_json(404, {"code": 404, "message": "not found"})

    return Handler


def start_server():
    state = FakeRaccoonState()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:%d" % srv.server_port
    return srv, state, base


def stop_server(srv):
    if srv is not None:
        srv.shutdown()
        srv.server_close()


def patch_raccoon_module(mod, base):
    """把 wb_raccoon 的上游常量改指到假服务器，并返回恢复函数。"""
    saved = (mod.ORIGIN, mod.LLM_BASE, mod.AUTH_BASE, mod.POINTS_BASE)
    mod.ORIGIN = base
    mod.LLM_BASE = base + "/api/web/llm/v2"
    mod.AUTH_BASE = base + "/api/web/auth/v1"
    mod.POINTS_BASE = base + "/api/web/points/v1"

    def restore():
        mod.ORIGIN, mod.LLM_BASE, mod.AUTH_BASE, mod.POINTS_BASE = saved

    return restore
