"""Prompt rules, background requests and reasoning effort. See wb_proxy for runtime composition."""

import hashlib
import json
import os
import wb_catalog
import wb_identity
import wb_image_format
import wb_prompt
import wb_rescue
import wb_settings


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # 模型封锁表
    #
    # 背景：客户端除了使用者的对话，还会自己发背景请求（记忆整理、自动复核等）。
    # 这些请求不经过模型选单，而是直接使用目录上的模型 ID，因此可能在使用者
    # 没有实际操作时，用付费模型消耗额度。
    #
    # 对策（选用）：把要拒绝的模型填进 ALLOWED_MODELS / BANNED_SUBSTRING /
    #               EXTRA_BANNED；命中的请求在本机直接回 400，完全不碰上游。
    #               预设全部为空 = 不封锁任何模型，行为与原版相同。
    #
    # 调整方式：
    #   要放行某个模型 -> 加进 ALLOWED_MODELS 或 ALLOWED_PREFIXES
    #   要连非 gpt 的模型一起挡 -> 加进 EXTRA_BANNED
    # ---------------------------------------------------------------------------

    # 允许放行的模型（你要用的）
    app.ALLOWED_MODELS = {
        # 预设不封锁任何模型；填入模型 id 即可只放行这些
    }
    # 允许前缀：涵盖 -high / -preview / [1M] 等变体
    app.ALLOWED_PREFIXES = ()
    # 封锁字串：模型名里含这个就拒绝
    app.BANNED_SUBSTRING = ""
    # 额外封锁的内部模型（不在 gpt- 前缀内，但也会烧点）
    app.EXTRA_BANNED = set()
    # ---------------------------------------------------------------------------
    # 背景请求拦截
    #
    # Codex App 除了使用者的对话，还会自己发背景请求（记忆整理、环境建议、自动复核…）。
    # 这些请求不经过模型选单，所以单靠模型白名单挡不住 —— 它们可能直接用目录上
    # 的付费模型（例如 gpt-6-astra 这类），在使用者没有实际操作时照样消耗额度。
    #
    # Codex 会在 client_metadata 里带 x-codex-turn-metadata，内容像：
    #   {"request_kind":"memory","thread_source":"memory_consolidation",
    #    "turn_trigger":"memory_consolidation"}
    # 这里就靠这个标记判断：命中背景关键字 -> 本地直接拒绝，不碰上游、不扣点。
    # ---------------------------------------------------------------------------

    # 要不要拦截背景请求（False = 全部放行，维持原行为）
    app.BLOCK_BACKGROUND_REQUESTS = False
    # 命中任一关键字就视为背景请求（不分大小写、子字串比对）
    app.BACKGROUND_TRIGGER_KEYWORDS = (
        "memory_consolidation",
        "memory",
        "memory-write",
        "memory_write",
        "memorywriting",
        "ambient",
        "suggestion",
        "auto_review",
        "auto-review",
        "autoreview",
        "title",
        "compaction",
        "compact",
        "summariz",
    )
    # Thread sources that belong to a job the client started on its own. A
    # compaction request carries one of these when the client triggered it, and the
    # user's own thread when the operator pressed "compact the context" - so the
    # source has to be read before the keyword list, where "compaction" matches
    # both and would otherwise refuse the button.
    app.BACKGROUND_THREAD_SOURCES = (
        "memory_consolidation",
        "memory",
        "ambient",
        "suggestion",
        "auto_review",
        "autoreview",
        "title",
    )
    # Process-memory degradation window: content-blocked passthrough/append
    # traffic switches to the minimal neutral prompt until the next 00:00 CST
    # (panel degrade.go). Restarts clear it, which is fine - the next rejection
    # re-triggers it.
    app.PROMPT_DEGRADE = wb_prompt.DegradeGate()
    # Request-scoped 11-128 content rescue memory (PR #301 semantics): caches the
    # confirmed rescue stage keyed by (realm, model, prompt_mode, system, tools).
    app.CONTENT_RESCUE = wb_rescue.ContentRescueMemory()
    app.MIN_BUDGET_BY_EFFORT = {
        "minimal": 4096,
        "low": 4096,
        "medium": 6144,
        "high": 8192,
        "xhigh": 12288,
        "max": 16384,
    }
    app.MIN_OUTPUT_BUDGET_PROBE = 16
    # 上游要求显式推理档位的模型。实测（2026-11-01，CN 号池）：glm-5.1 出站 body
    # 不带 reasoning_effort、带 "none"、或 thinking.type=disabled，一律回 400 /
    # code 11150「the reasoning effort value is not supported by the current
    # model」；low / minimal / medium / high / xhigh / max 任一档都 200。同一轮把
    # 目录里其余模型都不带档位打了一遍，全部照常 200 —— 所以只对名单内的模型补档，
    # 名单外的出站字节不变。
    app.EXPLICIT_EFFORT_MODELS = frozenset({"glm-5.1"})


