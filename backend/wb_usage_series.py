"""Time ranges, series and row counts. See wb_proxy for runtime composition."""

import heapq
import json
import math
import os
import threading
import time
import wb_accounts
import wb_pricing
import wb_time
import wb_usage_sqlite


def initialize(runtime):
    global app
    app = runtime
    app._count_cache = {}
    app._count_lock = threading.Lock()
    # The count only feeds the "N records" label. The poll interval is 5s, so a
    # TTL of the same length would miss on nearly every poll; 30s turns a full
    # scan per poll into one scan per six polls while the label stays current
    # enough for a record total that only ever grows.
    app._COUNT_TTL = float(os.environ.get("WB_COUNT_TTL", 30))
    # 增量计数的状态（offset/tail/n/n_realm），由 _count_state_lock 保护。
    # 与 by_account 折叠同一套位置校验（_usage_log_key + _log_offset_holds +
    # _log_tail_signature）：日志被截断、被替换或同尺寸重写时从零重数，宁多扫
    # 一次也不能给出错的页数。TTL 缓存按 realm 分键，这份状态则与 realm 无关
    # ——一次扫描同时维护总数与每个 realm 的计数，任何 realm 的查询都复用同一
    # 条进度，不再各自全量扫一遍。
    app._count_state_lock = threading.Lock()
    app._count_state = {"offset": 0, "key": None, "tail": b"", "n": 0, "n_realm": {}}
    app._series_cache = {}
    app._series_lock = threading.Lock()
    # Every row this process writes starts with `{"at": <float>,` - record_usage
    # and record_error put the timestamp first and json.dumps keeps that order -
    # which is what makes the window pre-filter below possible.
    app._AT_PREFIX = '{"at": '
    # The same prefix as bytes: _line_outside_window_bytes() reads the undecoded
    # line, and deriving the bytes from the text keeps the two in step.
    app._AT_PREFIX_B = app._AT_PREFIX.encode("ascii")
    # `"realm"` 的键文本。旧实现拿 `'"realm": "<值>"'` / `'"realm":"<值>"'` 两个
    # needle 做子串命中，新实现按同一对间距从行里取字段值（见 _count_usage_line）
    # ——口径逐字相同，只是不再为每个 realm 各扫一遍文件。
    app._REALM_KEY = '"realm"'
    app._REALM_KEY_LEN = len(app._REALM_KEY)


def _usage_alltime_snapshot(r, pricing_on=None):
    """A private copy of the cached all-time fold for realm filter `r`
    (None = every realm).

    One state per realm: the filter decides which rows the fold ever sees, so
    `intl` and `cn` are two folds and neither may inherit the other's rows.
    The state holds the raw fold only - `started`, `since`, `accounts_map` and
    the rest are re-derived on every call, exactly as the full scan re-derived
    them.
    """
    with app._usage_snap_state_lock:
        state, offset, error = app._usage_snap_state_ready(r, pricing_on)
        if error is None:
            # Copied while the lock is held: the caller decorates what it
            # gets, and a concurrent refresh must never be seen half-applied.
            snap = app._copy_usage_snapshot(state["snap"])
        else:
            # A row the fold could not swallow may have half applied itself,
            # so the carried-over totals cannot be resumed from there: this
            # call answers what was folded - the full scan reports the same
            # partial totals - and the next refresh starts over, which is
            # what the full scan does on every call.
            app.log(f"usage snapshot read failed: {error}")
            snap = state["snap"]
            state.update({"snap": None, "offset": 0, "tail": b"",
                          "days": {}, "days_floor": None, "hours_floor_at": None,
                          "hits": [], "hits_overflow": False})
    # 落盘决定在锁外做（见 checkpoint 一节）：写盘要逐把读三份状态，在状态
    # 锁里再取别的状态锁会构成锁序环。折叠失败的那次不写——它的 offset 已经
    # 归零，落盘函数也会跳过。
    if error is None:
        app._usage_cache_maybe_save("snapshot", offset)
    return snap


def _scan_usage_snapshot_window(r, since, until, pricing_on=None):
    """One pass over the log, keeping only the rows inside the window.

    Nothing is carried over here - a window moves with the clock - but the
    pre-filter drops the parse for every line it can prove is outside it, and
    its bytes-level half drops the decode of those lines as well, which is
    what keeps a cold day or week view cheap on a multi-day log.

    The bounds reach the pre-filter through `or None` because that is the
    test the fold itself applies (`if since and at < since`): a bound of 0
    is a bound the fold ignores, and the pre-filter must not read it as
    "keep nothing after the epoch" and drop rows the fold would have
    counted.

    价表在这里取一次（与 all-time 折叠同一条口径：一次扫描一份价表快照），
    传给折叠当行级记忆的代次；这次扫描里的行因此可以和别的视图共享定价结果。
    """
    pricing = app._pricing_inputs(pricing_on)
    snap = app._empty_stats()
    _, error = app._scan_usage_from(
        0,
        lambda row: app._fold_usage_snapshot(row, snap, r, since, until, pricing_on,
                                         pricing=pricing),
        skip=lambda line: app._line_outside_window(line, since or None,
                                                 until or None),
        skip_raw=lambda raw: app._line_outside_window_bytes(raw, since or None,
                                                        until or None),
        bounds=(since or None, until or None))
    if error is not None:
        app.log(f"usage snapshot read failed: {error}")
    return snap


