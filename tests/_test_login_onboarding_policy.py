"""Tests for default login outbound identity, re-login preservation, and warm-up deprioritization."""

import base64
import concurrent.futures
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_accounts
import wb_management_accounts
import wb_management_settings
import wb_proxy
import wb_settings


def _fake_jwt(sub, iss="https://copilot.tencent.com", exp=4102444800):
    def _b64(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return "%s.%s.sig" % (_b64({"alg": "HS256"}), _b64({"sub": sub, "iss": iss, "exp": exp}))


class SettingsOnboardingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_defaults_preserve_existing_behavior(self):
        self.assertEqual(
            wb_settings.default_login_products(self.tmp.name),
            {"cn": "workbuddy", "intl": "workbuddy"},
        )
        self.assertEqual(wb_settings.default_login_product(self.tmp.name, "cn"), "workbuddy")
        self.assertEqual(wb_settings.default_login_product(self.tmp.name, "intl"), "workbuddy")
        self.assertEqual(wb_settings.login_warmup_minutes(self.tmp.name), 0)

    def test_partial_update_and_validation(self):
        saved = wb_settings.set_default_login_products(self.tmp.name, {"cn": "vscode"})
        self.assertEqual(saved, {"cn": "vscode", "intl": "workbuddy"})
        saved2 = wb_settings.set_default_login_products(self.tmp.name, {"intl": "cli"})
        self.assertEqual(saved2, {"cn": "vscode", "intl": "cli"})

        with self.assertRaises(ValueError):
            wb_settings.set_default_login_products(self.tmp.name, {"codearts": "vscode"})
        with self.assertRaises(ValueError):
            wb_settings.set_default_login_products(self.tmp.name, {"cn": "bogus"})
        with self.assertRaises(ValueError):
            wb_settings.set_default_login_products(self.tmp.name, ["vscode"])

        self.assertEqual(wb_settings.set_login_warmup_minutes(self.tmp.name, 360), 360)
        self.assertEqual(wb_settings.login_warmup_minutes(self.tmp.name), 360)
        self.assertEqual(wb_settings.set_login_warmup_minutes(self.tmp.name, 0), 0)
        self.assertEqual(wb_settings.login_warmup_minutes(self.tmp.name), 0)
        for bad in (True, False, -1, 10081, 1.5, "60", None):
            with self.assertRaises(ValueError):
                wb_settings.set_login_warmup_minutes(self.tmp.name, bad)


class AccountPoolIdentityAndWarmupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pool = wb_accounts.AccountPool(self.tmp.name)

    def test_new_account_uses_per_realm_default_product(self):
        wb_settings.set_default_login_products(self.tmp.name, {"cn": "vscode", "intl": "cli"})
        self.pool.add(wb_accounts.Account({
            "uid": "u-cn-1", "realm": "cn", "accessToken": _fake_jwt("u-cn-1"),
        }))
        self.pool.add(wb_accounts.Account({
            "uid": "u-intl-1", "realm": "intl",
            "accessToken": _fake_jwt("u-intl-1", iss="https://www.workbuddy.ai"),
        }))
        self.assertEqual(self.pool.get("u-cn-1").product, "vscode")
        self.assertEqual(self.pool.get("u-intl-1").product, "cli")

    def test_explicit_product_overrides_default_and_existing(self):
        wb_settings.set_default_login_products(self.tmp.name, {"cn": "vscode"})
        self.pool.add(wb_accounts.Account({
            "uid": "u-cn-2", "realm": "cn", "accessToken": _fake_jwt("u-cn-2"), "product": "cli",
        }))
        self.assertEqual(self.pool.get("u-cn-2").product, "cli")

        # Re-login without explicit product keeps saved "cli".
        self.pool.add(wb_accounts.Account({
            "uid": "u-cn-2", "realm": "cn", "accessToken": _fake_jwt("u-cn-2"),
        }))
        self.assertEqual(self.pool.get("u-cn-2").product, "cli")

        # Invalid product string does not override saved "cli".
        self.pool.add(wb_accounts.Account({
            "uid": "u-cn-2", "realm": "cn", "accessToken": _fake_jwt("u-cn-2"), "product": "bogus",
        }))
        self.assertEqual(self.pool.get("u-cn-2").product, "cli")

        # Explicit valid product switches existing account.
        self.pool.add(wb_accounts.Account({
            "uid": "u-cn-2", "realm": "cn", "accessToken": _fake_jwt("u-cn-2"), "product": "workbuddy",
        }))
        self.assertEqual(self.pool.get("u-cn-2").product, "workbuddy")

    def test_static_api_key_ignores_default_login_product(self):
        wb_settings.set_default_login_products(self.tmp.name, {"cn": "vscode"})
        self.pool.add(wb_accounts.Account({
            "uid": "apikey-static1", "realm": "cn",
            "accessToken": "ck_static1.secretvalue", "source": wb_accounts.SOURCE_API_KEY,
        }))
        self.assertEqual(self.pool.get("apikey-static1").product, "workbuddy")

    def test_relogin_still_respects_account_banned(self):
        self.pool.add(wb_accounts.Account({
            "uid": "u-ban-1", "realm": "cn", "accessToken": _fake_jwt("u-ban-1"),
            "product": "vscode", "accountBanned": True, "enabled": False,
        }))
        self.pool.add(wb_accounts.Account({
            "uid": "u-ban-1", "realm": "cn", "accessToken": _fake_jwt("u-ban-1"), "enabled": True,
        }))
        stored = self.pool.get("u-ban-1")
        self.assertTrue(stored.account_banned)
        self.assertFalse(stored.enabled)
        self.assertFalse(stored.tasks_enabled)
        self.assertEqual(stored.product, "vscode")

    def test_pick_prefers_mature_accounts_fallback_and_auto_promote(self):
        now = time.time()
        mature1 = wb_accounts.Account({
            "uid": "m-1", "realm": "cn", "accessToken": _fake_jwt("m-1"), "enabled": True,
        })
        mature2 = wb_accounts.Account({
            "uid": "m-2", "realm": "cn", "accessToken": _fake_jwt("m-2"), "enabled": True,
        })
        warm = wb_accounts.Account({
            "uid": "w-1", "realm": "cn", "accessToken": _fake_jwt("w-1"),
            "enabled": True, "warmupUntil": now + 3600, "weight": 10,
        })
        self.pool.add(warm)
        self.pool.add(mature1)
        self.pool.add(mature2)

        # Even though warm has weight=10 and sits first, mature accounts win every pick.
        picked = [self.pool.pick(realm="cn").uid for _ in range(10)]
        self.assertNotIn("w-1", picked)
        self.assertIn("m-1", picked)
        self.assertIn("m-2", picked)

        # When all mature accounts are excluded/cooling, warm serves as automatic fallback.
        fallback = self.pool.pick(realm="cn", exclude={"m-1", "m-2"})
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback.uid, "w-1")

        # Clearing warmup early immediately promotes w-1 back to normal (weight=10 wins).
        pub = self.pool.set_warmup_until("w-1", 0)
        self.assertFalse(pub["warmingUp"])
        self.assertEqual(pub["warmupRemainingSeconds"], 0)
        self.assertEqual(self.pool.pick(realm="cn").uid, "w-1")

        # Expired warmupUntil also auto-promotes without any manual toggle.
        self.pool.set_warmup_until("w-1", now - 5)
        self.assertFalse(self.pool.get("w-1").in_login_warmup())
        self.assertEqual(self.pool.pick(realm="cn").uid, "w-1")

    def test_pick_for_session_expiring_today_first_skips_warming(self):
        now = time.time()
        exp_soon = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now + 3600))
        exp_later = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now + 7200))
        self.pool.expiring_today_first = True

        warm_today = wb_accounts.Account({
            "uid": "wt-1", "realm": "cn", "accessToken": _fake_jwt("wt-1"),
            "enabled": True, "warmupUntil": now + 3600,
            "credits": {"remain": 100, "size": 100, "packages": [
                {"remain": 100, "expire_time": exp_soon},
            ]},
        })
        mature_today = wb_accounts.Account({
            "uid": "mt-1", "realm": "cn", "accessToken": _fake_jwt("mt-1"),
            "enabled": True,
            "credits": {"remain": 100, "size": 100, "packages": [
                {"remain": 100, "expire_time": exp_later},
            ]},
        })
        self.pool.add(warm_today)
        self.pool.add(mature_today)

        picked = self.pool.pick_for_session(realm="cn", session_key="sess-exp-1")
        self.assertIsNotNone(picked)
        self.assertEqual(picked.uid, "mt-1")

        # Fallback to warming account when mature account is excluded/unavailable.
        fallback = self.pool.pick_for_session(
            realm="cn", session_key="sess-exp-2", exclude={"mt-1"}
        )
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback.uid, "wt-1")

        # Explicit Go parity check for diskEmbeddingRows WarmupUntil.
        go_path = os.path.join(ROOT, "gateway", "cmd", "wb-gateway", "disk_providers.go")
        with open(go_path, encoding="utf-8") as fh:
            go_src = fh.read()
        self.assertIn("WarmupUntil: int64(info.WarmupUntil)", go_src)

    def test_pick_30_threads_concurrent_mixed_mature_and_warming(self):
        now = time.time()
        for i in range(5):
            self.pool.add(wb_accounts.Account({
                "uid": "cm-%d" % i, "realm": "cn", "accessToken": _fake_jwt("cm-%d" % i), "enabled": True,
            }))
        for i in range(5):
            self.pool.add(wb_accounts.Account({
                "uid": "cw-%d" % i, "realm": "cn", "accessToken": _fake_jwt("cw-%d" % i),
                "enabled": True, "warmupUntil": now + 3600,
            }))
        n = 30
        barrier = threading.Barrier(n)
        seen = []
        lock = threading.Lock()

        def worker(_):
            barrier.wait()
            for _ in range(10):
                acct = self.pool.pick(realm="cn")
                with lock:
                    seen.append(acct.uid)

        with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
            list(ex.map(worker, range(n)))

        self.assertEqual(len(seen), n * 10)
        self.assertTrue(all(uid.startswith("cm-") for uid in seen))


