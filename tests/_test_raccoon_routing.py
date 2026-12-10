# -*- coding: utf-8 -*-
"""商汤小浣熊 (Raccoon) 第四出口端到端路由与管理接口集成测试。

假商汤小浣熊上游 + 真 wb_proxy handler；不碰 WorkBuddy 账号池、不碰外网。

Run with: python tests/_test_raccoon_routing.py
"""
import base64
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-raccoon-routing-")
ACCOUNTS = os.environ["ACCOUNTS_DIR"]
USAGE = os.environ["WB_PROXY_USAGE_DIR"]

import wb_pricing  # noqa: E402
import wb_proxy  # noqa: E402
import wb_raccoon as R  # noqa: E402
import wb_realm_fallback as rf  # noqa: E402
import wb_settings  # noqa: E402
from _fake_raccoon import (  # noqa: E402
    SAMPLE_PNG_B64, make_jwt, patch_raccoon_module, start_server, stop_server,
)

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


def call_raw(method, path, body=None, headers=None):
    hdrs = dict(headers or {})
    if isinstance(body, dict):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(body, bytes):
        data = body
    else:
        data = None
    req = urllib.request.Request(HUB + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", "replace"), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace"), dict(exc.headers)


def call_json(method, path, payload=None, key=None, token=None):
    hdrs = {}
    if key:
        hdrs["Authorization"] = "Bearer " + key
    if token:
        hdrs["X-Panel-Token"] = token
    st, raw, _ = call_raw(method, path, payload, hdrs)
    try:
        return st, json.loads(raw) if raw else {}
    except Exception:
        return st, {"_raw": raw}


