#!/usr/bin/env python3
"""Tests for Plan A (recent request list cap) and Plan B (atomic usage pruning + summary rollup)."""
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

with tempfile.TemporaryDirectory(prefix="usage-retention-import-") as startup:
    with patch.dict(os.environ, {"ACCOUNTS_DIR": startup, "WB_PROXY_USAGE_DIR": startup}):
        import wb_proxy as P

import wb_pricing
import wb_settings
import wb_usage_io


class UsageRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="usage-retention-")
        self.addCleanup(self.temp.cleanup)
        self.root = self.temp.name
        self.accounts_dir = os.path.join(self.root, "accounts")
        self.usage_dir = os.path.join(self.root, "usage")
        os.makedirs(self.accounts_dir, exist_ok=True)
        os.makedirs(self.usage_dir, exist_ok=True)
        self.log_path = os.path.join(self.usage_dir, "usage.jsonl")
        self.index_path = os.path.join(self.usage_dir, "usage-recent-index.json")

        for obj, key, value in [
            (P, "ACCOUNTS_DIR", self.accounts_dir),
            (P, "USAGE_DIR", self.usage_dir),
            (P, "USAGE_LOG", self.log_path),
            (P, "RECENT_INDEX_FILE", self.index_path),
        ]:
            m = patch.object(obj, key, value)
            m.start()
            self.addCleanup(m.stop)

        wb_pricing.set_data_dir(self.usage_dir)
        wb_pricing.set_settings_dir(self.accounts_dir)
        self.addCleanup(P._invalidate_usage_after_prune)
        P._invalidate_usage_after_prune()

    def _append_row(self, at, *, realm="intl", model="gpt-5-chat", account="acct-1",
                    key="sk-k1", outcome="completed", pt=100, ct=50, rt=10,
                    cached=20, credit=1.5, elapsed=400, ttft=120):
        row = {
            "at": at,
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(at)),
            "realm": realm,
            "model": model,
            "account": account,
            "stream": True,
            "outcome": outcome,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "reasoning_tokens": rt,
            "cached_tokens": cached,
            "total_tokens": pt + ct + rt,
            "credit": credit,
            "elapsed_ms": elapsed,
            "ttft_ms": ttft,
            "tokens_per_sec": 25.0,
        }
        if key is not None:
            row["key"] = key
        if outcome != "completed":
            row["error"] = True
            row["status"] = 429
            row["message"] = "rate limited"
        self.assertGreater(wb_usage_io.append_line(self.log_path, json.dumps(row)), 0)

    def test_settings_defaults_and_validation(self):
        cfg = wb_settings.usage_config(self.accounts_dir)
        self.assertEqual(cfg["recent_max_rows"], 1000)
        self.assertEqual(cfg["retention_days"], 0)
        self.assertEqual(cfg["retention_max_rows"], 0)

        saved = wb_settings.set_usage_config(self.accounts_dir, {
            "recent_max_rows": 0,
            "retention_days": 30,
            "retention_max_rows": 50000,
        })
        self.assertEqual(saved["recent_max_rows"], 0)
        cfg2 = wb_settings.usage_config(self.accounts_dir)
        self.assertEqual(cfg2["retention_days"], 30)
        self.assertEqual(cfg2["retention_max_rows"], 50000)

        with self.assertRaises(ValueError):
            wb_settings.validate_usage_patch({"hour_keep_hours": 0})
        with self.assertRaises(ValueError):
            wb_settings.validate_usage_patch({"retention_days": -1})
        with self.assertRaises(ValueError):
            wb_settings.validate_usage_patch({"recent_max_rows": 9999999})

    def test_recent_usage_max_rows_cap_unfiltered_and_filtered(self):
        now = time.time()
        for i in range(60):
            outcome = "failed" if i % 2 == 0 else "completed"
            self._append_row(now - (60 - i) * 10, account="acct-%d" % (i % 3), outcome=outcome)

        # Direct Python caller default max_rows=None remains uncapped.
        uncapped = P.recent_usage(limit=20, realm="intl", page=1)
        self.assertEqual(uncapped["total"], 60)
        self.assertFalse(uncapped["capped"])
        self.assertEqual(uncapped["max_rows"], 0)

        # Capped to 25 rows across 20-per-page pagination -> page 2 only has 5 rows.
        p1 = P.recent_usage(limit=20, realm="intl", page=1, max_rows=25)
        self.assertTrue(p1["capped"])
        self.assertEqual(p1["total"], 25)
        self.assertEqual(p1["raw_total"], 60)
        self.assertEqual(p1["total_pages"], 2)
        self.assertEqual(len(p1["rows"]), 20)

        p2 = P.recent_usage(limit=20, realm="intl", page=2, max_rows=25)
        self.assertEqual(len(p2["rows"]), 5)
        self.assertEqual(p2["page"], 2)

        # Filtered scan respects max_rows boundary cleanly.
        pf = P.recent_usage(limit=4, realm="intl", page=2, outcome="failed", max_rows=6)
        self.assertTrue(pf["capped"])
        self.assertEqual(pf["total"], 6)
        self.assertEqual(pf["total_pages"], 2)
        self.assertEqual(len(pf["rows"]), 2)

    def test_prune_preserves_multirealm_aggregates_and_is_cumulative(self):
        now = time.time()
        day = 86400.0
        # Old rows (20d and 10d ago) across intl, cn, raccoon + various outcomes/keys.
        for idx, (age_days, realm, model, acct, key, outcome, credit) in enumerate([
            (20, "intl", "gpt-5-chat", "u-intl-1", "k1", "completed", 2.25),
            (20, "intl", "gpt-5-chat", "u-intl-1", "k1", "failed", 0.50),
            (19, "cn", "deepseek-v3-2-volc", "u-cn-1", "k2", "completed", 3.10),
            (18, "raccoon", "sensechat-code", "u-rac-1", None, "completed", 0.0),
            (12, "intl", "claude-sonnet-4-5", "u-intl-2", "k1", "upstream_aborted", 0.75),
            (11, "intl", "claude-sonnet-4-5", "u-intl-2", "", "client_aborted", 9.99),
            (9, "cn", "deepseek-v3-2-volc", "u-cn-2", "k2", "completed", 1.80),
        ]):
            self._append_row(
                now - age_days * day + idx,
                realm=realm,
                model=model,
                account=acct,
                key=key,
                outcome=outcome,
                pt=120 + idx * 10,
                ct=60 + idx * 5,
                rt=15,
                cached=30,
                credit=credit,
                elapsed=500 + idx * 20,
                ttft=150,
            )

        # Force rotation + compression into .segments/ so pruning tests sealed segments too!
        self.assertTrue(wb_usage_io.rotate(self.log_path, 1))
        wb_usage_io.maintain_archive(self.log_path, 1, threading.Event())

        # Recent rows (within last 2 days) in active usage.jsonl
        for i in range(4):
            self._append_row(
                now - (3 - i) * 3600,
                realm="intl" if i % 2 == 0 else "cn",
                model="gpt-5-chat",
                account="u-recent-%d" % (i % 2),
                key="k1",
                outcome="completed",
                credit=1.25,
            )

        with patch.dict(os.environ, {"WB_USAGE_CACHE": "0", "WB_COUNT_TTL": "0", "WB_STATS_TTL": "0"}):
            snap_before = {r: P.usage_snapshot(realm=r, ttl=0) for r in (None, "intl", "cn", "raccoon")}
            ana_before = {r: P.compute_usage_analytics(realm=r, ttl=0) for r in (None, "intl", "cn", "raccoon")}
            series_before = P.usage_timeseries(realm=None, range="all", bucket_seconds=86400, ttl=0)
            byacct_before = P.usage_by_account(ttl=0)

            # Prune everything older than 7 days -> drops all 7 old rows in .segments/, keeps 4 recent rows.
            res1 = P.prune_usage_history(keep_days=7, keep_rows=0, now=now)
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["pruned_rows"], 7)
            self.assertEqual(res1["kept_rows"], 4)
            self.assertTrue(os.path.isfile(wb_usage_io.pruned_path(self.log_path)))
            self.assertEqual(len(wb_usage_io.sealed_segments(self.log_path)), 0)

            recent_after = P.recent_usage(limit=50, realm=None, page=1)
            self.assertEqual(recent_after["total"], 4)

            for r in (None, "intl", "cn", "raccoon"):
                sa = P.usage_snapshot(realm=r, ttl=0)
                sb = snap_before[r]
                for fld in ("requests", "errors", "prompt_tokens", "completion_tokens",
                            "reasoning_tokens", "cached_tokens", "total_tokens"):
                    self.assertEqual(sa[fld], sb[fld], f"snap {r} {fld}")
                self.assertAlmostEqual(sa["credit"], sb["credit"], places=5, msg=f"snap {r} credit")
                self.assertAlmostEqual(sa["cost_cny"], sb["cost_cny"], places=5, msg=f"snap {r} cost_cny")

                aa = P.compute_usage_analytics(realm=r, ttl=0)
                ab = ana_before[r]
                for fld in ("requests", "errors", "prompt_tokens", "completion_tokens",
                            "reasoning_tokens", "cached_tokens", "total_tokens",
                            "ttft_ms_avg", "elapsed_ms_avg"):
                    self.assertEqual(aa["summary"]["all_time"][fld], ab["summary"]["all_time"][fld], f"ana {r} {fld}")
                self.assertAlmostEqual(aa["summary"]["all_time"]["credit"], ab["summary"]["all_time"]["credit"], places=5)
                self.assertAlmostEqual(aa["summary"]["all_time"]["cost_cny"], ab["summary"]["all_time"]["cost_cny"], places=5)

            series_after = P.usage_timeseries(realm=None, range="all", bucket_seconds=86400, ttl=0)
            self.assertEqual(
                sum(x["requests"] for x in series_after["series"]),
                sum(x["requests"] for x in series_before["series"]),
            )
            self.assertEqual(
                sum(x["total_tokens"] for x in series_after["series"]),
                sum(x["total_tokens"] for x in series_before["series"]),
            )

            byacct_after = P.usage_by_account(ttl=0)
            map_before = {x["account"]: x for x in byacct_before}
            map_after = {x["account"]: x for x in byacct_after}
            self.assertEqual(set(map_after), set(map_before))
            for k, v in map_before.items():
                self.assertEqual(map_after[k]["requests"], v["requests"])
                self.assertEqual(map_after[k]["total_tokens"], v["total_tokens"])

            # Second prune keeping only newest 2 rows cumulatively folds 2 more rows -> 2 left.
            res2 = P.prune_usage_history(keep_days=0, keep_rows=2, now=now)
            self.assertEqual(res2["pruned_rows"], 2)
            self.assertEqual(res2["kept_rows"], 2)
            self.assertEqual(P.usage_snapshot(realm=None, ttl=0)["requests"], snap_before[None]["requests"])

            # Prune ALL remaining rows (empty active usage.jsonl, only pruned.gz present) and
            # verify repeated calls NEVER double-count pruned.gz!
            res3 = P.prune_usage_history(keep_days=0, keep_rows=0, now=now)
            self.assertTrue(res3["skipped"])
            # Use keep_days=1 with future `now` so all remaining rows drop leaving 0-byte usage.jsonl
            res4 = P.prune_usage_history(keep_days=1, keep_rows=0, now=now + 10 * day)
            self.assertEqual(res4["pruned_rows"], 2)
            self.assertEqual(res4["kept_rows"], 0)
            self.assertEqual(P.recent_usage(limit=50, realm=None, page=1)["total"], 0)

            s_zero1 = P.usage_snapshot(realm=None, ttl=0)
            s_zero2 = P.usage_snapshot(realm=None, ttl=0)
            self.assertEqual(s_zero1["requests"], snap_before[None]["requests"])
            self.assertEqual(s_zero2["requests"], snap_before[None]["requests"])
            a_zero1 = P.compute_usage_analytics(realm=None, ttl=0)
            a_zero2 = P.compute_usage_analytics(realm=None, ttl=0)
            self.assertEqual(a_zero1["summary"]["all_time"]["requests"], ana_before[None]["summary"]["all_time"]["requests"])
            self.assertEqual(a_zero2["summary"]["all_time"]["requests"], ana_before[None]["summary"]["all_time"]["requests"])

    def test_http_recent_cap_and_prune_endpoint(self):
        now = time.time()
        for i in range(15):
            self._append_row(now - (15 - i) * 10, realm="intl")

        server = P.ThreadingHTTPServer(("127.0.0.1", 0), P.Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        def req(method, path, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {}
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
            return resp.status, data

        with patch.object(P.Handler, "_panel_ok", return_value=True), \
             patch.object(P.Handler, "_authorized", return_value=True):
            wb_settings.set_usage_config(self.accounts_dir, {"recent_max_rows": 8})
            status, recent = req("GET", "/usage/recent?limit=5&page=1&realm=intl")
            self.assertEqual(status, 200)
            self.assertTrue(recent["capped"])
            self.assertEqual(recent["total"], 8)
            self.assertEqual(recent["raw_total"], 15)

            status, err_prune = req("POST", "/usage/prune", {})
            self.assertEqual(status, 400)
            self.assertIn("error", err_prune)

            status, ok_prune = req("POST", "/usage/prune", {"retention_max_rows": 5})
            self.assertEqual(status, 200)
            self.assertEqual(ok_prune["pruned_rows"], 10)
            self.assertEqual(ok_prune["kept_rows"], 5)

            status, ret = req("GET", "/usage/retention")
            self.assertEqual(status, 200)
            self.assertIn("disk", ret)
            self.assertGreater(ret["disk"]["pruned_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
