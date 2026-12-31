"""Model catalogue and remote product discovery. See wb_proxy for runtime composition."""

import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import wb_accounts
import wb_catalog
import wb_identity
import wb_modelsdev
import wb_probes
import wb_settings
import wb_tiers


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # upstream helpers
    # ---------------------------------------------------------------------------
    #: Auxiliary models the API advertises but that are not usable for chat.
    #: "lite" backs internal helpers (title generation, compaction) and upstream
    #: rejects it with 11102; the codewise/completion entries are text-completion
    #: or IDE-inline models, not chat models.
    # Exclude WorkBuddy virtual aliases / quick presets
    app.VIRTUAL_ALIAS_MODELS = {
        "default-model",
        "fast-model",
        "balanced-model",
        "primary-model",
        "deep-model",
        # 国内出口的「快速回答」预设：和 fast/balanced 一样是入口别名，
        # 不是客户端可以 pin 的模型。
        "quick-answer",
        # The domestic exit's auto-router entry: the picker shows it, but it is
        # not a model a client can pin, so it stays out of the advertised list.
        "auto",
    }
    # "wb-lite" 是同一个 helper 的对外名字；上游对它同样回 11102。
    app.NON_CHAT_MODELS = {"lite", "wb-lite"} | app.VIRTUAL_ALIAS_MODELS
    # default-1.1 / default-1.2：老版本桌面端的内置默认预设，不是可 pin 的模型。
    app.NON_CHAT_PREFIXES = ("codewise-", "completion-", "default-")
    # 纯媒体生成模型：上游目录里它们不带 credits、没有对话规格，只有生成参数
    # （如 kling-video-v3 的 videoGeneration）。名字上无法用前后缀区分，只能列名。
    app.NON_CHAT_SUFFIXES = ("-image-alpha", "-image-alpha-edit", "-taco-completion")
    app.NON_CHAT_IDS = {"hy-image-3.5", "kling-video-v3"}
    # 目录里没有固定命名规律、只能靠 tags 认出来的生成型模型（如 minimax-video-h3）。
    # 它们没有对话规格，进 /v1/models 只会让客户端拿去做对话然后失败；媒体清单
    # 走 /v1/media/models（见 wb_media）。
    app.MEDIA_TAGS = {"text-to-image", "image-to-image", "text-to-video",
                  "image-to-video", "text-to-speech", "speech-to-text"}
    app.CN_UI_ORDER = [
        "hy4-preview-f",
        "deepseek-v4.1-flash",
        "glm-5.3",
        "glm-5.3-flash",
        "glm-5.2",
        "glm-5.1",
        "glm-5v-turbo",
        "minimax-m3",
        "kimi-k3-1",
        "kimi-k2.8-preview",
        "kimi-k2.7",
        "kimi-k2.6",
        "deepseek-v4-pro",
    ]
    app.INTL_UI_ORDER = [
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash-sg",
        "hy4-preview",
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "grok-4.7",
        "gemini-3.8-flash",
        "glm-5.3",
        "glm-5.3-flash",
        "kimi-k3.1-pro",
        "kimi-k3.1-pro-highspeed",
        "kimi-k3",
        "minimax-m3.1-flash",
    ]
    app._catalog_lock = threading.Lock()
    app._catalog_fallback_log = {}
    #: The desktop client's own product-config endpoint. The cache file that
    #: read_product_config_models() reads is this response written to disk, so
    #: calling it directly is what lets a machine without the desktop app
    #: (Docker, NAS, a headless server) advertise the live catalogue - live
    #: multipliers included - instead of the narrower endpoint or the bundled
    #: snapshot.
    app.REMOTE_CONFIG_PATH = "/v3/config"
    #: Variant suffixes checked against bundled/static metadata, while
    #: CURATE_DROP_SUFFIXES controls which suffixes are hidden when their base
    #: model is also advertised (we keep `-sg` so paid/free siblings both show).
    app.VARIANT_SUFFIXES = ("-sg", "-x")
    app.CURATE_DROP_SUFFIXES = ("-x",)
    #: 面板「刷新模型清单」按钮的服务端冷却：同一 realm 两次手动强制拉取的最短
    #: 间隔。自动链本来就有 300s 缓存与桌面 UA 双尝试（最多两次请求），这个冷却
    #: 再拦一层误连点，别让面板把 /v3/config 点成高频请求——上游有 WAF，连接被丢
    #: 是常态，节制本身就是不触发风控的一部分。
    app.CATALOG_REFRESH_COOLDOWN = 30.0
    app._catalog_refresh_at = {}
    #: 目录的「每天至少从上游 API 取一次」兜底。活跃使用的部署里 fetch_models
    #: 的 300s 缓存把数据刷得比这更新；这个后台循环只兜两种情况：长时间没人
    #: 访问，或自动链一直回退到缓存文件/内置快照。上游有 WAF，频率上限就是
    #: 每天每个 realm 一次——成功即打点（距上次成功满 24h 才再次触发）；失败
    #: 不打扰成功记录，随循环每小时再试（拿不到新鲜数据时快一点重试是对的）。
    app.CATALOG_DAILY_INTERVAL = 24 * 3600
    app._catalog_last_remote = {}


def is_chat_model(mid):
    if not mid:
        return False
    if mid in app.NON_CHAT_MODELS or mid in app.NON_CHAT_IDS:
        return False
    if mid.startswith(app.NON_CHAT_PREFIXES):
        return False
    if mid.endswith(app.NON_CHAT_SUFFIXES):
        return False
    return True


def merge_reasoning(base, live):
    """Field-level merge of one model's reasoning block.

    The live catalogue is the source of truth, but it does not always restate
    every field: the desktop endpoint sometimes gives a bare `effort` where the
    bundled table knows the level is selectable. A top-level update would drop
    `supportedEfforts`, and an `effort` without it reads as a pin - the model
    then looks unselectable in /v1/models and every request to it is reported at
    the wrong level. So the two blocks are merged field by field, and a block
    that ends up with `supportedEfforts` is selectable: its `effort` is the
    default restated, not a pin.
    """
    out = dict(base) if isinstance(base, dict) else {}
    if isinstance(live, dict):
        out.update(live)
    if out.get("supportedEfforts") and out.get("effort"):
        out.setdefault("defaultEffort", out["effort"])
        out.pop("effort", None)
    return out


