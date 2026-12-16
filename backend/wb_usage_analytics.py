"""Account aggregation and model analytics. See wb_proxy for runtime composition."""

import copy
from datetime import date, timedelta
import math
import threading
import time
import wb_stats_alias
import wb_time
import wb_usage_io
import wb_usage_sqlite


def initialize(runtime):
    global app
    app = runtime
    app._byacct_state = {"buckets": None, "offset": 0, "key": None, "tail": b""}
    # The wrapper above holds _byacct_lock while it rebuilds and then calls in
    # here, and _usage_by_account_uncached() is also called straight from the
    # bench and the tests; a lock of its own keeps the refresh from re-entering
    # the wrapper's - that one is not reentrant, so sharing it hung the process
    # on the first cache miss.
    app._byacct_state_lock = threading.Lock()
    app._analytics_cache = {}
    app._analytics_lock = threading.Lock()
    app._MODEL_CREDIT_SAMPLE_FIELDS = ("credit_sample_tokens", "credit_sample_credits",
                                   "credit_sample_requests")
    app._MODEL_CREDIT_TREND_DAYS = (7, 14, 30)
    app._USAGE_BOARD_RANGES = ("today", "d3", "week", "month", "d30", "all", "custom")
    app._model_credit_trend_lock = threading.Lock()
    app._model_credit_trend_state = {}
    app._model_credit_window_state = {}
    # Rows the per-key table folds traffic into when no real key id applies.
    # `before` and `anon` are told apart by whether the row carries a `key` field
    # at all: rows written before this feature existed have none, and their number
    # can only ever shrink, while "no key configured" deployments keep adding rows
    # with an empty key. The two need different responses, so they never merge.
    app.KEY_BUCKET_BEFORE = "__before_keys__"
    app.KEY_BUCKET_ANON = "__no_key__"
    app.KEY_BUCKET_UNKNOWN = "__unknown_key__"
    # One half of the analytics payload folds into four maps: the window summary,
    # the per-account entries, the per-model entries and the per-key entries. The
    # all-time half and the windowed half hold the same maps and differ only in
    # which stat on each entry they own, so the row fold below is written once and
    # told which half it is feeding.
    app._ANALYTICS_ALL = ("all_time", "all_models")
    app._analytics_state = {}
    app._analytics_state_lock = threading.Lock()
    # ---------------------------------------------------------------------------
    # 按日分桶：窗口半的增量
    #
    # all-time 半已经是增量（按字节偏移折叠 + 落盘 checkpoint），但窗口半
    # （range=today / week / month）仍然是「从头扫到窗口」：窗口越宽扫得越多，
    # 路由器上一次 range=week 要 5 秒。窗口的边界全是本地午夜（range_window()），
    # 而每行只属于一天，所以只要在折叠时顺手把每一行折进「它所属那天的桶」，
    # 任何窗口就退化成「把窗口内的日桶相加」——O(天数)，checkpoint 带着日桶
    # 时冷缓存也是瞬间。
    #
    # 时间边界只认一个规则：行的本地日由行自己的 at 决定（_local_day_key），
    # 与 range_window() 的 today/week/month 用的是同一套本地午夜。折叠时刻不
    # 参与切天——迟写/补写的行必须落进它时间戳所属的那天，按折叠时刻切会让
    # 窗口相加错位。跨夏令时同理：日桶的键是本地日历日，只要窗口起点是本地
    # 午夜，「日键 >= 窗口日键」就是「at >= since」的等价写法（见 _window_day_key）。
    #
    # 已封口的日桶不会再变（新行只落进今天那一桶），窗口相加时旧桶原样复用；
    # 状态只在新建桶时剪枝（_prune_day_buckets），剪掉的只是任何窗口都够不到
    # 的天。剪枝会抬高 days_floor，任何够不到的天都因此退回整段扫描——宁可多
    # 扫一次，不能少算一天。
    #
    # analytics 的日桶还挂一层小时子表（保留线更短，只给自定义区间用，见
    # 「analytics 的小时层」一节）：那不是日桶的一部分，日桶求和原样忽略它。
    #
    # 浮点求和的口径：窗口 = 日桶逐日相加，与旧实现「整段扫描逐行累加」的区别
    # 只是浮点的结合顺序（credit / cost_cny / speed_sum 可能差最后一两个 ulp，
    # 整数字段逐位相同）。逐行顺序无法从日聚合还原，这是日桶推导的固有代价；
    # 本文件里所有对齐窗口的路径统一用「按日分组」的口径（冷扫描、日桶、加载
    # checkpoint 三条路径给出的字节完全一致），把「像没有缓存一样正确」保成
    # 路径之间的一致性；analytics 的小时窗口同理，只是分组的粒度换成小时。
    # WB_USAGE_DAY_BUCKETS=0 可整体退回旧的逐行口径。
    #
    # 小时层（T9）：日桶只服务「起点是本地午夜」的窗口，而面板的自定义区间
    # （range=custom）起点是任意时刻——最常见的形态就是整点（datetime-local
    # 输入框给的是分钟粒度，操作者选整点的概率远高于选 37 分）。于是每个日桶
    # 里再挂一张小时子表（_usage_hour_bucket），起点落在本地整点上的窗口由
    # 「整小时桶之和」回答：token/requests/credit 与成本字段（cost_cny /
    # cost_missing / by_model_acct）全部来自同一份桶，口径与整段扫描一致，不
    # 需要像「借时间序列的小时桶」那样丢掉成本列（series 不算价，D3）。
    # 小时层比日桶短命（_usage_hour_keep_days），覆盖不到就退回按小时分组的
    # 冷路径——两条路径的字节逐字节相同，语义与改动前一致（只是浮点结合顺序
    # 按小时而不是按行）。
    # ---------------------------------------------------------------------------

    # 日桶保留天数：月窗口最多回溯 30 天（当月 1 号），32 天留两天余量。更早的
    # 天没有任何窗口够得到，留着只让 checkpoint 白白变大——路由器上每次写盘都
    # 要重写整份文件。调小它（WB_USAGE_DAY_KEEP_DAYS）会让更宽的窗口退回整段
    # 扫描（结果仍然正确，只是慢）：对 flash 写入敏感的部署可以调到 8，只保周。
    app._USAGE_DAY_KEEP_DAYS = 32
    # 小时桶保留天数：小时层只服务面板的自定义整点窗口（操作者回头看最近一两
    # 天的某个整点），保留 2 天 = 最少 48 小时、最多 72 小时（剪枝按天走，见
    # _prune_hour_buckets）。再往前的小时桶没有任何现实窗口够得到，而每个小时
    # 桶都是完整的一份窗口半快照（含 by_model_acct 三层结构，实测约 2KB/桶）
    # ——路由器上 checkpoint 每多一份都要跟着重写，flash 写入慢且费寿命。覆盖
    # 不到的窗口退回冷路径，结果正确，只是慢。WB_USAGE_HOUR_KEEP_DAYS 可调；
    # 对 flash 特别敏感的部署可以调到 1（只保今天，24~48 小时）。
    app._USAGE_HOUR_KEEP_DAYS = 2


