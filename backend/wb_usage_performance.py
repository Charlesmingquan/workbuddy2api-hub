"""Latency statistics and daily limits. See wb_proxy for runtime composition."""

from collections import OrderedDict, deque
import hashlib
import json
import os
import threading
import time
import wb_ledger
import wb_pricing
import wb_settings
import wb_stats_alias
import wb_time
import wb_usage_io
import wb_usage_sqlite


def initialize(runtime):
    global app
    app = runtime
    app._perf_cache = {}
    app._perf_lock = threading.Lock()
    # ---------------------------------------------------------------------------
    # perf 的增量样本（T2）
    #
    # perf_stats 每次重建都要重读日志末尾 sample 行、逐行 json.loads、把每一行的
    # 五个数值往全局与三层模型桶各 append 一次，最后每个桶排序求分位。真机
    # 558ms/次，TTL 15 秒——面板开着就是每 15 秒付一次。
    #
    # 这里按 (sample, realm, 窗口) 各记一份**环形样本状态**：
    #   ring     最近 sample 条非空行各自的折叠结果（含尾部半行，deque，手工淘汰）
    #   agg      这些行对聚合的贡献：全局计数 + 五个数值双端队列 + 三层模型桶
    #   offset   已经折到日志的哪个字节；key/tail 是那条前缀的身份证明
    # 于是 TTL 过期后的重建只把 offset 之后的新行并进来、把滑出样本的行撤出去，
    # 不再重读也不再重新解析；位置校验不过（截断 / 换文件 / 同尺寸重写）才从
    # 日志尾部的样本重建一次。
    #
    # 口径一个都没动：sample 仍是"最近 sample 行"（不是时间窗）、sample_capped
    # 仍表示 tail 被截断、realm/窗口预过滤与分位口径照旧（分位始终从原始样本算，
    # D6）；三层桶的存在与顺序、成功率的算法、sample_from 的取值规则全部照抄
    # _perf_stats_uncached。这份状态**不落盘**（清单 §1.5：重启付一次冷扫即可，
    # 落盘会让 checkpoint 涨几百 KB）。
    app._perf_state = {}
    # 面板实际用到的键就两三个（`?realm=` 一个、带窗口的一个），多出来的按最近
    # 使用淘汰，免得用户来回切 range 时状态无限堆积。单份状态的内存与 sample 成
    # 正比（本机实测：sample=5000 的环+聚合 ≈ 3.4MB，20000 ≈ 13MB），所以上限压
    # 到 4 份——面板的键数装得下，最坏内存 ~14MB；淘汰只是下次重建一次，不影响
    # 任何输出。
    app._PERF_STATE_MAX = 4
    # ring 条目的形状，见 _perf_line_entry：短元组 = 不贡献聚合的行。
    app._PERF_REC_LEN = 10
    app._snap_cache = {}
    app._snap_lock = threading.Lock()
    # The dashboard polls every 5s. A TTL shorter than the poll interval makes
    # every other poll do the full uncached scan; 15s means at most one rebuild
    # per three polls while the numbers stay a few seconds stale at worst.
    app._STATS_TTL = float(os.environ.get("WB_STATS_TTL", 15))
    # ---------------------------------------------------------------------------
    # Daily usage counters
    #
    # The upstream caps a free window at a fixed token budget (code 6004), and by
    # the time it answers 429 the window is already spent. This counter lets the
    # operator park an account at a threshold instead: usage.jsonl is folded into
    # uid -> tokens-since-local-midnight, plus two sibling views of the same rows
    # - uid -> credit spent today (the daily credit guard) and
    # uid -> {model: tokens} (the per-model daily guard).
    # AccountPool.apply_daily_token_limit() / apply_daily_credit_limit() /
    # apply_model_daily_token_limit() copy the numbers onto the accounts and
    # ready() refuses them, so the next request rotates to another account. The
    # scan is incremental (byte offset + per-day totals), so the hot path only
    # reads rows that arrived since the last scan.
    # ---------------------------------------------------------------------------
    app._daily_usage = {"day": "", "totals": None, "credits": None, "models": None,
                    "keytokens": None,
                    "offset": 0, "at": 0.0,
                    # See _scan_daily_usage's caller: (size, dev, inode) of the log
                    # the cached offset was taken against, plus the 64 bytes just
                    # before it. Without these a rewritten-then-regrown log (log
                    # rotation with copytruncate) looked like a plain append.
                    "key": None, "tail": None}
    app._daily_usage_lock = threading.Lock()


def _pct(values, q):
    """Nearest-rank percentile (no interpolation) - good enough for latency."""
    if not values:
        return None
    ordered = sorted(values)
    idx = int(round((q / 100.0) * (len(ordered) - 1)))
    return ordered[max(0, min(len(ordered) - 1, idx))]


def _perf_block(vals):
    """One metric's summary block, straight from the raw samples.

    D6 要求分位永远从原始样本算（不许聚合近似），所以这里收的是一串原始数值
    ——list 或 deque 都行（增量样本用 deque 做并入/滑出）。排序一次喂三个分位；
    avg 与 max 仍读原序列，于是浮点求和的顺序、以及 avg 的最后一位，与逐次
    排序的旧写法逐位相同。
    """
    if not vals:
        return None
    ordered = sorted(vals)
    count = len(ordered)

    def rank(q):
        idx = int(round((q / 100.0) * (count - 1)))
        return ordered[max(0, min(count - 1, idx))]

    return {
        "avg": round(sum(vals) / count, 1),
        "p50": rank(50),
        "p90": rank(90),
        "p99": rank(99),
        "max": max(vals),
        "samples": count,
    }


def _stats_settings():
    """一次面板扫描只读一份 settings；别名、估价与缓存签名同源。"""
    existing = getattr(app._usage_scan_local, "stats", None)
    if existing is not None:
        return existing
    data = wb_settings.load(app.ACCOUNTS_DIR)
    pricing_on = wb_pricing.pricing_enabled(app.ACCOUNTS_DIR, settings=data)
    aliases = wb_settings.stats_model_aliases(app.ACCOUNTS_DIR, settings=data)
    estimate = bool(pricing_on and wb_settings.codearts_pricing_estimate_enabled(
        app.ACCOUNTS_DIR, settings=data))
    raccoon_estimate = bool(pricing_on and wb_settings.raccoon_pricing_estimate_enabled(
        app.ACCOUNTS_DIR, settings=data))
    payload = json.dumps({"aliases": aliases, "pricing": pricing_on,
                          "estimate": estimate,
                          "raccoon_estimate": raccoon_estimate}, ensure_ascii=True,
                         sort_keys=True, separators=(",", ":"))
    return {"pricing_on": pricing_on, "aliases": aliases, "estimate": estimate,
            "raccoon_estimate": raccoon_estimate,
            "key": hashlib.sha256(payload.encode("ascii")).hexdigest()}


