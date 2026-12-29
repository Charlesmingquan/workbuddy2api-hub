# -*- coding: utf-8 -*-
"""Refresh phase journal: bounded, atomic, secret-free.

Run with: python tests/_test_refresh_journal.py
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts


class RefreshJournalTests(unittest.TestCase):
    def test_journal_roundtrip_phase(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb_accounts._refresh_journal_write(tmp, "u-pending", "pending")
            data = wb_accounts._refresh_journal_read(tmp)
            self.assertEqual(data["u-pending"]["phase"], "pending")
            wb_accounts._refresh_journal_write(tmp, "u-pending", "committed")
            data = wb_accounts._refresh_journal_read(tmp)
            self.assertEqual(data["u-pending"]["phase"], "committed")

    def test_journal_is_secret_free_and_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(wb_accounts._REFRESH_JOURNAL_MAX + 10):
                wb_accounts._refresh_journal_write(tmp, "u-%d" % i, "committed", "reason")
            data = wb_accounts._refresh_journal_read(tmp)
            self.assertLessEqual(len(data), wb_accounts._REFRESH_JOURNAL_MAX)
            self.assertFalse(os.path.exists(os.path.join(tmp, "_REFRESH_JOURNAL_FILE")))
            raw = open(os.path.join(tmp, ".wb-refresh-journal.json"), encoding="utf-8").read()
            self.assertNotIn("secret", raw.lower())
            self.assertNotIn("Bearer", raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
