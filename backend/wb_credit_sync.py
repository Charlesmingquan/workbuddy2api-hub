"""Event-driven, debounced credit balance sync & real-delta per-request backfill.

Solves two UX gaps across WorkBuddy (cn/intl), CodeArts, and Raccoon in Go
autonomous mode:
1. Remaining account credits stay stale until the user manually clicks Refresh.
2. CodeArts and Raccoon do not return per-request credit in upstream responses,
   leaving `events.credit = 0` in ledger.sqlite3 under the Go engine.

Design:
- Polls ledger.sqlite3 incrementally (`id > last_seen_id`) every few seconds.
- Debounces per `(realm, account)`: waits for a short quiet window (default 15s)
  after activity, rate-limited by a per-realm minimum interval (60s for cn/intl
  and codearts; 90s for raccoon to stay well clear of upstream rate limits),
  with a max wait cap (120s) during continuous chats.
- Queries upstream balance for the active account only, updates its cached
  balance (so the dashboard shows fresh remaining credits automatically), and
  for CodeArts / Raccoon backfills the real balance delta across that window's
  `credit == 0` completed events proportionally by weighted tokens.
"""

import hashlib
import json
import os
import sqlite3
import threading
import time

POLL_INTERVAL = 5.0
QUIET_SECONDS = 15.0
MAX_WAIT_SECONDS = 120.0
MIN_INTERVAL_BY_REALM = {
    "cn": 60.0,
    "intl": 60.0,
    "codearts": 60.0,
    "raccoon": 90.0,
}
MAX_PLAUSIBLE_DELTA = 5000.0


def _env_float(name, default, lo=1.0, hi=3600.0):
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
        return max(lo, min(hi, v))
    except ValueError:
        return default


def enabled():
    return os.environ.get("WB_CREDIT_AUTO_SYNC", "").strip().lower() in ("1", "true", "on", "yes")


def estimate_key(raw):
    # Event IDs are byte offsets and can change during retention.
    if isinstance(raw, str):
        raw = raw.encode()
    return "credit_estimate:" + hashlib.sha256(raw).hexdigest()


def _event_weight(prompt_tokens, cached_tokens, completion_tokens):
    pt = max(0, int(prompt_tokens or 0))
    ct_cache = max(0, min(pt, int(cached_tokens or 0)))
    ct_out = max(0, int(completion_tokens or 0))
    uncached = pt - ct_cache
    return max(1.0, float(uncached) + float(ct_cache) * 0.1 + float(ct_out) * 4.0)


def allocate_delta(delta, items):
    """Distribute `delta` (positive float) across `[(event_id, weight), ...]`.

    Returns `[(event_id, credit_float), ...]` rounded to 2 decimal places whose
    sum equals `round(delta, 2)` (absorbing rounding remainder on the largest
    weight item).
    """
    total_cents = int(round(float(delta) * 100.0))
    if total_cents <= 0 or not items:
        return []
    weights = [max(1.0, float(w)) for _, w in items]
    wsum = sum(weights)
    cents = [int((total_cents * w) / wsum) for w in weights]
    rem = total_cents - sum(cents)
    if rem > 0:
        # Give remaining cents to items with highest weight first
        order = sorted(range(len(items)), key=lambda i: weights[i], reverse=True)
        for idx in order:
            if rem <= 0:
                break
            cents[idx] += 1
            rem -= 1
    return [(items[i][0], round(cents[i] / 100.0, 2)) for i in range(len(items)) if cents[i] > 0]