def _usage_snapshot_window_from_days(r, since, until, pricing_on):
    """窗口半快照 = 窗口内的日桶之和；日桶不可用时返回 None。

    先把 all-time 折叠推进到文件尾：日桶与它同一次扫描推进，窗口半与
    all-time 半因此描述同一段字节。

    until 开放（None）时窗口从起点一路到文件尾；until 给出时它必须是本地
    午夜（调用方已按格点判过，这里再校验一次），窗口就是「起点那天起、
    until 那天之前」的日桶之和。桶按 at 严格切分（恰好落在 until 上的行归
    until 那天那一桶，见 _usage_hour_bucket），桶切不出那一刻的行，所以
    那一刻有整秒行时整条路退回 None（见 _closed_window_edge_ok），调用方
    接着整段扫描，结果不变。

    状态冷（从没折过/刚被价表、realm、日志判废/采纳失败）时直接返回 None：
    那条路要先付一次全量重折，窗口请求不背它——调用方退回按日分组的冷扫描
    （同一批行、同一个求和口径，逐字节相同），重折留给 all-time 视图与
    预热器（见 _usage_snap_state_cold）。
    """
    with app._usage_snap_state_lock:
        if app._usage_snap_state_cold(r, pricing_on):
            return None
        state, offset, error = app._usage_snap_state_ready(r, pricing_on)
        if error is not None:
            # 折叠失败时状态已经归零，日桶跟着清空：这一次退回整段扫描，
            # 与「没有缓存」时的行为一致。
            app.log(f"usage snapshot read failed: {error}")
            state.update({"snap": None, "offset": 0, "tail": b"",
                          "days": {}, "days_floor": None, "hours_floor_at": None,
                          "hits": [], "hits_overflow": False})
            return None
        day_key = app._window_day_key_safe(since)
        if day_key is None or not app._days_cover(state, day_key):
            return None
        until_key = None
        if until is not None:
            until_key = app._window_day_key_safe(until)
            if until_key is None or not app._closed_window_edge_ok(state, until):
                return None
        snap = app._empty_stats()
        days = state["days"]
        for key in sorted(days):
            if key < day_key:
                continue
            if until_key is not None and key >= until_key:
                break
            app._add_usage_snapshot(snap, days[key])
    app._usage_cache_maybe_save("snapshot", offset)
    return snap


