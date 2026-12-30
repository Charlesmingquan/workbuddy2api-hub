"""Classic upstream selection, retries and pool readiness. See wb_proxy for runtime composition."""

import time
import urllib.error
import urllib.request
import wb_accounts
import wb_egress
import wb_go_outbound
import wb_identity
import wb_model_fallback
import wb_pool_scope
import wb_pool_text
import wb_rescue
import wb_settings
import wb_upstream_pool


def initialize(runtime):
    global app
    app = runtime



def open_upstream(payload, session_key=None, target_realm=None, prebuilt_body=None,
                  allow_product_switch=True,
                  pin_account=None, defer_egress_success=False,
                  allowed_accounts=None, allowed_models=None, extra_exclude=None,
                  native_prepare=None, allow_model_fallback=True, routing_order=None):
    realm = target_realm or app.detect_model_realm(payload.get("model")) or app.CURRENT_REALM
    # Native leases own their own admission and release cycle.
    guard = None if native_prepare is not None else wb_accounts.CreditGuard(app, realm)
    try:
        result = _open_upstream(payload, session_key, realm, prebuilt_body, allow_product_switch,
                                pin_account, defer_egress_success, allowed_accounts, allowed_models,
                                extra_exclude, native_prepare, guard,
                                allow_model_fallback=allow_model_fallback)
        if guard and guard.held:
            guard.bind_response(result[0])
        return result
    except BaseException:
        if guard:
            guard.release()
        raise


