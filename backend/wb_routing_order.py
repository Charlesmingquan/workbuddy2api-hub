# -*- coding: utf-8 -*-
"""wb_routing_order.py — 路由阶段顺序（动态加载，支持按 Key 覆盖）。

一次请求进入网关后依次经过的阶段是固定的，但「账号轮询 / 模型 6004 逐级
降级链 / 跨出口回退与互备」三个可调阶段的先后顺序由 ``settings.json`` 的
``routing`` 决定：

    "routing": {
      "order": ["alias", ..., "model_fallback", "realm_fallback"],
      "key_orders": {"<key id>": [...]}
    }

每次请求都从 settings 重新读取（``wb_settings.load`` 已按文件 stat 缓存），
所以面板或外部改文件都是即时生效的；``key_orders`` 允许后续给不同用户/Key
分发不同的顺序。

默认顺序与历史行为一致：模型 6004 链在跨出口回退之前。把
``realm_fallback`` 拖到 ``model_fallback`` 前面，表示模型额度打满时先按出口
链换出口，所有出口都打满后才换模型（每跳模型再走一遍出口链）。

除模型降级链与跨出口回退外，其余阶段（改写、硬门槛、账号轮询）顺序锁定，不允许拖动。
"""

LOCKED_STAGES = ("alias", "unified", "hard_gate", "pinned", "restriction", "credit", "account")
ADJUSTABLE_STAGES = ("model_fallback", "realm_fallback")
DEFAULT_ORDER = LOCKED_STAGES + ADJUSTABLE_STAGES

MAX_KEY_ORDERS = 256

#: 阶段说明（面板与预览共用）。locked=True 的阶段在 UI 上灰显、不可拖动。
STAGE_META = (
    {
        "id": "alias",
        "label": "客户端模型别名",
        "hint": "model_aliases 表把客户端传入的模型名改写成真实模型 id。",
        "locked": True,
        "anchor": "setModelAliases",
    },
    {
        "id": "unified",
        "label": "统一模型表（出口感知）",
        "hint": "unified_models 把对外模型名解析成当前出口的真实 id。",
        "locked": True,
        "anchor": "setUnifiedModels",
    },
    {
        "id": "hard_gate",
        "label": "硬门槛（封禁 / Key 白名单 / 显式出口）",
        "hint": "被封禁的模型、Key 不允许的模型、Key 或请求显式绑定的出口，在这里直接拒绝或锁定。",
        "locked": True,
        "anchor": "",
    },
    {
        "id": "pinned",
        "label": "固定账号",
        "hint": "请求路径带 /u/<ref>/ 时只能走该账号，不参与轮询与出口回退。",
        "locked": True,
        "anchor": "",
    },
    {
        "id": "restriction",
        "label": "风控连坐暂停",
        "hint": "同一出口刚被上游 403/11140 封禁时整池暂停派发（restriction_hold_seconds）。",
        "locked": True,
        "anchor": "setRestrictionHoldSeconds",
    },
    {
        "id": "credit",
        "label": "积分保护",
        "hint": "积分低于保护阈值的账号跳过派发（credit_guard）。",
        "locked": True,
        "anchor": "creditGuard",
    },
    {
        "id": "account",
        "label": "账号轮询（权重 / 临期 / 剩余 / 会话亲和）",
        "hint": "按可用账号池派发：单账号重试、换号重试以及各类权重排序。",
        "locked": True,
        "anchor": "",
    },
    {
        "id": "model_fallback",
        "label": "模型 6004 逐级降级链",
        "hint": "同一出口内模型额度打满（code 6004 / 整池模型冷却）时，按模型链换模型，最多 3 跳。",
        "locked": False,
        "anchor": "setModelFallbackChains",
    },
    {
        "id": "realm_fallback",
        "label": "跨出口回退与互备",
        "hint": "当前出口整池限流 / 无可用账号时，按出口互备链换出口，并用统一模型表翻译模型名。",
        "locked": False,
        "anchor": "setRealmFallbackChain",
    },
)

_META_BY_ID = {item["id"]: item for item in STAGE_META}


def stage_meta(stage_id):
    return dict(_META_BY_ID.get(str(stage_id or ""), {}))


