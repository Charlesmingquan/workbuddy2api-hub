"""Bounded management snapshots for the Go-owned admission and ledger path."""
import hashlib
import json
import math
import threading
import time
from contextlib import closing
from pathlib import Path

import wb_chat_scheduling
import wb_identity
import wb_ledger
import wb_pool_scope
import wb_prompt
import wb_settings


def snapshot(p):
    wb_chat_scheduling.update_auto(p)
    directory = p.ACCOUNTS_DIR
    path = Path(wb_settings.settings_path(directory)).resolve()
    raw = path.read_bytes()
    if not isinstance(json.loads(raw.decode("utf-8-sig")), dict):
        raise ValueError("invalid settings")
    keys = []
    entries = wb_settings.api_keys(directory)
    if not entries and p.API_KEY:
        entries = [dict(id="launcher", key=p.API_KEY, enabled=True)]
    for k in entries:
        if not k.get("enabled"):
            continue
        keys.append(dict(id=k["id"], secret=k["key"], enabled=True,
                         realm=k.get("realm") or "", models=k.get("models") or [],
                         accounts=k.get("accounts") or [], limit=k.get("concurrency_limit", 0),
                         daily_tokens=int((k.get("daily_token_limit") or 0) * 1000000),
                         daily_credit=k.get("credit_limit") or 0))
    accounts, headers, catalogs, routes, sources = [], {}, {}, {}, {}
    profiles, budgets, renew = {}, {}, {}
    features = dict(messages=p._anthropic_messages_enabled())
    p.apply_daily_guards()
    p.apply_reserve_credits()
    guards = wb_settings.credit_guard_config(directory)
    scope = p._representative_text_scope()
    for a in list(p.POOL.accounts):
        if (a.realm not in ("intl", "cn") or not a.enabled
                or (getattr(a, "proxy_slot", None) and not a.proxy)
                or p.restriction_hold_remaining(a.realm) > 0):
            continue
        if (not a.is_api_key and a.refresh_token and a.expires_at
                and not getattr(a, "refresh_revoked", False) and not a.account_banned):
            renew[a.uid] = int(a.expires_at)
        if a.realm not in catalogs:
            live = (p._models_cache.get(a.realm) or {}).get("data") or []
            catalogs[a.realm] = [m for m, _ in p.merge_catalog(live, realm=a.realm, extras=True)]
        models = []
        if wb_pool_scope.entry_allows(wb_pool_scope.SCOPE_TEXT) and (
                scope is None or wb_pool_scope.in_scope(a, scope)):
            models = [m for m in catalogs[a.realm] if not any(c in m for c in "*?[]") and a.ready(model=m, refresh=False)]
        routes[a.uid] = {"chat": list(models)}
        if a.ready(refresh=False):
            import wb_deep_media
            flags, media, h = wb_deep_media.snapshot(p, a, routes=routes[a.uid], budgets=budgets)
            headers[a.uid] = h
            for k, enabled in flags.items():
                features[k] = features.get(k, False) or enabled
            models.extend(media)
        if not models:
            continue
        if a.is_cli_identity():
            profiles[a.uid] = "cli"
        elif a.product == wb_identity.PRODUCT_VSCODE:
            profiles[a.uid] = "vscode"
        elif a.product == wb_identity.PRODUCT_DESKTOP and wb_identity.desktop_chat_compat_enabled(directory):
            profiles[a.uid] = "desktop_compat"
        accounts.append(dict(uid=a.uid, realm=a.realm, enabled=True,
                             url=a.chat_base_url().rstrip("/") + p.CHAT_PATH,
                             headers=a.headers("chat", model="snapshot"), proxy=a.proxy or "",
                             priority=int(getattr(a, "priority", 0) or 0),
                             expires=int(a.expires_at or 0), models=models))
        rule = guards.get(a.realm) or guards["global"]
        if rule["precheck"] or rule["new_session"] or rule["stale_hours"]:
            balance = a.credits if isinstance(a.credits, dict) else {}
            stamp = balance.get("updated_at") or balance.get("updated") or 0
            try:
                stamp = float(stamp)
                base, original = getattr(a, "_go_credit_base", (None, None))
                remain = float(original if base is balance else balance["remain"])
                if not math.isfinite(remain) or not math.isfinite(stamp):
                    raise ValueError("invalid credit snapshot")
            except (KeyError, TypeError, ValueError, OverflowError):
                stamp, remain = 0, None
            accounts[-1]["guard"] = dict(
                remain=remain, updated=stamp / 1000 if stamp > 1e11 else stamp,
                reserve=a.reserve_credits, new_session=rule["new_session"],
                precheck=rule["precheck"], stale_hours=rule["stale_hours"],
                free_models=sorted(a.free_models))
    import wb_deep_providers
    for item in wb_deep_providers.accounts(p):
        if item["realm"] == "embeddings":
            source = item.pop("source_realm", None)
            if not source:
                continue
            sources[item["uid"]] = source
        accounts.append(item)
    features["embeddings"] = any(a["realm"] == "embeddings" for a in accounts)
    cfg = p.prompt_mode_config()
    mode = cfg.get("mode")
    prompt = wb_prompt.load_prompt(mode, cfg.get("file"), cfg.get("text")) if mode in ("custom", "append") else ""
    if raw != path.read_bytes():
        raise ValueError("settings changed")
    stored_upstream = json.loads(raw.decode("utf-8-sig")).get("upstream")
    up_cfg = wb_settings.upstream_config(directory)
    upstream_policy = dict(
        header_timeout_seconds=up_cfg["header_timeout_seconds"],
        idle_timeout_seconds=up_cfg["idle_timeout_seconds"],
        body_timeout_seconds=up_cfg["body_timeout_seconds"],
        body_timeout_explicit=isinstance(stored_upstream, dict) and "body_timeout_seconds" in stored_upstream,
        body_timeout_by_effort=up_cfg["body_timeout_by_effort"],
        body_timeout_by_model=up_cfg["body_timeout_by_model"],
        body_timeout_by_model_effort=up_cfg["body_timeout_by_model_effort"],
    )
    return dict(keys=keys, accounts=accounts, credit_guard=guards, features=features, media_headers=headers,
                accounts_dir=str(path.parent), media_budgets=budgets, renew=renew,
                route_models=routes, embedding_realms=sources, upstream=upstream_policy,
                settings=str(path), digest=hashlib.sha256(raw).hexdigest(),
                default_realm=p.CURRENT_REALM, deny=wb_settings.ip_blacklist(directory),
                aliases={k.lower(): v for k, v in wb_settings.effective_model_aliases(directory).items()},
                profiles=profiles, intl_models={m: t for m in p.INTL_MODEL_ALIASES for t in (p.intl_model_alias(m, "intl"),) if t != m},
                prompt=prompt or p.SYSTEM_PROMPT, replace_prompt=bool(prompt and mode == "custom"),
                limit=p.MAX_CONCURRENT_CHAT, wait_ms=int(p.CHAT_SLOT_WAIT_SECONDS * 1000),
                account_limit=wb_settings.account_max_concurrent(directory),
                valid_until=int(time.time()) + 10, since=int(p._local_midnight()))


