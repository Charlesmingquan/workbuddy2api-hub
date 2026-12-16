"""Usage snapshots, pricing inputs and row memoization. See wb_proxy for runtime composition."""

import copy
import hashlib
import json
import os
import threading
import time
import wb_accounts
import wb_ledger
import wb_pricing
import wb_settings
import wb_stats_alias
import wb_usage_io


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # Incremental all-time aggregates
    #
    # The dashboard's all-time panels used to re-read the whole usage.jsonl on
    # every cache miss, and the log grows by thousands of rows a day. Those totals
    # only change when a row is appended, so each aggregate keeps the byte offset
    # it has already folded and a refresh reads just the rows past it - the shape
    # daily_usage_stats() already uses for today's counters, truncation guard
    # included. A windowed query still walks the file, but the pre-filter above
    # drops out-of-window lines before the parse, so it pays only for the rows it
    # keeps.
    #
    # A carried-over total is only valid while everything the fold read is
    # unchanged, so a state also carries a fingerprint of its other inputs: the
    # price tables (a new policy can re-price a row that has no reference of its
    # own) and the realm a row without a realm field is attributed to. When one of
    # those moves, the fold starts over - an offset alone would happily keep
    # yesterday's prices forever.
    #
    # One state per realm and per aggregate: each holds a few models and a few
    # accounts, so keeping one around costs nothing next to the scan it replaces.
    # ---------------------------------------------------------------------------

    # What wb_pricing hands back while its file is missing. Without these, every
    # call would get a fresh empty dict, the identity test below would never
    # match, and a deployment with no price files would rescan on every refresh.
    app._EMPTY_POLICIES = {}
    app._EMPTY_TIMELINE = []
    # How many bytes of the already-counted prefix are read back on every
    # refresh to prove that prefix still holds the same bytes. Long enough
    # that a rewrite cannot match it by accident, short enough to cost
    # nothing on the poll path.
    app._TAIL_SIGNATURE = 64
    # ---------------------------------------------------------------------------
    # 「用到的价」状态指纹（T15）：状态指纹收窄成折叠行真正用到的价
    #
    # 价表内容一变（哪怕只是新增一个无关模型的价格），带价格指纹的 5 条状态
    # （snapshot×3 + analytics×2）此前全部判废、各重折 12-15s；但已折行的成本
    # 在设计上就是历史价——带 cost_policy 的行按不可变策略计价，无引用老行由
    # 时间线解析（见 _fold_usage_snapshot 的注释："a later price change cannot
    # rewrite yesterday's totals"）——所以绝大多数重折是白付。
    #
    # 这里把状态指纹从「(policies, timeline, pricing_doc) 三张表的对象身份」收窄
    # 成一份记录（state["pricing"]，checkpoint 的 "pricing" 字段，schema 5）：
    #   * refs           折叠解析出来的每个 pid 的策略内容摘要（_object_digest 按
    #                    对象身份记忆，热路径 O(1)）；pid 当时查不到记 None（=该
    #                    pid 必须继续缺席，出现即作废）。
    #   * timeline       时间线依赖的投影摘要（没有依赖时 None）。
    #   * timeline_at    无引用且成本非零的行的 at 上界。
    #   * timeline_models 上述行的模型集合。
    #   * unresolved     上述行里整条时间线都没提到的模型（解析扫过全部行）。
    #   * backfilled     上述行里出现过回填解析（解析扫过全部行）。
    #   * builtin        用到内置快照时，内置价目表文档的内容摘要。
    #
    # 判定侧 _pricing_used_unchanged() 从当前价表重算同一份记录并逐项比对，不等
    # 就判废重折；相等的部分保证「重折会给出同样的数」。
    #
    # 不动的东西：_row_cost / _row_cost_remember（行级记忆代次仍用整表判定）、
    # series（不算价）、任何聚合口径与窗口路径。
    # ---------------------------------------------------------------------------

    # 记录里的固定字段（进程内构造与 checkpoint 采纳都按这一组校验）。
    app._PRICED_FIELDS = ("refs", "timeline", "timeline_at", "timeline_models",
                      "unresolved", "backfilled", "builtin")
    # 时间线投影摘要的记忆：值是一个元组 (时间线对象, 参数键, 摘要)，一次 get 拿全
    # （与 _object_digest 的记忆同一个写法）——两个状态锁下的线程同时算也不会读到
    # 拼起来的值；元组里握着时间线对象，身份不会被回收复用。
    app._pricing_timeline_memo = {}
    app._realm_disk_cache = {"key": None, "map": None}
    app._realm_disk_lock = threading.Lock()
    app._usage_scan_local = threading.local()
    # ---------------------------------------------------------------------------
    # 行级结果记忆：把「同一行算出来的东西」跨视图复用
    #
    # 一次冷启动里同一份日志被三个视图各扫一遍（snapshot / analytics / series），
    # 每一行都要重新算一次本地日键（_local_day_key，strftime 真机 43.4µs/行），
    # snapshot 与 analytics 还要各算一次 cost_for_row（真机 72.4µs/行）。这两样都是
    # 行的纯函数——日键只看 at（进程内时区固定），定价只看行的定价字段加价表本身
    # ——所以第二个视图不必再算：记下结果，直接取。
    #
    # 记的是结果，不是状态：五个聚合仍各持各的折叠状态（D1/D2/D3 不受影响），这里
    # 没有任何一份聚合能被另一个视图借走，只有「这行折进哪天」和「这行值多少钱」
    # 两个标量。位置/指纹校验、realm 归属、日桶语义都照旧。
    #
    # 键不能是行对象 id()：三次扫描各自 json.loads 出各自的行对象，旧对象释放后 id
    # 会被复用，按 id 记忆会静默拿到别的行的值。日键按 at 记（纯函数，跨扫描安全）；
    # 定价按它真正读的那几个字段记（model / cost_policy / at / 三个 token 数），外加
    # 价表代次——代次就是扫描开头取到的那份 _pricing_inputs() 元组，价表换代时元组
    # 里的对象不再是同一个，旧条目自然不命中（判定与 _pricing_unchanged 同一条规则）。
    # 同一代次内的价表内容按定义不变，所以命中值必然等于现算值。
    #
    # 两张表都必须有界（路由器上不能拿内存换速度换到失控）：上限按条目数，满了以后
    # 只收「不比表里最旧那条更旧」的行。扫描总是从头往尾走，表里留住的因此是最近的
    # 一批行，第二个视图走到尾部照样命中，被拒的只是已经过去的头段。单条体积实测
    # 日键 60B、定价 402B（键里留着行的模型名/时间戳/三个 token 数），所以两张表的
    # 上限分开给，都可用环境变量调（WB_ROW_MEMO_MAX / WB_ROW_COST_MEMO_MAX，
    # 0 = 关掉这张表）。
    #
    # 不落盘：扫描期的临时记忆，重启后重算一遍即可（清单 §1.5）。
    # ---------------------------------------------------------------------------

    # 条目上限（条数，不是字节）。默认按「典型日志装得下大半、内存留在个位数 MB」
    # 给：日键表 6.4 万条（≤3.8MB）；定价表 16384 条（≤6.3MB）。日志更大、内存又
    # 宽裕的部署可以把 _ROW_COST_MEMO_MAX 调到行数以上，拿满跨视图复用（路由器上
    # 整份日志约 4 万行，满覆盖约 15MB）；内存紧的调到 0 就是关掉那张表。
    #
    # 两个值在导入时从环境变量读一次（WB_ROW_MEMO_MAX / WB_ROW_COST_MEMO_MAX，
    # 0 = 关掉那张表）：这是给部署定上限的开关，不是逐次可切的现场开关——而
    # os.environ.get 走「键不存在」那条路要 ~2µs，放在每行都走的插入路径上会把
    # 省下来的时间原样还回去。运行期要改直接改模块属性（测试就是这么做的）。
    app._ROW_MEMO_MAX = 65536
    app._ROW_COST_MEMO_MAX = 16384
    app._ROW_MEMO_MAX = app._row_memo_env_cap("WB_ROW_MEMO_MAX", app._ROW_MEMO_MAX)
    app._ROW_COST_MEMO_MAX = app._row_memo_env_cap("WB_ROW_COST_MEMO_MAX", app._ROW_COST_MEMO_MAX)
    app._row_day_memo = {}          # at -> "YYYY-MM-DD"
    app._row_cost_memo = {}         # (model, cost_policy, at, pt, ct, comp) -> (价表代次, 定价结果)
    app._row_cost_gen = None        # 定价表当前代次（_pricing_inputs() 的元组）
    app._row_memo_tz = app.time.tzname  # 日键表绑在哪个时区上（见 _row_memo_tz_changed）
    app._usage_snap_state = {}
    app._usage_snap_state_lock = threading.Lock()