class _FakeResp(object):
    def __init__(self, obj):
        self._raw = json.dumps(obj).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class PollLoginOnboardingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pool = wb_accounts.AccountPool(self.tmp.name)

    def _seed_login(self, state, realm="cn", product="", warmup_minutes=None):
        entry = {
            "realm": realm, "platform": "CLI", "proxy_slot": "", "proxy_url": "",
            "auto_slot": False, "created": 1e12,
        }
        if product:
            entry["product"] = product
        if warmup_minutes is not None:
            entry["warmup_minutes"] = warmup_minutes
        self.pool.logins[state] = entry

    def _poll_with_token(self, state, uid, nickname="Tester"):
        tok = _fake_jwt(uid)
        token_resp = {"code": 0, "data": {
            "accessToken": tok, "refreshToken": "rt-" + uid, "domain": "copilot.tencent.com",
        }}
        profile_resp = _FakeResp({"code": 0, "data": {"nickname": nickname}})
        with mock.patch.object(wb_accounts, "http_json", return_value=token_resp), \
             mock.patch("urllib.request.urlopen", return_value=profile_resp), \
             mock.patch.object(wb_accounts.Account, "checkin") as mock_checkin:
            res = self.pool.poll_login(state)
        return res, mock_checkin

    def test_start_login_records_overrides_and_validates(self):
        def fake_start(realm, platform, slot_id, proxy_url, auto_slot):
            self.pool.logins["st-1"] = {
                "realm": realm, "platform": platform, "proxy_slot": slot_id,
                "proxy_url": proxy_url, "auto_slot": auto_slot, "created": 1e12,
            }
            return {"state": "st-1", "authUrl": "https://auth.example/1",
                    "realm": realm, "platform": platform}

        self.pool._start_login = mock.Mock(side_effect=fake_start)
        started = self.pool.start_login(
            realm="cn", platform="CLI", product="vscode", warmup_minutes=360
        )
        self.pool._start_login.assert_called_once_with("cn", "CLI", "", "", False)
        self.assertEqual(started["product"], "vscode")
        self.assertEqual(started["warmupMinutes"], 360)
        self.assertEqual(self.pool.logins["st-1"]["warmup_minutes"], 360)

        with self.assertRaises(ValueError):
            self.pool.start_login(realm="cn", product="invalid")
        with self.assertRaises(ValueError):
            self.pool.start_login(realm="cn", warmup_minutes=True)
        with self.assertRaises(ValueError):
            self.pool.start_login(realm="cn", warmup_minutes=-5)

    def test_poll_login_warmup_enables_account_deprioritizes_and_skips_checkin(self):
        wb_settings.set_default_login_products(self.tmp.name, {"cn": "vscode"})
        wb_settings.set_login_warmup_minutes(self.tmp.name, 120)
        self._seed_login("st-wm")
        res, mock_checkin = self._poll_with_token("st-wm", "u-wm-1", "WarmUser")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["warmupMinutes"], 120)
        self.assertEqual(res["account"]["product"], "vscode")
        self.assertTrue(res["account"]["enabled"])
        self.assertTrue(res["account"]["tasksEnabled"])
        self.assertTrue(res["account"]["warmingUp"])
        self.assertGreater(res["account"]["warmupRemainingSeconds"], 7000)
        mock_checkin.assert_not_called()

    def test_poll_login_per_login_zero_overrides_global_warmup(self):
        wb_settings.set_login_warmup_minutes(self.tmp.name, 360)
        self._seed_login("st-zero", product="cli", warmup_minutes=0)
        res, mock_checkin = self._poll_with_token("st-zero", "u-z-1", "FastUser")
        self.assertEqual(res["status"], "ok")
        self.assertNotIn("warmupMinutes", res)
        self.assertEqual(res["account"]["product"], "cli")
        self.assertTrue(res["account"]["enabled"])
        self.assertFalse(res["account"]["warmingUp"])
        mock_checkin.assert_called_once_with(trigger="account_add")

    def test_poll_login_relogin_preserves_product_added_at_and_refreshes_warmup(self):
        old_added = 1700000000.0
        self.pool.add(wb_accounts.Account({
            "uid": "u-keep-1", "realm": "cn", "accessToken": _fake_jwt("u-keep-1"),
            "product": "cli", "addedAt": old_added, "enabled": True,
        }))
        self._seed_login("st-re", warmup_minutes=60)
        res, mock_checkin = self._poll_with_token("st-re", "u-keep-1", "KeepUser")
        stored = self.pool.get("u-keep-1")
        self.assertEqual(stored.product, "cli")
        self.assertEqual(stored.added_at, old_added)
        self.assertTrue(stored.enabled)
        self.assertTrue(stored.in_login_warmup())
        self.assertEqual(res["warmupMinutes"], 60)
        mock_checkin.assert_not_called()

    def test_poll_login_relogin_explicit_zero_clears_existing_warmup_but_omitted_preserves(self):
        future_wu = time.time() + 7200
        self.pool.add(wb_accounts.Account({
            "uid": "u-reset-1", "realm": "cn", "accessToken": _fake_jwt("u-reset-1"),
            "enabled": True, "warmupUntil": future_wu,
        }))
        # Omitted per-login override with global default 0 preserves active warm-up.
        self._seed_login("st-omit")
        res_omit, _ = self._poll_with_token("st-omit", "u-reset-1", "KeepWarm")
        self.assertEqual(res_omit["status"], "ok")
        self.assertTrue(self.pool.get("u-reset-1").in_login_warmup())

        # Explicit warmup_minutes=0 clears the active warm-up.
        self._seed_login("st-clear", warmup_minutes=0)
        res_clear, mock_checkin = self._poll_with_token("st-clear", "u-reset-1", "ClearWarm")
        self.assertEqual(res_clear["status"], "ok")
        self.assertFalse(self.pool.get("u-reset-1").in_login_warmup())
        self.assertEqual(self.pool.get("u-reset-1").warmup_until, 0.0)
        mock_checkin.assert_called_once_with(trigger="account_add")

    def test_normalise_import_row_product_handling(self):
        tok = _fake_jwt("u-imp-1")
        self.assertEqual(wb_accounts.normalise_import_row({"accessToken": tok, "product": "vsc"})["product"], "vscode")
        self.assertNotIn("product", wb_accounts.normalise_import_row({"accessToken": tok}))
        self.assertNotIn("product", wb_accounts.normalise_import_row({"accessToken": tok, "product": "invalid"}))


