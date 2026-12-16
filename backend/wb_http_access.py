"""Request limits, trusted peers and access policy. See wb_proxy for runtime composition."""

import wb_layout
import hmac
import ipaddress
import math
import os
import threading
import time
import wb_external_api
import wb_settings


def initialize(runtime):
    global app
    app = runtime
    # CORS is only needed by browser-based chat clients that call the OpenAI-style
    # API from another origin. Management routes (accounts, settings, usage,
    # scheduler, panel) serve the dashboard, which is same-origin, so they get no
    # ACAO header - that keeps a stray page on the LAN from reading their replies.
    app.CORS_PATH_PREFIXES = ("/v1", "/chat", "/completions", "/models", "/responses")
    # Management paths that happen to live under /v1 must not be treated as API:
    # /v1/usage reports account-level spend and is gated by the panel session.
    app.MANAGEMENT_PATH_PREFIXES = ("/v1/usage", "/usage", "/accounts", "/settings",
                                "/tasks", "/scheduler", "/panel", "/logs",
                                "/codearts", "/raccoon")
    app._lock = threading.Lock()
    app._login_lock = threading.Lock()
    app._live_usage = app._LiveUsage()
    app._chat_slots = _ChatSlots(app.MAX_CONCURRENT_CHAT)
    app._login_attempts = {}  # ip -> list of timestamp
    app.TRUSTED_PROXIES = app.parse_trusted_proxies(os.environ.get("WB_TRUSTED_PROXIES", ""))
    app._PROXY_HEADER_IP_MAX = 64  # 最长的 IPv6 文本也到不了 46 字符，再长就是垃圾
    app._HYBRID_IPC_TOKEN = ""
    app._HYBRID_CONTROL = None
    app._HYBRID_SUPERVISOR = None
    app._GATEWAY_MANAGER = None
    app._IP_BLACKLIST_CACHE_LOCK = threading.Lock()
    app._IP_BLACKLIST_CACHE = {"key": None, "nets": ()}
    app._IP_BLACKLIST_EXEMPT_EXACT = frozenset((
        "/", "/dashboard", "/ui", "/health", "/health/live", "/healthz",
        "/console/state", "/settings", "/settings/save",
    ))
    app._models_cache = {"intl": {"at": 0.0, "data": None}, "cn": {"at": 0.0, "data": None}}
    #: 目录来源追踪（面板展示用）：每个 realm 最近一次构建/刷新清单的出处。
    #: source 取值见 catalog_meta()；fetched_at 是网关拿到这批数据的时刻；
    #: file_mtime 是桌面缓存文件自己的写入时刻（仅配置文件来源，可能远早于
    #: fetched_at——那正是「清单是不是新鲜」的证据）。与 _models_cache 同批更新。
    app._catalog_meta = {}
    #: 目录落盘存档：每次成功从上游 /v3/config 拉到清单就写一份响应体副本，纯留档
    #: （网关自己不读它）。与 usage 一样运行时产生、在 .gitignore 里，不参与提交
    #: 与更新；覆盖目录用 WB_PROXY_CATALOG_DIR。
    app.CATALOG_CACHE_DIR = os.environ.get("WB_PROXY_CATALOG_DIR") \
        or str(wb_layout.DATA / "catalog")
    # Usage accounting: every upstream response carries a usage block, and the
    # proxy also records one JSONL line per request. Defaults to a folder next to
    # this script; override with --usage-dir or WB_PROXY_USAGE_DIR.
    app.USAGE_DIR = os.environ.get("WB_PROXY_USAGE_DIR") \
        or str(wb_layout.DATA / "usage")
    app.USAGE_LOG = os.path.join(app.USAGE_DIR, "usage.jsonl")
    app.DASHBOARD_HTML = str(wb_layout.FRONTEND / "dashboard.html")
    app.USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "reasoning_tokens",
                    "cached_tokens", "total_tokens", "credit")
    # Web-panel access control. The panel is gated by its own password (default
    # "admin"), independent of the /v1 API key. Sessions live in memory only, so a
    # restart forces browsers to log in again.
    app.PANEL = wb_settings.PanelSessions()
    app.API_KEY_FILE_SET = False
    app.EXTERNAL_AUTH_REQUESTS = wb_external_api.AuthorizationRequests()
    # ---------------------------------------------------------------------------
    # API Key 的日志显示名（issue #397）
    # ---------------------------------------------------------------------------
    # 请求日志原本只到账号粒度（`acct=`）。多人共用一个网关时，看到异常流量分不清
    # 「是哪个人发起的」——只能事后去用量页倒推。这里把 key 的 name（没填 name 就
    # 回退 id）拼进日志行。
    #
    # 只做「id -> 显示名」的只读查表：key 本身仍由调用方显式传入（理由见
    # record_usage 的说明），不引入线程局部的隐式通道。名单带短 TTL 缓存，
    # 避免每条请求都读一次 settings.json。
    app._KEY_LABEL_TTL = 5.0
    app._KEY_LABEL_FALLBACK = "(切换前)"
    app._key_label_cache = {"at": 0.0, "map": {}}
    app._key_label_lock = threading.Lock()