def is_model_banned(model):
    """True 表示这个模型名不该被送去上游。

    规则：ALLOWED_MODELS / ALLOWED_PREFIXES 命中就放行；其余只要命中
    BANNED_SUBSTRING 或 EXTRA_BANNED 就拒绝，没命中则照常送往上游。
    三个设定预设都是空的，所以预设不封锁任何模型。
    """
    if not model:
        return False
    m = str(model).strip().lower()
    # 白名单优先（含 -high / -preview / [1M] 这类变体）
    if m in app.ALLOWED_MODELS:
        return False
    if any(m.startswith(a) for a in app.ALLOWED_PREFIXES):
        return False
    # 命中封锁字串就拒绝
    if app.BANNED_SUBSTRING and app.BANNED_SUBSTRING in m:
        return True
    # 其他已知会烧点的内部模型
    if m in app.EXTRA_BANNED:
        return True
    return False


def turn_metadata_fields(payload):
    """Flatten the request_kind / turn_trigger / thread_source hints we get.

    Codex sends them either as plain client_metadata keys or as a JSON string
    under a metadata key of its own, so both shapes are read. Returns {} when
    the payload carries none of them.
    """
    if not isinstance(payload, dict):
        return {}
    meta = payload.get("client_metadata")
    if not isinstance(meta, dict):
        return {}

    # 收集所有可能的来源/触发栏位
    fields = {}
    for key, value in meta.items():
        if isinstance(value, str) and value.strip().startswith("{"):
            try:
                inner = json.loads(value)
            except Exception:
                inner = None
            if isinstance(inner, dict):
                for k in ("request_kind", "turn_trigger", "thread_source", "kind", "trigger", "source"):
                    if k in inner:
                        fields[k] = inner[k]
        if key in ("request_kind", "turn_trigger", "thread_source"):
            fields[key] = value
    return fields


def is_compaction_request(payload):
    """True for the operator's own "compact the context" request.

    request_kind=compaction carries the same word as the background keyword, but
    this request is one the user asked for: the client sends it on the user's
    thread, while a compaction the client started by itself names the job that
    started it. Refusing this one takes the context-compaction button away.
    """
    fields = app.turn_metadata_fields(payload)
    kind = str(fields.get("request_kind") or "").strip().lower()
    if "compact" not in kind:
        return False
    source = str(fields.get("thread_source") or "").strip().lower()
    return source not in app.BACKGROUND_THREAD_SOURCES


def background_request_reason(payload):
    """若这是 Codex 自己发的背景请求，回传说明字串；否则回传 ""。

    只看 client_metadata，不碰讯息内容。
    """
    fields = app.turn_metadata_fields(payload)
    if not fields:
        return ""

    if app.is_compaction_request(payload):
        return ""

    blob = " ".join(str(v) for v in fields.values()).lower()
    for kw in app.BACKGROUND_TRIGGER_KEYWORDS:
        if kw in blob:
            return "%s=%s" % (
                ",".join(sorted(fields.keys())),
                ",".join(str(fields[k]) for k in sorted(fields)),
            )
    return ""


def client_effort_of(body):
    """The effort the request itself carries, under either client spelling.

    build_upstream_body() reads both "reasoning_effort" and "reasoningEffort",
    and only fills in the model default for the models it injects for - so a
    camelCase request keeps the camelCase key, and a request to a model the
    catalog pins to one level carries no effort at all.
    """
    if not isinstance(body, dict):
        return None
    return body.get("reasoning_effort") or body.get("reasoningEffort")


