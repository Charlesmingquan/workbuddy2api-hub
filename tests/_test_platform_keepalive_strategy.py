# -*- coding: utf-8 -*-
"""CN Linux 5.11.8 vs Windows platform keepalive strategy tests."""
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_accounts
import wb_identity
import wb_scheduler
import wb_settings


def _jwt(uid, iat, exp):
    def part(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return part({"alg": "none"}) + "." + part({"sub": uid, "iat": int(iat), "exp": int(exp)}) + "."


def _account(directory, uid, iat, exp, product="workbuddy", realm="cn"):
    acct = wb_accounts.Account({
        "uid": uid,
        "realm": realm,
        "product": product,
        "accessToken": _jwt(uid, iat, exp),
        "refreshToken": "rt-" + uid,
        "expiresAt": int(exp),
        "enabled": True,
    })
    acct.accounts_dir = directory
    return acct


class CnPlatformStrategyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def test_platform_strategies_are_mutually_exclusive(self):
        win = wb_identity.cn_platform_strategy(self.dir)
        self.assertEqual(win["mode"], "windows")
        self.assertTrue(win["device_token"])
        self.assertEqual(win["token_keepalive"]["idle_hours"], 24)

        wb_settings.set_upstream_config(self.dir, {"client_platform": "linux"})
        lin = wb_identity.cn_platform_strategy(self.dir)
        self.assertEqual(lin["mode"], "linux")
        self.assertFalse(lin["device_token"])
        self.assertFalse(lin["session_heartbeat"])
        self.assertEqual(lin["token_keepalive"]["lead_hours"], 24)
        self.assertEqual(lin["token_keepalive"]["idle_hours"], 24)

    def test_linux_keepalive_uses_24h_idle_and_expiry_lead(self):
        wb_settings.set_upstream_config(self.dir, {"client_platform": "linux"})
        now = 1_800_000_000
        stale = _account(self.dir, "u-lin-stale", now - 25 * 3600, now + 20 * 86400)
        fresh = _account(self.dir, "u-lin-fresh", now - 3600, now + 20 * 86400)
        near = _account(self.dir, "u-lin-near", now - 3600, now + 2 * 3600)
        self.assertTrue(wb_scheduler.keepalive_due_for_account(stale, now=now))
        self.assertFalse(wb_scheduler.keepalive_due_for_account(fresh, now=now))
        self.assertTrue(wb_scheduler.keepalive_due_for_account(near, now=now))

    def test_windows_uses_same_24h_cadence(self):
        now = 1_800_000_000
        stale = _account(self.dir, "u-win-stale", now - 25 * 3600, now + 20 * 86400)
        fresh = _account(self.dir, "u-win-fresh", now - 3600, now + 20 * 86400)
        near = _account(self.dir, "u-win-near", now - 3600, now + 2 * 3600)
        self.assertTrue(wb_scheduler.keepalive_due_for_account(stale, now=now))
        self.assertFalse(wb_scheduler.keepalive_due_for_account(fresh, now=now))
        self.assertTrue(wb_scheduler.keepalive_due_for_account(near, now=now))

    def test_windows_strategy_enables_heartbeat_by_default(self):
        cfg = wb_settings.session_heartbeat_config(self.dir)
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["interval_seconds"], 30)
        self.assertTrue(wb_identity.cn_platform_strategy(self.dir)["session_heartbeat"])
        pool = wb_accounts.AccountPool(self.dir)
        acct = _account(self.dir, "u-hb-win", time.time() - 60, time.time() + 3600)
        pool.add(acct)
        sched = wb_scheduler.Scheduler(pool)
        with mock.patch.object(acct, "send_session_heartbeat",
                               return_value={"ok": True, "state": "active"}) as mocked:
            done = sched._run_session_heartbeats(time.time())
        self.assertEqual(done, 1)
        mocked.assert_called_once()

    def test_linux_skips_session_heartbeat(self):
        wb_settings.set_upstream_config(self.dir, {"client_platform": "linux"})
        pool = wb_accounts.AccountPool(self.dir)
        acct = _account(self.dir, "u-hb-linux", time.time() - 60, time.time() + 3600)
        pool.add(acct)
        sched = wb_scheduler.Scheduler(pool)
        with mock.patch("wb_settings.session_heartbeat_config",
                        return_value={"enabled": True, "cn_only": True, "interval_seconds": 300}), \
             mock.patch.object(acct, "send_session_heartbeat",
                               return_value={"ok": True, "state": "active"}) as mocked:
            done = sched._run_session_heartbeats(time.time())
        self.assertEqual(done, 0)
        mocked.assert_not_called()

    def test_windows_missing_device_token_sends_unavailable_error(self):
        acct = _account(self.dir, "u-win-no-token", time.time() - 60, time.time() + 3600)
        headers = acct.headers(purpose="chat", model="x")
        self.assertNotIn("X-Device-Token", headers)
        self.assertEqual(headers.get("X-Device-Token-Error"),
                         wb_identity.WINDOWS_DEVICE_TOKEN_UNAVAILABLE)

    def test_linux_login_omits_presence_headers_even_if_heartbeat_on(self):
        wb_settings.set_upstream_config(self.dir, {"client_platform": "linux"})
        wb_settings.set_session_heartbeat_config(self.dir, {
            "enabled": True, "interval_seconds": 300, "cn_only": True,
        })
        pool = wb_accounts.AccountPool(self.dir)
        seen = []

        def fake_http_json(url, data=None, method="GET", headers=None, **kwargs):
            seen.append(dict(headers or {}))
            return {"code": 0, "data": {"state": "st-linux", "authUrl": "https://example.invalid/auth"}}

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json):
            pool._start_login("cn", "CLI", "", "", False)
        self.assertEqual(len(seen), 1)
        headers = seen[0]
        self.assertNotIn("X-Device-Id", headers)
        self.assertNotIn("X-Channel-Device-Id", headers)
        self.assertNotIn("X-Device-Token", headers)
        self.assertEqual(headers.get("X-Device-Token-Error"), wb_identity.LINUX_DEVICE_TOKEN_ERROR)


if __name__ == "__main__":
    unittest.main()