class BodyTooLarge(Exception):
    """Raised when a request body exceeds the configured cap."""
    def __init__(self, length):
        super(app.BodyTooLarge, self).__init__(length)
        self.length = length


class BadJSON(Exception):
    """Raised when a request body is present but not a JSON object."""


def cors_origin_allowed(path):
    """True when the OpenAI-style API path should advertise CORS."""
    path = (path or "").split("?")[0]
    if path.startswith(app.MANAGEMENT_PATH_PREFIXES):
        return False
    return path.startswith(app.CORS_PATH_PREFIXES)


class _LiveUsage:
    """Process-wide counters, with no log reads or account identifiers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.seconds = [None] * 60

    def add_completed(self, tokens):
        count = max(0, int(tokens or 0))
        with self.lock:
            now = int(time.monotonic())
            slot = now % 60
            bucket = self.seconds[slot]
            if not bucket or bucket[0] != now:
                bucket = self.seconds[slot] = [now, 0, 0]
            bucket[1] += 1
            bucket[2] += count

    def chat_delta(self, delta):
        with self.lock:
            self.active += delta

    def snapshot(self):
        with self.lock:
            now = int(time.monotonic())
            recent = [b for b in self.seconds if b and 0 <= now - b[0] < 60]
            return {"rpm": sum(b[1] for b in recent),
                    "tpm": sum(b[2] for b in recent),
                    "active_chats": self.active,
                    "chat_limit": app.MAX_CONCURRENT_CHAT}


class _ChatSlots:
    """Bounded permits with a capacity independent of outstanding leases."""

    def __init__(self, limit):
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ValueError("invalid chat slot limit")
        self._cond = threading.Condition()
        self._limit = limit
        self._held = 0
        self._waiting = 0

    def acquire(self, blocking=True, timeout=None):
        if not blocking and timeout is not None:
            raise ValueError("can't specify timeout for non-blocking acquire")
        with self._cond:
            if self._held >= self._limit:
                if not blocking:
                    return False
                deadline = None if timeout is None else time.monotonic() + timeout
                self._waiting += 1
                try:
                    while self._held >= self._limit:
                        left = None if deadline is None else deadline - time.monotonic()
                        if left is not None and left <= 0:
                            return False
                        self._cond.wait(left)
                finally:
                    self._waiting -= 1
            self._held += 1
            return True

    __enter__ = acquire

    def release(self, n=1):
        if not isinstance(n, int) or n < 1:
            raise ValueError("n must be a positive integer")
        with self._cond:
            if n > self._held:
                raise ValueError("Semaphore released too many times")
            self._held -= n
            if self._held < self._limit:
                self._cond.notify(min(n, self._limit - self._held))

    def __exit__(self, *args):
        self.release()

    def configure(self, limit, wait_seconds, *, grow_only=False):
        with self._cond:
            if grow_only and limit <= app.MAX_CONCURRENT_CHAT:
                return False
            previous = self._limit
            self._limit = limit
            app.MAX_CONCURRENT_CHAT = limit
            if wait_seconds is not None:
                app.CHAT_SLOT_WAIT_SECONDS = wait_seconds
            # A reduction never cancels a lease. Releases drain any excess
            # before another waiter can enter. Existing waits keep their deadline.
            if limit > previous and self._held < limit:
                self._cond.notify(min(self._waiting, limit - self._held))
            return True

    def counts(self):
        with self._cond:
            return self._held, self._waiting


def apply_chat_slots(limit, wait_seconds):
    """Apply an explicit panel limit in place, including downward changes."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("chat limit must be a positive integer")
    if (isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float))
            or not 0 <= wait_seconds <= threading.TIMEOUT_MAX
            or not math.isfinite(wait_seconds)):
        raise ValueError("invalid chat slot wait")
    app._chat_slots.configure(limit, float(wait_seconds))
    return limit


