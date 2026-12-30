# -*- coding: utf-8 -*-
"""路由调度中心（routing order）测试。

覆盖：
  1. 顺序校验：默认值、锁定阶段不可移动、重复/未知/缺失阶段拒绝；
  2. 设置读写：routing 默认配置、保存/读取、非法补丁拒绝；
  3. 动态加载：settings 改动后下一次调用立即读到新顺序；key_orders 按 Key 覆盖；
  4. 执行语义：默认顺序（模型降级先于跨出口）保持旧行为；realm 在前时
     模型打满先换出口，所有出口打满才换模型；非额度类错误不触发模型跳转；
  5. allow_model_fallback=False 时 open_upstream 不再内部换模型。
"""
import io
import json
import os
import sys
import tempfile
import types
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

_TMP = tempfile.mkdtemp(prefix="wb-routing-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_accounts
import wb_proxy
import wb_realm_fallback as rf
import wb_routing_order as order_mod
import wb_settings

ACCOUNTS = os.environ["ACCOUNTS_DIR"]


def _acct(realm):
    return types.SimpleNamespace(realm=realm, uid="acct-" + realm)


class RoutingOrderUnitTests(unittest.TestCase):
    def test_default_order_and_realm_first_flag(self):
        self.assertEqual(order_mod.normalize_order(None), order_mod.DEFAULT_ORDER)
        self.assertFalse(order_mod.realm_before_model(order_mod.DEFAULT_ORDER))
        swapped = order_mod.normalize_order([
            "alias", "unified", "hard_gate", "pinned", "restriction",
            "credit", "account", "realm_fallback", "model_fallback"])
        self.assertTrue(order_mod.realm_before_model(swapped))

    def test_invalid_orders_rejected(self):
        with self.assertRaises(ValueError):
            order_mod.normalize_order(["alias", "unified"])
        with self.assertRaises(ValueError):
            order_mod.normalize_order(list(order_mod.DEFAULT_ORDER) + ["alias"])
        with self.assertRaises(ValueError):
            order_mod.normalize_order([
                "alias", "unified", "hard_gate", "pinned", "restriction",
                "credit", "account", "model_fallback", "nope"])
        # 锁定阶段不能挪到后面
        with self.assertRaises(ValueError):
            order_mod.normalize_order([
                "unified", "alias", "hard_gate", "pinned", "restriction",
                "credit", "account", "model_fallback", "realm_fallback"])

    def test_key_orders_and_dynamic_lookup(self):
        swapped = list(order_mod.LOCKED_STAGES) + list(reversed(order_mod.ADJUSTABLE_STAGES))
        cfg = {
            "order": list(order_mod.DEFAULT_ORDER),
            "key_orders": {"key-a": swapped},
        }
        self.assertEqual(order_mod.order_for(cfg, "key-a"), tuple(swapped))
        self.assertEqual(order_mod.order_for(cfg, "other"), order_mod.DEFAULT_ORDER)

        with self.assertRaises(ValueError):
            order_mod.normalize_key_orders({"": order_mod.DEFAULT_ORDER})
        with self.assertRaises(ValueError):
            order_mod.normalize_key_orders({"k": ["alias"]})

    def test_settings_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg0 = wb_settings.routing_config(tmp)
            self.assertEqual(cfg0["order"], list(order_mod.DEFAULT_ORDER))
            self.assertEqual(cfg0["key_orders"], {})

            with self.assertRaises(ValueError):
                wb_settings.set_routing_config(tmp, {"order": ["alias"]})
            with self.assertRaises(ValueError):
                wb_settings.set_routing_config(tmp, {"bogus": 1})

            swapped = list(order_mod.LOCKED_STAGES) + ["realm_fallback", "model_fallback"]
            saved = wb_settings.set_routing_config(tmp, {
                "order": list(order_mod.DEFAULT_ORDER),
                "key_orders": {"k1": swapped},
            })
            self.assertEqual(saved["order"], list(order_mod.DEFAULT_ORDER))
            self.assertEqual(wb_settings.routing_order(tmp), tuple(order_mod.DEFAULT_ORDER))
            # 按 Key 覆盖优先；其他 Key / 匿名请求仍用全局顺序
            self.assertEqual(wb_settings.routing_order(tmp, "k1"), tuple(swapped))
            self.assertEqual(wb_settings.routing_order(tmp, "missing"),
                             tuple(order_mod.DEFAULT_ORDER))


class RoutingExecutionTests(unittest.TestCase):
    def setUp(self):
        wb_settings.set_realm_fallback_chain(ACCOUNTS, "")
        wb_settings.set_unified_models(ACCOUNTS, {})
        wb_settings.set_unified_models_enabled(ACCOUNTS, False)
        wb_settings.set_model_fallback_config(ACCOUNTS, {
            "enabled": False, "auto_chain": False, "chains": {}})
        wb_settings.set_routing_config(ACCOUNTS, {"order": list(order_mod.DEFAULT_ORDER),
                                                  "key_orders": {}})
        rf.reset_cache()
        wb_proxy.CURRENT_REALM = "cn"

    def _set_realm_first(self):
        swapped = list(order_mod.LOCKED_STAGES) + ["realm_fallback", "model_fallback"]
        wb_settings.set_routing_config(ACCOUNTS, {"order": swapped, "key_orders": {}})

    def test_default_order_keeps_model_fallback_inside_exit(self):
        wb_settings.set_realm_fallback_chain(ACCOUNTS, "cn>intl")
        wb_settings.set_model_fallback_config(ACCOUNTS, {
            "enabled": True, "auto_chain": False,
            "chains": {"m1": ["m2"]}})
        rf.reset_cache()
        seen = []

        def fake_open(payload, session_key=None, target_realm=None,
                      allow_realm_fallback=True, **kw):
            seen.append((target_realm, payload.get("model"), kw.get("allow_model_fallback", None)))
            if target_realm == "cn":
                raise wb_proxy.RateLimited(None, "usage exceeds frequency limit", wait=5)
            return "WB", _acct("intl"), "high"

        orig = wb_proxy.open_upstream_with_fallback
        orig_for = rf.model_for
        rf.model_for = lambda model, target, allowed=None, **kw: model
        wb_proxy.open_upstream_with_fallback = fake_open
        try:
            stream, _acct_, _effort, served = rf.open_cross_upstream(
                {"model": "m1"}, target_realm="cn")
        finally:
            wb_proxy.open_upstream_with_fallback = orig
            rf.model_for = orig_for
        self.assertEqual(served, "intl")
        # 默认顺序：不强制关闭内层模型降级（参数缺省 = True）
        self.assertEqual([row[2] for row in seen], [None, None])

    def test_realm_first_switches_exit_before_model(self):
        self._set_realm_first()
        wb_settings.set_realm_fallback_chain(ACCOUNTS, "cn>intl")
        wb_settings.set_model_fallback_config(ACCOUNTS, {
            "enabled": True, "auto_chain": False,
            "chains": {"m1": ["m2"]}})
        rf.reset_cache()
        seen = []

        def fake_open(payload, session_key=None, target_realm=None,
                      allow_realm_fallback=True, **kw):
            seen.append((target_realm, payload.get("model"), kw.get("allow_model_fallback")))
            if target_realm == "cn":
                raise wb_proxy.RateLimited(None, "usage exceeds frequency limit", wait=5)
            return "WB", _acct("intl"), "high"

        orig = wb_proxy.open_upstream_with_fallback
        orig_for = rf.model_for
        rf.model_for = lambda model, target, allowed=None, **kw: model
        wb_proxy.open_upstream_with_fallback = fake_open
        try:
            stream, _acct_, effort, served = rf.open_cross_upstream(
                {"model": "m1"}, target_realm="cn")
        finally:
            wb_proxy.open_upstream_with_fallback = orig
            rf.model_for = orig_for
        self.assertEqual((stream, served), ("WB", "intl"))
        self.assertEqual(seen, [("cn", "m1", False), ("intl", "m1", False)])

    def test_realm_first_hops_model_only_after_all_exits_fail(self):
        self._set_realm_first()
        wb_settings.set_realm_fallback_chain(ACCOUNTS, "cn>intl")
        wb_settings.set_model_fallback_config(ACCOUNTS, {
            "enabled": True, "auto_chain": False,
            "chains": {"m1": ["m2"]}})
        rf.reset_cache()
        seen = []

        def fake_open(payload, session_key=None, target_realm=None,
                      allow_realm_fallback=True, **kw):
            model = payload.get("model")
            seen.append((target_realm, model, kw.get("allow_model_fallback")))
            if model == "m1":
                raise wb_proxy.RateLimited(None, "usage exceeds frequency limit", wait=5)
            return "WB", _acct(target_realm), "high"

        orig = wb_proxy.open_upstream_with_fallback
        orig_for = rf.model_for
        rf.model_for = lambda model, target, allowed=None, **kw: model
        wb_proxy.open_upstream_with_fallback = fake_open
        try:
            stream, _acct_, effort, served = rf.open_cross_upstream(
                {"model": "m1"}, target_realm="cn")
        finally:
            wb_proxy.open_upstream_with_fallback = orig
            rf.model_for = orig_for
        self.assertEqual(served, "cn")
        self.assertEqual(seen, [
            ("cn", "m1", False),
            ("intl", "m1", False),
            ("cn", "m2", False),
        ])

    def test_realm_first_does_not_hop_model_on_pool_empty(self):
        self._set_realm_first()
        wb_settings.set_realm_fallback_chain(ACCOUNTS, "cn>intl")
        wb_settings.set_model_fallback_config(ACCOUNTS, {
            "enabled": True, "auto_chain": False,
            "chains": {"m1": ["m2"]}})
        rf.reset_cache()
        seen = []

        def fake_open(payload, session_key=None, target_realm=None,
                      allow_realm_fallback=True, **kw):
            seen.append((target_realm, payload.get("model")))
            raise RuntimeError("no usable account for m1")

        orig = wb_proxy.open_upstream_with_fallback
        orig_for = rf.model_for
        rf.model_for = lambda model, target, allowed=None, **kw: model
        wb_proxy.open_upstream_with_fallback = fake_open
        try:
            with self.assertRaises(RuntimeError):
                rf.open_cross_upstream({"model": "m1"}, target_realm="cn")
        finally:
            wb_proxy.open_upstream_with_fallback = orig
            rf.model_for = orig_for
        self.assertEqual(seen, [("cn", "m1"), ("intl", "m1")])

    def test_per_key_order_override_used_from_kwargs(self):
        swapped = list(order_mod.LOCKED_STAGES) + ["realm_fallback", "model_fallback"]
        wb_settings.set_routing_config(ACCOUNTS, {
            "order": list(order_mod.DEFAULT_ORDER),
            "key_orders": {"key-r": swapped},
        })
        wb_settings.set_realm_fallback_chain(ACCOUNTS, "cn>intl")
        wb_settings.set_model_fallback_config(ACCOUNTS, {
            "enabled": True, "auto_chain": False,
            "chains": {"m1": ["m2"]}})
        rf.reset_cache()
        seen = []

        def fake_open(payload, session_key=None, target_realm=None,
                      allow_realm_fallback=True, **kw):
            seen.append((target_realm, payload.get("model"), kw.get("allow_model_fallback")))
            if target_realm == "cn":
                raise wb_proxy.RateLimited(None, "usage exceeds frequency limit", wait=5)
            return "WB", _acct("intl"), "high"

        orig = wb_proxy.open_upstream_with_fallback
        orig_for = rf.model_for
        rf.model_for = lambda model, target, allowed=None, **kw: model
        wb_proxy.open_upstream_with_fallback = fake_open
        try:
            rf.open_cross_upstream({"model": "m1"}, target_realm="cn",
                                   routing_order=list(swapped))
        finally:
            wb_proxy.open_upstream_with_fallback = orig
            rf.model_for = orig_for
        self.assertEqual(seen, [("cn", "m1", False), ("intl", "m1", False)])


class _DummyResp(object):
    def read(self):
        return b'{"id":"ok"}'

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _StubPool(object):
    def __init__(self, accounts):
        self.accounts = list(accounts)
        self.affinity = wb_accounts.SessionAffinity()

    def count_ready(self, realm, model=None, allowed=None):
        return sum(
            1 for a in self.accounts
            if a.realm == realm
            and (allowed is None or a.uid in allowed)
            and a.ready(model=model)
        )

    def pick_for_session(self, realm=None, session_key=None, exclude=(),
                         model=None, page=None, allowed=None):
        for a in self.accounts:
            if a.realm != realm or a.uid in exclude:
                continue
            if allowed is not None and a.uid not in allowed:
                continue
            if a.ready(model=model):
                return a
        return None

    def apply_remaining_weights(self, weights=None):
        return None


class UpstreamModelFallbackSuppressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_accounts_dir = wb_proxy.ACCOUNTS_DIR
        self._old_pool = wb_proxy.POOL
        self._old_urlopen = wb_accounts.urlopen
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        wb_proxy.CONTENT_RESCUE.reset()
        wb_proxy.PROMPT_DEGRADE.reset()
        wb_settings.set_model_fallback_config(self.tmp.name, {
            "enabled": True, "auto_chain": False,
            "chains": {"deepseek-v4.1-flash": ["glm-5.3"]}})

    def tearDown(self):
        wb_proxy.CONTENT_RESCUE.reset()
        wb_proxy.PROMPT_DEGRADE.reset()
        wb_accounts.urlopen = self._old_urlopen
        wb_proxy.POOL = self._old_pool
        wb_proxy.ACCOUNTS_DIR = self._old_accounts_dir
        self.tmp.cleanup()

    def test_allow_model_fallback_false_stops_internal_hop(self):
        acc = wb_accounts.Account({"uid": "rt-acc-1", "accessToken": "tok", "realm": "intl"})
        wb_proxy.POOL = _StubPool([acc])
        tried = []

        def fake_urlopen(req, timeout=None, proxy=None):
            body = json.loads(req.data.decode("utf-8"))
            tried.append(body["model"])
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {},
                io.BytesIO(b'{"code":6004,"msg":"usage exceeds frequency limit"}'))

        wb_accounts.urlopen = fake_urlopen
        with self.assertRaises(wb_proxy.RateLimited):
            wb_proxy.open_upstream(
                {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                target_realm="intl", allow_model_fallback=False)
        self.assertEqual(tried, ["deepseek-v4.1-flash-sg"])


class RoutingHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_accounts_dir = wb_proxy.ACCOUNTS_DIR
        self._old_pool = wb_proxy.POOL
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        wb_proxy.API_KEY = "test-secret-key"
        self.panel_tok = wb_proxy.PANEL.create()

        class _EmptyPool(object):
            accounts = []

            def representative(self, realm=None):
                return None

            def count_ready(self, *a, **k):
                return 0

        wb_proxy.POOL = _EmptyPool()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), wb_proxy.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        wb_proxy.PANEL.revoke(self.panel_tok)
        wb_proxy.POOL = self._old_pool
        wb_proxy.ACCOUNTS_DIR = self._old_accounts_dir
        self.tmp.cleanup()

    def _request(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            exc.close()
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"raw": raw}
            return exc.code, parsed

    def test_settings_api_and_preview(self):
        panel = {"X-Panel-Token": self.panel_tok}
        code, data = self._request("GET", "/settings", headers=panel)
        self.assertEqual(code, 200)
        self.assertEqual(data.get("routing", {}).get("order"), list(order_mod.DEFAULT_ORDER))
        self.assertEqual(len(data.get("routing_stages") or []), len(order_mod.DEFAULT_ORDER))
        # locked metadata reaches the panel
        rows = {row["id"]: row for row in data.get("routing_stages") or []}
        self.assertTrue(rows["alias"]["locked"])
        self.assertFalse(rows["model_fallback"]["locked"])

        swapped = list(order_mod.LOCKED_STAGES) + ["realm_fallback", "model_fallback"]
        code, saved = self._request("POST", "/settings/save", body={
            "routing": {"order": swapped, "key_orders": {"key-z": swapped}}}, headers=panel)
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved.get("routing", {}).get("order"), swapped)

        code, data = self._request("GET", "/settings", headers=panel)
        self.assertEqual(code, 200)
        self.assertEqual(data.get("routing", {}).get("order"), swapped)
        self.assertEqual(data.get("routing", {}).get("key_orders", {}).get("key-z"), swapped)

        # invalid order rejected, stored value untouched
        code, bad = self._request("POST", "/settings/save", body={
            "routing": {"order": ["alias", "unified"]}}, headers=panel)
        self.assertEqual(code, 400, bad)

        code, prev = self._request("POST", "/settings/routing/preview", body={
            "model": "deepseek-v4.1-flash", "realm": "cn"}, headers=panel)
        self.assertEqual(code, 200, prev)
        self.assertTrue(prev.get("realm_first"))
        self.assertEqual([row["id"] for row in prev.get("stages") or []], swapped)
        self.assertIn("detail", prev["stages"][-1])


