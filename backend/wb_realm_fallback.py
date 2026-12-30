# -*- coding: utf-8 -*-
"""wb_realm_fallback.py — 出口间限流回退（默认关闭，stdlib only）。

原版只有「国际版 → 国内版」一条单向回退。这里把回退扩成可配置的出口链，
例如 ``cn>codearts,codearts>cn``：当前出口整池限流/无可用账号时，按链尝试
下一个出口，并用统一模型表（unified_models）把对外模型名解析成目标出口的
真实 id；没有统一映射时只在目标出口确实能服务同名模型时才尝试。

默认空链 = 完全关闭：所有调用逐字节走原路径。
"""
import os
import re
import threading
import time

import wb_model_fallback
import wb_routing_order

from wb_gateway_runtime import gateway_module, resolve_accounts_dir as _accounts_dir

MAX_CHAIN_ENTRIES = 12
MAX_CHAIN_LEN = 200
_REALMS = ("intl", "cn", "codearts", "raccoon")
_SUFFIX_RE = re.compile(r"-\d{3,5}$")
_lock = threading.Lock()
_cache = {"key": None, "value": {}, "at": 0.0}
_CACHE_TTL = 5.0


def log(message):
    try:
        module = gateway_module()
        if module is not None:
            module.log(message)
    except Exception:
        pass


def parse_chain(raw):
    """``"cn>codearts,codearts>cn"`` -> ``{"cn": ["codearts"], "codearts": ["cn"]}``。"""
    out = {}
    text = str(raw or "").strip()
    if not text or len(text) > MAX_CHAIN_LEN:
        return out
    for part in text.replace("，", ",").split(","):
        part = part.strip()
        if not part or ">" not in part:
            continue
        source, _, target = part.partition(">")
        source, target = source.strip().lower(), target.strip().lower()
        if source not in _REALMS or target not in _REALMS or source == target:
            continue
        bucket = out.setdefault(source, [])
        if target not in bucket:
            bucket.append(target)
        if len(out) >= MAX_CHAIN_ENTRIES:
            break
    return out


def _settings_file(accounts_dir):
    import wb_settings
    directory = _accounts_dir(accounts_dir)
    if not directory:
        return None
    try:
        return wb_settings.settings_path(directory)
    except Exception:
        return None


def chain(accounts_dir=None):
    """当前回退链（settings.json 的 ``realm_fallback_chain``，按 mtime/size 缓存）。"""
    directory = _accounts_dir(accounts_dir)
    path = _settings_file(directory)
    if not path:
        return {}
    now = time.monotonic()
    try:
        info = os.stat(path)
        key = (path, info.st_mtime, info.st_size)
    except OSError:
        key = (path, None, None)
    with _lock:
        if _cache["key"] == key and (now - _cache["at"]) < _CACHE_TTL:
            return _cache["value"]
    value = {}
    if key[1] is not None and directory:
        try:
            import wb_settings
            value = parse_chain(wb_settings.load(directory)
                                .get("realm_fallback_chain"))
        except Exception:
            value = {}
    with _lock:
        _cache.update({"key": key, "value": value, "at": now})
    return value


def reset_cache():
    with _lock:
        _cache.update({"key": None, "value": {}, "at": 0.0})


def enabled(accounts_dir=None):
    return bool(chain(accounts_dir))


def key_is_preference(accounts_dir=None):
    try:
        import wb_settings
        return wb_settings.realm_fallback_key_is_preference(_accounts_dir(accounts_dir))
    except Exception:
        return False


def allow_fallback(explicit):
    """回退开关：默认沿用原语义（显式指定就不回退）；链路开启且 Key 绑定
    被设为「偏好」时，Key 绑定不再阻止回退。"""
    if explicit and not (enabled() and key_is_preference()):
        return False
    return True


def targets(realm, accounts_dir=None):
    return list(chain(accounts_dir).get(str(realm or "").lower(), ()))


def _proxy():
    return gateway_module(required=True)