def _open_upstream(payload, session_key, realm, prebuilt_body, allow_product_switch,
                   pin_account, defer_egress_success, allowed_accounts, allowed_models,
                   extra_exclude, native_prepare, guard, allow_model_fallback=True):
    # Refresh the daily guards before picking. The scan underneath is
    # incremental and TTL-cached, so this is a stat() plus a cached dict on
    # the hot path, and an account parked by any of the guards is skipped
    # like any other unusable one. One call covers all three guards: they
    # share the same fold, and calling them separately paid for it three
    # times on every request.
    app.apply_daily_guards()
    app.apply_reserve_credits()
    # 剩余用量优先调度（开关默认关）：把「估计剩余接近耗尽」的 (账号, 模型)
    # 权重推给池，让它们先接单。只在开关打开时读剩余估算（载荷有短 TTL，热路径
    # 上是缓存命中）；关着时推空表，把上一次可能留下的权重清掉，下一个请求就
    # 回到与从前逐字节一致的纯轮询。
    if app.POOL is not None:
        app.POOL.apply_remaining_weights(
            app.remaining_schedule_weights() if app.remaining_priority_enabled() else None)
    requested_model = str(payload.get("model") or "")
    model = app.intl_model_alias(requested_model, realm)
    texts, _ = app._ensure_pools()
    # Read prompt mode & 6004 fallback config once per request.
    prompt_mode = app.prompt_mode_config().get("mode") or "passthrough"
    rescue_allowed = (prompt_mode != "custom")
    raw_messages = payload.get("messages") if isinstance(payload, dict) else None
    raw_tools = payload.get("tools") if isinstance(payload, dict) else None
    try:
        fb_cfg = wb_settings.model_fallback_config(app.ACCOUNTS_DIR)
    except Exception:
        fb_cfg = {"enabled": False, "auto_chain": False, "chains": {}}
    # The routing control center can move the cross-realm stage ahead of this
    # one: the caller then drives the model chain itself, so this run must let
    # the 6004 / quota error escape as RateLimited instead of hopping models.
    fb_enabled = bool(fb_cfg.get("enabled")) and allow_model_fallback

    # Only pass `allowed` when the request actually carries a restriction: a
    # stub pool in tests (and any external pool implementation) keeps its old
    # count_ready signature for the unrestricted path.
    def _texts_count_ready(target_model):
        if texts is None:
            return 1
        kwargs = {"model": target_model, "refresh": False}
        if allowed_accounts is not None:
            kwargs["allowed"] = allowed_accounts
        try:
            return texts.count_ready(realm, **kwargs)
        except TypeError as exc:
            if "refresh" not in str(exc):
                raise
            kwargs.pop("refresh", None)
            return texts.count_ready(realm, **kwargs)

    def _pick_fallback_model(current_model, visited_set):
        if not fb_enabled:
            return ""
        avail, free = ([], [])
        if fb_cfg.get("auto_chain"):
            try:
                avail, free = app._fallback_model_catalog(realm)
            except Exception:
                avail, free = ([], [])
        chains_map = fb_cfg.get("chains") or {}
        cands = wb_model_fallback.resolve_candidates(
            current_model,
            chains_map,
            auto_chain=False,
            visited=visited_set,
        )
        if (not cands and fallback_hops == 0
                and requested_model and requested_model != current_model):
            # Also match chains keyed by the client-facing model name before
            # intl_model_alias() rewrote it (e.g. deepseek-v4.1-flash -> -sg).
            cands = wb_model_fallback.resolve_candidates(
                requested_model,
                chains_map,
                auto_chain=False,
                visited=visited_set,
            )
        if fb_cfg.get("auto_chain"):
            auto_cands = wb_model_fallback.resolve_candidates(
                current_model,
                {},
                auto_chain=True,
                available_models=avail,
                free_models=free,
                visited=set(visited_set) | set(cands),
            )
            cands = list(cands) + list(auto_cands)
        visited_low = {str(m or "").strip().lower() for m in visited_set}
        other_realm = "cn" if realm == "intl" else "intl"
        for cand in cands:
            resolved = app.intl_model_alias(cand, realm)
            if not resolved or not wb_model_fallback.is_callable_model(resolved):
                continue
            if resolved.lower() in visited_low or cand.lower() in visited_low:
                continue
            if app.is_model_banned(resolved) or app.exclusive_realm(resolved) == other_realm:
                continue
            if allowed_models:
                key_stub = {"models": allowed_models}
                if not (wb_settings.key_allows_model(key_stub, cand)
                        or wb_settings.key_allows_model(key_stub, resolved)):
                    continue
            if pinned is not None:
                if not pinned.ready(model=resolved):
                    continue
            elif texts is not None:
                if _texts_count_ready(resolved) <= 0:
                    continue
            return resolved
        return ""

    initial_model = model
    visited_models = {m for m in (model, requested_model) if m}
    fallback_hops = 0

    pinned = pin_account if pin_account is not None else app.pinned_account()
    if pinned is not None:
        if texts is not None:
            try:
                texts.require(pinned)
            except wb_pool_scope.ScopeViolation as exc:
                raise app.PinnedAccountError(403, str(exc), pinned.uid)
            except wb_pool_text.PoolBoundaryBlocked as exc:
                raise app.PinnedAccountError(503, str(exc), pinned.uid)
        if allowed_accounts is not None and pinned.uid not in allowed_accounts:
            raise app.PinnedAccountError(
                403, "pinned account '%s' is not allowed by this API key"
                % app.pinned_ref(), pinned.uid)
        if pinned.realm != realm:
            raise app.PinnedAccountError(
                409, "pinned account '%s' belongs to realm %s, request targets %s"
                % (app.pinned_ref(), pinned.realm, realm), pinned.uid)
        if not pinned.ready(model=model):
            alt = (_pick_fallback_model(model, visited_models)
                   if (fb_enabled and pinned.blocked_by_model_cooldown(model))
                   else "")
            if alt:
                app.log("pinned account %s model '%s' in 6004/cooldown -> falling back to '%s'"
                    % (pinned.uid[:8], model, alt))
                model = alt
                visited_models.add(model)
                fallback_hops += 1
            else:
                raise app.PinnedAccountError(
                    503, "pinned account '%s' is not usable right now: %s"
                    % (app.pinned_ref(), pinned.unavailable_reason(model)), pinned.uid)
    # 连坐保护：同一区域刚有账号被上游封禁，整池暂停派发。这里直接快速
    # 失败、一个上游请求都不发——继续打只会把同一台设备上的其他账号也送走。
    hold = app.restriction_hold_remaining(realm)
    if hold > 0:
        raise app.RateLimited(None, "upstream account restriction in effect",
                          wait=int(hold) + 1,
                          message=app.restriction_hold_message(realm, hold),
                          reset_at=time.time() + int(hold) + 1)
    # 复用调用方已建好的 body：/v1/chat/completions 在进这里之前已经 build 过
    # 一次（那次的产物只用于一行日志和 prompt_fingerprint），此前这里会为同一
    # 个 payload 再建一遍，大请求实测白付 ~13.6ms/请求。403 降级重试时仍按
    # payload 重建（degrade 会切换 prompt 模式，必须拿到新 body）。
    upstream_body = (prebuilt_body if prebuilt_body is not None
                     else app.build_upstream_body(payload))
    if upstream_body.get("model") != model:
        # prebuilt_body is built from the client payload before open_upstream
        # is called. Copy before changing it so callers can safely reuse their
        # object across retries, and so the client-visible model never changes.
        upstream_body = dict(upstream_body)
        upstream_body["model"] = model
    base_upstream_body = upstream_body
    rescue_key_cache = {}

    def _current_rescue_key():
        if model not in rescue_key_cache:
            rescue_key_cache[model] = wb_rescue.rescue_key(
                realm, model, prompt_mode, raw_messages, raw_tools)
        return rescue_key_cache[model]

    rescue_stage = 0
    rescue_from_cache = False
    # PATCHED-BY-OPS: 客户端未提供会话标识时，用对话稳定前缀兜底。
    # 位置放在 build_upstream_body 之后，保证键与真正发往上游的消息一致
    # （该函数可能在最前面插入 SYSTEM_PROMPT）。affinity_page 只在超限对话上
    # 有值（页内轮转），客户端自带会话键的请求不参与。
    affinity_page = None
    if not session_key:
        session_key, affinity_page = app.affinity_route(upstream_body.get("messages"))
        if session_key and app.AFFINITY_DEBUG:
            app.log("affinity: derived %s for %d msgs"
                % (session_key, len(upstream_body.get("messages") or [])))
    # 一轮 user send 的 request id：官方 CLI 在这一轮的所有请求（含重试/换号）
    # 复用同一个 X-Conversation-Request-ID / X-Root-Request-ID，只有 message id
    # 每请求新生成（见 wb_identity.new_turn_request_id）。生成在重试循环外，
    # 循环里只把它传给身份构造；桌面端 / VSCode 分支不消费它，行为不变。
    turn_request_id = wb_identity.new_turn_request_id()
    ready_total = _texts_count_ready(model)
    total = 1 if pinned is not None else max(1, ready_total)
    tried = set(extra_exclude or ())
    # 这一轮请求已经记过账的账号：重试轮（transient_hits 后 tried.clear() 整池
    # 重轮）会把同一个账号再挑一遍，若每次都记，一次请求就能给同一个账号记上
    # 好几笔 fails/degrade——池子越空、重轮越频繁，越容易把一个刚抖了一下的
    # 账号直接推过熔断阈值。一次请求对一个账号最多记一次。
    charged = set()
    # A 401 may simply mean the access token expired before its JWT clock did.
    # Refresh at most once per account per request, then retry that same
    # account instead of silently rotating away from a recoverable credential.
    refreshed = set()
    refresh_uid = None

    def pool_account(uid):
        """Look up one account by uid; test pools only expose an accounts list."""
        if app.POOL is None:
            return None
        getter = getattr(app.POOL, "get", None)
        if getter is not None:
            return getter(uid)
        for candidate in getattr(app.POOL, "accounts", ()) or ():
            if candidate.uid == uid:
                return candidate
        return None

    def charge_account(account, message, unknown):
        """给账号记一笔失败，一次请求最多记一笔（见上面的 charged）。"""
        if account.uid in charged:
            return False
        charged.add(account.uid)
        if unknown:
            account.note_unknown_failure(message)
        else:
            account.note_failure(message)
        return True

    last_error = None
    last_uid = None
    last_429 = None
    last_429_detail = ""
    last_403_detail = ""
    transient_hits = 0
    degraded_retried = False
    param_invalid_retried = False
    trial_activated_uids = set()
    # 一次请求里因为 11140 换过的号数：默认 0，即第一个号被限制就停手。
    restricted_rotations = 0
    # 本机断网的次数：这一轮里只要出现过，最终报错就按「网络不可用」报，不按
    # 「上游不稳」报——两者的处置完全相反（去查本机网络 vs 去查账号/上游）。
    local_net_hits = 0
    # Read once per request, not per attempt: this is a panel setting, and a
    # settings read on every retry would be pure overhead.
    auto_switch = (app.auto_switch_product_enabled()
                   if allow_product_switch and pinned is None else False)
    # Panel parity: header/idle timeouts are read once per request, not
    # once per retry, so a settings read never lands in the retry loop.
    header_timeout, idle_timeout = app.upstream_timeouts()
    # Same treatment for the egress-level backoff switch (issue #271): one read
    # per request, and when it is off the retry loop below is byte-for-byte the
    # old path.
    egress_backoff = wb_settings.egress_backoff_enabled(app.ACCOUNTS_DIR)
    # 同一段出口在一次请求里只记一次：重试轮（tried.clear() 之后整池重轮）会把
    # 同一个账号 / 同一段出口再挑一遍，若每次都记，一次请求就能把共享计数器推高
    # 好几步——那正是 issue #271 里「一次请求给同一账号记好几笔」的另一半。已经
    # 记过的那一段沿用同一段退避，不重复记。
    egress_wait = {}

    def charge_egress(url, proxy):
        key = wb_upstream_pool.egress_key(url, proxy)
        if key not in egress_wait:
            egress_wait[key] = wb_egress.note_transient(key)
        return egress_wait[key]

    max_attempts = (1 if pinned is not None else
                    max(2, total) + 1 + (app.MAX_PRODUCT_SWITCHES if auto_switch else 0))
    # 官方 VSCode 扩展的 X-Conversation-ID 是 32hex、会话稳定；网关没有会话
    # 映射，至少保证同一次 open_upstream（含换号重试）里是同一个 id。桌面端 /
    # CLI 分支保持原行为（每次尝试各自新生成带连字符的 UUID），不受影响。
    vscode_conversation_id = wb_identity.new_message_id()
    # 每次失败都把【出错的那个账号】从这段对话的历史里降级（demote），而不是
    # 忘掉整段对话：重选时优先回到还留着这段前缀的暖号（见 SessionAffinity），
    # 一次大 prompt 的冷启动比重选一次账号贵得多。
    # 账号级并发上限（可选，默认关）用到的「名额已满」账号。它与 tried 分开：
    # tried 记的是「这一轮试过且失败」的账号，busy 只是「此刻没空」，等它的请求
    # 结束后这个账号完全可用，不该被当成失败账号影响熔断或亲和。
    busy = set()
    # 当前这一轮已经占住、但还没交给调用方的账号名额。任何失败路径都要归还
    # （循环开头统一处理），成功路径把它绑到响应对象上后置空。
    slot_held = None
    deferred = []
    guard_denied = set()
    check_binding = bool(guard and session_key and (
        guard.config.get("new_session") or guard.config.get("precheck") or guard.config.get("stale_hours")))
    affinity = getattr(app.POOL, "affinity", None)
    warm = set(affinity.recent(session_key)) if check_binding and affinity else set()

    def pick_account():
        """按当前 exclude/busy 选一个账号，并占住它的在飞名额。

        即使不限额也追踪在途请求，确保运行中调低上限时计数准确。
        """
        nonlocal busy
        while True:
            exclude = tried | busy | guard_denied
            kwargs = dict(realm=realm, session_key=session_key,
                          exclude=exclude, model=model, page=affinity_page)
            if allowed_accounts is not None:
                kwargs["allowed"] = allowed_accounts
            if check_binding:
                deferred.clear()
                kwargs["defer_bind"] = deferred
            candidate = texts.pick_for_session(**kwargs) if texts else None
            if candidate is None:
                return None
            if app.account_slot_acquire(candidate, track_unlimited=True):
                return candidate
            busy.add(candidate.uid)
            if len(busy) >= max(1, total):
                # 池子里每个可用账号都满了：不再空转，交给上层排队/报错。
                return None

    attempt = 0
    saw_6004 = False

    def _prepare_model_body():
        nonlocal upstream_body, rescue_stage, rescue_from_cache
        rescue_stage = 0
        rescue_from_cache = False
        if rescue_allowed and not app.CONTENT_RESCUE.is_empty():
            cached_stage = app.CONTENT_RESCUE.get(_current_rescue_key())
            if cached_stage > 0:
                upstream_body = wb_rescue.apply_rescue_stage(
                    base_upstream_body, cached_stage)
                rescue_stage = cached_stage
                rescue_from_cache = True
                return
        upstream_body = base_upstream_body

    _prepare_model_body()
    while True:
        while True:
            if guard:
                guard.release()
            attempt += 1
            if attempt > max_attempts:
                break
            # 上一轮拿到的名额如果没被交出去（任何 continue/break 都意味着这次尝试
            # 没把响应交给调用方），在这里统一归还。成功路径会在 return 前把它绑到
            # 响应对象上并清空这个标记，所以只有失败路径会走到这里。
            if slot_held is not None:
                app.account_slot_release(slot_held)
                slot_held = None
            if pinned is not None:
                account = pinned if pinned.uid not in tried else None
                # 固定账号（/u/<ref>/ 路由、流式中断后的原地重连）也要占名额，
                # 否则下一轮开头的统一归还就会释放一个从未占过的名额。固定账号没有
                # 「换一个」的余地，所以名额被占满时短暂等待，等不到就报池子忙。
                if account is not None:
                    got = app.account_slot_acquire(account, track_unlimited=True)
                    waited = 0.0
                    while not got and waited < app.ACCOUNT_SLOT_WAIT_MAX:
                        time.sleep(0.05)
                        waited += 0.05
                        got = app.account_slot_acquire(account, track_unlimited=True)
                    if not got:
                        busy.add(account.uid)
                        account = None
            elif refresh_uid is not None:
                account = pool_account(refresh_uid)
                refresh_uid = None
                # 令牌刷新后的原地重试同样是「固定账号」：占不到名额就等，等不到
                # 就放弃这一次尝试，不能凭空释放一个没占过的名额。
                if account is not None:
                    got = app.account_slot_acquire(account, track_unlimited=True)
                    waited = 0.0
                    while not got and waited < app.ACCOUNT_SLOT_WAIT_MAX:
                        time.sleep(0.05)
                        waited += 0.05
                        got = app.account_slot_acquire(account, track_unlimited=True)
                    if not got:
                        busy.add(account.uid)
                        account = None
            else:
                account = pick_account()
            if (account is None and pinned is None
                    and (transient_hits or local_net_hits)):
                # Pool rotation is bookkeeping, not an upstream attempt. Re-pick
                # in this iteration so a two-account pool keeps its third request.
                # Local DNS/route failures need the same bounded retry path.
                tried.clear()
                time.sleep(min(1.5 * (transient_hits or local_net_hits), 3.0))
                account = pick_account()
            if account is None:
                break
            if account.realm != realm:
                if session_key and app.POOL: app.POOL.affinity.demote(session_key, account.uid)
                app.account_slot_release(account)
                continue
            if guard:
                try:
                    admitted = guard.admit(account, model, upstream_body,
                                           new_session=account.uid not in warm)
                except BaseException:
                    app.account_slot_release(account)
                    raise
                if not admitted:
                    app.account_slot_release(account)
                    if pinned is not None:
                        raise app.PinnedAccountError(503, "credit_guard: pinned account unavailable",
                                                     account.uid)
                    if account.uid in guard_denied:
                        break
                    guard_denied.add(account.uid)
                    attempt -= 1  # Local denial did not send an upstream request.
                    continue
            tried.add(account.uid)
            last_uid = account.uid
            slot_held = account
            cfg = wb_accounts.get_realm_config(account.realm)
            chat_url = account.chat_base_url() + app.CHAT_PATH
            # The cache key is account scoped, so it is rebuilt per candidate rather
            # than once up front. Opt-in only: measurement showed the upstream
            # caches prefixes without it (see prompt_cache_key_enabled).
            if app.prompt_cache_key_enabled():
                attempt_body = app.inject_prompt_cache_key(upstream_body, account.uid, session_key)
            else:
                attempt_body = upstream_body
            if account.realm == "cn" and isinstance(attempt_body.get("tools"), list):
                attempt_body = dict(attempt_body)
                attempt_body["tools"] = [dict(tool, function=dict(tool["function"]))
                                         if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
                                         else tool for tool in attempt_body["tools"]]
                app.inline_kimi_tool_schemas(attempt_body)
            # 官方 CLI 的 chat 请求体（见 wb_identity）：gzip（RequestBodyGzip=true，
            # 带 Content-Encoding: gzip）+ 注入 cache_retention=long；Responses API
            # 的字段 / 客户端 metadata 不带。VSCode 官方主 chat 也默认 gzip
            # （RequestBodyGzip=true → executeByMode → createCustomFetch 压缩）。
            cli_identity = account.is_cli_identity()
            vscode_identity = account.product == wb_identity.PRODUCT_VSCODE
            if cli_identity:
                attempt_body = {k: v for k, v in attempt_body.items()
                                if k not in wb_identity.CLI_BODY_DROP_FIELDS}
                attempt_body["cache_retention"] = wb_identity.CLI_CACHE_RETENTION
            # 会话头族（X-Conversation-ID / -Request-ID）的语义见 wb_identity：桌面端
            # 官方客户端同一会话复用同一个 id：桌面端 / CLI 按 (账号, 会话键) 稳定
            # 派生（#448），客户端没给会话键时保持每请求新生成；VSCode 按官方
            # BaseAgent 的 32hex 形态每请求新生成，并带 X-Model-ID。
            # 缺了这套头上游的渠道校验会回 400 / code 11-128（conversation id
            # missing）。跨账号重试时按账号各自派生，不会把两个号串到同一个会话上。
            # 重试换号时 session_key / turn_request_id / vscode_conversation_id 都不变。
            if account.product == wb_identity.PRODUCT_VSCODE:
                conv_id = vscode_conversation_id
            elif session_key:
                conv_id = wb_identity.conversation_id_for(account.uid, session_key)
            else:
                conv_id = None
            renew = wb_accounts.prepare_refresh(account)
            req_headers = account.headers(
                purpose="chat", session_key=session_key,
                turn_request_id=turn_request_id, model=model,
                conversation_id=conv_id)
            desktop_compat = (
                account.product == wb_identity.PRODUCT_DESKTOP
                and wb_identity.desktop_chat_compat_enabled(getattr(account, "accounts_dir", None))
            )
            if desktop_compat:
                attempt_body = wb_identity.inject_conversation_fields(
                    attempt_body, req_headers.get("X-Conversation-Request-ID"))
            if cli_identity or account.product == wb_identity.PRODUCT_DESKTOP:
                extras_cli_ver = (
                    wb_identity.cli_version() if cli_identity
                    else (wb_identity.DESKTOP_CLI_CN if account.realm == "cn"
                          else wb_identity.DESKTOP_CLI_INTL)
                )
                attempt_body = wb_identity.inject_client_extras(
                    attempt_body,
                    cli_version=extras_cli_ver,
                    conv_id=req_headers.get("X-Conversation-ID"),
                    turn_request_id=req_headers.get("X-Conversation-Request-ID"),
                )
            attempt_data = app.encode_upstream_body(attempt_body)
            if cli_identity or vscode_identity or desktop_compat:
                attempt_data = wb_identity.gzip_body(attempt_data)
                req_headers["Content-Encoding"] = wb_identity.REQUEST_CONTENT_ENCODING
            req = urllib.request.Request(chat_url, data=attempt_data, method="POST",
                                         headers=req_headers)
            req.wb_exact_headers = list(req_headers.items())
            if native_prepare is not None:
                # Ownership of the account slot passes to the lease here.
                native_prepare(payload, session_key, account, model, app.upstream_effort_of(upstream_body, model),
                               chat_url, req_headers, attempt_data, header_timeout, idle_timeout)
                raise AssertionError("native_prepare returned without a plan")
            try:
                resp = wb_go_outbound.urlopen(
                    req, kind="chat", timeout=header_timeout, proxy=account.proxy,
                    fallback=lambda: wb_accounts.urlopen(req, timeout=header_timeout,
                                                         proxy=account.proxy))
                # 流式「正文响应超时」= 首包后相邻数据之间的最大空闲；
                # 非流式在 _chat_nonstream_response 里用同一个配置做总预算。
                try:
                    idle_timeout = float(wb_settings.stream_idle_timeout(
                        app.ACCOUNTS_DIR, model,
                        (upstream_body or {}).get("reasoning_effort") or ""))
                except Exception:
                    pass
                app._apply_stream_idle_timeout(resp, idle_timeout)
                account.note_success(model=model)
                if rescue_allowed and rescue_stage > 0 and fallback_hops == 0:
                    app.CONTENT_RESCUE.remember(_current_rescue_key(), rescue_stage)
                if egress_backoff and not defer_egress_success:
                    # This outbound path just served a request, so its transient
                    # streak is over (same rule as the account's note_success).
                    # Callers that read the body afterwards defer this to the end
                    # of the read: a stream that dies mid-body is not a success.
                    wb_egress.note_success(
                        wb_upstream_pool.egress_key(chat_url, account.proxy))
                app.reset_switch_counter(account, model)
                # 名额交给响应对象：它一直占到上游 body 读完/关掉为止（流式回复拿到
                # 头之后还要读几十秒，那段时间上游仍算这个账号在跑）。绑定后本地
                # 标记置空，循环开头就不会再重复归还。
                if account.uid in deferred and affinity:
                    affinity.bind(session_key, account.uid)
                app.bind_account_slot_to_response(resp, account)
                try:
                    resp._wb_account_uid = account.uid
                except Exception:
                    pass
                if model != requested_model:
                    try:
                        resp._wb_billed_model = model
                    except Exception:
                        pass
                if fallback_hops > 0:
                    try:
                        resp._wb_fallback_from = initial_model
                        resp._wb_fallback_stage = "model_fallback"
                        resp._wb_fallback_hops = fallback_hops
                    except Exception:
                        pass
                slot_held = None
                # The third element is the reasoning effort this request ran at: the
                # body is rebuilt per attempt, but the effort is a property of the
                # model and the request, and the callers record it on the usage row.
                return resp, account, app.upstream_effort_of(upstream_body, model)
            except urllib.error.HTTPError as exc:
                # 归因（#743）：所有 HTTPError 分支共用，exit 的 raise 路径也能
                # 带回实际账号与出口；400 分支因此不再需要单独补一次。
                try:
                    exc.account_uid = account.uid
                    exc.proxy_slot = account.proxy_slot
                    exc.proxy_exit = app.egress_exit(account.proxy)
                    if app.dump_11_128_mode():
                        exc.wb_outbound_body = attempt_data
                        exc.wb_outbound_encoding = (
                            "gzip" if (cli_identity or vscode_identity or desktop_compat) else "identity")
                        exc.wb_outbound_headers = dict(req_headers)
                        exc.wb_outbound_url = chat_url
                        exc.wb_outbound_product = getattr(account, "product", "")
                        exc.wb_outbound_realm = getattr(account, "realm", "")
                except Exception:
                    pass
                if exc.code == 429:
                    try:
                        detail = app.read_http_error(exc, 600).decode("utf-8", "replace")
                    except Exception:
                        detail = ""
                    if (account.realm == "intl"
                            and account.uid not in trial_activated_uids
                            and app.rate_limit_is_trial_not_activated(detail)):
                        trial_activated_uids.add(account.uid)
                        act = wb_accounts.activate_intl_trial(account)
                        if act.get("activated"):
                            app.log("account %s trial activated on 429/14017 "
                                "(country=%s trial_claimed=%s), retrying"
                                % (account.uid[:8], act.get("country") or "-",
                                   bool(act.get("trial_claimed"))))
                            tried.discard(account.uid)
                            if pinned is None and pool_account(account.uid) is not None:
                                refresh_uid = account.uid
                            attempt -= 1
                            continue
                        app.log("account %s 429/14017 trial activation failed (%s)"
                            % (account.uid[:8], act.get("reason") or "unknown"))
                        account.note_soft_rate("HTTP 429 (trial not activated, 14017)")
                        if session_key and app.POOL:
                            app.POOL.affinity.demote(session_key, account.uid)
                        last_error = exc
                        last_429 = exc
                        last_429_detail = detail
                        continue
                    reset_at = app.parse_rate_limit_reset(detail)
                    if reset_at is None:
                        retry_until = app.parse_retry_after(getattr(exc, "headers", None))
                        if retry_until is not None:
                            reset_at = retry_until
                    if app.rate_limit_is_credit_exhausted(detail):
                        until = account.note_balance_cooled(
                            "HTTP 429 (credits exhausted)", detail=detail)
                        if model and account.model_is_free(model):
                            # Some catalogue-free (x0.00) models still require remain > 0
                            # upstream and return 14018 on a 0-credit account. Park this
                            # model until the same 04:00 wall so it stops retrying 14018
                            # while truly zero-balance models (e.g. hy4flash-free) keep working.
                            account.note_error(
                                "HTTP 429 (credits exhausted)",
                                model=model, until=until, detail=detail)
                        app.log("account %s credits exhausted (429/14018), parked until 04:00"
                            % account.uid[:8])
                        if session_key and app.POOL:
                            app.POOL.affinity.demote(session_key, account.uid)
                        last_error = exc
                        continue
                    if app.rate_limit_is_account_level(detail, reset_at):
                        app.note_rate_limited(account.uid)
                        wait = account.note_soft_rate("HTTP 429 (account soft rate)")
                        app.log("account %s soft-rate limited (%r), cooling %.0fs (streak %d)"
                            % (account.uid[:8], app.credential_scope_phrase(detail), wait,
                               account.soft_streak))
                        if session_key and app.POOL:
                            app.POOL.affinity.demote(session_key, account.uid)
                        last_error = exc
                        last_429 = exc
                        last_429_detail = detail
                        continue
                    # No reset clock, so nothing here says whether the limit is on
                    # the credential or on one model. For a recognised soft-limit
                    # shape the repetition is the evidence: the window goes on this
                    # model and grows on the short ladder (60s up to 10m) instead of
                    # the credential's 600s -> 2h one. An unrecognised body gets the
                    # same 60s on one model, with no streak at all.
                    wait = max(1.0, reset_at - time.time()) if reset_at else 60.0
                    if reset_at is None and app.rate_limit_is_soft_shape(detail):
                        app.note_rate_limited(account.uid)
                        wait = account.note_unscoped_rate(model)
                        app.log("account %s: unscoped 429, parking '%s' for %.0fs "
                            "(unscoped streak %d)"
                            % (account.uid[:8], model, wait, account.unscoped_streak))
                    # Model-scoped: only this model is throttled for this account,
                    # so sibling models stay serviceable on the same credential.
                    app.note_rate_limited(account.uid)
                    account.note_error("HTTP 429 (model throttled)", model=model, until=reset_at,
                                       cooldown=wait, detail=detail)
                    # 除了记冷却，还要把重置时刻交给后台探针：到点主动发一个最小
                    # 请求，把新一轮窗口的计时起点钉在那一刻（窗口按首次请求起算）。
                    #
                    # 「达到限额」的唯一标志是上游返回 6004（用户口径）：别的 429
                    # 即使带重置墙钟也不构成额度判定。这个事实跟窗口一起落盘，
                    # 于是**任何模型**（含国内版按积分计费的 deepseek-v4.1-flash）
                    # 都能保住"配额用尽 + 撞线时刻"，面板不会把它误写成一次临时
                    # 限流（issue #668）。凭证档的 model_caps 仍只覆盖免费模型：
                    # 那是限额联动的范围，与"这是不是配额用尽"是两件事。
                    is_cap = app.rate_limit_is_cap(detail)
                    cap_at = time.time() if is_cap else 0.0
                    if is_cap:
                        saw_6004 = True
                        account.model_cap_marks[model] = cap_at
                    app.schedule_window_probe(account, model, reset_at, cap=is_cap,
                                          cap_at=cap_at)
                    if reset_at:
                        # A cap with a reset clock is the one observable moment the
                        # window budget can be measured from; the usage rows alone
                        # lose it (only the last account of a retry batch keeps its
                        # attribution). See note_limit_event().
                        app.note_limit_event(account, model, reset_at)
                        # 「达到限额」的唯一标志是上游返回 6004（用户口径）：别的
                        # 429 即使带重置墙钟也不构成额度判定，不记 cap、不写盘。
                        # 记录范围（免费模型）由 note_model_cap 把守——范围外的
                        # 模型返回 False，重启后自动放开，不参与持久化禁用。
                        if is_cap:
                            try:
                                if account.note_model_cap(model, reset_at):
                                    app._save_account_caps(account, model, reset_at)
                            except Exception as exc:
                                app.log("account %s: model cap not persisted: %s"
                                    % (account.uid[:8], exc))
                    if auto_switch and app._try_switch_product(account, model):
                        # 换了身分就等于换了一条配额线：要把它从「已试过」拿掉，
                        # 并清掉刚刚记下的模型冷却，否则下一轮回圈会找不到帐号。
                        # keep_caps：6004 的禁用（仍在恢复期内）跨身分成立，不能
                        # 被这次清理带走——真机实测它会让 6004 之后账号立刻又可用。
                        tried.discard(account.uid)
                        try:
                            account.clear_error(model=model, keep_caps=True)
                        except Exception:
                            pass
                        if session_key and app.POOL:
                            app.POOL.affinity.demote(session_key, account.uid)
                        continue
                    app.log("account %s throttled on '%s' (429), retry in %ds"
                        % (account.uid[:8], model, int(wait)))
                    if session_key and app.POOL:
                        app.POOL.affinity.demote(session_key, account.uid)
                    last_error = exc
                    last_429 = exc
                    last_429_detail = detail
                    continue
                if exc.code == 403:
                    try:
                        detail = app.read_http_error(exc, 600).decode("utf-8", "replace")
                    except Exception:
                        detail = ""
                    # 先分流：上游账号封禁（code 11140「账号存在异常行为，已被限制
                    # 使用」）是账号级的坏，降级提示词救不了。处置按社区复盘的红线
                    # 走：冷却这个账号（持久化）、记一次连坐事件，然后**停手**——
                    # 不再把同一条请求换到下一个号上继续打（默认，见
                    # RESTRICTED_403_ROTATE_MAX）。
                    if app.restriction_is_account_level(detail):
                        account.note_restricted(detail=detail)
                        app._persist_restriction(account)
                        app.log("account %s banned by upstream (403 11140), "
                            "disabled until manually re-enabled (persisted)"
                            % account.uid[:8])
                        if session_key and app.POOL:
                            app.POOL.affinity.demote(session_key, account.uid)
                        last_error = exc
                        last_403_detail = detail
                        app.note_account_restriction(realm, account.uid)
                        # 红线：解封前不换号继续打同一台设备。默认把原因交给客户端
                        # 就停手，下一次请求自然会落到别的账号；不再把同一条请求
                        # 原样复制到池里每个账号——那正是「一封全封」的放大器。
                        # 需要旧行为（透明换号）时把 WB_RESTRICTED_403_ROTATE_MAX
                        # 调大即可。
                        if restricted_rotations >= app.RESTRICTED_403_ROTATE_MAX:
                            break
                        restricted_rotations += 1
                        continue
                    if rescue_allowed and app.is_channel_rejection(403, detail):
                        if rescue_from_cache:
                            app.CONTENT_RESCUE.invalidate(_current_rescue_key())
                            rescue_from_cache = False
                            rescue_stage = 0
                            upstream_body = base_upstream_body
                            tried.discard(account.uid)
                            if pinned is None and pool_account(account.uid) is not None:
                                refresh_uid = account.uid
                            attempt -= 1
                            app.log("upstream 403 (11-128) -> rescue cache hit invalidated, "
                                "retrying raw on %s" % account.uid[:8])
                            continue
                        if rescue_stage < wb_rescue.MAX_RESCUE_STAGE:
                            rescue_stage += 1
                            upstream_body = wb_rescue.apply_rescue_stage(
                                base_upstream_body, rescue_stage)
                            tried.discard(account.uid)
                            if pinned is None and pool_account(account.uid) is not None:
                                refresh_uid = account.uid
                            attempt -= 1
                            app.log("upstream 403 (11-128) -> content rescue stage %d/%d (%s) on %s"
                                % (rescue_stage, wb_rescue.MAX_RESCUE_STAGE,
                                   wb_rescue.RESCUE_STAGE_LABELS.get(rescue_stage, ""),
                                   account.uid[:8]))
                            continue
                    # Panel degrade.go: a content rejection in passthrough/append
                    # mode is usually a system-prompt fingerprint false positive.
                    # Switch to the minimal neutral prompt until next 00:00 CST
                    # and retry this turn once; custom mode opted out.
                    if (not degraded_retried
                            and app.prompt_mode_config().get("mode") in ("passthrough", "append")):
                        app.PROMPT_DEGRADE.trigger()
                        degraded_retried = True
                        upstream_body = app.build_upstream_body(payload)
                        tried.discard(account.uid)
                        app.log("upstream 403 (content review) -> degraded prompt retry")
                        continue
                    app.log("upstream 403 for '%s' (content review), passing through" % model)
                    if session_key and app.POOL:
                        app.POOL.affinity.demote(session_key, account.uid)
                    last_error = exc
                    last_403_detail = detail
                    break
                if exc.code == 402:
                    try:
                        detail = app.read_http_error(exc, 400).decode("utf-8", "replace")
                    except Exception:
                        detail = ""
                    account.note_balance_cooled(detail or "HTTP 402 (insufficient credits)")
                    app.log("account %s out of credits (402), parked until 04:00"
                        % account.uid[:8])
                    if session_key and app.POOL:
                        app.POOL.affinity.demote(session_key, account.uid)
                    last_error = exc
                    continue
                if exc.code == 401:
                    account.auth_failed_401 = True
                    if session_key and app.POOL:
                        app.POOL.affinity.demote(session_key, account.uid)
                    if account.uid not in refreshed:
                        refreshed.add(account.uid)
                        try:
                            refreshed_ok = renew()
                        except Exception as refresh_exc:
                            refreshed_ok = False
                            app.log("account %s: token refresh after 401 failed: %s"
                                % (account.uid[:8], app.exc_detail(refresh_exc, 160)))
                        if refreshed_ok:
                            account.auth_failed_401 = False
                            app.log("account %s: HTTP 401, token refreshed; retrying the same account"
                                % account.uid[:8])
                            tried.discard(account.uid)
                            refresh_uid = account.uid
                            last_error = exc
                            continue
                    app.log("account %s rejected (HTTP 401), rotating" % account.uid[:8])
                    account.note_error("HTTP 401",
                                       cooldown=60,
                                       single_account=(total <= 1))
                    last_error = exc
                    continue
                if exc.code == 400:
                    raw_400 = app.read_http_error(exc, 2048)
                    if getattr(exc, "wb_body", None) is None:
                        exc.wb_body = raw_400
                    detail_400 = raw_400.decode("utf-8", "replace")
                    if rescue_allowed and app.is_channel_rejection(400, detail_400):
                        if rescue_from_cache:
                            app.CONTENT_RESCUE.invalidate(_current_rescue_key())
                            rescue_from_cache = False
                            rescue_stage = 0
                            upstream_body = base_upstream_body
                            tried.discard(account.uid)
                            if pinned is None and pool_account(account.uid) is not None:
                                refresh_uid = account.uid
                            attempt -= 1
                            app.log("upstream 400 (11-128) -> rescue cache hit invalidated, "
                                "retrying raw on %s" % account.uid[:8])
                            continue
                        if rescue_stage < wb_rescue.MAX_RESCUE_STAGE:
                            rescue_stage += 1
                            upstream_body = wb_rescue.apply_rescue_stage(
                                base_upstream_body, rescue_stage)
                            tried.discard(account.uid)
                            if pinned is None and pool_account(account.uid) is not None:
                                refresh_uid = account.uid
                            attempt -= 1
                            app.log("upstream 400 (11-128) -> content rescue stage %d/%d (%s) on %s"
                                % (rescue_stage, wb_rescue.MAX_RESCUE_STAGE,
                                   wb_rescue.RESCUE_STAGE_LABELS.get(rescue_stage, ""),
                                   account.uid[:8]))
                            continue
                    detail_400_low = detail_400.lower()
                    if (not param_invalid_retried
                            and (str(app.upstream_error_code(detail_400) or "") == "11133"
                                 or "model_param_invalid" in detail_400_low)):
                        param_invalid_retried = True
                        tried.discard(account.uid)
                        if pinned is None and pool_account(account.uid) is not None:
                            refresh_uid = account.uid
                        attempt -= 1
                        app.log("upstream 400 (11133) -> retrying once on same account %s (preserve prefix cache)"
                                % account.uid[:8])
                        if slot_held is not None:
                            app.account_slot_release(slot_held)
                            slot_held = None
                        wait = float(getattr(app, "PARAM_INVALID_RETRY_WAIT", 0.5))
                        if wait > 0:
                            time.sleep(wait)
                        continue
                    if any(tok in detail_400_low for tok in (
                            "insufficient balance", "insufficient credits",
                            "insufficient_quota", "余额不足", "积分不足")):
                        account.note_balance_cooled(detail_400[:240])
                        app.log("account %s: HTTP 400 insufficient balance -> cooling and rotating"
                                % account.uid[:8])
                        last_error = exc
                        continue
                    # A 400 is passed through unchanged. `11158` (model not allowed
                    # for this user type) used to be recorded here for the model
                    # catalogue label; the tier map from `/v3/config` now drives
                    # both the scheduler and that label, so the request never gets
                    # this far for a gated model.
                    #
                    # `raise` skips the slot release after the loop, so hand the
                    # concurrency seat back first: without this the account stays
                    # "serving 1 request" forever and every later pick skips it
                    # (`account_max_concurrent=1` makes one leaked seat fatal).
                    if slot_held is not None:
                        app.account_slot_release(slot_held)
                        slot_held = None
                    raise
                if exc.code >= 500:
                    detail = app.http_error_detail(exc)
                    code = app.upstream_error_code(detail)
                    if str(code) in app.REQUEST_SCOPED_ERROR_CODES:
                        if slot_held is not None:
                            app.account_slot_release(slot_held)
                            slot_held = None
                        exc.code = 400
                        raise
                    if (code in app.MODEL_SCOPED_ERROR_CODES
                            and not app.model_scoped_errors_penalize_account()):
                        # A bad model name must not take the whole pool down. The
                        # body says this is the model/service, not the credential;
                        # stop rotating and hand the upstream body back unchanged.
                        app.log("upstream %s for '%s' (code %s, model-scoped); "
                            "not charging the account"
                            % (exc.code, model, code))
                        last_error = exc
                        break
                    # 一切服务端 5xx（含上游自定义的 550 这类）都按瞬时故障轮转，
                    # 不在已知清单里的也不能把错误原样甩回客户端——换号是默认，
                    # 全试完才交出去。
                    transient_hits += 1
                    if egress_backoff and exc.code in (502, 503, 504):
                        # Gateway-side blips (502/503/504) say the path is unhappy,
                        # not the credential: charge the egress and back off for
                        # seconds (issue #271). 500 stays on the account - it can be
                        # a real fault tied to this credential and needs another look
                        # before it is moved off the breaker.
                        wait = charge_egress(chat_url, account.proxy)
                        app.log("upstream %s for '%s', backing off the egress %.1fs"
                            % (exc.code, model, wait))
                        if session_key and app.POOL:
                            app.POOL.affinity.demote(session_key, account.uid)
                        last_error = exc
                        time.sleep(min(wait, app.EGRESS_SLEEP_MAX))
                        continue
                    if exc.code == 500 and code is None:
                        # 上游只给了 HTTP 500、没有业务码：更像会话/凭证在上游临时不可用，
                        # 不记账号失败、不打冷却；换号继续，并在 60 秒后后台刷新该账号凭证。
                        app.log("upstream 500 for '%s' (code -), not charging account; "
                            "token refresh scheduled in 60s" % model, level="WARN")
                        app.schedule_500_token_refresh(account, renew=renew)
                    else:
                        charge_account(account, "HTTP %d" % exc.code, unknown=False)
                        app.log("upstream %s for '%s' (code %s), retrying (fails=%d)"
                            % (exc.code, model, code if code is not None else "-",
                               account.fails))
                    if session_key and app.POOL:
                        app.POOL.affinity.demote(session_key, account.uid)
                    last_error = exc
                    continue
                # Same leak as the 400 branch above: an unhandled status (e.g. 404
                # from a wrong chat path) escapes the loop, so release the seat
                # before unwinding.
                if slot_held is not None:
                    app.account_slot_release(slot_held)
                    slot_held = None
                raise
            except Exception as exc:
                if wb_accounts.is_tls_verify_error(exc):
                    # One attempt is enough: the chain is the same for every
                    # account, and retrying only multiplies the failed handshakes.
                    last_error = exc
                    break
                if session_key and app.POOL:
                    app.POOL.affinity.demote(session_key, account.uid)
                if app.looks_like_local_network(exc):
                    # 本机没网：不记账。账号没发出去一个字节，这笔不该算它的；
                    # 断网期间每次都记的话，网络一恢复池子里全是冷却中的账号。
                    # 也不能只 break——网络抖动几秒很常见，先原地重试几轮。
                    local_net_hits += 1
                    if local_net_hits == 1:
                        app.log("local network looks down (%s); not charging any account"
                            % app.exc_detail(exc))
                    last_error = exc
                    time.sleep(min(0.3 * local_net_hits, 1.5))
                    continue
                if app.is_transient(exc):
                    transient_hits += 1
                    if egress_backoff:
                        # A transport blip is the path's problem, not the account's:
                        # charge the egress and back off for seconds (issue #271).
                        # The account's fails/degrade counters are left alone, so a
                        # few seconds of flakiness no longer parks healthy accounts.
                        wait = charge_egress(chat_url, account.proxy)
                        app.log("account %s: upstream connection hiccup for '%s' (%s), "
                            "backing off the egress %.1fs"
                            % (account.uid[:8], model, app.exc_detail(exc), wait))
                        last_error = exc
                        time.sleep(min(wait, app.EGRESS_SLEEP_MAX))
                        continue
                    charge_account(account, "connection: %s" % app.exc_detail(exc, 120),
                                   unknown=True)
                    # 带上 UID：这一行同时是一次扣分（连续 3 次就把账号熔断 30
                    # 分钟），不写清楚是谁挨的这一下，事后只能看着一串 hiccup 猜
                    # 是哪几个账号被关掉、池子为什么突然空了。
                    app.log("account %s: upstream connection hiccup for '%s' (%s), "
                        "retrying (degrade=%d)"
                        % (account.uid[:8], model, app.exc_detail(exc), account.degrade_count))
                    last_error = exc
                    time.sleep(min(0.6 * transient_hits, 2.0))
                    continue
                charge_account(account, str(exc)[:120], unknown=True)
                account.note_error(str(exc)[:120], cooldown=60, single_account=(total <= 1))
                # 这一类失败以前是静默的：账号被记一笔 + 冷却 3/60 秒，日志里一个字
                # 都没有。于是「账号不断冷却、可面板测试又是绿的」在生产上只能靠猜
                # ——池子空了的报错只说得清「谁在冷却」，说不清「是谁把它记成冷却的」。
                # 把 uid、异常原文与刚设的冷却时长打出来，下次对上号就能直接定位。
                app.log("account %s: %s, cooling %.0fs (fails=%d, ready=%d)"
                    % (account.uid[:8], app.exc_detail(exc, 160),
                       3.0 if total <= 1 else 60.0, account.fails, total))
                last_error = exc
                continue
        # Model 6004 fallback loop: hop at most MAX_FALLBACK_HOPS times when
        # 6004 / quota cap exhausted the current model across eligible accounts.
        # 只由本次 open_upstream 内真实返回的 429/6004 驱动；流式/非流式的
        # 正文超时重试只是重开新调用，不经过这里，所以不会因超时换模型。
        if slot_held is not None:
            app.account_slot_release(slot_held)
            slot_held = None
        can_fallback = (
            fb_enabled
            and fallback_hops < wb_model_fallback.MAX_FALLBACK_HOPS
            and not last_403_detail
            and (saw_6004
                 or (last_429 is not None and app.rate_limit_is_cap(last_429_detail))
                 or (last_error is None and app.realm_model_throttled(realm, model)[0]))
        )
        next_model = _pick_fallback_model(model, visited_models) if can_fallback else ""
        if not next_model:
            break
        fallback_hops += 1
        visited_models.add(next_model)
        app.log("model '%s' hit 6004 / quota cap -> falling back to '%s' (hop %d/%d)"
            % (model, next_model, fallback_hops, wb_model_fallback.MAX_FALLBACK_HOPS))
        model = next_model
        base_upstream_body = dict(base_upstream_body, model=model)
        ready_total = _texts_count_ready(model)
        total = 1 if pinned is not None else max(1, ready_total)
        max_attempts = (1 if pinned is not None else
                        max(2, total) + 1 + (app.MAX_PRODUCT_SWITCHES if auto_switch else 0))
        tried.clear()
        busy.clear()
        guard_denied.clear()
        refresh_uid = None
        attempt = 0
        last_error = None
        last_429 = None
        last_429_detail = ""
        last_403_detail = ""
        saw_6004 = False
        transient_hits = 0
        local_net_hits = 0
        degraded_retried = False
        _prepare_model_body()
        continue
    # 循环可能从 break 退出（TLS 校验失败、已知硬错误），这时本轮占的名额还在
    # 手上；成功路径已经在 return 前把它交给响应对象并置空，所以这里释放是安全的。
    if slot_held is not None:
        app.account_slot_release(slot_held)
        slot_held = None
    if last_error is not None:
        # Carry the account that produced the failure out to the caller, so
        # the error row can name it even though the local variable that would
        # have held it was never assigned in the caller.
        try:
            last_error.account_uid = last_uid
        except Exception:
            pass
        if wb_accounts.is_tls_verify_error(last_error):
            exc = wb_accounts.TLSVerifyError(
                wb_accounts.tls_verify_hint(last_error))
            exc.account_uid = last_uid
            raise exc
        if app.looks_like_local_network(last_error):
            # 最后一笔就是本机网络的问题：按「本机网络不可用」上报，不要报成
            # 「上游不可达」——后者会让人去查上游/账号，而真正要查的是本机。
            exc = app.LocalNetworkError(app.exc_detail(last_error))
            exc.account_uid = last_uid
            raise exc
        if last_429 is not None:
            # `retry_after_seconds` 是全池**最短**的冷却窗口——客户端真正能再次
            # 得到服务的时刻；`last_429_detail` 却只是**最后一个**失败账号的
            # 正文。两者来自不同的窗口：别的账号 60 秒后就绪、最后一个撞墙的
            # 账号回了个 1 小时后的墙钟，照抄墙钟就会让客户端对着「其实马上
            # 能用」的池子睡上一小时。这里只以池窗口为准。
            wait = app.retry_after_seconds(model, realm)
            exc = app.RateLimited(last_429, last_429_detail, wait=wait,
                              reset_at=time.time() + wait)
            exc.account_uid = last_uid
            raise exc
        if last_403_detail:
            exc = app.ContentRejected(last_error, last_403_detail)
            exc.account_uid = last_uid
            raise exc
        raise last_error
    throttled, wait = app.realm_model_throttled(realm, model)
    if throttled:
        # 说清在等什么、等多久：客户端看到 "usage exceeds frequency limit"
        # 时不知道是哪个模型、还有多久能好，于是照旧立刻重试（issue #665）。
        reason = ("every usable account in realm '%s' is cooling the upstream %s "
                  "window; the pool resumes in %ds" % (realm, model, wait))
        raise app.RateLimited(None, "usage exceeds frequency limit", wait=wait,
                          message=reason, reset_at=time.time() + wait)
    texts, _ = app._ensure_pools()
    text_accounts = texts.accounts() if texts else (app.POOL.accounts if app.POOL else [])
    enabled = [a for a in text_accounts
               if a.realm == realm and a.enabled and a.access_token] if app.POOL else []
    candidates = [a for a in enabled
                  if allowed_accounts is None or a.uid in allowed_accounts]
    if candidates and all(a.daily_limit_blocked() for a in candidates):
        reason = ("every usable account reached today's token limit (%s per "
                  "account); the pool resumes after local midnight"
                  % wb_settings.daily_token_limit(app.ACCOUNTS_DIR, realm))
        midnight = app.seconds_until_local_midnight()
        raise app.RateLimited(None, reason, wait=midnight, message=reason,
                          reset_at=time.time() + midnight)
    if (candidates and model
            and all(a.credit_limit_blocked(model) for a in candidates)):
        reason = ("every usable account reached today's credit limit (%s per "
                  "account); paid models resume after local midnight, free "
                  "models keep working"
                  % wb_settings.daily_credit_limit(app.ACCOUNTS_DIR, realm))
        midnight = app.seconds_until_local_midnight()
        raise app.RateLimited(None, reason, wait=midnight, message=reason,
                          reset_at=time.time() + midnight)
    if (candidates and model
            and all(a.model_token_limit_blocked(model) for a in candidates)):
        reason = ("every usable account reached today's token limit for %s "
                  "(%s per account); the model resumes after local midnight"
                  % (model, wb_settings.model_daily_token_limit(app.ACCOUNTS_DIR, realm)))
        midnight = app.seconds_until_local_midnight()
        raise app.RateLimited(None, reason, wait=midnight, message=reason,
                          reset_at=time.time() + midnight)
    if guard_denied and not busy and last_error is None:
        raise RuntimeError("credit_guard: no eligible account for paid inference")
    if busy and last_error is None:
        # 名额全满：账号本身完全健康，只是每个都在跑别的请求。必须报得比
        # 「全部停用/冷却/过期」清楚——否则排查的人会去看账号状态，而真正
        # 要做的只是等一两秒重发（或把上限调大）。
        limit = wb_settings.account_max_concurrent(app.ACCOUNTS_DIR)
        reason = ("every usable account is already serving %d concurrent "
                  "request(s) (account_max_concurrent=%d); retry shortly or "
                  "raise the cap" % (limit, limit))
        raise app.RateLimited(None, reason, wait=5, message=reason,
                          reset_at=time.time() + 5, error_code="pool_busy")
    if (model and candidates
            and all(a.blocked_by_model_cooldown(model) for a in candidates)):
        # 全部候选都只差"这个模型的上游窗口恢复"：这是**等待**，不是故障。
        # 503 + "去面板加号" 解决不了上游配额，只会让客户端立刻重试（真机
        # 实测 24ms 一轮、3 分钟 12 次）；429 + Retry-After 才会让客户端等到
        # 恢复时刻（issue #665）。
        until = min(a.model_cooldown_until(model) for a in candidates)
        wait = max(1, int(until - time.time()))
        reason = ("every candidate account is waiting for the upstream %s window "
                  "to reset (%d account(s), earliest reset in %ds); the pool is "
                  "idle, not broken - retry after the reset"
                  % (model, len(candidates), wait))
        raise app.RateLimited(None, detail=reason, wait=wait, message=reason,
                          reset_at=time.time() + wait)
    scope = ""
    if allowed_accounts:
        scope = ("; this API key may use %d account(s)" % len(allowed_accounts))
    raise RuntimeError("no usable account for realm '%s': every candidate is "
                       "disabled, cooling down, expired, out of upstream quota "
                       "or parked by a local limit%s%s"
                       % (realm, scope,
                          app.pool_unavailable_detail(realm, model, allowed_accounts)))


