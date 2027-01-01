"""Panel settings snapshots and ordered configuration updates.

The proxy supplies live application state explicitly; this module never imports the launcher.
"""

import os
import re
import threading

import wb_chat_scheduling
import wb_accounts
import wb_codearts
import wb_identity
import wb_ledger
import wb_pool_scope
import wb_raccoon
import wb_routing_order
import wb_settings
import wb_update_request
import wb_upstream_pool
import wb_webprompts
import wb_credit_sync


def panel_options(app):
    """Return the non-key fields of the settings response."""
    manager = getattr(app, "_GATEWAY_MANAGER", None)
    engine = manager.active_engine() if manager is not None else "unknown"
    return {
        "gateway_wizard": os.environ.get("WB_WIZARD_ENABLED") == "1",
        "gateway_runtime_engine": engine,
        "credit_auto_sync": wb_credit_sync.enabled(),
        "gateway_upgrade_switchable": (
            os.environ.get("WB_UPGRADE_LAUNCH") == "1"
            and os.environ.get("WB_UPGRADE_LOCKED") != "1"
        ),
        "limits": wb_settings.limits_snapshot(app.ACCOUNTS_DIR),
        "reserve_credits": wb_settings.reserve_credits(app.ACCOUNTS_DIR),
        "credit_guard": wb_settings.credit_guard_config(app.ACCOUNTS_DIR),
        "daily_token_limit": wb_settings.daily_token_limit(app.ACCOUNTS_DIR),
        "daily_credit_limit": wb_settings.daily_credit_limit(app.ACCOUNTS_DIR),
        "model_daily_token_limit": wb_settings.model_daily_token_limit(app.ACCOUNTS_DIR),
        "pricing_refresh_minutes": wb_settings.pricing_refresh_minutes(app.ACCOUNTS_DIR),
        "credits_refresh_hours": wb_settings.credits_refresh_hours(app.ACCOUNTS_DIR),
        "realtime_credit_deduct": wb_settings.realtime_credit_deduct(app.ACCOUNTS_DIR),
        "expiring_today_first": wb_settings.expiring_today_first(app.ACCOUNTS_DIR),
        "prompt_redact": wb_settings.prompt_redact(app.ACCOUNTS_DIR),
        "section_max_height": wb_settings.section_max_height(app.ACCOUNTS_DIR),
        "schedule": dict(wb_settings.schedule_hours(app.ACCOUNTS_DIR),
                         daily_chat=wb_settings.daily_chat_times(app.ACCOUNTS_DIR),
                         daily_chat_effective=wb_settings.daily_chat_effective_times(
                             app.ACCOUNTS_DIR),
                         daily_chat_random=not bool(
                             wb_settings.daily_chat_times(app.ACCOUNTS_DIR))),
        "token_keepalive": wb_settings.token_keepalive(app.ACCOUNTS_DIR),
        "session_heartbeat": wb_settings.session_heartbeat_config(app.ACCOUNTS_DIR),
        "device_token_feeder": app._panel_device_token_feeder_status(app.ACCOUNTS_DIR),
        "ui_language": wb_settings.ui_language(app.ACCOUNTS_DIR),
        "pricing_variant_inherit": wb_settings.pricing_variant_inherit(app.ACCOUNTS_DIR),
        "pricing_enabled": wb_settings.pricing_enabled(app.ACCOUNTS_DIR),
        "auto_switch_product": wb_settings.auto_switch_product(app.ACCOUNTS_DIR),
        "auto_switch_products": wb_settings.auto_switch_products(app.ACCOUNTS_DIR),
        "default_login_products": wb_settings.default_login_products(app.ACCOUNTS_DIR),
        "login_warmup_minutes": wb_settings.login_warmup_minutes(app.ACCOUNTS_DIR),
        "enable_anthropic_messages": wb_settings.enable_anthropic_messages(app.ACCOUNTS_DIR),
        "tts_enabled": wb_settings.audio_enabled(app.ACCOUNTS_DIR, "tts"),
        "asr_enabled": wb_settings.audio_enabled(app.ACCOUNTS_DIR, "asr"),
        "tts_stream_enabled": wb_settings.tts_stream_enabled(app.ACCOUNTS_DIR),
        "model_aliases": wb_settings.model_aliases(app.ACCOUNTS_DIR),
        "model_aliases_enabled": wb_settings.model_aliases_enabled(app.ACCOUNTS_DIR),
        "unified_models": wb_settings.unified_models(app.ACCOUNTS_DIR),
        "unified_models_enabled": wb_settings.unified_models_enabled(app.ACCOUNTS_DIR),
        "codearts_pricing_estimate": wb_settings.codearts_pricing_estimate_enabled(app.ACCOUNTS_DIR),
        "raccoon_pricing_estimate": wb_settings.raccoon_pricing_estimate_enabled(app.ACCOUNTS_DIR),
        "stats_model_aliases": wb_settings.stats_model_aliases(app.ACCOUNTS_DIR),
        "model_reasoning_efforts": wb_settings.model_reasoning_efforts(app.ACCOUNTS_DIR),
        # 客户端直连用的两张表：claude-* 前缀映射、推理档位别名。返回生效值
        # （环境变量与内置默认已合并），面板只需展示与覆盖。
        "claude_aliases": wb_settings.effective_claude_aliases(app.ACCOUNTS_DIR),
        "claude_aliases_enabled": wb_settings.claude_aliases_enabled(app.ACCOUNTS_DIR),
        "effort_aliases": wb_settings.effective_effort_aliases(app.ACCOUNTS_DIR),
        "effort_aliases_enabled": wb_settings.effort_aliases_enabled(app.ACCOUNTS_DIR),
        "filter_models_by_key": wb_settings.filter_models_by_key(app.ACCOUNTS_DIR),
        "reasoning_effort_map": wb_settings.reasoning_effort_map(app.ACCOUNTS_DIR),
        "models_only_available": wb_settings.models_only_available(app.ACCOUNTS_DIR),
        "model_name_price_tag": wb_settings.model_name_price_tag(app.ACCOUNTS_DIR),
        "identity": wb_settings.identity_config(app.ACCOUNTS_DIR),
        "identity_version_defaults": wb_identity.default_versions(),
        "codearts": wb_codearts.masked_config(app.ACCOUNTS_DIR),
        "raccoon": wb_raccoon.masked_config(app.ACCOUNTS_DIR),
        "daily_activity": wb_settings.daily_activity_enabled(app.ACCOUNTS_DIR),
        "intl_checkin": wb_settings.intl_checkin_enabled(app.ACCOUNTS_DIR),
        "daily_chat_web": wb_settings.daily_chat_web(app.ACCOUNTS_DIR),
        "daily_chat_web_timeout":
            wb_settings.daily_chat_web_timeout(app.ACCOUNTS_DIR,
                                               default=wb_accounts.WEB_TURN_TIMEOUT),
        "daily_chat_web_timeout_default": wb_accounts.WEB_TURN_TIMEOUT,
        "daily_chat_web_timeout_max": wb_settings.DAILY_CHAT_WEB_TIMEOUT_MAX,
        "daily_chat_web_retry_backoff":
            wb_settings.daily_chat_web_retry_backoff(
                app.ACCOUNTS_DIR, default=wb_accounts.WEB_RETRY_BACKOFF),
        "daily_chat_web_retry_backoff_default": wb_accounts.WEB_RETRY_BACKOFF,
        "daily_chat_web_retry_backoff_max":
            wb_settings.DAILY_CHAT_WEB_RETRY_BACKOFF_MAX,
        "daily_chat_web_random_prompt":
            wb_settings.daily_chat_web_random_prompt(app.ACCOUNTS_DIR),
        "daily_chat_web_prompts": wb_settings.daily_chat_web_prompts(app.ACCOUNTS_DIR),
        "daily_chat_web_builtin_prompts": wb_webprompts.builtin_prompts(),
        "daily_chat_web_prompts_max": wb_settings.DAILY_CHAT_WEB_PROMPTS_MAX,
        # 预算模型的三个入口：有序候选序列、单账号总预算、启动补跑。
        # 旧的「最多尝试次数 / 失败重试 / 回退开关 / 回退组合」不再出现在面板上
        # （它们的值仍然被读取，用于把老部署的配置换算成预算与候选序列）。
        "daily_chat_models": wb_settings.daily_chat_models(app.ACCOUNTS_DIR),
        "daily_chat_models_max": wb_settings.DAILY_CHAT_MODELS_MAX,
        "daily_chat_prefer_flash":
            wb_settings.daily_chat_prefer_flash(app.ACCOUNTS_DIR),
        "cn_rewards_random_enabled":
            wb_settings.cn_rewards_random_enabled(app.ACCOUNTS_DIR),
        "checkin_delay_min":
            wb_settings.checkin_delay_range(app.ACCOUNTS_DIR)[0],
        "checkin_delay_max":
            wb_settings.checkin_delay_range(app.ACCOUNTS_DIR)[1],
        "checkin_jitter_minutes":
            wb_settings.checkin_jitter_minutes(app.ACCOUNTS_DIR),
        "daily_chat_budget": wb_settings.daily_chat_budget(
            app.ACCOUNTS_DIR, default=wb_accounts.WEB_BUDGET_DEFAULT),
        "daily_chat_budget_default": wb_accounts.WEB_BUDGET_DEFAULT,
        "daily_chat_budget_max": wb_settings.DAILY_CHAT_BUDGET_MAX,
        "daily_chat_startup_catchup":
            wb_settings.daily_chat_startup_catchup(app.ACCOUNTS_DIR),
        "daily_chat_web_fallback_activity":
            wb_settings.daily_chat_web_fallback_activity(app.ACCOUNTS_DIR),
        "local_web_tools": wb_settings.local_web_tools(app.ACCOUNTS_DIR),
        "image_format_policy": wb_settings.image_format_policy(app.ACCOUNTS_DIR),
        "web_gateway": wb_settings.web_gateway(app.ACCOUNTS_DIR),
        "remaining_priority_enabled":
            wb_settings.remaining_priority_enabled(app.ACCOUNTS_DIR),
        "egress_backoff_enabled":
            wb_settings.egress_backoff_enabled(app.ACCOUNTS_DIR),
        "pool_separation_enabled":
            wb_settings.pool_separation_enabled(app.ACCOUNTS_DIR),
        # The checkbox reflects the persisted preference; this reflects what
        # dispatch actually enforces (env vars and standalone pool entries win).
        "pool_separation_effective":
            wb_pool_scope.separation_enabled(),
        "restriction_hold_seconds":
            int(wb_settings.restriction_hold_seconds(app.ACCOUNTS_DIR)),
        "restriction_holds":
            app.all_restriction_holds(),
        "realm_fallback_enabled":
            wb_settings.realm_fallback_enabled(app.ACCOUNTS_DIR),
        "realm_fallback_chain": wb_settings.realm_fallback_chain(app.ACCOUNTS_DIR),
        "realm_fallback_key_realm": (
            "preference" if wb_settings.realm_fallback_key_is_preference(app.ACCOUNTS_DIR)
            else "pin"),
        "python_workers": wb_settings.load(app.ACCOUNTS_DIR).get("python_workers", "auto"),
        "chat_concurrency": wb_chat_scheduling.options(app),
        "account_max_concurrent":
            wb_settings.account_max_concurrent(app.ACCOUNTS_DIR),
        "account_max_concurrent_max":
            wb_settings.ACCOUNT_MAX_CONCURRENT_MAX,
        "account_inflight": app.account_inflight_snapshot(),
        "slow_mode": wb_settings.slow_mode_config(app.ACCOUNTS_DIR),
        "proxy_health": wb_settings.proxy_health_config(app.ACCOUNTS_DIR),
        "slow_mode_active_accounts": (
            app.slow_mode_active_snapshot()
            if hasattr(app, "slow_mode_active_snapshot") else {}
        ),
        "affinity_stable_key_enabled":
            wb_settings.affinity_stable_key_enabled(app.ACCOUNTS_DIR),
        # 媒体能力（生图 / 生视频）限额。路由始终开启，面板只画这四项。
        "media": wb_settings.media_config(app.ACCOUNTS_DIR),
        "media_limits": dict(wb_settings.MEDIA_LIMITS),
        "media_minimums": dict(wb_settings.MEDIA_MINIMUMS),
        "media_realms": list(wb_settings.MEDIA_REALMS),
        # 去水印与嵌入。同样默认关；读回去面板才知道开关该画在哪一格。
        "watermark": wb_settings.watermark_config(app.ACCOUNTS_DIR),
        "watermark_minimums": dict(wb_settings.WATERMARK_MINIMUMS),
        "watermark_limits": dict(wb_settings.WATERMARK_LIMITS),
        "embeddings": wb_settings.embeddings_config(app.ACCOUNTS_DIR),
        "embeddings_minimums": dict(wb_settings.EMBEDDINGS_MINIMUMS),
        "embeddings_limits": dict(wb_settings.EMBEDDINGS_LIMITS),
        "usage_upgrade_bytes": (app._USAGE_UPGRADE_BYTES if app._USAGE_UPGRADE_BYTES and
                                "usage_db_enabled" not in wb_settings.load(app.ACCOUNTS_DIR) else 0),
        "usage_db_enabled": bool(wb_ledger.store(app.USAGE_LOG)) or wb_settings.usage_db_enabled(app.ACCOUNTS_DIR),
        "usage_db": app.USAGE_DB.status() if app.USAGE_DB is not None else {"state": "off"},
        "log_db_enabled": wb_settings.log_db_enabled(app.ACCOUNTS_DIR),
        "stats_tz_beijing": wb_settings.stats_tz_beijing(app.ACCOUNTS_DIR),
        "log_db_max_rows": wb_settings.log_db_max_rows(app.ACCOUNTS_DIR),
        "log_db_max_days": wb_settings.log_db_max_days(app.ACCOUNTS_DIR),
        "log_db_max_bytes": wb_settings.log_db_max_bytes(app.ACCOUNTS_DIR),
        "accounts_collapsed": wb_settings.accounts_collapsed(app.ACCOUNTS_DIR),
        "accounts_separate_tab": wb_settings.accounts_separate_tab(app.ACCOUNTS_DIR),
        "key_before_hidden": wb_settings.key_before_hidden(app.ACCOUNTS_DIR),
        "hidden_pages": wb_settings.hidden_pages(app.ACCOUNTS_DIR),
        "update_check_enabled": wb_settings.update_check_enabled(app.ACCOUNTS_DIR),
        "update_check_proxy_slot": wb_settings.update_check_proxy_slot(app.ACCOUNTS_DIR),
        "update_check_proxy_slots": [
            {
                "id": slot.get("id") or "",
                "label": slot.get("label") or slot.get("name") or slot.get("id") or "",
                "enabled": slot.get("enabled", True) is not False,
            }
            for slot in app.proxy_slots_view()
        ],
        "keep_backups": wb_settings.keep_backups(app.ACCOUNTS_DIR),
        "keep_backups_max": wb_settings.MAX_KEEP_BACKUPS,
        "upstream": app._panel_upstream_config(app.ACCOUNTS_DIR),
        "cn_platform_strategy": wb_identity.cn_platform_strategy(app.ACCOUNTS_DIR),
        "outbound_tls": wb_upstream_pool.tls_status(),
        "device_token_status": app._panel_device_token_status(app.ACCOUNTS_DIR),
        "desktop_chat_compat": wb_settings.desktop_chat_compat(app.ACCOUNTS_DIR),
        "max_payload_mb": wb_settings.max_payload_mb(app.ACCOUNTS_DIR),
        "context_window": wb_settings.context_window_config(app.ACCOUNTS_DIR),
        "max_payload_bytes_effective": (wb_settings.max_payload_mb(app.ACCOUNTS_DIR) * 1024 * 1024
                                        if wb_settings.max_payload_mb(app.ACCOUNTS_DIR) is not None
                                        else app.MAX_PAYLOAD_BYTES),
        "usage": wb_settings.usage_config(app.ACCOUNTS_DIR),
        "prompt": wb_settings.prompt_config(app.ACCOUNTS_DIR),
        "content_rescue": app.CONTENT_RESCUE.stats(),
        "model_fallback": wb_settings.model_fallback_config(app.ACCOUNTS_DIR),
        "routing": wb_settings.routing_config(app.ACCOUNTS_DIR),
        "routing_status": wb_settings.routing_status(app.ACCOUNTS_DIR),
        "routing_stages": wb_routing_order.stages_view(
            wb_settings.routing_config(app.ACCOUNTS_DIR)),
        "routing_default_order": list(wb_routing_order.DEFAULT_ORDER),
        "routing_adjustable": list(wb_routing_order.ADJUSTABLE_STAGES),
        "ip_blacklist": wb_settings.ip_blacklist(app.ACCOUNTS_DIR),
        "window_probe": wb_settings.window_probe(app.ACCOUNTS_DIR),
        "quota_scan_models": wb_settings.quota_scan_models(app.ACCOUNTS_DIR),
        "quota_scan_interval_hours": app.quota_scan_interval_hours(),
        "quota_scans": app.quota_scan_snapshot(),
        "accounts_dir": app.ACCOUNTS_DIR,
        "usage_dir": app.USAGE_DIR,
        "settings_file": wb_settings.settings_path(app.ACCOUNTS_DIR),
        "settings_parse_error": wb_settings.settings_load_error(app.ACCOUNTS_DIR),
    }