def _stats_scan(stats=None):
    """Share one immutable settings snapshot with every fold in this thread."""
    existing = getattr(app._usage_scan_local, "stats", None)
    if existing is not None:
        return existing, False
    stats = app._stats_settings() if stats is None else stats
    app._usage_scan_local.stats = stats
    return stats, True


def _pricing_aliases(pricing):
    return pricing[4] if pricing is not None and len(pricing) > 4 else None


def _pricing_estimate(pricing):
    return bool(pricing[5]) if pricing is not None and len(pricing) > 5 else False


def _pricing_stats_key(pricing):
    return pricing[6] if pricing is not None and len(pricing) > 6 else None


def _perf_stats_scope(sample, realm, range, since, until, stats=None):
    """(过滤用的 realm, since, until, 缓存键) —— perf_stats() 与它的 ETag 共用。

    抽出来只为一件事：取数和派生 ETag 必须走**同一套**键。两边各写一份的话，
    只要有一处不同（比如一处 realm_scope、一处原始 realm），tag 就会落到另一条
    缓存条目上，客户端拿到的是一个不描述当前响应体的校验符。
    """
    r = app.realm_scope(realm, app.CURRENT_REALM)
    lo, hi = app.range_window(range, since, until)
    try:
        # The key carries the resolved bounds rather than a today/all flag:
        # this week and this month overlap, so a flag cannot tell them apart
        # and one window's latency would be served under the other's label.
        key = (int(sample), r or "all",
               lo if lo is not None else -1, hi if hi is not None else -1,
               (stats or app._stats_settings())["key"])
    except Exception:
        key = (5000, r or "all",
               lo if lo is not None else -1, hi if hi is not None else -1,
               (stats or app._stats_settings())["key"])
    return r, lo, hi, key


def perf_stats(sample=5000, realm=None, ttl=None, range=None, since=None, until=None):
    """Cached wrapper: parsing thousands of rows is CPU-heavy, and the
    dashboard polls this endpoint every few seconds.

    Rebuilds under the lock so a burst of pollers cannot each start their own
    scan of the log. The rebuild itself is incremental: _perf_stats_incremental
    keeps a ring of the last `sample` rows per (sample, realm, window) key and
    only folds the bytes appended since the last rebuild (see there)."""
    ttl = app._STATS_TTL if ttl is None else ttl
    stats = app._stats_settings()
    r, lo, hi, key = app._perf_stats_scope(sample, realm, range, since, until, stats)
    now = time.time()
    with app._perf_lock:
        hit = app._perf_cache.get(key)
        if hit is not None and (now - hit[0]) < ttl:
            return hit[1]
        data = app._perf_stats_incremental(key, key[0], r, lo, hi, stats=stats)
        # Cap distinct custom time ranges even when the source never changes.
        app._perf_cache.pop(key, None)
        while len(app._perf_cache) >= 16:
            app._perf_cache.pop(next(iter(app._perf_cache)))
        app._perf_cache[key] = (time.time(), data)
    return data


def perf_stats_etag(sample=5000, realm=None, range=None, since=None, until=None):
    """perf_stats() 当前缓存条目的 ETag；条目还不存在时返回 None。

    _json_cached() 会在取数前后各调用一次并比对，两次一致才把 tag 发出去
    （见那里的注释）。所以这里只回答"此刻这条缓存条目的戳是什么"，调用方不需要
    自己安排调用顺序。
    """
    _r, _lo, _hi, key = app._perf_stats_scope(sample, realm, range, since, until)
    with app._perf_lock:
        hit = app._perf_cache.get(key)
    if hit is None:
        return None
    return app._cache_etag("perf", repr(key), hit[0])