# ---- 跨出口回退：国际版 → 国内版（开关默认关）--------------------------------
#
# 两个出口是两套独立的上游（www.workbuddy.ai / copilot.tencent.com）、两套
# 配额、两套积分。派发路径一直把它们当两个互不相干的池子：realm 在请求入口
# 定死，AccountPool.pick() 只挑同 realm 的账号，跨 realm 的候选会直接跳过。
# 这条规则保证了「这个 Key 只花国际额度」这类部署，但代价是——国际版整池被
# 限流时，明明国内版还有号，请求也只会等 429。
#
# 下面这层是那个缺口的兜底，只在运营者显式打开时生效。

def realm_fallback_enabled():
    """持久化开关，与 remaining_priority_enabled() 同一形状。"""
    return wb_settings.realm_fallback_enabled(app.ACCOUNTS_DIR) is True


def realm_fallback_target(realm, model):
    """回退的目标 realm；返回 "" 表示这次请求不该回退。

    三个条件同时成立：
      * 当前走的是国际版出口 —— 单向，永不 cn→intl（国内号是免费的/便宜的一侧，
        把流量悄悄挪到国际出口会花掉运营者没打算花的额度）；
      * 模型两个出口都提供（`exclusive_realm` 为空）—— gpt-* / gemini-* 只有
        国际版有，换过去只会把一个 429 变成一个更难解释的 403；
      * 国内版此刻确实有账号能服务这个模型 —— 否则重试只是一次白跑的上游往返，
        还会把「限流」换成一个「没有可用账号」。
    """
    if realm != "intl":
        return ""
    if app.exclusive_realm(model):
        return ""
    texts, _ = app._ensure_pools()
    if texts is None:
        return ""
    try:
        if texts.count_ready(realm="cn", model=model) <= 0:
            return ""
    except Exception:
        return ""
    return "cn"