def _usage_snapshot_window_from_hours(r, since, until, pricing_on):
    """窗口半快照 = 整点窗口内的小时桶之和；小时层不可用时返回 None。

    与日桶版同一条规矩：先把 all-time 折叠推进到文件尾（小时桶与它同一次
    扫描推进），再从存量桶求和。成立条件缺一不可，任何一条不成立就返回
    None（调用方退回按小时分组的冷路径）：

      * 窗口起点是本地整点（见 _hour_window_key）；
      * days_floor 覆盖窗口起点——小时桶挂在日桶上，剪枝跟着日桶走；
      * 被选中的每个日桶都带小时表。某天的小时格点不成立时整张表被摘掉
        （见 _usage_hour_bucket），这时整个窗口退回扫描，不能只跳过那一天；
      * 每个小时桶的 at 落在「窗口起点 + k*3600」的格点上，且与所属日桶
        对得上（日桶 at + 序号*3600）。这一条挡住夏令时把日边界挪动的
        情形——与 _series_slice 的格点校验同源；
      * until 给出时（闭窗口）它也必须落在同一套小时格点上，且直到那一刻
        没有整秒行（见 _closed_window_edge_ok）：桶按 at 严格切分，窗口
        只取 at < until 的那批桶，恰好落在 until 上的行由边沿账挡回整段
        扫描。

        情形——与 _series_slice 的格点校验同源。

    状态冷（从没折过/刚被价表、realm、日志判废/采纳失败）时直接返回 None：
    那条路要先付一次全量重折，窗口请求不背它——调用方退回按小时分组的冷
    扫描（同一批行、同一个求和口径，逐字节相同），重折留给 all-time 视图
    与预热器（见 _usage_snap_state_cold）。
    """
    key = app._hour_window_key(since)
    if key is None:
        return None
    day_key, k0 = key
    until_key = None
    if until is not None:
        until_key = app._hour_window_key(until)
        if until_key is None:
            return None
    with app._usage_snap_state_lock:
        if app._usage_snap_state_cold(r, pricing_on):
            return None
        state, offset, error = app._usage_snap_state_ready(r, pricing_on)
        if error is not None:
            app.log(f"usage snapshot read failed: {error}")
            state.update({"snap": None, "offset": 0, "tail": b"",
                          "days": {}, "days_floor": None, "hours_floor_at": None,
                          "hits": [], "hits_overflow": False})
            return None
        if not app._days_cover(state, day_key):
            return None
        if not app._hours_cover(state, since):
            return None
        if until_key is not None and not app._closed_window_edge_ok(state, until):
            return None
        lo = int(since)
        snap = app._empty_stats()
        days = state["days"]
        for key in sorted(days):
            if key < day_key:
                continue
            if until_key is not None and key > until_key[0]:
                break
            bucket = days[key]
            hours = bucket.get("hours")
            if hours is None:
                return None
            day_at = int(bucket["at"])
            for hour in sorted(hours, key=int):
                if key == day_key and int(hour) < k0:
                    # 起点那天只看起点之后的整点：更早的桶属于窗口外，跳过
                    # 它们不影响正确性（桶按 at 严格切分，见 _usage_hour_bucket）。
                    continue
                sub = hours[hour]
                at = int(sub["at"])
                if at != day_at + int(hour) * 3600:
                    return None
                if (at - lo) % 3600:
                    return None
                if until_key is not None and (key, int(hour)) >= until_key:
                    # 闭窗口：until 那一刻归后一桶（桶按 at 严格切分），
                    # 只取 at < until 的桶；那一刻有整秒行时上面已经退回。
                    break
                app._add_usage_snapshot(snap, sub)
    app._usage_cache_maybe_save("snapshot", offset)
    return snap


def _usage_day_window_parts(state, since, until):
    """Full local days and inclusive partial edges in a covered window."""
    if not since or not app._usage_day_buckets_enabled():
        return None
    try:
        first = app._local_day_key(since)
        last = app._local_day_key(until) if until is not None else None
        if first == last or not app._days_cover(state, first):
            return None
        next_day = app._local_midnight(since, -1)
        last_start = app._day_key_start(last) if last is not None else None
        if not next_day > since or (last_start is not None and last_start > until):
            return None
        whole = [state["days"][key] for key in sorted(state["days"])
                 if key > first and (last is None or key < last)]
        if not whole:
            return None
        edges = [(since, math.nextafter(next_day, -math.inf))]
        if last is not None:
            edges.append((last_start, until))
        return whole, edges
    except (ValueError, OverflowError, OSError):
        return None


def _usage_snapshot_window(r, since, until, pricing_on=None):
    """窗口半快照：对齐窗口由日桶/小时桶相加，其余保持整段扫描。

    只有「两端都落在同一套格点上」的窗口拆得成存量桶的并集：起点是本地
    午夜、终点（开放或闭）也是本地午夜时用日桶（today / week / month 与
    「到某天零点」都是），两端落在本地整点上时用小时桶（自定义区间的常见
    形态，见 _hour_window_key）。闭窗口的右边界按「at < until 的桶」切
    （见 _closed_window_edge_ok）：那一刻有整秒行时退回整段扫描，结果与
    改动前逐字节一致——闭窗口本来走的就是这条兜底。起点不落在格点上、
    或 until 不落格点的窗口同样保持整段扫描。
    """
    if until is None:
        day_key = app._window_day_key_safe(since)
        if day_key is not None and app._usage_day_buckets_enabled():
            snap = app._usage_snapshot_window_from_days(r, since, None, pricing_on)
            if snap is not None:
                return snap
            # 日桶没盖住窗口起点（还没折过/被剪枝/折叠出错）：冷路径现折一份
            # 按日分组的窗口半，口径与日桶状态一致，两条路径的字节因此相同。
            return app._scan_usage_snapshot_window_days(r, since, None, pricing_on)
        if app._usage_day_buckets_enabled() and app._window_hour_key_safe(since) is not None:
            snap = app._usage_snapshot_window_from_hours(r, since, None, pricing_on)
            if snap is not None:
                return snap
            # 小时层没盖住窗口起点（还没折过/被剪枝/那天的小时格点不成立）：
            # 冷路径现折一份按小时分组的窗口半，口径与小时桶状态一致。
            return app._scan_usage_snapshot_window_hours(r, since, None, pricing_on)
        return app._scan_usage_snapshot_window(r, since, until, pricing_on)
    # 闭窗口：两端都落在格点上才有桶可借（与上面同一套格点校验）。
    if app._usage_day_buckets_enabled():
        if (app._window_day_key_safe(since) is not None
                and app._window_day_key_safe(until) is not None):
            snap = app._usage_snapshot_window_from_days(r, since, until, pricing_on)
            if snap is not None:
                return snap
            return app._scan_usage_snapshot_window_days(r, since, until, pricing_on)
        if (app._window_hour_key_safe(since) is not None
                and app._window_hour_key_safe(until) is not None):
            snap = app._usage_snapshot_window_from_hours(r, since, until, pricing_on)
            if snap is not None:
                return snap
            return app._scan_usage_snapshot_window_hours(r, since, until, pricing_on)
    return app._scan_usage_snapshot_window(r, since, until, pricing_on)