def upstream_effort_of(body, model=None):
    """The reasoning effort a request actually runs at, or None when unknown.

    Resolved the way the upstream will apply it:

      - a model the catalog pins to one level (reasoning.effort, no
        supportedEfforts) always runs there: the picker offers no choice for it,
        so a value the request carries anyway does not change the answer;
      - a request that switched thinking off, or asked for "none", ran without
        reasoning and nothing below overrides that;
      - otherwise the client's own value wins, under either spelling;
      - otherwise the model's declared defaultEffort applies.

    Reading the body alone is not enough for the last two: the gateway only
    writes an effort into the body for the models it injects for, so a plain
    request to a pinned model would otherwise be reported as "no effort".
    """
    given = app.client_effort_of(body)
    if model:
        fixed = app.model_fixed_effort(model)
        if fixed:
            return fixed
    thinking = (body or {}).get("thinking") if isinstance(body, dict) else None
    if isinstance(thinking, dict) and \
            str(thinking.get("type") or "").strip().lower() == "disabled":
        return "none"
    if str(given or "").strip().lower() == "none":
        return "none"
    if given:
        return given
    return app.model_default_effort(model) if model else None


def background_request_message(reason):
    return ("這是客戶端自己發的背景請求（%s），本機代理已擋下，"
            "避免在沒有實際操作時消耗上游額度。"
            "要放行請把 wb_proxy.py 的 BLOCK_BACKGROUND_REQUESTS 改成 False。"
            % reason)


def banned_model_message(model):
    allowed = "、".join(sorted(app.ALLOWED_MODELS))
    return ("模型 %s 已被本機代理封鎖（依 ALLOWED_MODELS / BANNED_SUBSTRING 設定）。"
            "目前允許：%s。要放行請編輯 wb_proxy.py 的 ALLOWED_MODELS。"
            % (model, allowed))


def _inference_kwargs(handler, fp, meta=None, custom=None, unsupported=False):
    options = app.key_open_kwargs(getattr(handler, "key_entry", None))
    prepare = getattr(handler, "_native_prepare", None)
    if prepare is not None:
        options["native_prepare"] = prepare(fp, meta, custom, unsupported)
    return options


def key_open_kwargs(entry):
    """Open-upstream kwargs carrying a key's account/model restrictions, if any.

    The unrestricted path must not pass the keyword at all: test stubs and
    third-party pool implementations keep their old signature, and None is
    exactly "no restriction".
    """
    out = {}
    allowed = wb_settings.key_allowed_accounts(entry)
    if allowed is not None:
        out["allowed_accounts"] = allowed
    if isinstance(entry, dict) and entry.get("models"):
        out["allowed_models"] = list(entry.get("models") or [])
    # Per-key routing order override (routing.key_orders). Only carried when the
    # key actually has one, so the unrestricted path stays byte-identical.
    key_id = entry.get("id") if isinstance(entry, dict) else None
    if key_id:
        try:
            routes = wb_settings.routing_config(app.ACCOUNTS_DIR).get("key_orders") or {}
            override = routes.get(str(key_id))
            if override:
                out["routing_order"] = list(override)
        except Exception:
            pass
    return out


def key_model_message(entry, model):
    """Explain a per-key model restriction the same way the global ban does."""
    name = (entry or {}).get("name") or "未命名"
    allowed = "、".join((entry or {}).get("models") or []) or "-"
    asked = str(model or "").strip() or "(未指定模型)"
    return ("API Key「%s」的模型限制不允許 %s。該 Key 目前允許：%s。"
            "請在看板「設置」頁修改這個 Key 的模型限制，或改用允許該模型的 Key。"
            % (name, asked, allowed))


def prompt_mode_config():
    """Prompt mode settings, fail-open to passthrough on any read error."""
    try:
        cfg = wb_settings.prompt_config(app.ACCOUNTS_DIR)
    except Exception:
        cfg = None
    if not isinstance(cfg, dict):
        cfg = {"mode": "passthrough", "file": "", "text": ""}
    return cfg


def apply_prompt_mode(messages):
    """Apply the configured prompt mode to one request's messages.

    passthrough is the legacy behaviour (client system prompts ride through);
    custom/append are opt-in. While the degrade window is active, passthrough
    and append switch to the minimal neutral prompt; custom never degrades.
    An unreadable prompt file fails open to passthrough rather than blocking.
    """
    cfg = app.prompt_mode_config()
    mode = cfg.get("mode") or "passthrough"
    degraded = app.PROMPT_DEGRADE.active()
    if mode in ("custom", "append"):
        try:
            text = wb_prompt.load_prompt(mode, cfg.get("file"), cfg.get("text"))
        except Exception:
            text = ""
        if text:
            return wb_prompt.apply_mode(messages, mode, text, degraded=degraded)
        return messages
    if degraded:
        return wb_prompt.apply_mode(messages, mode, "", degraded=True)
    return messages