def merge_catalog(primary, realm=None, extras=False, source=None):
    r = realm or app.CURRENT_REALM
    merged = {}
    # "all" is the union of both realms. The analytics dashboard lists every
    # model the gateway has served, so it must not drop the ones that only
    # one side's catalog knows about.
    if r == "all":
        source_static = list(wb_catalog.STATIC_INTL_MODELS) + list(wb_catalog.STATIC_CN_MODELS)
    else:
        source_static = getattr(wb_catalog, "STATIC_CN_MODELS" if r == "cn" else "STATIC_INTL_MODELS", wb_catalog.STATIC_MODELS)
    primary_ids = set(m for m, _ in (primary or []))
    for item in source_static:
        mid = item.get("id")
        if mid == "hy4-preview-f" and "hy4-preview" in primary_ids and "hy4-preview-f" not in primary_ids:
            continue
        if mid and app.is_chat_model(mid) and mid not in merged:
            # 上游目录活着时（primary_ids 非空），静态表只用来补元数据
            # （reasoning/credits/context），不再把静态快照里独有、上游已下架
            # 的旧 id 混进对外清单；只有 primary_ids 为空（纯兜底 / 无账号 /
            # 全离线）或窄端点兜底（source="endpoint"）时才保留静态兜底。
            if (primary_ids and source != "endpoint"
                    and mid not in primary_ids):
                continue
            merged[mid] = dict(item)
    for mid, meta in primary or []:
        if not app.is_chat_model(mid):
            continue
        if meta:
            base = merged.get(mid) or {}
            base_reasoning = base.get("reasoning")
            live = dict(meta)
            # Real-time upstream /v3/config (source == "remote") is the single
            # source of truth for multipliers, so limited-time free promotions
            # (e.g. a paid model becoming x0.00) and price restorations
            # propagate immediately without code releases. Keep the #774 guard
            # for stale local cache / legacy files (and direct callers that
            # omit source).
            if (source not in ("remote", "archive")
                    and app.credits_is_free(live.get("credits"))
                    and base.get("credits")
                    and not app.credits_is_free(base.get("credits"))):
                live.pop("credits", None)
            base.update(live)
            if isinstance(meta.get("reasoning"), dict):
                base["reasoning"] = app.merge_reasoning(base_reasoning, meta["reasoning"])
            merged[mid] = base
        elif mid not in merged:
            merged[mid] = {}
    order = app.CN_UI_ORDER if r == "cn" else app.INTL_UI_ORDER
    if r == "all":
        order = list(app.INTL_UI_ORDER) + [m for m in app.CN_UI_ORDER if m not in app.INTL_UI_ORDER]
    if primary_ids:
        order = [("hy4-preview" if (m == "hy4-preview-f" and "hy4-preview" in primary_ids and "hy4-preview-f" not in primary_ids) else m) for m in order]
    out = []
    seen = set()
    for mid in order:
        if mid in merged and mid not in seen:
            seen.add(mid)
            out.append((mid, merged[mid]))
    if extras:
        # A model the curated table has never heard of still ships when the
        # *live* catalogue lists it - that is how a newly added upstream model
        # reaches /v1/models without a release. The bundled snapshot alone is
        # not enough: it also carries legacy entries the picker may not show.
        for mid, _meta in primary or []:
            if mid in merged and mid not in seen:
                item = merged[mid]
                # 无倍率模型隐藏：未配置有效 credits（内置表无、远程 meta 也无）不进入对外目录
                if not item.get("credits"):
                    continue
                seen.add(mid)
                out.append((mid, item))
    return out


def note_bundled_reasoning(realm, live, entries):
    """Say once when a model's reasoning controls come from the bundled table.

    The live catalogue is the source of truth and the snapshot is only the
    fallback, so values the snapshot alone carries can be no fresher than the
    snapshot. Two shapes put them there: a model the live catalogue gives no
    reasoning block at all, and one it gives a bare `effort` for where the
    snapshot knows the level is selectable. One line per change is enough.
    """
    live_meta = dict(live or [])

    def from_snapshot(mid, meta):
        reasoning = meta.get("reasoning") or {}
        if not reasoning:
            return False
        live_reasoning = (live_meta.get(mid) or {}).get("reasoning") or {}
        if not live_reasoning:
            return True
        return bool(reasoning.get("supportedEfforts")) \
            and not live_reasoning.get("supportedEfforts")

    missing = sorted(mid for mid, meta in entries if from_snapshot(mid, meta))
    if not missing:
        app._catalog_fallback_log.pop(realm, None)
        return
    if app._catalog_fallback_log.get(realm) == frozenset(missing):
        return
    app._catalog_fallback_log[realm] = frozenset(missing)
    shown = ", ".join(missing[:6]) + (" ..." if len(missing) > 6 else "")
    app.log("catalog    : bundled table fills in reasoning controls the live "
        "catalogue omits for %d model(s): %s" % (len(missing), shown))


def catalog_meta(realm=None):
    """The provenance of the last list built for a realm, for the panel.

    {"source": "remote" | "endpoint" | "cache" | "legacy" | "bundled",
     "fetched_at": unix seconds when the gateway obtained the batch,
     "file_mtime": unix seconds of the desktop cache file's own write
                   (only for the config-file sources), else None}
    """
    r = realm or app.CURRENT_REALM
    with app._lock:
        meta = app._catalog_meta.get(r)
        return dict(meta) if meta else None