def _usage_snapshot_uncached(realm=None, since=None, until=None, stats=None):
    # None means every realm; usage_snapshot() has already mapped "all"
    # onto it, so the filter below is simply skipped.
    stats, stats_owned = app._stats_scan(stats)
    try:
        r = realm
        rep = app.POOL.representative(realm=r) if app.POOL else app.current_account()
        # 总开关整扫只问一次，值一路传进折叠与价格指纹：每行重问一次就是每行一次
        # os.stat，2.7 万行上很可观（见 tests/_test_usage_aggregate_fold.py）。
        pricing_on = stats["pricing_on"]
        if since is None and until is None:
            # An open window covers every row, and the rows only ever arrive at
            # the end of the log, so the all-time totals are carried over from the
            # last fold and only the rows appended since then are read.
            snap = app._usage_alltime_snapshot(r, pricing_on)
        else:
            snap = app._usage_snapshot_window(r, since, until, pricing_on)
        snap["started"] = app._usage.get("started", time.time())
        snap["since"] = wb_time.iso_seconds(snap.get("started", time.time()))
        snap["log_file"] = app.USAGE_LOG
        snap["realm"] = r or "all"
        # Cost figures are CNY; the panel divides by this rate to show USD
        # without a round trip.
        snap["usd_cny"] = wb_pricing.usd_cny()
        snap["accounts_map"] = {a.uid: {"nickname": a.nickname, "realm": a.realm} for a in app.POOL.accounts} if app.POOL else {}
        snap["account"] = {
            "uid": (rep.uid if rep else ""),
            "domain": (rep.domain if rep else ""),
            "issuer": (wb_accounts.jwt_issuer(rep.access_token) if rep else ""),
            "credential_file": (os.path.basename(rep.path) if rep and rep.path else ""),
            "expires_at": (rep.expires_at if rep else 0),
            "accounts": (len(app.POOL.accounts) if app.POOL else 0),
            "accounts_ready": (app.POOL.count_ready() if app.POOL else 0),
        }
        return snap
    finally:
        if stats_owned:
            del app._usage_scan_local.stats


def _tail_lines(path, max_lines, chunk=256 * 1024):
    """Return up to the last `max_lines` non-empty lines, oldest first.

    The usage log passes 20MB within a day. Scanning it end to end on every
    dashboard poll was the dominant cost behind slow /usage/* responses, so
    the reader walks the file backwards in `chunk`-sized blocks and splits
    each block exactly once: `buf` carries only the fragment that straddles
    the boundary into the next (older) block, never the blocks already read.

    Lines that hold nothing but whitespace are not rows and do not count
    towards max_lines; a trailing chunk with no newline still counts as a
    line when it holds anything else (record_usage always writes the
    newline, so that case is a write caught mid-flight).

    逐行的活只剩"这一行要不要"：整块的非空行在 C 层用列表推导滤出来、一次
    extend 收进 lines（上限再截断），比逐行 strip()+append 少一层 Python
    循环。字节口径与逐行写法逐字相同（套件里留了参考实现对拍）。
    """
    lines = []
    try:
        with app._open_usage_or_file(path) as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            buf = b""
            while pos > 0 and len(lines) < max_lines:
                step = min(chunk, pos)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + buf
                parts = buf.split(b"\n")
                buf = parts[0]
                got = [raw for raw in parts[1:] if raw and not raw.isspace()]
                if got:
                    lines.extend(reversed(got))
                    if len(lines) > max_lines:
                        # 与逐行写法一样：收满 max_lines 就停，剩下的（更老的）
                        # 行属于更早的块，本来也不会被收进来。
                        del lines[max_lines:]
                        break
            if len(lines) < max_lines and buf.strip():
                lines.append(buf)
    except FileNotFoundError:
        return []
    except Exception as exc:
        app.log("tail read failed: %s" % exc)
        return []
    lines.reverse()
    return lines


