# -*- coding: utf-8 -*-
"""CodeArts 5xx（如 504 Backend timeout）要如实透传状态码，而不是压成 502。

钉住：
1. CodeArtsServerError 携带 http_status/account_uid/retryable；
2. upstream_failure_response 把 http_status=504 映射成 504（不是 502）；
3. 普通 CodeArtsError 仍是 502；no usable account 仍是 503。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)

import wb_codearts as C  # noqa: E402
import wb_proxy as P  # noqa: E402

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


class _Handler(object):
    def __init__(self):
        self.calls = []

    def _error(self, status, message):
        self.calls.append((status, message))
        return status, message


print("== 异常属性 ==")
exc = C.CodeArtsServerError("CodeArts 返回 HTTP 504：Backend timeout",
                            status=504, account_uid="acctX")
check("是 CodeArtsError 子类", isinstance(exc, C.CodeArtsError))
check("http_status=504", exc.http_status == 504, exc.http_status)
check("account_uid", exc.account_uid == "acctX", exc.account_uid)
check("retryable 默认 True", exc.retryable is True)

print("== 504 透传 ==")
_orig_rec = P.record_error
P.record_error = lambda *a, **k: None  # 不落 usage
try:
    h = _Handler()
    P.upstream_failure_response(h, "m", exc, t_start=0, key_id="k")
    check("回 504", h.calls and h.calls[0][0] == 504, h.calls)
    check("消息含 timeout/Backend", h.calls and "timeout" in h.calls[0][1].lower(), h.calls)

    print("== 普通错误仍 502 ==")
    h2 = _Handler()
    P.upstream_failure_response(h2, "m", C.CodeArtsError("boom"), t_start=0)
    check("回 502", h2.calls and h2.calls[0][0] == 502, h2.calls)

    print("== 无可用账号仍 503 ==")
    h3 = _Handler()
    P.upstream_failure_response(h3, "m", C.CodeArtsUnavailable("no usable account: x"), t_start=0)
    check("回 503", h3.calls and h3.calls[0][0] == 503, h3.calls)
finally:
    P.record_error = _orig_rec


print("== 81011 内容审核 -> 403 ==")
try:
    cb = C.CodeArtsContentBlocked("抱歉，我无法提供关于您提问内容的建议。",
                                  code="InferHub.ModelArts.81011.403", account_uid="acctY")
except Exception as exc:  # 兼容旧结构
    cb = exc
check("是 CodeArtsUpstreamError 子类", isinstance(cb, C.CodeArtsUpstreamError))
check("http_status=403", getattr(cb, "http_status", None) == 403, getattr(cb, "http_status", None))
check("retryable=False", getattr(cb, "retryable", None) is False)
_orig_rec2 = P.record_error
P.record_error = lambda *a, **k: None
try:
    h4 = _Handler()
    P.upstream_failure_response(h4, "m", cb, t_start=0)
    check("回 403（不是 502）", h4.calls and h4.calls[0][0] == 403, h4.calls)
finally:
    P.record_error = _orig_rec2

print("== 内嵌 81011 帧应抛 ContentBlocked ==")
import io as _io, json as _json
raw = _io.BytesIO(b"data: " + _json.dumps(
    {"error_code": "InferHub.ModelArts.81011.403",
     "error_msg": "抱歉，我无法提供关于您提问内容的建议。"}, ensure_ascii=False).encode() + b"\n\n")
class _A: uid="acctZ"; nickname="z"
class _Pl:
    def release(self,*a,**k): pass
st = C.CodeArtsStream(raw, "deepseek-v4.1-flash-1017", _A(), _Pl())
try:
    for _ in st:
        pass
    check("应抛 CodeArtsContentBlocked", False)
except C.CodeArtsContentBlocked:
    check("应抛 CodeArtsContentBlocked", True)
except Exception as exc:
    check("应抛 CodeArtsContentBlocked", False, type(exc).__name__)

print("\nPASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