class ManagementRoutesOnboardingTest(unittest.TestCase):
    class _FakeHandler(object):
        def __init__(self):
            self.captured = None

        def _json(self, code, obj):
            self.captured = (code, obj)
            return self.captured

        def _error(self, code, message, err_type="server_error"):
            self.captured = (code, {"error": message, "type": err_type})
            return self.captured

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_settings_save_and_validation(self):
        app = mock.Mock()
        app.ACCOUNTS_DIR = self.tmp.name

        reply = {}
        err = wb_management_settings._identity_and_daily_tasks(
            app, self._FakeHandler(),
            {"default_login_products": {"cn": "vscode"}, "login_warmup_minutes": 360},
            reply,
        )
        self.assertIs(err, wb_management_settings._CONTINUE)
        self.assertEqual(reply["default_login_products"], {"cn": "vscode", "intl": "workbuddy"})
        self.assertEqual(reply["login_warmup_minutes"], 360)

        for bad in (True, -1, 10081, "30"):
            h = self._FakeHandler()
            err_bad = wb_management_settings._identity_and_daily_tasks(
                app, h, {"login_warmup_minutes": bad}, {},
            )
            self.assertEqual(err_bad[0], 400)

    def test_login_start_and_accounts_set_warmup_routes(self):
        pool = mock.Mock()
        pool.start_login.return_value = {
            "state": "abcdefgh1234", "authUrl": "https://auth.example/x",
            "realm": "cn", "platform": "CLI", "product": "vscode", "warmupMinutes": 60,
        }
        h = self._FakeHandler()
        with mock.patch.object(wb_proxy, "POOL", pool), \
             mock.patch.object(wb_proxy, "log", lambda *a, **k: None):
            wb_management_accounts.accounts_login_start(
                wb_proxy, h,
                {"realm": "cn", "product": "VSCODE", "warmupMinutes": 60},
            )
        self.assertEqual(h.captured[0], 200)
        self.assertEqual(pool.start_login.call_args[1]["product"], "vscode")
        self.assertEqual(pool.start_login.call_args[1]["warmup_minutes"], 60)

        pool.reset_mock()
        for bad_wm in (True, -1, 10081, "60"):
            hb = self._FakeHandler()
            with mock.patch.object(wb_proxy, "POOL", pool):
                wb_management_accounts.accounts_login_start(
                    wb_proxy, hb, {"realm": "cn", "warmupMinutes": bad_wm},
                )
            self.assertEqual(hb.captured[0], 400)
            self.assertFalse(pool.start_login.called)

        real_pool = wb_accounts.AccountPool(self.tmp.name)
        real_pool.add(wb_accounts.Account({
            "uid": "u-route-1", "realm": "cn", "accessToken": _fake_jwt("u-route-1"),
            "enabled": True, "warmupUntil": time.time() + 1800,
        }))
        with mock.patch.object(wb_proxy, "POOL", real_pool), \
             mock.patch.object(wb_proxy, "log", lambda *a, **k: None):
            res = wb_management_accounts.accounts_set(wb_proxy, {"uid": "u-route-1", "warmupUntil": 0})
            self.assertFalse(res["account"]["warmingUp"])
            for bad_wu in (-1, float("nan"), float("inf"), float("-inf")):
                with self.assertRaises(wb_management_accounts.AccountRequestError) as cm:
                    wb_management_accounts.accounts_set(wb_proxy, {"uid": "u-route-1", "warmupUntil": bad_wu})
                self.assertEqual(cm.exception.args[0], 400)