def normalize_order(raw):
    """Validate an order list and return a canonical tuple.

    ``None``/empty input means the default order. Anything else must be a
    permutation of DEFAULT_ORDER whose locked prefix stays in canonical order
    and sits before the adjustable stages.
    """
    if raw is None:
        return tuple(DEFAULT_ORDER)
    if isinstance(raw, str):
        raw = [part for part in raw.replace("，", ",").split(",")]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("routing.order must be a list of stage ids")
    cleaned = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("routing.order entries must be non-empty strings")
        cleaned.append(item.strip().lower())
    if not cleaned:
        return tuple(DEFAULT_ORDER)
    if len(cleaned) != len(set(cleaned)):
        raise ValueError("routing.order must not contain duplicate stages")
    unknown = [name for name in cleaned if name not in _META_BY_ID]
    if unknown:
        raise ValueError("routing.order contains unknown stage(s): %s"
                         % ", ".join(sorted(unknown)))
    missing = [name for name in DEFAULT_ORDER if name not in cleaned]
    if missing:
        raise ValueError("routing.order is missing stage(s): %s"
                         % ", ".join(missing))
    if len(cleaned) != len(DEFAULT_ORDER):
        raise ValueError("routing.order must list every stage exactly once")
    if tuple(cleaned[:len(LOCKED_STAGES)]) != LOCKED_STAGES:
        raise ValueError("routing.order must keep the locked stages first, in order: %s"
                         % ", ".join(LOCKED_STAGES))
    return tuple(cleaned)


def normalize_key_orders(raw):
    """Normalize the optional per-key override map ``{key_id: order}``."""
    if not isinstance(raw, dict):
        raise ValueError("routing.key_orders must be an object mapping key id -> order list")
    out = {}
    for key_id, order in raw.items():
        if not isinstance(key_id, str) or not key_id.strip():
            raise ValueError("routing.key_orders keys must be non-empty strings")
        if key_id.strip() in out:
            raise ValueError("routing.key_orders has duplicate key id '%s'" % key_id.strip())
        if order is None or (isinstance(order, (list, tuple, str)) and not order):
            # An empty list removes the override.
            continue
        out[key_id.strip()] = list(normalize_order(order))
        if len(out) >= MAX_KEY_ORDERS:
            raise ValueError("routing.key_orders cannot hold more than %d entries"
                             % MAX_KEY_ORDERS)
    return out


def default_config():
    return {"order": list(DEFAULT_ORDER), "key_orders": {}}


def order_for(config, key_id=None):
    """Pick the order for one request from a normalized routing config."""
    if not isinstance(config, dict):
        return tuple(DEFAULT_ORDER)
    key_orders = config.get("key_orders")
    if key_id and isinstance(key_orders, dict):
        override = key_orders.get(str(key_id))
        if override:
            try:
                return normalize_order(override)
            except ValueError:
                pass
    try:
        return normalize_order(config.get("order"))
    except ValueError:
        return tuple(DEFAULT_ORDER)


def realm_before_model(order):
    """True when cross-realm fallback runs before the 6004 model chain."""
    seq = list(order or DEFAULT_ORDER)
    try:
        return seq.index("realm_fallback") < seq.index("model_fallback")
    except ValueError:
        return False


def stages_view(config, key_id=None):
    """Return ordered stage rows for the panel."""
    order = order_for(config, key_id)
    rows = []
    for position, stage_id in enumerate(order):
        meta = stage_meta(stage_id)
        meta["position"] = position
        meta["id"] = stage_id
        rows.append(meta)
    return rows


def parse_settings_routing(raw):
    """Best-effort read of a raw settings ``routing`` object (never raises)."""
    config = default_config()
    if not isinstance(raw, dict):
        return config
    try:
        config["order"] = list(normalize_order(raw.get("order")))
    except ValueError:
        config["order"] = list(DEFAULT_ORDER)
    try:
        config["key_orders"] = normalize_key_orders(raw.get("key_orders") or {})
    except ValueError:
        config["key_orders"] = {}
    return config


def validate_patch(raw):
    """Validate a ``routing`` patch for /settings/save and return the clean patch."""
    if not isinstance(raw, dict):
        raise ValueError("routing must be an object")
    patch = {}
    if "order" in raw:
        patch["order"] = list(normalize_order(raw.get("order")))
    if "key_orders" in raw:
        patch["key_orders"] = normalize_key_orders(raw.get("key_orders"))
    unknown = [key for key in raw if key not in ("order", "key_orders")]
    if unknown:
        raise ValueError("routing has unknown field(s): %s" % ", ".join(sorted(unknown)))
    return patch


def diagnose(raw):
    """Return ``{valid, issues}`` for a raw settings ``routing`` object.

    ``parse_settings_routing`` is best-effort and never raises; the panel uses
    this to tell the operator that a hand-edited / stale config was ignored
    instead of silently falling back to the default order.
    """
    if raw is None:
        return {"valid": True, "issues": []}
    if not isinstance(raw, dict):
        return {"valid": False, "issues": ["routing 不是对象，已回退默认顺序"]}
    issues = []
    try:
        normalize_order(raw.get("order"))
    except ValueError as exc:
        issues.append(str(exc))
    try:
        normalize_key_orders(raw.get("key_orders") or {})
    except ValueError as exc:
        issues.append(str(exc))
    unknown = [key for key in raw if key not in ("order", "key_orders")]
    if unknown:
        issues.append("未知字段: %s" % ", ".join(sorted(unknown)))
    return {"valid": not issues, "issues": issues}
