"""Pool lifecycle, account views, task progress and proxy discovery. See wb_proxy for runtime composition."""

import wb_layout
import http.client
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
import wb_accounts
import wb_activity
import wb_codearts
import wb_identity
import wb_ipintel
import wb_ledger
import wb_pool_media
import wb_pool_scope
import wb_pool_text
import wb_raccoon
import wb_settings
import wb_time
import wb_upstream_pool


def initialize(runtime):
    global app
    app = runtime
    # Dispatch views over the one shared AccountPool. The pool owns credentials,
    # refresh, proxies and guards; these two views only enforce which kind of
    # traffic each account may serve.
    app.TEXTS = None
    app.MEDIAS = None
    # Pinned-account routes (/u/<ref>/v1/...): the handler strips the prefix and
    # resolves the ref before dispatching. One thread serves one connection at a
    # time, so resetting at the start of every request is enough to keep a
    # keep-alive connection from leaking the previous request's pin.
    app._PINNED = threading.local()
    app.SCHEDULER = None
    app.PRICING = None
    app.CREDITS_REFRESHER = None
    # ------------------------------------------------- 全量刷积分的并发与节奏护栏
    # 「一键刷新积分」与账号页的自动补快照都会打这条全扫路径：不带 uid/realm 时它对
    # **整个账号池**逐个发上游计费请求。真机实测一次 = 23 个账号 = 23 次上游调用，而它
    # 既没有单飞、也没有账号间间隔——池子一大，或某个账号始终拿不到快照被前端每 15 秒
    # 重试一次，就会变成成串的上游轰炸（网关日志里出现过 10 秒内 9 次全量刷）。
    #
    # 两道护栏，口径对齐隔壁 workbuddy2api-panel 的 internal/scheduler/staggered.go：
    #   1) CAS 单飞：同一时刻只允许一次全量刷，重复并发直接拒（HTTP 200 + busy=true，
    #      是正常回执而不是错误）；
    #   2) 账号间 800~1200ms 拟人间隔：避免几十个账号在同一秒把上游打成一串。
    #
    # 只有「全池」与「按区域」这类多账号目标才吃护栏；带 uid 的单账号刷新本来就只发一次
    # 请求，点了就该立刻有反应，不受这两道限制。
    #
    # 间隔可用 WB_CREDITS_SWEEP_GAP_MS 覆盖（"min-max" 或单个数字；0 = 关掉间隔，回到
    # 改造前的连发行为）。23 个账号 × 1 秒 ≈ 23 秒的等待是「拟人」的代价，调小它就等于
    # 削弱对外观感上的打散效果。
    app._CREDITS_SWEEP_GUARD = threading.Lock()
    app._CREDITS_SWEEP_RUNNING = False
    # Release discovery only - the checker never downloads or installs anything.
    app.UPDATES = None
    app.ACCOUNTS_DIR = os.environ.get("ACCOUNTS_DIR") or str(wb_layout.DATA / 'accounts')
    wb_pool_scope.configure_separation_resolver(
        lambda: wb_settings.pool_separation_enabled(app.ACCOUNTS_DIR))
    try:
        # Panel-set version overrides ride on top of the verified defaults; the
        # identity module only changes the version strings it sends.
        wb_identity.configure_versions(wb_settings.identity_versions(app.ACCOUNTS_DIR))
    except Exception:
        pass
    app.API_KEY = None
    app.SYSTEM_PROMPT = app.DEFAULT_SYSTEM_PROMPT
    # --------------------------------------------------------- 积分获取历史（发放记录）
    # 上游对每个账号返回一份积分包清单（免费套餐、每日活跃奖励的 Bonus Pack、活动包…），
    # 每个包带面额、发放时间与到期时间。看板的「积分获取历史」就是这份清单的合并视图：
    # 只读内存里的账号积分快照，**不发任何上游请求**（要更新的数字先点「一键刷新积分」），
    # 所以它同时给出快照时刻，让面板标明数据有多旧。
    app.GRANT_STATUS_ACTIVE = "active"        # 上游标了 in_usage：当前正从它扣减
    app.GRANT_STATUS_AVAILABLE = "available"  # 有剩余、未过期，只是当前不参与扣减
    app.GRANT_STATUS_USED_UP = "used_up"      # 用完了
    app.GRANT_STATUS_EXPIRED = "expired"      # 已过期
    # 发放记录与本机动作的关联窗口：动作在发放前 2 小时内算「这次动作带来的」，
    # 上游记的发放时间可能比我们那条动作记录早几秒，所以向后也留一点余量。
    app.GRANT_ACTION_BEFORE = 2 * 3600
    app.GRANT_ACTION_AFTER = 600
    # --------------------------------------------------------------- 任务状态快照
    # GET /tasks 每次都要向上游要两份数据（成长任务 + 汇总），实测约 2 秒；而看板切区域、
    # 切账号、切页面都会各打一次，用户在界面上就是"点了要等几秒才变"。这里按账号放一份
    # 短 TTL 快照：只有这条只读路径吃缓存，任何会改变任务状态的动作（执行/旅行/签到）都
    # 先清掉它，所以"刚点完执行却看到旧状态"不会发生。TTL 可用 WB_TASKS_CACHE_TTL 调，
    # 设 0 即关闭缓存、回到每次直连上游。
    app.TASKS_CACHE_TTL = float(os.environ.get("WB_TASKS_CACHE_TTL") or "20")
    app._tasks_cache = {}
    app._tasks_cache_lock = threading.Lock()
    # ------------------------------------------------------- 任务进度（下拉里的 13/18）
    # 任务状态没有批量接口，只能按账号问上游（每账号一次，约 1~1.5 秒）。面板的账号
    # 下拉要给每个账号标「已完成 N/M」，一百多个账号逐个现问显然不行，而且任务一天
    # 只变一次：这里按 uid 缓存进度，TTL 默认 6 小时，面板首屏只读缓存、缺的那部分
    # 由前端分批来补（GET /tasks/progress），每批最多 6 个账号、后端 3 并发。
    app.TASK_PROGRESS_TTL = float(os.environ.get("WB_TASK_PROGRESS_TTL") or "21600")
    app.TASK_PROGRESS_BATCH = 6
    app._tasks_progress_cache = {}
    app._tasks_progress_lock = threading.Lock()
    # ---- 进度落盘 ----
    # 只放内存的话，蓝绿发布会把一百多个账号的进度清零，下一次开面板又要逐个问
    # 上游。这里存成 `usage/task-progress.json`（发布用的 rsync 已排除 usage/），
    # 原子写 + 版本号；文件坏了、版本不符、条目过期都当作没有，重新问上游即可。
    app.TASK_PROGRESS_FILE = "task-progress.json"
    app.TASK_PROGRESS_VERSION = 1
    app._tasks_progress_loaded = False
    app._tasks_progress_last_payload = None
    # ---- 进度落盘 ----
    # 只放内存的话，蓝绿发布会把一百多个账号的进度清零，下一次开面板又要逐个问
    # 上游。这里存成 `usage/task-progress.json`（发布用的 rsync 已排除 usage/），
    # 原子写 + 版本号；文件坏了、版本不符、条目过期都当作没有，重新问上游即可。
    app.TASK_PROGRESS_FILE = "task-progress.json"
    app.TASK_PROGRESS_VERSION = 1
    app._tasks_progress_loaded = False
    app._tasks_progress_last_payload = None
    app.PROXY_DISCOVER_HOST = os.environ.get("WB_PROXY_DISCOVER_HOST") or "cli-proxy-mihomo"
    app.SUBBRIDGE_HOST = os.environ.get("WB_SUBBRIDGE_HOST") or os.environ.get(
        "WB_SUBBRIDGE_LISTEN") or "172.17.0.1"
    app._SUBBRIDGE_SLOT_PORT_RE = re.compile(
        r"^http://(?:%s|127\.0\.0\.1):(\d+)(?:/)?$"
        % re.escape(app.SUBBRIDGE_HOST))
    app.SUBBRIDGE_PORT_START = int(os.environ.get("WB_SUBBRIDGE_PORT_START") or "17901")
    app.SUBBRIDGE_PORT_COUNT = int(os.environ.get("WB_SUBBRIDGE_PORT_COUNT") or "64")
    app.SUBBRIDGE_PORT_RANGE = range(app.SUBBRIDGE_PORT_START,
                                 app.SUBBRIDGE_PORT_START + app.SUBBRIDGE_PORT_COUNT)
    app._byacct_cache = {"at": 0.0, "data": None}
    app._byacct_lock = threading.Lock()