def serves(realm, model, allowed=None, allow_unknown=False):
    """只读检查目标出口；明确映射可越过尚未加载的 CodeArts/Raccoon 目录。"""
    proxy = _proxy()
    if realm == "codearts":
        codearts = proxy.wb_codearts
        try:
            config = codearts.load_config(proxy.ACCOUNTS_DIR)
            if not codearts.configured_config(config):
                return False
            pool = codearts.pool_for(config["accounts_dir"], trigger_auto=False)
            with pool._lock:
                accounts = list(pool.accounts)
            return any(
                (allowed is None or account.uid in allowed)
                and account.healthy()
                # 未配置映射的同名猜测必须有目录证明；运营者明确配置的
                # 对等模型则只需健康、未被该模型负缓存排除。
                and (allow_unknown or account.models)
                and account.has_model(model) and account.model_usable(model)
                for account in accounts)
        except Exception:
            return False
    if realm == "raccoon":
        raccoon = proxy.wb_raccoon
        try:
            config = raccoon.load_config(proxy.ACCOUNTS_DIR)
            if not raccoon.configured_config(config):
                return False
            pool = raccoon.pool_for(config["accounts_dir"], trigger_auto=False)
            with pool._lock:
                accounts = list(pool.accounts)
            return any(
                (allowed is None or account.uid in allowed)
                and account.healthy()
                and (allow_unknown or account.models)
                and account.has_model(model) and account.model_usable(model)
                for account in accounts)
        except Exception:
            return False
    try:
        texts, _media = proxy._ensure_pools()
    except Exception:
        return False
    if texts is None:
        return False
    # `count_ready` 只问「有没有账号 ready」，并不核对这个 id 在不在该出口能服务
    # 的集合里。别的出口的专用 id（如 CodeArts 的 -1017）因此会被判成「能服务」，
    # 打到上游换一个 400。没有显式映射的「同名猜测」必须由目录证明。
    #
    # 只读进程内已经抓到的目录，绝不在这里联网：回退发生在主出口刚被限流的请求
    # 线程里，`fetch_models()` 在缓存未命中时会同步拉上游（最多 ~20s，还持
    # `_catalog_lock`），那会把一个退避中的请求变成二十秒的等待。
    if not allow_unknown:
        try:
            cached = (getattr(proxy, "_models_cache", {}) or {}).get(realm) or {}
            meta = (getattr(proxy, "_catalog_meta", {}) or {}).get(realm) or {}
            # `/v1/models` 的清单只保留 UI 排序表里的 id（内置 39 个模型里只宣传
            # 14 个），拿它当「能服务的全集」会把 25 个真实模型误判成不可用。
            # 因此：只有数据来自上游时才用它否决，并把内置快照一并算作证据。
            if str(meta.get("source") or "") in ("remote", "cache", "archive", "legacy"):
                # 形状守卫：缓存一旦换了形状，这里宁可 fail-open（不否决）也
                # 不要静默反转结论；只接受 {realm: {"data": [(id, meta), ...]}}。
                payload = cached.get("data") if isinstance(cached, dict) else None
                known = set()
                if isinstance(payload, (list, tuple)):
                    for item in payload:
                        if isinstance(item, (tuple, list)) and len(item) == 2:
                            known.add(str(item[0]).strip().lower())
                static = getattr(proxy.wb_catalog,
                                 "STATIC_CN_MODELS" if realm == "cn" else "STATIC_INTL_MODELS",
                                 ()) or ()
                for item in static:
                    # 内置快照的条目形状不止一种：("id", meta) 元组、{"id": ...}
                    # 字典、或裸字符串（见 _free_model_catalog 的同一套判断）。
                    if isinstance(item, tuple):
                        mid = item[0] if item else None
                    elif isinstance(item, dict):
                        mid = item.get("id")
                    else:
                        mid = item
                    if mid:
                        known.add(str(mid).strip().lower())
                if known and str(model or "").strip().lower() not in known:
                    log("[realm-fallback] %s 目录里没有 %r（source=%s），跳过"
                        % (realm, model, meta.get("source")))
                    return False
        except Exception:
            pass
    try:
        return texts.count_ready(realm=realm, model=model, allowed=allowed) > 0
    except Exception:
        return False


