"""Account administration, imports, selection and panel action dispatch.

The proxy supplies live application state explicitly; this module never imports the launcher.
"""

import os
import random
import time

import wb_accounts
import wb_atrest
import wb_codearts
import wb_identity
import wb_pool_scope
import wb_settings


class AccountRequestError(ValueError):
    """Invalid panel action. Arguments match the legacy HTTP error writer."""


def accounts(app, handler, path, payload):
    """Account-management endpoints (dashboard uses these)."""
    if path.startswith("/codearts"):
        return handler._handle_codearts(path, payload)
    if path.startswith("/raccoon"):
        return handler._handle_raccoon(path, payload)
    if path == "/realm":
        # 默认出口切换不依赖账号池：池子不可用时仍然要能把出口改回来。
        return handler._route_realm(payload)
    if app.POOL is None:
        return handler._error(503, "account pool unavailable")
    if path == "/accounts/import" and isinstance(payload, list):
        # A bare array is only meaningful for import; wrap it so the rest
        # of this handler can keep assuming a dict.
        payload = {"data": payload}
    if not isinstance(payload, dict):
        return handler._error(400, "expected a JSON object", "invalid_request_error")
    if path in ("/accounts/credits", "/accounts/credits/fetch"):
        return handler._route_accounts_credits_fetch(payload)
    if path == "/accounts/credits/detail":
        return handler._route_account_credits_detail(payload)
    if path == "/tasks/run":
        return handler._route_tasks_run(payload)
    if path == "/tasks/night":
        return handler._route_tasks_night(payload)
    if path == "/tasks/claim":
        return handler._route_tasks_claim(payload)
    if path == "/tasks/travel":
        return handler._route_tasks_travel(payload)
    if path == "/tasks/streak-bonus":
        return handler._route_tasks_streak_bonus(payload)
    if path == "/scheduler/trigger":
        return handler._route_scheduler_trigger(payload)
    if path == "/scheduler/toggle":
        return handler._route_scheduler_toggle(payload)
    if path == "/pricing/refresh":
        return handler._route_pricing_refresh(payload)
    if path == "/logs/clear":
        return handler._route_logs_clear(payload)
    if path == "/accounts/checkin":
        return handler._route_accounts_checkin(payload)
    if path == "/accounts/daily-chat":
        return handler._route_accounts_daily_chat(payload)
    if path == "/accounts/daily-chat-web":
        return handler._route_accounts_daily_chat_web(payload)
    if path == "/accounts/login/start":
        return handler._route_accounts_login_start(payload)
    if path == "/accounts/login/cancel":
        return handler._route_accounts_login_cancel(payload)
    if path == "/accounts/import/desktop":
        return handler._route_accounts_import_desktop(payload)
    if path == "/accounts/refresh":
        return handler._route_accounts_refresh(payload)
    if path == "/accounts/sync-profile":
        return handler._route_accounts_sync_profile(payload)
    if path == "/accounts/test":
        return handler._route_accounts_test(payload)
    if path == "/accounts/set":
        return handler._route_accounts_set(payload)
    if path == "/accounts/product":
        return handler._route_accounts_product(payload)
    if path == "/accounts/set-all":
        return handler._route_accounts_set_all(payload)
    if path == "/accounts/delete":
        return handler._route_accounts_delete(payload)
    if path == "/accounts/import":
        return handler._route_accounts_import(payload)
    if path == "/accounts/add-api-key":
        return handler._route_accounts_add_api_key(payload)
    return handler._error(404, "unknown account endpoint", "invalid_request_error")


def accounts_product(app, payload):
    """切换出站身分（cli <-> workbuddy），并即时回传结果。

    官方有两套身分、两条配额线。某条满了可以切到另一条继续用。
    """
    target = str(payload.get("product") or "").strip().lower()
    uid = payload.get("uid")
    uids = payload.get("uids")
    realm = payload.get("realm")

    if target not in wb_identity.VALID_PRODUCTS:
        raise AccountRequestError(400, "product must be 'workbuddy', 'vscode', or 'cli'",
                           "invalid_request_error")
    if "uids" in payload and not isinstance(uids, list):
        raise AccountRequestError(400, "uids must be a list", "invalid_request_error")

    if uid:
        targets = [app.POOL.get(uid)]
    elif isinstance(uids, list):
        # 面板的「切换所有出站身份」在有勾选时只切勾选的号，没有勾选时按当前
        # 筛选结果点名（空列表 = 什么都不切，不退化成全池）。
        targets = [app.POOL.get(u) for u in dict.fromkeys(str(x) for x in uids if x)]
    elif realm and realm != "all":
        targets = [a for a in app.POOL.accounts if a.realm == realm]
    else:
        targets = list(app.POOL.accounts)

    changed = []
    for account in targets:
        if account is None:
            continue
        try:
            if account.set_product(target):
                # 立刻落盘：set_product() 只改记忆体，而面板上这一下是操作者
                # 的明确选择，不能等到别的路径（refresh / 签到 / 查积分）刚好
                # 存档才生效——切完就重启容器的人会白白丢掉这次切换。
                try:
                    account.save(app.ACCOUNTS_DIR)
                except Exception as exc:
                    app.log("product save failed for %s: %s" % (account.uid[:8], exc),
                        level="WARN")
                changed.append(account.uid[:8])
                app.log("account %s: 面板手動切換身分 -> %s"
                    % (account.uid[:8], target), level="INFO")
        except Exception as exc:
            app.log("product switch failed for %s: %s" % (account.uid[:8], exc),
                level="WARN")

    return {
        "ok": True,
        "product": target,
        "changed": changed,
        "accounts": app.account_views(),
    }