def models_available_for(model, realm):
    """Whether at least one account in the pool can serve this model.

    A PRO-only model needs a paid account; any other model only needs one
    enabled, credential-bearing account in the realm. Readiness (cooldowns,
    quotas) is deliberately not part of the test: a model vanishing because its
    only account is cooling for a minute would make auto-discovering clients
    re-read the catalogue over and over. With no pool at all this returns True,
    so a fresh install still advertises the full catalogue.
    """
    if app.POOL is None:
        return True
    texts, _ = app._ensure_pools()
    usable = [a for a in (texts.accounts() if texts else app.POOL.accounts)
              if a.realm == realm and a.enabled and a.access_token]
    if not usable:
        return False
    if wb_tiers.requires_pro(model, realm):
        return any(getattr(a, "is_paid_user", False) for a in usable)
    return True


def fetch_models(realm=None):
    r = realm or app.CURRENT_REALM
    with app._lock:
        c = app._models_cache.get(r) or {"at": 0.0, "data": None}
        if c["data"] and time.time() - c["at"] < 300:
            return c["data"]
    # One upstream walk per realm even when several callers miss the cache at
    # the same moment: a batch of /v1/models requests must not turn into a
    # batch of upstream requests.
    with app._catalog_lock:
        with app._lock:
            c = app._models_cache.get(r) or {"at": 0.0, "data": None}
            if c["data"] and time.time() - c["at"] < 300:
                return c["data"]
        live, extras, source = app.curated_live_sources(r)
        if not live and r in ("intl", "all") and app._catalog_remote_enabled():
            # The narrow endpoint is not the desktop catalogue, so it keeps the
            # old whitelist behaviour: only names the order table knows.
            live = [(m, {}) for m in app.fetch_endpoint_models()]
            extras = False
            if live:
                source = "endpoint"
        entries = app.merge_catalog(live, realm=r, extras=extras, source=source)
        app.note_bundled_reasoning(r, live, entries)
        if not live:
            # 没有任何活数据：清单完全来自内置快照（硬编码兜底）。
            source = "bundled"
        elif source in ("remote", "endpoint"):
            # 记下「这个 realm 今天已经从 API 拿到过目录」，每日兜底循环据此
            # 跳过（见 catalog_daily_pass）。
            app.note_remote_catalog(r)
        file_mtime = None
        if source in ("cache", "legacy") and r in ("intl", "cn"):
            try:
                file_mtime = os.path.getmtime(app.product_config_path(r))
            except OSError:
                file_mtime = None
        with app._lock:
            app._models_cache[r] = {"at": time.time(), "data": entries}
            _live_sources_cache.pop(r, None)
            app._free_models_cache.update({"at": 0.0, "data": None})
            app._catalog_meta[r] = {"source": source, "fetched_at": time.time(),
                                "file_mtime": file_mtime}
        return entries


def alias_model_entries(data, aliases):
    """Append operator aliases to a /v1/models list, pointing at their target.

    The alias table rewrites the request body before dispatch, so a client that
    sends an alias works. The catalogue has to say the same thing: a client
    that discovers models from /v1/models would otherwise never see the custom
    name it was told to use (and the panel's key model restriction is expressed
    in client-visible names too).

    An alias is only listed when its target is present in this catalogue -
    advertising an alias whose target is not served here would hand the client
    a name that fails on the first call. The entry copies the target's metadata
    and swaps only ``id`` (plus ``name`` when the target had one), because the
    client must send the alias.
    """
    if not aliases or not isinstance(data, list):
        return data
    by_id = {}
    for item in data:
        if isinstance(item, dict) and item.get("id"):
            by_id.setdefault(str(item["id"]), item)
    seen = set(by_id)
    extra = []
    for alias, target in aliases.items():
        if alias in seen or not target:
            continue
        source = by_id.get(str(target))
        if source is None:
            continue
        entry = dict(source)
        entry["id"] = alias
        if source.get("name"):
            entry["name"] = alias
        extra.append(entry)
        seen.add(alias)
    return data + extra


def advertise_unified_models(data, unified, realm):
    """Append client-facing unified names next to their per-exit target.

    Parallel to alias_model_entries(): only advertise a name when this exit
    actually serves its target, so the client never sees a name that fails on
    the first call. Does not mutate ``data``.
    """
    if not unified or not isinstance(data, list):
        return data
    realm_key = str(realm or "").strip().lower()
    by_id = {}
    for item in data:
        if isinstance(item, dict) and item.get("id"):
            by_id.setdefault(str(item["id"]), item)
    seen = set(by_id)
    extra = []
    for name, mapping in unified.items():
        target = (mapping or {}).get(realm_key)
        if not target or name in seen:
            continue
        source = by_id.get(str(target))
        if source is None:
            continue
        entry = dict(source)
        entry["id"] = name
        if source.get("name"):
            entry["name"] = name
        extra.append(entry)
        seen.add(name)
    return data + extra


def resolve_unified_model_in_payload(payload, realm, handler=None):
    """Resolve one client-facing unified name for the request's exit.

    All protocol entry points call this before translation: chat,
    /v1/responses, and Anthropic Messages otherwise carry the client-facing
    name straight to an upstream that only knows the real id. The original
    name stays on the handler for key restrictions and reply echoing.
    """
    if not isinstance(payload, dict):
        return payload
    if "model" not in payload:
        return payload
    try:
        original = payload.get("model")
        resolved, translated = wb_settings.resolve_exit_model(
            original, realm, app.ACCOUNTS_DIR)
        payload["model"] = resolved
        if translated:
            # 只挂在 handler 上，不写回 payload：请求体不能把内部字段带给上游。
            # 用量行从 handler 取它，面板在模型后显示「对外名 xxx」。
            if handler is not None:
                handler._wb_unified_name = original
            app.log("model      : %r is not served by %s; using %r from the unified table"
                % (original, realm, resolved), tag="catalog")
    except Exception:
        pass
    return payload


def _fp_with_unified(fp, handler):
    """把本次请求命中的统一对外名并入 fingerprint，最终写进 usage 行。"""
    out = dict(fp) if isinstance(fp, dict) else {}
    if app._HYBRID_CONTROL is not None and getattr(app._HYBRID_CONTROL, "native", None):
        # Delegated chat rows share the same audit column as native rows.
        out["request_id"] = "py_" + uuid.uuid4().hex
    name = getattr(handler, "_wb_unified_name", None)
    if name:
        out["unified_name"] = name
    return out


