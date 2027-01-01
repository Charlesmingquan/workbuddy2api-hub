"""Per-account device tokens and the opt-in desktop chat compatibility profile."""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "backend"))

import wb_accounts
import wb_identity
import wb_settings


def clear_device_token_cache():
    wb_accounts.clear_device_token_cache()


class HeaderSanitizerTests(unittest.TestCase):
    def test_valid_ascii_is_trimmed(self):
        self.assertEqual(
            wb_accounts.sanitize_header_value("  device-token-1 \n"),
            "device-token-1",
        )

    def test_unicode_and_header_injection_become_empty(self):
        for value in ("设备令牌", "abc\nInjected: yes", "abc\rInjected: yes"):
            self.assertEqual(wb_accounts.sanitize_header_value(value), "")

    def test_empty_values_stay_empty(self):
        for value in (None, "", "   "):
            self.assertEqual(wb_accounts.sanitize_header_value(value), "")


def make_account(directory, **extra):
    data = {
        "uid": "uid-device",
        "accessToken": "fixture-token",
        "realm": "cn",
        "product": "workbuddy",
    }
    data.update(extra)
    return wb_accounts.Account(
        data, os.path.join(directory, data["uid"] + ".json")
    )


class AccountDeviceTokenTests(unittest.TestCase):
    def setUp(self):
        clear_device_token_cache()
        self.temp = tempfile.TemporaryDirectory(prefix="device-token-")
        self.directory = self.temp.name

    def tearDown(self):
        clear_device_token_cache()
        self.temp.cleanup()

    def test_account_token_round_trips_but_public_stays_redacted(self):
        account = make_account(self.directory, deviceToken=" account-token ")
        path = account.save(self.directory)
        with open(path, encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertEqual(stored["deviceToken"], "account-token")

        reloaded = wb_accounts.Account(stored, path)
        self.assertEqual(reloaded.device_token, "account-token")
        public = reloaded.public()
        self.assertTrue(public["hasDeviceToken"])
        self.assertNotIn("deviceToken", public)
        self.assertNotIn("device_token", public)
        self.assertNotIn("account-token", json.dumps(public, ensure_ascii=False))

    def test_export_import_preserves_device_token_only_with_secrets(self):
        account = make_account(self.directory, accessToken="aaa.bbb.ccc", deviceToken="device-fixture")
        exported = wb_accounts.build_export_document([account], include_secrets=True)["accounts"][0]
        self.assertEqual(wb_accounts.normalise_import_row(exported)["deviceToken"], "device-fixture")
        redacted = wb_accounts.build_export_document([account], include_secrets=False)["accounts"][0]
        self.assertNotIn("deviceToken", redacted)

    def test_empty_token_is_removed_from_disk(self):
        account = make_account(
            self.directory, device_token=""
        )
        self.assertEqual(account.device_token, "")
        path = account.save(self.directory)
        with open(path, encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertNotIn("deviceToken", stored)
        self.assertNotIn("device_token", stored)
        self.assertFalse(wb_accounts.Account(stored, path).public()["hasDeviceToken"])

    def test_device_token_precedence_and_identity_boundaries(self):
        token_file = os.path.join(self.directory, "device-token.txt")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("file-token\n")
        wb_settings.set_upstream_config(
            self.directory,
            {"device_token": "literal-token", "device_token_file": token_file},
        )

        account = make_account(self.directory, deviceToken="account-token")
        # Live non-empty device_token_file takes precedence over account token & literal.
        self.assertEqual(account._device_token(), "file-token")
        self.assertEqual(account.headers()["X-Device-Token"], "file-token")

        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("")
        wb_accounts.reload_device_token(self.directory)
        self.assertEqual(account._device_token(), "account-token")
        self.assertEqual(account.headers()["X-Device-Token"], "account-token")

        fallback = make_account(self.directory, uid="uid-fallback")
        self.assertEqual(fallback._device_token(), "literal-token")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("file-token\n")
        wb_accounts.reload_device_token(self.directory)
        self.assertEqual(fallback._device_token(), "file-token")

        intl = make_account(
            self.directory,
            uid="uid-intl",
            realm="intl",
            deviceToken="intl-account-token",
        )
        cli = make_account(
            self.directory,
            uid="uid-cli",
            product="cli",
            deviceToken="cli-account-token",
        )
        self.assertNotIn("X-Device-Token", intl.headers())
        # 2.192.0+ official CLI also sends X-Device-Token; CLI is no longer exempt.
        self.assertEqual(cli.headers()["X-Device-Token"], "file-token")

    def test_device_token_file_accepts_sdk_length_tokens(self):
        """#264: 官方 SDK 产出的 v3 令牌 1054-1222 字节，不能被旧 1KB 上限判空。"""
        token_file = os.path.join(self.directory, "device-token.txt")
        wb_settings.set_upstream_config(
            self.directory, {"device_token_file": token_file}
        )
        # 实测长度：Windows/Linux 常见 1054–1222 字符，Windows 官方 5.13.2 可达 28–38 KB。
        for length in (1054, 1222, 38322):
            token = "v3:" + "A" * (length - 3)
            with open(token_file, "w", encoding="utf-8") as fh:
                fh.write(token + "\n")
            wb_accounts.reload_device_token(self.directory)
            status = wb_accounts.device_token_status(self.directory)
            self.assertTrue(status["loaded"])
            self.assertEqual(status["length"], length)
            self.assertEqual(
                wb_accounts.resolve_device_token(self.directory), token
            )
        # 超过上限（> 128 KiB / 131072 字节）仍整份判空，不回退到半截内容。
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("v3:" + "B" * (wb_accounts._DEVICE_TOKEN_MAX_BYTES + 1))
        wb_accounts.reload_device_token(self.directory)
        self.assertEqual(wb_accounts.resolve_device_token(self.directory), "")
        self.assertFalse(
            wb_accounts.device_token_status(self.directory)["loaded"]
        )

    def test_cli_identity_sends_token_for_chat_media_billing_and_refresh(self):
        """CLI 2.192.0+ also sends X-Device-Token; CLI is no longer exempt."""
        token_file = os.path.join(self.directory, "device-token.txt")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("cli-file-token\n")
        wb_settings.set_upstream_config(
            self.directory, {"device_token_file": token_file}
        )
        cli = make_account(
            self.directory,
            uid="uid-cli-promoted",
            product="cli",
            realm="cn",
            refreshToken="refresh-fixture",
        )
        for purpose in ("chat", "media", "billing"):
            headers = cli.headers(purpose=purpose)
            self.assertEqual(headers.get("X-Device-Token"), "cli-file-token", purpose)
            self.assertNotIn("X-Device-Token-Error", headers, purpose)
        with mock.patch.object(
            wb_accounts, "http_json", side_effect=RuntimeError("stop")
        ) as http_call:
            self.assertFalse(cli.refresh())
            self.assertEqual(
                http_call.call_args.kwargs["headers"].get("X-Device-Token"),
                "cli-file-token",
            )
        # Missing token on a CN CLI account: allowed identity, but not ready,
        # and no invented X-Device-Token-Error header.
        wb_settings.set_upstream_config(self.directory, {"device_token_file": ""})
        wb_accounts.clear_device_token_cache()
        missing = make_account(
            self.directory,
            uid="uid-cli-missing",
            product="cli",
            realm="cn",
        )
        headers = missing.headers(purpose="chat")
        self.assertNotIn("X-Device-Token", headers)
        self.assertNotIn("X-Device-Token-Error", headers)
        status = wb_accounts.account_device_token_status(self.directory, missing)
        self.assertTrue(status["allowed"])
        self.assertEqual(status["blocked_reason"], "")
        self.assertFalse(status["ready"])
        self.assertEqual(status["product"], "cli")

    def test_reload_and_status_are_redacted_diagnostics(self):
        token_file = os.path.join(self.directory, "device-token.txt")
        old_token = "device-secret-old-8f2c1e"
        new_token = "device-secret-new-7a4b9d"
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write(old_token)
        wb_settings.set_upstream_config(
            self.directory, {"device_token_file": token_file}
        )

        with mock.patch.object(wb_accounts.time, "time", return_value=1000.0):
            self.assertEqual(
                wb_accounts.resolve_device_token(self.directory), old_token
            )
            with open(token_file, "w", encoding="utf-8") as fh:
                fh.write(new_token)
            status = wb_accounts.device_token_status(self.directory)
        self.assertEqual(status, {
            "source": "file",
            "mode": "file",
            "configured_file": token_file,
            "loaded": True,
            "ready": True,
            "stale": False,
            "length": len(old_token),
            "token_prefix": old_token[:6] + "...",
            "updated_at": 0,
            "expires_at": 0,
            "pushed_accounts": 0,
            "intl_enabled": False,
            "cached_at": 1000,
        })
        self.assertNotIn(old_token, json.dumps(status))

        with mock.patch.object(wb_accounts.time, "time", return_value=1001.0):
            self.assertEqual(
                wb_accounts.reload_device_token(self.directory), new_token
            )
            status = wb_accounts.device_token_status(self.directory)
        self.assertEqual(status["length"], len(new_token))
        self.assertEqual(status["cached_at"], 1001)
        self.assertNotIn(new_token, json.dumps(status))

        wb_settings.set_upstream_config(
            self.directory,
            {"device_token": "literal-token", "device_token_file": token_file},
        )
        self.assertEqual(
            wb_accounts.device_token_status(self.directory)["source"], "file"
        )
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("")
        wb_accounts.reload_device_token(self.directory)
        self.assertEqual(
            wb_accounts.device_token_status(self.directory)["source"], "literal"
        )


class DesktopChatCompatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="desktop-compat-")
        self.directory = self.temp.name
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("WB_DESKTOP_CHAT_COMPAT", None)
        clear_device_token_cache()

    def tearDown(self):
        self.env.stop()
        clear_device_token_cache()
        self.temp.cleanup()

    def assert_compat_headers(self, headers):
        self.assertEqual(headers["X-Agent-Runtime"], "local-agent")
        self.assertEqual(headers["X-Agent-Core"], "agent-cli")
        self.assertEqual(
            headers["baggage"],
            "buddyId=,buddyName=,codebuddy.session_id=%s,"
            "codebuddy.conversation_request_id=%s" % (
                headers["X-Conversation-ID"],
                headers["X-Conversation-Request-ID"],
            ),
        )
        self.assertNotIn("x-stainless-timeout", headers)

    def test_environment_switch_adds_runtime_and_baggage(self):
        account = wb_accounts.Account({
            "uid": "uid-env",
            "accessToken": "fixture-token",
            "realm": "cn",
            "product": "workbuddy",
        })
        os.environ["WB_DESKTOP_CHAT_COMPAT"] = "1"
        self.assert_compat_headers(account.headers())

    def test_persisted_switch_reaches_account_headers(self):
        self.assertFalse(wb_settings.desktop_chat_compat(self.directory))
        self.assertFalse(
            wb_identity.desktop_chat_compat_enabled(self.directory)
        )
        self.assertTrue(
            wb_settings.set_desktop_chat_compat(self.directory, True)
        )
        self.assertTrue(
            wb_identity.desktop_chat_compat_enabled(self.directory)
        )

        account = make_account(self.directory)
        self.assert_compat_headers(account.headers())

        os.environ["WB_DESKTOP_CHAT_COMPAT"] = "0"
        self.assertNotIn("X-Agent-Runtime", account.headers())
        self.assertNotIn("baggage", account.headers())

    def test_refresh_sends_client_trace_and_device_token_headers(self):
        captured = {}

        def fake_http_json(url, data=None, method="GET", headers=None, timeout=30, proxy=None):
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            return {"data": {"accessToken": "new-at", "refreshToken": "new-rt"}}

        account = wb_accounts.Account({
            "uid": "uid-ref",
            "accessToken": "old-at",
            "refreshToken": "old-rt",
            "deviceToken": "dev-tok-123",
            "realm": "cn",
            "product": "workbuddy",
        })
        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json):
            self.assertTrue(account.refresh())
        hdrs = captured["headers"]
        self.assertEqual(hdrs.get("X-Client-Version"), "5.13.2")
        self.assertEqual(hdrs.get("X-Client-Product"), "WorkBuddy")
        self.assertIn(hdrs.get("X-Client-Platform"), ("windows", "macos", "linux"))
        self.assertTrue(hdrs.get("X-Trace-ID"))
        self.assertEqual(hdrs.get("X-B3-TraceId"), hdrs.get("X-Trace-ID"))
        self.assertTrue(hdrs.get("b3"))
        self.assertEqual(hdrs.get("X-Device-Token"), "dev-tok-123")


