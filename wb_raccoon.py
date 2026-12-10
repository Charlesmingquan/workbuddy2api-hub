# -*- coding: utf-8 -*-
"""商汤小浣熊（Raccoon / office-raccoon）原生客户端与账号池。

单进程 Python 3.9+ 标准库实现：参照 `wb_codearts.py` 的第 3 出口模式，作为第 4 独立出口
(`realm="raccoon"`) 接入 workbuddy2api-hub。

协议来源：
- `rsfree/xhx2api`（office-raccoon HTTP 协议、SSE 首帧错误处理、模型目录、设备绑定、积分/签到、生图/改图）
- `aimod-cc/Agent2API`（桌面端 `auth.json` 路径发现、IAM 凭据识别、RT==AT 脏值清理）

依赖：仅使用 Python 3.9+ 标准库与仓库内部轻量模块。
"""

import base64
import datetime
import hashlib
import hmac
import io
import json
import os
import random
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import wb_settings
import wb_time

# ---------------------------------------------------------------------------
# 常量与默认值
# ---------------------------------------------------------------------------

LLM_BASE = (os.environ.get("WB_RACCOON_LLM_BASE")
            or "https://xiaohuanxiong.com/api/web/llm/v2").rstrip("/")
AUTH_BASE = (os.environ.get("WB_RACCOON_AUTH_BASE")
             or "https://xiaohuanxiong.com/api/web/auth/v1").rstrip("/")
POINTS_BASE = (os.environ.get("WB_RACCOON_POINTS_BASE")
               or "https://xiaohuanxiong.com/api/web/points/v1").rstrip("/")
ORIGIN = (os.environ.get("WB_RACCOON_ORIGIN")
          or "https://xiaohuanxiong.com").rstrip("/")

EP_CHAT = "/chat/completions"
EP_CATALOG = "/model_catalog"
EP_IMAGES_GEN = "/images/gen"
EP_IMAGES_EDIT = "/images/edits"
EP_REFRESH = "/refresh"
EP_LOGIN_CODE = "/login_with_authorization_code"
EP_USER_INFO = "/user_info"
EP_IAM_CONFIRM = "/iam/confirm"
EP_DEVICE_BIND = "/devices_current_bind"
EP_DEVICE_HEARTBEAT = "/devices_current_heartbeat"
EP_BALANCE = "/balance"
EP_BILLS = "/bills"
EP_DESKTOP_GRANT = "/api/web/desktop/v1/login/points/grant"
EP_MOBILE_GRANT = "/api/web/mobile/v1/login/points/grant"

BILLS_INCOME_QUERY = "paging.limit=100&type=income"
BILLS_RECENT_QUERY = "paging.limit=%d&type=all&paging.offset=0"

DEFAULT_MODEL = "raccoon-8c4485"
IMAGE_MODEL_ID = "raccoon-image-gen"
IMAGE_ALIASES = (
    "gpt-image-1",
    "gpt-image-1-mini",
    "gpt-image-2",
    "gpt-image-2.5",
    "dall-e-2",
    "dall-e-3",
)
SEED_MODELS = (DEFAULT_MODEL,)

MAX_IMAGE_EDGE = 3840
MAX_IMAGE_PIXELS = 3840 * 2160
MAX_IMAGE_EDIT_COUNT = 16
MAX_TOKEN_LENGTH = 8192

DEFAULT_CLIENT_VERSION = "v1.1.0"
CLIENT_NAME = "@raccoon/office-desktop"
CLIENT_PLATFORM = "desktop-windows-x64"
CLIENT_CHANNEL = "official"
USER_AGENT = "workbuddy2api-hub-raccoon/1.0"

#: 续期返回的票短于 5 分钟即判定为 30 天 IAM 会话到顶（防止续期风暴）。
SESSION_CAP_WINDOW = 300.0
#: 换到健康新票（剩余 > 10 分钟）才解除到顶标记。
SESSION_CAP_RECOVER = 600.0
#: 临期主动续期窗口（6 小时）。
REFRESH_SKEW = 21600.0

CATALOG_TTL = 600.0
OAUTH_TTL = 600.0
BUSY_WAIT_SECONDS = 10.0
SOFT_COOLDOWN = 60.0
SOFT_COOLDOWN_MAX = 600.0
RATE_ERR_CAP = 6
RATE_WINDOW_SECONDS = 60.0
RATE_PENALTY_WINDOW = 600.0
RATE_RETRY_BACKOFF_BASE = 0.25
RATE_RETRY_BACKOFF_MAX = 2.0
ERR_THRESHOLD = 3
ERR_COOLDOWN = 600.0
CREDIT_COOLDOWN = 43200.0
AUTH_COOLDOWN = 60.0
AUTH_COOLDOWN_MAX = 1800.0
AUTH_ERR_CAP = 6
ERROR_BODY_MAX = 256 * 1024
IMAGE_BODY_LIMIT = 64 * 1024 * 1024

_BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))

DEFAULTS = {
    "enabled": False,
    "timeout_seconds": 30.0,
    "stream_timeout_seconds": 600.0,
    "image_timeout_seconds": 300.0,
    "models_ttl_seconds": CATALOG_TTL,
    "max_concurrent": 2,
    "busy_wait_seconds": BUSY_WAIT_SECONDS,
    "client_version": DEFAULT_CLIENT_VERSION,
    "min_output_tokens": 2048,
    "strip_temperature": True,
    "include_upstream_hidden": True,
    "images_enabled": True,
    "credits_auto_claim": True,
    "callback_base": "",
    "client_dirs": [],
    "soft_cooldown_seconds": SOFT_COOLDOWN,
    "soft_cooldown_max_seconds": SOFT_COOLDOWN_MAX,
    "err_cooldown_seconds": ERR_COOLDOWN,
    "err_threshold": ERR_THRESHOLD,
    "credit_cooldown_seconds": CREDIT_COOLDOWN,
    "auth_cooldown_seconds": AUTH_COOLDOWN,
    "auth_cooldown_max_seconds": AUTH_COOLDOWN_MAX,
    "refresh_skew_seconds": REFRESH_SKEW,
}

_LOCK = threading.RLock()
_POOLS = {}
_POOLS_LOCK = threading.Lock()
_CATALOG_CACHE = {}
_CATALOG_LOCK = threading.Lock()
_HEALTH_CACHE = {"at": 0.0, "value": {}}
_REFRESH_FLIGHTS = {}
_REFRESH_FLIGHTS_LOCK = threading.Lock()
_CHECKIN_LOCKS = {}
_CHECKIN_LOCKS_LOCK = threading.Lock()
_MOBILE_GRANT_DONE = set()
_MOBILE_GRANT_LOCK = threading.Lock()
_AUTO_CHECKIN_SUPPRESS = threading.local()
_AUTO_CHECKIN_LOCK = threading.Lock()
_AUTO_CHECKIN_STATE = {}
AUTO_CHECKIN_MAX_ATTEMPTS = 3
AUTO_CHECKIN_RETRY_GAP = 3600.0

_THINK_TAG_RE = re.compile(r"</?(?:thinking|reason|thought)>", re.I)
_MAX_TOKENS_RANGE_RE = re.compile(
    r"max_tokens[^\[\]]{0,40}\[\s*(\d+)\s*,\s*(\d+)\s*\]", re.I)
_SIZE_RE = re.compile(r"^\s*(\d{1,5})\s*[xX*×]\s*(\d{1,5})\s*$")


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------

class RaccoonError(Exception):
    def __init__(self, message, status=None, code=None):
        super(RaccoonError, self).__init__(message)
        self.status = status
        self.code = code


class RaccoonUnavailable(RaccoonError):
    pass


class RaccoonBusy(RaccoonUnavailable):
    """池里还有健康账号，只是并发名额暂时被占满。"""


class RaccoonAuthError(RaccoonError):
    pass


class RaccoonBadRequest(RaccoonError):
    pass


class RaccoonNotFound(RaccoonError):
    pass


class RaccoonConflict(RaccoonError):
    pass


class RaccoonUpstreamError(RaccoonError):
    """上游 HTTP 200 但 SSE 内嵌错误，或限流/欠费类业务拒绝。"""


class RaccoonServerError(RaccoonError):
    """上游 5xx 或网关超时。"""
    def __init__(self, message, status=502, account_uid=None, retryable=True):
        super(RaccoonServerError, self).__init__(message, status=status)
        self.account_uid = account_uid
        self.retryable = bool(retryable)


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _positive_float(value, default, low, high):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return float(default)
    return min(max(out, float(low)), float(high))


def _positive_int(value, default, low, high):
    try:
        out = int(value)
    except (TypeError, ValueError):
        return int(default)
    return min(max(out, int(low)), int(high))


def _beijing_today(now=None):
    ts = time.time() if now is None else float(now)
    return datetime.datetime.fromtimestamp(ts, _BEIJING_TZ).strftime("%Y-%m-%d")


def _beijing_iso(now=None):
    ts = time.time() if now is None else float(now)
    return datetime.datetime.fromtimestamp(ts, _BEIJING_TZ).isoformat(timespec="seconds")


def _strip_bearer(raw):
    val = str(raw or "").strip()
    while len(val) > 6 and val[:6].lower() == "bearer":
        rest = val[6:]
        if not rest[:1].isspace():
            break
        val = rest.lstrip()
    return val


def _b64url_decode(segment):
    seg = str(segment or "").strip()
    pad = (-len(seg)) % 4
    if pad:
        seg += "=" * pad
    return base64.urlsafe_b64decode(seg.encode("ascii"))


def _jwt_payload(token):
    token = _strip_bearer(token)
    parts = token.split(".")
    if len(parts) < 2 or not parts[1].strip():
        return None
    try:
        raw = _b64url_decode(parts[1])
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _normalize_millis(value):
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return 0
    if n <= 0:
        return 0
    if n < 100_000_000_000:
        return n * 1000
    return n


def _parse_ts_millis(value):
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _normalize_millis(value)
    text = str(value).strip()
    if not text:
        return 0
    try:
        return _normalize_millis(float(text))
    except ValueError:
        pass
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_BEIJING_TZ)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _parse_iso_seconds(value):
    text = str(value or "").strip()
    if not text:
        return 0.0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_BEIJING_TZ)
        return dt.timestamp()
    except Exception:
        return 0.0


def _jwt_expiry_ms(token):
    claims = _jwt_payload(token)
    if not claims:
        return 0
    return _parse_ts_millis(claims.get("exp"))


def _jwt_user_id(token):
    claims = _jwt_payload(token)
    if not claims:
        return ""
    for key in ("uid", "user_id", "userId", "id", "sub"):
        val = str(claims.get(key) or "").strip()
        if val:
            return val
    return ""


def _is_iam_token(token):
    claims = _jwt_payload(token)
    if not claims:
        return False
    iss = str(claims.get("iss") or "").strip().lower()
    return iss.endswith("/iam")


def _has_valid_refresh_token(access, refresh):
    rt = _strip_bearer(refresh)
    if not rt or _is_iam_token(access):
        return False
    at = _strip_bearer(access)
    return (not at) or (rt != at)


