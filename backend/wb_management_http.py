"""ManagementRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

import json
import os
import re
import shutil
import sys
import threading
import time
import wb_chat_scheduling
import wb_accounts
import wb_activity
import wb_codearts
import wb_data_backup
import wb_management_accounts
import wb_management_agents
import wb_management_network
import wb_management_panel
import wb_management_providers
import wb_management_settings
import wb_management_tasks
import wb_management_usage
import wb_settings
import wb_time
import wb_upstream_pool


_health_lock = threading.Lock()
_health_last = None


def _ready_snapshot():
    global _health_last
    with _health_lock:
        pool, realm = app.POOL, app.CURRENT_REALM
        if (_health_last and _health_last[0] is pool and _health_last[1] == realm
                and time.monotonic() < _health_last[2]):
            return _health_last[3]
        data = app.pool_readiness()
        _health_last = (pool, realm, time.monotonic() + 0.75, data)
        return data


def initialize(runtime):
    global app
    app = runtime





def _gateway_same_origin(headers):
    # Go preserves the public Host when forwarding to the private HTTP panel.
    # Do not use forwarding headers for the host or the private listener's address.
    if hasattr(headers, "get_all") and any(
            len(headers.get_all(name, [])) > 1 for name in ("Host", "Origin", "Sec-Fetch-Site")):
        return False
    host = headers.get("Host", "")
    if re.fullmatch(r"(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?", host) is None:
        return False
    sec_fetch = headers.get("Sec-Fetch-Site")
    if sec_fetch is not None and sec_fetch != "same-origin":
        return False
    origin = headers.get("Origin", "").lower()
    host_low = host.lower()
    if origin == "http://" + host_low:
        return True
    if origin == "https://" + host_low:
        if sec_fetch == "same-origin":
            return True
        if hasattr(headers, "get_all") and len(headers.get_all("X-Forwarded-Proto", [])) > 1:
            return False
        forwarded_proto = headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return forwarded_proto == "https"
    return False


class ManagementRoutes:
    def _download(self, filename, obj):
        """Send a JSON document as a browser download.
        Content-Disposition is quoted because the filename is generated from
        user-controlled parts (the realm filter) and could otherwise break the
        header or allow a response-splitting attempt.
        """
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        safe = re.sub(r'[^A-Za-z0-9._-]', "_", str(filename))[:120] or "export.json"
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % safe)
        self.send_header("Cache-Control", "no-store")
        if app.cors_origin_allowed(self.path):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _data_backup(self, action):
        if not self._panel_ok():
            self.close_connection = True
            return self._error(401, "panel password required", "invalid_request_error")
        data = wb_data_backup.roots(app.ACCOUNTS_DIR, app.USAGE_DIR)
        if action == "export":
            try:
                with wb_data_backup.export_file(data) as archive:
                    wb_data_backup.write_zip(data, archive)
                    size = archive.tell()
                    archive.seek(0)
                    name = "workbuddy-data-" + wb_time.strftime("%Y%m%d-%H%M%S") + ".zip"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
                    self.send_header("Content-Length", str(size))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    try:
                        shutil.copyfileobj(archive, self.wfile, wb_data_backup.CHUNK)
                    except OSError:
                        self.close_connection = True
            except wb_data_backup.BackupError as exc:
                return self._error(400, str(exc), "invalid_request_error")
            except Exception as exc:
                app.log("data backup export failed: %s" % type(exc).__name__, level="WARN")
                return self._error(500, "Could not create the backup.", "server_error")
            return
        try:
            if action == "status":
                result = wb_data_backup.status(data)
            elif action == "import":
                try:
                    size = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    size = 0
                if self.headers.get("Transfer-Encoding") or not 0 < size <= wb_data_backup.MAX_BYTES:
                    self.close_connection = True
                    return self._error(413, "Backup upload size is out of range.", "invalid_request_error")
                self._handle_expect_continue()
                result = wb_data_backup.stage(data, self.rfile, size)
            else:
                payload = self._payload_or_error()
                if payload is None:
                    return
                if (action == "confirm" and "convert_sqlite" not in payload
                        and wb_data_backup.status(data).get("storage") == "legacy"):
                    raise wb_data_backup.BackupError("Choose whether to convert this legacy backup.")
                result = wb_data_backup.choose(data, payload.get("id"), action == "confirm",
                                               payload.get("convert_sqlite"))
        except wb_data_backup.BackupError as exc:
            self.close_connection = True
            return self._error(400, str(exc), "invalid_request_error")
        except Exception as exc:
            self.close_connection = True
            app.log("data backup operation failed: %s" % type(exc).__name__, level="WARN")
            return self._error(500, "The backup operation could not be completed.", "server_error")
        return self._json_panel(200, result)

    def _get_dashboard(self):
        return self._dashboard()

    def _get_panel_status(self):
        return wb_management_panel.get_panel_status(app, self)

    def _get_console_state(self):
        # 按钮不再 spawn 进程，而是在新窗口打开运行日志页。这样 Windows /
        # macOS / 容器走同一条路，不存在「当前环境开不了窗口」的伪状态（#427）。
        return self._json(200, {"supported": True, "mode": "web", "visible": False})

    def _route_console_toggle(self):
        # 按钮的 `{}` body 已在 do_POST 分发前排空（见 BODYLESS_PANEL_POSTS）。
        # 兼容旧面板：新面板直接 window.open，不再请求这里。
        return self._json(200, {"ok": True, "mode": "web",
                                "url": "/dashboard?tab=logs", "visible": False})

    def _managed_panel_action(self, action):
        if not self._panel_ok():
            return self._error(401, "panel password required", "invalid_request_error")
        control = app._HYBRID_CONTROL
        if not getattr(control, "managed_panel", False):
            return self._error(409, "managed_panel_required", "invalid_request_error")
        payload = self._payload_or_error()
        if payload is None:
            return
        if payload:
            return self._error(400, "expected an empty object", "invalid_request_error")
        try:
            control.panel_action(action)
        except Exception:
            return self._error(503, "gateway_unavailable")
        return self._json(200, {"ok": True})

    def _gateway_clear_unresolved(self):
        if not self._panel_ok():
            return self._error(401, "panel password required", "invalid_request_error")
        if not _gateway_same_origin(self.headers):
            return self._error(403, "same_origin_required", "invalid_request_error")
        payload = self._payload_or_error()
        if payload is None:
            return
        if payload:
            return self._error(400, "expected an empty object", "invalid_request_error")
        control = getattr(app, "_HYBRID_CONTROL", None)
        try:
            if control is not None:
                cleared = int(control.clear_unresolved())
            else:
                import wb_ledger
                store = wb_ledger.store(app.USAGE_LOG)
                cleared = store.clear_hybrid_unresolved() if store is not None else 0
        except Exception:
            return self._error(503, "gateway_unavailable")
        return self._json(200, {"ok": True, "cleared": cleared})

    def _gateway_wizard(self, write):
        if not self._panel_ok():
            return self._error(401, "panel password required", "invalid_request_error")
        if write:
            if not _gateway_same_origin(self.headers):
                return self._error(403, "same_origin_required", "invalid_request_error")
            payload = self._payload_or_error()
            if payload is None:
                return
            if (not isinstance(payload, dict) or set(payload) != {"action"}
                    or payload["action"] not in ("later", "keep", "start", "dismiss", "review")):
                return self._error(400, "invalid_wizard_action", "invalid_request_error")

        # The wizard owns availability and transitions, including report
        # acknowledgement after switching to a Go-managed panel.
        try:
            import wb_wizard
            if write:
                wizard = wb_wizard.decide(app.ACCOUNTS_DIR, app.USAGE_DIR, payload["action"],
                                          app._GATEWAY_MANAGER)
            else:
                wizard = wb_wizard.view(app.ACCOUNTS_DIR, app.USAGE_DIR)
        except ValueError:
            return self._error(409, "wizard_conflict", "invalid_request_error")
        except Exception:
            return self._error(503, "wizard_unavailable", "server_error")
        return self._json(200, {"ok": True, "wizard": wizard})

    def _gateway_next_engine(self):
        if not self._panel_ok():
            return self._error(401, "panel password required", "invalid_request_error")
        if os.environ.get("WB_UPGRADE_LAUNCH") != "1":
            return self._error(409, "upgrade_launcher_required", "invalid_request_error")

        if not _gateway_same_origin(self.headers):
            return self._error(403, "same_origin_required", "invalid_request_error")

        payload = self._payload_or_error()
        if payload is None:
            return
        if (not isinstance(payload, dict) or set(payload) != {"engine"}
                or payload["engine"] not in ("python", "go")):
            return self._error(400, "invalid_engine", "invalid_request_error")
        engine = payload["engine"]
        try:
            import wb_upgrade
            wb_upgrade.select(app.ACCOUNTS_DIR, app.USAGE_DIR, engine)
        except ValueError:
            return self._error(409, "engine_selection_unavailable", "invalid_request_error")
        except (OSError, KeyError, ImportError):
            return self._error(503, "engine_selection_failed", "server_error")

        control = getattr(app, "_HYBRID_CONTROL", None)
        if (engine == "python" and os.environ.get("WB_UPGRADE_MODE") == "go"
                and getattr(control, "managed_panel", False) is True):
            try:
                control.panel_action("switch-python")
            except Exception:
                # The durable choice already succeeded. A manual restart can
                # still complete it even if the parent did not acknowledge.
                pass
            else:
                return self._json(200, {"ok": True, "restart_required": False, "switching": True})
        return self._json(200, {"ok": True, "restart_required": True})

    def _gateway_panel(self, write):
        if not self._panel_ok():
            return self._error(401, "panel password required", "invalid_request_error")
        manager = app._GATEWAY_MANAGER
        if manager is None:
            return self._error(503, "gateway unavailable")
        payload = self._payload_or_error() if write else None
        if write and payload is None:
            return
        try:
            if write:
                code, error = manager.configure(payload)
                if error:
                    return self._error(code, error, "invalid_request_error")
                response = {"ok": True, "switching": code == 202}
            else:
                code, response = 200, manager.status()
        except Exception as exc:
            app.log("gateway management error (%s)" % type(exc).__name__, level="WARN")
            return self._error(503, "gateway_unavailable")
        return self._json(code, response)

    def _route_shutdown(self):
        # 同 toggle：按钮的 `{}` body 已在 do_POST 分发前排空（见 BODYLESS_PANEL_POSTS）。
        # 回响应、延迟退出：0.4s 让 _json 的 body 先 flush 到 socket；端口
        # 随进程释放，下次启动走原来的启动脚本。
        def _bye():
            time.sleep(0.4)
            sup = app._HYBRID_SUPERVISOR
            if sup is not None:
                try:
                    if getattr(sup.control, "managed_panel", False):
                        # Only the explicit authenticated shutdown button can
                        # request a full drain. Worker EOF/restart never does.
                        sup.control.drain_go(30)
                    else:
                        sup.shutdown()
                finally:
                    app.flush_log_channel(0.5)
                return
            try:
                sys.stdout.flush()
            except Exception:
                pass
            try:
                app.flush_log_channel(0.5)   # 已入队的行尽力落盘，卡住也不拖延退出
            except Exception:
                pass
            os._exit(0)
        threading.Thread(target=_bye, daemon=True).start()
        return self._json(200, {"ok": True, "shutting_down": True})

    def _get_health(self):
        # Always answer (the launcher uses this to detect a running copy),
        # but only expose account identity to an authorised caller.
        rep = app.current_account()
        crypto_ok, crypto_reason = wb_settings.check_pbkdf2_available()
        info = {
            "ok": True,
            # Report the realm actually in use; this used to be the
            # literal "intl" and drifted from the panel switch.
            "realm": app.CURRENT_REALM,
            "crypto_ok": crypto_ok,
            "outbound_tls": wb_upstream_pool.tls_status(),
        }
        if not crypto_ok:
            info["crypto_error"] = crypto_reason
        # accounts / accounts_ready keep their old meaning (whole pool, any
        # model); the per-realm and per-model counts say which combinations
        # are actually servable (issue #667).
        info.update(_ready_snapshot())
        info["api_key_required"] = app.auth_required()
        info["settings_parse_error"] = wb_settings.settings_load_error(app.ACCOUNTS_DIR)
        try:
            cfg = wb_codearts.load_config(app.ACCOUNTS_DIR)
            codearts = {"configured": wb_codearts.configured_config(cfg),
                        "base_url": wb_codearts.SNAP_HOST}
            if codearts["configured"]:
                codearts.update(wb_codearts.health(cfg))
            info["codearts"] = codearts
        except Exception as exc:
            # CodeArts 只是子字段：它掉线不能把整体 /health 变红。
            info["codearts"] = {"configured": False, "ok": False,
                                "error": str(exc)[:200]}
        # 媒体能力：`/health` 是运维第一眼看的地方，早给比晚给好。媒体路由始终
        # 可用；`realm` 只是当前自动选择的结果，调用方仍可按 Key 绑定走另一个出口。
        media_cfg = wb_settings.media_config(app.ACCOUNTS_DIR)
        info["media"] = {
            "enabled": True,
            "realm": app._media_realm_for_key(self),
            "slots": app.MEDIA_SLOTS,
            "inflight": app.media_inflight(),
            # 生视频并发：超过就排队，不提交上游、不扣费。
            "video_concurrency": int(media_cfg.get("video_concurrency") or 3),
        }
        if app._MEDIA_TASKS is not None:
            # 只有任务表真的被创建过才报（否则 health 会顺带建目录、起线程）。
            info["media"]["tasks"] = app._MEDIA_TASKS.stats()
        info["expiring_priority"] = app.expiring_priority_snapshot(
            include_accounts=self._key_ok())
        info["rate_limited_10m"] = app.rate_limited_summary(600)
        if self._key_ok():
            info.update({
                "uid": rep.uid if rep else None,
                "domain": rep.domain if rep else None,
                "issuer": wb_accounts.jwt_issuer(rep.access_token) if rep else None,
                "credential_file": os.path.basename(rep.path) if rep and rep.path else None,
                "expires_at": rep.expires_at if rep else None,
            })
            info.update(app.key_readiness(getattr(self, "key_entry", None)))
        return self._json(200, info)

    # Accept the conventional /v1 prefix and the bare path, because clients
    # differ in whether they append "/v1" themselves.

    def _get_realm(self):
        options = app.realm_options()
        if app.CURRENT_REALM not in options:
            # 配置被删/关闭后，持久化的出口可能已经不在选项里。收敛到 intl，
            # 否则看板会显示一个自己都解释不了的 current。
            app.save_persisted_realm("intl")
        return self._json(200, {"current": app.CURRENT_REALM, "options": options})

    def _get_usage_retention(self):
        return wb_management_usage.get_usage_retention(app, self)

    def _post_usage_prune(self):
        return wb_management_usage.post_usage_prune(app, self)

    def _get_usage_recent(self, query):
        if not self._authorized():
            return
        try:
            limit = max(1, min(1000, int((query.get("limit") or ["100"])[0])))
        except ValueError:
            limit = 100
        try:
            page = max(1, int((query.get("page") or ["1"])[0]))
        except ValueError:
            page = 1
        req_realm = query.get('realm', [None])[0] or self.headers.get('X-Realm') or app.CURRENT_REALM
        # 四个过滤维度由面板「请求列表」上的下拉发来。空值当没填：下拉的「全部」
        # 就是空字符串，省得前端还要区分「没这个参数」和「参数为空」。
        def _pick(name):
            return ((query.get(name) or [""])[0] or "").strip() or None
        req_max_raw = ((query.get("max_rows") or [""])[0] or "").strip()
        if req_max_raw:
            try:
                max_rows = max(
                    0,
                    min(wb_settings.USAGE_LIMITS["recent_max_rows"], int(req_max_raw)),
                )
            except ValueError:
                max_rows = wb_settings.usage_config(app.ACCOUNTS_DIR)["recent_max_rows"]
        else:
            max_rows = wb_settings.usage_config(app.ACCOUNTS_DIR)["recent_max_rows"]
        args = (limit, req_realm, page, _pick("account"), _pick("model"),
                _pick("key"), _pick("outcome"), max_rows)
        if getattr(self, "_capture", None) is not None:
            if query.get("watch") == ["1"]:
                return self._json_panel(200, app._versioned_recent_reply(
                    args, (query.get("rev") or [None])[0]))
            return self._json_panel(200, app.recent_usage(
                limit, realm=req_realm, page=page,
                account=args[3], model=args[4], key=args[5], outcome=args[6],
                max_rows=max_rows))
        entry = app._recent_cached_entry(args)
        if query.get("watch") == ["1"]:
            rev = (query.get("rev") or [None])[0]
            if rev == entry["revision"]:
                return self._json_panel(200, {"revision": rev, "unchanged": True})
            return self._send_json_bytes(
                200, entry["raw_versioned"],
                gz_bytes=entry.get("gz_versioned"),
                cache_entry=entry, gz_field="gz_versioned")
        return self._send_json_bytes(
            200, entry["raw_plain"],
            gz_bytes=entry.get("gz_plain"),
            cache_entry=entry, gz_field="gz_plain")

    def _get_activity_history(self, query):
        """账号每日活动的结构化历史（issue #34）。只读，供面板的签到记录用。

        筛选条件写错时返回 400 而不是静默忽略：调用方拿着一个被忽略的
        result=failed 会以为「这几天没有失败」，实际上它拿回的是全部结果。
        """
        if not self._authorized():
            return

        def first(name):
            values = query.get(name) or [""]
            return (values[0] if values else "") or ""

        try:
            payload = wb_activity.query(range_key=first("range") or None,
                                        uid=first("uid"),
                                        task=first("task"),
                                        result=first("result"),
                                        limit=first("limit") or None)
        except ValueError as exc:
            return self._error(400, str(exc), "invalid_request_error")
        return self._json_panel(200, payload)

    def _get_accounts_credits(self):
        if not self._authorized():
            return
        # Refresh credits for all accounts —— 全池扫，吃单飞与拟人间隔
        # （见 _credits_sweep 的说明）。已有一次在跑时不排队、不报错：直接把当前
        # 快照回给调用方，前端拿到的仍是可用数据。
        targets = list(app.POOL.accounts) if app.POOL else []
        busy = not app._credits_sweep_begin()
        if not busy:
            try:
                app._credits_sweep(targets)
            finally:
                app._credits_sweep_end()
        return self._json_panel(200, {"accounts": app.account_views(), "busy": busy})

    def _get_account_credits_grants(self):
        """积分获取历史：只读账号积分快照，不发上游请求。

        要更新的数字先走「一键刷新积分」（POST /accounts/credits），这里只把
        最近一次快照里的积分包摊平成一张表；载荷带上快照时刻，面板据此提醒
        数据有多旧。
        """
        if not self._authorized():
            return
        return self._json_panel(200, app.credit_grants())

    def _get_account_credits_detail(self, query):
        if not self._authorized():
            return
        uid = (query.get("uid") or [""])[0]
        refresh = (query.get("refresh") or ["0"])[0] in ("1", "true", "yes")
        if not app.POOL:
            return self._json_panel(200, {"ok": False, "error": "账号池未初始化"})
        account = app.POOL.get(uid) if uid else None
        if not account:
            if app.POOL.accounts:
                account = app.POOL.accounts[0]
            else:
                return self._json_panel(200, {"ok": False, "error": "未找到指定账号"})

        if refresh or not account.credits or not account.credits.get("packages"):
            res = account.fetch_credits()
            if not res.get("ok"):
                return self._json_panel(200, {
                    "ok": False,
                    "uid": account.uid,
                    "nickname": account.nickname,
                    "realm": account.realm,
                    "credits": account.credits,
                    "error": res.get("error", "获取积分明细失败")
                })

        return self._json_panel(200, {
            "ok": True,
            "uid": account.uid,
            "nickname": account.nickname,
            "realm": account.realm,
            "credits": account.credits
        })

    def _get_accounts(self, query):
        if not self._authorized():
            return
        # Fold the usage log before building the view, so the 日限额 badge and
        # the parked count describe right now instead of the last request.
        app.apply_daily_guards()
        texts, medias = app._ensure_pools()
        text_ready = texts.count_ready() if texts is not None else 0
        media_ready = medias.count_ready() if medias is not None else 0
        return self._json_panel(200, {
            "accounts": app.account_views(realm=query.get('realm', [None])[0] or app.CURRENT_REALM),
            "storage": app.ACCOUNTS_DIR,
            "usable": text_ready,
            "text_ready": text_ready,
            "media_ready": media_ready,
        })

    def _get_accounts_export(self, query):
        if not self._authorized():
            return
        # ?download=1 makes the browser save it as a file; without it the
        # document is returned inline so the dashboard can show a summary.
        # ?uid= narrows it to specific accounts (repeatable, comma-joined),
        # which is how the per-row "export" button works.
        realm = (query.get("realm") or [None])[0] or None
        if realm not in ("intl", "cn"):
            realm = None
        include_secrets = (query.get("secrets") or ["1"])[0] not in ("0", "false", "no")
        uids = []
        for raw in query.get("uid") or []:
            uids.extend(part.strip() for part in str(raw).split(",") if part.strip())
        if uids:
            known = {a.uid for a in (app.POOL.accounts if app.POOL else [])}
            missing = [u for u in uids if u not in known]
            if missing:
                return self._error(404, "no such account: %s" % ", ".join(missing[:5]),
                                   "invalid_request_error")
        doc = wb_accounts.build_export_document(
            app.POOL.accounts if app.POOL else [],
            realm=realm,
            include_secrets=include_secrets,
            uids=uids or None,
        )
        # 一个出口覆盖两条路：不带 download=1 走下面的 _json（前端实际用的就是
        # 这条），带 download=1 走 _download()（自带 json.dumps，绕过 _json）。
        # 登记后果：这份掩码昵称若经 /accounts/import 回灌，会以掩码形态落盘；
        # 可接受——昵称正是要隐藏的东西，且 sync_nickname() 能从上游取回真名，
        # accessToken/refreshToken 等凭证字段不受影响。
        doc = app._redact_account_names(doc)
        if (query.get("download") or ["0"])[0] in ("1", "true", "yes"):
            stamp = wb_time.strftime("%Y%m%d-%H%M%S")
            if len(uids) == 1:
                # Name a single-account export after the account, so a
                # folder of them stays readable.
                label = uids[0][:8]
            else:
                label = realm + "-" if realm else ""
            name = "workbuddy-accounts-%s%s.json" % (label, stamp)
            return self._download(name, doc)
        return self._json(200, doc)

    def _get_external_accounts(self, query):
        return wb_management_panel.get_external_accounts(app, self, query)

    def _get_external_authorize_status(self, request_id):
        return wb_management_panel.get_external_authorize_status(
            app, self, request_id)

    def _get_external_keys(self):
        return wb_management_panel.get_external_keys(app, self)

    def _get_external_call_records(self, query):
        return wb_management_panel.get_external_call_records(app, self, query)

    def _handle_external_keys_post(self):
        return wb_management_panel.external_keys_post(app, self)

    def _get_accounts_login_poll(self, query):
        if not self._authorized():
            return
        state = (query.get("state") or [""])[0]
        return self._json_panel(200, app.POOL.poll_login(state))

    def _get_usage_analytics(self, query):
        if not self._authorized():
            return
        req_realm = query.get("realm", [None])[0] or None
        req_range, req_since, req_until = app.range_query(query)
        return self._json_cached_panel(
            200,
            lambda: app.compute_usage_analytics(realm=req_realm, range=req_range,
                                            since=req_since, until=req_until),
            lambda: app.usage_analytics_etag(realm=req_realm, range=req_range,
                                         since=req_since, until=req_until))

    def _get_model_credit_trend(self, query):
        return wb_management_usage.get_model_credit_trend(app, self, query)

    def _get_usage_board(self, query):
        return wb_management_usage.get_usage_board(app, self, query)

    def _get_usage_by_account(self):
        return wb_management_usage.get_usage_by_account(app, self)

    def _get_usage_remaining(self):
        if not self._authorized():
            return
        # 载荷挂短 TTL（WB_REMAINING_TTL，默认 15 秒）+ ETag：面板 5 秒一轮的
        # 轮询在 TTL 内命中同一条缓存 → 校验符不变 → 304，重建与重传都省掉。
        return self._json_cached_panel(200, app.remaining_usage, app.remaining_usage_etag)

    def _get_usage_timeseries(self, query):
        return wb_management_usage.get_usage_timeseries(app, self, query)

    def _get_usage_perf(self, query):
        return wb_management_usage.get_usage_perf(app, self, query)

    def _get_tasks(self, query):
        if not self._authorized():
            return
        result = wb_management_tasks.get_tasks(app, query)
        return self._json_panel(200, result)

    def _get_tasks_progress(self, query):
        return wb_management_tasks.get_tasks_progress(app, self, query)

    def _get_scheduler(self):
        if not self._authorized():
            return
        return self._json_panel(200, app.SCHEDULER.status() if app.SCHEDULER else {"enabled": False, "msg": "未运行"})

    def _get_pricing(self):
        return wb_management_usage.get_pricing(app, self)

    def _get_settings(self):
        if not self._authorized():
            return
        return self._json(200, {**app.runtime_settings_view(), **wb_settings.go_options(app.ACCOUNTS_DIR)})

    def _get_updates(self):
        return wb_management_panel.get_updates(app, self)

    def _get_update_backups(self):
        return wb_management_panel.get_update_backups(app, self)

    def _get_logs(self, query):
        return wb_management_panel.get_logs(app, self, query)

    def _get_logs_export(self):
        return wb_management_panel.get_logs_export(app, self)

    def _get_settings_reveal(self, query):
        return wb_management_panel.get_settings_reveal(app, self, query)

    def _dashboard(self):
        # 注入值先定下来：ETag 覆盖它们，而 304 校验要在读文件之前完成——
        # 否则每次「只是回来校验一下」的打开都要白读一遍 1.6MB。
        language = wb_settings.ui_language(app.ACCOUNTS_DIR)
        # Snapshot the persisted exit for the first paint and for the ETag.
        # The view selector follows its own state, including ?view= overrides.
        realm = app.CURRENT_REALM
        realm_label = {"codearts": "CodeArts", "cn": "国内版", "raccoon": "小浣熊"}.get(realm)
        etag = None
        try:
            import wb_panel_assets
            st = os.stat(app.DASHBOARD_HTML)
            # 强校验符（不带 W/ 前缀）：覆盖文件字节与本次注入值，
            # tag 变 ⇔ 字节变。
            etag = '"%x-%x-%s-%s"' % (st.st_mtime_ns, st.st_size, language, realm + "-" + wb_panel_assets.version())
        except Exception:
            # stat 取不到（或时间戳无法表示）不是致命错误：退化为一律按普通
            # 200 处理，只是这一次没有条件请求支持，绝不让面板页本身打不开。
            etag = None
        # 传输侧再叠一层 gzip：页面本身不动、不压缩源文件，只在浏览器接受时发
        # 压缩体。gzip 变体与原始字节是两份不同的表示，所以它的校验符带 -gzip
        # 后缀，两种编码的 304 校验互不串用；Vary 让沿途缓存分开存。
        use_gzip = app._accepts_gzip(self.headers.get("Accept-Encoding"))
        response_etag = etag
        if etag is not None and use_gzip:
            response_etag = etag[:-1] + '-gzip"'
        # 只认 If-None-Match，不发送、也不理会 If-Modified-Since。Last-Modified
        # 只能描述文件的 mtime，而响应体还取决于语言：日期无法表达这个输入，
        # 一旦发布出去，偏好日期的客户端就会拿它校验，语言一变就拿到过期的
        # 304。ETag 覆盖全部输入、单靠它就足够完备，所以干脆不提供日期——
        # 不发布它，客户端就没有用它的理由（RFC 7232 §2.2 里 Last-Modified 只是
        # SHOULD，响应体并非单一文件、没有可一致表达的修改日期，只发 ETag 完备）。
        if response_etag is not None:
            inm = self.headers.get("If-None-Match")
            if inm is not None and app._if_none_match_hit(inm, response_etag):
                # 304 不带 body：浏览器手里已有一份，一个字节都不用再传。也不带
                # Content-Length：304 按 RFC 7230 §3.3.3 在空行处结束，再报全量
                # 长度反而会诱使客户端 / 代理等待一个永远不会来的 body。校验符和
                # Cache-Control 必须原样重发（RFC 7232 §4.1），否则缓存会丢掉状态。
                self.send_response(304)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Robots-Tag", "noindex, nofollow")
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("ETag", response_etag)
                self.end_headers()
                return
        if use_gzip and etag is not None:
            cached_gz = app._dashboard_gzip_cached(etag)
            if cached_gz is not None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(cached_gz)))
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("X-Robots-Tag", "noindex, nofollow")
                self.send_header("Cache-Control", "no-cache")
                if response_etag is not None:
                    self.send_header("ETag", response_etag)
                self.end_headers()
                self.wfile.write(cached_gz)
                return
        try:
            with open(app.DASHBOARD_HTML, "rb") as fh:
                body = fh.read()
            import wb_panel_assets
            body = wb_panel_assets.render(body)
        except Exception as exc:
            return self._error(500, f"dashboard.html unavailable: {exc}")
        # The static file carries a placeholder; replace it with the instance
        # default so the first paint already uses the right language.
        body = body.replace(
            b'data-ui-language="__WB_UI_LANGUAGE__"',
            ('data-ui-language="%s"' % language).encode("utf-8"),
        )
        if realm_label:
            body = body.replace(b'data-gateway-realm="intl"',
                                ('data-gateway-realm="%s"' % realm).encode("ascii"), 1)
            body = body.replace(
                '<span id="headerRealmName">国际版</span>'.encode("utf-8"),
                ('<span id="headerRealmName">%s</span>' % realm_label).encode("utf-8"), 1)
        # 面板首页是纯静态资源（服务端逐字节原样发出、不含任何机密），所以可以
        # 允许浏览器存储副本、每次打开再回源校验：校验命中回 304（无 body），
        # 省下整页的重复下载，手机 / Tailscale 远程访问体感最明显。
        payload = body
        content_encoding = None
        if use_gzip:
            packed = app._dashboard_gzip(etag or ("anon-%d" % len(body)), body)
            if packed is not None:
                payload = packed
                content_encoding = "gzip"
        if content_encoding is None and etag is not None:
            # 压缩失败退回原始字节：校验符也得退回身份表示的那一个。
            response_etag = etag
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if content_encoding:
            self.send_header("Content-Encoding", content_encoding)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        # no-cache 而不是 no-store：允许存储，但每次使用前必须回源校验；配合
        # 上面的校验符，校验命中的代价是一次 304 而不是整页约 470KB。不加
        # max-age：没有它浏览器每次打开都会校验，应用更新后新版页面立即生效。
        self.send_header("Cache-Control", "no-cache")
        if response_etag is not None:
            self.send_header("ETag", response_etag)
        self.end_headers()
        self.wfile.write(payload)

    def _route_device_token_reload(self):
        return wb_management_settings.device_token_reload(app, self)

    def _handle_settings_save(self):
        """Persist panel-managed settings cleanly, refusing writes to corrupt settings.json."""
        payload = self._payload_or_error()
        if payload is None:
            return
        settings_err = wb_settings.settings_load_error(app.ACCOUNTS_DIR)
        if settings_err:
            return self._error(
                409,
                "settings.json 解析失败 (%s)，已拒绝覆盖原文件；损坏备份位于 %s"
                % (settings_err["error"], settings_err["backup"] or settings_err["path"]),
                "settings_corrupt",
            )
        try:
            if any(k in payload for k in (*wb_settings.GO_OPTIONS, "panel_loopback_open")):
                try:
                    options = wb_settings.save_go_options(app.ACCOUNTS_DIR, payload)
                except wb_settings.SettingsCorrupt:
                    raise
                except ValueError:
                    return self._error(400, "expected Go option booleans only", "invalid_request_error")
                except OSError:
                    return self._error(500, "cannot save Go options", "settings_io")
                control = getattr(app, "_HYBRID_CONTROL", None)
                managed = getattr(control, "managed_panel", False) is True
                pending = managed and not control.reload_settings()
                return self._json(200, {"ok": True, "policy_pending": pending, **options})
            if "python_workers" in payload:
                if len(payload) != 1:
                    return self._error(400, "save python_workers separately", "invalid_request_error")
                try:
                    wb_settings.set_python_workers(app.ACCOUNTS_DIR, payload["python_workers"])
                except wb_settings.SettingsCorrupt:
                    raise
                except ValueError as exc:
                    return self._error(400, str(exc), "invalid_request_error")
                except OSError:
                    return self._error(500, "cannot save workers", "settings_io")
                return self._json(200, {"ok": True, "python_workers": payload["python_workers"]})
            if "chat_concurrency" in payload:
                return wb_chat_scheduling.save(app, self, payload)
            if "usage_db_upgrade" in payload:
                choice = payload["usage_db_upgrade"]
                if len(payload) != 1 or not isinstance(choice, bool):
                    return self._error(400, "expected a single boolean usage_db_upgrade",
                                       "invalid_request_error")
                try:
                    decision = app._decide_usage_upgrade(choice)
                except OSError:
                    return self._error(500, "cannot save usage index preference", "settings_io")
                return self._json(200, decision)
            return app.Handler._apply_settings_save(self, payload)
        except wb_settings.SettingsCorrupt as exc:
            return self._error(409, str(exc), "settings_corrupt")

    def _apply_settings_save(self, payload):
        """Persist panel-managed settings from the web settings tab."""
        reply = {}
        if "api_keys" in payload:
            raw = payload.get("api_keys")
            if not isinstance(raw, list):
                return self._error(400, "api_keys must be a list", "invalid_request_error")
            # The panel only ever shows a masked key, so a blank value means
            # "keep what is stored" for that row rather than "clear it".
            existing = {entry.get("id"): entry for entry in app.configured_keys()}
            # A submission that carries an explicit delete list is an upsert:
            # only the ids it names are retired. That is what stops a stale or
            # incomplete list (a second tab, a save racing the post-save
            # reload) from wiping a key the user never removed. An older panel
            # sends no such field and keeps the replace-by-omission contract.
            delete_ids = payload.get("deleted_api_key_ids")
            upsert = isinstance(delete_ids, list)
            cleaned = []
            for item in raw:
                if not isinstance(item, dict):
                    return self._error(400, "each api key must be an object",
                                       "invalid_request_error")
                entry_id = str(item.get("id") or "").strip()
                stored = existing.get(entry_id) or {}
                value = str(item.get("key") or "").strip()
                if not value and entry_id and entry_id in existing:
                    value = existing[entry_id].get("key") or ""
                # A new row keeps an empty id here; wb_settings mints a random
                # one on write. Deriving it from the row's position reused ids
                # of rows deleted earlier, and two rows sharing an id made
                # /settings/reveal answer with the wrong key.
                if value and len(value) < 4:
                    return self._error(400, "api key must be at least 4 characters",
                                       "invalid_request_error")
                if not value:
                    return self._error(400, "a key entry is empty - fill it in or remove the row",
                                       "invalid_request_error")
                # A field the submission omits keeps whatever is stored, the
                # same rule `models` already follows: an older or partial
                # client must not silently clear a key's exit binding, its
                # name, or its disabled state.
                if "realm" in item:
                    realm = str(item.get("realm") or "").strip().lower()
                else:
                    realm = str(stored.get("realm") or "").strip().lower()
                if realm not in wb_settings.REALMS:
                    return self._error(400, "realm must be intl, cn, codearts, raccoon or empty",
                                       "invalid_request_error")
                if realm == "codearts" and not app._realm_selectable("codearts"):
                    return self._error(
                        400, "codearts realm is not configured; enable it in settings first",
                        "invalid_request_error")
                if realm == "raccoon" and not app._realm_selectable("raccoon"):
                    return self._error(
                        400, "raccoon realm is not configured; enable it in settings first",
                        "invalid_request_error")
                # An older cached panel does not know this field at all, so a
                # row that omits it keeps whatever is stored instead of
                # silently dropping the restriction.
                if "models" in item:
                    models = item.get("models")
                else:
                    models = stored.get("models")
                if "name" in item:
                    name = str(item.get("name") or "").strip()
                else:
                    name = str(stored.get("name") or "").strip()
                if "enabled" in item:
                    enabled = item.get("enabled", True) is not False
                else:
                    enabled = stored.get("enabled", True) is not False
                # 账号白名单与并发上限：此前**完全没被转发** —— 重建的 dict 里
                # 没有这两个键，set_api_keys 归一时读到 None，用户每次保存都被
                # 静默清空（面板显示已选、落盘却是 []）。
                # 与上面 realm/models/name 同一规则：补丁没提到就沿用已存值。
                if "accounts" in item:
                    accounts = item.get("accounts")
                else:
                    accounts = stored.get("accounts")
                if "concurrency_limit" in item:
                    concurrency_limit = item.get("concurrency_limit")
                else:
                    concurrency_limit = stored.get("concurrency_limit")
                # 日 token 限量（单位 M）。同一规则：请求体没带就沿用已存值，
                # 否则老面板一保存就把用户的日限量清成 0（#592 同款坑）。
                if "daily_token_limit" in item:
                    daily_token_limit = item.get("daily_token_limit")
                else:
                    daily_token_limit = stored.get("daily_token_limit")
                try:
                    daily_token_limit = max(0, int(daily_token_limit or 0))
                except (TypeError, ValueError):
                    daily_token_limit = 0
                # 累计积分额度（积分，允许小数）。与上面同一规则：请求体没带就
                # 沿用已存值，老面板保存不会把用户的额度清成 0（不限）。
                if "credit_limit" in item:
                    credit_limit = item.get("credit_limit")
                else:
                    credit_limit = stored.get("credit_limit")
                credit_limit = wb_settings.clean_credit_limit(credit_limit)
                created_at = item.get("created_at") or (stored.get("created_at") if entry_id in existing else None) or wb_time.strftime("%Y/%m/%d %H:%M")
                cleaned.append({
                    "id": entry_id,
                    "name": name,
                    "key": value,
                    "realm": realm,
                    "models": models,
                    "accounts": accounts,
                    "concurrency_limit": concurrency_limit,
                    "daily_token_limit": daily_token_limit,
                    "credit_limit": credit_limit,
                    "enabled": enabled,
                    "created_at": created_at,
                })
            wb_settings.set_api_keys(
                app.ACCOUNTS_DIR, cleaned,
                delete_ids=(delete_ids if upsert else None),
            )
            reply["api_keys_saved"] = len(cleaned)
        return wb_management_settings.apply_options(app, self, payload, reply)

    def _handle_proxy_slots(self, path, payload):
        return wb_management_network.proxy_slots(app, self, path, payload)

    def _handle_proxy_subbridge(self, payload):
        return wb_management_network.proxy_subbridge(app, self, payload)

    # ---- one-click agent integration (wb_agents) ----

    def _agents_client_allowed(self):
        return wb_management_agents.agents_client_allowed(app, self)

    def _agents_base_url_hint(self):
        return wb_management_agents.agents_base_url_hint(app, self)

    def _agents_realm(self, payload=None):
        return wb_management_agents.agents_realm(app, self, payload)

    def _agents_models(self, realm=None):
        return wb_management_agents.agents_models(app, realm)

    def _get_agents_cli(self):
        return wb_management_agents.get_agents_cli(app, self)

    def _get_agents(self, payload=None):
        return wb_management_agents.get_agents(app, self, payload)

    def _get_agents_model_selection(self):
        return wb_management_agents.get_agents_model_selection(app, self)

    def _agents_resolve_key(self, payload, warnings):
        return wb_management_agents.agents_resolve_key(app, payload, warnings)

    def _handle_agents_apply(self, payload):
        return wb_management_agents.agents_apply(app, self, payload)

    def _handle_agents_restore(self, payload):
        return wb_management_agents.agents_restore(app, self, payload)

    def _handle_agents_model_selection(self, payload):
        return wb_management_agents.agents_model_selection(app, self, payload)

    def _handle_panel(self, path):
        return wb_management_panel.panel(app, self, path)

    def _get_codearts_oauth_callback(self, query):
        return wb_management_providers.get_codearts_oauth_callback(
            app, self, query)

    def _get_codearts_overview(self):
        return wb_management_providers.get_codearts_overview(app, self)

    def _get_codearts_accounts(self):
        return wb_management_providers.get_codearts_accounts(app, self)

    def _codearts_admin_error(self, exc):
        return wb_management_providers.codearts_admin_error(self, exc)

    def _handle_codearts(self, path, payload):
        return wb_management_providers.codearts(app, self, path, payload)

    def _get_raccoon_oauth_callback(self, query):
        return wb_management_providers.get_raccoon_oauth_callback(app, self, query)

    def _get_raccoon_overview(self):
        return wb_management_providers.get_raccoon_overview(app, self)

    def _get_raccoon_accounts(self):
        return wb_management_providers.get_raccoon_accounts(app, self)

    def _get_raccoon_desktop_scan(self):
        return wb_management_providers.get_raccoon_desktop_scan(app, self)

    def _get_raccoon_accounts_export(self, query):
        return wb_management_providers.get_raccoon_accounts_export(
            app, self, query)

    def _raccoon_admin_error(self, exc):
        return wb_management_providers.raccoon_admin_error(self, exc)

    def _handle_raccoon(self, path, payload):
        return wb_management_providers.raccoon(app, self, path, payload)

    def _handle_accounts(self, path, payload):
        return wb_management_accounts.accounts(app, self, path, payload)

    def _route_accounts_product(self, payload):
        try:
            result = wb_management_accounts.accounts_product(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)

    def _route_accounts_credits_fetch(self, payload):
        uid = payload.get("uid")
        uids = payload.get("uids")
        realm = payload.get("realm")
        group = str(payload.get("group") or "").strip()
        if "uids" in payload and not isinstance(uids, list):
            # 写坏了的 uids（字符串 / 对象 / null）不能落到下面的全池扫。
            return self._error(400, "uids must be a list", "invalid_request_error")
        if uid:
            targets = [app.POOL.get(uid)]
        elif isinstance(uids, list):
            # 面板自动补快照：只补点名的这几个号（缺积分的），空列表就是什么都不刷，
            # 绝不退化成全池扫。多于一个号时照样吃下面的单飞与拟人间隔。
            targets = [app.POOL.get(u) for u in dict.fromkeys(str(x) for x in uids if x)]
        elif realm and realm != "all":
            targets = [a for a in app.POOL.accounts if a.realm == realm]
        else:
            targets = list(app.POOL.accounts)
        if group:
            targets = [a for a in targets if a is not None and a.group == group]
        # 多账号目标才吃单飞与拟人间隔：单账号刷新本来就只发一次请求，不该被别人的
        # 全量刷挡住，也不该为它空等一个间隔。
        multi = len([t for t in targets if t is not None]) > 1
        if multi and not app._credits_sweep_begin():
            # 已有一次全量刷在跑：不排队、不重复轰炸上游，把当前快照原样回给调用方。
            return self._json_panel(200, {"results": [], "accounts": app.account_views(),
                                          "busy": True})
        try:
            results = app._credits_sweep(targets, paced=multi)
        finally:
            if multi:
                app._credits_sweep_end()
        return self._json_panel(200, {"results": results, "accounts": app.account_views()})

    def _route_account_credits_detail(self, payload):
        return wb_management_accounts.account_credits_detail(app, self, payload)

    def _route_tasks_run(self, payload):
        result = wb_management_tasks.tasks_run(app, payload)
        return self._json_panel(200, result)

    def _route_tasks_night(self, payload):
        result = wb_management_tasks.tasks_night(app, payload)
        return self._json_panel(200, result)

    def _route_tasks_claim(self, payload):
        result = wb_management_tasks.tasks_claim(app, payload)
        return self._json_panel(200, result)

    def _route_tasks_streak_bonus(self, payload):
        result = wb_management_tasks.tasks_streak_bonus(app, payload)
        return self._json_panel(200, result)

    def _route_tasks_travel(self, payload):
        result = wb_management_tasks.tasks_travel(app, payload)
        return self._json_panel(200, result)

    def _route_update_check(self):
        return wb_management_panel.update_check(app, self)

    def _route_update_install(self):
        return wb_management_panel.update_install(app, self)

    def _route_update_rollback(self, payload):
        return wb_management_panel.update_rollback(app, self, payload)

    def _route_scheduler_trigger(self, payload):
        return wb_management_tasks.scheduler_trigger(app, self, payload)

    def _route_quota_scan_run(self):
        return wb_management_tasks.quota_scan_run(app, self)

    def _route_scheduler_toggle(self, payload):
        return wb_management_tasks.scheduler_toggle(app, self, payload)

    def _route_pricing_refresh(self, payload):
        return wb_management_usage.pricing_refresh(app, self, payload)

    def _route_catalog_refresh(self, payload):
        return wb_management_usage.catalog_refresh(app, self, payload)

    def _route_logs_clear(self, payload):
        return wb_management_panel.logs_clear(app, self, payload)

    def _route_pricing_mapping(self, payload):
        return wb_management_usage.pricing_mapping(app, self, payload)

    def _route_realm(self, payload):
        return wb_management_accounts.realm(app, self, payload)

    def _route_accounts_checkin(self, payload):
        try:
            result = wb_management_accounts.accounts_checkin(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)

    def _route_accounts_daily_chat(self, payload):
        result = wb_management_accounts.accounts_daily_chat(app, payload)
        return self._json_panel(200, result)

    def _route_accounts_daily_chat_web(self, payload):
        result = wb_management_accounts.accounts_daily_chat_web(app, payload)
        return self._json_panel(200, result)

    def _route_accounts_login_start(self, payload):
        return wb_management_accounts.accounts_login_start(app, self, payload)

    def _route_accounts_login_cancel(self, payload):
        return wb_management_accounts.accounts_login_cancel(app, self, payload)

    def _route_accounts_import_desktop(self, payload):
        try:
            result = wb_management_accounts.accounts_import_desktop(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)

    def _route_accounts_refresh(self, payload):
        try:
            result = wb_management_accounts.accounts_refresh(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)

    def _route_accounts_sync_profile(self, payload):
        result = wb_management_accounts.accounts_sync_profile(app, payload)
        return self._json_panel(200, result)

    def _route_accounts_test(self, payload):
        return wb_management_accounts.accounts_test(app, self, payload)

    def _route_accounts_test_all(self, payload):
        try:
            result = wb_management_accounts.accounts_test_all(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)

    def _route_accounts_set(self, payload):
        try:
            result = wb_management_accounts.accounts_set(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)

    def _route_accounts_set_all(self, payload):
        try:
            result = wb_management_accounts.accounts_set_all(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)

    def _route_accounts_delete(self, payload):
        try:
            result = wb_management_accounts.accounts_delete(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)

    def _route_accounts_add_api_key(self, payload):
        try:
            result = wb_management_accounts.accounts_add_api_key(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)

    def _route_accounts_import(self, payload):
        try:
            result = wb_management_accounts.accounts_import(app, payload)
        except wb_management_accounts.AccountRequestError as exc:
            return self._error(*exc.args)
        return self._json_panel(200, result)