def _usage_timeseries_scope(realm, range, since, until, bucket_seconds):
    """(realm, lo, hi, step, 缓存键) —— usage_timeseries() 与它的 ETag 共用。

    lo/hi 是这次真正要扫的窗口（未钉住的边界在这里补成"现在/往前 24 小时"），
    键只收**钉住的**边界，理由见下面 wrapper 里的注释。
    """
    r = app.realm_scope(realm, app.CURRENT_REALM)
    lo, hi = app.range_window(range, since, until)
    # Which bounds the caller pinned, captured before the fallbacks below fill
    # the rest in. Only a pinned bound may enter the cache key as a value:
    # "now" (and the 24h-before-now default lo) is recomputed on every call,
    # so a key holding it could never be reused while the panel polls the same
    # chart, and the cache would buy nothing. The "auto" sentinel keeps the two
    # kinds of bound apart, so a rolling window is never served a pinned
    # window's series.
    pinned_lo, pinned_hi = lo, hi
    if hi is None:
        hi = time.time()
    if lo is None:
        lo = hi - 86400
    span = max(1.0, hi - lo)
    if bucket_seconds:
        step = max(60, int(bucket_seconds))
    elif span <= 6 * 3600:
        step = 60
    elif span <= 14 * 86400:
        step = 3600
    else:
        step = 86400
    # Bounds, not a range flag: this week and this month overlap, so a flag
    # would let one window serve the other's series from the cache. The
    # bucket step joins the key for the same reason: an explicit bucket
    # changes every bucket's width, and the auto-scaled one flips with the
    # span, so two different steps are two different payloads.
    key = (r or "all",
           pinned_lo if pinned_lo is not None else "auto",
           pinned_hi if pinned_hi is not None else "auto",
           step)
    return r, lo, hi, step, key


def usage_timeseries(realm=None, range=None, since=None, until=None,
                     bucket_seconds=None, ttl=None):
    """Bucketed token/credit series for the analytics chart.

    Bucket size auto-scales with the window: minute (<=6h), hour (<=14d),
    day otherwise; an explicit bucket_seconds overrides it. Completed
    requests contribute tokens; every non-client-aborted row contributes
    credit (money already spent). The most recent credited requests ride
    along so the panel can show a credit history without another endpoint.

    Cached wrapper: the Token chart polls this endpoint whenever the metrics
    tab is open, and one uncached call re-reads and re-parses the whole log.
    Same shared TTL as its siblings, and the rebuild runs under the lock so a
    burst of pollers cannot each start their own scan.
    """
    ttl = app._STATS_TTL if ttl is None else ttl
    r, lo, hi, step, key = app._usage_timeseries_scope(realm, range, since, until,
                                                   bucket_seconds)
    now = time.time()
    with app._series_lock:
        hit = app._series_cache.get(key)
        if hit is not None and (now - hit[0]) < ttl:
            return hit[1]
        data = app._usage_timeseries_uncached(r, lo, hi, step)
        # Cap distinct custom time ranges even when the source never changes.
        app._series_cache.pop(key, None)
        while len(app._series_cache) >= 16:
            app._series_cache.pop(next(iter(app._series_cache)))
        app._series_cache[key] = (time.time(), data)
    return data


def usage_timeseries_etag(realm=None, range=None, since=None, until=None,
                          bucket_seconds=None):
    """usage_timeseries() 当前缓存条目的 ETag；没有条目时返回 None。

    配对调用由 _json_cached() 负责。注意键里只有钉住的边界，所以"滚动窗口"这一类
    请求始终落在同一条目上：条目没重建，响应体（含它自己的 until / 桶边界）就逐
    字节不变，这正是可以放心回 304 的原因。
    """
    _r, _lo, _hi, _step, key = app._usage_timeseries_scope(realm, range, since, until,
                                                       bucket_seconds)
    with app._series_lock:
        hit = app._series_cache.get(key)
    if hit is None:
        return None
    return app._cache_etag("series", repr(key), hit[0])


def _line_outside_window(line, lo, hi):
    """True when this log line's `at` is provably outside [lo, hi].

    Either bound may be None, which means "unbounded on that side": the
    ranges the dashboard asks for ("today", "this week") only pin a start,
    and an open side must never drop a row.

    The scan uses it to drop out-of-window lines without paying for
    json.loads, which is what made a cold pass over the log expensive. False
    means "parse it as before" - both for lines that match the shape and fall
    inside the window, and for anything the check cannot read exactly:

    * another key order or a hand-edited line: no leading `{"at": `, or no
      comma to end the value;
    * an integer token: json.loads would hand back an int, and int/float
      comparison stays exact where float(token) rounds once the value passes
      2**53 (a float token round-trips through float() exactly, which is why
      those are the only ones accepted);
    * a later `"at"` key: json.loads keeps the last duplicate, so the first
      value read here would be the wrong one. Escaped quotes inside string
      values (\\") cannot produce a false `"at"`, so this check only ever
      costs a parse - and it runs only for lines that would be skipped, so a
      line the scan is going to parse anyway never pays for it.
    """
    if not line.startswith(app._AT_PREFIX):
        return False
    end = line.find(",", len(app._AT_PREFIX))
    if end < 0:
        return False
    token = line[len(app._AT_PREFIX):end]
    if "." not in token and "e" not in token and "E" not in token:
        return False
    try:
        at = float(token)
    except ValueError:
        return False
    if not ((lo is not None and at < lo) or (hi is not None and at > hi)):
        return False
    return line.find('"at"', end) < 0