def _fmt_duration(seconds):
    seconds = int(max(0, seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, _ = divmod(rest, 60)
    if hours:
        return "%dh%dm" % (hours, minutes)
    return "%dm" % minutes


def _mask_token(token):
    t = str(token or "")
    if len(t) <= 12:
        return "***" if t else ""
    return t[:6] + "…" + t[-4:]


def _norm_version(value):
    v = str(value or "").strip()
    if not v:
        return DEFAULT_CLIENT_VERSION
    return v if v.startswith("v") else ("v" + v)


def _client_headers(config=None):
    ver = _norm_version((config or {}).get("client_version"))
    return {
        "x-client-name": CLIENT_NAME,
        "x-client-platform": CLIENT_PLATFORM,
        "x-client-version": ver,
        "x-client-channel": CLIENT_CHANNEL,
    }


# ---------------------------------------------------------------------------
# 配置读写
# ---------------------------------------------------------------------------

def _clean_dirs(raw):
    if isinstance(raw, str):
        items = [s.strip() for s in re.split(r"[\r\n,;]+", raw)]
    elif isinstance(raw, (list, tuple)):
        items = [str(s or "").strip() for s in raw]
    else:
        return []
    out = []
    for item in items:
        if item and item not in out:
            out.append(item)
        if len(out) >= 32:
            break
    return out


def _normalize_config(raw, accounts_dir):
    if not isinstance(raw, dict):
        raw = {}
    min_out = raw.get("min_output_tokens", DEFAULTS["min_output_tokens"])
    try:
        min_out_i = int(min_out)
    except (TypeError, ValueError):
        min_out_i = DEFAULTS["min_output_tokens"]
    if min_out_i > 131072:
        min_out_i = 131072
    if min_out_i < -1:
        min_out_i = -1
    return {
        "enabled": raw.get("enabled") is True,
        "timeout_seconds": _positive_float(
            raw.get("timeout_seconds"), DEFAULTS["timeout_seconds"], 1.0, 600.0),
        "stream_timeout_seconds": _positive_float(
            raw.get("stream_timeout_seconds"),
            DEFAULTS["stream_timeout_seconds"], 1.0, 3600.0),
        "image_timeout_seconds": _positive_float(
            raw.get("image_timeout_seconds"),
            DEFAULTS["image_timeout_seconds"], 5.0, 1200.0),
        "models_ttl_seconds": _positive_float(
            raw.get("models_ttl_seconds"),
            DEFAULTS["models_ttl_seconds"], 60.0, 86400.0),
        "max_concurrent": _positive_int(
            raw.get("max_concurrent"), DEFAULTS["max_concurrent"], 1, 10),
        "busy_wait_seconds": _positive_float(
            raw.get("busy_wait_seconds"),
            DEFAULTS["busy_wait_seconds"], 0.0, 120.0),
        "client_version": _norm_version(raw.get("client_version")),
        "min_output_tokens": min_out_i,
        "strip_temperature": raw.get("strip_temperature", True) is not False,
        "include_upstream_hidden": raw.get("include_upstream_hidden", True) is not False,
        "images_enabled": raw.get("images_enabled", True) is not False,
        "credits_auto_claim": raw.get("credits_auto_claim", True) is not False,
        "callback_base": str(raw.get("callback_base") or "").strip()[:300],
        "client_dirs": _clean_dirs(raw.get("client_dirs")),
        "soft_cooldown_seconds": _positive_float(
            raw.get("soft_cooldown_seconds"),
            DEFAULTS["soft_cooldown_seconds"], 0.0, 3600.0),
        "soft_cooldown_max_seconds": _positive_float(
            raw.get("soft_cooldown_max_seconds"),
            DEFAULTS["soft_cooldown_max_seconds"], 0.0, 86400.0),
        "err_cooldown_seconds": _positive_float(
            raw.get("err_cooldown_seconds"),
            DEFAULTS["err_cooldown_seconds"], 0.0, 86400.0),
        "err_threshold": _positive_int(
            raw.get("err_threshold"), DEFAULTS["err_threshold"], 1, 100),
        "credit_cooldown_seconds": _positive_float(
            raw.get("credit_cooldown_seconds"),
            DEFAULTS["credit_cooldown_seconds"], 0.0, 86400.0),
        "auth_cooldown_seconds": _positive_float(
            raw.get("auth_cooldown_seconds"),
            DEFAULTS["auth_cooldown_seconds"], 0.0, 3600.0),
        "auth_cooldown_max_seconds": _positive_float(
            raw.get("auth_cooldown_max_seconds"),
            DEFAULTS["auth_cooldown_max_seconds"], 0.0, 86400.0),
        "refresh_skew_seconds": _positive_float(
            raw.get("refresh_skew_seconds"),
            DEFAULTS["refresh_skew_seconds"], 60.0, 172800.0),
        "accounts_dir": accounts_dir,
    }


def load_config(accounts_dir):
    raw = wb_settings.load(accounts_dir).get("raccoon")
    return _normalize_config(raw, accounts_dir)


def save_config(accounts_dir, patch):
    if not isinstance(patch, dict):
        raise ValueError("raccoon settings must be an object")
    with _LOCK:
        current = load_config(accounts_dir)
        merged = dict(current)
        for key in DEFAULTS:
            if key in patch:
                merged[key] = patch[key]
        cleaned = _normalize_config(merged, accounts_dir)
        data = wb_settings.load(accounts_dir)
        data["raccoon"] = {k: cleaned[k] for k in DEFAULTS}
        wb_settings.save(accounts_dir, data)
        return load_config(accounts_dir)


def configured(accounts_dir):
    return load_config(accounts_dir)["enabled"]


def configured_config(config):
    return bool(config and config.get("enabled"))


def masked_config(accounts_dir):
    cfg = load_config(accounts_dir)
    pool = pool_for(accounts_dir, trigger_auto=False)
    out = {k: v for k, v in cfg.items() if k != "accounts_dir"}
    out["configured"] = bool(cfg["enabled"])
    out["accounts"] = len(pool.accounts) if pool else 0
    out["healthy"] = pool.stats()["healthy"] if pool else 0
    return out


# ---------------------------------------------------------------------------
# 账号文件读写与凭据规整
# ---------------------------------------------------------------------------

def accounts_path(accounts_dir):
    return os.path.join(accounts_dir, "raccoon")


def _safe_uid_filename(uid):
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(uid or "").strip()).strip("._")
    return "%s.json" % (safe or "unknown")


def _atomic_write(path, payload):
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    tmp = "%s.tmp.%d.%s" % (path, os.getpid(), secrets.token_hex(4))
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _pick_first_text(payload, keys):
    if not isinstance(payload, dict):
        return ""
    sources = [payload]
    for sub_key in ("auth", "data", "account"):
        sub = payload.get(sub_key)
        if isinstance(sub, dict):
            sources.append(sub)
    for key in keys:
        for src in sources:
            val = src.get(key)
            if isinstance(val, bool):
                continue
            if val is not None:
                text = str(val).strip()
                if text:
                    return text
    return ""


def _sanitize_auth_doc(data):
    if not isinstance(data, dict):
        return None
    access = _strip_bearer(_pick_first_text(
        data, ("access_token", "accessToken", "token", "auth_token", "accessTokenValue")))
    refresh = _strip_bearer(_pick_first_text(
        data, ("refresh_token", "refreshToken", "refresh")))
    if not access and not refresh:
        return None
    if len(access) > MAX_TOKEN_LENGTH or len(refresh) > MAX_TOKEN_LENGTH:
        return None
    if not _has_valid_refresh_token(access, refresh):
        refresh = ""
    uid = _pick_first_text(data, ("uid", "user_id", "userId", "id"))
    if not uid and access:
        uid = _jwt_user_id(access)
    if not uid:
        return None
    nickname = _pick_first_text(data, ("nickname", "name", "office_org_name")) or uid
    expires_at = _parse_ts_millis(data.get("expires_at") or data.get("expiresAt"))
    if not expires_at and access:
        expires_at = _jwt_expiry_ms(access)
    doc = dict(data)
    doc["uid"] = uid
    doc["nickname"] = nickname
    doc["access_token"] = access
    if refresh:
        doc["refresh_token"] = refresh
    else:
        doc.pop("refresh_token", None)
    doc.pop("refreshToken", None)
    doc.pop("accessToken", None)
    if expires_at:
        doc["expires_at"] = expires_at
    return doc


def load_auths(accounts_dir):
    folder = accounts_path(accounts_dir)
    out = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    seen = {}
    for name in names:
        if not name.endswith(".json") or name == "state.json" or ".tmp." in name:
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception:
            continue
        doc = _sanitize_auth_doc(raw)
        if not doc:
            continue
        doc["_path"] = path
        uid = doc["uid"]
        if uid in seen:
            continue
        seen[uid] = len(out)
        out.append(doc)
    return out


def save_auth(accounts_dir, auth):
    doc = _sanitize_auth_doc(auth)
    if doc is None:
        doc = dict(auth)
    uid = doc.get("uid") or "unknown"
    target = os.path.join(accounts_path(accounts_dir), _safe_uid_filename(uid))
    old_path = auth.get("_path")
    doc.pop("_path", None)
    _atomic_write(target, doc)
    if old_path and os.path.abspath(old_path) != os.path.abspath(target):
        try:
            os.remove(old_path)
        except OSError:
            pass
    doc["_path"] = target
    return doc


def delete_auth(accounts_dir, uid, path=None):
    removed = False
    for candidate in (path, os.path.join(accounts_path(accounts_dir), _safe_uid_filename(uid))):
        if not candidate:
            continue
        try:
            os.remove(candidate)
            removed = True
        except FileNotFoundError:
            pass
    return removed


# ---------------------------------------------------------------------------
# 账号与账号池
# ---------------------------------------------------------------------------

class RaccoonAccount(object):
    """一个商汤小浣熊账号。"""

    realm = "raccoon"
    product = "raccoon"
    chat_path = EP_CHAT

    def __init__(self, auth, pool):
        self.auth = dict(auth)
        self.pool = pool
        self.uid = str(auth.get("uid") or "")
        self.name = self.uid
        self.nickname = str(auth.get("nickname") or self.uid)
        self.email = str(auth.get("email") or "")
        self.proxy_slot = str(auth.get("proxySlot") or auth.get("proxy_slot") or "").strip()
        self.proxy = ""
        self.disabled = False
        self.disabled_reason = ""
        self.manual_disabled = False
        self.needs_relogin = False
        self.auth_err_count = 0
        self.cool_until = 0.0
        self.err_count = 0
        self.last_error = ""
        self.active_concurrent = 0
        self.max_concurrent = pool.config.get("max_concurrent", 2)
        self.last_used = 0.0
        self.rate_err_count = 0
        self.recent_requests = []
        self.recent_429s = []
        self.model_cool_until = {}
        self.models = []
        self.model_unusable = {}
        self.models_fetched_at = 0.0
        self.checkin = None
        self.note = ""
        self.group = ""
        self.weight = 1
        self.reserve_credits = None
        self.disabled_models = []
        self.tasks_enabled = True
        self.info = None
        self.info_fetched_at = 0.0
        self._lock = threading.RLock()
        self._refresh_lock = threading.RLock()
        self._models_lock = threading.RLock()
        self._info_lock = threading.RLock()

    def chat_base_url(self):
        return LLM_BASE

    def access_token(self):
        with self._lock:
            return _strip_bearer(self.auth.get("access_token") or "")

    def refresh_token_value(self):
        with self._lock:
            return _strip_bearer(self.auth.get("refresh_token") or "")

    def is_iam(self):
        return _is_iam_token(self.access_token())

    def session_capped(self):
        with self._lock:
            return bool(self.auth.get("session_capped"))

    def can_refresh(self):
        with self._lock:
            if self.auth.get("session_capped"):
                return False
            at = _strip_bearer(self.auth.get("access_token") or "")
            rt = _strip_bearer(self.auth.get("refresh_token") or "")
            return _has_valid_refresh_token(at, rt)

    def expires_at(self):
        with self._lock:
            ms = _parse_ts_millis(self.auth.get("expires_at"))
            if not ms:
                at = self.auth.get("access_token") or ""
                if at:
                    ms = _jwt_expiry_ms(at)
            return ms / 1000.0 if ms > 0 else 0.0

    def token_remaining(self):
        exp = self.expires_at()
        if not exp:
            return 0.0
        return max(0.0, exp - time.time())

    def expired(self):
        exp = self.expires_at()
        return bool(exp and exp <= time.time())

    def expiring_soon(self, skew=REFRESH_SKEW):
        exp = self.expires_at()
        return bool(exp and (exp - time.time()) <= float(skew))

    def needs_refresh(self, skew=REFRESH_SKEW):
        with self._lock:
            if self.auth.get("session_capped"):
                return False
            if not self.can_refresh():
                return False
            exp = self.expires_at()
            if not exp:
                return False
            return (time.time() + float(skew)) >= exp

    def update_tokens(self, access, refresh="", expires_at_ms=0, uid="", nickname=""):
        with self._lock:
            if access:
                self.auth["access_token"] = _strip_bearer(access)
            if refresh and _has_valid_refresh_token(self.auth.get("access_token"), refresh):
                self.auth["refresh_token"] = _strip_bearer(refresh)
            elif _is_iam_token(self.auth.get("access_token")):
                self.auth.pop("refresh_token", None)
            if expires_at_ms and expires_at_ms > 0:
                self.auth["expires_at"] = _normalize_millis(expires_at_ms)
            else:
                exp = _jwt_expiry_ms(self.auth.get("access_token"))
                if exp > 0:
                    self.auth["expires_at"] = exp
            if uid and str(uid).strip():
                self.uid = str(uid).strip()
                self.name = self.uid
                self.auth["uid"] = self.uid
            if nickname and str(nickname).strip():
                self.nickname = str(nickname).strip()
                self.auth["nickname"] = self.nickname
            exp_ms = _parse_ts_millis(self.auth.get("expires_at"))
            if self.auth.get("session_capped") and exp_ms > int((time.time() + SESSION_CAP_RECOVER) * 1000):
                self.auth["session_capped"] = False
            self.auth["updated_at"] = int(time.time())
            self.auth = save_auth(self.pool.accounts_dir, self.auth)
            self.needs_relogin = False
            self.auth_err_count = 0
            if not self.manual_disabled:
                self.disabled = False
                self.disabled_reason = ""
                self.last_error = ""

    def mark_session_capped(self):
        with self._lock:
            self.auth["session_capped"] = True
            self.auth = save_auth(self.pool.accounts_dir, self.auth)
            self.needs_relogin = True
            self.last_error = "会话已达 30 天上限，需重新登录或同步官方客户端"

    def reserve_hit(self):
        with self._lock:
            rc = self.reserve_credits
        if rc is None or rc <= 0:
            return False
        avail = self.available_credits()
        if avail is None:
            return False
        return avail <= rc

    def healthy(self, now=None):
        now = time.time() if now is None else now
        if self.reserve_hit():
            return False
        return ((not self.disabled) and (not self.needs_relogin)
                and now >= self.cool_until)

    def checked_in_today(self, now=None):
        today = _beijing_today(now)
        entry = self.checkin if isinstance(self.checkin, dict) else {}
        if entry.get("ok") and str(entry.get("checked_at") or "").startswith(today):
            return True
        with self._lock:
            return str(self.auth.get("checked_in") or "") == today

    def has_model(self, model):
        mid = str(model or "").strip().lower()
        if not mid:
            return True
        if not self.models:
            return True
        return any(str(m.get("id") or "").lower() == mid for m in self.models)

    def model_usable(self, model, now=None):
        mid = str(model or "").strip().lower()
        if not mid:
            return True
        now = time.time() if now is None else now
        with self._lock:
            if mid in self.disabled_models:
                return False
            until = self.model_cool_until.get(mid)
            if until is not None:
                if now < float(until):
                    return False
                self.model_cool_until.pop(mid, None)
        entry = self.model_unusable.get(mid)
        if not entry:
            return True
        ttl = float(self.pool.config.get("model_unusable_ttl_seconds", 1800.0))
        return (now - float(entry[1])) >= ttl

    def record_request(self, now=None):
        now = time.time() if now is None else float(now)
        cutoff = now - RATE_WINDOW_SECONDS
        with self._lock:
            self.recent_requests = [ts for ts in self.recent_requests if ts >= cutoff]
            self.recent_requests.append(now)

    def recent_request_count(self, now=None):
        now = time.time() if now is None else float(now)
        cutoff = now - RATE_WINDOW_SECONDS
        with self._lock:
            self.recent_requests = [ts for ts in self.recent_requests if ts >= cutoff]
            return len(self.recent_requests)

    def record_429(self, now=None):
        now = time.time() if now is None else float(now)
        cutoff = now - RATE_PENALTY_WINDOW
        with self._lock:
            self.recent_429s = [ts for ts in self.recent_429s if ts >= cutoff]
            self.recent_429s.append(now)

    def recent_429_count(self, now=None):
        now = time.time() if now is None else float(now)
        cutoff = now - RATE_PENALTY_WINDOW
        with self._lock:
            self.recent_429s = [ts for ts in self.recent_429s if ts >= cutoff]
            return len(self.recent_429s)

    def available_credits(self):
        with self._lock:
            raw = self.auth.get("credit")
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def set_model_cooldown(self, model, delay, now=None):
        mid = str(model or "").strip().lower()
        if not mid or delay <= 0:
            return
        now = time.time() if now is None else float(now)
        with self._lock:
            self.model_cool_until[mid] = max(
                float(self.model_cool_until.get(mid, 0.0)), now + float(delay))

    def clear_model_cooldown(self, model=None):
        with self._lock:
            if model:
                self.model_cool_until.pop(str(model).strip().lower(), None)
            else:
                self.model_cool_until.clear()

    def active_model_cooldowns(self, now=None):
        now = time.time() if now is None else float(now)
        out = {}
        with self._lock:
            expired = []
            for mid, until in self.model_cool_until.items():
                if now < float(until):
                    out[mid] = max(1, int(round(float(until) - now)))
                else:
                    expired.append(mid)
            for mid in expired:
                self.model_cool_until.pop(mid, None)
        return out

    def mark_model_unusable(self, model, reason):
        mid = str(model or "").strip().lower()
        if mid:
            self.model_unusable[mid] = (str(reason or "")[:160], time.time())

    def mark_model_usable(self, model):
        mid = str(model or "").strip().lower()
        if mid:
            self.model_unusable.pop(mid, None)

    def view(self):
        now = time.time()
        cooling = (not self.disabled) and now < self.cool_until
        reason = self.disabled_reason or self.last_error
        with self._lock:
            auth_copy = dict(self.auth)
        credit_val = auth_copy.get("credit")
        credits = None
        if credit_val is not None:
            try:
                remain_val = float(credit_val)
            except (TypeError, ValueError):
                remain_val = None
            if remain_val is not None:
                credits = {
                    "remain": remain_val,
                    "daily": float(auth_copy.get("credit_daily") or 0),
                    "monthly": float(auth_copy.get("credit_monthly") or 0),
                    "reward": float(auth_copy.get("credit_reward") or 0),
                    "topup": float(auth_copy.get("credit_topup") or 0),
                    "expiring": float(auth_copy.get("credit_expire_points") or 0),
                    "expire_at": int(auth_copy.get("credit_expire") or 0),
                    "unit": "积分",
                }
        exp_ts = self.expires_at()
        return {
            "name": self.name,
            "uid": self.uid,
            "nickname": self.nickname,
            "user_name": self.nickname,
            "email": self.email,
            "credits": credits,
            "checkin": self.checkin,
            "disabled": self.disabled,
            "needs_relogin": bool(self.needs_relogin),
            "session_capped": bool(auth_copy.get("session_capped")),
            "can_refresh": self.can_refresh(),
            "is_iam": self.is_iam(),
            "device_bound": str(auth_copy.get("device_bound") or ""),
            "client_device_id": str(auth_copy.get("client_device_id") or ""),
            "cooling": cooling,
            "until": (wb_time.strftime("%Y-%m-%dT%H:%M:%S", wb_time.localtime(self.cool_until))
                      if cooling else ""),
            "err_count": self.err_count,
            "rate_err_count": self.rate_err_count,
            "rpm_1m": self.recent_request_count(now),
            "recent_429": self.recent_429_count(now),
            "model_cooldowns": self.active_model_cooldowns(now),
            "reason": reason,
            "last_error": self.last_error,
            "active_concurrent": self.active_concurrent,
            "max_concurrent": self.max_concurrent,
            "token_remaining": _fmt_duration(self.token_remaining()) if exp_ts else "",
            "expires_at": (wb_time.strftime("%Y-%m-%dT%H:%M:%S", wb_time.localtime(exp_ts))
                           if exp_ts else ""),
            "models": len(self.models),
            "proxy_slot": self.proxy_slot,
            "proxy": self.proxy,
            "note": self.note,
            "group": self.group,
            "weight": int(self.weight or 1),
            "reserve_credits": self.reserve_credits,
            "reserve_hit": self.reserve_hit(),
            "disabled_models": list(self.disabled_models),
            "tasks_enabled": bool(self.tasks_enabled),
        }


class RaccoonPool(object):
    def __init__(self, accounts_dir, config):
        self.accounts_dir = accounts_dir
        self.folder = accounts_path(accounts_dir)
        self.state_file = os.path.join(self.folder, "state.json")
        self.config = dict(config)
        self.accounts = []
        self._lock = threading.RLock()
        self._release_cond = threading.Condition()
        self._affinity = {}
        self.load()

    def load(self):
        auths = load_auths(self.accounts_dir)
        state = self._load_state()
        accounts = []
        for auth in auths:
            acct = RaccoonAccount(auth, self)
            entry = state.get(acct.uid) or {}
            acct.err_count = int(entry.get("err_count") or 0)
            acct.cool_until = float(entry.get("cool_until") or 0)
            acct.disabled = bool(entry.get("disabled"))
            acct.disabled_reason = str(entry.get("reason") or "")
            acct.last_error = str(entry.get("last_error") or "")
            acct.manual_disabled = entry.get("manual_disabled") is True
            acct.needs_relogin = bool(entry.get("needs_relogin")) or bool(acct.auth.get("session_capped"))
            acct.auth_err_count = int(entry.get("auth_err_count") or 0)
            acct.note = str(entry.get("note") or "")[:200]
            acct.group = str(entry.get("group") or "").strip()[:40]
            try:
                w = int(entry.get("weight") or 1)
            except (TypeError, ValueError):
                w = 1
            acct.weight = max(1, min(100, w))
            raw_rc = entry.get("reserve_credits")
            if raw_rc is None or raw_rc == "":
                acct.reserve_credits = None
            else:
                try:
                    acct.reserve_credits = max(0.0, float(raw_rc))
                except (TypeError, ValueError):
                    acct.reserve_credits = None
            raw_dm = entry.get("disabled_models")
            acct.disabled_models = sorted({
                str(m).strip().lower() for m in (raw_dm or []) if str(m).strip()
            }) if isinstance(raw_dm, list) else []
            acct.tasks_enabled = bool(entry.get("tasks_enabled", True))
            if isinstance(entry.get("checkin"), dict):
                acct.checkin = entry["checkin"]
            accounts.append(acct)
        with self._lock:
            self.accounts = accounts
        self.apply_proxy_slots()

    def _load_state(self):
        try:
            with open(self.state_file, encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception:
            return {}
        if isinstance(raw, dict) and isinstance(raw.get("accounts"), list):
            raw = raw["accounts"]
        out = {}
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and item.get("name"):
                    out[str(item["name"])] = item
        return out

    def save_state(self):
        items = []
        with self._lock:
            accounts = list(self.accounts)
        for acct in accounts:
            items.append({
                "name": acct.uid,
                "err_count": acct.err_count,
                "cool_until": acct.cool_until,
                "disabled": acct.disabled,
                "manual_disabled": bool(acct.manual_disabled),
                "needs_relogin": bool(acct.needs_relogin),
                "auth_err_count": acct.auth_err_count,
                "reason": acct.disabled_reason,
                "last_error": acct.last_error,
                "checkin": acct.checkin,
                "note": acct.note,
                "group": acct.group,
                "weight": int(acct.weight or 1),
                "reserve_credits": acct.reserve_credits,
                "disabled_models": list(acct.disabled_models),
                "tasks_enabled": bool(acct.tasks_enabled),
            })
        try:
            _atomic_write(self.state_file, items)
        except Exception:
            pass

    def get(self, uid):
        with self._lock:
            for acct in self.accounts:
                if acct.uid == uid or acct.name == uid:
                    return acct
        return None

    def list(self):
        with self._lock:
            accounts = list(self.accounts)
        return [acct.view() for acct in sorted(accounts, key=lambda a: a.uid)]

    def apply_proxy_slots(self, slots=None):
        if slots is None:
            slots = wb_settings.proxy_slots(self.accounts_dir)
        by_id = {entry["id"]: entry for entry in slots if entry.get("enabled")}
        with self._lock:
            for acct in self.accounts:
                slot = by_id.get(acct.proxy_slot)
                acct.proxy = slot["url"] if slot else ""

    def stats(self):
        now = time.time()
        total = healthy = disabled = cooling = relogin = 0
        with self._lock:
            accounts = list(self.accounts)
        for acct in accounts:
            total += 1
            if acct.disabled:
                disabled += 1
            elif acct.needs_relogin:
                relogin += 1
            elif now < acct.cool_until:
                cooling += 1
            else:
                healthy += 1
        return {
            "total": total,
            "healthy": healthy,
            "disabled": disabled,
            "cooling": cooling,
            "needs_relogin": relogin,
        }

    def add(self, auth):
        doc = _sanitize_auth_doc(auth)
        if doc is None:
            raise RaccoonBadRequest("凭证缺少有效的 access_token 或 uid")
        with self._lock:
            existing = self.get(doc["uid"])
            if existing is not None:
                merged = dict(existing.auth)
                merged.pop("_path", None)
                # 导入 IAM 桌面票时保留已有账号的 refresh_token，不降级
                old_rt = _strip_bearer(merged.get("refresh_token") or "")
                new_rt = _strip_bearer(doc.get("refresh_token") or "")
                for k, v in doc.items():
                    if k != "_path":
                        merged[k] = v
                if not new_rt and old_rt and not _is_iam_token(merged.get("access_token")):
                    merged["refresh_token"] = old_rt
                if not merged.get("proxySlot") and existing.proxy_slot:
                    merged["proxySlot"] = existing.proxy_slot
                merged["session_capped"] = False
                saved = save_auth(self.accounts_dir, merged)
                existing.auth = saved
                existing.nickname = saved.get("nickname") or existing.uid
                existing.email = str(saved.get("email") or existing.email)
                existing.proxy_slot = str(saved.get("proxySlot") or "").strip()
                existing.needs_relogin = False
                existing.auth_err_count = 0
                if not existing.manual_disabled:
                    existing.disabled = False
                    existing.disabled_reason = ""
                    existing.last_error = ""
                    existing.err_count = 0
                    existing.cool_until = 0.0
                existing.models_fetched_at = 0.0
                self.save_state()
                self.apply_proxy_slots()
                return existing
            if not doc.get("imported_at"):
                doc["imported_at"] = _beijing_iso()
            saved = save_auth(self.accounts_dir, doc)
            acct = RaccoonAccount(saved, self)
            self.accounts.append(acct)
        self.save_state()
        self.apply_proxy_slots()
        return acct

    def remove(self, uid):
        acct = self.get(uid)
        if acct is None:
            return False
        path = acct.auth.get("_path")
        with self._lock:
            self.accounts = [a for a in self.accounts if a.uid != uid]
        delete_auth(self.accounts_dir, uid, path=path)
        self.save_state()
        return True

    def enable(self, uid):
        acct = self.get(uid)
        if acct is None:
            return False
        acct.disabled = False
        acct.disabled_reason = ""
        acct.manual_disabled = False
        acct.needs_relogin = False
        acct.auth_err_count = 0
        acct.last_error = ""
        acct.err_count = 0
        acct.cool_until = 0.0
        self.save_state()
        return True

    def disable(self, uid, reason="manual disable"):
        acct = self.get(uid)
        if acct is None:
            return False
        acct.disabled = True
        acct.disabled_reason = reason
        acct.manual_disabled = True
        acct.last_error = reason
        self.save_state()
        return True

    def clear_cooldown(self, uid):
        acct = self.get(uid)
        if acct is None:
            return False
        acct.cool_until = 0.0
        acct.err_count = 0
        acct.auth_err_count = 0
        acct.rate_err_count = 0
        acct.last_error = ""
        with acct._lock:
            acct.recent_429s = []
        acct.clear_model_cooldown()
        self.save_state()
        return True

    def set_note(self, uid, note):
        acct = self.get(uid)
        if acct is None:
            return False
        acct.note = str(note or "").strip()[:200]
        self.save_state()
        return True

    def set_group(self, uid, group):
        acct = self.get(uid)
        if acct is None:
            return False
        acct.group = str(group or "").strip()[:40]
        self.save_state()
        return True

    def set_weight(self, uid, weight):
        acct = self.get(uid)
        if acct is None:
            return False
        if isinstance(weight, bool):
            raise RaccoonBadRequest("weight must be an integer")
        try:
            val = int(weight)
        except (TypeError, ValueError):
            raise RaccoonBadRequest("weight must be an integer")
        acct.weight = max(1, min(100, val))
        self.save_state()
        return True

    def set_reserve_credits(self, uid, value):
        acct = self.get(uid)
        if acct is None:
            return False
        if value is None or str(value).strip() == "":
            acct.reserve_credits = None
        else:
            if isinstance(value, bool):
                raise RaccoonBadRequest("reserve_credits must be a number")
            try:
                num = float(value)
            except (TypeError, ValueError):
                raise RaccoonBadRequest("reserve_credits must be a number")
            if num < 0:
                raise RaccoonBadRequest("reserve_credits cannot be negative")
            acct.reserve_credits = round(num, 2)
        self.save_state()
        return True

    def set_disabled_models(self, uid, models):
        acct = self.get(uid)
        if acct is None:
            return False
        if models is None:
            clean = []
        elif isinstance(models, list):
            clean = sorted({str(m).strip().lower() for m in models if str(m).strip()})
        else:
            raise RaccoonBadRequest("models must be a list")
        acct.disabled_models = clean
        self.save_state()
        return True

    def set_tasks_enabled(self, uid, enabled):
        acct = self.get(uid)
        if acct is None:
            return False
        acct.tasks_enabled = bool(enabled)
        self.save_state()
        return True

    def bind_session(self, session_key, uid):
        if not session_key or not uid:
            return
        with self._lock:
            self._affinity[session_key] = uid
            if len(self._affinity) > 4096:
                for k in list(self._affinity)[:1024]:
                    self._affinity.pop(k, None)

    def pick(self, model="", session_key=None, exclude=None, allowed_accounts=None):
        exclude = set(exclude or ())
        now = time.time()
        with self._lock:
            accounts = list(self.accounts)
            sticky_uid = self._affinity.get(session_key) if session_key else None
        if sticky_uid and sticky_uid not in exclude and (
                allowed_accounts is None or sticky_uid in allowed_accounts):
            acct = self.get(sticky_uid)
            if (acct and acct.healthy(now) and acct.has_model(model)
                    and acct.model_usable(model, now)
                    and acct.active_concurrent < acct.max_concurrent):
                return acct
        candidates = [
            a for a in accounts
            if a.uid not in exclude
            and (allowed_accounts is None or a.uid in allowed_accounts)
            and a.healthy(now)
            and a.active_concurrent < a.max_concurrent
            and a.model_usable(model, now)
        ]
        capable = [a for a in candidates if a.has_model(model)]
        pool = capable or candidates
        if not pool:
            return None
        known_credits = [
            c for c in (a.available_credits() for a in pool)
            if c is not None and c > 0.0
        ]
        avg_credit = (sum(known_credits) / float(len(known_credits))) if known_credits else 0.0

        def _dispatch_key(a):
            active_ratio = a.active_concurrent / float(max(1, a.max_concurrent))
            cred = a.available_credits()
            zero_credit = 1 if (cred is not None and cred <= 0.0) else 0
            r429 = a.recent_429_count(now)
            rpm = a.recent_request_count(now)
            if cred is not None and cred > 0.0 and avg_credit > 0.0:
                credit_factor = max(0.5, min(2.0, cred / avg_credit))
            else:
                credit_factor = 1.0
            eff_weight = credit_factor * max(1, int(a.weight or 1))
            weighted_rpm = round((rpm + 1.0) / eff_weight, 4)
            return (active_ratio, zero_credit, r429, weighted_rpm, a.last_used or 0.0, a.uid)

        pool.sort(key=_dispatch_key)
        return pool[0]

    def acquire(self, acct):
        with acct._lock:
            if acct.active_concurrent >= acct.max_concurrent:
                return False
            acct.active_concurrent += 1
            now = time.time()
            acct.last_used = now
            acct.record_request(now)
            return True

    def release(self, acct):
        released = False
        with acct._lock:
            if acct.active_concurrent > 0:
                acct.active_concurrent -= 1
                released = True
        if released:
            with self._release_cond:
                self._release_cond.notify_all()

    def wait_for_slot(self, timeout):
        with self._release_cond:
            return self._release_cond.wait(max(0.0, float(timeout)))

    def busy_accounts(self, exclude=None, allowed_accounts=None):
        exclude = set(exclude or ())
        now = time.time()
        with self._lock:
            accounts = list(self.accounts)
        return [
            a for a in accounts
            if a.uid not in exclude
            and (allowed_accounts is None or a.uid in allowed_accounts)
            and a.healthy(now)
            and a.active_concurrent >= a.max_concurrent
        ]

    def note_success(self, acct, model=""):
        changed = False
        if (acct.err_count or acct.cool_until or acct.last_error
                or acct.auth_err_count or acct.rate_err_count):
            acct.err_count = 0
            acct.auth_err_count = 0
            acct.rate_err_count = 0
            acct.cool_until = 0.0
            acct.last_error = ""
            changed = True
        if model:
            acct.clear_model_cooldown(model)
        if changed:
            self.save_state()

    def note_auth_failure(self, acct, message):
        text = str(message or "")[:200]
        if not (acct.needs_relogin and acct.last_error):
            acct.last_error = text
        if not acct.needs_relogin:
            acct.auth_err_count = min(acct.auth_err_count + 1, AUTH_ERR_CAP)
            base = float(self.config.get("auth_cooldown_seconds", AUTH_COOLDOWN))
            cap = float(self.config.get("auth_cooldown_max_seconds", AUTH_COOLDOWN_MAX))
            delay = min(cap, base * (2 ** (acct.auth_err_count - 1)))
            if delay > 0:
                acct.cool_until = time.time() + delay
        self.save_state()

    def note_error(self, acct, message, soft=False, terminal=False, cooldown=None):
        acct.last_error = str(message or "")[:200]
        if terminal:
            acct.disabled = True
            acct.disabled_reason = acct.last_error
        elif soft:
            if cooldown is None:
                delay = float(self.config.get("soft_cooldown_seconds", SOFT_COOLDOWN))
            else:
                delay = max(0.0, float(cooldown))
            if delay > 0:
                acct.cool_until = time.time() + delay
        else:
            acct.err_count += 1
            threshold = int(self.config.get("err_threshold", ERR_THRESHOLD))
            if acct.err_count >= threshold:
                acct.err_count = 0
                delay = float(self.config.get("err_cooldown_seconds", ERR_COOLDOWN))
                if delay > 0:
                    acct.cool_until = time.time() + delay
        self.save_state()

    def note_rate_limit(self, acct, message, model=""):
        now = time.time()
        acct.last_error = str(message or "")[:200]
        acct.rate_err_count = min(acct.rate_err_count + 1, RATE_ERR_CAP)
        acct.record_429(now)
        base = float(self.config.get("soft_cooldown_seconds", SOFT_COOLDOWN))
        cap = max(base, float(self.config.get("soft_cooldown_max_seconds", SOFT_COOLDOWN_MAX)))
        delay = 0.0
        if base > 0.0:
            raw = min(cap, base * (2 ** (acct.rate_err_count - 1)))
            delay = min(cap, raw * random.uniform(0.85, 1.15))
        mid = str(model or "").strip().lower()
        if delay > 0.0:
            if mid and acct.rate_err_count == 1:
                acct.set_model_cooldown(mid, delay, now=now)
            else:
                acct.cool_until = max(acct.cool_until, now + delay)
                if mid:
                    acct.set_model_cooldown(mid, delay, now=now)
        self.save_state()
        return delay


def pool_for(accounts_dir, trigger_auto=True):
    key = os.path.abspath(str(accounts_dir or "."))
    cfg = load_config(accounts_dir)
    with _POOLS_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            pool = RaccoonPool(accounts_dir, cfg)
            _POOLS[key] = pool
        else:
            pool.config = cfg
            for acct in pool.accounts:
                acct.max_concurrent = cfg.get("max_concurrent", 5)
    if trigger_auto:
        _maybe_auto_checkin(pool)
    return pool


def invalidate_pool(accounts_dir=None):
    with _POOLS_LOCK:
        if accounts_dir is None:
            _POOLS.clear()
        else:
            _POOLS.pop(os.path.abspath(str(accounts_dir)), None)


# ---------------------------------------------------------------------------
# HTTP 底层与错误精准分类
# ---------------------------------------------------------------------------

_OPENER_CACHE = {}
_OPENER_LOCK = threading.Lock()
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _opener(proxy=""):
    proxy = str(proxy or "").strip()
    if not proxy:
        return _DIRECT_OPENER
    with _OPENER_LOCK:
        opener = _OPENER_CACHE.get(proxy)
        if opener is None:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
            _OPENER_CACHE[proxy] = opener
        return opener


def _quota_signal(lower):
    if "14018" in lower or "credits exhausted" in lower or "point_exhausted" in lower:
        return True
    if "insufficient" in lower:
        for word in ("point", "credit", "balance", "quota", "余额", "积分", "额度"):
            if word in lower:
                return True
    for a, b in (("积分", "不足"), ("积分", "耗尽"), ("额度", "不足"), ("额度", "耗尽"),
                 ("余额", "不足"), ("余额", "耗尽"), ("quota", "exceeded"), ("quota", "exhausted")):
        if a in lower and b in lower:
            return True
    return False


def _limiter_signal(lower):
    return ("limiter_request_error" in lower
            or "request exceed max time" in lower
            or "200103" in lower)


def _session_dead_signal(lower):
    for sig in ("unauthorized", "invalid token", "token expired", "token is expired",
                "token_expired", "authorization_verify_error", "invalid_grant",
                "登录态已失效", "凭证已失效", "请重新登录"):
        if sig in lower:
            return True
    return False


def _param_error_signal(lower):
    for sig in ("unexpected keyword argument", "unexpected keyword",
                "invalid parameter", "unsupported parameter",
                "extra fields not permitted", "invalid request body"):
        if sig in lower:
            return True
    return False


def _queue_unavailable(raw):
    flat = str(raw or "").replace("\\", "")
    return bool(re.search(r'"serviceAvailable"\s*:\s*false', flat, re.I))


def _classify_error(status, body_text):
    lower = str(body_text or "").lower()
    if status >= 400 and _param_error_signal(lower):
        return "client"
    if status in (401, 403):
        return "session_dead"
    if status == 429:
        return "plan_limit" if _quota_signal(lower) else "soft_rate"
    if status in (502, 504):
        return "gateway"
    if status in (408, 499):
        return "client"
    if status >= 500:
        return "server"
    if status == 404:
        return "not_found"
    if _queue_unavailable(body_text):
        return "busy"
    if _quota_signal(lower) or status == 402:
        return "plan_limit"
    if _limiter_signal(lower):
        return "soft_rate"
    if status >= 400:
        return "client"
    return "none"


def _classify_stream_text(raw):
    lower = str(raw or "").lower()
    if _queue_unavailable(raw):
        return "busy"
    if _quota_signal(lower):
        return "plan_limit"
    if (_limiter_signal(lower) or "rate limit" in lower
            or "too many" in lower or "429" in str(raw)):
        return "soft_rate"
    if _session_dead_signal(lower) or "401" in str(raw):
        return "session_dead"
    if "server" in lower or "500" in str(raw) or "502" in str(raw):
        return "server"
    return "none"


def _error_text(raw):
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    try:
        parsed = json.loads(text)
    except Exception:
        return text.strip()[:500]
    if isinstance(parsed, dict):
        for key in ("message", "msg", "detail", "error_description"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:500]
        err = parsed.get("error")
        if isinstance(err, dict):
            for key in ("message", "detail", "type"):
                val = err.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()[:500]
        elif isinstance(err, str) and err.strip():
            return err.strip()[:500]
        code = parsed.get("code")
        if code not in (None, "", 0, "0"):
            return "code=%s" % code
    return text.strip()[:500]


def _raise_classified(kind, status, message, code=None):
    if kind == "session_dead":
        raise RaccoonAuthError(message, status=status or 401, code=code)
    if kind == "client":
        raise RaccoonBadRequest(message, status=status or 400, code=code)
    if kind == "not_found":
        raise RaccoonNotFound(message, status=status or 404, code=code)
    if kind == "plan_limit":
        raise RaccoonUpstreamError(message, status=status or 429, code="CREDIT_EXHAUSTED")
    if kind == "soft_rate":
        raise RaccoonUpstreamError(message, status=429, code=code or "RATE_LIMIT")
    if kind == "busy":
        raise RaccoonBusy(message, status=429, code=code or "BUSY")
    if kind == "gateway":
        raise RaccoonServerError(message, status=status or 502, retryable=False)
    if kind == "server":
        raise RaccoonServerError(message, status=status or 502, retryable=True)
    raise RaccoonUpstreamError(message, status=status or 502, code=code)


def _http(method, url, headers=None, body=None, timeout=30.0, proxy=""):
    req_headers = dict(headers or {})
    req_headers.setdefault("User-Agent", USER_AGENT)
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with _opener(proxy).open(req, timeout=timeout) as resp:
            return resp.status, resp.read(ERROR_BODY_MAX * 8)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(ERROR_BODY_MAX)
        except Exception:
            raw = b""
        return exc.code, raw
    except (urllib.error.URLError, socket.timeout, TimeoutError,
            ConnectionError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise RaccoonUnavailable("连不上小浣熊：%s - 请检查本机网络或代理。" % reason)


def _json_http(method, url, headers=None, body_obj=None, timeout=30.0, proxy="", unwrap=True):
    raw_body = (json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
                if body_obj is not None else None)
    req_headers = dict(headers or {})
    if body_obj is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req_headers.setdefault("Accept", "application/json")
    status, raw = _http(method, url, req_headers, raw_body, timeout=timeout, proxy=proxy)
    text = raw.decode("utf-8", "replace")
    try:
        parsed = json.loads(text) if text.strip() else {}
    except Exception:
        parsed = None
    if status >= 400:
        msg = _error_text(raw)
        kind = _classify_error(status, text)
        code = parsed.get("code") if isinstance(parsed, dict) else None
        _raise_classified(kind, status, msg or ("HTTP %d" % status), code=code)
    if not isinstance(parsed, dict):
        raise RaccoonServerError("小浣熊返回了无法解析的响应：%s" % text[:200], status=502)
    if not unwrap:
        return parsed
    biz_code = parsed.get("code")
    if biz_code not in (None, "", 0, "0"):
        msg = str(parsed.get("message") or parsed.get("msg")
                  or ("小浣熊拒绝请求 (code=%s)" % biz_code))
        kind = _classify_stream_text(text)
        if kind == "none":
            kind = "client"
        _raise_classified(kind, 400 if kind == "client" else 502, msg, code=str(biz_code))
    data = parsed.get("data")
    return data if isinstance(data, dict) else parsed


def _auth_headers(acct, config=None):
    h = _client_headers(config)
    h["Accept"] = "application/json"
    token = acct.access_token() if isinstance(acct, RaccoonAccount) else _strip_bearer(acct)
    if token:
        h["Authorization"] = "Bearer " + token
    return h


# ---------------------------------------------------------------------------
# 单飞续期与 IAM 会话确认
# ---------------------------------------------------------------------------

def confirm_iam(token, config=None, proxy=""):
    tok = _strip_bearer(token)
    if not tok:
        raise RaccoonBadRequest("token 为空")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": "Bearer " + tok,
    }
    timeout = float((config or {}).get("timeout_seconds", 30.0))
    _json_http("POST", AUTH_BASE + EP_IAM_CONFIRM, headers=headers,
               body_obj={}, timeout=timeout, proxy=proxy, unwrap=True)
    return True


def _refresh_once(acct, cfg):
    rt = acct.refresh_token_value()
    if not rt:
        raise RaccoonAuthError("该账号没有 refresh_token，无法续期，请重新登录", status=401)
    timeout = float(cfg.get("timeout_seconds", 30.0))
    proxy = getattr(acct, "proxy", "")
    headers = _client_headers(cfg)
    headers["Accept"] = "application/json"
    headers["Content-Type"] = "application/json"
    status, raw = _http(
        "POST", AUTH_BASE + EP_REFRESH, headers=headers,
        body=json.dumps({"refresh_token": rt}).encode("utf-8"),
        timeout=timeout, proxy=proxy,
    )
    text = raw.decode("utf-8", "replace")
    if status in (401, 403):
        raise RaccoonAuthError(
            "小浣熊续期被拒（IAM 会话已到期或 refresh_token 失效）：%s" % _error_text(raw),
            status=401,
        )
    if status >= 400:
        kind = _classify_error(status, text)
        _raise_classified(kind, status, _error_text(raw) or ("HTTP %d" % status))
    try:
        envelope = json.loads(text)
    except Exception:
        raise RaccoonServerError("小浣熊续期返回非 JSON：%s" % text[:160], status=502)
    if not isinstance(envelope, dict):
        raise RaccoonServerError("小浣熊续期返回无效对象", status=502)
    code = envelope.get("code")
    if code not in (None, "", 0, "0"):
        raise RaccoonAuthError(
            str(envelope.get("message") or envelope.get("msg") or ("续期失败 code=%s" % code)),
            status=401, code=str(code),
        )
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else envelope
    access = _strip_bearer(_pick_first_text(data, ("access_token", "accessToken", "token")))
    if not access:
        raise RaccoonServerError("小浣熊续期响应缺少 access_token，旧凭证未覆盖", status=502)
    new_rt = _strip_bearer(_pick_first_text(data, ("refresh_token", "refreshToken")))
    uid = _pick_first_text(data, ("user_id", "uid", "userId"))
    if uid and acct.uid and not acct.uid.startswith("pu-") and uid != acct.uid and not uid.startswith("pu-"):
        raise RaccoonServerError("小浣熊续期返回了不同账号 (%s != %s)" % (uid, acct.uid), status=502)
    exp_ms = 0
    for key in ("expires_at", "expiresAt", "expire_time", "expireTime"):
        exp_ms = _parse_ts_millis(data.get(key))
        if exp_ms > 0:
            break
    if not exp_ms:
        exp_ms = _jwt_expiry_ms(access)
    return access, new_rt, exp_ms, uid


def _ensure_token(acct, cfg=None, force=False, failed_token=None):
    cfg = cfg or getattr(acct.pool, "config", DEFAULTS)
    if acct.session_capped():
        raise RaccoonAuthError("小浣熊会话已达 30 天上限，请重新登录", status=401)
    if failed_token and acct.access_token() != failed_token:
        return False
    if not acct.can_refresh():
        if force or acct.expired():
            raise RaccoonAuthError(
                "该账号为客户端 IAM 凭据或缺少 refresh_token，已过期，请重新导入/登录",
                status=401,
            )
        return False
    skew = float(cfg.get("refresh_skew_seconds", REFRESH_SKEW))
    if not force and not acct.needs_refresh(skew):
        return False
    rt = acct.refresh_token_value()
    flight_key = "%s|%s" % (acct.uid, rt)
    leader = False
    with _REFRESH_FLIGHTS_LOCK:
        flight = _REFRESH_FLIGHTS.get(flight_key)
        if flight is None:
            flight = {"event": threading.Event(), "result": None, "error": None}
            _REFRESH_FLIGHTS[flight_key] = flight
            leader = True
    if not leader:
        flight["event"].wait(timeout=45.0)
        if flight["error"] is not None:
            raise flight["error"]
        return True
    try:
        access, new_rt, exp_ms, uid = _refresh_once(acct, cfg)
        now_ms = int(time.time() * 1000)
        if exp_ms and (exp_ms - now_ms) < int(SESSION_CAP_WINDOW * 1000):
            acct.update_tokens(access, new_rt, exp_ms)
            acct.mark_session_capped()
            acct.pool.save_state()
            raise RaccoonAuthError(
                "小浣熊会话已到上限（IAM 会话约 30 天，续期不会延长），请重新登录",
                status=401,
            )
        acct.update_tokens(access, new_rt, exp_ms)
        acct.pool.save_state()
        flight["result"] = True
        return True
    except Exception as exc:
        flight["error"] = exc
        raise
    finally:
        flight["event"].set()
        with _REFRESH_FLIGHTS_LOCK:
            _REFRESH_FLIGHTS.pop(flight_key, None)


# ---------------------------------------------------------------------------
# 用户资料与可信设备绑定
# ---------------------------------------------------------------------------

def _is_iam_confirm_required(exc):
    text = str(exc or "").lower()
    code = str(getattr(exc, "code", "") or "")
    return (
        code == "200901"
        or "200901" in text
        or "iam_confirm" in text
        or "iam confirm" in text
    )


def get_user_info(token_or_acct, cfg=None):
    """查询 `/user_info`；若 IAM 票未确认（200901），自动 `/iam/confirm` 后重试一次。"""
    cfg = cfg or DEFAULTS
    is_acct = isinstance(token_or_acct, RaccoonAccount)
    token = token_or_acct.access_token() if is_acct else _strip_bearer(token_or_acct)
    proxy = getattr(token_or_acct, "proxy", "") if is_acct else ""
    timeout = float(cfg.get("timeout_seconds", 30.0))
    headers = _client_headers(cfg)
    headers["Accept"] = "application/json"
    headers["Authorization"] = "Bearer " + token

    def _call():
        return _json_http("GET", AUTH_BASE + EP_USER_INFO, headers=headers,
                          timeout=timeout, proxy=proxy, unwrap=True)

    try:
        data = _call()
    except RaccoonError as exc:
        if _is_iam_confirm_required(exc):
            confirm_iam(token, cfg, proxy=proxy)
            data = _call()
        else:
            raise
    uid = _pick_first_text(data, ("id", "user_id", "uid"))
    nickname = _pick_first_text(data, ("name", "nickname", "office_org_name"))
    org = _pick_first_text(data, ("office_org_name", "org_code"))
    td = data.get("trusted_device") if isinstance(data.get("trusted_device"), dict) else {}
    device_state = str(td.get("device_bind_state") or "").strip()
    device_bound = td.get("bound")
    if isinstance(device_bound, bool) and not device_state:
        device_state = "bound" if device_bound else "unbound"
    profile = {
        "uid": uid,
        "nickname": nickname,
        "org": org,
        "created_at": _pick_first_text(data, ("created_at", "register_time", "createdAt")),
        "device_bound": bool(device_bound) if isinstance(device_bound, bool) else (device_state == "bound"),
        "device_state": device_state,
        "device_reason": str(td.get("reason") or "").strip(),
        "raw": data,
    }
    return uid, nickname, org, profile


def _device_name_of(uid):
    digest = hashlib.sha256(("device-name|" + str(uid or "")).encode("utf-8")).digest()
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ0123456789"
    suffix = "".join(alphabet[digest[i] % len(alphabet)] for i in range(7))
    return "DESKTOP-" + suffix


def _already_bound_error(body_text):
    if "100002" not in str(body_text or ""):
        return False
    lower = str(body_text).lower()
    return any(sig in lower for sig in ("already", "exist", "bound", "mismatch", "已绑定"))


def _bind_device(acct, cfg=None):
    cfg = cfg or getattr(acct.pool, "config", DEFAULTS)
    token = acct.access_token()
    if not token:
        raise RaccoonBadRequest("账号缺少 access_token")
    with acct._lock:
        dev_id = str(acct.auth.get("client_device_id") or "").strip()
        if not dev_id:
            dev_id = str(uuid.uuid4())
            acct.auth["client_device_id"] = dev_id
    ver = _norm_version(cfg.get("client_version"))
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-client-name": CLIENT_NAME,
        "x-client-channel": CLIENT_CHANNEL,
        "X-Client-Platform": "desktop-windows",
        "X-Client-Device-ID": dev_id,
        "X-Client-Version": ver,
        "X-Request-Id": str(uuid.uuid4()),
    }
    payload = {
        "client_device_id_source": "unknown",
        "client_device_id": dev_id,
        "client_platform": "desktop-windows",
        "client_version": ver,
        "device_name": _device_name_of(acct.uid),
        "os": "windows",
        "os_version": "10.0.19045",
        "application": "desktop",
        "push_permission": "unknown",
    }
    status, raw = _http(
        "POST", AUTH_BASE + EP_DEVICE_BIND, headers=headers,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        timeout=float(cfg.get("timeout_seconds", 30.0)),
        proxy=getattr(acct, "proxy", ""),
    )
    text = raw.decode("utf-8", "replace")
    now_iso = _beijing_iso()
    if status >= 400:
        if _already_bound_error(text):
            with acct._lock:
                acct.auth["device_bound"] = "bound"
                acct.auth["device_checked_at"] = now_iso
                acct.auth.setdefault("device_bound_at", now_iso)
                acct.auth = save_auth(acct.pool.accounts_dir, acct.auth)
            return ""
        _raise_classified(_classify_error(status, text), status,
                          "绑定可信设备失败：%s" % _error_text(raw))
    try:
        env = json.loads(text)
    except Exception:
        raise RaccoonServerError("绑定设备返回无法解析：%s" % text[:160], status=502)
    data = env.get("data") if isinstance(env.get("data"), dict) else env
    bound_id = str(data.get("device_id") or "").strip()
    with acct._lock:
        acct.auth["client_device_id"] = dev_id
        acct.auth["device_bound"] = "bound"
        acct.auth["device_bound_at"] = now_iso
        acct.auth["device_checked_at"] = now_iso
        acct.auth = save_auth(acct.pool.accounts_dir, acct.auth)
    return bound_id


def bind_device(cfg, uid):
    pool = pool_for(cfg["accounts_dir"], trigger_auto=False)
    acct = pool.get(uid)
    if acct is None:
        raise RaccoonNotFound("account not found")
    _ensure_token(acct, cfg)
    bound_id = _bind_device(acct, cfg)
    invalidate_overview()
    return {
        "ok": True,
        "uid": acct.uid,
        "device_id": bound_id,
        "device_bound": "bound",
        "message": "可信设备绑定成功" if bound_id else "该会话已绑定可信设备",
    }


# ---------------------------------------------------------------------------
# 登录、授权码兑换、凭证粘贴与本机桌面端扫描
# ---------------------------------------------------------------------------

def parse_callback_code(raw):
    text = str(raw or "").strip()
    if not text:
        return "", "", False
    text = re.split(r"[\r\n]", text, maxsplit=1)[0].strip()
    if text.startswith("ac_") and "://" not in text and "?" not in text:
        return text, "", True
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return "", "", False
    scheme = parsed.scheme.lower()
    if scheme == "office-raccoon":
        if parsed.netloc != "auth" or parsed.path != "/callback":
            return "", "", False
    elif scheme in ("http", "https"):
        if parsed.path != "/auth/callback":
            return "", "", False
    else:
        return "", "", False
    qs = urllib.parse.parse_qs(parsed.query)
    code = (qs.get("code") or qs.get("authorization_code") or [""])[0].strip()
    state = (qs.get("state") or [""])[0].strip()
    return code, state, bool(code)


def _exchange_authorization_code(cfg, code):
    headers = _client_headers(cfg)
    headers["Accept"] = "application/json"
    headers["Content-Type"] = "application/json"
    timeout = float(cfg.get("timeout_seconds", 30.0))
    status, raw = _http(
        "POST", AUTH_BASE + EP_LOGIN_CODE, headers=headers,
        body=json.dumps({"authorization_code": code}).encode("utf-8"),
        timeout=timeout,
    )
    text = raw.decode("utf-8", "replace")
    try:
        env = json.loads(text) if text.strip() else {}
    except Exception:
        env = {}
    if isinstance(env, dict) and str(env.get("code") or "") == "200035":
        raise RaccoonBadRequest("授权码已失效，请重新发起登录", status=400, code="200035")
    if status >= 400:
        _raise_classified(_classify_error(status, text), status, _error_text(raw))
    if isinstance(env, dict) and env.get("code") not in (None, "", 0, "0"):
        raise RaccoonBadRequest(str(env.get("message") or env.get("msg") or "换票失败"))
    data = env.get("data") if isinstance(env.get("data"), dict) else env
    access = _strip_bearer(_pick_first_text(data, ("access_token", "accessToken")))
    refresh = _strip_bearer(_pick_first_text(data, ("refresh_token", "refreshToken")))
    if not access:
        raise RaccoonServerError("小浣熊授权码换票未返回 access_token", status=502)
    return {
        "uid": _pick_first_text(data, ("user_id", "uid", "userId")) or _jwt_user_id(access),
        "nickname": _pick_first_text(data, ("office_org_name", "office_identity", "name", "nickname")),
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": _parse_ts_millis(data.get("expires_at")) or _jwt_expiry_ms(access),
    }


def _finish_login(cfg, doc):
    token = _strip_bearer(doc.get("access_token") or "")
    try:
        uid, nick, _org, profile = get_user_info(token, cfg)
        if uid:
            doc["uid"] = uid
        if nick:
            doc["nickname"] = nick
        if profile.get("created_at"):
            doc["register_at"] = profile["created_at"]
        if profile.get("device_state"):
            doc["device_bound"] = profile["device_state"]
            doc["device_checked_at"] = _beijing_iso()
    except RaccoonError:
        pass
    doc = _sanitize_auth_doc(doc)
    if not doc:
        raise RaccoonBadRequest("无法从凭证识别出账号 uid")
    pool = pool_for(cfg["accounts_dir"], trigger_auto=False)
    acct = pool.add(doc)
    if acct.auth.get("device_bound") != "bound":
        try:
            _bind_device(acct, cfg)
        except RaccoonError:
            pass
    invalidate_overview()
    return acct


_OAUTH_LOCK = threading.RLock()
_OAUTH_SESSIONS = {}


class OAuthSession(object):
    def __init__(self, session_id, state, auth_url, redirect):
        self.id = session_id
        self.state = state
        self.auth_url = auth_url
        self.redirect = redirect
        self.created_at = time.time()
        self.status = "pending"
        self.message = "等待浏览器完成授权…"
        self.account = None

    def public(self):
        out = {
            "ok": self.status != "error",
            "status": self.status,
            "message": self.message,
            "session_id": self.id,
            "auth_url": self.auth_url,
        }
        if self.account:
            out["account"] = self.account
        return out


def _gc_oauth(now=None):
    now = time.time() if now is None else now
    for k, s in list(_OAUTH_SESSIONS.items()):
        if now - s.created_at > OAUTH_TTL:
            _OAUTH_SESSIONS.pop(k, None)


def oauth_start(cfg, port=8788):
    _gc_oauth()
    state = secrets.token_hex(32)
    base = str(cfg.get("callback_base") or "").strip().rstrip("/")
    if not base:
        base = "http://127.0.0.1:%d" % int(port)
    redirect = base + "/auth/callback"
    query = urllib.parse.urlencode({
        "login_source": "desktop",
        "appname": "办公小浣熊客户端",
        "state": state,
        "redirect": redirect,
        "desktop_callback": "loopback",
    })
    auth_url = ORIGIN + "/code/authorize?" + query
    session = OAuthSession(state, state, auth_url, redirect)
    with _OAUTH_LOCK:
        _OAUTH_SESSIONS[state] = session
    return {
        "ok": True,
        "session_id": state,
        "auth_url": auth_url,
        "redirect": redirect,
        "expires_in": int(OAUTH_TTL),
        "message": "请在浏览器打开授权链接，完成后自动回跳导入",
    }


def _complete_oauth_session(cfg, session, code):
    try:
        doc = _exchange_authorization_code(cfg, code)
        acct = _finish_login(cfg, doc)
        session.status = "done"
        session.message = "登录成功：%s" % (acct.nickname or acct.uid)
        session.account = {"uid": acct.uid, "nickname": acct.nickname}
        return acct
    except Exception as exc:
        session.status = "error"
        session.message = str(exc)
        raise


def oauth_poll(cfg, session_id):
    _gc_oauth()
    with _OAUTH_LOCK:
        session = _OAUTH_SESSIONS.get(str(session_id or "").strip())
    if session is None:
        raise RaccoonNotFound("授权会话不存在或已过期，请重新发起")
    return session.public()


def oauth_callback(cfg, session_id, callback_url):
    _gc_oauth()
    with _OAUTH_LOCK:
        session = _OAUTH_SESSIONS.get(str(session_id or "").strip())
    if session is None:
        raise RaccoonNotFound("授权会话不存在或已过期，请重新发起")
    code, state, valid = parse_callback_code(callback_url)
    if not valid or not code:
        raise RaccoonBadRequest("无法识别的回调地址，应包含 code= 授权码")
    if state and not hmac.compare_digest(state.encode("utf-8"), session.state.encode("utf-8")):
        raise RaccoonBadRequest("state 不匹配：这条回调不属于当前登录会话")
    _complete_oauth_session(cfg, session, code)
    return session.public()


def oauth_callback_get(cfg, query):
    _gc_oauth()

    def val(k):
        raw = query.get(k)
        if isinstance(raw, list):
            return raw[0] if raw else ""
        return raw or ""

    state = str(val("state") or "").strip()
    code = str(val("code") or val("authorization_code") or "").strip()
    if not state or not code:
        return 400, "<h3>回调缺少 state 或 code，请回到看板使用手动粘贴导入。</h3>"
    with _OAUTH_LOCK:
        session = None
        for s in _OAUTH_SESSIONS.values():
            if hmac.compare_digest(state.encode("utf-8"), s.state.encode("utf-8")):
                session = s
                break
    if session is None:
        return 404, "<h3>授权会话不存在或已过期，请回到看板重新发起。</h3>"
    try:
        acct = _complete_oauth_session(cfg, session, code)
        return 200, (
            "<h3>小浣熊授权成功：%s (%s)</h3>"
            "<p>账号已保存并绑定可信设备，可以关闭此页面返回面板。</p>"
            "<script>setTimeout(function(){try{window.close();}catch(e){}}, 800);</script>"
            % (acct.nickname, acct.uid)
        )
    except Exception as exc:
        return 400, "<h3>登录失败：%s</h3>" % exc


def _import_one_credential(cfg, item):
    """导入单条小浣熊凭据（callback URL / ac_ 授权码 / JSON 对象 / 裸 token）。"""
    if isinstance(item, str):
        text = item.strip()
        try:
            parsed = json.loads(text)
            item = parsed if isinstance(parsed, dict) else {"text": text}
        except Exception:
            item = {"text": text}
    if not isinstance(item, dict):
        raise RaccoonBadRequest("导入内容格式不正确")
    raw_text = str(
        item.get("input")
        or item.get("text")
        or item.get("callback_url")
        or item.get("callback")
        or item.get("code")
        or ""
    ).strip()
    if raw_text:
        try:
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                item = parsed
                raw_text = ""
        except Exception:
            pass
    if raw_text:
        code, _st, valid = parse_callback_code(raw_text)
        if valid and code:
            doc = _exchange_authorization_code(cfg, code)
            acct = _finish_login(cfg, doc)
            return {"ok": True, "account": acct.view(), "message": "授权码导入成功：%s" % acct.nickname}
        token = _strip_bearer(raw_text)
        item = {"access_token": token}
    access = _strip_bearer(_pick_first_text(item, ("access_token", "accessToken", "token", "auth_token", "accessTokenValue")))
    refresh = _strip_bearer(_pick_first_text(item, ("refresh_token", "refreshToken", "refresh")))
    uid = _pick_first_text(item, ("uid", "user_id", "userId", "id"))
    nickname = _pick_first_text(item, ("nickname", "name"))
    raw_exp = item.get("expires_at") or item.get("expiresAt")
    if raw_exp is None and isinstance(item.get("auth"), dict):
        raw_exp = item["auth"].get("expires_at") or item["auth"].get("expiresAt")
    expires_at = _parse_ts_millis(raw_exp)
    if not access and not refresh:
        raise RaccoonBadRequest("请提供 access_token / refresh_token、账号 JSON 或授权回调链接")
    if not access and refresh:
        # 仅提供 refresh_token 时先换一次票
        tmp_doc = {"uid": uid or "pending", "access_token": "", "refresh_token": refresh}
        tmp_pool = pool_for(cfg["accounts_dir"], trigger_auto=False)
        probe = RaccoonAccount(tmp_doc, tmp_pool)
        access, new_rt, exp_ms, r_uid = _refresh_once(probe, cfg)
        refresh = new_rt or refresh
        expires_at = exp_ms or expires_at
        uid = uid or r_uid
    doc = {
        "uid": uid or _jwt_user_id(access),
        "nickname": nickname,
        "access_token": access,
        "refresh_token": refresh if _has_valid_refresh_token(access, refresh) else "",
        "expires_at": expires_at or _jwt_expiry_ms(access),
    }
    acct = _finish_login(cfg, doc)
    pool = pool_for(cfg["accounts_dir"], trigger_auto=False)
    changed = False
    slot_val = str(item.get("proxy_slot") or item.get("proxySlot") or "").strip()
    if slot_val:
        with acct._lock:
            acct.proxy_slot = slot_val
            acct.auth["proxySlot"] = slot_val
            acct.auth = save_auth(pool.accounts_dir, acct.auth)
        pool.apply_proxy_slots()
    if item.get("note"):
        pool.set_note(acct.uid, item.get("note"))
        changed = True
    if item.get("group"):
        pool.set_group(acct.uid, item.get("group"))
        changed = True
    if item.get("weight") not in (None, ""):
        try:
            pool.set_weight(acct.uid, item.get("weight"))
            changed = True
        except RaccoonError:
            pass
    if "reserve_credits" in item and item.get("reserve_credits") not in (None, ""):
        try:
            pool.set_reserve_credits(acct.uid, item.get("reserve_credits"))
            changed = True
        except RaccoonError:
            pass
    if isinstance(item.get("disabled_models"), list) and item.get("disabled_models"):
        pool.set_disabled_models(acct.uid, item.get("disabled_models"))
        changed = True
    if changed:
        invalidate_overview()
    return {"ok": True, "account": acct.view(), "message": "导入成功：%s" % acct.nickname}


def import_credentials(cfg, payload):
    """导入粘贴或 JSON 文件凭据（支持单个对象、嵌套 auth/data、JSON 数组或 {"accounts": [...]}）。"""
    items = None
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, str):
        text = payload.strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                items = parsed
            elif isinstance(parsed, dict):
                payload = parsed
        except Exception:
            pass
    elif isinstance(payload, dict):
        raw_text = str(
            payload.get("input")
            or payload.get("text")
            or payload.get("callback_url")
            or payload.get("callback")
            or payload.get("code")
            or ""
        ).strip()
        if raw_text:
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, list):
                    items = parsed
                elif isinstance(parsed, dict):
                    payload = parsed
            except Exception:
                pass
        if items is None and isinstance(payload, dict) and isinstance(payload.get("accounts"), list):
            items = payload["accounts"]

    if items is not None:
        if not items:
            raise RaccoonBadRequest("JSON 账号列表为空")
        imported = []
        errors = []
        for idx, entry in enumerate(items):
            try:
                res = _import_one_credential(cfg, entry)
                imported.append(res["account"])
            except Exception as exc:
                errors.append("#%d: %s" % (idx + 1, exc))
        if not imported:
            raise RaccoonBadRequest("; ".join(errors[:3]))
        return {
            "ok": True,
            "accounts": imported,
            "account": imported[0],
            "imported": len(imported),
            "failed": len(errors),
            "errors": errors[:5],
            "message": "已导入 %d 个小浣熊账号%s"
            % (len(imported), ("，失败 %d 个" % len(errors)) if errors else ""),
        }
    return _import_one_credential(cfg, payload)


