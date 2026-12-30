"""Usage accounting, persistence and failure records. See wb_proxy for runtime composition."""

import json
import math
import time
import wb_codearts
import wb_keyquota
import wb_pricing
import wb_settings
import wb_time
import wb_usage_io


def initialize(runtime):
    global app
    app = runtime
    # 进程启动时刻。快照的 "started"/"since" 从这里取（_usage_snapshot_uncached
    # 是它唯一的读者）；requests/ttft/by_model 那些累计字段没有任何读者——每个
    # 聚合都重读 usage.jsonl——所以请求路径不再维护它们。
    app._usage = {"started": time.time()}


def _empty_stats():
    return {"requests": 0, "errors": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "reasoning_tokens": 0, "cached_tokens": 0, "total_tokens": 0,
            "credit": 0.0, "cost_cny": 0.0, "cost_missing": {},
            "started": time.time(), "by_model": {},
            # Same aggregation keyed by (model, realm), so the metrics table
            # can show one row per exit for a model that ran through both.
            "by_model_realm": {},
            # And again keyed by (model, realm, account), so a model served
            # by two accounts on the same exit can be split per account.
            "by_model_acct": {},
            # latency accumulators (averages; percentiles come from the JSONL)
            "ttft_ms_sum": 0, "ttft_samples": 0,
            "gen_ms_sum": 0, "gen_samples": 0,
            "wall_ms_sum": 0, "wall_samples": 0}


def normalize_usage_cache_aliases(usage):
    """Write the best cache-hit value into every alias.

    Some responses carry the real hit in prompt_tokens_details.cached_tokens
    while also emitting cache_read_input_tokens: 0 / cached_tokens: 0
    compatibility aliases; strict downstream parsers may prefer the zero
    aliases and lose the hit. Mutates and returns the usage dict.
    """
    if not isinstance(usage, dict):
        return usage
    best = app._best_cached_tokens(usage)
    if best <= 0:
        return usage
    usage["cache_read_input_tokens"] = best
    usage["cached_tokens"] = best
    usage["prompt_cache_hit_tokens"] = best
    prompt_details = dict(usage.get("prompt_tokens_details") or {})
    prompt_details["cached_tokens"] = best
    usage["prompt_tokens_details"] = prompt_details
    # Also ensure input_tokens_details carries it when present
    if isinstance(usage.get("input_tokens_details"), dict):
        input_details = dict(usage["input_tokens_details"])
        input_details["cached_tokens"] = best
        usage["input_tokens_details"] = input_details
    return usage
    if isinstance(usage.get("input_tokens_details"), dict):
        input_details = dict(usage["input_tokens_details"])
        input_details["cached_tokens"] = best
        usage["input_tokens_details"] = input_details
    return usage


def _extract_usage(usage):
    """Normalize the upstream usage block into the fields we track."""
    if not usage:
        return {}
    details = usage.get("completion_tokens_details") or {}
    return {
        "prompt_tokens": usage.get("prompt_tokens") or 0,
        "completion_tokens": usage.get("completion_tokens") or 0,
        "reasoning_tokens": details.get("reasoning_tokens") or 0,
        "cached_tokens": app._best_cached_tokens(usage),
        "total_tokens": usage.get("total_tokens") or 0,
        "credit": usage.get("credit") or 0,
        "credit_source": usage.get("credit_source") or "",
    }


def row_realm(row):
    """The realm a log row belongs to.

    Rows written since the field was added carry it directly. Older rows are
    attributed by their account, then by the model's home realm - the same
    order row_matches_realm used, so a filter and a per-realm breakdown can
    never disagree about the same row.
    """
    r = row.get("realm")
    if r:
        return r
    acct_uid = row.get("account")
    if acct_uid and app.POOL:
        acc = app.POOL.get(acct_uid)
        if acc:
            return acc.realm
    model = row.get("model")
    if model:
        return app.detect_model_realm(model)
    return "intl"