def _usage_snapshot_scope(realm, range, since, until, stats=None):
    """(过滤用的 realm, since, until, 缓存键) —— usage_snapshot() 与它的 ETag 共用。

    同 _perf_stats_scope()：键只允许有一个来源，否则 ETag 可能指向另一条缓存。
    """
    r = app.realm_scope(realm, app.CURRENT_REALM)
    lo, hi = app.range_window(range, since, until)
    # Bounds, not a today/all flag: this week and this month overlap, so a
    # flag would let one window serve the other's totals from the cache.
    key = "%s|%s|%s|%s" % (r or "all",
                           lo if lo is not None else "", hi if hi is not None else "",
                           (stats or app._stats_settings())["key"])
    return r, lo, hi, key


def usage_snapshot(realm=None, ttl=None, range=None, since=None, until=None):
    """Cached wrapper: the dashboard polls this every few seconds.

    The rebuild happens while holding the lock on purpose. Releasing it first
    let every concurrent caller run its own full scan of the JSONL when the
    entry expired, so a single dashboard refresh could trigger several scans
    of the same file.
    """
    ttl = app._STATS_TTL if ttl is None else ttl
    stats = app._stats_settings()
    r, lo, hi, key = app._usage_snapshot_scope(realm, range, since, until, stats)
    now = time.time()
    with app._snap_lock:
        hit = app._snap_cache.get(key)
        if hit is not None and (now - hit[0]) < ttl:
            return hit[1]
        data = app._usage_snapshot_uncached(r, since=lo, until=hi, stats=stats)
        # Cap distinct custom time ranges even when the source never changes.
        app._snap_cache.pop(key, None)
        while len(app._snap_cache) >= 16:
            app._snap_cache.pop(next(iter(app._snap_cache)))
        app._snap_cache[key] = (time.time(), data)
    return data


def usage_snapshot_etag(realm=None, range=None, since=None, until=None):
    """usage_snapshot() 当前缓存条目的 ETag；条目不存在时返回 None。

    配对调用（取数前后各一次、一致才发）由 _json_cached() 负责，理由见那里。
    """
    _r, _lo, _hi, key = app._usage_snapshot_scope(realm, range, since, until)
    with app._snap_lock:
        hit = app._snap_cache.get(key)
    if hit is None:
        return None
    return app._cache_etag("usage", key, hit[0])


def _fold_cost(bucket, cost, model, missing_count=1):
    """Fold one row's estimated cost into a stats bucket.

    Unpriced models land in cost_missing (id -> count) instead of quietly
    vanishing from the totals, so the panel can name what the price
    snapshot does not cover yet. A row the master switch left unpriced is not
    "missing a price" - the whole feature is off - so it is not listed there.
    """
    if cost["known"]:
        bucket["cost_cny"] = (bucket.get("cost_cny") or 0.0) + cost["cny"]
    elif not cost.get("disabled"):
        if missing_count <= 0:
            return
        missing = bucket.setdefault("cost_missing", {})
        mid = model or "unknown"
        missing[mid] = missing.get(mid, 0) + missing_count


def _open_usage_or_file(path=None, mode="rb", encoding=None):
    path = path or app.USAGE_LOG
    if path != app.USAGE_LOG:
        return wb_ledger.data_file(path, mode, encoding=encoding)
    if wb_ledger.store(path):
        return wb_usage_io.open_log(path, mode, encoding)
    if not wb_usage_io.has_archive(path):
        try:
            # Preserve the wb_proxy.open override for readers instrumenting the active log.
            opener = getattr(app, "open", open)
            handle = opener(path, mode, encoding=encoding) if encoding else opener(path, mode)
        except FileNotFoundError:
            if not wb_usage_io.has_archive(path):
                raise
        else:
            if not wb_usage_io.has_archive(path):
                return handle
            handle.close()
    return wb_usage_io.open_log(path, mode, encoding)


def _usage_log_key(path=None):
    """(size, device, inode) of the usage log, or a zero key when it is gone.

    One stat answers both questions an incremental fold has to ask. The size
    says whether the bytes the cached offset counted are still there: a
    shorter file was truncated, or replaced by a shorter one. The device and
    inode say whether it is still the same file at all - a log copied over in
    place keeps its inode and is caught by the size test, while one moved into
    position is a different file and a stale offset would point into the
    middle of unrelated rows.

    `path` defaults to the usage log; the remaining-usage fold keys its own
    event journal with the same rule.
    """
    try:
        if path is None or path == app.USAGE_LOG:
            return wb_usage_io.log_key(app.USAGE_LOG)
        info = wb_ledger.stat(path)
        return (info.st_size, info.st_dev, info.st_ino)
    except OSError:
        return (0, 0, 0)