def _perf_stats_uncached(sample=5000, realm=None, since=None, until=None, stats=None):
    """Latency percentiles + derived rates, computed from the JSONL log."""
    aliases = (stats or app._stats_settings())["aliases"]
    ttfts, gens, walls, rates, hits, tok_rates = [], [], [], [], [], []
    total = ok = err = aborted = 0
    # 按模型聚合性能指标
    m_buckets = {}
    # Same aggregation keyed by (model, realm), so the metrics table can
    # report a model's latency per exit when it ran through both.
    mr_buckets = {}
    # And keyed by (model, realm, account), so two accounts on one exit can
    # be shown as separate rows.
    ma_buckets = {}
    # 只读日志末尾 sample 行：原先 readlines() 会把整个日志读成字符串列表
    rows = [raw.decode("utf-8", "replace") for raw in app._tail_lines(app.USAGE_LOG, sample)]
    # The tail read stops at `sample` lines, so a window wider than the sample
    # is only described by its newest requests. Both facts are reported so the
    # matrix can say the latency columns cover a partial slice instead of
    # presenting them as the whole window.
    sample_capped = len(rows) >= sample
    sample_from = None
    for line in rows:
        line = line.strip()
        if not line:
            continue
        # 廉价窗口预过滤（复用 _line_outside_window）：解析前的子串检查就能
        # 证明落在窗口外的行不再付 json.loads 的钱。它只丢「下面的窗口判断
        # 本来也会丢」的行，聚合口径一个数都不变；无窗口的调用（since/until
        # 全空）连检查都不做，因此一分钱都不多花。sample_from 还没定下来的
        # 时候也不过滤——第一行解析出来的 at 就是 sample_from 的值，跳过解析
        # 会让它变成窗口内第一行的时间戳，报告的范围就跟着变了。
        if (since or until) and sample_from is not None and \
                app._line_outside_window(line, since or None, until or None):
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if sample_from is None:
            sample_from = r.get("at")
        if realm and not app.row_matches_realm(r, realm):
            continue
        # Same window as the usage snapshot, so the latency and speed columns
        # of the matrix describe the same requests as its token columns.
        at = r.get("at") or 0
        if since and at < since:
            continue
        if until and at > until:
            continue
        total += 1
        outcome = app.row_outcome(r)
        # Every row reaches the model bucket, whatever its outcome, so a model
        # that only ever saw cancellations still shows up with a zero success
        # count instead of silently vanishing from the per-model table.
        m_id = wb_stats_alias.canonical(r.get("model"), table=aliases) or "unknown"
        r_realm = app.row_realm(r)
        mb = m_buckets.setdefault(m_id, {"total": 0, "ok": 0, "err": 0, "aborted": 0,
                                        "ttfts": [], "gens": [], "walls": [],
                                        "tok_rates": [], "hits": []})
        rb = mr_buckets.setdefault(m_id, {}).setdefault(
            r_realm, {"total": 0, "ok": 0, "err": 0, "aborted": 0,
                      "ttfts": [], "gens": [], "walls": [],
                      "tok_rates": [], "hits": []})
        ab = ma_buckets.setdefault(m_id, {}).setdefault(r_realm, {}).setdefault(
            r.get("account") or "(unattributed)",
            {"total": 0, "ok": 0, "err": 0, "aborted": 0,
             "ttfts": [], "gens": [], "walls": [],
             "tok_rates": [], "hits": []})
        mb["total"] += 1
        rb["total"] += 1
        ab["total"] += 1
        # A client that walks away is not a gateway failure, so it counts as
        # neither ok nor err - it gets its own bucket instead of silently
        # dragging the success rate down.
        if outcome == "client_aborted":
            aborted += 1
            for b in (mb, rb, ab):
                b["aborted"] += 1
                if r.get("elapsed_ms"):
                    b["walls"].append(r["elapsed_ms"])
            if r.get("elapsed_ms"):
                walls.append(r["elapsed_ms"])
            continue
        if outcome != "completed":
            err += 1
            for b in (mb, rb, ab):
                b["err"] += 1
                if r.get("elapsed_ms"):
                    b["walls"].append(r["elapsed_ms"])
            if r.get("elapsed_ms"):
                walls.append(r["elapsed_ms"])
            continue
        ok += 1
        for b in (mb, rb, ab):
            b["ok"] += 1
        if r.get("ttft_ms") is not None:
            ttfts.append(r["ttft_ms"])
            for b in (mb, rb, ab):
                b["ttfts"].append(r["ttft_ms"])
        if r.get("gen_ms") is not None:
            gens.append(r["gen_ms"])
            for b in (mb, rb, ab):
                b["gens"].append(r["gen_ms"])
        if r.get("elapsed_ms") is not None:
            walls.append(r["elapsed_ms"])
            for b in (mb, rb, ab):
                b["walls"].append(r["elapsed_ms"])
        tps, hit = wb_usage_sqlite.derived_rates(r)
        if tps:
            tok_rates.append(tps)
            for b in (mb, rb, ab):
                b["tok_rates"].append(tps)
        if hit is not None:
            hits.append(hit)
            for b in (mb, rb, ab):
                b["hits"].append(hit)
    block = app._perf_block
    return {
        "sampled": total,
        # Where the sampled slice starts and whether it was cut short, so a
        # week/month view can admit that its latency columns do not reach back
        # to the window's own start.
        "sample_from": sample_from,
        "sample_capped": sample_capped,
        "success": ok,
        "errors": err,
        "client_aborted": aborted,
        # Success rate is measured against requests the gateway actually
        # finished; client cancellations are reported separately rather than
        # being counted as failures.
        "success_rate_pct": round(ok * 100.0 / (ok + err), 1) if (ok + err) else None,
        "ttft_ms": block(ttfts),
        "generation_ms": block(gens),
        "wall_ms": block(walls),
        "tokens_per_sec": block(tok_rates),
        "cache_hit_pct": block(hits),
        "by_model": {
            mid: {
                "requests": mb["total"],
                "errors": mb["err"],
                "client_aborted": mb.get("aborted", 0),
                "success_rate_pct": round(mb["ok"] * 100.0 / (mb["ok"] + mb["err"]), 1)
                                     if (mb["ok"] + mb["err"]) else None,
                "ttft_ms": block(mb["ttfts"]),
                "generation_ms": block(mb["gens"]),
                "wall_ms": block(mb["walls"]),
                "tokens_per_sec": block(mb["tok_rates"]),
                "cache_hit_pct": block(mb["hits"]),
            } for mid, mb in m_buckets.items()
        },
        "by_model_realm": {
            mid: {
                realm: {
                    "requests": rb["total"],
                    "errors": rb["err"],
                    "client_aborted": rb.get("aborted", 0),
                    "success_rate_pct": round(rb["ok"] * 100.0 / (rb["ok"] + rb["err"]), 1)
                                         if (rb["ok"] + rb["err"]) else None,
                    "ttft_ms": block(rb["ttfts"]),
                    "generation_ms": block(rb["gens"]),
                    "wall_ms": block(rb["walls"]),
                    "tokens_per_sec": block(rb["tok_rates"]),
                    "cache_hit_pct": block(rb["hits"]),
                } for realm, rb in realms.items()
            } for mid, realms in mr_buckets.items()
        },
        "by_model_acct": {
            mid: {
                realm: {
                    acct: {
                        "requests": ab["total"],
                        "errors": ab["err"],
                        "client_aborted": ab.get("aborted", 0),
                        "success_rate_pct": round(ab["ok"] * 100.0 / (ab["ok"] + ab["err"]), 1)
                                             if (ab["ok"] + ab["err"]) else None,
                        "ttft_ms": block(ab["ttfts"]),
                        "generation_ms": block(ab["gens"]),
                        "wall_ms": block(ab["walls"]),
                        "tokens_per_sec": block(ab["tok_rates"]),
                        "cache_hit_pct": block(ab["hits"]),
                    } for acct, ab in accts.items()
                } for realm, accts in realms.items()
            } for mid, realms in ma_buckets.items()
        }
    }


def _perf_new_bucket():
    return {"total": 0, "ok": 0, "err": 0, "aborted": 0,
            "ttfts": deque(), "gens": deque(), "walls": deque(),
            "tok_rates": deque(), "hits": deque()}


def _perf_new_agg():
    return {"total": 0, "ok": 0, "err": 0, "aborted": 0,
            "ttfts": deque(), "gens": deque(), "walls": deque(),
            "tok_rates": deque(), "hits": deque(),
            "m": {}, "mr": {}, "ma": {}}