def account_credits_detail(app, handler, payload):
    if not handler._authorized():
        return
    uid = payload.get("uid")
    refresh = payload.get("refresh", True)
    if not app.POOL:
        return handler._json_panel(200, {"ok": False, "error": "账号池未初始化"})
    account = app.POOL.get(uid) if uid else None
    if not account:
        return handler._json_panel(200, {"ok": False, "error": "未找到指定账号"})

    if refresh or not account.credits or not account.credits.get("packages"):
        res = account.fetch_credits()
        if not res.get("ok"):
            return handler._json_panel(200, {
                "ok": False,
                "uid": account.uid,
                "nickname": account.nickname,
                "realm": account.realm,
                "credits": account.credits,
                "error": res.get("error", "获取积分明细失败")
            })

    return handler._json_panel(200, {
        "ok": True,
        "uid": account.uid,
        "nickname": account.nickname,
        "realm": account.realm,
        "credits": account.credits
    })


def realm(app, handler, payload):
    # Changing the exit affects every key that is not realm-bound, so
    # it is an admin action: the panel session is required. GET /realm
    # stays open to API keys because it only reports the current exit.
    if not handler._panel_ok():
        return handler._error(403, "changing the upstream exit requires the "
                                "panel session, not an API key",
                           "invalid_request_error")
    new_realm = payload.get("realm")
    if new_realm not in ("intl", "cn", "codearts", "raccoon"):
        return handler._error(400, "realm must be intl, cn, codearts or raccoon",
                           "invalid_request_error")
    if new_realm == "codearts" and not app._realm_selectable("codearts"):
        return handler._error(
            400, "codearts realm is not configured; enable it in settings first",
            "invalid_request_error")
    if new_realm == "raccoon" and not app._realm_selectable("raccoon"):
        return handler._error(
            400, "raccoon realm is not configured; enable it in settings first",
            "invalid_request_error")
    app.save_persisted_realm(new_realm)
    return handler._json(200, {"ok": True, "current": app.CURRENT_REALM, "persisted": True})


def accounts_checkin(app, payload):
    uid = payload.get("uid")
    # 批量默认仍是国内版（老面板的「一键国内版签到」不带 realm）；国际版入口
    # 显式传 realm=intl，只处理国际版账号。
    realm_filter = str(payload.get("realm", "cn")).strip().lower()
    if realm_filter not in ("cn", "intl"):
        raise AccountRequestError(400, "realm must be cn or intl", "invalid_request_error")
    app.invalidate_tasks_cache()          # 签到会改连续打卡状态，成长任务快照随之作废
    # 只挑有个人成长体系的号：静态 API Key 与企业号都没有，签到端点对它们
    # 一律拒绝，发过去只是白烧一次上游请求。
    # 任务开关（#521）同样要遵守：停用任务参与的号不跑签到。
    targets = ([app.POOL.get(uid)] if uid
               else [a for a in (app.POOL.accounts if app.POOL else [])
                     if a.realm == realm_filter
                     and a.task_active()
                     and not a.uses_enterprise_billing()])
    targets = [a for a in targets if a is not None]
    if uid and "realm" in payload and targets and targets[0].realm != realm_filter:
        raise AccountRequestError(400, "account realm mismatch", "invalid_request_error")
    results = []
    if uid:
        for account in targets:
            res = account.checkin(trigger="manual")
            nick = account.nickname or account.uid[:8]
            app.add_log_entry(f"[任务福利] 账号 [{nick}] 每日签到: {res.get('msg') if res.get('ok') else res.get('error')}",
                          level="INFO" if res.get("ok") else "WARN", tag="tasks")
            results.append({"uid": account.uid, "nickname": account.nickname, **res})
    else:
        force_all = payload.get("force") is True
        pending = []
        for account in targets:
            if not force_all and not account.can_checkin():
                results.append({
                    "uid": account.uid,
                    "nickname": account.nickname,
                    "ok": True,
                    "state": "already",
                    "msg": "今天已签到（已跳过）",
                })
            else:
                pending.append(account)
        random.shuffle(pending)
        for idx, account in enumerate(pending):
            if idx > 0:
                delay = wb_settings.sample_checkin_delay(app.ACCOUNTS_DIR)
                if delay > 0:
                    time.sleep(delay)
            res = account.checkin(trigger="manual")
            nick = account.nickname or account.uid[:8]
            app.add_log_entry(f"[任务福利] 账号 [{nick}] 每日签到: {res.get('msg') if res.get('ok') else res.get('error')}",
                          level="INFO" if res.get("ok") else "WARN", tag="tasks")
            results.append({"uid": account.uid, "nickname": account.nickname, **res})
    return {"results": results, "accounts": app.account_views()}