def usage_by_account(ttl=None):
    """Cached wrapper: full aggregation over the whole log is expensive.

    Rebuilds under the lock, same reasoning as usage_snapshot."""
    ttl = app._STATS_TTL if ttl is None else ttl
    now = time.time()
    with app._byacct_lock:
        if app._byacct_cache["data"] is not None and (now - app._byacct_cache["at"]) < ttl:
            return app._byacct_cache["data"]
        data = app._usage_by_account_uncached()
        app._byacct_cache["at"] = time.time()
        app._byacct_cache["data"] = data
    return data


def usage_by_account_etag():
    """usage_by_account() 当前缓存条目的 ETag；没有条目时返回 None。

    这个视图只有一条缓存（没有窗口/区域参数），所以键是常量。配对调用由
    _json_cached() 负责。
    """
    with app._byacct_lock:
        if app._byacct_cache["data"] is None:
            return None
        built_at = app._byacct_cache["at"]
    return app._cache_etag("by-account", "all", built_at)


def _fold_usage_by_account(row, buckets):
    """Fold one row into the per-account buckets.

    No window and no realm filter here - this view has always described the
    whole log - so the fold only skips the rows the original skipped.
    """
    if row.get("error"):
        return
    n = int(row.get("_agg_count") or 1)
    key = row.get("account") or "(unattributed)"
    bucket = buckets.get(key)
    if bucket is None:
        bucket = buckets[key] = {
            "account": key, "requests": 0, "prompt_tokens": 0,
            "completion_tokens": 0, "reasoning_tokens": 0,
            "cached_tokens": 0, "total_tokens": 0, "models": {},
        }
    bucket["requests"] += n
    bucket["prompt_tokens"] += row.get("prompt_tokens") or 0
    bucket["completion_tokens"] += row.get("completion_tokens") or 0
    bucket["reasoning_tokens"] += row.get("reasoning_tokens") or 0
    bucket["cached_tokens"] += row.get("cached_tokens") or 0
    bucket["total_tokens"] += row.get("total_tokens") or 0
    model = row.get("model") or "?"
    models = bucket["models"]
    models[model] = models.get(model, 0) + n


def _usage_by_account_buckets():
    """The cached per-account fold, refreshed and copied for the caller.

    The copy matters: _usage_by_account_uncached() replaces each bucket's
    `models` dict with a sorted list, and the next refresh must still find the
    counts dict where it left it.
    """
    with app._byacct_state_lock:
        log_key = app._usage_log_key()
        pruned_stamp = wb_usage_io.pruned_stamp(app.USAGE_LOG)
        if app._byacct_state["buckets"] is None:
            # Seed once, then keep the cheaper incremental in-memory fold.
            indexed = (app.USAGE_DB.read(wb_usage_sqlite.accounts, app._fold_usage_by_account)
                       if app.USAGE_DB is not None else None)
            if indexed is not None:
                buckets, offset = indexed
                app._byacct_state.update(buckets=buckets, offset=offset,
                                     tail=app._log_tail_signature(offset),
                                     pruned_stamp=pruned_stamp, pruned_loaded=True)
            elif not app._usage_cache_adopt_by_account(app._byacct_state, log_key):
                app._byacct_state.update({"buckets": {}, "offset": 0, "tail": b"",
                                      "pruned_stamp": pruned_stamp,
                                      "pruned_loaded": False})
        elif (app._byacct_state.get("pruned_stamp") != pruned_stamp
                or not app._log_resume_ok(app._byacct_state, log_key)):
            app._byacct_state.update({"buckets": {}, "offset": 0, "tail": b"",
                                  "pruned_stamp": pruned_stamp,
                                  "pruned_loaded": False})
        app._byacct_state["key"] = log_key
        offset, error = app._scan_usage_from(
            app._byacct_state["offset"],
            lambda row: app._fold_usage_by_account(row, app._byacct_state["buckets"]),
            skip_pruned=bool(app._byacct_state.get("pruned_loaded")))
        buckets = app._byacct_state["buckets"]
        if error is None:
            app._byacct_state["offset"] = offset
            app._byacct_state["tail"] = app._log_tail_signature(offset)
            app._byacct_state["pruned_loaded"] = True
            app._byacct_state["pruned_stamp"] = pruned_stamp
        else:
            # The row that stopped the fold may have half applied
            # itself, so this view starts over next call - the full
            # scan it replaces does the same on every call.
            app.log("usage_by_account failed: %s" % error)
            app._byacct_state.update({"buckets": {}, "offset": 0, "tail": b"",
                                  "pruned_stamp": None, "pruned_loaded": False})
        out = {k: dict(v) for k, v in buckets.items()}
    if error is None:
        app._usage_cache_maybe_save("by_account", offset)
    return out


def _usage_by_account_uncached():
    """Aggregate the JSONL log per account id.

    Incremental: the fold is carried over and refreshed with the rows appended
    since the last call, so this costs what the new traffic costs instead of
    what the whole log costs.
    """
    buckets = app._usage_by_account_buckets()
    out = sorted(buckets.values(), key=lambda b: -b["total_tokens"])
    import wb_workers
    for item, models in zip(out, wb_workers.rank_models([row["models"] for row in out])):
        item["models"] = models
    return out


def _analytics_scope(realm, range, since, until, stats=None):
    """(since, until, 缓存键) —— compute_usage_analytics() 与它的 ETag 共用。

    注意键里用的是**原始** realm（`realm or "all"`），与这个接口一直以来的键
    一致；折叠时用 realm_scope(realm) 另有其义。两者都不能顺手"统一"，否则就是
    换了一条缓存键。
    """
    lo, hi = app.range_window(range, since, until)
    cache_key = "%s|%s|%s|%s" % (realm or "all",
                                 lo if lo is not None else "", hi if hi is not None else "",
                                 (stats or app._stats_settings())["key"])
    return lo, hi, cache_key