def model_entry(mid, meta, realm=None):
    """Build a rich /v1/models entry from the desktop app catalog metadata.
    The OpenAI spec only names id/object/created/owned_by, so capability data is
    convention-driven. Several shapes are emitted at once so that different
    clients (OpenRouter-style, LobeChat-style, plain-flag readers) all find
    what they look for.

    `realm` decides whether the international free-channel rules apply; the
    same model id is metered in the domestic catalog.
    """
    meta = meta or {}
    realm = realm or app.CURRENT_REALM
    item = {
        "id": mid,
        "object": "model",
        "created": int(time.time()),
        "owned_by": "workbuddy",
    }
    name = meta.get("name")
    if name:
        item["name"] = name
    desc = meta.get("descriptionEn") or meta.get("descriptionZh")
    if desc:
        item["description"] = desc
    # 面板「备注」列按界面语言取：中英各一份，原 description（英文优先）
    # 保持不变，老客户端照旧读它。空串不输出，让面板回落成「—」。
    for key, meta_key in (("description_zh", "descriptionZh"),
                          ("description_en", "descriptionEn")):
        value = str(meta.get(meta_key) or "").strip()
        if value:
            item[key] = value
    # ---- modality / capability ----
    # disabledMultimodal explicitly turns image input off; absent means allowed.
    vision = bool(meta.get("supportsImages")) and not meta.get("disabledMultimodal")
    tools = bool(meta.get("supportsToolCall"))
    thinks = bool(meta.get("supportsReasoning"))
    inputs = ["text"] + (["image"] if vision else [])
    # Capability flags under every spelling the common clients look for.
    # /v1/models has no standard for this, so each convention is emitted at
    # once rather than guessing which one a given client reads:
    #   capabilities.vision      generic
    #   supports_vision/images   LobeChat-style flat flags
    #   vision                   Cherry Studio / NextChat style
    #   abilities.vision         LobeChat
    #   multimodal               misc
    #   *_modalities             OpenRouter
    item["capabilities"] = {
        "vision": vision,
        "tool_calls": tools,
        "reasoning": thinks,
    }
    item["supports_vision"] = vision
    item["supports_images"] = vision
    item["supports_tool_calls"] = tools
    item["supports_reasoning"] = thinks
    item["vision"] = vision
    item["multimodal"] = vision
    item["abilities"] = {
        "vision": vision,
        "functionCall": tools,
        "function_call": tools,
        "reasoning": thinks,
    }
    item["input_modalities"] = inputs
    item["output_modalities"] = ["text"]
    item["modalities"] = {"input": inputs, "output": ["text"]}
    # OpenRouter-shaped block, read by several multi-provider clients.
    item["architecture"] = {
        "input_modalities": inputs,
        "output_modalities": ["text"],
        "modality": "+".join(inputs) + "->text",
    }
    # ---- limits ----
    # Four-level lookup: remote > built-in knowledge table > local model.json
    # cache > models.dev (asynchronously warmed; never blocks). context_length
    # always has a value (1M when unknown - a high estimate is safer than a
    # low one); max_output_tokens is omitted when unknown.
    ctx_value, out_value, _limit_source = wb_modelsdev.lookup(
        mid, meta.get("maxInputTokens"), meta.get("maxOutputTokens"),
        directory=app.ACCOUNTS_DIR)
    # 默认宣告上游宣告值（maxInputTokens，如 deepseek-v4.1-flash 1M）；
    # 客户端想保守可在模型清单里手动选更低挡位（落 context_window.overrides）。
    base_ctx = ctx_value
    base_out = out_value
    try:
        cw_cfg = wb_settings.context_window_config(app.ACCOUNTS_DIR)
        override = cw_cfg.get("overrides", {}).get(str(mid).lower())
        if override:
            ctx_value = int(override)
        elif cw_cfg.get("cap") and ctx_value > cw_cfg["cap"]:
            ctx_value = int(cw_cfg["cap"])
        out_override = cw_cfg.get("output_overrides", {}).get(str(mid).lower())
        if out_override:
            out_value = int(out_override)
    except Exception:
        pass
    item["context_length"] = ctx_value
    item["max_input_tokens"] = ctx_value
    item["maxInputTokens"] = ctx_value
    item["context_length_default"] = base_ctx
    if out_value:
        item["max_output_tokens"] = out_value
        item["max_completion_tokens"] = out_value
        item["maxOutputTokens"] = out_value
        item["max_output_tokens_default"] = base_out or out_value
    # Annotate the measured upstream clamp (from output_probes.json) without
    # overriding the model's spec value; the panel shows "钳制 N×" beside it.
    clamp = wb_probes.clamp_for(app.ACCOUNTS_DIR, mid)
    if clamp:
        item["output_clamp"] = clamp
        item["max_output_tokens_clamped"] = clamp
    ctx = (meta.get("contextWindow") or {}).get("supportedLengths")
    if ctx:
        item["context_windows"] = ctx
    # ---- reasoning controls ----
    reasoning = meta.get("reasoning") or {}
    efforts = reasoning.get("supportedEfforts")
    if efforts:
        item["reasoning_efforts"] = efforts
    if reasoning.get("effort"):
        item["reasoning_fixed_effort"] = reasoning["effort"]
    if reasoning.get("defaultEffort"):
        item["reasoning_default_effort"] = reasoning["defaultEffort"]
    if reasoning.get("canDisableThinking") is not None:
        item["reasoning_can_disable"] = reasoning["canDisableThinking"]
    if meta.get("onlyReasoning") is not None:
        item["always_reasoning"] = bool(meta.get("onlyReasoning"))
    # ---- misc ----
    if meta.get("credits"):
        item["credits"] = meta["credits"]
    if meta.get("vendor"):
        item["vendor"] = meta["vendor"]
    if meta.get("temperature") is not None:
        item["temperature"] = meta["temperature"]
    if meta.get("top_p") is not None:
        item["top_p"] = meta["top_p"]
    if meta.get("isDefault"):
        item["is_default"] = True
    tags = [t for t in (meta.get("tags") or []) if isinstance(t, str) and not t.startswith("badge:")]
    if tags:
        item["tags"] = tags
    return item