def accounts_daily_chat(app, payload):
    uid = payload.get("uid")
    uids = payload.get("uids")
    if uid:
        targets = [app.POOL.get(uid)]
    elif isinstance(uids, list):
        # 「未活跃打卡一键打卡」：面板把今天还没打过卡的国际版账号列成名单送进来，
        # 这里只按名单精确执行——已经打过的那批不再打第二遍（重复打卡不给积分，
        # 只白烧账号额度），名单外的账号也不碰。
        #
        # 空名单就是「一个都不打」：名单是调用方的明确意图，不能悄悄回落成
        # 「全部账号」——那正好和这个按钮要的效果相反。要打全部就别传 uids。
        wanted = {str(item) for item in uids if item}
        targets = [a for a in app.POOL.accounts
                   if a.realm == "intl" and a.task_active() and str(a.uid) in wanted]
    else:
        targets = app.POOL.task_accounts("intl")
    targets = [a for a in targets if a is not None]
    results = []
    for account in targets:
        if account is None:
            continue
        res = account.daily_chat(trigger="manual")
        # 与网页通道打卡那条一样把结果写进运行日志：msg 里带着网页通道是
        # completed 还是失败原因，面板上光看 toast 的「成功」看不出来。
        nick = account.nickname or account.uid[:8]
        app.log(f"[任务福利] 账号 [{nick}] 每日活跃打卡: {res.get('msg') if res.get('ok') else res.get('error')}",
            level="INFO" if res.get("ok") else "WARN", tag="tasks")
        results.append({"uid": account.uid, "nickname": account.nickname, **res})
    return {"results": results, "accounts": app.account_views()}


def accounts_daily_chat_web(app, payload):
    """网页通道打卡：只建网页端会话，不发桌面端那条轻量对话。

    手动触发用。刻意不写 lastDailyChat——那是「今天已经打过卡」的闸门，
    手动补一次不该让定时巡检跳过当天的正常流程。
    """
    uid = payload.get("uid")
    if uid:
        targets = [app.POOL.get(uid)]
    else:
        targets = app.POOL.task_accounts("intl")
    targets = [a for a in targets if a is not None]
    results = []
    for account in targets:
        if account is None:
            continue
        res = account.daily_chat_web(trigger="manual")
        nick = account.nickname or account.uid[:8]
        app.log(f"[任务福利] 账号 [{nick}] 网页通道打卡: {res.get('conversation') if res.get('ok') else res.get('error')}",
            level="INFO" if res.get("ok") else "WARN", tag="tasks")
        results.append({"uid": account.uid, "nickname": account.nickname, **res})
    return {"results": results, "accounts": app.account_views()}


def accounts_login_start(app, handler, payload):
    platform = payload.get("platform") or "CLI"
    target_realm = payload.get("realm") or app.CURRENT_REALM
    slot_id = payload.get("proxySlot")
    if slot_id is not None and not isinstance(slot_id, str):
        return handler._error(400, "proxySlot must be a string", "invalid_request_error")
    taken = set()
    if slot_id == wb_accounts.LOGIN_SLOT_AUTO:
        # "auto" must not hand out a slot a CodeArts account already uses.
        try:
            taken = {a.proxy_slot for a in wb_codearts.pool_for(app.ACCOUNTS_DIR).accounts
                     if a.proxy_slot}
        except Exception as exc:
            app.log("login auto proxy slot: CodeArts bindings unavailable (%s)" % exc)
    try:
        started = app.POOL.start_login(realm=target_realm, platform=platform,
                                   proxy_slot=slot_id, taken_slots=taken)
    except wb_accounts.LoginProxySlotError as exc:
        return handler._error(400, str(exc), "invalid_request_error")
    except wb_accounts.TLSVerifyError as exc:
        # The hint already names the file/variable to fix; prefixing it
        # with "could not start login" only buries it.
        return handler._error(502, str(exc))
    except Exception as exc:
        return handler._error(502, "could not start login: %s" % exc)
    # A proxy URL may carry user:pass; the log and the panel only ever get
    # its host:port (egress_exit), never the URL itself.
    exit_label = app.egress_exit(started.get("proxy")) if started.get("proxy") else ""
    started = dict(started, proxy=exit_label)
    via = "direct"
    if exit_label:
        via = ("%s %s" % (started.get("proxySlot") or "", exit_label)).strip()
    app.log("oauth login started (realm=%s, platform=%s, state=%s, proxy=%s)"
        % (target_realm, platform, started["state"][:8], via))
    return handler._json(200, started)


