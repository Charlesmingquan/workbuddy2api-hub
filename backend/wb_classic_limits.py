"""Upstream errors, rate limits and account health. See wb_proxy for runtime composition."""

import calendar
from collections import OrderedDict, deque
import errno
import gzip
import hashlib
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
import wb_accounts
import wb_catalog
import wb_identity
import wb_settings
import wb_time


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # 出站身分自动切换
    #
    # 官方有三套身分（workbuddy / vscode / cli），端点与配额通道各不相同，
    # 对照表见 wb_identity._ENDPOINTS。
    #
    # 某模型在某条通道被限流（429 / code 6004）时，换成另一套身分通常还能继续
    # 用 —— 那是另一条配额线。每轮最多切 MAX_PRODUCT_SWITCHES 次，避免来回弹跳。
    #
    # 身分会写进凭证档并在重启后读回（issue #76）：面板手动切换当下就落盘，
    # 这里的自动切换则在下一次任何 save() 时一并写入。
    #
    # 这个开关交给面板设定决定（issue #67），预设关闭：自动切换会吃掉重试预算，
    # 也会把帐号留在操作者没主动选过的身分上，要用的话自己开。
    # ---------------------------------------------------------------------------

    app.MAX_PRODUCT_SWITCHES = 4
    app._SWITCH_LOG = {}
    # --------------------------------------------------- 账号级并发上限（可选）
    #
    # 上游按「账号 + 分钟」计 token，而一个大上下文会话单请求就带十几万 token。
    # 两个会话同时落在同一个账号上，一分钟内很容易过百万 token，上游回 429；网关
    # 随即把该账号停放 60 秒并换号，新账号没有这段对话的前缀缓存，缓存命中率从
    # 99% 掉到 0、TTFT 从 1.5s 涨到 5-6s —— 并发越高，每个请求反而越慢。
    #
    # 这里给每个账号一个「在飞名额」：名额满了就换下一个账号（不是排队等），
    # 这样两个会话会自然落到两个账号上，各自保留自己的前缀缓存。
    #
    # 默认 0 = 不限，派发行为与上游一字不差（见 wb_settings.account_max_concurrent）。
    app._ACCOUNT_INFLIGHT = {}
    app._ACCOUNT_INFLIGHT_LOCK = threading.Lock()
    # 无业务码 500 的延迟凭证刷新：uid -> 最早可再排队的时刻（epoch 秒）。
    app._TOKEN_REFRESH_500_LOCK = threading.Lock()
    app._TOKEN_REFRESH_500_PENDING = {}
    #: 出口级退避在单次请求里最多睡这么久（见 wb_egress）：退避阶梯可以到十几秒，
    #: 但把一个客户端请求按住十几秒是不可接受的，所以只睡这个上限；共享计数器仍然
    #: 让并发请求一起变慢（这才是「一次短暂的全局退避」）。
    app.EGRESS_SLEEP_MAX = 5.0
    # ---------------------------------------------------------------- 429 观测
    # 最近一小时的 429 事件（时间戳, uid 前 8 位）。/health 用它回答「近 10 分钟
    # 有没有被上游限流」——只做聚合，不带账号身份。
    app._RATE_LIMIT_EVENTS = []
    app._RATE_LIMIT_LOCK = threading.Lock()
    #: 固定账号（/u/<ref>/ 路由、流式中断原地重连）在名额占满时最多等这么久。
    #: 固定账号没法「换一个」，所以只能等；但这个等待必须有界，否则一个卡住的
    #: 流会把同账号的后续请求全部拖死。
    app.ACCOUNT_SLOT_WAIT_MAX = 2.0
    # Request rejections have the same meaning on an HTTP error or in an SSE frame.
    app.REQUEST_SCOPED_ERROR_CODES = frozenset(("11102", "11103", "11152"))
    # Other legacy model-level 5xx responses retain their upstream status.
    app.MODEL_SCOPED_ERROR_CODES = frozenset((11129, 11134, 11150, 11158))
    # ---------------------------------------------------------------- 11-128 取证
    # 上游回 400 / code 11-128 时，日志里只有 600 字节错误体，无法判断是出站
    # body 的哪一段触发了渠道校验。这里提供一个**默认关闭**的本地取证开关：
    #
    #   WB_DUMP_11_128=1      只写摘要：消息结构、长度、哈希、已知指纹命中、头
    #   WB_DUMP_11_128=full   摘要 + 实际发往上游的 body（含对话明文，仅本机）
    #
    # 摘要不含任何提示词文本；full 会写明文，用来和另一台机器 / 另一个客户端做
    # 逐字节对比。两种模式都不写 Authorization、API Key、Cookie 或设备 token。
    app.DUMP_11_128_DIR = "11-128-dumps"
    app._DUMP_11_128_SEEN = deque()
    app._DUMP_11_128_SEEN_MAX = 64
    app._DUMP_11_128_LOCK = threading.Lock()
    app._DUMP_11_128_SECRET_PARTS = (
        "authorization", "api-key", "apikey", "token", "cookie", "secret",
        "signature", "password",
    )
    app._DUMP_11_128_KEEP_HEADERS = frozenset((
        "user-agent", "content-type", "content-encoding", "accept",
        "accept-encoding", "anthropic-version", "anthropic-beta",
        "anthropic-dangerous-direct-browser-access", "x-model-id",
    ))
    # 「本机没网」的指纹：DNS 解析不出来、路由不可达、网卡没起来。这些失败里账号
    # 连一个字节都没发出去，结局却和「上游挂了」长得一样（都是 URLError），所以必须
    # 单独认出来。
    app.LOCAL_NETWORK_MARKERS = (
        "gaierror", "getaddrinfo failed", "name or service not known",
        "nodename nor servname", "temporary failure in name resolution",
        "network is unreachable", "network is down", "no route to host",
    )
    # The shapes the upstream uses for a rate limit. A body naming one is a soft
    # limit; it still says nothing about scope, so the caller decides that from the
    # reset clock (one model), from credential wording (the account), or - when
    # neither is present - from repetition, and then only on one model.
    app.SOFT_LIMIT_MARKERS = ("usage exceeds frequency limit", "too many requests",
                          "请求过于频繁")
    app.SOFT_LIMIT_CODES = (14003,)     # intl, observed on a real 429
    # Wording that scopes a 429 to the credential itself. These are matched as whole
    # words or explicit phrases, never as bare substrings: a 429 body carries
    # metadata such as "accountId", "account_id" or "credentialId", and a substring
    # test reads those field names as a scope statement and hands the credential the
    # 10m -> 2h ladder. Provisional: no captured body has shown yet what a genuine
    # account-level 429 says, so the list stays short and fails towards the narrow
    # model window.
    app.ACCOUNT_SCOPE_PHRASES = (
        "account-level", "account level", "account-wide", "account scope",
        "account quota", "account rate limit", "account limit",
        "per account", "per-account", "this account", "your account",
        "the account", "an account",
        "credential-level", "credential level", "credential scope",
        "credential limit", "per credential", "this credential",
        "the credential", "your credential",
        "账号级", "账户级", "该账号", "此账号", "该账户", "此账户",
        "账号限流", "账户限流", "凭证级", "该凭证",
    )
    # 上游「这个模型的窗口额度用满」的应答码。6004 是唯一带重置墙钟的额度判定，
    # 也是用户口径里「达到限额」的唯一标志：别的 429（14003、裸频率限制文本、
    # 账号级软限）即使碰巧带了个时钟，也不是额度用满的证据。
    app.CAP_LIMIT_CODE = 6004
    # 上游 429 / code 14018：账号积分已耗尽。它不是凭证失效，也不是某个模型的
    # 短暂频率限制；同一账号的付费请求都会继续失败，应走余额保护。
    app.CREDIT_EXHAUSTED_CODE = 14018
    # 上游 429 / code 14017：国际版新号未完成注册地区与试用激活。仅在命中时按需补激活。
    app.TRIAL_NOT_ACTIVATED_CODE = 14017
    #: 上游账号封禁（HTTP 403, code 11140「账号存在异常行为，已被限制使用」）
    #: 命中即持久禁用，不再有冷却时长或自动恢复。保留常量仅兼容外部导入。
    app.RESTRICTED_403_COOLDOWN = wb_accounts.RESTRICTED_ACCOUNT_COOLDOWN
    app.RESTRICTED_403_ROTATE_MAX = int(app._env_number("WB_RESTRICTED_403_ROTATE_MAX", 0, int))
    app.RESTRICTION_WAVE_MIN = max(1, int(app._env_number("WB_RESTRICTION_WAVE_MIN", 2, int)))
    app.RESTRICTION_WAVE_WINDOW = app._env_number("WB_RESTRICTION_WAVE_WINDOW", 900.0)
    app._RESTRICTION_LOCK = threading.Lock()
    app._RESTRICTION_EVENTS = {}   # realm -> {uid: epoch}（窗口内被限制的账号）
    app._RESTRICTION_HOLD = {}     # realm -> 暂停到哪个 epoch
    #: 识别风控限制 403 的正文特征。内容审核的 403 走降级提示词那条路，二者必须
    #: 分开：对被限制的账号换提示词没有意义。code 匹配用正则（requestId 是 hex，
    #: 裸字符串 "11140" 可能撞上），措辞只收实测的限制用语，不猜。
    app._RESTRICTED_403_CODE_RE = re.compile(r'"code"\s*:\s*"?11140"?')
    app._RESTRICTION_403_MARKERS = ("unusual activity", "账号存在异常行为", "已被限制")
    #: 愿意对外宣称的最远恢复时刻（2100-01-01）。超过它的 epoch 不是「还有很久」，
    #: 而是正文里的时间戳本身可疑（年份写错、时区串了、陈旧响应被重放），对外发出去
    #: 只会让客户端睡到天荒地老。
    app.RATE_LIMIT_RESET_MAX = 4102444800