def row_matches_realm(row, realm):
    # None means every realm. "all" is accepted here as well so that a caller
    # that forwards the literal cannot silently match nothing: the previous
    # behaviour compared every row's realm against the string "all".
    if not realm or realm == "all": return True
    return app.row_realm(row) == realm


def realm_scope(realm, fallback=None):
    """Map a caller-supplied realm onto a log filter.

    "all" means every realm, so it becomes None and disables filtering
    entirely: passing the literal through would make row_matches_realm
    compare every row against "all" and match nothing at all. An empty
    or missing value falls back to the second argument: CURRENT_REALM for
    the endpoints whose clients expect the global switch, None (everything)
    for the analytics payload, which has always reported both realms
    combined.
    """
    if realm == "all":
        return None
    return realm or fallback


def _local_midnight(ts=None, days_back=0):
    """Local midnight `days_back` days before `ts` (default: now).

    mktime normalises an out-of-range day, so stepping back past the 1st of a
    month still lands on a real local midnight instead of raising.
    """
    return wb_time.midnight(ts, days_back)


def _local_hour_start(ts):
    """ts 所属的本地整点（分/秒归零）的 epoch。

    与 _local_midnight 同一套构造：mktime 把本地墙上时间换算回 epoch，
    分/秒归零就是「本地整点」。夏令时切换小时里的时间会被 mktime 规整到
    相邻的真实时刻，所以调用方还要比对返回值是否等于原值——只有能原样
    还原的 ts 才是真的落在整点上（见 _hour_window_key）。
    """
    return wb_time.hour_start(ts)


def _epoch_or_none(value):
    """A panel-supplied epoch second, or None when it cannot be trusted.

    A negative or unparseable bound is dropped rather than clamped. The panel
    rejects those before they are ever sent, so one arriving here means a
    hand-written URL, and "no bound on this side" is a much smaller surprise
    than silently slicing the log at 1970.
    """
    if value in (None, "", False):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def range_window(value, since=None, until=None):
    """Resolve the dashboard's time-range selector into a (since, until) pair.

    Both bounds are cutoffs on a row's `at`; None means "unbounded on that
    side", and (None, None) - an unknown, empty or missing range - disables
    filtering entirely, which is what every caller did before windows existed,
    so an older panel keeps receiving the full history it used to get.

    today/week/month are calendar windows anchored to local midnight, matching
    the definition the analytics payload has always used for its Today
    figures: two different meanings of "today" on one page would be worse than
    either. The week starts on Monday. Rolling aliases ("7d", "30d") are
    deliberately absent - they would mean "the last seven days", which is a
    different window from "this week" and would make the button's label wrong
    on six days out of seven.

    custom takes the two epochs the panel sends. Either side may be missing
    ("from this date onwards" / "up to this date"), and reversed bounds are
    swapped rather than rejected, because the two inputs are independent and
    an empty end is the normal case.
    """
    v = str(value or "").strip().lower()
    if v in ("today", "day", "1d"):
        return app._local_midnight(), None
    if v in ("week", "w"):
        return app._local_midnight(days_back=wb_time.localtime().tm_wday), None
    if v in ("month", "m"):
        return wb_time.month_start(), None
    if v == "custom":
        lo, hi = app._epoch_or_none(since), app._epoch_or_none(until)
        if lo is not None and hi is not None and hi < lo:
            lo, hi = hi, lo
        return lo, hi
    return None, None


def range_query(query):
    """Pull the three range parameters out of a parsed query string.

    parse_qs hands every key back as a list, and an older panel that sends
    none of them at all is the normal case, so every lookup falls back to
    None - which range_window() reads as "no filter on that side".
    """
    def first(name):
        values = query.get(name) or [None]
        return values[0] if values else None
    return first("range"), first("since"), first("until")


def _usage_board_window(period, since, until, now):
    if period in ("d3", "d30"):
        return now - (3 if period == "d3" else 30) * 86400, now
    return app.range_window(period, since, until)