def _pool_views_ready():
    """Whether both dispatch views are bound to the current POOL."""
    return (app.TEXTS is not None and app.MEDIAS is not None
            and getattr(app.TEXTS, "pool", None) is app.POOL
            and getattr(app.MEDIAS, "pool", None) is app.POOL)


def _ensure_pools():
    """Return the dispatch views, rebinding them if POOL was replaced.

    Production binds once after loading. Tests and embedders assign the
    module-level POOL directly; without this check they would keep using a
    stale pool from an earlier test.
    """
    if app.POOL is None:
        return None, None
    if not app._pool_views_ready():
        return app._bind_pools()
    return app.TEXTS, app.MEDIAS


def _bind_pools():
    """Bind text/media dispatch views to the loaded account pool."""
    if app.POOL is None:
        app.TEXTS = None
        app.MEDIAS = None
    else:
        app.TEXTS = wb_pool_text.TextPool(app.POOL, log=app.log)
        app.MEDIAS = wb_pool_media.MediaPool(app.POOL, log=app.log)
    app._install_web_gateway()
    return app.TEXTS, app.MEDIAS


def _install_web_gateway():
    """把账号池交给 web 网关。

    子包不 import wb_proxy（会循环，且 ``POOL`` 在 main 里才赋值），
    所以注入是唯一方向；POOL 被替换时这里会重新构造一个 registry。
    """
    try:
        import wb_webgateway

        wb_webgateway.install(wb_webgateway.build_registry(
            pool=app.POOL, accounts_dir=app.ACCOUNTS_DIR, log=app.log))
    except Exception as exc:
        try:
            app.log("web gateway init failed: %s" % exc, level="WARN", tag="webgateway")
        except Exception:
            pass


def _pool_representative(realm=None, scope=None):
    """``representative_account`` for code that already owns a pool view."""
    return app.representative_account(realm=realm, scope=scope)


