"""SSE parsing, heartbeats and Chat aggregation. See wb_proxy for runtime composition."""

import http.client
import json
import wb_workers
import os
import re
import socket
import threading
import time
import uuid


def initialize(runtime):
    global app
    app = runtime
    # CJK 计数走单遍 C 扫描：先 sub 掉 CJK 再按长度差计数，与原来的逐字符 Python
    # 循环逐值相等（64KB ASCII 实测 18.7ms -> 1.25ms）。别换 findall，实测更慢。
    # 调用点：aggregate_stream、_chat_stream_response 的 usage 兜底、
    # /v1/messages/count_tokens。
    app.CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")


def extract_session_key(headers, payload):
    key = (
        headers.get("X-Conversation-Id") or
        headers.get("Conversation-Id") or
        headers.get("X-Session-Id") or
        headers.get("Session-Id") or
        payload.get("conversation_id") or
        payload.get("session_id") or
        (payload.get("metadata") or {}).get("conversation_id")
    )
    if key:
        return str(key).strip()
    return None


def estimate_tokens(text):
    if isinstance(text, str) and len(text) >= 8192:
        return wb_workers.task("tokens", _estimate_local, text)
    return _estimate_local(text)


def _estimate_local(text):
    if not text:
        return 0
    if not isinstance(text, str):
        text = str(text)
    cjk = len(text) - len(app.CJK_RE.sub("", text))
    other = len(text) - cjk
    return cjk + max(1, int(other / 3.6)) if text else 0


# 每次向流式响应要多少字节。64 KiB 远大于一条 SSE 事件（典型几百字节），
# 又远小于 http.client 单次 read 的上限，按它切块能把「一行一次 syscall」
# 摊成「一块一次」，同时不会让首字节延迟变差（见 iter_sse_lines）。
SSE_READ_BLOCK = 64 * 1024


class StreamRequestError(RuntimeError):
    """A rejected request reported in an otherwise successful SSE response."""


def _sse_error_fields(chunk):
    if not isinstance(chunk, dict):
        return None
    detail = chunk.get("error")
    outer_code = chunk.get("code")
    if not isinstance(detail, dict):
        if str(outer_code) not in app.REQUEST_SCOPED_ERROR_CODES:
            return None
        detail = chunk
    return (str(detail.get("message") or detail.get("msg")
                or chunk.get("message") or chunk.get("msg") or "upstream stream error"),
            detail.get("code") or outer_code or "upstream_stream_error")


def _sse_error_status(code):
    return 400 if str(code) in app.REQUEST_SCOPED_ERROR_CODES else 502


def iter_sse_lines(source, block_size=SSE_READ_BLOCK, before_read=None):
    """按块读取流式响应并逐行产出，把逐行 read 的 syscall 开销摊掉。

    直接 `for line in resp` 迭代 http.client.HTTPResponse 时，每一行都要走
    一次 read() syscall，而每次 syscall 都要释放并重新抢回 GIL。一轮流式回复
    动辄几千条事件，于是进程大部分时间花在二十来个 handler 线程之间来回交接
    GIL 上，而不是在干活。4 vCPU 真机实测（v1.7.2，15~20 req/s）：10 秒内
    106 214 次 futex，占全部 syscall 时间的 71%，其中约三分之二来自这条逐行
    读取路径。

    read1() 每次最多一次底层 syscall，所以按块取回来再在内存里切行，能把
    syscall 数降一到两个数量级。延迟不变：read1() 一有字节就返回，完整的行
    立刻产出；只有跨块的那一行需要等下一块。

    产出的行**带换行符**，与直接迭代 response 的形状完全一致，调用方一行都
    不用改。没有 read1 的对象（列表、文本模式的文件……）退回普通迭代。

    `before_read` 在每个**可能阻塞的 read1 之前**调一次，调用方可以在这里把
    攒下的写出掉：一个读取块里的事件因此合成一次 write，而下一个字节一到就
    立刻产出——延迟与逐块写完全一样，只是不再一个 chunk 一次 sendall。
    """
    read1 = getattr(source, "read1", None)
    if read1 is None:
        for line in source:
            if before_read is not None:
                before_read()
            yield line
        return
    buf = b""
    while True:
        if before_read is not None:
            before_read()
        chunk = read1(block_size)
        if not chunk:
            # http.client.read1() returns b"" when the peer closes early and
            # does not raise for a Content-Length response; without this check
            # a truncated stream looks like a clean EOF and the retry path in
            # _chat_stream_response never sees it (issue #522).
            remaining = getattr(source, "length", 0) or 0
            if remaining > 0:
                raise http.client.IncompleteRead(b"", remaining)
            break
        buf += chunk
        if b"\n" not in buf:
            continue
        head, _, buf = buf.rpartition(b"\n")
        for line in head.split(b"\n"):
            yield line + b"\n"
    if buf:
        # 上游没以换行收尾时，最后一行照旧要交出去（迭代 response 也是这个形状）。
        yield buf