def chat_slot_counts():
    """Return occupied and queued requests from one consistent observation."""
    return app._chat_slots.counts()


def resize_chat_slots(ready_accounts):
    """Keep the legacy auto-sizing rule: grow from the pool, never shrink."""
    if not app.CHAT_SLOTS_AUTO:
        return app.MAX_CONCURRENT_CHAT
    try:
        wanted = max(app.CHAT_SLOTS_FLOOR, int(ready_accounts or 0))
    except (TypeError, ValueError, OverflowError):
        return app.MAX_CONCURRENT_CHAT
    slots = app._chat_slots
    if isinstance(slots, _ChatSlots):
        if not slots.configure(wanted, None, grow_only=True):
            return app.MAX_CONCURRENT_CHAT
    else:
        # Legacy embedders may inject a fixed threading.BoundedSemaphore.
        # Only this bootstrap path retains their original fresh-pool contract.
        if wanted <= app.MAX_CONCURRENT_CHAT:
            return app.MAX_CONCURRENT_CHAT
        app._chat_slots = _ChatSlots(wanted)
        app.MAX_CONCURRENT_CHAT = wanted
    app.log("chat slots : %d (one per ready account; WB_MAX_CONCURRENT_CHAT=auto)"
            % wanted)
    return wanted


def _prune_login_attempts(now=None, window=60):
    """Drop stale per-IP entries so the dict cannot grow without bound.
    Caller must hold _login_lock.
    """
    now = now or time.time()
    for ip in list(app._login_attempts.keys()):
        recent = [t for t in app._login_attempts[ip] if now - t < window]
        if recent:
            app._login_attempts[ip] = recent
        else:
            del app._login_attempts[ip]


