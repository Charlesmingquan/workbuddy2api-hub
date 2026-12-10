# -*- coding: utf-8 -*-
"""Regression tests for retired `hy3` removal and 11102 daily-chat fallback (Issue #97)."""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_accounts as A
import wb_catalog as C
import wb_proxy as P


class RetiredHy3Tests(unittest.TestCase):
    def test_hy3_removed_from_static_catalogs_and_ui_order(self):
        intl_ids = {m.get("id") for m in C.STATIC_INTL_MODELS}
        cn_ids = {m.get("id") for m in C.STATIC_CN_MODELS}
        self.assertNotIn("hy3", intl_ids)
        self.assertNotIn("hy3", cn_ids)
        self.assertIn("hy3-x", cn_ids)
        self.assertNotIn("hy3", P.INTL_UI_ORDER)
        self.assertNotIn("hy3", P.CN_UI_ORDER)

    def test_code_11102_service_info_not_found_triggers_daily_chat_fallback(self):
        detail = '{"code":11102,"msg":"model [hy3] service info not found","requestId":"r1"}'
        self.assertTrue(A._daily_chat_model_fallback_allowed(400, detail))
        self.assertTrue(
            A._daily_chat_model_fallback_allowed(400, "model service info not found"))

    def test_web_conversation_create_allows_fallback_on_11102(self):
        import io
        import urllib.error
        acc = A.Account({"uid": "u-web-11102", "accessToken": "t", "realm": "intl"})
        raw = b'{"code":11102,"msg":"model [hy3] service info not found"}'

        def fake_http_err(*a, **k):
            raise urllib.error.HTTPError(
                "https://www.workbuddy.ai/console/as/conversations/",
                400, "Bad Request", {}, io.BytesIO(raw))

        with mock.patch.object(A, "urlopen", side_effect=fake_http_err):
            conv, fail = acc._web_conversation_create({"prompt": "Hi", "model": "hy3"})
        self.assertIsNone(conv)
        self.assertTrue(fail["retryable"])

        class _OkResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return raw

        with mock.patch.object(A, "urlopen", return_value=_OkResp()):
            conv2, fail2 = acc._web_conversation_create({"prompt": "Hi", "model": "hy3"})
        self.assertIsNone(conv2)
        self.assertTrue(fail2["retryable"])

    def test_free_model_candidates_stops_at_freshest_non_empty_layer(self):
        old_live = P._models_cache.get("intl")
        old_dir = P.CATALOG_CACHE_DIR
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "product-config-intl.json"), "w",
                      encoding="utf-8") as fh:
                fh.write('{"models":[{"id":"hy3","credits":"x0.00"}]}')
            P._models_cache["intl"] = {
                "at": time.time(),
                "data": [("hy4free", {"credits": "x0.00"})],
            }
            P.CATALOG_CACHE_DIR = d
            try:
                self.assertEqual(P.free_model_candidates("intl"), ["hy4free"])
            finally:
                P.CATALOG_CACHE_DIR = old_dir
                if old_live is None:
                    P._models_cache.pop("intl", None)
                else:
                    P._models_cache["intl"] = old_live


if __name__ == "__main__":
    unittest.main()