def _perf_put(vals, value, add, front):
    """一个数值贡献：并入 append，撤销时从对应的那一头弹出。

    环里的行严格按日志顺序进出：滑出样本的是最旧的一行（front），上一轮末尾
    的半行被重折时摘掉的是最新的一行（back）。同一张表的每一头都只对应同一
    行——这正是撤销能 O(1) 做完的原因。
    """
    if add > 0:
        vals.append(value)
    elif front:
        vals.popleft()
    else:
        vals.pop()


def _perf_apply(state, entry, add, front):
    """并入（add=1）或撤销（add=-1）一行对聚合的贡献。

    撤销只做并入做过的那些事：计数减回去、数值表从并进的那一头弹出、桶的
    total 归零就把桶删掉——重建时一个桶存在与否只看样本里还有没有它的行，
    所以"删空桶"正是重建的输出形状；删掉的桶后来再有行进来会重新建在末尾，
    位置与重建时的"第一次出现"一致（旧行都滑出去了，新行就是它现在最早的
    一行）。判定条件与 _perf_stats_uncached 的逐行循环逐句对应：
    elapsed 走真值判断、ttft/cache_hit 走 is not None、tokens_per_sec 走真值。
    """
    if entry is None or len(entry) < app._PERF_REC_LEN:
        return
    _at, m_id, r_realm, acct, outcome, elapsed, ttft, gen, tps, hit = entry
    agg = state["agg"]
    if add > 0:
        mb = agg["m"].get(m_id)
        if mb is None:
            mb = agg["m"][m_id] = app._perf_new_bucket()
        realms = agg["mr"].get(m_id)
        if realms is None:
            realms = agg["mr"][m_id] = {}
        rb = realms.get(r_realm)
        if rb is None:
            rb = realms[r_realm] = app._perf_new_bucket()
        accts = agg["ma"].get(m_id)
        if accts is None:
            accts = agg["ma"][m_id] = {}
        by_realm = accts.get(r_realm)
        if by_realm is None:
            by_realm = accts[r_realm] = {}
        ab = by_realm.get(acct)
        if ab is None:
            ab = by_realm[acct] = app._perf_new_bucket()
    else:
        mb = agg["m"][m_id]
        rb = agg["mr"][m_id][r_realm]
        ab = agg["ma"][m_id][r_realm][acct]
    agg["total"] += add
    for b in (mb, rb, ab):
        b["total"] += add
    # A client that walks away is not a gateway failure: it gets its own
    # bucket instead of dragging the success rate down (same split as the
    # full-scan path).
    if outcome == "client_aborted":
        agg["aborted"] += add
        for b in (mb, rb, ab):
            b["aborted"] += add
            if elapsed:
                app._perf_put(b["walls"], elapsed, add, front)
        if elapsed:
            app._perf_put(agg["walls"], elapsed, add, front)
    elif outcome != "completed":
        agg["err"] += add
        for b in (mb, rb, ab):
            b["err"] += add
            if elapsed:
                app._perf_put(b["walls"], elapsed, add, front)
        if elapsed:
            app._perf_put(agg["walls"], elapsed, add, front)
    else:
        agg["ok"] += add
        for b in (mb, rb, ab):
            b["ok"] += add
        if ttft is not None:
            app._perf_put(agg["ttfts"], ttft, add, front)
            for b in (mb, rb, ab):
                app._perf_put(b["ttfts"], ttft, add, front)
        if gen is not None:
            app._perf_put(agg["gens"], gen, add, front)
            for b in (mb, rb, ab):
                app._perf_put(b["gens"], gen, add, front)
        if elapsed is not None:
            app._perf_put(agg["walls"], elapsed, add, front)
            for b in (mb, rb, ab):
                app._perf_put(b["walls"], elapsed, add, front)
        if tps:
            app._perf_put(agg["tok_rates"], tps, add, front)
            for b in (mb, rb, ab):
                app._perf_put(b["tok_rates"], tps, add, front)
        if hit is not None:
            app._perf_put(agg["hits"], hit, add, front)
            for b in (mb, rb, ab):
                app._perf_put(b["hits"], hit, add, front)
    if add < 0:
        if not mb["total"]:
            del agg["m"][m_id]
        if not rb["total"]:
            del agg["mr"][m_id][r_realm]
            if not agg["mr"][m_id]:
                del agg["mr"][m_id]
        if not ab["total"]:
            del agg["ma"][m_id][r_realm][acct]
            if not agg["ma"][m_id][r_realm]:
                del agg["ma"][m_id][r_realm]
            if not agg["ma"][m_id]:
                del agg["ma"][m_id]


def _perf_at_token(line):
    """预过滤认可的写法里 at 的浮点值（读不到就 None）。

    _line_outside_window 判定为"窗外"的行，其形状已经被它逐条核过：以
    `{"at": ` 开头、值以逗号收尾、值是浮点字面量、后面没有第二个 "at" 键。
    所以这里读到的值与 json.loads 会给的值相同（json 对带小数点/指数的记号
    也走 float()）。只给窗口预过滤跳过的行记 sample_from 用——那些行不解析，
    但旧实现里"样本最老的那一行"会被解析，它的 at 就是 sample_from。
    """
    if not line.startswith(app._AT_PREFIX):
        return None
    end = line.find(",", len(app._AT_PREFIX))
    if end < 0:
        return None
    token = line[len(app._AT_PREFIX):end]
    if "." not in token and "e" not in token and "E" not in token:
        return None
    try:
        return float(token)
    except ValueError:
        return None