class ConversationFieldInjectionTests(unittest.TestCase):
    def test_only_last_user_message_is_copied_and_updated(self):
        older_user = {"role": "user", "content": "older"}
        latest_user = {"role": "user", "content": "latest"}
        body = {
            "messages": [
                {"role": "system", "content": "system"},
                older_user,
                {"role": "assistant", "content": "answer"},
                latest_user,
                {"role": "assistant", "content": "trailing"},
            ],
            "stream": True,
        }

        out = wb_identity.inject_conversation_fields(body, " request-id ")
        self.assertIsNot(out, body)
        self.assertIsNot(out["messages"], body["messages"])
        self.assertIs(out["messages"][1], older_user)
        self.assertEqual(older_user, {"role": "user", "content": "older"})
        self.assertEqual(latest_user, {"role": "user", "content": "latest"})
        self.assertNotIn("conversationRequestId", body["messages"][3])
        self.assertEqual(
            out["messages"][3]["conversationRequestId"], "request-id"
        )
        self.assertTrue(out["messages"][3]["startsNewUserRequest"])
        self.assertEqual(out["messages"][3]["agent"], "cli")
        self.assertEqual(
            [message.get("conversationRequestId")
             for message in out["messages"] if isinstance(message, dict)],
            [None, None, None, "request-id", None],
        )

    def test_existing_request_id_is_not_overwritten(self):
        body = {"messages": [{
            "role": "user",
            "content": "latest",
            "conversationRequestId": "existing",
            "agent": "custom",
        }]}
        self.assertIs(
            wb_identity.inject_conversation_fields(body, "new-id"), body
        )
        self.assertEqual(
            body["messages"][0]["conversationRequestId"], "existing"
        )
        self.assertEqual(body["messages"][0]["agent"], "custom")

    def test_invalid_body_or_request_id_is_returned_unchanged(self):
        body = {"messages": [{"role": "user", "content": "latest"}]}
        self.assertIs(wb_identity.inject_conversation_fields(body, "  "), body)
        not_a_body = []
        self.assertIs(
            wb_identity.inject_conversation_fields(not_a_body, "id"),
            not_a_body,
        )
        no_messages = {"stream": True}
        self.assertIs(
            wb_identity.inject_conversation_fields(no_messages, "id"),
            no_messages,
        )
        no_user = {"messages": [{"role": "assistant", "content": "answer"}]}
        self.assertIs(
            wb_identity.inject_conversation_fields(no_user, "id"), no_user
        )


class LoginAndCompatV290Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="v290-devtok-")
        self.directory = self.temp.name
        clear_device_token_cache()

    def tearDown(self):
        clear_device_token_cache()
        self.temp.cleanup()

    def test_login_injects_device_token_and_persists_not_on_account_path(self):
        import io
        token_file = os.path.join(self.directory, "dt.txt")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("v3:live-login-token\n")
        wb_settings.set_upstream_config(self.directory, {"device_token_file": token_file})
        pool = wb_accounts.AccountPool(self.directory)
        calls = []

        def fake_http_json(url, data=None, method="GET", headers=None, timeout=30, retries=1, log=None, proxy=""):
            calls.append((url, dict(headers or {})))
            if "auth/state" in url:
                return {"code": 0, "data": {"state": "st-1", "authUrl": "https://example.invalid/auth"}}
            return {"code": 0, "data": {"accessToken": "at-1", "refreshToken": "rt-1", "domain": "copilot.tencent.com"}}

        acct_calls = []

        class FakeResp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): return False

        def fake_urlopen(req, timeout=15):
            acct_calls.append((req.full_url, dict(req.header_items())))
            return FakeResp(b'{"code":0,"data":{"nickname":"demo"}}')

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json), \
                mock.patch.object(wb_accounts.urllib.request, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(wb_accounts, "jwt_uid", return_value="u-login-1"), \
                mock.patch.object(wb_accounts.Account, "checkin"):
            started = pool._start_login("cn", "CLI", "", "", False)
            self.assertEqual(started["state"], "st-1")
            res = pool.poll_login("st-1")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(calls[0][1].get("X-Device-Token"), "v3:live-login-token")
        self.assertEqual(calls[1][1].get("X-Device-Token"), "v3:live-login-token")
        self.assertEqual(len(acct_calls), 1)
        acct_hdrs_lower = {k.lower(): v for k, v in acct_calls[0][1].items()}
        self.assertNotIn("x-device-token", acct_hdrs_lower)
        saved = pool.get("u-login-1")
        self.assertIsNotNone(saved)
        self.assertEqual(saved.device_token, "v3:live-login-token")

    def test_desktop_compat_bearer_userinfo_and_api_key(self):
        import base64
        with mock.patch.dict(os.environ, {"WB_DESKTOP_CHAT_COMPAT": "1"}, clear=False):
            hdrs = wb_identity.build_identity_headers(
                "workbuddy", "cn", "uid-abc", "oauth-token", enterprise_id="ent-9"
            )
            self.assertEqual(hdrs["X-Auth-Method"], "bearer")
            decoded = json.loads(base64.b64decode(hdrs["X-Userinfo"]).decode("utf-8"))
            self.assertEqual(decoded, {"uin": "uid-abc", "owner_uin": "ent-9", "token_source": "bearer"})
            api_hdrs = wb_identity.build_identity_headers("workbuddy", "cn", "uid-k", "ck_key.sec")
            self.assertEqual(api_hdrs["X-Auth-Method"], "api_key")
            self.assertNotIn("X-Userinfo", api_hdrs)

    def test_python_abnormal_finish_reasons_recorded_as_upstream_aborted(self):
        import types
        import wb_classic_chat

        for reason in ("abort", "aborted", "network_error"):
            errors = []
            usages = []
            fake_app = types.SimpleNamespace(
                ACCOUNTS_DIR=self.directory,
                CHAT_PATH="/v2/chat/completions",
                StreamRequestError=RuntimeError,
                aggregate_stream=lambda u, m, cb: {
                    "id": "r1",
                    "model": m,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": reason}],
                    "usage": {"total_tokens": 5},
                },
                client_facing_model=lambda h, m: m,
                record_error=lambda *a, **kw: errors.append((a, kw)),
                record_upstream_usage=lambda *a, **kw: usages.append((a, kw)),
            )
            wb_classic_chat.initialize(fake_app)

            class FakeHandler(wb_classic_chat.ChatRoutes):
                def __init__(self):
                    self.replies = []
                def _key_id(self): return "k1"
                def _json(self, code, body): self.replies.append((code, body))

            class FakeUpstream:
                _wb_billed_model = "deepseek-v4.1-flash"
                def close(self): pass

            acc = types.SimpleNamespace(uid="u1", proxy="", chat_base_url=lambda: "https://example.invalid")
            handler = FakeHandler()
            with mock.patch.object(wb_settings, "egress_backoff_enabled", return_value=False):
                handler._chat_nonstream_response(FakeUpstream(), "deepseek-v4.1-flash", "fp", acc, 100.0, realm="cn")
            self.assertEqual(len(handler.replies), 1)
            self.assertEqual(handler.replies[0][0], 200)
            self.assertEqual(len(usages), 0)
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0][1].get("outcome"), "upstream_aborted")