class PinnedAccountError(Exception):
    """A /u/<ref> request cannot use the account it was pinned to.

    Deliberately not rotated to another account: the caller asked for this
    one, so the failure has to be reported instead of silently changing it.
    """

    def __init__(self, status, message, account_uid=None):
        self.status = int(status)
        self.message = str(message)
        self.account_uid = account_uid
        super().__init__(self.message)


class ContentRejected(Exception):
    """Upstream content review rejected this request (HTTP 403).

    Not an account problem: another credential gets the same 403 for the same
    content, so it is passed straight through instead of cooling the pool.
    """

    def __init__(self, http_error=None, detail=""):
        self.http_error = http_error
        self.detail = detail or ""
        super().__init__("upstream rejected the request content (403)")

    @property
    def code(self):
        return 403


class RateLimited(Exception):
    """Upstream throttled this model (429 / code 6004). Distinct from a dead
    pool: the credential is fine, only the model is cooling down for a while."""

    def __init__(self, http_error=None, detail="", wait=60, message="",
                 reset_at=None, error_code=None):
        self.http_error = http_error
        self.detail = detail or ""
        self.wait = max(1, int(wait or 60))
        self.error_code = error_code
        # 绝对重置时刻（epoch 秒）。wait 是「现在起还要等多久」，reset_at 是
        # 「什么时候恢复」——同一个窗口的两种说法，但只有后者在客户端排队、
        # 重试、或者把任务转给别的进程之后仍然成立。上游只在 6004 里给这个
        # 时刻；其余 429 由网关按自己算出的冷却窗口补上。
        try:
            self.reset_at = float(reset_at) if reset_at else None
        except (TypeError, ValueError):
            self.reset_at = None
        # 429s answered without an upstream call (the pool is parked by the
        # daily token guard) carry their own text instead of the upstream
        # wording.
        self.message = message or ""
        super().__init__("upstream rate limit: %s" % (self.detail[:200] or "429"))


def gateway_hint(status, message):
    """A gateway-side note that sits beside the raw upstream message.

    The hint never replaces the upstream wording (clients keep parsing the
    same envelope); it only explains what the gateway could classify, so a
    user staring at "400 Bad Request" learns whether the fix is a smaller
    context, a different model, a re-login or simply waiting. An empty string
    means "nothing to add" - no hint is invented for unknown failures.

    Covers the shapes the hub can classify from the upstream body/status:
    11133 model_param_invalid, 11135 invalid_image_data, rate limits, content
    review, exhausted credits, dead sessions, missing models, prompt-length
    rejections, WAF blocks and the local no-usable-account case.
    """
    text = str(message or "")
    lower = text.lower()
    if status == 413 and "payload too large" in lower:
        return ("single request body exceeds the gateway cap; reduce the request or "
                "increase the limit in panel settings (or WB_MAX_PAYLOAD_BYTES before startup)")
    if (status in (429, 503) and "concurrent chat limit" in lower) or (
            status == 429 and ("pool_busy" in lower or "already serving" in lower)):
        return "gateway is busy at its concurrency limit; retry shortly"
    if ("11133" in lower or "model_param_invalid" in lower
            or "invalid request parameters" in lower):
        return ("request parameters were rejected by the model provider; "
                "check message format and model capabilities")
    if ("11135" in lower or "invalid_image_data" in lower
            or "replace the image" in lower):
        return ("image data rejected by upstream; use a real/valid image, "
                "may need a new conversation")
    if ("11140" in lower or "账号存在异常行为" in text
            or "account has been restricted" in lower
            or "unusual activity" in lower):
        return ("上游已封禁该账号（403 / code 11140）；网关已停止派发和换号重试。"
                "请勿换号或高频重试（同设备账号会连坐），"
                "按 WorkBuddy 官方渠道申诉，通常 1-3 个工作日自动解除。")
    if "no usable account" in lower or "no healthy account" in lower:
        return "no healthy account available in pool; check /status or retry later"
    if "本机网络不可用" in text or "local network unavailable" in lower:
        return ("this machine has no working network (DNS/route failed); accounts were "
                "not penalised - check the host's network or proxy")
    if ("context length" in lower or "context_length" in lower
            or "prompt too long" in lower or "too many tokens" in lower
            or "maximum context" in lower):
        return ("request context exceeds the model's limit; reduce "
                "history/message size")
    if status == 429 or "rate limit" in lower or "frequency limit" in lower:
        return "rate limited by upstream; retry after reset"
    if status == 402 or ("insufficient" in lower and "credit" in lower):
        return ("account credits exhausted at upstream; waiting for daily "
                "check-in to restore")
    if "session" in lower and ("not found" in lower or "expired" in lower
                                or "not active" in lower or "inactive" in lower
                                or "invalid session" in lower):
        return ("account session expired at upstream; the account is disabled "
                "until re-login")
    if ("blocked by security policy" in lower
            or "illegal api invocation" in lower
            or "unapproved channel" in lower):
        return ("upstream blocked this request by security policy / unapproved "
                "channel; the gateway retries after repairing the request shape")
    if "content" in lower and ("reject" in lower or "policy" in lower):
        return ("request content was rejected by content policy; adjust the "
                "prompt and retry")
    if ("no such model" in lower or "model not found" in lower
            or "unsupported model" in lower):
        return ("upstream has no such model on this backend; switch model or "
                "retry on another account")
    if status == 403 and "waf" in lower:
        return "upstream WAF blocked the gateway; retry after the block window"
    return ""


def account_slot_acquire(account, limit=None, *, track_unlimited=False):
    """给这个账号占一个在飞名额。回传 True 表示占到了。

    上限为 0 时默认不记账。真实上游请求仍记录占用数，让面板开启限额时
    能识别尚未结束的请求。调用方须在响应关闭时归还名额。
    """
    if limit is None:
        limit = wb_settings.account_max_concurrent(app.ACCOUNTS_DIR)
    if limit <= 0 and not track_unlimited:
        return True
    with app._ACCOUNT_INFLIGHT_LOCK:
        current = app._ACCOUNT_INFLIGHT.get(account.uid, 0)
        if limit > 0 and current >= limit:
            return False
        app._ACCOUNT_INFLIGHT[account.uid] = current + 1
        return True


