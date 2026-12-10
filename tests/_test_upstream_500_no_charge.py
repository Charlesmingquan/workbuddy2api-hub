# -*- coding: utf-8 -*-
"""Behavioral tests for stateless upstream 500 handling and 60s token refresh (PR #94)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_proxy


class _FakeTimer:
    def __init__(self, interval, fn):
        self.interval = interval
        self.fn = fn
        self.daemon = False
        self.started = False

    def start(self):
        self.started = True


class _FakeAccount:
    def __init__(self, uid="u-oauth-500", *, is_api_key=False, refresh_revoked=False,
                 refresh_token="rt-1", refresh_ok=True):
        self.uid = uid
        self.is_api_key = is_api_key
        self.refresh_revoked = refresh_revoked
        self.refresh_token = refresh_token
        self._refresh_ok = refresh_ok
        self.refresh_calls = 0
        self.save_dirs = []

    def refresh(self):
        self.refresh_calls += 1
        return self._refresh_ok

    def save(self, directory):
        self.save_dirs.append(directory)


class Schedule500TokenRefreshTests(unittest.TestCase):
    def setUp(self):
        wb_proxy._TOKEN_REFRESH_500_PENDING.clear()

    def tearDown(self):
        wb_proxy._TOKEN_REFRESH_500_PENDING.clear()

    def test_schedules_60s_daemon_timer_and_saves_on_success(self):
        acc = _FakeAccount(uid="u-ok-500", refresh_ok=True)
        timers = []

        def make_timer(interval, fn):
            t = _FakeTimer(interval, fn)
            timers.append(t)
            return t

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_proxy, "ACCOUNTS_DIR", d), \
                mock.patch("wb_proxy.threading.Timer", side_effect=make_timer):
            scheduled = wb_proxy.schedule_500_token_refresh(acc)
            self.assertTrue(scheduled)
            self.assertEqual(len(timers), 1)
            self.assertEqual(timers[0].interval, 60.0)
            self.assertTrue(timers[0].daemon)
            self.assertTrue(timers[0].started)
            # Second call within 5 min dedup window is skipped.
            self.assertFalse(wb_proxy.schedule_500_token_refresh(acc))
            self.assertEqual(len(timers), 1)

            # Fire the timer callback inside the mocked ACCOUNTS_DIR context.
            timers[0].fn()

        self.assertEqual(acc.refresh_calls, 1)
        self.assertEqual(acc.save_dirs, [d])

    def test_does_not_save_when_refresh_fails_and_not_revoked(self):
        acc = _FakeAccount(uid="u-fail-500", refresh_ok=False)
        timers = []

        def make_timer(interval, fn):
            t = _FakeTimer(interval, fn)
            timers.append(t)
            return t

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_proxy, "ACCOUNTS_DIR", d), \
                mock.patch("wb_proxy.threading.Timer", side_effect=make_timer):
            self.assertTrue(wb_proxy.schedule_500_token_refresh(acc))
            timers[0].fn()

        self.assertEqual(acc.refresh_calls, 1)
        self.assertEqual(acc.save_dirs, [])

    def test_skips_non_refreshable_accounts(self):
        cases = [
            _FakeAccount(uid="u-apikey", is_api_key=True),
            _FakeAccount(uid="u-revoked", refresh_revoked=True),
            _FakeAccount(uid="u-no-rt", refresh_token=""),
        ]
        with mock.patch("wb_proxy.threading.Timer") as timer_mock:
            for acc in cases:
                self.assertFalse(wb_proxy.schedule_500_token_refresh(acc))
            self.assertFalse(wb_proxy.schedule_500_token_refresh(None))
        timer_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
