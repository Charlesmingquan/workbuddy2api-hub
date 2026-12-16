# -*- coding: utf-8 -*-
"""批量/定时签到账号间随机延时、打散顺序与整点错峰回归测试 (Issue #92)。

Run with: python tests/_test_checkin_stagger.py
"""
import email.message
import io
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-checkin-stagger-")
ACCOUNTS = os.environ["ACCOUNTS_DIR"]

import wb_accounts  # noqa: E402
import wb_codearts  # noqa: E402
import wb_proxy  # noqa: E402
import wb_raccoon  # noqa: E402
import wb_scheduler  # noqa: E402
import wb_settings  # noqa: E402


class CheckinDelaySettingsTests(unittest.TestCase):
    def test_defaults_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(wb_settings.checkin_delay_range(d), (3.0, 8.0))
            self.assertEqual(wb_settings.checkin_jitter_minutes(d), 0)

            lo, hi = wb_settings.set_checkin_delay_range(d, 5, 12.5)
            self.assertEqual((lo, hi), (5.0, 12.5))
            self.assertEqual(wb_settings.checkin_delay_range(d), (5.0, 12.5))

            for _ in range(10):
                val = wb_settings.sample_checkin_delay(d)
                self.assertGreaterEqual(val, 5.0)
                self.assertLessEqual(val, 12.5)

            # 设成 0 = 关闭延时
            self.assertEqual(wb_settings.set_checkin_delay_range(d, 0, 0), (0.0, 0.0))
            self.assertEqual(wb_settings.sample_checkin_delay(d), 0.0)

            self.assertEqual(wb_settings.set_checkin_jitter_minutes(d, 15), 15)
            self.assertEqual(wb_settings.checkin_jitter_minutes(d), 15)

    def test_validation_rejects_invalid_values(self):
        with tempfile.TemporaryDirectory() as d:
            for bad_min, bad_max in [
                (-1, 5), (10, 5), (True, 5), (1, False),
                (301, 400), (1, 601), (float("nan"), 5), ("abc", 5),
            ]:
                with self.assertRaises(ValueError):
                    wb_settings.set_checkin_delay_range(d, bad_min, bad_max)

            for bad_jit in (-1, 60, True, 1.5, "1.5", "abc"):
                with self.assertRaises(ValueError):
                    wb_settings.set_checkin_jitter_minutes(d, bad_jit)