def _model_allowed(candidate, requested, allowed_models=None):
    """换目标模型时重新应用全局封锁与 Key 模型限制。"""
    proxy = _proxy()
    if proxy.is_model_banned(candidate):
        return False
    if not allowed_models:
        return True
    import wb_settings
    key_stub = {"models": list(allowed_models)}
    if wb_settings.key_allows_model(key_stub, candidate):
        return True
    # 运营者允许统一名，就允许该统一名在目标出口明确配置的模型；
    # 不再从任意数字后缀猜测一个目标并继承权限。
    try:
        table = wb_settings.effective_unified_models(_accounts_dir())
    except Exception:
        table = {}
    for name, mapping in table.items():
        if (wb_settings.key_allows_model(key_stub, name)
                and candidate in (mapping or {}).values()):
            return True
    return False


def allow_fallback_for(handler):
    """只有 Key 绑定可被 preference 软化；header/query 显式出口永远不回退。"""
    getter = getattr(handler, "_request_realm", None)
    explicit = ""
    if callable(getter):
        try:
            explicit = getter()
        except Exception:
            explicit = ""
    if not explicit:
        return True
    headers = getattr(handler, "headers", None)
    header = headers.get("X-Realm") if hasattr(headers, "get") else None
    try:
        from urllib.parse import parse_qs, urlparse
        query = parse_qs(urlparse(str(getattr(handler, "path", "") or "")).query)
        query_realm = (query.get("realm") or [None])[0]
    except Exception:
        query_realm = None
    if header or query_realm:
        return False
    key_getter = getattr(handler, "_key_realm", None)
    bound = key_getter() if callable(key_getter) else ""
    if bound and explicit == bound:
        return allow_fallback(True)
    return allow_fallback(bool(explicit))


def model_for(model, target_realm, allowed=None, allowed_models=None):
    """解析目标模型，并标记哪些候选来自运营者显式统一映射。"""
    model = str(model or "").strip()
    if not model:
        return ""
    candidates = []
    seen = set()

    def add(value, explicit=False):
        """有序去重：同一个 id 允许出现两次（先「要目录证明」，再「显式可信」）。"""
        value = str(value or "").strip()
        if not value:
            return
        marker = (value, bool(explicit))
        if marker in seen:
            return
        seen.add(marker)
        candidates.append(marker)

    try:
        import wb_settings
        directory = _accounts_dir()
        # 顺序：先按「统一模型表 + 反查」把别的出口的 id 翻成本出口的 id；这是
        # 回退能否真正成功的关键（CA 的 -1017 在国内版上游不存在）。
        resolved, translated = wb_settings.resolve_exit_model(
            model, target_realm, directory)
        if translated and resolved:
            # 先要求目录证明；目录里没有（或冷目录）时再退回「显式映射可信」。
            add(resolved, False)
            add(resolved, True)
        # 入口改写遇到多条等价映射会拒绝猜测；回退这里可以把所有候选都交
        # 给 serves 按目标出口的真实目录筛一遍（例如 kimi-k3 在 cn 侧既可能
        # 叫 kimi-k3-1 也可能叫 kimi-k3.1-pro，只有目录知道是哪个）。
        for candidate in wb_settings.reverse_exit_candidates(
                model, target_realm, directory):
            add(candidate, False)
            add(candidate, True)
        mapped = wb_settings.resolve_unified_model(model, target_realm, directory)
        if mapped:
            add(mapped, mapped != model)
    except Exception:
        pass
    add(model)
    for candidate, explicit in candidates:
        if not _model_allowed(candidate, model, allowed_models):
            continue
        if serves(target_realm, candidate, allowed, allow_unknown=explicit):
            return candidate
    return ""