def row_outcome(row):
    """Terminal state of a request row.

    Rows written before the outcome field existed only carry error/status,
    so they fall back to that: an error row is a failure, anything else is a
    completed request. One helper keeps every reader agreeing on the answer.
    """
    o = row.get("outcome")
    if o:
        return o
    return "failed" if row.get("error") else "completed"


def _best_cached_tokens(usage):
    """Best cache-hit value across every alias the upstreams emit (E3).

    Order mirrors the panel: prompt_tokens_details.cached_tokens >
    prompt_cache_hit_tokens > cache_read_input_tokens > cached_tokens >
    input_tokens_details.cached_tokens > completion_tokens_details.
    First positive value wins; zero aliases never shadow a real hit.
    """
    if not isinstance(usage, dict):
        return 0
    prompt_details = usage.get("prompt_tokens_details") or {}
    input_details = usage.get("input_tokens_details") or {}
    details = usage.get("completion_tokens_details") or {}
    for value in (prompt_details.get("cached_tokens"),
                  usage.get("prompt_cache_hit_tokens"),
                  usage.get("cache_read_input_tokens"),
                  usage.get("cached_tokens"),
                  input_details.get("cached_tokens"),
                  details.get("cached_tokens")):
        try:
            number = float(value or 0)
        except (TypeError, ValueError):
            continue
        if number > 0:
            # Token counts must stay integers: the Codex client parses
            # response.completed strictly and rejects 123.0 (invalid number).
            return int(number)
    return 0


def apply_credit_to_account(account, row, *, accounts_dir=None):
    """Apply one completed event's credit to its cached account balance.

    This is the single hook used by Python, Go native and the Go policy observer.
    It is switchable, idempotent and never raises into the request path.
    """
    try:
        if not isinstance(row, dict) or row.get("credit_applied"):
            return False
        if row.get("error") or row.get("outcome") not in (None, "completed"):
            return False
        amount = float(row.get("credit") or 0)
        if not math.isfinite(amount) or amount <= 0 or amount > 5000.0:
            return False
        directory = accounts_dir or getattr(app, "ACCOUNTS_DIR", None)
        if directory and not wb_settings.realtime_credit_deduct(directory):
            return False
        if account is None:
            return False
        account.consume_credit(amount)
        row["credit_applied"] = True
        if not row.get("credit_source"):
            row["credit_source"] = "upstream_response"
        return True
    except Exception:
        return False