def accounts_login_cancel(app, handler, payload):
    state = payload.get("state") or ""
    return handler._json(200, {"cancelled": app.POOL.cancel_login(state)})


def accounts_import_desktop(app, payload):
    # Two ways to call this:
    #   {}                     -> scan only (read-only, nothing imported)
    #   {"path": "..."}        -> import that credential
    #   {"all": true}          -> import everything the scan found
    #   {"recoverKey": true}   -> recover the at-rest key from the desktop client
    target_path = payload.get("path")
    if payload.get("recoverKey"):
        try:
            key = wb_accounts.desktop_atrest_key(
                force=bool(payload.get("force")), log=lambda m: app.log(m, tag="accounts"))
        except Exception as exc:
            app.log("at-rest key recovery failed: %s" % exc, level="WARN", tag="accounts")
            return {"ok": False, "msg": str(exc),
                                    "atrest": wb_atrest.status()}
        return {
            "ok": True,
            "keyId": wb_atrest.derive_key_id(key),
            "msg": "已从桌面客户端进程回收密钥（只留在内存里）",
            "atrest": wb_atrest.status(),
        }
    if payload.get("keyText") is not None:
        # 手工导入解码密钥：macOS / Linux 上无法回收进程内存，只能让用户贴一次。
        # 与回收同一道闸——过不了 keyblob 自检就原样报错，不落内存。
        try:
            key = wb_atrest.adopt_key(payload.get("keyText"),
                                      log=lambda m: app.log(m, tag="accounts"))
        except Exception as exc:
            app.log("at-rest key import rejected: %s" % exc, level="WARN", tag="accounts")
            return {"ok": False, "msg": str(exc),
                                    "atrest": wb_atrest.status()}
        return {
            "ok": True,
            "keyId": wb_atrest.derive_key_id(key),
            "msg": "已导入解码密钥（只留在内存里）",
            "atrest": wb_atrest.status(),
        }
    if payload.get("forgetKey"):
        wb_atrest.forget_key()
        return {"ok": True, "atrest": wb_atrest.status()}
    if target_path:
        realm = payload.get("realm")
        try:
            account = app.POOL.import_desktop_credential(
                path=target_path, realm=realm, source="desktop-app")
        except Exception as exc:
            raise AccountRequestError(400, "import failed: %s" % exc)
        app.log("imported %s from %s (user confirmed)" % (account.uid[:8], os.path.basename(target_path)))
        return {
            "imported": [account.public()],
            "accounts": app.account_views(),
        }
    if payload.get("all"):
        imported = app.import_desktop_accounts(payload.get("realm"))
        return {
            "imported": [a.public() for a in imported],
            "accounts": app.account_views(),
        }
    return {
        "detected": app.desktop_credential_scan(),
        "accounts": app.account_views(),
        "pool_uids": [a.uid for a in app.POOL.accounts],
        "atrest": wb_atrest.status(),
    }


def accounts_refresh(app, payload):
    uid = payload.get("uid")
    uids = payload.get("uids")
    if "uids" in payload and not isinstance(uids, list):
        raise AccountRequestError(400, "uids must be a list", "invalid_request_error")
    if uid:
        targets = [app.POOL.get(uid)]
    elif isinstance(uids, list):
        # 面板的批量刷新会把「勾选的账号」或「当前筛选结果」的 uid 直接点名，
        # 空列表就是什么都不刷，不退化成全池。
        targets = [app.POOL.get(u) for u in dict.fromkeys(str(x) for x in uids if x)]
    else:
        targets = list(app.POOL.accounts)
    group = str(payload.get("group") or "").strip()
    if group:
        orig_targets = [a for a in targets if a is not None and a.group == group]
    else:
        orig_targets = [a for a in targets if a is not None]
    work_targets = list(orig_targets)
    if not uid and len(work_targets) > 1:
        random.shuffle(work_targets)
    import wb_workers

    def refresh(account):
        ok = account.refresh()
        account.save(app.ACCOUNTS_DIR)
        return {"uid": account.uid, "ok": ok, "error": account.last_error}

    def paced_targets():
        upstream_sent = False
        for account in work_targets:
            will_call = (not getattr(account, "is_api_key", False)
                         and getattr(account, "refresh_token", True) not in ("", None))
            if not uid and will_call and upstream_sent:
                delay = wb_settings.sample_checkin_delay(app.ACCOUNTS_DIR)
                if delay > 0:
                    time.sleep(delay)
            yield account
            upstream_sent |= will_call

    rows = wb_workers.paced_map(refresh, paced_targets(), lambda: None, size=len(work_targets), kind="refresh")
    results_by_id = dict(zip(map(id, work_targets), rows))
    results = [results_by_id[id(a)] for a in orig_targets]
    return {"results": results}