DEVICE_TOKEN_PUT_MAX_BYTES = 256 * 1024


def device_token_get(app, handler):
    """Return redacted device-token status without exposing any token value."""
    return handler._json(200, app._panel_device_token_status(app.ACCOUNTS_DIR))


def device_token_account_get(app, handler, uid):
    """Return redacted per-account X-Device-Token resolution diagnostics."""
    acct = app.POOL.get(uid) if getattr(app, "POOL", None) is not None else None
    if acct is None:
        return handler._error(404, "account not found", "invalid_request_error")
    return handler._json(200, wb_accounts.account_device_token_status(app.ACCOUNTS_DIR, acct))


def device_token_put(app, handler, uid=""):
    """Accept a pushed global or per-UID device token (max 256 KiB body)."""
    import json as _json
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        return handler._error(400, "invalid Content-Length", "invalid_request_error")
    if length < 0 or length > DEVICE_TOKEN_PUT_MAX_BYTES:
        return handler._error(400, "invalid body (max 256 KiB)", "invalid_request_error")
    try:
        raw = handler.rfile.read(length) if length > 0 else b""
        if len(raw) > DEVICE_TOKEN_PUT_MAX_BYTES:
            return handler._error(400, "invalid body (max 256 KiB)", "invalid_request_error")
        payload = _json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        return handler._error(400, "invalid json", "invalid_request_error")
    if not isinstance(payload, dict):
        return handler._error(400, "body must be a JSON object", "invalid_request_error")
    token = payload.get("token")
    ttl_seconds = payload.get("ttl_seconds", 0)
    if ttl_seconds is None:
        ttl_seconds = 0
    try:
        status = wb_accounts.set_pushed_device_token(
            app.ACCOUNTS_DIR, token, uid=uid, ttl_seconds=ttl_seconds
        )
    except ValueError as exc:
        return handler._error(400, str(exc), "invalid_request_error")
    except Exception as exc:
        app.log("device token push failed: %s" % type(exc).__name__,
                level="WARN", tag="settings")
        return handler._error(500, "device token push failed", "server_error")
    return handler._json(200, {"ok": True, "device_token_status": status})