def _is_under_extra(path, extra):
    return os.path.abspath(path) == os.path.abspath(extra)


def desktop_locations(extra_dirs=None):
    """发现本机小浣熊桌面端凭证文件路径列表（仅返回路径元信息，不读取 token）。"""
    out = []
    seen = set()

    def add(path, source):
        if not path:
            return
        norm = os.path.abspath(os.path.expanduser(str(path)))
        if norm in seen:
            return
        seen.add(norm)
        exists = os.path.isfile(norm)
        size = os.path.getsize(norm) if exists else 0
        out.append({"path": norm, "source": source, "exists": exists, "size": size})

    for env_key, sub in (
        ("RACCOON_BOX_AGENT_CONFIG_DIR", "auth.json"),
        ("BOX_AGENT_CONFIG_DIR", "auth.json"),
        ("BOX_AGENT_HOME", os.path.join("config", "auth.json")),
    ):
        base = os.environ.get(env_key, "").strip()
        if base:
            add(os.path.join(base, sub), "env")

    home = os.path.expanduser("~")
    if os.name == "nt":
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            base = os.environ.get(env_key, "").strip()
            if base:
                add(os.path.join(base, "office-raccoon", "agent", "config", "auth.json"), "windows")
        if home and home != "~":
            add(os.path.join(home, ".office-raccoon", "agent", "config", "auth.json"), "windows")
    elif os.sys.platform == "darwin":
        if home and home != "~":
            add(os.path.join(home, "Library", "Application Support",
                             "office-raccoon", "agent", "config", "auth.json"), "macos")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip() or (
            os.path.join(home, ".config") if home and home != "~" else "")
        if xdg:
            add(os.path.join(xdg, "office-raccoon", "agent", "config", "auth.json"), "linux")

    if home and home != "~":
        add(os.path.join(home, ".box-agent", "config", "auth.json"), "legacy")
        add(os.path.join(home, ".box-agent", "auth.json"), "legacy")

    for raw in _clean_dirs(extra_dirs):
        exp = os.path.expanduser(raw)
        if os.path.isdir(exp):
            for sub in (
                os.path.join("agent", "config", "auth.json"),
                os.path.join("config", "auth.json"),
                "auth.json",
            ):
                add(os.path.join(exp, sub), "custom")
        else:
            add(exp, "custom")
    return out