def _log_offset_holds(previous, current, offset):
    """True when `offset` still sits inside the file `previous` described.

    False means the cached fold counted bytes that are gone or belong to a
    different file now, so it has to start over.
    """
    return (previous is not None
            and previous[1] == current[1] and previous[2] == current[2]
            and current[0] >= offset)


def _log_tail_signature(offset, path=None):
    """The last bytes before `offset`, or None when they cannot be read.

    An incremental fold assumes the bytes it has already counted are still
    there. Size and inode catch a log that was replaced or cut short, but
    not one that was emptied in place and has since grown past the old
    offset: same file, only longer, which is what truncating the log - or
    a log rotation with copytruncate - leaves behind. Reading the seam back
    is what tells those apart, because an append leaves it alone and a
    rewrite does not.
    """
    if offset <= 0:
        return b""
    try:
        with app._open_usage_or_file(path) as fh:
            start = max(0, offset - app._TAIL_SIGNATURE)
            fh.seek(start)
            return fh.read(offset - start)
    except OSError:
        return None


def _log_resume_ok(state, log_key, path=None):
    """True when the cached offset still sits on the log's current prefix.

    False means the fold cannot be carried over: the file shrank, it is a
    different file, or the bytes it counted were rewritten under it.
    """
    if not app._log_offset_holds(state["key"], log_key, state["offset"]):
        return False
    return app._log_tail_signature(state["offset"], path) == state["tail"]


def _pricing_inputs(pricing_on=None, stats=None):
    """Capture every per-scan pricing/settings input once, including its signature."""
    try:
        stats = app._stats_settings() if stats is None else stats
        enabled = stats["pricing_on"] if pricing_on is None else bool(pricing_on)
        aliases = stats["aliases"]
        estimate = bool(enabled and stats["estimate"])
        key = stats["key"]
        if enabled != stats["pricing_on"]:
            raw = json.dumps({"aliases": aliases, "pricing": enabled,
                              "estimate": estimate}, sort_keys=True,
                             separators=(",", ":"))
            key = hashlib.sha256(raw.encode("ascii")).hexdigest()
        if not enabled:
            return (False, None, None, None, aliases, False, key)
        policies = wb_pricing.load_policies() or app._EMPTY_POLICIES
        timeline = wb_pricing.load_timeline() or app._EMPTY_TIMELINE
        doc = wb_pricing.load_pricing()
        if estimate:
            # Opt-in only: CodeArts sentinel rows dynamically consult these
            # tables, so persisted folds must prove the same content survived.
            digest = "|".join(app._object_digest(value) or "-"
                              for value in (policies, timeline, doc))
            key = hashlib.sha256((key + "|" + digest).encode("ascii")).hexdigest()
        return (True, policies, timeline, doc, aliases, estimate, key)
    except Exception as exc:
        app.log("pricing inputs unreadable: %s" % exc)
        return None


def _pricing_unchanged(previous, current):
    """True only when both scans captured the same tables and settings."""
    if previous is None or current is None:
        return False
    return (previous[0] == current[0] and previous[1] is current[1]
            and previous[2] is current[2] and previous[3] is current[3]
            and app._pricing_stats_key(previous) == app._pricing_stats_key(current))


def _pricing_record_new():
    """一份空的状态指纹记录（见上面一节；字段固定、可 JSON 往返）。"""
    return {"refs": {}, "timeline": None, "timeline_at": None,
            "timeline_models": [], "unresolved": [], "backfilled": False,
            "builtin": None}


def _pricing_record_ok(record):
    """状态指纹记录的形状；不合格的记录按「价表变了」处理（判废重折）。"""
    if not isinstance(record, dict):
        return False
    for field in app._PRICED_FIELDS:
        if field not in record:
            return False
    refs = record["refs"]
    if not isinstance(refs, dict):
        return False
    for pid, digest in refs.items():
        if not isinstance(pid, str) or not (digest is None
                                            or isinstance(digest, str)):
            return False
    for field in ("timeline", "builtin"):
        value = record[field]
        if not (value is None or isinstance(value, str)):
            return False
    at = record["timeline_at"]
    if not (at is None or app._usage_cache_number(at)):
        return False
    for field in ("timeline_models", "unresolved"):
        value = record[field]
        if not isinstance(value, list) or not all(isinstance(v, str)
                                                  for v in value):
            return False
    return isinstance(record["backfilled"], bool)


def _copy_pricing_record(record):
    """记录的深拷贝：落盘在状态锁外序列化，记录必须和活状态脱钩。"""
    if record is None:
        return None
    copy = dict(record)
    copy["refs"] = dict(record.get("refs") or {})
    copy["timeline_models"] = list(record.get("timeline_models") or ())
    copy["unresolved"] = list(record.get("unresolved") or ())
    return copy