def _perf_line_entry(state, line):
    """把一行日志折成 ring 条目（与 _perf_stats_uncached 的逐行循环逐句对应）。

    返回：
      None      这一行没有可用的行数据（坏 JSON，或被窗口预过滤掉且读不出 at）
      (at,)     解析成功但被 realm / 窗口过滤掉——或被窗口预过滤跳过（at 取自
                它自己声明的值）：不贡献聚合，但仍决定 sample_from。旧实现里
                样本最老的那一行无论窗口如何都会被解析，所以被预过滤掉的行也
                要留下 at。
      (at, model, realm, account, outcome, elapsed, ttft, gen, tps, hit)
                通过全部过滤，计入聚合（10 元组，_PERF_REC_LEN）
    """
    since = state["since"]
    until = state["until"]
    realm = state["realm"]
    # 与旧实现同一道廉价预过滤：它只丢"下面的窗口判断本来也会丢"的行。
    # 旧实现的开关是 sample_from is not None（= 样本里已经有一行的 at 非空），
    # 这里用环里 at 非空的行数 n_at 表达同一件事。
    #
    # 多一道 line.endswith("}")：预过滤跳过的行也要记下它声明的 at（供
    # sample_from 用），但一条写了一半的行（尾部没换行、JSON 也没写完）不该
    # 因此报出一个旧实现给不出的 sample_from——完整行才走跳过分支，其余照旧
    # 落到 json.loads 上（坏 JSON 仍然是 None）。完整对象行总是以 } 收尾，
    # 所以这道判断不改变任何合法行省下的解析。
    if (since or until) and state["n_at"] and line.endswith("}") and \
            app._line_outside_window(line, since or None, until or None):
        return (app._perf_at_token(line),)
    try:
        r = json.loads(line)
    except Exception:
        return None
    at = r.get("at")
    if realm and not app.row_matches_realm(r, realm):
        return (at,)
    at_value = at or 0
    if since and at_value < since:
        return (at,)
    if until and at_value > until:
        return (at,)
    tps, hit = wb_usage_sqlite.derived_rates(r)
    return (at, wb_stats_alias.canonical(r.get("model"), table=state.get("aliases")) or "unknown", app.row_realm(r),
            r.get("account") or "(unattributed)", app.row_outcome(r),
            r.get("elapsed_ms"), r.get("ttft_ms"), r.get("gen_ms"),
            tps, hit)


def _perf_drop_oldest(state):
    """滑出环里最旧的一行（含它对聚合的贡献）。"""
    old = state["ring"].popleft()
    if old is not None and old[0] is not None:
        state["n_at"] -= 1
    app._perf_apply(state, old, -1, True)


def _perf_push(state, line):
    """把一行并进环：先腾位置，再折行、并入。

    腾位置放在折行之前——旧实现的窗口预过滤开关是"当前样本里已经有行的 at
    非空"，滑出样本的行不再算数。若先折行再淘汰，新行就可能被预过滤掉一行
    "在旧样本里不算、在新样本里却是第一行"的数据，sample_from 会跟着变。
    """
    sample = state["sample"]
    if sample <= 0:
        return
    ring = state["ring"]
    while len(ring) >= sample:
        app._perf_drop_oldest(state)
    entry = app._perf_line_entry(state, line)
    if entry is not None and entry[0] is not None:
        state["n_at"] += 1
    app._perf_apply(state, entry, 1, False)
    ring.append(entry)


def _perf_pop_last(state):
    """摘掉环尾的条目（上一轮的半行，重折前先撤掉它的贡献）。"""
    ring = state["ring"]
    if not ring:
        return
    old = ring.pop()
    if old is not None and old[0] is not None:
        state["n_at"] -= 1
    app._perf_apply(state, old, -1, False)


def _perf_fold(state):
    """把日志 offset 之后的新行并进状态；尾部半行作为样本的最后一行并进去。

    字节纪律与 _count_usage_scan 一致：整行推进、半行不推进 offset（内容随时
    可能被写完整，下次从同一位置按完整内容重折）。但半行在**样本**里算一行
    ——_tail_lines 就是这么数的（它把末尾没有换行的残余当一行）——所以它进环，
    只是每次重折前先摘掉上一轮那一份。

    返回"样本变没变"：没变时渲染可以整段跳过（0 新字节的 TTL 重算就是这条路）。
    """
    ring = state["ring"]
    if state["pending"]:
        app._perf_pop_last(state)
        state["pending"] = False
    offset = state["offset"]
    pending_raw = None
    try:
        with app._open_usage_or_file() as fh:
            fh.seek(offset)
            while True:
                raw = fh.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    pending_raw = raw
                    break
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    app._perf_push(state, line)
                offset += len(raw)
    except FileNotFoundError:
        pass
    except OSError as exc:
        app.log("perf incremental read failed: %s" % exc)
    changed = offset != state["offset"] or pending_raw != state["pending_raw"]
    state["offset"] = offset
    state["pending_raw"] = pending_raw
    if pending_raw is not None and pending_raw.strip() and state["sample"] > 0:
        line = pending_raw.decode("utf-8", "replace").strip()
        if line:
            app._perf_push(state, line)
            state["pending"] = True
    return changed


