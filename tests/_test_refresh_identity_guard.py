# -*- coding: utf-8 -*-
"""Refresh identity guard and dead-session phrase handling.

Run with: python tests/_test_refresh_identity_guard.py
"""
import base64
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts


def _b64(obj):
    raw = json.dumps(obj).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _jwt(sub, exp=None):
    payload = {"sub": sub}
    if exp is not None:
        payload["exp"] = exp
    return "%s.%s.sig" % (_b64({"alg": "none", "typ": "JWT"}), _b64(payload))


class RefreshIdentityGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_http_json = wb_accounts.http_json

    def tearDown(self):
        wb_accounts.http_json = self._old_http_json
        self.tmp.cleanup()

    def _account(self, uid="uid-A"):
        path = os.path.join(self.tmp.name, "acc.json")
        acc = wb_accounts.Account({
            "uid": uid,
            "accessToken": _jwt(uid, time.time() + 3600),
            "refreshToken": "rt-orig",
            "expiresAt": time.time() + 3600,
            "realm": "intl",
            "domain": "auth.workbuddy.test",
        }, path=path)
        return acc, path

    def test_identity_mismatch_rejected_and_persisted(self):
        acc, path = self._account("uid-A")
        orig_access = acc.access_token

        def fake_http_json(*args, **kwargs):
            return {"data": {"accessToken": _jwt("uid-B", time.time() + 3600),
                             "refreshToken": "rt-new"}}

        wb_accounts.http_json = fake_http_json
        self.assertFalse(acc.refresh())
        self.assertTrue(acc.refresh_identity_mismatch)
        self.assertTrue(acc.token_expired)
        # 拒绝写入：原凭证保持不动
        self.assertEqual(acc.access_token, orig_access)
        self.assertEqual(acc.refresh_token, "rt-orig")
        self.assertIn("identity mismatch", acc.last_error_detail)

        # 持久化后重新加载仍然记得（save 按 uid 命名文件）
        saved = os.path.join(self.tmp.name, "uid-A.json")
        self.assertTrue(os.path.exists(saved), saved)
        reloaded = wb_accounts.Account(json.load(open(saved, encoding="utf-8")), path=saved)
        self.assertTrue(reloaded.refresh_identity_mismatch)
        self.assertTrue(reloaded.token_expired)

        # 已确认 mismatch 后不再自动重刷
        calls = {"n": 0}

        def counting(*a, **k):
            calls["n"] += 1
            return {"data": {"accessToken": _jwt("uid-A", time.time() + 3600)}}

        wb_accounts.http_json = counting
        self.assertFalse(acc.refresh())
        self.assertEqual(calls["n"], 0)

    def test_same_identity_refresh_ok(self):
        acc, _path = self._account("uid-A")

        def fake_http_json(*args, **kwargs):
            return {"data": {"accessToken": _jwt("uid-A", time.time() + 7200),
                             "refreshToken": "rt-new"}}

        wb_accounts.http_json = fake_http_json
        self.assertTrue(acc.refresh())
        self.assertFalse(acc.refresh_identity_mismatch)
        self.assertFalse(acc.token_expired)
        self.assertEqual(acc.refresh_token, "rt-new")

    def test_session_phrases_are_refresh_dead(self):
        for phrase in ("session expired", "session not found",
                       "offline user session not found", "session inactive",
                       "invalid session", "token is not active",
                       "refresh token expired", "refresh_token_expired"):
            self.assertTrue(wb_accounts.is_refresh_revoked_error(phrase), phrase)
        self.assertFalse(wb_accounts.is_refresh_revoked_error("HTTP 502 Bad Gateway"))

    def test_auth_failure_text_session_phrases(self):
        self.assertTrue(wb_accounts._auth_failure_text("HTTP 400 session expired"))
        self.assertTrue(wb_accounts._auth_failure_text("offline user session not found"))
        self.assertFalse(wb_accounts._auth_failure_text("HTTP 400 invalid parameter"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