def desktop_scan(cfg):
    """只读扫描本机桌面端登录态（不暴露明文 token）。"""
    locs = desktop_locations(cfg.get("client_dirs"))
    candidates = []
    for loc in locs:
        if not loc["exists"]:
            continue
        item = {
            "path": loc["path"],
            "source": loc["source"],
            "size": loc["size"],
            "token_masked": "",
            "uid": "",
            "nickname": "",
            "expires_at": 0,
            "has_refresh": False,
            "is_iam": False,
            "note": "",
            "error": "",
        }
        try:
            with open(loc["path"], encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                raise ValueError("auth.json 不是 JSON 对象")
            at = _strip_bearer(_pick_first_text(
                raw, ("access_token", "accessToken", "token", "auth_token", "accessTokenValue")))
            rt = _strip_bearer(_pick_first_text(raw, ("refresh_token", "refreshToken")))
            if not at:
                raise ValueError("文件中缺少 access_token")
            is_iam = _is_iam_token(at)
            has_rt = _has_valid_refresh_token(at, rt)
            uid = _pick_first_text(raw, ("uid", "user_id", "userId", "id")) or _jwt_user_id(at)
            nick = _pick_first_text(raw, ("nickname", "name", "office_org_name", "office_identity"))
            exp_ms = _parse_ts_millis(raw.get("expires_at") or raw.get("tokenExpiresAt")) or _jwt_expiry_ms(at)
            item.update({
                "token_masked": _mask_token(at),
                "uid": uid,
                "nickname": nick or uid,
                "expires_at": exp_ms,
                "has_refresh": has_rt,
                "is_iam": is_iam,
                "note": "桌面端 IAM 凭据（30 天有效，无 refresh_token）" if (is_iam and not has_rt) else "",
            })
        except Exception as exc:
            item["error"] = str(exc)[:200]
        candidates.append(item)
    return {"ok": True, "locations": locs, "candidates": candidates}


def desktop_import(cfg, paths=None):
    """从允许的桌面端位置导入凭据；入池前调用 user_info 统一数字 uid 并确认 IAM。"""
    locs = desktop_locations(cfg.get("client_dirs"))
    allowed_paths = {loc["path"] for loc in locs if loc["exists"]}
    if paths:
        targets = []
        for p in paths:
            norm = os.path.abspath(os.path.expanduser(str(p or "")))
            if norm not in allowed_paths:
                raise RaccoonBadRequest("拒绝读取非白名单路径：%s" % p)
            targets.append(norm)
    else:
        targets = sorted(allowed_paths)
    imported = []
    errors = []
    for path in targets:
        try:
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                raise ValueError("auth.json 格式错误")
            res = import_credentials(cfg, raw)
            imported.append(res["account"])
        except Exception as exc:
            errors.append({"path": path, "error": str(exc)[:200]})
    return {
        "ok": bool(imported) or not errors,
        "imported": imported,
        "errors": errors,
        "message": "已导入 %d 个桌面端账号" % len(imported),
    }


# ---------------------------------------------------------------------------
# 模型目录
# ---------------------------------------------------------------------------

def _as_float(val):
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _as_int(val):
    try:
        n = int(float(val))
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return 0


def _normalize_catalog_entry(entry, category="", default_id=""):
    if not isinstance(entry, dict):
        return None
    mid = _pick_first_text(entry, ("name", "model_name", "id"))
    if not mid:
        return None
    name = _pick_first_text(entry, ("display_name", "displayName", "title", "description")) or mid
    desc = _pick_first_text(entry, ("display_description", "displayDescription"))
    if desc == name:
        desc = ""
    is_default = bool(default_id and mid.lower() == str(default_id).strip().lower())
    params = entry.get("params") if isinstance(entry.get("params"), dict) else {}

    def pick_num(*keys):
        for k in keys:
            v = _as_int(entry.get(k))
            if v:
                return v
            if params:
                v = _as_int(params.get(k))
                if v:
                    return v
        return 0

    tags = [str(t).strip().lower() for t in (entry.get("tags") or []) if isinstance(t, str)]
    visible = entry.get("visible", True) is not False
    credits = ""
    mult = _as_float(entry.get("billing_multiplier"))
    if mult is not None and mult > 0:
        credits = "x%g" % mult
    b_status = str(entry.get("billing_status") or "").strip()
    free_note = str(entry.get("billing_status_note") or "").strip()
    base_credits = ""
    eff = _as_float(entry.get("billing_effective_multiplier"))
    if b_status == "limited_free" or (eff is not None and eff == 0):
        base_credits = credits
        credits = "x0"
        b_status = b_status or "limited_free"
        if not free_note:
            for d in (entry.get("billing_discounts") or []):
                if isinstance(d, dict) and d.get("active", True) is not False:
                    n = _pick_first_text(d, ("name", "note", "title"))
                    if n:
                        free_note = n
                        break
            free_note = free_note or "限时免费"
    else:
        b_status = ""
    return {
        "id": mid,
        "name": name,
        "description": desc,
        "is_default": is_default,
        "context_window": pick_num("context_window", "contextWindow"),
        "max_tokens": pick_num("max_tokens", "maxTokens", "max_output_tokens"),
        "reasoning": any(t in ("thinking", "reasoning") for t in tags),
        "vision": any(t in ("vision", "image", "vl") for t in tags),
        "credits": credits,
        "billing_status": b_status,
        "free_note": free_note,
        "base_credits": base_credits,
        "visible": visible,
        "category": category,
    }


def _parse_catalog(data):
    seen = set()
    out = []
    for cat in (data.get("categories") or []):
        if not isinstance(cat, dict):
            continue
        cat_name = _pick_first_text(cat, ("type", "name", "title"))
        cat_default = _pick_first_text(cat, ("default_model", "defaultModel"))
        for entry in (cat.get("models") or []):
            norm = _normalize_catalog_entry(entry, category=cat_name, default_id=cat_default)
            if norm and norm["id"].lower() not in seen:
                seen.add(norm["id"].lower())
                out.append(norm)
    if not out:
        for entry in (data.get("models") or []):
            norm = _normalize_catalog_entry(entry)
            if norm and norm["id"].lower() not in seen:
                seen.add(norm["id"].lower())
                out.append(norm)
    return out


def fetch_models(acct, cfg=None, timeout=20.0):
    cfg = cfg or getattr(acct.pool, "config", DEFAULTS)
    headers = _auth_headers(acct, cfg)
    data = _json_http("GET", LLM_BASE + EP_CATALOG, headers=headers,
                      timeout=float(timeout), proxy=getattr(acct, "proxy", ""), unwrap=True)
    models = _parse_catalog(data)
    if not models:
        raise RaccoonServerError("小浣熊模型目录为空", status=502)
    with acct._models_lock:
        acct.models = models
        acct.models_fetched_at = time.time()
    return models


def ensure_models(acct, cfg=None, force=False, timeout=15.0):
    cfg = cfg or getattr(acct.pool, "config", DEFAULTS)
    ttl = float(cfg.get("models_ttl_seconds", CATALOG_TTL))
    now = time.time()
    if not force and acct.models and (now - acct.models_fetched_at) < ttl:
        return acct.models
    with acct._models_lock:
        if not force and acct.models and (now - acct.models_fetched_at) < ttl:
            return acct.models
        return fetch_models(acct, cfg, timeout=timeout)


def _format_model_entry(item, now):
    vision = bool(item.get("vision"))
    reasoning = bool(item.get("reasoning"))
    inputs = ["text"] + (["image"] if vision else [])
    outputs = ["image"] if item.get("is_image") else ["text"]
    entry = {
        "id": item["id"],
        "object": "model",
        "created": now,
        "owned_by": "raccoon",
        "provider": "raccoon",
        "name": item.get("name") or item["id"],
        "visible": item.get("visible", True),
        "capabilities": {
            "vision": vision,
            "tool_calls": not item.get("is_image"),
            "reasoning": reasoning,
        },
        "supports_vision": vision,
        "supports_images": vision,
        "supports_reasoning": reasoning,
        "supports_tool_calls": not item.get("is_image"),
        "vision": vision,
        "multimodal": vision,
        "abilities": {"vision": vision, "functionCall": not item.get("is_image"),
                      "function_call": not item.get("is_image")},
        "input_modalities": inputs,
        "output_modalities": outputs,
        "modalities": {"input": inputs, "output": outputs},
        "architecture": {
            "input_modalities": inputs,
            "output_modalities": outputs,
            "modality": "+".join(inputs) + "->" + "+".join(outputs),
        },
    }
    ctx = int(item.get("context_window") or 0)
    out_tok = int(item.get("max_tokens") or 0)
    if ctx:
        entry["context_window"] = ctx
        entry["context_length"] = ctx
        entry["max_input_tokens"] = ctx
    if out_tok:
        entry["max_tokens"] = out_tok
        entry["max_output_tokens"] = out_tok
        entry["max_completion_tokens"] = out_tok
        entry["max_output"] = out_tok
    if item.get("credits"):
        entry["credits"] = item["credits"]
    if item.get("billing_status"):
        entry["billing_status"] = item["billing_status"]
    if item.get("free_note"):
        entry["free_note"] = item["free_note"]
    if item.get("base_credits"):
        entry["base_credits"] = item["base_credits"]
    if item.get("category"):
        entry["category"] = item["category"]
    if item.get("description"):
        entry["description"] = item["description"]
    if item.get("is_default"):
        entry["is_default"] = True
    return entry


def model_entries(config):
    pool = pool_for(config["accounts_dir"])
    merged = []
    seen = set()
    for acct in list(pool.accounts):
        if acct.disabled:
            continue
        try:
            _ensure_token(acct, config)
        except RaccoonError:
            pass
        try:
            models = ensure_models(acct, config, timeout=10.0)
        except RaccoonError:
            models = acct.models or []
        for item in models:
            mid = str(item.get("id") or "").lower()
            if mid and mid not in seen:
                seen.add(mid)
                merged.append(item)
    if not merged:
        merged = [{
            "id": DEFAULT_MODEL,
            "name": "Raccoon Chat",
            "context_window": 180000,
            "max_tokens": 80000,
            "reasoning": True,
            "vision": True,
            "credits": "x1",
            "visible": True,
        }]
    if not config.get("include_upstream_hidden", True):
        filtered = [m for m in merged if m.get("visible", True)]
        if filtered:
            merged = filtered
    if config.get("images_enabled", True) and IMAGE_MODEL_ID not in seen:
        merged.append({
            "id": IMAGE_MODEL_ID,
            "name": "Raccoon Image Gen",
            "is_image": True,
            "vision": False,
            "reasoning": False,
            "visible": True,
            "category": "image",
        })
    now = int(time.time())
    return [_format_model_entry(item, now) for item in merged]


def models_meta(config):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    stamps = [a.models_fetched_at for a in pool.accounts if a.models_fetched_at]
    return {
        "source": "raccoon",
        "fetched_at": max(stamps) if stamps else None,
        "stale": False,
        "accounts": len(pool.accounts),
    }


def invalidate_models():
    with _POOLS_LOCK:
        pools = list(_POOLS.values())
    for pool in pools:
        for acct in pool.accounts:
            acct.models = []
            acct.models_fetched_at = 0.0


def refresh_models(config):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    for acct in list(pool.accounts):
        if acct.disabled:
            continue
        try:
            _ensure_token(acct, config)
            ensure_models(acct, config, force=True, timeout=15.0)
        except RaccoonError:
            pass
    entries = model_entries(config)
    return {"ok": True, "models": len(entries), "catalog": models_meta(config)}


# ---------------------------------------------------------------------------
# 对话构建、SSE 首帧预读与流式转发
# ---------------------------------------------------------------------------

def _normalize_tool_choice(body):
    """按标准 OpenAI Chat Completions 规范规整 tool_choice。"""
    if not body.get("tools"):
        body.pop("tool_choice", None)
        return
    if "tool_choice" not in body:
        return
    tc = body.get("tool_choice")
    if isinstance(tc, str):
        val = tc.strip()
        if val.lower() in ("auto", "none", "required"):
            body["tool_choice"] = val.lower()
        elif val:
            body["tool_choice"] = {"type": "function", "function": {"name": val}}
        else:
            body.pop("tool_choice", None)
    elif isinstance(tc, dict):
        typ = str(tc.get("type") or "").strip().lower()
        if typ in ("auto", "none", "required"):
            body["tool_choice"] = typ
        elif typ == "function":
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(fn.get("name") or tc.get("name") or "").strip()
            if name:
                body["tool_choice"] = {"type": "function", "function": {"name": name}}
            else:
                body.pop("tool_choice", None)
        else:
            body.pop("tool_choice", None)
    else:
        body.pop("tool_choice", None)


def build_chat_body(payload, config=None):
    import wb_gateway_runtime
    from wb_proxy import (cleanup_orphan_tool_calls, merge_adjacent_tool_calls,
                          normalize_roles, normalize_stop, normalize_tools,
                          repack_tool_result_blocks, strip_replay_boundaries)
    cfg = config or DEFAULTS
    body = dict(payload or {})
    turn_title = str(body.pop("title", "") or "").strip()
    if cfg.get("strip_temperature", True):
        body.pop("temperature", None)
    body["stream"] = True
    if not str(body.get("model") or "").strip():
        body["model"] = DEFAULT_MODEL
    accounts_dir = (
        (cfg.get("accounts_dir") if isinstance(cfg, dict) else None)
        or wb_gateway_runtime.resolve_accounts_dir()
    )
    wb_settings.apply_model_reasoning_effort(
        body, body["model"], accounts_dir=accounts_dir
    )
    for _marker in [k for k in body if str(k).startswith("_")]:
        body.pop(_marker, None)
    if isinstance(body.get("messages"), list):
        msgs = normalize_roles(body["messages"])
        msgs = [m for m in msgs if isinstance(m, dict)]
        msgs, _ = merge_adjacent_tool_calls(msgs)
        msgs, _ = repack_tool_result_blocks(msgs)
        msgs, _ = cleanup_orphan_tool_calls(msgs)
        body["messages"] = strip_replay_boundaries(msgs)
    normalize_tools(body)
    _normalize_tool_choice(body)
    normalize_stop(body)
    floor = int(cfg.get("min_output_tokens", 2048))
    if floor > 0:
        for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            if key in body and isinstance(body[key], (int, float)) and not isinstance(body[key], bool):
                if float(body[key]) < floor:
                    body[key] = floor
    return body, turn_title


def _clamp_max_tokens(body, lo, hi, floor):
    out = dict(body)
    eff_lo = max(int(lo or 0), int(floor or 0))
    if hi and eff_lo > hi:
        eff_lo = int(hi)
    changed = False
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        val = out.get(key)
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            continue
        if hi and val > hi:
            out[key] = int(hi)
            changed = True
        elif val < eff_lo:
            out[key] = int(eff_lo)
            changed = True
    return out, changed


def _max_tokens_range_from_error(msg):
    m = _MAX_TOKENS_RANGE_RE.search(str(msg or ""))
    if not m:
        return 0, 0
    try:
        lo, hi = int(m.group(1)), int(m.group(2))
        return (lo, hi) if hi > 0 else (0, 0)
    except ValueError:
        return 0, 0


def _wrap_json_as_sse(raw, requested_model):
    try:
        frame = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None
    if not isinstance(frame, dict):
        return None
    if isinstance(frame.get("error"), dict):
        return frame
    if frame.get("code") not in (None, "", 0, "0"):
        return frame
    choices = frame.get("choices")
    if isinstance(choices, list) and choices:
        ch = choices[0]
        if isinstance(ch, dict) and isinstance(ch.get("message"), dict):
            msg = ch.pop("message")
            ch["delta"] = msg
            ch.setdefault("index", 0)
            if not ch.get("finish_reason"):
                ch["finish_reason"] = "stop"
    frame["object"] = "chat.completion.chunk"
    frame["model"] = requested_model
    sse_bytes = ("data: " + json.dumps(frame, ensure_ascii=False)
                 + "\n\ndata: [DONE]\n\n").encode("utf-8")
    return io.BytesIO(sse_bytes)


class _ReplayRaw(object):
    """把预读首帧缓冲与剩余上游流无缝拼成一个支持 readline() 的二进制流。"""

    def __init__(self, prefix_bytes, resp):
        self._buf = io.BytesIO(prefix_bytes) if prefix_bytes else None
        self._resp = resp

    def readline(self):
        if self._buf is not None:
            line = self._buf.readline()
            if line:
                return line
            self._buf = None
        if self._resp is None:
            return b""
        return self._resp.readline()

    def close(self):
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
            self._resp = None


class RaccoonStream(object):
    """小浣熊 SSE 流包装器，兼容 wb_proxy 的流式/非流式聚合与并发释放契约。"""

    def __init__(self, raw, model, acct, pool):
        self.raw = raw
        self.model = model
        self.acct = acct
        self.pool = pool
        self._wb_billed_model = model
        self._done = False
        self._closed = False
        self._finish_sent = False
        self._usage = None
        self._created = int(time.time())

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.raw.close()
        except Exception:
            pass
        try:
            self.pool.release(self.acct)
        except Exception:
            pass

    def _chunk(self, delta, finish=None):
        payload = {
            "id": "chatcmpl-raccoon",
            "object": "chat.completion.chunk",
            "created": self._created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
        }
        return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")

    def __iter__(self):
        while not self._done:
            line = self.raw.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped.startswith(b"data:"):
                continue
            data = stripped[5:].strip()
            if not data:
                continue
            text = data.decode("utf-8", "replace")
            if text == "[DONE]":
                self._done = True
                break
            try:
                payload = json.loads(text)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            if isinstance(payload.get("error"), dict):
                err = payload["error"]
                msg = str(err.get("message") or text)[:300]
                raise RaccoonUpstreamError(msg, status=502)
            if payload.get("code") not in (None, "", 0, "0"):
                msg = str(payload.get("message") or payload.get("msg") or text)[:300]
                raise RaccoonUpstreamError(msg, status=502, code=str(payload.get("code")))
            usage = payload.get("usage")
            if isinstance(usage, dict):
                self._usage = usage
            choices = payload.get("choices")
            if isinstance(choices, list) and choices:
                choice = choices[0] if isinstance(choices[0], dict) else {}
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    msg_obj = choice.get("message")
                    delta = dict(msg_obj) if isinstance(msg_obj, dict) else {}
                else:
                    delta = dict(delta)
                if isinstance(delta.get("reasoning_content"), str):
                    delta["reasoning_content"] = _THINK_TAG_RE.sub(
                        "", delta["reasoning_content"])
                out = {
                    "id": payload.get("id") or "chatcmpl-raccoon",
                    "object": "chat.completion.chunk",
                    "created": int(payload.get("created") or self._created),
                    "model": self.model,
                    "choices": [{
                        "index": choice.get("index", 0),
                        "delta": delta,
                        "finish_reason": choice.get("finish_reason"),
                    }],
                }
                yield ("data: " + json.dumps(out, ensure_ascii=False) + "\n\n").encode("utf-8")
                if choice.get("finish_reason"):
                    self._finish_sent = True
        if not self._finish_sent:
            yield self._chunk({}, "stop")
        if self._usage:
            yield ("data: " + json.dumps({
                "id": "chatcmpl-raccoon",
                "object": "chat.completion.chunk",
                "created": self._created,
                "model": self.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
                "usage": self._usage,
            }, ensure_ascii=False) + "\n\n").encode("utf-8")
        yield b"data: [DONE]\n\n"


def _peek_first_sse_frame(resp):
    """预读上游 SSE 直到首个完整 data: 帧，返回 (peeked_bytes, first_frame_dict_or_none, is_done)。"""
    chunks = []
    data_lines = []
    while True:
        line = resp.readline()
        if not line:
            break
        chunks.append(line)
        trimmed = line.decode("utf-8", "replace").rstrip("\r\n")
        if trimmed == "":
            if data_lines:
                break
        elif trimmed.startswith("data:"):
            data_lines.append(trimmed[5:].strip())
            # 某些上游单行发一条 JSON 后没有立刻写空行也尝试解一下
            joined = "\n".join(data_lines)
            if joined == "[DONE]":
                break
            try:
                parsed = json.loads(joined)
                if isinstance(parsed, dict):
                    return b"".join(chunks), parsed, False
            except Exception:
                pass
    peeked = b"".join(chunks)
    if not data_lines:
        return peeked, None, False
    joined = "\n".join(data_lines).strip()
    if joined == "[DONE]":
        return peeked, None, True
    try:
        parsed = json.loads(joined)
        return peeked, parsed if isinstance(parsed, dict) else None, False
    except Exception:
        return peeked, None, False


def _safe_header_title(title):
    val = str(title or "").replace("\r", " ").replace("\n", " ").strip()
    if not val:
        return ""
    try:
        val.encode("latin-1")
        return val
    except UnicodeEncodeError:
        return urllib.parse.quote(val, safe="")


def _client_chat_once(acct, body, cfg, requested_model, turn_title=""):
    url = LLM_BASE + EP_CHAT
    headers = _auth_headers(acct, cfg)
    headers.update({
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Cache-Control": "no-cache",
        "Accept-Encoding": "identity",
        "User-Agent": USER_AGENT,
    })
    if turn_title:
        safe_title = _safe_header_title(turn_title)
        if safe_title:
            headers["X-RACCOON-Title"] = safe_title
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    timeout = float(cfg.get("stream_timeout_seconds", 600.0))
    req = urllib.request.Request(url, data=raw_body, headers=headers, method="POST")
    try:
        resp = _opener(getattr(acct, "proxy", "")).open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        try:
            err_raw = exc.read(ERROR_BODY_MAX)
        except Exception:
            err_raw = b""
        err_text = err_raw.decode("utf-8", "replace")
        msg = _error_text(err_raw) or ("HTTP %d" % exc.code)
        kind = _classify_error(exc.code, err_text)
        _raise_classified(kind, exc.code, msg)
    except (urllib.error.URLError, socket.timeout, TimeoutError,
            ConnectionError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise RaccoonUnavailable("连不上小浣熊：%s" % reason)

    ct = str(resp.headers.get("Content-Type") or "").lower()
    if "event-stream" not in ct:
        try:
            full = resp.read(8 * 1024 * 1024)
        finally:
            try:
                resp.close()
            except Exception:
                pass
        wrapped = _wrap_json_as_sse(full, requested_model)
        if isinstance(wrapped, dict):
            raw_str = json.dumps(wrapped, ensure_ascii=False)
            kind = _classify_stream_text(raw_str)
            if kind == "none":
                kind = "server"
            _raise_classified(kind, 429 if kind in ("plan_limit", "soft_rate") else 502,
                              _error_text(raw_str.encode("utf-8")))
        if wrapped is None:
            raise RaccoonServerError("上游非流式响应无法解析", status=502)
        return RaccoonStream(wrapped, requested_model, acct, acct.pool)

    peeked, first_obj, is_done = _peek_first_sse_frame(resp)
    if not peeked and not first_obj and not is_done:
        try:
            resp.close()
        except Exception:
            pass
        raise RaccoonUpstreamError("上游返回空流", status=502, code="EMPTY_STREAM")
    if isinstance(first_obj, dict):
        if isinstance(first_obj.get("error"), dict) or first_obj.get("code") not in (None, "", 0, "0"):
            try:
                resp.close()
            except Exception:
                pass
            raw_str = json.dumps(first_obj, ensure_ascii=False)
            kind = _classify_stream_text(raw_str)
            if kind == "none":
                kind = "server"
            status = 429 if kind in ("plan_limit", "soft_rate") else (
                401 if kind == "session_dead" else 502)
            _raise_classified(kind, status, _error_text(raw_str.encode("utf-8")))
    return RaccoonStream(_ReplayRaw(peeked, resp), requested_model, acct, acct.pool)


def _rate_retry_backoff(attempt):
    base = min(RATE_RETRY_BACKOFF_MAX,
               RATE_RETRY_BACKOFF_BASE * (2 ** min(max(0, int(attempt) - 1), 3)))
    delay = base * random.uniform(0.8, 1.2)
    if delay > 0.0:
        time.sleep(delay)
    return delay


def open_chat(config, body, session_key=None, allowed_accounts=None, turn_title=""):
    pool = pool_for(config["accounts_dir"])
    requested_model = str(body.get("model") or DEFAULT_MODEL)
    exclude = set()
    last_error = None
    wait_budget = float(config.get("busy_wait_seconds", BUSY_WAIT_SECONDS))
    wait_deadline = time.time() + wait_budget
    max_rounds = max(3, len(pool.accounts) + 1)
    rounds = 0
    rate_retries = 0
    while rounds < max_rounds:
        acct = pool.pick(model=requested_model, session_key=session_key,
                         exclude=exclude, allowed_accounts=allowed_accounts)
        if acct is None:
            busy = pool.busy_accounts(exclude=exclude, allowed_accounts=allowed_accounts)
            remaining = wait_deadline - time.time()
            if busy and remaining > 0.05:
                pool.wait_for_slot(min(remaining, 0.5))
                continue
            if busy and last_error is None:
                raise RaccoonBusy(
                    "小浣熊 %d 个账号并发已满，请稍后重试" % len(busy), status=429)
            break
        if not pool.acquire(acct):
            continue
        rounds += 1
        req_body = dict(body)
        try:
            _ensure_token(acct, config)
            clamped_once = False
            auth_retried = False
            while True:
                try:
                    stream = _client_chat_once(
                        acct, req_body, config, requested_model, turn_title=turn_title)
                    pool.note_success(acct, model=requested_model)
                    acct.mark_model_usable(requested_model)
                    if session_key:
                        pool.bind_session(session_key, acct.uid)
                    return stream, acct, requested_model
                except RaccoonBadRequest as exc:
                    lo, hi = _max_tokens_range_from_error(str(exc))
                    if (not clamped_once) and (lo or hi):
                        new_body, changed = _clamp_max_tokens(
                            req_body, lo, hi, config.get("min_output_tokens", 2048))
                        if changed:
                            req_body = new_body
                            clamped_once = True
                            continue
                    raise
                except RaccoonAuthError:
                    if not auth_retried and acct.can_refresh():
                        auth_retried = True
                        _ensure_token(acct, config, force=True)
                        continue
                    raise
        except RaccoonBadRequest:
            pool.release(acct)
            raise
        except RaccoonAuthError as exc:
            pool.note_auth_failure(acct, str(exc))
            pool.release(acct)
            exclude.add(acct.uid)
            last_error = exc
        except RaccoonBusy as exc:
            pool.note_rate_limit(acct, str(exc), model=requested_model)
            pool.release(acct)
            exclude.add(acct.uid)
            last_error = exc
            rate_retries += 1
            if rounds < max_rounds and len(exclude) < len(pool.accounts):
                _rate_retry_backoff(rate_retries)
        except RaccoonUpstreamError as exc:
            is_rate = exc.code != "CREDIT_EXHAUSTED" and exc.status == 429
            if exc.code == "CREDIT_EXHAUSTED":
                cooldown = float(config.get("credit_cooldown_seconds", CREDIT_COOLDOWN))
                pool.note_error(acct, str(exc), soft=True, cooldown=cooldown)
            elif is_rate:
                pool.note_rate_limit(acct, str(exc), model=requested_model)
            elif exc.code == "EMPTY_STREAM":
                acct.last_error = str(exc)[:200]
            else:
                pool.note_error(acct, str(exc))
            pool.release(acct)
            exclude.add(acct.uid)
            last_error = exc
            if is_rate:
                rate_retries += 1
                if rounds < max_rounds and len(exclude) < len(pool.accounts):
                    _rate_retry_backoff(rate_retries)
        except RaccoonUnavailable as exc:
            acct.last_error = str(exc)[:200]
            pool.release(acct)
            exclude.add(acct.uid)
            last_error = exc
        except RaccoonError as exc:
            if isinstance(exc, RaccoonServerError) and not getattr(exc, "retryable", True):
                pool.release(acct)
                raise
            pool.note_error(acct, str(exc))
            pool.release(acct)
            exclude.add(acct.uid)
            last_error = exc
        except Exception:
            pool.release(acct)
            raise
    if last_error is not None:
        raise last_error
    raise RaccoonUnavailable(
        "没有可用的小浣熊账号：请在看板「账号」页添加并启用至少一个账号。")


# ---------------------------------------------------------------------------
# 生图 / 改图
# ---------------------------------------------------------------------------

def is_image_model(name):
    val = str(name or "").strip().lower()
    if not val:
        return False
    if val == IMAGE_MODEL_ID:
        return True
    return val in IMAGE_ALIASES


def clamp_image_size(size):
    """将请求尺寸等比压入 3840 边长与 3840×2160 总像素上限内（不使用 math 模块）。"""
    text = str(size or "").strip()
    m = _SIZE_RE.match(text)
    if not m:
        return text, False
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        return text, False
    ow, oh = w, h
    longest = w if w >= h else h
    if longest > MAX_IMAGE_EDGE:
        w = w * MAX_IMAGE_EDGE // longest
        h = h * MAX_IMAGE_EDGE // longest
    if w * h > MAX_IMAGE_PIXELS:
        scale = (float(MAX_IMAGE_PIXELS) / float(w * h)) ** 0.5
        w = int(w * scale)
        h = int(h * scale)
    if w > 8:
        w = (w // 8) * 8
    if h > 8:
        h = (h // 8) * 8
    w = max(1, w)
    h = max(1, h)
    if w == ow and h == oh:
        return text, False
    return "%dx%d" % (w, h), True


def _sniff_image_type(raw):
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    return "application/octet-stream", "png"


def _decode_image_input(item):
    if isinstance(item, (bytes, bytearray)):
        raw = bytes(item)
        mime, ext = _sniff_image_type(raw)
        return raw, mime, ext
    val = str(item or "").strip()
    if not val:
        raise RaccoonBadRequest("image 不能为空")
    if val.startswith("http://") or val.startswith("https://"):
        import wb_media_client
        val = wb_media_client.resolve_input_image(val)
    if val.startswith("data:"):
        header, _, b64 = val.partition(",")
        if not b64:
            raise RaccoonBadRequest("无效的 data URI 图片")
        val = b64
    padded = val.replace("-", "+").replace("_", "/")
    pad = (-len(padded)) % 4
    if pad:
        padded += "=" * pad
    try:
        raw = base64.b64decode(padded, validate=False)
    except Exception:
        raise RaccoonBadRequest("无法解码 base64 图片输入")
    if not raw:
        raise RaccoonBadRequest("解码后的图片为空")
    mime, ext = _sniff_image_type(raw)
    return raw, mime, ext


def _build_edit_multipart(prompt, image_bytes_list, size="", quality="", n=None, response_format=""):
    boundary = "----wbRaccoonBoundary" + secrets.token_hex(12)
    parts = []

    def add_field(name, value):
        parts.append(("--" + boundary + "\r\n").encode("ascii"))
        parts.append(('Content-Disposition: form-data; name="%s"\r\n\r\n' % name).encode("utf-8"))
        parts.append(str(value).encode("utf-8") + b"\r\n")

    add_field("prompt", prompt)
    if size:
        add_field("size", size)
    if quality:
        add_field("quality", quality)
    if n is not None:
        add_field("n", str(int(n)))
    if response_format:
        add_field("response_format", response_format)
    for idx, (raw, mime, ext) in enumerate(image_bytes_list):
        parts.append(("--" + boundary + "\r\n").encode("ascii"))
        parts.append((
            'Content-Disposition: form-data; name="image"; filename="image_%d.%s"\r\n'
            'Content-Type: %s\r\n\r\n' % (idx, ext, mime)
        ).encode("utf-8"))
        parts.append(raw + b"\r\n")
    parts.append(("--" + boundary + "--\r\n").encode("ascii"))
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def _post_image(config, path, raw_body, content_type, turn_title="", allowed_accounts=None):
    pool = pool_for(config["accounts_dir"])
    exclude = set()
    last_error = None
    timeout = float(config.get("image_timeout_seconds", 300.0))
    rate_retries = 0
    for _ in range(max(3, len(pool.accounts) + 1)):
        acct = pool.pick(model=IMAGE_MODEL_ID, exclude=exclude, allowed_accounts=allowed_accounts)
        if acct is None:
            break
        if not pool.acquire(acct):
            continue
        try:
            _ensure_token(acct, config)
            headers = _auth_headers(acct, config)
            headers["Content-Type"] = content_type
            headers["Accept"] = "application/json"
            if turn_title:
                headers["X-RACCOON-Title"] = turn_title
            status, raw = _http(
                "POST", LLM_BASE + path, headers=headers, body=raw_body,
                timeout=timeout, proxy=getattr(acct, "proxy", ""),
            )
            text = raw.decode("utf-8", "replace")
            if status >= 400:
                kind = _classify_error(status, text)
                _raise_classified(kind, status, _error_text(raw) or ("HTTP %d" % status))
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                raise RaccoonServerError("小浣熊生图返回非 JSON 对象", status=502)
            pool.note_success(acct, model=IMAGE_MODEL_ID)
            pool.release(acct)
            return parsed, acct
        except RaccoonBadRequest:
            pool.release(acct)
            raise
        except RaccoonAuthError as exc:
            pool.note_auth_failure(acct, str(exc))
            pool.release(acct)
            exclude.add(acct.uid)
            last_error = exc
        except RaccoonBusy as exc:
            pool.note_rate_limit(acct, str(exc), model=IMAGE_MODEL_ID)
            pool.release(acct)
            exclude.add(acct.uid)
            last_error = exc
            rate_retries += 1
            if len(exclude) < len(pool.accounts):
                _rate_retry_backoff(rate_retries)
        except RaccoonUpstreamError as exc:
            is_rate = exc.code != "CREDIT_EXHAUSTED" and exc.status == 429
            if exc.code == "CREDIT_EXHAUSTED":
                pool.note_error(acct, str(exc), soft=True,
                                cooldown=float(config.get("credit_cooldown_seconds", CREDIT_COOLDOWN)))
            elif is_rate:
                pool.note_rate_limit(acct, str(exc), model=IMAGE_MODEL_ID)
            else:
                pool.note_error(acct, str(exc))
            pool.release(acct)
            exclude.add(acct.uid)
            last_error = exc
            if is_rate:
                rate_retries += 1
                if len(exclude) < len(pool.accounts):
                    _rate_retry_backoff(rate_retries)
        except RaccoonError as exc:
            pool.note_error(acct, str(exc))
            pool.release(acct)
            exclude.add(acct.uid)
            last_error = exc
        except Exception as exc:
            pool.release(acct)
            last_error = RaccoonServerError("小浣熊生图失败：%s" % exc, status=502)
            break
    if last_error is not None:
        raise last_error
    raise RaccoonUnavailable("没有可用的小浣熊账号执行生图请求")


def generate_image(config, payload, allowed_accounts=None):
    if not config.get("images_enabled", True):
        raise RaccoonBadRequest("小浣熊生图功能已在设置中关闭")
    if not isinstance(payload, dict):
        raise RaccoonBadRequest("请求体必须是 JSON 对象")
    if payload.get("image") is not None:
        raise RaccoonBadRequest("/v1/images/generations 不接受 image 参数，请改用 /v1/images/edits")
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise RaccoonBadRequest("prompt 必填且不能为空")
    out_body = {"prompt": prompt}
    if payload.get("size"):
        clamped, _ = clamp_image_size(payload.get("size"))
        if clamped:
            out_body["size"] = clamped
    if payload.get("quality"):
        out_body["quality"] = str(payload.get("quality"))
    if payload.get("n") is not None:
        out_body["n"] = int(payload.get("n"))
    if payload.get("response_format"):
        out_body["response_format"] = str(payload.get("response_format"))
    turn_title = str(payload.get("title") or "").strip()
    raw_body = json.dumps(out_body, ensure_ascii=False).encode("utf-8")
    return _post_image(config, EP_IMAGES_GEN, raw_body, "application/json",
                       turn_title=turn_title, allowed_accounts=allowed_accounts)


def edit_image(config, payload, allowed_accounts=None):
    if not config.get("images_enabled", True):
        raise RaccoonBadRequest("小浣熊改图功能已在设置中关闭")
    if not isinstance(payload, dict):
        raise RaccoonBadRequest("请求体必须是 JSON 对象")
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise RaccoonBadRequest("prompt 必填且不能为空")
    raw_imgs = payload.get("image")
    items = list(raw_imgs) if isinstance(raw_imgs, list) else ([raw_imgs] if raw_imgs is not None else [])
    if not items:
        raise RaccoonBadRequest("改图必须至少提供一张 image")
    if len(items) > MAX_IMAGE_EDIT_COUNT:
        raise RaccoonBadRequest("单次改图最多 %d 张参考图" % MAX_IMAGE_EDIT_COUNT)
    decoded = [_decode_image_input(item) for item in items]
    size_str = ""
    if payload.get("size"):
        size_str, _ = clamp_image_size(payload.get("size"))
    raw_body, content_type = _build_edit_multipart(
        prompt, decoded,
        size=size_str,
        quality=str(payload.get("quality") or ""),
        n=payload.get("n"),
        response_format=str(payload.get("response_format") or ""),
    )
    turn_title = str(payload.get("title") or "").strip()
    return _post_image(config, EP_IMAGES_EDIT, raw_body, content_type,
                       turn_title=turn_title, allowed_accounts=allowed_accounts)


# ---------------------------------------------------------------------------
# 积分查询、流水对账与每日签到
# ---------------------------------------------------------------------------

def fetch_balance(acct, cfg=None, timeout=15.0):
    cfg = cfg or getattr(acct.pool, "config", DEFAULTS)
    headers = _auth_headers(acct, cfg)
    data = _json_http("GET", POINTS_BASE + EP_BALANCE, headers=headers,
                      timeout=float(timeout), proxy=getattr(acct, "proxy", ""), unwrap=True)
    remain = _as_float(data.get("available_points"))
    if remain is None:
        raise RaccoonServerError("小浣熊积分响应缺少 available_points", status=502)
    daily = _as_float(data.get("daily_points")) or 0.0
    monthly = _as_float(data.get("monthly_points")) or 0.0
    reward = _as_float(data.get("reward_points")) or 0.0
    topup = _as_float(data.get("topup_points")) or 0.0
    with acct._lock:
        acct.auth["credit"] = remain
        acct.auth["credit_daily"] = daily
        acct.auth["credit_monthly"] = monthly
        acct.auth["credit_reward"] = reward
        acct.auth["credit_topup"] = topup
        acct.auth["credit_at"] = _beijing_iso()
        acct.auth = save_auth(acct.pool.accounts_dir, acct.auth)
    return {
        "remain": remain,
        "daily": daily,
        "monthly": monthly,
        "reward": reward,
        "topup": topup,
        "unit": "积分",
    }


def fetch_income_bills(acct, cfg=None, timeout=15.0):
    cfg = cfg or getattr(acct.pool, "config", DEFAULTS)
    headers = _auth_headers(acct, cfg)
    data = _json_http("GET", POINTS_BASE + EP_BILLS + "?" + BILLS_INCOME_QUERY,
                      headers=headers, timeout=float(timeout),
                      proxy=getattr(acct, "proxy", ""), unwrap=True)
    return data.get("items") or []


def fetch_recent_bills(acct, cfg=None, limit=100, timeout=15.0):
    cfg = cfg or getattr(acct.pool, "config", DEFAULTS)
    lim = min(max(1, int(limit)), 200)
    headers = _auth_headers(acct, cfg)
    data = _json_http("GET", POINTS_BASE + EP_BILLS + "?" + (BILLS_RECENT_QUERY % lim),
                      headers=headers, timeout=float(timeout),
                      proxy=getattr(acct, "proxy", ""), unwrap=True)
    return data.get("items") or []


def _earliest_daily_expiry(items):
    now_ts = time.time()
    by_exp = {}
    for row in items or ():
        if not isinstance(row, dict) or row.get("biz_type") != "daily_grant":
            continue
        exp = _parse_iso_seconds(row.get("expire_at"))
        if exp <= now_ts:
            continue
        pts = _as_float(row.get("points")) or 0.0
        if pts > 0:
            exp_i = int(exp)
            by_exp[exp_i] = by_exp.get(exp_i, 0.0) + pts
    if not by_exp:
        return 0, 0.0
    earliest = min(by_exp)
    return earliest, by_exp[earliest]


def _check_daily_grant(items):
    today = _beijing_today()
    today_ok = False
    ever_ok = False
    for row in items or ():
        if not isinstance(row, dict) or row.get("biz_type") != "daily_grant":
            continue
        ever_ok = True
        grant_at = str(row.get("grant_at") or row.get("created_at") or "")
        if len(grant_at) >= 10 and grant_at[:10] == today:
            today_ok = True
    return today_ok, ever_ok


def credit_detail(config, uid):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    acct = pool.get(uid)
    if acct is None:
        raise RaccoonNotFound("account not found")
    _ensure_token(acct, config)
    bal = fetch_balance(acct, config)
    try:
        income_items = fetch_income_bills(acct, config)
    except RaccoonError:
        income_items = []
    try:
        recent_items = fetch_recent_bills(acct, config, limit=100)
    except RaccoonError:
        recent_items = []
    exp_ts, exp_pts = _earliest_daily_expiry(income_items)
    if exp_ts:
        with acct._lock:
            acct.auth["credit_expire"] = exp_ts
            acct.auth["credit_expire_points"] = exp_pts
            acct.auth = save_auth(pool.accounts_dir, acct.auth)
    device_state = str(acct.auth.get("device_bound") or "")
    try:
        _, _, _, prof = get_user_info(acct, config)
        if prof.get("device_state"):
            device_state = prof["device_state"]
            with acct._lock:
                acct.auth["device_bound"] = device_state
                acct.auth["device_checked_at"] = _beijing_iso()
                acct.auth = save_auth(pool.accounts_dir, acct.auth)
    except RaccoonError:
        pass
    spent_7d = 0.0
    spent_today = 0.0
    today = _beijing_today()
    cutoff = time.time() - 7 * 86400
    sources_agg = {}
    for row in recent_items or income_items:
        if not isinstance(row, dict):
            continue
        pts = _as_float(row.get("points")) or 0.0
        created = str(row.get("created_at") or "")
        if pts < 0:
            ts = _parse_iso_seconds(created)
            if ts >= cutoff:
                spent_7d += -pts
            if len(created) >= 10 and created[:10] == today:
                spent_today += -pts
            continue
        if pts == 0:
            continue
        label = str(row.get("event_name") or "")
        biz = str(row.get("biz_type") or "")
        if biz == "daily_grant":
            key, name = "daily", "每日积分"
        elif "新人" in label:
            key, name = "new_user", "新人注册礼包"
        elif "桌面" in label:
            key, name = "desktop_login", "桌面端登录奖励"
        elif "手机" in label or "移动" in label:
            key, name = "mobile_login", "移动端登录奖励"
        else:
            key, name = "other", "其它奖励"
        bucket = sources_agg.setdefault(key, {"key": key, "name": name, "points": 0.0, "count": 0, "last_at": ""})
        bucket["points"] += pts
        bucket["count"] += 1
        if created > bucket["last_at"]:
            bucket["last_at"] = created
    wallet = [
        {"name": "每日积分", "remain": bal["daily"], "size": bal["daily"], "unit": "积分",
         "expire": exp_ts if bal["daily"] > 0 else 0},
        {"name": "每月会员积分", "remain": bal["monthly"], "size": bal["monthly"], "unit": "积分", "expire": 0},
        {"name": "奖励积分", "remain": bal["reward"], "size": bal["reward"], "unit": "积分", "expire": 0},
        {"name": "充值积分", "remain": bal["topup"], "size": bal["topup"], "unit": "积分", "expire": 0},
    ]
    return {
        "ok": True,
        "uid": acct.uid,
        "nickname": acct.nickname,
        "device_bound": device_state,
        "balance": bal,
        "wallet": [w for w in wallet if w["remain"] > 0],
        "expire": exp_ts,
        "expire_points": exp_pts,
        "spent_today": round(spent_today, 2),
        "spent_7d": round(spent_7d, 2),
        "sources": list(sources_agg.values()),
        "fetched_at": time.time(),
    }


def _checkin_lock(uid, accounts_dir=""):
    key = (os.path.abspath(str(accounts_dir)) if accounts_dir else "", str(uid))
    with _CHECKIN_LOCKS_LOCK:
        lock = _CHECKIN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CHECKIN_LOCKS[key] = lock
        return lock


def _claim_desktop_grant(acct, cfg, timeout=15.0):
    data = _json_http("POST", ORIGIN + EP_DESKTOP_GRANT, headers=_auth_headers(acct, cfg),
                      body_obj={}, timeout=float(timeout),
                      proxy=getattr(acct, "proxy", ""), unwrap=True)
    return data.get("granted") is True


def _claim_mobile_grant(acct, cfg, timeout=15.0):
    with _MOBILE_GRANT_LOCK:
        if acct.uid in _MOBILE_GRANT_DONE:
            return False
    h = _auth_headers(acct, cfg)
    h["x-client-platform"] = "app-android"
    h["x-client-version"] = "v1.0.3"
    data = _json_http("POST", ORIGIN + EP_MOBILE_GRANT, headers=h, body_obj={},
                      timeout=float(timeout), proxy=getattr(acct, "proxy", ""), unwrap=True)
    with _MOBILE_GRANT_LOCK:
        _MOBILE_GRANT_DONE.add(acct.uid)
    return data.get("granted") is True


def checkin_account(acct, cfg=None, timeout=15.0):
    lock = _checkin_lock(
        acct.uid, getattr(getattr(acct, "pool", None), "accounts_dir", ""))
    if not lock.acquire(False):
        return {"ok": False, "status": "busy", "credits": 0.0,
                "message": "该账号签到正在进行中，稍后刷新即可"}
    try:
        return _checkin_account(acct, cfg=cfg, timeout=timeout)
    finally:
        lock.release()


def _checkin_account(acct, cfg=None, timeout=15.0):
    cfg = cfg or getattr(acct.pool, "config", DEFAULTS)
    bal = fetch_balance(acct, cfg, timeout=timeout)
    credits = bal["remain"]
    try:
        income_items = fetch_income_bills(acct, cfg, timeout=timeout)
        today_ok, ever_ok = _check_daily_grant(income_items)
        bill_err = None
    except RaccoonError as exc:
        income_items = []
        today_ok = bal["daily"] > 0
        ever_ok = today_ok
        bill_err = exc
    if today_ok:
        res = {"ok": True, "status": "already", "credits": credits,
               "message": "今日每日积分已到账", "checked_at": _beijing_iso()}
        acct.checkin = res
        with acct._lock:
            acct.auth["checked_in"] = _beijing_today()
            acct.auth = save_auth(acct.pool.accounts_dir, acct.auth)
        acct.pool.save_state()
        return res

    granted = False
    try:
        granted = _claim_desktop_grant(acct, cfg, timeout=timeout)
    except RaccoonError:
        pass
    try:
        _claim_mobile_grant(acct, cfg, timeout=timeout)
    except RaccoonError:
        pass

    if bill_err is None or granted:
        try:
            income_items = fetch_income_bills(acct, cfg, timeout=timeout)
            today_ok, ever_ok = _check_daily_grant(income_items)
            bal = fetch_balance(acct, cfg, timeout=timeout)
            credits = bal["remain"]
        except RaccoonError:
            pass
    if today_ok or granted:
        msg = "本次领取成功，流水已确认到账" if granted else "今日每日积分已到账"
        res = {"ok": True, "status": "ok", "credits": credits,
               "message": msg, "checked_at": _beijing_iso()}
        acct.checkin = res
        with acct._lock:
            acct.auth["checked_in"] = _beijing_today()
            acct.auth = save_auth(acct.pool.accounts_dir, acct.auth)
        acct.pool.save_state()
        return res

    device_state = str(acct.auth.get("device_bound") or "")
    reg_at = str(acct.auth.get("register_at") or "")
    try:
        _, _, _, prof = get_user_info(acct, cfg)
        if prof.get("device_state"):
            device_state = prof["device_state"]
        if prof.get("created_at"):
            reg_at = prof["created_at"]
        with acct._lock:
            if device_state:
                acct.auth["device_bound"] = device_state
                acct.auth["device_checked_at"] = _beijing_iso()
            if reg_at:
                acct.auth["register_at"] = reg_at
            acct.auth = save_auth(acct.pool.accounts_dir, acct.auth)
    except RaccoonError:
        pass

    if reg_at and reg_at[:10] == _beijing_today():
        status, ok, msg = "pending", False, "账号今天注册，每日积分次日首批发放"
    elif bill_err is None and not ever_ok:
        if device_state == "unbound":
            status, ok, msg = "unbound", False, "账号未绑定可信设备，请点「补绑设备」后再试"
        elif not device_state:
            status, ok, msg = "pending", False, "历史上无发放记录且设备状态未知，稍后重试"
        else:
            bound_ts = _parse_iso_seconds(acct.auth.get("device_bound_at"))
            if bound_ts and (time.time() - bound_ts) < 72 * 3600:
                status, ok, msg = "pending", False, "刚绑定可信设备，等待上游首次发放每日积分"
            else:
                status, ok, msg = "ineligible", False, "该账号已绑设备但历史上从未获得每日积分"
    else:
        status, ok, msg = "pending", False, "上游今日尚未发放，稍后再试"
    res = {"ok": ok, "status": status, "credits": credits,
           "device_bound": device_state, "message": msg, "checked_at": _beijing_iso()}
    acct.checkin = res
    acct.pool.save_state()
    return res


def _normalize_uids(uids):
    if not isinstance(uids, (list, tuple, set)):
        return None
    out = {str(u or "").strip() for u in uids if str(u or "").strip()}
    return out or None


def checkin(config, uid="", uids=None):
    depth = getattr(_AUTO_CHECKIN_SUPPRESS, "depth", 0)
    _AUTO_CHECKIN_SUPPRESS.depth = depth + 1
    try:
        return _checkin(config, uid, uids=uids)
    finally:
        _AUTO_CHECKIN_SUPPRESS.depth = depth


def _checkin(config, uid="", uids=None):
    pool = pool_for(config["accounts_dir"])
    if uid:
        acct = pool.get(uid)
        if acct is None:
            raise RaccoonNotFound("account not found")
        _ensure_token(acct, config)
        res = checkin_account(acct, cfg=config)
        invalidate_overview()
        return res
    uid_set = _normalize_uids(uids)
    results = []
    pending = []
    now = time.time()
    for acct in list(pool.accounts):
        if uid_set is not None and acct.uid not in uid_set:
            continue
        if acct.disabled:
            continue
        if acct.checked_in_today(now):
            results.append({"uid": acct.uid, "ok": True, "status": "already",
                            "message": "今日已签到（已跳过）"})
        else:
            pending.append(acct)
    random.shuffle(pending)
    for idx, acct in enumerate(pending):
        if idx > 0:
            delay = wb_settings.sample_checkin_delay(config["accounts_dir"])
            if delay > 0:
                time.sleep(delay)
        try:
            _ensure_token(acct, config)
            results.append({"uid": acct.uid, **checkin_account(acct, cfg=config)})
        except RaccoonError as exc:
            results.append({"uid": acct.uid, "ok": False, "status": "failed", "message": str(exc)})
    invalidate_overview()
    ok_count = sum(1 for r in results if r.get("ok"))
    return {
        "ok": all(r.get("ok") for r in results) if results else True,
        "checked": ok_count,
        "total": len(results),
        "message": "已检查 %d 个账号，其中 %d 个今日积分已到账" % (len(results), ok_count),
        "results": results,
    }


def _auto_checkin_worker(accounts, cfg):
    for acct in accounts:
        if acct.disabled or not getattr(acct, "tasks_enabled", True):
            continue
        try:
            _ensure_token(acct, cfg)
            checkin_account(acct, cfg=cfg)
        except Exception:
            pass


def _maybe_auto_checkin(pool):
    try:
        if getattr(_AUTO_CHECKIN_SUPPRESS, "depth", 0):
            return
        if not pool.config.get("credits_auto_claim", True):
            return
        today = _beijing_today()
        now = time.time()
        key = os.path.abspath(str(pool.accounts_dir or "."))
        pending = []
        with _AUTO_CHECKIN_LOCK:
            state = dict(_AUTO_CHECKIN_STATE.get(key) or {})
            for acct in list(pool.accounts):
                if acct.disabled or not acct.uid or not getattr(acct, "tasks_enabled", True):
                    continue
                if acct.checked_in_today(now):
                    continue
                entry = state.get(acct.uid) or [today, 0, 0.0]
                if entry[0] != today:
                    entry = [today, 0, 0.0]
                if entry[1] >= AUTO_CHECKIN_MAX_ATTEMPTS:
                    continue
                if entry[2] and (now - entry[2]) < AUTO_CHECKIN_RETRY_GAP:
                    continue
                state[acct.uid] = [today, entry[1] + 1, now]
                pending.append(acct)
            _AUTO_CHECKIN_STATE[key] = state
        if not pending:
            return
        threading.Thread(
            target=_auto_checkin_worker, args=(pending, dict(pool.config)),
            name="raccoon-auto-checkin", daemon=True,
        ).start()
    except Exception:
        return


# ---------------------------------------------------------------------------
# 概览、健康检查与管理操作
# ---------------------------------------------------------------------------

def overview(config, force=False):
    pool = pool_for(config["accounts_dir"])
    stats = pool.stats()
    credit_remain = 0.0
    for acct in pool.accounts:
        c = acct.auth.get("credit")
        if c is not None:
            try:
                credit_remain += float(c)
            except (TypeError, ValueError):
                pass
    stats["credits"] = round(credit_remain, 2)
    accounts = pool.list()
    models = []
    seen = set()
    for acct in pool.accounts:
        for item in acct.models or ():
            mid = str(item.get("id") or "")
            if mid and mid.lower() not in seen:
                seen.add(mid.lower())
                models.append({"id": mid, "name": item.get("name") or mid})
    if not models:
        models = [{"id": mid, "name": mid} for mid in SEED_MODELS]
    return {
        "service": "raccoon",
        "region": "cn",
        "online": bool(config.get("enabled")),
        "base_url": ORIGIN,
        "stats": stats,
        "accounts": accounts,
        "models": models,
    }


def health(config, force=False):
    now = time.time()
    if not force and (now - _HEALTH_CACHE["at"]) < 5.0 and _HEALTH_CACHE["value"]:
        return dict(_HEALTH_CACHE["value"])
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    stats = pool.stats()
    val = {
        "ok": bool(config.get("enabled")),
        "configured": bool(config.get("enabled")),
        "accounts": stats["total"],
        "healthy": stats["healthy"],
        "needs_relogin": stats.get("needs_relogin", 0),
        "base_url": ORIGIN,
    }
    _HEALTH_CACHE.update({"at": now, "value": val})
    return dict(val)


def invalidate_overview():
    _HEALTH_CACHE["at"] = 0.0


def enable(config, uid):
    if not pool_for(config["accounts_dir"], trigger_auto=False).enable(uid):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "message": "已启用 %s" % uid}


def disable(config, uid, reason="manual disable"):
    if not pool_for(config["accounts_dir"], trigger_auto=False).disable(uid, reason):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "message": "已停用 %s" % uid}


def remove(config, uid):
    if not pool_for(config["accounts_dir"], trigger_auto=False).remove(uid):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "deleted": True, "message": "已删除 %s" % uid}


def clear_cooldown(config, uid):
    if not pool_for(config["accounts_dir"], trigger_auto=False).clear_cooldown(uid):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "message": "已清冷却 %s" % uid}