def account_slot_release(account):
    """归还名额。必须与成功的 acquire 配对；关闭时是空操作。"""
    if account is None:
        return
    with app._ACCOUNT_INFLIGHT_LOCK:
        current = app._ACCOUNT_INFLIGHT.get(account.uid, 0)
        if current <= 1:
            app._ACCOUNT_INFLIGHT.pop(account.uid, None)
        else:
            app._ACCOUNT_INFLIGHT[account.uid] = current - 1


def bind_account_slot_to_response(response, account):
    """把在飞名额绑到响应对象的生命周期上。

    名额必须一直占到「上游 body 读完/关掉」为止，而不是占到「拿到响应头」——
    流式回复拿到头之后还要读几十秒，那段时间上游仍算这个账号在跑。响应对象的
    close() 是唯一必然发生的终点（`with upstream:`、显式 close、客户端中断都走
    它），所以把归还挂在 close 上，并加一次性保护防重复扣减。
    """
    if account is None:
        return
    if response is None:
        # 没有响应对象可挂：没有终点可等，立刻归还，否则这个名额会永久泄漏。
        app.account_slot_release(account)
        return
    released = [False]

    def release_once():
        if released[0]:
            return
        released[0] = True
        app.account_slot_release(account)

    try:
        original_close = response.close
    except Exception:
        release_once()
        return

    def close_and_release(*args, **kwargs):
        try:
            return original_close(*args, **kwargs)
        finally:
            release_once()

    try:
        response.close = close_and_release
    except Exception:
        # 内置类型不接受实例属性赋值：退回「读完即还」，宁可早还也不能漏还。
        release_once()


def account_inflight_snapshot():
    """Preserve the public empty snapshot when per-account limits are off."""
    if not wb_settings.account_max_concurrent(app.ACCOUNTS_DIR):
        return {}
    with app._ACCOUNT_INFLIGHT_LOCK:
        return dict(app._ACCOUNT_INFLIGHT)


def schedule_500_token_refresh(account, delay=60.0, renew=None):
    """无业务码上游 500 后的延迟后台凭证刷新（同账号 5 分钟去重）。

    仅对可刷新 OAuth 账号生效；API Key、缺少 refresh_token 或已确认吊销的账号直接跳过。
    """
    if account is None or not getattr(account, "uid", ""):
        return False
    if (getattr(account, "is_api_key", False)
            or getattr(account, "refresh_revocation_confirmed", getattr(account, "refresh_revoked", False))
            or not getattr(account, "refresh_token", "")
            or not callable(getattr(account, "refresh", None))):
        return False
    with app._TOKEN_REFRESH_500_LOCK:
        now = time.time()
        if app._TOKEN_REFRESH_500_PENDING.get(account.uid, 0.0) > now:
            return False
        app._TOKEN_REFRESH_500_PENDING[account.uid] = now + 300.0

    renew = renew or wb_accounts.prepare_refresh(account)

    def _do_refresh():
        if getattr(account, "_retired", False):
            return
        try:
            ok = bool(renew())
            if ((ok or getattr(account, "refresh_revocation_confirmed", getattr(account, "refresh_revoked", False)))
                    and callable(getattr(account, "save", None))
                    and app.ACCOUNTS_DIR and os.path.isdir(app.ACCOUNTS_DIR)):
                account.save(app.ACCOUNTS_DIR)
            app.log("upstream 500 follow-up: token refreshed for %s (ok=%s)"
                % (account.uid[:8], ok), level="INFO")
        except Exception as exc:
            app.log("upstream 500 follow-up: token refresh failed for %s: %s"
                % (account.uid[:8], str(exc)[:120]), level="WARN")

    timer = threading.Timer(float(delay), _do_refresh)
    timer.daemon = True
    timer.start()
    return True


def note_rate_limited(uid=""):
    """Record one upstream 429 for the rolling /health summary."""
    now = time.time()
    with app._RATE_LIMIT_LOCK:
        app._RATE_LIMIT_EVENTS.append((now, str(uid or "")[:8]))
        cutoff = now - 3600.0
        while app._RATE_LIMIT_EVENTS and app._RATE_LIMIT_EVENTS[0][0] < cutoff:
            app._RATE_LIMIT_EVENTS.pop(0)


def rate_limited_summary(seconds=600.0):
    """{count, window_seconds, last_at} for the trailing window."""
    now = time.time()
    cutoff = now - float(seconds)
    with app._RATE_LIMIT_LOCK:
        count = sum(1 for stamp, _uid in app._RATE_LIMIT_EVENTS if stamp >= cutoff)
        last = app._RATE_LIMIT_EVENTS[-1][0] if app._RATE_LIMIT_EVENTS else None
    return {"window_seconds": int(seconds), "count": count,
            "last_at": (wb_time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last))
                        if last is not None else None)}


def auto_switch_product_enabled():
    """Whether a 429 may rotate the outbound identity (panel setting, off by default)."""
    return wb_settings.auto_switch_product(app.ACCOUNTS_DIR)


def _switch_count(account, model):
    """这一轮已经切过几次（60 秒内的切换算同一轮）。"""
    entry = app._SWITCH_LOG.get((account.uid, model))
    if not entry:
        return 0
    count, last = entry
    if time.time() - last > 60:
        return 0
    return count


def _try_switch_product(account, model):
    """429 时换身分重试。回传 True 表示已切换、可以重试。

    只会在面板配置允许的身份之间按 WB → VSC → CLI 顺序切换；同一请求内最多
    切 MAX_PRODUCT_SWITCHES 次，四次都不行就放弃，让呼叫端回报真正的 429。
    """
    count = app._switch_count(account, model)
    if count >= app.MAX_PRODUCT_SWITCHES:
        return False
    current = getattr(account, "product", wb_identity.PRODUCT_DESKTOP)
    allowed = wb_settings.auto_switch_products(app.ACCOUNTS_DIR)
    sequence = (wb_identity.PRODUCT_DESKTOP, wb_identity.PRODUCT_VSCODE,
                wb_identity.PRODUCT_CLI)
    try:
        start = sequence.index(current)
    except ValueError:
        start = -1
    target = None
    for offset in range(1, len(sequence) + 1):
        candidate = sequence[(start + offset) % len(sequence)]
        if candidate != current and candidate in allowed:
            target = candidate
            break
    if not target:
        return False
    try:
        changed = account.set_product(target)
    except Exception as exc:
        app.log("product switch failed: %s" % exc, level="WARN")
        return False
    if not changed:
        return False
    app._SWITCH_LOG[(account.uid, model)] = (count + 1, time.time())
    if len(app._SWITCH_LOG) > 500:
        app._SWITCH_LOG.clear()
    app.log("account %s: %s 被限流，自動切換身分 -> %s (第 %d/%d 次)"
        % (account.uid[:8], current, target, count + 1, app.MAX_PRODUCT_SWITCHES),
        level="WARN")
    return True


def reset_switch_counter(account, model):
    """成功之后归零，下一次请求重新享有 4 次切换额度。"""
    app._SWITCH_LOG.pop((account.uid, model), None)


def retry_after_seconds(model, realm):
    """Shortest wait until any account of this realm can serve `model` again."""
    if not app.POOL:
        return 60
    texts, _ = app._ensure_pools()
    accounts = texts.accounts() if texts else list(app.POOL.accounts)
    waits = [a.throttle_wait(model=model) for a in accounts
             if a.realm == realm and a.enabled and a.access_token]
    active = [w for w in waits if w > 0]
    return int(min(active)) if active else 60


def realm_model_throttled(realm, model):
    """True when accounts exist and are healthy but all are cooling this model.

    Only a *model* cooldown counts. A plain account cooldown usually comes from
    a transient network error, and reporting that as "rate limited" told
    clients to back off from a model that was never throttled.
    """
    if not app.POOL:
        return (False, 0)
    existing = [a for a in app.POOL.accounts
                if a.realm == realm and a.enabled and a.access_token]
    if not existing:
        return (False, 0)
    waits = []
    for a in existing:
        wait = getattr(a, "model_cooldowns", {}).get(model, 0.0) - time.time()
        waits.append(max(0.0, wait))
    if waits and all(w > 0 for w in waits):
        return (True, int(min(waits)))
    return (False, 0)


