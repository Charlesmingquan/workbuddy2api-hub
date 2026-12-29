# -*- coding: utf-8 -*-
"""CN outbound identity alignment: X-Domain per product follows the official client.

Run with: python tests/_test_cn_identity_endpoint.py
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_identity


class CnIdentityEndpointTests(unittest.TestCase):
    def test_cn_endpoint_domain_alignment(self):
        base, dom = wb_identity.endpoint_for("cn", "cli")
        self.assertEqual(dom, "www.codebuddy.cn")
        self.assertTrue(base.startswith("https://"))
        base, dom = wb_identity.endpoint_for("cn", "workbuddy")
        self.assertEqual(dom, "www.workbuddy.cn")
        self.assertEqual(base, wb_identity.CN_CHAT_BASE)
        base, dom = wb_identity.endpoint_for("cn", "vscode")
        self.assertEqual(base, "https://www.workbuddy.cn")
        self.assertEqual(dom, "www.workbuddy.cn")

    def test_cn_cli_headers_match_agent2api(self):
        h = wb_identity.build_identity_headers(
            product="cli", realm="cn", uid="u-1", token="tok",
        )
        self.assertEqual(h["X-IDE-Type"], "CLI")
        self.assertEqual(h["X-Domain"], "www.codebuddy.cn")
        self.assertEqual(h["X-Agent-Runtime"], "other")
        self.assertTrue(h["User-Agent"].startswith("CLI/"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