def retryable(exc):
    """换个出口可能就好了的失败；其余（参数错、证书错、内容被拒）不换。"""
    proxy = _proxy()
    codearts = proxy.wb_codearts
    raccoon = proxy.wb_raccoon
    if isinstance(exc, proxy.RateLimited):
        return True
    if isinstance(exc, (codearts.CodeArtsBusy, codearts.CodeArtsUnavailable,
                        raccoon.RaccoonBusy, raccoon.RaccoonUnavailable)):
        return True
    if isinstance(exc, (codearts.CodeArtsUpstreamError, raccoon.RaccoonUpstreamError)):
        status = int(getattr(exc, "status", 0) or 0)
        return status == 429 or str(getattr(exc, "code", "") or "") == "CREDIT_EXHAUSTED"
    return isinstance(exc, RuntimeError) and str(exc).startswith("no usable account")


def _open_codearts(payload, session_key, allowed):
    proxy = _proxy()
    codearts = proxy.wb_codearts
    config = codearts.load_config(proxy.ACCOUNTS_DIR)
    if not codearts.configured_config(config):
        raise codearts.CodeArtsBadRequest(
            "CodeArts 出口未启用：请到设置页打开「启用 CodeArts 出口」。")
    body = codearts.build_chat_body(payload, session_key)
    stream, account, _used = codearts.open_chat(
        config, body, session_key, allowed_accounts=allowed)
    effort = str(body.get("reasoning_effort") or "").strip().lower()
    return stream, account, effort


def _open_raccoon(payload, session_key, allowed):
    proxy = _proxy()
    raccoon = proxy.wb_raccoon
    config = raccoon.load_config(proxy.ACCOUNTS_DIR)
    if not raccoon.configured_config(config):
        raise raccoon.RaccoonBadRequest(
            "小浣熊出口未启用：请到设置页打开「启用小浣熊出口」。")
    body, turn_title = raccoon.build_chat_body(payload, config)
    stream, account, _used = raccoon.open_chat(
        config, body, session_key, allowed_accounts=allowed, turn_title=turn_title)
    return stream, account, ""


def _model_fallback_config():
    try:
        import wb_settings
        return wb_settings.model_fallback_config(_accounts_dir())
    except Exception:
        return {"enabled": False, "auto_chain": False, "chains": {}}


def _model_quota_exhausted(exc):
    """Errors a different model could fix (rate limit / 6004 / credit cap)."""
    proxy = _proxy()
    if isinstance(exc, proxy.RateLimited):
        return True
    if int(getattr(exc, "status", 0) or 0) == 429:
        return True
    return str(getattr(exc, "code", "") or "") == "CREDIT_EXHAUSTED"


def _next_fallback_model(current_model, requested_model, realm, visited,
                         allowed_models, cfg):
    """Pick the next model from the 6004 chain (same rules as classic upstream)."""
    if not cfg or cfg.get("enabled") is not True:
        return ""
    chains = cfg.get("chains") or {}
    avail, free = ([], [])
    if cfg.get("auto_chain"):
        try:
            avail, free = _proxy()._fallback_model_catalog(realm)
        except Exception:
            avail, free = ([], [])
    cands = wb_model_fallback.resolve_candidates(
        current_model, chains, auto_chain=False, visited=visited)
    if (not cands and requested_model and requested_model != current_model):
        cands = wb_model_fallback.resolve_candidates(
            requested_model, chains, auto_chain=False, visited=visited)
    if cfg.get("auto_chain"):
        auto_cands = wb_model_fallback.resolve_candidates(
            current_model, {}, auto_chain=True,
            available_models=avail, free_models=free,
            visited=set(visited) | set(cands))
        cands = list(cands) + list(auto_cands)
    proxy = _proxy()
    visited_low = {str(m or "").strip().lower() for m in visited}
    other_realm = "cn" if realm == "intl" else "intl"
    for cand in cands:
        try:
            resolved = proxy.intl_model_alias(cand, realm)
        except Exception:
            resolved = cand
        if not resolved or not wb_model_fallback.is_callable_model(resolved):
            continue
        if resolved.lower() in visited_low or cand.lower() in visited_low:
            continue
        try:
            if proxy.is_model_banned(resolved):
                continue
            if proxy.exclusive_realm(resolved) == other_realm:
                continue
        except Exception:
            pass
        if allowed_models:
            import wb_settings
            key_stub = {"models": allowed_models}
            if not (wb_settings.key_allows_model(key_stub, cand)
                    or wb_settings.key_allows_model(key_stub, resolved)):
                continue
        return resolved
    return ""