class RoutingDiagnoseAndCleanupTests(unittest.TestCase):
    def test_diagnose_reports_invalid_order(self):
        self.assertTrue(order_mod.diagnose(None)["valid"])
        self.assertFalse(order_mod.diagnose({"order": ["alias"]})["valid"])
        self.assertFalse(order_mod.diagnose({"order": list(order_mod.DEFAULT_ORDER), "bogus": 1})["valid"])
        self.assertTrue(order_mod.diagnose({"order": list(order_mod.DEFAULT_ORDER), "key_orders": {}})["valid"])

    def test_deleting_key_removes_key_order_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            swapped = list(order_mod.LOCKED_STAGES) + ["realm_fallback", "model_fallback"]
            wb_settings.set_api_keys(tmp, [
                {"id": "k1", "name": "a", "key": "key-aaaa1111", "realm": "intl"},
                {"id": "k2", "name": "b", "key": "key-bbbb2222", "realm": "cn"},
            ])
            wb_settings.set_routing_config(tmp, {"order": list(order_mod.DEFAULT_ORDER),
                                                 "key_orders": {"k1": swapped, "k2": swapped}})
            wb_settings.set_api_keys(tmp, [
                {"id": "k1", "name": "a", "key": "key-aaaa1111", "realm": "intl"},
            ], delete_ids=["k2"])
            cfg = wb_settings.routing_config(tmp)
            self.assertIn("k1", cfg["key_orders"])
            self.assertNotIn("k2", cfg["key_orders"])


if __name__ == "__main__":
    unittest.main()
