# -*- coding: utf-8 -*-
"""CodeArts 拒答取证：内嵌 error_code 的“模型拒答”要落一条脱敏诊断，且不改变控制流。

钉住三件事：
1. 像自然语言拒答的 error_msg → 捕获一条诊断（条数/角色/工具名/末条 user 脱敏预览/指纹）；
2. 技术性错误（参数非法 / 积分耗尽）不写诊断，但仍按原语义抛错；
3. 预览里的长密钥串、base64 data URL 必须被脱敏。
"""
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)

import wb_codearts as C  # noqa: E402

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


class _Acct(object):
    uid = "testacct12345678"
    nickname = "t"


class _Pool(object):
    def release(self, *a, **k):
        pass


def _stream(payload, body=None):
    raw = io.BytesIO(b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n")
    st = C.CodeArtsStream(raw, "deepseek-v4.1-flash-1017", _Acct(), _Pool())
    if body is not None:
        st._diag_body = body
    return st


def _drain(st):
    for _ in st:
        pass


captured = []
_orig = C._write_refusal_diag
C._write_refusal_diag = lambda rec: captured.append(rec)
try:
    body = {
        "messages": [
            {"role": "system", "content": "you are coder"},
            {"role": "user", "content": "用 sk-ABCDEFGHIJKLMNOPQRSTUVWX012345 调，图 "
                                        "data:image/png;base64,AAAABBBBCCCCDDDDEEEEFFFF"},
            {"role": "assistant", "content": "ok"},
            {"role": "tool", "content": "result"},
        ],
        "tools": [
            {"type": "function", "function": {"name": "read_file"}},
            {"type": "function", "function": {"name": "grep"}},
        ],
    }

    print("== 拒答帧 -> 落诊断 ==")
    try:
        _drain(_stream({"error_code": 12345,
                        "error_msg": "抱歉，我无法提供关于您提问内容的建议。"}, body))
        check("应抛 CodeArtsUpstreamError", False)
    except C.CodeArtsUpstreamError:
        check("应抛 CodeArtsUpstreamError", True)
    check("捕获一条诊断", len(captured) == 1, len(captured))
    r = captured[0] if captured else {}
    check("消息条数", r.get("msg_count") == 4, r.get("msg_count"))
    check("工具名", r.get("tool_names") == ["read_file", "grep"], r.get("tool_names"))
    check("角色分布", r.get("roles") == {"system": 1, "user": 1, "assistant": 1, "tool": 1},
          r.get("roles"))
    pv = r.get("last_user_preview", "")
    check("密钥被脱敏", "sk-ABCDEFGHIJKLMNOPQRSTUVWX012345" not in pv, pv[:40])
    check("base64 被脱敏", "data:image/png;base64,AAAA" not in pv, pv[:40])
    check("有指纹", bool(r.get("fingerprint")), r.get("fingerprint"))

    print("== 参数非法 -> 不落诊断，抛可重试的上游错误 ==")
    n = len(captured)
    try:
        _drain(_stream({"error_code": 400, "error_msg": "request param is invalid: tools"}))
        check("应抛 CodeArtsUpstreamError", False)
    except C.CodeArtsUpstreamError as exc:
        # 上游 v2.4.5 起：流中 param is invalid 归 429/UPSTREAM_STREAM_REJECTED
        check("应抛 CodeArtsUpstreamError",
              getattr(exc, "code", "") == "UPSTREAM_STREAM_REJECTED",
              getattr(exc, "code", ""))
    check("不新增诊断", len(captured) == n, len(captured) - n)

    print("== 积分耗尽 -> 不落诊断，code=CREDIT_EXHAUSTED ==")
    n = len(captured)
    try:
        _drain(_stream({"error_code": 429, "error_msg": "积分已耗尽，请充值"}))
        check("应抛含 CREDIT_EXHAUSTED", False)
    except C.CodeArtsUpstreamError as exc:
        check("应抛含 CREDIT_EXHAUSTED", getattr(exc, "code", "") == "CREDIT_EXHAUSTED",
              getattr(exc, "code", ""))
    check("不新增诊断", len(captured) == n, len(captured) - n)

    print("== 正常数据 -> 不抛错、不落诊断 ==")
    n = len(captured)
    st = _stream({"choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]}, body)
    got = b"".join(st)
    check("正常产出 chunk", b"hi" in got, got[:60])
    check("正常不落诊断", len(captured) == n, len(captured) - n)
finally:
    C._write_refusal_diag = _orig

print("\nPASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