def _timeline_at_value(value):
    """一个 at 值按数字比（坏值按 0，与折叠里的 `at or 0` 同口径）。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _timeline_row_at(row):
    """时间线一行的 at。"""
    return app._timeline_at_value(row.get("at"))


def _pricing_timeline_digest(timeline, record):
    """记录里时间线依赖的投影摘要（折叠侧收尾与判定侧共用一份定义）。

    投影 = [[行 at, 该行里 timeline_models 的 {model: pid} 子字典], ...]，
    摘要 = 排序 JSON + sha1：

      * backfilled 为真（有行靠回填解析）：整条时间线——那批行的解析扫过全部
        行，任何追加都可能改变结果（保守）；
      * 否则：at <= timeline_at 的行，外加最早那一行（二分夹逼 index=0 时会读
        它）；每行只取 timeline_models 里的子字典，无关模型的价变动不进依赖
        ——这正是 T15 要收掉的重折。行本身（连 at）都要进投影：at 的增减会
        挪动二分的结果；
      * unresolved（整条时间线都没提到过的模型）：整条时间线里「提到它的行」
        ——那批行的解析扫过全部行，之后任何时刻补一行都会改变结果。

    timeline_models 为空（没有无引用非零成本的行）时没有依赖，返回 None。
    按（时间线对象, 记录参数）记忆：一次刷新里 5 条状态共用同一份时间线，
    记录没变时只算一次。
    """
    models = record.get("timeline_models") or ()
    if not models:
        return None
    key = (record.get("timeline_at"), tuple(models),
           tuple(record.get("unresolved") or ()),
           bool(record.get("backfilled")))
    hit = app._pricing_timeline_memo.get(id(timeline))
    if hit is not None and hit[0] is timeline and hit[1] == key:
        return hit[2]
    wanted = set(models)
    rows = list(timeline or ())
    parts = []
    if key[3]:
        scope = rows
    else:
        bound = app._timeline_at_value(record.get("timeline_at"))
        scope = [row for row in rows if app._timeline_row_at(row) <= bound]
        if rows and not scope:
            scope = rows[:1]
    parts.append([[app._timeline_row_at(row),
                   {m: pid for m, pid in (row.get("policies") or {}).items()
                    if m in wanted}]
                  for row in scope])
    for model in sorted(record.get("unresolved") or ()):
        parts.append([[app._timeline_row_at(row), (row.get("policies") or {})[model]]
                      for row in rows
                      if model in (row.get("policies") or {})])
    try:
        payload = json.dumps(parts, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
    except Exception:
        return None
    digest = hashlib.sha1(payload).hexdigest()
    if len(app._pricing_timeline_memo) > 8:
        # 正常进程里时间线只在价格变化时换代；这里只是给长期运行兜底
        # （与 _object_digest 的记忆同一条规则）。
        app._pricing_timeline_memo.clear()
    app._pricing_timeline_memo[id(timeline)] = (timeline, key, digest)
    return digest


def _priced_note(priced, row, cost, pricing):
    """把一行「用到的价」记进状态指纹记录（折叠侧；见上面一节）。

    refs 收下解析出来的 pid 的内容摘要（显式引用 + 时间线解析）；无显式引用
    且成本非零的行另记时间线依赖。总开关关掉（cost 带 disabled）或价表读不
    出来（pricing 为 None）时不记——前者折叠没读任何价、后者记不完整，两种
    都由判定侧按「记录对不上」兜底作废。

    热路径开销：每行几次 dict 查找 + 按对象身份记忆的摘要（第一次之后 O(1)），
    只有无引用非零成本的行（旧前缀，一次性折过）才会碰列表；那批行里落到
    内置快照的（模型从未进过时间线）再问一次 policy_ref_at 把依赖记准。
    """
    if priced is None or pricing is None or not cost:
        return
    if cost.get("disabled"):
        return
    source = cost.get("source")
    if source and source != "builtin":
        if source not in priced["refs"]:
            # 一次扫描里价表不变，同一个 pid 的摘要只算一次：命中记忆之后
            # 这一步就只剩一次成员检查（真机 4.7 万行里只有几个不同 pid）。
            policy = (pricing[1] or {}).get(source)
            priced["refs"][source] = (app._object_digest(policy)
                                      if policy is not None else None)
    else:
        # 内置快照：文档摘要一变，这些行的价就变（同一份文档只算一次摘要）。
        doc = pricing[3]
        if doc is not None and priced["builtin"] is None:
            priced["builtin"] = app._object_digest(doc)
    pid = row.get("cost_policy")
    if pid:
        # 显式引用：价由 refs 看住，与时间线无关；引用的策略当前查不到时
        # 按「不存在」记，它一旦出现（内容当然也就变了）必须作废重折。
        if pid not in priced["refs"]:
            priced["refs"][pid] = None
        return
    if not cost.get("known") or not cost.get("cny"):
        return                       # 零成本：数值上不依赖价表（refs 已记）
    at = row.get("at") or 0
    bound = priced["timeline_at"]
    if bound is None or at > bound:
        priced["timeline_at"] = at
    model = row.get("model")
    if model is not None and model not in priced["timeline_models"]:
        priced["timeline_models"].append(model)
        priced["timeline_models"].sort()
    backfilled = bool(cost.get("backfilled"))
    if source == "builtin":
        # 解析结果没进 cost（pid 为空、或它的策略查不到，两条都落到内置快照）：
        # 再问一次时间线，把「解析出没出 pid / 是不是回填」记准。
        resolved, scan_backfilled = wb_pricing.policy_ref_at(at, model, timeline=pricing[2])
        if resolved is None:
            # 整条时间线都没提到这个模型：解析扫过全部行，之后任何时刻补一
            # 行都会改变结果，所以它按「整条时间线里提到它的行」记账。
            if model is not None and model not in priced["unresolved"]:
                priced["unresolved"].append(model)
                priced["unresolved"].sort()
        else:
            backfilled = backfilled or bool(scan_backfilled)
            if resolved not in priced["refs"]:
                priced["refs"][resolved] = None
    if backfilled:
        priced["backfilled"] = True


def _pricing_record_close(priced, pricing):
    """一次成功的折叠收尾：把时间线投影摘要刷成当前参数下的值。

    记录在折叠过程中增量更新（新行进来只加不改），摘要必须跟着参数走——
    下一次判定拿它跟「当前时间线按同一组参数算出来的投影」比。按时间线对象
    与参数记忆，参数没动时这里只是一次查表。
    """
    if priced is None or pricing is None:
        return
    priced["timeline"] = app._pricing_timeline_digest(pricing[2], priced)


def _pricing_used_unchanged(record, pricing):
    """折叠行真正用到的价，与当前价表一致？（T15 的状态判废判定）

    只读记录与当前价表、不碰日志：refs 逐个 pid 比对内容摘要（查不到 = 变化；
    折叠时查不到的 pid 出现也是变化），时间线依赖重算同一份投影摘要，builtin
    比对文档摘要。任何一项对不上就返回 False（状态作废、重折）。

    pricing 为 None（价表读不出来）时不能确认，一律 False；总开关关着时折叠
    没读任何价，只有「折叠时也没用价」（record 为 None）才算一致。
    """
    if pricing is None:
        return False
    if not pricing[0]:
        return record is None
    if not app._pricing_record_ok(record):
        return False
    policies = pricing[1]
    for pid, digest in record["refs"].items():
        policy = policies.get(pid) if policies else None
        current = app._object_digest(policy) if policy is not None else None
        if current != digest:
            return False
    if record["timeline"] != app._pricing_timeline_digest(pricing[2], record):
        return False
    if record["builtin"] is not None:
        if app._object_digest(pricing[3]) != record["builtin"]:
            return False
    return True


def _realm_inputs():
    """What row_realm() consults for a row that carries no realm field.

    Rows written before the field existed - an error row with no account - are
    attributed to the account that served them, or to the model's home realm.
    Importing or dropping an account can therefore move such a row from one
    exit to the other, and a cached aggregate must not outlive that.

    这两样（当前出口 + uid→realm 归属）从**磁盘**同步读，而不是从活账号池的
    内存映射读。池是启动时从同一份磁盘加载的快照，但「它什么时候加载完」会让
    同一个进程在不同时刻算出不同的指纹：重启后第一刻的进程算出的是启动期那
    一份，于是刚写下的 checkpoint 反而被判无效——而那正是它存在的意义（重启
    后免冷扫）。从磁盘读，任何时刻、任何进程算出来都一样。

    池仍然要查，但只作为「这次折叠能不能被冷进程复现」的判据（见
    _realm_fold_reproducible），不再进指纹的值。
    """
    disk = app._account_realm_map()
    if disk is None:
        return None
    return (app.CURRENT_REALM, disk)


def _account_files_key(directory):
    """账号目录的便宜指纹：文件名 + (size, mtime)；读不到返回 None。"""
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json"))
    except OSError:
        return None
    entries = []
    for name in names:
        try:
            info = os.stat(os.path.join(directory, name))
        except OSError:
            return None
        entries.append((name, info.st_size, info.st_mtime_ns))
    return (directory, tuple(entries))


def _account_realm_map(directory=None):
    """账号文件里的 uid→realm 映射（排序后的元组）；读不到返回 None。

    用账号池自己的加载器推导，而不是在这里复制一份 uid/realm 解析逻辑：复制
    出来的那份迟早会和 Account 里的逻辑漂移，而漂移意味着指纹描述的东西和
    折叠读的东西不再是同一个。整份读一次的开销由缓存键挡着——目录下每个
    *.json 的名字/size/mtime 都没变就直接用上次的结果。
    """
    directory = app.ACCOUNTS_DIR if directory is None else directory
    key = app._account_files_key(directory)
    if key is None:
        return None
    with app._realm_disk_lock:
        cached = app._realm_disk_cache
        if cached["key"] == key:
            return cached["map"]
    try:
        pool = wb_accounts.AccountPool(directory, log=None)
        pool.load()
        value = tuple(sorted((a.uid, a.realm) for a in pool.accounts if a.uid))
    except Exception as exc:
        app.log("account realm map unreadable: %s" % exc)
        return None
    with app._realm_disk_lock:
        app._realm_disk_cache.update({"key": key, "map": value})
    return value


def _realm_fold_reproducible(disk):
    """这次折叠用的归属，冷启动的进程能不能按同一份磁盘原样复现。

    折叠读的是活账号池，指纹读的是磁盘。两者一致（正常情况：池就是启动时从
    这份磁盘加载的）时没有疑问；磁盘被改过、池还没重载时两者会短暂不一致，
    那种折叠写下的 checkpoint 会被冷进程按新归属当成有效，所以不写。池整个
    不存在时折叠根本不查账号映射——只有磁盘上也没有账号，两边才一致。
    """
    if app.POOL is None:
        return not disk
    try:
        pool = tuple(sorted((a.uid, a.realm) for a in app.POOL.accounts))
    except Exception as exc:
        app.log("realm inputs unreadable: %s" % exc)
        return False
    return pool == disk


def _scan_usage_from(offset, fold, stop_at=None, skip=None, skip_raw=None, path=None,
                     bounds=None, skip_pruned=False):
    is_usage = path is None or path == app.USAGE_LOG
    batch = getattr(app._usage_scan_local, "batch", None) if is_usage else None
    if (is_usage and offset == 0 and not skip_pruned
            and not (batch is not None and batch[0] == 0)):
        lo_bound = bounds[0] if bounds is not None else None
        hi_bound = bounds[1] if bounds is not None else None
        for prow in wb_usage_io.iter_pruned_rows(app.USAGE_LOG):
            at_max = prow.get("at") or 0
            at_min = prow.get("_agg_at_min")
            if at_min is None:
                at_min = at_max
            if lo_bound is not None and at_max < lo_bound:
                continue
            if hi_bound is not None and at_min > hi_bound:
                continue
            try:
                fold(prow)
            except Exception as exc:
                return 0, exc
    if batch is not None:
        ceiling, parsed, boundaries = batch
        stop_at = ceiling if stop_at is None else min(ceiling, stop_at)
        if skip is None and skip_raw is None and bounds is None and offset < stop_at:
            if stop_at - offset > app._BOARD_SCAN_BYTES:
                key = offset, stop_at
                if key not in boundaries:
                    boundaries[key] = wb_usage_io.scan_boundary(
                        app.USAGE_LOG, offset, stop_at, app._BOARD_SCAN_BYTES)
                stop_at = boundaries[key]
            key = offset, stop_at
            if key not in parsed:
                rows = []
                end, error = app._read_usage_rows(offset, None, stop_at, capture=rows)
                parsed[key] = rows, end, error
            rows, end, error = parsed[key]
            for row_end, row in rows:
                try:
                    fold(row)
                except Exception as exc:
                    return row_end, exc
            return end, error
    if is_usage and bounds is not None and wb_usage_io.has_archive(app.USAGE_LOG):
        end = offset
        span = None
        for begin, finish in wb_usage_io.iter_blocks(
                app.USAGE_LOG, *bounds, offset=offset, stop_at=stop_at):
            if finish <= offset:
                continue
            begin = max(offset, begin)
            if stop_at is not None:
                if begin >= stop_at:
                    break
                finish = min(stop_at, finish)
            if span is not None and span[1] == begin:
                span = span[0], finish
                continue
            if span is not None:
                end, error = app._read_usage_rows(span[0], fold, span[1], skip, skip_raw)
                if error is not None:
                    return end, error
            span = begin, finish
        if span is not None:
            return app._read_usage_rows(span[0], fold, span[1], skip, skip_raw)
        return end, None
    return app._read_usage_rows(offset, fold, stop_at, skip, skip_raw, path)


def _read_usage_rows(offset, fold, stop_at=None, skip=None, skip_raw=None, path=None,
                     capture=None):
    """Fold every row past `offset` into `fold(row)`; returns (offset, error).

    The offset handed back is the end of the last row the pass got through.
    Rows are appended whole, so a line without its trailing newline is left
    for the next pass rather than half-parsed - the rule _scan_daily_usage()
    follows.

    `skip(line)` drops a line before the parse; the windowed readers pass
    _line_outside_window() here, so a line the range excludes costs a substring
    search instead of a json.loads. `skip_raw(raw)` is the same test on the
    undecoded line, run before the decode: the windowed readers pass
    _line_outside_window_bytes(), which only answers True for a line the text
    check above would drop as well, so a line it drops skips the decode too
    and no other line reads differently. Both are optional and either may be
    given alone.

    `stop_at` caps the read at the offset an all-time fold has already covered,
    so a windowed payload built on top of that fold describes exactly the same
    bytes as its all-time half.

    `path` defaults to the usage log; the remaining-usage fold folds its own
    event journal through the same pass rules.

    The log is read in binary and the offset advances by the length of each
    line: a tell() per line costs more than the parse it would be tracking,
    and an offset only has to be a byte count. Every line that reaches the
    text checks is decoded to text before it is looked at, which is the order
    the text-mode readers read in and the one the text-mode pre-filter
    expects; a line `skip_raw` drops never gets that far.

    `error` is the exception that stopped the read, or None. A row the fold
    cannot swallow ends the pass exactly where it used to - the readers have
    always kept what they had folded so far - and the caller reports it with
    its own label. The offset handed back with an error is the end of that
    row: the fold may have half applied it before it raised, so the caller
    starts its own fold over instead of resuming after it, while a windowed
    pass built on the state still sees the row - and stops there - so the
    two halves keep describing the same bytes.
    """
    if stop_at is not None and offset >= stop_at:
        return offset, None
    try:
        with app._open_usage_or_file(path) as fh:
            fh.seek(offset)
            while True:
                if stop_at is not None and offset >= stop_at:
                    break
                raw = fh.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    break
                end = offset + len(raw)
                if stop_at is not None and end > stop_at:
                    # The line straddles the covered bytes, so the all-time
                    # fold never saw it either: leave it out of this pass too.
                    break
                # The bytes-level pre-filter runs first: a line it can read
                # exactly and place outside the window never becomes text at
                # all. It only answers for lines the text filter below would
                # drop too (see _line_outside_window_bytes), so the rows this
                # pass folds are exactly the rows it folded before.
                if skip_raw is not None and skip_raw(raw):
                    offset = end
                    continue
                try:
                    # Decoded before anything else, exactly as the text-mode
                    # readers do: a line no reader can decode stops them where
                    # it stands, so it stops this pass too rather than letting
                    # it count rows the full scan never reached. Stripping the
                    # text (not the bytes) keeps the two agreeing on what
                    # counts as an empty line.
                    line = raw.decode("utf-8").strip()
                except UnicodeDecodeError as exc:
                    return end, exc
                if not line:
                    offset = end
                    continue
                if skip is not None and skip(line):
                    offset = end
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    offset = end
                    continue
                try:
                    if capture is None:
                        fold(row)
                    else:
                        capture.append((end, row))
                except Exception as exc:
                    return end, exc
                offset = end
    except FileNotFoundError:
        pass
    except Exception as exc:
        return offset, exc
    return offset, None


def _copy_usage_bucket(bucket):
    """Copy one by_model* bucket, its accounts dict included."""
    out = dict(bucket)
    out["accounts"] = dict(bucket["accounts"])
    return out


def _copy_usage_snapshot(snap):
    """A snapshot copy the caller may decorate and hand out.

    The fold is cached and shared, so what leaves this module is a copy - the
    same reason _daily_state_copy() exists for the daily counters. Only the
    three per-model views nest; every other value is a scalar.
    """
    out = dict(snap)
    out["cost_missing"] = dict(snap["cost_missing"])
    out["by_model"] = {m: app._copy_usage_bucket(b) for m, b in snap["by_model"].items()}
    out["by_model_realm"] = {m: {rr: app._copy_usage_bucket(b) for rr, b in realms.items()}
                             for m, realms in snap["by_model_realm"].items()}
    out["by_model_acct"] = {
        m: {rr: {acct: app._copy_usage_bucket(b) for acct, b in accts.items()}
            for rr, accts in realms.items()}
        for m, realms in snap["by_model_acct"].items()}
    return out


def _row_memo_env_cap(name, default):
    """导入时读一次上限；读不到或解析不出来就按默认。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return default