# --------------------------------------------------- 面板登录限流的来源判定
# 限流按「客户端 IP」分桶（每 IP 5 次失败 / 60 秒），但反代部署下 socket 对端
# 永远不是真实客户端：路由器上 nginx 把 ai.home 转给 127.0.0.1:8788，所有请求
# 的对端都是 127.0.0.1。若照旧拿对端地址当键，任意一个人连错 5 次密码，就会把
# 所有经反代的用户、连同跑在同一台机器上的缓存预热器一起锁死 60 秒——实测里
# 预热器被 429 打掉后直接打印"登录失败（http=429），跳过本轮"，缓存转冷，
# 用户点开统计页要付一次全表扫描。所以键要取「真实来源」，且只在对端可信时
# 才读代理头：对端是回环地址（本机代理）或显式列进 WB_TRUSTED_PROXIES 的代理
# 时，按 X-Real-IP（优先）或 X-Forwarded-For 的第一个地址分桶；其余对端一律
# 忽略这两个头、仍按对端地址分桶——公网客户端不能靠伪造头换个桶绕过限流。
def parse_trusted_proxies(raw):
    """解析 WB_TRUSTED_PROXIES：逗号分隔的 IP 或 CIDR（如 10.0.0.1,fd00::/8）。
    解析不了的条目直接丢弃：一个笔误不该让网关起不来。
    """
    entries = []
    for item in str(raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            entries.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return tuple(entries)


def peer_is_trusted(peer_ip):
    """对端是否有资格代表它的客户端说话：回环（本机反代）或显式配置的代理。"""
    try:
        addr = ipaddress.ip_address(str(peer_ip))
    except ValueError:
        return False
    # Windows 双栈下连 127.0.0.1 的对端会显示成 ::ffff:127.0.0.1。ipaddress 在
    # Python 3.13 之前不把 IPv4-mapped 地址算作回环（.is_loopback 为 False），
    # 于是本机反代的请求会被当成不可信来源，限流桶退化成所有客户端共用一个。
    mapped = addr.ipv4_mapped if addr.version == 6 else None
    if addr.is_loopback or (mapped is not None and mapped.is_loopback):
        return True
    for net in app.TRUSTED_PROXIES:
        if addr.version == net.version and addr in net:
            return True
    return False


def _proxy_header_ip(value):
    """从代理头里取一个合法 IP 的规范文本；取不到返回 None（绝不抛异常）。

    接受裸 IPv4/IPv6，也接受 nginx 变体可能写出的 host:port / [v6]:port；
    多值（含逗号）、超长、其余畸形串一律判为不可用，由调用方决定回退。
    """
    text = str(value or "").strip()
    if not text or len(text) > app._PROXY_HEADER_IP_MAX or "," in text:
        return None
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return None
        text = text[1:end]
    elif text.count(":") == 1:
        # v4:port 形式；裸 IPv6 至少两个冒号，不会被这里截断
        host, _, port = text.partition(":")
        if port.isdigit():
            text = host
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def _is_verified_internal_request(headers):
    token = app._HYBRID_IPC_TOKEN
    if not token or not headers:
        return False
    supplied = str(headers.get("X-WB-Internal-Token") or "").strip()
    if hasattr(headers, "get_all") and len(headers.get_all("X-WB-Internal-Token", [])) != 1:
        return False
    return supplied.isascii() and hmac.compare_digest(supplied, token)


def _hybrid_client_ip(headers, peer_ip):
    if app._is_verified_internal_request(headers):
        raw = app._proxy_header_ip(headers.get("X-WB-Client-IP"))
        if raw:
            return raw
    return None


def login_rate_limit_key(peer_ip, headers):
    """限流键：对端可信时取代理头里的真实客户端 IP，否则取对端地址。

    X-Real-IP 优先（nginx 里放的就是真实来源），其次 X-Forwarded-For 的
    第一个（链上最左是最初的客户端）。头不可用就退回对端地址：宁可让经
    反代的客户端共用一个桶（退化为旧行为），也不能拿解析不出来的串当键。
    """
    if not app.peer_is_trusted(peer_ip):
        return peer_ip
    via_hybrid = app._hybrid_client_ip(headers, peer_ip)
    if via_hybrid:
        return via_hybrid
    real = app._proxy_header_ip(headers.get("X-Real-IP") if headers else None)
    if real:
        return real
    forwarded = (headers.get("X-Forwarded-For") if headers else None) or ""
    first = forwarded.split(",")[0]
    via_chain = app._proxy_header_ip(first)
    if via_chain:
        return via_chain
    return peer_ip


def client_ip_of(peer_ip, headers):
    """Resolve client IP, trusting forwarded headers only from trusted proxies."""
    return app.login_rate_limit_key(peer_ip, headers)


def invalidate_ip_blacklist_cache():
    """Reset the compiled IP/CIDR blacklist cache after a settings change."""
    with app._IP_BLACKLIST_CACHE_LOCK:
        app._IP_BLACKLIST_CACHE["key"] = None
        app._IP_BLACKLIST_CACHE["nets"] = ()


def _ip_blacklist_networks(accounts_dir=None):
    """Return tuple of compiled ip_network objects, skipping work when empty."""
    directory = app.ACCOUNTS_DIR if accounts_dir is None else accounts_dir
    entries = tuple(wb_settings.ip_blacklist(directory))
    if not entries:
        return ()
    cache_key = (directory, entries)
    with app._IP_BLACKLIST_CACHE_LOCK:
        if app._IP_BLACKLIST_CACHE["key"] == cache_key:
            return app._IP_BLACKLIST_CACHE["nets"]
    nets = []
    for entry in entries:
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    compiled = tuple(nets)
    with app._IP_BLACKLIST_CACHE_LOCK:
        app._IP_BLACKLIST_CACHE["key"] = cache_key
        app._IP_BLACKLIST_CACHE["nets"] = compiled
    return compiled


def ip_is_blacklisted(ip_str, accounts_dir=None):
    """Return True if normalized client IP falls in any blacklisted IP/CIDR."""
    nets = app._ip_blacklist_networks(accounts_dir)
    if not nets:
        return False
    raw = str(ip_str or "").strip()
    if not raw:
        return False
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for net in nets:
        if addr.version == net.version and addr in net:
            return True
    return False


def is_ip_blacklist_exempt(path):
    """Health checks and panel routes stay reachable to prevent operator lockout."""
    clean = str(path or "").split("?", 1)[0]
    if clean in app._IP_BLACKLIST_EXEMPT_EXACT:
        return True
    return clean.startswith("/panel/")


def configured_keys():
    """Panel-managed API keys, always read fresh so panel edits apply at once."""
    try:
        return wb_settings.api_keys(app.ACCOUNTS_DIR)
    except Exception as exc:
        app.log("could not read api keys: %s" % exc)
        return []


def auth_required():
    """Whether /v1 calls must present a key at all."""
    if wb_settings.auth_disabled(app.ACCOUNTS_DIR):
        return False
    if os.environ.get("WB_UPGRADE_LAUNCH") == "1":
        return True  # An empty or revoked key set must stay closed after rollback.
    if any(entry.get("enabled") for entry in app.configured_keys()):
        return True
    return bool(app.API_KEY)


def identify_key(supplied):
    """Return the key entry a caller used, or None when nothing matches.
    Once the panel has at least one key, those keys are the only accepted
    credentials - otherwise a launcher key left in a .bat file would silently
    keep working after the panel was locked down.
    """
    extra = () if app.configured_keys() else (app.API_KEY,)
    if os.environ.get("WB_UPGRADE_LAUNCH") == "1":
        cfg = wb_settings.load(app.ACCOUNTS_DIR)
        if "api_keys" in cfg or "api_key_set" in cfg or "api_key" in cfg:
            extra = ()
    return wb_settings.match_api_key(app.ACCOUNTS_DIR, supplied, extra_keys=extra)


def key_label(key_id):
    """key 的 settings id -> 日志里显示的名字；name 为空就回退 id。

    空 id（未带 key / 面板会话 / 未配置 key 的部署）返回空串 —— 调用方据此
    决定要不要拼这一段；未知 id 原样返回，日志里仍能对上一个具体的 key。
    """
    if not key_id:
        return ""
    now = time.time()
    with app._key_label_lock:
        if (now - app._key_label_cache["at"]) > app._KEY_LABEL_TTL:
            try:
                app._key_label_cache["map"] = {
                    str(entry.get("id")): (str(entry.get("name") or "").strip()
                                           or str(entry.get("id")))
                    for entry in app.configured_keys()
                }
            except Exception:
                app._key_label_cache["map"] = {}
            app._key_label_cache["at"] = now
        return app._key_label_cache["map"].get(str(key_id)) or str(key_id)