def open_upstream_with_fallback(payload, session_key=None, target_realm=None,
                                allow_realm_fallback=True, **kwargs):
    """open_upstream()，外围加一次「国际版限流 → 国内版」的回退。

    只在两条失败上回退：
      * `RateLimited` —— 上游 429、24h 额度窗口用满（code 6004）、网关本地合成
        的「所有账号都在冷却该模型」。共同点是**这条出口的配额线暂时走不通**；
      * `no usable account` 的 RuntimeError —— 该出口的账号全部停用/过期/熔断，
        池子空了。

    别的失败照原样抛出。403 11140（账号被上游封禁）尤其不能跨出口重打：
    项目对它有一条红线（见 RESTRICTED_403_ROTATE_MAX 附近），换出口继续打同一台
    设备正是它要防的那件事。pinned / 参数错误更不是换出口能修的。

    `allow_realm_fallback=False` 表示这次请求的出口是**显式指定**的（Key 绑定了
    realm，或客户端带了 X-Realm / ?realm=）：那是运营者写下来的意图，兜底不该
    越过它。
    """
    realm = target_realm or app.detect_model_realm(payload.get("model")) or app.CURRENT_REALM

    def _backup_or_raise(exc):
        if not allow_realm_fallback or not app.realm_fallback_enabled():
            raise exc
        backup = app.realm_fallback_target(realm, payload.get("model"))
        if not backup:
            raise exc
        detail = getattr(exc, "detail", "") or getattr(exc, "message", "") \
            or str(exc)
        app.log("realm fallback: %s cannot serve '%s' (%s), retrying on %s"
            % (realm, payload.get("model") or "-", detail[:120], backup))
        return backup

    try:
        return app.open_upstream(payload, session_key=session_key,
                             target_realm=target_realm, **kwargs)
    except app.RateLimited as exc:
        backup = _backup_or_raise(exc)
    except RuntimeError as exc:
        if not str(exc).startswith("no usable account"):
            raise
        backup = _backup_or_raise(exc)
    # 第二次尝试的失败原样抛出：两边都限流时，客户端该等多久由**国内版**给出的
    # 重置时钟决定，那比国际版那条更接近「下一次能成」的时刻。
    return app.open_upstream(payload, session_key=session_key,
                         target_realm=backup, **kwargs)