def min_output_budget_enabled():
    return os.environ.get("WB_MIN_OUTPUT_BUDGET", "0").strip().lower() in (
        "1", "true", "yes", "on")


def ensure_min_output_budget(body, model=None):
    """Raise explicit output budgets to the floor for the active effort."""
    if not isinstance(body, dict) or "max_tokens" not in body:
        return body
    try:
        current = int(body.get("max_tokens"))
    except (TypeError, ValueError):
        return body
    if current < app.MIN_OUTPUT_BUDGET_PROBE:
        return body

    thinking = body.get("thinking")
    if isinstance(thinking, dict) and \
            str(thinking.get("type") or "").strip().lower() == "disabled":
        return body
    effort = str(body.get("reasoning_effort")
                 or body.get("reasoningEffort") or "").strip().lower()
    if effort == "none":
        return body
    floor = app.MIN_BUDGET_BY_EFFORT.get(effort)
    if floor is None:
        return body
    cap = app.model_default_max_output_tokens(model) if model else None
    if cap and cap < floor:
        floor = cap
    if current < floor:
        body["max_tokens"] = floor
    return body


def is_starved_completion(content_text, tool_calls, finish_reason):
    """A length stop with no visible output and no tool call needs a retry."""
    return (str(finish_reason or "").strip().lower() == "length"
            and not str(content_text or "").strip()
            and not tool_calls)


def build_starved_retry_body(body, floor=0):
    """Build the no-thinking retry body for a starved completion."""
    if not isinstance(body, dict):
        return None, False
    current = None
    if "max_tokens" in body:
        try:
            current = int(body.get("max_tokens"))
        except (TypeError, ValueError):
            current = None
        if current is not None and current < app.MIN_OUTPUT_BUDGET_PROBE:
            return None, False

    thinking = body.get("thinking")
    effort = str(body.get("reasoning_effort")
                 or body.get("reasoningEffort") or "").strip().lower()
    if (isinstance(thinking, dict)
            and str(thinking.get("type") or "").strip().lower() == "disabled") \
            or effort in ("none", "off", "disabled", "disable"):
        return None, False

    out = dict(body)
    out["thinking"] = {"type": "disabled"}
    out.pop("reasoning_effort", None)
    out.pop("reasoningEffort", None)
    try:
        floor = int(floor or 0)
    except (TypeError, ValueError):
        floor = 0
    if floor > 0 and current is not None \
            and current >= app.MIN_OUTPUT_BUDGET_PROBE and current < floor:
        out["max_tokens"] = floor
    return out, True