def record_usage(model, usage, stream=None, elapsed_ms=None, ttft_ms=None, gen_ms=None, fp=None,
                account=None, outcome="completed", key=None, effort=None,
                requested_model=None, fallback_from=None, realm=None, proxy_slot=None, proxy_exit=None,
                kind="chat", media=None, request_id=None, status=None, auto_retry=False,
                build_only=False, routing_order=None, fallback_stage=None, hops=None):
    """Record one finished request as exactly one JSONL row.

    A request without a usage block still gets a row (flagged usage_missing):
    skipping it entirely used to drop the request from the request count,
    success rate and latency samples, not just from the token totals.

    outcome is the terminal state: completed / client_aborted /
    upstream_aborted / failed. It is deliberately not called status, because
    status already means the HTTP status code on error rows.

    key is the settings id of the client API key that paid for the request,
    never the secret itself. It is passed in explicitly rather than read from
    a thread-local: one keep-alive thread serves many requests, so an implicit
    channel would attribute spend to the wrong key silently, while a missed
    call site only shows up as an extra "no key" row.

    effort is the reasoning effort the request actually ran at, as resolved by
    build_upstream_body(). It is written only when the model has one: a model
    without reasoning controls has nothing to report, and rows written before
    this field existed cannot be told apart from it anyway.
    """
    fields = app._extract_usage(usage) or {}
    usage_missing = not fields
    row = {
        "at": time.time(),
        "iso": wb_time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": model,
        "stream": bool(stream),
        "outcome": outcome,
        # 请求类型：chat / image / video。默认 chat，旧调用点一个字不用改；
        # 旧行没有这个字段，读的一侧按 chat 处理（row.get("kind", "chat")）。
        "kind": kind,
        "elapsed_ms": elapsed_ms,
        "ttft_ms": ttft_ms,
        "gen_ms": gen_ms,
    }
    if requested_model and requested_model != model:
        row["requested_model"] = requested_model
    if fallback_from and fallback_from != model:
        row["fallback_from"] = fallback_from
    if routing_order:
        row["routing_order"] = list(routing_order)
    if fallback_stage:
        row["fallback_stage"] = fallback_stage
    if hops:
        row["hops"] = int(hops)
    if request_id:
        row["request_id"] = request_id
    if auto_retry:
        row["auto_retry"] = True
    if status is not None:
        row["status"] = status
    if usage_missing:
        row["usage_missing"] = True
    row.update(fields)
    if fp:
        row.update(fp)
    if account:
        row["account"] = account
    if proxy_slot:
        row["proxy_slot"] = proxy_slot
    if proxy_exit:
        row["proxy_exit"] = proxy_exit
    acc = app.POOL.get(account) if (account and app.POOL) else None
    row["realm"] = realm or (acc.realm if acc else app.CURRENT_REALM)
    # The refresher visits one account per tick, so on a large pool the cached
    # balance can be hours old; subtract this request's real cost at once so
    # reserve_credits keeps working between refreshes (#442).
    if not build_only and acc and fields.get("credit"):
        apply_credit_to_account(acc, row, accounts_dir=getattr(app, "ACCOUNTS_DIR", None))
    # Always written, even when the caller presented no key. The empty value is
    # what separates "ran without a key" from rows written before the field
    # existed; the dashboard reports those as two different buckets, and a
    # missing field is the only evidence of the cutover that survives.
    row["key"] = key or ""
    # The price policy this request is measured against, stored as a reference
    # so the table can be de-duplicated and swept. A row written before the
    # table existed has no reference and falls back to the timeline.
    if kind == "web":
        row["cost_policy"] = "web"
    elif kind == "embedding":
        row["cost_policy"] = "embedding"
    elif kind != "chat":
        # 媒体模型不在 chat 价目表里，current_policy_id() 会给一个 chat 的默认策略，
        # 那会让「按价目表统计」把媒体请求算进某个 chat 策略的样本里。
        row["cost_policy"] = (
            "media" if kind in ("image", "video") else "audio")
    else:
        row["cost_policy"] = ("codearts:unpriced" if realm == "codearts"
                              else ("raccoon:unpriced" if realm == "raccoon"
                                    else wb_pricing.current_policy_id(model)))
    # Only when the request had one: the panel shows a chip for rows that carry
    # the field, and a model without reasoning controls has nothing to report.
    if effort:
        row["reasoning_effort"] = effort
    # 媒体调用的计费参数：**只记有值的**，不给 chat 行塞一堆 null。
    # 没有这一块，一行 usage 只剩一个 credit 数值，事后无法解释它怎么算出来的。
    if isinstance(media, dict):
        for field in ("seconds", "resolution", "aspect_ratio", "image_to_video"):
            if media.get(field) is not None:
                row[field] = media[field]
    # Derived per-request rates (None-safe).
    if gen_ms and gen_ms > 0:
        row["tokens_per_sec"] = round(fields.get("completion_tokens", 0) / (gen_ms / 1000.0), 2)
    # Share the denominator with the aggregate view (compute_usage_analytics),
    # otherwise the per-request row and the rollup disagree on the same data.
    if fields.get("prompt_tokens", 0) > 0:
        row["cache_hit_pct"] = round(fields.get("cached_tokens", 0) * 100.0
                                     / fields["prompt_tokens"], 1)
    if build_only:
        return row
    app._persist_usage(row, "usage persist failed")
    try:
        t_tokens = fields.get("total_tokens", 0)
        dur = f" {elapsed_ms:.0f}ms" if elapsed_ms is not None else ""
        acc_tag = f" acct={account[:8]}" if account else ""
        egress_tag = (f" slot={proxy_slot} egress={proxy_exit}"
                      if proxy_slot or proxy_exit else "")
        key_tag = f" key={app.key_label(key)}" if key else ""
        speed_tag = f" {row.get('tokens_per_sec', 0)}t/s" if row.get("tokens_per_sec") else ""
        miss_tag = " usage=missing" if usage_missing else ""
        if kind == "chat":
            app.log(f"chat done: model={model}{acc_tag}{egress_tag}{key_tag}{dur} tokens={t_tokens} (in={fields.get('prompt_tokens',0)} out={fields.get('completion_tokens',0)}){speed_tag}{miss_tag}", tag="chat")
        else:
            # 媒体请求没有 token 概念，日志行只说"谁的哪个模型、花了多少、用多久"，
            # 并用 kind 当 tag，这样「运行日志」页能单独筛出媒体。
            credit_tag = (" %.2f 积分" % fields["credit"]) if fields.get("credit") else ""
            app.log(f"{kind} done: model={model}{acc_tag}{egress_tag}{key_tag}{dur}{credit_tag}", tag=kind)
    except Exception:
        pass
    return row