def _perf_payload(state):
    """把环形样本的聚合渲染成载荷（键序与字段与旧实现逐字一致）。

    输出里三层桶的顺序 = 各桶在样本里**第一次出现**的顺序（整段重扫时天然
    如此）。增量维护这个顺序要在每次淘汰时重排，比这里一趟扫描还贵；所以
    渲染时扫一遍环把顺序还原出来——只读环、不解析，而且桶都见齐就停。
    """
    agg = state["agg"]
    order = {}          # model -> realm -> account（插入序 = 第一次出现序）
    sample_from = None
    want = len(agg["m"])
    for realms in agg["mr"].values():
        want += len(realms)
    for realms in agg["ma"].values():
        for accts in realms.values():
            want += len(accts)
    seen = 0
    for entry in state["ring"]:
        if entry is None:
            continue
        if sample_from is None and entry[0] is not None:
            sample_from = entry[0]
        if len(entry) < app._PERF_REC_LEN:
            continue
        realms = order.get(entry[1])
        if realms is None:
            realms = order[entry[1]] = {}
            seen += 1
        accts = realms.get(entry[2])
        if accts is None:
            accts = realms[entry[2]] = {}
            seen += 1
        if entry[3] not in accts:
            accts[entry[3]] = None
            seen += 1
        if seen >= want:
            break
    by_model = {}
    by_model_realm = {}
    by_model_acct = {}
    for mid, realms in order.items():
        mb = agg["m"][mid]
        by_model[mid] = {
            "requests": mb["total"],
            "errors": mb["err"],
            "client_aborted": mb["aborted"],
            "success_rate_pct": round(mb["ok"] * 100.0 / (mb["ok"] + mb["err"]), 1)
                                 if (mb["ok"] + mb["err"]) else None,
            "ttft_ms": app._perf_block(mb["ttfts"]),
            "generation_ms": app._perf_block(mb["gens"]),
            "wall_ms": app._perf_block(mb["walls"]),
            "tokens_per_sec": app._perf_block(mb["tok_rates"]),
            "cache_hit_pct": app._perf_block(mb["hits"]),
        }
        realm_out = {}
        acct_out = {}
        for realm, accts in realms.items():
            rb = agg["mr"][mid][realm]
            realm_out[realm] = {
                "requests": rb["total"],
                "errors": rb["err"],
                "client_aborted": rb["aborted"],
                "success_rate_pct": round(rb["ok"] * 100.0 / (rb["ok"] + rb["err"]), 1)
                                     if (rb["ok"] + rb["err"]) else None,
                "ttft_ms": app._perf_block(rb["ttfts"]),
                "generation_ms": app._perf_block(rb["gens"]),
                "wall_ms": app._perf_block(rb["walls"]),
                "tokens_per_sec": app._perf_block(rb["tok_rates"]),
                "cache_hit_pct": app._perf_block(rb["hits"]),
            }
            accts_out = {}
            for acct in accts:
                ab = agg["ma"][mid][realm][acct]
                accts_out[acct] = {
                    "requests": ab["total"],
                    "errors": ab["err"],
                    "client_aborted": ab["aborted"],
                    "success_rate_pct": round(ab["ok"] * 100.0 / (ab["ok"] + ab["err"]), 1)
                                         if (ab["ok"] + ab["err"]) else None,
                    "ttft_ms": app._perf_block(ab["ttfts"]),
                    "generation_ms": app._perf_block(ab["gens"]),
                    "wall_ms": app._perf_block(ab["walls"]),
                    "tokens_per_sec": app._perf_block(ab["tok_rates"]),
                    "cache_hit_pct": app._perf_block(ab["hits"]),
                }
            acct_out[realm] = accts_out
        by_model_realm[mid] = realm_out
        by_model_acct[mid] = acct_out
    return {
        "sampled": agg["total"],
        # Where the sampled slice starts and whether it was cut short, so a
        # week/month view can admit that its latency columns do not reach back
        # to the window's own start.
        "sample_from": sample_from,
        "sample_capped": len(state["ring"]) >= state["sample"],
        "success": agg["ok"],
        "errors": agg["err"],
        "client_aborted": agg["aborted"],
        # Success rate is measured against requests the gateway actually
        # finished; client cancellations are reported separately rather than
        # being counted as failures.
        "success_rate_pct": round(agg["ok"] * 100.0 / (agg["ok"] + agg["err"]), 1)
                             if (agg["ok"] + agg["err"]) else None,
        "ttft_ms": app._perf_block(agg["ttfts"]),
        "generation_ms": app._perf_block(agg["gens"]),
        "wall_ms": app._perf_block(agg["walls"]),
        "tokens_per_sec": app._perf_block(agg["tok_rates"]),
        "cache_hit_pct": app._perf_block(agg["hits"]),
        "by_model": by_model,
        "by_model_realm": by_model_realm,
        "by_model_acct": by_model_acct,
    }


def _log_complete_frontier(path=None):
    """最后一个换行之后的字节偏移：整行折叠从这里开始。

    日志的尾巴可能是写了一半的一行（没有换行符），它算样本的一行但不算已折
    的字节——offset 停在这里，等它写完整再从同一位置重折。向前找换行只在
    冷路径（或位置校验作废）上做，通常第一次读就命中。
    """
    path = path or app.USAGE_LOG
    try:
        size = app._usage_log_key()[0] if path == app.USAGE_LOG else os.path.getsize(path)
    except OSError:
        return 0
    chunk = 256 * 1024
    pos = size
    try:
        with app._open_usage_or_file(path) as fh:
            while pos > 0:
                step = min(chunk, pos)
                pos -= step
                fh.seek(pos)
                idx = fh.read(step).rfind(b"\n")
                if idx >= 0:
                    return pos + idx + 1
    except OSError:
        return 0
    return 0


def _perf_rebuild(key, sample, realm, since, until, stats=None):
    """冷启动 / 位置校验不过：从日志尾部的 sample 行重建环形状态。"""
    state = {"sample": sample, "realm": realm, "since": since, "until": until,
             "key": None, "offset": 0, "tail": b"", "ring": deque(),
             "n_at": 0, "pending": False, "pending_raw": None,
             "aliases": (stats or app._stats_settings())["aliases"],
             "agg": app._perf_new_agg(), "at": 0.0,
             "dirty": True, "payload": None}
    raw_lines = app._tail_lines(app.USAGE_LOG, sample)
    frontier = app._log_complete_frontier()
    try:
        size = app._usage_log_key()[0]
    except OSError:
        size = 0
    pending_raw = None
    if size > frontier:
        try:
            with app._open_usage_or_file() as fh:
                fh.seek(frontier)
                pending_raw = fh.read()
        except OSError:
            pending_raw = None
    # 尾部半行由 _tail_lines 算进样本的最后一行（末尾残余非空白时），这里把它
    # 从"完整行"里摘出来单独折——下面 offset 停在它前面，重折路径与它一致。
    if raw_lines and pending_raw is not None and raw_lines[-1] == pending_raw:
        raw_lines = raw_lines[:-1]
    for raw in raw_lines:
        line = raw.decode("utf-8", "replace").strip()
        if line:
            app._perf_push(state, line)
    state["offset"] = frontier
    if pending_raw is not None and pending_raw.strip() and sample > 0:
        line = pending_raw.decode("utf-8", "replace").strip()
        if line:
            app._perf_push(state, line)
            state["pending"] = True
    state["key"] = app._usage_log_key()
    state["tail"] = app._log_tail_signature(frontier)
    state["at"] = time.time()
    app._perf_state[key] = state
    return state


def _perf_trim_states():
    """状态数超上限时按最近使用淘汰（载荷缓存另有 TTL，不受影响）。"""
    while len(app._perf_state) > app._PERF_STATE_MAX:
        oldest = min(app._perf_state, key=lambda k: app._perf_state[k]["at"])
        del app._perf_state[oldest]


