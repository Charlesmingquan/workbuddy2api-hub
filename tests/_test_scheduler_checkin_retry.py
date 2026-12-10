# -*- coding: utf-8 -*-
"""Behavioral tests for single transient retry in CN scheduled check-in (PR #94)."""
import os
import random
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_scheduler as S


class _FakeAcc:
    def __init__(self, uid="u-cn-retry-1", results=None, ban_on_first=False):
        self.uid = uid
        self.realm = "cn"
        self.account_banned = False
        self._results = list(results or [])
        self._ban_on_first = ban_on_first
        self.calls = 0

    def task_active(self):
        return True

    def can_checkin(self):
        return True

    def can_report_activity(self):
        return False

    def can_travel(self):
        return False

    def checkin(self, trigger="unknown"):
        self.calls += 1
        if self.calls == 1 and self._ban_on_first:
            self.account_banned = True
        return self._results.pop(0)


class _FakePool:
    def __init__(self, acc):
        self.accounts = [acc]


class CheckinTransientRetryTests(unittest.TestCase):
    def _make_scheduler(self, acc):
        sched = S.Scheduler(_FakePool(acc))
        sched.log = lambda *a, **k: None
        sched.keepalive_hours = []
        sched.checkin_hours = list(range(24))
        sched.travel_hours = []
        sched.codearts_checkin_hours = []
        sched.raccoon_checkin_hours = []
        sched.cat_hours = []
        sched._daily_activity_on = lambda: False
        sched._checkin_delay = lambda: 0.0
        return sched

    def _run_cn_checkin(self, acc):
        sched = self._make_scheduler(acc)
        with mock.patch("wb_scheduler.time.sleep") as sleep_mock, \
                mock.patch("wb_scheduler.random.uniform", return_value=7.5) as rand_mock:
            sched._run_cycle(cn_rewards=("checkin",))
        return sleep_mock, rand_mock

    def test_transient_errors_retry_once_and_succeed(self):
        for err in ("请求处理中，请勿重复操作", "HTTP 429 too many requests", "request timeout"):
            with self.subTest(err=err):
                acc = _FakeAcc(results=[{"ok": False, "error": err}, {"ok": True, "msg": "ok"}])
                sleep_mock, rand_mock = self._run_cn_checkin(acc)
                self.assertEqual(acc.calls, 2)
                rand_mock.assert_called_once_with(5.0, 10.0)
                self.assertIn(mock.call(7.5), sleep_mock.call_args_list)

    def test_transient_retry_stops_after_one_retry_when_still_failing(self):
        acc = _FakeAcc(results=[
            {"ok": False, "error": "稍后重试"},
            {"ok": False, "error": "稍后重试"},
            {"ok": True, "msg": "should not reach"},
        ])
        sleep_mock, _ = self._run_cn_checkin(acc)
        self.assertEqual(acc.calls, 2)
        self.assertIn(mock.call(7.5), sleep_mock.call_args_list)

    def test_non_transient_error_does_not_retry(self):
        acc = _FakeAcc(results=[{"ok": False, "error": "invalid token"}])
        sleep_mock, rand_mock = self._run_cn_checkin(acc)
        self.assertEqual(acc.calls, 1)
        rand_mock.assert_not_called()
        self.assertNotIn(mock.call(7.5), sleep_mock.call_args_list)

    def test_banned_account_does_not_retry(self):
        acc = _FakeAcc(results=[{"ok": False, "error": "HTTP 429"}], ban_on_first=True)
        sleep_mock, rand_mock = self._run_cn_checkin(acc)
        self.assertEqual(acc.calls, 1)
        rand_mock.assert_not_called()
        self.assertNotIn(mock.call(7.5), sleep_mock.call_args_list)


if __name__ == "__main__":
    unittest.main()