def set_note(config, uid, note):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    if not pool.set_note(uid, note):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "uid": uid, "note": pool.get(uid).note}


def set_group(config, uid, group):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    if not pool.set_group(uid, group):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "uid": uid, "group": pool.get(uid).group}


def set_weight(config, uid, weight):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    if not pool.set_weight(uid, weight):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "uid": uid, "weight": pool.get(uid).weight}


def set_reserve_credits(config, uid, value):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    if not pool.set_reserve_credits(uid, value):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "uid": uid, "reserve_credits": pool.get(uid).reserve_credits}


def set_disabled_models(config, uid, models):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    if not pool.set_disabled_models(uid, models):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "uid": uid, "disabled_models": list(pool.get(uid).disabled_models)}


def set_tasks_enabled(config, uid, enabled):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    if not pool.set_tasks_enabled(uid, enabled):
        raise RaccoonNotFound("account not found")
    invalidate_overview()
    return {"ok": True, "uid": uid, "tasks_enabled": bool(pool.get(uid).tasks_enabled)}


def test_account(config, uid):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    acct = pool.get(uid)
    if acct is None:
        raise RaccoonNotFound("account not found")
    try:
        _ensure_token(acct, config)
        _, _, _, prof = get_user_info(acct, config)
        with acct._lock:
            if prof.get("device_state"):
                acct.auth["device_bound"] = prof["device_state"]
                acct.auth["device_checked_at"] = _beijing_iso()
                acct.auth = save_auth(pool.accounts_dir, acct.auth)
        models = ensure_models(acct, config, force=True, timeout=15.0)
        bal = fetch_balance(acct, config, timeout=15.0)
        pool.note_success(acct)
        invalidate_overview()
        return {
            "ok": True,
            "uid": acct.uid,
            "models": len(models),
            "credits": bal["remain"],
            "device_bound": prof.get("device_state") or "",
            "message": "连接正常",
        }
    except RaccoonError as exc:
        return {"ok": False, "uid": acct.uid, "message": str(exc)[:300]}