def _line_outside_window_bytes(raw, lo, hi):
    """_line_outside_window() on the undecoded line: True only when the text
    check would answer True too.

    The scan reads bytes and only then decodes, so the same test can run
    before the decode and a line it drops never becomes text at all - which
    is the whole point, since a narrow window leaves most of a multi-day log
    outside it. The rules are the text version's, read off the bytes: same
    prefix, same first comma, same float-token requirement, same window
    comparison, same "no later `"at"` key" test (see that docstring for what
    each one is protecting).

    One extra condition: the line has to be ASCII from end to end. Two things
    ride on it. It makes the byte read exact - every character the text check
    would see is the byte the check saw - and it is what keeps a line no
    reader can decode out of the skip path. On the text path that line stops
    the pass with UnicodeDecodeError before any filter runs (see
    _scan_usage_from), so skipping it here would fold in rows the old pass
    never reached. ASCII is a subset of UTF-8, so an all-ASCII line always
    decodes, and a line with anything else in it returns False and is decoded
    and filtered exactly as before.

    False therefore means "decode it and check as before", never "this line
    is inside the window". Bounds must be the ones handed to
    _line_outside_window(): this check is only allowed to drop lines that one
    drops.
    """
    if not raw.startswith(app._AT_PREFIX_B):
        return False
    end = raw.find(b",", len(app._AT_PREFIX_B))
    if end < 0:
        return False
    token = raw[len(app._AT_PREFIX_B):end]
    # 46/101/69 are `.`/`e`/`E` as byte values. The test is spelled with int
    # needles because on bytes an int needle is a plain single-byte scan
    # (memchr), where `b"." in token` runs the general substring search - about
    # four times the cost on a token this short, paid once per skipped line.
    # The answer is the text version's either way.
    if 46 not in token and 101 not in token and 69 not in token:
        return False
    try:
        at = float(token)
    except ValueError:
        return False
    if not ((lo is not None and at < lo) or (hi is not None and at > hi)):
        return False
    if raw.find(b'"at"', end) >= 0:
        return False
    return raw.isascii()