def pinned_ref():
    return getattr(app._PINNED, "ref", None)


def pinned_account():
    return getattr(app._PINNED, "account", None)


def _credits_sweep_gap_seconds():
    """账号间隔的 (lo, hi)，单位秒。默认 (0.8, 1.2)，可用环境变量覆盖。"""
    raw_gap = (os.environ.get("WB_CREDITS_SWEEP_GAP_MS") or "").strip()
    if raw_gap:
        try:
            if "-" in raw_gap:
                lo_s, hi_s = raw_gap.split("-", 1)
                lo, hi = float(lo_s), float(hi_s)
            else:
                lo = hi = float(raw_gap)
            if hi < lo:
                lo, hi = hi, lo
            return max(0.0, lo) / 1000.0, max(0.0, hi) / 1000.0
        except (TypeError, ValueError):
            pass          # 环境变量写坏了就回默认，不因为一个配置让功能不可用
    return 0.8, 1.2


def _credits_sweep_begin():
    """抢一次全量刷：拿到返回 True，已有一次在跑返回 False（CAS）。"""
    with app._CREDITS_SWEEP_GUARD:
        if app._CREDITS_SWEEP_RUNNING:
            return False
        app._CREDITS_SWEEP_RUNNING = True
        return True


def _credits_sweep_end():
    with app._CREDITS_SWEEP_GUARD:
        app._CREDITS_SWEEP_RUNNING = False


def _credits_sweep(targets, paced=True):
    """按设置的间隔启动积分查询，多进程模式下允许不同账号重叠等待。

    targets 里的 None（uid 查不到）跳过；单个账号取数**抛异常**也只记下来，
    不中断整轮（池里一个坏凭证不该让其余账号全部刷不到）。
    paced=False（单账号）时一步不停，保持改造前的即时反应。
    """
    lo, hi = app._credits_sweep_gap_seconds() if paced else (0.0, 0.0)
    import wb_workers

    def pause():
        if hi > 0:
            time.sleep(lo if hi <= lo else random.uniform(lo, hi))

    def fetch(account):
        try:
            res = account.fetch_credits()
        except Exception as exc:
            # 单个账号炸掉只记下来，不中断整轮——否则池里一个坏凭证会让其余账号
            # 全部刷不到（WBAPI 的同位逻辑也是记完就 continue）。
            app.log("credits sweep: %s failed: %s" % (account.uid[:8], exc))
            res = {"ok": False, "error": str(exc)}
        return {"uid": account.uid, "ok": res.get("ok", False),
                "credits": account.credits, "error": res.get("error", "")}

    return wb_workers.paced_map(fetch, [a for a in targets if a is not None], pause)



def realm_state_file():
    """Path of the persisted realm switch.

    Computed on every access rather than cached in a module constant: the
    constant was built from the default ACCOUNTS_DIR at import time, so a
    later --accounts-dir (or a Docker volume pointing somewhere else) still
    read and wrote the realm switch next to the script - the panel then
    reported an exit that did not match the configured account store.
    """
    return os.path.join(app.ACCOUNTS_DIR, "active_realm.json")


def _realm_selectable(realm):
    """这个出口现在能不能被选中。

    intl/cn 永远可用；codearts 只有配置完整时才可用，避免持久化了一个已经
    被删掉/关闭的出口，进程起来后所有未绑定 Key 都打到 503。
    """
    if realm in ("intl", "cn"):
        return True
    if realm == "codearts":
        try:
            return wb_settings.codearts_configured(app.ACCOUNTS_DIR)
        except Exception:
            return False
    if realm == "raccoon":
        try:
            return wb_settings.raccoon_configured(app.ACCOUNTS_DIR)
        except Exception:
            return False
    return False


def realm_options():
    """看板/`/realm` 的出口选项。CodeArts/Raccoon 未配置时不出现在列表里。"""
    options = ["intl", "cn"]
    if app._realm_selectable("codearts"):
        options.append("codearts")
    if app._realm_selectable("raccoon"):
        options.append("raccoon")
    return options


def reconcile_codearts_realm():
    """CodeArts 被关闭/删配置后，把默认出口从 codearts 收敛回 intl。

    返回 True 表示真的发生了收敛；调用方（设置保存）据此给看板带一条 warning。
    """
    if app.CURRENT_REALM == "codearts" and not app._realm_selectable("codearts"):
        app.save_persisted_realm("intl")
        app.log("codearts realm disabled; default exit reset to intl")
        return True
    return False


def reconcile_raccoon_realm():
    """Raccoon 被关闭后，把默认出口从 raccoon 收敛回 intl。"""
    if app.CURRENT_REALM == "raccoon" and not app._realm_selectable("raccoon"):
        app.save_persisted_realm("intl")
        app.log("raccoon realm disabled; default exit reset to intl")
        return True
    return False


def load_persisted_realm():
    path = app.realm_state_file()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                d = json.load(fh)
                r = d.get("realm")
                if r in ("intl", "cn", "codearts", "raccoon"):
                    if r in ("codearts", "raccoon") and not app._realm_selectable(r):
                        app.log("persisted realm '%s' is not configured; "
                            "falling back to intl" % r)
                        return app.CURRENT_REALM
                    app.CURRENT_REALM = r
                    return app.CURRENT_REALM
        except Exception as e:
            app.log("could not load active realm: %s" % e)
    return app.CURRENT_REALM