def key_credit_exhausted(key_entry, key_id):
    """这个 API Key 的累计积分额度是否已经用完。

    返回 (exhausted, used, limit)。limit <= 0 视为不限，永远 False。
    「用完」= 已记账积分 >= 上限，与日 token 限量同一口径：不预判本次成本，
    因此最后一单可能略微超额（积分只有请求结束才知道）。
    """
    try:
        limit = float((key_entry or {}).get("credit_limit") or 0)
    except (TypeError, ValueError):
        limit = 0.0
    if limit <= 0:
        return False, 0.0, 0.0
    try:
        used = wb_keyquota.used(app.USAGE_DIR, key_id)
    except Exception as exc:
        app.log("credit quota check failed: %s" % (exc,))
        return False, 0.0, limit
    return round(used, 8) >= limit, used, limit


def record_upstream_usage(upstream, requested_model, usage, **kwargs):
    """Record the model actually billed upstream, preserving the client alias."""
    finalize = getattr(upstream, "finish_credit_sample", None)
    if callable(finalize):
        # CodeArts reports token usage but not a per-request credit value.
        # Settle the cumulative-credit delta here, at the single accounting
        # point shared by chat/responses/messages and streaming/non-streaming.
        usage = finalize(usage)
    billed_model = getattr(upstream, "_wb_billed_model", requested_model)
    fallback_from = getattr(upstream, "_wb_fallback_from", None)
    auto_retry = bool(getattr(upstream, "_wb_auto_retry", False))
    # 出口归因（#743）：每条完成行都带上响应对象的账号槽位与实际出口。
    account = app.POOL.get(getattr(upstream, "_wb_account_uid", "")) if app.POOL else None
    if account is not None:
        kwargs.setdefault("proxy_slot", account.proxy_slot)
        kwargs.setdefault("proxy_exit", app.egress_exit(account.proxy))
    routing_order = getattr(upstream, "_wb_routing_order", None)
    fallback_stage = getattr(upstream, "_wb_fallback_stage", None)
    hops = getattr(upstream, "_wb_fallback_hops", None)
    if routing_order is not None:
        kwargs.setdefault("routing_order", routing_order)
    if fallback_stage:
        kwargs.setdefault("fallback_stage", fallback_stage)
    if hops:
        kwargs.setdefault("hops", hops)
    app.record_usage(billed_model, usage, requested_model=requested_model,
                 fallback_from=fallback_from, auto_retry=auto_retry, **kwargs)


def _after_usage_commit(row):
    # The daily guard is evaluated on the next request. Let its cached fold
    # observe this row immediately instead of handing the same account a
    # request for up to _STATS_TTL seconds after it crossed the limit.
    with app._daily_usage_lock:
        app._daily_usage["at"] = 0.0
    if app.row_outcome(row) == "completed":
        app._live_usage.add_completed(row.get("total_tokens"))