class AuthStatePresenceHeaderGateTest(unittest.TestCase):
    """auth/state presence headers must track the session_heartbeat switch."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        wb_accounts.clear_device_token_cache()
        self.addCleanup(wb_accounts.clear_device_token_cache)
        token_file = os.path.join(self.dir, "dt-login.txt")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("v3:login-presence-test-token\n")
        wb_settings.set_upstream_config(self.dir, {"device_token_file": token_file})
        self.pool = wb_accounts.AccountPool(self.dir)

    def _run_login(self, state, uid):
        captured = []

        def fake_http_json(url, data=None, method="GET", headers=None, timeout=30, retries=1, log=None, proxy=""):
            captured.append((url, dict(headers or {})))
            if "auth/state" in url:
                return {"code": 0, "data": {"state": state, "authUrl": "https://example.invalid/auth"}}
            return {"code": 0, "data": {
                "accessToken": _fake_jwt(uid), "refreshToken": "rt-" + uid,
                "domain": "copilot.tencent.com",
            }}

        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): return False

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json), \
             mock.patch.object(wb_accounts, "urlopen", side_effect=lambda *a, **k: _Resp(b'{"code":0,"data":{}}')), \
             mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: _Resp(b'{"code":0,"data":{}}')), \
             mock.patch.object(wb_accounts, "jwt_exp", return_value=0), \
             mock.patch.object(wb_accounts.Account, "checkin"):
            self.pool._start_login("cn", "CLI", "", "", False)
            res = self.pool.poll_login(state)
        return res, captured

    def test_cn_login_omits_desktop_presence_headers_when_heartbeat_off(self):
        wb_settings.set_session_heartbeat_config(self.dir, {"enabled": False})
        res, captured = self._run_login("st-gate-off", "u-gate-off")
        self.assertEqual(res["status"], "ok")
        state_hdrs = captured[0][1]
        token_hdrs = captured[1][1]
        self.assertNotIn("X-Device-Id", state_hdrs)
        self.assertNotIn("X-Channel-Device-Id", state_hdrs)
        self.assertNotIn("X-Device-Name", state_hdrs)
        self.assertEqual(state_hdrs.get("X-Device-Token"), "v3:login-presence-test-token")
        self.assertEqual(token_hdrs.get("X-Device-Token"), "v3:login-presence-test-token")
        self.assertNotIn("X-Device-Id", token_hdrs)
        acct = self.pool.get("u-gate-off")
        self.assertIsNotNone(acct)
        self.assertEqual(getattr(acct, "device_id", ""), "")
        with open(acct.path, encoding="utf-8") as fh:
            self.assertNotIn('"deviceId"', fh.read())

    def test_cn_login_sends_presence_headers_only_when_heartbeat_on(self):
        wb_settings.set_session_heartbeat_config(self.dir, {
            "enabled": True, "interval_seconds": 120, "cn_only": True,
        })
        res, captured = self._run_login("st-gate-on", "u-gate-on")
        self.assertEqual(res["status"], "ok")
        state_hdrs = captured[0][1]
        token_hdrs = captured[1][1]
        self.assertIn("X-Device-Id", state_hdrs)
        self.assertEqual(state_hdrs.get("X-Channel-Device-Id"), state_hdrs["X-Device-Id"])
        self.assertIn("X-Device-Name", state_hdrs)
        self.assertNotIn("X-Device-Id", token_hdrs)
        acct = self.pool.get("u-gate-on")
        self.assertEqual(acct.device_id, state_hdrs["X-Device-Id"])
        with open(acct.path, encoding="utf-8") as fh:
            self.assertIn(state_hdrs["X-Device-Id"], fh.read())


if __name__ == "__main__":
    unittest.main()