def compute_usage_analytics(ttl=None, realm=None, range=None, since=None, until=None):
    """Cached analytics payload.

    Unlike perf_stats/usage_snapshot/usage_by_account this used to run
    uncached, re-reading the whole JSONL on every call while the metrics tab
    polls it every 5 seconds. Same shared TTL as its siblings now, and the
    rebuild runs under the lock so parallel pollers do not each scan the log.

    The window joins the cache key for the same reason it does in the other
    readers: the payload's window bucket is what the KPI cards print, and this
    week and this month overlap, so one entry cannot serve both.
    """
    ttl = app._STATS_TTL if ttl is None else ttl
    now = time.time()
    stats = app._stats_settings()
    lo, hi, cache_key = app._analytics_scope(realm, range, since, until, stats)
    with app._analytics_lock:
        entry = app._analytics_cache.get(cache_key)
        if entry is not None and (now - entry["at"]) < ttl:
            return entry["data"]
        data = app._compute_usage_analytics_uncached(realm=app.realm_scope(realm), since=lo, until=hi,
                                                stats=stats)
        # Cap distinct custom time ranges even when the source never changes.
        app._analytics_cache.pop(cache_key, None)
        while len(app._analytics_cache) >= 16:
            app._analytics_cache.pop(next(iter(app._analytics_cache)))
        app._analytics_cache[cache_key] = {"at": time.time(), "data": data}
    return data


def usage_analytics_etag(realm=None, range=None, since=None, until=None):
    """compute_usage_analytics() 当前缓存条目的 ETag；无条目返回 None。

    配对调用由 _json_cached() 负责，理由见那里。
    """
    _lo, _hi, cache_key = app._analytics_scope(realm, range, since, until)
    with app._analytics_lock:
        entry = app._analytics_cache.get(cache_key)
    if entry is None:
        return None
    return app._cache_etag("analytics", cache_key, entry["at"])


def _new_analytics_stat():
        return {
            "requests": 0, "errors": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0,
            "cached_tokens": 0, "total_tokens": 0,
            "credit": 0.0,
            "cost_cny": 0.0,
            "ttft_sum": 0.0, "ttft_n": 0,
            "speed_sum": 0.0, "speed_n": 0,
            "elapsed_sum": 0.0, "elapsed_n": 0,
        }


def _new_analytics_model_stat():
    return {**app._new_analytics_stat(), **dict.fromkeys(app._MODEL_CREDIT_SAMPLE_FIELDS, 0)}


def _model_credit_sample_tokens(row, outcome, values):
    # Legacy rows use zero for missing billing data as well as free requests.
    # Keep only complete text requests with a known positive charge.
    if (outcome != "completed" or (row.get("kind") or "chat") != "chat"
            or values[5] <= 0 or not math.isfinite(values[5])):
        return 0
    return max(0, values[4] or (values[0] + values[1]))


def _advance_model_credit_buckets(state, inputs, log_key, since, until, recent=False):
    # The recent index moves forward at midnight. An exact query resumes only
    # when both bounds match, because a partial day cannot be recovered by day sums.
    fingerprint = (inputs, None if recent else (since, until))
    if (state.get("fingerprint") != fingerprint or (recent and since < state["since"])
            or not app._log_resume_ok(state, log_key)):
        state.clear()
        state.update(fingerprint=fingerprint, offset=0, tail=b"", key=log_key,
                     buckets={}, max_at=0, pruned_loaded=False)
    buckets = state["buckets"]
    if recent:
        floor = app._local_day_key(since)
        for day in [day for day in buckets if day < floor]:
            del buckets[day]

    def fold(row):
        at, model = row.get("at"), row.get("model")
        if not isinstance(at, (int, float)) or not math.isfinite(at):
            return
        if ((since is not None and at < since) or (until is not None and at > until)
                or not isinstance(model, str) or not model):
            return
        try:
            if row.get("_agg"):
                tokens = row.get("_credit_sample_tokens") or 0
                credits = row.get("_credit_sample_credits") or 0
                cnt = int(row.get("_credit_sample_n") or 0)
                if not tokens or not math.isfinite(tokens) or cnt <= 0:
                    return
            else:
                values = app._analytics_row_values(row)
                tokens = app._model_credit_sample_tokens(row, app.row_outcome(row), values)
                credits = values[5]
                cnt = 1
                if not tokens or not math.isfinite(tokens):
                    return
            day = app._local_day_key(at)
        except (TypeError, ValueError, OverflowError, OSError):
            return
        bucket = buckets.setdefault(day, {})
        key = app.row_realm(row), model
        old_tokens, old_credits, count = bucket.get(key, (0, 0, 0))
        bucket[key] = old_tokens + tokens, old_credits + credits, count + cnt
        state["max_at"] = max(state["max_at"], at)

    offset, error = app._scan_usage_from(
        state["offset"], fold,
        skip_raw=lambda raw: app._line_outside_window_bytes(raw, since, until),
        bounds=(since, until), skip_pruned=bool(state.get("pruned_loaded")))
    if error is not None:
        state.clear()
        raise error
    state.update(offset=offset, tail=app._log_tail_signature(offset), key=log_key,
                 since=since, pruned_loaded=True)
    return buckets