def _network_error_details(exc):
    """Read wrapped OS codes without depending on the host's error language."""
    errors = (exc, getattr(exc, "reason", None))
    text = " ".join("%s %s" % (type(error).__name__, error)
                    for error in errors if error is not None).lower()
    # HTTPError inherits OSError, but its missing attributes may be delegated
    # to an absent/closed response on Python 3.9. HTTP status is not an OS
    # error code, so never probe errno/winerror on that response wrapper.
    codes = {getattr(error, attr, None) for error in errors
             if not isinstance(error, urllib.error.HTTPError)
             for attr in ("errno", "winerror")}
    # Some urllib callers only retain a string. Match the complete number:
    # the old substring "errno 100" also matched Windows ECONNRESET (10054).
    codes.update(int(code) for code in re.findall(
        r"\b(?:errno|winerror)\s+(-?\d+)\b", text))
    return codes, text


def is_transient(exc):
    """Network-level flakiness that deserves a retry, not a cooldown.

    Upstream occasionally drops a TLS handshake mid-stream
    (SSL: UNEXPECTED_EOF_WHILE_READING / Remote end closed connection).
    Treating that as a dead account took the only intl account offline for 60s
    and turned one hiccup into a 502 storm.
    """
    # A certificate/hostname verification failure is deterministic: every
    # retry hits the same chain. Treating it as a transport hiccup consumed
    # the egress budget and turned a configuration error into a 502 storm.
    if wb_accounts.is_tls_verify_error(exc):
        return False
    codes, t = app._network_error_details(exc)
    # ECONNREFUSED (10061) stays out on purpose: nothing is listening, which
    # usually means a dead per-account proxy. It keeps the old charge + 60s
    # cooldown path so the pool moves on instead of re-picking that account.
    if codes.intersection((errno.EPIPE, errno.ECONNABORTED, errno.ECONNRESET,
                           errno.ETIMEDOUT, 10053, 10054, 10060)):
        return True
    markers = (
        "ssl", "unexpected_eof", "eof occurred", "remote end closed",
        "connection reset", "connection aborted", "connectionreseterror",
        "connectionabortederror", "timed out", "timeout", "temporarily unavailable",
        "bad gateway", "502", "503", "504", "incompleteread",
    )
    return any(m in t for m in markers)


def upstream_error_code(detail):
    """The numeric code field of an upstream error body, or None."""
    try:
        payload = json.loads(detail or "")
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    for envelope in (payload, error):
        if not isinstance(envelope, dict):
            continue
        code = str(envelope.get("code") or "").strip()
        if code.isascii() and code.isdecimal() and len(code) <= 10:
            return int(code)
    return None


def http_error_detail(exc, limit=600):
    """Read an HTTPError body and rewind it for the caller.

    open_upstream has to inspect the body to tell a model-level 5xx from an
    account fault, but the HTTP handler later reads the same exception to build
    the client response. Keep the bytes on the exception so both readers work.
    """
    try:
        raw = exc.read(limit)
    except Exception:
        return ""
    if not isinstance(raw, (bytes, bytearray)):
        raw = str(raw or "").encode("utf-8", "replace")
    try:
        exc.wb_body = raw
    except Exception:
        pass
    return raw.decode("utf-8", "replace")


def read_http_error(exc, limit=600):
    """The body read by http_error_detail, or a fresh read for other errors."""
    try:
        raw = getattr(exc, "wb_body", None)
    except Exception:
        # Python 3.9 HTTPError(fp=None) delegates __getattr__ into
        # tempfile._TemporaryFileWrapper without a 'file' attribute (KeyError).
        raw = None
    if raw is not None:
        if not isinstance(raw, (bytes, bytearray)):
            raw = str(raw or "").encode("utf-8", "replace")
        return raw[:limit]
    try:
        raw = exc.read(limit)
        if not isinstance(raw, (bytes, bytearray)):
            raw = str(raw or "").encode("utf-8", "replace")
        if os.environ.get("WB_CACHE_HTTP_ERROR_BODY", "").strip().lower() in ("1", "true", "yes", "on"):
            exc.wb_body = raw
        return raw
    except Exception:
        return b""


def dump_11_128_mode():
    """Return "", "summary" or "full" for the current process environment."""
    raw = str(os.environ.get("WB_DUMP_11_128", "")).strip().lower()
    if raw in ("full", "body", "2"):
        return "full"
    if raw in ("1", "true", "yes", "on", "summary"):
        return "summary"
    return ""


def is_channel_rejection(status, detail):
    """True for the upstream channel check that returns 400 / 11-128."""
    if status is not None:
        try:
            if int(status) not in (400, 403):
                return False
        except (TypeError, ValueError):
            return False
    text = detail if isinstance(detail, str) else ""
    low = text.lower()
    return ("11-128" in low
            or "unapproved channel" in low
            or bool(re.search(r'"code"\s*:\s*"?11128(?![0-9])', low)))


def _dump_sha12(value):
    if isinstance(value, bytes):
        blob = value
    else:
        blob = str(value).encode("utf-8", "replace")
    return hashlib.sha256(blob).hexdigest()[:12]


def _dump_url(url):
    """Drop the query / fragment: it can carry a token even on a fixed URL."""
    return str(url or "").split("?", 1)[0].split("#", 1)[0]


def _dump_text_meta(value):
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            text = str(value)
    return {"chars": len(text), "sha12": app._dump_sha12(text)}


def _dump_message_shape(messages):
    """Per-message role / content shape without storing the text itself."""
    out = []
    for index, message in enumerate(messages or []):
        if not isinstance(message, dict):
            out.append({"i": index, "type": type(message).__name__})
            continue
        item = {"i": index, "role": message.get("role", "")}
        content = message.get("content")
        if isinstance(content, str):
            item["content"] = {"type": "text", "chars": len(content),
                               "sha12": app._dump_sha12(content)}
        elif isinstance(content, list):
            parts = []
            for part in content[:20]:
                if not isinstance(part, dict):
                    parts.append({"type": type(part).__name__})
                    continue
                shape = {"type": part.get("type", "")}
                if isinstance(part.get("text"), str):
                    shape.update(app._dump_text_meta(part["text"]))
                elif part.get("image_url") is not None:
                    shape.update(app._dump_text_meta(part.get("image_url")))
                parts.append(shape)
            item["content"] = {"type": "parts", "n_parts": len(content),
                               "parts": parts}
        elif content is None:
            item["content"] = {"type": "none"}
        else:
            item["content"] = {"type": type(content).__name__}
        if message.get("tool_calls"):
            names = []
            for call in message.get("tool_calls") or []:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict) and function.get("name"):
                    names.append(str(function["name"])[:80])
            item["tool_calls"] = names[:20]
        if message.get("name"):
            item["name"] = str(message["name"])[:80]
        out.append(item)
    return out


def _dump_tool_names(tools):
    names = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        source = function if isinstance(function, dict) else tool
        name = source.get("name")
        if name:
            names.append(str(name)[:80])
    return names[:100]


def _dump_fingerprint_hits(messages):
    """Which known channel fingerprints still occur in identity messages."""
    hits = set()
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        if message.get("role") not in ("system", "developer", "assistant"):
            continue
        content = message.get("content")
        texts = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
        for text in texts:
            for feature in app.SANITIZE_FEATURES:
                if feature in text:
                    hits.add(feature)
    return sorted(hits)