def save_persisted_realm(realm):
    if realm in ("intl", "cn", "codearts", "raccoon"):
        if realm in ("codearts", "raccoon") and not app._realm_selectable(realm):
            return app.CURRENT_REALM
        app.CURRENT_REALM = realm
        try:
            os.makedirs(app.ACCOUNTS_DIR, exist_ok=True)
            with open(app.realm_state_file(), "w", encoding="utf-8") as fh:
                json.dump({"realm": realm, "updated_at": time.time(),
                           "updated_iso": wb_time.iso_seconds(time.time())}, fh, indent=2)
            app.log("persisted active realm '%s' to disk" % realm)
        except Exception as exc:
            app.log("failed to persist active realm: %s" % exc)
    return app.CURRENT_REALM


def import_desktop_accounts(realm=None):
    imported = []
    for p, r in wb_accounts.desktop_credential_candidates():
        if realm and r != realm:
            continue
        try:
            account = app.POOL.import_desktop_credential(path=p, realm=r)
            imported.append(account)
            app.log("imported %s (%s) from %s" % (account.uid[:8], account.realm, os.path.basename(p)))
        except Exception as exc:
            app.log("skip %s: %s" % (os.path.basename(p), exc))
    return imported


def desktop_credential_scan():
    """Read-only scan of the desktop client credentials on this machine."""
    return wb_accounts.scan_desktop_credentials()


def account_views(realm=None):
    """List view of every account, including a live readiness flag."""
    if not app.POOL:
        return []
    rows = app.POOL.list_public(realm=realm)
    control = getattr(app, "_HYBRID_CONTROL", None)
    if control and rows:
        guards = wb_settings.credit_guard_config(app.ACCOUNTS_DIR)
        if any(g and (g["new_session"] or g["precheck"] or g["stale_hours"])
               for g in guards.values()):
            # The Go parent owns the reservations. Read them once per view,
            # after releasing the account pool lock. Never block panel access
            # when the worker is restarting.
            try:
                snapshot = control._admin("/credit-guard", .35).get("accounts", {})
            except (OSError, ValueError, http.client.HTTPException):
                snapshot = {}
            for row in rows:
                state = snapshot.get(row.get("uid")) if isinstance(snapshot, dict) else None
                if isinstance(state, dict) and state.get("state") in (
                        "normal", "existing_only", "blocked", "stale"):
                    row["creditGuardState"] = state["state"]
                    row["creditHeld"] = state.get("held", 0)
    for row in rows:
        row["poolScope"] = wb_pool_scope.normalize_scope(
            row.get("poolScope"))
    return rows


def _finite_number(value):
    """True for a float that is neither NaN nor +/-inf.

    Deliberately avoids `math`: the portable runtime ships the compiled
    `math` module, and the release-asset test maps every imported stdlib
    name to a `Lib/*.py` file, which `math` does not have.
    """
    return value == value and value not in (float("inf"), float("-inf"))


def credit_balance_summary(realm=None, allowed_accounts=None):
    """Aggregate cached credit snapshots without account-identifying fields.

    This intentionally never calls fetch_credits(): a balance widget may poll
    this route frequently, and each upstream refresh would spend time and risk
    needless upstream traffic. Unknown snapshots stay unknown instead of being
    reported as a zero balance.
    """
    if realm == "codearts":
        accounts = []
        if wb_codearts.configured(app.ACCOUNTS_DIR):
            pool = wb_codearts.pool_for(app.ACCOUNTS_DIR, trigger_auto=False)
            accounts = [account for account in pool.accounts if not account.disabled]
    elif realm == "raccoon":
        accounts = []
        if wb_raccoon.configured(app.ACCOUNTS_DIR):
            pool = wb_raccoon.pool_for(app.ACCOUNTS_DIR, trigger_auto=False)
            accounts = [account for account in pool.accounts if not account.disabled]
    else:
        accounts = [
            account for account in (app.POOL.accounts if app.POOL else [])
            if account.enabled and (
                not realm or realm == "all" or account.realm == realm
            )
        ]
    if allowed_accounts is not None:
        accounts = [account for account in accounts if account.uid in allowed_accounts]
    total = 0.0
    known = 0
    updated = []
    for account in accounts:
        if realm == "codearts":
            info = account.info or {}
            credits = ((info.get("credits") or {}).get("total") or {})
            updated_at = info.get("fetched_at")
        elif realm == "raccoon":
            raw_c = account.auth.get("credit")
            credits = {"remain": raw_c} if raw_c is not None else {}
            updated_at = account.auth.get("updated_at")
        else:
            credits = account.credits if isinstance(account.credits, dict) else {}
            updated_at = credits.get("updated_at")
        try:
            remain = float(credits.get("remain"))
        except (TypeError, ValueError):
            continue
        if not app._finite_number(remain) or remain < 0:
            continue
        total += remain
        known += 1
        try:
            stamp = float(updated_at)
        except (TypeError, ValueError):
            continue
        if app._finite_number(stamp):
            updated.append(stamp)
    return {
        "balance": round(total, 2) if known else None,
        "unit": "credit",
        "realm": realm or app.CURRENT_REALM,
        "accounts_enabled": len(accounts),
        "accounts_with_credit_data": known,
        "updated_at": max(updated) if updated else None,
    }