def device_token_delete(app, handler, uid="", clear_all=False):
    """Clear pushed global, single-UID, or all device tokens."""
    try:
        status = wb_accounts.clear_pushed_device_token(
            app.ACCOUNTS_DIR, uid=uid, clear_all=clear_all
        )
    except Exception as exc:
        app.log("device token clear failed: %s" % type(exc).__name__,
                level="WARN", tag="settings")
        return handler._error(500, "device token clear failed", "server_error")
    return handler._json(200, {"ok": True, "device_token_status": status})


def device_token_reload(app, handler):
    """Reload the cached device token without exposing the token itself."""
    try:
        wb_accounts.reload_device_token(app.ACCOUNTS_DIR)
    except Exception as exc:
        app.log("device token reload failed: %s" % type(exc).__name__,
            level="WARN", tag="settings")
        return handler._error(500, "device token reload failed",
                           "invalid_request_error")
    return handler._json(200, {
        "ok": True,
        "device_token_status": app._panel_device_token_status(app.ACCOUNTS_DIR),
    })


def device_token_feeder_detect(app, handler):
    """Redetect a local official Turing SDK without running any subprocess."""
    status = app._panel_device_token_feeder_status(app.ACCOUNTS_DIR, redetect=True)
    return handler._json(200, {
        "ok": True,
        "device_token_feeder": status,
    })


def device_token_feeder_refresh(app, handler):
    """Run one immediate refresh using the local official Turing SDK."""
    import wb_device_token_feeder
    feeder = getattr(app, "DEVICE_TOKEN_FEEDER", None)
    if feeder is None or getattr(feeder, "accounts_dir", None) != app.ACCOUNTS_DIR:
        feeder = wb_device_token_feeder.LocalDeviceTokenFeeder(
            app.ACCOUNTS_DIR,
            log=lambda msg: app.log("[设备令牌供给] %s" % msg, tag="settings"),
        )
    ok, fstatus = feeder.refresh_once(force=True)
    return handler._json(200, {
        "ok": bool(ok),
        "error": "" if ok else (fstatus.get("last_error") or "刷新失败"),
        "device_token_feeder": fstatus,
        "device_token_status": app._panel_device_token_status(app.ACCOUNTS_DIR),
    })


# A handler can return None after writing an error. Only this sentinel
# authorizes the next group of writes. Preserve the original order and
# partial-save semantics for older clients sending several groups together.
_CONTINUE = object()


def apply_options(app, handler, payload, reply):
    for apply in (_limits_and_schedule, _protocols_and_models,
                  _identity_and_daily_tasks, _routing_and_concurrency,
                  _storage_interface_and_updates, _upstreams_and_media):
        result = apply(app, handler, payload, reply)
        if result is not _CONTINUE:
            return result
    new_key = payload.get("api_key")
    if new_key is not None:
        new_key = str(new_key).strip()
        if new_key and len(new_key) < 4:
            return handler._error(400, "api key must be at least 4 characters",
                               "invalid_request_error")
        wb_settings.set_api_key(app.ACCOUNTS_DIR, new_key)
        app.API_KEY = new_key
        app.API_KEY_FILE_SET = True
        reply["api_key_set"] = bool(new_key)
    if payload.get("restart_scheduler"):
        if app.SCHEDULER:
            app.SCHEDULER.stop()
            app.SCHEDULER.start()
        reply["scheduler"] = "restarted"
    control = getattr(app, "_HYBRID_CONTROL", None)
    if getattr(control, "managed_panel", False) is True:
        reply["policy_pending"] = not control.reload_settings()
    reply.update(app.runtime_settings_view())
    return handler._json(200, reply)