def accounts_sync_profile(app, payload):
    """Manual nickname refresh from the web console.

    Opt-in by nature: only runs when the operator asks for it. The
    upstream response carries phone numbers and other personal fields;
    wb_accounts.fetch_account_profile parses only uid/nickname.
    """
    uid = str(payload.get("uid") or "").strip()
    realm = payload.get("realm")
    if uid:
        targets = [app.POOL.get(uid)]
    elif realm and realm != "all":
        targets = [a for a in app.POOL.accounts if a.realm == realm]
    else:
        targets = list(app.POOL.accounts)
    updated = []
    failed = []
    for account in targets:
        if account is None:
            continue
        try:
            nickname = account.sync_nickname()
        except Exception as exc:
            failed.append({"uid": account.uid, "error": str(exc)[:200]})
            app.log("profile sync failed for %s: %s" % (account.uid[:8], exc),
                level="WARN")
            continue
        updated.append({"uid": account.uid, "nickname": nickname})
        app.log("account %s: nickname synced from the web console"
            % account.uid[:8], level="INFO")
    return {"updated": updated, "failed": failed,
                            "accounts": app.account_views()}


def _account_probe(app):
    """Use one backend for an entire panel action, including all batch workers."""
    control = getattr(app, "_HYBRID_CONTROL", None)
    if getattr(control, "independent", False):
        return control.probe_account
    return app.probe_account


def accounts_test(app, handler, payload):
    uid = payload.get("uid")
    if not uid:
        # 不带 uid 就是「一键测试」：一次看全区域里每个账号 + 本机连通性。
        return handler._route_accounts_test_all(payload)
    account = app.POOL.get(uid)
    if not account:
        return handler._error(404, "no such account")
    texts, _ = app._ensure_pools()
    if texts is not None and not texts.allows(account):
        return handler._error(
            400,
            "账号 %s 属于媒体号池，不发起文本模型请求，不能做文本测试"
            % account.uid[:8],
            "invalid_request_error")
    model = payload.get("model") or app.TEST_MODEL_DEFAULT
    row = _account_probe(app)(account, model)
    app.log("account test: uid=%s model=%s wall=%sms ok=%s%s"
        % (account.uid[:8], model, row.get("elapsed_ms"), row.get("ok"),
           "" if row.get("ok") else " error=%s" % (row.get("error") or "")),
        level="INFO" if row.get("ok") else "WARN", tag="accounts")
    # 单账号测试的返回体保持原样（面板与客户端都在用），只在失败时多带一个
    # network 标记：提示这是本机网络的问题，不是账号的问题。
    result = {"ok": row["ok"], "uid": row["uid"], "model": row["model"],
              "elapsed_ms": row["elapsed_ms"]}
    if row["ok"]:
        result["reply"] = row["reply"]
    else:
        result["status"] = row["status"] if row["status"] is not None else 500
        result["error"] = row["error"]
        if row["network"]:
            result["network"] = True
    return handler._json(200, result)