def _parse_stamp_epoch(text):
    """'2026-10-10 00:42:45' -> epoch；认不出来返回 None。"""
    if not text:
        return None
    try:
        return wb_time.mktime(time.strptime(str(text)[:19], "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return None


def _grant_status(pkg, now):
    """一个积分包现在的状态；判定顺序是「过期 > 用完 > 在扣减 > 可用」。"""
    try:
        remain = float(pkg.get("remain") or 0)
    except (TypeError, ValueError):
        remain = 0.0
    expired = bool(pkg.get("is_expired"))
    expire_at = app._parse_stamp_epoch(pkg.get("expire_time"))
    if expire_at is not None and expire_at <= now:
        expired = True
    if expired:
        return app.GRANT_STATUS_EXPIRED
    if remain <= 0:
        return app.GRANT_STATUS_USED_UP
    return app.GRANT_STATUS_ACTIVE if pkg.get("in_usage") else app.GRANT_STATUS_AVAILABLE


def _grant_actions():
    """uid -> [{at, ts, task, ok}]（按时间升序），只含签到与每日活跃的真实尝试。

    历史文件是磁盘上的东西：读取一律先过 wb_activity.project()，多出来的键
    （别的写入方、手工编辑、被塞进来的凭证）不会跟着载荷出去；任何读取失败都
    退化成「没有关联动作」，绝不让一次查询挂掉。
    """
    index = {}
    try:
        rows = wb_activity.load()
    except Exception:
        return index
    for raw in rows or []:
        row = wb_activity.project(raw)
        task = row["task"]
        if task not in (wb_activity.TASK_CHECKIN, wb_activity.TASK_DAILY_CHAT):
            continue
        at = wb_activity._parse_ts(row["ts"])
        if at is None:
            continue
        index.setdefault(row["uid"], []).append(
            {"at": at, "ts": row["ts"], "task": task, "ok": bool(row["ok"])})
    for items in index.values():
        items.sort(key=lambda item: item["at"])
    return index


def _grant_action(index, uid, at):
    """发放时刻之前最近的一次本机签到 / 每日活跃尝试；窗口外没有就 None。"""
    if at is None:
        return None
    for item in reversed(index.get(uid) or ()):
        if item["at"] > at + app.GRANT_ACTION_AFTER:
            continue
        if item["at"] < at - app.GRANT_ACTION_BEFORE:
            break
        return {"task": item["task"], "ts": item["ts"], "ok": item["ok"],
                "delta_seconds": int(round(at - item["at"]))}
    return None


def credit_grants(now=None):
    """每个积分包一行（新的在前）＋汇总；只读快照，不发上游请求。"""
    now = time.time() if now is None else now
    actions = app._grant_actions()
    rows = []
    fetched = 0.0
    for account in (app.POOL.accounts if app.POOL else []):
        credits = getattr(account, "credits", None) or {}
        if not isinstance(credits, dict):
            continue  # legacy scalar balance has no grant history
        try:
            fetched = max(fetched, float(credits.get("updated_at") or 0))
        except (TypeError, ValueError):
            pass
        for pkg in credits.get("packages") or []:
            if not isinstance(pkg, dict):
                continue
            def _num(key):
                try:
                    return float(pkg.get(key) or 0)
                except (TypeError, ValueError):
                    return 0.0
            expire_iso = pkg.get("expire_time") or pkg.get("cycle_end_time") or ""
            create_at = app._parse_stamp_epoch(pkg.get("create_time"))
            rows.append({
                "uid": account.uid,
                "nickname": account.nickname or (account.uid or "")[:8],
                "realm": account.realm,
                "name": str(pkg.get("name") or pkg.get("package_code") or "Package"),
                "product": str(pkg.get("sub_product_name") or pkg.get("product_name") or ""),
                "grant_reason": str(pkg.get("grant_reason") or ""),
                "size": _num("size"),
                "remain": _num("remain"),
                "used": _num("used"),
                "unit": str(pkg.get("unit") or "credit"),
                "create_at": create_at,
                "create_iso": str(pkg.get("create_time") or ""),
                "expire_at": app._parse_stamp_epoch(expire_iso),
                "expire_iso": str(expire_iso),
                "no_expiry": bool(pkg.get("no_expiry")),
                "days_left": pkg.get("days_left"),
                "status": app._grant_status(pkg, now),
                "action": app._grant_action(actions, account.uid, create_at),
            })
    # 新的在前；同一秒按账号、包名稳定排序，免得每次刷新顺序都在跳。
    rows.sort(key=lambda r: (-(r["create_at"] or 0), r["nickname"], r["name"]))
    return {
        "ok": True,
        "generated_at": now,
        "generated_iso": wb_time.iso_seconds(now),
        "fetched_at": fetched or None,
        "fetched_iso": (wb_time.iso_seconds(fetched) if fetched else None),
        "rows": rows,
        "summary": {
            "count": len(rows),
            "size": round(sum(r["size"] for r in rows), 2),
            "remain": round(sum(r["remain"] for r in rows), 2),
            "used": round(sum(r["used"] for r in rows), 2),
            "accounts": len(set(r["uid"] for r in rows)),
        },
    }


def invalidate_tasks_cache():
    """任务状态变了就清掉快照，下一次读重新向上游取。"""
    with app._tasks_cache_lock:
        app._tasks_cache.clear()
    with app._tasks_progress_lock:
        app._tasks_progress_cache.clear()
    app.save_task_progress()


def task_progress_counts(tasks):
    """完成数 / 总数。claimed、completed、进度达标都算「已达成」。

    与任务表格里的徽章口径一致：已领取与待领奖都是达成，只有进度没跑满的
    才算未完成。
    """
    rows = tasks or []
    done = 0
    for item in rows:
        if item.get("status") in ("claimed", "completed"):
            done += 1
            continue
        try:
            current = float(item.get("current") or 0)
            target = float(item.get("target") or 0)
        except (TypeError, ValueError):
            continue
        if target > 0 and current >= target:
            done += 1
    return done, len(rows)


def record_task_progress(uid, tasks):
    if not uid:
        return None
    app.load_task_progress()
    rows = tasks or []
    if not rows:
        # 空列表多半是上游查询失败（fetch_growth_tasks 会把异常吞成 []），
        # 不能拿它覆盖已知的好进度，否则下拉会突然从 13/18 变回「—」。
        return None
    done, total = app.task_progress_counts(rows)
    entry = {"done": done, "total": total, "at": time.time()}
    with app._tasks_progress_lock:
        app._tasks_progress_cache[uid] = entry
    return entry


def task_progress_entry(uid):
    """未过期的进度；没缓存或已过期给 None。"""
    if not uid:
        return None
    app.load_task_progress()
    with app._tasks_progress_lock:
        entry = app._tasks_progress_cache.get(uid)
    if not entry:
        return None
    if entry["at"] + app.TASK_PROGRESS_TTL <= time.time():
        return None
    return entry


def task_progress_path():
    return os.path.join(app.USAGE_DIR, app.TASK_PROGRESS_FILE)


def load_task_progress():
    """懒加载落盘缓存。只信版本一致、未过期、结构正确的条目。"""
    if app._tasks_progress_loaded:
        return
    app._tasks_progress_loaded = True
    try:
        with wb_ledger.data_file(app.task_progress_path(), encoding="utf-8-sig") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return
    except Exception:
        # 坏文件不该拖垮网关：当作没有缓存，重新向上游取。
        return
    if not isinstance(raw, dict) or raw.get("version") != app.TASK_PROGRESS_VERSION:
        return
    items = raw.get("items")
    if not isinstance(items, dict):
        return
    now = time.time()
    with app._tasks_progress_lock:
        for uid, item in items.items():
            if not isinstance(item, dict):
                continue
            try:
                done = int(item["done"])
                total = int(item["total"])
                at = float(item["at"])
            except (KeyError, TypeError, ValueError):
                continue
            if total <= 0 or at + app.TASK_PROGRESS_TTL <= now:
                continue
            app._tasks_progress_cache[str(uid)] = {"done": done, "total": total, "at": at}


def save_task_progress():
    """原子落盘；内容没变就不重写。写失败只丢持久化，不影响请求。"""
    now = time.time()
    with app._tasks_progress_lock:
        items = {}
        for uid, item in app._tasks_progress_cache.items():
            if item["total"] <= 0 or item["at"] + app.TASK_PROGRESS_TTL <= now:
                continue
            items[uid] = {"done": item["done"], "total": item["total"],
                          "at": item["at"]}
    payload = json.dumps({"version": app.TASK_PROGRESS_VERSION, "saved_at": int(now),
                          "items": items}, ensure_ascii=False, sort_keys=True)
    if payload == app._tasks_progress_last_payload:
        return True
    path = app.task_progress_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with wb_ledger.rewrite(path, tmp) as fh:
            fh.write(payload)
        app._tasks_progress_last_payload = payload
        return True
    except Exception:
        return False


def growth_snapshot(account):
    """成长任务 + 汇总；TTL 内直接复用上一份快照，过期或没缓存才请求上游。

    两条查询互不依赖（汇总那边自己还要问三个接口），所以并发发出：冷启动时这块
    从"两条串起来等"变成一个来回，实测约 2 秒降到 1.5 秒以内。
    """
    if app.TASKS_CACHE_TTL <= 0:
        from wb_tasks import fetch_growth_tasks, fetch_growth_summary
        return app._both(fetch_growth_tasks, fetch_growth_summary, account)
    now = time.time()
    with app._tasks_cache_lock:
        hit = app._tasks_cache.get(account.uid)
        if hit and hit[0] > now:
            return hit[1]
    from wb_tasks import fetch_growth_tasks, fetch_growth_summary
    data = app._both(fetch_growth_tasks, fetch_growth_summary, account)
    with app._tasks_cache_lock:
        app._tasks_cache[account.uid] = (time.time() + app.TASKS_CACHE_TTL, data)
    return data


def credits_remain_of(account):
    """账号缓存的剩余积分；没有这份数据就返回 None（不是 0）。"""
    credits = getattr(account, "credits", None)
    if not isinstance(credits, dict):
        return None
    try:
        return float(credits.get("remain"))
    except (TypeError, ValueError):
        return None


def checkin_today_of(account):
    """今天有没有完成每日签到（国内版 Buddy 加油站 100 积分 / 国际版 25~200 积分）。

    两个来源，按**时间先后**取结论，不能只认其中一个：

    - `credits.checkin`：额度刷新时顺手问上游 `checkin-activity-status` 的快照，
      采集时刻记在同一份 `credits` 的 `updated_iso` 上；
    - `lastCheckin`：本机每次真签成 / 上游答「今天已签到」时写下的确认时刻。

    坑就在这里（2026-11-11 实测）：快照是当天 00:44 采的，那时当然还没签到；
    09:00 定时器签成、21:12 用户又点一次拿到「今天已签到」写下 lastCheckin。
    旧实现只要快照里存在 `today_checked_in` 就直接采信，于是徽章一直显示「未签」
    ——明明上游已经签了。

    规则：谁的时刻更晚信谁。快照不是今天的（或没有时刻）一律当过期，不采信它
    的「已签」，免得把昨天的 true 当成今天的。企业号 / 静态 Key 没有个人成长
    体系，返回 None 让面板显示「—」，不要显示成"未签到"。
    """
    try:
        if account.uses_enterprise_billing():
            return {"checkin_today": None, "checkin_credit": 0}
    except Exception:
        pass
    today = time.strftime("%Y-%m-%d")
    credits = getattr(account, "credits", None)
    snapshot = credits.get("checkin") if isinstance(credits, dict) else None
    snapshot_at = ""
    if isinstance(credits, dict):
        snapshot_at = str(credits.get("updated_iso") or "")
        if not snapshot_at:
            try:
                snapshot_at = time.strftime("%Y-%m-%d %H:%M:%S",
                                            time.localtime(float(credits.get("updated_at"))))
            except (TypeError, ValueError):
                snapshot_at = ""
    local_at = str(getattr(account, "last_checkin", "") or "")

    # 没有时刻的老快照按"当场采的"处理（历史数据），否则那些账号会整片掉成「—」
    snapshot_today = ((snapshot_at.startswith(today) or not snapshot_at)
                      and isinstance(snapshot, dict)
                      and "today_checked_in" in snapshot)
    local_today = local_at.startswith(today)

    if not snapshot_today and not local_today:
        return {"checkin_today": None, "checkin_credit": 100}

    checked = None
    if snapshot_today:
        checked = bool(snapshot.get("today_checked_in"))
    # 本机记录更晚（当天签到发生在快照采集之后）→ 以本机为准
    if local_today and (checked is None or local_at > snapshot_at):
        checked = True

    credit = snapshot.get("today_credit") if snapshot_today else None
    try:
        credit = int(credit)
    except (TypeError, ValueError):
        credit = 100
    return {"checkin_today": checked, "checkin_credit": credit}


def _both(tasks_fn, summary_fn, account):
    """并发跑两条上游查询；任一条抛错就照旧往外抛（不写进快照）。"""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks_future = pool.submit(tasks_fn, account)
        summary_future = pool.submit(summary_fn, account)
        return tasks_future.result(), summary_future.result()


def _proxy_port_range():
    raw = os.environ.get("WB_PROXY_DISCOVER_PORTS") or "17901-17910"
    if "-" in raw:
        lo, _, hi = raw.partition("-")
        if lo.strip().isdigit() and hi.strip().isdigit():
            return range(int(lo), int(hi) + 1)
    if raw.strip().isdigit():
        return [int(raw)]
    return range(17901, 17911)


def probe_proxy_exit(proxy_url, timeout=12):
    """Return (exit_ip, error) for one proxy URL."""
    try:
        opener = wb_accounts.opener_for_proxy(proxy_url)
        if opener is None:
            return "", "empty proxy url"
        req = urllib.request.Request("https://api.ipify.org", method="GET")
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace").strip(), ""
    except Exception as exc:
        return "", str(exc)[:160]


def egress_exit(proxy_url):
    """代理串的出口标识（host:port），日志与用量行共用；不打用户名密码。"""
    raw = str(proxy_url or "").strip()
    if not raw:
        return "direct"
    try:
        info = wb_upstream_pool._split_proxy(raw)
        if info and info.get("host"):
            return "%s:%s" % (info["host"], info.get("port") or "")
        parts = urllib.parse.urlsplit(raw if "://" in raw else "http://" + raw)
        return parts.netloc.rpartition("@")[2] or raw
    except Exception:
        return raw.rpartition("@")[2]


def probe_proxy_intel(proxy_url, timeout=12):
    """Probe one proxy: its exit IP, and where and what that exit is.

    Both steps live here so the discovery list, the per-slot test and the stored
    slot all describe an exit the same way. `latency_ms` covers the proxy probe
    only - the lookup goes out directly and would otherwise inflate it.
    """
    started = time.time()
    exit_ip, error = app.probe_proxy_exit(proxy_url, timeout=timeout)
    latency_ms = int((time.time() - started) * 1000)
    intel = wb_ipintel.lookup(exit_ip) if exit_ip else wb_ipintel.empty()
    # Two steps, two outcomes. `ok` covers the proxy probe only: the lookup is a
    # separate third-party call that fails on its own (blocked, timeout, 429, a
    # reply without a status). Callers that already know an exit need to tell
    # "the lookup did not answer" from "the lookup answered with nothing", or a
    # blip at the geo service would erase what the last good probe learned.
    intel_ok = any(str(intel.get(field) or "").strip() for field in wb_ipintel.FIELDS)
    return {
        "ok": not error,
        "exit_ip": exit_ip,
        "latency_ms": latency_ms,
        "error": error,
        "intel_ok": intel_ok,
        "country": intel["country"],
        "country_code": intel["country_code"],
        "ip_type": intel["ip_type"],
        "isp": intel["isp"],
        "asn": intel["asn"],
    }


def discover_proxy_slots():
    """Probe the configured mihomo host/ports and report reachable exits."""
    out = []
    for port in app._proxy_port_range():
        url = "http://%s:%d" % (app.PROXY_DISCOVER_HOST, port)
        probe = app.probe_proxy_intel(url)
        probe["url"] = url
        probe["reachable"] = probe["ok"]
        out.append(probe)
    return out


def slot_label(entry):
    """What to call a slot: the operator's name, else its exit, else its id."""
    name = str((entry or {}).get("name") or "").strip()
    if name:
        return name
    auto = wb_ipintel.slot_name(entry.get("country"), entry.get("ip_type"))
    return auto or str((entry or {}).get("id") or "")


def proxy_slots_view():
    """Proxy slots plus how many enabled accounts are bound to each."""
    counts = {}
    if app.POOL:
        for account in app.POOL.accounts:
            slot_id = account.proxy_slot
            if slot_id and account.enabled:
                counts[slot_id] = counts.get(slot_id, 0) + 1
    try:
        for account in wb_codearts.pool_for(app.ACCOUNTS_DIR).accounts:
            slot_id = account.proxy_slot
            if slot_id and not account.disabled:
                counts[slot_id] = counts.get(slot_id, 0) + 1
    except Exception:
        # CodeArts is optional; a broken account file must not take down the
        # WorkBuddy proxy-slot panel.
        pass
    out = []
    for entry in wb_settings.proxy_slots(app.ACCOUNTS_DIR):
        item = dict(entry)
        item["bound"] = counts.get(entry["id"], 0)
        item["label"] = app.slot_label(entry)
        out.append(item)
    return out


def _is_subbridge_slot(entry):
    """Whether a slot is managed by the subscription bridge port pool."""
    match = app._SUBBRIDGE_SLOT_PORT_RE.match(str((entry or {}).get("url") or ""))
    if not match:
        return False
    try:
        return int(match.group(1)) in app.SUBBRIDGE_PORT_RANGE
    except ValueError:
        return False


def reconcile_subbridge_slots(current, probes, probed_at=None):
    """Replace bridge-managed slots while preserving manual slots and slot ids."""
    now = int(probed_at if probed_at is not None else time.time())
    existing = {}
    manual = []
    for raw in current or []:
        if not isinstance(raw, dict):
            continue
        entry = dict(raw)
        if app._is_subbridge_slot(entry):
            url = str(entry.get("url") or "")
            if url:
                existing[url] = entry
        else:
            manual.append(entry)

    managed = []
    seen = set()
    for probe in probes or []:
        if not isinstance(probe, dict):
            continue
        url = str(probe.get("url") or "").strip()
        if not url or url in seen or not app._is_subbridge_slot({"url": url}):
            continue
        seen.add(url)
        entry = dict(existing.get(url) or {"id": "", "url": url})
        name = str(probe.get("name") or "").strip()
        if name:
            entry["name"] = name
        entry["enabled"] = bool(probe.get("ok"))
        entry["ip"] = str(probe.get("exit_ip") or "").strip()
        entry["probed_at"] = now
        for field in ("country", "country_code", "ip_type", "isp", "asn"):
            value = str(probe.get(field) or "").strip()
            if value:
                entry[field] = value
        managed.append(wb_settings._clean_slot_entry(entry) or entry)
    return manual + managed


def probe_subbridge_listeners(listeners, rounds=3, workers=8):
    """Probe newly rendered listener ports concurrently, retaining failures."""
    from concurrent.futures import ThreadPoolExecutor

    targets = []
    for item in listeners or []:
        try:
            port = int(item.get("port"))
        except (TypeError, ValueError):
            continue
        targets.append({
            "port": port,
            "url": "http://%s:%d" % (app.SUBBRIDGE_HOST, port),
            "name": str(item.get("proxy") or item.get("name") or "").strip(),
            "ok": False,
            "exit_ip": "",
            "error": "not probed",
        })

    def probe(target):
        exit_ip, error = app.probe_proxy_exit(target["url"], timeout=7)
        return {
            "port": target["port"],
            "url": target["url"],
            "name": target["name"],
            "ok": bool(exit_ip),
            "exit_ip": exit_ip,
            "error": error,
        }

    for attempt in range(max(1, int(rounds))):
        pending = [index for index, target in enumerate(targets)
                   if not target.get("ok")]
        if not pending:
            break
        with ThreadPoolExecutor(max_workers=min(max(1, int(workers)),
                                                len(pending))) as pool:
            results = list(pool.map(lambda index: (index, probe(targets[index])),
                                    pending))
        for index, result in results:
            targets[index] = result
        if attempt + 1 < max(1, int(rounds)) and any(
                not target.get("ok") for target in targets):
            time.sleep(3)
    return targets