def read_product_config_models(realm=None):
    """Read the desktop app's cached catalog: [(id, meta), ...].

    "all" reads both apps when they are installed, so the combined view gets
    each side's metadata instead of only the domestic one.
    """
    r = realm or app.CURRENT_REALM
    if r == "all":
        out = app._read_product_config_dir(".workbuddy-ai")
        seen = set(mid for mid, _ in out)
        for mid, meta in app._read_product_config_dir(".workbuddy"):
            if mid not in seen:
                out.append((mid, meta))
        return out
    return app._read_product_config_dir(".workbuddy-ai" if r == "intl" else ".workbuddy")


def _read_product_config_dir(cache_dir):
    home = os.path.expanduser("~")
    p = os.path.join(home, cache_dir, "cache", "acc-product-config-v3.json")
    try:
        with open(p, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except Exception as exc:
        return []
    def find(node):
        if isinstance(node, dict):
            models = node.get("models")
            if isinstance(models, list) and models and isinstance(models[0], dict) and models[0].get("id"):
                return models
            for value in node.values():
                hit = find(value)
                if hit:
                    return hit
        return None
    models = find(cfg) or []
    out = []
    for m in models:
        mid = m.get("id")
        if isinstance(mid, str) and mid:
            out.append((mid, m))
    return out


def remote_config_headers(account, realm, ua=None):
    """Headers for the product-config call.

    The UA decides which catalogue comes back and only the desktop UA returns
    the full list (an unknown one is a hard 400, code 12403), so this uses a
    realm's fixed desktop UA rather than the account's current identity.
    """
    cfg = wb_accounts.get_realm_config(realm)
    headers = {
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": ua or cfg["chat_ua"],
        "Origin": cfg["origin"],
        "Referer": cfg["origin"] + "/",
        "Authorization": "Bearer " + account.access_token,
        "X-User-Id": account.uid,
    }
    if wb_identity.normalize_product(
            getattr(account, "product", wb_identity.PRODUCT_DESKTOP)) == wb_identity.PRODUCT_DESKTOP:
        _acct_dir = (getattr(account, "accounts_dir", "")
                     or (os.path.dirname(account.path) if getattr(account, "path", "") else ""))
        headers.update(wb_identity.desktop_client_headers(realm, accounts_dir=_acct_dir))
    # 静态 API Key 必须额外带 X-API-Key：只发 Authorization 时上游下发 54 条
    # 而不是 56 条，且 HTTP 仍是 200、没有任何提示（实测）。少的四条正是
    # glm-5.2-aicc / glm-5.3-flashx / kimi-k3-2 / minimax-m3-pay。
    if getattr(account, "is_api_key", False):
        headers["X-API-Key"] = account.access_token
    return headers


def _agent_model_lists(payload):
    """Every agent's bare-string model list, cli-named agents first.

    The catalogue the picker shows rides in agents[].models. The endpoint
    answers with it under a "data" key while the desktop cache file is the
    same document written to disk without that envelope, so both are read.
    """
    roots = [payload]
    data = payload.get("data")
    if isinstance(data, dict):
        roots.append(data)
    cli, other = [], []
    for root in roots:
        agents = root.get("agents")
        if isinstance(agents, dict):
            entries = list(agents.items())
        elif isinstance(agents, list):
            entries = [((entry.get("name") if isinstance(entry, dict) else None),
                        entry) for entry in agents]
        else:
            continue
        for name, entry in entries:
            if not isinstance(entry, dict):
                continue
            models = entry.get("models")
            if not (isinstance(models, list) and models
                    and isinstance(models[0], str)):
                continue
            ids = [str(m).strip() for m in models if isinstance(m, str)]
            ids = [m for m in ids if m]
            if not ids:
                continue
            (cli if str(name or "").strip().lower() == "cli" else other).append(ids)
    return cli, other


def parse_remote_catalog(payload):
    """(ids, meta) from a /v3/config response, or None when it carries none.

    The picker's list rides in agents[].models as bare ids - under "data" in
    the endpoint's answer, at the top level in the desktop cache file. The
    per-model metadata (credits, limits, copy) lives in a separate models
    array. An unusable credential answers HTTP 200 with an *empty* list, so an
    empty catalogue is reported as None and the caller falls back instead of
    publishing "this exit has no models".
    """
    if not isinstance(payload, dict):
        return None
    cli_lists, other_lists = app._agent_model_lists(payload)
    pool = cli_lists or other_lists
    best = max(pool, key=len) if pool else None
    ids, seen = [], set()
    for mid in best or []:
        if mid not in seen:
            seen.add(mid)
            ids.append(mid)
    if not ids:
        return None

    meta = {}

    def walk(node):
        if isinstance(node, dict):
            models = node.get("models")
            if isinstance(models, list) and models \
                and isinstance(models[0], dict) and models[0].get("id"):
                for item in models:
                    mid = str(item.get("id") or "").strip()
                    if mid:
                        meta.setdefault(mid, item)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)

    # A few live models (e.g. hy4flash-free / hy4flash) appear only in the
    # per-model meta and the modelIds arrays, not in agents[].models. They are
    # still current models the picker must offer, so keep the ones that are
    # default or confirmed-free. Legacy ids and media-only models stay out -
    # curate_remote_catalog() re-filters media and variant builds anyway.
    for mid, item in meta.items():
        if mid in seen:
            continue
        if item.get("isDefault") or mid in wb_accounts.CONFIRMED_FREE_MODEL_IDS:
            seen.add(mid)
            ids.append(mid)

    return ids, meta