def _perf_stats_incremental(key, sample, realm, since, until, stats=None):
    """perf_stats 的增量重建：输出与 _perf_stats_uncached 逐字节一致。

    必须在 _perf_lock 里调用（perf_stats 就是这么调的，与"重建在锁里做"的
    旧意图一致）：状态与载荷缓存由同一把锁保护。
    """
    try:
        state = app._perf_state.get(key)
        log_key = app._usage_log_key()
        if state is None or not app._log_resume_ok(state, log_key):
            # 没有状态，或日志被截断/换掉/同尺寸重写（P:2525-2540 那套位置
            # 校验）：从尾部样本重建。
            state = app._perf_rebuild(key, sample, realm, since, until, stats=stats)
        else:
            if app._perf_fold(state):
                state["dirty"] = True
            state["key"] = app._usage_log_key()
            state["tail"] = app._log_tail_signature(state["offset"])
        if state["dirty"] or state["payload"] is None:
            # 样本没变就不重渲染：0 新字节的 TTL 重算到此为止（几十微秒），
            # 不再对每个桶重排序求分位。
            state["payload"] = app._perf_payload(state)
            state["dirty"] = False
        payload = state["payload"]
        state["at"] = time.time()
        app._perf_trim_states()
        return payload
    except Exception as exc:
        # 任何意外都退回旧的整段重建：状态作废（不留半折的账），这一次仍然
        # 给出正确载荷；旧实现遇到同样的输入会抛一样的异常，这里不会更差。
        app._perf_state.pop(key, None)
        app.log("perf incremental failed, falling back to full scan: %s" % exc)
        return app._perf_stats_uncached(sample, realm, since=since, until=until, stats=stats)


def _daily_state_copy(source):
    """Copy the cached per-account counters into a fresh scan state.

    Three views of the same rows: uid -> total tokens, uid -> credit spent,
    uid -> {model: tokens}. The copy keeps a later scan from mutating the
    cached dicts in place while readers hold them.
    """
    return {
        "tokens": dict(source.get("totals") or {}),
        "credits": dict(source.get("credits") or {}),
        "models": {k: dict(v) for k, v in (source.get("models") or {}).items()},
        # key 维度的同日用量（API Key 日限量用）。与 uid 视图是同一批行的
        # 两种折叠方式，多这一项不增加任何 I/O。
        "keytokens": dict(source.get("keytokens") or {}),
    }


def _scan_daily_usage(offset, state):
    """Fold rows at/after today's local midnight into `state`.

    Returns (state, new_offset). A line without its trailing newline is left
    for the next scan: rows are appended whole, so a partial tail only means
    this read raced the writer.
    """
    midnight = app._local_midnight()
    if not wb_usage_io.log_key(app.USAGE_LOG)[0]:
        if not wb_ledger.store(app.USAGE_LOG) and not os.path.isfile(app.USAGE_LOG):
            raise FileNotFoundError(app.USAGE_LOG)

    def fold(row):
        if (row.get("at") or 0) < midnight or app.row_outcome(row) == "client_aborted":
            return
        tokens = row.get("total_tokens") or 0
        # Count key usage even if the request failed before selecting an account.
        kid = row.get("key")
        if kid:
            state["keytokens"][kid] = state["keytokens"].get(kid, 0) + tokens
        uid = row.get("account")
        if not uid:
            return
        state["tokens"][uid] = state["tokens"].get(uid, 0) + tokens
        credit = row.get("credit") or 0
        if credit:
            state["credits"][uid] = state["credits"].get(uid, 0.0) + credit
        mid = row.get("model")
        if mid:
            per = state["models"].setdefault(uid, {})
            per[mid] = per.get(mid, 0) + tokens

    offset, error = app._scan_usage_from(
        offset, fold, skip_raw=lambda raw: app._line_outside_window_bytes(raw, midnight, None),
        bounds=(midnight, None), skip_pruned=bool(state.get("_skip_pruned")))
    if error is not None:
        raise error
    return state, offset


def daily_usage_stats(ttl=None):
    """Today's per-account usage folded from the log, cached for `ttl` seconds.

    Returns {"tokens": uid -> tokens, "credits": uid -> credit spent,
    "models": uid -> {model: tokens}}, or None when the log could not be read
    at all; callers keep that distinct from zero so a failed read never parks
    an account.
    """
    ttl = app._STATS_TTL if ttl is None else ttl
    day = wb_time.day_key(time.time())
    now = time.time()
    with app._daily_usage_lock:
        c = app._daily_usage
        if c["day"] == day and c["totals"] is not None and (now - c["at"]) < ttl:
            return app._daily_state_copy(c)
        # A new day keeps the byte offset: everything past it is today's, and
        # the midnight filter drops whatever old rows are still unread.
        if c["day"] == day and c["totals"] is not None:
            state = app._daily_state_copy(c)
        else:
            state = {"tokens": {}, "credits": {}, "models": {}, "keytokens": {}}
        offset = int(c["offset"] or 0)
        log_key = app._usage_log_key(app.USAGE_LOG)
        pruned_stamp = wb_usage_io.pruned_stamp(app.USAGE_LOG)
        pruned_same = c.get("pruned_stamp") == pruned_stamp
        if not pruned_same or (offset and not (
                c.get("key") is not None
                and c.get("tail") is not None
                and app._log_offset_holds(c["key"], log_key, offset)
                and app._log_tail_signature(offset, app.USAGE_LOG) == c["tail"])):
            state = {"tokens": {}, "credits": {}, "models": {}, "keytokens": {}}
            offset = 0
            state["_skip_pruned"] = False
        else:
            state["_skip_pruned"] = bool(c.get("pruned_loaded"))
        try:
            state, offset = app._scan_daily_usage(offset, state)
        except Exception as exc:
            app.log("daily token scan failed: %s" % exc)
            app._daily_usage.update({"day": day, "totals": None, "offset": 0,
                                 "key": None, "tail": None,
                                 "pruned_stamp": None, "pruned_loaded": False,
                                 "at": time.time()})
            return None
        state.pop("_skip_pruned", None)
        # Record the position we consumed *and* the seam behind it, so the next
        # call can prove this prefix still holds the same bytes.
        app._daily_usage.update({"day": day, "totals": state["tokens"],
                             "credits": state["credits"],
                             "models": state["models"],
                             "keytokens": state["keytokens"],
                             "offset": offset,
                             "key": app._usage_log_key(app.USAGE_LOG),
                             "tail": app._log_tail_signature(offset, app.USAGE_LOG),
                             "pruned_stamp": pruned_stamp,
                             "pruned_loaded": True,
                             "at": time.time()})
        return app._daily_state_copy(app._daily_usage)


def daily_tokens_by_account(ttl=None):
    """uid -> tokens counted since local midnight, cached for `ttl` seconds.

    None means the log could not be read at all; callers keep that distinct
    from zero so a failed read never parks an account.
    """
    stats = app.daily_usage_stats(ttl=ttl)
    if stats is None:
        return None
    return stats["tokens"]