def refresh_credits(config, uids=None):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    uid_set = _normalize_uids(uids)
    refreshed = 0
    errors = []
    for acct in list(pool.accounts):
        if uid_set is not None:
            if acct.uid not in uid_set:
                continue
        elif acct.disabled:
            continue
        try:
            _ensure_token(acct, config)
            fetch_balance(acct, config, timeout=15.0)
            refreshed += 1
        except RaccoonError as exc:
            errors.append("%s: %s" % (acct.nickname, str(exc)[:160]))
    invalidate_overview()
    return {
        "ok": not errors,
        "refreshed": refreshed,
        "errors": errors[:3],
        "message": "已刷新 %d 个小浣熊账号积分" % refreshed,
    }


def keepalive(config, uids=None):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    uid_set = _normalize_uids(uids)
    refreshed = 0
    errors = []
    skew = float(config.get("refresh_skew_seconds", REFRESH_SKEW))
    if uid_set is not None:
        accounts = [
            acct for acct in list(pool.accounts)
            if acct.uid in uid_set and not acct.disabled
        ]
    else:
        accounts = [
            acct for acct in list(pool.accounts)
            if not acct.disabled and getattr(acct, "tasks_enabled", True)
        ]
    random.shuffle(accounts)
    attempted = 0
    for acct in accounts:
        needs_net = (not acct.session_capped()
                     and acct.can_refresh()
                     and acct.needs_refresh(skew))
        if needs_net:
            if attempted > 0:
                delay = wb_settings.sample_checkin_delay(config["accounts_dir"])
                if delay > 0:
                    time.sleep(delay)
            attempted += 1
        try:
            if _ensure_token(acct, config, force=False):
                refreshed += 1
        except RaccoonError as exc:
            errors.append("%s: %s" % (acct.nickname, str(exc)[:160]))
    invalidate_overview()
    checked_total = len(accounts) if uid_set is not None else len(pool.accounts)
    return {
        "ok": True,
        "refreshed": refreshed,
        "errors": errors[:3],
        "message": "已检查 %d 个账号，续期 %d 个" % (checked_total, refreshed),
    }