def snapshot_credits():
    """id -> credits from the bundled catalogue (both realms, intl first).

    Used to answer "is there a free sibling?" for a variant the remote lists
    but whose sibling it no longer does: the free hy4-preview-f, for example,
    is what the cn picker keeps while the remote only names the paid one.
    """
    out = {}
    for source in (getattr(wb_catalog, "STATIC_INTL_MODELS", []),
                           getattr(wb_catalog, "STATIC_CN_MODELS", [])):
        for item in source or []:
            mid = str(item.get("id") or "").strip()
            if mid:
                out.setdefault(mid, str(item.get("credits") or "").strip().lower())
    return out


def curate_remote_catalog(realm, ids, meta=None):
    """Trim a remote catalogue to the models the picker should offer.

      - virtual aliases (default-model ... auto) are not models;
      - a "-sg" / "-x" build is dropped only when the same list also carries
        the plain name: it is then just the paid variant of a model the picker
        already shows. When the plain name is gone (upstream renamed
        deepseek-v4.1-flash to -sg in 2026-11 and no longer lists the base),
        the suffixed build *is* the model, so it must stay;
      - when a free ("x0.00") sibling exists, the free one is the one the
        picker shows, so the paid sibling is dropped;
      - everything else keeps its upstream order. Names the upstream does not
        list at all stay available through the curated order tables and the
        bundled snapshot, which merge_catalog() keeps.
    """
    credits = app.snapshot_credits()
    for mid, item in (meta or {}).items():
        if isinstance(item, dict):
            credits[mid] = str(item.get("credits") or "").strip().lower()
    order = app.CN_UI_ORDER if realm == "cn" else app.INTL_UI_ORDER
    known = set(ids) | set(credits) | set(order)
    listed = set(ids)

    def free(mid):
        return credits.get(mid) in ("x0.00", "x0", "0", "0.00")

    def variant_base(mid):
        for suffix in app.CURATE_DROP_SUFFIXES:
            if mid.endswith(suffix) and mid != suffix:
                return mid[:-len(suffix)]
        return ""

    out = []
    for mid in ids:
        if not app.is_chat_model(mid):
            continue
        item = (meta or {}).get(mid) or {}
        tags = item.get("tags") if isinstance(item, dict) else None
        if isinstance(tags, list) and any(
                str(tag).strip().lower() in app.MEDIA_TAGS for tag in tags):
            # 生成型模型（图/视频/TTS）没有对话规格，只走 /v1/media/models。
            continue
        base = variant_base(mid)
        if base and base in listed:
            # 同名基名也在本次目录里 → 它是付费变体，交给下面的免费档规则
            continue
        if mid.endswith("-f"):
            base = mid[:-2]
            if base in ids and free(base) and not free(mid):
                continue
        elif (mid + "-f") in ids and free(mid + "-f") and not free(mid):
            continue
        out.append(mid)
    return out


def fetch_remote_product_config(realm):
    """(ids, meta) from the realm's own product-config endpoint, or None.

    At most two 10s attempts bound the wait: one per desktop UA, because the
    endpoint sits behind the WAF where a dropped connection is normal, and
    every caller has a fallback (the desktop cache file, the narrow model
    endpoint, the bundled snapshot).
    """
    if realm not in ("intl", "cn") or app.POOL is None:
        return None
    account = app.representative_account(
        realm=realm, scope=app._representative_text_scope())
    if account is None or not account.access_token:
        app.log("remote catalog: no usable %s account, skipping" % realm)
        return None
    cfg = wb_accounts.get_realm_config(realm)
    url = cfg["chat_upstream"] + app.REMOTE_CONFIG_PATH
    # The chat UA is the desktop identity the rest of the gateway uses; the
    # plain app UA is the second try, for a build that answers only to it.
    uas = [cfg["chat_ua"]]
    if cfg.get("billing_ua") and cfg["billing_ua"] != cfg["chat_ua"]:
        uas.append(cfg["billing_ua"])
    last = None
    for ua in uas:
        headers = app.remote_config_headers(account, realm, ua)
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with wb_accounts.urlopen(req, timeout=10, proxy=account.proxy) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:
            last = exc
            continue
        parsed = app.parse_remote_catalog(payload)
        if parsed:
            # Keep the PRO-only map from the same payload; it is what the
            # scheduler and /v1/models use to keep free accounts off models
            # the upstream would answer 11158 for.
            wb_tiers.ingest(realm, payload)
            # 成功副本落盘留档（catalog/，纯存档；见 persist_remote_catalog）。
            app.persist_remote_catalog(realm, payload)
            # 顺手留一份原始 payload：媒体目录要从 data.models[].tags 里投影，
            # 而聊天目录那一步会把媒体条目丢掉。留内存（5 分钟 TTL 与目录缓存一致）
            # 比 dsh 插件再发一次 /v3/config 省一次往返。
            app._catalog_raw[realm] = payload
            if realm == "intl":
                app._intl_live_model_ids = frozenset(
                    str(m or "").strip().lower() for m in parsed[0] if str(m or "").strip()
                )
            return parsed
        last = "empty catalogue"
    app.log("remote catalog: %s fetch failed (%s)" % (realm, last))
    return None