def seconds_until_local_midnight():
    """Seconds until the local day rolls over (at least a minute)."""
    nxt = wb_time.midnight(days_back=-1)
    return max(60, int(nxt - time.time()))


def apply_daily_token_limit(refresh=False):
    """Push the daily token setting and today's counts into the pool.

    The setting is resolved per realm, so the pool can guard the two exits
    with different numbers while a realm that carries no override still
    follows the global default.
    """
    if app.POOL is None:
        return 0
    limits = wb_settings.limit_values(app.ACCOUNTS_DIR, "daily_token_limit")
    usage = None
    if any(value > 0 for value in limits.values()):
        usage = app.daily_tokens_by_account(ttl=0 if refresh else None)
    return app.POOL.apply_daily_token_limit(limits, usage)


def apply_daily_credit_limit(refresh=False):
    """Push the daily credit setting, today's spend and the free-model view
    into the pool."""
    if app.POOL is None:
        return 0
    limits = wb_settings.limit_values(app.ACCOUNTS_DIR, "daily_credit_limit")
    credits = None
    free_models = None
    if any(value > 0 for value in limits.values()):
        stats = app.daily_usage_stats(ttl=0 if refresh else None)
        credits = stats["credits"] if stats is not None else None
        free_models = app.free_models_by_realm()
    return app.POOL.apply_daily_credit_limit(limits, credits, free_models)


def apply_reserve_credits(refresh=False):
    """Publish the reserve and the realm free ids when needed.

    This reuses the existing 60-second local catalogue cache; it never folds
    usage logs or adds network work. The settings-save path passes refresh=True
    so switching the guard off also clears the in-memory threshold.
    """
    if app.POOL is None:
        return 0
    values = wb_settings.limit_values(app.ACCOUNTS_DIR, "reserve_credits")
    on = any(value > 0 for value in values.values())
    now = time.time()
    has_balance_parked = any(
        float(getattr(a, "balance_until", 0.0) or 0.0) > now
        for a in getattr(app.POOL, "accounts", ()) or ()
    )
    # A guard or an account override can be the only paid-model restriction.
    # In that case the pool still needs the realm's free model catalogue.
    on = on or any(getattr(a, "reserve_credits_override", None)
                   for a in getattr(app.POOL, "accounts", ()) or ())
    if not on:
        for realm in ("intl", "cn"):
            guard = wb_settings.credit_guard(app.ACCOUNTS_DIR, realm)
            if guard["new_session"] or guard["precheck"] or guard["stale_hours"]:
                on = True
                break
    if not on and not refresh and not has_balance_parked:
        return values
    return app.POOL.apply_reserve_credits(
        values, app.free_models_by_realm() if (on or has_balance_parked) else None)


def apply_model_daily_token_limit(refresh=False):
    """Push the per-model daily token setting and today's counts into the pool."""
    if app.POOL is None:
        return 0
    limits = wb_settings.limit_values(app.ACCOUNTS_DIR, "model_daily_token_limit")
    per_model = None
    if any(value > 0 for value in limits.values()):
        stats = app.daily_usage_stats(ttl=0 if refresh else None)
        per_model = stats["models"] if stats is not None else None
    return app.POOL.apply_model_daily_token_limit(limits, per_model)


def apply_daily_guards(refresh=False):
    """Push all three daily guards into the pool in one pass.

    The guards share their inputs - one settings file and the same folded day
    counters - and the request path used to call them back to back, so each
    one re-read the settings, re-scanned (and re-copied) the same counters and
    re-walked the pool. Here it is one settings read, one fold, three
    publishes; each guard's own semantics are untouched: per-realm limits, the
    free-model exemption on the credit guard, and the "no limit configured ->
    unknown count, never park" rule (an unreadable log leaves the counts None
    for all three, exactly as the separate calls did).

    `refresh` forces the counter fold to bypass its TTL (the settings-save
    path uses it so a limit change is visible immediately). The three
    individual entry points stay for callers that only want one guard.
    """
    if app.POOL is None:
        return 0
    ttl = 0 if refresh else None
    guards = wb_settings.limit_values_many(
        app.ACCOUNTS_DIR, ("daily_token_limit", "daily_credit_limit",
                       "model_daily_token_limit"))
    token_limits = guards["daily_token_limit"]
    credit_limits = guards["daily_credit_limit"]
    model_limits = guards["model_daily_token_limit"]
    wants = (any(v > 0 for v in token_limits.values())
             or any(v > 0 for v in credit_limits.values())
             or any(v > 0 for v in model_limits.values()))
    stats = app.daily_usage_stats(ttl=ttl) if wants else None
    # 池上这三个 apply_* 的返回值是它们各自的 limits 字典（不是计数），调用方
    # 谁也没用过；这里数的是「推了几条护栏」，别拿返回值做算术。
    #
    # 关掉某条护栏（改回 0）同样要推一次。账号上的 daily_*_limit 只活在内存里
    # （__init__ 归零、不落盘），不推就等于没关：账号一直保留上一次的非零值，
    # 面板显示旧限额、`dailyLimitBlocked` 恒为真，直到进程重启才恢复。
    # 设置保存走 refresh=True，此时三条都无条件推一次，把旧值覆盖回落；请求
    # 热路径仍维持「没配限额就完全不碰池子」的原有契约，不为此多付开销。
    # 计数仍只在至少一条护栏开着时才折叠（stats 为 None 时传 None，池侧保留
    # 上次的计数），所以「没配限额 -> 计数未知 -> 永不 park」的语义不变。
    published = 0
    token_on = any(v > 0 for v in token_limits.values())
    if token_on or refresh:
        app.POOL.apply_daily_token_limit(
            token_limits, stats["tokens"] if stats is not None else None)
    if token_on:
        published += 1
    credit_on = any(v > 0 for v in credit_limits.values())
    if credit_on or refresh:
        app.POOL.apply_daily_credit_limit(
            credit_limits, stats["credits"] if stats is not None else None,
            app.free_models_by_realm() if credit_on else None)
    if credit_on:
        published += 1
    model_on = any(v > 0 for v in model_limits.values())
    if model_on or refresh:
        app.POOL.apply_model_daily_token_limit(
            model_limits, stats["models"] if stats is not None else None)
    if model_on:
        published += 1
    return published
