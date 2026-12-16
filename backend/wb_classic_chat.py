"""ChatRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

import json
import wb_workers
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
import wb_accounts
import wb_codearts
import wb_egress
import wb_realm_fallback
from wb_usage_events import codearts_blocked_response
import wb_settings
import wb_upstream_pool


def initialize(runtime):
    global app
    app = runtime





class ChatRoutes:
    def _dispatch_chat_post(self, path, payload):
        # 先挡背景请求：Codex 自己发的（记忆整理／环境建议／自动复核）
        # 不算「使用者实际使用」，一律本地拒绝，不碰上游。
        if app.BLOCK_BACKGROUND_REQUESTS:
            reason = app.background_request_reason(payload)
            if reason:
                try:
                    app.log("background request blocked: model=%s trigger=(%s)"
                        % (payload.get("model"), reason), level="INFO")
                except Exception:
                    pass
                return self._error(400, app.background_request_message(reason),
                                   "invalid_request_error")
        if path in ("/v1/responses", "/responses",
                    "/v1/responses/compact", "/responses/compact"):
            return self._handle_responses(payload)
        # Diagnostics: what the client actually asked for, and what we forward.
        # Only the knobs that change behaviour are logged - never message text.
        session_key = app.extract_session_key(self.headers, payload)
        want_stream = bool(payload.get("stream"))
        t_start = time.time()
        explicit_realm = self._request_realm()
        req_realm = explicit_realm or app.CURRENT_REALM
        # Unified model (off by default): resolve the client-facing name into
        # this exit's real id *after* the realm is known but before any
        # key/banned/disabled check, so a model closed on another exit cannot
        # leak here. _client_model still holds the original for key checks.
        app.resolve_unified_model_in_payload(payload, req_realm, self)
        model = payload.get("model") or "hy4-preview"
        if req_realm == "codearts":
            blocked = self._banned_model_error(payload.get("model")) or self._key_model_error(payload.get("model"))
            if blocked:
                return self._error(400, blocked, "invalid_request_error")
            # CodeArts 不走 WorkBuddy 的 build_upstream_body / 账号池：请求体、
            # 超时、错误映射都由 wb_codearts 负责，回程复用下面的处理器。
            return self._handle_codearts_chat(payload, session_key, req_realm)
        if req_realm == "raccoon":
            blocked = self._banned_model_error(payload.get("model")) or self._key_model_error(payload.get("model"))
            if blocked:
                return self._error(400, blocked, "invalid_request_error")
            return self._handle_raccoon_chat(payload, session_key, req_realm)
        app._normalize_client_effort(self, payload)
        forwarded = app.build_upstream_body(payload)
        given = app.client_effort_of(payload) or payload.get("reasoning") \
            or payload.get("thinking") or payload.get("enable_thinking")
        app.log(
            "chat: model=%s client_effort=%r -> upstream_effort=%r stream=%s msgs=%d key=%s"
            % (
                payload.get("model"),
                given,
                app.upstream_effort_of(forwarded, payload.get("model")),
                bool(payload.get("stream")),
                len(forwarded.get("messages") or []),
                app.key_label(self._key_id()) or "-",
            )
        )
        fp = app._fp_with_unified(app.prompt_fingerprint(forwarded.get("messages")), self)
        try:
            blocked = self._cross_realm_error(payload.get("model"), req_realm)
            if blocked:
                return self._error(400, blocked, "invalid_request_error")
            banned = self._banned_model_error(payload.get("model"))
            if banned:
                return self._error(400, banned, "invalid_request_error")
            key_blocked = self._key_model_error(payload.get("model"))
            if key_blocked:
                return self._error(400, key_blocked, "invalid_request_error")
            upstream, account, effort, served_realm = wb_realm_fallback.open_cross_upstream(
                payload, session_key=session_key, target_realm=req_realm,
                allow_realm_fallback=wb_realm_fallback.allow_fallback(explicit_realm),
                prebuilt_body=forwarded, defer_egress_success=True,
                **app._inference_kwargs(self, fp))
        except app.PinnedAccountError as exc:
            app.record_error(model, exc.status, exc.message[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=exc.account_uid, key=self._key_id())
            return self._error(exc.status, exc.message, "invalid_request_error")
        except app.ContentRejected as exc:
            app.record_error(model, 403, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            return self._error(403, "upstream 403: %s" % (exc.detail or "content rejected"),
                               "invalid_request_error")
        except app.LocalNetworkError as exc:
            app.record_error(model, 503, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            return self._error(503, "本机网络不可用：%s - 请检查本机网络/代理后重试"
                                    "（本次不计入账号熔断）" % (exc.detail or "DNS/路由失败"),
                               "invalid_request_error")
        except wb_accounts.TLSVerifyError as exc:
            app.record_error(model, 502, str(exc)[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         key=self._key_id())
            return self._error(502, str(exc), "invalid_request_error")
        except app.RateLimited as exc:
            app.record_error(model, 429, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            return self._rate_limited(exc)
        except urllib.error.HTTPError as exc:
            detail = app.read_http_error(exc, 600).decode("utf-8", "replace")
            app.maybe_dump_11_128(exc, detail, "chat", model, fp=fp,
                              stream=want_stream,
                              client_headers=getattr(self, "headers", None))
            app.record_error(model, exc.code, detail,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         proxy_slot=getattr(exc, "proxy_slot", None),
                         proxy_exit=getattr(exc, "proxy_exit", None),
                         key=self._key_id())
            return self._error(exc.code, f"upstream {exc.code}: {detail}")
        except Exception as exc:
            # Only a genuinely empty/cooling pool is a 503. A throttled model
            # is reported as 429 by _rate_limited above instead.
            return app.upstream_failure_response(self, model, exc, t_start,
                                             self._key_id())
        with upstream:
            # 正文/空闲超时重试：第一段同账号同模型（reopen_stream），
            # 第二段仍超时才换账号同模型（reopen_other_account）。两者只是
            # 重新 open_upstream()，不会继承/置位 6004；因此这两段重试
            # 不触发下面 open_upstream 里的 6004 模型降级循环。
            def reopen_stream():
                # Same account, same egress: only the TCP connection is new.
                return app.open_upstream(
                    payload, session_key=session_key, target_realm=served_realm,
                    prebuilt_body=forwarded, pin_account=account,
                    defer_egress_success=True,
                    **app.key_open_kwargs(getattr(self, "key_entry", None)))
            def reopen_other_account():
                # 300s 无正文的中断：换账号、同模型重开一次。
                return app.open_upstream(
                    payload, session_key=session_key, target_realm=served_realm,
                    prebuilt_body=forwarded, extra_exclude={account.uid},
                    defer_egress_success=True,
                    **app.key_open_kwargs(getattr(self, "key_entry", None)))
            if want_stream:
                return self._chat_stream_response(
                    upstream, model, fp, account, t_start, effort=effort,
                    # 回退到 CodeArts 之后没有「同号重连」这回事：realm 变了，
                    # 不能拿 CodeArts 的流去跟 WorkBuddy 的账号配对。
                    reopen=None if served_realm in ("codearts", "raccoon") else reopen_stream,
                    reopen_other=None if served_realm in ("codearts", "raccoon") else reopen_other_account,
                    realm=served_realm)
            return self._chat_nonstream_response(
                upstream, model, fp, account, t_start, effort=effort,
                reopen=None if served_realm in ("codearts", "raccoon") else reopen_stream,
                realm=served_realm)

    class _ChatDisconnect:
        """One short-lived poller for all blocking Chat SSE reads."""
        _lock = threading.Lock()
        _active = set()
        _worker = None

        def __init__(self, client, upstream):
            self.client = client
            self.upstream = upstream
            self.fp = getattr(upstream, "fp", None)
            self.sock = getattr(getattr(self.fp, "raw", None), "_sock", None)
            if self.sock is None:
                self.sock = getattr(self.fp, "_sock", None)
            self.cancelled = False

        def __enter__(self):
            if isinstance(self.client, socket.socket) and isinstance(self.sock, socket.socket):
                cls = type(self)
                with cls._lock:
                    if cls._worker is None:
                        worker = threading.Thread(target=cls._run, name="wb-chat-disconnect", daemon=True)
                        worker.start()
                        cls._worker = worker
                    cls._active.add(self)
            return self

        def __exit__(self, exc_type, exc, tb):
            with self._lock:
                self._active.discard(self)
            # Shutdown can surface as EOF, IncompleteRead or OSError. Route
            # each through client_aborted, never through upstream retry.
            if self.cancelled:
                raise ConnectionAbortedError("chat client disconnected")

        @classmethod
        def _run(cls):
            while True:
                time.sleep(.1)
                with cls._lock:
                    if not cls._active:
                        cls._worker = None
                        return
                    streams = tuple(cls._active)
                for stream in streams:
                    with cls._lock:
                        if stream in cls._active and stream._gone():
                            cls._active.remove(stream)
                            stream._interrupt()

        def _gone(self):
            import select
            try:
                # poll handles descriptors above FD_SETSIZE on Unix. Windows
                # select limits the number of sockets, not their values.
                if hasattr(select, "poll"):
                    poll = select.poll()
                    poll.register(self.client, select.POLLIN)
                    ready = poll.poll(0)
                else:
                    ready = select.select([self.client], [], [], 0)[0]
                return bool(ready) and not self.client.recv(1, socket.MSG_PEEK)
            except (BlockingIOError, InterruptedError):
                return False
            except (OSError, ValueError):
                return True

        def _interrupt(self):
            # _PooledResponse detaches fp before deciding whether to reuse
            # the socket. Disable reuse BEFORE the ownership check. If fp
            # was already detached, another request may own this transport.
            self.upstream.will_close = True
            if self.upstream.fp is not self.fp:
                return
            self.cancelled = True
            try:
                # close() can block on the buffered reader's lock.
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _chat_stream_response(self, upstream, model, fp, account, t_start, effort=None,
                              reopen=None, reopen_other=None, headers_sent=False,
                              retried=False, retried_same=False, realm=None):
            if not headers_sent:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                if app.cors_origin_allowed(self.path):
                    self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
            # A retry reuses the headers already on the wire; the client has not
            # seen a single byte, so a fresh chunk id is safe.
            stream_chunk_id = f"chatcmpl-wb-{uuid.uuid4().hex[:16]}"
            # Synthesized text/tool frames must carry the same name the client
            # sent, like the upstream frames rewritten below.
            echo_model = app.client_facing_model(self, model)
            emitted = False
            content_emitted = False
            last_usage = None
            frame_credit = 0.0
            first_ms = None
            streamed_text = []
            leak_filter = app.LeakedToolCallStreamFilter()
            synthesized_calls = False
            pending_finish = None
            stream_error = False
            stream_error_status = 502
            # 写出缓冲：一个读取块里的事件合成一次 write。
            # wfile 是 wbufsize=0 的**无缓冲**文件（StreamRequestHandler 默认），
            # 每个 chunk 直接落成一次 sendall —— 一次 syscall 加一次 GIL 交还。
            # 真机 10 秒 5043 次 sendto，对应约一万次 futex，占全部 futex 的一成。
            # 攒到「下一个可能阻塞的读之前」再写，不改变任何延迟：块边界就是
            # socket 里当前已经有的全部字节（见 iter_sse_lines 的 before_read）。
            out_buf = []
            heartbeat = app.SSEHeartbeat(
                lambda data: (self.wfile.write(data), self.wfile.flush()))
            # Egress accounting is settled when the read finishes, not when the
            # headers arrive: a stream that dies mid-body must leave a streak
            # behind (issue #522). retried means this request already had a
            # failed read; a successful retry does not erase that signal.
            egress_on = wb_settings.egress_backoff_enabled(app.ACCOUNTS_DIR)
            egress_key = None
            if egress_on:
                egress_key = wb_upstream_pool.egress_key(
                    account.chat_base_url() + getattr(account, "chat_path", app.CHAT_PATH),
                account.proxy)

            def flush_out():
                if out_buf:
                    heartbeat.write(b"".join(out_buf))
                    del out_buf[:]

            def write_chunk(payload):
                nonlocal emitted, first_ms, content_emitted
                if first_ms is None:
                    first_ms = int((time.time() - t_start) * 1000)
                emitted = True
                # “正文”才算内容：role / reasoning / 空 content 都不算。
                # 300s 无正文时可以换账号重开，不会让客户端看到半截正文。
                if not content_emitted and (
                        '"tool_calls"' in payload
                        or re.search(r'"content"\s*:\s*"[^"]', payload)):
                    content_emitted = True
                out_buf.append(f"data: {payload}\n\n".encode("utf-8"))

            def release(actions):
                nonlocal synthesized_calls
                for action in actions:
                    if action[0] == "text":
                        if action[1]:
                            write_chunk(app.chat_text_chunk(echo_model, action[1], chunk_id=stream_chunk_id))
                    else:
                        synthesized_calls = True
                        for payload in app.chat_tool_call_chunks(echo_model, action[1], chunk_id=stream_chunk_id):
                            write_chunk(payload)

            disconnect = app.Handler._ChatDisconnect(getattr(self, "connection", None), upstream)

            def before_read():
                flush_out()
                # Iterators without an interruptible socket still get the
                # original between-reads disconnect check.
                if disconnect.cancelled or (not isinstance(disconnect.sock, socket.socket)
                        and isinstance(disconnect.client, socket.socket) and disconnect._gone()):
                    raise ConnectionAbortedError("chat client disconnected")

            try:
                with heartbeat, disconnect:
                    for line in app.iter_sse_lines(upstream, before_read=before_read):
                        data = app.strip_data_prefix(line.decode("utf-8", "replace"))
                        if data == "[DONE]":
                            if os.environ.get("WB_STOP_AT_SSE_DONE", "").strip().lower() in ("1", "true", "yes", "on"):
                                break
                            continue
                        if not data or data.startswith(":"):
                            continue
                        maybe = None
                        try:
                            maybe = wb_workers.decode_event(data)
                        except Exception:
                            maybe = None
                        failure = app._sse_error_fields(maybe)
                        if failure:
                            message, code = failure
                            pending_finish = "error"
                            stream_error = True
                            stream_error_status = app._sse_error_status(code)
                            flush_out()
                            heartbeat.write(app.chat_stream_error_frame(
                                message, code=code))
                            break
                        if isinstance(maybe, dict):
                            try:
                                reported = float(maybe.get("credit") or 0)
                            except (TypeError, ValueError):
                                reported = 0.0
                            if reported > 0 and reported >= frame_credit:
                                frame_credit = reported
                                merged = dict(last_usage or {})
                                merged["credit"] = reported
                                merged["credit_source"] = "upstream_response"
                                last_usage = merged
                            u = maybe.get("usage")
                            if u:
                                if last_usage is None or (u.get("total_tokens") or 0) >= (last_usage.get("total_tokens") or 0):
                                    last_usage = u
                                # Usage belongs in a trailing choices-less frame (the
                                # include_usage contract), not on a chunk that also
                                # carries choices: strict clients and downstream
                                # gateways reject the in-band block, and the stream
                                # then ends without billable usage. Re-emitted once
                                # below, after the finish frame.
                                maybe.pop("usage", None)
                            for ch in (maybe.get("choices") or []):
                                delta = ch.get("delta") or {}
                                if delta.get("reasoning_content"):
                                    streamed_text.append(delta["reasoning_content"])
                                piece = delta.get("content")
                                if piece:
                                    streamed_text.append(piece)
                                    # Hold the text back: it may be a call the model
                                    # printed instead of emitting, and a client that
                                    # reads it as prose ends the turn with nothing to
                                    # run ("it keeps stopping by itself").
                                    delta.pop("content", None)
                                    release(leak_filter.feed(piece))
                                if ch.get("finish_reason"):
                                    # Hold the terminator too: whether this turn ends
                                    # in tool_calls is only known once the text has
                                    # been flushed at end of stream.
                                    pending_finish = ch["finish_reason"]
                                    ch["finish_reason"] = None
                        # One response must carry one id. Upstream frames keep the
                        # upstream id while the text frames this gateway rewrites
                        # carry its own `chatcmpl-wb-*` one, so a single reply went
                        # out as two interleaved streams. Clients that key stream
                        # state by id then see the reasoning half (upstream id,
                        # never a finish_reason) and the answer half separately,
                        # and the turn hangs on "still generating" forever even
                        # though both halves arrived. Normalise before emitting.
                        if isinstance(maybe, dict) and maybe.get("id"):
                            maybe["id"] = stream_chunk_id
                        # The upstream may echo its outbound alias (-sg). The
                        # client asked for the logical id, and model-scoped
                        # chunk helpers below must use that same id too.
                        if isinstance(maybe, dict) and maybe.get("model"):
                            maybe["model"] = app.client_facing_model(self, model)
                        # A usage-only upstream frame arrives as
                        # {"choices": [], "usage": {...}}. The usage block was
                        # hoisted out above and is re-emitted once after the
                        # finish frame, so what is left here is an empty shell.
                        # Forwarding it verbatim hands strict clients a chunk
                        # with an empty choices array, which Google Antigravity
                        # rejects with "no choices in chunk" - failing the turn
                        # even though every content frame arrived intact. A
                        # choice-less frame with no error payload carries no
                        # content, so drop the shell.
                        if isinstance(maybe, dict):
                            maybe_choices = maybe.get("choices")
                            if (isinstance(maybe_choices, list) and not maybe_choices
                                    and not maybe.get("error")):
                                continue
                        cleaned = app.clean_chunk(
                            json.dumps(maybe, ensure_ascii=False)
                            if isinstance(maybe, dict) else data)
                        if not cleaned:
                            continue
                        write_chunk(cleaned)
                    if not stream_error:
                        release(leak_filter.flush())
                        if synthesized_calls or pending_finish is not None:
                            write_chunk(app.chat_finish_chunk(
                                model, "tool_calls" if synthesized_calls else pending_finish, chunk_id=stream_chunk_id))
                        if last_usage is not None:
                            write_chunk(app.chat_usage_chunk(
                                model, last_usage, chunk_id=stream_chunk_id))
                        flush_out()
                        if not emitted:
                            err = json.dumps({"error": {
                                "message": "empty upstream stream",
                                "type": "server_error"}})
                            heartbeat.write(f"data: {err}\n\n".encode("utf-8"))
                        heartbeat.write(b"data: [DONE]\n\n")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # Client hung up; still account for what upstream produced.
                wall = int((time.time() - t_start) * 1000)
                app.record_upstream_usage(upstream, model, last_usage, stream=True,
                             elapsed_ms=wall, ttft_ms=first_ms,
                             gen_ms=(wall - first_ms) if first_ms is not None else None,
                             fp=fp, account=account.uid, realm=realm,
                             outcome="client_aborted", key=self._key_id(), effort=effort)
                return
            except wb_codearts.CodeArtsContentBlocked as exc:
                return codearts_blocked_response(
                    self, model, exc, t_start, self._key_id(),
                    streaming=True, usage=last_usage, first_ms=first_ms)
            except Exception as exc:
                # Upstream quit mid-stream (timeout, incomplete read, ...).
                # The client would otherwise get a truncated stream with no
                # terminal marker, and the traceback reached the HTTP layer.
                if egress_on and egress_key:
                    # The egress did not finish the read; record it here instead
                    # of at header time so the streak can actually grow.
                    wb_egress.note_transient(egress_key)
                idle_timeout = (
                    isinstance(exc, (socket.timeout, TimeoutError))
                    or "timed out" in str(exc).lower())
                if idle_timeout and not content_emitted:
                    # 第一段：同账号同模型重开（正文超时默认行为）。
                    # 注意：这里重开的是新的 open_upstream 调用；saw_6004 在
                    # 每次调用里独立初始化，超时本身不可能置位它，也就不会
                    # 走进 6004 降级。只有重开时上游真的返回 429/6004 才会。
                    if not retried_same and reopen is not None:
                        try:
                            upstream.close()
                        except Exception:
                            pass
                        new_upstream = None
                        try:
                            new_upstream, new_account, new_effort = reopen()
                        except Exception:
                            new_upstream = None
                        if new_upstream is not None:
                            try:
                                new_upstream._wb_auto_retry = True
                                return self._chat_stream_response(
                                    new_upstream, model, fp, new_account, t_start,
                                    effort=new_effort, reopen=None, reopen_other=reopen_other,
                                    headers_sent=True, retried_same=True, realm=realm)
                            finally:
                                try:
                                    new_upstream.close()
                                except Exception:
                                    pass
                    # 第二段：同账号仍超时，再换账号同模型重开一次。
                    if (not retried and reopen_other is not None):
                        try:
                            upstream.close()
                        except Exception:
                            pass
                        new_upstream = None
                        try:
                            new_upstream, new_account, new_effort = reopen_other()
                        except Exception:
                            new_upstream = None
                        if new_upstream is not None:
                            try:
                                new_upstream._wb_auto_retry = True
                                return self._chat_stream_response(
                                    new_upstream, model, fp, new_account, t_start,
                                    effort=new_effort, reopen=None, reopen_other=None,
                                    headers_sent=True, retried=True, realm=realm)
                            finally:
                                try:
                                    new_upstream.close()
                                except Exception:
                                    pass
                if not emitted and reopen is not None:
                    # Nothing reached the client yet, so a transparent retry on
                    # the same account/egress looks like a TCP reconnect. One
                    # retry only; the recursive call reuses the sent headers.
                    try:
                        upstream.close()
                    except Exception:
                        pass
                    new_upstream = None
                    try:
                        new_upstream, new_account, new_effort = reopen()
                    except Exception:
                        new_upstream = None
                    if new_upstream is not None:
                        try:
                            return self._chat_stream_response(
                                new_upstream, model, fp, new_account, t_start,
                                effort=new_effort, reopen=None,
                                headers_sent=True, retried=True, realm=realm)
                        finally:
                            try:
                                new_upstream.close()
                            except Exception:
                                pass
                wall = int((time.time() - t_start) * 1000)
                app.record_error(model, 502, "stream aborted: %s" % exc,
                             elapsed_ms=wall, account=account.uid,
                             usage=last_usage, stream=True, ttft_ms=first_ms,
                             gen_ms=(wall - first_ms) if first_ms is not None else None,
                             fp=fp, outcome="upstream_aborted", realm=realm,
                             key=self._key_id(),
                             auto_retry=bool(getattr(upstream, "_wb_auto_retry", False)))
                try:
                    release(leak_filter.flush())
                    if out_buf:
                        self.wfile.write(b"".join(out_buf))
                        self.wfile.flush()
                        del out_buf[:]
                    self.wfile.write(app.chat_stream_error_frame(
                        "upstream stream aborted: %s" % exc))
                    self.wfile.flush()
                except Exception:
                    pass
                return
            if egress_on and egress_key and emitted and not retried:
                # A full read (not a retried one) ends the streak.
                wb_egress.note_success(egress_key)
            wall = int((time.time() - t_start) * 1000)
            if last_usage is None or (last_usage.get("total_tokens") or 0) == 0:
                full_s = "".join(streamed_text)
                if full_s:
                    comp = app.estimate_tokens(full_s)
                    last_usage = {
                        "prompt_tokens": max(1, comp // 2),
                        "completion_tokens": comp,
                        "total_tokens": max(1, comp // 2) + comp,
                        "completion_tokens_details": {"reasoning_tokens": 0},
                        "prompt_tokens_details": {"cached_tokens": 0},
                    }
            outcome = "failed" if pending_finish == "error" else "completed"
            if outcome == "failed":
                app.record_error(getattr(upstream, "_wb_billed_model", model), stream_error_status,
                             "upstream stream finished with error",
                             elapsed_ms=wall, account=account.uid,
                             usage=last_usage, stream=True, ttft_ms=first_ms,
                             gen_ms=(wall - first_ms) if first_ms is not None else None,
                             fp=fp, outcome="failed", realm=realm, key=self._key_id())
            else:
                app.record_upstream_usage(upstream, model, last_usage, stream=True,
                             elapsed_ms=wall, ttft_ms=first_ms,
                             gen_ms=(wall - first_ms) if first_ms is not None else None,
                             fp=fp, account=account.uid, realm=realm,
                             key=self._key_id(), effort=effort)
            return

    def _chat_nonstream_response(self, upstream, model, fp, account, t_start, effort=None,
                                 reopen=None, retried=False, realm=None):
        egress_on = wb_settings.egress_backoff_enabled(app.ACCOUNTS_DIR)
        egress_key = None
        if egress_on:
            egress_key = wb_upstream_pool.egress_key(
                account.chat_base_url() + getattr(account, "chat_path", app.CHAT_PATH),
                account.proxy)
        body_timeout = wb_settings.body_timeout_seconds(
            app.ACCOUNTS_DIR, model, effort or "")
        timed_out = {"v": False}
        body_start = time.time()

        def _abort_body_read():
            timed_out["v"] = True
            try:
                raw = getattr(upstream, "raw", None)
                if raw is not None and hasattr(raw, "shutdown"):
                    raw.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                upstream.close()
            except Exception:
                pass

        body_timer = threading.Timer(body_timeout, _abort_body_read)
        body_timer.daemon = True
        body_timer.start()
        try:
            result = app.aggregate_stream(upstream, model, None)
        except wb_codearts.CodeArtsContentBlocked as exc:
            return codearts_blocked_response(
                self, model, exc, t_start, self._key_id(), protocol="chat")
        except Exception as exc:
            status = 400 if isinstance(exc, app.StreamRequestError) else 502
            if status == 502 and egress_on and egress_key:
                wb_egress.note_transient(egress_key)
            # Timer 与 socket read timeout 可能同时到点：慢机器上 read 先抛，
            # 定时器回调还没跑，单看 timed_out 会漏掉这次重试。
            body_elapsed = time.time() - body_start
            if (not timed_out["v"] and body_elapsed >= body_timeout
                    and (isinstance(exc, (socket.timeout, TimeoutError))
                         or "timed out" in str(exc).lower())):
                timed_out["v"] = True
            # 正文超时（非流式、还没给客户端任何字节）：同账号同模型重试一次。
            if (timed_out["v"] and not retried and reopen is not None
                    and not isinstance(exc, app.StreamRequestError)):
                try:
                    upstream.close()
                except Exception:
                    pass
                new_upstream = None
                try:
                    new_upstream, new_account, new_effort = reopen()
                except Exception:
                    new_upstream = None
                if new_upstream is not None:
                    try:
                        new_upstream._wb_auto_retry = True
                        return self._chat_nonstream_response(
                            new_upstream, model, fp, new_account, t_start,
                            effort=new_effort, reopen=None, retried=True,
                            realm=realm)
                    finally:
                        try:
                            new_upstream.close()
                        except Exception:
                            pass
            message = str(exc)
            if timed_out["v"]:
                message = "body timeout after %ss: %s" % (body_timeout, message)
            app.record_error(model, status, message,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=account.uid, realm=realm, key=self._key_id(),
                         auto_retry=bool(getattr(upstream, "_wb_auto_retry", False)))
            return self._error(status, f"upstream stream error: {message}",
                               "invalid_request_error" if status == 400 else "server_error")
        else:
            body_timer.cancel()
            if egress_on and egress_key:
                wb_egress.note_success(egress_key)
            if isinstance(result, dict):
                try:
                    reported = float(result.get("credit") or 0)
                except (TypeError, ValueError):
                    reported = 0.0
                if reported > 0 and isinstance(result.get("usage"), dict):
                    result["usage"].setdefault("credit", reported)
                    result["usage"].setdefault("credit_source", "upstream_response")
                result["model"] = app.client_facing_model(
                    self, result.get("model") or model)
            wall = int((time.time() - t_start) * 1000)
            first_at = result.get("first_chunk_at")
            # Measured from request arrival so streaming and non-streaming are comparable.
            first_ms = int((first_at - t_start) * 1000) if first_at else None
            app.record_upstream_usage(upstream, model, result.get("usage"), stream=False,
                         elapsed_ms=wall, ttft_ms=first_ms,
                         gen_ms=(wall - first_ms) if first_ms is not None else None,
                         fp=fp, account=account.uid, realm=realm,
                         key=self._key_id(), effort=effort)
        finally:
            try:
                body_timer.cancel()
            except Exception:
                pass
            try:
                upstream.close()
            except Exception:
                pass
        return self._json(200, result)