class SchedulerStaggerTests(unittest.TestCase):
    def test_hour_trigger_minute_jitter_cached_and_resets_by_day(self):
        with tempfile.TemporaryDirectory() as d:
            pool = type("P", (), {"dir": d, "accounts": []})()
            sched = wb_scheduler.Scheduler(pool)
            self.assertEqual(sched._hour_trigger_minute("2026-12-09", 9), 0)

            wb_settings.set_checkin_jitter_minutes(d, 20)
            sched._reload_schedule()
            self.assertEqual(sched.checkin_jitter_minutes, 20)

            m1 = sched._hour_trigger_minute("2026-12-09", 9)
            m2 = sched._hour_trigger_minute("2026-12-09", 9)
            self.assertEqual(m1, m2)
            self.assertGreaterEqual(m1, 0)
            self.assertLessEqual(m1, 20)

            sched._hour_trigger_minute("2026-12-10", 9)
            self.assertFalse(any(k[0] == "2026-12-09" for k in sched._hour_jitter_map))

    def test_run_cycle_shuffles_and_sleeps_with_configured_delay(self):
        with tempfile.TemporaryDirectory() as d:
            wb_settings.set_checkin_delay_range(d, 4.0, 4.0)
            refresh_calls = []

            class _FakeAcc(object):
                def __init__(self, uid, *, expires_at, banned=False):
                    self.uid = uid
                    self.realm = "intl"
                    self.expires_at = expires_at
                    self.is_api_key = False
                    self.refresh_token = "rt-" + uid
                    self.refresh_revoked = False
                    self.auth_failed_401 = False
                    self.account_banned = banned
                    self.last_error = ""
                def task_active(self):
                    return True
                def can_checkin(self):
                    return False
                def can_daily_chat(self):
                    return False
                def refresh(self):
                    refresh_calls.append(self.uid)
                    return True

            accs = [
                _FakeAcc("u-due-1", expires_at=time.time() + 60),
                _FakeAcc("u-healthy", expires_at=time.time() + 999999),
                _FakeAcc("u-banned", expires_at=time.time() + 60, banned=True),
                _FakeAcc("u-due-2", expires_at=time.time() + 60),
            ]
            pool = type("P", (), {"dir": d, "accounts": accs})()
            sched = wb_scheduler.Scheduler(pool)
            sched.log = lambda *a, **kw: None
            sched.enabled = True

            sleeps = []
            with mock.patch.object(wb_scheduler.time, "sleep", side_effect=lambda s: sleeps.append(s)), \
                    mock.patch.object(wb_scheduler.random, "shuffle", wraps=wb_scheduler.random.shuffle) as shuf, \
                    mock.patch.object(sched, "_run_codearts_checkin", return_value=0), \
                    mock.patch.object(sched, "_run_raccoon_checkin", return_value=0), \
                    mock.patch.object(sched, "_run_codearts_keepalive", return_value=0), \
                    mock.patch.object(sched, "_run_raccoon_keepalive", return_value=0):
                sched._run_cycle("test", force=True)

            self.assertGreaterEqual(shuf.call_count, 1)
            self.assertEqual(sorted(refresh_calls), ["u-due-1", "u-due-2"])
            self.assertEqual(sleeps, [4.0])

    def test_codearts_and_raccoon_scheduler_checkin_delay(self):
        with tempfile.TemporaryDirectory() as d:
            wb_settings.set_checkin_delay_range(d, 6.0, 6.0)
            pool = type("P", (), {"dir": d, "accounts": []})()
            sched = wb_scheduler.Scheduler(pool)
            sched.log = lambda *a, **kw: None

            def _mk_acct(uid):
                return type("A", (), {
                    "uid": uid, "disabled": False, "tasks_enabled": True,
                    "cool_until": 0.0, "checked_in_today": lambda self, now: False,
                })()

            ca_pool = type("CP", (), {"accounts": [_mk_acct("ca1"), _mk_acct("ca2")]})()
            ca_sleeps = []
            with mock.patch.object(wb_codearts, "load_config", return_value={"enabled": True, "credits_auto_claim": True}), \
                    mock.patch.object(wb_codearts, "pool_for", return_value=ca_pool), \
                    mock.patch.object(wb_codearts, "checkin", return_value={"ok": True, "message": "ok"}), \
                    mock.patch.object(wb_scheduler.time, "sleep", side_effect=lambda s: ca_sleeps.append(s)):
                self.assertEqual(sched._run_codearts_checkin(True), 2)
            self.assertEqual(ca_sleeps, [6.0])

            rac_pool = type("RP", (), {"accounts": [_mk_acct("r1"), _mk_acct("r2"), _mk_acct("r3")]})()
            rac_sleeps = []
            with mock.patch.object(wb_raccoon, "load_config", return_value={"enabled": True, "credits_auto_claim": True}), \
                    mock.patch.object(wb_raccoon, "pool_for", return_value=rac_pool), \
                    mock.patch.object(wb_raccoon, "checkin", return_value={"ok": True, "message": "ok"}), \
                    mock.patch.object(wb_scheduler.time, "sleep", side_effect=lambda s: rac_sleeps.append(s)):
                self.assertEqual(sched._run_raccoon_checkin(True), 3)
            self.assertEqual(rac_sleeps, [6.0, 6.0])


