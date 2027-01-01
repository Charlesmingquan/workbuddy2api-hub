"""wb_scheduler.py —— 后台定时调度器 (Scheduler)

负责常驻后台自动执行：
1. Token 保活 (Keepalive)：定期检查 Token 剩余寿命，低于提前量自动调用 Refresh Token
   （提前量默认 48 小时，可用 WB_KEEPALIVE_LEAD_HOURS 调整）。
2. 每日签到 (Daily Checkin)：每日定时为所有国内版账号自动签到领积分。
3. 对话活跃上报 (Activity Report)：每日定时为国内版账号上报轻量会话事件，点亮连登与热力墙。
4. 猫猫旅行与日常结算 (Cat Travel & Welfare)：自动派出猫猫旅行或领取归来奖励。
5. 状态持久化与看板展示：暴露状态、执行记录、支持手动立即触发与开关切换。
"""
import os
import threading
import time
import random
import wb_accounts
import wb_tasks
import wb_quota_scan
import wb_settings
import wb_time
import wb_usage_io
import wb_identity
from wb_tasks import do_cat_travel

#: 网页活跃时段到期后还能补多久（分钟）。两个时段相隔 12 小时，所以 12 小时既覆盖
#: 「巡检被占住 / 进程重启 / 漏了一次 tick」，又不会把昨天没跑的时段补到今天。
DAILY_CHAT_SLOT_GRACE_MINUTES = 720
#: 批次截止的余量（秒）：每个账号有自己的预算，批次再给一份等待/收尾的余量。
DAILY_CHAT_BATCH_SLACK = 60
#: 被放弃的工作线程最多留这么多条。它们通常几十秒内自己结束（每一轮的网络调用
#: 都有 20~30 秒超时），留上限是为了「上游一直滴数据 / DNS 卡住」这种病态情况：
#: 到了上限就不再开新的工作线程，宁可这一轮跳过账号，也不让线程无限堆。
DAILY_CHAT_ABANDONED_MAX = 8
#: 国内版签到 / 猫猫旅行的随机时段最多晚多久还能补跑（分钟）。时段落在
#: 08:00–10:00，180 分钟足以覆盖「巡检被占住 / 进程在窗口内重启」，又不会把上午
#: 的时段挪到下午才跑。
CN_REWARDS_GRACE_MINUTES = 180


def _slot_offset_minutes(value):
    """把 "HH:MM" 折成当天第几分钟；非法值返回 None。"""
    try:
        hour, minute = [int(part) for part in str(value or "").split(":")]
    except (TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _proxy_module():
    """返回**正在运行的那一份** wb_proxy。

    网关以 `python[w] wb_proxy.py` 启动时，主模块名为 `__main__`；模块里裸写
    `import wb_proxy` 会再加载一份副本，副本的 LOG_STORE 是 None、区域暂停状态
    也是另一份。调度器写的每条日志都会掉进黑洞，巡检看到的 `hold` 恒为 0。
    """
    import sys
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "add_log_entry") and hasattr(main, "LOG_BUFFER"):
        return main
    cached = sys.modules.get("wb_proxy")
    if cached is not None:
        return cached
    import wb_proxy as module
    return module
# Token 保活的提前量：距离到期多久就该续。
#
# 这个值必须大于巡检间隔，否则到期时刻落在两次巡检之间时，只能等到过期之后
# 才发现（保活变成「过期后补救」）。巡检默认每天 22:00 一次（keepalive_hours
# 只有 [22]），间隔 24 小时；旧代码写死 7200 秒（2 小时），于是只有到期时刻
# 恰好落在 20:00~22:00 的账号能提前续上，其余 ~92% 的到期时刻都要先在过期
# 状态下待 0~24 小时，期间所有上游请求都是 401。
KEEPALIVE_LEAD_DEFAULT_HOURS = 48.0
KEEPALIVE_LEAD_MIN_HOURS = 1.0
KEEPALIVE_LEAD_MAX_HOURS = 24.0 * 30


def keepalive_lead_seconds():
    """返回 Token 保活提前量（秒）。非法或越界的 WB_KEEPALIVE_LEAD_HOURS 回落默认值。"""
    raw = os.environ.get("WB_KEEPALIVE_LEAD_HOURS")
    if raw is None or not str(raw).strip():
        return KEEPALIVE_LEAD_DEFAULT_HOURS * 3600
    try:
        hours = float(str(raw).strip())
    except (TypeError, ValueError):
        return KEEPALIVE_LEAD_DEFAULT_HOURS * 3600
    if not (KEEPALIVE_LEAD_MIN_HOURS <= hours <= KEEPALIVE_LEAD_MAX_HOURS):
        return KEEPALIVE_LEAD_DEFAULT_HOURS * 3600
    return hours * 3600


def keepalive_due(expires_at, now=None, lead=None, confirmed_401=False):
    """Token 是否该续期。

    confirmed_401 为 True 表示上游已明确回 401，即便 JWT 的 exp 尚未到
    期也必须立刻刷新（不再误判为 AT 仍有效）。
    expires_at <= 0 表示拿不到到期时间（opaque token，或上游回执里没有
    expiresAt），此时无法判断剩余寿命，按「该续」处理 —— 这正是保活的意义。
    旧代码写成 `if exp and ...`，这类账号因此永远不会被续期。
    """
    if confirmed_401:
        return True
    if lead is None:
        lead = keepalive_lead_seconds()
    if now is None:
        now = time.time()
    try:
        exp = float(expires_at or 0)
    except (TypeError, ValueError):
        exp = 0.0
    if exp <= 0:
        return True
    return (exp - now) < lead


def keepalive_due_for_account(account, now=None, confirmed_401=None):
    """Per-account keepalive policy.

    CN desktop accounts (both Windows 5.13.x and Linux 5.11.8 follow the
    same official scheduleRefreshSession cadence) rotate after 24h since issue,
    or when the access token is within 24h of expiry. Other accounts keep the
    existing expiry-lead policy.
    """
    if confirmed_401 is None:
        confirmed_401 = bool(getattr(account, "auth_failed_401", False))
    if now is None:
        now = time.time()
    exp = getattr(account, "expires_at", 0) or 0
    accounts_dir = getattr(account, "accounts_dir", "") or ""
    if not accounts_dir:
        path = getattr(account, "path", "") or ""
        if path:
            accounts_dir = os.path.dirname(path)
    is_cn_desktop = (
        getattr(account, "realm", "") == "cn"
        and wb_identity.normalize_product(getattr(account, "product", "")) == wb_identity.PRODUCT_DESKTOP
    )
    if is_cn_desktop:
        if confirmed_401:
            return True
        try:
            exp = float(exp or 0)
        except (TypeError, ValueError):
            exp = 0.0
        if exp <= 0:
            return True
        if exp - now < wb_identity.CN_LINUX_KEEPALIVE_LEAD_HOURS * 3600:
            return True
        iat = wb_accounts.jwt_iat(getattr(account, "access_token", "") or "")
        return bool(iat > 0 and now - iat >= wb_identity.CN_LINUX_KEEPALIVE_IDLE_HOURS * 3600)
    return keepalive_due(exp, now=now, confirmed_401=confirmed_401)


class _SchedulerStopped(Exception):
    """Interrupt a managed task between upstream operations."""