def model_credit_trend(realm, days=None, *, since=None, until=None, rolling=False):
    """Share daily aggregates for recent presets and honor exact custom cutoffs."""
    now = time.time()
    if days is not None:
        since = app._local_midnight(now, days_back=days - 1)
    first = app._local_day_key(since) if since is not None else None
    last = app._local_day_key(until if until is not None else now)
    recent_floor = app._local_midnight(now, days_back=31)
    with app._model_credit_trend_lock:
        inputs = (app.USAGE_LOG, app._realm_inputs(), wb_time.enabled(), time.tzname,
                  wb_usage_io.pruned_stamp(app.USAGE_LOG))
        log_key = app._usage_log_key()
        recent = app._model_credit_trend_state
        exact = app._model_credit_window_state
        if since is not None and since >= recent_floor and (until is None or rolling):
            buckets = app._advance_model_credit_buckets(recent, inputs, log_key, recent_floor,
                                                     None, recent=True)
            if until is not None and recent["max_at"] > until:
                buckets = app._advance_model_credit_buckets(exact, inputs, log_key, since, until)
            elif since != app._local_midnight(since):
                # Only the first day's boundary is partial for an open or rolling range.
                edge = app._advance_model_credit_buckets(
                    {}, inputs, log_key, since, app._local_midnight(since, days_back=-1))
                buckets = {**buckets, first: edge.get(first, {})}
        else:
            buckets = app._advance_model_credit_buckets(exact, inputs, log_key, since, until)

        # Copy immutable counters under the lock, never hold it across IPC.
        days_to_fold = [
            (day, [(model, t, c, n) for (r, model), (t, c, n) in entries.items()
                   if realm == "all" or r == realm])
            for day, entries in sorted(buckets.items())
            if (first is None or day >= first) and day <= last]
    import wb_workers
    by_model, observed = {}, set()
    for model, point in wb_workers.fold_days(days_to_fold):
        observed.add(point["date"])
        by_model.setdefault(model, []).append(point)
    if first is None:
        first = min(observed, default=last)
    start_date = date.fromisoformat(first)
    span = (date.fromisoformat(last) - start_date).days
    if 0 <= span <= 366:
        dates = [(start_date + timedelta(days=offset)).isoformat() for offset in range(span + 1)]
    else:
        dates = sorted(observed | {first, last}) if span > 366 else []
    models = sorted(by_model.items(), key=lambda item: (
        -sum(point["tokens"] for point in item[1]), item[0]))
    return {"dates": dates, "models": [{"model": name, "points": points}
                                       for name, points in models]}


# The per-key model breakdown is capped: a deployment with 50 keys would
# otherwise ship a few thousand pills to a page that repaints every 5 seconds.
# The accounts table can afford to list every model because it has one row per
# upstream account, not one per caller.
KEY_MODEL_TOP_N = 5


_ANALYTICS_WINDOW = ("window", "window_models")


def _new_analytics_maps():
    """The four maps one half of the payload folds into."""
    return {"summary": app._new_analytics_stat(), "accts": {}, "models": {}, "keys": {}}


def _analytics_row_values(row):
    """The per-row numbers the folds below need, read once per row.

    feed()/bump_models() used to call row.get() for each of them on every
    invocation - eight stat objects per row, all walking the same handful of
    fields - which was the single biggest cost of a cold analytics pass.
    """
    return (row.get("prompt_tokens") or 0,
            row.get("completion_tokens") or 0,
            row.get("reasoning_tokens") or 0,
            row.get("cached_tokens") or 0,
            row.get("total_tokens") or 0,
            row.get("credit") or 0,
            row.get("ttft_ms"),
            row.get("tokens_per_sec"),
            row.get("elapsed_ms"))


def _feed_analytics(stat_obj, vals, is_err, cost_cny, counts=None):
    """Fold one row's numbers into one analytics stat object.

    Token totals follow actual consumption, so a request that failed after the
    upstream had already billed for tokens still shows them; only the
    request/error counters depend on the outcome. An unpriced model passes
    cost_cny = 0.0, which adds nothing: the accumulator starts as a float in
    _new_analytics_stat(), so the sum is exactly what the guarded
    `if cost["known"]` used to leave behind.
    """
    n, ttft_n, speed_n, elapsed_n = counts if counts is not None else (1, 1, 1, 1)
    if is_err:
        stat_obj["errors"] += n
    else:
        stat_obj["requests"] += n
    stat_obj["prompt_tokens"] += vals[0]
    stat_obj["completion_tokens"] += vals[1]
    stat_obj["reasoning_tokens"] += vals[2]
    stat_obj["cached_tokens"] += vals[3]
    stat_obj["total_tokens"] += vals[4]
    stat_obj["credit"] += vals[5]
    stat_obj["cost_cny"] += cost_cny
    if vals[6] and ttft_n > 0:
        stat_obj["ttft_sum"] += vals[6]
        stat_obj["ttft_n"] += ttft_n
    if vals[7] and speed_n > 0:
        stat_obj["speed_sum"] += vals[7]
        stat_obj["speed_n"] += speed_n
    if vals[8] and elapsed_n > 0:
        stat_obj["elapsed_sum"] += vals[8]
        stat_obj["elapsed_n"] += elapsed_n


def _bump_analytics_models(tgt, m_id, vals, is_err, cost_cny, count=1):
    """Fold one row into one {model: {...}} bucket.

    Model distribution counts successful requests only: a failed call
    attributed to a model would show up as demand for it when the caller got
    nothing.
    """
    if is_err:
        return
    tm = tgt.get(m_id)
    if tm is None:
        tm = tgt[m_id] = {"requests": 0, "tokens": 0, "reasoning": 0, "cost_cny": 0.0}
    tm["requests"] += count
    tm["tokens"] += vals[4]
    tm["reasoning"] += vals[2]
    tm["cost_cny"] += cost_cny