class ManualBatchCheckinTests(unittest.TestCase):
    def setUp(self):
        self.hub = wb_proxy.GatewayServer(("127.0.0.1", 0), wb_proxy.Handler)
        threading.Thread(target=self.hub.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.hub.server_address[1]
        st, body = self._call("POST", "/panel/login", {"password": "admin"})
        self.assertEqual(st, 200)
        self.tok = body["token"]

    def tearDown(self):
        wb_proxy.POOL = None
        self.hub.shutdown()
        self.hub.server_close()

    def _call(self, method, path, payload=None):
        hdrs = {"Content-Type": "application/json"}
        if getattr(self, "tok", None):
            hdrs["X-Panel-Token"] = self.tok
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode("utf-8")
                return r.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_settings_save_and_manual_batch_checkin_skips_already_and_delays(self):
        st, saved = self._call("POST", "/settings/save", {
            "checkin_delay_min": 5,
            "checkin_delay_max": 5,
            "checkin_jitter_minutes": 18,
        })
        self.assertEqual(st, 200)
        self.assertEqual(saved["checkin_delay_min"], 5.0)
        self.assertEqual(saved["checkin_delay_max"], 5.0)
        self.assertEqual(saved["checkin_jitter_minutes"], 18)

        calls = []

        class _Acc(object):
            def __init__(self, uid, can):
                self.uid = uid
                self.nickname = uid
                self.realm = "cn"
                self._can = can

            def task_active(self):
                return True

            def uses_enterprise_billing(self):
                return False

            def can_checkin(self):
                return self._can

            def checkin(self, trigger="manual"):
                calls.append((self.uid, trigger))
                return {"ok": True, "state": "checked", "msg": "ok"}

        a1 = _Acc("u-already", False)
        a2 = _Acc("u-todo-1", True)
        a3 = _Acc("u-todo-2", True)

        wb_proxy.POOL = type("FakePool", (), {
            "accounts": [a1, a2, a3],
            "get": lambda self, uid: {"u-already": a1, "u-todo-1": a2, "u-todo-2": a3}.get(uid),
        })()

        sleeps = []
        with mock.patch.object(wb_proxy.time, "sleep", side_effect=lambda s: sleeps.append(s)), \
                mock.patch.object(wb_proxy, "account_views", return_value=[]):
            # 1) 批量签到跳过 a1，且在 a2/a3 间等待 5s
            st_b, res_b = self._call("POST", "/accounts/checkin", {})
            self.assertEqual(st_b, 200)
            by_uid = {r["uid"]: r for r in res_b["results"]}
            self.assertEqual(by_uid["u-already"]["state"], "already")
            self.assertEqual(len(calls), 2)
            self.assertEqual(sleeps, [5.0])

            # 2) 单账号强制/显式传 uid 时不跳过也不延时
            calls.clear()
            sleeps.clear()
            st_s, res_s = self._call("POST", "/accounts/checkin", {"uid": "u-already"})
            self.assertEqual(st_s, 200)
            self.assertEqual(calls, [("u-already", "manual")])
            self.assertEqual(sleeps, [])

    def test_manual_batch_refresh_shuffles_and_delays_only_upstream_accounts(self):
        st, _ = self._call("POST", "/settings/save", {
            "checkin_delay_min": 5,
            "checkin_delay_max": 5,
        })
        self.assertEqual(st, 200)

        calls = []

        class _RefreshAcc(object):
            def __init__(self, uid, *, is_api_key=False):
                self.uid = uid
                self.is_api_key = is_api_key
                self.refresh_token = "" if is_api_key else ("rt-" + uid)
                self.last_error = ""
                self.group = ""

            def refresh(self):
                calls.append(self.uid)
                return not self.is_api_key

            def save(self, _d):
                pass

        a1 = _RefreshAcc("u-r1")
        a2 = _RefreshAcc("u-key", is_api_key=True)
        a3 = _RefreshAcc("u-r2")
        wb_proxy.POOL = type("FakePool", (), {
            "accounts": [a1, a2, a3],
            "get": lambda self, uid: {"u-r1": a1, "u-key": a2, "u-r2": a3}.get(uid),
        })()

        sleeps = []
        with mock.patch.object(wb_proxy.time, "sleep", side_effect=lambda s: sleeps.append(s)), \
                mock.patch.object(wb_proxy.random, "shuffle", wraps=wb_proxy.random.shuffle) as shuf:
            st_b, res_b = self._call("POST", "/accounts/refresh", {})
            self.assertEqual(st_b, 200)
            self.assertEqual(len(res_b["results"]), 3)
            self.assertGreaterEqual(shuf.call_count, 1)
            self.assertEqual(sleeps, [5.0])

            calls.clear()
            sleeps.clear()
            st_s, _ = self._call("POST", "/accounts/refresh", {"uid": "u-r1"})
            self.assertEqual(st_s, 200)
            self.assertEqual(calls, ["u-r1"])
            self.assertEqual(sleeps, [])


class KeepaliveStaggerAndAuthDiagTests(unittest.TestCase):
    def test_codearts_and_raccoon_keepalive_shuffle_and_delay(self):
        with tempfile.TemporaryDirectory() as d:
            wb_settings.set_checkin_delay_range(d, 4.0, 4.0)

            ca_pool = mock.Mock()
            ca_accts = []
            for i in range(3):
                a = mock.Mock(disabled=False)
                a.uid = "ca-%d" % i
                a.expiring_soon.return_value = True
                a.expired.return_value = False
                ca_accts.append(a)
            ca_pool.accounts = ca_accts

            ca_refreshed = []
            ca_sleeps = []
            with mock.patch.object(wb_codearts, "pool_for", return_value=ca_pool), \
                    mock.patch.object(wb_codearts, "_ensure_token",
                                      side_effect=lambda acct: ca_refreshed.append(acct.uid)), \
                    mock.patch.object(wb_codearts.time, "sleep",
                                      side_effect=lambda s: ca_sleeps.append(s)):
                res = wb_codearts.keepalive({"accounts_dir": d})
            self.assertEqual(res["refreshed"], 3)
            self.assertEqual(len(ca_refreshed), 3)
            self.assertEqual(ca_sleeps, [4.0, 4.0])

            rac_pool = mock.Mock()
            rac_accts = []
            for i in range(4):
                a = mock.Mock(disabled=False, tasks_enabled=True)
                a.uid = "rac-%d" % i
                a.nickname = "rac-%d" % i
                a.session_capped.return_value = False
                a.can_refresh.return_value = True
                # Only first 3 need network refresh; 4th is skipped without extra sleep
                a.needs_refresh.return_value = (i < 3)
                rac_accts.append(a)
            rac_pool.accounts = rac_accts

            rac_sleeps = []

            def fake_ensure(acct, cfg, force=False):
                return acct.needs_refresh(0)

            with mock.patch.object(wb_raccoon, "pool_for", return_value=rac_pool), \
                    mock.patch.object(wb_raccoon, "_ensure_token", side_effect=fake_ensure), \
                    mock.patch.object(wb_raccoon, "invalidate_overview"), \
                    mock.patch.object(wb_raccoon.time, "sleep",
                                      side_effect=lambda s: rac_sleeps.append(s)):
                res_r = wb_raccoon.keepalive({"accounts_dir": d})
            self.assertEqual(res_r["refreshed"], 3)
            self.assertEqual(rac_sleeps, [4.0, 4.0])

    def test_refresh_401_persists_last_auth_error_without_leaking_last_error(self):
        with tempfile.TemporaryDirectory() as d:
            acct = wb_accounts.Account({
                "uid": "u-401-diag",
                "realm": "cn",
                "accessToken": "tok-old",
                "refreshToken": "rt-old",
            })
            acct.save(d)

            with mock.patch.object(
                wb_accounts, "http_json",
                side_effect=RuntimeError("HTTP 401 Unauthorized: upstream token expired detail"),
            ):
                ok = acct.refresh()
            self.assertFalse(ok)
            self.assertTrue(acct.auth_failed_401)
            self.assertIn("upstream token expired detail", acct.last_error_detail)

            reloaded = wb_accounts.AccountPool(d).load()[0]
            pub = reloaded.public()
            self.assertEqual(pub["lastError"], "")
            self.assertIn("HTTP 401 Unauthorized", pub["lastAuthError"])
            self.assertIsNotNone(pub["lastAuthErrorAt"])

            # Verify refresh success clears lastAuthError on disk
            with mock.patch.object(
                wb_accounts, "http_json",
                return_value={"data": {"accessToken": "tok-new", "refreshToken": "rt-new"}},
            ):
                ok2 = reloaded.refresh()
            self.assertTrue(ok2)
            reloaded2 = wb_accounts.AccountPool(d).load()[0]
            self.assertIsNone(reloaded2.public()["lastAuthError"])
            self.assertIsNone(reloaded2.public()["lastAuthErrorAt"])

    def _make_http_error(self, code, msg, body_text, www_authenticate=""):
        hdrs = email.message.Message()
        if www_authenticate:
            hdrs["WWW-Authenticate"] = www_authenticate
        return urllib.error.HTTPError(
            "https://copilot.tencent.com/v2/plugin/auth/token/refresh",
            code,
            msg,
            hdrs,
            io.BytesIO(body_text.encode("utf-8")),
        )

    def test_refresh_http_401_preserves_www_authenticate_and_body(self):
        with tempfile.TemporaryDirectory() as d:
            acct = wb_accounts.Account({
                "uid": "u-http401-hdr",
                "realm": "cn",
                "accessToken": "tok-old",
                "refreshToken": "rt-old",
            })
            acct.save(d)
            err = self._make_http_error(
                401,
                "Unauthorized",
                '{"error":"session_revoked","error_description":"kicked"}',
                www_authenticate='Bearer realm="copilot", error="invalid_token"',
            )
            with mock.patch.object(wb_accounts, "http_json", side_effect=err):
                self.assertFalse(acct.refresh())
            self.assertTrue(acct.auth_failed_401)
            reloaded = wb_accounts.AccountPool(d).load()[0]
            auth_err = reloaded.public()["lastAuthError"]
            self.assertIn("www-authenticate:", auth_err)
            self.assertIn("invalid_token", auth_err)
            self.assertIn("session_revoked", auth_err)

    def test_refresh_http_401_detects_invalid_grant_in_body(self):
        with tempfile.TemporaryDirectory() as d:
            acct = wb_accounts.Account({
                "uid": "u-http401-ig",
                "realm": "cn",
                "accessToken": "tok-old",
                "refreshToken": "rt-old",
            })
            acct.save(d)
            err = self._make_http_error(
                401,
                "Unauthorized",
                '{"error":"invalid_grant","error_description":"refresh token revoked"}',
            )
            with mock.patch.object(wb_accounts, "http_json", side_effect=err):
                self.assertFalse(acct.refresh())
            self.assertTrue(acct.refresh_revoked)
            self.assertTrue(acct.auth_failed_401)
            reloaded = wb_accounts.AccountPool(d).load()[0]
            self.assertTrue(reloaded.refresh_revoked)
            self.assertIn("invalid_grant", reloaded.public()["lastAuthError"])

    def test_refresh_bare_html_401_without_challenge_does_not_mark_expired(self):
        with tempfile.TemporaryDirectory() as d:
            acct = wb_accounts.Account({
                "uid": "u-http401-html",
                "realm": "cn",
                "accessToken": "tok-old",
                "refreshToken": "rt-old",
            })
            acct.save(d)
            err = self._make_http_error(
                401,
                "Unauthorized",
                "<html><body>401 Unauthorized openresty</body></html>",
            )
            with mock.patch.object(wb_accounts, "http_json", side_effect=err):
                self.assertFalse(acct.refresh())
            self.assertFalse(acct.token_expired)
            self.assertFalse(acct.auth_failed_401)
            self.assertIn("openresty", acct.last_error)
            reloaded = wb_accounts.AccountPool(d).load()[0]
            self.assertIsNone(reloaded.public()["lastAuthError"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