def refresh_catalog(realm):
    """手动刷新：立即向上游拉一次该 realm 的目录并发布到 /v1/models。

    与自动链（fetch_models 缓存过期后）共用同一条取数管线：
    fetch_remote_product_config 只挑该 realm 的代表账号、只打该 realm 的
    端点（realm 隔离由它内部的 POOL.representative(realm=realm) 保证，
    绝无跨区取数）；_catalog_lock 与自动链互斥，不会并发打到上游；失败
    时不清旧缓存——清单保持可用，等用户或自动链下次再拉。与自动链的一个
    差别：这里不读桌面缓存文件，拉不到就说拉不到（手动按钮要的是「这次
    真的从上游 API 取到了」的如实反馈）。

    返回面板可直接展示的 dict（任何情况都不抛异常）：
      {"ok": bool, "realm": str|None, "source": "remote"|None,
       "count": int, "cooldown": bool?, "retry_after": float?, "msg": str}
    """
    if realm not in ("intl", "cn"):
        return {"ok": False, "realm": None, "source": None, "count": 0,
                "msg": "realm 必须是 intl 或 cn"}
    now = time.time()
    with app._lock:
        wait = app.CATALOG_REFRESH_COOLDOWN - (now - app._catalog_refresh_at.get(realm, 0.0))
        if wait > 0:
            return {"ok": False, "realm": realm, "source": None, "count": 0,
                    "cooldown": True, "retry_after": round(wait, 1),
                    "msg": "刷新太频繁：约 %d 秒后可再试" % max(1, int(wait + 0.5))}
        # 先登记再拉取：失败也进冷却，连点的高频重试在这里就被拦住。
        app._catalog_refresh_at[realm] = now
    with app._catalog_lock:
        try:
            remote = app.fetch_remote_product_config(realm)
        except Exception as exc:
            app.log("catalog refresh: %s failed (%s)" % (realm, exc))
            remote = None
        if not remote:
            app.log("catalog refresh: %s kept the previous list (upstream gave none)" % realm)
            return {"ok": False, "realm": realm, "source": None, "count": 0,
                    "msg": "上游未返回可用目录（账号不可用或网络异常），已保留现有清单"}
        ids, meta = remote
        live = [(mid, meta.get(mid) or {})
                for mid in app.curate_remote_catalog(realm, ids, meta)]
        entries = app.merge_catalog(live, realm=realm, extras=True, source="remote")
        app.note_bundled_reasoning(realm, live, entries)
        with app._lock:
            app._models_cache[realm] = {"at": time.time(), "data": entries}
            _live_sources_cache.pop(realm, None)
            app._free_models_cache.update({"at": 0.0, "data": None})
            app._catalog_meta[realm] = {"source": "remote", "fetched_at": time.time(),
                                    "file_mtime": None}
    app.log("catalog refresh: %s updated from the product-config endpoint (%d models)"
        % (realm, len(entries)))
    app.note_remote_catalog(realm)
    return {"ok": True, "realm": realm, "source": "remote", "count": len(entries),
            "msg": "已从上游 API 更新清单，共 %d 个模型" % len(entries)}


def note_remote_catalog(realm, when=None):
    """记下该 realm 最近一次成功从上游 API 拿到目录的时刻。"""
    if realm not in ("intl", "cn"):
        return
    with app._lock:
        app._catalog_last_remote[realm] = when if when is not None else time.time()


def catalog_daily_due(now=None):
    """到期的 realm 列表：距上次成功 API 获取 ≥ 24h（从未成功过也算到期）。"""
    now = now if now is not None else time.time()
    with app._lock:
        return [r for r in ("intl", "cn")
                if now - app._catalog_last_remote.get(r, 0.0) >= app.CATALOG_DAILY_INTERVAL]


def catalog_daily_pass(now=None):
    """每日兜底的一轮：只为到期的 realm 触发一次刷新。

    与手动刷新共用 refresh_catalog（同一把 _catalog_lock、同一个 30s 冷却、
    同样的 realm 隔离），失败保留旧数据。没有可用账号的 realm 静默跳过——
    不是错误，等有账号了下一轮再看，也不留日志噪声。
    """
    if not app._catalog_remote_enabled():
        return []
    done = []
    for realm in app.catalog_daily_due(now):
        if app.POOL is None or app.representative_account(
                realm=realm, scope=app._representative_text_scope()) is None:
            continue
        out = app.refresh_catalog(realm)
        app.log("catalog daily: %s -> %s" % (realm, out.get("msg")))
        done.append((realm, out))
    return done


def catalog_daily_loop():
    # 先等启动流程跑完（账号池、服务就位），之后每小时看一眼。
    time.sleep(60)
    while True:
        try:
            app.catalog_daily_pass()
        except Exception as exc:
            app.log("catalog daily: pass failed (%s)" % exc)
        time.sleep(3600)


def start_catalog_daily():
    threading.Thread(target=app.catalog_daily_loop, name="catalog-daily",
                     daemon=True).start()


def product_config_path(realm):
    """The desktop cache file for a realm (the intl app writes its own)."""
    home = os.path.expanduser("~")
    cache_dir = ".workbuddy-ai" if realm == "intl" else ".workbuddy"
    return os.path.join(home, cache_dir, "cache", "acc-product-config-v3.json")


def catalog_cache_path(realm):
    """网关自己的落盘副本：最近一次成功拉取的 /v3/config 响应体。"""
    return os.path.join(app.CATALOG_CACHE_DIR, "product-config-%s.json" % realm)


_persist_catalog_lock = threading.Lock()


def persist_remote_catalog(realm, payload):
    """把刚成功拉取的 /v3/config 响应体原样落盘一份（原子写；失败静默）。

    纯存档：网关自己不读它，只为留一份「最近一次 API 拿到的原始目录」——
    重启或排查时可直接查看文件。写盘失败不是取数失败，绝不能影响本次结果。
    """
    try:
        os.makedirs(app.CATALOG_CACHE_DIR, exist_ok=True)
        path = app.catalog_cache_path(realm)
        with _persist_catalog_lock:
            fd, tmp = tempfile.mkstemp(prefix=".product-config-", suffix=".tmp",
                                       dir=app.CATALOG_CACHE_DIR)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp, path)
            except Exception:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                raise
    except Exception as exc:
        app.log("catalog cache: %s persist failed (%s)" % (realm, exc))


def _ingest_catalog_payload(realm, payload):
    """Ingest tiers/raw/live-id state from a parsed /v3/config payload."""
    wb_tiers.ingest(realm, payload)
    app._catalog_raw[realm] = payload
    parsed = app.parse_remote_catalog(payload)
    if realm == "intl" and parsed and parsed[0]:
        app._intl_live_model_ids = frozenset(
            str(m or "").strip().lower() for m in parsed[0] if str(m or "").strip()
        )
    return parsed