SSE_HEARTBEAT_SECONDS = 15.0


class SSEHeartbeat:
    """Write SSE comments while the request thread is blocked on the upstream.

    A keepalive checked only before a blocking read cannot run during the very
    silence it is meant to cover. This daemon thread owns the same lock as the
    request's writes, so comments can never split a JSON/SSE frame.
    """

    def __init__(self, write, interval=SSE_HEARTBEAT_SECONDS):
        self._write = write
        self._interval = max(0.05, float(interval))
        self._lock = threading.RLock()
        self._last_write_at = time.monotonic()
        self._stop = threading.Event()
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name="wb-sse-heartbeat", daemon=True)
        self._thread.start()

    def write(self, data):
        if not data:
            return
        with self._lock:
            if self._closed:
                return
            self._write(data)
            self._last_write_at = time.monotonic()

    def _run(self):
        tick = min(0.1, self._interval / 4.0)
        while not self._stop.wait(tick):
            with self._lock:
                if self._closed:
                    return
                idle = time.monotonic() - self._last_write_at
                if idle < self._interval:
                    continue
                try:
                    self._write(b": keepalive\n\n")
                    self._last_write_at = time.monotonic()
                except Exception:
                    self._closed = True
                    return

    def close(self):
        with self._lock:
            self._closed = True
        self._stop.set()
        self._thread.join(timeout=max(0.1, self._interval))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def aggregate_stream(raw_iter, model, resp_id):
    """Fold an SSE stream into one non-streaming chat.completion object.

    `model` is the client-facing id. Upstream chunks may echo an outbound alias
    (for example the intl -sg route); that must not replace the logical model.
    """
    logical_model = model
    content, reasoning, finish = [], [], "stop"
    tool_calls_map = {}
    usage = None
    started = time.time()
    first_chunk_at = None
    saw_done = False
    for line in app.iter_sse_lines(raw_iter):
        data = app.strip_data_prefix(line.decode("utf-8", "replace"))
        if data == "[DONE]":
            saw_done = True
            if os.environ.get("WB_STOP_AT_SSE_DONE", "").strip().lower() in ("1", "true", "yes", "on"):
                break
            continue
        if not data:
            continue
        try:
            chunk = wb_workers.decode_event(data)
        except Exception:
            continue
        if first_chunk_at is None:
            first_chunk_at = time.time()
        failure = app._sse_error_fields(chunk)
        if failure:
            message, code = failure
            error = app.StreamRequestError if app._sse_error_status(code) == 400 else RuntimeError
            raise error("%s (code %s)" % (message, code))
        if chunk.get("id"):
            resp_id = chunk["id"]
        u = chunk.get("usage")
        if u:
            if usage is None or (u.get("total_tokens") or 0) >= (usage.get("total_tokens") or 0):
                usage = u
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning.append(delta["reasoning_content"])
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index")
                if idx is None:
                    idx = len(tool_calls_map)
                fn = tc.get("function") or {}
                call_id = tc.get("id")
                fn_name = fn.get("name") or ""
                fn_args = fn.get("arguments") or ""
                if idx not in tool_calls_map:
                    tool_calls_map[idx] = {
                        "id": call_id or app._new_id("call_"),
                        "type": tc.get("type") or "function",
                        "function": {
                            "name": fn_name,
                            "arguments": fn_args,
                        }
                    }
                else:
                    entry = tool_calls_map[idx]
                    if call_id:
                        entry["id"] = call_id
                    if fn_name:
                        entry["function"]["name"] = (entry["function"]["name"] or "") + fn_name
                    if fn_args:
                        entry["function"]["arguments"] = (entry["function"]["arguments"] or "") + fn_args
            fc = delta.get("function_call")
            # PATCH2-BY-OPS: 上游会在流末尾发 function_call:{"name":"","arguments":""}
            # 占位。原判断对空 dict 成立，会凭空生成 tool_call 并伪造 id，
            # 导致 finish_reason 被改成 "tool_calls"（参数全空）→ 严格客户端死等。
            # 故：只要 name 为空即视为无效占位直接跳过。
            fc_is_empty = (not isinstance(fc, dict)) or (not fc.get("name"))
            if fc and isinstance(fc, dict) and not fc_is_empty:
                idx = 0
                if idx not in tool_calls_map:
                    tool_calls_map[idx] = {
                        "id": app._new_id("call_"),
                        "type": "function",
                        "function": {
                            "name": fc.get("name") or "",
                            "arguments": fc.get("arguments") or "",
                        }
                    }
                else:
                    entry = tool_calls_map[idx]
                    if fc.get("name") and not entry["function"]["name"]:
                        entry["function"]["name"] = fc["name"]
                    if fc.get("arguments"):
                        entry["function"]["arguments"] += fc["arguments"]
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    # A call the model printed instead of emitting arrives as `content`. The
    # Responses path has parsed that shape for a while; this one did not, so the
    # client saw prose, found no call, and ended the turn with nothing to run.
    if not tool_calls_map and app.repair_leaked_tool_calls(message):
        finish = "tool_calls"
    # PATCH2-BY-OPS: 二次防御——剔除「无函数名且无参数」的空 tool_call。
    # 即使上游以 tool_calls 数组形式发空占位，也不会泄漏给客户端。
    if tool_calls_map:
        tool_calls_map = {
            k: v for k, v in tool_calls_map.items()
            if (v.get("function") or {}).get("name")
        }
    # A stream cut off by max_tokens / a dropped connection leaves the last
    # tool call with half-written JSON. Drop those calls instead of handing
    # the client unparsable arguments; only non-empty unparsable strings
    # count as truncated, so no-argument tools survive.
    if tool_calls_map and (finish == "length" or not saw_done):
        tool_calls_map = {
            k: v for k, v in tool_calls_map.items()
            if not app.is_truncated_arguments((v.get("function") or {}).get("arguments"))
        }
    if tool_calls_map:
        ordered_tcs = [tool_calls_map[k] for k in sorted(tool_calls_map.keys())]
        message["tool_calls"] = ordered_tcs
        if finish in ("stop", None):
            finish = "tool_calls"
    elif message.get("tool_calls"):
        # A call recovered from `content` counts as a real one, and it also
        # overrides a "length" the upstream reported for the same turn: the call
        # came through whole, so the turn did not really run out of room.
        finish = "tool_calls"
    elif finish == "tool_calls":
        # 占位被全部过滤掉，无实际工具调用，降级为正常结束，防止客户端无限挂起等待
        finish = "stop"
    if usage is None or (usage.get("total_tokens") or 0) == 0:
        full_c = "".join(content)
        full_r = "".join(reasoning)
        if full_c or full_r:
            comp = app.estimate_tokens(full_c) + app.estimate_tokens(full_r)
            prompt_est = max(1, comp // 2)
            usage = {
                "prompt_tokens": prompt_est,
                "completion_tokens": comp,
                "total_tokens": prompt_est + comp,
                "completion_tokens_details": {"reasoning_tokens": app.estimate_tokens(full_r)},
                "prompt_tokens_details": {"cached_tokens": 0},
            }
    out = {
        "id": resp_id or f"chatcmpl-wb-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": logical_model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if usage:
        app.normalize_usage_cache_aliases(usage)
        out["usage"] = usage
    out["elapsed_ms"] = int((time.time() - started) * 1000)
    out["first_chunk_at"] = first_chunk_at
    return out


# ---------------------------------------------------------------------------
# Responses API (/v1/responses) <-> Chat Completions translation
# ---------------------------------------------------------------------------
#
# Kelivo and other clients can speak OpenAI's newer Responses API. The upstream
# gateway only speaks Chat Completions, so those requests are translated down,
# and the reply is translated back up into Responses objects / SSE events.
def local_ip_addresses():
    """Every non-loopback IPv4 address this machine answers on."""
    found = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in found and not ip.startswith("127."):
                found.append(ip)
    except Exception:
        pass
    if not found:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("8.8.8.8", 80))
            found.append(probe.getsockname()[0])
            probe.close()
        except Exception:
            pass
    return found