def build_upstream_body(payload):
    model = payload.get("model") or ""
    # Two rewrites before anything below reads the effort, in this order:
    #   1. the client's alias for "more than the picker allows" (xhigh/ultra)
    #      becomes the level this build actually runs at;
    #   2. an unsupported level becomes the catalog default.
    # Reversing them would let step 2 turn xhigh into the model default (high)
    # before step 1 ever sees it. Bodies built in-process (probes, agent config,
    # sub-bridge) never pass the request handler, so the normalisation happens
    # here as well; it is idempotent, so an already-rewritten request is a no-op.
    payload = dict(payload)
    configured_effort = wb_settings.apply_model_reasoning_effort(
        payload, model, accounts_dir=app.ACCOUNTS_DIR)
    app._normalize_effort_in_body(payload, model)
    payload = app.map_reasoning_effort(payload, model)
    if configured_effort == "none":
        reasoning = app.model_reasoning_meta(model) or {}
        if reasoning.get("canDisableThinking") is False:
            fallback = app._fallback_effort(reasoning)
            if fallback:
                payload["reasoning_effort"] = fallback
                payload.pop("thinking", None)
        app.ensure_explicit_effort(payload, model)
    # Resolve the effective thinking state before the backfill below: while
    # thinking is on, the upstream requires reasoning_content on every
    # assistant message, whether or not the client kept a reasoning trace.
    thinking = payload.get("thinking")
    thinking_type = ""
    if isinstance(thinking, dict):
        thinking_type = str(thinking.get("type") or "").strip().lower()
    effort = payload.get("reasoning_effort") or payload.get("reasoningEffort")
    thinking_enabled = False
    if str(model).lower().startswith("deepseek"):
        if thinking_type == "enabled":
            thinking_enabled = True
        elif thinking_type != "disabled" and str(effort or "").strip().lower() != "none":
            thinking_enabled = True
    messages = app.normalize_roles(payload.get("messages") or [])
    # Prompt mode runs before sanitize/backfill so the gateway prompt is the
    # one the upstream sees, with the client's fingerprint-y system text gone.
    messages = app.apply_prompt_mode(messages)
    import wb_workers
    messages = wb_workers.transform(
        app, messages, model, configured_effort != "none" or effort != "none",
        thinking_enabled, app.SYSTEM_PROMPT)
    body = dict(payload)
    # Private request markers ride along on the chat body for the Responses
    # path (the namespace map, the local-web-tools flag). They are not part of
    # the upstream protocol, so drop them here rather than trusting the
    # upstream to ignore unknown keys.
    for _marker in [k for k in body if str(k).startswith("_")]:
        body.pop(_marker, None)
    for _hint in wb_identity.CLIENT_ONLY_CHAT_FIELDS:
        body.pop(_hint, None)
    # dict(payload) 会把原始模型名一起带过去，所以别名要在这里覆盖回去
    body["model"] = model
    body["messages"] = messages
    app.translate_max_completion_tokens(body)
    # Upstream GPT-family models enforce a minimum max_output_tokens >= 16;
    # smaller values (e.g. max_tokens=1 from probes) fail with 400 integer_below_min_value (#364, #252).
    if "max_tokens" in body and str(model).lower().startswith("gpt-"):
        try:
            mt = int(body["max_tokens"])
            if mt < 16:
                app.log("clamping %s max_tokens from %d to 16 for upstream requirements" % (model, mt))
                body["max_tokens"] = 16
        except (TypeError, ValueError):
            pass
    app.normalize_tool_choice(body)
    app.normalize_tools(body)
    app.normalize_stop(body)
    if "max_tokens" not in body:
        default_max = app.model_default_max_output_tokens(model)
        if default_max:
            body["max_tokens"] = default_max
    # Thinking injection for DeepSeek models.
    #
    # thinking.type=enabled on its own does not switch the reasoning trace on:
    # the upstream still answers without one unless an effort level rides along.
    # Measured against the live upstream on deepseek-v4.1-flash, same prompt:
    #   enabled + no effort   -> reasoning_tokens 0,  reasoning_content len 0
    #   reasoning_effort=high -> reasoning_tokens 37, reasoning_content len 117
    # The client's own choice always wins; an effort level is only filled in
    # when it left the field out, and never for a request that opted out.
    if str(model).lower().startswith("deepseek"):
        thinking = body.get("thinking")
        opted_out = isinstance(thinking, dict) and \
            str(thinking.get("type") or "").strip().lower() == "disabled"
        effort = body.get("reasoning_effort") or body.get("reasoningEffort")
        if not opted_out and str(effort or "").strip().lower() != "none":
            if "thinking" not in body:
                body["thinking"] = {"type": "enabled"}
            if not effort:
                mode = app.default_reasoning_effort_mode()
                if mode != "off":
                    chosen = app.model_default_effort(model)
                    if not chosen and mode == "high":
                        chosen = "high"
                    if chosen:
                        body["reasoning_effort"] = chosen
    # 显式档位模型（glm-5.1）：不带档位上游直接 400 / 11150，补上目录档位。
    app.ensure_explicit_effort(body, model)
    if app.min_output_budget_enabled():
        app.ensure_min_output_budget(body, model)
    body["stream"] = True
    if "stream_options" not in body:
        body["stream_options"] = {"include_usage": True}
    try:
        wb_image_format.normalize_payload(
            {"messages": body.get("messages") or []}, app.ACCOUNTS_DIR)
    except wb_image_format.ImageConversionError as exc:
        raise ValueError(str(exc))
    return body