def _persist_usage(row, fail_label):
    """Append one usage row as a JSONL line.

    usage-summary.json used to be rewritten on every single request - a full
    json.dumps of the running totals, a uniquely named temp file and an
    os.replace, plus the deep copy that fed it. Nothing in the tree ever
    loads that file (every aggregate re-reads usage.jsonl), so the work was
    pure overhead on the request path. One append per request now.
    """
    try:
        if not wb_usage_io.append_line(
                app.USAGE_LOG, json.dumps(row, ensure_ascii=False),
                lambda error: app.log("%s: %s" % (fail_label, error))):
            return
        if app.USAGE_DB is not None and not getattr(app.USAGE_DB, "primary", False):
            app.USAGE_DB.wake.set()
        app._after_usage_commit(row)
    except Exception as exc:
        app.log("%s: %s" % (fail_label, exc))


def codearts_blocked_response(handler, model, exc, t_start, key_id, *,
                              protocol="chat", streaming=False, usage=None, first_ms=None):
    """Only the fixed diagnosis and the canonical code enter the usage ledger."""
    message = str(exc)
    app.record_error(model, 403, message, elapsed_ms=int((time.time() - t_start) * 1000),
                     account=exc.account_uid, key=key_id, realm="codearts",
                     error_code="81011", stream=streaming, usage=usage, ttft_ms=first_ms)
    if not streaming:
        if protocol == "messages":
            return handler._anthropic_error(403, message, "permission_error")
        return handler._error(403, message)
    # HTTP headers have already been committed. End with one protocol error,
    # without emitting a successful finish or attempting to reopen upstream.
    if protocol == "messages":
        frame = app.anthropic_sse_frame("error", {"error": {
            "type": "permission_error", "message": message, "code": exc.code}})
    elif protocol == "responses":
        frame = app.responses_stream_error_frame(message, code=exc.code)
    else:
        frame = app.chat_stream_error_frame(message, code=exc.code)
    try:
        handler.wfile.write(frame)
        handler.wfile.flush()
    except OSError:
        pass


def upstream_failure_response(handler, model, exc, t_start, key_id=None):
    """一次上游失败的统一出口：先定状态码，再落盘，最后回客户端。

    池空（no usable account）是 **503**——等上游配额恢复，或者去面板加号；
    其余是 **502**——查上游链路。顺序不能反：先记 502 再把响应改成 503，会
    让日志与 `usage/usage.jsonl` 把"该等"记成"该查"，按状态码统计 5xx 时
    两者混在一起（issue #666）。

    两条链路（`/v1/responses`、`/v1/chat/completions`）原本各写一遍同样的
    判断；收到这里后，状态码只有一个决定点，用量行与客户端看到的是同一个。
    """
    if isinstance(exc, wb_codearts.CodeArtsContentBlocked):
        return codearts_blocked_response(handler, model, exc, t_start, key_id)
    message = str(exc)
    # 上游 400/422 是「这个请求本身不对」（模型名该出口不认识、参数非法），
    # 换账号也修不好，把它报成 502 只会让客户端以为链路故障、反复重试。
    # 保持 4xx 并把上游原话带回去，客户端才看得懂该改什么。
    upstream_code = getattr(exc, "code", None)
    if upstream_code in (400, 422):
        detail = ""
        try:
            raw = app.read_http_error(exc, 300)
            detail = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
        except Exception:
            detail = ""
        app.record_error(model, 400, message, elapsed_ms=int((time.time() - t_start) * 1000),
                     account=getattr(exc, "account_uid", None), key=key_id)
        return handler._error(
            400, "upstream rejected the request: %s%s"
            % (message, (" - " + detail.strip()) if detail.strip() else ""),
            "invalid_request_error")
    if message.startswith("no usable account"):
        status = 503
    else:
        # 上游 5xx（如 CodeArts 504 Backend timeout）如实透传对应状态码，
        # 不再一律压成 502——否则客户端把「后端超时」误当网关故障。
        passthrough = getattr(exc, "http_status", None)
        status = passthrough if isinstance(passthrough, int) and 500 <= passthrough <= 599 else 502
    app.record_error(model, status, message,
                 elapsed_ms=int((time.time() - t_start) * 1000),
                 account=getattr(exc, "account_uid", None),
                 key=key_id)
    if status == 503:
        return handler._error(503, message +
                              " - add or enable one at the dashboard (/)")
    if status == 504:
        return handler._error(504, "upstream timeout: %s" % exc)
    return handler._error(status, "upstream unreachable: %s" % exc)