def _dump_safe_headers(headers):
    """Keep identity headers, redact credentials, hash the rest."""
    if not headers:
        return {}
    pairs = headers.items() if hasattr(headers, "items") else headers
    out = {}
    for name, value in pairs:
        name = str(name)
        low = name.lower()
        text = "" if value is None else str(value)
        if any(part in low for part in app._DUMP_11_128_SECRET_PARTS):
            out[name] = "<redacted>"
        elif low in app._DUMP_11_128_KEEP_HEADERS or low.startswith("x-stainless-"):
            out[name] = text[:300]
        else:
            out[name] = "<%d chars, sha256:%s>" % (len(text), app._dump_sha12(text))
    return out


def _dump_request_id(detail):
    try:
        payload = json.loads(detail or "")
    except Exception:
        payload = None
    if isinstance(payload, dict):
        for key in ("requestId", "request_id", "request-id", "reqId"):
            if payload.get(key):
                return str(payload[key])[:120]
        for key in ("data", "error", "result"):
            nested = payload.get(key)
            if isinstance(nested, dict):
                for inner in ("requestId", "request_id", "request-id", "reqId"):
                    if nested.get(inner):
                        return str(nested[inner])[:120]
    match = re.search(
        r'"?request[_-]?id"?\s*[:=]\s*"?([A-Za-z0-9._:-]{6,120})',
        detail or "", re.IGNORECASE)
    return match.group(1) if match else ""


def _dump_response_request_id(exc):
    headers = getattr(exc, "headers", None)
    if not headers:
        return ""
    for key in ("x-request-id", "x-requestid", "request-id", "x-trace-id"):
        try:
            value = headers.get(key)
        except Exception:
            value = None
        if value:
            return str(value)[:120]
    return ""


def _dump_outbound_body(exc):
    raw = getattr(exc, "wb_outbound_body", None)
    if raw is None:
        return b""
    if not isinstance(raw, (bytes, bytearray)):
        raw = str(raw).encode("utf-8", "replace")
    raw = bytes(raw)
    if str(getattr(exc, "wb_outbound_encoding", "")).lower() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    return raw


def _dump_filename_part(value):
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or ""))
    return text[:64].strip("._-") or "unknown"


def _dump_write_bytes(path, data):
    """Atomic write with owner-only permissions where the OS supports it."""
    tmp = "%s.%d.%s.tmp" % (path, os.getpid(), uuid.uuid4().hex[:8])
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _dump_write_json(path, payload):
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    app._dump_write_bytes(path, (text + "\n").encode("utf-8"))


def maybe_dump_11_128(exc, detail, endpoint, model, fp=None, stream=None,
                      client_headers=None):
    """Write one local evidence bundle when an upstream 11-128 is seen.

    The outbound body is attached by open_upstream() only while the switch is
    on, so the disabled path pays nothing and never holds a second copy of a
    large request. All exceptions are swallowed: a diagnostic must never turn
    an upstream 400 into a gateway 500.
    """
    try:
        mode = app.dump_11_128_mode()
        if not mode:
            return ""
        status = getattr(exc, "code", None)
        if not app.is_channel_rejection(status, detail):
            return ""
        body = app._dump_outbound_body(exc)
        body_key = "%s|%s|%s|%s" % (
            hashlib.sha256(body).hexdigest() if body else app._dump_sha12(detail),
            endpoint, getattr(exc, "wb_outbound_product", ""),
            getattr(exc, "wb_outbound_realm", ""))
        with app._DUMP_11_128_LOCK:
            if body_key in app._DUMP_11_128_SEEN:
                return ""
            if len(app._DUMP_11_128_SEEN) >= app._DUMP_11_128_SEEN_MAX:
                app._DUMP_11_128_SEEN.popleft()

        parsed = None
        if body:
            try:
                parsed = json.loads(body.decode("utf-8"))
            except Exception:
                parsed = None
        messages = parsed.get("messages") if isinstance(parsed, dict) else None
        if not isinstance(messages, list):
            messages = []
        tools = parsed.get("tools") if isinstance(parsed, dict) else None
        if not isinstance(tools, list):
            tools = []
        request_id = app._dump_request_id(detail)
        if not request_id:
            request_id = app._dump_response_request_id(exc)

        outbound_fp = (app.prompt_fingerprint(messages)
                       if isinstance(parsed, dict) else (fp or {}))
        summary = {
            "schema": 1,
            "at": time.time(),
            "iso": wb_time.strftime("%Y-%m-%dT%H:%M:%S"),
            "endpoint": endpoint,
            "status": status,
            "model": model,
            "stream": bool(stream) if stream is not None else None,
            "request_id": request_id,
            "account": {
                "uid8": str(getattr(exc, "account_uid", "") or "")[:8],
                "product": str(getattr(exc, "wb_outbound_product", "") or ""),
                "realm": str(getattr(exc, "wb_outbound_realm", "") or ""),
                "proxy_slot": str(getattr(exc, "proxy_slot", "") or ""),
                "proxy_exit": str(getattr(exc, "proxy_exit", "") or ""),
            },
            "upstream_url": app._dump_url(getattr(exc, "wb_outbound_url", "")),
            "body": {
                "available": bool(body),
                "encoding": str(getattr(exc, "wb_outbound_encoding", "") or ""),
                "bytes": len(body),
                "sha256": hashlib.sha256(body).hexdigest() if body else "",
                "json": bool(isinstance(parsed, dict)),
                "n_messages": len(messages),
                "n_tools": len(tools),
                "tool_names": app._dump_tool_names(tools),
                "fingerprint_hits": app._dump_fingerprint_hits(messages),
            },
            "prompt_fingerprint": outbound_fp,
            "handler_fingerprint": fp or {},
            "messages": app._dump_message_shape(messages),
            "headers": app._dump_safe_headers(
                getattr(exc, "wb_outbound_headers", None)),
            "client_headers": app._dump_safe_headers(client_headers),
            "upstream_error": (detail or "")[:2000],
        }

        outdir = os.path.join(app.USAGE_DIR, app.DUMP_11_128_DIR)
        os.makedirs(outdir, exist_ok=True)
        stamp = wb_time.strftime("%Y%m%d-%H%M%S")
        base = "%s-%s-%s" % (stamp, app._dump_filename_part(endpoint),
                             app._dump_filename_part(request_id or body_key[:12]))
        path = os.path.join(outdir, base + ".json")
        suffix = 2
        while os.path.exists(path):
            path = os.path.join(outdir, "%s-%d.json" % (base, suffix))
            suffix += 1
        stem = os.path.splitext(os.path.basename(path))[0]
        if mode == "full" and body:
            body_name = stem + (".body.json" if isinstance(parsed, dict)
                                else ".body.bin")
            app._dump_write_bytes(os.path.join(outdir, body_name), body)
            summary["body"]["file"] = body_name
        app._dump_write_json(path, summary)
        with app._DUMP_11_128_LOCK:
            app._DUMP_11_128_SEEN.append(body_key)
        app.log("11-128 dump: %s (mode=%s, body=%d bytes)"
            % (os.path.basename(path), mode, len(body)), level="WARNING",
            tag="upstream")
        return path
    except Exception as exc2:
        try:
            app.log("11-128 dump failed: %s" % exc2, level="WARNING",
                tag="upstream")
        except Exception:
            pass
        return ""


def model_scoped_errors_penalize_account():
    """Escape hatch: restore the old "any 5xx charges the account" behaviour."""
    raw = os.environ.get("WB_MODEL_SCOPED_ERRORS_PENALIZE", "")
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def looks_like_local_network(exc):
    """这次失败是「本机没网」，还是「上游出问题」。

    两者在账号治理上必须分开：本机断网时每一次尝试都会失败，若照旧逐账号记一笔
    并把账号冷却 60 秒，等网络恢复时池子里已经全是冷却中的账号——生产上就是这么
    把 9 个能用的账号全关掉的，用户看到的是「明明测了能用，它还熔断」。
    """
    if isinstance(exc, socket.gaierror):
        return True
    codes, lower = app._network_error_details(exc)
    if codes.intersection((errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH,
                           -2, -3, -5, 100, 101, 113,
                           10050, 10051, 10065, 11001)):
        return True
    return any(marker in lower for marker in app.LOCAL_NETWORK_MARKERS)