def _open_realm_first(payload, session_key, requested, realm, plan, legacy_first,
                      allowed_accounts, primary_opener, kwargs):
    """跨出口回退排在模型 6004 链之前：模型打满先换出口，全部出口打满才换模型。

    每一跳模型都会重新走一遍完整的出口链；最多 ``MAX_FALLBACK_HOPS`` 跳。
    """
    proxy = _proxy()
    cfg = _model_fallback_config()
    allowed_models = kwargs.get("allowed_models")
    visited = {m for m in (requested,) if m}
    current = requested
    hops = 0
    error = None
    while True:
        for index, target in enumerate(plan):
            model = (current if index == 0 else
                     model_for(current, target, allowed_accounts,
                               allowed_models=allowed_models))
            if index and not model:
                log("[realm-fallback] 跳过 %s：没有 %r 的对等模型" % (target, current))
                continue
            body = payload if model == requested else dict(payload, model=model)
            try:
                if (target in ("codearts", "raccoon") and index == 0
                        and hops == 0 and primary_opener is not None):
                    stream, account, _billed, effort = primary_opener()
                elif target == "codearts":
                    stream, account, effort = _open_codearts(body, session_key, allowed_accounts)
                elif target == "raccoon":
                    stream, account, effort = _open_raccoon(body, session_key, allowed_accounts)
                else:
                    attempt_kwargs = dict(kwargs)
                    if allowed_accounts is not None:
                        attempt_kwargs["allowed_accounts"] = allowed_accounts
                    # The outer loop owns the model chain in this mode.
                    attempt_kwargs["allow_model_fallback"] = False
                    if index or hops:
                        attempt_kwargs.pop("prebuilt_body", None)
                    stream, account, effort = proxy.open_upstream_with_fallback(
                        body, session_key=session_key, target_realm=target,
                        allow_realm_fallback=(legacy_first if (index == 0 and hops == 0)
                                              else False),
                        **attempt_kwargs)
                served = (target if target in ("codearts", "raccoon")
                          else str(getattr(account, "realm", "") or target))
                if hops:
                    log("[routing-order] 全出口打满 -> 模型改走 %s（%s -> %s，出口 %s）"
                        % (model, requested or "-", model, served))
                elif index:
                    log("[realm-fallback] %s 限流，已改走 %s（%s → %s）"
                        % (realm, served, requested or "-", model))
                try:
                    stream._wb_routing_order = list(routing_order or ())
                    stream._wb_fallback_stage = ("model_fallback" if hops else
                                                ("realm_fallback" if index else ""))
                    stream._wb_fallback_hops = hops + (1 if index else 0)
                except Exception:
                    pass
                return stream, account, effort, served
            except Exception as exc:
                if not retryable(exc):
                    raise
                error = exc
                continue
        # 所有出口都失败了：只有「换模型可能修好」的错误才继续升级到模型链。
        if error is None:
            raise RuntimeError("no usable account for %s" % (requested or "?"))
        if not _model_quota_exhausted(error):
            raise error
        if hops >= wb_model_fallback.MAX_FALLBACK_HOPS:
            raise error
        next_model = _next_fallback_model(current, requested, realm, visited,
                                          allowed_models, cfg)
        if not next_model:
            raise error
        hops += 1
        visited.add(current)
        visited.add(next_model)
        log("[routing-order] model '%s' exhausted on all exits (%s) -> "
            "falling back to '%s' (hop %d/%d)"
            % (current, ",".join(plan), next_model, hops,
               wb_model_fallback.MAX_FALLBACK_HOPS))
        current = next_model