def _fold_usage_analytics(row, realm, maps, half, pricing_on=None, also=None,
                          pricing=None, priced=None):
    """Fold one parsed row into one half of the analytics payload.

    `maps` holds the four maps that half folds into and `half` names the stat
    each entry of that half owns, so the incremental all-time fold (every
    entry's all_time stat) and the windowed pass (the same entries' window
    stat) share one definition of what a row contributes.

    The key axis is separate from the account axis on purpose: one key can be
    served by many upstream accounts, and one account can serve many keys, so
    the two tables are views of the same spend, not a decomposition of it.

    `also` 是同一行还要折进的那几份 (maps, half) 的序列（按日分桶与按小时
    分桶的窗口半）。过滤、算价与字段提取只做一次，各份各自累加：折叠本来
    就要求每侧各记一笔，而 cost_for_row 与 realm 判定是每行最贵的那部分，
    只该付一次。

    `pricing` 是本次扫描开头取到的 _pricing_inputs() 元组（见
    _fold_usage_snapshot 的同名参数）。

    `priced` 是本次扫描要填的「用到的价」记录（见「用到的价」状态指纹一节），
    只有推进状态的那条折叠传它；窗口半/冷扫描传 None。
    """
    if realm and not app.row_matches_realm(row, realm):
        return
    # Only a genuine gateway/upstream failure is an error. A client
    # cancellation is not: its token counts are incomplete, and folding them
    # into the ratios this page reports would understate cache hit and speed.
    # It is counted in perf_stats instead.
    outcome = app.row_outcome(row)
    if outcome == "client_aborted":
        return
    is_err = outcome != "completed"
    cost = app._row_cost(row, pricing, pricing_on)
    # 折进去的每一行都把「用到的价」记进状态指纹（中止行在上面整行跳过）。
    if not row.get("_agg"):
        app._priced_note(priced, row, cost, pricing)
    cost_cny = cost["cny"] if cost["known"] else 0.0
    vals = app._analytics_row_values(row)
    if row.get("_agg"):
        n = int(row.get("_agg_count") or 1)
        counts = (
            n,
            int(row.get("_ttft_n") or 0),
            int(row.get("_speed_n") or 0),
            int(row.get("_elapsed_n") or 0),
        )
        sample_tokens = row.get("_credit_sample_tokens") or 0
        sample_credits = row.get("_credit_sample_credits") or 0
        sample_reqs = int(row.get("_credit_sample_n") or 0)
    else:
        n = 1
        counts = None
        sample_tokens = app._model_credit_sample_tokens(row, outcome, vals)
        sample_credits = vals[5]
        sample_reqs = 1 if sample_tokens else 0
    acct_uid = row.get("account") or "(unattributed)"
    m_id = wb_stats_alias.canonical(row.get("model"), table=app._pricing_aliases(pricing)) or "(unknown)"
    # A row written before this feature existed has no `key` field at all; a
    # row from a deployment that never configured a key has one, and it is
    # empty.
    if "key" in row:
        k_id = row.get("key") or app.KEY_BUCKET_ANON
    else:
        k_id = app.KEY_BUCKET_BEFORE
    k_realm = app.row_realm(row) or ""
    at = row.get("at") or 0
    targets = [(maps, half)]
    if also is not None:
        targets.extend(also)
    for tgt, (stat_key, models_key) in targets:
        app._feed_analytics(tgt["summary"], vals, is_err, cost_cny, counts=counts)

        entry = tgt["accts"].get(acct_uid)
        if entry is None:
            entry = tgt["accts"][acct_uid] = {
                "uid": acct_uid,
                "nickname": acct_uid,
                "realm": row.get("realm", ""),
                "domain": "",
                stat_key: app._new_analytics_stat(),
                models_key: {},
            }
        app._feed_analytics(entry[stat_key], vals, is_err, cost_cny, counts=counts)
        app._bump_analytics_models(entry[models_key], m_id, vals, is_err, cost_cny, count=n)

        model = tgt["models"].get(m_id)
        if model is None:
            model = tgt["models"][m_id] = {"model": m_id,
                                           stat_key: app._new_analytics_model_stat()}
        model_stat = model[stat_key]
        app._feed_analytics(model_stat, vals, is_err, cost_cny, counts=counts)
        if sample_tokens and sample_reqs > 0:
            model_stat["credit_sample_tokens"] += sample_tokens
            model_stat["credit_sample_credits"] += sample_credits
            model_stat["credit_sample_requests"] += sample_reqs

        km = tgt["keys"].get(k_id)
        if km is None:
            km = tgt["keys"][k_id] = {
                "key": k_id,
                stat_key: app._new_analytics_stat(),
                models_key: {},
                # realm -> row count. A key bound to one exit only ever sees
                # that exit; a key with no binding follows the model, and its
                # credit column then adds up two different products. Kept as a
                # dict because this ends up in JSON.
                "realms": {},
                "last_at": 0,
            }
        km["realms"][k_realm] = km["realms"].get(k_realm, 0) + n
        if at and at > km["last_at"]:
            km["last_at"] = at
        app._feed_analytics(km[stat_key], vals, is_err, cost_cny, counts=counts)
        app._bump_analytics_models(km[models_key], m_id, vals, is_err, cost_cny, count=n)


def _analytics_all_time(realm, pricing_on=None):
    """The cached all-time fold for one realm filter; returns (maps, offset).

    One state per realm: the filter decides which rows the fold ever sees, so
    two realms are two folds and neither may inherit the other's rows. Only
    the all-time half is cached - the windowed half moves with the clock - and
    the offset comes back with it so a windowed pass can stop where the fold
    stopped.
    """
    with app._analytics_state_lock:
        state, offset, error = app._analytics_state_ready(realm, pricing_on)
        if error is None:
            # Copied under the lock, same rule as the snapshot state: what
            # the caller decorates must not be the live fold.
            maps = app._copy_analytics_all_time(state["maps"])
        else:
            # Same rule as the snapshot state: the row that stopped the
            # fold may have half applied itself, so the state starts
            # over next call. The offset still goes back - it is the
            # end of that row - because the windowed half has to see
            # it, and stop there, to describe the same bytes the
            # all-time half already folded.
            app.log("compute_usage_analytics failed: %s" % error)
            maps = state["maps"]
            state.update({"maps": app._new_analytics_maps(), "offset": 0, "tail": b"",
                          "days": {}, "days_floor": None, "max_at": 0})
    if error is None:
        app._usage_cache_maybe_save("analytics", offset)
    return maps, offset


def _analytics_state_advance(realm, pricing_on=None):
    """（不折叠）取/建状态、采纳 checkpoint、判废归零、记指纹。

    调用方必须已持有 _analytics_state_lock。返回本次扫描取到的价表代次
    （与记进状态指纹的是同一份）。状态是否「冷」（这次要付一次全量重折）看
    state["offset"]：> 0 表示有可续折的数据，0 表示折叠要从文件头开始——
    状态刚建、刚被价表 / realm / 日志判废、或 checkpoint 采纳失败。与
    snapshot 侧同一套分工：采纳/判废只有这一段定义，_analytics_state_ready
    与窗口路径的冷热判定（_analytics_state_cold）共用它，两边不会漂移。
    """
    state = app._analytics_state.get(realm)
    if state is None:
        state = app._analytics_state[realm] = {"maps": app._new_analytics_maps(),
                                           "offset": 0, "key": None,
                                           "pricing": None, "realm": None,
                                           "tail": b"", "days": {},
                                           "days_floor": None, "max_at": 0,
                                           "hours_keep": True,
                                           "hits": [], "hits_overflow": False,
                                           "stats_key": None,
                                           "pruned_stamp": None,
                                           "pruned_loaded": False}
    pricing = app._pricing_inputs(pricing_on)
    realm_inputs = app._realm_inputs()
    log_key = app._usage_log_key()
    pruned_stamp = wb_usage_io.pruned_stamp(app.USAGE_LOG)
    fresh = app._pricing_record_new() if (pricing is not None
                                      and pricing[0]) else None
    if state["key"] is None:
        # 全新状态（进程刚起来）：先问 checkpoint，问不到才从零折起。
        if not app._usage_cache_adopt_analytics(realm, state, log_key, pricing, realm_inputs):
            state.update({"maps": app._new_analytics_maps(), "offset": 0, "tail": b"",
                          "days": {}, "days_floor": None, "max_at": 0,
                          "hits": [], "hits_overflow": False, "pricing": fresh,
                          "pruned_stamp": pruned_stamp, "pruned_loaded": False})
    elif (not app._pricing_used_unchanged(state["pricing"], pricing)
            or state["realm"] != realm_inputs
            or state.get("stats_key") != app._pricing_stats_key(pricing)
            or state.get("pruned_stamp") != pruned_stamp
            or not app._log_resume_ok(state, log_key)):
        state.update({"maps": app._new_analytics_maps(), "offset": 0, "tail": b"",
                      "days": {}, "days_floor": None, "max_at": 0,
                      "hits": [], "hits_overflow": False, "pricing": fresh,
                      "pruned_stamp": pruned_stamp, "pruned_loaded": False})
    state.update({"realm": realm_inputs, "key": log_key,
                  "stats_key": app._pricing_stats_key(pricing)})
    return pricing