def _row_memo_at(value):
    """记忆表的「新旧」比较键：只有数字能比大小，别的（None / 坏行）一律按 0。

    比大小只决定「这条记不记」，不决定结果——比不动就不比，照记。
    """
    return value if isinstance(value, (int, float)) else 0


def _row_memo_tz_changed():
    """进程时区被 tzset() 换过 → 日键表整体作废（定价表不受影响）。

    日键是本地时区的函数，跨时区复用旧值会算错天。CPython 的 time.tzset()
    每次都会重建 time.tzname 这个元组对象，所以「对象换了」就是「时区换过」；
    没换时这里只是一次身份比较。生产里进程时区不会变，这一句就是白送的。
    """
    now = app.time.tzname
    if app._row_memo_tz is now:
        return False
    app._row_memo_tz = now
    app._row_day_memo.clear()
    return True


def _row_day_memo_clear():
    """无条件清空日键表。

    统计时区开关不经过 tzset（wb_time 用固定偏移），所以 time.tzname 不会变，
    _row_memo_tz_changed 会早退、表照样留着旧时区的日键。开关一动必须显式
    清一次，否则「今日用量」在切换后的一整轮里仍按旧日键归并。
    """
    app._row_day_memo.clear()


def _cost_entry(pricing, cost):
    """cost_for_row(details=False) 的返回值 -> 记忆条目（定长元组）。"""
    return (pricing, cost["known"], cost["cny"], cost.get("band"),
            cost.get("rates"), cost.get("source"), cost.get("source_at"),
            cost.get("backfilled"), bool(cost.get("disabled")))