def pool_unavailable_detail(realm, model=None, allowed_accounts=None):
    """把该区域每个账号不可用的原因拼成一句，附在「没有可用账号」后面。

    这句话以前只列了四种可能（停用 / 冷却 / 过期 / 日限额），而 v1.6.16 之后
    账号还会被熔断与降权窗口挡住——恰好这两种一个字都没提。于是生产上出现过
    一场很难解释的报错：上游成片丢连接，几个账号各连踩 3 次触发 30 分钟熔断，
    池子瞬间空掉、请求 11ms 就回 503，而看板上那些账号仍然显示「可用」，
    排查的人只能对着「明明有 9 个账号」的池子猜。

    这里不改变判定，只把判定结果说出来：每个不可用账号「八位 UID + 原因」。

    `allowed_accounts` 给定时只列**真正参与本次派发**的账号：API Key 可以
    绑定账号，绑定之外的号再健康也轮不到。把它们列进来只会把排查的人引去
    看整个区域——真机上就是这样：Key 绑的 2 个号在冷却，报错却列了全区 4 个
    在冷却的号，而 2 个健康的号（没绑这个 Key）一个字都没提（issue #665）。
    """
    texts, _ = app._ensure_pools()
    if texts is None:
        return ""
    accounts = [a for a in texts.accounts() if a.realm == realm]
    if allowed_accounts is not None:
        accounts = [a for a in accounts if a.uid in allowed_accounts]
    if not accounts:
        if allowed_accounts is not None:
            return "；本 Key 绑定的账号都不在 %s 区" % realm
        return "；该区域没有任何账号"
    reasons = []
    for account in accounts:
        try:
            reason = account.unavailable_reason(model=model)
        except Exception:
            reason = ""
        if reason:
            reasons.append("%s %s" % ((account.uid or "?")[:8], reason))
    if not reasons:
        return ""
    return "；各账号：%s" % "，".join(reasons)