def _analytics_state_cold(realm, pricing_on=None):
    """窗口请求现在会不会付一次全量重折？True = 会（窗口改走冷扫描）。

    调用方必须已持有 _analytics_state_lock。语义与 _usage_snap_state_cold
    逐条相同：判定不折叠、不写结果，窗口请求不会把状态冻在冷态（offset 仍是
    0，下一个 all-time 半的请求照样从零折到文件尾），重折之后两边字节一致。
    """
    app._analytics_state_advance(realm, pricing_on)
    st = app._analytics_state[realm]
    return st["offset"] <= 0 and not (st.get("pruned_loaded") and st.get("pruned_stamp") is not None)


def _fold_analytics_state(row, state, realm, pricing_on, pricing):
    at = row.get("at") or 0
    state["max_at"] = max(state["max_at"], at)
    day = app._usage_day_bucket(state, row, realm, app._day_analytics_bucket)
    hour = app._analytics_hour_bucket(day, at)
    also = [(bucket, app._ANALYTICS_WINDOW) for bucket in (day, hour) if bucket is not None]
    app._fold_usage_analytics(row, realm, state["maps"], app._ANALYTICS_ALL, pricing_on,
                          also=also, pricing=pricing, priced=state["pricing"])


def _analytics_state_ready(realm, pricing_on=None):
    """把 `realm` 的 all-time 折叠推进到文件尾；返回 (state, offset, error)。

    调用方必须已持有 _analytics_state_lock。日桶、小时子表与 all-time 折叠
    共用这一次扫描（见 _fold_usage_analytics 的 also），窗口半与 all-time 半
    因此描述同一段字节。

    `hours_keep` 标记这份状态要维护小时子表（剪枝线比日桶短，见
    _prune_day_buckets）；`max_at` 是折过的最大 at（含 realm 不匹配的行），
    小时窗口靠它判断窗口上界有没有切掉桶里的行。

    状态指纹是「折叠行真正用到的价」记录（T15，见「用到的价」状态指纹一节）：
    折叠时逐行更新（state["pricing"]），扫描成功后刷时间线投影摘要
    （_pricing_record_close），判废走 _pricing_used_unchanged。

    采纳 checkpoint 与判废归零在 _analytics_state_advance 里（窗口路径的
    冷热判定也用那一段），这里只管折到文件尾。
    """
    pricing = app._analytics_state_advance(realm, pricing_on)
    state = app._analytics_state[realm]
    priced = state["pricing"]

    offset, error = app._scan_usage_from(
        state["offset"],
        lambda row: app._fold_analytics_state(row, state, realm, pricing_on, pricing),
        skip_pruned=bool(state.get("pruned_loaded")))
    if error is None:
        state["offset"] = offset
        state["tail"] = app._log_tail_signature(offset)
        if not app._scan_batch_is_probe():
            state["pruned_loaded"] = True
            state["pruned_stamp"] = wb_usage_io.pruned_stamp(app.USAGE_LOG)
        app._pricing_record_close(priced, pricing)
    return state, offset, error


def _analytics_window_from_days(realm, day_key, until, pricing_on):
    """窗口半 maps = 窗口内的日桶之和；日桶不可用时返回 None。

    先确保 all-time 折叠推进到文件尾：日桶与它同一次扫描推进，窗口半与
    all-time 半因此描述同一段字节（旧实现用 stop_at 保证的同一件事）。

    until 给出时（闭窗口）它必须是本地午夜（调用方已按格点判过，这里再
    校验一次），窗口只取 at < until 的那批日桶：恰好落在 until 上的行归
    until 那天那一桶（桶按 at 严格切分，见 _usage_hour_bucket），桶切不出
    那一刻的行，所以那一刻有整秒行时整条路退回 None（见
    _closed_window_edge_ok），调用方接着整段扫描，结果不变。

    状态冷（从没折过/刚被价表、realm、日志判废/采纳失败）时直接返回 None：
    那条路要先付一次全量重折，窗口请求不背它——调用方退回按日分组的冷扫描
    （同一批行、同一个求和口径，逐字节相同），重折留给 all-time 半与预热器
    （见 _analytics_state_cold）。
    """
    with app._analytics_state_lock:
        if app._analytics_state_cold(realm, pricing_on):
            return None
        state, offset, error = app._analytics_state_ready(realm, pricing_on)
        if error is not None:
            app.log("compute_usage_analytics failed: %s" % error)
            state.update({"maps": app._new_analytics_maps(), "offset": 0, "tail": b"",
                          "days": {}, "days_floor": None, "max_at": 0,
                          "hits": [], "hits_overflow": False})
            return None
        if not app._days_cover(state, day_key):
            return None
        until_key = None
        if until is not None:
            until_key = app._window_day_key_safe(until)
            if until_key is None or not app._closed_window_edge_ok(state, until):
                return None
        maps = app._new_analytics_maps()
        days = state["days"]
        for key in sorted(days):
            if key < day_key:
                continue
            if until_key is not None and key >= until_key:
                break
            app._add_analytics_window_maps(maps, days[key])
    app._usage_cache_maybe_save("analytics", offset)
    return maps