def encode_upstream_body(body):
    """Serialize a chat body the way the official client does.

    官方客户端是 Node 的 JSON.stringify：token 之间没有空白。json.dumps 默认的
    separators=(", ", ": ") 会多出空格，body 字节与 Content-Length 都成一处机器
    特征（上游解析结果等价，只影响线上字节）。单独成函数，让「出站 chat body
    用紧凑 JSON」有唯一入口、可被测试钉住。
    """
    return json.dumps(body, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def model_catalog_meta(model):
    """The catalog metadata dict for a model, or {}.

    Read from the same merged catalog that /v1/models advertises.
    Deliberately side-effect free: it reads the already-populated model cache
    and the shipped static tables only. Calling fetch_models() here would let a
    cold cache trigger an upstream discovery round-trip from inside request
    handling, turning one chat call into a network fetch.
    """
    if not model:
        return {}
    try:
        realm = app.detect_model_realm(model) or app.CURRENT_REALM
        entries = (app._models_cache.get(realm) or {}).get("data")
        if not entries:
            name = "STATIC_CN_MODELS" if realm == "cn" else "STATIC_INTL_MODELS"
            table = getattr(wb_catalog, name, None) or wb_catalog.STATIC_MODELS
            entries = [(m.get("id"), m) for m in table if isinstance(m, dict)]
        m_lower = str(model).strip().lower()
        for mid, meta in entries:
            if str(mid).strip().lower() == m_lower:
                return meta or {}
    except Exception as exc:
        app.log("catalog meta lookup failed for '%s': %s" % (model, exc))
    return {}


def model_reasoning_meta(model):
    """The catalog's reasoning block for a model, or {}."""
    return app.model_catalog_meta(model).get("reasoning") or {}


def model_default_max_output_tokens(model):
    """The max output tokens the catalog declares for a model, or None."""
    val = app.model_catalog_meta(model).get("maxOutputTokens")
    if val is not None:
        try:
            val = int(val)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return None


def model_default_effort(model):
    """The effort the catalog applies when the client asks for none, or None."""
    effort = app.model_reasoning_meta(model).get("defaultEffort")
    return effort.strip() if isinstance(effort, str) and effort.strip() else None


def _thinking_off_value(value):
    """Whether an effort value means "no reasoning" rather than a level."""
    return str(value or "").strip().lower() in ("off", "none", "disabled", "disable")


def _fallback_effort(reasoning):
    """The level to use when the requested one is not available.

    Mirrors the catalog's own precedence: an explicit defaultEffort, then a
    pinned effort, then the first supported level (the catalog order is the
    upstream's, so its first entry is at least one the model accepts).
    """
    default = reasoning.get("defaultEffort")
    if isinstance(default, str) and default.strip():
        return default.strip()
    efforts = reasoning.get("supportedEfforts") or []
    if not efforts:
        fixed = reasoning.get("effort")
        if isinstance(fixed, str) and fixed.strip():
            return fixed.strip()
    if efforts:
        first = str(efforts[0]).strip()
        if first:
            return first
    return None


def map_reasoning_effort(body, model):
    """Rewrite an effort the model does not accept to its default level.

    A client with a fixed level picker (low/medium/high) keeps sending levels
    a model does not declare; the upstream then rejects the whole request
    instead of picking one. When the catalog knows the model's levels, an
    unsupported value is replaced with the model's default; a request that
    disables thinking is only kept when the model allows disabling it.

    Off via the reasoning_effort_map setting. Only the value changes: the key
    keeps its original spelling and every other field is left alone.
    """
    if not isinstance(body, dict) or not model:
        return body
    if not wb_settings.reasoning_effort_map(app.ACCOUNTS_DIR):
        return body
    key = None
    for candidate in ("reasoning_effort", "reasoningEffort"):
        if candidate in body:
            key = candidate
            break
    if key is None:
        return body
    raw = body.get(key)
    if not isinstance(raw, str):
        return body
    requested = raw.strip()
    if not requested:
        return body
    reasoning = app.model_reasoning_meta(model)
    if not reasoning:
        return body
    efforts = reasoning.get("supportedEfforts") or []
    fixed = reasoning.get("effort")
    fixed = fixed.strip() if isinstance(fixed, str) and fixed.strip() else ""
    if app._thinking_off_value(requested):
        # "none" is not a level, and the catalog often omits the flag for
        # models that do allow switching thinking off (the deepseek default).
        # Only an explicit false makes it unavailable; anything else keeps the
        # request's own opt-out.
        if reasoning.get("canDisableThinking") is not False:
            return body
        replacement = app._fallback_effort(reasoning)
    elif efforts:
        if any(str(level).strip().lower() == requested.lower()
               for level in efforts):
            return body
        replacement = app._fallback_effort(reasoning)
    elif fixed:
        if fixed.lower() == requested.lower():
            return body
        replacement = app._fallback_effort(reasoning)
    else:
        # The catalog only says the model reasons, without a level list:
        # there is nothing to check the request against.
        return body
    if not replacement or replacement == requested:
        return body
    body[key] = replacement
    return body


def default_reasoning_effort_mode():
    """How to fill reasoning_effort when the client left it out.

    high    - catalog default, else "high" (legacy behaviour, default)
    catalog - catalog default only; leave the field out when the model has none
    off     - never inject a default

    The forced "high" is what makes deepseek spend the whole round on reasoning
    and occasionally return no output text (issue #508).
    """
    raw = os.environ.get("WB_DEFAULT_REASONING_EFFORT", "").strip().lower()
    if raw in ("off", "none", "0", "false", "no"):
        return "off"
    if raw in ("catalog", "model", "default"):
        return "catalog"
    return "high"


def model_fixed_effort(model):
    """The effort the catalog pins a model to, or None when it is selectable.

    reasoning.effort without supportedEfforts means the model always runs at
    that level: /v1/models advertises it as reasoning_fixed_effort and the
    picker offers no choice for it, so an effort the request carries anyway does
    not change what ran. A model that declares supportedEfforts is selectable
    whatever else its block carries - an `effort` beside it is the default, not
    a pin.
    """
    reasoning = app.model_reasoning_meta(model)
    if reasoning.get("supportedEfforts"):
        return None
    effort = reasoning.get("effort")
    return effort.strip() if isinstance(effort, str) and effort.strip() else None


def ensure_explicit_effort(body, model):
    """Fill in an effort level for models the upstream refuses to run without one.

    The client's own level always wins. A missing value, an "off"-style value or
    thinking.type=disabled is replaced with the catalog's pinned / default level
    (else "medium"): these models only run with reasoning, so the opt-out cannot
    be honoured and passing it through only turns the request into a 400.
    """
    if not isinstance(body, dict) or not model:
        return body
    if str(model).strip().lower() not in app.EXPLICIT_EFFORT_MODELS:
        return body
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and \
            str(thinking.get("type") or "").strip().lower() == "disabled":
        body.pop("thinking", None)
    key = "reasoning_effort"
    if "reasoning_effort" not in body and "reasoningEffort" in body:
        key = "reasoningEffort"
    current = body.get(key)
    if isinstance(current, str) and current.strip() \
            and not app._thinking_off_value(current):
        return body
    body[key] = (app.model_fixed_effort(model) or app.model_default_effort(model)
                 or "medium")
    return body


def prompt_cache_key_enabled():
    """Whether to inject prompt_cache_key into outbound requests.

    Off by default. The upstream turns out to cache repeated prefixes on its
    own: with an identical ~8k-token prefix sent twice, the second call already
    reports prompt_cache_hit_tokens=9600 and the same credit with or without
    this field, on both exits (www.workbuddy.ai and copilot.tencent.com) and on
    both a free and a billed model. Injecting it changed neither the hit rate
    nor the charge, so it is left as an opt-in for experimenting rather than
    added to every request.
    """
    return os.environ.get("WB_PROMPT_CACHE_KEY", "0").strip().lower() in (
        "1", "true", "yes", "on")


def inject_prompt_cache_key(body, uid, conversation):
    """Add the upstream prompt_cache_key so its prefix cache can be reused.

    Kept for experimentation only: measurement on this upstream showed the
    prefix cache working without it (see prompt_cache_key_enabled). The key
    still carries the account uid, because the upstream cache is scoped per
    account -- a key shared between accounts would let one account's request
    read another's cached prefix, so this must never be made a fixed string.

    Priority matches the client's intent: an explicit prompt_cache_key is never
    overwritten; then the body's own conversation id; then the session key the
    gateway resolved (header or conversation-prefix derived).
    """
    if not isinstance(body, dict):
        return body
    existing = body.get("prompt_cache_key")
    if isinstance(existing, str) and existing.strip():
        return body
    conv = conversation if isinstance(conversation, str) else ""
    for field in ("conversation_id", "conversationId"):
        value = body.get(field)
        if isinstance(value, str) and value.strip():
            conv = value.strip()
            break
    uid8 = (uid or "")[:8] or "-"
    seed = "%s|%s" % (uid or "", conv)
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
    out = dict(body)
    out["prompt_cache_key"] = "wb2a-%s-%s" % (uid8, digest)
    return out