def _cost_from_memo(entry):
    """记忆条目 -> 与 cost_for_row(details=False) 逐键同序的 dict。

    两条分支的形状与原函数一一对应：总开关关掉那一支不带 rates、多一个
    disabled；有价/没价那一支带 rates。键序照抄原函数的插入顺序，别处
    按字节对拍时看到的是一样的 dict。
    """
    cost = {"cny": entry[2], "known": entry[1], "band": entry[3]}
    if entry[8]:
        cost["source"] = "builtin"
        cost["source_at"] = None
        cost["backfilled"] = False
        cost["disabled"] = True
        return cost
    cost["rates"] = entry[4]
    cost["source"] = entry[5]
    cost["source_at"] = entry[6]
    cost["backfilled"] = entry[7]
    return cost


def _row_cost(row, pricing, pricing_on):
    """Price one row using the exact alias/estimate/tables captured by its scan."""
    if isinstance(row, dict) and row.get("_agg"):
        if not pricing_on:
            return {"cny": 0.0, "known": False, "band": None,
                    "source": "builtin", "source_at": None,
                    "backfilled": False, "disabled": True}
        return {"cny": float(row.get("_agg_cost_cny") or 0.0),
                "known": bool(row.get("_agg_cost_known")),
                "band": None, "rates": None,
                "source": "pruned_rollup", "source_at": None,
                "backfilled": False}
    estimate = app._pricing_estimate(pricing)
    if isinstance(row, dict) and row.get("cost_policy") == "raccoon:unpriced":
        estimate = bool(pricing_on and wb_settings.raccoon_pricing_estimate_enabled(
            app.ACCOUNTS_DIR))
    tables = pricing[:4] if pricing is not None else None
    if pricing is None or not row:
        return wb_pricing.cost_for_row(row, details=False, enabled=pricing_on,
                                       estimate=estimate, tables=tables)
    key = (row.get("model"), row.get("cost_policy"), row.get("at"),
           row.get("prompt_tokens"), row.get("cached_tokens"),
           row.get("completion_tokens"), estimate)
    memo = app._row_cost_memo
    try:
        entry = memo.get(key)
    except TypeError:
        return wb_pricing.cost_for_row(row, details=False, enabled=pricing_on,
                                       estimate=estimate, tables=tables)
    if entry is not None and app._pricing_unchanged(entry[0], pricing):
        return app._cost_from_memo(entry)
    cost = wb_pricing.cost_for_row(row, details=False, enabled=pricing_on,
                                   estimate=estimate, tables=tables)
    app._row_cost_remember(key, pricing, cost)
    return cost