def accounts_test_all(app, payload):
    """一键测试：该区域每个已启用账号各打一条最小请求，外加一条本机连通性。

    面板上的「测试」原先只能一个个点，而池子出问题时最需要的偏偏是一次看全：
    哪个账号真不行、哪个只是被本地窗口（熔断 / 降权 / 软限流）关着——测试成功
    会顺手把这些计数清掉——以及本机网络通不通。断网时每个账号都会失败，只报
    「账号全挂了」的话，用户只能看着一屏红点猜。
    """
    realm = str(payload.get("realm") or "").strip().lower()
    if realm not in ("intl", "cn"):
        realm = app.CURRENT_REALM
    model = payload.get("model") or app.TEST_MODEL_DEFAULT
    uids = payload.get("uids")
    if "uids" in payload and not isinstance(uids, list):
        raise AccountRequestError(400, "uids must be a list", "invalid_request_error")
    if isinstance(uids, list):
        # 面板的「测试」在有勾选时只测勾选的号、没有勾选时按当前筛选结果点名。
        # 点名的账号不受 realm / enabled 过滤：勾选本身就是明确的选择，停用的
        # 号也要能被测一次（测通会顺手清掉熔断计数）。空列表 = 什么都不测。
        targets = [app.POOL.get(u) for u in dict.fromkeys(str(x) for x in uids if x)]
        targets = [a for a in targets if a is not None]
    else:
        targets = [a for a in (app.POOL.accounts if app.POOL else [])
                   if a.realm == realm and a.enabled]
    texts, _ = app._ensure_pools()
    targets = [a for a in targets
               if texts is None or texts.allows(a)]
    group = str(payload.get("group") or "").strip()
    if group:
        targets = [a for a in targets if a.group == group]
    started = time.time()
    network = app.probe_local_network(realm)
    rows = []
    if targets:
        from concurrent.futures import ThreadPoolExecutor
        probe = _account_probe(app)
        with ThreadPoolExecutor(max_workers=min(app.PROBE_CONCURRENCY, len(targets))) as pool:
            rows = list(pool.map(lambda acc: probe(acc, model), targets))
    passed = [r for r in rows if r.get("ok")]
    failed = [r for r in rows if not r.get("ok")]
    summary = {"realm": realm, "model": model, "tested": len(rows),
               "passed": len(passed), "failed": len(failed),
               "networkDown": not network.get("ok"),
               "elapsed_ms": int((time.time() - started) * 1000)}
    app.log("test all: realm=%s model=%s tested=%d passed=%d failed=%d network=%s"
        % (realm, model, len(rows), len(passed), len(failed),
           "ok" if network.get("ok") else "DOWN"), tag="accounts")
    return {"ok": True, "summary": summary, "network": network,
                            "results": rows, "accounts": app.account_views()}


def accounts_set(app, payload):
    uid = payload.get("uid")
    if not uid:
        raise AccountRequestError(400, "uid required")
    # Each field is applied on its own so a caller can change one thing
    # without restating the others; at least one must be present.
    updated = None
    if "proxySlot" in payload:
        updated = app.POOL.set_proxy_slot(uid, payload.get("proxySlot"))
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s proxy slot set to %s"
            % (uid[:8], updated.get("proxySlot") or "(direct)"))
    if "proxy" in payload:
        updated = app.POOL.set_proxy(uid, payload.get("proxy"))
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s proxy set to %s"
            % (uid[:8], updated.get("proxy") or "(direct)"))
    if "enabled" in payload:
        updated = app.POOL.set_enabled(uid, bool(payload.get("enabled")))
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s %s"
            % (uid[:8], "enabled" if payload.get("enabled") else "disabled"))
    if "tasksEnabled" in payload:
        updated = app.POOL.set_tasks_enabled(uid, bool(payload.get("tasksEnabled")))
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s tasks %s"
            % (uid[:8], "enabled" if payload.get("tasksEnabled") else "disabled"))
    if "weight" in payload:
        try:
            weight = int(payload.get("weight"))
        except (TypeError, ValueError):
            raise AccountRequestError(400, "weight must be an integer between 1 and 100")
        if not 1 <= weight <= 100:
            raise AccountRequestError(400, "weight out of range (1-100)")
        updated = app.POOL.set_weight(uid, weight)
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s weight set to %d" % (uid[:8], weight))
    if "reserveCreditsOverride" in payload:
        raw_ro = payload.get("reserveCreditsOverride")
        if raw_ro is None or (isinstance(raw_ro, str) and not raw_ro.strip()):
            override_val = None
        elif isinstance(raw_ro, bool):
            raise AccountRequestError(
                400, "reserveCreditsOverride must be a non-negative integer or null"
            )
        else:
            try:
                if isinstance(raw_ro, float) and not raw_ro.is_integer():
                    raise ValueError("not an integer")
                override_val = int(raw_ro.strip()) if isinstance(raw_ro, str) else int(raw_ro)
            except (TypeError, ValueError):
                raise AccountRequestError(
                    400, "reserveCreditsOverride must be a non-negative integer or null"
                )
            if override_val < 0:
                raise AccountRequestError(400, "reserveCreditsOverride must be >= 0")
        updated = app.POOL.set_reserve_credits_override(uid, override_val)
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s reserveCreditsOverride set to %s"
            % (uid[:8], "inherit" if override_val is None else str(override_val)))
    if "note" in payload:
        updated = app.POOL.set_note(uid, payload.get("note"))
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s note set (%d chars)"
            % (uid[:8], len(updated.get("note") or "")))
    if "group" in payload:
        updated = app.POOL.set_group(uid, payload.get("group"))
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s group set to %r"
            % (uid[:8], updated.get("group") or ""))
    if "disabledModels" in payload:
        # 人工黑名单：这些模型不再派给该账号，其他模型与别的账号都不受影响。
        # 传空数组 = 清空禁用。
        updated = app.POOL.set_disabled_models(uid, payload.get("disabledModels"))
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s disabled models: %s"
            % (uid[:8],
               ",".join(updated.get("disabledModels") or []) or "(none)"))
    if "poolScope" in payload:
        scope = payload.get("poolScope")
        if not wb_pool_scope.is_valid_scope(scope):
            raise AccountRequestError(
                400, "poolScope must be 'text' or 'media'",
                "invalid_request_error")
        updated = app.POOL.set_pool_scope(uid, scope)
        if updated is None:
            raise AccountRequestError(404, "no such account")
        app.log("account %s pool scope set to %s"
            % (uid[:8], updated.get("poolScope")))
    if updated is None:
        raise AccountRequestError(
            400,
            "nothing to update: pass 'enabled', 'tasksEnabled', 'proxy', "
            "'proxySlot', 'weight', 'reserveCreditsOverride', 'note', "
            "'group', 'disabledModels' or 'poolScope'"
        )
    return {"account": updated}


