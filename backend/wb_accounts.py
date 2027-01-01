import re
import base64
import copy
from contextlib import contextmanager, nullcontext
import datetime
import hashlib
import http.client
import json
import math
import os
import random
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


_LOGIN_PRODUCT_TLS = threading.local()
import zlib
from wb_fingerprint import derive_id, generate_request_id, session_id
import wb_pool_scope
import wb_activity
import wb_atrest
import wb_catalog
import wb_credit_cost
import wb_identity
import wb_settings
import wb_socks5
import wb_tiers
import wb_time
import wb_upstream_pool
import wb_webagent
import wb_webprompts

# ---------------------------------------------------------------------------
# 网页版通道（issue #75 / #59 / #90）
#
# 网页版 app 的「对话」不是 chat/completions，而是 console/as 下的 agent 会话。
# 这条链路只用 Authorization: Bearer <accessToken> 与 X-User-Id 两个凭据头，
# 没有桌面端的 X-IDE-* 指纹，所以网关手里同一份账号凭据可以直接用。
#
# 关键的一步（issue #90 实测）：建会话只是**排队**。agent 要等客户端接上这条
# 会话的沙箱（GET .../{id}/session 返回的 link + token）并请求这一轮才会跑，
# 否则会话永远停在 CREATING、没有任何输出，也就不算一次有效对话。网页端的顺序
# 是 建会话 → 取 session → ACP over HTTP+SSE 的 initialize / session/load /
# session/prompt（实现见 wb_webagent）。
#
# 每日活跃奖励认的是「跑完的 agent 会话」：桌面身分发 chat/completions 不计数
# （issue #75、#59 实测），只建会话不接沙箱同样不计数（#90 实测）。因此国际版
# 打卡在桌面端对话之外，再走一次这条网页通道，并且把它跑到 completed。
# ---------------------------------------------------------------------------
WEB_ORIGIN = "https://www.workbuddy.ai"
WEB_ORIGIN_CN = "https://www.workbuddy.cn"
WEB_CONVERSATIONS_URL = WEB_ORIGIN + "/console/as/conversations/"
PROFILE_PATH = "/console/account"
WEB_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0")
DAILY_CHAT_MODEL = "deepseek-v4.1-flash"
#: 上游以 ``free`` 命名、但可能缺席定价目录的已确认零成本模型基线；
#: 由 ``wb_proxy.free_models_by_realm()`` 在目录未标非零价格时纳入免费名单，
#: 任意 ``*free`` 名称不行。账号层本身只认 ``self.free_models``，保证目录
#: 显式标价收费时能按区域回收免费豁免。
CONFIRMED_FREE_MODEL_IDS = frozenset({"hy4flash-free", "hy4free"})
DAILY_CHAT_WEB_PROMPT = "Hi"
#: 网页通道一轮最多等多久（秒）。实测一次「Hi」十几秒就跑完，留足余量。
#: 没配 settings 的账号（如单测里手工构造的）用它兜底。
WEB_TURN_TIMEOUT = int(os.environ.get("WB_WEB_TURN_TIMEOUT") or "120")
#: 网页通道至少跑几轮：第二轮留给「会话只是慢」（状态=working），一轮没跑完
#: 不代表坏了。候选序列更长时按候选数量走（每个候选一轮）。
WEB_MIN_ROUNDS = 2
#: 兼容旧调用方：早期版本用它当「总尝试次数」。现在轮数由候选序列推出。
WEB_TURN_ATTEMPTS = 3
#: 单账号总预算（秒）的默认值；0 = 不限制。与 wb_settings 同值：没配 settings
#: 的账号（单测里手工构造的）按它走。
WEB_BUDGET_DEFAULT = 600
#: 剩余预算低于这个值就不再开新的一轮：一轮至少要能等到会话真的跑起来。
WEB_BUDGET_MIN_ROUND = 30
#: 还没跑到 turn 就失败（建会话 5xx、取沙箱失败）时的退避基数（秒）。
#: 那几轮只花掉几百毫秒、不消耗任何等待预算，背靠背重试等于把全部尝试挤进
#: 同一个上游故障窗口（issue #558：8 个账号 × 6 次尝试全落进约 100 秒的抖动）。
#: 设 0 关闭退避，恢复旧行为。
WEB_RETRY_BACKOFF = float(os.environ.get("WB_WEB_RETRY_BACKOFF") or "5")
#: 单次退避上限（秒）：指数增长到它就封顶，避免把整批巡检拖太久。
WEB_RETRY_BACKOFF_MAX = float(os.environ.get("WB_WEB_RETRY_BACKOFF_MAX") or "30")


def web_retry_backoff(round_index, base=None, cap=None):
    """第 round_index 轮（从 0 起）失败后要等多久，秒；0 表示不退避。

    base 默认取 WB_RETRY_BACKOFF（设置页可改，见 wb_settings.
    daily_chat_web_retry_backoff）；cap 默认取 WB_RETRY_BACKOFF_MAX，但不会小于
    base —— 否则操作者把基数调大后会被一个更小的上限悄悄压回去。
    """
    base = WEB_RETRY_BACKOFF if base is None else base
    cap = WEB_RETRY_BACKOFF_MAX if cap is None else cap
    if base <= 0:
        return 0.0
    return min(base * (2 ** round_index), max(cap, base))
#: 上游对单个账号同时存在的「活跃会话」（status=working）有硬上限，超过就拒绝
#: 建会话：HTTP 429 / code 10105 "you have reached the maximum number of active
#: conversations(10)"。每条会话跑完必须收尾，否则每天漏一条，十天后这个账号
#: 就再也建不出会话（面板上表现为「每日活跃打卡」全部失败）。
WEB_CONVERSATION_ACTIVE_LIMIT = 10
#: 撞到上限时自动停掉的旧会话条数上限之外保留的活跃条数。留一点余量，别把用户
#: 正在网页端使用的会话也停掉。
WEB_CONVERSATION_PRUNE_KEEP = 8
#: 上游把「还在跑」的会话记成这些状态；只有它们占活跃名额。
WEB_CONVERSATION_ACTIVE_STATUSES = ("working", "creating", "pending")
#: 本进程记着的「已建未收尾」网页会话，超过这个时长就当跑过头了，由别的线程代收尾。
#: 取值是单轮上限的两倍——正常一轮最多 turn_cap 秒，翻倍后仍没注销就一定是卡住了。
WEB_LIVE_STALE_FACTOR = 2
#: 清扫「上一个进程留下的活跃会话」时只动创建超过这么久的：一轮最多几分钟，
#: 半小时还没结束的一定不是正在跑的本轮（也避免误杀另一个网关实例正在跑的会话）。
WEB_ORPHAN_SWEEP_SECONDS = 1800
#: 登记表里的条目最多留这么久。正常路径会注销，只有卡死的才会留到现在；万一某个
#: 部署根本不跑调度器（没人调 reclaim），注册新条目时按这个年龄把老条目丢掉，
#: 保证这张表不会无限长。
WEB_LIVE_REGISTRY_TTL = 24 * 3600
#: 登记表的硬上限（条）。TTL 之外的兜底：病态情况下也不会堆到几十万条。
WEB_LIVE_REGISTRY_MAX = 128


#: 本进程里「已经建出来、还没收尾」的网页会话：(uid, 会话 id) -> 登记信息。
#:
#: 正常路径靠 _daily_chat_web_once 的 finally 注销；但 finally 只有在那一轮**能
#: 返回**时才跑得掉。getaddrinfo 不吃 socket 超时，服务端也可以一点一点滴数据，
#: 于是存在「线程卡在 socket 上、永远走不到 finally」的窗口——那条会话就会一直
#: 占着上游的活跃名额，直到进程重启。这张表让**别的线程**能在超时之后替它收尾：
#: 收尾不能依赖那个卡住的线程本身。
_WEB_LIVE = {}
_WEB_LIVE_LOCK = threading.Lock()


def web_live_register(uid, conversation, model=""):
    """记下一条刚建出来、还没收尾的网页会话（供别的线程代收尾）。"""
    if not uid or not conversation:
        return
    now = time.time()
    with _WEB_LIVE_LOCK:
        # 这张表不能无限长：正常路径会注销，卡死的条目按年龄和条数兜底清掉。
        for key, item in list(_WEB_LIVE.items()):
            if now - item.get("started", 0) > WEB_LIVE_REGISTRY_TTL:
                _WEB_LIVE.pop(key, None)
        while len(_WEB_LIVE) >= WEB_LIVE_REGISTRY_MAX:
            oldest = min(_WEB_LIVE, key=lambda k: _WEB_LIVE[k].get("started", 0))
            _WEB_LIVE.pop(oldest, None)
        _WEB_LIVE[(str(uid), str(conversation))] = {
            "uid": str(uid), "conversation": str(conversation),
            "model": model or "", "started": now,
        }


def web_live_unregister(uid, conversation):
    """这条会话已经收尾了，从登记表里去掉。"""
    with _WEB_LIVE_LOCK:
        _WEB_LIVE.pop((str(uid), str(conversation)), None)


def web_live_snapshot(uid=None, min_age=0.0):
    """还记着的未收尾会话；给了 uid 只看这个账号，min_age 只挑跑过头的。"""
    now = time.time()
    with _WEB_LIVE_LOCK:
        items = [dict(item) for item in _WEB_LIVE.values()]
    out = []
    for item in items:
        if uid and item["uid"] != str(uid):
            continue
        if min_age and now - item["started"] < min_age:
            continue
        out.append(item)
    return out



class TLSVerifyError(RuntimeError):
    """The upstream certificate chain is not trusted by this process."""


TLS_VERIFY_HINT = (
    "TLS 证书校验失败：上游证书链里有本机不信任的证书。常见于公司代理、"
    "Clash/Surge 等 HTTPS 解密，或 macOS 上 Python 没读到系统钥匙串里的根证书。"
    "把签发该证书的根证书导出为 PEM，设置环境变量 "
    "WB_CA_BUNDLE=/path/to/ca.pem 后重启网关；也可以设置 SSL_CERT_FILE。"
)


def is_tls_verify_error(exc):
    """True for certificate/hostname verification failures.

    These are configuration errors, not transient network faults: retrying the
    same request produces the same result and hides the real cause behind a
    502. The check looks at URLError.reason as well, because urllib wraps the
    original SSLCertVerificationError there.
    """
    reason = getattr(exc, "reason", None)
    text = "%s %s %s" % (type(exc).__name__, exc, "" if reason is None else reason)
    lower = text.lower()
    return any(marker in lower for marker in (
        "certificate_verify_failed",
        "certificate verify failed",
        "self-signed certificate",
        "self signed certificate",
        "unable to get local issuer certificate",
        "unable to get issuer certificate",
        "certificate has expired",
        "hostname mismatch",
    ))


def tls_verify_hint(exc=None):
    if exc is None:
        return TLS_VERIFY_HINT
    return "%s 原始错误：%s" % (TLS_VERIFY_HINT, exc)


def is_tls_verify_text(text):
    """True when an already-stringified error carries a certificate failure.

    wb_webagent.run_turn 把 live 的异常折成「<类型>: <消息>」文本，调用方拿不到
    异常对象，所以 is_tls_verify_error 够不着它。标记表是同一份，只是换成判
    字符串：网页通道沙箱入口证书挂掉（#645）走的正是这条路径。
    """
    if not text:
        return False
    return is_tls_verify_error(TLSVerifyError(str(text)))


def _retryable(exc):
    """Transient network faults worth another attempt (TLS resets, timeouts, 5xx)."""
    if is_tls_verify_error(exc):
        return False
    if isinstance(exc, ssl.SSLError):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    if isinstance(exc, urllib.error.URLError):
        return True
    if isinstance(exc, (TimeoutError, ConnectionResetError, ConnectionAbortedError, OSError)):
        return True
    return False


def web_origin_for(realm):
    """Web-console origin per realm (CN vs international)."""
    return WEB_ORIGIN_CN if str(realm or "").lower() == "cn" else WEB_ORIGIN


def _plugin_account_dict(payload):
    """Best-effort unwrap of /v2/plugin/account response shapes."""
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("account", "user", "profile", "userInfo", "accountInfo"):
            nested = data.get(key)
            if isinstance(nested, dict):
                return nested
        return data
    if isinstance(payload.get("account"), dict):
        return payload["account"]
    return payload


def _plugin_account_view(info):
    """Only identity fields; never expose credentials or unrelated PII."""
    if not isinstance(info, dict):
        return {}
    def pick(*keys):
        for key in keys:
            value = info.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()
        return ""
    return {
        "uid": pick("uid", "userId", "user_id", "accountUid", "account_uid"),
        "nickname": pick("nickname", "nickName", "name", "displayName"),
        "enterpriseId": pick("enterpriseId", "enterprise_id", "tenantId"),
        "departmentFullName": pick("departmentFullName", "department", "departmentName"),
        "oneidAccountId": pick("oneidAccountId", "oneid_account_id"),
        "idp": pick("idp", "idpName"),
    }


def fetch_upstream_account(account, timeout=15):
    """Query /v2/plugin/account and validate its uid against the local account."""
    cfg = get_realm_config(getattr(account, "realm", "cn"))
    headers = dict(account.headers(purpose="billing"))
    payload = http_json(
        cfg["chat_upstream"] + PLUGIN_ACCOUNT_PATH,
        method="GET", headers=headers, timeout=timeout, retries=1,
        proxy=getattr(account, "proxy", ""),
    )
    code = payload.get("code") if isinstance(payload, dict) else None
    info = _plugin_account_view(_plugin_account_dict(payload))
    upstream_uid = info.get("uid") or ""
    ok = code in (0, None, "0")
    return {
        "ok": bool(ok and upstream_uid),
        "uid": getattr(account, "uid", ""),
        "upstreamUid": upstream_uid,
        "matches": bool(upstream_uid and upstream_uid == getattr(account, "uid", "")),
        "nickname": info.get("nickname") or "",
        "enterpriseId": info.get("enterpriseId") or "",
        "departmentFullName": info.get("departmentFullName") or "",
        "oneidAccountId": info.get("oneidAccountId") or "",
        "idp": info.get("idp") or "",
        "error": "" if ok else "upstream code %s: %s" % (code, payload.get("msg") if isinstance(payload, dict) else ""),
    }


def fetch_upstream_accounts(account, timeout=15):
    """Query /v2/plugin/accounts and return sanitized identity rows."""
    cfg = get_realm_config(getattr(account, "realm", "cn"))
    headers = dict(account.headers(purpose="billing"))
    payload = http_json(
        cfg["chat_upstream"] + PLUGIN_ACCOUNTS_PATH,
        method="GET", headers=headers, timeout=timeout, retries=1,
        proxy=getattr(account, "proxy", ""),
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        for key in ("accounts", "list", "items", "rows"):
            if isinstance(data.get(key), list):
                rows = data[key]
                break
    elif isinstance(payload, dict) and isinstance(payload.get("accounts"), list):
        rows = payload["accounts"]
    out = []
    for row in rows:
        view = _plugin_account_view(_plugin_account_dict(row) if isinstance(row, dict) else {})
        if view.get("uid") or view.get("nickname"):
            out.append(view)
    return {
        "ok": bool(payload.get("code") in (0, None, "0") if isinstance(payload, dict) else False),
        "uid": getattr(account, "uid", ""),
        "accounts": out,
        "present": any(row.get("uid") == getattr(account, "uid", "") for row in out),
    }


def fetch_account_profile(account, timeout=15):
    """Web-console account profile -> (uid, nickname), nothing else.

    The endpoint also returns phoneNumber and other personal fields; this
    function parses only uid and nickname, so sensitive values never enter
    logs, responses or storage. A uid mismatch against the credential raises
    (wrong-account guard).
    """
    origin = web_origin_for(getattr(account, "realm", ""))
    req = urllib.request.Request(
        origin + PROFILE_PATH, method="GET",
        headers={
            "Authorization": "Bearer " + str(account.access_token or ""),
            "Accept": "application/json, text/plain, */*",
            "x-client-platform": "web",
            "Origin": WEB_ORIGIN_CN,
            "Referer": WEB_ORIGIN_CN + "/profile/account-settings",
            "User-Agent": WEB_USER_AGENT,
        },
    )
    with urlopen(req, timeout=timeout, proxy=getattr(account, "proxy", "")) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("profile response is not an object")
    # The console endpoint used to return uid/nickname at the top level and
    # now wraps the profile in {"code": 0, "data": {...}}. Accept both shapes.
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    uid = str(payload.get("uid") or "")
    if uid and account.uid and uid != account.uid:
        raise RuntimeError("profile uid mismatch")
    nickname = payload.get("nickname")
    return uid, nickname.strip() if isinstance(nickname, str) else ""


_OPENER_CACHE = {}
_OPENER_LOCK = threading.Lock()
_ACCOUNT_PATH_LOCKS = {}
_ACCOUNT_PATH_LOCKS_GUARD = threading.Lock()


def _account_path_lock(directory, uid):
    """Shared per-(directory, uid) lock for Account.save/add/remove.

    A retired Account instance may still be referenced by a background
    credits/checkin thread after the same uid was re-logged in or deleted.
    Serialising by file identity keeps an old write from clobbering the new
    file or resurrecting the deleted one.
    """
    key = (os.path.abspath(str(directory or "")), str(uid or ""))
    with _ACCOUNT_PATH_LOCKS_GUARD:
        lock = _ACCOUNT_PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ACCOUNT_PATH_LOCKS[key] = lock
        return lock


def opener_for_proxy(proxy):
    """Build (and cache) a urllib opener bound to one outbound proxy.

    Empty/blank means "direct", signalled by None so callers can fall back to
    the process default opener. One opener per account keeps each account's
    traffic pinned to its own exit IP instead of sharing a rotating pool.
    """
    proxy = str(proxy or "").strip()
    if not proxy:
        return None
    with _OPENER_LOCK:
        opener = _OPENER_CACHE.get(proxy)
        if opener is None:
            ctx = (wb_upstream_pool.shared_ssl_context()
                   if wb_socks5.is_socks5_proxy(proxy) else None)
            opener = wb_socks5.build_opener(proxy, context=ctx)
            _OPENER_CACHE[proxy] = opener
        return opener


class _NoRefreshRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _RefreshHTTPSHandler(urllib.request.HTTPSHandler):
    """Expose handshake failures on the non-pooled and SOCKS paths too."""

    def __init__(self, socks=None):
        super().__init__(context=wb_upstream_pool.shared_ssl_context() if socks else None)
        self.socks = socks

    def https_open(self, req):
        base = wb_socks5.Socks5HTTPSConnection if self.socks else http.client.HTTPSConnection

        class Connection(base):
            def connect(self):
                try:
                    super().connect()
                except OSError as exc:
                    raise wb_upstream_pool.RefreshNotSent(exc) from exc

        options = {"proxy_info": self.socks} if self.socks else {}
        return self.do_open(Connection, req, context=self._context, **options)


class _RefreshUncertain(Exception):
    """The server may have rotated the credential before the reply was lost."""


def _refresh_before_send(exc):
    # urllib without the pool does not report the stage of a generic timeout.
    # Only a DNS failure or refused connection is unambiguous on that path.
    return (isinstance(exc, wb_upstream_pool.RefreshNotSent)
            or isinstance(getattr(exc, "reason", exc), (socket.gaierror, ConnectionRefusedError,
                                                        wb_upstream_pool.RefreshNotSent)))


def urlopen(req, timeout=30, proxy="", single_connection=False):
    """urlopen honouring an optional per-account proxy, over a keep-alive pool.

    urllib 的 AbstractHTTPHandler.do_open 会写死 Connection: close，每个请求都得
    重新 TCP+TLS 握手（真机实测 118.0ms，是请求路径上最大的一笔开销）。默认改走
    wb_upstream_pool：按（目标, 代理串, 凭据摘要）分池复用连接——不同账号不共用
    同一条 TCP/TLS 连接，同一账号仍复用。不能逐字节对齐 urllib 语义的请求（非
    http(s) 目标、非 HTTP 代理、需要跟随的 3xx 重定向）由 PoolBypass 回退到下面
    这条原来的路，行为与改动前一致；WB_UPSTREAM_KEEPALIVE=0 时整条路径都与改动
    前相同。

    头名保真：调用方若把有序 [(name, value)] 挂在 req.wb_exact_headers 上，
    池路径会原样发这些头名（见 wb_proxy.open_upstream）；没挂的请求（billing /
    登录 / 签到等）走原来的 .title() 路径，行为不变。
    """
    target_is_https = str(req.full_url).lower().startswith("https://")
    bridge_required = (target_is_https
                       and wb_upstream_pool.tls_bridge_required())
    if bridge_required and not wb_upstream_pool.enabled():
        raise wb_upstream_pool.TlsBridgeUnavailable(
            "keepalive_disabled", "TLS bridge requires WB_UPSTREAM_KEEPALIVE to be enabled")
    if wb_upstream_pool.enabled():
        try:
            if single_connection:
                return wb_upstream_pool.urlopen(
                    req, timeout=timeout, proxy=proxy, single_connection=True)
            return wb_upstream_pool.urlopen(req, timeout=timeout, proxy=proxy)
        except wb_upstream_pool.PoolBypass as exc:
            if bridge_required:
                raise wb_upstream_pool.TlsBridgeUnavailable(
                    "unsupported_proxy", "TLS bridge cannot handle this proxy or redirect") from None
            wb_upstream_pool.record_python_fallback(
                getattr(exc, "reason", "proxy_unsupported"))
    elif target_is_https:
        # The bridge currently rides on the keep-alive path. Keep the fallback
        # visible instead of silently presenting urllib as the selected route.
        wb_upstream_pool.record_python_fallback("keepalive_disabled")
    if req.has_header("X-refresh-token"):
        # Never forward the refresh header to a redirect target. Preserve the
        # default system proxy behaviour and the existing SOCKS TLS context.
        socks = wb_socks5.parse_socks5_url(proxy) if proxy else None
        handlers = [_NoRefreshRedirect(), _RefreshHTTPSHandler(socks)]
        if socks:
            handlers.append(wb_socks5.Socks5HTTPHandler(socks))
        if proxy:
            handlers.append(urllib.request.ProxyHandler({} if socks else {"http": proxy, "https": proxy}))
        opener = urllib.request.build_opener(*handlers)
        return opener.open(req, timeout=timeout)
    opener = opener_for_proxy(proxy)
    if opener is None:
        return urllib.request.urlopen(req, timeout=timeout)
    return opener.open(req, timeout=timeout)


def http_json(url, data=None, method=None, headers=None, timeout=30,
              retries=3, backoff=1.0, log=None, proxy=""):
    """urlopen + json decode with retries.

    Chinese networks and CDN edges routinely drop a TLS handshake with
    "SSL: UNEXPECTED_EOF_WHILE_READING"; a single retry almost always
    succeeds. A rotating credential may only retry a proven pre-send fault.
    """
    attempts = max(1, int(retries or 1))
    last = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            url,
            data=data,
            method=method or ("POST" if data is not None else "GET"),
            headers=headers or {},
        )
        received = False
        try:
            with urlopen(req, timeout=timeout, proxy=proxy) as resp:
                received = True
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last = exc
            if req.has_header("X-refresh-token"):
                if is_tls_verify_error(exc) or isinstance(exc, wb_upstream_pool.TlsBridgeUnavailable):
                    break
                if received or not _refresh_before_send(exc):
                    if isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500:
                        break
                    if isinstance(exc, urllib.error.HTTPError):
                        exc.close()
                    raise _RefreshUncertain("refresh result unknown") from exc
            if attempt >= attempts or not _retryable(exc):
                break
            if log:
                log("network retry %d/%d after %s" % (attempt, attempts, exc))
            time.sleep(backoff * attempt)
    if last is not None and is_tls_verify_error(last):
        raise TLSVerifyError(tls_verify_hint(last)) from last
    raise last

REALM_CONFIGS = {
    "intl": {
        "name": "国际版 (Global)",
        "chat_upstream": "https://www.workbuddy.ai",
        "billing_upstream": "https://www.workbuddy.ai",
        "origin": "https://www.workbuddy.ai",
        "domain": "www.workbuddy.ai",
        # 5.8.4 实测（2026-10-16 抓包）：桌面端 UA 是三段式，末段是客户端内置
        # CLI 的版本；取值与 wb_identity.DESKTOP_UA_INTL 保持同一来源。
        "chat_ua": wb_identity.DESKTOP_UA_INTL,
        "billing_ua": "WorkBuddy/%s" % wb_identity.DESKTOP_VERSION_INTL,
        "info_filename": "workbuddy-desktop-ai.info",
        "cache_dir_name": ".workbuddy-ai",
        # WorkBuddy AI 自 2026-12-10 起也开放每日签到（Free 25 积分/天），
        # 与国内版同一入口 /v2/billing/meter/daily-checkin，仅域名不同。
        "has_checkin": True,
    },
    "cn": {
        "name": "国内版 (China)",
        # 默认 https://copilot.tencent.com；WB_CN_CHAT_UPSTREAM 可覆盖（见 wb_identity.CN_CHAT_BASE）。
        # domain 不随之改：它是 X-Domain 的兜底值，请求优先用账号自己的 domain。
        "chat_upstream": wb_identity.CN_CHAT_BASE,
        "billing_upstream": "https://www.codebuddy.cn",
        "origin": "https://www.codebuddy.cn",
        "domain": "copilot.tencent.com",
        # 国内版没有对应抓包，取值维持原样，但同样从 wb_identity 取，
        # 免得两处各写一份（国际版 5.8.4 对齐时就漏改过 intl 那一份）。
        "chat_ua": wb_identity.DESKTOP_UA_CN,
        "billing_ua": "WorkBuddy/%s" % wb_identity.DESKTOP_VERSION_CN,
        "info_filename": "workbuddy-desktop.info",
        "cache_dir_name": ".workbuddy",
        "has_checkin": True,
    },
}

AUTH_STATE_PATH = "/v2/plugin/auth/state"
DEVICE_AUTH_CODE_PATH = "/v2/plugin/device/auth/code"
AUTH_TOKEN_PATH = "/v2/plugin/auth/token"
LOGIN_ACCOUNT_PATH = "/v2/plugin/login/account"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"
PLUGIN_ACCOUNT_PATH = "/v2/plugin/account"
PLUGIN_ACCOUNTS_PATH = "/v2/plugin/accounts"
AUTH_SESSIONS_REPORT_PATH = "/v2/plugin/auth/sessions/report"
AUTH_SESSIONS_HEARTBEAT_PATH = "/v2/plugin/auth/sessions/heartbeat"
SESSION_HEARTBEAT_MIN_SERVER_SEC = 10
SESSION_HEARTBEAT_MAX_SERVER_SEC = 3600
SESSION_HEARTBEAT_UNSUPPORTED_BACKOFF_SEC = 1800
SESSION_HEARTBEAT_TRANSIENT_BASE_SEC = 30
SESSION_HEARTBEAT_TRANSIENT_MAX_SEC = 300
SESSION_DEVICE_NAME_DEFAULT = "WorkBuddy-Desktop"


def device_report_headers(device_id, device_name=SESSION_DEVICE_NAME_DEFAULT):
    """Official desktop device-report headers (auth/state, sessions/report)."""
    clean_id = sanitize_header_value(str(device_id or "").strip())
    if not clean_id:
        return {}
    headers = {
        "X-Device-Id": clean_id,
        "X-Channel-Device-Id": clean_id,
    }
    raw_name = str(device_name or "").strip()[:64]
    if raw_name:
        headers["X-Device-Name"] = urllib.parse.quote(raw_name, safe="")
    return headers
CHECKIN_PATH = "/v2/billing/meter/daily-checkin"
GET_RESOURCE_PATH = "/v2/billing/meter/get-user-resource"
RESOURCE_SUMMARY_PATH = "/billing/meter/get-user-resource-summary"
RESOURCE_FREE_PACKAGES_PATH = "/billing/meter/get-user-resource-free-packages"
RESOURCE_PAID_PACKAGES_PATH = "/billing/meter/get-user-resource-paid-packages"
CHECKIN_STATUS_PATH = "/v2/billing/meter/checkin-activity-status"
ENTERPRISE_USAGE_PATH = "/billing/meter/get-enterprise-user-usage"
#: 静态 API Key 上企业用量走 /v2 前缀（实测）：不带 /v2 的同一路径被 APISIX
#: 直接回 401 的 HTML 页，带 /v2 才进业务层。OAuth 账号维持原路径不动——
#: 那一条已经在生产跑着，没有理由陪着改。
ENTERPRISE_USAGE_PATH_V2 = "/v2/billing/meter/get-enterprise-user-usage"

#: 静态 API Key 的前缀。CodeBuddy 平台签发的 key 形如 ck_<id>.<secret>；
#: pt_ 是同一套签发体系里见过的另一种前缀。这类凭证不是 JWT：不能刷新、
#: 没有过期时间、也没有登录账号的个人身份，额度走企业口径端点。
API_KEY_PREFIXES = ("ck_", "pt_")

#: 静态 API Key 账号的 source 标记。与 OAuth / cockpit / import / desktop-app
#: 并列，落盘可读，导出导入照常携带。
SOURCE_API_KEY = "api-key"


def api_key_id(token):
    """从 ck_<id>.<secret> 里取 <id> 段（剥前缀、截到首个点之前）。

    只保留 [A-Za-z0-9_-]：这个值会拼进凭证文件名，净化是路径穿越的防线。
    """
    text = str(token or "")
    for prefix in API_KEY_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if "." in text:
        text = text.split(".", 1)[0]
    return re.sub(r"[^A-Za-z0-9_-]", "", text)


def is_api_key_token(token):
    """该凭证是不是静态 API Key（ck_/pt_ 前缀）。

    判据只有前缀：静态 Key 没有本地可校验的签名，唯一可靠的验证是拿它打一次
    上游（见 Account.probe_api_key）。
    """
    return str(token or "").startswith(API_KEY_PREFIXES)

#: 账号档位（付费 / 免费）的有效期。计费摘要里的 `IsPaidUser` 只在真正
#: 刷新时读一次，一天一次足够：档位不会分钟级变化，而这是国际版唯一一次
#: 额外的计费请求（国内版的详细积分路径本来就在打同一个接口，见 #505）。
TIER_TTL_SECONDS = 24 * 3600.0

LOGIN_PENDING = 11217
LOGIN_TTL_SECONDS = 600
_LOGIN_WINDOW_LOCK = threading.Lock()
_LOGIN_UID_ATTEMPTS = {}
_LOGIN_POOL_ATTEMPTS = []


def reset_login_rate_window():
    with _LOGIN_WINDOW_LOCK:
        _LOGIN_UID_ATTEMPTS.clear()
        _LOGIN_POOL_ATTEMPTS.clear()


def _check_login_rate_limit(relogin_uid, force=False):
    now = time.time()
    uid = str(relogin_uid or "").strip()
    try:
        pool_max = max(1, int(os.environ.get("WB_LOGIN_POOL_MAX_PER_MIN") or 8))
    except (TypeError, ValueError):
        pool_max = 8
    with _LOGIN_WINDOW_LOCK:
        pool_recent = [ts for ts in _LOGIN_POOL_ATTEMPTS if now - ts <= 60.0]
        _LOGIN_POOL_ATTEMPTS[:] = pool_recent
        if len(pool_recent) >= pool_max:
            raise RuntimeError(
                "全池 60 秒内登录请求过于频繁（%d 次），请等待 1 分钟后再试以避免触发风控"
                % len(pool_recent))
        if uid:
            uid_recent = [ts for ts in _LOGIN_UID_ATTEMPTS.get(uid, []) if now - ts <= 1800.0]
            _LOGIN_UID_ATTEMPTS[uid] = uid_recent
            if len(uid_recent) >= 3 and not force:
                raise RuntimeError(
                    "同一账号 30 分钟内已发起 %d 次登录，连续重登超过 3 次易触发 11140 风控；如需强制继续请传 force=True"
                    % len(uid_recent))


def _record_login_attempt(relogin_uid):
    now = time.time()
    uid = str(relogin_uid or "").strip()
    with _LOGIN_WINDOW_LOCK:
        _LOGIN_POOL_ATTEMPTS.append(now)
        if uid:
            _LOGIN_UID_ATTEMPTS.setdefault(uid, []).append(now)
# proxySlot value asking start_login to pick a random free proxy slot.
LOGIN_SLOT_AUTO = "auto"


class LoginProxySlotError(ValueError):
    """The proxy slot asked for by a login does not exist or is disabled."""


class ProxySlotFullError(ValueError):
    """Raised when binding or enabling an account would exceed a slot cap."""

    def __init__(self, slot_id, bound, max_accounts):
        self.slot_id = str(slot_id or "")
        self.bound = int(bound)
        self.max_accounts = int(max_accounts)
        super(ProxySlotFullError, self).__init__(
            "proxy slot %s is full (%d/%d enabled accounts)"
            % (self.slot_id, self.bound, self.max_accounts)
        )


USER_AGENT = REALM_CONFIGS['intl']['chat_ua']

#: 签到文案判据。10001 在本仓库**不是**「签到成功」专属码：活动补偿的
#: 「每人限领一次，您已领取过」与 content rejected 都用它，上游还会在
#: code=0 下回「签到失败，已签到天数不足 7 天」。原先 `code == 0 or
#: code == 10001` 一律当成功，把「请求处理中，请勿重复操作」这种明确没签成
#: 的回执也记成了成功（实测一轮 27 个账号里 4 条，当天真签成 8 个）。
CHECKIN_PENDING_HINTS = ("处理中", "请勿重复操作", "系统繁忙", "稍后再试")
CHECKIN_ALREADY_HINTS = ("已签到",)
CHECKIN_FAILURE_HINTS = ("失败",)
CHECKIN_SECURITY_BLOCK_HINTS = (
    "blocked for security reasons",
    "security reasons",
    "安全验证",
    "安全拦截",
    "风控",
    "请完成验证",
)


#: 非吊销刷新失败指数退避阶梯（秒）：1/2/4/8/16 分钟（对齐 free-llm-router PR #7）
REFRESH_UNSURE_BACKOFF_STEPS = (60, 120, 240, 480, 960)
REFRESH_UNSURE_SAME_LIMIT = 6
REFRESH_UNSURE_TOTAL_LIMIT = 12


def is_checkin_security_block(text):
    low = str(text or "").lower()
    return any(k in low for k in CHECKIN_SECURITY_BLOCK_HINTS)


def next_beijing_midnight_epoch(now=None):
    ts = time.time() if now is None else float(now)
    dt = datetime.datetime.fromtimestamp(ts, tz=_CN_TZ)
    nxt = datetime.datetime(dt.year, dt.month, dt.day, tzinfo=_CN_TZ) + datetime.timedelta(days=1)
    return nxt.timestamp()


def refresh_unsure_backoff_seconds(streak):
    idx = max(0, min(len(REFRESH_UNSURE_BACKOFF_STEPS) - 1, int(streak or 1) - 1))
    return float(REFRESH_UNSURE_BACKOFF_STEPS[idx])


def checkin_state(code, msg):
    """把签到回执归成 checked / already / pending / failed。

    只有 checked / already 能写 last_checkin：写早了（旧实现拿到 HTTP 200 就
    先写盘）会让当天 can_checkin() 恒为 False，这次失败被永久放弃，9 点与
    21 点两轮再也不会重试，面板还显示「今日已领」。

    判定顺序有讲究，不能按 code 分支各判各的：上游重复签到回的是
    `code=0, msg=今天已签到，请明天再来`（生产实测 1288 条签到记录里 250 条
    都是它），旧实现只在 code=10001 时才认「已签到」，于是这 250 次都被当成
    "又签成了一次"，面板还弹「签到成功 (+100积分)」。

    顺序：pending → failed → already → checked。
    - pending 最先：「请求处理中，请勿重复操作」是明确没签成，且不能落盘；
    - failed 先于 already：「签到失败，已签到天数不足 7 天」同时含「失败」和
      「已签到」，语义是失败，不能被 already 抢走；
    - already 先于 checked：code=0 + 「今天已签到」是"今天早就签过了"，不是
      本次签到成功，两者要分开展示。
    """
    text = str(msg or "")
    if any(k in text for k in CHECKIN_PENDING_HINTS):
        return "pending"
    if any(k in text for k in CHECKIN_FAILURE_HINTS):
        # 「失败」是唯一的硬词：CHECKIN_FAILURE_HINTS 之外的口径太宽，
        # 「签到成功，距离 7 天奖励还不足」里的「不足」会把成功判成失败。
        return "failed"
    if any(k in text for k in CHECKIN_ALREADY_HINTS):
        return "already"
    if code == 0:
        return "checked"
    return "failed"


#: 国际版桌面端的版本号。以前这里硬编码 5.5.2，和 wb_identity 的
#: DESKTOP_VERSION_INTL 各写一份，改版本时容易只改一处（5.8.4 对齐时
#: 就漏了这个常量）。现在统一从 wb_identity 取，保持单一来源。
DEFAULT_UA_VERSION = wb_identity.DESKTOP_VERSION_INTL

def get_realm_config(realm):
    return REALM_CONFIGS.get(realm) or REALM_CONFIGS["intl"]


def tier_from_summary(data):
    """Normalise one billing-summary payload into a tier record (#505).

    Both realms answer the same fields on `/billing/meter/get-user-resource-summary`;
    intl omits `ProTrialStatus`. `SubscriptionPackageCode` was empty on every
    account measured, so the package *name* is what gets displayed.

    Returns None when the payload carries no `IsPaidUser`: "no answer" must
    never be recorded as "free".
    """
    if not isinstance(data, dict) or "IsPaidUser" not in data:
        return None
    try:
        trial = int(data.get("ProTrialStatus") or 0)
    except (TypeError, ValueError):
        trial = 0
    return {
        "paid": bool(data.get("IsPaidUser")),
        "package": str(data.get("SubscriptionPackageName") or ""),
        "package_code": str(data.get("SubscriptionPackageCode") or ""),
        "protected_price": bool(data.get("IsProtectedPriceUser")),
        "trial": trial,
        "checked_at": time.time(),
        "source": "billing",
    }


def _jwt_claims(token):
    try:
        segment = str(token).split(".")[1]
        segment += "=" * (-len(segment) % 4)
        return json.loads(base64.urlsafe_b64decode(segment))
    except Exception:
        return {}

def jwt_exp(token):
    try:
        return int(_jwt_claims(token).get("exp") or 0)
    except Exception:
        return 0

def jwt_iat(token):
    try:
        return int(_jwt_claims(token).get("iat") or 0)
    except Exception:
        return 0

def jwt_uid(token):
    return str(_jwt_claims(token).get("sub") or "")

def jwt_issuer(token):
    return str(_jwt_claims(token).get("iss") or "")


def sanitize_header_value(value):
    """Return a header-safe value or an empty string.

    Device tokens are imported from user files and may contain a newline or a
    non-ASCII character. Passing those to ``http.client`` raises
    UnicodeEncodeError (or lets a newline split the header), so a malformed
    value must degrade to "no device token" instead of breaking every request.
    The account file is left untouched so a later corrected token can be used.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        return ""
    if "\r" in text or "\n" in text:
        return ""
    return text


def normalize_epoch(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if number > 1e11:
        number /= 1000.0
    return int(number)

#: token / 域名里能认出区域的字样。国内版历史上换过出口：copilot.tencent.com →
#: codebuddy.cn → workbuddy.cn（新版国内客户端的 JWT issuer 就是
#: https://www.workbuddy.cn/…），三个都得认；只认前两个会把 workbuddy.cn 的
#: 国内账号判成国际版——手动导入 JSON 时"明明是国内的却进了国际版"就是这么来的。
CN_REALM_MARKERS = ("copilot.tencent.com", "codebuddy.cn", "workbuddy.cn")
INTL_REALM_MARKERS = ("workbuddy.ai", "codebuddy.ai")
REALM_MARKERS = {"cn": CN_REALM_MARKERS, "intl": INTL_REALM_MARKERS}

#: 「限额联动」只覆盖免费模型（用户口径，2026-10-10）：只有这些模型的 6004
#: 撞线才做「记录 → 跨重启禁用」；付费模型不参与——它们的消耗按积分计费，
#: 不在这套 24h 窗口配额里。键与 Account.realm 的取值一致（intl / cn），
#: 国内版的 deepseek-v4.1-flash 是收费模型（x0.11），不在名单内。
FREE_CAP_MODELS = {
    "intl": frozenset({"hy4-preview-f", "hy3", "deepseek-v4.1-flash",
                        "deepseek-v4.1-flash-sg"}),
    "cn": frozenset({"hy4-preview-f", "hy3"}),
}


def normalise_disabled_models(raw):
    """把「人工禁用的模型名单」归一成干净的 list[str]。

    供账号档加载与面板写入两条路共用，保证「内存里的判断」和「落盘的内容」
    口径一致：保留非空字符串、按小写归一（与 is_model_banned 同口径）、去重、
    保持输入顺序。非列表输入一律当作「没配」返回空列表——坏数据不至于让账号
    加载失败。
    """
    out = []
    if not isinstance(raw, (list, tuple)):
        return out
    seen = set()
    for mid in raw:
        if not isinstance(mid, str):
            continue
        m = mid.strip().lower()
        if not m or m in seen:
            continue
        seen.add(m)
        out.append(m)
    return out


def normalise_reserve_override(raw):
    """归一单账号保留积分覆盖（None = 继承全局/分版本设置，int >= 0 = 覆盖）。

    无效值（布尔、负数、非整数、坏类型）一律退化为 None，避免坏数据阻止加载。
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() and raw >= 0 else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            v = int(s)
        except ValueError:
            return None
        return v if v >= 0 else None
    return None


def is_free_cap_model(realm, model):
    """该「账号区域 × 模型」是否在限额联动的范围内。

    未知区域或空模型一律不在：范围判断必须失败关闭，宁可漏记一次也不把
    付费模型拉进持久化禁用。
    """
    return bool(model) and str(model) in FREE_CAP_MODELS.get(str(realm or ""), ())

#: 上游用一个远超任何真实计费周期的抵扣截止时间表示「不会过期」。实测
#: （2026-10-08，31 行真实包数据）Free Plan Subscription 与个人体验版的
#: DeductionEndTime 落在 2034/2035 年，而真实包周期是 14 天或 1 个月。超过
#: 这个天数就按「不过期」处理，不再参与到期倒计时与临期判定。
EXPIRY_SENTINEL_DAYS = 730


def is_credit_unit(unit):
    """True when CapacityUnit/OriginUnit denotes credits (empty defaults to credits)."""
    text = str(unit or "").strip().lower()
    return text in ("", "credits", "credit")


def _safe_nonneg_float(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(num):
        return 0.0
    return max(0.0, num)


def deduction_end_text(acc):
    """包的「抵扣截止时间」——积分到这个点就不能再抵扣，即作废时刻。

    取上游的 DeductionEndTime（epoch 毫秒）。上游没给就返回空串，调用方
    回退到 CycleEndTime。实测 Bonus Pack / 裂变包 / 体验版的 CycleEndTime
    与 DeductionEndTime 完全一致，但免费包/体验版这类包的 CycleEndTime 只是
    每月的计费周期边界，两者能差 8 年——所以到期要认这个字段。
    """
    raw = acc.get("DeductionEndTime")
    if raw in (None, "", 0, "0"):
        return ""
    try:
        stamp = float(raw)
    except (TypeError, ValueError):
        return ""
    if stamp > 1e11:
        stamp /= 1000.0
    try:
        return wb_time.strftime("%Y-%m-%d %H:%M:%S", wb_time.localtime(stamp))
    except (OSError, ValueError):
        return ""


def realm_evidence(token, domain=None):
    """从 token / 域名里看区域，看不出返回 None（不要瞎猜成 intl）。

    先看 token 自己的 issuer，再看域名：域名是客户端随手记下来的字段，可能过期
    或干脆是另一边的（同一台机器切区登录过就会这样），token 才是要拿去请求的
    那一串，冲突时以它为准。
    """
    iss = jwt_issuer(token).lower()
    if any(marker in iss for marker in CN_REALM_MARKERS):
        return "cn"
    if any(marker in iss for marker in INTL_REALM_MARKERS):
        return "intl"
    dom = str(domain or "").lower()
    if any(marker in dom for marker in CN_REALM_MARKERS):
        return "cn"
    if any(marker in dom for marker in INTL_REALM_MARKERS):
        return "intl"
    return None

def detect_realm_from_token(token, domain=None):
    return realm_evidence(token, domain) or "intl"

def domain_for_realm(realm, domain):
    """把域名对齐到区域：域名写着另一个区域时换成该区域的规范域名。

    出站请求的 X-Domain 头跟着它走，区域既然以 token 为准，就不能让一个过期
    域名再把请求带回另一边的出口。域名本身看不出区域时原样保留。
    """
    dom = str(domain or "").strip()
    other = "intl" if realm == "cn" else "cn"
    if dom and not any(marker in dom.lower() for marker in REALM_MARKERS[other]):
        return dom
    return get_realm_config(realm)["domain"]

def desktop_effective_realm(hint, token, domain=None):
    """桌面凭据归哪个区域：token / 域名说了算，文件名只作兜底。

    文件名（workbuddy-desktop.info → 国内、workbuddy-desktop-ai.info → 国际）
    只是客户端两套安装的默认约定：同一个文件里完全可能登录另一个区域的账号
    （切区登录就是这么用的）。按 token 判定才不会把国内账号塞进国际版列表——
    那种账号导入后每个请求都会打到错区域的出口上。
    """
    evidence = realm_evidence(token, domain)
    if evidence:
        return evidence
    return hint if hint in ("intl", "cn") else "intl"

_DEVICE_TOKEN_CACHE = {
    "key": None,
    "token": "",
    "file_token": "",
    "source": "none",
    "at": 0.0,
}
_DEVICE_TOKEN_FILE_CACHE = {}
_DEVICE_TOKEN_PUSH_CACHE = {}
_DEVICE_TOKEN_LOCK = threading.Lock()
_DEVICE_TOKEN_TTL = 5
# 官方 native/turing-sdk 产出的 v3 设备令牌实测常见 1054–1250 字节，Windows
# 官方 WorkBuddy 5.13.2 实测可达 28–38 KB，放宽到 128 KiB（131072 字节）。
_DEVICE_TOKEN_MAX_BYTES = 131072
_DEVICE_TOKEN_PUSH_FILE = ".wb-device-tokens.state"
# P1: refresh 阶段日志（对齐 agent2api 插件 plugin:refresh-journal）。
# 记录每个账号最近一次刷新的 phase（pending / committed / failed / uncertain），
# 用于进程重启后识别「上次刷新中途崩溃」的不确定状态，避免盲目重刷触发 12153。
# 只存状态，不存任何凭据；随账号目录落盘但不进备份导出。
_REFRESH_JOURNAL_FILE = ".wb-refresh-journal.json"
_REFRESH_JOURNAL_MAX = 256
_REFRESH_JOURNAL_LOCK = threading.Lock()
_REFRESH_JOURNAL_SECRET_RE = re.compile(
    r"(?i)\b(?:bearer\s+\S+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*)?)"
)


def _refresh_journal_sort_key(item):
    entry = item[1]
    if isinstance(entry, dict):
        at = entry.get("at")
        if isinstance(at, (int, float)):
            return at
    return 0


def _refresh_journal_path(accounts_dir):
    if not accounts_dir or not os.path.isdir(accounts_dir):
        return ""
    return os.path.join(accounts_dir, _REFRESH_JOURNAL_FILE)


def _refresh_journal_read(accounts_dir):
    path = _refresh_journal_path(accounts_dir)
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _refresh_journal_write(accounts_dir, uid, phase, reason=""):
    """Atomic, bounded, locked, secret-free write of one account's refresh phase."""
    path = _refresh_journal_path(accounts_dir)
    if not path or not uid:
        return
    tmp = ""
    try:
        with _REFRESH_JOURNAL_LOCK:
            data = _refresh_journal_read(accounts_dir)
            entry = {"at": time.time(), "phase": phase}
            if reason:
                clean_reason = _REFRESH_JOURNAL_SECRET_RE.sub("[REDACTED]", str(reason))
                entry["reason"] = clean_reason[:160]
            data[str(uid)] = entry
            if len(data) > _REFRESH_JOURNAL_MAX:
                for old_uid, _entry in sorted(data.items(), key=_refresh_journal_sort_key)[:len(data) - _REFRESH_JOURNAL_MAX]:
                    data.pop(old_uid, None)
            tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, path)
            tmp = ""
    except (OSError, ValueError, TypeError, AttributeError):
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _refresh_log(msg):
    """Emit a redacted refresh line through the shared gateway log, if initialised."""
    try:
        import wb_gateway_logging
        if getattr(wb_gateway_logging, "app", None) is not None:
            wb_gateway_logging.log(msg)
    except Exception:
        pass
_DEVICE_TOKEN_MAX_PUSHED_UIDS = 2048
_DEVICE_TOKEN_STALE_SECONDS = 300
_DEVICE_TOKEN_MAX_TTL_SECONDS = 86400
_DEVICE_TOKEN_PUSH_MAX_BYTES = 32 * 1024 * 1024
_DEVICE_TOKEN_UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def sanitize_device_token_uid(uid):
    """Validate UID for safe per-account device-token filenames and push keys."""
    text = str(uid or "").strip()
    return text if _DEVICE_TOKEN_UID_RE.fullmatch(text) else ""


def valid_device_token(tok):
    """True when tok is non-empty, <= 4096 bytes, and single-line visible ASCII."""
    if not isinstance(tok, str) or not tok or len(tok) > _DEVICE_TOKEN_MAX_BYTES:
        return False
    for ch in tok:
        code = ord(ch)
        if code < 0x21 or code > 0x7E:
            return False
    return True


def clean_device_token(raw):
    """Trim and strictly validate a device token, raising ValueError if invalid."""
    if not isinstance(raw, str):
        raise ValueError("device token must be a string")
    tok = raw.strip()
    if not tok:
        raise ValueError("device token must not be empty")
    if len(tok) > _DEVICE_TOKEN_MAX_BYTES:
        raise ValueError("device token too large (max %d bytes)" % _DEVICE_TOKEN_MAX_BYTES)
    if not valid_device_token(tok):
        raise ValueError("device token must be single-line visible ASCII")
    return tok


def clear_device_token_cache():
    """Clear all in-memory device-token file and push caches."""
    with _DEVICE_TOKEN_LOCK:
        _DEVICE_TOKEN_FILE_CACHE.clear()
        _DEVICE_TOKEN_PUSH_CACHE.clear()
        _DEVICE_TOKEN_CACHE.update({
            "key": None,
            "token": "",
            "file_token": "",
            "source": "none",
            "at": 0.0,
        })


def device_token_allowed_for_realm(accounts_dir, realm):
    """Whether X-Device-Token may be sent for this realm.

    CN clients genuinely carry Turing Shield device tokens. Intl accounts
    default to OFF to avoid cross-linking multiple accounts to one device
    token; operators can opt in with upstream.device_token_intl=true.
    """
    if realm == "cn":
        return True
    if realm != "intl" or not accounts_dir:
        return False
    try:
        return bool(wb_settings.upstream_config(accounts_dir).get("device_token_intl"))
    except Exception:
        return False


def _read_device_token_file(path):
    """Read a trimmed visible-ASCII device token (<=64KB), cached for 5s."""
    path = str(path or "").strip()
    if not path:
        return ""
    now = time.time()
    with _DEVICE_TOKEN_LOCK:
        entry = _DEVICE_TOKEN_FILE_CACHE.get(path)
        if entry is not None and now - entry["at"] < _DEVICE_TOKEN_TTL:
            return entry["token"]
    tok = ""
    try:
        if (os.path.isfile(path)
                and os.path.getsize(path) <= _DEVICE_TOKEN_MAX_BYTES + 64):
            with open(path, encoding="utf-8") as fh:
                cand = fh.read().strip()
            if valid_device_token(cand):
                tok = cand
    except Exception:
        tok = ""
    with _DEVICE_TOKEN_LOCK:
        _DEVICE_TOKEN_FILE_CACHE[path] = {"token": tok, "at": now}
    return tok


def _read_device_token_source(path, uid=""):
    """Resolve upstream.device_token_file as either a single file or a per-UID dir.

    Returns (token, is_dir). In directory mode:
      - non-empty uid checks <dir>/<uid>.txt then <dir>/<uid> (missing => "", True;
        callers MUST NOT fall back to global tokens).
      - empty uid (OAuth login start/poll) checks <dir>/default.txt then <dir>/default.
    """
    path = str(path or "").strip()
    if not path:
        return "", False
    try:
        if not os.path.exists(path):
            return "", False
        if os.path.isdir(path):
            name = sanitize_device_token_uid(uid) if uid else "default"
            if not name:
                return "", True
            for cand in (os.path.join(path, name + ".txt"), os.path.join(path, name)):
                if os.path.isfile(cand):
                    return _read_device_token_file(cand), True
            return "", True
        return _read_device_token_file(path), False
    except Exception:
        return "", False


def _pushed_device_token_path(accounts_dir):
    return os.path.join(accounts_dir, _DEVICE_TOKEN_PUSH_FILE)


def _prune_pushed_state(raw_state, now):
    out = {"global": None, "accounts": {}}
    if not isinstance(raw_state, dict):
        return out
    glob_entry = raw_state.get("global")
    if isinstance(glob_entry, dict):
        tok = str(glob_entry.get("token") or "").strip()
        try:
            exp = float(glob_entry.get("expires_at") or 0)
            upd = float(glob_entry.get("updated_at") or 0)
        except (TypeError, ValueError):
            exp = 0.0
            upd = 0.0
        if valid_device_token(tok) and (exp <= 0 or now < exp):
            out["global"] = {"token": tok, "updated_at": upd, "expires_at": exp}
    accts = raw_state.get("accounts")
    if isinstance(accts, dict):
        for raw_uid, entry in accts.items():
            clean_uid = sanitize_device_token_uid(raw_uid)
            if not clean_uid or not isinstance(entry, dict):
                continue
            tok = str(entry.get("token") or "").strip()
            try:
                exp = float(entry.get("expires_at") or 0)
                upd = float(entry.get("updated_at") or 0)
            except (TypeError, ValueError):
                exp = 0.0
                upd = 0.0
            if valid_device_token(tok) and (exp <= 0 or now < exp):
                out["accounts"][clean_uid] = {
                    "token": tok,
                    "updated_at": upd,
                    "expires_at": exp,
                }
    return out


def _load_pushed_device_tokens(accounts_dir, use_cache=True):
    """Load and prune shared pushed device tokens from .wb-device-tokens.state."""
    if not accounts_dir:
        return {"global": None, "accounts": {}}
    now = time.time()
    norm_dir = os.path.abspath(accounts_dir)
    if use_cache:
        with _DEVICE_TOKEN_LOCK:
            cached = _DEVICE_TOKEN_PUSH_CACHE.get(norm_dir)
            if cached is not None and now - cached["at"] < _DEVICE_TOKEN_TTL:
                return _prune_pushed_state(cached["data"], now)
    raw_state = {}
    path = _pushed_device_token_path(accounts_dir)
    try:
        if os.path.isfile(path) and os.path.getsize(path) <= _DEVICE_TOKEN_PUSH_MAX_BYTES:
            with open(path, encoding="utf-8") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, dict):
                raw_state = parsed
    except Exception:
        raw_state = {}
    pruned = _prune_pushed_state(raw_state, now)
    with _DEVICE_TOKEN_LOCK:
        _DEVICE_TOKEN_PUSH_CACHE[norm_dir] = {"data": pruned, "at": now}
    return pruned


def _save_pushed_device_tokens(accounts_dir, state):
    """Atomically persist shared pushed device tokens with 0600 permissions."""
    import tempfile
    os.makedirs(accounts_dir, exist_ok=True)
    path = _pushed_device_token_path(accounts_dir)
    if not state.get("global") and not state.get("accounts"):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        with _DEVICE_TOKEN_LOCK:
            _DEVICE_TOKEN_PUSH_CACHE.pop(os.path.abspath(accounts_dir), None)
        return
    fd, tmp_path = tempfile.mkstemp(prefix=".wb-devtok-", suffix=".tmp", dir=accounts_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=True)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    with _DEVICE_TOKEN_LOCK:
        _DEVICE_TOKEN_PUSH_CACHE.pop(os.path.abspath(accounts_dir), None)


def set_pushed_device_token(accounts_dir, token, uid="", ttl_seconds=0):
    """Validate and persist a pushed global or per-UID device token."""
    clean_tok = clean_device_token(token)
    clean_uid = ""
    if uid:
        clean_uid = sanitize_device_token_uid(uid)
        if not clean_uid:
            raise ValueError("invalid account uid")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
        raise ValueError("ttl_seconds must be an integer between 0 and %d" % _DEVICE_TOKEN_MAX_TTL_SECONDS)
    ttl_int = int(ttl_seconds)
    if ttl_int != ttl_seconds or ttl_int < 0 or ttl_int > _DEVICE_TOKEN_MAX_TTL_SECONDS:
        raise ValueError("ttl_seconds out of range (0..%d)" % _DEVICE_TOKEN_MAX_TTL_SECONDS)
    now = time.time()
    entry = {
        "token": clean_tok,
        "updated_at": now,
        "expires_at": (now + ttl_int) if ttl_int > 0 else 0,
    }
    state = _load_pushed_device_tokens(accounts_dir, use_cache=False)
    if clean_uid:
        if (clean_uid not in state["accounts"]
                and len(state["accounts"]) >= _DEVICE_TOKEN_MAX_PUSHED_UIDS):
            raise ValueError("too many pushed accounts (max %d)" % _DEVICE_TOKEN_MAX_PUSHED_UIDS)
        state["accounts"][clean_uid] = entry
    else:
        state["global"] = entry
    _save_pushed_device_tokens(accounts_dir, state)
    return device_token_status(accounts_dir)


def clear_pushed_device_token(accounts_dir, uid="", clear_all=False):
    """Clear pushed global, single-UID, or all device tokens."""
    state = _load_pushed_device_tokens(accounts_dir, use_cache=False)
    if clear_all:
        state = {"global": None, "accounts": {}}
    elif uid:
        clean_uid = sanitize_device_token_uid(uid)
        if clean_uid:
            state["accounts"].pop(clean_uid, None)
    else:
        state["global"] = None
    _save_pushed_device_tokens(accounts_dir, state)
    return device_token_status(accounts_dir)


def resolve_device_token(accounts_dir, uid="", account_token=""):
    """Resolve X-Device-Token with 5-layer precedence (matching Go kernel):
      1. Per-UID pushed token
      2. upstream.device_token_file (directory mode: strict no-fallback for known uid;
         empty uid checks default.txt)
      3. Global pushed token
      4. Account-level static deviceToken
      5. Global static upstream.device_token (skipped when per-UID pushes exist without global push)
    """
    clean_uid = sanitize_device_token_uid(uid) if uid else ""
    pushed = _load_pushed_device_tokens(accounts_dir) if accounts_dir else {"global": None, "accounts": {}}
    if clean_uid:
        per_entry = pushed["accounts"].get(clean_uid)
        if per_entry and per_entry.get("token"):
            return per_entry["token"]
    try:
        cfg = wb_settings.upstream_config(accounts_dir) if accounts_dir else {}
    except Exception:
        cfg = {}
    path = str(cfg.get("device_token_file") or "").strip()
    if path:
        file_tok, is_dir = _read_device_token_source(path, clean_uid)
        if is_dir:
            if uid:
                return file_tok
            if file_tok:
                return file_tok
        elif file_tok:
            return file_tok
    if pushed["global"] and pushed["global"].get("token"):
        return pushed["global"]["token"]
    acct_tok = str(account_token or "").strip()
    if valid_device_token(acct_tok):
        return acct_tok
    per_uid_only = bool(pushed["accounts"]) and not pushed["global"]
    if not (uid and per_uid_only):
        literal = str(cfg.get("device_token") or "").strip()
        if valid_device_token(literal):
            return literal
    return ""


def reload_device_token(accounts_dir):
    """Drop shared token caches, prune expired pushes, and re-resolve."""
    clear_device_token_cache()
    if accounts_dir:
        try:
            _load_pushed_device_tokens(accounts_dir, use_cache=False)
        except Exception:
            pass
    return resolve_device_token(accounts_dir)


def device_token_status(accounts_dir):
    """Redacted device-token diagnostics; full tokens never leave memory."""
    try:
        cfg = wb_settings.upstream_config(accounts_dir) if accounts_dir else {}
    except Exception:
        cfg = {}
    path = str(cfg.get("device_token_file") or "").strip()
    literal = str(cfg.get("device_token") or "").strip()
    intl_enabled = bool(cfg.get("device_token_intl"))
    pushed = _load_pushed_device_tokens(accounts_dir) if accounts_dir else {"global": None, "accounts": {}}
    pushed_count = len(pushed["accounts"])
    glob_entry = pushed["global"]

    file_tok = ""
    is_dir = False
    cached_at = 0
    if path:
        file_tok, is_dir = _read_device_token_source(path, "")
        with _DEVICE_TOKEN_LOCK:
            cached = _DEVICE_TOKEN_FILE_CACHE.get(
                os.path.join(path, "default.txt") if is_dir else path
            )
            if cached is not None:
                cached_at = int(cached.get("at") or 0)
            if not cached_at and is_dir:
                cached2 = _DEVICE_TOKEN_FILE_CACHE.get(os.path.join(path, "default"))
                if cached2 is not None:
                    cached_at = int(cached2.get("at") or 0)
    if not cached_at:
        with _DEVICE_TOKEN_LOCK:
            norm_dir = os.path.abspath(accounts_dir) if accounts_dir else ""
            pc = _DEVICE_TOKEN_PUSH_CACHE.get(norm_dir)
            if pc is not None:
                cached_at = int(pc.get("at") or 0)

    now = time.time()
    updated_at = 0
    expires_at = 0
    stale = False
    token = ""
    if is_dir:
        mode = "directory"
        source = "directory"
        token = file_tok
    elif path and file_tok:
        mode = "file"
        source = "file"
        token = file_tok
    elif glob_entry and glob_entry.get("token"):
        mode = "push"
        source = "push"
        token = glob_entry["token"]
        updated_at = int(glob_entry.get("updated_at") or 0)
        expires_at = int(glob_entry.get("expires_at") or 0)
        stale = bool(updated_at > 0 and now - updated_at > _DEVICE_TOKEN_STALE_SECONDS)
    elif pushed_count > 0:
        mode = "push"
        source = "push"
        token = ""
    elif valid_device_token(literal):
        mode = "literal"
        source = "literal"
        token = literal
    elif path:
        mode = "file"
        source = "file"
        token = ""
    else:
        mode = "none"
        source = "none"
        token = ""

    ready = bool(token) or (mode == "push" and pushed_count > 0) or is_dir
    prefix = (token[:6] + "...") if len(token) >= 10 else ""
    return {
        "source": source,
        "mode": mode,
        "configured_file": path,
        "loaded": bool(token),
        "ready": ready,
        "stale": stale,
        "length": len(token),
        "token_prefix": prefix,
        "updated_at": updated_at,
        "expires_at": expires_at,
        "pushed_accounts": pushed_count,
        "intl_enabled": intl_enabled,
        "cached_at": cached_at,
    }


def account_device_token_status(accounts_dir, account):
    """Redacted per-account X-Device-Token resolution diagnostics (5-layer order)."""
    uid = str(getattr(account, "uid", "") or "").strip()
    realm = str(getattr(account, "realm", "") or "").strip()
    product = str(getattr(account, "product", "") or "workbuddy").strip()
    acct_saved_raw = str(getattr(account, "device_token", "") or "").strip()
    has_account_saved = valid_device_token(acct_saved_raw)

    clean_uid = sanitize_device_token_uid(uid)
    pushed = _load_pushed_device_tokens(accounts_dir) if accounts_dir else {"global": None, "accounts": {}}
    per_entry = pushed["accounts"].get(clean_uid) if clean_uid else None
    has_account_push = bool(per_entry and per_entry.get("token"))

    # 2.192.0 起官方 CodeBuddy CLI 也会采集并发送 X-Device-Token；CLI 身份与
    # workbuddy/vscode 使用同一套五层解析和区域边界（CN 默认开、Intl 默认关）。
    allowed = device_token_allowed_for_realm(accounts_dir, realm)
    blocked_reason = ""
    if not allowed:
        blocked_reason = "intl_disabled"
    elif wb_identity.cn_legacy_279_enabled(accounts_dir, realm, product):
        allowed = False
        blocked_reason = "legacy_279"

    now = time.time()
    effective_source = "none"
    token = ""
    updated_at = 0
    expires_at = 0
    stale = False
    hint = ""

    if blocked_reason == "legacy_279":
        hint = "v2.7.9 经典兼容模式已启用（5.11.3），出站省略 X-Device-Token"
    elif not allowed:
        hint = "国际版默认关闭 X-Device-Token（upstream.device_token_intl=false）"
    else:
        try:
            cfg = wb_settings.upstream_config(accounts_dir) if accounts_dir else {}
        except Exception:
            cfg = {}
        path = str(cfg.get("device_token_file") or "").strip()
        glob_entry = pushed.get("global")
        per_uid_only = bool(pushed["accounts"]) and not glob_entry

        if has_account_push:
            effective_source = "account_push"
            token = per_entry["token"]
            updated_at = int(per_entry.get("updated_at") or 0)
            expires_at = int(per_entry.get("expires_at") or 0)
            stale = bool(updated_at > 0 and now - updated_at > _DEVICE_TOKEN_STALE_SECONDS)
            hint = "命中按号 HTTP 推送（%d 字节）" % len(token) + ("，已超过 5 分钟未更新" if stale else "")
        else:
            file_tok, is_dir = _read_device_token_source(path, clean_uid) if path else ("", False)
            if is_dir:
                effective_source = "directory"
                token = file_tok
                if token:
                    hint = "命中按号目录文件（%d 字节）" % len(token)
                else:
                    hint = "目录模式未找到该账号文件（<dir>/%s.txt），严格不回退全局" % (clean_uid or "<uid>")
            elif path and file_tok:
                effective_source = "file"
                token = file_tok
                hint = "命中全局 device_token_file（%d 字节）" % len(token)
            elif glob_entry and glob_entry.get("token"):
                effective_source = "global_push"
                token = glob_entry["token"]
                updated_at = int(glob_entry.get("updated_at") or 0)
                expires_at = int(glob_entry.get("expires_at") or 0)
                stale = bool(updated_at > 0 and now - updated_at > _DEVICE_TOKEN_STALE_SECONDS)
                hint = "命中全局 HTTP 推送（%d 字节）" % len(token) + ("，已超过 5 分钟未更新" if stale else "")
            elif has_account_saved:
                effective_source = "account_saved"
                token = acct_saved_raw
                hint = "命中账号凭据里保存的 deviceToken（%d 字节）" % len(token)
            elif not per_uid_only and valid_device_token(str(cfg.get("device_token") or "").strip()):
                effective_source = "literal"
                token = str(cfg.get("device_token") or "").strip()
                hint = "命中全局静态 upstream.device_token（%d 字节）" % len(token)
            else:
                hint = ("存在其他账号的按号推送且无全局推送，未回退全局静态兜底"
                        if per_uid_only
                        else "未命中任何设备令牌来源，出站将省略 X-Device-Token")

    prefix = (token[:6] + "...") if len(token) >= 10 else ""
    return {
        "uid": uid,
        "realm": realm,
        "product": product,
        "allowed": allowed,
        "blocked_reason": blocked_reason,
        "effective_source": effective_source,
        "ready": bool(allowed and token),
        "stale": stale,
        "length": len(token),
        "token_prefix": prefix,
        "updated_at": updated_at,
        "expires_at": expires_at,
        "has_account_push": has_account_push,
        "has_account_saved": has_account_saved,
        "hint": hint,
    }


def device_token_gate_block_reason(accounts_dir, account):
    """Return a non-empty reason if strict CN device-token gating blocks this request."""
    if not accounts_dir or account is None:
        return ""
    try:
        cfg = wb_settings.upstream_config(accounts_dir)
    except Exception:
        return ""
    if not cfg.get("device_token_strict"):
        return ""
    if getattr(account, "realm", "") != "cn":
        return ""
    if getattr(account, "is_api_key", False) or getattr(account, "enterprise_id", ""):
        return ""
    product = str(getattr(account, "product", "") or "workbuddy").strip()
    if (wb_identity.cn_linux_client_enabled(accounts_dir, "cn", product)
            or wb_identity.cn_legacy_279_enabled(accounts_dir, "cn", product)):
        return ""
    st = account_device_token_status(accounts_dir, account)
    if not st.get("ready"):
        return "CN account missing X-Device-Token (device_token_strict=true)"
    if st.get("stale"):
        return "CN pushed X-Device-Token is stale (>300s, device_token_strict=true)"
    return ""


def next_local_4am(now=None):
    """Epoch of the next local 04:00.

    The daily reset that puts CN credits back happens overnight, so the
    04:00 wall is what an out-of-credits park waits for. A timestamp already
    past 04:00 rolls to tomorrow, so a deadline is never reused in place.
    """
    now = time.time() if now is None else now
    lt = time.localtime(now)
    stamp = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                         4, 0, 0, 0, 0, -1))
    if stamp <= now:
        stamp += 86400
    # 14018 的余额保护必须至少覆盖一分钟：否则 03:59:xx 命中时只停几秒，
    # 账号立刻又被派发出去继续撞同一个积分耗尽错误。正常时段仍等到 04:00。
    return max(stamp, now + 61.0)


# Account-level failure governance. A repeatedly soft-limited credential
# backs off exponentially instead of being retried on every request; a
# credential that keeps failing hard trips a breaker; unknown failures degrade
# it for a while. The counters live on Account, these helpers only turn a
# count into seconds (panel project's pool semantics).
SOFT_RATE_BASE = 600.0          # first verified account-level 429: 10 minutes
SOFT_RATE_MAX = 7200.0          # ... doubling up to 2 hours
# An *unscoped* 429 - the body names no reset clock, so nothing in it says
# whether the limit is on the credential or on one model - buys a window on that
# one model instead, shorter and capped at the credential ladder's first tier.
# The bare "usage exceeds frequency limit" body is the most common 429 the
# upstream sends (229 of the 263 in the incident environment), so it must not be
# able to park a credential for two hours.
SOFT_RATE_UNVERIFIED_BASE = 60.0
SOFT_RATE_UNVERIFIED_MAX = 600.0
BREAKER_THRESHOLD = 3           # consecutive hard failures before the breaker
BREAKER_COOLDOWN = 1800.0       # first breaker window: 30 minutes
BREAKER_COOLDOWN_MAX = 21600.0  # ... doubling up to 6 hours
# 上面那个「连续」必须有时间含义：老实现只认次数、不认间隔，fails 只有成功才
# 归零，于是同一条凭据几小时前的一次 502 + 几天前的一次超时 + 刚才一次抖动就凑成
# 「连续 3 次」，把账号关 30 分钟——而且关得越久下次越容易再凑满（1800 → 3600 →
# 7200…）。生产上的表现就是「明明测了能用，它还熔断」。现在两次失败间隔超过这个
# 窗口就重新从 1 数起，连续才真的是连续。可用 WB_FAIL_WINDOW 覆盖，设 0 关闭衰减
# （回到旧的累计行为）。
try:
    FAIL_WINDOW = max(0.0, float(os.environ.get("WB_FAIL_WINDOW") or 600.0))
except (TypeError, ValueError):
    FAIL_WINDOW = 600.0
DEGRADE_THRESHOLD = 5           # consecutive unknown failures before degrading
DEGRADE_COOLDOWN = 600.0        # first degrade window: 10 minutes
DEGRADE_COOLDOWN_MAX = 7200.0   # ... doubling up to 2 hours
# 上游账号级封禁（HTTP 403 / code 11140「账号存在异常行为，已被限制使用」）
# 不是冷却或限流：官方客户端同样报这个错，自动到期再试只会继续喂风控。
# 账号一旦命中就持久化为禁用，只有操作者在面板手动启用才重新入池。
RESTRICTED_ACCOUNT_COOLDOWN = 0.0

# Retain tenths of the log score before rounding for smooth weighted rotation.
EXPIRY_WEIGHT_SCALE = 10.0


def _exponential_backoff(count, base, cap, offset):
    """base * 2 ** (count - offset), clamped to cap and to 20 steps."""
    step = max(0, int(count) - int(offset))
    return min(float(base) * (2 ** min(step, 20)), float(cap))


def soft_backoff(streak):
    """Cooldown seconds for `streak` consecutive account-level soft limits."""
    return _exponential_backoff(streak, SOFT_RATE_BASE, SOFT_RATE_MAX, 1)


def unverified_soft_backoff(streak):
    """Cooldown for `streak` consecutive *unscoped* soft limits, on one model.

    Repetition still escalates, but from 60s and only up to the credential
    ladder's first tier (600s) - see SOFT_RATE_UNVERIFIED_MAX.
    """
    return _exponential_backoff(streak, SOFT_RATE_UNVERIFIED_BASE,
                                SOFT_RATE_UNVERIFIED_MAX, 1)


def breaker_backoff(fails):
    """Breaker cooldown for `fails` consecutive hard failures."""
    return _exponential_backoff(fails, BREAKER_COOLDOWN, BREAKER_COOLDOWN_MAX,
                                BREAKER_THRESHOLD)


def degrade_backoff(fails):
    """Degrade window for `fails` consecutive unknown failures."""
    return _exponential_backoff(fails, DEGRADE_COOLDOWN, DEGRADE_COOLDOWN_MAX,
                                DEGRADE_THRESHOLD)


def _clean_candidates(models):
    """Order-preserving de-duplication of a candidate list.

    Both the panel's list and the automatic one can contain the same id twice
    (the preferred model is also a free model), and an empty id must never
    reach the upstream. Kept separate from wb_settings._clean_models because
    this one must not truncate: the caller decides how many rounds it walks.
    """
    seen = set()
    ordered = []
    for model in models or []:
        name = str(model or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        ordered.append(name)
    return ordered


def _nested_error_code(value):
    """First numeric upstream ``code`` in a JSON object, including error.data."""
    if not isinstance(value, dict):
        return None
    for key in ("code", "errorCode", "error_code"):
        raw = value.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return int(raw)
        if isinstance(raw, str) and raw.strip().isdigit():
            return int(raw.strip())
    for key in ("error", "data", "detail"):
        found = _nested_error_code(value.get(key))
        if found is not None:
            return found
    return None


def _daily_chat_model_fallback_allowed(status, detail):
    """Whether a failed daily-activity desktop request should try the next model.

    Authentication, account bans, and content-policy rejections stay terminal.
    Quota/rate/model-availability failures are exactly what the free-model
    fallback is for.
    """
    text = str(detail or "")
    lower = text.lower()
    try:
        payload = json.loads(text)
    except Exception:
        payload = None
    code = _nested_error_code(payload)
    if code == 11140 or status == 401:
        return False
    if code in (14018, 6004, 6005, 11102):
        return True
    if status in (402, 408, 429) or (isinstance(status, int) and status >= 500):
        return True
    return any(token in lower for token in (
        "insufficient credit", "credits exhausted", "credit exhausted",
        "quota", "rate limit", "frequency limit", "model not found",
        "no such model", "invalid model", "unsupported model",
        "service info not found",
        "额度", "积分", "限流", "模型不存在", "不支持该模型"))


def _model_credit_rank(model, realm):
    """The catalogue multiplier as a number; unknown models sort last.

    "x0.00" is the free tier, "x0.29" a cheap paid model, "x6.67" an expensive
    one. The live catalogue is not available here (wb_accounts must not import
    wb_proxy), so this reads the bundled table: every model the fallback
    combination can name is in it, and an unknown id still gets a stable slot
    after the known ones instead of being dropped.
    """
    table = (wb_catalog.STATIC_CN_MODELS if realm == "cn"
             else wb_catalog.STATIC_INTL_MODELS)
    for item in table:
        if item.get("id") != model:
            continue
        raw = str(item.get("credits") or "").strip().lower()
        if raw.startswith("x"):
            try:
                return float(raw[1:])
            except ValueError:
                pass
        break
    return float("inf")


def _parse_created_at(value):
    """把上游的 createdAt 解析成 epoch 秒；解析不出来返回 0.0。

    上游给的是带时区的 ISO 8601（如 2026-10-22T09:00:00+08:00）。解析不出来时
    返回 0.0，调用方一律当「判断不了年龄」跳过——宁可漏收一条，也不要误停用户
    或另一个实例正在跑的会话（漏掉的由撞 10105 时的 web_conversation_prune 兜）。
    """
    text = str(value or "").strip()
    if not text:
        return 0.0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=datetime.timezone.utc)
    return stamp.timestamp()


def _active_conversation_limit(status, detail):
    """Whether an upstream rejection means "no free active-conversation slot".

    The console API answers HTTP 429 with code 10105 and a message like
    "CreateConversation: 10105:you have reached the maximum number of active
    conversations(10), please c...". Matching the code alone is enough, but the
    message is checked too so a proxy that rewrites the body still gets the
    recovery path instead of a bare 429.
    """
    if status != 429:
        return False
    text = str(detail or "")
    return ("10105" in text
            or "maximum number of active conversations" in text.lower())


def _refresh_revocation_diagnostic(error):
    """Only an explicit refresh rejection proves revocation (#199).

    Keep the diagnostic safe to persist and display. A request ID, invalid_grant
    or 12153 alone does not tell us why the grant failed.
    """
    text = str(error or "").strip()
    http = re.match(r"HTTP (\d{3})\b", text, re.I)
    if (http and http[1] not in ("400", "401")) or "<html" in text.lower():
        return ""
    if "{" in text:
        try:
            body = json.loads(text[text.index("{"):])
        except (ValueError, RecursionError):
            return ""
        messages = []
        for fields in (body, body.get("error"), body.get("data")):
            if not isinstance(fields, dict):
                continue
            if str(fields.get("code")) == "12153":
                messages.append("12153")
            if fields.get("externalRevocation") is True:
                messages.append("externalRevocation")
            messages.extend(fields[k] for k in ("msg", "message", "error", "error_description", "reason")
                            if isinstance(fields.get(k), str))
        text = "\n".join(messages)
    revoked = re.search(r"\brefresh[ _]token[ _]revoked\b", text, re.I)
    external = re.search(r"""\bexternalRevocation\b(?!["']?\s*[:=]\s*["']?(?:false|0)\b)""", text, re.I)
    if not (revoked or external):
        return ""
    markers = [http[0] + ":" if http else "", "12153" if re.search(r"\b12153\b", text) else "",
               "invalid_grant" if "invalid_grant" in text.lower() else "",
               "refresh token revoked" if revoked else "", "externalRevocation" if external else ""]
    return " ".join(filter(None, markers))


#: 上游刷新失败时表示「会话/令牌已不可用」的措辞（对齐 agent2api 插件 0.1.10
#: workbuddy/src/errors.rs 的 refresh 失败语义表）。这些不是 invalid_grant，
#: 但同样说明刷新救不回来——要标 need-relogin，而不是当网络错误反复重刷。
_REFRESH_DEAD_PHRASES = (
    "offline user session not found",
    "session expired", "session is not active", "session inactive",
    "invalid session", "session not found",
    "refresh token expired", "refresh token is expired",
    "refresh token invalid", "invalid refresh token", "refresh token not found",
    "token is not active", "token not active",
    "refresh_token_expired",
)


def is_refresh_revoked_error(err_msg):
    """True when an OAuth refresh error indicates a revoked/invalidated refresh token."""
    low = str(err_msg or "").lower()
    if "invalid_grant" in low or "refresh_token_revoked" in low or "refresh token revoked" in low:
        return True
    if "token has been revoked" in low:
        return True
    if any(phrase in low for phrase in _REFRESH_DEAD_PHRASES):
        return True
    return "revoked" in low and ("refresh" in low or "grant" in low or "token" in low)


_CN_TZ = datetime.timezone(datetime.timedelta(hours=8))


def _package_expire_epoch(package):
    """A credit package's deduction deadline as an epoch, or None.

    The upstream sends China wall-clock text ("2026-12-01 09:00:00"). Parsing it
    with the host's local zone would shift every deadline by the host offset (a
    Docker container defaults to UTC, i.e. eight hours off). Pin +08:00.
    """
    text = package.get("expire_time") or package.get("cycle_end_time")
    if not text:
        return None
    try:
        raw = str(text).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.datetime.fromisoformat(raw)
        if parsed.tzinfo is not None:
            return parsed.timestamp()
        return parsed.replace(tzinfo=_CN_TZ).timestamp()
    except Exception:
        pass
    try:
        clean = str(text).replace("T", " ")[:19]
        parsed = datetime.datetime.strptime(clean, "%Y-%m-%d %H:%M:%S")
        return parsed.replace(tzinfo=_CN_TZ).timestamp()
    except Exception:
        return None


_MANAGED_FLOCK_TIMEOUT = 15.0


def _acquire_managed_flock(fcntl_mod, fd, timeout_seconds=_MANAGED_FLOCK_TIMEOUT):
    """Bounded retry on nonblocking flock contention with Go diskRefresh."""
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        try:
            fcntl_mod.flock(fd, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _open_managed_sidecar(path, flags, timeout_seconds=_MANAGED_FLOCK_TIMEOUT):
    """Open sidecar file; on Windows retry share-mode conflicts with Go's handle."""
    if os.name != "nt":
        return os.open(path, flags, 0o600)
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        try:
            return os.open(path, flags, 0o600)
        except PermissionError as exc:
            # Go opens sidecar via CreateFile with dwShareMode=0; contention surfaces
            # as ERROR_SHARING_VIOLATION (32). Retry os.open until Go closes handle.
            if getattr(exc, "winerror", None) != 32 or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


@contextmanager
def _managed_account_lock(directory, uid):
    """Serialize panel writes with diskRefresh in the Go parent.

    Must never be called while holding pool._lock: the bounded flock wait can
    last seconds and pool.get()/pick() must stay responsive.
    """
    digest = hashlib.sha256(uid.encode("utf-8")).hexdigest()
    path = os.path.join(directory, ".wb-refresh-" + digest + ".lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = _open_managed_sidecar(path, flags)
    try:
        if os.name != "nt":
            import fcntl
            _acquire_managed_flock(fcntl, fd)
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


_guard_warning_lock = threading.Lock()
_guard_warning_after = 0.0


def _guard_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError, OverflowError):
        return None


class CreditGuard:
    """One classic inference attempt. The account owns the shared balance lock."""

    def __init__(self, runtime, realm):
        self.runtime = runtime
        self.realm = realm
        directory = getattr(runtime, "ACCOUNTS_DIR", None)
        self.config = wb_settings.credit_guard(directory, realm) if directory else {}
        self.held = None

    def _estimate(self, model, body, cost_hint):
        global _guard_warning_after
        # Images and video have their own credit pricing (resolution, duration,
        # references, audio). Never substitute a chat token estimate for it.
        estimate = (wb_credit_cost.estimate(self.runtime.USAGE_DIR, self.realm, model, body)
                    if cost_hint is None else cost_hint)
        cost = max(self.config["fallback"], _guard_number(estimate) or 0)
        if not cost:
            with _guard_warning_lock:
                now = time.monotonic()
                if now < _guard_warning_after:
                    return 0
                _guard_warning_after = now + 300
            self.runtime.log("Credit guard: no paid model sample or fallback; "
                             "using existing balance checks")
        return cost

    def admit(self, account, model, body, new_session=None, cost_hint=None):
        """None skips the session floor. False denotes a previously bound Chat."""
        cfg = self.config
        if not (cfg.get("precheck") or cfg.get("stale_hours")
                or (new_session is not None and cfg.get("new_session"))):
            return True
        if account.model_is_free(model):
            return True
        cost = self._estimate(model, body, cost_hint) if cfg["precheck"] else 0
        with account._balance_lock:
            state, available = account._credit_guard_state(cfg, session=new_session is not None)
            if state in ("stale", "blocked") or (new_session and state == "existing_only"):
                return False
            if cost and available is not None:
                if round(available - account.reserve_credits, 10) < cost:
                    return False
                account._credit_held += cost
                self.held = (account, cost)
            return True

    def bind_response(self, response):
        # The existing close hook still owns the concurrency slot. Cover stream
        # aborts and double close without releasing another request's hold.
        try:
            close = response.close

            def finish(*args, **kwargs):
                try:
                    return close(*args, **kwargs)
                finally:
                    self.release()

            response.close = finish
        except (AttributeError, TypeError):
            self.release()

    def release(self):
        held = self.held
        if held:
            account, cost = held
            with account._balance_lock:
                if self.held is held:
                    self.held = None
                    account._credit_held = max(0.0, round(account._credit_held - cost, 10))


def prepare_refresh(account, observed=None):
    """Capture the attempt *before* a due check, request or delayed task.

    A late 401 for an old credential must reuse a concurrent rotation. Keep the
    zero-argument refresh interface for other account providers and callers.
    """
    if observed is None:
        observed = getattr(account, "_refresh_result", None)

    def run():
        if observed is None:
            return account.refresh()
        with account._refresh_lock:
            if account._retired or account.account_banned:
                return False
            if observed is not account._refresh_result:
                return account._refresh_result[1]
            # An explicit invalid_grant is not necessarily a ban, but retrying
            # the rejected grant on every due check cannot renew it. Leave the
            # existing operator-initiated refresh path available for legacy data.
            if account.refresh_revoked or getattr(account, "refresh_identity_mismatch", False):
                return False
            if getattr(account, "refresh_unsure_exhausted", False):
                return False
            next_at = float(getattr(account, "_refresh_unsure_next_at", 0.0) or 0.0)
            if next_at > time.time():
                return False
            return account.refresh()

    return run


class Account(object):
    def __init__(self, data, path=None):
        data = data or {}
        self.path = path
        # Directory of the credential file, so header-time helpers (the
        # optional X-Device-Token) can resolve settings without a pool lookup.
        self.accounts_dir = os.path.dirname(path) if path else ""
        token = str(data.get("accessToken") or "")
        # 静态 API Key 与 OAuth token 是两条鉴权路径：前者不是 JWT，没有
        # refreshToken / 过期时间 / 个人身份，也不该走任何刷新与签到逻辑。
        # 先定这个标志，后面所有「是不是 JWT 账号」的分支都读它。
        self.is_api_key = is_api_key_token(token)
        # 静态 Key 解析不出 sub 声明，uid 只能来自落盘字段或 key 的 <id> 段
        # （ck_<id>.<secret> → apikey-<id>，与 Go 版面板同一口径）。
        uid = str(data.get("uid") or "").strip()
        if not uid and self.is_api_key:
            derived = api_key_id(token)
            uid = ("apikey-" + derived) if derived else ""
        self.uid = uid or jwt_uid(token)
        # The CN desktop build stores its nickname as an encrypted envelope
        # ({"$wbEncrypted": ...}) rather than plain text. Stringifying that would
        # paint an entire dictionary into the account row, so anything that is not
        # a plain string is dropped and the uid prefix is shown instead.
        raw_nickname = data.get("nickname")
        if isinstance(raw_nickname, str) and "$wbEncrypted" not in raw_nickname:
            self.nickname = raw_nickname.strip()
        else:
            self.nickname = ""
        self.domain = str(data.get("domain") or "")
        if self.is_api_key:
            # 静态 Key 只在国内版出口有效（国际版不认这套签发），落盘写着
            # intl 也不能照单全收——那会让每个请求打到不支持它的上游。
            self.realm = "cn"
        else:
            self.realm = str(data.get("realm") or detect_realm_from_token(token, self.domain))
        if not self.domain:
            self.domain = get_realm_config(self.realm)["domain"]
        self.platform = str(data.get("platform") or "CLI")
        # 出站身分读回凭证档里保存的值：面板手动切换与 429 自动切换都会经由
        # save() 写进凭证档（to_dict() 序列化的是当下身分），所以重启后接着用
        # 上次实际生效的那条通道，而不是每次都回到预设。
        # 凭证档没有这个栏位、或值不合法时 normalize_product() 会回退到
        # WorkBuddy 独立桌面端 (workbuddy)，升级前就已存在的帐号行为不变。
        raw_product = str(data.get("product") or "").strip().lower()
        self._product_explicit = raw_product in wb_identity.VALID_PRODUCTS
        self.product = wb_identity.normalize_product(raw_product)
        self.enterprise_id = str(data.get("enterpriseId") or "")
        self.access_token = token
        self.refresh_token = str(data.get("refreshToken") or "")
        # Refresh token 自己的过期时间（秒）。上游在登录/续期响应里可能给
        # refreshExpiresAt / refresh_expires_at（毫秒或秒）。保存它以后，
        # 续期前就能知道 refresh token 已过期，不必等上游回 12153。
        self.refresh_expires_at = normalize_epoch(
            data.get("refreshExpiresAt") or data.get("refresh_expires_at")
        ) or 0
        self.device_token = str(
            data.get("deviceToken") or data.get("device_token") or ""
        ).strip()
        # 静态 Key 永不过期（expiresAt 恒 0）。写 0 而不是「解 JWT 得到的 0」
        # 是有意的：ready() 里 exp 为 0 表示「不按时间淘汰」。
        self.expires_at = (0 if self.is_api_key
                           else normalize_epoch(data.get("expiresAt")) or jwt_exp(token))
        # 企业账号登录时切到企业空间（token_source=enterprise_switch），企业 id
        # 只写在 token 里，凭据文件的 enterpriseId 往往是空的。不回填的话每个
        # 请求都会带上 X-No-Enterprise-Id: 1，企业目录/配额分支走错。
        if not self.enterprise_id:
            self.enterprise_id = self.jwt_enterprise_id(token)
        self.added_at = data.get("addedAt") or time.time()
        self._warmup_explicit = "warmupUntil" in data
        try:
            raw_wu = float(data.get("warmupUntil") or 0.0)
            self.warmup_until = raw_wu if raw_wu > 0 else 0.0
        except (TypeError, ValueError):
            self.warmup_until = 0.0
        self.source = str(data.get("source")
                          or (SOURCE_API_KEY if self.is_api_key else "oauth"))
        self.proxy_slot = str(data.get("proxySlot") or "").strip()
        self.proxy_legacy = str(data.get("proxy") or "").strip()
        # Runtime-resolved value; recomputed by AccountPool.apply_proxy_slots().
        self.proxy = (wb_settings.resolve_proxy_url(self.proxy_legacy, uid=self.uid)
                      if self.proxy_legacy else "")
        self.enabled = data.get("enabled", True)
        # Task participation is independent of API dispatch: an account can be
        # disabled for traffic but still run check-in / growth / travel / daily
        # activity (issue #521). Accounts written before this field existed
        # follow `enabled`, so a disabled account stays fully off until the
        # operator opts it back in.
        raw_tasks_enabled = data.get("tasksEnabled")
        self.tasks_enabled = (bool(raw_tasks_enabled)
                              if raw_tasks_enabled is not None
                              else bool(self.enabled))
        # 手动调度权重（面板按账号设置，1 = 不干预）。随凭证档持久化：这是
        # 用户的明确分派意图，不该在重启后悄悄回到默认。非法值一律回落 1，
        # 坏数据不至于让账号加载失败。
        try:
            self.weight = max(1, min(100, int(data.get("weight") or 1)))
        except (TypeError, ValueError):
            self.weight = 1
        # 账号备注（面板自填，比如「批量」/「自用」）：随凭证档持久化，导出
        # 与导入照常携带。只做展示，不参与任何调度判断；非字符串一律视为没
        # 写过，超长截断，别让一条长备注把账号行撑爆。
        raw_note = data.get("note")
        self.note = (raw_note if isinstance(raw_note, str) else "").strip()[:200]
        # Free-form operator label used to filter and batch-act on a subset of
        # the pool. Unlike API-key whitelists, a group is display/selection
        # metadata and never changes routing by itself.
        raw_group = data.get("group")
        self.group = (raw_group if isinstance(raw_group, str) else "").strip()[:64]
        # 该账号**人工**禁用的模型名单（面板 / 接口配置）。与 weight、note 同款：
        # 随凭证档持久化 —— 这是使用者的明确意图，不该在重启后悄悄回到默认。
        #
        # 与 model_cooldowns / model_caps 那些**自动**节流区分开：那些表达「暂时
        # 不该用」（限流或额度撞线的恢复窗口），这里表达「这个号就别碰这几个
        # 模型」。典型用途：某个号在某些模型上有授权/合规限制，但同一个模型还想
        # 走别的号——那就禁这一对组合，而不是把整个号停掉。
        #
        # 模型 id 统一**小写**存储与比较（与 is_model_banned 的口径一致），
        # 只做精确匹配不做前缀：行为可预期，不会误伤同前缀的其他模型。
        raw_deny = data.get("disabledModels")
        self.disabled_models = normalise_disabled_models(raw_deny)
        # 号池归属：text=只跑文本模型，media=只跑图片/视频。老账号没有这个
        # 字段时一律留在文本号池——任意 disabledModels 都不能推断成媒体号，
        # 否则一次模型黑名单就会把正常对话账号悄悄挪走。
        ps = data.get("poolScope")
        if ps in ("text", "media"):
            self.pool_scope = ps
        else:
            self.pool_scope = wb_pool_scope.DEFAULT_SCOPE
        # Live error state, never restored from the credential file: the label
        # describes the last upstream answer, not the credential. It used to be
        # persisted and read back, so a 429 that had long since recovered came
        # back on the panel after every restart - a successful request only
        # clears it in memory, and the file is rewritten on unrelated events, so
        # a stale value could sit on disk for days. Runtime-only, like
        # model_cooldowns below; see RUNTIME_ONLY_FIELDS and VOLATILE_FIELDS.
        self.last_error = ""
        # Full upstream body behind `last_error`, for the dashboard tooltip. Kept
        # in its own runtime-only field so the visible label keeps the truncation
        # it has always had; never persisted, never exported.
        self.last_error_detail = ""
        self.cooldown_until = 0.0
        self.cooldown_at = 0.0
        self.breaker_at = 0.0
        self.degrade_at = 0.0
        self.balance_note_at = 0.0
        self._load_refresh_state(data)
        self.refresh_unsure_streak = int(data.get("refreshUnsureStreak") or 0)
        self.refresh_unsure_total = int(data.get("refreshUnsureTotal") or 0)
        self._refresh_unsure_next_at = _safe_nonneg_float(data.get("refreshUnsureNextAt"))
        self.refresh_unsure_reason = str(data.get("refreshUnsureReason") or "")
        self.refresh_unsure_exhausted = bool(data.get("refreshUnsureExhausted"))
        # 上游账号级封禁（403 / code 11140）：不是有期限的冷却，而是持久化的
        # 禁用状态。重启、刷新 token、换身份、一键测试都不能自动放回池子；
        # 只有操作者在面板手动启用才解除。旧版本的 restrictedUntil 在加载时
        # 迁移成同一状态，避免升级后把仍被封的账号重新派出去。
        self.account_banned = bool(data.get("accountBanned"))
        self.banned_at = 0.0
        try:
            self.banned_at = max(0.0, float(data.get("bannedAt") or 0))
        except (TypeError, ValueError):
            self.banned_at = 0.0
        legacy_restricted = 0.0
        try:
            legacy_restricted = max(
                0.0, float(data.get("restrictedUntil") or 0))
        except (TypeError, ValueError):
            legacy_restricted = 0.0
        if legacy_restricted > time.time():
            self.account_banned = True
            self.enabled = False
            self.tasks_enabled = False
            if not self.banned_at:
                self.banned_at = time.time()
        # 兼容旧代码/旧测试的只读属性：封禁已不再按时间自动解除。
        self.restricted_until = 0.0
        # Per-model throttling. Upstream rate limits (code 6004 "usage exceeds
        # frequency limit") apply to ONE model for one account, not to the whole
        # account: other models keep working. Cooldown the offending model only,
        # otherwise a single throttled model blackholes every request on the pool.
        # Deliberately runtime-only (not persisted): see VOLATILE_FIELDS.
        self.model_cooldowns = {}
        # 「这条冷却是上游判定额度用满（6004）」的标记：模型 -> 撞线时刻。
        # 与 model_cooldowns 同款运行时态（重启即清零），但窗口探针会把
        # 事实落在 accounts/model_windows.json 里，重启后由
        # restore_window_cooldowns() 连同冷却一起挂回来（issue #668）。
        #
        # 为什么单独一张表：凭证档的 model_caps 只覆盖免费模型（限额联动的
        # 范围），收费模型撞 6004 一样是"配额用尽"，但它不写 model_caps，
        # 于是面板把它显示成"429 临时限流（60s~10m 的短窗口）"，而真实恢复
        # 时刻在 20 小时以后。
        self.model_cap_marks = {}
        # 每个模型冷却窗口是**什么时候挂上的**（model -> epoch）。model_cooldowns
        # 只留恢复时刻，起始时刻以前被丢掉：面板因此无法如实说「限流时刻」，只能
        # 用「—」占位，把 60s 的短时 parking 和几小时的 6004 撞线画成一样。与
        # model_cooldowns 同款运行时态：重启即清零（6004 的撞线时刻另有持久化的
        # model_caps["at"]）。
        self.model_cooldowns_at = {}
# 402 (out of credits): a hard park until the next local 04:00,
        # instead of a short cooldown that would retry an empty account all
        # day. Runtime-only, like the other throttle windows; a balance
        # refresh that shows credits again lifts it early.
        self.balance_until = 0.0
# Account-level failure streaks; see the *_backoff() helpers above.
        # All runtime-only, like the other throttle windows: a restart clears
        # them and the account gets a clean slate.
        self.soft_streak = 0
        # Unscoped soft 429s keep their own counter: the two ladders must not
        # feed each other (see note_unscoped_rate).
        self.unscoped_streak = 0
        self.fails = 0
        self.degrade_count = 0
        self.breaker_until = 0.0
        self.degrade_until = 0.0
        # 最近一次记失败的时刻：FAIL_WINDOW 用它判断「连续」是否还成立。
        self.last_fail_at = 0.0
        # 最近一次软限流（429）的时刻：两条软限流阶梯用同一个时间窗。
        self.last_soft_at = 0.0
        self.credits = data.get("credits") or None
        # 到期缓存：解析 expire_time（strptime）很贵，而积分快照十几小时才换一次。
        # 缓存「绝对到期 epoch + 剩余量」，每次派发只做减法。
        self._expiry_epochs = None
        self._expiry_epochs_key = None
        # 账号档位，来自计费摘要（#505）：{paid, package, package_code,
        # protected_price, trial, checked_at, source}。企业账号不写——上游对
        # 它们的 IsPaidUser 语义还没验证过（见 _fetch_tier_summary）。
        self.tier = data.get("tier") if isinstance(data.get("tier"), dict) else None
        # Whether the upstream says this is a paid (PRO) account. The billing
        # summary is authoritative once it has answered (#505); otherwise fall
        # back to the last credits snapshot. An account that never refreshed is
        # treated as free, so a PRO-only model is not handed to it before the
        # tier is known.
        paid = self.tier_paid()
        if paid is None:
            paid = bool(self.credits.get("is_paid_user")
                        if isinstance(self.credits, dict) else False)
        self.is_paid_user = paid
        self.last_checkin = data.get("lastCheckin") or None
        self.checkin_blocked_until = _safe_nonneg_float(data.get("checkinBlockedUntil"))
        self.last_daily_chat = data.get("lastDailyChat") or None
        # 国内版每天一次的「对话活跃上报」（点亮官方 growth 连登/热力墙）上次
        # 成功的时刻；与 lastCheckin 同款：只按「今天成功过没有」做闸门。
        self.last_activity_report = data.get("lastActivityReport") or None
        self.device_id = str(data.get("deviceId") or "").strip()
        self.session_reported_fp = str(data.get("sessionReportedFp") or "")
        self.session_reported_at = float(data.get("sessionReportedAt") or 0.0)
        self.last_heartbeat_at = float(data.get("lastHeartbeatAt") or 0.0)
        self.next_heartbeat_at = 0.0
        self.heartbeat_interval = int(data.get("heartbeatInterval") or 0)
        self.heartbeat_failures = 0
        self.heartbeat_stopped = bool(data.get("refreshRevoked"))
        self.session_state = (
            "revoked" if data.get("refreshRevoked")
            else ("active" if self.last_heartbeat_at > 0 else "idle")
        )
        self.last_probe_at = 0.0
        self.last_probe_detail = ""
        # 上游「窗口额度用满」的记录（429 / code 6004）：model -> {"at": 撞线时刻,
        # "reset": 上游给的恢复时刻}。**持久化**（与其它节流窗口不同）：重启后
        # 仍然知道这个组合在恢复时间内，不用等下一次撞线才重新发现。
        # 只有带重置时刻的 6004 才记——那才是「额度用满」的可判定证据；
        # 其余 429（无重置时刻的软限流）不在这里。记录范围限免费模型
        # （FREE_CAP_MODELS，见 note_model_cap）。
        self.model_caps = {}
        for mid, entry in (data.get("modelCaps") or {}).items():
            if not isinstance(entry, dict):
                continue
            # 范围外的模型不得被记 cap：旧版本存下的（或手改的）范围外条目
            # 在加载时就丢掉，免得 restore_model_caps() 把它们又挂成禁用。
            if not is_free_cap_model(self.realm, mid):
                continue
            try:
                at = float(entry.get("at") or 0)
                reset = float(entry.get("reset") or 0)
            except (TypeError, ValueError):
                continue
            if at > 0 and reset > 0:
                self.model_caps[str(mid)] = {"at": at, "reset": reset}
        # Low-credit guard: once the balance reaches this level the account
        # stops being handed out, so it never drops to zero (a zero balance is
        # what makes the upstream start sending nagging SMS). Resolved from the
        # global setting by AccountPool.apply_reserve_credits(); 0 disables it.
        # Per-account reserveCreditsOverride (None = inherit, >= 0 = override)
        # takes precedence over the global / per-realm setting.
        self.reserve_credits_override = normalise_reserve_override(
            data.get("reserveCreditsOverride")
        )
        self.reserve_credits = (
            int(self.reserve_credits_override)
            if self.reserve_credits_override is not None
            else 0
        )
        # Expiring-credits preference: while this account's soonest-expiring
        # credit package is inside this many days, the pool hands the account
        # out before accounts whose credits lapse later, so credits about to
        # be written off get spent first. Resolved from the global setting by
        # AccountPool.apply_expiring_window(); 0 disables the preference.
        self.expiring_window_days = 0
        # 临期层里单账号的份额上限（百分比，0 = 不限）。由 settings 应用到账号上，
        # 请求路径不需要再读一次设置文件。
        self.expiring_share_cap = 0
        # Daily token guard: an account that already burned this many tokens
        # today stops being handed out, so a client that would burn the rest
        # of the day's quota rotates to another account instead of hitting
        # the upstream wall. Resolved from the global setting by
        # AccountPool.apply_daily_token_limit(); 0 disables the guard.
        # daily_tokens_today stays None until the proxy has folded the usage
        # log at least once, so a fresh process never parks anyone on an
        # unknown count.
        self.daily_token_limit = 0
        self.daily_tokens_today = None
        # Daily credit guard: paid models only. Once today's counted spend
        # reaches the limit the account keeps serving models the catalogue
        # marks free ("x0.00") and is skipped for everything else, so the
        # free tier never goes dark just because the balance is capped.
        # Resolved from the global setting by
        # AccountPool.apply_daily_credit_limit(); 0 disables the guard.
        self.daily_credit_limit = 0
        self.daily_credits_today = None
        # The realm's free model ids, pushed by the daily-credit and reserve
        # apply calls. Empty until then, and an unknown model counts as paid,
        # so both guards fail closed instead of leaking spend through unseen ids.
        self.free_models = frozenset()
        # Per-model daily guard: once ONE model burned the configured tokens
        # today the account stops being handed out for that model only -
        # every other model keeps working. Resolved from the global setting
        # by AccountPool.apply_model_daily_token_limit(); 0 disables it.
        self.model_daily_token_limit = 0
        self.model_daily_tokens = None
        # Serialise token refresh and file writes. Request threads, /health,
        # dashboard polls and the scheduler can all reach refresh()/save() for
        # the same account at once; without a lock the upstream rotates the
        # refresh token concurrently and the last writer wins, so a freshly
        # minted token can be overwritten by a stale snapshot.
        self._refresh_lock = threading.RLock()
        self._refresh_result = (0, False)
        self._save_lock = threading.Lock()
        self._retired = False
        # Guards fetch_credits(). The background refresher and the sign-in /
        # daily-activity tasks all call it, and two overlapping fetches would
        # each spend an upstream billing call and then race to publish the
        # result. Separate from _refresh_lock (token refresh) and _save_lock
        # (file write) so the three never nest into each other.
        self._credits_lock = threading.Lock()
        # Guards the local estimate written by consume_credit(). Kept apart
        # from _credits_lock because that one is held across a network call:
        # a request finishing while a refresh is in flight must not wait for
        # the upstream round-trip just to subtract its own spend.
        self._balance_lock = threading.Lock()
        self._credit_held = 0.0
        # The dashboard snapshots this state while request threads update it.
        # Keep it separate from _refresh_lock, which spans network requests.
        self._throttle_lock = threading.Lock()

    def to_dict(self):
        """Full view of the account, including live state.

        This is what an export is built from, so it carries the live error and
        cooldown for inspection. The local credential file must not: save()
        strips RUNTIME_ONLY_FIELDS before writing.
        """
        with self._throttle_lock:
            last_error = self.last_error
            cooldown_until = self.cooldown_until
            account_banned = bool(self.account_banned)
            banned_at = self.banned_at
            model_caps = {mid: dict(entry) for mid, entry in self.model_caps.items()}
            refresh_revoked = bool(self.refresh_revoked)
            last_auth_error = self.last_auth_error
            last_auth_error_at = self.last_auth_error_at
        with self._balance_lock:
            credits_copy = copy.deepcopy(self.credits)
        out = {
            "uid": self.uid,
            "nickname": self.nickname,
            "domain": self.domain,
            "realm": self.realm,
            "platform": self.platform,
            "product": self.product,
            "enterpriseId": self.enterprise_id,
            "accessToken": self.access_token,
            "refreshToken": self.refresh_token,
            "expiresAt": self.expires_at,
            "refreshExpiresAt": self.refresh_expires_at,
            "addedAt": self.added_at,
            "source": self.source,
            # 静态 API Key 账号：面板据此渲染「API Key」标签并隐藏签到/任务，
            # 导入导出也靠它把账号还原成同一类型。
            "apiKey": bool(self.is_api_key),
            "proxySlot": self.proxy_slot,
            "proxy": self.proxy_legacy,
            "enabled": self.enabled,
            "tasksEnabled": bool(self.tasks_enabled),
            "weight": self.weight,
            "reserveCreditsOverride": self.reserve_credits_override,
            "note": self.note,
            "group": self.group,
            "disabledModels": list(self.disabled_models),
            "poolScope": self.pool_scope,
            "lastError": last_error,
            "cooldownUntil": cooldown_until,
            # 持久化：上游账号封禁按小时到工作日计，重启后仍然成立（见
            # note_restricted）。导入侧不认这个字段，换机器不会把账号一起停掉。
            "accountBanned": account_banned,
            "bannedAt": banned_at,
            # 保留旧字段供老版本读取；新版本不再用它表达封禁状态。
            "restrictedUntil": 0.0,
            "credits": credits_copy,
            # 账号档位（#505）。持久化：一天一次的计费摘要结论，重启后仍然
            # 有效；导入到另一台机器时按 VOLATILE_FIELDS 丢掉，不把上一台
            # 机器的档位当成结论。
            "tier": self.tier,
            "lastCheckin": self.last_checkin,
            "lastDailyChat": self.last_daily_chat,
            "lastActivityReport": self.last_activity_report,
            # 持久化：6004 的恢复时间是上游给的事实，重启后仍然成立（见 __init__）。
            "modelCaps": model_caps,
            "refreshRevoked": refresh_revoked,
            "refreshIdentityMismatch": bool(
                getattr(self, "refresh_identity_mismatch", False)),
            "lastAuthError": last_auth_error,
            "lastAuthErrorAt": last_auth_error_at,
        }
        if self._uncertain_refresh:
            out["uncertainRefreshDigest"] = self._uncertain_refresh
            if self.auth_failed_401:
                out["uncertainAccessRejected"] = True
        if self.warmup_until > 0:
            out["warmupUntil"] = self.warmup_until
        if self.checkin_blocked_until > 0:
            out["checkinBlockedUntil"] = self.checkin_blocked_until
        if self.refresh_unsure_streak > 0 or self.refresh_unsure_total > 0:
            out["refreshUnsureStreak"] = self.refresh_unsure_streak
            out["refreshUnsureTotal"] = self.refresh_unsure_total
            out["refreshUnsureNextAt"] = self._refresh_unsure_next_at
            out["refreshUnsureReason"] = self.refresh_unsure_reason
            out["refreshUnsureExhausted"] = bool(self.refresh_unsure_exhausted)
        if self.device_id:
            out["deviceId"] = self.device_id
        if self.session_reported_fp:
            out["sessionReportedFp"] = self.session_reported_fp
        if self.session_reported_at > 0:
            out["sessionReportedAt"] = self.session_reported_at
        if self.last_heartbeat_at > 0:
            out["lastHeartbeatAt"] = self.last_heartbeat_at
        if self.heartbeat_interval > 0:
            out["heartbeatInterval"] = self.heartbeat_interval
        return out

    def in_login_warmup(self, now=None):
        """Whether this account is still inside its post-login low-priority warm-up window."""
        wu = float(getattr(self, "warmup_until", 0.0) or 0.0)
        if wu <= 0:
            return False
        ts = time.time() if now is None else float(now)
        return wu > ts

    def _throttle_snapshot(self, now):
        """Return one consistent view of account and per-model cooldowns."""
        with self._throttle_lock:
            error = self.last_error
            detail = self.last_error_detail
            deadline = max(self.cooldown_until, self.balance_until,
                           self.breaker_until, self.degrade_until)
            active = [(model, until) for model, until in self.model_cooldowns.items()
                      if until > now]
        active.sort(key=lambda pair: (pair[1], pair[0]))
        models = []
        for model, until in active:
            entry = {"model": model, "expiresAt": int(until)}
            # 这个窗口是何时挂上的：面板据此把「限流时刻」如实画出来，而不是拿
            # 「—」占位（临时 429 与 6004 撞线都由此有真实的时间语义）。
            started = self.model_cooldowns_at.get(model)
            if started:
                entry["startedAt"] = int(started)
            # 撞线时间只在 cap 还在恢复期内时带上：它同时说明这次禁用是
            # 「额度用满」（6004）而不是一次临时限流，面板据此显示两段时间。
            #
            # 两个来源：凭证档的 model_caps（免费模型，限额联动范围内），以及
            # 运行时/窗口探针记下的 model_cap_marks（任何模型，含国内版按积分
            # 计费的 deepseek-v4.1-flash）。后者补上的是"付费模型撞 6004"这个
            # 事实——不补的话面板只能写成"临时限流（60s~10m）"，而真实恢复
            # 时刻在 20 小时以后（issue #668）。
            capped_at = 0
            if self.cap_until(model, now) > 0:
                capped_at = int(self.model_caps[model]["at"])
            else:
                try:
                    capped_at = int(self.model_cap_marks.get(model) or 0)
                except (TypeError, ValueError):
                    capped_at = 0
            if capped_at:
                entry["cappedAt"] = capped_at
            models.append(entry)
        return error, deadline, models, detail

    def model_cooldowns_snapshot(self):
        """Active model cooldowns, ordered by recovery time (epoch seconds)."""
        return self._throttle_snapshot(time.time())[2]

    def _credit_guard_state(self, cfg, session=True):
        """Called under _balance_lock. consume_credit already updates remain."""
        credits = self.credits if isinstance(self.credits, dict) else {}
        remain = _guard_number(credits.get("remain"))
        hours = cfg.get("stale_hours", 0)
        if hours:
            stamp = _guard_number(credits.get("updated_at", credits.get("updated")))
            if stamp and stamp > 1e11:
                stamp /= 1000
            now = time.time()
            if remain is None or not stamp or stamp > now or now - stamp > hours * 3600:
                return "stale", None
        if remain is None:
            return "normal", None
        available = round(remain - self._credit_held, 10)
        reserve = self.reserve_credits
        threshold = cfg.get("new_session", 0) if session else 0
        below_floor = (reserve > 0 or threshold > 0) and available <= reserve
        minimum = cfg["fallback"] if cfg.get("precheck") else 0
        if below_floor or (minimum > 0 and minimum > round(available - reserve, 10)):
            return "blocked", available
        if threshold and available <= threshold:
            return "existing_only", available
        return "normal", available

    def public(self, guard_config=None):
        cfg = guard_config
        if cfg is None:
            cfg = wb_settings.credit_guard(self.accounts_dir, self.realm) if self.accounts_dir else {}
        with self._balance_lock:
            guard_state, _ = self._credit_guard_state(cfg)
            held = self._credit_held
            credit_snapshot = self.credits.copy() if isinstance(self.credits, dict) else self.credits
        exp = self.expires_at or jwt_exp(self.access_token)
        now = time.time()
        # 面板徽章与分派必须同口径：下发「当前时刻按 expire_time 算出的秒数」，
        # 让前端不再依赖快照里 0.1 天取整的 days_left。
        expiring_seconds = self.soonest_expiring_seconds()
        is_token_expired = bool(getattr(self, "token_expired", False) or (exp and exp <= now) or not self.access_token)
        last_error, deadline, models, last_error_detail = \
            self._throttle_snapshot(now)
        with self._throttle_lock:
            balance_until = float(self.balance_until or 0.0)
        refresh_expired = bool(
            (not self.is_api_key) and self.refresh_expires_at
            and self.refresh_expires_at <= now
        )
        is_non_renewable = (not self.is_api_key) and (
            not self.refresh_token or bool(self.refresh_revoked) or refresh_expired
        )
        access_token_left_seconds = (
            None if (self.is_api_key or not exp) else max(0, int(exp - now))
        )
        return {
            "uid": self.uid,
            "nickname": self.nickname or (self.uid[:8] if self.uid else "?"),
            "domain": self.domain,
            "realm": self.realm,
            "platform": self.platform,
            "product": self.product,
            "enterpriseId": self.enterprise_id,
            "enabled": bool(self.enabled),
            "tasksEnabled": bool(self.tasks_enabled),
            "weight": int(self.weight),
            "note": self.note,
            "group": self.group,
            "disabledModels": list(self.disabled_models),
            "poolScope": self.pool_scope,
            "source": self.source,
            "apiKey": bool(self.is_api_key),
            "credentialMask": self.credential_mask(),
            "proxySlot": self.proxy_slot,
            "proxy": self.proxy,
            "expiresAt": exp,
            "refreshExpiresAt": self.refresh_expires_at,
            "refreshExpired": refresh_expired,
            "expiresIn": "expired" if is_token_expired else (_human_delta(exp - time.time()) if exp else None),
            "accessTokenLeftSeconds": access_token_left_seconds,
            "tokenExpired": is_token_expired,
            "needRelogin": is_token_expired,
            "hasRefreshToken": bool(self.refresh_token),
            "refreshRevoked": bool(self.refresh_revoked),
            "refreshRevocationConfirmed": self.refresh_revocation_confirmed,
            "refreshIdentityMismatch": bool(
                getattr(self, "refresh_identity_mismatch", False)),
            "refreshUncertain": bool(self._uncertain_refresh),
            "nonRenewable": is_non_renewable,
            "authFailed401": bool(self.auth_failed_401),
            "lastAuthError": self.last_auth_error or None,
            "lastAuthErrorAt": (
                int(self.last_auth_error_at) if self.last_auth_error_at else None
            ),
            "hasDeviceToken": bool(self.device_token),
            "lastError": last_error,
            "lastErrorDetail": last_error_detail or None,
            "inCooldown": deadline > now,
            "cooldownFor": round(max(0.0, deadline - now)) or None,
            "balanceProtected": balance_until > now,
            "balanceUntil": int(balance_until) if balance_until > now else None,
            # 上游账号封禁（403 / 11140）：持久禁用，必须手动重新启用。
            "accountBanned": bool(self.account_banned),
            "bannedAt": self.banned_at or None,
            "modelCooldowns": models,
            "softStreak": int(self.soft_streak),
            "unscopedStreak": int(self.unscoped_streak),
            "breakerFor": round(max(0.0, self.breaker_until - now)) or None,
            "degradeFor": round(max(0.0, self.degrade_until - now)) or None,
            # 连续失败计数（离熔断还差几次）与最近一次失败的时间：面板用它解释
            # 「为什么这个账号被关了」，也是「一键测试」判定成功/失败的依据。
            "fails": int(self.fails),
            "failWindow": int(FAIL_WINDOW),
            "lastFailFor": (round(max(0.0, now - self.last_fail_at)) if self.last_fail_at else None),
            "addedAt": self.added_at,
            "warmupUntil": self.warmup_until if self.warmup_until > 0 else 0,
            "warmingUp": self.in_login_warmup(now),
            "warmupRemainingSeconds": (max(0, int(self.warmup_until - now))
                                       if self.in_login_warmup(now) else 0),
            "file": os.path.basename(self.path) if self.path else None,
            "credits": credit_snapshot,
            "expiringSeconds": (int(expiring_seconds) if expiring_seconds is not None else None),
            "expiringWindowDays": int(self.expiring_window_days or 0),
            # 账号档位（#505）：面板在「会员类型」旁显示包名与读取时刻。
            "tier": self.tier,
            "reserveCredits": int(self.reserve_credits or 0),
            "creditGuardState": guard_state,
            "creditHeld": round(held, 10),
            "reserveCreditsOverride": self.reserve_credits_override,
            # Account-level state, even while an explicitly free model serves.
            "reserveBlocked": self.reserve_blocked(),
            "dailyTokenLimit": int(self.daily_token_limit or 0),
            "dailyTokensToday": (int(self.daily_tokens_today)
                                 if isinstance(self.daily_tokens_today, int)
                                 else None),
            "dailyLimitBlocked": self.daily_limit_blocked(),
            "dailyCreditLimit": int(self.daily_credit_limit or 0),
            "dailyCreditsToday": (round(float(self.daily_credits_today), 2)
                                  if isinstance(self.daily_credits_today, (int, float))
                                  else None),
            "creditLimitReached": self.credit_limit_reached(),
            "modelDailyTokenLimit": int(self.model_daily_token_limit or 0),
            "modelDailyTokens": ({str(k): int(v)
                                  for k, v in self.model_daily_tokens.items()}
                                 if isinstance(self.model_daily_tokens, dict)
                                 else None),
            "lastCheckin": self.last_checkin,
            "lastDailyChat": self.last_daily_chat,
            "lastActivityReport": self.last_activity_report,
            "canCheckin": (
                self.realm in ("cn", "intl")
                and bool(get_realm_config(self.realm).get("has_checkin"))
                and not self.uses_enterprise_billing()
                and not (self.checkin_blocked_until and time.time() < self.checkin_blocked_until)
            ),
            "canDailyChat": self.realm == "intl",
            "canReportActivity": (self.realm in ("cn", "intl")
                                  and not self.uses_enterprise_billing()),
            "machineId": derive_id(self.uid, "machine"),
            "sessionId": session_id(self.uid),
            "sessionLifecycle": self.session_lifecycle_snapshot(),
        }

    def session_device_id(self):
        """Per-account device id used for official session presence reporting."""
        return (str(getattr(self, "device_id", "") or "").strip()
                or derive_id(self.uid, "device"))

    def session_report_fingerprint(self):
        return "%s %s %s %s" % (
            self.session_device_id(),
            SESSION_DEVICE_NAME_DEFAULT,
            self.uid or "",
            self.enterprise_id or "",
        )

    def session_lifecycle_snapshot(self):
        """Redacted session lifecycle view exposed to the dashboard."""
        revoked = bool(self.refresh_revoked) or self.heartbeat_stopped
        state = "revoked" if revoked else (self.session_state or "idle")
        return {
            "state": state,
            "reported": bool(self.session_reported_fp),
            "reportedAt": int(self.session_reported_at) if self.session_reported_at > 0 else None,
            "lastHeartbeatAt": int(self.last_heartbeat_at) if self.last_heartbeat_at > 0 else None,
            "nextHeartbeatAt": int(self.next_heartbeat_at) if self.next_heartbeat_at > 0 else None,
            "intervalSeconds": int(self.heartbeat_interval) if self.heartbeat_interval > 0 else None,
            "failures": int(self.heartbeat_failures),
            "stopped": bool(self.heartbeat_stopped),
            "lastProbeAt": int(self.last_probe_at) if self.last_probe_at > 0 else None,
            "lastProbeDetail": self.last_probe_detail or "",
            "supported": not bool(self.is_api_key),
        }

    def _session_presence_headers(self, include_report_headers=False):
        cfg = get_realm_config(self.realm)
        accounts_dir = (getattr(self, "accounts_dir", "")
                        or (os.path.dirname(self.path) if self.path else ""))
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": "Bearer " + str(self.access_token or ""),
            "User-Agent": cfg["billing_ua"],
        }
        domain = str(self.domain or cfg.get("domain") or "").strip()
        if self.realm == "cn" and domain in ("", "copilot.tencent.com", "www.workbuddy.cn", "www.codebuddy.cn"):
            domain = wb_identity.endpoint_for(self.realm, self.product, accounts_dir=accounts_dir)[1]
        if domain:
            headers["X-Domain"] = domain
        cn_linux = wb_identity.cn_linux_client_enabled(accounts_dir, self.realm, self.product)
        cn_legacy = wb_identity.cn_legacy_279_enabled(accounts_dir, self.realm, self.product)
        headers.update(wb_identity.desktop_client_headers(self.realm, accounts_dir=accounts_dir))
        if cn_legacy:
            headers["User-Agent"] = "WorkBuddy/" + wb_identity.desktop_version(self.realm, accounts_dir=accounts_dir)
            headers.pop("X-Device-Token", None)
            headers.pop("X-Device-Token-Error", None)
        elif cn_linux:
            headers["User-Agent"] = "WorkBuddy/" + wb_identity.desktop_version(self.realm, accounts_dir=accounts_dir)
            headers["X-Device-Token-Error"] = wb_identity.LINUX_DEVICE_TOKEN_ERROR
        elif device_token_allowed_for_realm(accounts_dir, self.realm):
            dev_tok = self._device_token()
            if dev_tok:
                headers["X-Device-Token"] = dev_tok
            elif self.realm == "cn" and not self.enterprise_id:
                headers["X-Device-Token-Error"] = wb_identity.WINDOWS_DEVICE_TOKEN_UNAVAILABLE
        if include_report_headers:
            headers.update(device_report_headers(self.session_device_id()))
        return headers

    def report_session_if_needed(self, force=False, timeout=15):
        """Send one-time official desktop session report when fingerprint changes."""
        if self.is_api_key or not self.access_token:
            return {"ok": False, "skipped": True, "reported": False}
        fp = self.session_report_fingerprint()
        if not force and self.session_reported_fp == fp:
            return {"ok": True, "skipped": True, "reported": True}
        cfg = get_realm_config(self.realm)
        url = cfg["chat_upstream"] + AUTH_SESSIONS_REPORT_PATH
        headers = self._session_presence_headers(include_report_headers=True)
        payload = http_json(url, data=b"{}", method="POST", headers=headers,
                            timeout=timeout, retries=0, proxy=self.proxy)
        if isinstance(payload, dict):
            code = payload.get("code")
            if code is not None and code != 0:
                return {"ok": False, "skipped": False, "reported": False, "code": code}
        self.session_reported_fp = fp
        self.session_reported_at = time.time()
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        return {"ok": True, "skipped": False, "reported": True}

    def send_session_heartbeat(self, probe=False, min_interval=30, force_report=False, timeout=15):
        """Report session if needed, send official desktop heartbeat, and classify state."""
        now = time.time()
        if self.is_api_key:
            self.last_probe_at = now
            self.last_probe_detail = "API Key 账号不支持桌面端会话心跳"
            return {
                "uid": self.uid, "ok": False, "state": "unsupported", "http_status": 0,
                "reported": False, "next_heartbeat_seconds": 0,
                "last_heartbeat_at": 0, "next_heartbeat_at": 0,
                "detail": self.last_probe_detail,
                "lifecycle": self.session_lifecycle_snapshot(),
            }
        if not self.access_token or self.refresh_revoked:
            self.heartbeat_stopped = True
            self.session_state = "revoked"
            self.next_heartbeat_at = 0.0
            self.last_probe_at = now
            self.last_probe_detail = "凭证已吊销或缺失，请重新登录"
            return {
                "uid": self.uid, "ok": False, "state": "revoked", "http_status": 0,
                "reported": bool(self.session_reported_fp), "next_heartbeat_seconds": 0,
                "last_heartbeat_at": int(self.last_heartbeat_at) if self.last_heartbeat_at > 0 else 0,
                "next_heartbeat_at": 0, "detail": self.last_probe_detail,
                "lifecycle": self.session_lifecycle_snapshot(),
            }

        reported = bool(self.session_reported_fp)
        try:
            rep = self.report_session_if_needed(force=force_report, timeout=timeout)
            reported = bool(rep.get("reported"))
        except urllib.error.HTTPError as exc:
            err_text = _format_http_error(exc, limit=400)
            if exc.code == 401 or _refresh_revocation_diagnostic(err_text):
                self.heartbeat_stopped = True
                self.session_state = "revoked"
                self.auth_failed_401 = True
                self.last_auth_error = "会话上报返回 401（上游已吊销或未授权）"
                self.last_auth_error_at = now
                self.next_heartbeat_at = 0.0
                self.last_probe_at = now
                self.last_probe_detail = "HTTP 401：会话已失效或被上游吊销，请重新登录"
                if self.path and os.path.exists(os.path.dirname(self.path)):
                    self.save(os.path.dirname(self.path))
                return {
                    "uid": self.uid, "ok": False, "state": "revoked", "http_status": 401,
                    "reported": reported, "next_heartbeat_seconds": 0,
                    "last_heartbeat_at": int(self.last_heartbeat_at) if self.last_heartbeat_at > 0 else 0,
                    "next_heartbeat_at": 0, "detail": self.last_probe_detail,
                    "lifecycle": self.session_lifecycle_snapshot(),
                }
        except Exception:
            pass

        cfg = get_realm_config(self.realm)
        url = cfg["chat_upstream"] + AUTH_SESSIONS_HEARTBEAT_PATH
        headers = self._session_presence_headers(include_report_headers=False)
        try:
            payload = http_json(url, data=b"{}", method="POST", headers=headers,
                                timeout=timeout, retries=0, proxy=self.proxy)
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            err_text = _format_http_error(exc, limit=400)
            if status in (404, 501):
                self.session_state = "unsupported"
                self.next_heartbeat_at = now + SESSION_HEARTBEAT_UNSUPPORTED_BACKOFF_SEC
                self.last_probe_at = now
                self.last_probe_detail = "上游返回 HTTP %d（暂不支持心跳接口）" % status
                return {
                    "uid": self.uid, "ok": False, "state": "unsupported", "http_status": status,
                    "reported": reported,
                    "next_heartbeat_seconds": SESSION_HEARTBEAT_UNSUPPORTED_BACKOFF_SEC,
                    "last_heartbeat_at": int(self.last_heartbeat_at) if self.last_heartbeat_at > 0 else 0,
                    "next_heartbeat_at": int(self.next_heartbeat_at),
                    "detail": self.last_probe_detail,
                    "lifecycle": self.session_lifecycle_snapshot(),
                }
            if status == 401 or _refresh_revocation_diagnostic(err_text):
                self.heartbeat_stopped = True
                self.session_state = "revoked"
                self.auth_failed_401 = True
                self.last_auth_error = "会话探测返回 401（上游已吊销或未授权）"
                self.last_auth_error_at = now
                self.next_heartbeat_at = 0.0
                self.last_probe_at = now
                self.last_probe_detail = "HTTP 401：会话已失效或被上游吊销，请重新登录"
                if self.path and os.path.exists(os.path.dirname(self.path)):
                    self.save(os.path.dirname(self.path))
                return {
                    "uid": self.uid, "ok": False, "state": "revoked", "http_status": status or 401,
                    "reported": reported, "next_heartbeat_seconds": 0,
                    "last_heartbeat_at": int(self.last_heartbeat_at) if self.last_heartbeat_at > 0 else 0,
                    "next_heartbeat_at": 0, "detail": self.last_probe_detail,
                    "lifecycle": self.session_lifecycle_snapshot(),
                }
            self.heartbeat_failures += 1
            step = min(self.heartbeat_failures - 1, 4)
            backoff = min(SESSION_HEARTBEAT_TRANSIENT_MAX_SEC,
                          SESSION_HEARTBEAT_TRANSIENT_BASE_SEC * (2 ** step))
            self.session_state = "error"
            self.next_heartbeat_at = now + backoff
            self.last_probe_at = now
            self.last_probe_detail = err_text[:180]
            return {
                "uid": self.uid, "ok": False, "state": "error", "http_status": status,
                "reported": reported, "next_heartbeat_seconds": int(backoff),
                "last_heartbeat_at": int(self.last_heartbeat_at) if self.last_heartbeat_at > 0 else 0,
                "next_heartbeat_at": int(self.next_heartbeat_at),
                "detail": self.last_probe_detail,
                "lifecycle": self.session_lifecycle_snapshot(),
            }
        except Exception as exc:
            self.heartbeat_failures += 1
            step = min(self.heartbeat_failures - 1, 4)
            backoff = min(SESSION_HEARTBEAT_TRANSIENT_MAX_SEC,
                          SESSION_HEARTBEAT_TRANSIENT_BASE_SEC * (2 ** step))
            self.session_state = "error"
            self.next_heartbeat_at = now + backoff
            self.last_probe_at = now
            self.last_probe_detail = _format_http_error(exc, limit=180)
            return {
                "uid": self.uid, "ok": False, "state": "error", "http_status": 0,
                "reported": reported, "next_heartbeat_seconds": int(backoff),
                "last_heartbeat_at": int(self.last_heartbeat_at) if self.last_heartbeat_at > 0 else 0,
                "next_heartbeat_at": int(self.next_heartbeat_at),
                "detail": self.last_probe_detail,
                "lifecycle": self.session_lifecycle_snapshot(),
            }

        server_sec = 0
        if isinstance(payload, dict):
            raw_next = payload.get("next_heartbeat_seconds")
            if raw_next is None and isinstance(payload.get("data"), dict):
                raw_next = payload["data"].get("next_heartbeat_seconds")
            if isinstance(raw_next, (int, float)) and not isinstance(raw_next, bool):
                if math.isfinite(float(raw_next)) and float(raw_next) > 0:
                    server_sec = max(SESSION_HEARTBEAT_MIN_SERVER_SEC,
                                     min(SESSION_HEARTBEAT_MAX_SERVER_SEC, int(raw_next)))
        floor_sec = max(SESSION_HEARTBEAT_MIN_SERVER_SEC,
                        min(SESSION_HEARTBEAT_MAX_SERVER_SEC, int(min_interval or 30)))
        delay = max(floor_sec, server_sec) if server_sec else floor_sec
        self.heartbeat_failures = 0
        self.heartbeat_stopped = False
        self.session_state = "active"
        self.last_heartbeat_at = now
        self.next_heartbeat_at = now + delay
        self.heartbeat_interval = int(server_sec or delay)
        self.last_probe_at = now
        self.last_probe_detail = "会话正常（下次心跳 %ds）" % delay
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        return {
            "uid": self.uid, "ok": True, "state": "active", "http_status": 200,
            "reported": reported, "next_heartbeat_seconds": int(delay),
            "last_heartbeat_at": int(self.last_heartbeat_at),
            "next_heartbeat_at": int(self.next_heartbeat_at),
            "detail": self.last_probe_detail,
            "lifecycle": self.session_lifecycle_snapshot(),
        }

    def credential_mask(self):
        """脱敏后的凭证：静态 Key 显示 `ck_<id>.***`，OAuth token 不回显。

        OAuth token 是一串完整可用的凭证，面板从来没有展示过它，这里继续
        返回空串而不是「前四位 + 后四位」——那已经足够在日志里定位，也足够
        让人误以为面板可以拿回原值。
        """
        if not self.is_api_key:
            return ""
        token = str(self.access_token or "")
        head = token.split(".", 1)[0]
        return (head + ".***") if head else "***"

    def probe_api_key(self, timeout=15):
        """用企业额度端点验一次这个 Key 是否有效。

        静态 Key 没有任何本地可校验的签名字段，唯一可靠的验证就是拿它打一次
        真实端点。加账号时必须先探再落盘：探测失败的 key 进了池子，选号侧会
        反复选中它、每次失败都要冷却换号，表象是「网关时好时坏」。
        """
        if not self.is_api_key:
            return {"ok": False, "error": "not an API key"}
        url = get_realm_config("cn")["billing_upstream"] + ENTERPRISE_USAGE_PATH_V2
        headers = {
            "Authorization": "Bearer " + str(self.access_token or ""),
            # 官方 CLI 两个头都发；这里同样两个都给，省得探测通过、真跑却
            # 因为少了另一个头被判成不同的调用方。
            "X-API-Key": str(self.access_token or ""),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": get_realm_config("cn")["chat_ua"],
        }
        try:
            res = http_json(url, data=b"{}", method="POST", headers=headers,
                            timeout=timeout, proxy=self.proxy)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not isinstance(res, dict) or res.get("code") != 0:
            return {"ok": False,
                    "error": "code %s: %s" % (res.get("code"), res.get("msg"))}
        data = res.get("data") or {}
        return {"ok": True, "used": data.get("credit"),
                "limit": data.get("limitNum"),
                "cycle_end": data.get("cycleEndTime")}

    def validate_upstream_account(self, timeout=15):
        """Upstream account-info validation (/v2/plugin/account)."""
        try:
            return fetch_upstream_account(self, timeout=timeout)
        except Exception as exc:
            return {"ok": False, "uid": self.uid, "upstreamUid": "",
                    "matches": False, "error": str(exc)[:200]}

    def validate_upstream_accounts(self, timeout=15):
        """Upstream account-list validation (/v2/plugin/accounts)."""
        try:
            return fetch_upstream_accounts(self, timeout=timeout)
        except Exception as exc:
            return {"ok": False, "uid": self.uid, "accounts": [], "present": False,
                    "error": str(exc)[:200]}

    def web_session_login(self, timeout=15):
        """Fetch and store the web-console session cookie for this account."""
        import wb_web_session
        return wb_web_session.refresh_web_session(self, timeout=timeout)

    def web_session_validate(self, timeout=15):
        """Validate the stored web-console session cookie."""
        import wb_web_session
        return wb_web_session.validate_web_session(self, timeout=timeout)

    @property
    def refresh_revocation_confirmed(self):
        # Older files also set refreshRevoked for an ambiguous invalid_grant.
        return self.refresh_revoked and bool(_refresh_revocation_diagnostic(self.last_auth_error))

    @property
    def credential_usable(self):
        """Credential is alive enough to answer a direct upstream call.

        Representative selection (catalog refresh, health summaries, media
        catalogue) must not pick a disabled or upstream-revoked account just
        because it sorts first: the upstream then answers 401 and the whole
        refresh fails even while healthy accounts sit unused behind it. This
        mirrors the base gate of ready() but never triggers a network refresh.
        """
        return (self.enabled and bool(self.access_token)
                and not getattr(self, "token_expired", False)
                and not self.refresh_revocation_confirmed)

    def _load_refresh_state(self, data):
        self._uncertain_refresh = ""
        if data.get("uncertainRefreshDigest") and self.refresh_token and (
                data["uncertainRefreshDigest"] == self._refresh_digest()):
            self._uncertain_refresh = data["uncertainRefreshDigest"]
        self.refresh_revoked = bool(data.get("refreshRevoked")) and not self.is_api_key
        # P0: 刷新返回了不同身份（uid 变了）的凭证 → 拒绝写入并标记需重新登录。
        # 与 refreshRevoked 同款：本地持久化、导入时不信任（VOLATILE_FIELDS）。
        self.refresh_identity_mismatch = (
            bool(data.get("refreshIdentityMismatch")) and not self.is_api_key)
        error = str(data.get("lastAuthError") or "")
        diagnostic = _refresh_revocation_diagnostic(error) if self.refresh_revoked else ""
        dead_session = self.refresh_revoked and any(
            phrase in error.lower() for phrase in _REFRESH_DEAD_PHRASES
        )
        self.last_auth_error = diagnostic or error[:500]
        # A future local exp does not override an explicit upstream revocation
        # or a dead-session phrase recorded when refresh failed.
        self.token_expired = (not self.access_token or bool(diagnostic)
                              or dead_session or self.refresh_identity_mismatch)
        self.auth_failed_401 = diagnostic.startswith("HTTP 401") or bool(
            self._uncertain_refresh and data.get("uncertainAccessRejected") is True)
        if diagnostic:
            self.enabled = False
        try:
            self.last_auth_error_at = max(
                0.0, float(data.get("lastAuthErrorAt") or 0))
        except (TypeError, ValueError):
            self.last_auth_error_at = 0.0

    def sync_managed_credential(self):
        """Read a completed Go rotation before starting a background operation."""
        if os.environ.get("WB_GO_PARENT") != "1" or self.is_api_key:
            return True
        if not self.path or os.path.islink(self.path):
            return False
        try:
            # Go replaces the document atomically. Never hold the sidecar lock
            # over a network call; save() locks and checks again before writing.
            with self._save_lock:
                self._sync_managed_credential(self.path)
                return bool(self.access_token and not self.refresh_revocation_confirmed and
                            (not self.expires_at or self.expires_at > time.time()))
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def _sync_managed_credential(self, path):
        # New imports have no previous file binding. For an existing binding,
        # keep Go's latest rotation when saving an unrelated panel preference.
        if not self.path or self.is_api_key:
            return
        with open(path, encoding="utf-8-sig") as source:
            data = json.load(source)
        if data.get("uid") != self.uid or not data.get("accessToken"):
            raise ValueError("managed account changed")
        if (self.access_token, self.refresh_token) != (data["accessToken"], data.get("refreshToken", "")):
            self.access_token = data["accessToken"]
            self.refresh_token = data.get("refreshToken", "")
            self.expires_at = normalize_epoch(data.get("expiresAt")) or jwt_exp(self.access_token)
            self._load_refresh_state(data)
        elif data.get("refreshRevoked"):
            # A failed Go refresh changes the diagnosis but not the token pair.
            self._load_refresh_state(data)

    def save(self, directory, *, replace_credentials=False, _before_write=None):
        os.makedirs(directory, exist_ok=True)
        safe_uid = re.sub(r"[^A-Za-z0-9_-]", "_", str(self.uid or "")).strip("_ ")
        name = (safe_uid or uuid.uuid4().hex) + ".json"
        path = os.path.abspath(os.path.join(directory, name))
        if not path.startswith(os.path.abspath(directory)):
            raise ValueError("invalid path for account save")
        # A unique temp name plus a per-account lock: two threads saving the
        # same account used to share "<uid>.json.tmp", so one could truncate
        # the file the other was still writing and the loser's os.replace()
        # then failed with ENOENT.
        managed = os.environ.get("WB_GO_PARENT") == "1"
        if managed and self.path:
            bound = os.path.abspath(self.path)
            if (os.path.dirname(bound) != os.path.abspath(directory)
                    or os.path.islink(bound) or not bound.endswith(".json")):
                raise ValueError("invalid managed account path")
            path = bound
        with _account_path_lock(directory, self.uid), self._save_lock, (_managed_account_lock(directory, self.uid) if managed else nullcontext()):
            if getattr(self, "_retired", False):
                return self.path
            if managed and not replace_credentials:
                self._sync_managed_credential(path)
            undo = _before_write(self) if _before_write is not None else None
            tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
            try:
                payload = self.to_dict()
                # Live error/cooldown state stays out of the credential file;
                # writing it is what made a long-recovered 429 label reappear on
                # every restart (see RUNTIME_ONLY_FIELDS).
                for field in RUNTIME_ONLY_FIELDS:
                    payload.pop(field, None)
                if self.device_token:
                    payload["deviceToken"] = self.device_token
                else:
                    payload.pop("deviceToken", None)
                    payload.pop("device_token", None)
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                os.replace(tmp, path)
            except Exception:
                if undo is not None:
                    try:
                        undo()
                    except Exception:
                        pass
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
                raise
        self.path = path
        return path

    def delete(self):
        if self.path and os.path.exists(self.path):
            if os.environ.get("WB_GO_PARENT") == "1":
                with _managed_account_lock(os.path.dirname(self.path), self.uid):
                    os.remove(self.path)
            else:
                os.remove(self.path)

    def reserve_blocked(self, model=None):
        """True when the low-credit guard should keep this account off `model`.

        Only a *known* balance can block: an account whose credits were never
        fetched stays usable, otherwise a fresh install would look empty.
        A positive reserve exempts models the realm catalogue marks free;
        paid, unknown, and model-less calls retain the account-level guard.
        """
        reserve = int(self.reserve_credits or 0)
        if reserve <= 0:
            return False
        if model and self.model_is_free(model):
            return False
        credits = self.credits
        if not isinstance(credits, dict):
            return False
        remain = credits.get("remain")
        if remain is None:
            return False
        try:
            remain = int(remain)
        except (TypeError, ValueError):
            return False
        return remain <= reserve

    def consume_credit(self, amount):
        """Subtract what this request actually cost from the cached balance.

        The background refresher is the source of truth, but it visits one
        account per tick (30 minutes by default). On a large pool a balance
        can therefore be hours old, and reserve_blocked() would keep handing
        the account out until it reached zero (#442). Every finished request
        carries the upstream's own ``credit``, so the guard can stay honest
        between refreshes; the next fetch overwrites this estimate with the
        real number.

        Never raises: a missing/unknown balance simply stays unknown, and the
        result is clamped at zero so a single expensive request cannot make
        the panel show a negative remainder.
        """
        try:
            amount = float(amount or 0)
        except (TypeError, ValueError):
            return
        if amount <= 0:
            return
        with self._balance_lock:
            credits = self.credits
            if not isinstance(credits, dict):
                return
            try:
                remain = float(credits.get("remain"))
            except (TypeError, ValueError):
                return
            try:
                used = float(credits.get("used") or 0)
            except (TypeError, ValueError):
                used = 0.0
            try:
                size = float(credits.get("size") or 0)
            except (TypeError, ValueError):
                size = 0.0
            remain = max(0.0, remain - amount)
            used += amount
            credits["remain"] = round(remain, 2)
            credits["used"] = round(used, 2)
            if size > 0:
                credits["remain_percent"] = "%.1f%%" % (remain / size * 100.0)
                credits["used_percent"] = "%.1f%%" % (min(used, size) / size * 100.0)

    def soonest_expiring_days(self):
        """Days until the earliest credit package that still has credits left.

        None when nothing can be said: no credit data, no package with a
        usable remainder, or an end date the upstream never gave.

        Packages the upstream never really expires are skipped. The enterprise
        quota resets its allowance rather than voiding it, and the free plan /
        trial packs carry a deduction deadline years out, so both are marked
        `no_expiry` where they are built. Treating either as an expiry would
        make those accounts look permanently "about to lapse" - the free plan
        would even look urgent at every month end, when its billing cycle rolls
        over but its credits keep working.
        """
        credits = self.credits
        if not isinstance(credits, dict):
            return None
        soonest = None
        for package in (credits.get("packages") or []):
            if not isinstance(package, dict):
                continue
            if not is_credit_unit(package.get("unit")):
                continue
            # `no_expiry` is the general rule; the package_code check is a
            # belt-and-braces guard for credit blobs written before the flag
            # existed, which are still on disk until the next refresh.
            if package.get("no_expiry"):
                continue
            if package.get("package_code") == "enterprise":
                continue
            if package.get("is_expired"):
                continue
            days = package.get("days_left")
            remain = package.get("remain")
            if not isinstance(days, (int, float)) or days < 0:
                continue
            if not isinstance(remain, (int, float)) or remain <= 0:
                continue
            if soonest is None or days < soonest:
                soonest = float(days)
        return soonest

    def soonest_expiring_remain(self):
        """How many credits the soonest-lapsing package still holds.

        The companion of `soonest_expiring_days()`: that one says *when* the
        first package lapses, this one says *how much* is still unspent in it.
        Scheduling separately scores all live packages in the window.
        """
        credits = self.credits
        if not isinstance(credits, dict):
            return None
        soonest = None
        remain_of_soonest = None
        for package in (credits.get("packages") or []):
            if not isinstance(package, dict):
                continue
            if not is_credit_unit(package.get("unit")):
                continue
            if package.get("no_expiry"):
                continue
            if package.get("package_code") == "enterprise":
                continue
            if package.get("is_expired"):
                continue
            days = package.get("days_left")
            remain = package.get("remain")
            if not isinstance(days, (int, float)) or days < 0:
                continue
            if not isinstance(remain, (int, float)) or remain <= 0:
                continue
            if soonest is None or days < soonest:
                soonest = float(days)
                remain_of_soonest = float(remain)
        return remain_of_soonest

    def _expiry_epochs_cached(self):
        """[(epoch, remain)] for funded packages, parsed once per snapshot.

        Parsing ``expire_time`` with ``strptime`` on every pick cost ~30ms for a
        7-account pool (521 packages). The credit blob only changes when
        ``credits`` is replaced, so cache the absolute epochs and key the cache
        on the blob's own fingerprint; every pick then just subtracts the clock.

        Packages without ``expire_time`` fall back to ``days_left``, which was
        measured at the snapshot's ``updated_at`` - so anchor it there instead of
        pretending it counts from now (a 12h-old snapshot would otherwise look
        12h less urgent than it is).
        """
        credits = self.credits
        if not isinstance(credits, dict):
            return []
        packages = credits.get("packages") or []
        key = (credits.get("updated_at"), len(packages),
               credits.get("remain"), credits.get("used"))
        if self._expiry_epochs_key == key and self._expiry_epochs is not None:
            return self._expiry_epochs
        stamp = credits.get("updated_at")
        base = float(stamp) if isinstance(stamp, (int, float)) else time.time()
        out = []
        for package in packages:
            if not isinstance(package, dict):
                continue
            if not is_credit_unit(package.get("unit")):
                continue
            if package.get("no_expiry") or package.get("package_code") == "enterprise":
                continue
            if package.get("is_expired"):
                continue
            # 只有 status=0（或字段缺失的老数据）才是「还能扣减」的包；其它
            # 状态（含 3=已用尽/作废）一律不参与临期判定——宁可少算，也不能
            # 把冻结/作废的包当成「快到期、先用掉」。
            status = package.get("status", 0)
            if status not in (0, None):
                continue
            remain = package.get("remain")
            if not isinstance(remain, (int, float)) or remain <= 0:
                continue
            epoch = _package_expire_epoch(package)
            if epoch is None:
                days = package.get("days_left")
                if isinstance(days, (int, float)) and days >= 0:
                    epoch = base + float(days) * 86400.0
            if epoch is None:
                continue
            out.append((epoch, float(remain)))
        self._expiry_epochs = out
        self._expiry_epochs_key = key
        return out

    def live_expiring_packages(self):
        """[(seconds_left, remain)] for packages that still hold credits."""
        now = time.time()
        out = []
        for epoch, remain in self._expiry_epochs_cached():
            seconds = epoch - now
            if seconds <= 0:
                continue
            out.append((seconds, remain))
        return out

    def soonest_today_expiring_ts(self, now=None):
        """Soonest Unix expiry timestamp before China midnight (UTC+8), or None."""
        now_ts = time.time() if now is None else float(now)
        now_cn = datetime.datetime.fromtimestamp(now_ts, tz=_CN_TZ)
        end_of_today = datetime.datetime(
            now_cn.year, now_cn.month, now_cn.day, 23, 59, 59, tzinfo=_CN_TZ
        ).timestamp()
        best = None
        for epoch, remain in self._expiry_epochs_cached():
            if remain <= 0 or epoch <= now_ts or epoch > end_of_today:
                continue
            if best is None or epoch < best:
                best = epoch
        return best

    def soonest_expiring_info(self):
        """(seconds_left, remain) of the soonest-lapsing funded package, or None."""
        best = None
        for seconds, remain in self.live_expiring_packages():
            if best is None or seconds < best[0] or (seconds == best[0] and remain > best[1]):
                best = (seconds, remain)
        return best

    def soonest_expiring_seconds(self):
        """Seconds until the earliest still-funded package lapses, or None."""
        info = self.soonest_expiring_info()
        return info[0] if info else None

    def soonest_expiring_remain_live(self):
        """Credits still held by that soonest-lapsing package, or None."""
        info = self.soonest_expiring_info()
        return info[1] if info else None

    def expiring_fade_fraction(self):
        """Stable width of the fade band just outside the window: 10%..20%.

        The width is derived from the uid, so it is "random" across accounts
        (mean 15%) but fixed for one account across restarts and refreshes -
        accounts do not enter the band in lock-step, and tests stay reproducible.
        """
        uid = str(self.uid or "")
        code = zlib.crc32(uid.encode("utf-8")) & 0xFFFFFFFF
        return 0.10 + 0.10 * (code / 4294967295.0)

    def in_expiring_fade(self):
        """True inside the buffer band just outside the window.

        The band softens the window cliff: an account a minute past the window
        still gets a small share instead of dropping to plain rotation.
        """
        try:
            window = int(self.expiring_window_days or 0)
        except (TypeError, ValueError):
            window = 0
        window = max(0, min(30, window))
        if window <= 0:
            return False
        seconds = self.soonest_expiring_seconds()
        if seconds is None:
            return False
        window_sec = window * 86400.0
        return window_sec < seconds <= window_sec * (1.0 + self.expiring_fade_fraction())

    def in_expiring_window(self):
        """True when this account should jump the dispatch queue.

        The window is compared against the account's real soonest expiry
        (computed from ``expire_time`` in +08:00), not the snapshot's rounded
        ``days_left``. It is clamped to 0..30 days so a typo cannot put the whole
        pool "in the window" and flatten the preference. Unknown or missing
        credit data is never a preference.
        """
        try:
            window = int(self.expiring_window_days or 0)
        except (TypeError, ValueError):
            window = 0
        window = max(0, min(30, window))
        if window <= 0:
            return False
        seconds = self.soonest_expiring_seconds()
        # 大 epoch 相减会有 µs 级浮点误差：恰好落在窗口边界的包不能被误差
        # 判成窗外，给半秒容差（语义上「满 N 天」仍然算在窗口内）。
        return seconds is not None and seconds <= window * 86400.0 + 0.5

    def daily_limit_blocked(self):
        """True when today's counted usage has reached the configured limit.

        Only a *counted* day can block: until the proxy has folded the usage
        log once, the count is None and the account stays usable.
        """
        try:
            limit = int(self.daily_token_limit or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            return False
        used = self.daily_tokens_today
        if used is None:
            return False
        try:
            return int(used) >= limit
        except (TypeError, ValueError):
            return False

    def model_is_free(self, model):
        """True when the realm catalogue marks `model` as a free one."""
        if not model or not self.free_models:
            return False
        if model in self.free_models:
            return True
        low = str(model).strip().lower()
        if not low:
            return False
        return any(str(entry).strip().lower() == low
                   for entry in self.free_models)

    def credit_limit_reached(self):
        """True when today's counted spend reached the daily credit limit.

        The account-level fact, independent of which model is asked for:
        ready() pairs it with model_is_free() so free models keep serving,
        and the dashboard shows it as the guard's state.
        """
        try:
            limit = int(self.daily_credit_limit or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            return False
        used = self.daily_credits_today
        if used is None:
            return False
        try:
            return float(used) >= limit
        except (TypeError, ValueError):
            return False

    def credit_limit_blocked(self, model=None):
        """True when the credit guard should keep this account off `model`.

        A free model stays available even after the cap is reached - that is
        the point of the guard. Without a model to judge (model is None) the
        account is not blocked here, because the caller cannot know whether
        the request would spend anything.
        """
        if not model or self.model_is_free(model):
            return False
        return self.credit_limit_reached()

    def note_model_cap(self, model, reset_at, now=None):
        """记下「这个模型的窗口额度被上游判定用满」（429 / code 6004）。

        持久化：6004 带的重置时刻是上游给的事实，跨重启仍然成立——否则重启后
        要等到下一次撞线才重新发现，而那个组合本来就在恢复时间内。返回是否新记
        （重复撞同一个窗口不算新，避免每次都重写凭证档）。

        只记免费模型（FREE_CAP_MODELS）：限额联动仅覆盖它们，范围外的模型
        即使收到 6004 也不写 cap、不跨重启禁用，只保留调用方给的运行时冷却。
        """
        if not model or not reset_at:
            return False
        if not is_free_cap_model(self.realm, model):
            return False
        now = time.time() if now is None else now
        try:
            reset = float(reset_at)
        except (TypeError, ValueError):
            return False
        with self._throttle_lock:
            old = self.model_caps.get(model)
            if old is not None and float(old.get("reset") or 0) == reset:
                # 同一个窗口的重复撞线：不用重写凭证档，但冷却要重新挂上——
                # 中间可能被换身分之类的清理顺手清掉过；挂不回来，这个窗口
                # 就一直不会被禁用（真机实测）。
                if self.model_cooldowns.get(model, 0.0) < reset:
                    self.model_cooldowns[model] = reset
                return False
            self.model_caps[model] = {"at": now, "reset": reset}
            # 恢复时间之前这个模型接不了单：挂上模型冷却，分派与账号行因此
            # 立刻反映（重启后由 restore_model_caps() 重新挂）。
            self.model_cooldowns[model] = max(self.model_cooldowns.get(model, 0.0), reset)
        return True

    def cap_until(self, model, now=None):
        """这个模型处于「上游判定额度用满」状态的截止时刻；不在其中返回 0。"""
        entry = self.model_caps.get(model)
        if not isinstance(entry, dict):
            return 0.0
        now = time.time() if now is None else now
        try:
            reset = float(entry.get("reset") or 0)
        except (TypeError, ValueError):
            return 0.0
        return reset if reset > now else 0.0

    def capped_model_names(self, now=None):
        """此刻仍在恢复时间内的模型（上游判定额度用满）。"""
        now = time.time() if now is None else now
        return sorted(mid for mid in self.model_caps
                      if self.cap_until(mid, now) > 0)

    def restore_model_caps(self, now=None):
        """重启后把仍在恢复时间内的 6004 重新挂成模型冷却。

        6004 的恢复时间跨重启有效，而模型冷却是纯内存的——不挂回来的话，重启
        会让这些组合重新接单，直到下一次撞 429 才又停。范围检查再过一道：
        加载端已丢弃范围外的 cap，这里兜住直接写 model_caps 的调用方。
        """
        now = time.time() if now is None else now
        restored = []
        with self._throttle_lock:
            for mid, entry in self.model_caps.items():
                if not is_free_cap_model(self.realm, mid):
                    continue
                try:
                    reset = float(entry.get("reset") or 0)
                except (TypeError, ValueError):
                    continue
                if reset <= now:
                    continue
                if self.model_cooldowns.get(mid, 0.0) < reset:
                    self.model_cooldowns[mid] = reset
                    restored.append(mid)
        return sorted(restored)

    def model_token_limit_blocked(self, model=None):
        """True when `model` already burned its daily token budget today.

        Only the named model is refused; the account's other models keep
        working, and an uncounted model never blocks.
        """
        try:
            limit = int(self.model_daily_token_limit or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0 or not model:
            return False
        per = self.model_daily_tokens
        if not isinstance(per, dict):
            return False
        used = per.get(model)
        if used is None:
            return False
        try:
            return int(used) >= limit
        except (TypeError, ValueError):
            return False

    def blocked_model_names(self):
        """The models currently out of budget, as a set.

        Used by AccountPool.apply_model_daily_token_limit() to log only the
        models whose state actually changed instead of one line per model
        on every refresh.
        """
        per = self.model_daily_tokens
        if not isinstance(per, dict):
            return set()
        out = set()
        for mid, used in per.items():
            if self.model_token_limit_blocked(mid):
                out.add(mid)
        return out

    def model_cooldown_until(self, model=None):
        """这个模型当前的冷却截止时刻（没有冷却则 0）。"""
        if not model:
            return 0.0
        try:
            return float((self.model_cooldowns or {}).get(model, 0.0))
        except (AttributeError, TypeError, ValueError):
            return 0.0

    def blocked_by_model_cooldown(self, model=None, now=None):
        """这个账号此刻是不是"只因为这个模型还在上游限流窗口里"而不可用。

        模型冷却是上游自己的回答："这个模型的窗口用满了，到 T 重置"。凭证本身
        没问题，账号池也没有坏，只是在等。因此池级报错要说清"在等什么、等到
        什么时候"，而不是报成"没有可用账号"（issue #665）。

        判定与 `ready()` 同序（人工黑名单 → 档位 → 余额保留 → 日限额 → 积分
        限额 → 模型日限额），只是把"临期凭证"那条排除在外：刷新是网络动作，
        这条判断要保持只读。
        """
        now = time.time() if now is None else now
        if not model:
            return False
        if self.model_cooldown_until(model) <= now:
            return False
        if not self.enabled or not self.access_token \
                or getattr(self, "token_expired", False):
            return False
        if self.model_disabled(model):
            return False
        if (not getattr(self, "is_paid_user", False)
                and wb_tiers.requires_pro(model, self.realm)):
            return False
        if self.reserve_blocked(model):
            return False
        if self.daily_limit_blocked():
            return False
        if self.credit_limit_blocked(model):
            return False
        if self.model_token_limit_blocked(model):
            return False
        return True

    def unavailable_reason(self, model=None):
        """这个账号此刻为什么接不了单；可用时返回空字符串。

        `ready()` 是个布尔判断：池子被抽干的时候它只能说「不行」，说不清有几个
        账号、各自卡在哪一条。生产上出现「明明有 9 个账号却报没有可用账号」时，
        缺的就是这句话——判定顺序与 ready() 保持一致，所以报出来的原因就是它
        拒绝的原因（唯一不覆盖的是临期凭证那条：它会真的发起刷新，诊断路径上
        不该顺带打上游）。
        """
        if self.account_banned:
            return "账号封禁（需手动启用）"
        if not self.enabled:
            return "已停用"
        if not self.access_token:
            return "无凭证"
        if getattr(self, "token_expired", False):
            return "凭证已过期"
        # 与 ready() 同序：人工黑名单排在所有「暂时不可用」之前，所以
        # 「所有账号都禁用了这个模型」时，池子抽干的报错里会逐个号写明原因。
        if self.model_disabled(model):
            return "该模型已被人工禁用"
        if (model and not getattr(self, "is_paid_user", False)
                and wb_tiers.requires_pro(model, self.realm)):
            return "该模型仅限 PRO 账号"
        now = time.time()
        # 四种惩罚的到期时间各走各的，谁把时间推得最远就报谁：只报「冷却」
        # 会让人往 429 的方向查，而实际可能是上游连续断连触发的熔断（30 分钟
        # 起，与账号本身无关），或者余额保护这类完全不同的原因。
        penalties = [("熔断", self.breaker_until), ("降权", self.degrade_until),
                     ("软限流冷却", self.cooldown_until)]
        if not (model and self.model_is_free(model)):
            penalties.append(("余额保护", self.balance_until))
        if model:
            penalties.append(("模型 %s 冷却" % model, self.model_cooldowns.get(model, 0.0)))
        label, until = max(penalties, key=lambda item: item[1])
        if until > now:
            # 剩余时间要精确到秒：还剩 42 秒时写「0 min」，读起来就是「已经该能用
            # 了却还被挡着」——生产日志里那串「软限流冷却 剩余 0 min」就是这么
            # 来的。连续次数一并带上，才看得出是在升级还是刚开始。
            streak = ""
            if label == "软限流冷却" and self.soft_streak > 1:
                streak = "（连续第 %d 次）" % self.soft_streak
            elif label.startswith("模型") and self.unscoped_streak > 1:
                streak = "（连续第 %d 次）" % self.unscoped_streak
            return "%s 剩余 %s%s" % (label, _human_left(until - now), streak)
        if self.reserve_blocked(model):
            return "余额低于保留线"
        if self.daily_limit_blocked():
            return "今日 Token 额度用尽"
        if self.credit_limit_blocked(model):
            return "今日积分额度用尽"
        if self.model_token_limit_blocked(model):
            return "该模型今日额度用尽"
        exp = self.expires_at or jwt_exp(self.access_token)
        if exp and exp - now <= 120:
            return "凭证已过期"
        return ""

    def model_disabled(self, model):
        """这个账号被人工禁用了该模型？空名单恒为 False。

        与自动节流区分：`model_cooldowns` / `model_caps` 表达「暂时不该用」，
        这里是使用者明确指定的「这个号就别碰这几个模型」。精确匹配（名单在
        加载时已按小写归一），不做前缀匹配。
        """
        if not model or not self.disabled_models:
            return False
        return str(model).strip().lower() in self.disabled_models

    def ready(self, model=None, refresh=True, skip_reserve=False):
        if (self._retired or self.account_banned or not self.enabled
                or not self.access_token or getattr(self, "token_expired", False)):
            return False
        # 人工黑名单排在最前：它是静态配置（最便宜），而且在语义上优先于所有
        # 「暂时不可用」的判断 —— 被禁用的模型不该因为账号恰好恢复了就漏进来。
        if self.model_disabled(model):
            return False
        # A PRO-only model must not be served by a free account: the upstream
        # answers 11158, which used to be discovered only after spending the
        # request. An unknown tier map returns False, so this is a no-op until
        # the catalogue has delivered modelTiers.
        if (model and not getattr(self, "is_paid_user", False)
                and wb_tiers.requires_pro(model, self.realm)):
            return False
        if self.throttle_wait(model=model) > 0:
            return False
        # A positive reserve stops paid requests below the floor; catalogue-
        # free models cannot spend the balance this guard protects.
        if not skip_reserve and self.reserve_blocked(model):
            return False
        # Today's token budget is spent: keep the seat for tomorrow instead
        # of letting the upstream answer 429 for the rest of the day.
        if self.daily_limit_blocked():
            return False
        # The day's credit spend reached the cap: paid models stop, free
        # ones keep serving (see credit_limit_blocked).
        if self.credit_limit_blocked(model):
            return False
        # One model out of budget does not take the account with it: only
        # that model is refused here.
        if self.model_token_limit_blocked(model):
            return False
        observed = self._refresh_result
        exp = self.expires_at or jwt_exp(self.access_token)
        if self._uncertain_refresh or self.refresh_revoked:
            return (not exp or exp > time.time()) and not self.auth_failed_401
        if not exp:
            return True
        remaining = exp - time.time()
        if remaining > 120:
            return True
        if remaining > 0:
            # Refresh is a last resort and its result decides availability.
            # Returning True unconditionally here kept handing out an account
            # whose token was about to expire, so requests went upstream with a
            # stale credential and came back 401/403.
            if not refresh:
                # 只读口径（/health 的按模型统计）：不发起刷新，也不把"快到期"
                # 算成不可用。刷新是网络动作，探针不该因它抖动，也不该把一
                # 次失败放大成每个模型一次重试。
                return True
            return prepare_refresh(self, observed)() or (
                bool(self._uncertain_refresh) and exp > time.time()
                and not self.auth_failed_401 and not self._retired)
        if not refresh:
            return True
        return prepare_refresh(self, observed)()

    def is_cli_identity(self):
        """出站身份是不是官方 CodeBuddy CLI（决定 chat 的 wire 形态）。"""
        return self.product == wb_identity.PRODUCT_CLI

    def headers(self, purpose="chat", session_key=None, turn_request_id=None,
                model=None, conversation_id=None, media_identity=None):
        """组出这一轮的出站标头。

        chat 用途走 wb_identity（CLI 头 / WorkBuddy 头 / VSCode 头，可切换）；
        billing 用途维持原本的轻量标头，计费端点不吃那套身分；media 用途复用
        chat 那份身分再加三个媒体端点特有的头（生图 / 生视频的 /v2/images/*、
        /v2/videos/*），见该分支里的注释。

        `model` / `conversation_id` 只对 chat 用途有意义：官方 VSCode 扩展在
        model 请求上带 `X-Model-ID`（值就是本次 model），`X-Conversation-ID`
        按会话稳定；计费端点不吃这套身分，两个参数在 billing 路径上被忽略。

        chat 标头按 5.8.4 抓包对齐：官方对话请求不带 X-Machine-ID /
        X-Session-ID（那两个只用于反馈上报），所以这里也不再发——之前发的
        是每个账号恒定的派生值，反而是一处「网关特征」。

        CLI 身份另按官方 CodeBuddy CLI 2.191.3 对齐：它的 chat 请求由 OpenAI
        Node SDK 发出，没有 Origin / Referer / X-CodeBuddy-Request /
        Accept-Language 这些浏览器头，Accept 就是 application/json；CLI 包里
        也没有设备 token 逻辑，所以 CLI 身份不发 X-Device-Token。

        session_key / turn_request_id 只影响 CLI 身份（官方 CLI 语义：会话 id
        按会话稳定、X-Conversation-Request-ID 一轮 user send 内复用），由
        open_upstream 传进来；桌面端 / VSCode 分支不吃这两个参数，行为不变。

        X-Device-Token 只在**国内版**发送：国内版客户端确实带真实的 Turing
        Shield 设备 token，国际版客户端则没有这个头（三轮抓包与 5.7.6 / 5.8.4
        二进制构造器都不含它）。发给国际版账号既是伪造头，也是把多个账号串到
        同一台设备的关联键（#448）。CLI 身份无论哪个区域都不发。

        billing 标头仍带 X-Machine-ID / X-Session-ID，但两个都必须按账号派生：
        网关是一个进程冒充几十台设备，一旦取进程级的值，全部账号就会共用同一个
        session id，那是一条把它们串起来的关联键（与每账号一台设备的隔离口径
        相悖）。见 wb_fingerprint.session_id。
        """
        cfg = get_realm_config(self.realm)
        accounts_dir = (getattr(self, "accounts_dir", "")
                        or (os.path.dirname(self.path) if self.path else ""))

        if purpose != "chat":
            if purpose == "media":
                # 媒体端点（/v2/images/*、/v2/videos/*）的出站标头。
                #
                # 组法：直接复用本账号 chat 那份身分（build_identity_headers，与
                # chat 分支同一个函数），再补三个媒体端点要的头。理由两条：
                #   1) 同一个客户端发的所有请求，头形状一致最自然；chat 已经在同一
                #      个 host（copilot.tencent.com / www.workbuddy.ai）上稳定 200；
                #   2) dsh 插件的 imageHeaders 是拿 **CLI 身份**的账号实测出来的，
                #      本仓库账号是桌面身份（product=workbuddy），照抄它的 UA 反而
                #      是猜测。要切到 CLI 形状就把 media_identity="cli" 传进来，
                #      P0 取证之后由配置决定默认值，不用改这里。
                #
                # 差异只有三处，都是媒体端点特有的：Accept 用列表形态、补
                # X-Requested-With、补企业标识（chat 的桌面分支不发 X-Enterprise-Id）。
                # 刻意**不带** Origin / Referer：dsh 的取证探针就是不带这两个头拿到
                # 200 的，多带两个头只多一个可能被网关拒掉的变量，没有收益。
                product = wb_identity.normalize_product(
                    media_identity or self.product)
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/plain, */*",
                    "X-Requested-With": "XMLHttpRequest",
                }
                headers.update(wb_identity.build_identity_headers(
                    product=product,
                    realm=self.realm,
                    uid=self.uid,
                    token=self.access_token,
                    enterprise_id=self.enterprise_id,
                    tenant_id=self.enterprise_id,
                    private_data=(wb_settings.identity_private_data(
                        accounts_dir) if accounts_dir
                        else wb_settings.IDENTITY_PRIVATE_DATA_DEFAULT),
                    accounts_dir=accounts_dir,
                ))
                if self.enterprise_id:
                    headers["X-Enterprise-Id"] = self.enterprise_id
                    headers["X-Tenant-Id"] = self.enterprise_id
                else:
                    headers["X-No-Enterprise-Id"] = "1"
                if self.realm == "cn":
                    headers["X-Product"] = "SaaS"
                if self.is_api_key:
                    # 与 chat / billing 两条路口径一致：静态 Key 两个鉴权头都发。
                    headers["X-API-Key"] = self.access_token
                # 国内版默认发送设备 token，国际版默认关闭（可通过
                # upstream.device_token_intl=true 显式开启）；CLI 2.192.0+ 同样发送。
                cn_legacy_media = wb_identity.cn_legacy_279_enabled(accounts_dir, self.realm, product)
                cn_linux_media = wb_identity.cn_linux_client_enabled(accounts_dir, self.realm, product)
                if cn_legacy_media:
                    headers.pop("X-Device-Token", None)
                    headers.pop("X-Device-Token-Error", None)
                elif cn_linux_media:
                    headers.pop("X-Device-Token", None)
                    headers["X-Device-Token-Error"] = wb_identity.LINUX_DEVICE_TOKEN_ERROR
                else:
                    device_token = (
                        self._device_token()
                        if device_token_allowed_for_realm(accounts_dir, self.realm)
                        else ""
                    )
                    if device_token:
                        headers["X-Device-Token"] = device_token
                return headers
            cn_linux = wb_identity.cn_linux_client_enabled(accounts_dir, self.realm, self.product)
            cn_legacy = wb_identity.cn_legacy_279_enabled(accounts_dir, self.realm, self.product)
            cn_domain = (wb_identity.endpoint_for(self.realm, self.product, accounts_dir=accounts_dir)[1]
                         if self.realm == "cn" else "")
            billing_domain = self.domain or cfg["domain"]
            if self.realm == "cn" and billing_domain in ("", "copilot.tencent.com", "www.workbuddy.cn", "www.codebuddy.cn"):
                billing_domain = cn_domain
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": "XMLHttpRequest",
                "User-Agent": cfg["billing_ua"],
                "Origin": cfg["origin"],
                "Referer": cfg["origin"] + "/",
                "Authorization": "Bearer " + self.access_token,
                "X-User-Id": self.uid,
                "X-Domain": billing_domain,
                "X-CodeBuddy-Request": "1",
                "Accept-Language": "en-US" if self.realm == "intl" else "zh-CN",
                "X-Request-ID": generate_request_id(self.uid),
                "X-Machine-ID": derive_id(self.uid, "machine"),
                "X-Session-ID": session_id(self.uid),
            }
            # 静态 API Key：与 chat 链路口径一致，两个鉴权头都发。计费端点
            # 本身任一个都认，但统一形态省得两条路径各写一套。
            if self.is_api_key:
                headers["X-API-Key"] = self.access_token
            if self.enterprise_id:
                headers["X-Enterprise-Id"] = self.enterprise_id
                headers["X-Tenant-Id"] = self.enterprise_id
            else:
                headers["X-No-Enterprise-Id"] = "1"
            if self.realm == "cn":
                headers["X-Product"] = "SaaS"
            if wb_identity.normalize_product(self.product) == wb_identity.PRODUCT_DESKTOP:
                headers.update(wb_identity.desktop_client_headers(self.realm, accounts_dir=accounts_dir))
            cn_linux = wb_identity.cn_linux_client_enabled(accounts_dir, self.realm, self.product)
            cn_legacy = wb_identity.cn_legacy_279_enabled(accounts_dir, self.realm, self.product)
            if cn_legacy:
                headers["User-Agent"] = "WorkBuddy/" + wb_identity.desktop_version(self.realm, accounts_dir=accounts_dir)
                headers.pop("X-Device-Token", None)
                headers.pop("X-Device-Token-Error", None)
            elif cn_linux:
                headers["User-Agent"] = wb_identity.desktop_ua(self.realm, accounts_dir=accounts_dir)
                headers["X-Device-Token-Error"] = wb_identity.LINUX_DEVICE_TOKEN_ERROR
                headers.pop("X-Device-Token", None)
            else:
                # 真实 X-Device-Token 与派生 X-Machine-ID / X-Session-ID 互斥。
                device_token = (
                    self._device_token()
                    if device_token_allowed_for_realm(accounts_dir, self.realm)
                    else ""
                )
                if device_token:
                    headers["X-Device-Token"] = device_token
                    headers.pop("X-Machine-ID", None)
                    headers.pop("X-Session-ID", None)
                elif (wb_identity.normalize_product(self.product) == wb_identity.PRODUCT_DESKTOP
                      and self.realm == "cn" and not self.enterprise_id):
                    headers["X-Device-Token-Error"] = wb_identity.WINDOWS_DEVICE_TOKEN_UNAVAILABLE
            return headers

        cn_linux = wb_identity.cn_linux_client_enabled(accounts_dir, self.realm, self.product)
        cn_legacy = wb_identity.cn_legacy_279_enabled(accounts_dir, self.realm, self.product)
        identity_private_data = (
            wb_settings.identity_private_data(accounts_dir)
            if accounts_dir else wb_settings.IDENTITY_PRIVATE_DATA_DEFAULT
        )
        if cn_linux:
            configured_priv = ""
            if accounts_dir:
                ident_cfg = wb_settings.load(accounts_dir).get(wb_settings.IDENTITY_KEY)
                if isinstance(ident_cfg, dict):
                    configured_priv = str(ident_cfg.get("private_data") or "").strip().lower()
            if configured_priv not in ("true", "false"):
                identity_private_data = "false"
        identity = wb_identity.build_identity_headers(
            product=self.product,
            realm=self.realm,
            uid=self.uid,
            token=self.access_token,
            conversation_id=conversation_id,
            enterprise_id=self.enterprise_id,
            tenant_id=self.enterprise_id,
            session_key=session_key,
            turn_request_id=turn_request_id,
            model=model,
            private_data=identity_private_data,
            accounts_dir=accounts_dir,
        )
        if self.is_cli_identity() or (
                not cn_legacy
                and self.product == wb_identity.PRODUCT_DESKTOP
                and wb_identity.desktop_chat_compat_enabled(accounts_dir)):
            # Opt-in desktop chat uses the SDK profile, not the billing web profile.
            # 官方 CLI 的 chat 请求由 OpenAI Node SDK 发出：浏览器头一个都没有
            # （X-Requested-With 也没有），Accept 就是 application/json。
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        else:
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": cfg["origin"],
                "Referer": cfg["origin"] + "/",
                "X-CodeBuddy-Request": "1",
                "Accept-Language": "en-US" if self.realm == "intl" else "zh-CN",
            }
        headers.update(identity)
        if cn_legacy:
            headers.pop("X-Device-Token", None)
            headers.pop("X-Device-Token-Error", None)
            return headers
        cn_linux = wb_identity.cn_linux_client_enabled(accounts_dir, self.realm, self.product)
        if cn_linux:
            headers.pop("X-Device-Token", None)
            headers.pop("Origin", None)
            headers.pop("Referer", None)
            headers.pop("Accept-Language", None)
            headers["Accept"] = "application/json"
            headers["X-Device-Token-Error"] = wb_identity.LINUX_DEVICE_TOKEN_ERROR
            headers["X-Requested-With"] = "XMLHttpRequest"
            headers["X-CodeBuddy-Request"] = "1"
            return headers
        # 国内版默认发送 X-Device-Token，国际版需 upstream.device_token_intl=true；
        # CLI 2.192.0+ 同样发送；VSCode 非企业号仍按官方 token || error 的失败态发占位（#431）。
        device_token = (
            self._device_token()
            if device_token_allowed_for_realm(accounts_dir, self.realm)
            else ""
        )
        if device_token:
            headers["X-Device-Token"] = device_token
        elif (self.product == wb_identity.PRODUCT_VSCODE
              and not self.enterprise_id):
            # 官方非企业号一定发 token 或 error 二选一（源码实锤：
            # AgentContextBuilderImpl / buildAuthHeaders 里 token || error）。
            # hub 没有本机 QIMEI/TuringShield SDK，生成不了真实 token，按官方
            # 的失败态发 error 占位，而不是两者都不发（那是官方不存在的状态）。
            headers["X-Device-Token-Error"] = "sdk_not_initialized"
        elif (self.product == wb_identity.PRODUCT_DESKTOP
              and self.realm == "cn" and not self.enterprise_id):
            # Windows 5.13.2 Turing SDK empty/error fallback (device-token.js).
            headers["X-Device-Token-Error"] = wb_identity.WINDOWS_DEVICE_TOKEN_UNAVAILABLE
        return headers

    def _device_token(self):
        """Optional X-Device-Token via 5-layer resolution (push/file/dir/acct/literal)."""
        directory = (getattr(self, "accounts_dir", "")
                     or (os.path.dirname(self.path) if self.path else ""))
        acct_tok = str(getattr(self, "device_token", "") or "").strip()
        if directory:
            return sanitize_header_value(
                resolve_device_token(directory, uid=self.uid, account_token=acct_tok)
            )
        return sanitize_header_value(acct_tok) if valid_device_token(acct_tok) else ""

    def sync_nickname(self):
        """Manual web-console nickname refresh.

        Only called from the explicit dashboard/API action - never from the
        balance scheduler - and persists the new nickname immediately.
        """
        _uid, nickname = fetch_account_profile(self)
        if not nickname:
            raise RuntimeError("profile response has no nickname")
        if nickname and nickname != self.nickname:
            self.nickname = nickname
            directory = getattr(self, "accounts_dir", "")
            if not directory and self.path:
                directory = os.path.dirname(self.path)
            if directory:
                self.save(directory)
        return nickname

    def set_product(self, value):
        """切换出站身分（cli <-> workbuddy）。回传 True 表示真的换了。

        身分会写回凭证档，重启后仍然有效。save() 需要目录参数。
        """
        new = wb_identity.normalize_product(value)
        if new == self.product:
            return False
        self.product = new
        try:
            # 清的是限流状态；上游判定额度用满的禁用（仍在恢复期内的
            # model_caps）跨身分成立，不能被这次切换顺手清掉。
            self.clear_error(keep_caps=True)
        except Exception:
            pass
        return True

    def chat_base_url(self):
        """这个帐号目前身分该打的端点。"""
        return wb_identity.endpoint_for(self.realm, self.product)[0]

    def refresh(self):
        observed = self._refresh_result
        with self._refresh_lock:
            if self._retired or self.account_banned:
                return False
            if observed is not self._refresh_result:
                return self._refresh_result[1]
            ok = False
            try:
                ok = self._refresh_locked() and not self._retired
                return ok
            finally:
                # Publish failures too, so queued callers don't retry in turn.
                self._refresh_result = (observed[0] + 1, ok)

    def _refresh_digest(self):
        return hashlib.sha256(self.refresh_token.encode("utf-8")).hexdigest()

    def _mark_refresh_uncertain(self):
        # Never replay an ambiguous exchange, including after restart. A new
        # grant has a different digest. Keep any still-valid access token.
        self._uncertain_refresh = self._refresh_digest()
        self.last_auth_error = "凭证刷新结果未知，已暂停重复提交，请重新授权"
        self.last_auth_error_at = time.time()
        self._set_last_error(self.last_auth_error)
        if self.path and os.path.isdir(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        return False

    def _note_refresh_unsure(self, err_msg, explicit_revoked=False):
        now = time.time()
        if explicit_revoked:
            self.refresh_unsure_streak = 0
            self.refresh_unsure_total = 0
            self._refresh_unsure_next_at = 0.0
            self.refresh_unsure_reason = ""
            self.refresh_unsure_exhausted = True
            return 0.0
        reason = str(err_msg or "").strip()[:120]
        same = (reason and reason.lower() == (self.refresh_unsure_reason or "").lower())
        self.refresh_unsure_streak = (int(self.refresh_unsure_streak or 0) + 1) if same else 1
        self.refresh_unsure_total = int(self.refresh_unsure_total or 0) + 1
        self.refresh_unsure_reason = reason
        wait = refresh_unsure_backoff_seconds(self.refresh_unsure_streak)
        self._refresh_unsure_next_at = now + wait
        if (self.refresh_unsure_streak >= REFRESH_UNSURE_SAME_LIMIT
                or self.refresh_unsure_total >= REFRESH_UNSURE_TOTAL_LIMIT):
            self.refresh_unsure_exhausted = True
        return wait

    def _refresh_locked(self):
        # Only the Go owner may rotate the credential, including during manual probes.
        if os.environ.get("WB_GO_PARENT") == "1":
            return False
        if self.is_api_key:
            # 静态 Key 无法 refresh（refresh 端点只认 OAuth 设备流）。返回
            # False 而不是把 token_expired 置 True：这类账号按定义就是长期
            # 有效，标成「过期」会把一个健康的号踢出池子并要求重新登录。
            return False
        if self.refresh_revocation_confirmed:
            return False
        if getattr(self, "refresh_identity_mismatch", False):
            # 已确认刷新返回了别的身份：自动刷新不再重试，等人工重新登录。
            return False
        if not self.refresh_token:
            self.token_expired = True
            self._set_last_error("no refresh token; sign in again")
            return False
        if self.refresh_expires_at and self.refresh_expires_at <= time.time():
            # 不再把已经过期的 refresh token 送给上游（那只会拿到 12153 并
            # 污染 lastAuthError）；本地直接判定需要重新登录。
            self.last_auth_error = "refresh token expired; sign in again"
            self.last_auth_error_at = time.time()
            if not self.expires_at or self.expires_at <= time.time():
                self.token_expired = True
            self._set_last_error("refresh token expired; sign in again")
            if self.path and os.path.isdir(os.path.dirname(self.path)):
                try:
                    self.save(os.path.dirname(self.path))
                except Exception:
                    pass
            return False
        if self._uncertain_refresh:
            if self._uncertain_refresh == self._refresh_digest():
                self._set_last_error(self.last_auth_error)
                return False
            self._uncertain_refresh = ""
        accounts_dir = (getattr(self, "accounts_dir", "")
                        or (os.path.dirname(self.path) if self.path else ""))
        _refresh_journal_write(accounts_dir, self.uid, "pending")
        _refresh_log("refresh attempt: uid=%s realm=%s product=%s phase=pending"
                     % (self.uid[:8], self.realm, self.product))
        cfg = get_realm_config(self.realm)
        accounts_dir = (getattr(self, "accounts_dir", "")
                        or (os.path.dirname(self.path) if self.path else ""))
        cn_linux = wb_identity.cn_linux_client_enabled(accounts_dir, self.realm, self.product)
        cn_legacy = wb_identity.cn_legacy_279_enabled(accounts_dir, self.realm, self.product)
        if cn_linux:
            url = "https://www.workbuddy.cn" + REFRESH_PATH
        else:
            url = cfg["chat_upstream"] + REFRESH_PATH
        cn_origin = "https://www.workbuddy.cn" if self.realm == "cn" else cfg["origin"]
        domain_hdr = self.domain or cfg["domain"]
        if self.realm == "cn" and domain_hdr in ("", "copilot.tencent.com", "www.workbuddy.cn", "www.codebuddy.cn"):
            domain_hdr = wb_identity.endpoint_for(self.realm, self.product, accounts_dir=accounts_dir)[1]
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
            "User-Agent": cfg["billing_ua"],
            "Origin": cn_origin,
            "Referer": cn_origin + "/",
            "X-Refresh-Token": self.refresh_token,
            "X-Auth-Refresh-Source": "plugin",
            "X-User-Id": self.uid,
            "X-Domain": domain_hdr,
            "X-CodeBuddy-Request": "1",
            "Accept-Language": "en-US" if self.realm == "intl" else "zh-CN",
        }
        if self.enterprise_id:
            headers["X-Enterprise-Id"] = self.enterprise_id
        headers.update(wb_identity.desktop_client_headers(self.realm, accounts_dir=accounts_dir))
        headers.update(wb_identity.trace_headers(with_parent=(not cn_legacy and (wb_identity.desktop_chat_compat_enabled(accounts_dir) or cn_linux))))
        if cn_legacy:
            headers["User-Agent"] = "WorkBuddy/" + wb_identity.desktop_version(self.realm, accounts_dir=accounts_dir)
            headers.pop("X-Device-Token", None)
            headers.pop("X-Device-Token-Error", None)
        elif cn_linux:
            # Linux 官方刷新由 CLI 进程发起：不带 X-Device-Token 也不带 X-Device-Token-Error，
            # 也不带浏览器/trace 头，改打官方 Linux 刷新主机并补 X-Request-ID。
            headers["User-Agent"] = wb_identity.desktop_ua(self.realm, accounts_dir=accounts_dir)
            headers["X-Requested-With"] = "XMLHttpRequest"
            headers["X-Request-ID"] = str(uuid.uuid4())
            headers.pop("X-Device-Token", None)
            headers.pop("X-Device-Token-Error", None)
            for _drop in ("Origin", "Referer", "X-CodeBuddy-Request", "Accept-Language", "X-Trace-ID",
                          "traceparent", "b3", "X-B3-TraceId", "X-B3-SpanId",
                          "X-B3-Sampled", "X-B3-ParentSpanId"):
                headers.pop(_drop, None)
        else:
            device_token = (
                self._device_token()
                if device_token_allowed_for_realm(accounts_dir, self.realm)
                else ""
            )
            if device_token:
                headers["X-Device-Token"] = device_token
        try:
            payload = http_json(url, data=b"{}", method="POST", headers=headers, timeout=30,
                                proxy=self.proxy)
        except _RefreshUncertain:
            return self._mark_refresh_uncertain()
        except Exception as exc:
            error = _format_http_error(exc, limit=65536)
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            diagnostic = _refresh_revocation_diagnostic(error)
            err_msg = diagnostic or error[:300]
            if diagnostic or is_refresh_revoked_error(err_msg):
                self.refresh_revoked = True
                self.token_expired = True
                self.auth_failed_401 = True
                if diagnostic:
                    self.enabled = False
                self.last_auth_error = err_msg[:500]
                self.last_auth_error_at = time.time()
                reason = "上游已吊销会话" if diagnostic else "登录凭据不可续期"
                if "invalid_grant" in err_msg.lower():
                    reason += " (invalid_grant)"
                self._set_last_error(reason + "，请重新登录", detail=err_msg)
                if self.path and os.path.exists(os.path.dirname(self.path)):
                    try:
                        self.save(os.path.dirname(self.path))
                    except Exception:
                        pass
            elif _auth_failure_text(err_msg):
                self.token_expired = True
                self.auth_failed_401 = True
                self.last_auth_error = err_msg[:500]
                self.last_auth_error_at = time.time()
                self._set_last_error("登录已过期 (HTTP 401)，请重新登录", detail=err_msg)
                if self.path and os.path.exists(os.path.dirname(self.path)):
                    try:
                        self.save(os.path.dirname(self.path))
                    except Exception:
                        pass
            else:
                self._set_last_error("refresh failed: %s" % err_msg, detail=err_msg)
            self._note_refresh_unsure(err_msg, explicit_revoked=bool(diagnostic))
            _refresh_journal_write(accounts_dir, self.uid, "failed", err_msg[:160])
            _refresh_log("refresh failed: uid=%s phase=failed reason=%s"
                         % (self.uid[:8], err_msg[:120]))
            return False
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, dict):
            data = data.get("data") or data
        token = data.get("accessToken") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token.strip() or (
                data.get("refreshToken") is not None and not isinstance(data["refreshToken"], str)):
            return self._mark_refresh_uncertain()
        # P0: refresh 身份一致性守卫。上游偶尔会在刷新时返回另一个身份的
        # 凭证（或半成功刷新）；直接落盘会让后续请求带着错的 X-User-Id /
        # X-Domain 打上游 → 401 会话吊销。uid 不一致就拒绝写入并转人工重登。
        new_uid = jwt_uid(token)
        if new_uid and self.uid and new_uid != self.uid:
            self.refresh_identity_mismatch = True
            self.token_expired = True
            err = "refresh identity mismatch: uid %s -> %s" % (self.uid, new_uid)
            self.last_auth_error = err[:500]
            self.last_auth_error_at = time.time()
            self._set_last_error("刷新返回了不同账号的凭证，已拒绝写入，请重新登录",
                                 detail=err)
            _refresh_journal_write(accounts_dir, self.uid, "failed", err)
            _refresh_log("refresh identity mismatch: uid=%s phase=failed detail=%s"
                         % (self.uid[:8], err))
            if self.path and os.path.exists(os.path.dirname(self.path)):
                try:
                    self.save(os.path.dirname(self.path))
                except Exception:
                    pass
            return False
        self.access_token = token
        self.refresh_token = data.get("refreshToken") or self.refresh_token
        self.expires_at = jwt_exp(token) or self.expires_at
        new_refresh_exp = normalize_epoch(
            data.get("refreshExpiresAt") or data.get("refresh_expires_at")
        )
        if new_refresh_exp:
            self.refresh_expires_at = new_refresh_exp
        self.refresh_revoked = False
        self.refresh_identity_mismatch = False
        self.heartbeat_stopped = False
        self.heartbeat_failures = 0
        self.auth_failed_401 = False
        self.token_expired = False
        self.last_auth_error = ""
        self.last_auth_error_at = 0.0
        self.refresh_unsure_streak = 0
        self.refresh_unsure_total = 0
        self._refresh_unsure_next_at = 0.0
        self.refresh_unsure_reason = ""
        self.refresh_unsure_exhausted = False
        with self._throttle_lock:
            self.last_error = ""
            self.cooldown_until = 0
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        _refresh_journal_write(accounts_dir, self.uid, "committed")
        _refresh_log("refresh ok: uid=%s phase=committed" % (self.uid[:8],))
        return True

    def task_active(self):
        """Whether scheduled / manual tasks may touch this account.

        Independent of `enabled`: `enabled` only controls API dispatch.
        """
        return (bool(self.tasks_enabled) and not self.account_banned
                and not self.refresh_revocation_confirmed
                and not getattr(self, "refresh_identity_mismatch", False))

    def can_checkin(self):
        if self.realm not in ("cn", "intl") or not get_realm_config(self.realm).get("has_checkin"):
            return False
        # 无个人成长体系：企业号上游直接拒，静态 Key 连个人身份都没有。
        if self.uses_enterprise_billing():
            return False
        if self.checkin_blocked_until and time.time() < self.checkin_blocked_until:
            return False
        if not self.last_checkin:
            return True
        today_str = wb_time.strftime("%Y-%m-%d")
        return not str(self.last_checkin).startswith(today_str)

    def can_daily_chat(self):
        if self.realm != "intl":
            return False
        # 403 / code 11140 是持久封禁；在操作者手动启用前，定时活跃不再
        # 探测该账号。
        if self.account_banned:
            return False
        if not self.last_daily_chat:
            return True
        today_str = wb_time.strftime("%Y-%m-%d")
        return not str(self.last_daily_chat).startswith(today_str)

    def can_report_activity(self):
        """每天一次的对话活跃上报（点亮 growth 连登）是否还没做过。

        国内版与国际版都有这套成长体系，只是上报端点不同（见 report_activity）。
        """
        if self.realm not in ("cn", "intl"):
            return False
        if self.uses_enterprise_billing():
            return False
        if not self.last_activity_report:
            return True
        today_str = wb_time.strftime("%Y-%m-%d")
        return not str(self.last_activity_report).startswith(today_str)

    def web_headers(self):
        """网页版 app 的出站头：只有 bearer 与 X-User-Id，没有桌面端指纹。"""
        return {
            "Authorization": "Bearer " + self.access_token,
            "X-User-Id": self.uid,
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Origin": WEB_ORIGIN,
            "Referer": WEB_ORIGIN + "/app",
            "User-Agent": WEB_USER_AGENT,
        }

    def daily_chat_model(self):
        """Which model the desktop-identity leg of the activity runs on.

        Shares the candidate list with the web leg (`daily_chat_models`, first
        entry preferred): one setting now drives both legs, and a model that is
        cooling down or capped falls through to the next candidate instead of
        failing the activity.
        """
        candidates = self.daily_chat_candidates()
        if not candidates:
            return ""
        now = time.time()
        with self._throttle_lock:
            for cand in candidates:
                # Check model-level cooldown or cap directly
                cooldown_until = self.model_cooldowns.get(cand, 0.0)
                if cooldown_until <= now and self.cap_until(cand, now) <= 0.0:
                    return cand
        return candidates[0]

    def daily_chat_candidates(self):
        """Ordered candidates shared by both daily-activity legs.

        An explicit panel list always wins and is never reordered. In automatic
        mode the ``daily_chat_prefer_flash`` switch decides whether Flash runs
        before the free catalogue models or is skipped entirely. Free models
        come from the live per-realm catalogue, so a newly free model appears
        without a gateway release.
        """
        configured = []
        if self.path:
            configured = wb_settings.daily_chat_models(
                os.path.dirname(self.path))
        if configured:
            return _clean_candidates(configured)
        import wb_proxy
        candidates = []
        prefer_flash = True
        if self.path:
            prefer_flash = wb_settings.daily_chat_prefer_flash(
                os.path.dirname(self.path))
        if prefer_flash:
            candidates.append(DAILY_CHAT_MODEL)
        candidates.extend(wb_proxy.free_model_candidates(self.realm))
        return _clean_candidates(candidates)

    def web_fallback_models(self):
        """The ordered model candidates the web leg walks through.

        An explicit list in the panel wins and is used **in that order** - it is
        the operator's priority, not a suggestion. Only the automatic mode (no
        list configured) uses the Flash preference switch plus the free models
        in the live catalogue order.

        This replaces the old pair of settings (`daily_chat_model` for the
        preferred model plus a separate fallback switch and combination): with
        both set, the fallback branch took every model from the combination and
        the preferred model never ran at all.
        """
        return self.daily_chat_candidates()

    def daily_chat_web_prompt(self):
        """The prompt this turn sends on the web channel.

        With the random-prompt setting off (the default) it is the same "Hi"
        the activity has always sent. With it on, one line is drawn from the
        built-in 300-line pool plus whatever the operator added, so the daily
        activity does not look like the same canned request every day.
        """
        if not self.path:
            return DAILY_CHAT_WEB_PROMPT
        directory = os.path.dirname(self.path)
        if not wb_settings.daily_chat_web_random_prompt(directory):
            return DAILY_CHAT_WEB_PROMPT
        # The stored list is the full pool the operator picked (builtin lines
        # and custom lines together). Empty means "never configured", which
        # keeps the original behaviour of drawing from all 300 builtin lines.
        pool = wb_settings.daily_chat_web_prompts(directory)
        if not pool:
            pool = wb_webprompts.builtin_prompts()
        return random.choice(pool) if pool else DAILY_CHAT_WEB_PROMPT
    def daily_chat_web(self, prompt=None, trigger="unknown"):
        """网页通道的每日活跃会话（issue #75 / #59 / #90）。

        只建会话是不够的：agent 要等客户端接上沙箱并请求这一轮才会跑，否则会话
        永远停在 CREATING、没有任何输出，也就不算一次有效对话（#90 实测）。这里
        按网页端的顺序走完：建会话 → 取沙箱 link+token → ACP 的 initialize /
        session/load / session/prompt（见 wb_webagent）→ 轮询到 completed。

        返回 {"ok": True, "conversation": id, "status": "completed", "chunks": n,
        "elapsed_ms": n}，失败时 {"ok": False, "error": ...}（尽量带上会话 id）。

        trigger 只用于活动历史的来源标注；trigger=None 表示这一步算在外层尝试
        里、不单独记一行 —— daily_chat() 内部就是这么调的。
        """
        if self.realm != "intl":
            return {"ok": False, "error": "web daily chat is only for international accounts"}
        # 当日已经成功过一次就不再开新会话：多个定时点、手动触发与并发调度
        # 可能在同一账号上重叠，重复跑只会多消耗一次网页活跃额度。
        if not self.can_daily_chat():
            return {"ok": True, "skipped": True,
                    "msg": "今日活跃已完成，跳过网页活跃"}
        res = self._daily_chat_web_upstream(prompt)
        wb_activity.record_attempt(self, wb_activity.TASK_DAILY_CHAT, trigger, res)
        return res

    def _daily_chat_web_upstream(self, prompt=None):
        """网页通道的实际流程；返回形状见 daily_chat_web。

        一次打卡 = **一个预算 + 一个候选序列**：按候选顺序一轮一轮试，每轮最多等到
        「单轮上限」与「剩余预算」里较小的那个；建会话 / 取沙箱失败后的退避也从同
        一个预算里扣。预算用尽必定给出结论（phase="budget"），不再有「跑了几个小
        时没动静、面板一片空白」这种状态。

        轮数由候选序列推出（至少两轮：第二轮留给「会话只是慢」），所以面板上不再
        需要「最多尝试次数」这个与候选数量互相覆盖的旋钮——旧实现里它被
        `max(总次数, 候选数)` 顶掉，设 1 次也照样跑 6 次。

        业务拒绝（建会话返回非 0 code）不再试：同一个被拒的请求再发一次也一样被拒。

        返回里带 attempts（实际跑了几轮）、models_tried、model，其余字段与
        _daily_chat_web_once 一致。
        """
        models = self.web_fallback_models()
        if not models:
            return {"ok": False,
                    "error": "自动模式没有可用的免费模型；请开启“优先 DeepSeek Flash”"
                             "或在面板中指定候选模型",
                    "retryable": False}
        turn_cap, rounds = self.daily_chat_web_policy()
        budget = self.daily_chat_budget()
        deadline = time.time() + budget if budget > 0 else None
        tried = []
        last = None
        budget_hit = False
        # 开跑之前先把「上一次跑剩下的」收干净，两层：
        # 1. 本进程登记着、却已经超过两轮上限还没注销的会话——上一轮卡在 socket 上，
        #    它的 finally 永远跑不到，只能由本线程代收；
        # 2. 上一个进程留下的（登记表跟着进程一起没了，只能按上游会话列表兜底）。
        # 任何一步失败都不影响这一轮：名额真不够时建会话会走 10105 的清理重试。
        try:
            self.web_conversation_reclaim(max_age=turn_cap * WEB_LIVE_STALE_FACTOR)
            self.web_conversation_sweep_orphans()
        except Exception:
            pass
        for index in range(rounds):
            wait = turn_cap
            if deadline is not None:
                remaining = deadline - time.time()
                if remaining < WEB_BUDGET_MIN_ROUND:
                    budget_hit = True
                    break
                # 向上取整：面板上「单轮最长 120 秒」就该等满 120 秒，
                # 别因为几毫秒的已用时间把它变成 119。
                wait = min(turn_cap, int(remaining + 0.999))
            model = models[index % len(models)]
            res = self._daily_chat_web_once(prompt, wait_seconds=wait, model=model)
            res["attempts"] = index + 1
            res["models_tried"] = tried + [model]
            res["model"] = model
            if res.get("ok"):
                return res
            last = res
            if not res.get("retryable"):
                return res
            tried.append(model)
            if index + 1 >= rounds:
                break
            self._web_retry_pause(res, index, deadline=deadline)
            if deadline is not None and deadline - time.time() < WEB_BUDGET_MIN_ROUND:
                budget_hit = True
                break
        if last is None:
            # 预算小到连第一轮都放不下：仍然要给一个明确结论，不能返回空。
            return {"ok": False, "phase": "budget", "budget_exhausted": True,
                    "attempts": 0,
                    "error": "单账号预算 %ds 不足一轮（至少需要 %ds 秒）"
                             % (budget, WEB_BUDGET_MIN_ROUND)}
        if budget_hit:
            last = dict(last)
            last["phase"] = "budget"
            last["budget_exhausted"] = True
            last["error"] = ("单账号预算 %ds 用尽（尝试 %d 轮，最后状态 %s）：%s"
                             % (budget, len(tried), last.get("status") or "未知",
                                last.get("error") or "会话没有跑完"))
        return last

    def _web_retry_pause(self, res, round_index, deadline=None):
        """还没跑到 turn 就失败时补一段退避，返回实际等了多少秒。

        跑过 turn 的轮次已经把等待预算（wait_seconds）花掉了，再睡一次就是双重
        惩罚；而建会话 / 取沙箱失败只用掉几百毫秒，背靠背重试会把所有尝试挤进
        同一个上游故障窗口。phase 缺失时按「已跑到 turn」处理，旧调用方和测试
        桩返回的结果形状因此保持原样。给了 deadline 时，退避也会被剩余预算钳住，
        不能睡过总预算。
        """
        if res.get("phase") not in ("create", "session"):
            return 0.0
        delay = web_retry_backoff(round_index,
                                  base=self.daily_chat_web_retry_backoff())
        if deadline is not None:
            delay = min(delay, max(0.0, deadline - time.time()))
        if delay > 0:
            time.sleep(delay)
        return delay

    def daily_chat_web_retry_backoff(self):
        """建会话 / 取沙箱阶段失败后的退避基数（秒）。设置页改过就按设置页的来。

        没配过时用内置默认 WEB_RETRY_BACKOFF —— 它吃 WB_WEB_RETRY_BACKOFF
        环境变量，别让这个新设置项把它悄悄顶掉。没配 settings 的账号（单测里
        手工构造的）同样按内置默认走。0 = 不退避（旧行为）。
        """
        if not self.path:
            return WEB_RETRY_BACKOFF
        return wb_settings.daily_chat_web_retry_backoff(
            os.path.dirname(self.path), default=WEB_RETRY_BACKOFF)

    def daily_chat_budget(self):
        """单账号跑完网页活跃的总预算（秒）；0 = 不限制。

        这是这套流程里唯一的时间上限：每轮等待、建会话失败后的退避都从它里面扣，
        所以「一次打卡最长占住调度器多久」是一个可预测的数（默认 600 秒）。旧实现
        没有这个上限，一个卡在「会话永远 working」的账号能把整轮巡检拖住数小时。
        """
        if not self.path:
            return WEB_BUDGET_DEFAULT
        return wb_settings.daily_chat_budget(
            os.path.dirname(self.path), default=WEB_BUDGET_DEFAULT)

    def daily_chat_web_policy(self):
        """(单轮最长等待秒数, 轮数)。设置页改过就按设置页的来。

        轮数 = max(WEB_MIN_ROUNDS, 候选数)：候选序列每多一个模型就多一轮，最少两轮
        —— 第二轮留给「会话只是慢」（状态=working），一轮没跑完不代表坏了。总时长由
        单账号预算兜底（见 daily_chat_budget），所以这里不需要「最多尝试次数」这个
        与候选数量互相覆盖的旋钮。

        等待时间没设过时用 WEB_TURN_TIMEOUT —— 它吃 WB_WEB_TURN_TIMEOUT 环境变量，
        别让这个设置项把它悄悄顶掉。没配 settings 的账号（单测里手工构造的）同样按
        内置默认走。
        """
        rounds = max(WEB_MIN_ROUNDS, len(self.web_fallback_models()))
        if not self.path:
            return WEB_TURN_TIMEOUT, rounds
        directory = os.path.dirname(self.path)
        return (wb_settings.daily_chat_web_timeout(directory, default=WEB_TURN_TIMEOUT),
                rounds)

    def _daily_chat_web_once(self, prompt=None, wait_seconds=None, model=None):
        """网页通道的一轮尝试；返回形状见 daily_chat_web。

        结果里的 retryable 说明这一轮的失败值不值得再试一次（重试策略见
        _daily_chat_web_upstream）。model 为空时按账号首选模型；回退模式显式
        传入当前候选，保证建会话与 session/set_model 用的是同一个模型。

        phase 标出失败停在哪一步：create（建会话）/ session（取沙箱）/ turn
        （接上沙箱跑这一轮）。重试方按它判断这一轮到底有没有花掉等待预算。
        """
        if wait_seconds is None:
            wait_seconds = WEB_TURN_TIMEOUT
        model = model or self.daily_chat_model()
        if not model:
            return {"ok": False, "retryable": False,
                    "error": "没有可用的每日活跃候选模型"}
        chosen_prompt = prompt or self.daily_chat_web_prompt()
        body = {
            "prompt": chosen_prompt,
            "model": model,
            # 网页端建会话时固定带上这两项（抓包所得），保持请求形态一致。
            "conversationOrigin": "workbuddy-app",
            "plugins": [{"name": "weixinpay", "marketplace": "codebuddy-builtin"}],
        }
        conversation, failure = self._web_conversation_create(body)
        if failure and failure.get("limit"):
            # 账号攒满了活跃会话：老版本每跑一次就漏一条、从不清尾，十天后连建都
            # 建不出来。先停掉最旧的本网关会话把名额腾出来，再建一次；腾不出来就
            # 直接告诉用户去网页端收尾，不再拿重试次数去撞同一堵墙。
            freed = self.web_conversation_prune()
            if freed:
                conversation, failure = self._web_conversation_create(body)
            if failure:
                hint = ("已自动结束 %d 条旧会话" % freed) if freed \
                    else "没有可自动结束的旧会话"
                return {"ok": False,
                        "error": "活跃会话已达上限（%d）：%s；请到 %s 网页端结束或删除"
                                 "旧对话后重试"
                                 % (WEB_CONVERSATION_ACTIVE_LIMIT, hint,
                                    WEB_ORIGIN.replace("https://", "")),
                        "retryable": False}
        if failure:
            return {"ok": False, "error": failure.get("message") or "建会话失败",
                    "retryable": bool(failure.get("retryable")),
                    "phase": "create"}

        keep = False
        # 建出来就先登记：万一这一轮卡在 socket 上走不到 finally，别的线程还能
        # 按这张表替它收尾（见 web_conversation_reclaim）。
        web_live_register(self.uid, conversation, model)
        try:
            # 建完只是排队：接上沙箱、请求这一轮，它才会真的跑起来（issue #90）。
            try:
                session = (self._web_conversation_get(conversation, "/session") or {}).get("data") or {}
            except Exception as exc:
                return {"ok": False, "conversation": conversation,
                        "error": "session 查询失败: %s" % exc, "retryable": True,
                        "phase": "session"}
            link = session.get("link") or session.get("endpoint") or ""
            token = session.get("token") or ""
            session_id = session.get("sessionId") or session.get("session_id") or conversation
            cwd = session.get("cwd") or "/workspace"
            if not link or not token:
                return {"ok": False, "conversation": conversation,
                        "error": "沙箱未就绪（没有 link/token）", "retryable": True,
                        "phase": "session"}

            result = wb_webagent.run_turn(
                link, token, session_id, cwd, chosen_prompt,
                WEB_USER_AGENT,
                poll_status=lambda: self._web_conversation_status(conversation),
                wait_seconds=wait_seconds, proxy=self.proxy,
                model=model)
            result["conversation"] = conversation
            result["model"] = model
            result["phase"] = "turn"
            if result.get("ok"):
                keep = True
                result["msg"] = "网页通道会话跑完（%s）：%d 段输出，%d ms" % (
                    model, result.get("chunks") or 0, result.get("elapsed_ms") or 0)
            else:
                result["retryable"] = True
            return result
        finally:
            # 收尾必须发生：不 stop 的话这条会话会一直占着上游的活跃名额，跑够十次
            # 这个账号就再也建不出会话（HTTP 429 / 10105）。成功的一轮保留记录
            # （stop 只把状态改成 completed），失败的一轮直接删掉，免得网页端历史
            # 里堆满「Hi」。
            try:
                self.web_conversation_release(conversation, delete=not keep)
            finally:
                web_live_unregister(self.uid, conversation)

    def _web_conversation_get(self, conversation, suffix=""):
        """读一条网页端会话（suffix 为空拿会话本身，"/session" 拿沙箱信息）。"""
        url = WEB_CONVERSATIONS_URL + urllib.parse.quote(str(conversation)) + suffix
        req = urllib.request.Request(url, headers=self.web_headers(), method="GET")
        with urlopen(req, timeout=30, proxy=self.proxy) as resp:
            return json.loads(resp.read().decode("utf-8", "replace") or "{}")

    def _web_conversation_status(self, conversation):
        """这条会话现在什么状态（completed 就是这一轮真的跑完了）。"""
        try:
            payload = self._web_conversation_get(conversation)
        except Exception:
            return ""
        data = payload.get("data") if isinstance(payload, dict) else None
        return str((data or {}).get("status") or "")

    # ---- 网页会话的收尾与名额回收 -----------------------------------------
    # 上游对每个账号同时存在的活跃会话（status=working）有硬上限 10 条，而每条
    # 每日活跃都会新建一条。只建不收尾的话，每天漏一条、每次重试再漏一条，攒满
    # 十条之后 CreateConversation 直接 429 / 10105，打卡就再也做不成了。

    def _web_conversation_call(self, conversation, action):
        """对一条网页会话执行动作（stop / delete），返回上游是否接受。

        清理是收尾动作，任何异常都不能冒泡：一轮已经跑完的活跃不能因为收尾失败
        被改判成失败。
        """
        if not conversation:
            return False
        url = (WEB_CONVERSATIONS_URL + urllib.parse.quote(str(conversation))
               + "/" + action)
        req = urllib.request.Request(url, data=b"{}",
                                     headers=self.web_headers(), method="POST")
        try:
            with urlopen(req, timeout=20, proxy=self.proxy) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except Exception:
            return False
        return isinstance(payload, dict) and payload.get("code") in (0, None)

    def web_conversation_release(self, conversation, delete=False):
        """结束一条网页会话，释放它占的活跃名额。

        默认只 stop：会话留在网页端历史里，状态从 working 变成 completed，名额
        随即释放。delete=True 时再删掉它——失败轮次没有保留价值，删掉免得网页端
        塞满「Hi」。
        """
        if not conversation:
            return False
        stopped = self._web_conversation_call(conversation, "stop")
        if delete:
            return self._web_conversation_call(conversation, "delete") or stopped
        return stopped

    def web_conversation_list(self, page_size=50):
        """读账号的网页会话列表（上游按创建时间倒序返回）。"""
        url = WEB_CONVERSATIONS_URL + "?page=1&pageSize=%d" % max(1, int(page_size))
        req = urllib.request.Request(url, headers=self.web_headers(), method="GET")
        with urlopen(req, timeout=20, proxy=self.proxy) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        data = (payload if isinstance(payload, dict) else {}).get("data") or {}
        conversations = data.get("conversations")
        return conversations if isinstance(conversations, list) else []

    def _daily_activity_prompt_pool(self):
        """本网关可能用作会话名的提示词（内置池 + 操作者自定义）。"""
        pool = set(wb_webprompts.builtin_prompts())
        try:
            if self.path:
                pool.update(wb_settings.daily_chat_web_prompts(
                    os.path.dirname(self.path)))
        except Exception:
            pass
        pool.add(DAILY_CHAT_WEB_PROMPT)
        return pool

    def web_conversation_prune(self, keep=WEB_CONVERSATION_PRUNE_KEEP):
        """停掉最旧的活跃会话，把账号拉回上限以下；返回停掉的条数。

        只在撞到 10105 时调用，用来收拾老版本漏下的会话。按创建时间从旧到新停，
        且只动名字属于每日活跃提示词池的会话——用户自己在网页端的真实对话不碰。
        stop 不是删除：会话仍在网页端历史里，只是不再占活跃名额。
        """
        try:
            conversations = self.web_conversation_list()
        except Exception:
            return 0
        active = [c for c in conversations
                  if str((c or {}).get("status") or "").lower()
                  in WEB_CONVERSATION_ACTIVE_STATUSES]
        if len(active) < WEB_CONVERSATION_ACTIVE_LIMIT:
            return 0
        active.sort(key=lambda c: str((c or {}).get("createdAt") or ""))
        pool = self._daily_activity_prompt_pool()
        stopped = 0
        for conversation in active:
            if len(active) - stopped <= keep:
                break
            if str((conversation or {}).get("name") or "").strip() not in pool:
                continue
            if self._web_conversation_call(conversation.get("id"), "stop"):
                stopped += 1
        return stopped

    def web_conversation_reclaim(self, max_age=0.0):
        """替**别的线程**收尾它建出来、却还没注销的网页会话；返回收掉的条数。

        为什么需要它：_daily_chat_web_once 的 finally 只在这一轮能返回时才跑得掉，
        而 socket 层存在走不到返回的窗口（getaddrinfo 不吃 socket 超时、服务端可
        以一点一点滴数据）。那一路卡住时，那条会话会一直占着上游的活跃名额，攒够
        十条这个账号就再也建不出会话——和 #623 修的是同一个坑，只是那条路径靠
        finally 兜不住。

        max_age=0 表示「这个账号登记着的一律收掉」；给了秒数就只收超过这个时长的
        （正常一轮的 finally 会自己注销，只有跑过头的才会被收）。收尾用本线程自己
        的短超时连接，与卡住的那条线程无关，所以它卡着也照样能收。
        """
        reclaimed = 0
        for item in web_live_snapshot(self.uid, min_age=max_age):
            conversation = item.get("conversation")
            if self.web_conversation_release(conversation, delete=True):
                # 收尾成功后才摘掉登记：失败时留着重试，否则这个活跃名额会永久
                # 丢失（进程内登记表是它唯一的回收线索）。
                web_live_unregister(self.uid, conversation)
                reclaimed += 1
        return reclaimed

    def web_conversation_sweep_orphans(self, older_than=WEB_ORPHAN_SWEEP_SECONDS):
        """清扫**上一个进程**留下的活跃会话；返回停掉的条数。

        进程被 kill 或崩掉时登记表跟着没了，靠 web_conversation_reclaim 收不到；
        这里按上游的会话列表兜底：只停「名字来自每日活跃提示词池」且创建超过
        older_than 秒、仍处于活跃状态的会话（用户自己在网页端的对话不碰）。

        阈值默认 30 分钟——一轮最多几分钟，半小时还没结束的一定不是正在跑的本轮，
        也避免误杀另一个网关实例正在跑的会话。只 stop 不 delete：历史留着。
        """
        try:
            conversations = self.web_conversation_list()
        except Exception:
            return 0
        cutoff = time.time() - max(0, older_than)
        pool = self._daily_activity_prompt_pool()
        stopped = 0
        for conversation in conversations:
            data = conversation or {}
            if str(data.get("status") or "").lower() not in WEB_CONVERSATION_ACTIVE_STATUSES:
                continue
            if str(data.get("name") or "").strip() not in pool:
                continue
            created = _parse_created_at(data.get("createdAt"))
            if not created or created > cutoff:
                continue
            if self._web_conversation_call(data.get("id"), "stop"):
                stopped += 1
        return stopped

    def _web_conversation_create(self, body):
        """建一条网页会话；返回 (会话 id, 失败信息)。

        失败信息是 {"message": ..., "retryable": bool, "limit": bool}，limit 表示
        「活跃会话已满」——调用方会先清理再重试一次。
        """
        req = urllib.request.Request(
            WEB_CONVERSATIONS_URL,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=self.web_headers(), method="POST")
        try:
            with urlopen(req, timeout=30, proxy=self.proxy) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace")
            except Exception:
                detail = str(exc)
            return None, {"message": "HTTP %d: %s" % (exc.code, detail[:120]),
                          "retryable": (exc.code >= 500 or exc.code in (408, 429)
                                        or _daily_chat_model_fallback_allowed(exc.code, detail)),
                          "limit": _active_conversation_limit(exc.code, detail)}
        except Exception as exc:
            return None, {"message": str(exc), "retryable": True, "limit": False}
        if not isinstance(payload, dict):
            return None, {"message": "unexpected response", "retryable": True,
                          "limit": False}
        conversation = (payload.get("data") or {}).get("id")
        if payload.get("code") not in (0, None) or not conversation:
            code = payload.get("code")
            msg = str(payload.get("msg") or "")
            text = ("%s %s" % (code, msg)).lower()
            retryable = code in (14018, 6004, 6005, 11102) or any(
                token in text for token in (
                    "credit", "quota", "limit", "model not found",
                    "no such model", "invalid model", "service info not found",
                    "额度", "积分", "限流", "不存在"))
            return None, {"message": "code=%s msg=%s" % (payload.get("code"),
                                                         payload.get("msg")),
                          "retryable": retryable, "limit": False}
        return conversation, None

    def daily_chat(self, web=None, trigger="unknown"):
        """国际版每日活跃对话（官方每日活跃 30/50 积分）。

        两步：桌面端身分的轻量对话（一直以来的做法），以及网页通道的会话
        （issue #75/#59/#90：算数的是「跑完的 agent 会话」）。web=None 时按
        settings.json 里的 daily_chat_web 决定，True/False 可显式指定。

        trigger 只用于活动历史的来源标注；整次尝试记一行，网页通道那一步的结果
        并进同一行的说明里，不再多记一行。ok 以真正计入积分的网页腿为准：网页腿
        开着且失败时整次算失败（桌面腿跑过也不算数）。
        """
        if self.realm != "intl":
            return {"ok": False, "error": "daily chat is only for international accounts"}
        # 11140 的持久封禁要和普通 chat 一样先挡住；这里单独返回失败形状，
        # 不能把「账号被封禁」伪装成「今日活跃已完成」。
        if self.account_banned:
            return {"ok": False, "skipped": True, "restricted": True,
                    "error": "账号已被上游封禁，需手动重新启用"}
        # 当日活跃成功后再触发（下一个定时点、手动补跑、并发重复调度）直接
        # 跳过，连桌面腿也不发：这一天的 30/50 积分已经拿到了。
        if not self.can_daily_chat():
            return {"ok": True, "skipped": True,
                    "msg": "今日活跃已完成，跳过本轮"}
        res = self._daily_chat_upstream(web)
        wb_activity.record_attempt(self, wb_activity.TASK_DAILY_CHAT, trigger, res)
        return res

    def _daily_chat_upstream(self, web=None):
        """每日活跃对话的实际流程；返回形状见 daily_chat。"""
        candidates = self.daily_chat_candidates()
        if not candidates:
            return {
                "ok": False,
                "error": "自动模式没有可用的免费模型；请开启“优先 DeepSeek Flash”"
                         "或在面板中指定候选模型",
            }
        tried = []
        last = None
        for candidate in candidates:
            tried.append(candidate)
            result = self._daily_chat_desktop_once(candidate)
            if result.get("ok") or result.get("restricted"):
                result["models_tried"] = tried
                result["model"] = candidate
                if result.get("ok"):
                    return self._daily_chat_web_step(result, web=web)
                return result
            last = result
            if not result.get("retryable"):
                result["models_tried"] = tried
                result["model"] = candidate
                return result
            # Keep the account from immediately selecting the same failed
            # model at the next scheduler slot. 6004 has its own persistent cap
            # handling in the normal request path; this short cooldown is only
            # for the lightweight daily leg.
            self.note_error("daily activity model fallback", model=candidate,
                            cooldown=60, detail=result.get("error") or "")
        if last is not None:
            last["models_tried"] = tried
            last["model"] = tried[-1]
            return last
        return {"ok": False, "error": "每日活跃没有可尝试的模型"}

    def _daily_chat_desktop_once(self, candidate):
        """One desktop-identity attempt; the web leg runs after this succeeds."""
        import wb_proxy
        url = self.chat_base_url() + wb_proxy.CHAT_PATH
        model = wb_proxy.intl_model_alias(candidate, self.realm)
        headers = self.headers("chat", model=model)
        body = {
            "model": model,
            "messages": [{"role": "user", "content": "Hi"}],
            "stream": True,
            "max_tokens": 10,
            "reasoning_effort": "none",
        }
        req_body = wb_proxy.build_upstream_body(body)
        # 官方 CLI 的 chat 请求体：gzip + cache_retention（紧凑 JSON 由传输层统一
        # 处理，本 PR 不重复实现）；桌面端 / VSCode 维持原请求体（VSCode 的
        # RequestBodyGzip 有 feature 开关、主 chat 是否压仍待抓包确认）。
        cli_identity = self.is_cli_identity()
        if cli_identity:
            req_body = {k: v for k, v in req_body.items()
                        if k not in wb_identity.CLI_BODY_DROP_FIELDS}
            req_body["cache_retention"] = wb_identity.CLI_CACHE_RETENTION
            headers["Content-Encoding"] = wb_identity.REQUEST_CONTENT_ENCODING
        data = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
        if cli_identity:
            data = wb_identity.gzip_body(data)
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        # 与 open_upstream 的 chat 路径同口径：头名原样上线（Request.add_header 会
        # 先 capitalize，所以有序原名单独挂在请求上给池路径用）。
        req.wb_exact_headers = list(headers.items())
        try:
            with urlopen(req, timeout=20, proxy=self.proxy) as resp:
                _ = resp.read()
            try:
                self.fetch_credits()
            except Exception:
                pass
            return {"ok": True, "msg": "每日活跃对话成功完成"}
        except urllib.error.HTTPError as exc:
            try:
                err = exc.read().decode("utf-8", "replace")
            except Exception:
                err = str(exc)
            # Normal chat already treats 403/code 11140 as a persistent
            # account ban. Daily activity used to bypass that path and therefore
            # retried the same banned account at later scheduler slots. Mirror
            # the existing governance here.
            upstream_code = None
            try:
                body = json.loads(err or "{}")
                upstream_code = body.get("code") if isinstance(body, dict) else None
            except Exception:
                pass
            if exc.code == 403 and upstream_code == 11140:
                self.note_restricted(detail=err)
                if self.path and os.path.exists(os.path.dirname(self.path)):
                    self.save(os.path.dirname(self.path))
                return {"ok": False, "restricted": True,
                        "error": f"HTTP 403 / 11140: {err[:100]}"}
            return {"ok": False, "error": f"HTTP {exc.code}: {err[:100]}",
                    "retryable": _daily_chat_model_fallback_allowed(exc.code, err)}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "retryable": True}

    def _daily_chat_web_step(self, result, web=None):
        """Run the web leg once after the desktop leg succeeds."""
        if web is None:
            web = bool(self.path) and wb_settings.daily_chat_web(
                os.path.dirname(self.path))
        web_ok = True
        if web:
            res = self.daily_chat_web(trigger=None)
            result["web"] = res
            web_ok = bool(res.get("ok"))
            if web_ok:
                tries = res.get("attempts") or 1
                retried = "（重试 %d 次后）" % (tries - 1) if tries > 1 else ""
                result["msg"] = (
                    "每日活跃对话成功完成（网页通道%s %s：%d 段输出，%d ms）"
                    % (retried, res.get("status") or "completed",
                       res.get("chunks") or 0, res.get("elapsed_ms") or 0))
            else:
                tries = res.get("attempts") or 1
                suffix = "（已重试 %d 次）" % (tries - 1) if tries > 1 else ""
                result["ok"] = False
                result["error"] = "网页通道失败：%s%s" % (
                    res.get("error"), suffix)
                result["msg"] = "每日活跃对话未完成（网页通道失败：%s%s）" % (
                    res.get("error"), suffix)
                # 证书失败改走活跃上报：默认关闭，打开时只对证书类错误生效。
                fallback_on = (bool(self.path)
                               and wb_settings.daily_chat_web_fallback_activity(
                                   os.path.dirname(self.path)))
                if fallback_on and is_tls_verify_text(res.get("error")):
                    fb = self.report_activity()
                    result["web_fallback"] = fb
                    if fb.get("ok"):
                        web_ok = True
                        result["ok"] = True
                        result.pop("error", None)
                        result["msg"] = (
                            "每日活跃对话：网页通道证书校验失败，已回退对话活跃上报（%s）"
                            % (fb.get("msg") or ""))
        if web_ok:
            self.last_daily_chat = wb_time.strftime("%Y-%m-%d %H:%M:%S")
            if self.path and os.path.exists(os.path.dirname(self.path)):
                self.save(os.path.dirname(self.path))
        return result

    def checkin(self, trigger="unknown"):
        """每日签到（国内版 Buddy 加油站 / 国际版每日签到）。

        trigger 只用于活动历史的来源标注（scheduler / manual / account_add /
        account_import）；记录写失败不会改变签到结果。
        """
        if self.realm not in ("cn", "intl") or not get_realm_config(self.realm).get("has_checkin"):
            return {"ok": False, "error": "checkin is not available for this realm"}
        if self.is_api_key:
            return {"ok": False, "error": "API key accounts have no checkin programme"}
        if self.is_enterprise():
            return {"ok": False, "error": "enterprise accounts do not support checkin"}
        res = self._checkin_upstream()
        if res.get("ok"):
            # 签到成功即刷新积分快照：面板的剩余积分与积分包列表跟着变，
            # 不用等下一轮后台刷新。刷新失败不影响签到结果。
            try:
                self.fetch_credits()
            except Exception:
                pass
        wb_activity.record_attempt(self, wb_activity.TASK_CHECKIN, trigger, res)
        return res

    def _mark_checkin_done(self, state):
        """记下「今天签过了」，供 can_checkin() 的当日闸门用。

        already 只在当天还没有记录时才补写：保留当天真实签到时间（可能是 9 点
        那轮定时器签的），不要被用户晚上又点一次覆盖成点击时刻。
        """
        today = wb_time.strftime("%Y-%m-%d")
        if state == "already" and str(self.last_checkin or "").startswith(today):
            return
        self.last_checkin = wb_time.strftime("%Y-%m-%d %H:%M:%S")
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))

    def _checkin_upstream(self):
        """签到的实际请求；返回形状见 checkin。"""
        cfg = get_realm_config(self.realm)
        url = cfg["billing_upstream"] + CHECKIN_PATH
        headers = self.headers(purpose="billing")
        _dir = (getattr(self, "accounts_dir", "")
                or (os.path.dirname(self.path) if self.path else ""))
        headers["User-Agent"] = wb_identity.checkin_ua(self.realm, accounts_dir=_dir)
        headers.pop("Accept-Language", None)
        try:
            payload = http_json(url, data=b"{}", method="POST", headers=headers, timeout=15,
                                proxy=self.proxy)
            code = payload.get("code", -1)
            msg = payload.get("msg") or "ok"
            state = checkin_state(code, msg)
            if state in ("checked", "already"):
                self._mark_checkin_done(state)
                return {"ok": True, "state": state, "code": code, "msg": msg,
                        "data": payload.get("data")}
            if is_checkin_security_block(msg):
                self.checkin_blocked_until = next_beijing_midnight_epoch()
                if self.path and os.path.exists(os.path.dirname(self.path)):
                    try:
                        self.save(os.path.dirname(self.path))
                    except Exception:
                        pass
                return {"ok": False, "state": "blocked", "code": code, "msg": msg,
                        "error": msg, "blocked_until": self.checkin_blocked_until}
            return {"ok": False, "state": state, "code": code, "msg": msg, "error": msg}
        except urllib.error.HTTPError as exc:
            try:
                raw_b = exc.read().decode("utf-8") or "{}"
                body = json.loads(raw_b)
                code = body.get("code")
                msg = body.get("msg") or ("HTTP %d" % exc.code)
                # 上游如果在今日已签到时返回 HTTP 400 且文案写「今天已签到」，
                # 说明今日事实上已处于签到完成状态，按成功处理并记录时间。
                state = checkin_state(code, msg)
                if state in ("checked", "already"):
                    self._mark_checkin_done(state)
                    return {"ok": True, "state": state, "code": code, "msg": msg,
                            "data": body.get("data")}
                return {"ok": False, "state": state, "code": code, "msg": msg, "error": msg}
            except Exception:
                return {"ok": False, "error": "HTTP %d" % exc.code}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def report_activity(self):
        """国内版对话活跃上报：一条 /v2/report 点亮官方 growth 连登。

        这是客户端 chat_request_send 事件的复刻（事件形状见 wb_tasks.build_event），
        上游口径：必须带 userId，否则服务端 200 但静默丢弃；每号每天一次即可，
        不做多时点高频上报（风控口径）。成功后记 lastActivityReport 并落盘，再读
        一次 /activity/growth/streak 把连登天数带回去——读失败不影响上报本身的
        结论。国内版与国际版都有这套成长体系，只是 base 不同：国际版走
        chat_base_url()（www.workbuddy.ai），国内版走 wb_tasks 的默认国内 base。
        """
        if self.realm not in ("cn", "intl"):
            return {"ok": False, "error": "activity report is only for CN/Intl realm accounts"}
        if self.is_api_key:
            return {"ok": False, "error": "API key accounts have no activity programme"}
        if self.is_enterprise():
            return {"ok": False, "error": "enterprise accounts do not support activity report"}
        import wb_tasks
        event = wb_tasks.build_event(self, "chat")
        base = None if self.realm == "cn" else self.chat_base_url()
        if not wb_tasks.report_events(self, [event], base=base):
            return {"ok": False, "error": "活跃上报被上游拒绝（未返回 code=0）"}
        self.last_activity_report = wb_time.strftime("%Y-%m-%d %H:%M:%S")
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        days = wb_tasks.fetch_streak_days(self)
        if days is None:
            return {"ok": True, "msg": "对话活跃上报成功（连登天数未知）"}
        if days <= 0:
            return {"ok": True, "streak_days": 0,
                    "msg": "对话活跃上报成功，但连登仍是 0 天（可能被上游静默丢弃）"}
        return {"ok": True, "streak_days": days,
                "msg": "对话活跃上报成功（连续打卡 %d 天）" % days}

    def _parse_package_account(self, acc):
        pkg_name = acc.get("PackageName") or "Package"
        pkg_code = acc.get("PackageCode") or ""

        def _val(*keys):
            for k in keys:
                v = acc.get(k)
                if v is not None and v != "":
                    num = _safe_nonneg_float(v)
                    if num > 0 or str(v).strip() in ("0", "0.0"):
                        return num
            return 0.0

        size = _val("CycleCapacitySizePrecise", "CycleCapacitySize", "CapacitySizePrecise", "CapacitySize")
        remain = _val("CycleCapacityRemainPrecise", "CycleCapacityRemain", "CapacityRemainPrecise", "CapacityRemain")
        used = _val("CycleCapacityUsedPrecise", "CycleCapacityUsed", "CapacityUsedPrecise", "CapacityUsed")

        raw_unit = acc.get("CapacityUnit")
        raw_origin_unit = acc.get("OriginUnit")
        unit = str(raw_unit or raw_origin_unit or "credits").strip() or "credits"
        origin_unit = str(raw_origin_unit or raw_unit or "").strip()
        credit_unit = is_credit_unit(unit)
        raw_ctype = acc.get("CapacityType")
        try:
            capacity_type = int(raw_ctype) if raw_ctype is not None and str(raw_ctype).strip() != "" else None
        except (TypeError, ValueError):
            capacity_type = None

        slice_period = None
        slice_details = acc.get("SlicePeriodUsageDetails")
        if isinstance(slice_details, list) and slice_details:
            picked = None
            for item in slice_details:
                if isinstance(item, dict):
                    picked = item
                    break
            if picked:
                def _pick(d, *keys):
                    for key in keys:
                        if key in d and d.get(key) not in (None, ""):
                            return d.get(key)
                    return None
                s_size = _safe_nonneg_float(_pick(
                    picked, "SliceCapacitySizePrecise", "SliceCapacitySize",
                    "TotalCapacity", "CapacitySize"))
                s_remain = _safe_nonneg_float(_pick(
                    picked, "SliceCapacityRemainPrecise", "SliceCapacityRemain",
                    "RemainCapacity", "CapacityRemain"))
                s_used = _safe_nonneg_float(_pick(
                    picked, "SliceCapacityUsedPrecise", "SliceCapacityUsed",
                    "UsedCapacity", "CapacityUsed"))
                if capacity_type == 4 and size <= 0 and remain <= 0:
                    size, remain, used = s_size, s_remain, s_used
                slice_period = {
                    "start_time": str(_pick(picked, "SliceStartTime", "BeginTime", "StartTime") or ""),
                    "end_time": str(_pick(picked, "SliceEndTime", "EndTime", "SliceExpireTime") or ""),
                    "size": round(s_size, 2),
                    "remain": round(s_remain, 2),
                    "used": round(s_used, 2),
                }

        if size > 0 and used <= 0 and remain <= size:
            used = max(0.0, size - remain)
        elif size > 0 and remain <= 0 and used < size:
            remain = max(0.0, size - used)

        # 提取发放原因（如“官方活动发放”、“拉新奖励”等）
        grant_reason = ""
        for attr in (acc.get("AccountAttributes") or []):
            if isinstance(attr, dict) and attr.get("Key") == "grantReason":
                grant_reason = str(attr.get("Value") or "")
                break

        # 提取创建时间（毫秒时间戳转换）
        create_time = ""
        raw_create = acc.get("CreateTime")
        if raw_create:
            try:
                ts = float(raw_create)
                if ts > 1e11:
                    ts /= 1000.0
                create_time = wb_time.strftime("%Y-%m-%d %H:%M:%S", wb_time.localtime(ts))
            except Exception:
                create_time = str(raw_create)

        end_time_str = acc.get("CycleEndTime") or acc.get("ExpiredTime") or ""
        # 到期认「抵扣截止时间」而不是「周期结束时间」：周期结束只是计费周期
        # 的边界，积分未必跟着作废。免费包/体验版这两个字段能差 8 年，只认
        # CycleEndTime 会让这类账号每到月底都被误判成「即将到期」。
        expire_time_str = deduction_end_text(acc) or end_time_str
        days_left = None
        is_expired = False
        no_expiry = False
        if expire_time_str:
            try:
                clean_time = expire_time_str.replace("T", " ")[:19]
                end_ts = wb_time.mktime(time.strptime(clean_time, "%Y-%m-%d %H:%M:%S"))
                diff_sec = end_ts - time.time()
                if diff_sec > EXPIRY_SENTINEL_DAYS * 86400.0:
                    no_expiry = True
                else:
                    days_left = round(diff_sec / 86400.0, 1)
                    is_expired = diff_sec < 0
            except Exception:
                pass

        in_usage = bool(acc.get("InUsage"))
        if not in_usage and not is_expired and remain > 0 and used > 0:
            in_usage = True

        return {
            "name": pkg_name,
            "package_code": pkg_code,
            "product_name": acc.get("ProductName") or "",
            "sub_product_name": acc.get("SubProductName") or "",
            "grant_reason": grant_reason,
            "resource_id": acc.get("ResourceId") or "",
            "deal_name": acc.get("DealName") or "",
            "create_time": create_time,
            "remain": round(remain, 2),
            "used": round(used, 2),
            "size": round(size, 2),
            "unit": unit,
            "origin_unit": origin_unit,
            "is_credit_unit": credit_unit,
            "capacity_type": capacity_type,
            "slice_period": slice_period,
            "in_usage": in_usage,
            "auto_renew": bool(acc.get("AutoRenewFlag") or acc.get("SupportAutoRenew")),
            "cycle_start_time": acc.get("CycleStartTime") or "",
            "cycle_end_time": end_time_str,
            "expire_time": expire_time_str,
            "no_expiry": no_expiry,
            "days_left": days_left,
            "is_expired": is_expired,
            "status": acc.get("Status", 0),
        }

    #: 上游 free/paid packages 的 PageSize 上限就是 200（传 500 直接回 400）。
    PACKAGE_PAGE_SIZE = 200
    #: 分页兜底上限：10 页 × 200 = 2000 条实例，正常账号一辈子也用不到。
    PACKAGE_MAX_PAGES = 10

    def _paged_packages(self, url, body, headers):
        """按页把套餐实例拉全。

        签到与成长计划每天各发一个 100 积分包，一个活跃号两三个月就能攒到 200 条
        以上；只拉第一页会让后面的实例静默丢失——面板上就是「签到 28 天却看不到
        任何记录」。任何一页失败只返回已经拿到的部分，不让整次刷新失败。
        """
        accounts = []
        total = None
        for page in range(1, self.PACKAGE_MAX_PAGES + 1):
            body_page = dict(body, PageNumber=page, PageSize=self.PACKAGE_PAGE_SIZE)
            try:
                res = http_json(url, data=json.dumps(body_page).encode(), method="POST",
                                headers=headers, timeout=20, proxy=self.proxy)
            except Exception:
                break
            data = res.get("data") or {}
            chunk = data.get("Accounts") or []
            if total is None:
                try:
                    total = int(data.get("TotalCount"))
                except (TypeError, ValueError):
                    total = None
            accounts.extend(chunk)
            if len(chunk) < self.PACKAGE_PAGE_SIZE:
                break
            if total is not None and len(accounts) >= total:
                break
        return accounts

    def _recover_billing_auth(self, err_str, retry_request, renew):
        """Recover a credential-shaped billing failure without parking healthy accounts.

        Returns ``(True, response)`` when a refresh + retry succeeded, or
        ``(False, result_dict)`` with a user-facing error dict. Transient
        refresh/retry failures keep the account usable instead of setting
        ``token_expired`` / ``need_relogin``.
        """
        if not self.refresh_token:
            self.token_expired = True
            self._set_last_error("登录已过期，请重新登录", detail=err_str)
            return False, {"ok": False, "error": "登录已过期，请在账号管理页重新扫码登录", "need_relogin": True}
        try:
            refreshed = bool(renew())
        except Exception as refresh_exc:
            refresh_err = _format_http_error(refresh_exc)
            if _auth_failure_text(refresh_err):
                self.token_expired = True
                self._set_last_error("登录已过期，请重新登录", detail=refresh_err)
                return False, {"ok": False, "error": "登录已过期，请在账号管理页重新扫码登录", "need_relogin": True}
            self._set_last_error("刷新凭证失败", detail=refresh_err)
            return False, {"ok": False, "error": refresh_err}
        if refreshed:
            try:
                return True, retry_request()
            except Exception as retry_exc:
                retry_err = _format_http_error(retry_exc)
                if _auth_failure_text(retry_err):
                    self.token_expired = True
                    self._set_last_error("登录已过期，请重新登录", detail=retry_err)
                    return False, {"ok": False, "error": "登录已过期，请在账号管理页重新扫码登录", "need_relogin": True}
                self._set_last_error("刷新余额失败", detail=retry_err)
                return False, {"ok": False, "error": retry_err}
        if os.environ.get("WB_GO_PARENT") == "1" or self.is_api_key:
            return False, {"ok": False, "error": err_str}
        if self.refresh_revocation_confirmed:
            msg = str(self.last_error or "登录已过期，请在账号管理页重新扫码登录")
            return False, {"ok": False, "error": msg, "need_relogin": True}
        if getattr(self, "token_expired", False):
            return False, {"ok": False, "error": "登录已过期，请在账号管理页重新扫码登录", "need_relogin": True}
        # refresh() failed transiently (network / 5xx): report the refresh error
        # without parking an otherwise usable account.
        msg = str(self.last_error or err_str)
        return False, {"ok": False, "error": msg}

    def _fetch_checkin_status(self, headers):
        """每日签到状态快照（`credits.checkin`）；拿不到返回 None。

        国内版详细积分路径与国际版 fallback 路径共用：签到状态端点两端都在
        `chat_upstream` 上，且和签到本身一样要求 Electron 渲染进程 UA，沿用
        billing_ua 会拿不到 today_checked_in。失败一律吞掉，不影响积分刷新。
        """
        cfg = get_realm_config(self.realm)
        try:
            checkin_url = cfg.get("chat_upstream", "https://copilot.tencent.com") + CHECKIN_STATUS_PATH
            checkin_headers = dict(headers)
            _dir = (getattr(self, "accounts_dir", "")
                    or (os.path.dirname(self.path) if self.path else ""))
            checkin_headers["User-Agent"] = wb_identity.checkin_ua(self.realm, accounts_dir=_dir)
            checkin_headers.pop("Accept-Language", None)
            c_res = http_json(checkin_url, data=b"{}", method="POST", headers=checkin_headers,
                              timeout=10, proxy=self.proxy)
            c_data = c_res.get("data") or {}
            if not isinstance(c_data, dict) or not (
                    "today_checked_in" in c_data or "active" in c_data):
                return None
            return {
                "today_checked_in": c_data.get("today_checked_in", False),
                "streak_days": c_data.get("streak_days", 0),
                "daily_credit": c_data.get("daily_credit", 0),
                "today_credit": c_data.get("today_credit", 0),
                "active": c_data.get("active", True),
                "updated_iso": wb_time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        except Exception:
            return None

    def _fetch_credits_cn_detailed(self):
        cfg = get_realm_config(self.realm)
        renew = prepare_refresh(self)
        headers = self.headers(purpose="billing")
        headers["X-Client-Platform"] = "web"
        base_billing = cfg["billing_upstream"]

        # 1. 套餐概览
        summary_url = base_billing + RESOURCE_SUMMARY_PATH
        try:
            s_res = http_json(summary_url, data=b"{}", method="POST", headers=headers,
                              timeout=15, proxy=self.proxy)
        except Exception as exc:
            err_str = _format_http_error(exc)
            if not _auth_failure_text(err_str):
                raise
            def _retry_summary():
                h = self.headers(purpose="billing")
                h["X-Client-Platform"] = "web"
                return http_json(summary_url, data=b"{}", method="POST", headers=h,
                                 timeout=15, proxy=self.proxy)
            ok, recovered = self._recover_billing_auth(err_str, _retry_summary, renew)
            if not ok:
                return recovered
            s_res = recovered
            headers = self.headers(purpose="billing")
            headers["X-Client-Platform"] = "web"
        if s_res.get("code") != 0:
            return {"ok": False, "error": s_res.get("msg") or f"code {s_res.get('code')}"}
        s_data = s_res.get("data") or {}
        # 同一份摘要顺带给出档位（#505）：国内版的详细积分路径本来就在打这个
        # 接口，不额外花请求。企业账号跳过——上游对它们的 IsPaidUser 语义
        # 还没验证过，写进去会把「企业额度」覆盖成「免费」。
        if not self.is_enterprise():
            tier = tier_from_summary(s_data)
            if tier:
                self.apply_tier(tier)
        paid_flag = self.tier_paid()
        if paid_flag is None:
            paid_flag = bool(s_data.get("IsPaidUser"))
        summary_pkgs = s_data.get("Packages") or []
        pkg_codes = [p.get("PackageCode") for p in summary_pkgs if p.get("PackageCode")]

        # 2. 免费包：Status 必须带 0/1/2/3。
        #    只查 [0]（有效）会把用光的实例全部滤掉：签到发的 100 积分包一被用完就
        #    变 status=3，于是「签到 N 天」在明细里一条都看不到，「已用完/过期」这个
        #    筛选永远是空的。实测同一个号：[0] 只回 5 条，[0,1,2,3] 回 89 条。
        free_accs = []
        if pkg_codes:
            free_url = base_billing + RESOURCE_FREE_PACKAGES_PATH
            free_accs = self._paged_packages(
                free_url, {"PackageCodes": pkg_codes, "Status": [0, 1, 2, 3]}, headers)

        # 3. 付费包
        paid_accs = []
        if pkg_codes:
            paid_url = base_billing + RESOURCE_PAID_PACKAGES_PATH
            paid_accs = self._paged_packages(
                paid_url, {"PackageCodes": pkg_codes, "Status": [0, 3], "NeedRenewInfo": True}, headers)

        # 4. 每日签到状态
        checkin_info = self._fetch_checkin_status(headers)

        packages = []
        seen_account_ids = set()
        for raw_acc in (free_accs + paid_accs):
            acc_id = raw_acc.get("AccountId")
            if acc_id and acc_id in seen_account_ids:
                continue
            if acc_id:
                seen_account_ids.add(acc_id)
            packages.append(self._parse_package_account(raw_acc))

        point_packages = [p for p in packages if not p.get("is_credit_unit", True)]
        packages = [p for p in packages if p.get("is_credit_unit", True)]
        daily_slice_packages = [p for p in packages if p.get("capacity_type") == 4]

        tot_remain = sum(p["remain"] for p in packages)
        tot_used = sum(p["used"] for p in packages)
        tot_size = sum(p["size"] for p in packages)

        # 汇总口径：明细列表只是"上游还愿意返回的实例"，签到的 100 积分包用完就变成
        # status=3 并逐渐被上游回收，对这些实例求和会得到远小于真实累计的数字
        # （实测同一时刻：列表求和 900 / 500，官方 summary 累计 8863 / 8465）。
        # resource-summary 的 Packages[] 才是累计值，拿得到就以它为准。
        # 过滤掉非 credits 单位（如 point 资源点包），免得误计入积分余额。
        credit_summary = [
            sp for sp in summary_pkgs
            if isinstance(sp, dict)
            and is_credit_unit(sp.get("CapacityUnit") or sp.get("OriginUnit"))
        ]
        sum_size = sum(_safe_nonneg_float(sp.get("CycleTotalCapacity")) for sp in credit_summary)
        sum_used = sum(_safe_nonneg_float(sp.get("CycleUsedCapacity")) for sp in credit_summary)
        sum_remain = sum(_safe_nonneg_float(sp.get("CycleRemainCapacity")) for sp in credit_summary)
        if sum_size > 0:
            tot_size, tot_used, tot_remain = sum_size, sum_used, sum_remain

        tot_remain = round(tot_remain, 2)
        tot_used = round(tot_used, 2)
        tot_size = round(tot_size, 2)

        # 排序：使用中优先 -> 未过期中按到期时间升序 -> 已过期排最后
        def _pkg_sort_key(p):
            in_use_score = 0 if p.get("in_usage") else 1
            expired_score = 1 if p.get("is_expired") else 0
            days = p.get("days_left") if p.get("days_left") is not None else 99999
            if days < 0:
                days = 99999 + abs(days)
            return (in_use_score, expired_score, days, -p.get("remain", 0))

        packages.sort(key=_pkg_sort_key)

        # 查找最早到期的有效包（有剩余积分且未过期）
        active_pkgs = [p for p in packages if p.get("remain", 0) > 0 and not p.get("is_expired") and p.get("days_left") is not None]
        active_pkgs.sort(key=lambda p: p["days_left"])
        earliest_expiring = None
        if active_pkgs:
            ep = active_pkgs[0]
            earliest_expiring = {
                "name": ep["name"],
                "package_code": ep.get("package_code", ""),
                "remain": ep["remain"],
                "cycle_end_time": ep["cycle_end_time"],
                "days_left": ep["days_left"],
            }

        self.credits = {
            "remain": tot_remain,
            "used": tot_used,
            "size": tot_size,
            "used_percent": f"{(tot_used / tot_size * 100):.1f}%" if tot_size > 0 else "0.0%",
            "remain_percent": f"{(tot_remain / tot_size * 100):.1f}%" if tot_size > 0 else "100.0%",
            "is_paid_user": paid_flag,
            "checkin": checkin_info,
            "earliest_expiring": earliest_expiring,
            "daily_slice_packages": daily_slice_packages,
            "resource_points_remain": round(sum(p["remain"] for p in point_packages), 2),
            "packages": packages,
            "updated_at": time.time(),
            "updated_iso": wb_time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        return {"ok": True, "credits": self.credits}

    def _fetch_credits_fallback(self):
        cfg = get_realm_config(self.realm)
        now = wb_time.strftime("%Y-%m-%d %H:%M:%S")
        body = {
            "PageNumber": 1,
            "PageSize": 100,
            "ProductCode": "p_tcaca",
            "Status": [0, 3],
            "PackageEndTimeRangeBegin": now,
            "PackageEndTimeRangeEnd": "2036-01-01 00:00:00",
        }
        url = cfg["billing_upstream"] + GET_RESOURCE_PATH
        renew = prepare_refresh(self)
        headers = self.headers(purpose="billing")
        try:
            res = http_json(url, data=json.dumps(body).encode(), method="POST", headers=headers,
                            timeout=30, proxy=self.proxy)
        except Exception as exc:
            err_str = _format_http_error(exc)
            if _auth_failure_text(err_str):
                def _retry_fallback():
                    h = self.headers(purpose="billing")
                    return http_json(url, data=json.dumps(body).encode(), method="POST", headers=h,
                                     timeout=30, proxy=self.proxy)
                ok, recovered = self._recover_billing_auth(err_str, _retry_fallback, renew)
                if not ok:
                    return recovered
                res = recovered
                headers = self.headers(purpose="billing")
            else:
                return {"ok": False, "error": err_str}
        data = res.get("data", {}).get("Response", {}).get("Data", {})
        accounts = data.get("Accounts") or []
        packages = []
        for a in accounts:
            if isinstance(a, dict):
                packages.append(self._parse_package_account(a))
        point_packages = [p for p in packages if not p.get("is_credit_unit", True)]
        packages = [p for p in packages if p.get("is_credit_unit", True)]
        daily_slice_packages = [p for p in packages if p.get("capacity_type") == 4]

        tot_remain = round(sum(p["remain"] for p in packages), 2)
        tot_used = round(sum(p["used"] for p in packages), 2)
        tot_size = round(sum(p["size"] for p in packages), 2)

        def _pkg_sort_key(p):
            in_use_score = 0 if p.get("in_usage") else 1
            expired_score = 1 if p.get("is_expired") else 0
            days = p.get("days_left") if p.get("days_left") is not None else 99999
            if days < 0:
                days = 99999 + abs(days)
            return (in_use_score, expired_score, days, -p.get("remain", 0))

        packages.sort(key=_pkg_sort_key)

        active_pkgs = [p for p in packages if p.get("remain", 0) > 0 and not p.get("is_expired") and p.get("days_left") is not None]
        active_pkgs.sort(key=lambda p: p["days_left"])
        earliest_expiring = None
        if active_pkgs:
            ep = active_pkgs[0]
            earliest_expiring = {
                "name": ep["name"],
                "package_code": ep.get("package_code", ""),
                "remain": ep["remain"],
                "cycle_end_time": ep["cycle_end_time"],
                "days_left": ep["days_left"],
            }

        prev_credits = getattr(self, "credits", None)
        prev_checkin = (prev_credits.get("checkin")
                        if isinstance(prev_credits, dict) else None)
        prev_updated_iso = (str(prev_credits.get("updated_iso") or "")
                            if isinstance(prev_credits, dict) else "")
        checkin_info = self._fetch_checkin_status(headers) if self.realm == "intl" else None
        if checkin_info is None and isinstance(prev_checkin, dict):
            checkin_info = dict(prev_checkin)
            if not checkin_info.get("updated_iso") and prev_updated_iso:
                checkin_info["updated_iso"] = prev_updated_iso
        self.credits = {
            "remain": tot_remain,
            "used": tot_used,
            "size": tot_size,
            "used_percent": f"{(tot_used / tot_size * 100):.1f}%" if tot_size > 0 else "0.0%",
            "remain_percent": f"{(tot_remain / tot_size * 100):.1f}%" if tot_size > 0 else "100.0%",
            # 国际版的 `get-user-resource` 没有档位字段，这里用计费摘要的结论
            # （#505）；摘要还没跑过时按免费处理，与旧行为一致。
            "is_paid_user": bool(self.tier_paid()),
            "checkin": checkin_info,
            "earliest_expiring": earliest_expiring,
            "daily_slice_packages": daily_slice_packages,
            "resource_points_remain": round(sum(p["remain"] for p in point_packages), 2),
            "packages": packages,
            "updated_at": time.time(),
            "updated_iso": wb_time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        return {"ok": True, "credits": self.credits}

    def jwt_enterprise_id(self, token=None):
        """企业空间 id，取自 token 自身（或已存的 accessToken）。

        企业账号是登录时切到企业空间换来的 token（token_source=enterprise_switch），
        账号文件里的 enterpriseId 常常是空的——只有 token 里有。拿不到就返回 ""。
        """
        return str(_jwt_claims(token or self.access_token).get("enterprise_id") or "")

    def is_enterprise(self):
        """True when this account belongs to an enterprise (team) space.

        Enterprise members have no personal resource packages, so the personal
        billing endpoint always answers TotalCount=0 and the panel shows 0/0.
        Their credit lives on /billing/meter/get-enterprise-user-usage instead.
        """
        return bool(self.enterprise_id or self.jwt_enterprise_id())

    def uses_enterprise_billing(self):
        """额度是不是该走企业口径端点。

        静态 API Key 也走这一条：它没有个人账号身份，个人
        get-user-resource 对它返回 200 但 Accounts 为空（实测），复用个人
        逻辑的话余额恒 0，积分保底会把可用号当成耗尽号挡死。
        """
        return bool(self.is_api_key or self.is_enterprise())

    def _fetch_credits_enterprise(self):
        """企业账号积分：周期内已用 + 周期额度，剩余 = 额度 - 已用。

        上游只回 4 个字段：credit（本周期已消耗，实测随时间单调递增）、
        limitNum（周期额度）、cycleStartTime / cycleEndTime。没有包列表，
        所以合成一个包条目，让看板的明细弹窗与到期提示照常工作。
        """
        cfg = get_realm_config(self.realm)
        # 静态 Key 必须走 /v2 前缀（见 ENTERPRISE_USAGE_PATH_V2 的注释）。
        path = (ENTERPRISE_USAGE_PATH_V2 if self.is_api_key
                else ENTERPRISE_USAGE_PATH)
        url = cfg["billing_upstream"] + path
        headers = self.headers(purpose="billing")
        headers["X-Client-Platform"] = "web"
        try:
            res = http_json(url, data=b"{}", method="POST", headers=headers,
                            timeout=15, proxy=self.proxy)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        data = res.get("data") or {}
        try:
            used = round(float(data.get("credit") or 0), 2)
        except (TypeError, ValueError):
            used = 0.0
        try:
            size = round(float(data.get("limitNum") or 0), 2)
        except (TypeError, ValueError):
            size = 0.0
        # 上游只给额度与已用；已用超过额度（或额度缺失）时不要算出负余额。
        remain = round(max(0.0, size - used), 2) if size > 0 else 0.0

        cycle_start = str(data.get("cycleStartTime") or "")
        cycle_end = str(data.get("cycleEndTime") or data.get("cycleResetTime") or "")
        # 企业额度按周期重置（额度回满），不是到期作废：cycleEndTime 到期后
        # 额度是回满而不是清零。所以它不参与到期倒计时——把它算成「即将到期」
        # 会让企业账号永远落在临期窗口里。
        days_left = None
        is_expired = False
        no_expiry = True

        package = {
            "name": "企业额度" if size else "企业周期额度",
            "package_code": "enterprise",
            "product_name": "",
            "sub_product_name": "",
            "grant_reason": "企业空间发放",
            "resource_id": "",
            "deal_name": "",
            "create_time": cycle_start,
            "remain": remain,
            "used": used,
            "size": size,
            "unit": "credits",
            "in_usage": bool(used > 0),
            "auto_renew": True,
            "cycle_start_time": cycle_start,
            "cycle_end_time": cycle_end,
            "expire_time": "",
            "no_expiry": no_expiry,
            "days_left": days_left,
            "is_expired": is_expired,
            "status": 0,
        }
        self.credits = {
            "remain": remain,
            "used": used,
            "size": size,
            "used_percent": ("%.1f%%" % (used / size * 100)) if size > 0 else "0.0%",
            "remain_percent": ("%.1f%%" % (remain / size * 100)) if size > 0 else "100.0%",
            "is_paid_user": True,
            "is_enterprise": True,
            "checkin": None,
            "earliest_expiring": None,
            "packages": [package] if size > 0 else [],
            "updated_at": time.time(),
            "updated_iso": wb_time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        return {"ok": True, "credits": self.credits}

    def tier_paid(self):
        """True / False once the billing summary has answered, None when unknown.

        `None` is not "free": a summary that failed or never ran must not
        quietly withhold PRO models from a paying account. Callers fall back to
        the last credits snapshot instead (see __init__).
        """
        tier = self.tier if isinstance(self.tier, dict) else None
        if not tier:
            return None
        paid = tier.get("paid")
        return bool(paid) if paid is not None else None

    def tier_is_fresh(self, now=None):
        """True while the stored tier is inside TIER_TTL_SECONDS."""
        tier = self.tier if isinstance(self.tier, dict) else None
        if not tier or tier.get("paid") is None:
            return False
        try:
            checked = float(tier.get("checked_at") or 0)
        except (TypeError, ValueError):
            return False
        now = time.time() if now is None else now
        # `0 < delta` 会漏掉「刚读完」那一瞬间：同一毫秒内 delta 就是 0.0，
        # 于是第二次调用又去请求一次。只要求时间戳有效、且没超过 TTL。
        return checked > 0 and (now - checked) < TIER_TTL_SECONDS

    def apply_tier(self, info):
        """Record a billing-summary answer and mirror it into the credits view.

        The panel reads `credits.is_paid_user`; keeping the two in step is what
        makes the badge and the model gate agree. A partial answer is ignored
        rather than stored, so a malformed response cannot erase a known tier.
        """
        if not isinstance(info, dict) or info.get("paid") is None:
            return False
        self.tier = dict(info)
        self.is_paid_user = bool(info.get("paid"))
        if isinstance(self.credits, dict):
            self.credits["is_paid_user"] = self.is_paid_user
        return True

    def _fetch_tier_summary(self, headers=None):
        """Read the tier from the billing summary (#505).

        CN's detailed balance path already calls this endpoint, so it hands the
        parsed answer to apply_tier() instead of paying for a second request.
        The intl balance path (`get-user-resource`) carries neither
        `IsPaidUser` nor `SubscriptionPackageName`, so there this is one extra
        request per TIER_TTL_SECONDS.

        Returns None on any failure. "No answer" must never become a tier
        conclusion: 401 / non-zero code / network error leaves the previous
        value and its timestamp exactly as they were.
        """
        if self.uses_enterprise_billing():
            # 企业空间的 IsPaidUser 语义未验证（#505），先按「未知」处理。
            # 静态 Key 的个人计费摘要端点直接 401，同样按未知处理。
            return None
        if self.account_banned:
            # 账号已被上游封禁：这时再打计费接口只会继续喂风控。
            return None
        if headers is None:
            headers = self.headers(purpose="billing")
        headers = dict(headers)
        headers["X-Client-Platform"] = "web"
        url = get_realm_config(self.realm)["billing_upstream"] + RESOURCE_SUMMARY_PATH
        try:
            res = http_json(url, data=b"{}", method="POST", headers=headers,
                            timeout=15, proxy=self.proxy)
        except Exception:
            return None
        if not isinstance(res, dict) or res.get("code") != 0:
            return None
        return tier_from_summary(res.get("data"))

    def _refresh_tier_if_due(self):
        """Refresh the tier at most once per TIER_TTL_SECONDS."""
        if self.tier_is_fresh():
            return None
        info = self._fetch_tier_summary()
        if not info or not self.apply_tier(info):
            return None
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        return info

    def fetch_credits(self):
        """Refresh the balance; a refresh that shows credits again also lifts
        an early 402 park (revive_balance_cooldown).

        Serialised per account: the background refresher and the sign-in /
        daily-activity tasks all land here, and without the lock two
        overlapping calls would each spend an upstream billing request and
        then race to publish whichever answer came back second.
        """
        with self._credits_lock:
            if self.account_banned:
                return {"ok": False, "error": "账号已被上游封禁（11140），跳过积分查询"}
            synced = self.sync_managed_credential()
            if self.refresh_revocation_confirmed:
                return {"ok": False, "error": "上游已吊销会话，请重新登录"}
            if not synced:
                return {"ok": False, "error": "waiting for Go credential refresh"}
            fetch_started_at = time.time()
            res = self._fetch_credits_raw()
            if isinstance(res, dict) and res.get("ok"):
                self.revive_balance_cooldown(credits_updated_at=fetch_started_at)
                # 档位跟着积分刷新走（#505）：同一处节流、同一个后台循环，
                # 不新开定时器；失败不写结论，旧值和时间戳原样保留。
                tier = self._refresh_tier_if_due()
                if tier:
                    res = dict(res)
                    res["tier"] = tier
            return res

    def _fetch_credits_raw(self):
        # 静态 API Key 没有套餐概览/个人资源包：/billing/meter/get-user-resource-summary
        # 对它直接 401（实测，APISIX 层挡掉），个人 get-user-resource 返回空
        # Accounts。所以不进个人链路，直接问企业口径。
        if self.is_api_key:
            ent = self._fetch_credits_enterprise()
            if ent.get("ok"):
                return ent
            return ent
        if self.realm == "cn":
            try:
                res = self._fetch_credits_cn_detailed()
                # 企业账号在个人计费接口上没有资源包：返回 ok 但全是 0。
                # 这时改问企业用量接口，否则看板永远是 0/0。
                if res.get("ok") and not (self.credits or {}).get("size"):
                    if self.is_enterprise():
                        ent = self._fetch_credits_enterprise()
                        if ent.get("ok"):
                            return ent
                if res.get("ok"):
                    return res
                # 若详细接口明确返回认证失败，直接上报，不再尝试 fallback
                # （fallback 使用相同 token，会得到同样的 401）。
                err = res.get("error", "")
                if err and (_auth_failure_text(err) or "登录" in err):
                    self.token_expired = True
                    self._set_last_error("登录已过期，请重新登录")
                    return res
            except Exception:
                pass
            if self.is_enterprise():
                try:
                    ent = self._fetch_credits_enterprise()
                    if ent.get("ok"):
                        return ent
                except Exception:
                    pass
        return self._fetch_credits_fallback()

    def _set_last_error(self, message, detail=None):
        """Record refresh errors alongside the state shown in the panel."""
        with self._throttle_lock:
            self.last_error = str(message)[:200]
            self.last_error_detail = str(detail)[:2000] if detail else ""

    def note_error(self, message, cooldown=60, single_account=False, model=None, until=None,
                   detail=None):
        with self._throttle_lock:
            self.last_error = str(message)[:200]
            # The visible label keeps its existing truncation; `detail` carries the
            # untouched upstream body so the panel can show it on hover.
            self.last_error_detail = str(detail)[:2000] if detail else ""
            if _auth_failure_text(message):
                self.token_expired = True
            if model:
                # Model-scoped throttle: keep the account usable for every other model.
                wait = max(1.0, float(until) - time.time()) if until else (
                    3.0 if single_account else float(cooldown))
                now = time.time()
                self.model_cooldowns[model] = now + wait
                # 起始时刻：面板要如实说「限流时刻 + 恢复时间」，而恢复时刻减不出
                # 起始时刻（wait 来自 60s→10m 的阶梯，不落库）。记这一次就够了。
                self.model_cooldowns_at[model] = now
                return
            actual_cooldown = 3 if single_account else cooldown
            self.cooldown_until = time.time() + actual_cooldown
            self.cooldown_at = time.time()

    def note_restricted(self, detail="", cooldown=None):
        """上游账号级封禁（403 / code 11140）：直接禁用，且不自动恢复。

        实测正文：{"code":11140,"msg":"request illegal",...,"displayMsg":
        「账号存在异常行为，已被限制使用」}。官方客户端同样报这个错，说明是
        账号级标记而不是请求内容（magpie #1849 的对照：同一请求同一套头，有的
        账号 200、有的 403）。社区复盘（Zhengyuuuui/workbuddy2api 封禁事件）
        给出的处置口径是：看到 11140 立即停手，解封前严禁换号继续打同一台设备，
        否则设备指纹会连坐。

        与普通冷却的区别：没有到期时间，也不参与自动恢复。命中的账号会立即
        关闭 API 派发与自动任务并持久化；重启 / 刷新 token / 换身分 /「一键
        测试」都不会把它放回池子。官方解封后，由操作者在面板手动启用。
        """
        with self._throttle_lock:
            self.last_error = "HTTP 403 (account banned)"
            self.last_error_detail = str(detail)[:2000] if detail else ""
            self.enabled = False
            self.tasks_enabled = False
            self.account_banned = True
            if not self.banned_at:
                self.banned_at = time.time()
            self.restricted_until = 0.0
        return 0.0

    def note_balance_cooled(self, message="insufficient credits", detail=None):
        """402 / out of credits: park until the next local 04:00.

        A short cooldown would hand the empty account out again minutes
        later, and every request to it fails the same way; the daily reset
        is when credits come back, so that is the wall clock this waits for.
        A refresh that shows credits again can lift it early - see
        revive_balance_cooldown().
        """
        until = next_local_4am()
        with self._throttle_lock:
            self.last_error = str(message)[:200]
            self.last_error_detail = str(detail)[:2000] if detail else ""
            self.balance_until = max(self.balance_until, until)
            self.balance_note_at = time.time()
        return until

    def revive_balance_cooldown(self, credits_updated_at=None):
        """A balance refresh that shows credits again lifts the 402 park only.

        Rate-limit and model cooldowns stay exactly as they are; this is not
        a general clear_error().
        """
        if not self.balance_until:
            return False
        credits = self.credits if isinstance(self.credits, dict) else {}
        try:
            remain = int(credits.get("remain"))
        except (TypeError, ValueError):
            remain = None
        if remain is None or remain <= 0:
            return False
        with self._throttle_lock:
            if (credits_updated_at is not None
                    and self.balance_note_at > float(credits_updated_at)):
                return False
            self.balance_until = 0.0
            self.last_error = ""
            self.last_error_detail = ""
        return True

    def note_soft_rate(self, message):
        """Account-level rate limit: soft cooldown with exponential backoff."""
        with self._throttle_lock:
            self._decay_soft_streak()
            self.soft_streak += 1
            wait = soft_backoff(self.soft_streak)
            self.last_error = str(message)[:200]
            self.cooldown_until = max(self.cooldown_until, time.time() + wait)
            self.cooldown_at = time.time()
        return wait

    def _decay_soft_streak(self):
        """软限流阶梯也要有时间窗（调用方已持有 _throttle_lock）。

        这两条阶梯原先只加不减、只有成功才归零：昨天被限过 3 次，今天第一个
        429 就直接从 2400s 起步，后天起步更高，直到 7200s 封顶——账号明明已经
        恢复正常（面板测试通过），却动不动被按几十分钟到两小时，这正是「不断
        软限流」的另一半。窗口内才算连续，隔得久就回到第一档（600s / 60s）。
        """
        now = time.time()
        if FAIL_WINDOW and self.last_soft_at and now - self.last_soft_at > FAIL_WINDOW:
            self.soft_streak = 0
            self.unscoped_streak = 0
        self.last_soft_at = now

    def note_unscoped_rate(self, model):
        """An unscoped soft 429: grow its own streak, return this model's window.

        Counting is deliberately separate from soft_streak. Sharing one counter
        let the ladders feed each other: four unscoped 429s pushed the first
        genuinely credential-scoped one straight to the 7200s ceiling instead of
        starting at 600s, and a credential streak made the next unscoped window
        start high as well. Each scope now has its own count, and a served
        request clears both through note_success().
        """
        with self._throttle_lock:
            self._decay_soft_streak()
            self.unscoped_streak += 1
            return unverified_soft_backoff(self.unscoped_streak)

    def note_failure(self, message):
        """5xx / transport failure: feed the breaker counter."""
        with self._throttle_lock:
            self.last_error = str(message)[:200]
            self._decay_strikes()
            self.fails += 1
            if self.fails >= BREAKER_THRESHOLD:
                wait = breaker_backoff(self.fails)
                now = time.time()
                self.breaker_until = max(self.breaker_until, now + wait)
                self.breaker_at = now
        return self.breaker_until

    def _decay_strikes(self):
        """两次失败隔得太久就不再算「连续」，从头计数。

        调用方必须已持有 _throttle_lock。窗口设 0 时保持旧的累计语义。
        """
        now = time.time()
        if FAIL_WINDOW and self.last_fail_at and now - self.last_fail_at > FAIL_WINDOW:
            self.fails = 0
            self.degrade_count = 0
        self.last_fail_at = now

    def note_unknown_failure(self, message):
        """Unknown error: degrade counter plus the shared breaker counter."""
        with self._throttle_lock:
            self.last_error = str(message)[:200]
            self._decay_strikes()
            self.degrade_count += 1
            self.fails += 1
            now = time.time()
            if self.degrade_count >= DEGRADE_THRESHOLD:
                wait = degrade_backoff(self.degrade_count)
                self.degrade_until = max(self.degrade_until, now + wait)
                self.degrade_at = now
            if self.fails >= BREAKER_THRESHOLD:
                wait = breaker_backoff(self.fails)
                self.breaker_until = max(self.breaker_until, now + wait)
                self.breaker_at = now
        return self.degrade_until

    def note_success(self, model=None, request_started_at=None):
        """A served request clears every account-level penalty.

        It also lifts the `token_expired` park. A response the upstream really
        served is direct proof that the credential still works, yet that flag is
        process-local and only ever cleared by a successful refresh, a re-login
        or a restart. So an account parked by one credential-shaped 401 stayed
        unusable for the rest of the process lifetime: the panel's "test" would
        return a real model reply and still render 「凭证失效」, because
        `ready()` kept the account out of rotation. Nothing re-tests the token
        in between, so it never came back on its own.
        """
        cutoff = float(request_started_at) if request_started_at is not None else None
        with self._throttle_lock:
            if model:
                if cutoff is None or float(self.model_cooldowns_at.get(model, 0.0)) <= cutoff:
                    self.model_cooldowns.pop(model, None)
                    self.model_cooldowns_at.pop(model, None)
            self.soft_streak = 0
            self.unscoped_streak = 0
            self.fails = 0
            self.degrade_count = 0
            self.last_fail_at = 0.0
            self.last_soft_at = 0.0
            if cutoff is None or self.breaker_at <= cutoff:
                self.breaker_until = 0.0
            if cutoff is None or self.degrade_at <= cutoff:
                self.degrade_until = 0.0
            if float(self.balance_until or 0.0) <= time.time():
                self.last_error = ""
                self.last_error_detail = ""
            if cutoff is None or self.cooldown_at <= cutoff:
                self.cooldown_until = 0.0
            self.refresh_unsure_streak = 0
            self.refresh_unsure_total = 0
            self._refresh_unsure_next_at = 0.0
            self.refresh_unsure_reason = ""
            self.refresh_unsure_exhausted = False
            # An in-flight reply cannot undo a later refresh rejection or identity mismatch.
            if not self.refresh_revocation_confirmed and not getattr(self, "refresh_identity_mismatch", False):
                self.token_expired = False
                self.auth_failed_401 = False
                if not self._uncertain_refresh:
                    self.last_auth_error = ""
                    self.last_auth_error_at = 0.0

    def throttle_wait(self, model=None):
        """Seconds until this account can serve `model` again (0 = right now)."""
        if self.account_banned or not self.enabled or not self.access_token:
            return 0.0
        now = time.time()
        with self._throttle_lock:
            wait = max(0.0, self.cooldown_until - now,
                       self.breaker_until - now,
                       self.degrade_until - now)
            if not (model and self.model_is_free(model)):
                wait = max(wait, self.balance_until - now)
            if model:
                wait = max(wait, max(0.0, self.model_cooldowns.get(model, 0.0) - now))
        return wait

    def clear_error(self, model=None, keep_caps=False):
        """清掉限流状态；keep_caps 保留「上游判定额度用满」的禁用。

        换身分/重试要清的是限流窗口，而 6004 的禁用是上游给的窗口事实（恢复
        时刻之前这个组合就是不可用），不能顺手清掉——真机实测（2026-10-10）：
        auto-switch 开着时它会把刚记下的 cap 冷却一起清掉，6004 之后账号立刻
        又可用，禁用形同不存在。
        """
        with self._throttle_lock:
            if model:
                if not (keep_caps and self.cap_until(model) > 0):
                    self.model_cooldowns.pop(model, None)
                    self.model_cooldowns_at.pop(model, None)
            elif keep_caps:
                now = time.time()
                for mid in [m for m in self.model_cooldowns
                            if self.cap_until(m, now) <= 0]:
                    self.model_cooldowns.pop(mid, None)
                    self.model_cooldowns_at.pop(mid, None)
            else:
                self.model_cooldowns.clear()
                self.model_cooldowns_at.clear()
            if (self.last_error or self.cooldown_until
                    or self.last_error_detail or self.balance_until):
                self.last_error = ""
                self.last_error_detail = ""
                self.cooldown_until = 0
                self.balance_until = 0.0
            # 上游账号封禁（account_banned）故意不在这里清：它不是本机记的
            # 限流窗口，而是上游对账号的标记；换身分 / 重试 / 刷新都不该把
            # 它放回池子（见 note_restricted）。

    def clear_account_ban(self):
        """操作者手动启用账号时解除上游封禁标记。

        这是封禁唯一的解除入口。`clear_error()`、成功请求、token 刷新、重启
        和导入都不能调用它。
        """
        with self._throttle_lock:
            self.account_banned = False
            self.banned_at = 0.0
            self.restricted_until = 0.0

    def clear_model_cooldown(self, model):
        """只解除某个模型的限流，账号级状态原样保留。

        额度窗口探针（wb_window_probe）用它：探针证明该模型这条配额线已经
        重置，但这不等于账号本身恢复——一次网络故障留下的 cooldown_until
        不该被顺手清掉，否则 60 秒的账号冷却会被探针提前解除。
        """
        if not model:
            return
        with self._throttle_lock:
            self.model_cooldowns.pop(model, None)
            # 起始时刻一起清：留着它，同一个模型下次再被限流时，面板会显示
            # 上一次的开始时间（早于本次限流），把「刚开始 2 分钟」说成「很久了」。
            self.model_cooldowns_at.pop(model, None)

    def arm_model_cooldown(self, model, until, started_at=None):
        """把一条**已知**的限流窗口挂成模型冷却（重启后恢复用）。

        与 note_error 的分工：那个是「刚撞到」的现场记录，会一起写 last_error
        与 last_error_detail；这个是从盘上读回来的恢复，只补冷却，不改错误文案
        ——重启不该把「上次的报错」重新贴到账号行上。

        返回是否真的挂上了（窗口已过期或已有更晚的冷却时返回 False）。
        """
        if not model:
            return False
        try:
            until = float(until)
        except (TypeError, ValueError):
            return False
        now = time.time()
        if until <= now:
            return False
        with self._throttle_lock:
            if self.model_cooldowns.get(model, 0.0) >= until:
                return False
            self.model_cooldowns[model] = until
            try:
                started = float(started_at or 0)
            except (TypeError, ValueError):
                started = 0.0
            if started:
                self.model_cooldowns_at.setdefault(model, started)
        return True

def _human_delta(seconds):
    if seconds is None: return None
    if seconds <= 0: return "expired"
    days = seconds / 86400.0
    if days >= 1: return "%.0f days" % days
    hours = seconds / 3600.0
    if hours >= 1: return "%.1f hours" % hours
    return "%d min" % int(seconds / 60)


AUTH_CHALLENGE_MARK = "www-authenticate: "


def auth_challenge(headers):
    """The `WWW-Authenticate` value of a 401, whitespace-collapsed and bounded.

    Gateways such as APISIX answer a dead token with an HTML page whose reason
    lives only in this header (`Bearer realm="copilot", error="invalid_token"`).
    Reading it is what separates "the credential is bad" from "a proxy page
    answered", which the body alone cannot tell apart.
    """
    try:
        value = headers.get("www-authenticate") if headers else ""
    except Exception:
        return ""
    return " ".join(str(value or "").split())[:160]


def http_error_message(exc, detail, limit=None):
    """Diagnosis string for an HTTPError: `HTTP <code>: <body>`, plus the challenge.

    The challenge goes *before* the body on purpose. Callers truncate the label
    (80/150 chars) and `note_error` keeps only 200, so a header appended at the
    end would be the first thing cut - exactly the evidence that matters.
    """
    body = str(detail or "")
    if limit:
        body = body[:limit]
    code = getattr(exc, "code", "")
    challenge = auth_challenge(getattr(exc, "headers", None))
    if not challenge:
        return "HTTP %s: %s" % (code, body)
    return "HTTP %s (%s%s): %s" % (code, AUTH_CHALLENGE_MARK, challenge, body)


def _format_http_error(exc, limit=300):
    """Extract WWW-Authenticate header and response body from an HTTPError."""
    if isinstance(exc, urllib.error.HTTPError):
        body = ""
        try:
            raw = exc.read()
            if isinstance(raw, bytes):
                body = raw.decode("utf-8", errors="replace").strip()
            elif raw:
                body = str(raw).strip()
        except Exception:
            body = ""
        if not body:
            body = str(getattr(exc, "reason", "") or "").strip()
        return http_error_message(exc, body, limit=limit)
    return str(exc)


def _auth_failure_text(text):
    """True for a credential-shaped 401, not an intermediate proxy page.

    A bare 401 from openresty / nginx (an HTML error page) is not evidence
    that the token is dead: parking the account on it would take a healthy
    credential out of rotation until a manual re-login (#435). Only mark the
    account when the failure itself names authorization.

    RFC 6750 `error="invalid_token"` is such a naming, and it outranks the HTML
    bail-out: APISIX (copilot.tencent.com) rejects a dead token with an HTML
    page and puts the reason in `WWW-Authenticate`, so the body alone looks
    exactly like a proxy page while the header says the credential is bad.
    `http_error_message()` keeps that header in the diagnosis string.
    """
    lower = str(text or "").lower()
    if "invalid_token" in lower or "invalid-token" in lower:
        return True
    if "<html" in lower:
        return False
    # 与插件 0.1.10 对齐：上游把死会话说成这些措辞（不一定带 401）。
    if any(phrase in lower for phrase in _REFRESH_DEAD_PHRASES):
        return True
    # Error bodies often contain opaque request IDs or error codes (e.g. 14018)
    # whose digits happen to include ``401``.  When an explicit HTTP status is
    # present and is not 401, ignore bare ``401`` digits in the body while still
    # recognizing explicit credential-failure phrases.
    status = re.search(r"\bhttp(?:error)?\s+(\d{3})\b", lower)
    if status:
        if status.group(1) == "401":
            return True
        return ("unauthorized" in lower or "authorization" in lower
                or "token expired" in lower)
    explicit_401 = re.search(r"(?:^|[\s:(])401(?:$|[\s:),.])", lower)
    return (explicit_401 is not None
            or "unauthorized" in lower or "authorization" in lower
            or "token expired" in lower)


def _human_left(seconds):
    """还剩多久，精确到秒（对外解释「为什么现在不能用」时用）。

    `_human_delta` 是给凭据有效期那种以天计的场景用的，小于一分钟一律写
    「0 min」；而冷却/熔断的剩余时间经常就是几十秒，写成 0 分钟会让人以为
    账号已经可用、网关还在挡它。
    """
    secs = max(0, int(round(seconds)))
    if secs < 60:
        return "%ds" % secs
    if secs < 3600:
        m, s = divmod(secs, 60)
        return "%dm%02ds" % (m, s) if s else "%dm" % m
    if secs < 86400:
        h, rem = divmod(secs, 3600)
        m = rem // 60
        return "%dh%02dm" % (h, m) if m else "%dh" % h
    return "%.1f days" % (secs / 86400.0)

class SessionAffinity(object):
    """Which upstream account served a conversation, so the next turn can go
    back to it.

    Each conversation keeps a short most-recently-used list rather than a single
    account. The front entry is what `get()` returns - the account the last turn
    went to. The entries behind it are the accounts that served the conversation
    before that, most recent first: when the front one is unusable (cooling,
    parked, disabled) the next pick prefers an account this conversation has
    already warmed upstream over a cold one, so the prompt cache survives the
    move instead of being rebuilt from scratch. Every entry expires on its own
    clock, so an account the conversation has not visited for a while drops out
    by itself.

    The history is small on purpose (`history`, 3): it is a list of accounts
    that may still hold the conversation's prefix, not a load-balancing device.
    """

    def __init__(self, ttl=7200, max_entries=5000, history=3):
        self.ttl = ttl
        self.max_entries = max_entries
        self.history = max(1, int(history))
        self.bindings = {}
        self._lock = threading.Lock()
    def _live(self, key, now):
        """The conversation's unexpired entries, dropping the rest in place."""
        entries = self.bindings.get(key) or []
        live = [entry for entry in entries if entry[1] > now]
        if live:
            self.bindings[key] = live
        else:
            self.bindings.pop(key, None)
        return live
    def get(self, key):
        """The account the last turn went to (slides its expiry), or None."""
        if not key: return None
        with self._lock:
            now = time.time()
            live = self._live(key, now)
            if not live: return None
            uid, _exp = live[0]
            live[0] = (uid, now + self.ttl)
            return uid
    def recent(self, key):
        """Every unexpired account of this conversation, most recent first."""
        if not key: return []
        with self._lock:
            return [uid for uid, _exp in self._live(key, time.time())]
    def bind(self, key, uid):
        """Make `uid` the front entry, deduped and capped at `history`."""
        if not key or not uid: return
        now = time.time()
        with self._lock:
            if len(self.bindings) >= self.max_entries:
                self.bindings = {k: v for k, v in self.bindings.items()
                                 if v and v[0][1] > now}
                while key not in self.bindings and len(self.bindings) >= self.max_entries:
                    oldest_key = min(self.bindings, key=lambda k: self.bindings[k][0][1])
                    self.bindings.pop(oldest_key, None)
            entries = [entry for entry in (self.bindings.get(key) or [])
                       if entry[0] != uid]
            entries.insert(0, (uid, now + self.ttl))
            self.bindings[key] = entries[:self.history]
    def demote(self, key, uid=None):
        """Drop one account from the conversation, keeping the others.

        The failure paths use this instead of `unbind`: the account that just
        failed (429 / 402 / 401 / 5xx / dropped connection) must not be handed
        the next attempt, but the accounts before it may still hold this
        conversation's prefix upstream - the next pick should try them before
        falling back to a cold one. Dropping the front entry is the default;
        pass `uid` to drop a specific one.
        """
        if not key: return
        with self._lock:
            entries = self.bindings.get(key) or []
            if uid is None:
                entries = entries[1:]
            else:
                entries = [entry for entry in entries if entry[0] != uid]
            if entries:
                self.bindings[key] = entries
            else:
                self.bindings.pop(key, None)
    def unbind(self, key):
        if not key: return
        with self._lock:
            self.bindings.pop(key, None)

def _realm_limit(values, realm):
    """One guard's value for an account's realm.

    `values` is the map wb_settings.limit_values() hands over -
    {"global": g, "intl": ..., "cn": ...}. A blank or unrecognised realm falls
    back to the global default, so an account whose realm could not be detected
    is still guarded by the global number.
    """
    if isinstance(values, dict):
        value = values.get(realm)
        if value is None:
            value = values.get("global")
    else:
        value = values
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


class CreditsRefresher(threading.Thread):
    """Keep account credit balances fresh, off the request path.

    The dispatch preference reads `account.credits`, which only the sign-in and
    daily-activity tasks used to refresh: an account could go days without an
    update, and a restart inherited whatever balance was on disk. Every tick
    this refreshes the single stalest account that is past the TTL, so the
    upstream billing calls stay bounded - one per tick - and land spread across
    the pool instead of arriving as a burst. A failed account is parked for six
    hours so a broken credential cannot be retried on every tick.

    The request volume is capped by the tick, not by the pool size: at the
    default half-hour tick that is at most 48 billing calls a day however many
    accounts there are. With a 12-hour TTL a 28-account pool wants 56 calls a
    day, so the tick - not the TTL - is the binding limit and the effective
    refresh age settles a little above the TTL. That is the intended trade:
    the preference is measured in days, so a few extra hours of drift is worth
    far less than the calls it saves.

    The first tick after a start is the one exception to the half-hour rhythm:
    it fires after FIRST_TICK_DELAY (20s) instead of a full interval, because a
    restart would otherwise serve a stale on-disk snapshot for the whole first
    tick. One refresh of a CN account is 3-6 billing requests in the normal case
    (summary + free/paid package pages + check-in probe), not a single call, so
    each process start spends roughly one extra refresh's worth. The
    steady-state cap of 48 refreshes a day is unchanged; a deployment that
    restarts often should read this constant as "restart frequency buys billing
    calls", not as a free change.
    """

    def __init__(self, pool, interval_seconds=1800, warm_start=None, warm_gap=2.0):
        super().__init__(daemon=True, name="credits-refresher")
        self.pool = pool
        self.interval_seconds = max(60.0, float(interval_seconds))
        # 启动后第一轮刷全部账号，而不是只刷一个。余额是调度与保留线的输入，
        # 而重启时内存里只有磁盘上那份可能几小时前的快照；只刷一个账号意味着
        # 其余账号仍按旧余额放行请求。整个过程跑在本线程里，服务不等它。
        if warm_start is None:
            raw = os.environ.get("WB_CREDITS_WARM_START", "1").strip().lower()
            warm_start = raw not in ("0", "false", "no", "off")
        self._managed = os.environ.get("WB_GO_PARENT") == "1"
        self.warm_start = bool(warm_start)
        self.warm_gap = max(0.0, float(warm_gap))
        self.last_run = None
        self.last_uid = None
        self.last_error = None
        self.logs = []
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._parked = {}          # uid -> epoch until which we skip it
        self._failed_cooldown = 6 * 3600.0

    def log(self, msg):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self.logs.append("[%s] %s" % (stamp, msg))
        if len(self.logs) > 40:
            self.logs = self.logs[-40:]

    def stop(self):
        self._stop_event.set()
        self._wake.set()

    def wake(self):
        self._wake.set()

    def ttl_seconds(self):
        """The current TTL in seconds - the one place the unit is applied."""
        try:
            import wb_settings
            hours = wb_settings.credits_refresh_hours(self.pool.dir)
        except Exception:
            return 0.0
        try:
            return max(0.0, float(hours)) * 3600.0
        except (TypeError, ValueError):
            return 0.0

    def stalest_account(self, ttl_seconds, now=None):
        """The account whose balance is oldest and past the TTL, or None.

        A balance that was never fetched counts as infinitely old, so a fresh
        install fills in its accounts before any timed-out one is revisited.
        """
        now = time.time() if now is None else now
        active_uid = active_client_uid()
        try:
            import wb_proxy as _proxy_mod
        except Exception:
            _proxy_mod = None
        with self.pool._lock:
            accounts = list(self.pool.accounts)
        chosen = None
        chosen_age = None
        for account in accounts:
            if not account.enabled or not account.access_token:
                continue
            if active_uid and account.uid == active_uid:
                continue
            if _proxy_mod is not None:
                try:
                    if _proxy_mod.session_revocation_hold_remaining(
                            account.realm, getattr(account, "proxy", ""), now=now) > 0:
                        continue
                except Exception:
                    pass
            if self._parked.get(account.uid, 0) > now:
                continue
            credits = account.credits
            updated = credits.get("updated_at") if isinstance(credits, dict) else None
            if isinstance(updated, (int, float)):
                age = now - updated
            else:
                age = float("inf")
            if age < ttl_seconds:
                continue
            if chosen_age is None or age > chosen_age:
                chosen, chosen_age = account, age
        return chosen

    def _refresh_account(self, account, now=None):
        """Refresh one account and record the outcome; returns its uid or None."""
        try:
            if self._managed and (self._stop_event.is_set() or self.ttl_seconds() <= 0):
                return None
            result = account.fetch_credits()
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
        if not isinstance(result, dict) or not result.get("ok"):
            error = (result or {}).get("error") or "unknown error"
            self._parked[account.uid] = \
                (time.time() if now is None else now) + self._failed_cooldown
            self.last_error = str(error)
            self.log("刷新 %s 积分失败，暂缓一小时: %s"
                     % (account.uid[:8], error))
            return None
        self.last_run = time.time() if now is None else now
        self.last_uid = account.uid
        self.last_error = None
        self.log("已刷新 %s 的积分（%s）"
                 % (account.uid[:8], (account.credits or {}).get("updated_iso")))
        tier = result.get("tier") if isinstance(result, dict) else None
        if isinstance(tier, dict):
            self.log("已读取 %s 的账号档位：%s%s"
                     % (account.uid[:8],
                        "付费" if tier.get("paid") else "免费",
                        (" · " + tier["package"]) if tier.get("package") else ""))
        return account.uid

    def refresh_once(self, now=None):
        """Refresh one stale account; returns its uid, or None when none was due."""
        ttl = self.ttl_seconds()
        if ttl <= 0:
            return None
        with self._lock:
            account = self.stalest_account(ttl, now=now)
            if account is None:
                return None
            return self._refresh_account(account, now=now)

    def warm_sweep(self, now=None):
        """Refresh every eligible account once, paced; returns how many ran.

        Runs on the refresher thread, so the server keeps serving while the
        balances catch up. Without it the first tick fixes one account and the
        rest keep the on-disk snapshot until their turn comes - hours later on
        a larger pool - while the reserve guard reads those stale numbers.
        """
        if not self.warm_start or (self._managed and self.ttl_seconds() <= 0):
            return 0
        with self.pool._lock:
            accounts = [a for a in self.pool.accounts
                        if a.enabled and a.access_token]
        active_uid = active_client_uid()
        if active_uid:
            accounts = [a for a in accounts if a.uid != active_uid]
        try:
            import wb_proxy as _proxy_mod
        except Exception:
            _proxy_mod = None
        random.shuffle(accounts)
        stamp = time.time() if now is None else now
        done = 0
        for index, account in enumerate(accounts):
            if self._stop_event.is_set():
                break
            if index and self.warm_gap > 0:
                # 可中断等待：停止信号在间隔里到达时不要再发下一个请求。
                if self._stop_event.wait(timeout=self.warm_gap):
                    break
            if self._stop_event.is_set():
                break
            if self._managed and self.ttl_seconds() <= 0:
                break
            if _proxy_mod is not None:
                try:
                    if _proxy_mod.session_revocation_hold_remaining(
                            account.realm, getattr(account, "proxy", ""), now=stamp) > 0:
                        continue
                except Exception:
                    pass
            if self._parked.get(account.uid, 0) > stamp:
                continue
            self._refresh_account(account, now=now)
            done += 1
        self.log("启动预热：已刷新 %d/%d 个账号" % (done, len(accounts)))
        return done

    #: 启动后第一次 tick 的等待时间。
    #:
    #: 用短等待而不是「立刻刷」：`refresh_once()` 会同步打上游计费接口
    #: （summary 超时 15 秒、CN 详细路径还有 30 秒的 fallback），放在进程启动
    #: 的第一瞬间会和登录、面板首屏抢同一条出口。20 秒只是把这次调用从「进程刚
    #: 起来的那一刻」挪开一点，它**并不**与启动阶段的所有一次性工作完全错开——
    #: 调度器的初次巡检在 t≈10s 开始，更新检查器在 t≈30s，都可能与这一轮重叠。
    #: 重叠本身是安全的（`fetch_credits()` 有 `_credits_lock`，同一账号不会并发
    #: 打上游），代价只是某些启动方式下可能多一次计费请求。
    #:
    #: 调用方（wb_proxy 的 _bootstrap_runtime）已经同步跑完 POOL.load() 和
    #: SCHEDULER.start()，所以这里不需要靠等待来规避「池子还没填好」的竞态。
    FIRST_TICK_DELAY = 20.0

    def run(self):
        # 第一轮用最短延迟：重启后磁盘上的快照可能已经超过 TTL，等满一个
        # interval_seconds 就意味着用户要盯着昨天（甚至前天）的数字半小时。
        delay = self.FIRST_TICK_DELAY
        warmed = False
        while not self._stop_event.is_set():
            self._wake.wait(timeout=delay)
            delay = self.interval_seconds
            if self._stop_event.is_set():
                break
            self._wake.clear()
            try:
                # 首次 tick 刷全部账号；关闭预热时保留旧的首轮单账号刷新，
                # 否则关闭预热会连原来的第一次刷新都跳过。
                # 整个过程只在本线程里跑，服务不等它完成。
                if not warmed and self.warm_start:
                    warmed = True
                    self.warm_sweep()
                else:
                    warmed = True
                    self.refresh_once()
            except Exception as exc:
                self.last_error = str(exc)
                self.log("刷新循环异常: %s" % exc)

    def status(self):
        return {
            "ttl_hours": round(self.ttl_seconds() / 3600.0, 2),
            "interval_seconds": self.interval_seconds,
            "last_run": self.last_run,
            "last_uid": self.last_uid,
            "last_error": self.last_error,
            "logs": self.logs[-10:],
        }

# 和账号凭证放在同一个目录、但本身不是账号的文件。跳过它们，免得每次启动
# 都被当成「损坏的账号」解析并打一条 error 日志（settings.json 是面板设置，
# active_realm.json 是区域开关，model_windows.json 是额度窗口记录，
# quota_scan.json 是主动额度查询记录，.wb-refresh-journal.json 是刷新日志）。
NON_ACCOUNT_FILES = (
    "settings.json",
    "active_realm.json",
    "model_windows.json",
    "quota_scan.json",
    _REFRESH_JOURNAL_FILE,
)


class AccountPool(object):
    def __init__(self, directory, log=None):
        self.dir = directory
        self.log = log or (lambda msg: None)
        self.accounts = []
        self.logins = {}
        # Slots picked by a login whose auth/state request is still in flight.
        self._login_slot_reserved = set()
        # Per-slot in-flight reservation counts for capped slots (max_accounts > 0).
        self._login_slot_cap_reserved = {}
        self._enable_slot_reserved = {}
        self._lock = threading.RLock()
        self._cursor = 0
        # Smooth weighted round-robin state for the expiring-credits window,
        # keyed by uid (see _weighted_pick). Runtime-only: a restart just
        # restarts the rotation.
        self._expiry_weights = {}
        # 剩余用量优先调度：wb_proxy 每请求推来的 {(uid, model): 权重}（只有它
        # 读得到剩余估算）。空表 = 不启用——开关关着、或没有任何组合接近估计
        # 限额——选择就是原来的纯轮询。纯派生值，不落盘。
        self._remaining_weights = {}
        # 这条偏好自己的平滑加权轮询累计值，键是 (uid, model)：与临期的
        # _expiry_weights 分开，两个偏好各自记各自的轮次。
        self._remaining_pick_state = {}
        # 手动权重优先（面板按账号设置，weight > 1 才生效）的平滑加权轮询
        # 累计值，键是 uid：与前两条偏好各自的轮次分开。派生值，不落盘。
        self._manual_weights = {}
        # 临期层最近 60 秒的选择记录：[(stamp, uid)]，用于份额上限。
        self._expiry_pick_log = []
        self._expiry_lock = threading.Lock()
        self.expiring_today_first = False
        # 页内轮转（超限对话）的每页游标，键是 (页号, 页大小)；整池轮转仍用
        # _cursor，两条轮转互不挪动对方的位置。派生值，不落盘。
        self._page_cursors = {}
        # uid 排序表的缓存：池成员没变就直接复用，变了重建（见 _page_ranks）。
        self._page_order_cache = None
        # Slow mode: realm -> currently locked account uid.
        self._slow_active = {}
        self.affinity = SessionAffinity()

    def load(self):
        with self._lock:
            self.accounts = []
            if not os.path.isdir(self.dir): return self.accounts
            for name in sorted(os.listdir(self.dir)):
                if not name.endswith(".json") or name in NON_ACCOUNT_FILES: continue
                path = os.path.join(self.dir, name)
                try:
                    with open(path, encoding="utf-8") as fh:
                        account = Account(json.load(fh), path)
                except Exception as exc:
                    self.log("account %s unreadable: %s" % (name, exc))
                    continue
                if account.uid:
                    self.accounts.append(account)
            self.apply_reserve_credits()
            self.apply_expiring_window()
            # 6004 的恢复时间跨重启有效：把还在恢复时间内的组合重新挂成模型
            # 冷却，否则重启会把它们重新放出去，直到下次撞 429 才又停。
            self.restore_model_caps()
            # 普通 429（非 6004，比如国内版的频率限制）带的重置时刻由窗口探针
            # 落在 model_windows.json 里，跨重启有效；但 restore_model_caps 只读
            # 凭证档的 modelCaps，读不到它。不补这一次，重启后这些窗口就只对
            # 探针可见：池子照常派单（每单再吃一次 429），面板「当前禁用」也空着。
            self.restore_window_cooldowns()
            return self.accounts

    def restore_model_caps(self, now=None):
        """把仍在恢复时间内的 6004 挂回每个账号的模型冷却上。"""
        now = time.time() if now is None else now
        restored = {}
        with self._lock:
            for account in self.accounts:
                mids = account.restore_model_caps(now)
                if mids:
                    restored[account.uid] = mids
        for uid, mids in sorted(restored.items()):
            self.log("account %s: 模型 %s 仍在额度恢复期内（至上游给定时刻）"
                     % (uid[:8], ", ".join(mids)))
        return restored

    def restore_window_cooldowns(self, now=None):
        """把 wb_window_probe 登记的限流窗口挂回模型冷却（重启后恢复）。

        与 restore_model_caps 的分工：那个管 6004（配额用满，来源是凭证档的
        modelCaps），这个管「429 带重置时刻」的普通限流（来源是
        accounts/model_windows.json）。两者都只在 reset_at 还没到时才挂，到点由
        窗口探针清掉（_fire 成功后调 clear_model_cooldown），不会永久钉住账号。

        读不到探针状态（模块缺失、文件坏）只写日志，不影响加载：宁可这次不恢复，
        也不能因为一个附属文件让整个账号池加载失败。
        """
        now = time.time() if now is None else now
        directory = getattr(self, "dir", "") or ""
        if not directory:
            return {}
        try:
            import wb_window_probe
            windows = wb_window_probe.snapshot(directory, now)
        except Exception as exc:
            self.log("窗口探针状态读取失败（跳过限流窗口恢复）: %s" % exc)
            return {}
        restored = {}
        with self._lock:
            by_uid = {a.uid: a for a in self.accounts}
            for row in windows or ():
                uid = str(row.get("uid") or "")
                model = str(row.get("model") or "")
                account = by_uid.get(uid)
                if account is None or not model:
                    continue
                if account.arm_model_cooldown(model, row.get("reset_at")):
                    restored.setdefault(uid, []).append(model)
                # 这条窗口是上游判定额度用满（6004）时，把撞线时刻一起挂回来：
                # 面板据此显示"配额耗尽"而不是"临时限流"，重启后也不丢这个
                # 事实（凭证档的 model_caps 只覆盖免费模型，issue #668）。
                if row.get("cap"):
                    try:
                        cap_at = float(row.get("cap_at") or 0.0)
                    except (TypeError, ValueError):
                        cap_at = 0.0
                    if cap_at:
                        account.model_cap_marks[model] = cap_at
        for uid, mids in sorted(restored.items()):
            self.log("account %s: 模型 %s 仍在上游限流窗口内（重启后按窗口恢复）"
                     % (uid[:8], ", ".join(mids)))
        return restored

    def list_public(self, realm=None):
        with self._lock:
            accs = self.accounts if (not realm or realm == "all") else [a for a in self.accounts if a.realm == realm]
            snapshot = list(accs)
        if os.environ.get("WB_GO_PARENT") == "1":
            for account in snapshot:
                account.sync_managed_credential()
        policies = {r: wb_settings.credit_guard(self.dir, r) for r in {a.realm for a in snapshot}}
        return [a.public(policies[a.realm]) for a in snapshot]

    def all(self):
        """Return a thread-safe snapshot of all accounts in the pool."""
        with self._lock:
            return list(self.accounts)

    def get(self, uid):
        with self._lock:
            for account in self.accounts:
                if account.uid == uid: return account
        return None

    def add(self, account):
        # Outermost per-uid _account_path_lock (RLock) serializes file write + pool list
        # swap against concurrent add/remove of the SAME uid. pool._lock is only held
        # briefly inside for list reads/writes, NEVER across flock/save IO waits.
        with _account_path_lock(self.dir, account.uid):
            with self._lock:
                existing = self.get(account.uid)
            if existing is not None:
                account.added_at = existing.added_at
                account.path = existing.path
                if (existing._uncertain_refresh
                        and existing.refresh_token == account.refresh_token
                        and existing.access_token == account.access_token):
                    account._uncertain_refresh = existing._uncertain_refresh
                    account.last_auth_error = existing.last_auth_error
                    account.last_auth_error_at = existing.last_auth_error_at
                # Re-login / re-import must not bypass an upstream ban:
                # only an explicit operator enable clears it.
                if getattr(existing, "account_banned", False):
                    account.account_banned = True
                    account.banned_at = existing.banned_at
                    account.enabled = False
                    account.tasks_enabled = False
                if not account.credits and existing.credits:
                    with existing._balance_lock:
                        account.credits = copy.deepcopy(existing.credits)
                # 重新登录 / 扫码换 token 不该丢掉已经读到的档位（#505）。
                if not account.tier and existing.tier:
                    account.apply_tier(existing.tier)
                if not account.last_checkin and existing.last_checkin:
                    account.last_checkin = existing.last_checkin
                if not account.last_daily_chat and existing.last_daily_chat:
                    account.last_daily_chat = existing.last_daily_chat
                if not account.device_token and existing.device_token:
                    account.device_token = existing.device_token
                if not account.proxy_slot and existing.proxy_slot:
                    account.proxy_slot = existing.proxy_slot
                if not account.proxy_legacy and existing.proxy_legacy:
                    account.proxy_legacy = existing.proxy_legacy
                if not getattr(account, "_product_explicit", False):
                    account.product = existing.product
                if (not getattr(account, "_warmup_explicit", False)
                        and getattr(account, "warmup_until", 0.0) <= 0
                        and getattr(existing, "warmup_until", 0.0) > 0):
                    account.warmup_until = existing.warmup_until
                if not account.note and existing.note:
                    account.note = existing.note
                if not account.group and existing.group:
                    account.group = existing.group
                if account.weight == 1 and existing.weight != 1:
                    account.weight = existing.weight
                if not account.disabled_models and existing.disabled_models:
                    account.disabled_models = list(existing.disabled_models)
                if (account.pool_scope == wb_pool_scope.DEFAULT_SCOPE
                        and existing.pool_scope != wb_pool_scope.DEFAULT_SCOPE):
                    account.pool_scope = existing.pool_scope
                if (account.reserve_credits_override is None
                        and existing.reserve_credits_override is not None):
                    account.reserve_credits_override = existing.reserve_credits_override
                account.token_expired = False
                with account._throttle_lock:
                    account.last_error = ""
                    account.last_error_detail = ""
                idx = self.accounts.index(existing)
            else:
                if (not getattr(account, "_product_explicit", False)
                        and not getattr(account, "is_api_key", False)):
                    pool_dir = getattr(self, "dir", "")
                    if pool_dir:
                        account.product = wb_identity.normalize_product(
                            wb_settings.default_login_product(pool_dir, account.realm)
                        )
                idx = -1
            # Save to disk BEFORE mutating pool list (pool._lock not held during flock wait).
            # On failure list is untouched (no failed intermediate object ever enters pool).
            if os.environ.get("WB_GO_PARENT") == "1":
                account.save(self.dir, replace_credentials=True)
            else:
                account.save(self.dir)
            with self._lock:
                cur_idx = next((i for i, a in enumerate(self.accounts) if a.uid == account.uid), -1)
                if cur_idx >= 0:
                    prev = self.accounts[cur_idx]
                    self.accounts[cur_idx] = account
                else:
                    prev = None
                    self.accounts.append(account)
                if prev is not None and prev is not account:
                    prev._retired = True
        self.apply_proxy_slots()
        self.apply_reserve_credits()
        self.apply_expiring_window()
        return account

    def remove(self, uid):
        # Same outer per-uid lock as add/save: no concurrent add(uid) can write a file while
        # delete() is running, and no in-flight save can resurrect file after _retired=True
        # because save() checks _retired inside this same _account_path_lock.
        with _account_path_lock(self.dir, uid):
            with self._lock:
                account = self.get(uid)
            if account is None:
                return False
            try:
                account.delete()
            except Exception:
                # If file is already gone on disk deletion succeeded; else re-raise and
                # leave pool list completely untouched (never re-insert duplicate uid).
                if not (account.path and not os.path.exists(account.path)):
                    raise
            account._retired = True
            with self._lock:
                self.accounts[:] = [a for a in self.accounts if a.uid != uid]
            if getattr(self, "dir", ""):
                try:
                    clear_pushed_device_token(self.dir, uid=uid)
                except Exception:
                    pass
            return True

    def preview_import_rows(self, rows, realm=None, overwrite=False):
        """Report what import_rows() would do, without touching the pool.

        Shares the same accept/skip rules as import_rows() so a dry run cannot
        disagree with the real thing.
        """
        preview = {"added": [], "updated": [], "skipped": [], "invalid": []}
        known = {a.uid for a in self.accounts}
        seen = set()
        for index, row in enumerate(rows):
            try:
                kwargs = normalise_import_row(row, realm=realm)
            except Exception as exc:
                preview["invalid"].append({"index": index + 1, "reason": str(exc)})
                continue
            uid = kwargs["uid"]
            if uid in seen:
                preview["skipped"].append({"uid": uid, "reason": "duplicate inside the document"})
            elif uid in known and not overwrite:
                preview["skipped"].append({"uid": uid, "reason": "already exists"})
            elif uid in known:
                preview["updated"].append(uid)
            else:
                preview["added"].append(uid)
            seen.add(uid)
        return preview

    def import_rows(self, rows, realm=None, overwrite=False, default_disabled=False):
        """Add accounts from exported/foreign rows.

        Returns a report dict:
            added       - uids that were new to the pool
            updated     - uids that already existed and were replaced
            skipped     - [{"uid","reason"}] rows that were not imported
            invalid     - [{"index","reason"}] rows that could not be parsed

        Nothing is written until a row parses cleanly, so one bad entry does
        not abort the rest of the file.
        """
        added, updated, skipped, invalid = [], [], [], []
        seen = set()
        for index, row in enumerate(rows):
            try:
                kwargs = normalise_import_row(row, realm=realm)
            except Exception as exc:
                invalid.append({"index": index + 1, "reason": str(exc)})
                continue

            uid = kwargs["uid"]
            if uid in seen:
                skipped.append({"uid": uid, "reason": "duplicate inside the document"})
                continue
            seen.add(uid)

            existing = self.get(uid) is not None
            if existing and not overwrite:
                skipped.append({"uid": uid, "reason": "already exists"})
                continue

            if default_disabled:
                kwargs["enabled"] = False
                kwargs["tasksEnabled"] = False

            try:
                self.add(Account(kwargs))
            except Exception as exc:
                invalid.append({"index": index + 1, "reason": str(exc)})
                continue

            (updated if existing else added).append(uid)

        if added or updated:
            self.apply_proxy_slots()
        return {
            "added": added,
            "updated": updated,
            "skipped": skipped,
            "invalid": invalid,
        }

    @staticmethod
    def _save_account_enabled(account, directory, enabled, tasks_enabled=None):
        """Apply enabled/tasks_enabled inside save() AFTER flock acquired, with full undo.

        Mutating after flock acquisition means no memory fields change while
        waiting on Go's refresh lock, so concurrent runtime updates made during
        the wait are never clobbered by a stale snapshot rollback.
        """
        def apply(acct):
            with acct._throttle_lock:
                scalars = {k: getattr(acct, k) for k in (
                    "enabled", "tasks_enabled", "account_banned", "banned_at", "restricted_until",
                    "last_error", "last_error_detail", "cooldown_until", "balance_until")}
                mc = dict(acct.model_cooldowns)
                mca = dict(acct.model_cooldowns_at)
            acct.enabled = bool(enabled)
            acct.tasks_enabled = (bool(tasks_enabled)
                                  if tasks_enabled is not None else bool(enabled))
            if enabled:
                acct.clear_account_ban()
                acct.clear_error()

            def undo():
                with acct._throttle_lock:
                    for k, v in scalars.items():
                        setattr(acct, k, v)
                    acct.model_cooldowns.clear()
                    acct.model_cooldowns.update(mc)
                    acct.model_cooldowns_at.clear()
                    acct.model_cooldowns_at.update(mca)
            return undo

        account.save(directory, _before_write=apply)

    def _slot_max_accounts(self, slot_id):
        slot_id = str(slot_id or "").strip()
        if not slot_id or not getattr(self, "dir", ""):
            return 0
        slot = wb_settings.find_proxy_slot(self.dir, slot_id)
        if not slot:
            return 0
        try:
            return max(0, int(slot.get("max_accounts") or 0))
        except (TypeError, ValueError):
            return 0

    def _reserve_enable_slot_locked(self, slot_id, uid):
        """Reserve one "about to be enabled" seat for uid on slot_id.

        The reservation is keyed by uid (a set per slot), not a bare counter:
        while an account is being enabled its `enabled` flag flips to True
        inside the save callback -- before the finally releases the seat. A
        plain counter would then count that same seat twice (1 enabled + 1
        reserved == 2) and every concurrent caller would see a full slot and
        be refused, leaving the slot under-filled. A uid set lets
        `_slot_used_locked` take the union of enabled accounts and pending
        uids, so a seat is counted once while it transitions.
        """
        en_res = getattr(self, "_enable_slot_reserved", None)
        if en_res is None:
            en_res = {}
            self._enable_slot_reserved = en_res
        seats = en_res.get(slot_id)
        if not isinstance(seats, set):
            seats = set()
            en_res[slot_id] = seats
        seats.add(str(uid))
        return slot_id

    def _release_enable_slot_locked(self, slot_id, uid):
        """Release the seat reserved by ``_reserve_enable_slot_locked``."""
        en_res = getattr(self, "_enable_slot_reserved", None)
        if not isinstance(en_res, dict):
            return
        seats = en_res.get(slot_id)
        if isinstance(seats, set):
            seats.discard(str(uid))
            if not seats:
                en_res.pop(slot_id, None)

    def _slot_used_locked(self, slot_id, exclude_uid="", extra_bound=0,
                          ignore_login_state="", now=None):
        """Count seats occupied on a slot (enabled accounts, pending logins, reservations)."""
        occupied_uids = {
            a.uid for a in self.accounts
            if a.proxy_slot == slot_id and a.enabled and a.uid != exclude_uid
        }
        count = len(occupied_uids)
        en_res = getattr(self, "_enable_slot_reserved", None)
        if isinstance(en_res, dict):
            seats = en_res.get(slot_id)
            if isinstance(seats, set):
                # Count the union: an account that just flipped `enabled`
                # while its reservation is still held occupies one seat.
                pending = seats - occupied_uids
                if exclude_uid:
                    pending.discard(exclude_uid)
                count += len(pending)
            elif seats:
                count += int(seats)
        cap_res = getattr(self, "_login_slot_cap_reserved", None)
        if isinstance(cap_res, dict):
            count += cap_res.get(slot_id, 0)
        login_res = getattr(self, "_login_slot_reserved", None)
        if login_res and slot_id in login_res:
            count += 1
        now_ts = time.time() if now is None else float(now)
        logins = getattr(self, "logins", None)
        if isinstance(logins, dict):
            for st, info in logins.items():
                if st == ignore_login_state or not isinstance(info, dict):
                    continue
                if info.get("proxy_slot") != slot_id:
                    continue
                if now_ts - float(info.get("created", 0) or 0) > LOGIN_TTL_SECONDS:
                    continue
                ruid = str(info.get("relogin_uid") or "").strip()
                if ruid and ruid in occupied_uids:
                    continue
                count += 1
        return count + max(0, int(extra_bound or 0))

    def _slot_enabled_bound_locked(self, slot_id, exclude_uid="", extra_bound=0):
        return self._slot_used_locked(
            slot_id, exclude_uid=exclude_uid, extra_bound=extra_bound
        )

    def set_enabled(self, uid, enabled, tasks_enabled=None, extra_bound=0):
        enabling = bool(enabled)
        reserved_slot = ""
        with self._lock:
            account = self.get(uid)
            if account is None:
                return None
            if enabling and not account.enabled and account.proxy_slot:
                max_accounts = self._slot_max_accounts(account.proxy_slot)
                if max_accounts > 0:
                    bound = self._slot_enabled_bound_locked(
                        account.proxy_slot, exclude_uid=account.uid,
                        extra_bound=extra_bound,
                    )
                    if bound >= max_accounts:
                        raise ProxySlotFullError(
                            account.proxy_slot, bound, max_accounts
                        )
                    reserved_slot = self._reserve_enable_slot_locked(
                        account.proxy_slot, account.uid)
        try:
            self._save_account_enabled(account, self.dir, enabling, tasks_enabled)
        finally:
            if reserved_slot:
                with self._lock:
                    self._release_enable_slot_locked(reserved_slot, account.uid)
        self.apply_proxy_slots()
        return account.public()

    def set_tasks_enabled(self, uid, tasks_enabled):
        """Toggle task participation without changing API dispatch."""
        account = self.get(uid)
        if account is None:
            return None
        account.tasks_enabled = bool(tasks_enabled)
        account.save(self.dir)
        return account.public()

    def set_weight(self, uid, weight):
        """设置账号的手动调度权重（1-100，1 = 不干预），落盘并回公共视图。"""
        account = self.get(uid)
        if account is None:
            return None
        try:
            account.weight = max(1, min(100, int(weight)))
        except (TypeError, ValueError):
            return None
        account.save(self.dir)
        return account.public()

    def set_reserve_credits_override(self, uid, value):
        """设置单账号保留积分覆盖（None/空串 = 继承，>=0 整数 = 覆盖），立即重算生效。"""
        account = self.get(uid)
        if account is None:
            return None
        if value is None or (isinstance(value, str) and not value.strip()):
            account.reserve_credits_override = None
        else:
            parsed = normalise_reserve_override(value)
            if parsed is None:
                return None
            account.reserve_credits_override = parsed
        account.save(self.dir)
        self.apply_reserve_credits()
        return account.public()

    def set_note(self, uid, note):
        account = self.get(uid)
        if account is None:
            return None
        cleaned = str(note or "").strip()[:200]

        def apply_note(acct):
            prev_note = acct.note
            acct.note = cleaned

            def undo():
                acct.note = prev_note
            return undo

        account.save(self.dir, _before_write=apply_note)
        return account.public()

    def set_group(self, uid, group):
        """Set the optional operator label used for filtering and batch actions."""
        account = self.get(uid)
        if account is None:
            return None
        account.group = str(group or "").strip()[:64]
        account.save(self.dir)
        return account.public()

    def set_disabled_models(self, uid, models):
        """设置该账号**人工**禁用的模型名单，落盘并回公共视图。

        语义：这些模型不再派给这个账号。不影响该账号的其他模型，也不影响其他
        账号对同一模型的可用性 —— 请求会自动落到池子里别的号上。传空列表 =
        清空禁用、恢复原行为。

        名单按 normalise_disabled_models 归一；坏输入退化成空列表（= 不禁用）
        而不是抛错：面板传进来什么形状都不该让一个账号加载失败。
        """
        account = self.get(uid)
        if account is None:
            return None
        account.disabled_models = normalise_disabled_models(models)
        account.save(self.dir)
        return account.public()

    def set_proxy(self, uid, proxy):
        account = self.get(uid)
        if account is None:
            return None
        account.proxy_legacy = str(proxy or "").strip()
        account.save(self.dir)
        self.apply_proxy_slots()
        return account.public()

    def apply_proxy_slots(self, slots=None):
        """Re-resolve every account's runtime `proxy` from its bound slot.

        `proxy_slot` is the persisted source of truth; `proxy` is a derived
        runtime value so the many outbound call sites need no change.
        """
        import wb_settings

        if slots is None:
            slots = wb_settings.proxy_slots(self.dir)
        policy = wb_settings.proxy_health_config(self.dir).get("failover_policy", "none")
        with self._lock:
            for account in self.accounts:
                proxy_url, eff_slot = wb_settings.resolve_effective_slot_proxy(
                    slots,
                    account.proxy_slot,
                    account.uid,
                    failover_policy=policy,
                    fallback_legacy=account.proxy_legacy,
                )
                account.proxy = proxy_url
                account.effective_proxy_slot = eff_slot

    def apply_reserve_credits(self, values=None, free_models=None):
        """Re-resolve the low-credit guard for every account.

        Same shape as apply_proxy_slots(): settings.json is the source of
        truth and the per-account value is derived here, so the request path
        needs no extra settings lookup. `values` is the guard resolved per
        realm ({"global": g, "intl": ..., "cn": ...}); each account picks its
        own realm unless `reserve_credits_override` is set on the account,
        which takes precedence (including 0 = allow draining to zero).
        `free_models` is the caller's realm -> free-id catalogue view; None
        retains the last one.
        """
        import wb_settings

        if values is None:
            values = wb_settings.limit_values(self.dir, "reserve_credits")
        with self._lock:
            for account in self.accounts:
                if account.reserve_credits_override is not None:
                    account.reserve_credits = int(account.reserve_credits_override)
                else:
                    account.reserve_credits = _realm_limit(values, account.realm)
                if free_models is not None:
                    account.free_models = frozenset(
                        free_models.get(account.realm) or ())
        return values

    def apply_expiring_window(self, values=None):
        """Re-resolve the expiring-credits window for every account.

        Same shape as apply_reserve_credits(): settings.json holds the window
        per realm (global by default) and each account reads its own, so the
        request path needs no extra settings lookup. The window is a dispatch
        preference, not a guard: it never makes an account unavailable, it
        only decides who is handed out first.
        """
        import wb_settings

        if values is None:
            values = wb_settings.limit_values(self.dir, "expiring_window_days")
            share_values = wb_settings.limit_values(self.dir, "expiring_share_cap")
            today_first = wb_settings.expiring_today_first(self.dir)
        else:
            # 显式传值时（测试/迁移）只改窗口：份额上限保持账号自身设定，
            # 避免一次窗口写入顺手改掉另一个护栏的默认值。
            share_values = None
            today_first = None
        with self._lock:
            if today_first is not None:
                self.expiring_today_first = bool(today_first)
            for account in self.accounts:
                account.expiring_window_days = _realm_limit(values, account.realm)
                if share_values is not None:
                    account.expiring_share_cap = _realm_limit(
                        share_values, account.realm) or 0
        return values

    def apply_remaining_weights(self, weights):
        """换上 wb_proxy 算好的 (账号, 模型) 权重表（剩余用量优先调度）。

        数据方向与 apply_daily_* 同款：只有 wb_proxy 读得到剩余估算（折叠、
        预算与载荷都在那边），池不反向依赖它，只存派生值。None / 空表表示
        「不启用」——开关关着，或这一刻没有组合接近估计限额——把上次的权重
        清掉，选择立即回到纯轮询（开关关时行为与从前逐字节一致）。
        权重 <= 1 的条目没有偏好意义，直接丢弃。返回存下来的表（测试用）。
        """
        table = {}
        for pair, weight in (weights or {}).items():
            try:
                uid, model = pair
                weight = int(weight)
            except (TypeError, ValueError):
                continue
            if weight > 1:
                table[(str(uid), str(model))] = weight
        with self._lock:
            self._remaining_weights = table
        return table

    def apply_daily_token_limit(self, values=None, usage=None):
        """Re-resolve the daily token guard for every account.

        Same shape as apply_reserve_credits(): settings.json holds the limit
        per realm, while `usage` (uid -> tokens counted today) comes from the
        caller, because only the proxy reads the usage log. Passing None keeps
        the last known counts, so a settings change never turns them into
        "unknown".
        """
        import wb_settings

        if values is None:
            values = wb_settings.limit_values(self.dir, "daily_token_limit")
        with self._lock:
            for account in self.accounts:
                limit = _realm_limit(values, account.realm)
                was_blocked = account.daily_limit_blocked()
                account.daily_token_limit = limit
                if usage is not None:
                    try:
                        account.daily_tokens_today = int(usage.get(account.uid, 0))
                    except (TypeError, ValueError):
                        account.daily_tokens_today = None
                now_blocked = account.daily_limit_blocked()
                if now_blocked != was_blocked:
                    if now_blocked:
                        self.log("account %s parked: daily token limit reached "
                                 "(%s/%s tokens today)"
                                 % (str(account.uid)[:8],
                                    account.daily_tokens_today, limit))
                    else:
                        self.log("account %s resumed: daily token limit cleared"
                                 % str(account.uid)[:8])
        return values

    def apply_daily_credit_limit(self, values=None, credits=None, free_models=None):
        """Re-resolve the daily credit guard for every account.

        Same shape as apply_daily_token_limit(): settings.json holds the
        limit per realm, while `credits` (uid -> spent today) and `free_models`
        (realm -> free model ids) come from the caller, because only the
        proxy reads the usage log and the model catalogue. Passing None
        keeps the last known values, so a settings change never turns them
        into "unknown".
        """
        import wb_settings

        if values is None:
            values = wb_settings.limit_values(self.dir, "daily_credit_limit")
        with self._lock:
            for account in self.accounts:
                limit = _realm_limit(values, account.realm)
                was_blocked = account.credit_limit_reached()
                account.daily_credit_limit = limit
                if credits is not None:
                    try:
                        account.daily_credits_today = float(
                            credits.get(account.uid, 0) or 0)
                    except (TypeError, ValueError):
                        account.daily_credits_today = None
                if free_models is not None:
                    account.free_models = frozenset(
                        free_models.get(account.realm) or ())
                now_blocked = account.credit_limit_reached()
                if now_blocked != was_blocked:
                    if now_blocked:
                        self.log("account %s capped: daily credit limit reached "
                                 "(%s/%s credits today), free models only"
                                 % (str(account.uid)[:8],
                                    account.daily_credits_today, limit))
                    else:
                        self.log("account %s resumed: daily credit limit cleared"
                                 % str(account.uid)[:8])
        return values

    def apply_model_daily_token_limit(self, values=None, per_model=None):
        """Re-resolve the per-model daily token guard for every account.

        `per_model` is uid -> {model: tokens counted today}; None keeps the
        last known counts. A blocked model never takes the whole account
        with it - ready(model) refuses exactly the models that are out of
        budget, and only their state changes are logged.
        """
        import wb_settings

        if values is None:
            values = wb_settings.limit_values(self.dir, "model_daily_token_limit")
        with self._lock:
            for account in self.accounts:
                limit = _realm_limit(values, account.realm)
                was_blocked = account.blocked_model_names()
                account.model_daily_token_limit = limit
                if per_model is not None:
                    raw = per_model.get(account.uid) or {}
                    try:
                        account.model_daily_tokens = {str(k): int(v)
                                                      for k, v in raw.items()}
                    except (TypeError, ValueError, AttributeError):
                        account.model_daily_tokens = None
                now_blocked = account.blocked_model_names()
                for mid in sorted(now_blocked - was_blocked):
                    self.log("account %s model %s parked: daily token limit "
                             "reached (%s/%s tokens today)"
                             % (str(account.uid)[:8], mid,
                                (account.model_daily_tokens or {}).get(mid), limit))
                for mid in sorted(was_blocked - now_blocked):
                    self.log("account %s model %s resumed: daily token limit "
                             "cleared" % (str(account.uid)[:8], mid))
        return values

    def set_warmup_until(self, uid, warmup_until):
        """Set or clear (0) an account's post-login low-priority warm-up deadline."""
        account = self.get(uid)
        if account is None:
            return None
        try:
            val = float(warmup_until or 0.0)
        except (TypeError, ValueError):
            return None
        account.warmup_until = val if val > 0 else 0.0
        account.save(self.dir)
        return account.public()

    def set_proxy_slot(self, uid, slot_id, extra_bound=0):
        slot_id = str(slot_id or "").strip()
        with self._lock:
            account = self.get(uid)
            if account is None:
                return None
            if slot_id and slot_id != account.proxy_slot:
                max_accounts = self._slot_max_accounts(slot_id)
                if max_accounts > 0:
                    bound = self._slot_enabled_bound_locked(
                        slot_id, exclude_uid=account.uid,
                        extra_bound=extra_bound,
                    )
                    if bound >= max_accounts:
                        raise ProxySlotFullError(slot_id, bound, max_accounts)
            prev_slot = account.proxy_slot
            prev_legacy = account.proxy_legacy
            account.proxy_slot = slot_id
            if not slot_id:
                # Selecting "direct" must mean direct. A stale legacy URL left in
                # place kept routing traffic through it, so the panel showed
                # direct while the account was still proxied.
                account.proxy_legacy = ""
        try:
            account.save(self.dir)
        except Exception:
            with self._lock:
                account.proxy_slot = prev_slot
                account.proxy_legacy = prev_legacy
            raise
        self.apply_proxy_slots()
        return account.public()

    def _try_save_enabled_respecting_cap(self, account, enabled, extra_counts=None):
        enabling = bool(enabled)
        reserved_slot = ""
        with self._lock:
            if enabling and not account.enabled and account.proxy_slot:
                max_accounts = self._slot_max_accounts(account.proxy_slot)
                if max_accounts > 0:
                    extra = int((extra_counts or {}).get(account.proxy_slot, 0) or 0)
                    bound = self._slot_enabled_bound_locked(
                        account.proxy_slot, exclude_uid=account.uid,
                        extra_bound=extra,
                    )
                    if bound >= max_accounts:
                        self.log(
                            "account %s skipped on bulk enable: proxy slot %s is full (%d/%d)"
                            % (str(account.uid)[:8], account.proxy_slot, bound, max_accounts)
                        )
                        return False
                    reserved_slot = self._reserve_enable_slot_locked(
                        account.proxy_slot, account.uid)
        try:
            self._save_account_enabled(account, self.dir, enabling)
        finally:
            if reserved_slot:
                with self._lock:
                    self._release_enable_slot_locked(reserved_slot, account.uid)
        return True

    def set_all_enabled(self, enabled, realm=None, extra_counts=None):
        with self._lock:
            targets = [a for a in self.accounts if not realm or a.realm == realm]
        for account in targets:
            self._try_save_enabled_respecting_cap(
                account, enabled, extra_counts=extra_counts
            )
        self.apply_proxy_slots()

    def set_enabled_many(self, uids, enabled, extra_counts=None):
        """Enable/disable exactly the selected accounts (no pool._lock held during save)."""
        wanted = {str(uid) for uid in uids if uid}
        with self._lock:
            targets = [a for a in self.accounts if str(a.uid) in wanted]
        changed = []
        for account in targets:
            if self._try_save_enabled_respecting_cap(
                account, enabled, extra_counts=extra_counts
            ):
                changed.append(account.uid)
        self.apply_proxy_slots()
        return changed

    def set_tasks_enabled_many(self, uids, tasks_enabled):
        """Toggle tasks_enabled on the selected accounts without changing API enabled state."""
        wanted = {str(uid) for uid in uids if uid}
        with self._lock:
            targets = [a for a in self.accounts if str(a.uid) in wanted]
        flag = bool(tasks_enabled)
        changed = []
        for account in targets:
            def apply_tasks(acct, value=flag):
                prev = acct.tasks_enabled
                acct.tasks_enabled = value

                def undo():
                    acct.tasks_enabled = prev
                return undo
            account.save(self.dir, _before_write=apply_tasks)
            changed.append(account.uid)
        return changed

    def set_group_enabled(self, group, enabled, extra_counts=None):
        """Enable/disable exactly the accounts carrying one non-empty group."""
        group = str(group or "").strip()
        if not group:
            return []
        with self._lock:
            targets = [a for a in self.accounts if a.group == group]
        changed = []
        for account in targets:
            if self._try_save_enabled_respecting_cap(
                account, enabled, extra_counts=extra_counts
            ):
                changed.append(account.uid)
        self.apply_proxy_slots()
        return changed

    def task_accounts(self, realm=None):
        """Accounts that participate in scheduled / manual tasks.

        Kept separate from the API pool: `enabled` controls dispatch, while
        `task_active()` controls check-in, growth, travel and daily activity
        (issue #521).
        """
        with self._lock:
            return [a for a in self.accounts
                    if (not realm or a.realm == realm) and a.task_active()]

    def set_pool_scope(self, uid, scope):
        """Set one account's dispatch pool and persist it."""
        scope = wb_pool_scope.normalize_scope(scope, default=None)
        if scope is None:
            return None
        account = self.get(uid)
        if account is None:
            return None
        account.pool_scope = scope
        account.save(self.dir)
        return account.public()

    def set_pool_scope_many(self, uids, scope):
        """Move several accounts between pools; returns the uids actually moved."""
        scope = wb_pool_scope.normalize_scope(scope, default=None)
        if scope is None:
            return None
        moved = []
        for uid in uids:
            account = self.get(uid)
            if account is None:
                continue
            account.pool_scope = scope
            account.save(self.dir)
            moved.append(uid)
        return moved

    def count_ready(self, realm=None, model=None, allowed=None, refresh=True,
                    scope=None):
        """How many accounts can serve right now.

        `refresh=False` keeps the count read-only: `Account.ready()` normally
        refreshes a credential that is about to expire, and a probe that asks
        "how many accounts are left" must not turn into a network call per
        model (issue #667).
        """
        with self._lock:
            snapshot = [a for a in self.accounts if not realm or a.realm == realm]
        if scope is not None:
            snapshot = [a for a in snapshot if wb_pool_scope.in_scope(a, scope)]
        return sum(1 for a in snapshot
                   if a.enabled and a.access_token
                   and a.ready(model=model, refresh=refresh)
                   and (allowed is None or a.uid in allowed))

    def pick_for_session(self, realm=None, session_key=None, exclude=None, model=None,
                         page=None, allowed=None, scope=None, defer_bind=None):
        """Pick the account for one turn of a conversation.

        Three shapes, in order of preference:

        * A bound conversation (the normal case) keeps the account the last turn
          went to.
        * When that account is unusable right now (cooling, parked, disabled),
          the conversation's other warm accounts are tried before the pool's own
          preferences - they may still hold its prefix upstream (see
          SessionAffinity). The account that serves the turn becomes the new
          front entry, and the one it replaced stays behind it as a fallback.
        * `page` marks a conversation that is past the affinity length cap: it
          does not pin, it rotates over one page of the pool (an (index, size)
          pair), so every account of the page keeps a warm copy without piling
          every oversized body onto a single account.
        """
        exclude = exclude or set()
        if getattr(self, "expiring_today_first", False):
            with self._lock:
                today_snap = [a for a in self.accounts if not realm or a.realm == realm]
            if scope is not None:
                today_snap = [a for a in today_snap if wb_pool_scope.in_scope(a, scope)]
            if allowed is not None:
                today_snap = [a for a in today_snap if a.uid in allowed]
            now_ts = time.time()
            today_snap = [a for a in today_snap if not a.in_login_warmup(now_ts)]
            picked_today = self._pick_expiring_today_first(today_snap, exclude, model)
            if picked_today is not None:
                return picked_today
        # A page that covers the whole realm is not a page at all: every
        # oversized conversation would rotate through the entire pool and lose
        # its prefix cache every turn (issue #718). Bind it like a normal
        # conversation instead; real multi-page pools keep rotating.
        whole_pool_page = False
        if page is not None:
            with self._lock:
                pool_size = sum(1 for a in self.accounts
                                if (not realm or a.realm == realm)
                                and (scope is None
                                     or wb_pool_scope.in_scope(a, scope)))
            try:
                whole_pool_page = int(page[1]) >= pool_size
            except (TypeError, ValueError, IndexError):
                whole_pool_page = False
        if session_key and (page is None or whole_pool_page):
            for uid in self.affinity.recent(session_key):
                if uid in exclude:
                    continue
                # A bound conversation must not route around the key's account
                # restriction: the binding was made by a request that was
                # allowed to use it, but this one may not be.
                if allowed is not None and uid not in allowed:
                    continue
                account = self.get(uid)
                if scope is not None and not wb_pool_scope.in_scope(account, scope):
                    account = None
                if account and account.realm == realm and account.ready(model=model):
                    self.affinity.bind(session_key, uid)
                    return account
        account = self.pick(realm=realm, exclude=exclude, model=model,
                            page=None if whole_pool_page else page,
                            allowed=allowed, scope=scope)
        if account is None and page is not None:
            # The page has nobody usable right now. Serving the conversation
            # from outside it beats not serving it at all.
            account = self.pick(realm=realm, exclude=exclude, model=model,
                                allowed=allowed, scope=scope)
        # A page conversation is not bound on purpose: its rotation is what keeps
        # every account of the page warm, and a binding would pin it back to one
        # (the state it was released from). The page cursor carries its rotation.
        if account and session_key and (page is None or whole_pool_page):
            if defer_bind is None:
                self.affinity.bind(session_key, account.uid)
            else:
                defer_bind.append(account.uid)
        return account

    def _pick_from(self, snapshot, exclude, model, page=None):
        account = self._pick_expiring_today_first(snapshot, exclude, model)
        if account is not None:
            return account
        # Expiring-credits preference: accounts whose soonest-expiring credit
        # package is inside the window are served first, so credits about to
        # lapse get spent. It only reorders who is offered; an account the
        # window covers is still skipped when it is cooling down, over a daily
        # limit, or excluded. When the window covers nobody - or everyone it
        # covers is unavailable right now - the pool falls back to the plain
        # round-robin it always had, so a single lapsed account can never wedge
        # the realm.
        # 手动权重优先：面板给账号设了 >1 的权重时，这些账号先于一切自动
        # 偏好接单，彼此之间按权重平滑加权轮询——权重高的先被选中、分到的
        # 流量也多，但同层之内仍有轮转，谁也不独占。它们此刻都不可用（冷却、
        # 限额、被排除）时照旧落回下面的自动偏好与轮询，一条偏好卡不住池子。
        # 全部权重都是 1（默认）时这一层直接返回 None，分派与从前完全一致。
        account = self._pick_weighted_first(snapshot, exclude, model)
        if account is not None:
            return account
        account = self._pick_expiring_first(snapshot, exclude, model)
        if account is not None:
            return account
        # 剩余用量优先调度（开关默认关）：估计剩余接近耗尽的 (账号, 模型) 接着
        # 被优先交出（见 _pick_remaining_first）。权重表为空时这条路径直接
        # 返回 None，落到与从前完全相同的纯轮询上。
        account = self._pick_remaining_first(snapshot, exclude, model)
        if account is not None:
            return account
        return self._rotate_pick(snapshot, exclude, model, cursor_key=page)

    def slow_active_uid(self, realm):
        with self._lock:
            return self._slow_active.get(str(realm or "").strip().lower(), "")

    def slow_active_snapshot(self):
        with self._lock:
            return dict(self._slow_active)

    def pick_slow_mode(self, realm=None, exclude=None, model=None, allowed=None,
                       scope=None, prefer_expiring=False, prefer_uid=None):
        """Stick to one healthy account per realm; rotate only when it is limited.

        When ``prefer_uid`` is passed (by the optional ``spread_sessions`` sub-mode),
        that session-affinity account wins if eligible without changing the realm pin.
        """
        exclude = set(exclude or ())
        rkey = str(realm or "").strip().lower()
        with self._lock:
            snapshot = [a for a in self.accounts if not realm or a.realm == realm]
            pinned_uid = self._slow_active.get(rkey, "")
        if scope is not None:
            snapshot = [a for a in snapshot if wb_pool_scope.in_scope(a, scope)]
        if allowed is not None:
            snapshot = [a for a in snapshot if a.uid in allowed]
        if not snapshot:
            return None
        now_ts = time.time()

        def _eligible(acct):
            if acct.uid in exclude:
                return False
            if float(getattr(acct, "degrade_until", 0.0) or 0.0) > now_ts:
                return False
            return bool(acct.ready(model=model))

        preferred = str(prefer_uid or "").strip()
        if preferred:
            for acct in snapshot:
                if acct.uid == preferred and _eligible(acct):
                    return acct

        prev_idx = -1
        for i, acct in enumerate(snapshot):
            if acct.uid == pinned_uid:
                prev_idx = i
                if _eligible(acct):
                    return acct
                break

        # Start right after the previously locked account so switching advances
        # deterministically to the next healthy peer.
        ordered = (snapshot[prev_idx + 1:] + snapshot[:prev_idx + 1]
                   if prev_idx >= 0 else snapshot)
        if prefer_expiring:
            candidates = []
            for pos, acct in enumerate(ordered):
                if not _eligible(acct):
                    continue
                exp_sec = None
                fn = getattr(acct, "soonest_expiring_seconds", None)
                if callable(fn):
                    exp_sec = fn()
                candidates.append((
                    1 if acct.in_login_warmup(now_ts) else 0,
                    0 if exp_sec is not None else 1,
                    float(exp_sec) if exp_sec is not None else float("inf"),
                    pos,
                    acct,
                ))
            if candidates:
                candidates.sort(key=lambda item: item[:4])
                chosen = candidates[0][4]
                with self._lock:
                    self._slow_active[rkey] = chosen.uid
                return chosen
            return None
        mature = [a for a in ordered if not a.in_login_warmup(now_ts)]
        warming = [a for a in ordered if a.in_login_warmup(now_ts)]
        for acct in mature + warming:
            if _eligible(acct):
                with self._lock:
                    self._slow_active[rkey] = acct.uid
                return acct
        return None

    def pick(self, realm=None, exclude=None, model=None, page=None, allowed=None,
             scope=None):
        exclude = exclude or set()
        with self._lock:
            snapshot = [a for a in self.accounts if not realm or a.realm == realm]
        if scope is not None:
            snapshot = [a for a in snapshot if wb_pool_scope.in_scope(a, scope)]
        if allowed is not None:
            snapshot = [a for a in snapshot if a.uid in allowed]
        if page is not None:
            snapshot = self._page_slice(snapshot, page)
        if not snapshot:
            return None
        now_ts = time.time()
        warming = [a for a in snapshot if a.in_login_warmup(now_ts)]
        if not warming or len(warming) == len(snapshot):
            return self._pick_from(snapshot, exclude, model, page=page)
        mature = [a for a in snapshot if not a.in_login_warmup(now_ts)]
        account = self._pick_from(mature, exclude, model, page=page)
        if account is not None:
            return account
        return self._pick_from(warming, exclude, model, page=page)

    def _pick_expiring_today_first(self, snapshot, exclude, model):
        """Hard-drain eligible accounts with credits expiring today by (expire_ts, uid)."""
        if not getattr(self, "expiring_today_first", False):
            return None
        now_ts = time.time()
        candidates = []
        for account in snapshot:
            if account.uid in exclude:
                continue
            exp_ts = account.soonest_today_expiring_ts(now=now_ts)
            if exp_ts is None:
                continue
            if not account.ready(model=model, skip_reserve=True):
                continue
            candidates.append((exp_ts, str(account.uid or ""), account))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        return candidates[0][2]

    def _pick_weighted_first(self, snapshot, exclude, model):
        """手动权重 > 1 的账号优先接单，或 None（没有可交的）。

        与临期积分那条同款的两层结构，只是这层的权重来自用户在面板上的明确
        设置，优先级也最高：权重是「我就想让这个号多用」的直接表达，不该被
        自动偏好覆盖。同层之间按权重平滑加权轮询——两个高权重账号按权重比
        分流量，它们与权重 1 的账号之间则是「先用完我再轮别人」。权重 1 的
        账号完全不进这一层：临期积分、剩余用量这些自动子权重照旧在它们身上
        生效，一行都不变。
        """
        ready = []
        for account in snapshot:
            if account.uid in exclude:
                continue
            if int(getattr(account, "weight", 1) or 1) <= 1:
                continue
            if not account.ready(model=model):
                continue
            ready.append((account, account.uid, int(account.weight)))
        if not ready:
            return None
        return self._smooth_weighted_pick(ready, "_manual_weights")

    def _pick_expiring_first(self, snapshot, exclude, model):
        """Serve the in-window accounts first, or None when none can.

        Within the window the pick is a weighted round-robin: an account's
        share grows the closer its credits are to lapsing, but no account is
        ever handed the whole window. A strict soonest-first order would put
        every request on the one account expiring tomorrow until the upstream
        rate-limited it, which is exactly the burst this spreads out; weighting
        keeps the preference while giving the accounts expiring later a real
        share. Accounts that lapse on the same day carry the same weight, so
        they keep taking turns.
        """
        urgent = [a for a in snapshot
                  if a.in_expiring_window() or a.in_expiring_fade()]
        if not urgent:
            return None
        ready = [a for a in urgent if a.uid not in exclude and a.ready(model=model)]
        if not ready:
            return None
        # 份额上限：同一账号在最近 60 秒的临期层选择里不得超过它自己的
        # expiring_share_cap%（0 = 不限）。只挡「已经吃满」的账号，窗口内其他
        # 账号照常接单；如果全被挡（cap 设得极小）就放行，绝不空转。
        now = time.time()
        with self._expiry_lock:
            log = self._expiry_pick_log
            while log and log[0][0] <= now - 60.0:
                log.pop(0)
            total = len(log)
            if len(ready) > 1 and total > 0:
                allowed = []
                for account in ready:
                    cap = int(getattr(account, "expiring_share_cap", 0) or 0)
                    if cap <= 0:
                        allowed.append(account)
                        continue
                    used = sum(1 for _stamp, uid in log if uid == account.uid)
                    if (used + 1) * 100.0 <= cap * (total + 1):
                        allowed.append(account)
                if allowed:
                    ready = allowed
            picked = self._weighted_pick(ready)
            if picked is not None:
                self._expiry_pick_log.append((now, picked.uid))
        return picked

    def _expiry_weight(self, account):
        """Score all funded packages in the window, keeping the fade band outside."""
        try:
            window_days = float(account.expiring_window_days or 0)
        except (TypeError, ValueError):
            window_days = 0.0
        window_days = max(0.0, min(30.0, window_days))
        window_sec = window_days * 86400.0
        if window_sec <= 0:
            return 1
        seconds = math.inf
        risk = 0.0
        for left, remain in account.live_expiring_packages():
            seconds = min(seconds, left)
            if left <= window_sec:
                risk += remain * math.sqrt(window_sec / max(60.0, left))
        if seconds > window_sec:
            # Fade band: weight slides 2.0 -> 1.0 across the 10%..20% buffer, so
            # an account that just left the window keeps a small share instead of
            # falling off a cliff. Outside the band there is no preference at all.
            span = window_sec * account.expiring_fade_fraction()
            if span <= 0 or seconds > window_sec + span:
                return 1
            position = (seconds - window_sec) / span
            return 1.0 + (1.0 - position)

        # Match Go creditSchedule. Preserve urgency even after compressing large balances.
        bonus = 2 * math.log10(max(1.0, window_sec / max(60.0, seconds)))
        score = 1 + math.log10(1 + risk) + bonus
        return int(min(100, EXPIRY_WEIGHT_SCALE * score + 0.5))

    def _pick_remaining_first(self, snapshot, exclude, model):
        """剩余估算接近耗尽的 (账号, 模型) 优先接单，或 None（没有可交的）。

        与临期积分那条同款的两层结构：只有权重 > 1（快达到估计限额）的组合
        进入这一层，它们之间按剩余多少平滑加权轮询——越接近耗尽分到的流量
        越多，但同层之内没有谁独占。没有加权的可选项，或它们此刻都不可用
        （冷却、限额、被排除）时落回纯轮询，一个快耗尽的组合不会把整个模型
        卡死。剩余为 0 与没有预算样本的组合由 wb_proxy 侧就不进表：前者没有
        「先用掉」的意义（冷却中的本来也不可用），后者没有可比较的尺度。
        """
        if not model:
            return None
        table = self._remaining_weights
        if not table:
            return None
        ready = []
        for account in snapshot:
            if account.uid in exclude:
                continue
            weight = table.get((account.uid, model))
            if weight is None or weight <= 1:
                continue
            if not account.ready(model=model):
                continue
            ready.append((account, weight))
        if not ready:
            return None
        return self._smooth_weighted_pick(
            [(account, (account.uid, model), weight) for account, weight in ready],
            "_remaining_pick_state",
            keep_uids=set(a.uid for a in snapshot))

    def _weighted_pick(self, ready):
        """临期积分那条的入口：在窗口内的账号之间平滑加权轮询。"""
        return self._smooth_weighted_pick(
            [(account, account.uid, self._expiry_weight(account))
             for account in ready], "_expiry_weights")

    def _smooth_weighted_pick(self, entries, state_name, keep_uids=None):
        """Smooth weighted round-robin over (account, key, weight) triples.

        nginx's algorithm: every entry accrues its weight each pick, the
        largest running total wins, and the winner pays back the whole round's
        weight. Equal weights degenerate to a plain rotation, so same-weight
        entries keep taking turns.

        `key` is what the rotation state is kept under - a uid for the
        expiring-credits window, a (uid, model) pair for the remaining-usage
        preference - and `state_name` names the pool attribute holding that
        state, so the two preferences never share a rotation.

        Without `keep_uids` the state is pruned to exactly the entries taking
        part this pick (the expiring window's behaviour). The remaining-usage
        preference passes every account still in the pool instead: pruning by
        the current pick alone would drop another model's (or another realm's)
        rotation every time it is someone else's turn, and a rotation that
        restarts every pick collapses the weights into "always the first
        entry". Entries of accounts that really left the pool are dropped.

        The rotation state is shared by every request thread, so the
        read-modify-write runs under the pool lock. The `ready()` checks that
        feed this do NOT: those can reach the network (a token refresh), and
        holding the lock across one expiring credential would serialise every
        dispatch in the realm behind it.
        """
        keys = set(key for _account, key, _weight in entries)
        with self._lock:
            stored = getattr(self, state_name)
            if keep_uids is None:
                state = dict((key, value) for key, value in stored.items()
                             if key in keys)
            else:
                state = dict((key, value) for key, value in stored.items()
                             if key[0] in keep_uids)
            total = 0
            chosen = None
            for account, key, weight in entries:
                state[key] = state.get(key, 0) + weight
                total += weight
                if chosen is None or state[key] > state[chosen[1]]:
                    chosen = (account, key)
            if chosen is None:
                return None
            state[chosen[1]] -= total
            setattr(self, state_name, state)
        return chosen[0]

    def _page_slice(self, snapshot, page):
        """The accounts on one page of the pool.

        A page is a fixed slot: an account's rank among the realm's accounts
        (sorted by uid) modulo the page size. Ranking inside the realm - not
        across the whole pool, and not by load order or file name - is what
        keeps a page the size it says it is: with a mixed-realm pool, ranking
        globally would leave a page with one usable account for this realm and
        pin its conversations, the state the length cap exists to leave. Uid
        order also keeps a conversation's page stable across restarts and
        reloads; adding or removing an account reshuffles at most one slot per
        page.

        A page cannot be larger than the realm: a size that covers every
        account (or more) means the page is the realm's whole pool.
        """
        try:
            index, size = int(page[0]), int(page[1])
        except (TypeError, ValueError, IndexError):
            return snapshot
        ranks = self._page_ranks(snapshot)
        if size <= 1 or size >= len(ranks):
            return snapshot
        out = []
        for account in snapshot:
            rank = ranks.get(account.uid)
            if rank is not None and rank % size == index % size:
                out.append(account)
        return out

    def _page_ranks(self, snapshot):
        """uid -> rank among the snapshot's accounts, cached until it changes.

        The snapshot is the realm-filtered pool (readiness is not part of it),
        so the ranks - and therefore the pages - only move when an account is
        added to or removed from that realm.
        """
        uids = tuple(sorted(a.uid for a in snapshot if a.uid))
        cached = self._page_order_cache
        if cached is not None and cached[0] == uids:
            return cached[1]
        ranks = dict((uid, rank) for rank, uid in enumerate(uids))
        self._page_order_cache = (uids, ranks)
        return ranks

    def _rotate_pick(self, group, exclude, model, cursor_key=None):
        """Round-robin one group of accounts, advancing its cursor.

        The whole-pool rotation keeps the single `_cursor` it always had. A
        page rotation keeps its own cursor per page, so page picks and plain
        picks never move each other's position.
        """
        total = len(group)
        if total == 0:
            return None
        with self._lock:
            start = (self._page_cursors.get(cursor_key, 0) if cursor_key is not None
                     else self._cursor)
        for offset in range(total):
            index = (start + offset) % total
            account = group[index]
            if account.uid in exclude:
                continue
            if account.ready(model=model):
                with self._lock:
                    if cursor_key is not None:
                        self._page_cursors[cursor_key] = (index + 1) % total
                    else:
                        self._cursor = (index + 1) % total
                return account
        return None

    def representative(self, realm=None, scope=None):
        with self._lock:
            candidates = [a for a in self.accounts if not realm or a.realm == realm]
            if scope is not None:
                candidates = [a for a in candidates
                              if wb_pool_scope.in_scope(a, scope)]
            # A disabled or upstream-revoked account must not be selected just
            # because it sorts first: the upstream then answers 401 and the
            # whole catalog refresh fails, even while healthy accounts wait
            # behind it. Prefer an account whose credential is actually alive;
            # only if none is, fall back to the previous behaviour.
            for account in candidates:
                if account.credential_usable:
                    return account
            for account in candidates:
                if account.access_token: return account
            return candidates[0] if candidates else None

    def representative_candidates(self, realm=None, scope=None, limit=5):
        with self._lock:
            candidates = [a for a in self.accounts if not realm or a.realm == realm]
            if scope is not None:
                candidates = [a for a in candidates
                              if wb_pool_scope.in_scope(a, scope)]
            usable = [a for a in candidates if a.credential_usable]
            fallback = [a for a in candidates
                        if not a.credential_usable
                        and a.access_token
                        and not getattr(a, "account_banned", False)
                        and not getattr(a, "token_expired", False)]
            return (usable + fallback)[:max(1, int(limit or 5))]

    def find_unique(self, ref):
        """Resolve a pinned-route ref to exactly one account.

        Order: exact uid, unique nickname, unique uid prefix. A tier with more
        than one match is ambiguous; the caller must report it, never guess.
        Returns (account, reason) where reason is "" on success or a short
        message fragment such as "was not found" / "is ambiguous".
        """
        ref = str(ref or "").strip()
        if not ref:
            return None, "was not found"
        with self._lock:
            accounts = list(self.accounts)
        exact = [a for a in accounts if str(a.uid or "") == ref]
        if len(exact) == 1:
            return exact[0], ""
        if len(exact) > 1:
            return None, "is ambiguous"
        named = [a for a in accounts if str(a.nickname or "").strip() == ref]
        if len(named) == 1:
            return named[0], ""
        if len(named) > 1:
            return None, "is ambiguous"
        prefixed = [a for a in accounts if str(a.uid or "").startswith(ref)]
        if len(prefixed) == 1:
            return prefixed[0], ""
        if len(prefixed) > 1:
            return None, "is ambiguous"
        return None, "was not found"

    def _login_proxy(self, slot_id=None, taken_slots=(), slot_counts=None,
                     cap_token=None, relogin_uid=None, realm=None, relogin_out=None):
        """Resolve the egress used by one OAuth login (start + poll).

        Order: explicit slot id > LOGIN_SLOT_AUTO (a random enabled slot that
        is not bound to an account - here or in `taken_slots`, the caller's
        other pools such as CodeArts - and not held by another pending login). Nothing given means direct, exactly as before
        this option existed - configured slots are only used when asked for.
        Random rather than list order, so new accounts spread over the free
        exits instead of always taking the head of the list.
        An explicit slot reserved via ``relogin_uid`` may reuse the seat
        currently held by that same account (same slot + same realm).
        Returns (slot_id, proxy_url); ("", "") means direct. An auto-picked
        slot is reserved until start_login records (or drops) its state, so two
        concurrent logins cannot pick the same slot; logins past their TTL no
        longer hold one.
        """
        wanted = str(slot_id or "").strip()
        if not wanted:
            return "", ""
        slots = [s for s in wb_settings.proxy_slots(self.dir) if s.get("enabled")]
        now = time.time()
        for s in slots:
            if s["id"] == wanted:
                max_accounts = max(0, int(s.get("max_accounts") or 0))
                clean_relogin = ""
                with self._lock:
                    if relogin_uid:
                        acct = self.get(str(relogin_uid).strip())
                        if (acct is not None
                                and acct.proxy_slot == wanted
                                and (not realm or acct.realm == realm)):
                            clean_relogin = acct.uid
                    if max_accounts > 0:
                        cap_res = getattr(self, "_login_slot_cap_reserved", None)
                        if cap_res is None:
                            cap_res = {}
                            self._login_slot_cap_reserved = cap_res
                        extra = int((slot_counts or {}).get(wanted, 0) or 0)
                        used = self._slot_used_locked(
                            wanted, exclude_uid=clean_relogin,
                            extra_bound=extra, now=now,
                        )
                        if used >= max_accounts:
                            raise LoginProxySlotError(
                                "proxy slot %s is full (%d/%d)"
                                % (wanted, used, max_accounts)
                            )
                        cap_res[wanted] = cap_res.get(wanted, 0) + 1
                        if cap_token is not None:
                            cap_token.append(wanted)
                if clean_relogin and relogin_out is not None:
                    relogin_out.append(clean_relogin)
                if clean_relogin:
                    resolved_url = wb_settings.resolve_proxy_url(
                        s["url"], uid=clean_relogin
                    )
                else:
                    resolved_url = wb_settings.resolve_proxy_url(
                        s["url"], session_seed="login-" + uuid.uuid4().hex
                    )
                return s["id"], resolved_url
        if wanted != LOGIN_SLOT_AUTO:
            raise LoginProxySlotError(
                "proxy slot %s does not exist or is disabled" % wanted)
        with self._lock:
            cap_res = getattr(self, "_login_slot_cap_reserved", None)
            taken = {a.proxy_slot for a in self.accounts if a.proxy_slot}
            taken |= {str(t) for t in (taken_slots or ()) if t}
            taken |= {str(i.get("proxy_slot") or "") for i in self.logins.values()
                      if now - i.get("created", 0) <= LOGIN_TTL_SECONDS}
            taken |= self._login_slot_reserved
            if isinstance(cap_res, dict):
                taken |= {sid for sid, cnt in cap_res.items() if cnt > 0}
            free = [s for s in slots if s["id"] not in taken]
            if not free:
                return "", ""
            pick = random.choice(free)
            self._login_slot_reserved.add(pick["id"])
        resolved_url = wb_settings.resolve_proxy_url(
            pick["url"], session_seed="login-" + uuid.uuid4().hex
        )
        return pick["id"], resolved_url

    def start_login(self, realm="intl", platform="CLI", proxy_slot=None,
                    taken_slots=(), slot_counts=None, relogin_uid=None,
                    product=None, warmup_minutes=None, force=False):
        clean_product = ""
        if product is not None:
            if not isinstance(product, str):
                raise ValueError("product must be a string")
            raw_prod = product.strip().lower()
            if raw_prod:
                if raw_prod not in wb_identity.VALID_PRODUCTS:
                    raise ValueError("product must be 'workbuddy', 'vscode', or 'cli'")
                clean_product = raw_prod
        clean_warmup = None
        if warmup_minutes is not None:
            if (isinstance(warmup_minutes, bool)
                    or (isinstance(warmup_minutes, float) and not warmup_minutes.is_integer())
                    or not isinstance(warmup_minutes, (int, float))):
                raise ValueError(
                    "warmup_minutes must be an integer between 0 and %d"
                    % wb_settings.LOGIN_WARMUP_MINUTES_MAX
                )
            val = int(warmup_minutes)
            if val < 0 or val > wb_settings.LOGIN_WARMUP_MINUTES_MAX:
                raise ValueError(
                    "warmup_minutes must be between 0 and %d"
                    % wb_settings.LOGIN_WARMUP_MINUTES_MAX
                )
            clean_warmup = val
        _check_login_rate_limit(relogin_uid, force=bool(force))
        auto_slot = str(proxy_slot or "").strip() == LOGIN_SLOT_AUTO
        cap_token = []
        relogin_out = []
        slot_id, proxy_url = self._login_proxy(
            proxy_slot, taken_slots, slot_counts=slot_counts,
            cap_token=cap_token, relogin_uid=relogin_uid,
            realm=realm, relogin_out=relogin_out,
        )
        try:
            login_product = clean_product or "workbuddy"
            _prev_product = getattr(_LOGIN_PRODUCT_TLS, "product", "workbuddy")
            _LOGIN_PRODUCT_TLS.product = login_product
            try:
                started = self._start_login(realm, platform, slot_id, proxy_url, auto_slot)
            finally:
                _LOGIN_PRODUCT_TLS.product = _prev_product
        finally:
            if auto_slot and slot_id:  # explicit picks never reserved anything in _login_slot_reserved
                with self._lock:
                    self._login_slot_reserved.discard(slot_id)
            if cap_token:
                with self._lock:
                    cap_res = getattr(self, "_login_slot_cap_reserved", None)
                    if isinstance(cap_res, dict):
                        for sid in cap_token:
                            left = cap_res.get(sid, 0) - 1
                            if left > 0:
                                cap_res[sid] = left
                            else:
                                cap_res.pop(sid, None)
        state = started.get("state") if isinstance(started, dict) else None
        if state:
            _record_login_attempt(relogin_uid)
        if state and (clean_product or clean_warmup is not None or relogin_out):
            with self._lock:
                entry = self.logins.get(state)
                if isinstance(entry, dict):
                    if clean_product:
                        entry["product"] = clean_product
                    if clean_warmup is not None:
                        entry["warmup_minutes"] = clean_warmup
                    if relogin_out:
                        entry["relogin_uid"] = relogin_out[0]
        if isinstance(started, dict) and (clean_product or clean_warmup is not None or relogin_out):
            started = dict(started)
            if clean_product:
                started["product"] = clean_product
            if clean_warmup is not None:
                started["warmupMinutes"] = clean_warmup
            if relogin_out:
                started["reloginUid"] = relogin_out[0]
        return started

    def start_device_login(self, realm="cn", platform="CLI", proxy_slot=None,
                           product=None, warmup_minutes=None, relogin_uid=None,
                           force=False):
        """Device-code login: /v2/plugin/device/auth/code.

        Returns a device code + browser URL; polling reuses poll_login(state)
        against /v2/plugin/auth/token?state=<deviceCode> (the same state
        exchange the browser login uses).
        """
        _check_login_rate_limit(relogin_uid, force=bool(force))
        clean_product = ""
        if product is not None:
            raw_prod = str(product).strip().lower()
            if raw_prod and raw_prod not in wb_identity.VALID_PRODUCTS:
                raise ValueError("product must be 'workbuddy', 'vscode', or 'cli'")
            clean_product = raw_prod
        cap_token = []
        relogin_out = []
        slot_id, proxy_url = self._login_proxy(
            proxy_slot, (), slot_counts=None, cap_token=cap_token,
            relogin_uid=relogin_uid, realm=realm, relogin_out=relogin_out,
        )
        try:
            cfg = get_realm_config(realm)
            pool_dir = getattr(self, "dir", "")
            cn_linux = wb_identity.cn_linux_client_enabled(pool_dir, realm, clean_product or "workbuddy")
            cn_legacy = wb_identity.cn_legacy_279_enabled(pool_dir, realm, clean_product or "workbuddy")
            url = cfg["chat_upstream"] + DEVICE_AUTH_CODE_PATH
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": "XMLHttpRequest",
                "User-Agent": (wb_identity.desktop_ua("cn", accounts_dir=pool_dir) if cn_linux
                                else ("WorkBuddy/" + wb_identity.desktop_version("cn", accounts_dir=pool_dir)
                                      if cn_legacy else cfg["billing_ua"])),
                "Origin": cfg["origin"],
                "Referer": cfg["origin"] + "/",
            }
            if cn_linux:
                headers.update(wb_identity.desktop_client_headers("cn", accounts_dir=pool_dir))
                headers["X-Device-Token-Error"] = wb_identity.LINUX_DEVICE_TOKEN_ERROR
                login_device_token = ""
            elif cn_legacy:
                login_device_token = ""
            else:
                login_device_token = self._login_device_token(realm)
                if login_device_token:
                    headers["X-Device-Token"] = login_device_token
                elif realm == "cn":
                    headers["X-Device-Token-Error"] = wb_identity.WINDOWS_DEVICE_TOKEN_UNAVAILABLE
            try:
                heartbeat_on = bool(pool_dir and wb_settings.session_heartbeat_config(
                    pool_dir).get("enabled"))
            except Exception:
                heartbeat_on = False
            login_device_id = ""
            if realm == "cn" and heartbeat_on and not cn_linux and not cn_legacy:
                login_device_id = str(uuid.uuid4())
                headers.update(device_report_headers(login_device_id))
            payload = http_json(
                url, data=json.dumps({"platform": platform}).encode("utf-8"),
                method="POST", headers=headers, timeout=30, retries=2,
                log=self.log, proxy=proxy_url,
            )
        finally:
            if cap_token:
                with self._lock:
                    cap_res = getattr(self, "_login_slot_cap_reserved", None)
                    if isinstance(cap_res, dict):
                        for sid in cap_token:
                            left = cap_res.get(sid, 0) - 1
                            if left > 0:
                                cap_res[sid] = left
                            else:
                                cap_res.pop(sid, None)
        data = payload.get("data") if isinstance(payload, dict) else {}
        if not isinstance(data, dict):
            data = {}
        device_code = str(
            data.get("deviceCode") or data.get("device_code")
            or data.get("code") or data.get("state") or ""
        ).strip()
        auth_url = str(
            data.get("authUrl") or data.get("auth_url")
            or data.get("verificationUri") or data.get("verification_uri")
            or data.get("loginUrl") or data.get("url") or ""
        ).strip()
        if not device_code:
            raise RuntimeError("device/auth/code returned no deviceCode: %s" % payload)
        if not auth_url:
            auth_url = "%s/console/client-login?deviceCode=%s" % (
                cfg["origin"], urllib.parse.quote(device_code))
        with self._lock:
            self.logins[device_code] = {
                "created": time.time(), "platform": platform,
                "realm": realm, "proxy_slot": slot_id, "proxy": proxy_url,
                "auto_slot": str(proxy_slot or "").strip() == LOGIN_SLOT_AUTO,
                "device_token": login_device_token,
                "device_id": login_device_id,
                "mode": "device", "device_code": device_code,
            }
            if clean_product:
                self.logins[device_code]["product"] = clean_product
        _record_login_attempt(relogin_uid)
        return {
            "state": device_code, "deviceCode": device_code,
            "authUrl": auth_url, "realm": realm, "platform": platform,
            "mode": "device", "proxySlot": slot_id, "proxy": proxy_url,
            "product": clean_product or None,
        }

    def _login_device_token(self, realm):
        """Resolve X-Device-Token for OAuth login endpoints (auth/state, auth/token)."""
        pool_dir = getattr(self, "dir", "")
        if not device_token_allowed_for_realm(pool_dir, realm):
            return ""
        env_tok = str(os.environ.get("CODEBUDDY_LOGIN_DEVICE_TOKEN") or "").strip()
        if env_tok and valid_device_token(env_tok):
            return sanitize_header_value(env_tok)
        env_file = str(os.environ.get("CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE") or "").strip()
        if env_file:
            tok = _read_device_token_file(env_file)
            if tok:
                return sanitize_header_value(tok)
        if not pool_dir:
            return ""
        tok = sanitize_header_value(resolve_device_token(pool_dir, uid=""))
        if tok:
            return tok
        return sanitize_header_value(self._fallback_login_device_token(pool_dir, realm))

    def _fallback_login_device_token(self, pool_dir, realm):
        """Directory mode without default.txt: borrow a fresh per-account token.

        Strict per-UID lookup avoids cross-account fallback for runtime traffic,
        but starting a brand-new CN OAuth session with no X-Device-Token at all
        leaves the grant unbound to a TuringShield device. Prefer a token from an
        account matching the configured default product, else the freshest file.
        """
        try:
            cfg = wb_settings.upstream_config(pool_dir) or {}
        except Exception:
            cfg = {}
        path = str(cfg.get("device_token_file") or "").strip()
        if not path or not os.path.isdir(path):
            return ""
        try:
            prefer_product = str(wb_settings.default_login_product(pool_dir, realm) or "")
        except Exception:
            prefer_product = ""
        now = time.time()
        candidates = []
        try:
            names = os.listdir(path)
        except OSError:
            return ""
        for name in names:
            if not name.endswith(".txt") or name == "default.txt":
                continue
            uid = name[:-4]
            if not sanitize_device_token_uid(uid):
                continue
            full = os.path.join(path, name)
            try:
                if not os.path.isfile(full):
                    continue
                mtime = os.path.getmtime(full)
                if now - mtime > 1800:
                    continue
            except OSError:
                continue
            prod = ""
            try:
                acct = self.get(uid)
                prod = str(getattr(acct, "product", "") or "") if acct is not None else ""
            except Exception:
                prod = ""
            rank = 0 if (prefer_product and prod == prefer_product) else 1
            candidates.append((rank, -mtime, full))
        candidates.sort()
        for _rank, _mtime, full in candidates:
            tok = _read_device_token_file(full)
            if tok and valid_device_token(tok):
                return tok
        return ""

    def _start_login(self, realm, platform, slot_id, proxy_url, auto_slot,
                     product=None):
        cfg = get_realm_config(realm)
        pool_dir = getattr(self, "dir", "")
        product = (product or getattr(_LOGIN_PRODUCT_TLS, "product", "")
                   or "workbuddy")
        cn_linux = wb_identity.cn_linux_client_enabled(pool_dir, realm, product)
        cn_legacy = wb_identity.cn_legacy_279_enabled(pool_dir, realm, product)
        url = "%s%s?platform=%s" % (cfg["chat_upstream"], AUTH_STATE_PATH, urllib.parse.quote(str(platform)))
        if cn_linux:
            login_ua = wb_identity.desktop_ua("cn", accounts_dir=pool_dir)
        elif cn_legacy:
            login_ua = "WorkBuddy/" + wb_identity.desktop_version("cn", accounts_dir=pool_dir)
        else:
            login_ua = cfg["billing_ua"]
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
            "X-Custom-Channel-Id": "unknown",
            "User-Agent": login_ua,
            "Origin": cfg["origin"],
            "Referer": cfg["origin"] + "/",
        }
        if cn_linux:
            headers.update(wb_identity.desktop_client_headers("cn", accounts_dir=pool_dir))
            headers["X-Device-Token-Error"] = wb_identity.LINUX_DEVICE_TOKEN_ERROR
        login_device_token = "" if (cn_linux or cn_legacy) else self._login_device_token(realm)
        if login_device_token:
            headers["X-Device-Token"] = login_device_token
        elif realm == "cn" and not cn_linux and not cn_legacy:
            headers["X-Device-Token-Error"] = wb_identity.WINDOWS_DEVICE_TOKEN_UNAVAILABLE
        # X-Device-Id / X-Device-Name bind a desktop presence session that must
        # follow up with sessions/report + heartbeat. Sending them while
        # session_heartbeat is disabled (the default) makes upstream revoke the
        # fresh grant (12153) within minutes; raw auth/state capture omits them.
        login_device_id = ""
        try:
            heartbeat_on = bool(pool_dir and wb_settings.session_heartbeat_config(
                pool_dir).get("enabled"))
        except Exception:
            heartbeat_on = False
        if realm == "cn" and heartbeat_on and not cn_legacy and not cn_linux:
            login_device_id = str(uuid.uuid4())
            headers.update(device_report_headers(login_device_id))
        payload = http_json(url, data=b"{}", method="POST", headers=headers,
                            timeout=30, retries=3, log=self.log, proxy=proxy_url)
        data = payload.get("data") or {}
        state = data.get("state")
        auth_url = data.get("authUrl")
        if not state or not auth_url:
            raise RuntimeError("auth/state returned no state/authUrl: %s" % payload)
        with self._lock:
            self.logins[state] = {"created": time.time(), "platform": platform,
                                  "realm": realm, "proxy_slot": slot_id,
                                  "proxy": proxy_url, "auto_slot": auto_slot,
                                  "device_token": login_device_token,
                                  "device_id": login_device_id}
        return {"state": state, "authUrl": auth_url, "realm": realm,
                "platform": platform, "proxySlot": slot_id, "proxy": proxy_url}

    def poll_login(self, state, extra_bound=0):
        state = str(state or "").strip()
        with self._lock:
            info = self.logins.get(state)
            inflight = getattr(self, "_login_poll_inflight", None)
            if inflight is None:
                inflight = set()
                self._login_poll_inflight = inflight
            if info and state in inflight:
                return {"status": "pending", "message": "poll already in flight"}
            if info:
                inflight.add(state)
        try:
            if not info:
                return {"status": "unknown", "message": "state not recognised - start the login again"}
            if time.time() - info["created"] > LOGIN_TTL_SECONDS:
                with self._lock: self.logins.pop(state, None)
                return {"status": "expired", "message": "login window expired - start again"}
            realm = info.get("realm") or "intl"
            proxy_url = info.get("proxy") or ""
            pool_dir = getattr(self, "dir", "")
            product = info.get("product") or "workbuddy"
            cn_linux = wb_identity.cn_linux_client_enabled(pool_dir, realm, product)
            cn_legacy = wb_identity.cn_legacy_279_enabled(pool_dir, realm, product)
            cfg = get_realm_config(realm)
            url = "%s%s?state=%s" % (cfg["chat_upstream"], AUTH_TOKEN_PATH, urllib.parse.quote(state))
            if cn_linux:
                login_ua = wb_identity.desktop_ua("cn", accounts_dir=pool_dir)
            elif cn_legacy:
                login_ua = "WorkBuddy/" + wb_identity.desktop_version("cn", accounts_dir=pool_dir)
            else:
                login_ua = cfg["billing_ua"]
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": "XMLHttpRequest",
                "User-Agent": login_ua,
                "Origin": cfg["origin"],
                "Referer": cfg["origin"] + "/",
            }
            if cn_linux:
                headers.update(wb_identity.desktop_client_headers("cn", accounts_dir=pool_dir))
                headers["X-Device-Token-Error"] = wb_identity.LINUX_DEVICE_TOKEN_ERROR
                login_device_token = ""
            elif cn_legacy:
                login_device_token = ""
            else:
                login_device_token = sanitize_header_value(
                    info.get("device_token") or self._login_device_token(realm)
                )
            if login_device_token:
                headers["X-Device-Token"] = login_device_token
            elif realm == "cn" and not cn_linux and not cn_legacy:
                headers["X-Device-Token-Error"] = wb_identity.WINDOWS_DEVICE_TOKEN_UNAVAILABLE
            try:
                payload = http_json(url, method="GET", headers=headers, timeout=30, retries=1,
                                    proxy=proxy_url)
            except Exception as exc:
                return {"status": "pending", "message": "poll error: %s" % exc}
            code = payload.get("code")
            if code == LOGIN_PENDING:
                return {"status": "pending", "message": payload.get("msg") or "waiting for browser login"}
            if code != 0:
                return {"status": "error", "message": "code=%s msg=%s" % (code, payload.get("msg"))}
            data = payload.get("data") or {}
            token = data.get("accessToken")
            if not token:
                return {"status": "pending", "message": "waiting for token"}
            uid = jwt_uid(token)
            slot_id = info.get("proxy_slot") or ""
            if info.get("auto_slot"):
                # Re-login of a bound account keeps its exit; the auto pick only
                # served this login (add() keeps the existing slot when ours is "").
                with self._lock:
                    existing = self.get(uid)
                if existing is not None and existing.proxy_slot:
                    slot_id = ""
            nickname = ""
            try:
                acct_url = "%s%s?state=%s" % (cfg["chat_upstream"], LOGIN_ACCOUNT_PATH, urllib.parse.quote(state))
                acct_headers = dict(headers)
                acct_headers.pop("X-Device-Token", None)
                acct_headers["Authorization"] = "Bearer " + token
                req_acct = urllib.request.Request(acct_url, method="GET", headers=acct_headers)
                # Direct logins keep the exact pre-slot path (plain urllib).
                opened = (urlopen(req_acct, timeout=15, proxy=proxy_url) if proxy_url
                          else urllib.request.urlopen(req_acct, timeout=15))
                with opened as resp_acct:
                    profile = json.loads(resp_acct.read().decode("utf-8"))
                    profile_data = profile.get("data") or {}
                    nickname = str(profile_data.get("nickname") or "")
            except Exception: pass
            explicit_product = str(info.get("product") or "").strip().lower()
            warmup_opt = info.get("warmup_minutes")
            explicit_warmup = isinstance(warmup_opt, int) and not isinstance(warmup_opt, bool)
            if explicit_warmup:
                warmup_minutes = max(0, min(int(warmup_opt), wb_settings.LOGIN_WARMUP_MINUTES_MAX))
            else:
                pool_dir = getattr(self, "dir", "")
                warmup_minutes = (wb_settings.login_warmup_minutes(pool_dir)
                                  if pool_dir else 0)
            acct_data = {
                "uid": uid,
                "nickname": nickname or uid[:8],
                "domain": data.get("domain") or cfg["domain"],
                "realm": realm,
                "platform": info["platform"],
                "accessToken": token,
                "refreshToken": data.get("refreshToken") or "",
                "expiresAt": normalize_epoch(data.get("expiresAt")) or jwt_exp(token),
                "refreshExpiresAt": normalize_epoch(
                    data.get("refreshExpiresAt") or data.get("refresh_expires_at")
                ) or 0,
                "source": "oauth",
                "enabled": True,
                # Only the slot id is stored; copying its URL into the legacy
                # "proxy" field would keep the account on it after the slot is
                # removed/disabled.
                "proxySlot": slot_id,
            }
            if login_device_token:
                acct_data["deviceToken"] = login_device_token
            if info.get("device_id"):
                acct_data["deviceId"] = str(info["device_id"])
            if warmup_minutes > 0:
                acct_data["warmupUntil"] = time.time() + warmup_minutes * 60.0
            elif explicit_warmup:
                acct_data["warmupUntil"] = 0.0
            if explicit_product in wb_identity.VALID_PRODUCTS:
                acct_data["product"] = explicit_product
            account = Account(acct_data)
            reserved_slot = ""
            if slot_id:
                max_accounts = self._slot_max_accounts(slot_id)
                if max_accounts > 0:
                    with self._lock:
                        used = self._slot_used_locked(
                            slot_id, exclude_uid=uid,
                            extra_bound=extra_bound, ignore_login_state=state,
                        )
                        if used >= max_accounts:
                            self.logins.pop(state, None)
                            expected_relogin = str(info.get("relogin_uid") or "").strip()
                            if expected_relogin and uid != expected_relogin:
                                msg = (
                                    "proxy slot %s is full (%d/%d): relogin expected account %s, scanned %s"
                                    % (slot_id, used, max_accounts, expected_relogin[:8], uid[:8])
                                )
                            else:
                                msg = "proxy slot %s is full (%d/%d)" % (slot_id, used, max_accounts)
                            return {"status": "error", "code": "proxy_slot_full", "message": msg}
                        reserved_slot = self._reserve_enable_slot_locked(slot_id, uid)
            try:
                self.add(account)
            finally:
                if reserved_slot:
                    with self._lock:
                        self._release_enable_slot_locked(reserved_slot, uid)
            with self._lock: self.logins.pop(state, None)
            if realm == "cn" and warmup_minutes <= 0 and not getattr(account, "account_banned", False):
                try: account.checkin(trigger="account_add")
                except Exception: pass
            result = {"status": "ok", "account": account.public()}
            if login_device_token:
                acct_data["deviceToken"] = login_device_token
            if info.get("device_id"):
                acct_data["deviceId"] = str(info["device_id"])
            if warmup_minutes > 0:
                result["warmupMinutes"] = warmup_minutes
                result["warmupUntil"] = account.warmup_until
            return result

        finally:
            with self._lock:
                inflight = getattr(self, "_login_poll_inflight", None)
                if isinstance(inflight, set):
                    inflight.discard(state)

    def cancel_login(self, state):
        with self._lock: return self.logins.pop(state, None) is not None

    def import_desktop_credential(self, path=None, realm=None, source="desktop-app"):
        if not path:
            found = []
            candidates = desktop_credential_candidates()
            for p, r in candidates:
                if realm and r != realm: continue
                try:
                    acc = self.import_desktop_credential(path=p, realm=r, source=source)
                    if acc: found.append(acc)
                except Exception: pass
            return found
        with open(path, encoding="utf-8") as fh:
            blob = json.load(fh)
        auth = blob.get("auth") or {}
        profile = blob.get("account") or {}
        token, key = desktop_decrypt_tokens(auth, log=self.log)
        if not token: raise RuntimeError("no accessToken in %s" % path)
        detected_realm = desktop_effective_realm(realm, token, auth.get("domain"))
        if realm and detected_realm != realm:
            self.log("desktop credential %s is a %s account (file hints %s) - importing as %s"
                     % (os.path.basename(path), detected_realm, realm, detected_realm))
        cfg = get_realm_config(detected_realm)
        nickname = profile.get("nickname")
        if key is not None and wb_atrest.is_envelope(nickname):
            # 国内版桌面端把昵称也一起加密了，能解就顺手解出来，省得只显示 UID 前缀
            nickname = wb_atrest.decrypt_field(key, nickname) or ""
        account = Account({
            "uid": profile.get("uid") or jwt_uid(token),
            "nickname": nickname if isinstance(nickname, str) else "",
            "domain": domain_for_realm(detected_realm, auth.get("domain")),
            "realm": detected_realm,
            "platform": "CLI",
            "enterpriseId": profile.get("enterpriseId") or "",
            "accessToken": token,
            "refreshToken": desktop_refresh_token(auth, key),
            "expiresAt": normalize_epoch(auth.get("expiresAt")) or jwt_exp(token),
            "refreshExpiresAt": normalize_epoch(
                auth.get("refreshExpiresAt") or auth.get("refresh_expires_at")
            ) or 0,
            "source": source,
            "enabled": True,
        })
        self.add(account)
        if detected_realm == "cn":
            try: account.checkin(trigger="account_import")
            except Exception: pass
        return account

def desktop_atrest_key(force=False, log=None):
    """拿到桌面端 at-rest 密钥（内存里有就直接用，没有才去进程内存里找回）。

    只有真的遇到加密信封才会走到这里，所以旧客户端 / 明文凭据完全不受影响。
    回收失败（客户端没开、系统不是 Windows、权限不够）时抛 wb_atrest.AtRestError，
    由调用方翻译成给用户看的话。
    """
    return wb_atrest.recover_key(force=force, log=log or (lambda msg: None))


def desktop_decrypt_tokens(auth, log=None):
    """返回 (accessToken 明文, 密钥或 None)。

    桌面客户端 2026-09-24 之后把 token 存成 `$wbEncrypted` 信封，这里统一在
    读取处解密；仍然是明文的旧客户端原样返回、不去碰密钥。
    """
    raw = auth.get("accessToken")
    if not wb_atrest.is_envelope(raw):
        return str(raw or ""), None
    key = desktop_atrest_key(log=log)
    return wb_atrest.decrypt_field(key, raw) or "", key


def desktop_refresh_token(auth, key):
    """refreshToken 同样可能是信封；解不开时留空（有 accessToken 就还能跑）。"""
    raw = auth.get("refreshToken")
    if not wb_atrest.is_envelope(raw):
        return raw if isinstance(raw, str) else ""
    if key is None:
        return ""
    try:
        return wb_atrest.decrypt_field(key, raw) or ""
    except Exception:
        return ""


def desktop_auth_dirs():
    """Directories where the desktop client may keep its *.info credentials.

    Windows uses %LOCALAPPDATA%\\CodeBuddyExtension\\Data\\Public\\auth.
    macOS builds of the client keep the same layout under Application
    Support, so probe the plausible app names there too. Missing
    directories are harmless: callers only read the files that exist.
    """
    dirs = [os.path.join(os.path.expanduser("~"), ".workbuddy", "auth")]
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            local = os.path.join(os.path.expanduser("~"), "AppData", "Local")
        dirs.append(os.path.join(local, "CodeBuddyExtension", "Data", "Public", "auth"))
    else:
        home = os.path.expanduser("~")
        base = (os.path.join(home, "Library", "Application Support")
                if sys.platform == "darwin"
                else os.path.join(home, ".local", "share"))
        for app in ("CodeBuddyExtension", "WorkBuddy", "CodeBuddy"):
            dirs.append(os.path.join(base, app, "Data", "Public", "auth"))
            dirs.append(os.path.join(base, app, "auth"))
    return dirs

def desktop_auth_dir():
    """First candidate credential directory (kept for older callers)."""
    return desktop_auth_dirs()[0]


def active_client_uid():
    """Return the UID currently active in a locally running desktop client, or ''."""
    raw_env = os.environ.get("WB_RESERVE_ACTIVE_CLIENT_ACCOUNT", "1").strip().lower()
    if raw_env in ("0", "false", "no", "off"):
        return ""
    candidates = []
    for base in desktop_auth_dirs():
        if not os.path.isdir(base):
            continue
        for name in ("workbuddy-desktop.info", "codebuddy-desktop.info", "workbuddy-native.info"):
            p = os.path.join(base, name)
            if os.path.isfile(p):
                candidates.append(p)
        try:
            for fname in os.listdir(base):
                if fname.endswith(".info"):
                    p = os.path.join(base, fname)
                    if os.path.isfile(p) and p not in candidates:
                        candidates.append(p)
        except OSError:
            continue
    if not candidates:
        return ""
    candidates.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    for p in candidates[:3]:
        try:
            with open(p, encoding="utf-8") as fh:
                info = json.load(fh)
        except Exception:
            continue
        if not isinstance(info, dict):
            continue
        uid = str(info.get("uid") or info.get("userId") or "").strip()
        if not uid:
            tok = str(info.get("accessToken") or "")
            if tok:
                uid = jwt_uid(tok)
        if uid:
            return uid
    return ""

def _desktop_credential_realm(name):
    """文件名 -> realm。兼容 current 与 workbuddy-desktop.<suffix>.info 备份。"""
    low = str(name or "").lower()
    if not low.endswith(".info"):
        return ""
    if "workbuddy-desktop-ai" in low or "workbuddy-desktop.ai" in low:
        return "intl"
    if low.startswith("workbuddy-desktop") or low.startswith("codebuddy-desktop"):
        return "cn"
    return ""


def desktop_credential_candidates():
    """All local desktop credential files, oldest first.

    The official desktop client keeps a primary file plus rotating backups
    (`workbuddy-desktop.<suffix>.info`).  Reading only the fixed name misses
    a fresher backup; sorting by mtime lets the import loop apply older files
    first and the newest one last (so the freshest token wins on add/overwrite).
    """
    out = []
    for base in desktop_auth_dirs():
        if not os.path.isdir(base):
            continue
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            realm = _desktop_credential_realm(name)
            if not realm:
                continue
            path = os.path.join(base, name)
            if os.path.isfile(path) and (path, realm) not in out:
                out.append((path, realm))
    try:
        out.sort(key=lambda item: os.path.getmtime(item[0]))
    except OSError:
        pass
    return out


def scan_desktop_credentials():
    """Describe the desktop-app credentials found on this machine.

    Read-only: nothing is added to the pool. The dashboard shows the result
    and lets the user decide which ones to import, so the proxy never
    silently adopts the desktop client's login.

    桌面端加密之后（2026-09-24 起）扫描要多分辨一种情况：凭据是加密信封，
    得先把密钥回收回来才能读。这里只查内存里已有的密钥，不触发回收（回收要
    扫客户端进程内存，得由用户在弹窗里显式点一次），所以扫描始终是秒回的。
    """
    found = []
    key = None
    for path, realm in desktop_credential_candidates():
        cfg = get_realm_config(realm)
        item = {
            "path": path,
            "file": os.path.basename(path),
            "realm": realm,
            "realmName": cfg["name"],
            "domain": cfg["domain"],
            "readable": False,
            "valid": False,
            "encrypted": False,
            "needsKey": False,
            "uid": "",
            "nickname": "",
            "expiresAt": 0,
            "error": "",
        }
        try:
            with open(path, encoding="utf-8") as fh:
                blob = json.load(fh)
            auth = blob.get("auth") or {}
            profile = blob.get("account") or {}
            raw = auth.get("accessToken")
            item["readable"] = True
            if wb_atrest.is_envelope(raw):
                item["encrypted"] = True
                if key is None:
                    try:
                        key = wb_atrest.cached_key()
                    except Exception:
                        key = None
                if key is None:
                    item["needsKey"] = True
                    item["error"] = ("凭据已加密：先点「回收密钥」，再回来导入"
                                     if wb_atrest.hunt_supported()
                                     else "凭据已加密：" + wb_atrest.hunt_hint())
                    found.append(item)
                    continue
                token = wb_atrest.decrypt_field(key, raw) or ""
            else:
                token = str(raw or "")
            if not token:
                item["error"] = "no accessToken inside the file"
                found.append(item)
                continue
            nickname = profile.get("nickname")
            if key is not None and wb_atrest.is_envelope(nickname):
                nickname = wb_atrest.decrypt_field(key, nickname)
            exp = normalize_epoch(auth.get("expiresAt")) or jwt_exp(token) or 0
            # 区域以 token 为准（文件名只兜底），跟导入时用的是同一套判断，
            # 免得列表里标着国内版、导入却跑进国际版
            item_realm = desktop_effective_realm(realm, token, auth.get("domain"))
            item_cfg = get_realm_config(item_realm)
            item.update({
                "valid": True,
                "uid": profile.get("uid") or jwt_uid(token),
                "nickname": nickname if isinstance(nickname, str) else "",
                "realm": item_realm,
                "realmName": item_cfg["name"],
                "realmHint": realm if item_realm != realm else "",
                "domain": domain_for_realm(item_realm, auth.get("domain")),
                "expiresAt": exp,
                "expiresIn": _human_delta(exp - time.time()) if exp else None,
            })
        except Exception as exc:
            item["error"] = str(exc)
        found.append(item)
    return found


# --------------------------------------------------------------- export / import
#
# Accounts travel as a single JSON document so a pool can be moved between
# machines (or backed up) without reaching into the accounts directory by hand.
# The shape is deliberately close to the per-account files on disk, so an
# exported document can be read by eye and hand-edited if needed.
#
# Two containers are accepted on import:
#   1. this module's own export  -> {"format": "workbuddy-accounts", "accounts": [...]}
#   2. a bare list               -> [ {...}, {...} ]           (hand-written)
#   3. a single account object   -> {...}                       (one-off paste)
# A desktop-app credential ({"auth": {...}, "account": {...}}) is also accepted,
# because that is what people usually have lying around.

EXPORT_FORMAT = "workbuddy-accounts"
EXPORT_VERSION = 1

# Fields that describe live state rather than the credential itself. They are
# exported for inspection but never trusted on import: a stale cooldown or a
# disabled flag from another machine would silently cripple the target pool.
VOLATILE_FIELDS = ("cooldownUntil", "lastError", "credits", "lastCheckin",
                   "lastDailyChat", "lastActivityReport", "modelCaps", "tier",
                   "refreshRevoked", "refreshIdentityMismatch",
                   "lastAuthError", "lastAuthErrorAt")

# The subset of VOLATILE_FIELDS that must not round-trip through the local
# credential file at all: they are not trusted on load and not written by save(),
# exactly like model_cooldowns. An export still carries them (see to_dict()).
RUNTIME_ONLY_FIELDS = ("lastError", "cooldownUntil")


def account_to_export(account):
    """Serialise one account for an export document."""
    data = account.to_dict()
    if account.device_token:
        data["deviceToken"] = account.device_token
    # Keep the credential and identity; drop nothing, but mark the file source
    # so a re-import on the same machine does not look like a desktop import.
    data.pop("path", None)
    data.pop("proxy", None)
    data.pop("proxySlot", None)
    return data


def build_export_document(accounts, realm=None, include_secrets=True, uids=None):
    """Wrap accounts in a self-describing export document.

    `uids` narrows the export to specific accounts (a single uid gives a
    one-account document). It is applied on top of the realm filter, so the
    caller can ask for "this account" and still get an empty document rather
    than a wrong one when the uid belongs to the other realm.
    """
    wanted = None
    if uids is not None:
        wanted = {str(u) for u in uids}
    rows = []
    for account in accounts:
        if realm and account.realm != realm:
            continue
        if wanted is not None and account.uid not in wanted:
            continue
        row = account_to_export(account)
        if not include_secrets:
            row.pop("accessToken", None)
            row.pop("refreshToken", None)
            row.pop("deviceToken", None)
        rows.append(row)
    return {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "exportedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(rows),
        "accounts": rows,
    }


def _coerce_account_rows(blob):
    """Normalise any accepted container into a list of account dicts.

    Returns (rows, error). Accepts the export document, a bare list, a single
    account object, or a desktop-app credential.
    """
    if isinstance(blob, list):
        rows = blob
    elif isinstance(blob, dict) and isinstance(blob.get("accounts"), list):
        # Our own export document (or any object carrying an accounts array).
        rows = blob["accounts"]
    elif isinstance(blob, dict):
        # A single account object, or a desktop-app credential
        # ({"account": {...}, "auth": {...}}). Anything else is a wrong shape
        # and must be reported rather than silently treated as one account.
        looks_like_account = (
            blob.get("accessToken")
            or blob.get("access_token")
            or isinstance(blob.get("auth"), dict)
            or isinstance(blob.get("account"), dict)
        )
        if not looks_like_account:
            keys = ", ".join(sorted(blob.keys())[:6]) or "none"
            return [], ("not an account document (expected an accounts array, "
                        "a list, or an account object; got keys: %s)" % keys)
        rows = [blob]
    else:
        return [], "expected an object or a list of accounts"

    out = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            return [], "account #%d is not an object" % (index + 1)
        out.append(row)
    if not out:
        return [], "no accounts found in the document"
    return out, ""


def normalise_import_row(row, realm=None):
    """Turn one exported/foreign row into Account kwargs.

    Accepts both the flat account shape and the nested desktop-credential shape
    so a file from either source imports cleanly. Raises ValueError when the
    row carries no usable credential.
    """
    # cockpit tools exports a bare array of snake_case OAuth rows. Map it onto
    # the flat shape the rest of this function already understands; expires_at
    # is milliseconds, which normalize_epoch() below converts to seconds.
    if (isinstance(row, dict) and "access_token" in row
            and "accessToken" not in row):
        auth_raw = row.get("auth_raw") if isinstance(row.get("auth_raw"), dict) else {}
        row = {
            "uid": row.get("uid"),
            "nickname": row.get("nickname") or row.get("email") or "",
            "domain": row.get("domain") or auth_raw.get("domain"),
            "accessToken": row.get("access_token"),
            "refreshToken": row.get("refresh_token"),
            "expiresAt": row.get("expires_at"),
            "refreshExpiresAt": row.get("refresh_expires_at"),
            "note": row.get("note") or "",
            "group": row.get("group") or "",
            "source": "cockpit",
        }
    auth = row.get("auth") if isinstance(row.get("auth"), dict) else None
    profile = row.get("account") if isinstance(row.get("account"), dict) else None

    def pick(key, default=None):
        """Read a field from whichever layer holds it (flat, auth, account)."""
        for layer in (row, auth, profile):
            if isinstance(layer, dict) and layer.get(key) not in (None, ""):
                return layer.get(key)
        return default

    token = str(pick("accessToken") or "").strip()
    if not token:
        raise ValueError("no accessToken")
    api_key = is_api_key_token(token)
    # 静态 API Key 不是 JWT，不能按 JWT 校验；其余形态仍要求三段式，
    # 那是「这串东西确实是 OAuth token」唯一可靠的本地判据。
    if not api_key and token.count(".") != 2:
        raise ValueError("accessToken is not a JWT")

    # Where the account belongs. A realm forced by the caller still wins (that
    # is what the API option is for), otherwise the token/domain decides: a row
    # carrying a stale "realm" (an account once filed under the wrong region,
    # then exported again) must not keep dragging itself back there, and the
    # wrong region sends every request to the wrong upstream.
    forced = str(realm or "").strip().lower()
    if api_key:
        # 静态 Key 只在国内版出口有效。强制成 cn，忽略调用方的 realm 参数与
        # 行里的旧值——把这类账号放进国际版列表，每个请求都会打空。
        forced = "cn"
    evidence = realm_evidence(token, pick("domain"))
    row_realm = str(pick("realm") or "").strip().lower()
    if forced in ("intl", "cn"):
        detected = forced
    elif evidence:
        detected = evidence
    elif row_realm in ("intl", "cn"):
        detected = row_realm
    else:
        detected = detect_realm_from_token(token, pick("domain"))
    cfg = get_realm_config(detected)

    raw_uid = str(pick("uid") or "").strip() or jwt_uid(token)
    if not raw_uid and api_key:
        # 静态 Key 从自己的 <id> 段派生 uid：ck_<id>.<secret> → apikey-<id>。
        # 与 Go 版面板同一口径，两边导出的文件可以互认。
        raw_uid = "apikey-" + api_key_id(token)
    uid = re.sub(r"[^A-Za-z0-9_-]", "_", raw_uid).strip("_ ")
    if not uid:
        raise ValueError("cannot determine uid (no uid field and no sub claim)")

    raw_note = pick("note")
    note = raw_note.strip()[:200] if isinstance(raw_note, str) else ""
    raw_dm = pick("disabledModels")
    disabled_models = normalise_disabled_models(raw_dm) if isinstance(raw_dm, list) else []
    raw_ps = str(pick("poolScope") or "").strip().lower()
    pool_scope = raw_ps if raw_ps in ("text", "media") else wb_pool_scope.DEFAULT_SCOPE
    try:
        weight = max(1, min(100, int(pick("weight") or 1)))
    except (TypeError, ValueError):
        weight = 1
    tasks_enabled = pick("tasksEnabled")
    raw_product = str(pick("product") or "").strip().lower()
    out = {
        "uid": uid,
        "nickname": str(pick("nickname") or ""),
        "domain": domain_for_realm(detected, pick("domain")),
        "realm": detected,
        "platform": str(pick("platform") or "CLI"),
        "enterpriseId": str(pick("enterpriseId") or ""),
        "accessToken": token,
        "refreshToken": str(pick("refreshToken") or ""),
        "deviceToken": str(pick("deviceToken") or pick("device_token") or "").strip(),
        "expiresAt": (0 if api_key
                      else normalize_epoch(pick("expiresAt")) or jwt_exp(token)),
        "refreshExpiresAt": normalize_epoch(
            pick("refreshExpiresAt") or pick("refresh_expires_at")
        ) or 0,
        "source": str(pick("source") or (SOURCE_API_KEY if api_key else "import")),
        # Drop imported proxy bindings; overwrite preserves the local binding in AccountPool.add().
        "proxySlot": "",
        "note": note,
        "group": str(pick("group") or "").strip()[:64],
        "weight": weight,
        "disabledModels": disabled_models,
        "poolScope": pool_scope,
        "reserveCreditsOverride": normalise_reserve_override(
            pick("reserveCreditsOverride")
        ),
        "enabled": True,
        # Imported accounts start with tasks on (they are new to this pool);
        # an export that carries the flag keeps the operator's choice.
        "tasksEnabled": (bool(tasks_enabled)
                         if tasks_enabled is not None else True),
        # Volatile state is intentionally reset - see VOLATILE_FIELDS.
        "lastError": "",
        "cooldownUntil": 0.0,
    }
    if raw_product in ("workbuddy", "wb", "desktop", "vscode", "vsc", "ide", "cli", "codebuddy"):
        out["product"] = wb_identity.normalize_product(raw_product)
    return out


#: 上游 429 / code 14017：国际版新号未完成注册地区与试用激活。
#: 仅在账号实际撞到 14017 时按需触发，不主动探测正常账号。
TRIAL_NOT_ACTIVATED_CODE = 14017
TRIAL_ACTIVATION_COOLDOWN = 600.0
_INTL_REGISTER_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_INTL_REGISTER_WHITELIST = ("SG", "HK", "MO", "MY", "TH", "PH", "ID")
_INTL_REGISTER_FALLBACK_COUNTRY = {
    "Code": "65",
    "EnName": "Singapore",
    "IOS2": "SG",
}
_INTL_ACTIVATE_LOCK = threading.Lock()
_INTL_ACTIVATE_AT = {}


def reset_intl_trial_activation_cooldown(uid=None):
    """Clear per-account activation cooldown (used in tests or manual retry)."""
    with _INTL_ACTIVATE_LOCK:
        if uid is None:
            _INTL_ACTIVATE_AT.clear()
        else:
            _INTL_ACTIVATE_AT.pop(str(uid), None)


def _intl_register_json(base, path, token, method="GET", body=None,
                        extra_headers=None, proxy="", timeout=15.0):
    headers = {
        "User-Agent": _INTL_REGISTER_WEB_UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": base,
        "Referer": base + "/",
        "Authorization": "Bearer " + token,
    }
    if extra_headers:
        headers.update(extra_headers)
    data = (json.dumps(body, ensure_ascii=False).encode("utf-8")
            if body is not None else None)
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method=method)
    try:
        with urlopen(req, timeout=timeout, proxy=proxy) as resp:
            raw = resp.read(1 << 20).decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(1 << 16).decode("utf-8", "replace")
        except Exception:
            raw = ""
        status = exc.code
    try:
        parsed = json.loads(raw) if raw else {}
    except Exception:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}, raw


def activate_intl_trial(account, *, timeout=15.0, force=False):
    """按需激活国际版新号试用（仅在遇到 HTTP 429 / 14017 时调用）。

    链路对齐国际版网页注册完善页：
      1. GET  /auth/realms/copilot/overseas/user/register?userId=<uid>
      2. 若缺地区（code=500 / region required）：
         - POST /billing/area/get-country-code {filterForbidden:1} 取白名单地区（默认 SG，可用 WB_INTL_ACTIVATE_REGION 覆盖）
         - POST /console/login/account 提交 countryCode/countryFullName/countryName
         - 重新 GET /auth/realms/copilot/overseas/user/register?userId=<uid>
      3. 激活成功（code=200）后顺手 POST /billing/ide/trial 领一次性试用包（幂等 14051）。
    """
    uid = str(getattr(account, "uid", "") or "").strip()
    token = str(getattr(account, "access_token", "") or "").strip()
    realm = str(getattr(account, "realm", "") or "").strip().lower()
    if realm != "intl":
        return {"ok": False, "activated": False, "reason": "not_intl"}
    if not uid or not token:
        return {"ok": False, "activated": False, "reason": "missing_credentials"}

    now = time.time()
    with _INTL_ACTIVATE_LOCK:
        last = _INTL_ACTIVATE_AT.get(uid, 0.0)
        if not force and (now - last) < TRIAL_ACTIVATION_COOLDOWN:
            return {"ok": False, "activated": False, "reason": "cooldown"}
        _INTL_ACTIVATE_AT[uid] = now

    cfg = get_realm_config("intl")
    base = str(cfg.get("billing_upstream") or cfg.get("origin") or "https://www.workbuddy.ai").rstrip("/")
    proxy = str(getattr(account, "proxy", "") or "")
    reg_path = "/auth/realms/copilot/overseas/user/register?userId=" + urllib.parse.quote(uid)
    uid_hdr = {"X-User-Id": uid}

    try:
        st, body, _ = _intl_register_json(
            base, reg_path, token, method="GET", extra_headers=uid_hdr,
            proxy=proxy, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "activated": False,
                "reason": "register_check_error: %s" % exc}

    code = body.get("code")
    msg = str(body.get("msg") or "")
    country_used = ""

    if code != 200:
        needs_region = (code == 500 or "region required" in msg.lower())
        if not needs_region:
            return {"ok": False, "activated": False,
                    "reason": "register_failed(http=%s,code=%s,msg=%s)" % (st, code, msg[:120])}
        chosen = dict(_INTL_REGISTER_FALLBACK_COUNTRY)
        try:
            st_c, body_c, _ = _intl_register_json(
                base, "/billing/area/get-country-code", token,
                method="POST", body={"filterForbidden": 1},
                proxy=proxy, timeout=timeout)
            if st_c == 200 and body_c.get("code") == 0:
                inner = body_c.get("data")
                if isinstance(inner, str):
                    inner = json.loads(inner)
                clist = ((inner.get("data") or {}).get("list")
                         if isinstance(inner, dict) else None)
                if isinstance(clist, list):
                    by_iso = {
                        str(c.get("IOS2") or "").upper(): c
                        for c in clist if isinstance(c, dict)
                    }
                    preferred = str(os.environ.get("WB_INTL_ACTIVATE_REGION") or "").strip().upper()
                    order = ([preferred] if preferred else []) + [
                        iso for iso in _INTL_REGISTER_WHITELIST if iso != preferred
                    ]
                    for iso in order:
                        item = by_iso.get(iso)
                        if item and item.get("Code") and item.get("EnName"):
                            chosen = {
                                "Code": str(item["Code"]),
                                "EnName": str(item["EnName"]),
                                "IOS2": iso,
                            }
                            break
        except Exception:
            pass

        try:
            st_s, body_s, _ = _intl_register_json(
                base, "/console/login/account", token, method="POST",
                body={"attributes": {
                    "countryCode": [chosen["Code"]],
                    "countryFullName": [chosen["EnName"]],
                    "countryName": [chosen["IOS2"]],
                }},
                proxy=proxy, timeout=timeout)
        except Exception as exc:
            return {"ok": False, "activated": False,
                    "reason": "submit_region_error: %s" % exc}
        if st_s != 200 or body_s.get("code") not in (0, None):
            return {"ok": False, "activated": False,
                    "reason": "submit_region_failed(http=%s,code=%s)" % (st_s, body_s.get("code"))}
        country_used = chosen["IOS2"]

        try:
            st2, body2, _ = _intl_register_json(
                base, reg_path, token, method="GET", extra_headers=uid_hdr,
                proxy=proxy, timeout=timeout)
        except Exception as exc:
            return {"ok": False, "activated": False,
                    "reason": "register_retry_error: %s" % exc}
        if body2.get("code") != 200:
            return {"ok": False, "activated": False,
                    "reason": "register_still_failed(http=%s,code=%s,msg=%s)"
                              % (st2, body2.get("code"), str(body2.get("msg") or "")[:120])}

    # 激活成功：顺手尝试领取一次性免费试用包（幂等码 14051 视为正常，失败不阻断）
    trial_claimed = False
    trial_already = False
    try:
        st_t, body_t, _ = _intl_register_json(
            base, "/billing/ide/trial", token, method="POST", body={},
            extra_headers={"X-User-Id": uid, "X-Domain": "www.workbuddy.ai"},
            proxy=proxy, timeout=timeout)
        t_code = body_t.get("code")
        if st_t == 200 and t_code == 0:
            trial_claimed = True
        elif t_code == 14051:
            trial_already = True
    except Exception:
        pass

    return {
        "ok": True,
        "activated": True,
        "country": country_used,
        "trial_claimed": trial_claimed,
        "trial_already": trial_already,
    }
