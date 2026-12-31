# -*- coding: utf-8 -*-
"""账号校验补齐项测试：refreshExpiresAt、桌面凭据 glob、上游账号信息、
设备码登录、Web 会话 Cookie。
"""
import base64
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts
import wb_management_accounts
import wb_web_session


def _jwt(uid, exp=None):
    def b64(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).rstrip(b"=").decode("ascii")
    payload = {"sub": uid}
    if exp is not None:
        payload["exp"] = int(exp)
    return b64({"alg": "none"}) + "." + b64(payload) + "."


class _Resp(object):
    def __init__(self, status=200, body=b"{}", headers=None):
        self.status = status
        self._body = body
        self.headers = headers or _Headers()

    def read(self):
        return self._body

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _Headers(object):
    def __init__(self, cookies=None):
        self._cookies = cookies or []

    def get_all(self, name):
        return self._cookies if str(name).lower() == "set-cookie" else []


class RefreshExpiryTests(unittest.TestCase):
    def test_parse_public_and_refresh_precheck(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "u1.json")
            acct = wb_accounts.Account({
                "uid": "u1", "accessToken": _jwt("u1", now + 3600),
                "refreshToken": "rt", "expiresAt": now + 3600,
                "refreshExpiresAt": int((now + 7200) * 1000),
            }, path=path)
            self.assertEqual(int(acct.refresh_expires_at), int(now + 7200))
            pub = acct.public()
            self.assertFalse(pub["refreshExpired"])
            self.assertFalse(pub["nonRenewable"])

            acct.refresh_expires_at = int(now - 10)
            pub = acct.public()
            self.assertTrue(pub["refreshExpired"])
            self.assertTrue(pub["nonRenewable"])
            # 本地已过期：不发请求，直接拒绝续期
            old = wb_accounts.http_json
            wb_accounts.http_json = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not call upstream"))
            try:
                self.assertFalse(acct.refresh())
            finally:
                wb_accounts.http_json = old

    def test_refresh_success_updates_expiry(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            acct = wb_accounts.Account({
                "uid": "u1", "accessToken": _jwt("u1", now + 3600),
                "refreshToken": "rt", "expiresAt": now + 3600,
                "refreshExpiresAt": now + 7200,
            }, path=os.path.join(tmp, "u1.json"))
            old = wb_accounts.http_json

            def fake(url, **kw):
                return {"data": {
                    "accessToken": _jwt("u1", now + 3600),
                    "refreshToken": "rt2",
                    "refreshExpiresAt": int((now + 14400) * 1000),
                }}

            wb_accounts.http_json = fake
            try:
                self.assertTrue(acct.refresh())
            finally:
                wb_accounts.http_json = old
            self.assertEqual(int(acct.refresh_expires_at), int(now + 14400))


class DesktopGlobTests(unittest.TestCase):
    def test_glob_and_freshness_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            names = ["workbuddy-desktop.info", "workbuddy-desktop.20261229.info",
                     "workbuddy-desktop-ai.info", "workbuddy-desktop-ai.old.info"]
            for i, name in enumerate(names):
                p = os.path.join(tmp, name)
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("{}")
                os.utime(p, (time.time() - 100 + i, time.time() - 100 + i))
            old = wb_accounts.desktop_auth_dirs
            wb_accounts.desktop_auth_dirs = lambda: [tmp]
            try:
                rows = wb_accounts.desktop_credential_candidates()
            finally:
                wb_accounts.desktop_auth_dirs = old
            self.assertEqual(len(rows), 4)
            realms = {os.path.basename(p): realm for p, realm in rows}
            self.assertEqual(realms["workbuddy-desktop-ai.info"], "intl")
            self.assertEqual(realms["workbuddy-desktop-ai.old.info"], "intl")
            self.assertEqual(realms["workbuddy-desktop.info"], "cn")
            self.assertEqual(realms["workbuddy-desktop.20261229.info"], "cn")
            # 最新文件排在最后，导入循环后写覆盖旧文件
            self.assertTrue(os.path.basename(rows[-1][0]).startswith("workbuddy-desktop-ai.old"))


class UpstreamAccountTests(unittest.TestCase):
    def test_account_and_list_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            acct = wb_accounts.Account({
                "uid": "u1", "accessToken": _jwt("u1"), "refreshToken": "rt",
                "realm": "cn",
            }, path=os.path.join(tmp, "u1.json"))
            old = wb_accounts.http_json
            calls = []

            def fake(url, **kw):
                calls.append(url)
                if url.endswith("/v2/plugin/account"):
                    return {"code": 0, "data": {"uid": "u1", "nickname": "Nick",
                                                "enterpriseId": "ent"}}
                if url.endswith("/v2/plugin/accounts"):
                    return {"code": 0, "data": {"accounts": [
                        {"uid": "u1", "nickname": "Nick"},
                        {"uid": "u2", "nickname": "Other"},
                    ]}}
                raise AssertionError(url)

            wb_accounts.http_json = fake
            try:
                one = acct.validate_upstream_account()
                many = acct.validate_upstream_accounts()
            finally:
                wb_accounts.http_json = old
            self.assertTrue(one["ok"])
            self.assertTrue(one["matches"])
            self.assertEqual(one["nickname"], "Nick")
            self.assertTrue(many["ok"])
            self.assertTrue(many["present"])
            self.assertEqual(len(many["accounts"]), 2)
            self.assertTrue(any(url.endswith("/v2/plugin/account") for url in calls))
            self.assertTrue(any(url.endswith("/v2/plugin/accounts") for url in calls))

    def test_mismatch_marks_not_matching(self):
        with tempfile.TemporaryDirectory() as tmp:
            acct = wb_accounts.Account({
                "uid": "u1", "accessToken": _jwt("u1"), "refreshToken": "rt", "realm": "cn",
            }, path=os.path.join(tmp, "u1.json"))
            old = wb_accounts.http_json
            wb_accounts.http_json = lambda *a, **k: {"code": 0, "data": {"uid": "someone-else"}}
            try:
                one = acct.validate_upstream_account()
            finally:
                wb_accounts.http_json = old
            self.assertFalse(one["matches"])
            self.assertEqual(one["upstreamUid"], "someone-else")


class ValidateEndpointTests(unittest.TestCase):
    def test_accounts_validate_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            acct = wb_accounts.Account({
                "uid": "u1", "accessToken": _jwt("u1"), "refreshToken": "rt", "realm": "cn",
            }, path=os.path.join(tmp, "u1.json"))
            class _Pool(object):
                def get(self, uid):
                    return acct if uid == "u1" else None
                accounts = [acct]
            class _App(object):
                POOL = _Pool()
            old = wb_accounts.http_json
            wb_accounts.http_json = lambda *a, **k: {"code": 0, "data": {"uid": "u1"}}
            try:
                res = wb_management_accounts.accounts_validate(_App(), {"uid": "u1"})
            finally:
                wb_accounts.http_json = old
            self.assertTrue(res["ok"])
            self.assertEqual(res["checked"], 1)
            self.assertEqual(res["matched"], 1)


class DeviceLoginTests(unittest.TestCase):
    def test_device_start_and_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp, log=lambda _m: None)
            now = time.time()
            old = wb_accounts.http_json

            def fake(url, **kw):
                if url.endswith("/v2/plugin/device/auth/code"):
                    return {"code": 0, "data": {
                        "deviceCode": "dev-123", "authUrl": "https://example/login?deviceCode=dev-123"}}
                if "/v2/plugin/auth/token" in url:
                    return {"code": 0, "data": {
                        "accessToken": _jwt("u1", now + 3600),
                        "refreshToken": "rt", "expiresAt": now + 3600,
                        "refreshExpiresAt": now + 7200,
                    }}
                if "/v2/plugin/login/account" in url:
                    return {"data": {"nickname": "Nick"}}
                raise AssertionError(url)

            wb_accounts.http_json = fake
            try:
                started = pool.start_device_login(realm="cn", platform="CLI")
                self.assertEqual(started["deviceCode"], "dev-123")
                self.assertIn("example/login", started["authUrl"])
                self.assertEqual(pool.logins["dev-123"]["mode"], "device")
                result = pool.poll_login("dev-123")
            finally:
                wb_accounts.http_json = old
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["account"]["uid"], "u1")
            self.assertEqual(int(result["account"]["refreshExpiresAt"]), int(now + 7200))