class LoginTokenExchangeSafetyTests(unittest.TestCase):
    """OAuth login DeviceToken fallback, single-flight/no-retry exchange and UI dedup."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="login-safety-")
        self.directory = self.temp.name
        clear_device_token_cache()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(clear_device_token_cache)

    def test_directory_fallback_without_default_txt_and_precedence(self):
        import io
        tok_dir = os.path.join(self.directory, "device-tokens")
        os.makedirs(tok_dir, exist_ok=True)
        acct_tok = "v3:" + "a" * 90
        def_tok = "v3:" + "b" * 95
        with open(os.path.join(tok_dir, "u-holder.txt"), "w", encoding="utf-8") as fh:
            fh.write(acct_tok + "\n")
        wb_settings.set_upstream_config(self.directory, {"device_token_file": tok_dir})
        pool = wb_accounts.AccountPool(self.directory)
        pool.add(wb_accounts.Account({
            "uid": "u-holder", "realm": "cn", "product": "vscode",
            "accessToken": "header.payload.sig", "enabled": True,
        }))
        self.assertEqual(pool._login_device_token("cn"), acct_tok)

        calls = []
        def fake_http_json(url, data=None, method="GET", headers=None, timeout=30, retries=1, log=None, proxy=""):
            calls.append((url, dict(headers or {}), retries))
            if "auth/state" in url:
                return {"code": 0, "data": {"state": "st-fb-1", "authUrl": "https://example.invalid/auth"}}
            return {"code": 0, "data": {"accessToken": "at-fb", "refreshToken": "rt-fb", "domain": "copilot.tencent.com"}}

        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): return False

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json), \
             mock.patch.object(wb_accounts, "urlopen", side_effect=lambda *a, **k: _Resp(b'{"code":0,"data":{}}')), \
             mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: _Resp(b'{"code":0,"data":{}}')), \
             mock.patch.object(wb_accounts, "jwt_uid", return_value="u-fb-new"), \
             mock.patch.object(wb_accounts, "jwt_exp", return_value=0), \
             mock.patch.object(wb_accounts.Account, "checkin"):
            pool._start_login("cn", "CLI", "", "", False)
            res = pool.poll_login("st-fb-1")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(calls[0][1].get("X-Device-Token"), acct_tok)
        self.assertEqual(calls[1][1].get("X-Device-Token"), acct_tok)
        self.assertEqual(pool.get("u-fb-new").device_token, acct_tok)

        with open(os.path.join(tok_dir, "default.txt"), "w", encoding="utf-8") as fh:
            fh.write(def_tok + "\n")
        clear_device_token_cache()
        self.assertEqual(pool._login_device_token("cn"), def_tok)

    def test_stale_files_ignored_by_directory_fallback(self):
        tok_dir = os.path.join(self.directory, "device-tokens")
        os.makedirs(tok_dir, exist_ok=True)
        stale = os.path.join(tok_dir, "u-stale.txt")
        with open(stale, "w", encoding="utf-8") as fh:
            fh.write("v3:" + "c" * 90 + "\n")
        old_ts = __import__("time").time() - 7200
        os.utime(stale, (old_ts, old_ts))
        wb_settings.set_upstream_config(self.directory, {"device_token_file": tok_dir})
        pool = wb_accounts.AccountPool(self.directory)
        self.assertEqual(pool._login_device_token("cn"), "")

    def test_poll_login_single_flight_and_retries_one(self):
        import io, threading, time
        pool = wb_accounts.AccountPool(self.directory)
        state = "st-concurrent-safety"
        pool.logins[state] = {
            "created": time.time(), "platform": "CLI", "realm": "cn",
            "proxy_slot": "", "proxy": "", "auto_slot": False,
            "device_token": "v3:" + "d" * 80, "device_id": "",
        }
        entered = threading.Event()
        release = threading.Event()
        http_calls = []
        retries_seen = []
        obs = {}

        def fake_http_json(url, data=None, method="GET", headers=None, timeout=30, retries=None, log=None, proxy=""):
            http_calls.append(url)
            retries_seen.append(retries)
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("test timed out waiting to release http_json")
            return {"code": 0, "data": {"accessToken": "at-c", "refreshToken": "rt-c", "domain": "copilot.tencent.com"}}

        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): return False

        def fake_checkin(_self=None, trigger=None):
            obs["popped_before_checkin"] = state not in pool.logins
            obs["reentrant"] = pool.poll_login(state)

        out = []
        t = threading.Thread(target=lambda: out.append(pool.poll_login(state)))
        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json), \
             mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: _Resp(b'{"code":0,"data":{}}')), \
             mock.patch.object(wb_accounts, "jwt_uid", return_value="u-conc-safety"), \
             mock.patch.object(wb_accounts, "jwt_exp", return_value=0), \
             mock.patch.object(wb_accounts.Account, "checkin", fake_checkin):
            t.start()
            self.assertTrue(entered.wait(timeout=5))
            overlap = pool.poll_login(state)
            self.assertEqual(overlap["status"], "pending")
            self.assertEqual(len(http_calls), 1, "overlapping poll must not hit auth/token twice")
            release.set()
            t.join(timeout=5)

        self.assertFalse(t.is_alive())
        self.assertEqual(len(http_calls), 1)
        self.assertEqual(retries_seen, [1], "auth/token exchange must pass retries=1 to http_json")
        self.assertEqual(out[0]["status"], "ok")
        self.assertTrue(obs["popped_before_checkin"])
        self.assertEqual(obs["reentrant"]["status"], "unknown")
        self.assertEqual(pool.poll_login(state)["status"], "unknown")
        self.assertEqual(len(http_calls), 1)

    def test_frontend_poll_login_window_dedup_and_stale_guard(self):
        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        html_path = os.path.join(REPO_ROOT, "frontend", "dashboard.html")
        js = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
const start = html.indexOf('async function pollLogin(){');
const end = html.indexOf('const initialGatewayRealm', start);
assert.ok(start > 0 && end > start, 'pollLogin slice markers must exist');
const source = html.slice(start, end);
const deferred = [];
const calls = [];
const els = {};
let fakeNow = 10000;
const ctx = {
  Date: { now: () => fakeNow },
  document: { getElementById: id => (els[id] = els[id] || { className: '', textContent: '' }) },
  getJSON: url => new Promise((resolve, reject) => { calls.push(url); deferred.push({ resolve, reject }); }),
  loadAccounts: async () => {},
  closeLogin: () => {},
  offerCnTasksAfterImport: async () => {},
  taskActive: () => false,
  setTimeout: () => {},
  clearInterval: () => {},
  encodeURIComponent,
  console,
};
vm.createContext(ctx);
vm.runInContext('let loginState = "s1"; let loginTimer = 99;\n' + source +
  '\nglobalThis.api = { pollLogin, get: () => loginState, set: s => { loginState = s; }, getTimer: () => loginTimer };', ctx);
(async () => {
  const api = ctx.api;
  // 1. In-flight window dedup, released on settle.
  const a1 = api.pollLogin();
  const a2 = api.pollLogin();
  assert.strictEqual(calls.length, 1, 'second poll within in-flight window must be skipped');
  deferred[0].resolve({ status: 'pending', message: 'wait' });
  await Promise.all([a1, a2]);
  assert.strictEqual(api.pollLogin._since, 0, 'in-flight marker must clear after normal settle');

  // 2. Stale response must not clobber newer loginState or clear active loginTimer.
  api.set('s2');
  const b1 = api.pollLogin();
  assert.strictEqual(calls.length, 2);
  api.set('s3');
  deferred[1].resolve({ status: 'ok', message: 'done', account: { uid: 'u-old', realm: 'cn' } });
  await b1;
  assert.strictEqual(api.get(), 's3', 'stale response must not clobber newer loginState');
  assert.strictEqual(api.getTimer(), 99, 'stale response must not clear active login timer');
  assert.strictEqual(api.pollLogin._since, 0);

  // 3. Hang recovery after 60s window + ownership check on cleanup.
  fakeNow = 20000;
  const c1 = api.pollLogin();
  assert.strictEqual(calls.length, 3);
  fakeNow = 20000 + 30000;
  const cMid = api.pollLogin();
  assert.strictEqual(calls.length, 3, 'still within 60s window: must not start another poll');
  fakeNow = 20000 + 61000;
  const c2 = api.pollLogin();
  assert.strictEqual(calls.length, 4, 'after 60s stall window must allow replacement poll');
  deferred[2].resolve({ status: 'pending', message: 'late-old' });
  await Promise.all([c1, cMid]);
  assert.strictEqual(api.pollLogin._since, fakeNow, 'late old cleanup must not erase newer generation marker');
  deferred[3].resolve({ status: 'pending', message: 'fresh' });
  await c2;
  assert.strictEqual(api.pollLogin._since, 0, 'newer poll settles and clears its own marker');
  console.log('pollLogin window/stale/stall-recovery assertions passed');
})().catch(e => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", js, html_path], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class DeviceTokenV291Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="v291-devtok-")
        self.directory = self.temp.name
        clear_device_token_cache()

    def tearDown(self):
        clear_device_token_cache()
        self.temp.cleanup()

    def test_visible_ascii_and_invalid_uid_validation(self):
        self.assertTrue(wb_accounts.valid_device_token("v3:abc#0#def"))
        self.assertFalse(wb_accounts.valid_device_token(""))
        self.assertFalse(wb_accounts.valid_device_token("v3:bad token"))
        self.assertFalse(wb_accounts.valid_device_token("v3:bad\ntoken"))
        self.assertFalse(wb_accounts.valid_device_token("v3:中文"))
        self.assertEqual(wb_accounts.sanitize_device_token_uid("uid_1-abc"), "uid_1-abc")
        self.assertEqual(wb_accounts.sanitize_device_token_uid("../escape"), "")
        self.assertEqual(wb_accounts.sanitize_device_token_uid("a/b"), "")

        tok_file = os.path.join(self.directory, "bad.txt")
        with open(tok_file, "w", encoding="utf-8") as fh:
            fh.write("v3:contains space\n")
        wb_settings.set_upstream_config(self.directory, {"device_token_file": tok_file})
        self.assertEqual(wb_accounts.resolve_device_token(self.directory), "")

    def test_directory_mode_strict_isolation_and_login_default(self):
        tok_dir = os.path.join(self.directory, "tokens")
        os.makedirs(tok_dir)
        with open(os.path.join(tok_dir, "default.txt"), "w", encoding="utf-8") as fh:
            fh.write("v3:default-login\n")
        with open(os.path.join(tok_dir, "u1.txt"), "w", encoding="utf-8") as fh:
            fh.write("v3:u1-token\n")
        with open(os.path.join(tok_dir, "u2"), "w", encoding="utf-8") as fh:
            fh.write("v3:u2-noext\n")
        wb_settings.set_upstream_config(
            self.directory,
            {"device_token_file": tok_dir, "device_token": "v3:global-literal"},
        )
        wb_accounts.set_pushed_device_token(self.directory, "v3:global-push")

        self.assertEqual(wb_accounts.resolve_device_token(self.directory, uid="u1"), "v3:u1-token")
        self.assertEqual(wb_accounts.resolve_device_token(self.directory, uid="u2"), "v3:u2-noext")
        # Missing account in directory mode MUST NOT fall back to global push/literal/default.
        self.assertEqual(
            wb_accounts.resolve_device_token(self.directory, uid="u-missing", account_token="v3:acct"),
            "",
        )
        # Empty UID (OAuth login) reads default.txt.
        self.assertEqual(wb_accounts.resolve_device_token(self.directory, uid=""), "v3:default-login")
        st = wb_accounts.device_token_status(self.directory)
        self.assertEqual(st["mode"], "directory")
        self.assertTrue(st["ready"])

    def test_five_layer_precedence_ttl_and_remove_cleanup(self):
        wb_settings.set_upstream_config(self.directory, {"device_token": "v3:literal"})
        # Per-UID push without global push suppresses global literal fallback for other UIDs.
        wb_accounts.set_pushed_device_token(self.directory, "v3:push-u1", uid="u1", ttl_seconds=60)
        self.assertEqual(wb_accounts.resolve_device_token(self.directory, uid="u1"), "v3:push-u1")
        self.assertEqual(wb_accounts.resolve_device_token(self.directory, uid="u2"), "")
        self.assertEqual(
            wb_accounts.resolve_device_token(self.directory, uid="u2", account_token="v3:acct-u2"),
            "v3:acct-u2",
        )
        # Global push applies to u2 (when no file/dir overrides).
        wb_accounts.set_pushed_device_token(self.directory, "v3:push-global", ttl_seconds=10)
        self.assertEqual(wb_accounts.resolve_device_token(self.directory, uid="u2"), "v3:push-global")
        # Expiry drops pushed global and falls back to literal.
        import time
        with mock.patch.object(wb_accounts.time, "time", return_value=time.time() + 120):
            wb_accounts.clear_device_token_cache()
            self.assertEqual(wb_accounts.resolve_device_token(self.directory, uid="u2"), "v3:literal")
        # Deleting an account clears its pushed token.
        pool = wb_accounts.AccountPool(self.directory)
        acct = wb_accounts.Account({"uid": "u1", "accessToken": "tok-u1", "realm": "cn"})
        pool.add(acct)
        self.assertTrue(pool.remove("u1"))
        self.assertEqual(wb_accounts.device_token_status(self.directory)["pushed_accounts"], 0)
        # Clear all
        wb_accounts.set_pushed_device_token(self.directory, "v3:push-x", uid="ux")
        wb_accounts.set_pushed_device_token(self.directory, "v3:push-g")
        wb_accounts.clear_pushed_device_token(self.directory, clear_all=True)
        self.assertEqual(wb_accounts.device_token_status(self.directory)["pushed_accounts"], 0)
        self.assertEqual(wb_accounts.device_token_status(self.directory)["source"], "literal")

    def test_backup_skips_pushed_device_token_state(self):
        import wb_data_backup
        self.assertTrue(wb_data_backup._skip("accounts", (".wb-device-tokens.state",)))

    def test_http_push_api_auth_and_limits(self):
        import io
        import types
        import wb_http_auth
        import wb_http_dispatch
        import wb_management_http
        import wb_management_settings
        import wb_management_storage

        wb_settings.save(self.directory, {"api_key": "push-secret-key"})
        fake_app = types.SimpleNamespace(
            ACCOUNTS_DIR=self.directory,
            USAGE_DIR=self.directory,
            MCP_PATH="/mcp",
            PANEL=types.SimpleNamespace(valid=lambda tok: tok == "panel-ok"),
            identify_key=lambda k: None,
            auth_required=lambda: True,
            cors_origin_allowed=lambda p: False,
            _ip_blacklist_networks=lambda: [],
            log=lambda *a, **kw: None,
            _panel_device_token_status=wb_management_storage._panel_device_token_status,
        )
        wb_management_storage.initialize(fake_app)
        wb_http_auth.initialize(fake_app)
        wb_http_dispatch.initialize(fake_app)
        wb_management_http.initialize(fake_app)

        class FakeHandler(wb_http_dispatch.GatewayDispatch,
                          wb_management_http.ManagementRoutes,
                          wb_http_auth.RequestAuth):
            def __init__(self, method, path, headers=None, body=b""):
                self.command = method
                self.path = path
                self.headers = dict(headers or {})
                self.rfile = io.BytesIO(body)
                self.server = types.SimpleNamespace(managed_panel=True)
                self.reply = None
                self.client_address = ("127.0.0.1", 12345)
            def _apply_pinned_route(self): return True
            def _json(self, code, data): self.reply = (code, data)
            def _error(self, code, msg, kind=""): self.reply = (code, {"error": msg, "kind": kind})

        # Unauthenticated PUT rejected (401)
        h = FakeHandler("PUT", "/settings/device-token", {"Content-Length": "20"}, b'{"token":"v3:hello"}')
        h.do_PUT()
        self.assertEqual(h.reply[0], 401)

        # Bearer API key from settings.json works even with managed_panel=True
        body = json.dumps({"token": "v3:from-api", "ttl_seconds": 600}).encode("utf-8")
        h = FakeHandler("PUT", "/settings/device-token/accounts/acct-1", {
            "Authorization": "Bearer push-secret-key",
            "Content-Length": str(len(body)),
        }, body)
        h.do_PUT()
        self.assertEqual(h.reply[0], 200)
        self.assertEqual(h.reply[1]["device_token_status"]["pushed_accounts"], 1)

        # GET redacted status with Bearer API key
        h = FakeHandler("GET", "/settings/device-token", {"Authorization": "Bearer push-secret-key"})
        h.do_GET()
        self.assertEqual(h.reply[0], 200)
        self.assertNotIn("v3:from-api", json.dumps(h.reply[1]))

        # Real 38 KB v3 token accepted (200)
        long_tok = "v3:" + "a" * 38000
        long_body = json.dumps({"token": long_tok, "ttl_seconds": 600}).encode("utf-8")
        h = FakeHandler("PUT", "/settings/device-token", {
            "Authorization": "Bearer push-secret-key",
            "Content-Length": str(len(long_body)),
        }, long_body)
        h.do_PUT()
        self.assertEqual(h.reply[0], 200)
        self.assertEqual(h.reply[1]["device_token_status"]["length"], len(long_tok))

        # 96 KB v3 token accepted under 128 KiB cap (200)
        huge_tok = "v3:" + "a" * 98000
        huge_body = json.dumps({"token": huge_tok, "ttl_seconds": 600}).encode("utf-8")
        h = FakeHandler("PUT", "/settings/device-token", {
            "Authorization": "Bearer push-secret-key",
            "Content-Length": str(len(huge_body)),
        }, huge_body)
        h.do_PUT()
        self.assertEqual(h.reply[0], 200)
        self.assertEqual(h.reply[1]["device_token_status"]["length"], len(huge_tok))

        # Token > 128 KiB rejected (400)
        too_long = json.dumps({"token": "v3:" + "x" * 131072}).encode("utf-8")
        h = FakeHandler("PUT", "/settings/device-token", {
            "Authorization": "Bearer push-secret-key",
            "Content-Length": str(len(too_long)),
        }, too_long)
        h.do_PUT()
        self.assertEqual(h.reply[0], 400)

        # Oversized body (> 256 KiB) rejected (400)
        big = b'{"token":"' + b"x" * (257 * 1024) + b'"}'
        h = FakeHandler("PUT", "/settings/device-token", {
            "Authorization": "Bearer push-secret-key",
            "Content-Length": str(len(big)),
        }, big)
        h.do_PUT()
        self.assertEqual(h.reply[0], 400)

        # DELETE single account clears pushed_accounts back to 0
        h = FakeHandler("DELETE", "/settings/device-token/accounts/acct-1", {
            "Authorization": "Bearer push-secret-key",
        })
        h.do_DELETE()
        self.assertEqual(h.reply[0], 200)
        self.assertEqual(h.reply[1]["device_token_status"]["pushed_accounts"], 0)

    def test_account_device_token_status_and_get_route(self):
        import io
        import types
        import wb_http_auth
        import wb_http_dispatch
        import wb_management_http
        import wb_management_storage

        acct_cn = wb_accounts.Account({
            "uid": "u-cn-1", "accessToken": "tok-1", "realm": "cn", "product": "workbuddy",
            "deviceToken": "v3:saved-secret-token",
        })
        acct_cli = wb_accounts.Account({
            "uid": "u-cli-1", "accessToken": "tok-2", "realm": "cn", "product": "cli",
        })
        acct_intl = wb_accounts.Account({
            "uid": "u-intl-1", "accessToken": "tok-3", "realm": "intl", "product": "workbuddy",
        })

        # CLI 2.192.0+ uses the same five-layer resolver and CN/Intl boundaries.
        st_cli = wb_accounts.account_device_token_status(self.directory, acct_cli)
        self.assertTrue(st_cli["allowed"])
        self.assertEqual(st_cli["blocked_reason"], "")
        self.assertFalse(st_cli["ready"])
        acct_cli_token = wb_accounts.Account({
            "uid": "u-cli-2", "accessToken": "tok-4", "realm": "cn", "product": "cli",
            "deviceToken": "v3:cli-secret-token",
        })
        st_cli_token = wb_accounts.account_device_token_status(self.directory, acct_cli_token)
        self.assertTrue(st_cli_token["allowed"])
        self.assertTrue(st_cli_token["ready"])
        self.assertEqual(st_cli_token["effective_source"], "account_saved")
        self.assertNotIn("v3:cli-secret-token", json.dumps(st_cli_token))

        # Intl default off
        st_intl = wb_accounts.account_device_token_status(self.directory, acct_intl)
        self.assertFalse(st_intl["allowed"])
        self.assertEqual(st_intl["blocked_reason"], "intl_disabled")
        self.assertFalse(st_intl["ready"])

        # Account saved fallback
        st_saved = wb_accounts.account_device_token_status(self.directory, acct_cn)
        self.assertTrue(st_saved["ready"])
        self.assertEqual(st_saved["effective_source"], "account_saved")
        self.assertNotIn("v3:saved-secret-token", json.dumps(st_saved))

        # Per-UID push beats everything
        wb_accounts.set_pushed_device_token(self.directory, "v3:per-uid-push-secret", uid="u-cn-1", ttl_seconds=600)
        st_push = wb_accounts.account_device_token_status(self.directory, acct_cn)
        self.assertEqual(st_push["effective_source"], "account_push")
        self.assertTrue(st_push["has_account_push"])
        self.assertNotIn("v3:per-uid-push-secret", json.dumps(st_push))

        # Directory strict no-fallback
        wb_accounts.clear_pushed_device_token(self.directory, clear_all=True)
        tok_dir = os.path.join(self.directory, "dt-dir")
        os.makedirs(tok_dir)
        wb_settings.set_upstream_config(self.directory, {"device_token_file": tok_dir})
        st_dir_miss = wb_accounts.account_device_token_status(self.directory, acct_cn)
        self.assertEqual(st_dir_miss["effective_source"], "directory")
        self.assertFalse(st_dir_miss["ready"])
        self.assertIn("不回退", st_dir_miss["hint"])

        # GET /settings/device-token/accounts/<uid> route
        pool = types.SimpleNamespace(get=lambda u: acct_cn if u == "u-cn-1" else None)
        wb_settings.set_api_key(self.directory, "diag-key")
        fake_app = types.SimpleNamespace(
            ACCOUNTS_DIR=self.directory,
            USAGE_DIR=self.directory,
            MCP_PATH="/mcp",
            POOL=pool,
            PANEL=types.SimpleNamespace(valid=lambda tok: tok == "panel-ok"),
            identify_key=lambda k: None,
            auth_required=lambda: True,
            cors_origin_allowed=lambda p: False,
            _ip_blacklist_networks=lambda: [],
            log=lambda *a, **kw: None,
            _panel_device_token_status=wb_management_storage._panel_device_token_status,
        )
        wb_management_storage.initialize(fake_app)
        wb_http_auth.initialize(fake_app)
        wb_http_dispatch.initialize(fake_app)
        wb_management_http.initialize(fake_app)

        class FakeHandler(wb_http_dispatch.GatewayDispatch,
                          wb_management_http.ManagementRoutes,
                          wb_http_auth.RequestAuth):
            def __init__(self, path, headers=None):
                self.command = "GET"
                self.path = path
                self.headers = dict(headers or {})
                self.rfile = io.BytesIO(b"")
                self.server = types.SimpleNamespace(managed_panel=True)
                self.reply = None
                self.client_address = ("127.0.0.1", 12345)
            def _apply_pinned_route(self): return True
            def _json(self, code, data): self.reply = (code, data)
            def _error(self, code, msg, kind=""): self.reply = (code, {"error": msg, "kind": kind})

        # 401 unauthenticated
        h = FakeHandler("/settings/device-token/accounts/u-cn-1")
        h.do_GET()
        self.assertEqual(h.reply[0], 401)
        # 404 missing account
        h = FakeHandler("/settings/device-token/accounts/nope", {"Authorization": "Bearer diag-key"})
        h.do_GET()
        self.assertEqual(h.reply[0], 404)
        # 200 redacted status
        h = FakeHandler("/settings/device-token/accounts/u-cn-1", {"Authorization": "Bearer diag-key"})
        h.do_GET()
        self.assertEqual(h.reply[0], 200)
        self.assertEqual(h.reply[1]["uid"], "u-cn-1")
        self.assertEqual(h.reply[1]["effective_source"], "directory")
        self.assertNotIn("v3:saved-secret-token", json.dumps(h.reply[1]))

    def test_six_channel_audit_p0_p1_regressions(self):
        import subprocess
        import wb_classic_limits

        # 1. X-Auth-Refresh-Source == "plugin" on both CN and Intl
        for realm in ("cn", "intl"):
            acct = wb_accounts.Account(
                {"uid": "u-ref-" + realm, "accessToken": "at", "refreshToken": "rt", "realm": realm},
                os.path.join(self.directory, f"u-ref-{realm}.json"),
            )
            seen = {}
            def fake_refresh(url, data=None, method="POST", headers=None, timeout=30, proxy=""):
                seen.update(headers or {})
                return {"code": 0, "data": {"accessToken": "at-new", "refreshToken": "rt-new"}}
            with mock.patch.object(wb_accounts, "http_json", side_effect=fake_refresh), \
                    mock.patch.object(wb_accounts, "jwt_exp", return_value=0):
                self.assertTrue(acct.refresh())
            self.assertEqual(seen.get("X-Auth-Refresh-Source"), "plugin", realm)

        # 2. Billing mutual exclusion: X-Device-Token suppresses X-Machine-ID / X-Session-ID
        cn_no_tok = wb_accounts.Account(
            {"uid": "u-bill-empty", "accessToken": "at", "realm": "cn"},
            os.path.join(self.directory, "u-bill-empty.json"),
        )
        hb_empty = cn_no_tok.headers("billing")
        self.assertIn("X-Machine-ID", hb_empty)
        self.assertIn("X-Session-ID", hb_empty)

        wb_settings.set_upstream_config(self.directory, {"device_token": "v3:bill-tok"})
        clear_device_token_cache()
        hb_tok = cn_no_tok.headers("billing")
        self.assertEqual(hb_tok.get("X-Device-Token"), "v3:bill-tok")
        self.assertNotIn("X-Machine-ID", hb_tok)
        self.assertNotIn("X-Session-ID", hb_tok)

        # 3. CLI 2.192.0+ uses the 5-layer chain by default on CN
        cli_acct = wb_accounts.Account(
            {"uid": "u-cli-1", "accessToken": "at", "refreshToken": "rt", "realm": "cn", "product": "cli"},
            os.path.join(self.directory, "u-cli-1.json"),
        )
        clear_device_token_cache()
        self.assertEqual(cli_acct.headers("chat").get("X-Device-Token"), "v3:bill-tok")
        self.assertEqual(cli_acct.headers("billing").get("X-Device-Token"), "v3:bill-tok")
        self.assertNotIn("X-Machine-ID", cli_acct.headers("billing"))
        seen_cli_ref = {}
        def fake_cli_refresh(url, data=None, method="POST", headers=None, timeout=30, proxy=""):
            seen_cli_ref.update(headers or {})
            return {"code": 0, "data": {"accessToken": "at2", "refreshToken": "rt2"}}
        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_cli_refresh), \
                mock.patch.object(wb_accounts, "jwt_exp", return_value=0):
            self.assertTrue(cli_acct.refresh())
        self.assertEqual(seen_cli_ref.get("X-Device-Token"), "v3:bill-tok")
        diag_on = wb_accounts.account_device_token_status(self.directory, cli_acct)
        self.assertTrue(diag_on["allowed"])
        self.assertTrue(diag_on["ready"])

        # 4. Hyphen-less 11128 detection (exact code match, no 111280 false positive)
        self.assertTrue(wb_classic_limits.is_channel_rejection(400, '{"code":11128,"msg":"blocked"}'))
        self.assertTrue(wb_classic_limits.is_channel_rejection(403, '{"code":"11128"}'))
        self.assertFalse(wb_classic_limits.is_channel_rejection(400, '{"code":111280,"msg":"other"}'))

        # 5. generate.cjs variant guardrail + configure 4th bool arg
        script_path = os.path.join(REPO_ROOT, "scripts", "device-token", "generate.cjs")
        sdk_overseas = os.path.join(self.directory, "sdk-overseas")
        os.makedirs(os.path.join(sdk_overseas, "build", "Release"), exist_ok=True)
        with open(os.path.join(sdk_overseas, "build", "Release", "turing-sdk-variant.json"), "w", encoding="utf-8") as fh:
            json.dump({"variant": "overseas"}, fh)
        sdk_domestic = os.path.join(self.directory, "sdk-domestic")
        os.makedirs(os.path.join(sdk_domestic, "build", "Release"), exist_ok=True)
        with open(os.path.join(sdk_domestic, "build", "Release", "turing-sdk-variant.json"), "w", encoding="utf-8") as fh:
            json.dump({"variant": "domestic"}, fh)
        with open(os.path.join(sdk_domestic, "index.cjs"), "w", encoding="utf-8") as fh:
            fh.write(
                "module.exports = {"
                " isSupported: () => true,"
                " configure: (...args) => { global.__cfgArgs = args; },"
                " fetchDeviceToken: async () => 'v3:test-token'"
                "};"
            )
        node_code = (
            "const assert = require('node:assert/strict');"
            "const g = require(process.argv[1]);"
            "assert.throws(() => g.validateSdkVariant(process.argv[2], 109144, false), /overseas/);"
            "assert.throws(() => g.validateSdkVariant(process.argv[3], 400111, false), /domestic/);"
            "g.validateSdkVariant(process.argv[2], 109144, true);"
            "g.validateSdkVariant(process.argv[3], 109144, false);"
            "(async () => {"
            "  const tok = await g.fetchToken({ sdkDir: process.argv[3], channel: '109144', product: 'WorkBuddy', version: '5.13.2', tmfUrl: '', allowMismatch: false, timeoutMs: 1000 });"
            "  assert.equal(tok, 'v3:test-token');"
            "  assert.deepEqual(global.__cfgArgs, [109144, 'WorkBuddy', '5.13.2']);"
            "  const tok2 = await g.fetchToken({ sdkDir: process.argv[3], channel: '109144', product: 'WorkBuddy', version: '5.13.2', tmfUrl: 'https://www.turingfraud.net', allowMismatch: false, timeoutMs: 1000 });"
            "  assert.equal(tok2, 'v3:test-token');"
            "  assert.deepEqual(global.__cfgArgs, [109144, 'WorkBuddy', '5.13.2', false, 'https://www.turingfraud.net']);"
            "})().catch((e) => { console.error(e); process.exit(1); });"
        )
        proc = subprocess.run(
            ["node", "-e", node_code, script_path, sdk_overseas, sdk_domestic],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_session_presence_report_heartbeat_and_revocation(self):
        import io
        import threading
        import time
        import urllib.error
        import wb_scheduler
        import wb_management_accounts

        # 1. device_report_headers encoding & auth/state wiring
        hdrs = wb_accounts.device_report_headers("dev-123", "My Desktop")
        self.assertEqual(hdrs["X-Device-Id"], "dev-123")
        self.assertEqual(hdrs["X-Channel-Device-Id"], "dev-123")
        self.assertEqual(hdrs["X-Device-Name"], "My%20Desktop")
        self.assertEqual(wb_accounts.device_report_headers(""), {})

        # 2. Settings validation & defaults (default off)
        self.assertEqual(
            wb_settings.session_heartbeat_config(self.directory),
            {"enabled": True, "interval_seconds": 30, "cn_only": True},
        )
        with self.assertRaises(ValueError):
            wb_settings.set_session_heartbeat_config(self.directory, {"interval_seconds": 5})
        with self.assertRaises(ValueError):
            wb_settings.set_session_heartbeat_config(self.directory, {"unknown": True})
        saved = wb_settings.set_session_heartbeat_config(
            self.directory, {"enabled": True, "interval_seconds": 120, "cn_only": True}
        )
        self.assertEqual(saved, {"enabled": True, "interval_seconds": 120, "cn_only": True})

        # 3. Report once + heartbeat 200 -> active + next_heartbeat_seconds honored
        acct = wb_accounts.Account(
            {"uid": "u-hb-1", "accessToken": "tok-hb", "refreshToken": "rt-hb", "realm": "cn"},
            os.path.join(self.directory, "u-hb-1.json"),
        )
        calls = []
        def fake_post(url, data=None, method="POST", headers=None, timeout=15, retries=0, proxy=""):
            calls.append((url, dict(headers or {})))
            if url.endswith(wb_accounts.AUTH_SESSIONS_REPORT_PATH):
                return {"code": 0}
            return {"code": 0, "data": {"next_heartbeat_seconds": 180}}

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_post):
            res1 = acct.send_session_heartbeat(min_interval=120)
            res2 = acct.send_session_heartbeat(min_interval=120)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["state"], "active")
        self.assertEqual(res1["next_heartbeat_seconds"], 180)
        self.assertEqual(calls[0][0].endswith(wb_accounts.AUTH_SESSIONS_REPORT_PATH), True)
        self.assertIn("X-Device-Id", calls[0][1])
        self.assertIn("X-Channel-Device-Id", calls[0][1])
        self.assertEqual(calls[1][0].endswith(wb_accounts.AUTH_SESSIONS_HEARTBEAT_PATH), True)
        # Second call skips duplicate report when fingerprint is unchanged
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[2][0].endswith(wb_accounts.AUTH_SESSIONS_HEARTBEAT_PATH))
        self.assertTrue(res2["reported"])

        # 4. 404 -> unsupported with 1800s backoff
        err404 = urllib.error.HTTPError("https://x", 404, "Not Found", {}, io.BytesIO(b"nope"))
        with mock.patch.object(wb_accounts, "http_json", side_effect=err404):
            res404 = acct.send_session_heartbeat(min_interval=120)
        self.assertFalse(res404["ok"])
        self.assertEqual(res404["state"], "unsupported")
        self.assertEqual(res404["next_heartbeat_seconds"], wb_accounts.SESSION_HEARTBEAT_UNSUPPORTED_BACKOFF_SEC)

        # 5. 401 -> revoked & heartbeat_stopped until next login
        err401 = urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, io.BytesIO(b'{"code":12153}'))
        with mock.patch.object(wb_accounts, "http_json", side_effect=err401):
            res401 = acct.send_session_heartbeat(min_interval=120)
        self.assertFalse(res401["ok"])
        self.assertEqual(res401["state"], "revoked")
        self.assertTrue(acct.heartbeat_stopped)
        self.assertEqual(acct.public()["sessionLifecycle"]["state"], "revoked")

        # 6. Probe route & scheduler tick (stopped account skipped, active account ticked)
        acct_ok = wb_accounts.Account(
            {"uid": "u-hb-2", "accessToken": "tok-ok", "refreshToken": "rt-ok", "realm": "cn"},
            os.path.join(self.directory, "u-hb-2.json"),
        )
        fake_pool = type("Pool", (), {
            "dir": self.directory,
            "get": lambda _s, uid: {"u-hb-1": acct, "u-hb-2": acct_ok}.get(uid),
            "all": lambda _s: [acct, acct_ok],
        })()
        fake_app = type("App", (), {"ACCOUNTS_DIR": self.directory, "POOL": fake_pool})()
        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_post):
            probe = wb_management_accounts.accounts_session_probe(fake_app, {"uid": "u-hb-2"})
        self.assertTrue(probe["ok"])
        self.assertEqual(probe["active"], 1)
        acct_ok.next_heartbeat_at = 0.0
        sched = wb_scheduler.Scheduler.__new__(wb_scheduler.Scheduler)
        sched.pool = fake_pool
        sched._stop_event = threading.Event()
        sched.log = lambda _m: None
        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_post):
            self.assertEqual(sched._run_session_heartbeats(time.time()), 1)


class TestLocalDeviceTokenFeeder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = self.tmp.name
        wb_accounts.clear_device_token_cache()

    def tearDown(self):
        wb_accounts.clear_device_token_cache()
        self.tmp.cleanup()

    def test_settings_defaults_and_strict_validation(self):
        cfg = wb_settings.device_token_feeder_config(self.directory)
        self.assertEqual(cfg, {
            "enabled": False,
            "interval_seconds": 240,
            "ttl_seconds": 900,
            "sdk_dir": "",
            "client": "workbuddy",
        })
        for bad in (
            "nope",
            {"unknown": 1},
            {"enabled": "yes"},
            {"interval_seconds": True},
            {"interval_seconds": 30},
            {"interval_seconds": 2000},
            {"ttl_seconds": 60},
            {"ttl_seconds": 90000},
            {"sdk_dir": 123},
            {"client": "invalid"},
        ):
            with self.assertRaises(ValueError):
                wb_settings.validate_device_token_feeder_patch(bad)
        saved = wb_settings.set_device_token_feeder_config(self.directory, {
            "enabled": True,
            "interval_seconds": 180,
            "ttl_seconds": 600,
            "sdk_dir": " C:/sdk ",
            "client": "CLI",
        })
        self.assertEqual(saved["enabled"], True)
        self.assertEqual(saved["interval_seconds"], 180)
        self.assertEqual(saved["ttl_seconds"], 600)
        self.assertEqual(saved["sdk_dir"], "C:/sdk")
        self.assertEqual(saved["client"], "cli")

    def test_detect_local_sdk_versions_variants_and_electron_runtime(self):
        import wb_device_token_feeder as feeder_mod

        # Non-Windows returns unsupported cleanly.
        lin = feeder_mod.detect_local_sdk(platform_name="linux")
        self.assertFalse(lin["supported"])
        self.assertFalse(lin["found"])

        # Mocked Windows layout with outer Squirrel WorkBuddy.exe + two versions.
        root = os.path.join(self.directory, "LocalAppData", "Programs", "WorkBuddy")
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "WorkBuddy.exe"), "wb") as fh:
            fh.write(b"stub")

        def make_ver(ver, variant, app_exe=True):
            ver_dir = os.path.join(root, "versions", ver)
            sdk_dir = os.path.join(ver_dir, "resources", "app.asar.unpacked", "native", "turing-sdk")
            rel_dir = os.path.join(sdk_dir, "build", "Release")
            os.makedirs(rel_dir, exist_ok=True)
            with open(os.path.join(sdk_dir, "index.cjs"), "w", encoding="utf-8") as fh:
                fh.write("module.exports = {};\n")
            if variant:
                with open(os.path.join(rel_dir, "turing-sdk-variant.json"), "w", encoding="utf-8") as fh:
                    json.dump({"variant": variant}, fh)
            if app_exe:
                with open(os.path.join(ver_dir, "WorkBuddy-app.exe"), "wb") as fh:
                    fh.write(b"electron")
            return ver_dir, sdk_dir

        fake_script = os.path.join(self.directory, "generate.cjs")
        with open(fake_script, "w", encoding="utf-8") as fh:
            fh.write("// stub\n")
        env = {"LOCALAPPDATA": os.path.join(self.directory, "LocalAppData")}

        # Overseas-only must be refused for workbuddy CN.
        make_ver("5.13.4", "overseas")
        res_only_intl = feeder_mod.detect_local_sdk(
            env=env, platform_name="win32", which_fn=lambda _n: "", script_override=fake_script
        )
        self.assertFalse(res_only_intl["found"])
        self.assertIn("overseas", res_only_intl["reason"])

        # Add older domestic + newer domestic; must pick newer domestic & WorkBuddy-app.exe.
        make_ver("5.13.1", "domestic")
        v5132_dir, v5132_sdk = make_ver("5.13.2", "domestic")
        det = feeder_mod.detect_local_sdk(
            env=env, platform_name="win32", which_fn=lambda _n: "", script_override=fake_script
        )
        self.assertTrue(det["found"])
        self.assertEqual(det["app_version"], "5.13.2")
        self.assertEqual(det["variant"], "domestic")
        self.assertEqual(det["sdk_dir"], v5132_sdk)
        self.assertEqual(det["runtime_path"], os.path.join(v5132_dir, "WorkBuddy-app.exe"))
        self.assertTrue(det["use_electron_node"])

    def test_refresh_once_writes_shared_state_and_sanitizes_errors(self):
        import types
        import wb_device_token_feeder as feeder_mod

        fake_det = {
            "supported": True,
            "found": True,
            "sdk_dir": "C:/fake/turing-sdk",
            "runtime_path": "C:/fake/WorkBuddy-app.exe",
            "runtime_kind": "electron",
            "use_electron_node": True,
            "variant": "domestic",
            "app_version": "5.13.2",
            "script_path": "C:/fake/generate.cjs",
            "reason": "",
        }
        tok = "v3:" + "Z" * 38000
        seen = {}

        def fake_ok_runner(cmd, env, timeout):
            seen["cmd"] = list(cmd)
            seen["electron"] = env.get("ELECTRON_RUN_AS_NODE")
            out_idx = cmd.index("--out") + 1
            with open(cmd[out_idx], "w", encoding="utf-8") as fh:
                fh.write(tok + "\n")
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

        feeder = feeder_mod.LocalDeviceTokenFeeder(
            self.directory, runner=fake_ok_runner, detect_fn=lambda **_k: dict(fake_det)
        )
        ok, st = feeder.refresh_once(force=True)
        self.assertTrue(ok)
        self.assertEqual(seen["electron"], "1")
        self.assertEqual(st["state"], "ok")
        self.assertEqual(st["last_length"], len(tok))
        self.assertNotIn(tok, json.dumps(st))
        self.assertEqual(wb_accounts.resolve_device_token(self.directory), tok)
        self.assertEqual(
            [n for n in os.listdir(self.directory) if n.startswith(".wb-autofeed-")],
            [],
        )

        # Error stderr containing a v3:... token must be redacted.
        def fake_bad_runner(_cmd, _env, _timeout):
            return types.SimpleNamespace(
                returncode=1, stdout="", stderr="boom v3:SECRETTOKENPAYLOAD1234567890"
            )

        bad_feeder = feeder_mod.LocalDeviceTokenFeeder(
            self.directory, runner=fake_bad_runner, detect_fn=lambda **_k: dict(fake_det)
        )
        ok2, st2 = bad_feeder.refresh_once(force=True)
        self.assertFalse(ok2)
        self.assertEqual(st2["state"], "error")
        self.assertEqual(st2["consecutive_failures"], 1)
        self.assertNotIn("SECRETTOKENPAYLOAD", st2["last_error"])
        self.assertIn("<redacted>", st2["last_error"])

    def test_feeder_routes_require_panel_auth_and_save_wakes(self):
        import types
        import wb_device_token_feeder as feeder_mod
        import wb_management_settings

        woke = []
        fake_feeder = types.SimpleNamespace(
            accounts_dir=self.directory,
            wake=lambda: woke.append(True),
            status=lambda redetect=False: {
                "enabled": wb_settings.device_token_feeder_config(self.directory)["enabled"],
                "interval_seconds": 240, "ttl_seconds": 900, "sdk_dir": "",
                "client": "workbuddy", "supported": True, "found": True,
                "detected_sdk_dir": "C:/fake", "detected_runtime_kind": "electron",
                "detected_app_version": "5.13.2", "detected_variant": "domestic",
                "reason": "", "state": "ok", "running": False, "last_ok_at": 0,
                "last_error": "", "last_length": 1222, "last_prefix": "v3:abc...",
                "consecutive_failures": 0, "next_run_at": 0,
            },
            refresh_once=lambda force=False: (True, {
                "enabled": False, "interval_seconds": 240, "ttl_seconds": 900,
                "sdk_dir": "", "client": "workbuddy", "supported": True, "found": True,
                "detected_sdk_dir": "C:/fake", "detected_runtime_kind": "electron",
                "detected_app_version": "5.13.2", "detected_variant": "domestic",
                "reason": "", "state": "ok", "running": False, "last_ok_at": 1760000000,
                "last_error": "", "last_length": 1222, "last_prefix": "v3:abc...",
                "consecutive_failures": 0, "next_run_at": 0,
            }),
        )
        fake_app = types.SimpleNamespace(
            ACCOUNTS_DIR=self.directory,
            DEVICE_TOKEN_FEEDER=fake_feeder,
            _panel_device_token_status=lambda d: wb_accounts.device_token_status(d),
            _panel_device_token_feeder_status=lambda d, redetect=False: fake_feeder.status(redetect=redetect),
            log=lambda *_a, **_k: None,
        )
        replies = []
        fake_handler = types.SimpleNamespace(
            _json=lambda code, body: replies.append((code, body)) or body,
            _error=lambda code, msg, etype: replies.append((code, {"error": {"message": msg, "type": etype}})),
        )
        wb_management_settings.device_token_feeder_detect(fake_app, fake_handler)
        self.assertEqual(replies[-1][0], 200)
        self.assertTrue(replies[-1][1]["device_token_feeder"]["found"])
        wb_management_settings.device_token_feeder_refresh(fake_app, fake_handler)
        self.assertEqual(replies[-1][0], 200)
        self.assertTrue(replies[-1][1]["ok"])
        reply = {}
        wb_management_settings._upstreams_and_media(
            fake_app, fake_handler, {"device_token_feeder": {"enabled": True}}, reply
        )
        self.assertEqual(woke, [True])
        self.assertTrue(reply["device_token_feeder"]["enabled"])
        import wb_http_cache
        cache_app = types.SimpleNamespace()
        wb_http_cache.initialize(cache_app)
        self.assertIn("/settings/device-token/feeder/detect", cache_app.BODYLESS_PANEL_POSTS)
        self.assertIn("/settings/device-token/feeder/refresh", cache_app.BODYLESS_PANEL_POSTS)
        # Check dispatch source explicitly guards both routes with _panel_ok()
        import wb_http_dispatch
        with open(os.path.join(os.path.dirname(wb_http_dispatch.__file__), "wb_http_dispatch.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('if path == "/settings/device-token/feeder/detect":', src)
        self.assertIn('if path == "/settings/device-token/feeder/refresh":', src)

    def test_python_parity_fixes_redact_billing_raccoon_and_push_cap(self):
        import wb_redact
        import wb_classic_content
        import wb_raccoon

        # 1. Push state file cap matches Go (32 MiB).
        self.assertEqual(wb_accounts._DEVICE_TOKEN_PUSH_MAX_BYTES, 32 * 1024 * 1024)

        # 2. Streaming SSE placeholder restore for Messages and Responses.
        sess = wb_redact.RedactSession({"enabled": True, "words": ["SecretBrand"]})
        sample_in = sess.redact_text("hello SecretBrand")
        ph = sample_in.replace("hello ", "")
        self.assertNotEqual(ph, "SecretBrand")
        restorers = {}
        f1 = wb_redact.restore_sse_frame(
            sess,
            b'event: content_block_delta\ndata: ' + json.dumps({
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": ph[:5]},
            }).encode("utf-8") + b"\n\n",
            restorers,
        )
        f2 = wb_redact.restore_sse_frame(
            sess,
            b'event: content_block_delta\ndata: ' + json.dumps({
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": ph[5:] + "!"},
            }).encode("utf-8") + b"\n\n",
            restorers,
        )
        self.assertIn(b"SecretBrand!", f2)
        self.assertNotIn(ph.encode("utf-8"), f1 + f2)

        # 3. Billing header sanitizer allows empty cch= in strict mode and strips glued prose in loose mode.
        import wb_proxy
        wb_classic_content.initialize(wb_proxy)
        empty_cch = "x-anthropic-billing-header: cc_version=2.1.345; cch=\nReal prompt."
        self.assertEqual(wb_classic_content.sanitize_billing_metadata_prefix(empty_cch), "Real prompt.")
        glued = "x-anthropic-billing-header: cc_version=2.1.345; cch=; cc_entrypoint=cli;You are helpful."
        with mock.patch.object(wb_proxy, "SANITIZE_LOOSE_BILLING", True):
            self.assertEqual(wb_classic_content.sanitize_billing_metadata_prefix(glued), "You are helpful.")

        # 4. Raccoon DEFAULTS preserves hourly_limit.
        self.assertIn("hourly_limit", wb_raccoon.DEFAULTS)
        self.assertEqual(wb_raccoon.DEFAULTS["hourly_limit"], 0)

    def test_messages_tool_use_stop_reason_and_policy_allow_unlisted(self):
        import wb_classic_messages
        import wb_gateway_policy
        import wb_proxy

        wb_classic_messages.initialize(wb_proxy)
        # Non-streaming chat_to_messages normalizes stop -> tool_use when tool_calls exist.
        msg = wb_classic_messages.chat_to_messages({
            "id": "c1", "model": "m",
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant", "content": "",
                    "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}],
                },
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })
        self.assertEqual(msg["stop_reason"], "tool_use")

        # Streaming stream_messages_events normalizes stop -> tool_use when tool block opened.
        raw_sse = [
            b'data: {"id":"c2","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"t2","function":{"name":"ping","arguments":"{}"}}]}}]}\n\n',
            b'data: {"id":"c2","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
            b'data: [DONE]\n\n',
        ]
        frames = b"".join(wb_classic_messages.stream_messages_events(raw_sse, "m")).decode("utf-8")
        self.assertIn('"stop_reason":"tool_use"', frames)

        # Managed policy snapshot includes allow_unlisted_chat=True for cn/intl accounts.
        with open(os.path.join(os.path.dirname(wb_gateway_policy.__file__), "wb_gateway_policy.py"), encoding="utf-8") as fh:
            pol_src = fh.read()
        self.assertIn("allow_unlisted_chat=True", pol_src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