def remove_many(config, uids):
    uid_list = list(uids or [])
    if not uid_list:
        raise RaccoonBadRequest("uids required")
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    deleted = 0
    for uid in uid_list:
        if pool.remove(str(uid).strip()):
            deleted += 1
    if deleted:
        invalidate_overview()
    return {
        "ok": True,
        "deleted": deleted,
        "total": len(uid_list),
        "message": "已删除 %d 个小浣熊账号" % deleted,
    }


def test_many(config, uids=None):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    uid_set = _normalize_uids(uids)
    targets = [
        acct.uid for acct in list(pool.accounts)
        if (uid_set is None and not acct.disabled) or (uid_set is not None and acct.uid in uid_set)
    ]
    results = []
    passed = 0
    failed = 0
    for uid in targets:
        try:
            r = test_account(config, uid)
        except RaccoonError as exc:
            r = {"ok": False, "uid": uid, "message": str(exc)[:200]}
        results.append(r)
        if r.get("ok"):
            passed += 1
        else:
            failed += 1
    return {
        "ok": failed == 0,
        "passed": passed,
        "failed": failed,
        "total": len(targets),
        "results": results,
        "message": "测试完成：%d 通过，%d 失败" % (passed, failed),
    }


def export_accounts(config, uids=None):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    uid_set = _normalize_uids(uids)
    exported = []
    for acct in sorted(list(pool.accounts), key=lambda a: a.uid):
        if uid_set is not None and acct.uid not in uid_set:
            continue
        with acct._lock:
            auth = dict(acct.auth)
        entry = {
            "uid": acct.uid,
            "nickname": acct.nickname,
            "email": acct.email,
            "access_token": auth.get("access_token") or "",
            "refresh_token": auth.get("refresh_token") or "",
            "expires_at": auth.get("expires_at") or 0,
            "client_device_id": auth.get("client_device_id") or "",
            "proxy_slot": acct.proxy_slot,
            "note": acct.note,
            "group": acct.group,
            "weight": int(acct.weight or 1),
            "reserve_credits": acct.reserve_credits,
            "disabled_models": list(acct.disabled_models),
        }
        exported.append(entry)
    return {
        "version": 1,
        "realm": "raccoon",
        "exported_at": _beijing_iso(),
        "count": len(exported),
        "accounts": exported,
    }