def _row_cost_remember(key, pricing, cost):
    """把一行的定价结果记进有界表；价表换代时整表作废。

    换代只可能来自价表文件被改写（策略表/时间线/价目表任一新对象），发生时
    旧条目按定义全部失效，直接清掉，别让它们白占位置。判定用的是
    _pricing_unchanged——与状态指纹同一条规则，两处不会漂移。
    """
    memo = app._row_cost_memo
    if app._row_cost_gen is None or not app._pricing_unchanged(app._row_cost_gen, pricing):
        memo.clear()
        app._row_cost_gen = pricing
    cap = app._ROW_COST_MEMO_MAX
    if cap <= 0:
        return
    if len(memo) >= cap:
        oldest = next(iter(memo))
        if app._row_memo_at(key[2]) < app._row_memo_at(oldest[2]):
            # 比表里最旧的还旧：记了也会立刻被顶掉，不如不记
            return
        memo.pop(oldest, None)
    memo[key] = app._cost_entry(pricing, cost)


def _fold_usage_snapshot(row, snap, r, since, until, pricing_on=None, also=None,
                         pricing=None, priced=None):
    """Fold one parsed row into a usage snapshot.

    One definition for both callers: the all-time fold (fed only the rows past
    its offset) and the windowed one (fed the whole file, out-of-window lines
    dropped before the parse). The realm and window tests come first, so every
    total below - requests, tokens, per-model and per-account breakdowns -
    describes the same slice of the log.

    pricing_on 是本次扫描开头问过一次的总开关：聚合只读 known/cny（_fold_cost
    再读 disabled），悬停明细构造出来就被丢掉，所以整扫不建明细、开关也不逐行
    重问。代价是设置改动从下一次扫描起生效；逐行展示路径不受影响，仍然每行
    查、改设置当场可见。

    `also` 是同一行还要折进的其余同形状快照（按日/按小时分桶的窗口半），
    一个元组，空/None 表示没有。过滤、算价与字段提取只做一次，几份各自累加：
    折叠本来就要求每份各记一笔，而 cost_for_row 与 realm 判定是每行最贵的
    那部分，只该付一次。

    `pricing` 是本次扫描开头取到的 _pricing_inputs() 元组（调用方从同一个
    值里取指纹，两处看到的是同一份价表）；传给 _row_cost 当记忆的代次，
    None 表示价表读不出来、不进表。

    `priced` 是本次扫描要填的「用到的价」记录（见「用到的价」状态指纹一节），
    只有推进状态的那条折叠传它；窗口半/冷扫描传 None，一行都不记。
    """
    if r and not app.row_matches_realm(row, r):
        return
    at = row.get("at") or 0
    if since and at < since:
        return
    if until and at > until:
        return
    outcome = app.row_outcome(row)
    # Each row is priced against the version that was in force when it
    # happened, so a later price change cannot rewrite yesterday's totals.
    # _row_cost 按行记忆（见「行级结果记忆」）：同一个视图里这一行只算一次，
    # 第二个视图直接取上次的结果；pricing 是本次扫描的价表代次。
    cost = app._row_cost(row, pricing, pricing_on)
    if outcome != "client_aborted" and not row.get("_agg"):
        # 折进去的每一行都把「用到的价」记进状态指纹（中止行只记 errors，
        # 不碰价，所以不记）。记的是这次折叠真正读到的价，价表无关的变动
        # 因此不再判废这条状态（见「用到的价」状态指纹一节）。
        app._priced_note(priced, row, cost, pricing)
    model = wb_stats_alias.canonical(row.get("model"), table=app._pricing_aliases(pricing))
    targets = (snap,) if not also else (snap,) + tuple(also)
    n = int(row.get("_agg_count") or 1)
    missing_n = int(row.get("_agg_cost_missing_n") or (0 if cost["known"] else n))
    if outcome != "completed":
        for tgt in targets:
            tgt["errors"] += n
            # Credit is money already spent: a request that failed after the
            # upstream had billed for it still consumed credit, so it is summed
            # here exactly like the analytics page sums it. Token totals keep
            # the completed-only rule this page has always used, and a client
            # abort is skipped because its usage block is incomplete.
            if outcome != "client_aborted":
                tgt["credit"] += (row.get("credit") or 0)
                app._fold_cost(tgt, cost, model, missing_count=missing_n)
        return
    # Read each tracked field once: the row lands in four buckets below and
    # every one of them walks the same fields.
    present = [(k, row[k] or 0) for k in app.USAGE_FIELDS if k in row]
    m = model or "unknown"
    rr = app.row_realm(row)
    acct_id = row.get("account")
    acct_key = acct_id or "(unattributed)"
    known = cost["known"]
    cny = cost["cny"] if known else 0.0
    for tgt in targets:
        tgt["requests"] += n
        for k, value in present:
            tgt[k] += value
        app._fold_cost(tgt, cost, model, missing_count=missing_n)
        per = tgt["by_model"].setdefault(m, {"requests": 0, "accounts": {}, "cost_cny": 0.0, **{k: 0 for k in app.USAGE_FIELDS}})
        per_realm = tgt["by_model_realm"].setdefault(m, {}).setdefault(
            rr, {"requests": 0, "accounts": {}, "cost_cny": 0.0, **{k: 0 for k in app.USAGE_FIELDS}})
        per_acct = (tgt["by_model_acct"].setdefault(m, {})
                    .setdefault(rr, {})
                    .setdefault(acct_key, {"requests": 0, "accounts": {},
                                           "cost_cny": 0.0,
                                           **{k: 0 for k in app.USAGE_FIELDS}}))
        for bucket in (per, per_realm, per_acct):
            bucket["requests"] += n
            for k, value in present:
                bucket[k] += value
            if known:
                bucket["cost_cny"] += cny
            if acct_id:
                accounts = bucket["accounts"]
                accounts[acct_id] = accounts.get(acct_id, 0) + n