def open_cross_upstream(payload, session_key=None, target_realm=None,
                        allow_realm_fallback=True, allowed_accounts=None,
                        primary_opener=None, **kwargs):
    """按出口链依次尝试；返回 ``(stream, account, effort, served_realm)``。

    ``primary_opener`` 交给调用方传自己的原始开流函数（例如
    ``Handler._open_codearts_chat``），保证关闭回退时行为与改动前逐字节一致，
    也让只 mock 了该方法的既有测试继续成立。

    当 settings 的路由顺序把「跨出口回退」排在「模型 6004 降级链」之前时，
    这里接管模型链：模型打满先换出口，全部出口打满才换模型。
    """
    proxy = _proxy()
    routing_order = kwargs.pop("routing_order", None)
    if routing_order is None:
        try:
            import wb_settings
            routing_order = wb_settings.routing_order(_accounts_dir())
        except Exception:
            routing_order = None
    realm_first = bool(routing_order) and wb_routing_order.realm_before_model(routing_order)
    requested = str((payload or {}).get("model") or "")
    realm = target_realm or proxy.detect_model_realm(requested) or proxy.CURRENT_REALM
    if not enabled():
        if realm == "codearts":
            if primary_opener is not None:
                stream, account, _billed, effort = primary_opener()
                return stream, account, effort, "codearts"
            stream, account, effort = _open_codearts(payload, session_key, allowed_accounts)
            return stream, account, effort, "codearts"
        if realm == "raccoon":
            if primary_opener is not None:
                stream, account, _billed, effort = primary_opener()
                return stream, account, effort, "raccoon"
            stream, account, effort = _open_raccoon(payload, session_key, allowed_accounts)
            return stream, account, effort, "raccoon"
        fallback_kwargs = dict(kwargs)
        if allowed_accounts is not None:
            fallback_kwargs["allowed_accounts"] = allowed_accounts
        stream, account, effort = proxy.open_upstream_with_fallback(
            payload, session_key=session_key, target_realm=realm,
            allow_realm_fallback=allow_realm_fallback, **fallback_kwargs)
        return stream, account, effort, str(getattr(account, "realm", "") or realm)
    route_targets = targets(realm) if allow_realm_fallback else []
    # 有显式新链目标时严格按链；没有目标时才让旧 intl→cn 包装器兜底。
    # 否则 `intl>cn` 会重复尝试 cn，`intl>codearts` 又会先走未配置的 cn。
    legacy_first = allow_realm_fallback and not route_targets
    plan = [realm]
    for target in route_targets:
        if target not in plan:
            plan.append(target)
    if realm_first and _model_fallback_config().get("enabled") is True:
        return _open_realm_first(payload, session_key, requested, realm, plan,
                                 legacy_first, allowed_accounts, primary_opener, kwargs)
    error = None
    allowed_models = kwargs.get("allowed_models")
    for index, target in enumerate(plan):
        model = (requested if index == 0 else
                 model_for(requested, target, allowed_accounts,
                           allowed_models=allowed_models))
        if index and not model:
            log("[realm-fallback] 跳过 %s：没有 %r 的对等模型" % (target, requested))
            continue
        body = payload if model == requested else dict(payload, model=model)
        try:
            if target in ("codearts", "raccoon") and index == 0 and primary_opener is not None:
                stream, account, _billed, effort = primary_opener()
            elif target == "codearts":
                stream, account, effort = _open_codearts(body, session_key, allowed_accounts)
            elif target == "raccoon":
                stream, account, effort = _open_raccoon(body, session_key, allowed_accounts)
            else:
                attempt_kwargs = dict(kwargs)
                if allowed_accounts is not None:
                    attempt_kwargs["allowed_accounts"] = allowed_accounts
                if index:
                    # 源出口预构建的 body 只属于源模型；换目标后必须重建。
                    attempt_kwargs.pop("prebuilt_body", None)
                stream, account, effort = proxy.open_upstream_with_fallback(
                    body, session_key=session_key, target_realm=target,
                    allow_realm_fallback=(legacy_first if index == 0 else False),
                    **attempt_kwargs)
            served = (target if target in ("codearts", "raccoon")
                      else str(getattr(account, "realm", "") or target))
            if index:
                log("[realm-fallback] %s 限流，已改走 %s（%s → %s）"
                    % (realm, served, requested or "-", model))
            return stream, account, effort, served
        except Exception as exc:
            if not retryable(exc):
                raise
            error = exc
    if error is not None:
        raise error
    raise RuntimeError("no usable account for %s" % (requested or "?"))