def set_all(config, enabled, uids=None, group=None, reason=""):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    uid_set = _normalize_uids(uids)
    group_val = str(group or "").strip() if group is not None else None
    targets = [
        acct for acct in list(pool.accounts)
        if (uid_set is None or acct.uid in uid_set)
        and (group_val is None or acct.group == group_val)
    ]
    updated = 0
    for acct in targets:
        if enabled:
            if pool.enable(acct.uid):
                updated += 1
        else:
            if pool.disable(acct.uid, reason=reason or "manual disable"):
                updated += 1
    invalidate_overview()
    return {
        "ok": True,
        "enabled": bool(enabled),
        "updated": updated,
        "total": len(targets),
        "message": ("已启用 %d 个小浣熊账号" if enabled else "已停用 %d 个小浣熊账号") % updated,
    }


def auto_assign_slots(config, uids=None):
    slots = [s for s in wb_settings.proxy_slots(config["accounts_dir"]) if s.get("enabled")]
    if not slots:
        raise RaccoonBadRequest("没有已启用的代理槽")
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    uid_set = _normalize_uids(uids)
    valid_ids = [s["id"] for s in slots]
    counts = {sid: 0 for sid in valid_ids}
    for acct in list(pool.accounts):
        if acct.proxy_slot in counts:
            counts[acct.proxy_slot] += 1
    assigned = 0
    skipped = 0
    for acct in list(pool.accounts):
        if uid_set is not None and acct.uid not in uid_set:
            continue
        if acct.disabled or acct.proxy_slot:
            skipped += 1
            continue
        chosen = min(valid_ids, key=lambda sid: (counts[sid], sid))
        counts[chosen] += 1
        with acct._lock:
            acct.proxy_slot = chosen
            acct.auth["proxySlot"] = chosen
            acct.auth = save_auth(pool.accounts_dir, acct.auth)
        assigned += 1
    if assigned:
        pool.apply_proxy_slots(slots)
        invalidate_overview()
    return {
        "ok": True,
        "assigned": assigned,
        "skipped": skipped,
        "message": ("已为 %d 个小浣熊账号分配代理出口" % assigned) if assigned else "没有可分配的未绑定账号",
    }


def apply_proxy_slots(accounts_dir, slots=None):
    pool_for(accounts_dir, trigger_auto=False).apply_proxy_slots(slots)


def set_proxy_slot(config, uid, slot_id):
    pool = pool_for(config["accounts_dir"], trigger_auto=False)
    acct = pool.get(uid)
    if acct is None:
        raise RaccoonNotFound("account not found")
    slot_id = str(slot_id or "").strip()
    with acct._lock:
        acct.proxy_slot = slot_id
        acct.auth["proxySlot"] = slot_id
        acct.auth = save_auth(pool.accounts_dir, acct.auth)
    pool.apply_proxy_slots()
    invalidate_overview()
    return {
        "ok": True,
        "uid": acct.uid,
        "proxy_slot": acct.proxy_slot,
        "proxy": acct.proxy,
        "message": "出口已更新",
    }


def drop_missing_bindings(accounts_dir, slots):
    valid = {entry["id"] for entry in (slots or ())}
    pool = pool_for(accounts_dir, trigger_auto=False)
    changed = 0
    for acct in list(pool.accounts):
        if acct.proxy_slot and acct.proxy_slot not in valid:
            with acct._lock:
                acct.proxy_slot = ""
                acct.auth.pop("proxySlot", None)
                acct.auth.pop("proxy_slot", None)
                acct.auth = save_auth(accounts_dir, acct.auth)
            changed += 1
    pool.apply_proxy_slots(slots)
    return changed