def _limits_and_schedule(app, handler, payload, reply):
    if "credit_guard" in payload:
        try:
            wb_settings.validate_credit_guard(payload["credit_guard"])
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")

    if "auth_disabled" in payload:
        wb_settings.set_auth_disabled(app.ACCOUNTS_DIR, payload.get("auth_disabled"))
        reply["auth_disabled"] = bool(payload.get("auth_disabled"))

    # The four guards can arrive grouped under "limits" (the panel's own
    # shape) or as the flat top-level keys older clients still send, which
    # are read as the global default. Both land in the same grouped store,
    # so there is one source of truth no matter who writes it.
    limits_payload = payload.get("limits")
    if limits_payload is not None and not isinstance(limits_payload, dict):
        return handler._error(400, "limits must be an object",
                           "invalid_request_error")
    touched = set()
    for key in wb_settings.LIMIT_KEYS:
        grouped = (limits_payload or {}).get(key)
        if isinstance(grouped, dict):
            scopes = {scope: grouped[scope]
                      for scope in wb_settings.LIMIT_SCOPES
                      if scope in grouped}
        elif key in payload:
            scopes = {"global": payload.get(key)}
        else:
            continue
        for scope, raw in scopes.items():
            if scope == "global":
                if isinstance(raw, bool) or raw is None:
                    return handler._error(400, "%s must be a whole number" % key,
                                       "invalid_request_error")
                try:
                    number = int(raw)
                except (TypeError, ValueError):
                    return handler._error(400, "%s must be a whole number" % key,
                                       "invalid_request_error")
                if number < 0:
                    return handler._error(400, "%s cannot be negative" % key,
                                       "invalid_request_error")
            else:
                # Blank clears the override back to "inherit the global".
                if raw is None or raw == "":
                    number = None
                else:
                    if isinstance(raw, bool):
                        return handler._error(
                            400, "%s must be a whole number" % key,
                            "invalid_request_error")
                    try:
                        number = int(raw)
                    except (TypeError, ValueError):
                        return handler._error(
                            400, "%s must be a whole number" % key,
                            "invalid_request_error")
                    if number < 0:
                        return handler._error(
                            400, "%s cannot be negative" % key,
                            "invalid_request_error")
            wb_settings.set_limit(app.ACCOUNTS_DIR, key, scope, number)
            touched.add(key)
        reply[key] = wb_settings.limit_value(app.ACCOUNTS_DIR, key)
    if limits_payload is not None:
        reply["limits"] = wb_settings.limits_snapshot(app.ACCOUNTS_DIR)
    if "credit_guard" in payload:
        reply["credit_guard"] = wb_settings.set_credit_guard(app.ACCOUNTS_DIR, payload["credit_guard"])
        touched.add("credit_guard")
    if touched:
        if touched.intersection(("reserve_credits", "credit_guard")):
            app.apply_reserve_credits(refresh=True)
        if any(k in touched for k in ("daily_token_limit", "daily_credit_limit",
                                      "model_daily_token_limit")):
            # One pass refreshes all three: a limit edit is rare, and the
            # guards publish from the same fold anyway.
            app.apply_daily_guards(refresh=True)
        if any(k in touched for k in ("expiring_window_days", "expiring_share_cap")) and app.POOL:
            app.POOL.apply_expiring_window()

    if "pricing_enabled" in payload:
        raw = payload.get("pricing_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "pricing_enabled must be true or false",
                               "invalid_request_error")
        wb_settings.set_pricing_enabled(app.ACCOUNTS_DIR, raw)
        reply["pricing_enabled"] = raw
        if app.PRICING:
            app.PRICING.wake()
    if "pricing_refresh_minutes" in payload or "pricing_refresh_hours" in payload:
        # The interval is in minutes. The old field name is still accepted
        # (x60) so a panel page cached from the previous build cannot set
        # the wrong unit; it is answered under the new name.
        field = "pricing_refresh_minutes" \
            if "pricing_refresh_minutes" in payload else "pricing_refresh_hours"
        raw = payload.get(field)
        if isinstance(raw, bool) or raw is None:
            return handler._error(400, "%s must be a number" % field,
                               "invalid_request_error")
        try:
            minutes = float(raw)
        except (TypeError, ValueError):
            return handler._error(400, "%s must be a number" % field,
                               "invalid_request_error")
        if field == "pricing_refresh_hours":
            minutes *= 60.0
        if minutes < 0:
            return handler._error(400, "pricing_refresh_minutes cannot be negative",
                               "invalid_request_error")
        stored = wb_settings.set_pricing_refresh_minutes(app.ACCOUNTS_DIR, minutes)
        if app.PRICING:
            # A running wait picks the new interval up on the spot.
            app.PRICING.set_interval(stored)
        reply["pricing_refresh_minutes"] = stored
    if "credits_refresh_hours" in payload:
        # How stale a credit balance may get before the background refresher
        # updates it. Zero turns the refresher off.
        raw = payload.get("credits_refresh_hours")
        if isinstance(raw, bool) or raw is None:
            return handler._error(400, "credits_refresh_hours must be a number",
                               "invalid_request_error")
        try:
            hours = float(raw)
        except (TypeError, ValueError):
            return handler._error(400, "credits_refresh_hours must be a number",
                               "invalid_request_error")
        if hours < 0:
            return handler._error(400, "credits_refresh_hours cannot be negative",
                               "invalid_request_error")
        reply["credits_refresh_hours"] = \
            wb_settings.set_credits_refresh_hours(app.ACCOUNTS_DIR, hours)
        if app.CREDITS_REFRESHER:
            app.CREDITS_REFRESHER.wake()
    if "realtime_credit_deduct" in payload:
        raw = payload.get("realtime_credit_deduct")
        if not isinstance(raw, bool):
            return handler._error(400, "realtime_credit_deduct must be true or false",
                               "invalid_request_error")
        reply["realtime_credit_deduct"] = \
            wb_settings.set_realtime_credit_deduct(app.ACCOUNTS_DIR, raw)
    if "expiring_today_first" in payload:
        raw = payload.get("expiring_today_first")
        if not isinstance(raw, bool):
            return handler._error(400, "expiring_today_first must be true or false",
                               "invalid_request_error")
        reply["expiring_today_first"] = \
            wb_settings.set_expiring_today_first(app.ACCOUNTS_DIR, raw)
        if app.POOL:
            app.POOL.apply_expiring_window()
    if "prompt_redact" in payload:
        raw = payload.get("prompt_redact")
        if not isinstance(raw, dict):
            return handler._error(400, "prompt_redact must be an object",
                               "invalid_request_error")
        try:
            reply["prompt_redact"] = wb_settings.set_prompt_redact(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "section_max_height" in payload:
        # Panel window height cap in pixels; 0 turns the cap off. bool is an
        # int subclass and must be rejected explicitly - true would
        # otherwise store 1 and shrink every window to a sliver.
        raw = payload.get("section_max_height")
        if isinstance(raw, bool) or raw is None:
            return handler._error(400, "section_max_height must be a whole number",
                               "invalid_request_error")
        try:
            number = int(raw)
        except (TypeError, ValueError, OverflowError):
            # OverflowError: a JSON payload may carry Infinity (1e400),
            # which int() refuses - answer 400, not a 500.
            return handler._error(400, "section_max_height must be a whole number",
                               "invalid_request_error")
        # A fractional count is refused rather than truncated: int(-0.5) is
        # 0, which would slip past the negative check and silently turn the
        # cap off.
        if float(raw) != number:
            return handler._error(400, "section_max_height must be a whole number",
                               "invalid_request_error")
        if number < 0:
            return handler._error(400, "section_max_height cannot be negative",
                               "invalid_request_error")
        reply["section_max_height"] = \
            wb_settings.set_section_max_height(app.ACCOUNTS_DIR, number)
    if "schedule" in payload:
        raw = payload.get("schedule")
        if not isinstance(raw, dict):
            return handler._error(400, "schedule must be an object",
                               "invalid_request_error")
        if "daily_chat" in raw:
            try:
                wb_settings.set_daily_chat_times(app.ACCOUNTS_DIR,
                                                 raw.get("daily_chat"))
            except ValueError as exc:
                return handler._error(400, str(exc), "invalid_request_error")
        hours_patch = {k: v for k, v in raw.items() if k != "daily_chat"}
        if hours_patch:
            try:
                wb_settings.set_schedule_hours(app.ACCOUNTS_DIR, hours_patch)
            except ValueError as exc:
                return handler._error(400, str(exc), "invalid_request_error")
        reply["schedule"] = dict(
            wb_settings.schedule_hours(app.ACCOUNTS_DIR),
            daily_chat=wb_settings.daily_chat_times(app.ACCOUNTS_DIR))
    if "token_keepalive" in payload:
        try:
            reply["token_keepalive"] = wb_settings.set_token_keepalive(
                app.ACCOUNTS_DIR, payload.get("token_keepalive"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "session_heartbeat" in payload:
        try:
            reply["session_heartbeat"] = wb_settings.set_session_heartbeat_config(
                app.ACCOUNTS_DIR, payload.get("session_heartbeat"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "ui_language" in payload:
        # Instance-wide default language. The dashboard overrides this per
        # browser with localStorage; this value is the fallback when no
        # browser-local preference exists.
        raw = payload.get("ui_language")
        if not isinstance(raw, str) or raw not in ("zh", "zh-Hant", "en"):
            return handler._error(400, "ui_language must be zh, zh-Hant or en",
                               "invalid_request_error")
        reply["ui_language"] = wb_settings.set_ui_language(app.ACCOUNTS_DIR, raw)
    if "pricing_variant_inherit" in payload:
        # Strictly a JSON boolean, like the other switches: "false" as a
        # string would be truthy and silently keep the feature on.
        raw = payload.get("pricing_variant_inherit")
        if not isinstance(raw, bool):
            return handler._error(400, "pricing_variant_inherit must be true or false",
                               "invalid_request_error")
        previous = wb_settings.pricing_variant_inherit(app.ACCOUNTS_DIR)
        wb_settings.set_pricing_variant_inherit(app.ACCOUNTS_DIR, raw)
        reply["pricing_variant_inherit"] = raw
        if app.PRICING and previous != raw:
            # The switch only takes effect on the next fetch - a refresh
            # drops (off) or adds (on) the suffix-inherited assignments -
            # so kick one off rather than waiting out the interval.
            threading.Thread(target=app.PRICING.run_once, daemon=True,
                             name="price-refresh-inherit").start()
            reply["pricing_refresh_started"] = True
    return _CONTINUE


def _protocols_and_models(app, handler, payload, reply):
    if "enable_anthropic_messages" in payload:
        raw = payload.get("enable_anthropic_messages")
        if not isinstance(raw, bool):
            return handler._error(400, "enable_anthropic_messages must be true or false", "invalid_request_error")
        wb_settings.set_enable_anthropic_messages(app.ACCOUNTS_DIR, raw)
        reply["enable_anthropic_messages"] = raw
    for field, kind in (("tts_enabled", "tts"), ("asr_enabled", "asr")):
        if field not in payload:
            continue
        raw = payload.get(field)
        if not isinstance(raw, bool):
            return handler._error(
                400, "%s must be true or false" % field,
                "invalid_request_error")
        reply[field] = wb_settings.set_audio_enabled(
            app.ACCOUNTS_DIR, kind, raw)
    if "tts_stream_enabled" in payload:
        raw = payload.get("tts_stream_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "tts_stream_enabled must be true or false",
                                  "invalid_request_error")
        reply["tts_stream_enabled"] = wb_settings.set_tts_stream_enabled(
            app.ACCOUNTS_DIR, raw)
    if "model_aliases" in payload:
        try:
            cleaned = wb_settings.set_model_aliases(
                app.ACCOUNTS_DIR, payload.get("model_aliases"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["model_aliases"] = cleaned
    if "model_aliases_enabled" in payload:
        raw = payload.get("model_aliases_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "model_aliases_enabled must be true or false",
                               "invalid_request_error")
        wb_settings.set_model_aliases_enabled(app.ACCOUNTS_DIR, raw)
        reply["model_aliases_enabled"] = raw
    if "unified_models" in payload:
        try:
            cleaned = wb_settings.set_unified_models(
                app.ACCOUNTS_DIR, payload.get("unified_models"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["unified_models"] = cleaned
    if "unified_models_enabled" in payload:
        raw = payload.get("unified_models_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "unified_models_enabled must be true or false",
                               "invalid_request_error")
        wb_settings.set_unified_models_enabled(app.ACCOUNTS_DIR, raw)
        reply["unified_models_enabled"] = raw
    if "codearts_pricing_estimate" in payload:
        raw = payload.get("codearts_pricing_estimate")
        if not isinstance(raw, bool):
            return handler._error(400, "codearts_pricing_estimate must be true or false",
                               "invalid_request_error")
        reply["codearts_pricing_estimate"] = \
            wb_settings.set_codearts_pricing_estimate_enabled(app.ACCOUNTS_DIR, raw)
    if "raccoon_pricing_estimate" in payload:
        raw = payload.get("raccoon_pricing_estimate")
        if not isinstance(raw, bool):
            return handler._error(400, "raccoon_pricing_estimate must be true or false",
                               "invalid_request_error")
        reply["raccoon_pricing_estimate"] = \
            wb_settings.set_raccoon_pricing_estimate_enabled(app.ACCOUNTS_DIR, raw)
    if "model_reasoning_efforts" in payload:
        try:
            reply["model_reasoning_efforts"] = wb_settings.set_model_reasoning_efforts(
                app.ACCOUNTS_DIR, payload["model_reasoning_efforts"])
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "stats_model_aliases" in payload:
        raw = payload.get("stats_model_aliases")
        if not isinstance(raw, dict):
            return handler._error(400, "stats_model_aliases must be an object",
                               "invalid_request_error")
        reply["stats_model_aliases"] = wb_settings.set_stats_model_aliases(
            app.ACCOUNTS_DIR, raw)
    if "claude_aliases" in payload:
        try:
            cleaned = wb_settings.set_claude_aliases(
                app.ACCOUNTS_DIR, payload.get("claude_aliases"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["claude_aliases"] = cleaned
    if "claude_aliases_enabled" in payload:
        raw = payload.get("claude_aliases_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "claude_aliases_enabled must be true or false",
                               "invalid_request_error")
        wb_settings.set_claude_aliases_enabled(app.ACCOUNTS_DIR, raw)
        reply["claude_aliases_enabled"] = raw
    if "effort_aliases" in payload:
        try:
            cleaned = wb_settings.set_effort_aliases(
                app.ACCOUNTS_DIR, payload.get("effort_aliases"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["effort_aliases"] = cleaned
    if "effort_aliases_enabled" in payload:
        raw = payload.get("effort_aliases_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "effort_aliases_enabled must be true or false",
                               "invalid_request_error")
        wb_settings.set_effort_aliases_enabled(app.ACCOUNTS_DIR, raw)
        reply["effort_aliases_enabled"] = raw
    if "filter_models_by_key" in payload:
        raw = payload.get("filter_models_by_key")
        if not isinstance(raw, bool):
            return handler._error(400, "filter_models_by_key must be true or false", "invalid_request_error")
        wb_settings.set_filter_models_by_key(app.ACCOUNTS_DIR, raw)
        reply["filter_models_by_key"] = raw
    if "reasoning_effort_map" in payload:
        raw = payload.get("reasoning_effort_map")
        if not isinstance(raw, bool):
            return handler._error(400, "reasoning_effort_map must be true or false", "invalid_request_error")
        wb_settings.set_reasoning_effort_map(app.ACCOUNTS_DIR, raw)
        reply["reasoning_effort_map"] = raw
    if "models_only_available" in payload:
        raw = payload.get("models_only_available")
        if not isinstance(raw, bool):
            return handler._error(400, "models_only_available must be true or false",
                               "invalid_request_error")
        wb_settings.set_models_only_available(app.ACCOUNTS_DIR, raw)
        reply["models_only_available"] = raw
    if "model_name_price_tag" in payload:
        raw = payload.get("model_name_price_tag")
        if not isinstance(raw, bool):
            return handler._error(400, "model_name_price_tag must be true or false",
                               "invalid_request_error")
        wb_settings.set_model_name_price_tag(app.ACCOUNTS_DIR, raw)
        reply["model_name_price_tag"] = raw
    return _CONTINUE


def _identity_and_daily_tasks(app, handler, payload, reply):
    if "identity" in payload:
        raw = payload.get("identity")
        if not isinstance(raw, dict):
            return handler._error(400, "identity must be an object",
                               "invalid_request_error")
        if "private_data" in raw:
            try:
                value = wb_settings.set_identity_private_data(
                    app.ACCOUNTS_DIR, raw.get("private_data"))
            except ValueError as exc:
                return handler._error(400, str(exc), "invalid_request_error")
            reply["identity_private_data"] = value
    if "identity_versions" in payload:
        password = payload.get("panel_password") or ""
        try:
            valid = wb_settings.verify_panel_password(app.ACCOUNTS_DIR, password)
        except (wb_settings.PanelPasswordCryptoError, wb_settings.SettingsCorrupt) as exc:
            app.log("panel      : failed verifying password: %s" % exc)
            return handler._error(500, str(exc), "server_error")
        if not valid:
            return handler._error(401, "invalid panel password",
                               "invalid_request_error")
        raw = payload.get("identity_versions")
        if not isinstance(raw, dict):
            return handler._error(400, "identity_versions must be an object",
                               "invalid_request_error")
        try:
            stored = wb_settings.set_identity_versions(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        wb_identity.configure_versions(stored)
        reply["identity_versions"] = stored
    if "auto_switch_product" in payload:
        # Strictly a JSON boolean: a string like "false" would be truthy and
        # silently switch the feature on, which is the one thing an operator
        # turning it off must not get.
        raw = payload.get("auto_switch_product")
        if not isinstance(raw, bool):
            return handler._error(400, "auto_switch_product must be true or false",
                               "invalid_request_error")
        wb_settings.set_auto_switch_product(app.ACCOUNTS_DIR, raw)
        reply["auto_switch_product"] = raw
    if "auto_switch_products" in payload:
        # 允许自动切换落在哪些身份上：必须是已知 product id 的列表。
        raw = payload.get("auto_switch_products")
        if not isinstance(raw, list) or any(not isinstance(p, str) for p in raw):
            return handler._error(
                400, "auto_switch_products must be a list of product ids",
                "invalid_request_error")
        try:
            clean = wb_settings.set_auto_switch_products(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["auto_switch_products"] = clean
    if "default_login_products" in payload:
        raw = payload.get("default_login_products")
        if not isinstance(raw, dict):
            return handler._error(
                400, "default_login_products must be an object",
                "invalid_request_error")
        try:
            stored = wb_settings.set_default_login_products(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["default_login_products"] = stored
    if "login_warmup_minutes" in payload:
        raw = payload.get("login_warmup_minutes")
        if isinstance(raw, bool):
            return handler._error(
                400, "login_warmup_minutes must be an integer between 0 and %d" % wb_settings.LOGIN_WARMUP_MINUTES_MAX,
                "invalid_request_error")
        try:
            stored = wb_settings.set_login_warmup_minutes(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["login_warmup_minutes"] = stored
    if "daily_activity" in payload:
        # Strictly a JSON boolean, like the other switches: a string "false"
        # must not be read as "on" (or the other way round).
        raw = payload.get("daily_activity")
        if not isinstance(raw, bool):
            return handler._error(400, "daily_activity must be true or false",
                               "invalid_request_error")
        reply["daily_activity"] = wb_settings.set_daily_activity_enabled(
            app.ACCOUNTS_DIR, raw)
    if "intl_checkin" in payload:
        raw = payload.get("intl_checkin")
        if not isinstance(raw, bool):
            return handler._error(400, "intl_checkin must be true or false",
                               "invalid_request_error")
        wb_settings.set_intl_checkin_enabled(app.ACCOUNTS_DIR, raw)
        reply["intl_checkin"] = raw
    if "daily_chat_web" in payload:
        raw = payload.get("daily_chat_web")
        if not isinstance(raw, bool):
            return handler._error(400, "daily_chat_web must be true or false",
                               "invalid_request_error")
        wb_settings.set_daily_chat_web(app.ACCOUNTS_DIR, raw)
        reply["daily_chat_web"] = raw
    if "daily_chat_web_timeout" in payload:
        # Whole seconds only, and bounded: the retry doubles this, so a
        # stray extra digit would park the scheduler on one account for
        # hours. wb_settings owns both checks and the message.
        raw = payload.get("daily_chat_web_timeout")
        try:
            wb_settings.set_daily_chat_web_timeout(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["daily_chat_web_timeout"] = raw
    if "daily_chat_web_retry_backoff" in payload:
        # Whole seconds, 0 = off. Only rounds that never reached the turn
        # sleep, and each wait is capped, so a stray extra digit costs
        # seconds rather than hours - wb_settings owns both checks.
        raw = payload.get("daily_chat_web_retry_backoff")
        try:
            wb_settings.set_daily_chat_web_retry_backoff(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["daily_chat_web_retry_backoff"] = raw
    if "daily_chat_web_random_prompt" in payload:
        raw = payload.get("daily_chat_web_random_prompt")
        if not isinstance(raw, bool):
            return handler._error(400, "daily_chat_web_random_prompt must be true or false",
                               "invalid_request_error")
        wb_settings.set_daily_chat_web_random_prompt(app.ACCOUNTS_DIR, raw)
        reply["daily_chat_web_random_prompt"] = raw
    if "daily_chat_web_prompts" in payload:
        raw = payload.get("daily_chat_web_prompts")
        if not isinstance(raw, (list, tuple, str)):
            return handler._error(
                400, "daily_chat_web_prompts must be a list or newline string",
                "invalid_request_error")
        reply["daily_chat_web_prompts"] = \
            wb_settings.set_daily_chat_web_prompts(app.ACCOUNTS_DIR, raw)
    if "daily_chat_web_concurrency" in payload:
        raw = payload.get("daily_chat_web_concurrency")
        try:
            wb_settings.set_daily_chat_web_concurrency(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["daily_chat_web_concurrency"] = raw
    if "image_format_policy" in payload:
        try:
            reply["image_format_policy"] = wb_settings.set_image_format_policy(
                app.ACCOUNTS_DIR, payload.get("image_format_policy"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "daily_chat_models" in payload:
        # Ordered candidate list: first entry runs first, the rest are the
        # fallback combination. An empty list means "automatic". Every id
        # has to look like a model id - a stray value here would be sent
        # upstream on every daily run.
        raw = payload.get("daily_chat_models")
        if isinstance(raw, str):
            raw = [part for part in re.split(r"[,\n]", raw) if part.strip()]
        if not isinstance(raw, (list, tuple)):
            return handler._error(
                400, "daily_chat_models must be a list or comma string",
                "invalid_request_error")
        for item in raw:
            if not isinstance(item, str) or len(item) > 64 or \
                    (item and not re.match(r"^[A-Za-z0-9._:-]+$", item)):
                return handler._error(
                    400, "daily_chat_models entries must be model ids",
                    "invalid_request_error")
        if len(raw) > wb_settings.DAILY_CHAT_MODELS_MAX:
            return handler._error(
                400, "daily_chat_models cannot hold more than %d models"
                     % wb_settings.DAILY_CHAT_MODELS_MAX,
                "invalid_request_error")
        reply["daily_chat_models"] = \
            wb_settings.set_daily_chat_models(app.ACCOUNTS_DIR, raw)
    if "cn_rewards_random_enabled" in payload:
        try:
            reply["cn_rewards_random_enabled"] = wb_settings.set_cn_rewards_random_enabled(
                app.ACCOUNTS_DIR, payload["cn_rewards_random_enabled"])
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "checkin_delay_min" in payload or "checkin_delay_max" in payload:
        cur_min, cur_max = wb_settings.checkin_delay_range(app.ACCOUNTS_DIR)
        raw_min = payload.get("checkin_delay_min", cur_min)
        raw_max = payload.get("checkin_delay_max", cur_max)
        try:
            lo, hi = wb_settings.set_checkin_delay_range(
                app.ACCOUNTS_DIR, raw_min, raw_max)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["checkin_delay_min"] = lo
        reply["checkin_delay_max"] = hi
    if "checkin_jitter_minutes" in payload:
        try:
            reply["checkin_jitter_minutes"] = wb_settings.set_checkin_jitter_minutes(
                app.ACCOUNTS_DIR, payload["checkin_jitter_minutes"])
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "daily_chat_prefer_flash" in payload:
        raw = payload.get("daily_chat_prefer_flash")
        if not isinstance(raw, bool):
            return handler._error(
                400, "daily_chat_prefer_flash must be true or false",
                "invalid_request_error")
        wb_settings.set_daily_chat_prefer_flash(app.ACCOUNTS_DIR, raw)
        reply["daily_chat_prefer_flash"] = raw
    if "daily_chat_budget" in payload:
        # Whole seconds, 0 = no budget. This is the only time bound of the
        # whole web activity, so wb_settings owns the range check and the
        # message; a stray extra digit would park the scheduler.
        raw = payload.get("daily_chat_budget")
        try:
            wb_settings.set_daily_chat_budget(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["daily_chat_budget"] = raw
    if "daily_chat_startup_catchup" in payload:
        raw = payload.get("daily_chat_startup_catchup")
        if not isinstance(raw, bool):
            return handler._error(
                400, "daily_chat_startup_catchup must be true or false",
                "invalid_request_error")
        wb_settings.set_daily_chat_startup_catchup(app.ACCOUNTS_DIR, raw)
        reply["daily_chat_startup_catchup"] = raw
    if "daily_chat_web_fallback_activity" in payload:
        raw = payload.get("daily_chat_web_fallback_activity")
        if not isinstance(raw, bool):
            return handler._error(
                400, "daily_chat_web_fallback_activity must be true or false",
                "invalid_request_error")
        wb_settings.set_daily_chat_web_fallback_activity(app.ACCOUNTS_DIR, raw)
        reply["daily_chat_web_fallback_activity"] = raw
    return _CONTINUE


def _routing_and_concurrency(app, handler, payload, reply):
    if "local_web_tools" in payload:
        raw = payload.get("local_web_tools")
        if not isinstance(raw, bool):
            return handler._error(400, "local_web_tools must be true or false",
                               "invalid_request_error")
        wb_settings.set_local_web_tools(app.ACCOUNTS_DIR, raw)
        reply["local_web_tools"] = raw
    if "web_gateway" in payload:
        try:
            reply["web_gateway"] = wb_settings.set_web_gateway(
                app.ACCOUNTS_DIR, payload.get("web_gateway"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "remaining_priority_enabled" in payload:
        raw = payload.get("remaining_priority_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "remaining_priority_enabled must be true or false",
                               "invalid_request_error")
        wb_settings.set_remaining_priority_enabled(app.ACCOUNTS_DIR, raw)
        reply["remaining_priority_enabled"] = raw
    if "egress_backoff_enabled" in payload:
        # 出口级瞬时失败退避（issue #271）：与 remaining_priority_enabled
        # 同一形状——严格 JSON 布尔，字符串 "false" 会是真值。
        raw = payload.get("egress_backoff_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "egress_backoff_enabled must be true or false",
                               "invalid_request_error")
        wb_settings.set_egress_backoff_enabled(app.ACCOUNTS_DIR, raw)
        reply["egress_backoff_enabled"] = raw
        if not raw and app.POOL is not None:
            # 关掉就立刻清掉池里上一次推的权重，不等下一个请求；打开则
            # 由下一个请求照常推（此刻就算推也要先折一次剩余估算，没必要
            # 为一个开关多付这一趟）。
            app.POOL.apply_remaining_weights(None)
    if "pool_separation_enabled" in payload:
        raw = payload.get("pool_separation_enabled")
        if not isinstance(raw, bool):
            return handler._error(
                400, "pool_separation_enabled must be true or false",
                "invalid_request_error")
        wb_settings.set_pool_separation_enabled(app.ACCOUNTS_DIR, raw)
        reply["pool_separation_enabled"] = raw
    if "slow_mode" in payload:
        try:
            reply["slow_mode"] = wb_settings.set_slow_mode(
                app.ACCOUNTS_DIR, payload.get("slow_mode"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "proxy_health" in payload:
        try:
            reply["proxy_health"] = wb_settings.set_proxy_health(
                app.ACCOUNTS_DIR, payload.get("proxy_health"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        saved_slots = wb_settings.proxy_slots(app.ACCOUNTS_DIR)
        if app.POOL:
            app.POOL.apply_proxy_slots(saved_slots)
        try:
            import wb_codearts
            wb_codearts.apply_proxy_slots(app.ACCOUNTS_DIR, saved_slots)
        except Exception:
            pass
        try:
            import wb_raccoon
            wb_raccoon.apply_proxy_slots(app.ACCOUNTS_DIR, saved_slots)
        except Exception:
            pass
    if "realm_fallback_enabled" in payload:
        # 跨出口回退（默认关）：与 remaining_priority_enabled 同一形状——
        # 严格 JSON 布尔，字符串 "false" 会是真值。
        raw = payload.get("realm_fallback_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "realm_fallback_enabled must be true or false",
                               "invalid_request_error")
        wb_settings.set_realm_fallback_enabled(app.ACCOUNTS_DIR, raw)
        reply["realm_fallback_enabled"] = raw
    if "realm_fallback_chain" in payload:
        try:
            reply["realm_fallback_chain"] = wb_settings.set_realm_fallback_chain(
                app.ACCOUNTS_DIR, payload.get("realm_fallback_chain"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "realm_fallback_key_realm" in payload:
        try:
            reply["realm_fallback_key_realm"] = wb_settings.set_realm_fallback_key_realm(
                app.ACCOUNTS_DIR, payload.get("realm_fallback_key_realm"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "restriction_hold_seconds" in payload:
        raw = payload.get("restriction_hold_seconds")
        try:
            val = float(raw)
            if val < 0:
                raise ValueError("negative")
            saved = wb_settings.set_restriction_hold_seconds(app.ACCOUNTS_DIR, val)
            app.clamp_restriction_holds(saved)
            reply["restriction_hold_seconds"] = saved
        except (ValueError, TypeError):
            return handler._error(400, "restriction_hold_seconds must be a non-negative number",
                               "invalid_request_error")
    if "account_max_concurrent" in payload:
        # 账号级并发上限：0 = 不限（默认，与上游一字不差）；1..10 = 每账号
        # 同时最多几个 chat 请求。严格整数，字符串 "1" 不算数（它会被当成
        # 布尔/字符串混进 settings.json，下次读出来就不是上限了）。
        raw = payload.get("account_max_concurrent")
        if isinstance(raw, bool) or not isinstance(raw, int):
            return handler._error(
                400, "account_max_concurrent must be a whole number",
                "invalid_request_error")
        try:
            value = wb_settings.set_account_max_concurrent(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["account_max_concurrent"] = value
    if "affinity_stable_key_enabled" in payload:
        # 更稳的会话粘滞键：严格 JSON 布尔（字符串 "false" 会是真值）。
        raw = payload.get("affinity_stable_key_enabled")
        if not isinstance(raw, bool):
            return handler._error(
                400, "affinity_stable_key_enabled must be true or false",
                "invalid_request_error")
        wb_settings.set_affinity_stable_key_enabled(app.ACCOUNTS_DIR, raw)
        reply["affinity_stable_key_enabled"] = raw
    return _CONTINUE


def _storage_interface_and_updates(app, handler, payload, reply):
    if "usage_db_enabled" in payload:
        raw = payload["usage_db_enabled"]
        if not isinstance(raw, bool):
            return handler._error(400, "usage_db_enabled must be true or false",
                               "invalid_request_error")
        if not raw and wb_ledger.store(app.USAGE_LOG):
            return handler._error(409, "Restore a legacy backup to use JSONL.", "invalid_request_error")
        with app._USAGE_DB_LOCK:
            wb_settings.set_usage_db_enabled(app.ACCOUNTS_DIR, raw)
        reply["usage_db_enabled"] = raw
    if "log_db_enabled" in payload or "log_db_max_rows" in payload \
            or "log_db_max_days" in payload or "log_db_max_bytes" in payload:
        # 日志落库（默认关闭）：开关与三条保留上限一次提交里可以任选子集，
        # 没带到的键原样保留。上限留空（null / "" / 0）一律存成「不限」。
        log_db_touched = False
        if "log_db_enabled" in payload:
            raw = payload.get("log_db_enabled")
            if not isinstance(raw, bool):
                return handler._error(400, "log_db_enabled must be true or false",
                                   "invalid_request_error")
            wb_settings.set_log_db_enabled(app.ACCOUNTS_DIR, raw)
            reply["log_db_enabled"] = raw
            log_db_touched = True
        for key, setter in (
                ("log_db_max_rows", wb_settings.set_log_db_max_rows),
                ("log_db_max_days", wb_settings.set_log_db_max_days),
                ("log_db_max_bytes", wb_settings.set_log_db_max_bytes)):
            if key in payload:
                reply[key] = setter(app.ACCOUNTS_DIR, payload.get(key))
                log_db_touched = True
        if log_db_touched:
            app.apply_log_db_settings()
    if "stats_tz_beijing" in payload:
        # 统计时区（默认关）：关着的时候全部按宿主时区，与上游一字不差；
        # 开启后所有对外可见时间与日 / 小时分桶改用固定 +08:00。保存后立即
        # 生效，并清掉按日键缓存的表。
        raw = payload.get("stats_tz_beijing")
        if not isinstance(raw, bool):
            return handler._error(400, "stats_tz_beijing must be true or false",
                               "invalid_request_error")
        wb_settings.set_stats_tz_beijing(app.ACCOUNTS_DIR, raw)
        reply["stats_tz_beijing"] = raw
        app.configure_timezone(raw)
    if "accounts_collapsed" in payload:
        # A disclosure state, and the only thing this branch may touch: the
        # submission carries just this key, so the settings it does not name
        # survive the write.
        raw = payload.get("accounts_collapsed")
        if not isinstance(raw, bool):
            return handler._error(400, "accounts_collapsed must be true or false",
                               "invalid_request_error")
        wb_settings.set_accounts_collapsed(app.ACCOUNTS_DIR, raw)
        reply["accounts_collapsed"] = raw
    if "accounts_separate_tab" in payload:
        # Same shape again: strictly a JSON boolean, because "false" as a
        # string would be truthy and silently split the nav.
        raw = payload.get("accounts_separate_tab")
        if not isinstance(raw, bool):
            return handler._error(400, "accounts_separate_tab must be true or false",
                               "invalid_request_error")
        wb_settings.set_accounts_separate_tab(app.ACCOUNTS_DIR, raw)
        reply["accounts_separate_tab"] = raw
    if "key_before_hidden" in payload:
        # Same shape as accounts_collapsed: one disclosure state per
        # submission, and strictly a JSON boolean, because "false" as a
        # string would be truthy and silently fold the row away.
        raw = payload.get("key_before_hidden")
        if not isinstance(raw, bool):
            return handler._error(400, "key_before_hidden must be true or false",
                               "invalid_request_error")
        wb_settings.set_key_before_hidden(app.ACCOUNTS_DIR, raw)
        reply["key_before_hidden"] = raw
    if "hidden_pages" in payload:
        # A list of page keys, and the only thing this branch may touch: the
        # submission carries just this key, so the settings it does not name
        # survive the write. A bare string would iterate character by
        # character and hide nothing but garbage, so anything that is not a
        # list of strings is rejected outright rather than normalised away.
        raw = payload.get("hidden_pages")
        if not isinstance(raw, list) or any(not isinstance(k, str) for k in raw):
            return handler._error(400, "hidden_pages must be a list of page keys",
                               "invalid_request_error")
        # Reply with the normalised list, not the raw one: keys the request
        # spelled wrong are dropped on the way in, so the panel echoes back
        # what was actually stored.
        reply["hidden_pages"] = wb_settings.set_hidden_pages(app.ACCOUNTS_DIR, raw)
    if "update_check_enabled" in payload:
        # Strictly a JSON boolean, like the switches above: "false" as a
        # string would be truthy and silently start the daily GitHub call.
        raw = payload.get("update_check_enabled")
        if not isinstance(raw, bool):
            return handler._error(400, "update_check_enabled must be true or false",
                               "invalid_request_error")
        wb_settings.set_update_check_enabled(app.ACCOUNTS_DIR, raw)
        reply["update_check_enabled"] = raw
        if app.UPDATES and raw:
            # Turning it on should not wait out the rest of the poll sleep.
            app.UPDATES.wake()
    if "update_check_proxy_slot" in payload:
        raw = payload.get("update_check_proxy_slot")
        if not isinstance(raw, str):
            return handler._error(400, "update_check_proxy_slot must be a string",
                               "invalid_request_error")
        slot_id = raw.strip()
        if (slot_id
                and slot_id != wb_settings.UPDATE_CHECK_PROXY_SYSTEM
                and not wb_settings.find_proxy_slot(app.ACCOUNTS_DIR, slot_id)):
            return handler._error(400, "update_check_proxy_slot does not exist",
                               "invalid_request_error")
        reply["update_check_proxy_slot"] = (
            wb_settings.set_update_check_proxy_slot(app.ACCOUNTS_DIR, slot_id))
        if app.UPDATES:
            # Apply the new route on the next check without a restart.
            app.UPDATES.wake()
    if "keep_backups" in payload:
        # An integer count, not a boolean-ish string: "2" would otherwise
        # be accepted by int() and "true" would silently become 1.
        raw = payload.get("keep_backups")
        if isinstance(raw, bool) or not isinstance(raw, int):
            return handler._error(400, "keep_backups must be an integer 0-3",
                               "invalid_request_error")
        stored = wb_settings.set_keep_backups(app.ACCOUNTS_DIR, raw)
        reply["keep_backups"] = stored
        # The panel's hint promises this takes effect now: a lower value
        # has to drop the extra folders immediately, not at the next update.
        reply["pruned_backups"] = wb_update_request.apply_keep_backups(stored)
    if "max_payload_mb" in payload:
        try:
            reply["max_payload_mb"] = wb_settings.set_max_payload_mb(app.ACCOUNTS_DIR, payload["max_payload_mb"])
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "context_window" in payload:
        try:
            reply["context_window"] = wb_settings.set_context_window_config(
                app.ACCOUNTS_DIR, payload.get("context_window"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    return _CONTINUE


def _upstreams_and_media(app, handler, payload, reply):
    if "upstream" in payload:
        raw = payload.get("upstream")
        if not isinstance(raw, dict):
            return handler._error(400, "upstream must be an object",
                               "invalid_request_error")
        try:
            patch = wb_settings.validate_upstream_patch(raw)
            wb_settings.set_upstream_config(app.ACCOUNTS_DIR, patch)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["upstream"] = app._panel_upstream_config(app.ACCOUNTS_DIR)
        reply["cn_platform_strategy"] = wb_identity.cn_platform_strategy(app.ACCOUNTS_DIR)
        reply["device_token_status"] = app._panel_device_token_status(app.ACCOUNTS_DIR)
    if "device_token_feeder" in payload:
        try:
            wb_settings.set_device_token_feeder_config(
                app.ACCOUNTS_DIR, payload.get("device_token_feeder"))
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        feeder = getattr(app, "DEVICE_TOKEN_FEEDER", None)
        if feeder is not None:
            feeder.wake()
        reply["device_token_feeder"] = app._panel_device_token_feeder_status(
            app.ACCOUNTS_DIR, redetect=True)
        reply["device_token_status"] = app._panel_device_token_status(app.ACCOUNTS_DIR)
    if "desktop_chat_compat" in payload:
        raw = payload.get("desktop_chat_compat")
        if not isinstance(raw, bool):
            return handler._error(
                400, "desktop_chat_compat must be true or false",
                "invalid_request_error")
        wb_settings.set_desktop_chat_compat(app.ACCOUNTS_DIR, raw)
        reply["desktop_chat_compat"] = raw
    if "usage" in payload:
        raw = payload.get("usage")
        if not isinstance(raw, dict):
            return handler._error(400, "usage must be an object",
                               "invalid_request_error")
        try:
            patch = wb_settings.validate_usage_patch(raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        wb_settings.set_usage_config(app.ACCOUNTS_DIR, patch)
        reply["usage"] = wb_settings.usage_config(app.ACCOUNTS_DIR)
    if "prompt" in payload:
        raw = payload.get("prompt")
        if not isinstance(raw, dict):
            return handler._error(400, "prompt must be an object",
                               "invalid_request_error")
        try:
            patch = wb_settings.validate_prompt_patch(raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        wb_settings.set_prompt_config(app.ACCOUNTS_DIR, patch)
        reply["prompt"] = wb_settings.prompt_config(app.ACCOUNTS_DIR)
    if "window_probe" in payload:
        raw = payload.get("window_probe")
        if not isinstance(raw, bool):
            return handler._error(400, "window_probe must be true or false",
                               "invalid_request_error")
        wb_settings.set_window_probe(app.ACCOUNTS_DIR, raw)
        reply["window_probe"] = raw
    if "quota_scan_models" in payload:
        raw_models = payload.get("quota_scan_models")
        # The watch list is either a list of model ids or nothing at all
        # (clearing it switches the scanner off); anything else is a panel
        # bug worth rejecting rather than silently dropping every model.
        if raw_models is not None and not isinstance(raw_models, list):
            return handler._error(400, "quota_scan_models must be a list of model ids",
                               "invalid_request_error")
        if isinstance(raw_models, list):
            for item in raw_models:
                if item is not None and not isinstance(item, str):
                    return handler._error(400, "quota_scan_models holds a non-string entry",
                                       "invalid_request_error")
        if len(raw_models or []) > 200:
            return handler._error(400, "quota_scan_models cannot hold more than 200 models",
                               "invalid_request_error")
        wb_settings.set_quota_scan_models(app.ACCOUNTS_DIR, raw_models)
        reply["quota_scan_models_saved"] = len(
            wb_settings.quota_scan_models(app.ACCOUNTS_DIR))
    if "media" in payload:
        # 媒体设置的写入点。**这张白名单是必须的**：_handle_settings_save 只认
        # 显式列出的键，未列出的键会被静默忽略——前端会回「保存成功」而实际
        # 什么都没落盘，那是这类改动最难查的一种坏法。
        raw = payload.get("media")
        if not isinstance(raw, dict):
            return handler._error(400, "media must be an object",
                               "invalid_request_error")
        try:
            patch = wb_settings.validate_media_patch(raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        wb_settings.set_media_config(app.ACCOUNTS_DIR, patch)
        reply["media"] = wb_settings.media_config(app.ACCOUNTS_DIR)
    if "watermark" in payload:
        # 与 media 同一个道理：白名单外的键会被静默忽略，前端回「保存成功」
        # 而什么都没落盘。去水印默认关，这个入口就是它唯一的开法。
        raw = payload.get("watermark")
        if not isinstance(raw, dict):
            return handler._error(400, "watermark must be an object",
                               "invalid_request_error")
        try:
            patch = wb_settings.validate_watermark_patch(raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        wb_settings.set_watermark_config(app.ACCOUNTS_DIR, patch)
        reply["watermark"] = wb_settings.watermark_config(app.ACCOUNTS_DIR)
    if "embeddings" in payload:
        raw = payload.get("embeddings")
        if not isinstance(raw, dict):
            return handler._error(400, "embeddings must be an object",
                               "invalid_request_error")
        try:
            patch = wb_settings.validate_embeddings_patch(raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        wb_settings.set_embeddings_config(app.ACCOUNTS_DIR, patch)
        reply["embeddings"] = wb_settings.embeddings_config(app.ACCOUNTS_DIR)
    if "codearts" in payload:
        raw = payload.get("codearts")
        if not isinstance(raw, dict):
            return handler._error(400, "codearts must be an object",
                               "invalid_request_error")
        before = wb_codearts.load_config(app.ACCOUNTS_DIR)
        try:
            wb_codearts.save_config(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        # 只有模型目录相关的开关变了才清缓存。以前无条件 invalidate_models()，
        # 调个冷却秒数 / 超时也会把每个账号的模型目录清空，下一次
        # /v1/models 重新打三路上游发现——纯粹白付上游请求。
        after = wb_codearts.load_config(app.ACCOUNTS_DIR)
        if (before.get("enabled") != after.get("enabled")
                or before.get("models_ttl_seconds") != after.get("models_ttl_seconds")
                or before.get("benefit_auto_claim") != after.get("benefit_auto_claim")):
            wb_codearts.invalidate_models()
        wb_codearts.invalidate_overview()
        reply["codearts"] = wb_codearts.masked_config(app.ACCOUNTS_DIR)
        if app.reconcile_codearts_realm():
            reply["warning"] = ("CodeArts 出口已停用，默认出口已切回国际版；"
                                "绑定 CodeArts 的 Key 需要改绑后才能继续使用。")
    if "raccoon" in payload:
        raw = payload.get("raccoon")
        if not isinstance(raw, dict):
            return handler._error(400, "raccoon must be an object",
                               "invalid_request_error")
        before = wb_raccoon.load_config(app.ACCOUNTS_DIR)
        try:
            wb_raccoon.save_config(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        after = wb_raccoon.load_config(app.ACCOUNTS_DIR)
        if (before.get("enabled") != after.get("enabled")
                or before.get("models_ttl_seconds") != after.get("models_ttl_seconds")
                or before.get("include_upstream_hidden") != after.get("include_upstream_hidden")
                or before.get("images_enabled") != after.get("images_enabled")):
            wb_raccoon.invalidate_models()
        wb_raccoon.invalidate_overview()
        reply["raccoon"] = wb_raccoon.masked_config(app.ACCOUNTS_DIR)
        if app.reconcile_raccoon_realm():
            reply["warning"] = ("小浣熊出口已停用，默认出口已切回国际版；"
                                "绑定小浣熊的 Key 需要改绑后才能继续使用。")
    if "model_fallback" in payload:
        raw = payload.get("model_fallback")
        try:
            reply["model_fallback"] = wb_settings.set_model_fallback_config(
                app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    if "routing" in payload:
        raw = payload.get("routing")
        try:
            reply["routing"] = wb_settings.set_routing_config(app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        reply["routing_stages"] = wb_routing_order.stages_view(reply["routing"])
    if "ip_blacklist" in payload:
        raw = payload.get("ip_blacklist")
        try:
            reply["ip_blacklist"] = wb_settings.set_ip_blacklist(
                app.ACCOUNTS_DIR, raw)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
        app.invalidate_ip_blacklist_cache()
    return _CONTINUE


def routing_preview(app, handler):
    """Dry-run of the routing stages for one model/realm/key selection.

    Read-only: reports which stages apply and what each one would do, so the
    panel can show the effective chain before a request arrives.
    """
    payload = handler._payload_or_error()
    if payload is None:
        return None
    model = str(payload.get("model") or "").strip()
    realm = str(payload.get("realm") or "").strip().lower() or app.CURRENT_REALM
    key_id = payload.get("key_id")
    key_id = str(key_id).strip() if key_id else None
    cfg = wb_settings.routing_config(app.ACCOUNTS_DIR)
    order = list(wb_routing_order.order_for(cfg, key_id))
    realm_first = wb_routing_order.realm_before_model(order)
    rows = []
    aliases = {}
    try:
        aliases = wb_settings.effective_model_aliases(app.ACCOUNTS_DIR) or {}
    except Exception:
        aliases = {}
    resolved_unified = ""
    try:
        resolved_unified = wb_settings.resolve_unified_model(
            model, realm, app.ACCOUNTS_DIR) or ""
    except Exception:
        resolved_unified = ""
    for stage_id in order:
        meta = wb_routing_order.stage_meta(stage_id)
        meta.update({"id": stage_id, "active": True, "detail": ""})
        if stage_id == "alias":
            target = aliases.get(model) or ""
            meta["detail"] = ("%s → %s" % (model, target)) if target else "无别名改写"
        elif stage_id == "unified":
            if resolved_unified and resolved_unified != model:
                meta["detail"] = "%s → %s（出口 %s）" % (model, resolved_unified, realm)
            else:
                meta["detail"] = "无统一映射，原样转发"
        elif stage_id == "hard_gate":
            notes = []
            try:
                if model and app.is_model_banned(model):
                    notes.append("模型被封禁")
            except Exception:
                pass
            try:
                owner = app.exclusive_realm(model) if model else ""
                if owner and owner != realm:
                    notes.append("模型只属于出口 %s" % owner)
            except Exception:
                pass
            meta["detail"] = "；".join(notes) if notes else "未被封禁，放行"
        elif stage_id == "pinned":
            meta["detail"] = "仅 /u/<ref>/ 请求生效"
        elif stage_id == "restriction":
            try:
                hold = app.restriction_hold_remaining(realm)
            except Exception:
                hold = 0
            meta["detail"] = ("暂停中，剩余 %ds" % int(hold)) if hold > 0 else "未暂停"
        elif stage_id == "credit":
            try:
                guard = wb_settings.credit_guard_config(app.ACCOUNTS_DIR)
                meta["detail"] = ("已启用，下限 %s 积分" % guard.get("min_credits", "-")
                                  if guard.get("enabled") else "未启用")
            except Exception:
                meta["detail"] = ""
        elif stage_id == "account":
            try:
                snap = app.account_inflight_snapshot()
                meta["detail"] = "并发槽位 %s" % (snap if isinstance(snap, (int, str)) else "")
            except Exception:
                meta["detail"] = ""
        elif stage_id == "model_fallback":
            try:
                fb = wb_settings.model_fallback_config(app.ACCOUNTS_DIR)
                targets = (fb.get("chains") or {}).get(model) or []
                if not fb.get("enabled"):
                    meta["active"] = False
                    meta["detail"] = "未启用"
                elif targets:
                    meta["detail"] = "→ " + " → ".join(targets[:4])
                else:
                    meta["detail"] = "自动回退（免费优先）" if fb.get("auto_chain") else "无该模型的映射"
            except Exception:
                meta["detail"] = ""
        elif stage_id == "realm_fallback":
            try:
                targets = wb_realm_targets(realm, app.ACCOUNTS_DIR)
            except Exception:
                targets = []
            if not targets:
                meta["active"] = False
                meta["detail"] = "该出口没有互备目标"
            else:
                meta["detail"] = " → ".join(targets[:4])
        rows.append(meta)
    pool = {}
    try:
        for acct in (getattr(app.POOL, "accounts", []) if app.POOL else []):
            r = str(getattr(acct, "realm", "") or "")
            if not r:
                continue
            bucket = pool.setdefault(r, {"total": 0, "enabled": 0})
            bucket["total"] += 1
            if getattr(acct, "enabled", False):
                bucket["enabled"] += 1
    except Exception:
        pool = {}
    return handler._json(200, {
        "ok": True,
        "model": model,
        "realm": realm,
        "key_id": key_id,
        "order": order,
        "realm_first": realm_first,
        "stages": rows,
        "pool": pool,
    })


def routing_stats(app, handler):
    """24h routing observability summary from the usage ledger (read-only)."""
    import json as _json
    import os as _os
    import sqlite3
    import time as _time
    path = _os.path.join(getattr(app, "USAGE_DIR", ""), "ledger.sqlite3")
    stages = {}
    orders = {}
    hops_total = 0
    hops_max = 0
    total = 0
    try:
        con = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        con.row_factory = sqlite3.Row
        since = _time.time() - 86400
        for row in con.execute("select raw from events where at >= ? order by at desc limit 5000", (since,)):
            try:
                raw = _json.loads(row["raw"] or "{}")
            except Exception:
                continue
            total += 1
            stage = str(raw.get("fallback_stage") or "")
            stages[stage or "none"] = stages.get(stage or "none", 0) + 1
            order = raw.get("routing_order")
            if isinstance(order, list) and order:
                key = "realm_first" if order.index("realm_fallback") < order.index("model_fallback") else "model_first"
                orders[key] = orders.get(key, 0) + 1
            try:
                hops = int(raw.get("hops") or 0)
            except Exception:
                hops = 0
            hops_total += hops
            if hops > hops_max:
                hops_max = hops
        con.close()
    except Exception as exc:
        return handler._json(200, {"ok": False, "error": str(exc), "total": 0,
                                   "fallback_stage": {}, "orders": {}, "hops_avg": 0, "hops_max": 0})
    return handler._json(200, {
        "ok": True,
        "window_hours": 24,
        "total": total,
        "fallback_stage": stages,
        "orders": orders,
        "hops_avg": round(hops_total / total, 2) if total else 0,
        "hops_max": hops_max,
    })


def wb_realm_targets(realm, accounts_dir):
    import wb_realm_fallback
    return wb_realm_fallback.targets(realm, accounts_dir)