def record_error(model, status, message, elapsed_ms=None, account=None,
                 usage=None, stream=None, ttft_ms=None, gen_ms=None, fp=None,
                 outcome="failed", key=None, realm=None, proxy_slot=None,
                 proxy_exit=None, kind="chat", request_id=None, auto_retry=False,
                 error_code=None):
    """Record one failed request as exactly one JSONL row.

    Passing the account uid records which account the request was bound to, so
    per-realm success rates attribute the failure by fact instead of falling
    back to guessing from the model name.

    The usage argument carries whatever the upstream had already reported when
    a stream broke. An aborted stream used to write an error row AND a usage
    row, so one request counted as both a failure and a success; the token
    totals stay accurate here without inflating the request count.

    status stays the HTTP status code; outcome is the terminal state, so the
    two never disagree about what the field means.

    key is the client API key's settings id, same as record_usage. It is the
    only way a rejected request can be attributed to a key, so failures on the
    key's model whitelist still land on the right row instead of vanishing
    into the unattributed bucket.
    """
    fields = app._extract_usage(usage) or {}
    row = {
        "at": time.time(),
        "iso": wb_time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": model,
        "error": True,
        "outcome": outcome,
        "kind": kind,
        "status": status,
        "message": str(message)[:200],
        "elapsed_ms": elapsed_ms,
    }
    if error_code:
        row["error_code"] = error_code
    if stream is not None:
        row["stream"] = bool(stream)
    if request_id:
        row["request_id"] = request_id
    if auto_retry:
        row["auto_retry"] = True
    if ttft_ms is not None:
        row["ttft_ms"] = ttft_ms
    if gen_ms is not None:
        row["gen_ms"] = gen_ms
    row.update(fields)
    if fp:
        row.update(fp)
    if realm:
        row["realm"] = realm
    if account:
        row["account"] = account
        acc = app.POOL.get(account) if app.POOL else None
        if not realm:
            row["realm"] = acc.realm if acc else app.CURRENT_REALM
    if proxy_slot:
        row["proxy_slot"] = proxy_slot
    if proxy_exit:
        row["proxy_exit"] = proxy_exit
    row["key"] = key or ""
    if kind == "web":
        row["cost_policy"] = "web"
    elif kind == "embedding":
        row["cost_policy"] = "embedding"
    elif kind != "chat":
        row["cost_policy"] = (
            "media" if kind in ("image", "video") else "audio")
    else:
        row["cost_policy"] = (
            "codearts:unpriced" if realm == "codearts"
            else ("raccoon:unpriced" if realm == "raccoon"
                  else wb_pricing.current_policy_id(model)))
    app._persist_usage(row, "error persist failed")
    dur = f" {elapsed_ms:.0f}ms" if elapsed_ms is not None else ""
    # 账号与终态也带上看板日志。上面那段本来就把 account 写进了 JSONL，但日志
    # 行一直没打出来——出错时最想知道的「哪个账号、什么终态」反而要回去翻
    # usage.jsonl，而 chat done 那条早就有 acct= 了，两侧不对称。
    acc_tag = f" acct={account[:8]}" if account else ""
    egress_tag = (f" slot={proxy_slot} egress={proxy_exit}"
                  if proxy_slot or proxy_exit else "")
    app.log(f"request error: model={model}{dur}{acc_tag}{egress_tag} status={status} outcome={outcome} msg={str(message)[:180]}",
        level="ERROR", tag=kind)
    return row