def _scan_batch_is_probe():
    batch = getattr(app._usage_scan_local, "batch", None)
    return batch is not None and batch[0] == 0


def _pruned_stamp_token():
    stamp = wb_usage_io.pruned_stamp(app.USAGE_LOG)
    return list(stamp) if stamp is not None else None


def _usage_snap_state_advance(r, pricing_on):
    """（不折叠）取/建状态、采纳 checkpoint、判废归零、记身份指纹。

    调用方必须已持有 _usage_snap_state_lock。返回本次扫描取到的价表代次
    （_pricing_inputs 的元组）：调用方把它传给折叠当行级记忆的代次，与记进
    状态指纹的是同一份，两处不会看到两份价表。

    状态指纹是「折叠行真正用到的价」记录（T15，见「用到的价」状态指纹一节）：
    折叠时逐行更新（state["pricing"]），扫描成功后把时间线投影摘要刷成当前
    参数下的值（_pricing_record_close）——下一次判废拿它跟「当前价表按同一组
    参数算出来的投影」比（_pricing_used_unchanged）。

    状态是否「冷」（这次要付一次全量重折）看折过的位置：state["offset"] > 0
    表示有可续折的数据；0 表示折叠要从文件头开始——状态刚建、刚被价表 /
    realm / 日志判废、或 checkpoint 采纳失败。判定只看已折位置与三份指纹，
    一行都不折，所以窗口路径拿它分流是纯加速：重折之后两边给出的字节完全
    一致（见 _usage_snap_state_cold）。

    采纳/判废只有这一段定义：_usage_snap_state_ready（all-time 折叠）与
    窗口路径的冷热判定共用它，两边的规则因此不会漂移。
    """
    state = app._usage_snap_state.get(r)
    if state is None:
        state = app._usage_snap_state[r] = {"snap": None, "offset": 0, "key": None,
                                        "pricing": None, "realm": None,
                                        "tail": b"", "days": {}, "days_floor": None,
                                        "hours_floor_at": None,
                                        "hits": [], "hits_overflow": False,
                                        "stats_key": None,
                                        "pruned_stamp": None, "pruned_loaded": False}
    pricing = app._pricing_inputs(pricing_on)
    realm = app._realm_inputs()
    log_key = app._usage_log_key()
    pruned_stamp = wb_usage_io.pruned_stamp(app.USAGE_LOG)
    # 重折时状态指纹从这份空记录重新长起；总开关关着 / 价表读不出来时
    # 记 None（折叠没读任何价，判定侧只认「记录也是 None」这一种一致）。
    fresh = app._pricing_record_new() if (pricing is not None
                                      and pricing[0]) else None
    if state["snap"] is None:
        # 全新状态（进程刚起来）：先问 checkpoint，问不到才从零折起。
        if not app._usage_cache_adopt_snapshot(r, state, log_key, pricing, realm):
            state.update({"snap": app._empty_stats(), "offset": 0, "tail": b"",
                          "days": {}, "days_floor": None, "hours_floor_at": None,
                          "hits": [], "hits_overflow": False, "pricing": fresh,
                          "pruned_stamp": pruned_stamp, "pruned_loaded": False})
    elif (not app._pricing_used_unchanged(state["pricing"], pricing)
            or state["realm"] != realm
            or state.get("stats_key") != app._pricing_stats_key(pricing)
            or state.get("pruned_stamp") != pruned_stamp
            or not app._log_resume_ok(state, log_key)):
        state.update({"snap": app._empty_stats(), "offset": 0, "tail": b"",
                      "days": {}, "days_floor": None, "hours_floor_at": None,
                      "hits": [], "hits_overflow": False, "pricing": fresh,
                      "pruned_stamp": pruned_stamp, "pruned_loaded": False})
    state.update({"realm": realm, "key": log_key,
                  "stats_key": app._pricing_stats_key(pricing)})
    return pricing


def _usage_snap_state_cold(r, pricing_on):
    """窗口请求现在会不会付一次全量重折？True = 会（窗口改走冷扫描）。

    调用方必须已持有 _usage_snap_state_lock。判定就是 all-time 折叠的前半段
    （_usage_snap_state_advance），不折任何行；为真时窗口半改走按日/按小时
    分组的冷扫描（_scan_usage_snapshot_window_days / _hours，~1s 量级），
    重折留给 all-time 视图（_usage_alltime_snapshot）与预热器。

    这条路不写折叠结果，也不改「重折该不该发生」：状态里 offset 仍是 0，
    下一个 all-time 请求照样从文件头折到文件尾——窗口请求不会把状态冻在
    冷态。重折发生之后，走不走这条路给出的字节完全相同（冷扫描与日桶/小时
    桶之和本就是同一批行、同一个求和口径，见两个冷路径函数的 docstring）。
    """
    app._usage_snap_state_advance(r, pricing_on)
    st = app._usage_snap_state[r]
    return st["offset"] <= 0 and not (st.get("pruned_loaded") and st.get("pruned_stamp") is not None)


def _fold_snapshot_state(row, state, r, pricing_on, pricing):
    day = app._usage_day_bucket(state, row, r, app._day_snapshot_bucket)
    hour = None if day is None else app._usage_hour_bucket(state, row, day)
    extras = () if day is None else ((day,) if hour is None else (day, hour))
    app._fold_usage_snapshot(row, state["snap"], r, None, None, pricing_on,
                         also=extras, pricing=pricing, priced=state["pricing"])


def _usage_snap_state_ready(r, pricing_on):
    """把 `r` 的 all-time 折叠推进到文件尾；返回 (state, offset, error)。

    调用方必须已持有 _usage_snap_state_lock。日桶与 all-time 折叠共用这一次
    扫描（见 _fold_usage_snapshot 的 also），所以窗口半与 all-time 半描述的
    永远是同一段字节——这正是旧实现用 stop_at 想保证的事。

    采纳 checkpoint 与判废归零在 _usage_snap_state_advance 里（窗口路径的
    冷热判定也用那一段，见 _usage_snap_state_cold），这里只管折到文件尾。
    """
    pricing = app._usage_snap_state_advance(r, pricing_on)
    state = app._usage_snap_state[r]
    priced = state["pricing"]

    offset, error = app._scan_usage_from(
        state["offset"],
        lambda row: app._fold_snapshot_state(row, state, r, pricing_on, pricing),
        skip_pruned=bool(state.get("pruned_loaded")))
    if error is None:
        state["offset"] = offset
        state["tail"] = app._log_tail_signature(offset)
        if not app._scan_batch_is_probe():
            state["pruned_loaded"] = True
            state["pruned_stamp"] = wb_usage_io.pruned_stamp(app.USAGE_LOG)
        app._pricing_record_close(priced, pricing)
    return state, offset, error