def accounts_set_all(app, payload):
    if "poolScope" in payload:
        uids = payload.get("uids")
        if not isinstance(uids, list) or not uids:
            raise AccountRequestError(
                400, "uids must be a non-empty list",
                "invalid_request_error")
        scope = payload.get("poolScope")
        if not wb_pool_scope.is_valid_scope(scope):
            raise AccountRequestError(
                400, "poolScope must be 'text' or 'media'",
                "invalid_request_error")
        moved = app.POOL.set_pool_scope_many(
            [str(uid) for uid in uids if uid], scope)
        if moved is None:
            raise AccountRequestError(
                400, "poolScope must be 'text' or 'media'",
                "invalid_request_error")
        app.log("accounts pool scope set to %s: %d account(s)"
            % (wb_pool_scope.normalize_scope(scope), len(moved)))
        return {
            "moved": len(moved),
            "uids": moved,
            "accounts": app.account_views(),
        }
    uids = payload.get("uids")
    if uids is not None:
        # Checkbox batch actions are an explicit set, not a group or the
        # whole pool. Reject malformed or unknown UIDs instead of silently
        # applying the operation to something broader.
        if not isinstance(uids, list) or not uids:
            raise AccountRequestError(
                400, "uids must be a non-empty list",
                "invalid_request_error")
        wanted = list(dict.fromkeys(
            str(uid).strip() for uid in uids if str(uid).strip()))
        if not wanted:
            raise AccountRequestError(
                400, "uids must contain at least one non-empty uid",
                "invalid_request_error")
        missing = [uid for uid in wanted if app.POOL.get(uid) is None]
        if missing:
            raise AccountRequestError(
                404, "no such account: %s" % ", ".join(missing[:5]),
                "invalid_request_error")
        raw_enabled = payload.get("enabled")
        if not isinstance(raw_enabled, bool):
            raise AccountRequestError(400, "enabled must be true or false",
                               "invalid_request_error")
        changed = app.POOL.set_enabled_many(wanted, raw_enabled)
        app.log("selected accounts: %d %s"
            % (len(changed),
               "enabled" if raw_enabled else "disabled"))
        return {
            "changed": len(changed),
            "uids": changed,
            "accounts": app.account_views(),
        }
    group = str(payload.get("group") or "").strip()
    if group:
        raw_enabled = payload.get("enabled")
        if not isinstance(raw_enabled, bool):
            raise AccountRequestError(400, "enabled must be true or false",
                               "invalid_request_error")
        changed = app.POOL.set_group_enabled(group, raw_enabled)
        app.log("accounts in group %r: %d %s"
            % (group, len(changed),
               "enabled" if raw_enabled else "disabled"))
    else:
        raw_enabled = payload.get("enabled")
        if not isinstance(raw_enabled, bool):
            raise AccountRequestError(400, "enabled must be true or false",
                               "invalid_request_error")
        app.POOL.set_all_enabled(raw_enabled)
    return {"accounts": app.account_views()}


def accounts_delete(app, payload):
    uid = payload.get("uid")
    if not uid:
        raise AccountRequestError(400, "uid required")
    removed = app.POOL.remove(uid)
    app.invalidate_tasks_cache()
    app.log("account %s deleted" % uid[:8])
    return {"deleted": removed, "accounts": app.account_views()}