class LocalNetworkError(Exception):
    """本机网络不通：不是账号的问题，也不是上游的问题。

    单独成一个类型，是因为调用方需要给出不同的建议（去查网线/Wi-Fi/代理，而不是
    去查账号或等上游），也因为它绝不该给账号记失败。
    """

    def __init__(self, detail=""):
        self.detail = detail or ""
        # 中英并列：日志里 grep「本机网络不可用」或 "local network unavailable" 都能
        # 命中，而 str(exc) 落到用户可见处（比如上游报错信封）时也是人话。
        super().__init__("本机网络不可用 (local network unavailable): %s"
                         % (self.detail[:200] or "DNS/路由失败"))


def exc_detail(exc, limit=180):
    """异常的可读原因（类型 + 底层文本），而不只是类型名。

    这些行原先只插值 `type(exc).__name__`，于是现场只剩一串 `URLError`：事后
    分不清那一下到底是 SSL 握手中断、连接被重置还是读超时，而这三者指向完全
    不同的根因——上游边缘在丢连接 / 连接被重置 / 连接池复用了已死的连接。
    URLError 的真实原因挂在 `.reason` 上（`str(exc)` 会包一层 `<urlopen error
    ...>`，`.reason` 才是干净的内层文本），所以优先取 `.reason`，空则退回
    `str(exc)`，再空则退回类型名，保证这一格永远有内容。
    """
    reason = getattr(exc, "reason", None)
    text = str(reason) if reason is not None else str(exc)
    text = (text or "").strip()
    if not text:
        return type(exc).__name__
    return ("%s: %s" % (type(exc).__name__, text))[:limit]


def credential_scope_phrase(detail):
    """The scope phrase the body uses, or None when it names no scope.

    ASCII phrases are anchored on word boundaries, so an identifier like
    `accountId` cannot satisfy one. The Chinese phrases are plain substrings:
    they have no word boundary to anchor to and cannot occur inside an
    identifier.
    """
    lowered = (detail or "").lower()
    for phrase in app.ACCOUNT_SCOPE_PHRASES:
        if phrase.isascii():
            if re.search(r"\b%s\b" % re.escape(phrase), lowered):
                return phrase
        elif phrase in lowered:
            return phrase
    return None


def rate_limit_code(detail):
    """The `code` field of a JSON 429 body, or None when it is not JSON.

    Checks top-level `code`, `error.code`, `error.data.code`, and `data.code`
    (upstream 14017 arrives wrapped as `{"error":{"data":{"code":14017,...}}}`).
    """
    try:
        obj = json.loads(detail)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    if obj.get("code") is not None:
        return obj.get("code")
    err = obj.get("error")
    if isinstance(err, dict):
        if err.get("code") is not None:
            return err.get("code")
        err_data = err.get("data")
        if isinstance(err_data, dict) and err_data.get("code") is not None:
            return err_data.get("code")
    data = obj.get("data")
    if isinstance(data, dict) and data.get("code") is not None:
        return data.get("code")
    return None


def rate_limit_is_trial_not_activated(detail):
    """True when a 429 says an international trial account is not activated (14017)."""
    try:
        if int(app.rate_limit_code(detail)) == app.TRIAL_NOT_ACTIVATED_CODE:
            return True
    except (TypeError, ValueError):
        pass
    text = (detail or "").lower()
    return "trial version is not yet activated" in text


def rate_limit_is_soft_shape(detail):
    """True when a 429 body names a rate limit, whatever its scope.

    Both shapes the incident environment produced are covered: the bare "usage
    exceeds frequency limit" body (229 of the 263 recorded 429s) and the intl
    code 14003 body ("too many requests"). Recognising them is what lets the
    caller answer with a window on one model rather than on the credential.
    """
    text = (detail or "").lower()
    if any(marker in text for marker in app.SOFT_LIMIT_MARKERS):
        return True
    return app.rate_limit_code(detail) in app.SOFT_LIMIT_CODES


def rate_limit_is_cap(detail):
    """True only for the upstream's quota-cap answer (code 6004).

    Tolerant on purpose: the field has only ever been seen as an integer, but
    a string form must not silently drop a real cap. Anything unparsable is
    not a cap, so the caller's persistent-disable path fails closed.
    """
    try:
        return int(app.rate_limit_code(detail)) == app.CAP_LIMIT_CODE
    except (TypeError, ValueError):
        return False


def rate_limit_is_credit_exhausted(detail):
    """True when a 429 explicitly says the account's credits are exhausted."""
    try:
        if int(app.rate_limit_code(detail)) == app.CREDIT_EXHAUSTED_CODE:
            return True
    except (TypeError, ValueError):
        pass
    text = (detail or "").lower()
    return any(marker in text for marker in (
        "credits exhausted", "credit exhausted", "insufficient credits",
        "额度已用尽", "积分已用尽"))


def rate_limit_is_account_level(detail, reset_at):
    """True only with positive evidence that the 429 is credential-scoped.

    The model-scoped form names a reset wall clock (code 6004). Treating the
    *absence* of one as account scope made every 429 without a timestamp - which
    includes the most common body the upstream sends - buy the whole credential
    a 600s cooldown doubling to 7200s, so a handful of them left every account of
    a realm cooling at once while a panel test kept reporting the credential
    healthy. Absence is evidence of nothing: the credential is parked only when
    the body itself says the limit is on the credential; everything else gets a
    window on one model, decided by the caller.

    Provisional: the phrase list is short because no captured body has shown yet
    what a genuine account-level 429 looks like, so it is meant to be re-checked
    against one rather than grown speculatively.
    """
    if reset_at is not None:
        return False
    return app.credential_scope_phrase(detail) is not None


# --- 风控连坐保护 ---------------------------------------------------------
# 社区复盘（Zhengyuuuui/workbuddy2api《封禁事件复盘与改进执行清单》）给出的
# 处置口径：看到 11140 立即停手，解封前严禁换号继续打同一台设备——设备指纹会
# 连坐。网关原来在 11140 上「冷却该号、立刻换下一个号继续同一请求」，一个请求
# 能遍历整个池子；#422 用户实测 7 个号在一次任务里全被封。下面四个开关就是这条
# 红线的代码化，默认值按「宁可少服务一会儿，也别把账号送走」取：
#   WB_RESTRICTED_403_ROTATE_MAX  一次请求最多再换几个号（默认 0 = 不换）
#   WB_RESTRICTION_WAVE_MIN       窗口内几个号被限制就整池暂停（默认 2）
#   WB_RESTRICTION_WAVE_WINDOW    连坐判定的时间窗，秒（默认 900）
#   WB_RESTRICTION_HOLD_SECONDS   整池暂停时长，秒（默认 1800；0 = 关闭暂停）
def _env_number(name, default, cast=float):
    try:
        return max(0, cast(os.environ.get(name) or default))
    except (TypeError, ValueError):
        return default


def reset_restriction_state(realm=None):
    """重置风控连坐状态。若指定 realm 则清空该区域，否则全部清空。"""
    with app._RESTRICTION_LOCK:
        if realm:
            app._RESTRICTION_EVENTS.pop(realm, None)
            app._RESTRICTION_HOLD.pop(realm, None)
        else:
            app._RESTRICTION_EVENTS.clear()
            app._RESTRICTION_HOLD.clear()


def restriction_hold_remaining(realm, now=None):
    """查询指定区域连坐暂停的剩余秒数（0 = 没有暂停）。"""
    now = time.time() if now is None else now
    with app._RESTRICTION_LOCK:
        return max(0.0, app._RESTRICTION_HOLD.get(realm, 0.0) - now)


def all_restriction_holds(now=None):
    """返回所有处于连坐暂停中的 realm 及剩余秒数（整数）。"""
    now = time.time() if now is None else now
    with app._RESTRICTION_LOCK:
        return {
            realm: max(0, int(until - now))
            for realm, until in app._RESTRICTION_HOLD.items()
            if until > now
        }