class UsageObserver:
    """Follow committed Go events without acquiring a writer or publishing policy."""

    def __init__(self, control):
        self.control = control
        self.p = control.proxy
        self.db = wb_ledger.store(self.p.USAGE_LOG)
        if self.db is None:
            raise RuntimeError("WB_GATEWAY_DEEP requires SQLite primary storage")
        with closing(self.db.connection()) as cx:
            self.cursor = cx.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="go-usage", daemon=True)

    def observe(self):
        with closing(self.db.connection()) as cx:
            rows = cx.execute("SELECT id,raw FROM events WHERE id>? ORDER BY id LIMIT 1024",
                              (self.cursor,)).fetchall()
        accounts = {a.uid: a for a in self.p.POOL.accounts}
        for idx, raw in rows:
            row = json.loads(raw)
            self.cursor = idx
            if row.get("engine") == "go":
                self.p._after_usage_commit(row)
                a = accounts.get(row.get("account"))
                if a and row.get("credit", 0) > 0:
                    # A managed policy snapshot must keep the original balance
                    # for this refresh. Go already counts local settlements.
                    # A refresh replaces the credits dict, invalidating the base.
                    balance = a.credits
                    if (isinstance(balance, dict)
                            and getattr(a, "_go_credit_base", (None,))[0] is not balance):
                        a._go_credit_base = (balance, balance.get("remain"))
                    app.apply_credit_to_account(a, row)

    def tick(self):
        self.observe()

    def run(self):
        failed = False
        while not self.stop.wait(1):
            try:
                self.tick()
                failed = False
            except Exception:
                if not failed:
                    self.p.log("[WARN] Go usage/policy update failed")
                failed = True

    def close(self):
        self.stop.set()
        self.thread.join(6)


class Publisher(UsageObserver):
    def __init__(self, control):
        super().__init__(control)
        self.publish_lock = threading.Lock()
        control.publisher = self
        self.renewal = None
        self.thread.name = "go-policy"

    def publish(self):
        with self.publish_lock:
            self._publish()

    def _publish(self):
        policy = snapshot(self.p)
        if self.renewal and self.renewal.is_alive():
            policy["renew"] = {}
        result = self.control._admin("/policy", 4, policy)
        uid = result.get("renew_uid")
        if uid and uid in policy["renew"]:
            self.renewal = threading.Thread(target=self.refresh, args=(uid, policy["renew"][uid]),
                                            daemon=True, name="gateway-credential-writer")
            self.renewal.start()

    def refresh(self, uid, expected):
        # Share the production refresh mutex with manual and background
        # refreshes. Never try an old rotating refresh token a second time.
        try:
            account = self.p.POOL.get(uid)
            if account is None:
                return
            with account._refresh_lock:
                if (self.stop.is_set() or self.p.POOL.get(uid) is not account or not account.enabled
                        or account.is_api_key or account.account_banned or account.refresh_revoked
                        or not account.refresh_token or int(account.expires_at or 0) != expected):
                    return
                account._refresh_locked()
        except Exception:
            self.p.log("[WARN] scheduled credential refresh failed", level="WARN")

    def tick(self):
        self.observe()
        self.publish()

    def close(self):
        super().close()
        if self.renewal:
            self.renewal.join(32)