def _usage_timeseries_scan(realm, lo, hi, step):
    """One uncached pass over the log, folding rows into fixed-width buckets.

    这是窗口序列的兜底路径：日/小时桶切片不成立（见 _series_slice）时用它，
    口径一字未改。
    """
    buckets = {}
    # 网格原点：日/小时/分钟桶按本地墙上时间对齐（与日桶/小时桶切片同一
    # 网格——日桶按本地午夜、小时桶按本地整点起算）。面板的「工作回溯」
    # 传的是 now-366d 这种任意时刻的 since，锚在 since 上会把相邻两天并进
    # 同一个桶（当天的量画进昨天的格子，见 issue #447）。自定义桶宽没有
    # 天然格点，仍以窗口起点为锚。
    if step == 86400:
        origin = app._local_midnight(lo)
    elif step == 3600:
        origin = app._local_hour_start(lo)
    elif step == 60:
        origin = (int(lo) // 60) * 60
    else:
        origin = lo
    # at 的类型跟着 lo 走（切片路径按 lo 的类型对齐存量的整数桶），
    # 两边的 JSON 字节才与切片逐字节一致（见 _series_slice_minutes）。
    origin = int(origin) if isinstance(lo, int) else float(origin)
    if app.USAGE_DB is not None:
        indexed = app.USAGE_DB.read(wb_usage_sqlite.series, realm, lo, hi, step,
                                origin, app._series_credit_entry, app._SERIES_CREDITS_KEEP)
        if indexed is not None:
            return indexed
    # 窗口内 credit 前 50 条：大小 50 的最小堆，堆顶是当前的第 50 名。旧实现
    # 把整窗的计费行全 append 进列表、扫完再 sort 整份切前 50——排序的是上万
    # 条，留下的只有 50 条。堆把每行压到一次「比不比堆顶大」的比较，进不了
    # 前 50 的行连载荷字典都不建。
    # 堆元素是 (at, -序号, 载荷)：序号取负，让相同 at 时日志靠前的行更大，与
    # 稳定排序（at 倒序、同 at 保持日志顺序）以及 _series_credit_push 的缓冲
    # 逐条一致（键唯一，堆的替换规则与稳定排序的取舍等价）。
    credits = []
    credit_seq = 0
    def fold(row):
        nonlocal credit_seq
        if realm and not app.row_matches_realm(row, realm):
            return
        at = row.get("at") or 0
        if at < lo or at > hi:
            return
        key = int((at - origin) // step)
        bucket = buckets.setdefault(key, {
            "at": origin + key * step, "requests": 0, "errors": 0,
            "prompt_tokens": 0, "completion_tokens": 0,
            "reasoning_tokens": 0, "cached_tokens": 0,
            "total_tokens": 0, "credit": 0.0,
        })
        outcome = app.row_outcome(row)
        n = int(row.get("_agg_count") or 1)
        if outcome == "completed":
            bucket["requests"] += n
            for field in ("prompt_tokens", "completion_tokens",
                          "reasoning_tokens", "cached_tokens",
                          "total_tokens"):
                bucket[field] += (row.get(field) or 0)
        else:
            bucket["errors"] += n
        credit = row.get("credit") or 0
        if outcome != "client_aborted":
            bucket["credit"] += credit
        if credit > 0 and not row.get("_agg"):
            seq = -credit_seq
            credit_seq += 1
            if len(credits) < app._SERIES_CREDITS_KEEP:
                heapq.heappush(credits,
                               (at, seq, app._series_credit_entry(at, row)))
            elif (at, seq) > (credits[0][0], credits[0][1]):
                heapq.heapreplace(credits,
                                  (at, seq, app._series_credit_entry(at, row)))

    _, error = app._scan_usage_from(
        0, fold, skip=lambda line: app._line_outside_window(line, lo, hi),
        skip_raw=lambda raw: app._line_outside_window_bytes(raw, lo, hi),
        bounds=(lo, hi))
    if error is not None:
        app.log("usage timeseries read failed: %s" % error)
    # 堆里就是窗口内的前 50 条；按同一把键排出（键唯一，等于旧实现的稳定
    # 排序结果：at 倒序、同 at 保持日志顺序）。
    credits.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return {
        "ok": True, "realm": realm or "all", "bucket_seconds": step,
        "since": lo, "until": hi,
        "series": [buckets[key] for key in sorted(buckets)],
        "credits": [item[2] for item in credits],
    }


def _usage_timeseries_uncached(realm, lo, hi, step):
    """窗口序列：优先由日/小时桶/分钟环切片，不成立时整段扫描。

    切片只在「桶宽与窗口对齐」时才是同一件事，所以先按桶宽判断要不要惊动
    状态：日/小时桶要求窗口起点是本地午夜，分钟环要求起点落在分钟格点上
    （lo 是 60 的整数倍）。两条都不成立的自定义区间根本不折状态，也就不会
    为它们白扫一遍。
    """
    if step in (3600, 86400):
        day_key = app._window_day_key(lo)
    elif step == 60:
        # 分钟窗口：起点落在格点上才可能与存量分钟桶一一对应（见
        # _series_slice_minutes）；不在格点上的窗口连状态都不惊动。
        day_key = app._series_window_day_key(lo)
        if day_key is not None and not app._series_minute_grid_ok(lo):
            day_key = None
    else:
        day_key = None
    if day_key is not None and app._usage_day_buckets_enabled():
        with app._series_state_lock:
            state, offset, error = app._usage_series_state_ready(realm)
            out = None
            if error is not None:
                # 折叠失败：状态归零（下一次从零折起），这次退回整段扫描。
                app.log("usage timeseries fold failed: %s" % error)
                state.update({"days": {}, "days_floor": None, "max_at": 0,
                              "credits": [], "minutes": {}, "minutes_from": None,
                              "hits": [], "hits_overflow": False,
                              "offset": 0, "tail": b""})
            else:
                out = app._series_slice(state, realm, lo, hi, step, day_key)
        if error is None:
            app._usage_cache_maybe_save("series", offset)
        if out is not None:
            return out
    return app._usage_timeseries_scan(realm, lo, hi, step)


def count_usage_rows(realm=None):
    """Cached row count - incremental, substring match instead of a full parse.

    Rows written before the `realm` field existed (they are all error rows)
    have to fall back to the account/model heuristic in row_realm, so those
    few are still parsed properly - once, when the fold first reaches them.

    This runs on every /usage/recent poll purely to render the page total,
    and a full scan of the file dominated that endpoint (measured at ~50% of
    its cost on a 45MB log). The fold is carried over and refreshed with the
    rows appended since the last call, so a poll costs what the new traffic
    costs instead of what the whole log costs; the short TTL still keeps the
    number honest while removing even that from the poll path.
    """
    # 先归一化：桶键就是 realm 字符串本身，字面 "all" 会被当成一个永远不存在
    # 的桶（realm_scope 把它映射成 None = 总数）。
    realm = app.realm_scope(realm)
    r = realm or ""
    now = time.time()
    with app._count_lock:
        hit = app._count_cache.get(r)
        if hit is not None and (now - hit[0]) < app._COUNT_TTL:
            return hit[1]
    n = app._count_usage_rows_uncached(realm)
    with app._count_lock:
        app._count_cache[r] = (time.time(), n)
    return n


def _count_usage_line(state, line):
    """折一行：总数 + 这一行声明的 realm 桶。

    总数数的是**所有非空行**（包括解析不了的行），与旧实现一致。带 realm
    字段的行按字段值归桶：取值只认旧 needle 覆盖的两种间距（`"realm": "x"`
    与 `"realm":"x"`），间距再花哨的写法旧实现本来就匹配不到任何 realm，
    这里也不为它建桶；值读到下一个引号为止——查询用的 realm 不会带引号，
    字符串里的转义引号也拼不出 `"realm"` 这个键文本（同 _line_outside_window
    的说明），所以不会误判。同一行重复声明 `"realm"`（手改过的行）按每一处
    声明的值各计一次，与旧 needle 子串命中的行为一致；只有完全没有该字段的
    老行（都是错误行）才解析 JSON 走 row_realm() 的账号/模型回退——旧实现
    每次查询都要为它们付一次 json.loads，这里只在折叠时付一次。
    """
    state["n"] += 1
    counts = state["n_realm"]
    pos = line.find(app._REALM_KEY)
    if pos < 0:
        # 没有 realm 字段（老错误行）：解析回退。解析不了就只算进总数。
        try:
            realm = app.row_realm(json.loads(line))
        except Exception:
            return
        counts[realm] = counts.get(realm, 0) + 1
        return
    while pos >= 0:
        end = pos + app._REALM_KEY_LEN
        if line.startswith(': "', end):
            start = end + 3
        elif line.startswith(':"', end):
            start = end + 2
        else:
            start = -1
        if start >= 0:
            quote = line.find('"', start)
            if quote >= 0:
                value = line[start:quote]
                counts[value] = counts.get(value, 0) + 1
        pos = line.find(app._REALM_KEY, end)


def _count_usage_scan(state):
    """把日志 offset 之后的每一行折进 state；返回 (offset, error)。

    与 _scan_usage_from 同一套字节纪律（整行推进、半行留给下一趟、解码失败
    即停），但折叠的是**行文本**而不是解析出的 row：计数的总口径里有一类行
    根本不是合法 JSON（总行数照数），而 _scan_usage_from 在 fold 之前就把
    它们丢掉了。逐行调用在这里直接写死（不走回调），全量重数一次要过几万行，
    每行省一次间接调用是这条冷路径上最便宜的一笔。
    """
    offset = state["offset"]
    try:
        with app._open_usage_or_file() as fh:
            fh.seek(offset)
            while True:
                raw = fh.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    break
                end = offset + len(raw)
                try:
                    line = raw.decode("utf-8").strip()
                except UnicodeDecodeError as exc:
                    return end, exc
                if line:
                    try:
                        app._count_usage_line(state, line)
                    except Exception as exc:
                        return end, exc
                offset = end
    except FileNotFoundError:
        pass
    except Exception as exc:
        return offset, exc
    return offset, None


def _count_usage_rows_uncached(realm=None):
    """增量计数：把折叠推进到文件尾，返回 realm 对应的行数。

    状态按「本进程数到哪」记账（offset/tail/n/n_realm），每次调用只数新增
    的字节；位置校验不过（截断、换文件、同尺寸重写）才从零重数。realm 为
    空返回总行数，否则返回该 realm 桶里的行数。
    """
    state = app._count_state
    with app._count_state_lock:
        log_key = app._usage_log_key()
        if not app._log_resume_ok(state, log_key):
            state.update({"offset": 0, "tail": b"", "n": 0, "n_realm": {}})
        state["key"] = log_key
        offset, error = app._count_usage_scan(state)
        n = state["n"]
        counts = state["n_realm"]
        if error is None:
            state["offset"] = offset
            state["tail"] = app._log_tail_signature(offset)
        else:
            # 出错的那一行（非法 UTF-8 才会走到这里）可能已经半折进去了：
            # 这份状态整个作废，下次从零重数——by_account 折叠同款处理。
            # 这一次仍返回已经折到的部分：旧实现的文本层按块解码，坏行落在
            # 第一块里时整次报 0、落在后面时给部分数；新实现稳定地给出坏行
            # 之前的行数，任何情况下都不会更差。
            app.log("usage count failed: %s" % error)
            state.update({"offset": 0, "tail": b"", "n": 0, "n_realm": {}})
        if not realm:
            return n
        return counts.get(realm, 0)