def expiring_priority_snapshot(include_accounts=False):
    """What the expiring-credits preference sees right now.

    The public part is aggregate on purpose: /health is also used by
    unauthenticated launchers, so per-account rows (masked uid, hours left,
    remaining credits, weight) are only attached for an authorised caller.
    """
    out = {"window_days": 0, "accounts_in_window": 0, "soonest_hours": None}
    try:
        out["window_days"] = wb_settings.expiring_window_days(app.ACCOUNTS_DIR)
    except Exception:
        pass
    pool = app.POOL
    if not pool:
        return out
    rows = []
    try:
        for account in pool.accounts:
            info = account.soonest_expiring_info()
            if not info or not account.in_expiring_window():
                continue
            seconds, remain = info
            rows.append({"uid": account.uid[:8],
                         "hours": round(seconds / 3600.0, 2),
                         "remain": round(float(remain), 2),
                         "weight": pool._expiry_weight(account)})
    except Exception as exc:
        out["error"] = str(exc)[:200]
    rows.sort(key=lambda row: row["hours"])
    out["accounts_in_window"] = len(rows)
    if rows:
        out["soonest_hours"] = rows[0]["hours"]
    if include_accounts:
        out["accounts"] = rows
    return out


def pool_readiness(pool=None, realm=None):
    """账号池的可用口径：总数、按区域、按模型。

    `/health` 以前只报两个数：全池的账号数与全池的"可用"数。它们既不按区域
    分，也不看模型级冷却——被上游按 (账号, 模型) 限额挡住的号仍算"可用"。
    于是池子对某个模型已经空了，探针与面板还是一片绿（issue #667）。

    旧的 `accounts` / `accounts_ready` 保持原义（老脚本不受影响），这里补上
    三种口径：按区域、按模型、当前出口的可用数。模型清单取自账号自己知道的
    那些（免费模型名单、已撞线的模型、正在冷却的模型），不额外去打上游。
    """
    pool = app.POOL if pool is None else pool
    out = {"accounts": 0, "accounts_ready": 0, "accounts_by_realm": {},
           "accounts_ready_by_realm": {}, "accounts_ready_current_realm": 0,
           "models_ready": {}}
    if pool is None:
        return out
    accounts = list(pool.accounts)
    realms = []
    for a in accounts:
        r = getattr(a, "realm", "") or ""
        if r not in realms:
            realms.append(r)
    out["accounts"] = len(accounts)
    out["accounts_ready"] = pool.count_ready()
    for r in realms:
        out["accounts_by_realm"][r] = len(
            [a for a in accounts if (getattr(a, "realm", "") or "") == r])
        out["accounts_ready_by_realm"][r] = pool.count_ready(realm=r)
    out["accounts_ready_current_realm"] = pool.count_ready(
        realm=realm or app.CURRENT_REALM)
    models = set()
    for a in accounts:
        models.update(getattr(a, "free_models", ()) or ())
        models.update(list((getattr(a, "model_caps", {}) or {}).keys()))
        models.update(list((getattr(a, "model_cooldowns", {}) or {}).keys()))
    for m in sorted(models)[:50]:
        out["models_ready"][m] = {
            r: pool.count_ready(realm=r, model=m, refresh=False) for r in realms}
    return out


def key_readiness(entry, pool=None):
    """这个 API Key 真正能用到几个号（绑定 × 区域 × 当前状态）。

    `/health` 报的是全池的数：池子里有号、服务在跑，但这个 Key 绑定的号可能
    全在冷却里——"服务正常但我的 Key 用不了"就是这么发生的（issue #667）。
    """
    pool = app.POOL if pool is None else pool
    out = {"key_accounts_ready": 0, "key_accounts_bound": 0}
    if pool is None or not entry:
        return out
    allowed = wb_settings.key_allowed_accounts(entry)
    realm = (entry or {}).get("realm") or app.CURRENT_REALM
    out["key_accounts_ready"] = pool.count_ready(
        realm=realm, allowed=allowed, refresh=False)
    if allowed is not None:
        out["key_accounts_bound"] = len(allowed)
    else:
        out["key_accounts_bound"] = len(
            [a for a in pool.accounts if (getattr(a, "realm", "") or "") == realm])
    return out