class Scheduler:
    # Legacy callers may build a cycle-only instance without running __init__.
    _managed = False

    def __init__(self, pool):
        self.pool = pool
        # 默认排程对齐 Sliverkiss/workbuddy2api (CST 24小时制)；实际值从
        # settings.json 的 schedule 段读取，缺省 / 非法回落这些默认值。
        self.checkin_hours = [9, 21]
        # 国际版签到独立于国内版随机福利时段：始终按 schedule.checkin 固定整点执行。
        self.intl_checkin_hours = [9, 21]
        self.travel_hours = [9, 21]
        self.codearts_checkin_hours = self.checkin_hours
        self.raccoon_checkin_hours = self.checkin_hours
        self.cn_rewards_tasks = ()
        self.cn_rewards_state = {}
        self.keepalive_hours = [22]      # 每日 22:00 集中 Token 保活检查
        self.cat_hours = [1]             # 每日 01:00 夜猫子专属任务
        # 网页活跃（国际版每日活跃）的独立时段，HH:MM；空 = 当天随机抽两个。
        self.daily_chat_times = []
        # 生效时段是不是「今天随机抽的两个」（面板没填时段时的默认行为）。
        self.daily_chat_random_slots = True
        # 今日已触发的网页活跃时段，防 30 秒轮询重复触发；重启后清空，
        # 账号级 can_daily_chat() 仍会挡住当天已完成的账号。
        self._daily_chat_done = {}
        # 正在跑的网页活跃：uid8 -> {uid, started, budget}。面板要能看见「现在
        # 卡在哪个账号、还剩多少预算」，否则一次卡死只能是黑盒。
        self._daily_chat_live = {}
        # 被放弃的工作线程（卡在网络上、到点不再等它）。它们通常几十秒内自己结束，
        # 但「上游一直滴数据」这种病态情况会拖很久——留个上限，别让线程无限堆。
        self._daily_chat_abandoned = []
        # CodeArts 独立 30 分钟保活巡检：WorkBuddy 的 keepalive_hours 是每天
        # 22:00 一次，对华为 token 来说太稀；这里只刷新快过期的账号。
        self._last_codearts_keepalive = 0.0
        self._last_raccoon_keepalive = 0.0
        self.checkin_jitter_minutes = 0
        self._hour_jitter_map = {}
        # 启动后第一次巡检要补跑当天还没活跃的国际版账号：进程在时段内停过
        # （或调度线程被卡住）时，旧实现只能等下一个时段，最多再等 12 小时。
        self._catchup_pending = True
        # 每日活跃总开关关闭的提示每次关闭只打一条日志，避免每个时段刷屏。
        self._daily_activity_notice = False
        self.all_hours = sorted(list(set(self.checkin_hours + self.travel_hours + self.keepalive_hours + self.cat_hours)))
        self._managed = os.environ.get("WB_GO_PARENT") == "1"
        self._lifecycle = threading.Lock()
        self.enabled = True
        if self._managed and getattr(pool, "dir", ""):
            self.enabled = wb_settings.load(pool.dir).get("scheduler_enabled", True) is True
        self._stop_event = threading.Event()
        self._thread = None
        self._probe_thread = None
        self._scan_thread = None
        self.last_run_time = None
        self.next_run_time = None
        self.logs = []
        # Guards against overlapping runs: trigger_now() spawns a thread per
        # click, and a manual trigger can also land on top of the hourly job.
        self._run_lock = threading.Lock()
        # The daily-activity batch can log from several workers at once.
        self._log_lock = threading.Lock()
        self._reload_schedule()
        self._calc_next_fire()
        # Surface task-level failures (dead endpoints, upstream shape changes)
        # in the same log the panel shows.
        wb_tasks.set_logger(self.log)

    def log(self, msg, tag=None):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        entry = f"[{ts}] {msg}"
        with self._log_lock:
            self.logs.append(entry)
            if len(self.logs) > 60:
                self.logs = self.logs[-60:]
        try:
            proxy = _proxy_module()
            # 任务/打卡/旅行类条目同时进入 tasks 模块日志，方便分类查看
            effective_tag = tag
            if not effective_tag:
                lower = str(msg).lower()
                if any(k in lower for k in ("签到", "打卡", "活跃", "猫猫", "连登", "夜猫", "抽奖", "兑换")):
                    effective_tag = "tasks"
                else:
                    effective_tag = "scheduler"
            proxy.add_log_entry(f"[调度器] {msg}", tag=effective_tag)
        except Exception:
            pass

    def start(self):
        with self._lifecycle:
            if self._thread and self._thread.is_alive():
                if self._managed and self._stop_event.is_set():
                    self._restart = True
                return
            self._restart = False
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, name="scheduler", daemon=True)
            self._thread.start()
        self.log("后台定时调度器已启动")

    def _run(self):
        wb_usage_io.set_thread_name("wb-scheduler")
        while True:
            try:
                self._run_loop()
            except _SchedulerStopped:
                pass
            with self._lifecycle:
                if not self._restart:
                    self._thread = None
                    return
                self._restart = False
                self._stop_event.clear()

    def is_alive(self):
        thread = self._thread
        return bool(thread and thread.is_alive())

    def join(self, timeout=None):
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _pause(self, seconds):
        if not self._managed:
            time.sleep(seconds)
        elif self._stop_event.wait(seconds):
            raise _SchedulerStopped()

    def stop(self):
        with self._lifecycle:
            self._restart = False
            self._stop_event.set()
        self.log("后台定时调度器已暂停")

    def _run_loop(self):
        # 启动后先休眠 10 秒等待主服务就绪，然后执行初次检查
        if self._stop_event.wait(10):
            return
        try:
            if self.enabled:
                self._execute_cycle("启动初次初始化巡检")
        except Exception as exc:
            self.log(f"初次巡检异常: {exc}")
        # 进程停过一段时间的话，重置时刻可能已经过去：启动就补一次窗口探针，
        # 把新一轮窗口的起点尽量抢回来。
        self._run_window_probes()

        while not self._stop_event.is_set():
            if self._managed and not self.enabled:
                self._stop_event.wait(1)
                continue
            self._reload_schedule()
            self._calc_next_fire()
            # CodeArts/小浣熊临时凭证不由 Go 网关的 WorkBuddy 续期循环接管，
            # 托管模式（WB_GO_PARENT=1）下仍须由 Python 调度器独立保活。
            if (self.enabled
                    and time.time() - self._last_codearts_keepalive >= 1800):
                self._last_codearts_keepalive = time.time()
                try:
                    self._run_codearts_keepalive(True)
                except Exception as exc:
                    self.log(f"CodeArts 定时保活异常: {exc}")
            if (self.enabled
                    and time.time() - self._last_raccoon_keepalive >= 3600):
                self._last_raccoon_keepalive = time.time()
                try:
                    self._run_raccoon_keepalive(True)
                except Exception as exc:
                    self.log(f"小浣熊定时保活异常: {exc}")
            # 每 30 秒检查一次当前整点
            now = time.localtime()
            cur_hour = now.tm_hour
            cur_min = now.tm_min
            if self.enabled:
                # 网页活跃的独立时段是分钟级：先于整点检查，避免整点那次
                # sleep(65) 把同一分钟的时段跨过去。
                due_slot = self._due_daily_chat_slot(now)
                if due_slot:
                    reason = f"网页活跃定时命中 ({due_slot})"
                    try:
                        self._execute_cycle(reason, daily_chat_only=True)
                    except Exception as exc:
                        self.log(f"网页活跃排程执行异常: {exc}")
                    if self._stop_event.wait(35):
                        return
                # 到达设定的错峰触发分钟（默认 jitter=0 即整点 0 分）
                day_key = time.strftime("%Y-%m-%d", now)
                target_min = self._hour_trigger_minute(day_key, cur_hour)
                if cur_min == target_min and cur_hour in self.all_hours:
                    reason = (f"整点排程命中 ({cur_hour:02d}:00)" if target_min == 0
                              else f"错峰排程命中 ({cur_hour:02d}:{target_min:02d})")
                    try:
                        self._execute_cycle(reason)
                    except Exception as exc:
                        self.log(f"排程执行异常: {exc}")
                    if self._stop_event.wait(65):
                        return
                try:
                    self._execute_cn_rewards(time.time())
                except Exception as exc:
                    self.log(f"国内版任务随机时段执行异常: {exc}")
            # 模型额度窗口探针：不受 enabled 影响。窗口是按首次请求起算的，
            # 到点没人请求就不会开始新一轮，这件事跟签到/保活开关无关。
            self._run_window_probes()
            # 模型额度定时主动查询：同样不受 enabled 影响——它是「哪些配额线
            # 已经打满」的唯一主动信息源，跟签到/保活不是一回事。
            self._run_quota_scans()
            # 桌面端会话上报与心跳（默认关闭；每轮最多 3 个到期账号，401 自动停机）。
            try:
                self._run_session_heartbeats(time.time())
            except Exception as exc:
                self.log(f"会话心跳巡检异常: {exc}")
            self._stop_event.wait(self._next_wait())

    def _run_session_heartbeats(self, now):
        """对齐官方桌面端 SessionPresenceService 的可选定时心跳（默认关闭）。"""
        if self._stop_event.is_set():
            return 0
        cfg = wb_settings.session_heartbeat_config(self.pool.dir)
        if not cfg.get("enabled"):
            return 0
        cn_only = bool(cfg.get("cn_only", True))
        interval = int(cfg.get("interval_seconds") or 30)
        due = []
        accounts = self.pool.all()
        active_uid = wb_accounts.active_client_uid() if hasattr(wb_accounts, "active_client_uid") else ""
        random.shuffle(accounts)
        try:
            _proxy = _proxy_module()
        except Exception:
            _proxy = None
        for acct in accounts:
            if (not acct.enabled or acct.is_api_key or acct.account_banned
                    or acct.refresh_revoked or acct.heartbeat_stopped
                    or acct.token_expired):
                continue
            if active_uid and acct.uid == active_uid:
                continue
            if _proxy is not None:
                try:
                    if _proxy.session_revocation_hold_remaining(
                            acct.realm, getattr(acct, "proxy", ""), now=now) > 0:
                        continue
                except Exception:
                    pass
            if cn_only and acct.realm != "cn":
                continue
            if wb_identity.cn_linux_client_enabled(
                    self.pool.dir, acct.realm, getattr(acct, "product", "")):
                continue
            if float(getattr(acct, "next_heartbeat_at", 0.0) or 0.0) <= now:
                due.append(acct)
        due = due[:3]
        done = 0
        for idx, acct in enumerate(due):
            if self._stop_event.is_set():
                break
            if idx > 0 and self._stop_event.wait(1):
                break
            res = acct.send_session_heartbeat(probe=False, min_interval=interval)
            done += 1
            if res.get("state") == "revoked":
                self.log(f"会话心跳检测到 {acct.uid[:8]} 已失效（401），已暂停直至重登")
        return done

    def _run_window_probes(self):
        """在独立线程里执行到点的窗口探针。

        一次探针最长可能等上游几十秒，跑在巡检循环里会把整点排程的节奏带偏；
        wb_window_probe 自带防重入锁，重叠启动是无害的。
        """
        # In autonomous mode Go owns model windows and quota state.
        if self._managed or self._stop_event.is_set():
            return
        if self._probe_thread and self._probe_thread.is_alive():
            return
        self._probe_thread = threading.Thread(target=self._probe_worker, daemon=True)
        self._probe_thread.start()

    def _probe_worker(self):
        wb_usage_io.set_thread_name("wb-win-probe")
        try:
            import wb_window_probe
            wb_window_probe.run_due(self.pool, self.log)
        except Exception as exc:
            self.log(f"窗口探针异常: {exc}")

    def _run_quota_scans(self):
        """到点的模型额度主动查询，同样跑在独立线程里。

        一次查询要等上游几十秒，塞进巡检循环会把整点排程的节奏带偏；
        wb_quota_scan 自带防重入锁，重叠启动是无害的。
        """
        if self._managed or self._stop_event.is_set():
            return
        if self._scan_thread and self._scan_thread.is_alive():
            return
        self._scan_thread = threading.Thread(target=self._scan_worker, daemon=True)
        self._scan_thread.start()

    def _scan_worker(self):
        wb_usage_io.set_thread_name("wb-quota-scan")
        try:
            import wb_quota_scan
            wb_quota_scan.run_due(self.pool, self.log)
        except Exception as exc:
            self.log(f"额度查询异常: {exc}")

    def _next_wait(self):
        """下一轮巡检的等待时间：常规 30 秒，有窗口即将到点时提前醒来。

        探针的价值在于「到点立刻发」——晚一个巡检周期，新一轮窗口的起点就
        往后推 30 秒，所以这里按最近的窗口到期时间收敛等待。
        """
        wait = 30.0
        if self._managed:
            return wait
        try:
            import wb_window_probe
            accounts_dir = getattr(self.pool, "dir", "") or ""
            secs = wb_window_probe.seconds_until_due(accounts_dir)
            if secs is not None:
                wait = min(wait, max(1.0, secs))
        except Exception:
            pass
        return wait

    def _due_daily_chat_slot(self, now=None):
        """Retired: WorkBuddy International no longer issues daily-activity rewards."""
        return ""

    def _checkin_delay(self):
        directory = getattr(self.pool, "dir", "") or ""
        if directory:
            try:
                return wb_settings.sample_checkin_delay(directory)
            except Exception:
                pass
        return random.uniform(
            wb_settings.CHECKIN_DELAY_MIN_DEFAULT,
            wb_settings.CHECKIN_DELAY_MAX_DEFAULT,
        )

    def _hour_trigger_minute(self, day_key, hour):
        jitter = int(getattr(self, "checkin_jitter_minutes", 0) or 0)
        if jitter <= 0:
            return 0
        if jitter > wb_settings.CHECKIN_JITTER_MAX:
            jitter = wb_settings.CHECKIN_JITTER_MAX
        for key in list(self._hour_jitter_map):
            if key[0] != day_key:
                self._hour_jitter_map.pop(key, None)
        cache_key = (day_key, int(hour))
        if cache_key not in self._hour_jitter_map:
            self._hour_jitter_map[cache_key] = random.randint(0, jitter)
        return self._hour_jitter_map[cache_key]

    def _reload_schedule(self):
        """Re-read the configurable hours; keep the current grid on failure.

        wb_settings.load() is cached by (path, mtime, size), so calling this
        every loop tick is a stat, not a parse. A changed grid recomputes the
        next fire time immediately, which is what makes an edit take effect
        without restarting the gateway.
        """
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return False
        try:
            hours = wb_settings.schedule_hours(directory)
            random_tasks, random_state = wb_settings.cn_rewards_schedule(directory, time.time())
        except Exception:
            return False
        try:
            # 生效时段 = 面板填的时段；留空时是「今天随机抽的两个、相隔 12 小时」。
            # 随机值当日只抽一次并落盘（见 wb_settings.daily_chat_random_times），
            # 所以这里每 30 秒重读不会让时段漂移。
            times = wb_settings.daily_chat_effective_times(directory)
        except Exception:
            times = list(self.daily_chat_times)
        try:
            self.daily_chat_random_slots = not bool(
                wb_settings.daily_chat_times(directory))
        except Exception:
            pass
        try:
            jitter = wb_settings.checkin_jitter_minutes(directory)
        except Exception:
            jitter = self.checkin_jitter_minutes
        if jitter != self.checkin_jitter_minutes:
            self._hour_jitter_map.clear()
        self.checkin_jitter_minutes = jitter
        checkin = [] if "checkin" in random_tasks else hours["checkin"]
        intl_checkin = hours["checkin"]
        travel = [] if "travel" in random_tasks else hours["travel"]
        changed = (checkin != self.checkin_hours or travel != self.travel_hours
                   or intl_checkin != getattr(self, "intl_checkin_hours", [])
                   or hours["checkin"] != self.codearts_checkin_hours
                   or hours["keepalive"] != self.keepalive_hours
                   or hours["cat"] != self.cat_hours
                   or times != self.daily_chat_times
                   or random_tasks != self.cn_rewards_tasks
                   or random_state != self.cn_rewards_state)
        self.checkin_hours = checkin
        self.intl_checkin_hours = intl_checkin
        self.travel_hours = travel
        self.codearts_checkin_hours = hours["checkin"]
        self.raccoon_checkin_hours = hours["checkin"]
        self.keepalive_hours = hours["keepalive"]
        self.cat_hours = hours["cat"]
        self.daily_chat_times = times
        self.cn_rewards_tasks = random_tasks
        self.cn_rewards_state = random_state
        self.all_hours = sorted(set(checkin + travel + self.codearts_checkin_hours
                                    + self.intl_checkin_hours + self.keepalive_hours
                                    + self.cat_hours))
        if changed:
            self._calc_next_fire()
        return changed

    def _calc_next_fire(self):
        now = time.localtime()
        cur_h = now.tm_hour
        next_h = None
        for h in self.all_hours:
            if h > cur_h or (h == cur_h and now.tm_min == 0 and now.tm_sec < 10):
                next_h = h
                break
        if next_h is not None:
            # 今天
            t_struct = time.struct_time((now.tm_year, now.tm_mon, now.tm_mday, next_h, 0, 0, 0, 0, -1))
        else:
            t_struct = time.struct_time((now.tm_year, now.tm_mon, now.tm_mday + 1,
                                         self.all_hours[0], 0, 0, 0, 0, -1))
        current = time.time()
        candidates = self._cn_rewards_slots(current)
        if candidates:
            slot = min(candidates.values())
            if slot < time.mktime(t_struct):
                beijing = time.gmtime(slot + wb_time.BEIJING_OFFSET)
                self.next_run_time = time.strftime("%Y-%m-%d %H:%M:%S", beijing) + " (UTC+8)"
                return
        self.next_run_time = time.strftime("%Y-%m-%d %H:%M:%S",
                                           time.localtime(time.mktime(t_struct)))

    def _cn_rewards_slots(self, now):
        """Unfinished slots for the current Beijing day, including catch-up."""
        state = self.cn_rewards_state
        target = _slot_offset_minutes(state.get("time"))
        if target is None or state.get("date") != wb_settings.cn_rewards_date(now):
            return {}
        start = wb_settings.cn_rewards_day_start(now)
        slots = {task: start + target * 60 for task in self.cn_rewards_tasks}
        if "travel" in slots and state.get("pending"):
            slots["claim"] = start + 21 * 3600
        done = state.get("done") or ()
        return {task: slot for task, slot in slots.items()
                if task not in done
                and now - slot <= CN_REWARDS_GRACE_MINUTES * 60}

    def _execute_cn_rewards(self, now):
        due = tuple(task for task, slot in self._cn_rewards_slots(now).items()
                    if slot <= now)
        if not due or not self._run_lock.acquire(blocking=False):
            return False
        try:
            state = self.cn_rewards_state
            pending = set(state.get("pending") or ())
            if not self._run_cycle("国内版福利排程", cn_rewards=due, pending=pending):
                return False
            directory = self.pool.dir
            wb_settings.complete_cn_rewards(directory, state["date"], due, pending)
            self.cn_rewards_state = dict(state, done=sorted(set(state.get("done") or ()) | set(due)),
                                         pending=sorted(pending))
            return True
        finally:
            self._run_lock.release()

    def trigger_now(self):
        """手动立即触发一次调度检查。"""
        if self._run_lock.locked():
            return {"ok": False, "msg": "已有巡检正在执行，请稍候再试"}
        threading.Thread(target=self._execute_cycle,
                         args=("手动立即触发", True), daemon=True).start()
        return {"ok": True, "msg": "已触发后台调度执行"}

    def _execute_cycle(self, trigger_reason="周期巡检", force=False,
                       daily_chat_only=False):
        if not self._run_lock.acquire(blocking=False):
            self.log(f"跳过本次巡检 ({trigger_reason})：上一轮仍在执行")
            return
        try:
            self._run_cycle(trigger_reason, force, daily_chat_only)
        except _SchedulerStopped:
            return
        finally:
            self._run_lock.release()

    def _run_cycle(self, trigger_reason="周期巡检", force=False,
                   daily_chat_only=False, *, cn_rewards=(), pending=None):
        self.last_run_time = time.strftime("%Y-%m-%d %H:%M:%S")
        self.log(f"开始执行任务 ({trigger_reason})...")

        refreshed_count = 0
        checkin_count = 0
        report_count = 0
        travel_count = 0
        daily_chat_count = 0
        daily_chat_targets = []
        cycle_hour = time.localtime().tm_hour
        regular = not daily_chat_only and not cn_rewards
        run_checkin = ("checkin" in cn_rewards
                       or (regular and (force or cycle_hour in self.checkin_hours)))
        # 国际版每日签到（默认开启，settings.intl_checkin）：国内版随机福利
        # 时段只影响 checkin_hours，国际版始终按固定签到时段执行。
        run_intl_checkin = (regular and not cn_rewards and self._intl_checkin_on()
                            and (force or cycle_hour in self.intl_checkin_hours))
        run_travel = ("travel" in cn_rewards
                      or (regular and (force or cycle_hour in self.travel_hours)))
        run_claim = "claim" in cn_rewards
        codearts_checkin = regular and (force or cycle_hour in self.codearts_checkin_hours)
        raccoon_checkin = regular and (force or cycle_hour in self.raccoon_checkin_hours)
        run_keepalive = not self._managed and regular and (force or cycle_hour in self.keepalive_hours)
        run_cat = regular and (force or cycle_hour in self.cat_hours)
        if not self.pool:
            self.log("账号池不可用，跳过本次巡检")
            return
        accounts = list(self.pool.accounts)
        if cn_rewards:
            accounts = [acc for acc in accounts if acc.realm == "cn"]
            if run_claim:
                accounts = [acc for acc in accounts if acc.uid in pending]
                if not accounts:
                    return True

        if not accounts and not (
                self._codearts_checkin_pending(codearts_checkin)
                or self._codearts_keepalive_pending(run_keepalive)
                or self._raccoon_checkin_pending(raccoon_checkin)
                or self._raccoon_keepalive_pending(run_keepalive)):
            self.log("暂无可用的活跃账号，跳过本次巡检")
            return
        # 国际版每日活跃奖励已由官方停发，调度器不再自动触发 daily_chat。
        activity_on = False
        catchup = False
        run_daily_chat = False

        accounts = list(accounts)
        now_urg = time.time()
        urgent = [a for a in accounts if getattr(a, "auth_failed_401", False)
                  or (getattr(a, "expires_at", 0) or 0) - now_urg <= 3600]
        normal = [a for a in accounts if a not in urgent]
        random.shuffle(urgent)
        random.shuffle(normal)
        accounts = urgent + normal
        did_prev_upstream = False

        def _pause_if_needed(already_touched):
            if not already_touched and did_prev_upstream:
                # 账号间随机错峰防并发风控（默认 3~8 秒浮动延时，仅在相邻真实上游动作间触发）
                delay = self._checkin_delay()
                if delay > 0:
                    self._pause(delay)
            return True

        for acc in accounts:
            if self._managed:
                if self._stop_event.is_set() or (not force and not self.enabled):
                    return False
                if not acc.task_active():
                    continue
                sync = getattr(acc, "sync_managed_credential", None)
                if sync and not sync():
                    self.log("跳过正在更新或失效的账号凭据")
                    continue
            acct_touched = False
            uid8 = acc.uid[:8] if acc.uid else "?"
            # 上游账号级封禁（403 / code 11140）中的账号一律跳过：无人值守
            # 的巡检/打卡再去「试探」一次，只会让同一台设备上的其他账号连坐。
            # 封禁是持久禁用，只有操作者手动启用才解除。
            if getattr(acc, "account_banned", False):
                self.log(f"跳过封禁账号 [{uid8}]：需在面板手动启用")
                continue
            # 区域级连坐暂停期间（同一窗口内多个账号被限制）整轮都不碰上游。
            try:
                hold = _proxy_module().restriction_hold_remaining(acc.realm)
            except Exception:
                hold = 0.0
            if hold > 0:
                self.log(f"跳过 [{uid8}]：{acc.realm} 区域风控暂停剩余 {int(hold)}s")
                continue
            try:
                rev_hold = _proxy_module().session_revocation_hold_remaining(
                    acc.realm, getattr(acc, "proxy", ""))
            except Exception:
                rev_hold = 0.0
            if rev_hold > 0:
                self.log(f"跳过 [{uid8}]：{acc.realm} 12153 熔断暂停剩余 {int(rev_hold)}s")
                continue
            # Task participation is a separate switch from API dispatch: a
            # disabled account can still run check-in / growth / travel /
            # daily activity (issue #521). Keepalive below stays on for every
            # account - it only keeps the credential fresh.
            task_active = acc.task_active()
            rewards_ran = False
            # 1. 检查 Token 剩余寿命（低于提前量或已确认 401 时刷新保活；不可续期跳过并提示）
            if run_keepalive and not getattr(acc, "is_api_key", False):
                no_rt = hasattr(acc, "refresh_token") and not getattr(acc, "refresh_token", "")
                if getattr(acc, "refresh_revoked", False) or no_rt:
                    why_nr = ("上游已吊销会话" if getattr(acc, "refresh_revocation_confirmed", False)
                              else "缺少 refresh token" if no_rt else "刷新凭据失效")
                    self.log(f"跳过账号 [{uid8}] 保活：不可续期（{why_nr}），请重新登录")
                else:
                    renew = wb_accounts.prepare_refresh(acc)
                    exp = acc.expires_at or 0
                    confirmed_401 = bool(getattr(acc, "auth_failed_401", False))
                    if keepalive_due_for_account(acc, confirmed_401=confirmed_401):
                        if confirmed_401:
                            detail = "已确认 401"
                        elif exp:
                            left = int(exp - time.time())
                            detail = f"剩余 {left}s" if left > 0 else f"已过期 {-left}s"
                        else:
                            detail = "到期时间未知"
                        self.log(f"账号 [{uid8}] Token {detail}，执行主动保活刷新...")
                        acct_touched = _pause_if_needed(acct_touched)
                        if renew():
                            refreshed_count += 1
                            self.log(f"✓ 账号 [{uid8}] Token 自动保活刷新成功")
                        else:
                            self.log(f"! 账号 [{uid8}] Token 保活刷新失败: {acc.last_error}")

            # 2. 每日签到：国内版 Buddy 加油站 / 国际版每日签到。
            #    国内版走 checkin_hours（随机福利开启时由 cn_rewards 触发），
            #    国际版走独立的 intl_checkin_hours（需要 settings.intl_checkin 开启）。
            checkin_due = (run_checkin if acc.realm == "cn"
                           else run_intl_checkin if acc.realm == "intl" else False)
            if task_active and checkin_due and acc.can_checkin():
                realm_label = "国内版" if acc.realm == "cn" else "国际版"
                self.log(f"检测到{realm_label}账号 [{uid8}] 今日尚未签到，执行自动签到...")
                acct_touched = _pause_if_needed(acct_touched)
                res = acc.checkin(trigger="scheduler")
                # 失败只重试一次：上游“请求处理中，请勿重复操作”、瞬时 DNS /
                # 429 很常见，立刻放弃会把本来能成功的账号记成失败；但绝不无限
                # 重试，避免把定时批次变成对上游的持续轰炸（PR #94）。
                if not res.get("ok") and not getattr(acc, "account_banned", False):
                    err_text = str(res.get("error") or res.get("msg") or "")
                    blocked = (res.get("state") == "blocked"
                               or wb_accounts.is_checkin_security_block(err_text))
                    if not blocked and any(k in err_text for k in (
                            "请求处理中", "稍后重试", "Temporary failure",
                            "HTTP 429", "timeout", "超时")):
                        self.log(f"账号 [{uid8}] 签到首次未成功（{err_text[:60]}），"
                                 f"5~10s 后重试一次")
                        self._pause(random.uniform(5.0, 10.0))
                        res = acc.checkin(trigger="scheduler")
                if res.get("ok"):
                    checkin_count += 1
                    self.log(f"✓ 账号 [{uid8}] 自动签到成功: {res.get('msg')}")
                else:
                    self.log(f"! 账号 [{uid8}] 自动签到未成功: {res.get('error') or res.get('msg')}")
                self._pause(1.0)

            # 3. 如果是国内版账号，检查成长活跃上报与猫猫旅行
            if acc.realm == "cn" and task_active:
                if run_checkin and acc.can_report_activity():
                    self.log(f"检测到国内版账号 [{uid8}] 今日尚未活跃上报，执行对话活跃上报...")
                    acct_touched = _pause_if_needed(acct_touched)
                    res = acc.report_activity()
                    if res.get("ok"):
                        report_count += 1
                        self.log(f"✓ 账号 [{uid8}] {res.get('msg')}")
                    else:
                        self.log(f"! 账号 [{uid8}] 对话活跃上报失败: {res.get('error') or res.get('msg')}")
                    self._pause(1.0)

                if run_claim:
                    acct_touched = _pause_if_needed(acct_touched)
                    result = do_cat_travel(acc, claim_only=True)
                    action = result.get("action")
                    if action in ("claim", "idle", "skip"):
                        pending.discard(acc.uid)
                    if action == "claim":
                        travel_count += 1
                        self.log(f"账号 [{uid8}] {result.get('msg')}")
                    elif not result.get("ok"):
                        self.log(f"账号 [{uid8}] 猫猫旅行领奖未成功: {result.get('msg')}")

                if run_travel:
                    # 检查猫猫旅行与 Buddy 盲盒
                    acct_touched = _pause_if_needed(acct_touched)
                    tr = do_cat_travel(acc)
                    if "travel" in cn_rewards and tr.get("action") in ("depart", "traveling"):
                        pending.add(acc.uid)
                    if tr.get("action") == "claim":
                        travel_count += 1
                        self.log(f"🐱 账号 [{uid8}] 猫猫日常处理: {tr.get('msg')}")
                        self._pause(1.0)
                        bo = wb_tasks.do_buddy_open(acc)
                        if bo.get("action") == "open":
                            self.log(f"🎁 账号 [{uid8}] {bo.get('msg')}")
                            self._pause(1.0)
                        tr2 = do_cat_travel(acc)
                        if "travel" in cn_rewards and tr2.get("action") in ("depart", "traveling"):
                            pending.add(acc.uid)
                        if tr2.get("action") == "depart":
                            self.log(f"🐱 账号 [{uid8}] 猫猫日常处理: {tr2.get('msg')}")
                    elif tr.get("action") == "depart":
                        travel_count += 1
                        self.log(f"🐱 账号 [{uid8}] 猫猫日常处理: {tr.get('msg')}")
                    else:
                        bo = wb_tasks.do_buddy_open(acc)
                        if bo.get("action") == "open":
                            self.log(f"🎁 账号 [{uid8}] {bo.get('msg')}")
                            self._pause(1.0)
                    self._pause(1.0)

                    # 连登管家闭环（补签保连登 -> 礼包/补偿 -> 连登兑换 -> 自动抽奖）
                    bonus = wb_tasks.run_streak_bonus(acc)
                    if bonus.get("logs"):
                        for l in bonus["logs"]:
                            self.log(f"★ 账号 [{uid8}] {l}")
                        self._pause(1.0)

                if run_cat:
                    # 01:00 夜猫子专属任务: black_cat 只在 23:00-08:00 上报计数,
                    # 之前这个整点只是空转通用巡检, 从未真正上报过夜猫事件。
                    acct_touched = _pause_if_needed(acct_touched)
                    night = wb_tasks.run_night_growth(acc)
                    for line in night.get("logs", []):
                        self.log(f"🌙 {line}")
                    self._pause(1.0)

            # 4. 如果是国际版账号，检查每日活跃对话 (送 30/50 积分福利)
            if acc.realm == "intl" and task_active and run_daily_chat:
                if acc.can_daily_chat():
                    daily_chat_targets.append(acc)

            if acct_touched:
                did_prev_upstream = True

        if daily_chat_targets:
            daily_chat_count = self._run_daily_chat_batch(daily_chat_targets)

        if self._managed and self._stop_event.is_set():
            return False
        codearts_checkin_count = self._run_codearts_checkin(codearts_checkin)
        codearts_keepalive_count = self._run_codearts_keepalive(run_keepalive)
        raccoon_checkin_count = self._run_raccoon_checkin(raccoon_checkin)
        raccoon_keepalive_count = self._run_raccoon_keepalive(run_keepalive)
        self.log(f"巡检完成：Token保活 {refreshed_count} 个，每日签到 {checkin_count} 个，CodeArts 签到 {codearts_checkin_count} 个，CodeArts 保活 {codearts_keepalive_count} 个，小浣熊签到 {raccoon_checkin_count} 个，小浣熊保活 {raccoon_keepalive_count} 个，活跃上报 {report_count} 个，猫猫日常 {travel_count} 个，国际活跃 {daily_chat_count} 个")
        return True

    def _codearts_keepalive_pending(self, run_keepalive):
        """Whether any enabled CodeArts account needs a token refresh now."""
        if not run_keepalive:
            return False
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return False
        try:
            import wb_codearts
            cfg = wb_codearts.load_config(directory)
            if not cfg.get("enabled"):
                return False
            pool = wb_codearts.pool_for(directory, trigger_auto=False)
        except Exception:
            return False
        return any((not acct.disabled)
                   and (acct.expiring_soon() or acct.expired())
                   for acct in pool.accounts)

    def _run_codearts_keepalive(self, run_keepalive):
        """Refresh CodeArts tokens on the same sweep as WorkBuddy."""
        if not run_keepalive:
            return 0
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return 0
        try:
            import wb_codearts
            cfg = wb_codearts.load_config(directory)
            if not cfg.get("enabled"):
                return 0
            res = wb_codearts.keepalive(cfg)
        except Exception as exc:
            self.log(f"CodeArts 自动保活失败: {exc}")
            return 0
        refreshed = int(res.get("refreshed") or 0)
        if not res.get("ok", True):
            self.log(f"✗ CodeArts 自动保活异常: {res.get('message') or '未知错误'}")
        elif refreshed:
            self.log(f"✓ CodeArts 自动保活续期 {refreshed} 个账号")
        return refreshed

    def _codearts_checkin_pending(self, run_checkin):
        """Whether this cycle should even enter the CodeArts check-in path."""
        if not run_checkin:
            return False
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return False
        try:
            import wb_codearts
            cfg = wb_codearts.load_config(directory)
            if not cfg.get("enabled") or not cfg.get("credits_auto_claim", False):
                return False
            pool = wb_codearts.pool_for(directory, trigger_auto=False)
        except Exception:
            return False
        return any(not acct.disabled and getattr(acct, "tasks_enabled", True)
                   for acct in pool.accounts)

    def _run_codearts_checkin(self, run_checkin):
        """Daily CodeArts check-in for enabled accounts.

        Follows the same check-in hours as the WorkBuddy China realm. A
        successful check-in is recorded in the account's state, so the second
        slot and a manual force-run skip it; a failed attempt stays retryable.
        Cooling accounts are skipped because a chat cooldown usually means the
        upstream is unhappy with this account.
        """
        if not run_checkin:
            return 0
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return 0
        try:
            import wb_codearts
            cfg = wb_codearts.load_config(directory)
        except Exception as exc:
            self.log(f"CodeArts 自动签到读取配置失败: {exc}")
            return 0
        if not cfg.get("enabled") or not cfg.get("credits_auto_claim", False):
            return 0
        try:
            pool = wb_codearts.pool_for(directory, trigger_auto=False)
        except Exception as exc:
            self.log(f"CodeArts 自动签到读取账号失败: {exc}")
            return 0

        checked = 0
        attempted = 0
        now = time.time()
        accts = list(pool.accounts)
        random.shuffle(accts)
        for acct in accts:
            uid8 = (acct.uid or "?")[:8]
            if acct.disabled or not getattr(acct, "tasks_enabled", True):
                continue
            if acct.cool_until > now:
                self.log(f"跳过 CodeArts 账号 [{uid8}]：冷却中")
                continue
            if acct.checked_in_today(now):
                continue
            if attempted > 0:
                delay = self._checkin_delay()
                if delay > 0:
                    self._pause(delay)
            attempted += 1
            try:
                res = wb_codearts.checkin(cfg, acct.uid)
            except Exception as exc:
                self.log(f"! CodeArts 账号 [{uid8}] 自动签到失败: {exc}")
                continue
            if res.get("ok"):
                checked += 1
                self.log(f"✓ CodeArts 账号 [{uid8}] 自动签到成功: "
                         f"{res.get('message') or ''}")
            else:
                self.log(f"! CodeArts 账号 [{uid8}] 自动签到未成功: "
                         f"{res.get('message') or ''}")
        return checked

    def _raccoon_keepalive_pending(self, run_keepalive):
        if not run_keepalive:
            return False
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return False
        try:
            import wb_raccoon
            cfg = wb_raccoon.load_config(directory)
            if not cfg.get("enabled"):
                return False
            pool = wb_raccoon.pool_for(directory, trigger_auto=False)
            skew = float(cfg.get("refresh_skew_seconds", wb_raccoon.REFRESH_SKEW))
        except Exception:
            return False
        return any((not acct.disabled) and acct.needs_refresh(skew)
                   for acct in pool.accounts)

    def _run_raccoon_keepalive(self, run_keepalive):
        if not run_keepalive:
            return 0
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return 0
        try:
            import wb_raccoon
            cfg = wb_raccoon.load_config(directory)
            if not cfg.get("enabled"):
                return 0
            res = wb_raccoon.keepalive(cfg)
        except Exception as exc:
            self.log(f"小浣熊自动保活失败: {exc}")
            return 0
        refreshed = int(res.get("refreshed") or 0)
        if not res.get("ok", True):
            self.log(f"✗ 小浣熊自动保活异常: {res.get('message') or '未知错误'}")
        elif refreshed:
            self.log(f"✓ 小浣熊自动保活续期 {refreshed} 个账号")
        return refreshed

    def _raccoon_checkin_pending(self, run_checkin):
        if not run_checkin:
            return False
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return False
        try:
            import wb_raccoon
            cfg = wb_raccoon.load_config(directory)
            if not cfg.get("enabled") or not cfg.get("credits_auto_claim", True):
                return False
            pool = wb_raccoon.pool_for(directory, trigger_auto=False)
        except Exception:
            return False
        return any(not acct.disabled and getattr(acct, "tasks_enabled", True)
                   for acct in pool.accounts)

    def _run_raccoon_checkin(self, run_checkin):
        if not run_checkin:
            return 0
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return 0
        try:
            import wb_raccoon
            cfg = wb_raccoon.load_config(directory)
        except Exception as exc:
            self.log(f"小浣熊自动签到读取配置失败: {exc}")
            return 0
        if not cfg.get("enabled") or not cfg.get("credits_auto_claim", True):
            return 0
        try:
            pool = wb_raccoon.pool_for(directory, trigger_auto=False)
        except Exception as exc:
            self.log(f"小浣熊自动签到读取账号失败: {exc}")
            return 0
        checked = 0
        attempted = 0
        now = time.time()
        accts = list(pool.accounts)
        random.shuffle(accts)
        for acct in accts:
            uid8 = (acct.uid or "?")[:8]
            if acct.disabled or not getattr(acct, "tasks_enabled", True):
                continue
            if acct.cool_until > now:
                self.log(f"跳过小浣熊账号 [{uid8}]：冷却中")
                continue
            if acct.checked_in_today(now):
                continue
            if attempted > 0:
                delay = self._checkin_delay()
                if delay > 0:
                    self._pause(delay)
            attempted += 1
            try:
                res = wb_raccoon.checkin(cfg, acct.uid)
            except Exception as exc:
                self.log(f"! 小浣熊账号 [{uid8}] 每日积分探测失败: {exc}")
                continue
            if (not res.get("ok") and res.get("status") == "claimable"
                    and cfg.get("daily_claim_browser", False)):
                self.log(f"· 小浣熊账号 [{uid8}] 待领取，启动官方页面领取")
                try:
                    import wb_raccoon_claim_agent as claim_agent
                    out = claim_agent.claim_uid(cfg, acct.uid)
                except Exception as exc:
                    out = None
                    self.log(f"! 小浣熊账号 [{uid8}] 领取异常: {exc}")
                if out and out.get("ok"):
                    try:
                        res = wb_raccoon.checkin_account(acct, cfg=cfg)
                    except Exception as exc:
                        self.log(f"! 小浣熊账号 [{uid8}] 领取后回读失败: {exc}")
                elif out:
                    res = dict(res)
                    res.update(ok=False, status=out.get("stage") or "failed",
                               message=str(out.get("message") or
                                          out.get("error") or "官方页面领取未成功")[:300])
            if res.get("ok"):
                checked += 1
                self.log(f"✓ 小浣熊账号 [{uid8}] 每日积分已到账: "
                         f"{res.get('message') or ''}")
            else:
                self.log(f"! 小浣熊账号 [{uid8}] 每日积分探测: "
                         f"{res.get('message') or ''}")
        return checked

    def _daily_activity_on(self):
        """Retired: international daily activity no longer runs automatically."""
        return False

    def _intl_checkin_on(self):
        """Read the intl check-in switch; skip automatic actions on read errors."""
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return False
        try:
            return bool(wb_settings.intl_checkin_enabled(directory))
        except Exception:
            return False

    def _daily_chat_concurrency(self):
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return wb_settings.DAILY_CHAT_WEB_CONCURRENCY_DEFAULT
        try:
            return wb_settings.daily_chat_web_concurrency(directory)
        except Exception:
            return wb_settings.DAILY_CHAT_WEB_CONCURRENCY_DEFAULT

    def _daily_chat_budget(self):
        """单账号预算（秒）；0 = 不限制。"""
        directory = getattr(self.pool, "dir", "") or ""
        if not directory:
            return wb_settings.DAILY_CHAT_BUDGET_DEFAULT
        try:
            return wb_settings.daily_chat_budget(directory)
        except Exception:
            return wb_settings.DAILY_CHAT_BUDGET_DEFAULT

    def _consume_startup_catchup(self):
        """Retired: clear any pending catchup flag without running daily_chat."""
        self._catchup_pending = False
        return False

    def _run_one_daily_chat(self, acc, wait=None):
        """Run one account's daily activity; returns whether it succeeded.

        wait 是硬性挂钟上限（秒，None = 按预算算、0 = 不限制）。真正的等待跑在
        单独一条线程里，到点还没返回就不再等它——因为它可能卡在 socket 上（DNS
        不吃 socket 超时，服务端也能一点一点滴数据），而那种卡法会让「单账号预算」
        这条软限制彻底失效：预算只在代码回到 Python 时才起作用。放弃之前先让**本
        线程**替它把网页会话收尾，否则那条会话会一直占着上游的活跃名额（#623 的
        坑，只是换了个入口）。
        """
        uid8 = acc.uid[:8] if acc.uid else "?"
        self._prune_abandoned_workers()
        if len(self._daily_chat_abandoned) >= DAILY_CHAT_ABANDONED_MAX:
            self.log(f"! 账号 [{uid8}] 本轮跳过：还有 {len(self._daily_chat_abandoned)} 条"
                     f"上几轮的工作线程没退出（都卡在网络上），先不再开新的，"
                     f"免得线程越堆越多；这个账号留到下一个时段")
            return False
        self.log(f"检测到国际版账号 [{uid8}] 今日尚未活跃，执行每日活跃打卡对话...")
        budget = self._daily_chat_budget()
        if wait is None:
            wait = (budget + DAILY_CHAT_BATCH_SLACK) if budget > 0 else 0
        self._daily_chat_live[uid8] = {"uid": acc.uid, "started": time.time(),
                                       "budget": budget}
        outcome = {}
        done = threading.Event()

        def work():
            try:
                outcome["res"] = acc.daily_chat(trigger="scheduler")
            except Exception as exc:      # noqa: BLE001 - 记下来交给下面统一处理
                outcome["exc"] = exc
            finally:
                done.set()

        worker = threading.Thread(target=work, name=f"daily-chat-{uid8}", daemon=True)
        worker.start()
        try:
            if self._managed:
                deadline = time.monotonic() + wait if wait else None
                while not done.is_set():
                    if self._stop_event.is_set():
                        return False
                    left = deadline - time.monotonic() if deadline is not None else 0.2
                    if left <= 0:
                        break
                    done.wait(min(0.2, left))
                finished = done.is_set()
            else:
                finished = done.wait(wait) if wait else done.wait()
            if not finished:
                reclaimed = 0
                try:
                    reclaimed = acc.web_conversation_reclaim(0)
                except Exception:
                    pass
                self.log(f"! 账号 [{uid8}] 超过 {int(wait)}s 仍未返回（线程卡在网络上），"
                         f"已代为收尾 {reclaimed} 条网页会话，本轮放弃、留到下一个时段")
                self._daily_chat_abandoned.append(worker)
                self._record_daily_chat_hang(acc, wait, reclaimed)
                return False
            exc = outcome.get("exc")
            if exc is not None:
                self.log(f"! 账号 [{uid8}] 每日活跃对话异常: {exc}")
                return False
            res = outcome.get("res") or {}
        finally:
            self._daily_chat_live.pop(uid8, None)
        if res.get("ok"):
            # 成功时也把网页通道那一轮的结果带上（completed：N 段输出），
            # 光看「成功」分不清是真跑完了还是只有桌面腿过了（issue #236）。
            self.log(f"✓ 账号 [{uid8}] 每日活跃对话成功: {res.get('msg')}")
            return True
        self.log(f"! 账号 [{uid8}] 每日活跃对话失败: {res.get('error') or res.get('msg')}")
        return False

    def _prune_abandoned_workers(self):
        """把已经结束的「被放弃线程」从列表里去掉（还活着的留着继续计数）。"""
        self._daily_chat_abandoned = [t for t in self._daily_chat_abandoned
                                      if t.is_alive()]

    def _record_daily_chat_hang(self, acc, wait, reclaimed):
        """给被放弃的账号补一条活动记录，免得面板上整天看不到这个账号的结论。"""
        try:
            import wb_activity
            wb_activity.record_attempt(
                acc, wb_activity.TASK_DAILY_CHAT, "scheduler",
                {"ok": False, "phase": "hang",
                 "error": "执行超过 %ds 仍未返回（线程卡在网络上），已代为收尾 %d 条网页会话"
                          % (int(wait), reclaimed)})
        except Exception:
            pass

    def _run_daily_chat_batch(self, accounts):
        """Run today's intl daily activity, honouring the concurrency setting.

        Every account is bounded by its own budget (wb_accounts), and the batch
        has a deadline of its own on top: a worker that somehow ignores the
        budget must not be able to hold the whole cycle — and with it the cn
        check-in — hostage the way the old serial loop did.

        Concurrency 1 keeps the historical one-account-at-a-time order with the
        1.5 s gap. Above that, workers are started with a small stagger so the
        first conversations do not hit the upstream in the same millisecond.
        """
        concurrency = self._daily_chat_concurrency()
        budget = self._daily_chat_budget()
        deadline = None
        if budget > 0:
            waves = -(-len(accounts) // max(1, concurrency))   # ceil
            deadline = time.time() + waves * (budget + DAILY_CHAT_BATCH_SLACK)
        if concurrency <= 1 or len(accounts) <= 1:
            count = 0
            for acc in accounts:
                if deadline is not None and time.time() > deadline:
                    self.log("网页活跃本轮已到批次截止时间，剩余账号留到下一个时段")
                    break
                if self._run_one_daily_chat(acc):
                    count += 1
                self._pause(1.5)
            return count
        from concurrent.futures import (ThreadPoolExecutor, as_completed,
                                        TimeoutError as FutureTimeout)
        count = 0
        pool = ThreadPoolExecutor(max_workers=concurrency,
                                  thread_name_prefix="daily-chat")
        try:
            futures = {}
            for index, acc in enumerate(accounts):
                delay = min(index * 0.3, 2.0)
                futures[pool.submit(self._delayed_daily_chat, acc, delay)] = acc
            timeout = None if deadline is None else max(1.0, deadline - time.time())
            try:
                for future in as_completed(futures, timeout=timeout):
                    try:
                        if future.result():
                            count += 1
                    except Exception as exc:
                        acc = futures[future]
                        uid8 = acc.uid[:8] if acc.uid else "?"
                        self.log(f"! 账号 [{uid8}] 每日活跃并发执行异常: {exc}")
            except FutureTimeout:
                pending = [acc for future, acc in futures.items() if not future.done()]
                self.log("网页活跃本轮已到批次截止时间，%d 个账号留到下一个时段"
                         % len(pending))
                # 到点还挂着的大概率是卡在网络上：替它们把网页会话收尾，别让
                # 一条卡住的线程把活跃名额带走（收尾用本线程的连接，不受影响）。
                for acc in pending:
                    try:
                        acc.web_conversation_reclaim(0)
                    except Exception:
                        pass
        finally:
            # wait=False：卡住的 worker 不能把整轮巡检一起拖住（它自己的预算
            # 会结束它；这里只是不让 shutdown 去等）。
            pool.shutdown(wait=False)
        return count

    def _delayed_daily_chat(self, acc, delay):
        if self._managed and self._stop_event.wait(delay):
            return False
        if delay and not self._managed:
            time.sleep(delay)
        return self._run_one_daily_chat(acc)

    def status(self):
        # 待触发的模型额度窗口：面板上要能看见「下一次到点是什么时候」，
        # 否则自动请求是个黑盒。读不到就当作没有，不影响状态接口本身。
        windows = []
        try:
            import wb_window_probe
            accounts_dir = getattr(self.pool, "dir", "") or ""
            windows = wb_window_probe.snapshot(accounts_dir)[:10]
        except Exception:
            windows = []
        # 主动查询队列：同样要让 periodicity 可见（下一次查哪个模型、还有多久）。
        scans = []
        try:
            import wb_quota_scan
            accounts_dir = getattr(self.pool, "dir", "") or ""
            scans = wb_quota_scan.snapshot(accounts_dir, limit=6)
        except Exception:
            scans = []
        self._reload_schedule()

        def _hhmm(hours):
            return "/".join("%02d:00" % h for h in hours)

        checkin = _hhmm(self.checkin_hours)
        intl_checkin = _hhmm(self.intl_checkin_hours)
        intl_checkin_label = intl_checkin if self._intl_checkin_on() else "未启用"
        travel = _hhmm(self.travel_hours)
        keepalive = _hhmm(self.keepalive_hours)
        cat = _hhmm(self.cat_hours)
        slot = self.cn_rewards_state.get("time", "")
        checkin_time = f"{slot} (UTC+8)" if "checkin" in self.cn_rewards_tasks else checkin
        travel_time = (f"{slot} (UTC+8) / 21:00 (UTC+8) 补领"
                       if "travel" in self.cn_rewards_tasks else travel)
        mode = "每日随机时段" if self.cn_rewards_tasks else "整点排程"
        mode_cn = ("%s (签到 %s · 猫猫旅行 %s · 每日活跃上报 · "
                   "Token保活 %s · 夜猫 %s) + 模型额度窗口探针"
                   % (mode, checkin_time, travel_time, keepalive, cat))
        mode_intl = ("国际版每日签到 %s · 账号 Token 自动保活与凭证常驻 (每日 %s 集中巡检) "
                     "+ 模型额度窗口探针" % (intl_checkin_label, keepalive))
        if self._managed:
            mode_cn = ("托管模式：WorkBuddy Token 由 Go 主动保活接管 (签到 %s · 猫猫旅行 %s)" %
                       (checkin_time, travel_time))
            mode_intl = ("托管模式：国际版签到 %s · WorkBuddy Token 由 Go 主动保活接管" %
                         intl_checkin_label)
        return {
            "enabled": self.enabled,
            "mode": mode_cn,
            "mode_cn": mode_cn,
            "mode_intl": mode_intl,
            "last_run_time": self.last_run_time or "尚未运行",
            "next_run_time": self.next_run_time or "待调度",
            # 今天的国内版随机时段；整点排程模式下为空串。
            "cn_rewards_slot": slot,
            "windows": windows,
            "quota_scans": scans,
            # 国际版每日活跃的排程与现场：面板「任务与福利」页的状态块读这几项。
            "daily_chat": self._daily_chat_status(),
            "logs": self.logs[-20:],
        }

    def _daily_chat_status(self):
        """Retired status payload kept for API compatibility."""
        return {
            "retired": True,
            "times": [],
            "random": False,
            "done_slots": [],
            "next_slot": "",
            "live": [],
            "budget_s": 0,
            "abandoned": 0,
        }