def clamp_restriction_holds(max_seconds, now=None):
    """当用户调整了暂停时长，实时截断当前现存的暂停倒计时。"""
    now = time.time() if now is None else now
    with app._RESTRICTION_LOCK:
        if max_seconds <= 0:
            app._RESTRICTION_HOLD.clear()
            return
        for realm, until in list(app._RESTRICTION_HOLD.items()):
            if until > now + max_seconds:
                app._RESTRICTION_HOLD[realm] = now + max_seconds


def note_account_restriction(realm, uid="", now=None):
    """记一次账号级封禁；若触发连坐暂停则返回暂停到的 epoch（0 = 尚未触发）。

    同一个区域内达到 RESTRICTION_WAVE_MIN 个**不同**账号被限制，判定为该区域
    遭到了设备 / 出口级别的风控连坐扫荡，全区域紧急暂停配置的 hold_seconds 秒；期间
    所有发往该区域的任何请求（open_upstream）直接快速失败，直到人工确认或时间到
    才恢复。按 uid 去重，避免同一个账号被重复探测 / 重试反复把暂停骗长。
    """
    now = time.time() if now is None else now
    uid = str(uid or "").strip() or "-"
    hold_sec = wb_settings.restriction_hold_seconds(app.ACCOUNTS_DIR)
    with app._RESTRICTION_LOCK:
        events = {key: at for key, at in app._RESTRICTION_EVENTS.get(realm, {}).items()
                  if now - at <= app.RESTRICTION_WAVE_WINDOW}
        events[uid] = now
        app._RESTRICTION_EVENTS[realm] = events
        if len(events) < app.RESTRICTION_WAVE_MIN or hold_sec <= 0:
            return 0.0
        until = max(app._RESTRICTION_HOLD.get(realm, 0.0),
                    now + hold_sec)
        app._RESTRICTION_HOLD[realm] = until
    app.log("upstream restriction wave on %s: %d account(s) restricted within %.0fs; "
        "pausing dispatch for %.0fs to avoid cross-account bans (uid %s)"
        % (realm, len(events), app.RESTRICTION_WAVE_WINDOW,
           hold_sec, uid[:8]))
    return until


def restriction_hold_message(realm, remaining):
    """整池暂停期间交给客户端的说明。"""
    return ("上游已封禁本区域账号（403 / code 11140，账号存在异常行为）。"
            "网关已暂停派发 %d 秒，避免继续换号重试导致同设备账号连坐被封。"
            "请勿换号或高频重试；按 WorkBuddy 官方渠道申诉（通常 1-3 个工作日"
            "自动解除），解封后再恢复。 Upstream banned the account(s); "
            "dispatch paused %ds to avoid further bans."
            % (int(remaining), int(remaining)))


def _persist_restriction(account):
    """把账号封禁状态落盘；失败只记日志，不影响请求路径。"""
    try:
        path = getattr(account, "path", "") or ""
        if path:
            account.save(os.path.dirname(path))
    except Exception as exc:
        app.log("account %s: restriction not persisted: %s"
            % ((getattr(account, "uid", "") or "?")[:8], exc))


def restriction_is_account_level(detail):
    """True when a 403 body says the ACCOUNT is restricted, not the content.

    实测正文：{"code":11140,"msg":"request illegal",...,"displayMsg":{"en":
    "Your account has been restricted due to unusual activity","zh":"账号存在
    异常行为，已被限制使用"}}。en 在前 zh 在后，短截断也保得住 code 与 en；
    拿不全的正文宁可漏判回内容审核路径，也不误判。
    """
    if not detail:
        return False
    if app._RESTRICTED_403_CODE_RE.search(detail):
        return True
    lowered = detail.lower()
    return any(marker in lowered for marker in app._RESTRICTION_403_MARKERS)


def _unescape_body(detail):
    """还原 JSON 转义过的响应体（`\\u5c06\\u5728` -> `将在`）。

    线上上游返回的是原始 UTF-8 中文，但中间层或某些网关会把它转成
    json.dumps 的默认转义形式。只在确实出现 `\\u` 时还原：本来就正常的
    UTF-8 中文经 unicode_escape 会被解成乱码，那比不还原更糟。
    """
    if "\\u" not in detail:
        return detail
    try:
        return detail.encode("utf-8", "surrogatepass").decode("unicode_escape")
    except Exception:
        return detail