def sse_objects(raw):
    out = []
    for line in raw.splitlines():
        if not line.startswith("data: "):
            continue
        data = line[6:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            out.append(json.loads(data))
        except Exception:
            pass
    return out


class FakePool(object):
    accounts = ()

    def get(self, uid):
        return None

    def __getattr__(self, name):
        raise AssertionError("WorkBuddy pool used: %s" % name)


srv, state, base = start_server()
restore_raccoon = patch_raccoon_module(R, base)

hub = wb_proxy.GatewayServer(("127.0.0.1", 0), wb_proxy.Handler)
threading.Thread(target=hub.serve_forever, daemon=True).start()
HUB = "http://127.0.0.1:%d" % hub.server_address[1]

try:
    wb_proxy.POOL = FakePool()
    wb_proxy.CURRENT_REALM = "intl"
    wb_proxy.API_KEY = None
    wb_settings.set_enable_anthropic_messages(ACCOUNTS, True)
    wb_settings.set_api_keys(ACCOUNTS, [{
        "key": "hub-rac-key-1234",
        "name": "rac-test",
        "realm": "raccoon",
    }])

    st_login, login_body = call_json("POST", "/panel/login", {"password": "admin"})
    check("panel login", st_login == 200 and login_body.get("token"), (st_login, login_body))
    PANEL_TOK = login_body.get("token", "")

    print("== default-off isolation ==")
    R.save_config(ACCOUNTS, {"enabled": False})
    st, realm_info = call_json("GET", "/realm", token=PANEL_TOK)
    check("disabled: /realm omits raccoon",
          st == 200 and "raccoon" not in (realm_info.get("options") or []),
          realm_info)
    st, rej = call_json("POST", "/realm", {"realm": "raccoon"}, token=PANEL_TOK)
    check("disabled: switch to raccoon rejected", st == 400, (st, rej))
    st, mod_off = call_json("GET", "/v1/models?realm=raccoon", key="hub-rac-key-1234")
    check("disabled: /v1/models?realm=raccoon blocked or empty",
          st in (400, 403, 503) or not (mod_off.get("data") or []),
          (st, mod_off))

    print("== enable & admin APIs ==")
    st, saved = call_json("POST", "/settings/save", {
        "raccoon": {"enabled": True, "images_enabled": True, "credits_auto_claim": True},
    }, token=PANEL_TOK)
    check("settings save raccoon enabled",
          st == 200 and (saved.get("raccoon") or {}).get("enabled") is True,
          (st, saved))

    st, realm_on = call_json("GET", "/realm", token=PANEL_TOK)
    check("enabled: /realm lists raccoon",
          st == 200 and "raccoon" in (realm_on.get("options") or []), realm_on)

    # 导入账号 + 管理端点
    jwt1 = make_jwt("10086", exp_offset=7200)
    st, imp = call_json("POST", "/raccoon/accounts/import", {
        "input": json.dumps({"uid": "10086", "access_token": jwt1, "refresh_token": "rt-init"}),
    }, token=PANEL_TOK)
    check("/raccoon/accounts/import ok", st == 200 and imp.get("ok"), (st, imp))

    # /auth/callback loopback (sessionless/missing-state returns 404 or 400 HTML)
    st_cb, cb_body, _ = call_raw("GET", "/auth/callback?code=ac_cb&state=missing-state")
    check("/auth/callback responds cleanly", st_cb in (200, 400, 404), (st_cb, cb_body[:120]))

    for label, method, ep, body in [
        ("GET /raccoon/overview", "GET", "/raccoon/overview", None),
        ("GET /raccoon/accounts", "GET", "/raccoon/accounts", None),
        ("GET /raccoon/desktop/scan", "GET", "/raccoon/desktop/scan", None),
        ("POST /raccoon/test", "POST", "/raccoon/test", {}),
        ("POST /raccoon/credits/refresh", "POST", "/raccoon/credits/refresh", {}),
        ("POST /raccoon/accounts/credits", "POST", "/raccoon/accounts/credits", {"uid": "10086"}),
        ("POST /raccoon/accounts/checkin", "POST", "/raccoon/accounts/checkin", {"uid": "10086"}),
        ("POST /raccoon/accounts/bind-device", "POST", "/raccoon/accounts/bind-device", {"uid": "10086"}),
        ("POST /raccoon/accounts/note", "POST", "/raccoon/accounts/note", {"uid": "10086", "note": "n1"}),
        ("POST /raccoon/accounts/disable", "POST", "/raccoon/accounts/disable", {"uid": "10086"}),
        ("POST /raccoon/accounts/enable", "POST", "/raccoon/accounts/enable", {"uid": "10086"}),
        ("POST /raccoon/accounts/set-all disable", "POST", "/raccoon/accounts/set-all", {"enabled": False, "uids": ["10086"]}),
        ("POST /raccoon/accounts/set-all enable", "POST", "/raccoon/accounts/set-all", {"enabled": True, "uids": ["10086"]}),
        ("POST /raccoon/keepalive", "POST", "/raccoon/keepalive", {}),
    ]:
        st_ep, obj_ep = call_json(method, ep, body, token=PANEL_TOK)
        check(label, st_ep == 200, (st_ep, obj_ep))

    print("== models & unified advertisement ==")
    wb_settings.set_unified_models(ACCOUNTS, {
        "unified-rac": {"raccoon": "raccoon-8c4485", "cn": "deepseek-v4.1-flash"},
    })
    wb_settings.set_unified_models_enabled(ACCOUNTS, True)
    st, mlist = call_json("GET", "/v1/models?realm=raccoon", key="hub-rac-key-1234")
    ids = {m["id"] for m in (mlist.get("data") or [])}
    check("/v1/models?realm=raccoon has catalog & unified",
          st == 200 and "raccoon-8c4485" in ids and "unified-rac" in ids,
          (st, sorted(ids)))

    print("== chat completions (stream & non-stream) ==")
    st, raw_s, _ = call_raw("POST", "/v1/chat/completions", {
        "model": "unified-rac",
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }, {"Authorization": "Bearer hub-rac-key-1234"})
    evs = sse_objects(raw_s)
    txt = "".join(
        e["choices"][0]["delta"].get("content") or ""
        for e in evs if e.get("choices") and e["choices"][0].get("delta")
    )
    check("chat stream ok", st == 200 and "我是小浣熊" in txt, (st, txt))
    check("unified model rewritten upstream",
          (state.last_body or {}).get("model") == "raccoon-8c4485", state.last_body)

    st, ns_obj = call_json("POST", "/v1/chat/completions", {
        "model": "raccoon-8c4485",
        "stream": False,
        "messages": [{"role": "user", "content": "hi"}],
    }, key="hub-rac-key-1234")
    check("chat nonstream ok",
          st == 200 and ns_obj["choices"][0]["message"]["content"] == "你好，我是小浣熊。",
          (st, ns_obj))

    print("== /v1/responses & /v1/messages ==")
    st, resp_raw, _ = call_raw("POST", "/v1/responses", {
        "model": "raccoon-8c4485",
        "input": "hello",
        "stream": False,
    }, {"Authorization": "Bearer hub-rac-key-1234"})
    check("/v1/responses ok", st == 200 and "我是小浣熊" in resp_raw, (st, resp_raw[:200]))

    st, resp_tools_raw, _ = call_raw("POST", "/v1/responses", {
        "model": "raccoon-8c4485",
        "input": "use tool",
        "stream": False,
        "tools": [
            {
                "type": "function",
                "name": "read_file",
                "description": "Read file",
                "parameters": {"type": "object", "properties": {}},
            },
            {"type": "web_search"},
        ],
    }, {"Authorization": "Bearer hub-rac-key-1234"})
    up_tools = (state.last_body or {}).get("tools") or []
    check("/v1/responses normalizes flat tools for raccoon",
          st == 200 and len(up_tools) == 1
          and isinstance(up_tools[0].get("function"), dict)
          and up_tools[0]["function"].get("name") == "read_file",
          (st, up_tools, resp_tools_raw[:200]))

    st, ant_raw, _ = call_raw("POST", "/v1/messages", {
        "model": "raccoon-8c4485",
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "hello"}],
    }, {"Authorization": "Bearer hub-rac-key-1234", "anthropic-version": "2023-06-01"})
    check("/v1/messages ok", st == 200 and "我是小浣熊" in ant_raw, (st, ant_raw[:200]))

    print("== /v1/images/generations & /v1/images/edits ==")
    st, gen_obj = call_json("POST", "/v1/images/generations", {
        "model": "raccoon-image-gen",
        "prompt": "a cute raccoon",
        "size": "1024x1024",
    }, key="hub-rac-key-1234")
    check("/v1/images/generations ok",
          st == 200 and (gen_obj.get("data") or [{}])[0].get("b64_json") == SAMPLE_PNG_B64,
          (st, gen_obj))

    boundary = "----WbRaccoonTestBoundary"
    png_bytes = base64.b64decode(SAMPLE_PNG_B64)
    mp_body = b"".join([
        ("--" + boundary + "\r\n").encode("utf-8"),
        b'Content-Disposition: form-data; name="model"\r\n\r\nraccoon-image-gen\r\n',
        ("--" + boundary + "\r\n").encode("utf-8"),
        b'Content-Disposition: form-data; name="prompt"\r\n\r\nadd sunglasses\r\n',
        ("--" + boundary + "\r\n").encode("utf-8"),
        b'Content-Disposition: form-data; name="image"; filename="in.png"\r\nContent-Type: image/png\r\n\r\n',
        png_bytes,
        b"\r\n",
        ("--" + boundary + "--\r\n").encode("utf-8"),
    ])
    st, edit_raw, _ = call_raw("POST", "/v1/images/edits", mp_body, {
        "Authorization": "Bearer hub-rac-key-1234",
        "Content-Type": "multipart/form-data; boundary=" + boundary,
    })
    check("/v1/images/edits ok",
          st == 200 and json.loads(edit_raw)["data"][0]["b64_json"] == SAMPLE_PNG_B64,
          (st, edit_raw[:200]))

    # 等 usage 异步刷盘
    time.sleep(0.3)
    st, recent = call_json("GET", "/usage/recent?realm=raccoon&limit=20", token=PANEL_TOK)
    rows = recent.get("rows") or recent.get("records") or []
    check("usage attributed to realm=raccoon",
          st == 200 and len(rows) >= 1 and all(r.get("realm") == "raccoon" for r in rows),
          (st, len(rows), rows[:2]))

    print("== pricing raccoon:unpriced & realm_fallback ==")
    wb_pricing.set_data_dir(USAGE)
    wb_pricing.set_settings_dir(ACCOUNTS)
    _doc = wb_pricing.load_pricing()
    _entry = (_doc.get("models") or {}).get("deepseek-v4.1-flash") or {}
    _pid = "selftest-deepseek-v4.1-flash"
    with open(os.path.join(USAGE, "pricing-policies.jsonl"), "w", encoding="utf-8") as _fh:
        _fh.write(json.dumps({
            "id": _pid, "model": "deepseek-v4.1-flash", "first_seen": 1.0,
            "currency": _entry.get("currency"), "unit": _entry.get("unit"),
            "or_id": _entry.get("or_id"), "flat": _entry.get("flat") or {},
        }, ensure_ascii=False) + "\n")
    with open(os.path.join(USAGE, "pricing-timeline.jsonl"), "w", encoding="utf-8") as _fh:
        _fh.write(json.dumps({"at": 1.0, "policies": {"deepseek-v4.1-flash": _pid}}, ensure_ascii=False) + "\n")

    wb_settings.set_raccoon_pricing_estimate_enabled(ACCOUNTS, False)
    row = {"model": "deepseek-v4.1-flash", "realm": "raccoon",
           "cost_policy": "raccoon:unpriced", "at": 1_795_500_000,
           "prompt_tokens": 1000, "cached_tokens": 0, "completion_tokens": 500}
    c_off = wb_pricing.cost_for_row(row, estimate=False)
    check("pricing disabled returns known=False",
          c_off["known"] is False and c_off["source"] == "raccoon:unpriced", c_off)

    wb_settings.set_raccoon_pricing_estimate_enabled(ACCOUNTS, True)
    c_on = wb_pricing.cost_for_row(row, estimate=True)
    check("pricing enabled looks up same-name policy",
          c_on["known"] is True and c_on["cny"] > 0, c_on)

    # realm_fallback: cn -> raccoon
    wb_settings.set_realm_fallback_chain(ACCOUNTS, "cn>raccoon,raccoon>cn")
    rf.reset_cache()

    def _cn_busy(*a, **kw):
        raise wb_proxy.RateLimited("cn busy")

    orig_open_fb = wb_proxy.open_upstream_with_fallback
    wb_proxy.open_upstream_with_fallback = _cn_busy
    try:
        stream_fb, acct_fb, _, served = rf.open_cross_upstream(
            {"model": "unified-rac", "stream": True,
             "messages": [{"role": "user", "content": "hi"}]},
            target_realm="cn",
        )
        stream_fb.close()
        check("realm_fallback cn -> raccoon ok", served == "raccoon", served)
    finally:
        wb_proxy.open_upstream_with_fallback = orig_open_fb

finally:
    wb_settings.set_realm_fallback_chain(ACCOUNTS, "")
    wb_settings.set_unified_models_enabled(ACCOUNTS, False)
    rf.reset_cache()
    R.invalidate_pool(ACCOUNTS)
    hub.shutdown()
    hub.server_close()
    restore_raccoon()
    stop_server(srv)

print("\nRESULT: PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
