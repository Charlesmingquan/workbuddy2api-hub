"""Opt-in native routes. Python owns policy, leases and all SQLite writes."""
import base64
import hashlib
import io
import json
import secrets
import threading
import time
from http.client import HTTPMessage

import wb_ledger

ROUTES = {"/v1/chat/completions": "chat", "/v1/responses": "responses",
          "/v1/messages": "messages"}
TTL = 45


def _authorization(entry):
    # Legacy settings without created_at synthesize the current minute on
    # every read. Never let that display field invalidate a queued request.
    # Keep every policy field (including future fields) in the comparison.
    if entry is None:
        return None
    return {k: v for k, v in entry.items() if k not in ("created_at", "name")}


class _Decision(BaseException):
    """Leave the Python retry loop without being treated as a failed upstream."""

    def __init__(self, result):
        self.result = result


class Lease:
    def __init__(self, owner, msg, route):
        self.owner = owner
        self.p = owner.p
        self.rid = msg["request_id"]
        self.route = route
        self.lock = threading.Lock()
        self.token = secrets.token_hex(16)
        self.attempt = ""
        self.account = None
        self.seen = set()
        self.seq = 0
        self.closed = False
        self.cancelled = threading.Event()
        self.fingerprint = hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).digest()
        self.plan = None
        self.retry_fingerprint = None
        self.finish_digest = None
        self.stream = bool(msg["body"].get("stream"))
        self.requested = msg["body"].get("model")
        options = msg["body"].get("stream_options") or {}
        self.include_usage = isinstance(options, dict) and bool(options.get("include_usage", True))

    def start(self, msg):
        p = self.p
        lease = self

        class Admission(p.Handler):
            # No socket and no public URL dispatch beyond the fixed allowlist.
            def __init__(self):
                self.command = "POST"
                self.path = msg["route"]
                self.client_address = (msg["client_ip"], 0)
                self.headers = HTTPMessage()
                self.key_entry = None
                self._native_cancelled = lease.cancelled
                self.request_version = "HTTP/1.1"
                for key, value in msg["headers"].items():
                    if key.lower() not in ("content-length", "transfer-encoding", "expect"):
                        self.headers[key] = value
                data = json.dumps(msg["body"], ensure_ascii=False).encode()
                self.headers["Content-Length"] = str(len(data))
                self.rfile = io.BytesIO(data)
                self.wfile = io.BytesIO()

            # Both rate-limit responders write directly to wfile, bypassing
            # _json. Keep their exact error envelope and Retry-After headers.
            def send_response(self, code, message=None):
                self.status = code
                self._json_extra_headers = {}

            def send_header(self, name, value):
                if name.lower() not in ("content-type", "content-length"):
                    self._json_extra_headers[name] = value

            def end_headers(self):
                pass

            def _json(self, code, obj):
                extra = dict(getattr(self, "_json_extra_headers", None) or {})
                raise _Decision(dict(decision="reject", status=code, body=obj,
                                     headers={k: str(v) for k, v in extra.items()}))

            def _request_realm(self, explicit=None):
                realm = super()._request_realm(explicit)
                if (realm or p.CURRENT_REALM) not in ("cn", "intl"):
                    raise _Decision(dict(decision="delegate"))
                return realm

            def _native_prepare(self, fp, meta, custom, unsupported):
                if unsupported:
                    raise _Decision(dict(decision="delegate", reason="protocol_extension"))
                # Responses merges top-level and additional_tools definitions.
                # Local execution needs the Python multi-round tool loop.
                if lease.route == "responses" and meta and p.local_web_tools_enabled():
                    import wb_webtools
                    if any(wb_webtools.client_wants_web(meta.get("tools")).values()):
                        raise _Decision(dict(decision="delegate", reason="local_web_tools"))
                lease.fp = dict(fp, request_id=lease.rid)
                lease.meta = meta or {}
                lease.custom = {name: True for name in (custom or ())}
                return lease.capture

        self.handler = Admission()
        try:
            self.handler.do_POST()
            if self.handler.wfile.tell():
                self.handler._json(self.handler.status, json.loads(self.handler.wfile.getvalue()))
        except _Decision as result:
            return result.result
        raise RuntimeError("missing admission decision")

    def authorized(self, account):
        p, h = self.p, self.handler
        if (not self.owner.active() or self.owner.blocked or self.cancelled.is_set()
                or not account.enabled or
                _authorization(p.identify_key(h._supplied_key())) != _authorization(h.key_entry) or
                (not h.key_entry and p.auth_required()) or
                p.key_credit_exhausted(h.key_entry, h._key_id())[0]):
            return False
        daily = int((h.key_entry or {}).get("daily_token_limit") or 0)
        if daily:
            stats = p.daily_usage_stats()
            if stats is None or stats.get("keytokens", {}).get(h._key_id(), 0) >= daily * 1000000:
                return False
        return True

    def capture(self, payload, session_key, account, model, effort, url, headers, data, head, idle):
        p, h = self.p, self.handler
        self.payload, self.session_key = payload, session_key
        acquired = False
        try:
            if self.route == "responses" and payload.get("_web_tools") is True:
                raise _Decision(dict(decision="delegate", reason="local_web_tools"))
            if account.uid in self.seen or not self.authorized(account):
                raise _Decision(dict(decision="reject", status=403,
                                     body={"error": {"message": "authorization changed"}}))
            upstream = dict(url=url, headers=headers, body_b64=base64.b64encode(data).decode(),
                            body_encoding=headers.get("Content-Encoding", "identity"),
                            account_uid=account.uid, proxy=account.proxy or "",
                            header_timeout_ms=int(head * 1000),
                            idle_timeout_ms=int(p.wb_settings.stream_idle_timeout(
                                p.ACCOUNTS_DIR, model, effort or "") * 1000),
                            body_timeout_ms=int(p.wb_settings.body_timeout_seconds(
                                p.ACCOUNTS_DIR, model, effort or "") * 1000))
            attempt = secrets.token_hex(12)
            result = dict(decision="native", route_kind=self.route, request_id=self.rid,
                          lease_id=self.token, attempt_id=attempt, lease_ttl_ms=TTL*1000,
                          key_id=h._key_id(), realm=account.realm, model=model,
                          billed_model=model, echo_model=p.client_facing_model(h, model),
                          effort=effort, stream=self.stream, upstream=upstream,
                          plan=dict(include_usage=self.include_usage,
                                    response_meta=self.meta, custom_names=self.custom))
            if len(json.dumps(result).encode()) > 2*1024*1024:
                raise _Decision(dict(decision="delegate"))
            # Finish all fallible plan construction before taking ownership.
            proxy_slot = getattr(account, "proxy_slot", None)
            proxy_exit = p.egress_exit(account.proxy)
            if not self.account:
                if not self.owner.db.hybrid_begin(self.rid, self.owner.epoch):
                    raise _Decision(dict(decision="reject", status=409,
                                         body={"error": {"message": "duplicate request"}}))
            else:
                p.account_slot_release(self.account)
            self.account, self.model, self.effort = account, model, effort
            self.proxy_slot, self.proxy_exit = proxy_slot, proxy_exit
            self.seen.add(account.uid)
            self.attempt = attempt
            self.seq = 0
            self.deadline = time.monotonic() + TTL
            self.plan = result
            acquired = h._native_held = True
            if not self.owner.active() or self.cancelled.is_set():
                raise _Decision(dict(decision="reject", status=503,
                                     body={"error": {"message": "admission cancelled"}}))
            raise _Decision(result)
        except _Decision:
            raise
        except Exception:
            raise _Decision(dict(decision="reject", status=503,
                                 body={"error": {"message": "admission unavailable"}}))
        finally:
            if not acquired:
                p.account_slot_release(account)

    def retry(self, msg):
        if (msg.get("first_content_emitted") is not False or
                msg.get("first_chunk_emitted") is not False or
                msg.get("http_status") not in (429, 500, 502, 503, 504) or
                len(self.seen) >= 2):
            return dict(decision="stop")
        try:
            self.p.open_upstream(self.payload, target_realm=self.account.realm,
                                 session_key=self.session_key, extra_exclude=self.seen,
                                 native_prepare=self.capture,
                                 **self.p.key_open_kwargs(self.handler.key_entry))
        except _Decision as result:
            if result.result["decision"] == "native":
                return result.result
        except Exception:
            pass
        return dict(decision="stop")

    def release(self):
        if self.closed:
            return
        self.closed = True
        p = self.p
        for release, args in ((p.account_slot_release, (self.account,)),
                              (p._live_usage.chat_delta, (-1,)),
                              (p._chat_slots.release, ()),
                              (p._release_key_slot, (self.handler.key_entry,))):
            try:
                release(*args)
            except Exception:
                self.owner.blocked = True
                p.log("hybrid slot release failed", level="ERROR")
        with self.owner.lock:
            self.owner.live.pop(self.rid, None)

    def abandon(self):
        self.owner.blocked = True
        try:
            self.owner.db.hybrid_unresolved(self.rid, self.owner.epoch)
        finally:
            self.release()

    def finish(self, msg, digest):
        # After a write fault the only safe retry is the identical terminal
        # message. A renewal cannot extend this short reconciliation window.
        if self.finish_digest is not None and digest != self.finish_digest:
            return "conflict"
        try:
            return self._settle(msg, digest)
        except Exception:
            if not self.closed:
                self.finish_digest = digest
                self.owner.blocked = True
                self.deadline = min(self.deadline, time.monotonic() + 4)
            raise

    def _settle(self, msg, digest):
        outcome = msg["outcome"]
        if outcome == "unresolved":
            self.abandon()
            return "unresolved"
        if outcome not in ("completed", "failed", "upstream_aborted", "client_aborted"):
            return "conflict"
        p = self.p
        row = p.record_usage(self.model, msg.get("usage"), stream=self.stream,
                             elapsed_ms=msg.get("elapsed_ms"), ttft_ms=msg.get("ttft_ms"),
                             gen_ms=msg.get("gen_ms"), fp=self.fp, account=self.account.uid,
                             outcome=outcome, key=self.handler._key_id(), effort=self.effort,
                             requested_model=self.requested, realm=self.account.realm,
                             proxy_slot=self.proxy_slot, proxy_exit=self.proxy_exit,
                             request_id=self.rid, status=msg.get("status"),
                             auto_retry=len(self.seen) > 1, build_only=True)
        if outcome != "completed":
            row["error"] = True
        status = self.owner.db.hybrid_commit(self.rid, self.owner.epoch, digest, row)
        if status in ("committed", "already_committed"):
            try:
                if status == "committed":
                    # A failed balance hook must not skip invalidating daily
                    # quotas. Neither hook may be retried after durable commit.
                    try:
                        if row.get("credit"):
                            p.apply_credit_to_account(self.account, row)
                    finally:
                        p._after_usage_commit(row)
                    if outcome == "completed":
                        self.account.note_success(model=self.model)
                        p.reset_switch_counter(self.account, self.model)
            except Exception:
                self.owner.blocked = True
                p.log("hybrid post-commit accounting failed", level="ERROR")
                raise
            finally:
                self.release()
        return status