class CreditAutoSync:
    """Background daemon that auto-refreshes active account credits and
    backfills real delta credits into ledger.sqlite3."""

    def __init__(self, app_module):
        self._app = app_module
        self._stop = threading.Event()
        self._thread = None
        self._last_id = 0
        # (realm, uid) -> {"first": ts, "last": ts, "items": [(event_id, weight), ...]}
        self._pending = {}
        # (realm, uid) -> last_refresh_monotonic_ts
        self._last_refresh = {}
        # (realm, uid) -> baseline float (codearts: total.used; raccoon: available_points)
        self._baseline = {}

    def start(self):
        if not enabled():
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._pending.clear()
        self._baseline.clear()
        self._last_id = None
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="wb-credit-auto-sync", daemon=True
        )
        self._thread.start()

    def is_alive(self):
        return self._thread is not None and self._thread.is_alive()

    def stop(self):
        self._stop.set()

    def join(self, timeout=2.0):
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    def _ledger_path(self):
        usage_dir = getattr(self._app, "USAGE_DIR", None)
        if not usage_dir:
            return None
        p = os.path.join(usage_dir, "ledger.sqlite3")
        return p if os.path.isfile(p) else None

    def _seed_initial_state(self):
        path = self._ledger_path()
        if path:
            try:
                con = sqlite3.connect(path, timeout=5.0)
                try:
                    row = con.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()
                    self._last_id = int(row[0] or 0)
                finally:
                    con.close()
            except Exception:
                self._last_id = None
        # Seed cached baselines without making any upstream network calls.
        accounts_dir = getattr(self._app, "ACCOUNTS_DIR", None)
        if not accounts_dir:
            return
        try:
            import wb_codearts
            pool = wb_codearts.pool_for(accounts_dir, trigger_auto=False)
            for acct in list(getattr(pool, "accounts", []) or []):
                info = getattr(acct, "info", None) or {}
                used = ((info.get("credits") or {}).get("total") or {}).get("used")
                if used is not None:
                    self._baseline[("codearts", str(acct.uid))] = float(used)
        except Exception:
            pass
        try:
            import wb_raccoon
            pool = wb_raccoon.pool_for(accounts_dir, trigger_auto=False)
            for acct in list(getattr(pool, "accounts", []) or []):
                c = getattr(acct, "credit", None)
                if c is None and isinstance(getattr(acct, "auth", None), dict):
                    c = acct.auth.get("credit")
                if c is not None:
                    self._baseline[("raccoon", str(acct.uid))] = float(c)
        except Exception:
            pass

    def _poll_events(self, now):
        path = self._ledger_path()
        if not path:
            return
        if self._last_id is None:
            self._seed_initial_state()
            return
        try:
            con = sqlite3.connect(path, timeout=5.0)
            try:
                if con.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0] < self._last_id:
                    self._pending.clear()
                    self._baseline.clear()
                    self._last_id = None
                    return
                rows = con.execute(
                    "SELECT id, realm, account, prompt_tokens, cached_tokens, completion_tokens, credit, raw "
                    "FROM events WHERE id > ? AND outcome = 'completed' ORDER BY id ASC LIMIT 200",
                    (self._last_id,),
                ).fetchall()
            finally:
                con.close()
        except Exception:
            return
        for eid, realm, account, pt, ct_cache, ct_out, credit, raw in rows:
            eid = int(eid)
            if eid > self._last_id:
                self._last_id = eid
            realm_s = str(realm or "").strip().lower()
            uid_s = str(account or "").strip()
            if realm_s not in MIN_INTERVAL_BY_REALM or not uid_s:
                continue
            key = (realm_s, uid_s)
            entry = self._pending.get(key)
            if entry is None:
                entry = {"first": now, "last": now, "items": []}
                self._pending[key] = entry
            else:
                entry["last"] = now
            if realm_s in ("codearts", "raccoon") and float(credit or 0.0) > 0:
                entry["mixed"] = True
            elif realm_s in ("codearts", "raccoon"):
                entry["items"].append(((eid, estimate_key(raw)), _event_weight(pt, ct_cache, ct_out)))

    def _due_keys(self, now):
        quiet = _env_float("WB_CREDIT_SYNC_QUIET_SEC", QUIET_SECONDS, 3.0, 300.0)
        max_wait = _env_float("WB_CREDIT_SYNC_MAX_WAIT_SEC", MAX_WAIT_SECONDS, 15.0, 600.0)
        due = []
        for key, entry in list(self._pending.items()):
            realm_s, _ = key
            min_iv = _env_float(
                "WB_CREDIT_SYNC_MIN_INTERVAL",
                MIN_INTERVAL_BY_REALM.get(realm_s, 60.0),
                15.0,
                1800.0,
            )
            if realm_s == "raccoon" and min_iv < 60.0:
                min_iv = 60.0
            last_ref = self._last_refresh.get(key, 0.0)
            if now - last_ref < min_iv:
                continue
            if (now - entry["last"] >= quiet) or (now - entry["first"] >= max_wait):
                due.append(key)
        return due

    def _refresh_account(self, realm_s, uid_s):
        """Refresh a single account's balance and return (ok, metric_value).

        - cn/intl: returns (ok, None)
        - codearts: returns (ok, total_used_float_or_None)
        - raccoon: returns (ok, available_points_float_or_None)
        """
        accounts_dir = getattr(self._app, "ACCOUNTS_DIR", None)
        if not accounts_dir:
            return False, None

        if realm_s in ("cn", "intl"):
            pool = getattr(self._app, "POOL", None)
            if pool is None:
                return False, None
            for acct in list(getattr(pool, "accounts", []) or []):
                if str(getattr(acct, "uid", "")) == uid_s:
                    try:
                        acct.fetch_credits()
                        return True, None
                    except Exception:
                        return False, None
            return False, None

        if realm_s == "codearts":
            try:
                import wb_codearts
                pool = wb_codearts.pool_for(accounts_dir, trigger_auto=False)
                acct = pool.get(uid_s)
                if acct is None or getattr(acct, "disabled", False):
                    return False, None
                wb_codearts._ensure_token(acct)
                info = wb_codearts.ensure_account_info(acct, force=True, timeout=15.0)
                wb_codearts.invalidate_overview()
                total = ((info or {}).get("credits") or {}).get("total") or {}
                used = total.get("used")
                return True, (None if used is None else float(used))
            except Exception:
                return False, None

        if realm_s == "raccoon":
            try:
                import wb_raccoon
                import wb_settings
                cfg = wb_settings.raccoon_config(accounts_dir)
                pool = wb_raccoon.pool_for(accounts_dir, trigger_auto=False)
                acct = pool.get(uid_s)
                if acct is None or getattr(acct, "disabled", False):
                    return False, None
                wb_raccoon._ensure_token(acct, cfg)
                wb_raccoon.fetch_balance(acct, cfg, timeout=15.0)
                wb_raccoon.invalidate_overview()
                val = getattr(acct, "credit", None)
                if val is None and isinstance(getattr(acct, "auth", None), dict):
                    val = acct.auth.get("credit")
                return True, (None if val is None else float(val))
            except Exception:
                return False, None

        return False, None

    def _backfill_ledger(self, allocations):
        if not allocations:
            return 0
        path = self._ledger_path()
        if not path:
            return 0
        updated = 0
        try:
            con = sqlite3.connect(path, timeout=5.0, isolation_level=None)
            try:
                con.execute("PRAGMA busy_timeout=5000")
                con.execute("BEGIN IMMEDIATE")
                for (eid, key), share in allocations:
                    row = con.execute("SELECT raw FROM events WHERE id=? AND outcome='completed' "
                                      "AND coalesce(credit,0)=0", (eid,)).fetchone()
                    if not row or key != estimate_key(row[0]):
                        continue
                    # Never mutate raw, offsets, aggregates, quotas or the upstream charge.
                    inserted = con.execute(
                        "INSERT INTO extra(name,data,stamp) SELECT ?,?,? WHERE NOT EXISTS "
                        "(SELECT 1 FROM extra WHERE name=?)",
                        (key, json.dumps(share).encode(), time.time_ns(), key))
                    updated += inserted.rowcount
                con.execute("COMMIT")
            except Exception:
                try:
                    con.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                con.close()
        except Exception as exc:
            try:
                self._app.log(f"credit_auto_sync backfill failed: {type(exc).__name__}", level="WARN", tag="credit")
            except Exception:
                pass
            return 0
        return updated

    def _refresh_due(self, keys):
        import wb_workers
        width = wb_workers.network_width()
        if width == 1:
            for key in keys:
                if self._stop.is_set():
                    break
                if key in self._pending:
                    value = wb_workers.network_call(self._refresh_account, *key)
                    self._process_key(key, time.monotonic(), value)
            return
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=width) as executor:
            for start in range(0, len(keys), width):
                if self._stop.is_set():
                    break
                jobs = [(k, executor.submit(wb_workers.network_call, self._refresh_account, *k))
                        for k in keys[start:start+width] if k in self._pending]
                for key, job in jobs:
                    # Only this coordinator may change baselines and backfill SQLite.
                    self._process_key(key, time.monotonic(), job.result())

    def _process_key(self, key, now, refreshed=None):
        entry = self._pending.pop(key, None)
        if entry is None:
            return
        realm_s, uid_s = key
        self._last_refresh[key] = now
        ok, metric = (self._refresh_account(realm_s, uid_s) if refreshed is None else refreshed)
        if not ok or metric is None:
            self._baseline.pop(key, None)
            return
        prev = self._baseline.get(key)
        self._baseline[key] = metric
        if prev is None or entry.get("mixed") or not entry["items"]:
            return
        if realm_s == "codearts":
            delta = metric - prev
        elif realm_s == "raccoon":
            delta = prev - metric
        else:
            delta = 0.0
        if 0.0 < delta < MAX_PLAUSIBLE_DELTA:
            allocs = allocate_delta(delta, entry["items"])
            n = self._backfill_ledger(allocs)
            if n > 0:
                try:
                    self._app.log(
                        f"credit_auto_sync: {realm_s} delta={delta:.2f} backfilled {n} event(s)",
                        level="INFO",
                        tag="credit",
                    )
                except Exception:
                    pass

    def _run(self):
        while not self._stop.is_set():
            now = time.monotonic()
            try:
                self._poll_events(now)
                self._refresh_due(self._due_keys(now))
            except Exception as exc:
                try:
                    self._app.log(f"credit_auto_sync loop error: {type(exc).__name__}", level="WARN", tag="credit")
                except Exception:
                    pass
            self._stop.wait(POLL_INTERVAL)