# ---------------------------------------------------------------------------
# analytics 的小时层：自定义区间窗口的就近取值
#
# 日桶只拆得开「起点是本地午夜 + until 开放」的窗口；面板的自定义区间起点是
# 任意时刻，那条路径一直整段扫描（路由器上冷 49.4s）。而 analytics 的 token
# 口径含失败行（见 _feed_analytics），与 snapshot/series 不同，借不了别人的
# 层——所以这里在 analytics 自己的日桶里再挂一层小时子表（analytics 算价，
# 小时桶跟着带成本字段），起点落在「本地午夜 + k*3600」格点上的窗口就是窗口
# 内小时桶之和，O(小时数)。
#
# 与日桶同一条纪律：对齐窗口的求和统一用「按小时分组」的口径，冷扫描
# （_scan_usage_analytics_window_hours）、小时桶、加载 checkpoint 三条路径
# 给出的字节完全一致；非整小时的起点（面板按分钟选的时间）拆不开，仍然整段
# 扫描，正确性优先。WB_USAGE_DAY_BUCKETS=0 一并关掉小时层。
#
# 保留比日桶短得多（WB_USAGE_HOUR_KEEP_HOURS，默认 48h）：小时桶只为近期的
# 自定义窗口服务，每个桶的形状与日桶一样（summary + 每账号/每模型/每 key），
# 跟着 32 天的日桶全留会让 checkpoint 膨胀十几倍。剪枝线以外的天由查询侧按
# 「这一天还有没有 hours」自己表达（没有就退回扫描），所以不另存 floor。
# ---------------------------------------------------------------------------


def _analytics_window_from_hours(realm, since, until, pricing_on):
    """窗口半 maps = 窗口内的小时桶之和；小时层不可用时返回 None。

    成立条件（缺一不可，任何一条不成立就退回扫描——正确性优先）：
      * 窗口起点落在本地午夜起算的小时格点上（调用方已判过，这里再按桶校验）；
      * until 开放，或 until 不低于折过的最大 at（否则窗口上界会切掉桶里的行），
        或 until 落在同一套小时格点上且直到那一刻没有整秒行（见
        _closed_window_edge_ok）——这时窗口只取 at < until 的那批桶，恰好
        落在 until 上的行由边沿账挡回整段扫描；
      * days_floor 覆盖窗口起点所在的天（更早的天没有桶）；
      * 窗口起点所在的天及其后每一天都有 hours 子表（被剪枝线剪掉、或本地
        午夜落在不存在的小时里而摘掉的那天，都会让窗口整体退回扫描）。

    状态冷（从没折过/刚被价表、realm、日志判废/采纳失败）时直接返回 None：
    那条路要先付一次全量重折，窗口请求不背它——调用方退回按小时分组的冷
    扫描（同一批行、同一个求和口径，逐字节相同），重折留给 all-time 半与
    预热器（见 _analytics_state_cold）。
    """
    with app._analytics_state_lock:
        if app._analytics_state_cold(realm, pricing_on):
            return None
        state, offset, error = app._analytics_state_ready(realm, pricing_on)
        if error is not None:
            app.log("compute_usage_analytics failed: %s" % error)
            state.update({"maps": app._new_analytics_maps(), "offset": 0, "tail": b"",
                          "days": {}, "days_floor": None, "max_at": 0,
                          "hits": [], "hits_overflow": False})
            return None
        cut_at = None
        if until is not None:
            if until < state["max_at"]:
                # 闭窗口切进桶里：until 必须落在同一套小时格点上、且直到
                # 那一刻没有整秒行，桶才切得出这个窗口。
                if (app._window_hour_key_safe(until) is None
                        or not app._closed_window_edge_ok(state, until)):
                    return None
                cut_at = int(until)
        day_key = app._local_day_key(since)
        if not app._days_cover(state, day_key):
            return None
        lo_i = int(since)
        maps = app._new_analytics_maps()
        for key in sorted(state["days"]):
            if key < day_key:
                continue
            if cut_at is not None and app._day_key_start(key) > cut_at:
                break
            bucket = state["days"][key]
            hours = bucket.get("hours")
            if hours is None:
                return None
            day_at = int(bucket["at"])
            for hour in sorted(hours, key=int):
                sub = hours[hour]
                if int(sub["at"]) != day_at + int(hour) * 3600:
                    return None
                # 格点校验对起点所在那天的每个桶都做（含 at < since 的桶）：
                # 时区偏移不是整小时的夏令时（极少数时区）会让格点整体错开
                # 半小时，错开的桶可能横跨起点、把 at >= since 的行关在里面
                # ——跳过它就会漏行，所以宁可整个窗口退回扫描。
                if (int(sub["at"]) - lo_i) % 3600:
                    return None
                if int(sub["at"]) < lo_i:
                    continue
                if cut_at is not None and int(sub["at"]) >= cut_at:
                    # 闭窗口：until 那一刻归后一桶（桶按 at 严格切分），
                    # 只取 at < until 的桶；那一刻有整秒行时上面已经退回。
                    break
                app._add_analytics_window_maps(maps, sub)
    app._usage_cache_maybe_save("analytics", offset)
    return maps


def _analytics_window(realm, since, until, stop_at, pricing_on):
    """窗口半 analytics：对齐窗口由日桶/小时桶相加，其余保持整段扫描。

    与 _usage_snapshot_window 同一条规矩，外加一层小时桶：起点是本地午夜、
    终点开放或也是本地午夜的窗口拆得成整天的并集；起点落在整小时的其它窗口
    （自定义区间）拆得成整小时的并集，由 analytics 自己的小时层回答（见
    「小时层」一节）；其余一律保持整段扫描。闭窗口的右边界按「at < until
    的桶」切，那一刻有整秒行时退回扫描（见 _closed_window_edge_ok）。
    """
    day_key = app._window_day_key_safe(since)
    until_day = None if until is None else app._window_day_key_safe(until)
    if (day_key is not None and app._usage_day_buckets_enabled()
            and (until is None or until_day is not None)):
        maps = app._analytics_window_from_days(realm, day_key, until, pricing_on)
        if maps is not None:
            return maps
        # 日桶没盖住窗口起点：冷路径现折一份按日分组的窗口半，口径一致。
        return app._scan_usage_analytics_window_days(realm, since, until, stop_at,
                                                 pricing_on)
    if app._window_hour_aligned(since) and app._usage_day_buckets_enabled():
        maps = app._analytics_window_from_hours(realm, since, until, pricing_on)
        if maps is not None:
            return maps
        # 小时层没盖住：冷路径现折一份按小时分组的窗口半，口径与小时层一致。
        if (not getattr(app._usage_scan_local, "board_window", False)
                or until is None or app._window_hour_aligned(until)):
            return app._scan_usage_analytics_window_hours(realm, since, until, stop_at,
                                                      pricing_on)
    if not getattr(app._usage_scan_local, "board_window", False):
        return app._scan_usage_analytics_window(realm, since, until, stop_at=stop_at,
                                            pricing_on=pricing_on)
    with app._analytics_state_lock:
        state = app._analytics_state.get(realm)
        parts = (app._usage_day_window_parts(state, since, until)
                 if state is not None and state["offset"] == stop_at else None)
        if parts is not None:
            whole, edges = parts
            maps = app._new_analytics_maps()
            for day in whole:
                app._add_analytics_window_maps(maps, day)
    if parts is not None:
        for lo, hi in edges:
            app._add_analytics_window_maps(maps, app._scan_usage_analytics_window(
                realm, lo, hi, stop_at=stop_at, pricing_on=pricing_on))
        return maps
    return app._scan_usage_analytics_window(realm, since, until, stop_at=stop_at,
                                        pricing_on=pricing_on)