def parse_rate_limit_reset(detail):
    """Pull the reset time out of an upstream 429 body, if it names one.

    Upstream answers code 6004 with one of two shapes:
        "... your usage will reset at 2026-09-19 18:29:03 UTC+8 ..."
        "您的使用量已超出频率限制，将在 2026-10-02 16:00:34 UTC+8 重置 ..."
    Matching only the English phrasing left every cn 429 without a reset
    time, so it read as an account-level soft limit and cooled the whole
    credential instead of parking just the throttled model - and left the
    window probe (wb_window_probe) with no reset instant to schedule against.
    Both shapes are accepted here.

    The stamp is wall-clock time in the body's own UTC offset, so it is
    converted with timegm: mktime would interpret it in the *host* timezone
    and land hours off on any machine that is not already at UTC+8.

    Returns an epoch or None. Kept tolerant on purpose: an unparseable body
    must not break the request path.
    """
    if not detail:
        return None
    text = app._unescape_body(detail)
    m = re.search(r"(?:reset at|将在)\s*(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})", text)
    if not m:
        # 措辞不认识（本地化文案、转义残留）时的兜底：上游固定把时间戳写成
        # 「YYYY-MM-DD HH:MM:SS UTC±N」，认这个搭配比认关键词稳。
        m = re.search(r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})\s*UTC[+-]\d{1,2}", text)
    if not m:
        return _parse_json_reset_at(text)
    stamp = m.group(1).replace("T", " ")
    tz = re.search(r"UTC([+-]\d{1,2})(?::?(\d{2}))?", text)
    offset = 0
    if tz:
        hours = int(tz.group(1))
        minutes = int(tz.group(2) or 0)
        offset = hours * 3600 + (minutes * 60 if hours >= 0 else -minutes * 60)
    try:
        base = calendar.timegm(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
        return base - offset
    except Exception:
        return None


def _parse_reset_epoch_value(value):
    try:
        if isinstance(value, bool) or value is None:
            return None
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if num > 1e11:
        num /= 1000.0
    if not (0 < num <= app.RATE_LIMIT_RESET_MAX):
        return None
    return num


def _parse_json_reset_at(detail):
    if not detail or "{" not in detail:
        return None
    start = detail.find("{")
    end = detail.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(detail[start:end + 1])
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    candidates = [data.get("resetAt"), data.get("reset_at")]
    extra = data.get("extra")
    if isinstance(extra, dict):
        candidates.extend([extra.get("resetAt"), extra.get("reset_at")])
    for cand in candidates:
        epoch = _parse_reset_epoch_value(cand)
        if epoch is not None:
            return epoch
    return None


def parse_retry_after(headers, now=None):
    """Parse numeric Retry-After seconds from HTTP headers into an epoch."""
    if not headers:
        return None
    raw = None
    try:
        raw = headers.get("Retry-After")
        if raw is None:
            raw = headers.get("retry-after")
    except Exception:
        raw = None
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        delay = float(s)
    except (TypeError, ValueError):
        return None
    if not (0 < delay <= 86400):
        return None
    if now is None:
        now = time.time()
    return now + delay


def rate_limit_reset_at(exc):
    """这次 429 的绝对恢复时刻（epoch 秒），拿不到就回 None。

    优先用上游正文里写的墙钟（只有 6004 会写），否则由调用方按本地冷却窗口
    算出并塞进 `reset_at`。两者都拿不到时不编造——客户端退回只看 Retry-After。
    """
    # 两个来源都过同一道筛子（见 _usable_reset_epoch）：过去的值、越界的值、
    # 非数字一律丢掉。裸 int() 会把 now+0.4 截成当前这一秒，客户端拿到一个
    # 「已经过去」的时刻照着重试，等于没等。
    epoch = app._usable_reset_epoch(getattr(exc, "reset_at", None))
    if epoch is not None:
        return epoch
    return app._usable_reset_epoch(
        app.parse_rate_limit_reset(getattr(exc, "detail", "") or ""))


def _usable_reset_epoch(reset_at, now=None):
    """把一个候选恢复时刻收敛成可以对外宣称的 epoch，不可用就回 None。

    三道筛子，缺一条都会让客户端拿到一个照做就错的时刻：

      * 不是数字（`"abc"`、`None`）—— 丢掉；
      * 已经过去 —— 丢掉。上游时钟慢、或者一条陈旧响应被重放时，正文里的墙钟
        会落在过去；此时「再等 60 秒」和「304 天前就恢复了」同时出现在一个响应
        里，客户端只会选一个信，而两个都不对；
      * 远得离谱（超过 2100 年）—— 丢掉。这个范围也正好挡掉 `time.gmtime()`
        的越界：Windows 上越界抛的是 `OSError`（errno 22），而 `strftime` 的
        调用点如果漏捕，整条 429 响应会连一个字节都发不出去——这与
        `parse_rate_limit_reset` 自己「坏正文不许打断请求路径」的契约冲突。
    """
    if not reset_at:
        return None
    try:
        value = float(reset_at)
    except (TypeError, ValueError, OverflowError):
        return None
    # 写成一条完整的谓词，而不是 `value <= 0 or value > MAX`：NaN 与任何数
    # 比较都是 False，两条各写各的时候 NaN 会溜过去，落到 int(nan) 抛
    # ValueError，把一条本来正常的 429 变成没有响应。
    if not (0 < value <= app.RATE_LIMIT_RESET_MAX):
        return None
    if now is None:
        now = time.time()
    # 向上取整：`int()` 会把 `now + 60` 截掉小数部分，对外宣称的时刻因此可能
    # 落在 now 之前最多一秒。
    epoch = int(value)
    if epoch < value:
        epoch += 1
    if epoch <= int(now):
        # 已经过去（或就是这一秒）——丢掉，交给调用方回落到它自己的冷却窗口。
        # 不在这里「补到下一秒」：那等于凭空造一个恢复时刻，而本模块的立场是
        # 宁可不说也不说错的。
        return None
    return epoch


def _iso_utc(epoch):
    """epoch → ISO-8601 UTC。调用方保证 epoch 已经被 _usable_reset_epoch 收过。

    429 天然是突发的（限流本身就是突发），同一次响应里正文和响应头各要一份
    同一个时间戳，所以格式化只做一次（仓库里 build_usage 对 strftime 也有
    同样的缓存处理）。
    """
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def rate_limit_headers(reset_at):
    """429 上除了 Retry-After 之外还要带的头。

    `Retry-After` 只回答「等多久」，而下游真正需要的是「等到什么时候」：
    多 worker / 多进程的客户端各自记一份相对时间，各自漂移；任务被转交给
    别的进程后相对时间直接失效。所以再给两个绝对量：

      * `X-RateLimit-Reset`    —— epoch 秒（GitHub 等 API 的通行口径；OpenAI
        自家那两个头是 "1s" 形式的时长字符串，别与它混用）
      * `X-RateLimit-Reset-At` —— ISO-8601 UTC，人眼和日志都能直接读

    拿不到可用时刻时一个都不发，绝不用「现在 + 猜测」凑一个出来：一个错的
    恢复时刻比没有更糟，客户端会照着它睡过头或提前撞墙。
    """
    epoch = app._usable_reset_epoch(reset_at)
    if epoch is None:
        return []
    return [("X-RateLimit-Reset", str(epoch)),
            ("X-RateLimit-Reset-At", app._iso_utc(epoch))]


def rate_limit_reset_note(reset_at):
    """给 429 正文补一句「什么时候恢复」，没有可用时刻时回空串。

    有些客户端只把 message 打给人看、完全不解析响应头（curl、日志、各类
    脚本）。头里有的信息，正文里也写一遍，读日志的人就不必再去翻响应头。
    """
    epoch = app._usable_reset_epoch(reset_at)
    if epoch is None:
        return ""
    return " (resets at %s)" % app._iso_utc(epoch)


def upstream_timeouts():
    """(header, idle) seconds for the chat upstream socket.

    header covers connect/TLS/first byte; idle bounds each mid-stream
    read, so active data keeps the connection alive while a silent
    stream fails out and releases its in-flight lease. There is no
    total-duration cap, matching the panel project's semantics.
    """
    try:
        cfg = wb_settings.upstream_config(app.ACCOUNTS_DIR)
    except Exception:
        cfg = None
    header = 120.0
    idle = 300.0
    if isinstance(cfg, dict):
        try:
            header = float(cfg.get("header_timeout_seconds") or header)
        except (TypeError, ValueError):
            pass
        try:
            idle = float(cfg.get("idle_timeout_seconds") or idle)
        except (TypeError, ValueError):
            pass
    return max(1.0, header), max(1.0, idle)


def _apply_stream_idle_timeout(response, seconds):
    """Switch the upstream socket to the mid-stream idle timeout.

    urllib's timeout covers the initial request; the same socket is then
    read for the whole SSE stream. Setting the socket timeout to the idle
    value bounds each read instead of the whole stream. Best-effort: an
    unknown socket shape keeps the header timeout.
    """
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return False
    if seconds <= 0:
        return False
    fp = getattr(response, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is None:
        sock = getattr(fp, "_sock", None)
    if sock is None:
        return False
    try:
        sock.settimeout(seconds)
        return True
    except Exception:
        return False


def schedule_window_probe(account, model, reset_at, cap=False, cap_at=0.0):
    """把上游给出的重置时刻登记给窗口探针（wb_window_probe）。

    上游的额度窗口按首次请求起算，到点无人请求就不会开始新一轮，所以这个
    时刻要在后台被主动用掉，而不是只当作一段冷却。登记本身不能影响请求
    路径：任何异常都只写日志，本次 429 照常换号重试。

    `cap` 说明这条窗口是上游 6004 判定额度用满；连同撞线时刻一起落盘，
    于是**任何模型**（不只免费模型）重启后仍然知道"这是配额用尽、撞线于
    何时"，面板不会把它误写成一次临时限流（issue #668）。
    """
    if not reset_at or account is None or not model:
        return False
    # 以池子的目录为准：--accounts-dir / Docker 卷会把它指到别处，而
    # ACCOUNTS_DIR 只是启动默认值。登记目录必须和 run_due() 读的目录一致，
    # 否则窗口登记在一处、执行在另一处，探针永远不触发。
    accounts_dir = getattr(app.POOL, "dir", "") or app.ACCOUNTS_DIR
    try:
        import wb_window_probe
        return wb_window_probe.schedule(accounts_dir, account.uid, model, reset_at,
                                         cap=cap, cap_at=cap_at)
    except Exception as exc:
        app.log("window probe schedule failed: %s" % exc)
        return False


def _fallback_model_catalog(realm):
    """Return (available_models, free_models) for model fallback without network I/O."""
    r = realm if realm in ("intl", "cn") else "intl"
    free = list(app.free_model_candidates(r))
    free_set = app.free_models_by_realm().get(r) or set()
    for mid in sorted(free_set):
        if mid not in free and app.is_chat_model(mid):
            free.append(mid)
    available = list(free)
    seen = set(available)
    sources = [(app._models_cache.get(r) or {}).get("data") or []]
    cached = app.read_cached_remote_catalog(r)
    if cached:
        sources.append(list((cached[1] or {}).items()))
    sources.append(getattr(
        wb_catalog, "STATIC_CN_MODELS" if r == "cn" else "STATIC_INTL_MODELS",
        getattr(wb_catalog, "STATIC_MODELS", []),
    ))
    for source in sources:
        for entry in source or ():
            if isinstance(entry, tuple):
                mid = entry[0]
            else:
                mid = entry.get("id") if isinstance(entry, dict) else None
            mid = str(mid or "").strip()
            if not mid or mid in seen or not app.is_chat_model(mid):
                continue
            seen.add(mid)
            available.append(mid)
    return available, free