class Native:
    def __init__(self, proxy, epoch, routes):
        self.p, self.epoch, self.routes = proxy, epoch, routes
        self.db = wb_ledger.store(proxy.USAGE_LOG)
        self._ledger_owner = self.db.hybrid_recover(epoch, restart=True)
        self._close_lock = threading.Lock()
        self.blocked = bool(self.db.hybrid_counts()["unresolved"])
        self.lock = threading.Lock()
        self.live = {}
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self.reap, daemon=True)
        self.worker.start()

    def active(self):
        return not self.stop.is_set() and self.db.hybrid_current(self._ledger_owner)

    def reap(self):
        while not self.stop.wait(1):
            with self.lock:
                leases = list(self.live.values())
            for lease in leases:
                # A prepare can wait on the very slot another expired lease
                # needs to release. Never queue the reaper behind admission.
                if not lease.lock.acquire(blocking=False):
                    continue
                try:
                    if lease.account and not lease.closed and time.monotonic() >= lease.deadline:
                        lease.abandon()
                except Exception:
                    self.p.log("hybrid lease recovery pending", level="ERROR")
                finally:
                    lease.lock.release()

    def close(self):
        """Supervisor exit hook, safe on repeated calls and after Go dies."""
        with self._close_lock:
            if self.stop.is_set():
                return
            with self.lock:
                self.stop.set()
                leases = list(self.live.values())
                for lease in leases:
                    lease.cancelled.set()
            self.worker.join()
            # Wait for an in-progress finish to commit or roll back. Do not
            # hold self.lock here: release() also removes the live entry.
            for lease in leases:
                with lease.lock:
                    if lease.account and not lease.closed:
                        self.blocked = True
                        lease.release()
            try:
                if self.db.hybrid_close(self._ledger_owner):
                    self.blocked = True
            except Exception:
                self.blocked = True
                self.p.log("hybrid shutdown recovery pending", level="ERROR")
                raise

    def prepare(self, msg):
        import wb_webgateway
        route = ROUTES.get(msg.get("route"))
        body = msg["body"]
        if route not in self.routes or msg.get("method") != "POST":
            return dict(decision="delegate", reason="unsupported_route")
        if wb_webgateway.is_web_model(str(body.get("model") or "").strip()):
            return dict(decision="delegate", reason="web_model")
        if body.get("previous_response_id"):
            return dict(decision="delegate", reason="previous_response")
        # Responses can forward client-owned declarations unchanged. Messages
        # may perform a server-side search before _native_prepare is reached.
        if route != "responses" and any(
                isinstance(t, dict) and str(t.get("type")).strip().startswith("web_")
                for t in body.get("tools") or []):
            return dict(decision="delegate", reason="web_tools")
        lease = Lease(self, msg, route)
        # Publish only while holding the new lease lock. A concurrent replay
        # must see the finished admission decision, not an empty plan.
        with lease.lock:
            with self.lock:
                if self.blocked or not self.active():
                    return dict(decision="reject", status=503,
                                body={"error": {"message": "settlement unavailable"}})
                original = self.live.setdefault(lease.rid, lease)
            if original is lease:
                try:
                    return lease.start(msg)
                finally:
                    if not lease.account:
                        with self.lock:
                            self.live.pop(lease.rid, None)
        with original.lock:
            if (original.fingerprint == lease.fingerprint and original.plan and
                    not original.closed and len(original.seen) == 1 and
                    time.monotonic() < original.deadline and original.authorized(original.account)):
                return original.plan
            return dict(decision="reject", status=409,
                        body={"error": {"message": "duplicate request"}})

    def rpc(self, op, msg):
        rid = msg["request_id"]
        if op == "prepare":
            return 200, self.prepare(msg)
        if op == "finish":
            if msg.get("sub_seq") != 0 or msg.get("gateway_event_id") != rid + ":0":
                return 409, dict(status="conflict")
            digest = hashlib.sha256(json.dumps(msg, sort_keys=True, allow_nan=False).encode()).hexdigest()
        with self.lock:
            lease = self.live.get(rid)
        if lease:
            before_send = op == "cancel" and not msg.get("lease_id") and not msg.get("attempt_id")
            if before_send:
                lease.cancelled.set()
            with lease.lock:
                if not lease.closed and lease.account:
                    if not self.active():
                        return 409, dict(status="conflict")
                    if before_send:
                        # The Go caller never received an executable plan.
                        cancelled = dict(outcome="client_aborted", status=499, usage={})
                        status = lease.finish(cancelled, hashlib.sha256((rid + ":cancel").encode()).hexdigest())
                        if status not in ("committed", "already_committed"):
                            return 409, dict(ok=False)
                        return 200, dict(ok=True)
                    if (msg.get("lease_id") != lease.token or time.monotonic() >= lease.deadline
                            or (lease.finish_digest is not None and op != "finish")):
                        return 409, dict(status="conflict")
                    if op == "retry_decision":
                        fingerprint = hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).digest()
                        if fingerprint == lease.retry_fingerprint and lease.authorized(lease.account):
                            return 200, lease.plan
                    if msg.get("attempt_id") != lease.attempt:
                        return 409, dict(status="conflict")
                    if op == "renew":
                        if type(msg.get("seq")) is not int or msg["seq"] <= lease.seq:
                            return 409, dict(ok=False)
                        lease.seq = msg["seq"]
                        lease.deadline = time.monotonic() + TTL
                        return 200, dict(ok=True)
                    if op == "retry_decision":
                        result = lease.retry(msg)
                        if result["decision"] == "native":
                            lease.retry_fingerprint = fingerprint
                        return 200, result
                    if op == "cancel":
                        lease.abandon()
                        return 200, dict(ok=True)
                    if op != "finish":
                        return 409, dict(status="conflict")
                    status = lease.finish(msg, digest)
                else:
                    lease = None
        if op == "finish":
            if not lease:
                status = self.db.hybrid_check(rid, digest) or "conflict"
            if status == "conflict":
                self.p.log("hybrid settlement conflict", level="ERROR")
            return (409 if status == "conflict" else 200), dict(
                status=status, gateway_event_id=rid + ":0")
        return (200, dict(ok=True)) if op == "cancel" else (409, dict(ok=False))