def _scan_usage_analytics_window(realm, since, until, stop_at=None, pricing_on=None):
    """One pass over the log, folding only the rows inside the window.

    The all-time half is not rebuilt here - it comes from the incremental fold
    - and the read stops where that fold stopped, so both halves of the
    payload describe the same bytes even when a row lands mid-rebuild.

    价表在这里取一次（与 all-time 折叠同一条口径），传给折叠当行级记忆的
    代次：这次窗口扫描里的行可以和 all-time 半共享定价结果。
    """
    pricing = app._pricing_inputs(pricing_on)
    maps = app._new_analytics_maps()

    def fold(row):
        # Same bounds as /usage and /usage/perf, so the three readers agree on
        # what the selected range contains.
        at = row.get("at", 0)
        if since is not None and at < since:
            return
        if until is not None and at > until:
            return
        app._fold_usage_analytics(row, realm, maps, app._ANALYTICS_WINDOW, pricing_on,
                              pricing=pricing)

    _, error = app._scan_usage_from(
        0, fold, stop_at=stop_at,
        skip=lambda line: app._line_outside_window(line, since, until),
        skip_raw=lambda raw: app._line_outside_window_bytes(raw, since, until),
        bounds=(since, until))
    if error is not None:
        app.log("compute_usage_analytics failed: %s" % error)
    return maps


def _copy_analytics_models(models):
    """Copy one {model: {...}} bucket; its inner dicts are only ever read."""
    return {mid: dict(entry) for mid, entry in models.items()}


def _copy_analytics_all_time(maps):
    """A private copy of the cached all-time maps.

    The payload build decorates what it is given (finalize writes the
    derived ratios into the stat dicts) and the cached fold keeps growing
    under a concurrent refresh, so the caller gets a copy taken while the
    state lock is held rather than a live view of it.
    """
    out = {"summary": dict(maps["summary"]), "accts": {}, "models": {}, "keys": {}}
    for uid, entry in maps["accts"].items():
        copy = dict(entry)
        copy["all_time"] = dict(entry["all_time"])
        copy["all_models"] = app._copy_analytics_models(entry["all_models"])
        out["accts"][uid] = copy
    for m_id, entry in maps["models"].items():
        out["models"][m_id] = {"model": m_id, "all_time": dict(entry["all_time"])}
    for k_id, km in maps["keys"].items():
        copy = dict(km)
        copy["all_time"] = dict(km["all_time"])
        copy["all_models"] = app._copy_analytics_models(km["all_models"])
        out["keys"][k_id] = copy
    return out


def _merge_analytics_halves(all_maps, win_maps):
    """Combine the cached all-time fold with the windowed one.

    `win_maps` is `all_maps` itself when no range was selected - every row is
    inside an open window, so the windowed half is the all-time fold over
    again. The halves are copied apart in that case, which is what a second
    pass would have produced without the second pass, and it keeps a caller
    that mutates one half out of the other (and out of the cache).

    An entry only the windowed half knows cannot exist: the windowed pass
    stops where the all-time fold stopped, so every row it saw is already in
    there.
    """
    shared = win_maps is all_maps
    acct_map = {}
    for uid, entry in all_maps["accts"].items():
        win = win_maps["accts"].get(uid)
        if shared:
            window_stat = dict(entry["all_time"])
            window_models = app._copy_analytics_models(entry["all_models"])
        elif win is None:
            window_stat = app._new_analytics_stat()
            window_models = {}
        else:
            window_stat = win["window"]
            window_models = win["window_models"]
        acct_map[uid] = {
            "uid": uid,
            "nickname": uid,
            "realm": entry["realm"],
            "domain": "",
            "window": window_stat,
            "all_time": dict(entry["all_time"]),
            "window_models": window_models,
            "all_models": app._copy_analytics_models(entry["all_models"]),
        }
    model_map = {}
    for m_id, entry in all_maps["models"].items():
        stat = entry["all_time"]
        win = win_maps["models"].get(m_id)
        if shared:
            window_stat = dict(stat)
        elif win is None:
            window_stat = app._new_analytics_model_stat()
        else:
            window_stat = win["window"]
        model_map[m_id] = {"model": m_id, "window": window_stat,
                           "all_time": dict(stat)}
    key_map = {}
    for k_id, km in all_maps["keys"].items():
        win = win_maps["keys"].get(k_id)
        if shared:
            window_stat = dict(km["all_time"])
            window_models = app._copy_analytics_models(km["all_models"])
        elif win is None:
            window_stat = app._new_analytics_stat()
            window_models = {}
        else:
            window_stat = win["window"]
            window_models = win["window_models"]
        key_map[k_id] = {
            "key": k_id,
            "window": window_stat,
            "all_time": dict(km["all_time"]),
            "window_models": window_models,
            "all_models": app._copy_analytics_models(km["all_models"]),
            "realms": dict(km["realms"]),
            "last_at": km["last_at"],
        }
    return {"summary": dict(all_maps["summary"]),
            "window_summary": (dict(all_maps["summary"]) if shared
                               else win_maps["summary"]),
            "accts": acct_map, "models": model_map, "keys": key_map}


def _add_analytics_stat(dst, src):
    """Field-wise sum of two _new_analytics_stat() dicts, in place."""
    for field, value in src.items():
        if isinstance(value, (int, float)):
            dst[field] += value