class WebSessionTests(unittest.TestCase):
    def test_login_store_and_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            acct = wb_accounts.Account({
                "uid": "u1", "accessToken": _jwt("u1"), "refreshToken": "rt",
                "realm": "cn",
            }, path=os.path.join(tmp, "u1.json"))
            old = wb_accounts.urlopen
            calls = []

            def fake_urlopen(req, **kw):
                calls.append(req.full_url)
                if req.full_url.endswith("/console/client-login"):
                    return _Resp(headers=_Headers(["wb_session=abc; Path=/; HttpOnly",
                                                   "other=1; Path=/"]))
                return _Resp(body=b'{"code":0,"data":{}}')

            wb_accounts.urlopen = fake_urlopen
            try:
                res = wb_web_session.refresh_web_session(acct)
                self.assertTrue(res["ok"])
                self.assertTrue(wb_web_session.cookie_for(tmp, "u1").startswith("wb_session=abc"))
                val = wb_web_session.validate_web_session(acct)
            finally:
                wb_accounts.urlopen = old
            self.assertTrue(val["ok"])
            self.assertEqual(val["state"], "active")
            self.assertTrue(any("client-login" in u for u in calls))
            # 文件不导出 cookie 到公开状态
            status = wb_web_session.session_status(tmp, "u1")
            self.assertTrue(status["hasCookie"])
            self.assertNotIn("wb_session", json.dumps(status))

    def test_validate_revoked_clears_cookie(self):
        with tempfile.TemporaryDirectory() as tmp:
            acct = wb_accounts.Account({
                "uid": "u1", "accessToken": _jwt("u1"), "refreshToken": "rt",
                "realm": "cn",
            }, path=os.path.join(tmp, "u1.json"))
            wb_web_session._store_cookie(tmp, "u1", "wb_session=old")
            old = wb_accounts.urlopen

            def fake_urlopen(req, **kw):
                raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

            wb_accounts.urlopen = fake_urlopen
            try:
                val = wb_web_session.validate_web_session(acct)
            finally:
                wb_accounts.urlopen = old
            self.assertFalse(val["ok"])
            self.assertEqual(val["state"], "revoked")
            self.assertEqual(wb_web_session.cookie_for(tmp, "u1"), "")


if __name__ == "__main__":
    unittest.main()