def accounts_add_api_key(app, payload):
    """新增静态 API Key 账号（CodeBuddy 平台签发，ck_/pt_ 前缀）。

    与 OAuth 扫码是两条并列的入口：静态 Key 无法走设备流（CodeBuddy 的
    登录页不支持企业微信扫码），只能手工粘贴。

    流程是「先验后落盘」：这类 Key 没有本地可校验的签名字段，唯一可靠的
    判据是拿它打一次企业额度端点。探测失败就 400 且不写任何文件——坏号
    进池之后选号侧会反复选中它、每次失败都要冷却换号，表象是「网关时好
    时坏」，比拒绝添加难查得多。
    """
    key = str(payload.get("key") or payload.get("accessToken") or "").strip()
    if not key:
        raise AccountRequestError(400, "key is required", "invalid_request_error")
    if not wb_accounts.is_api_key_token(key):
        raise AccountRequestError(
            400,
            "this is not a static API key: expected the ck_/pt_ prefix "
            "issued by the CodeBuddy API console",
            "invalid_request_error")
    nickname = str(payload.get("nickname") or "").strip()
    uid = str(payload.get("uid") or "").strip()
    try:
        account = wb_accounts.Account({
            "uid": uid,
            "nickname": nickname,
            "accessToken": key,
            "realm": "cn",
            "platform": "CLI",
            "source": wb_accounts.SOURCE_API_KEY,
            "enabled": True,
            "tasksEnabled": False,
        })
    except Exception as exc:
        raise AccountRequestError(400, "cannot build account: %s" % exc,
                           "invalid_request_error")
    if not account.uid:
        raise AccountRequestError(
            400,
            "cannot derive a uid from this key; pass uid explicitly",
            "invalid_request_error")
    probe = account.probe_api_key()
    if not probe.get("ok"):
        raise AccountRequestError(
            400,
            "the key did not pass the balance probe, so it was not saved: %s"
            % (probe.get("error") or "unknown error"),
            "invalid_request_error")
    existed = app.POOL.get(account.uid) is not None if app.POOL else False
    app.POOL.add(account)
    try:
        account.fetch_credits()
    except Exception:
        # 额度读失败不影响账号可用性：add() 已落盘，下一个刷新周期会补。
        pass
    app.log("account added (api key): uid=%s nickname=%r probe=ok(%s/%s)"
        % (account.uid[:8], account.nickname,
           probe.get("used"), probe.get("limit")), tag="accounts")
    return {
        "ok": True,
        "uid": account.uid,
        "nickname": account.nickname or account.uid[:8],
        "updated": existed,
        "probe": probe,
        "account": account.public(),
    }


def accounts_import(app, payload):
    # Import a previously exported document (or any hand-written list
    # of accounts). Body shapes accepted, see wb_accounts._coerce_account_rows:
    #   {"format":"workbuddy-accounts","accounts":[...]}   <- our export
    #   [...]                                              <- bare list
    #   {"accessToken": ...}                               <- single account
    #   {"account":{...},"auth":{...}}                     <- desktop credential
    #
    # Options:
    #   dryRun    (bool) - validate and report, write nothing
    #   overwrite (bool) - replace accounts whose uid already exists
    #   realm     ("intl"|"cn") - force a realm instead of detecting it
    #
    # `data` carries the document. It is preferred over the bare body so
    # the body can also hold the options above.
    blob = payload.get("data") if "data" in payload else payload
    if not isinstance(blob, (dict, list)):
        raise AccountRequestError(400, "the document must be a JSON object or array",
                           "invalid_request_error")
    rows, problem = wb_accounts._coerce_account_rows(blob)
    if problem:
        raise AccountRequestError(400, "cannot read the document: %s" % problem,
                           "invalid_request_error")
    dry_run = bool(payload.get("dryRun"))
    overwrite = bool(payload.get("overwrite"))
    forced_realm = (payload.get("realm") or "").strip().lower() or None
    forced_group = str(payload.get("group") or "").strip()[:64]
    if forced_realm and forced_realm not in ("intl", "cn"):
        raise AccountRequestError(400, "realm must be intl or cn", "invalid_request_error")
    if forced_group:
        # An import-level group applies to every row and wins over any stale
        # label inside the file, just like an explicitly forced realm.
        rows = [dict(row, group=forced_group)
                if isinstance(row, dict) else row for row in rows]
    if dry_run:
        # Validate every row without touching the pool so the caller can
        # see exactly what an import would do before committing to it.
        # Shares its rules with the real import, so the preview cannot
        # disagree with what would actually happen.
        return {
            "dryRun": True,
            "count": len(rows),
            "result": app.POOL.preview_import_rows(rows, realm=forced_realm, overwrite=overwrite),
            "accounts": app.account_views(),
        }
    report = app.POOL.import_rows(rows, realm=forced_realm, overwrite=overwrite)
    app.log("account import: %d added, %d updated, %d skipped, %d invalid"
        % (len(report["added"]), len(report["updated"]),
           len(report["skipped"]), len(report["invalid"])))
    return {
        "count": len(rows),
        "result": report,
        "accounts": app.account_views(),
    }