def _read_cached_catalog_payload(realm):
    """Raw desktop cache JSON for a realm, without touching global state."""
    if realm not in ("intl", "cn"):
        return None
    try:
        with open(app.product_config_path(realm), encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def read_cached_remote_catalog(realm):
    """(ids, meta) from the desktop cache file, parsed like the remote."""
    if realm == "all":
        first = app.read_cached_remote_catalog("intl")
        second = app.read_cached_remote_catalog("cn")
        if not first:
            return second
        if not second:
            return first
        ids = list(first[0]) + [m for m in second[0] if m not in set(first[0])]
        meta = dict(second[1])
        meta.update(first[1])
        return ids, meta
    payload = _read_cached_catalog_payload(realm)
    if payload is None:
        return None
    return app.parse_remote_catalog(payload)


def _catalog_remote_enabled():
    """WB_PROXY_CATALOG_REMOTE gate: off/0/false/no disables every automatic
    upstream catalog fetch (request-triggered, startup warmup, daily loop,
    endpoint fallback). Manual panel refresh is NOT gated."""
    return os.environ.get("WB_PROXY_CATALOG_REMOTE", "").strip().lower() not in (
        "0", "false", "no", "off")


def read_archived_remote_catalog(realm):
    """(ids, meta) from the gateway's own persisted copy of the last
    successful /v3/config response (see persist_remote_catalog). Used only
    when the remote gate is off, so the deployment keeps serving the last
    real remote catalogue without new upstream calls."""
    if realm == "all":
        first = app.read_archived_remote_catalog("intl")
        second = app.read_archived_remote_catalog("cn")
        if not first:
            return second
        if not second:
            return first
        ids = list(first[0]) + [m for m in second[0] if m not in set(first[0])]
        meta = dict(second[1])
        meta.update(first[1])
        return ids, meta
    try:
        with open(app.catalog_cache_path(realm), encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return None
    return app._ingest_catalog_payload(realm, payload)


_live_sources_cache = {}


def cached_live_sources(realm, ttl=300):
    """Cached and _catalog_lock-serialized wrapper around curated_live_sources().

    Bypasses the cache when tests swap curated_live_sources / read_cached_remote_catalog
    / fetch_remote_product_config so monkeypatched unit tests still observe fresh calls.
    """
    unpatched = (
        app.curated_live_sources is curated_live_sources
        and app.read_cached_remote_catalog is read_cached_remote_catalog
        and app.fetch_remote_product_config is fetch_remote_product_config
    )
    if not unpatched:
        return app.curated_live_sources(realm)
    with app._catalog_lock:
        now = time.time()
        hit = _live_sources_cache.get(realm)
        if hit and now - hit[0] < ttl:
            return hit[1]
        with app._lock:
            mc = app._models_cache.get(realm) or {}
            meta = app._catalog_meta.get(realm) or {}
            data = mc.get("data")
            if data and now - float(mc.get("at") or 0.0) < ttl:
                entries = [(str(e.get("id") or ""), e) for e in data if isinstance(e, dict) and e.get("id")]
                val = (entries, True, meta.get("source") or "cache")
                _live_sources_cache[realm] = (float(mc.get("at") or now), val)
                return val
        val = app.curated_live_sources(realm)
        _live_sources_cache[realm] = (time.time(), val)
        return val


def curated_live_sources(realm):
    """(entries, extras, source) for the realm's live catalogue, already curated.

    Remote first, then the desktop cache file - the cache is this very
    response written to disk, so both go through the same parser and the same
    rules. `extras` says the entries came from the desktop catalogue, whose
    membership may add a model the curated tables have never seen; the legacy
    readers keep the old whitelist behaviour. `source` names where the batch
    came from ("remote" = 上游 /v3/config，"cache" = 同机的桌面缓存文件，
    "legacy" = 同一文件的宽松解析)，面板据此把「通过 API 获取」与「读取
    配置文件」分开说；None = 哪里都没拿到。
    """
    remote = None
    if app._catalog_remote_enabled():
        try:
            remote = app.fetch_remote_product_config(realm)
        except Exception as exc:
            app.log("remote catalog: %s failed (%s)" % (realm, exc))
    else:
        archived = app.read_archived_remote_catalog(realm)
        if archived:
            ids, meta = archived
            return ([(mid, meta.get(mid) or {})
                    for mid in app.curate_remote_catalog(realm, ids, meta)],
                    True, "archive")
    if remote:
        ids, meta = remote
        return ([(mid, meta.get(mid) or {})
                for mid in app.curate_remote_catalog(realm, ids, meta)], True, "remote")
    cached = app.read_cached_remote_catalog(realm)
    if cached:
        ids, meta = cached
        if realm in ("intl", "cn") and app.read_cached_remote_catalog is read_cached_remote_catalog:
            payload = _read_cached_catalog_payload(realm)
            if payload is not None:
                parsed = app.parse_remote_catalog(payload)
                if parsed and list(parsed[0]) == list(ids):
                    app._ingest_catalog_payload(realm, payload)
        return ([(mid, meta.get(mid) or {})
                for mid in app.curate_remote_catalog(realm, ids, meta)], True, "cache")
    legacy = app.read_product_config_models(realm=realm)
    if legacy:
        ids = [mid for mid, _ in legacy]
        meta = dict((mid, m) for mid, m in legacy if isinstance(m, dict))
        keep = set(app.curate_remote_catalog(realm, ids, meta))
        return ([(mid, m) for mid, m in legacy if mid in keep], False, "legacy")
    return [], False, None


def fetch_endpoint_models():
    texts, _ = app._ensure_pools()
    account = texts.pick(realm="intl") if texts else None
    if account is None:
        app.log("model discovery skipped: no usable account")
        cached = app._models_cache.get("intl", {}).get("data")
        return [m for m, _ in (cached or [])]
    req = urllib.request.Request(app.UPSTREAM + app.MODELS_PATH, method="GET", headers=account.headers())
    try:
        with wb_accounts.urlopen(req, timeout=30, proxy=account.proxy) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        app.log(f"model discovery failed: {exc}")
        cached = app._models_cache.get("intl", {}).get("data")
        return [m for m, _ in (cached or [])]
    ids, seen = [], set()
    for agent in (payload.get("data") or {}).get("agents") or []:
        for mid in agent.get("models") or []:
            if mid not in seen:
                seen.add(mid)
                ids.append(mid)
    return ids
