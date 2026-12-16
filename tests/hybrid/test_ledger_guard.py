"""Offline regression coverage for #129 using disposable WAL databases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr
import io
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_ledger as ledger


class LedgerGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        ledger.convert(self.root)
        self.db = ledger.Ledger(self.root, lambda row: "cn")
        self.addCleanup(self.db.close)
        self.guard = ledger._ConnectionGuard()
        replacement = patch.object(ledger, "_connections", self.guard)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_blocked_open_limits_pollers_and_recovers(self):
        entered, release = threading.Event(), threading.Event()
        original = sqlite3.connect

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("open was not released")
            return original(*args, **kwargs)

        def read():
            with self.db.connect() as cx:
                return cx.execute("SELECT count(*) FROM events").fetchone()

        self.guard.limit = 1
        errors = io.StringIO()
        with ThreadPoolExecutor(1) as pool, patch.object(sqlite3, "connect", side_effect=blocked) as connect:
            pending = pool.submit(read)
            try:
                self.assertTrue(entered.wait(3))
                with redirect_stderr(errors):
                    for _ in range(10):
                        with self.assertRaisesRegex(sqlite3.OperationalError, "stalled"):
                            ledger.Reader(self.db)
                self.assertEqual(connect.call_count, 1)
            finally:
                release.set()
            self.assertEqual(pending.result(), (0,))
        self.assertEqual(errors.getvalue().count("oldest=open"), 1)
        self.assertNotIn(str(self.root), errors.getvalue())
        self.assertEqual(read(), (0,))

    def test_stalled_close_allows_cleanup_and_preserves_rows(self):
        raw = b'{"at":1,"total_tokens":7}\n'
        self.db.append(raw)
        reader = ledger.Reader(self.db)
        self.assertFalse(self.guard.active)
        errors = io.StringIO()
        with patch.object(ledger, "time") as clock, redirect_stderr(errors):
            clock.monotonic.return_value = 100
            with self.guard.track("close"):
                clock.monotonic.return_value += self.guard.stall_seconds
                with self.assertRaises(sqlite3.OperationalError):
                    self.db.connection()
                with patch.object(self.guard, "track", wraps=self.guard.track) as track:
                    reader.close()
                    track.assert_called_once_with("close")
                with self.assertRaises(sqlite3.ProgrammingError):
                    reader.cx.execute("SELECT 1")
        self.assertIn("oldest=close", errors.getvalue())
        with ledger.Reader(self.db) as reopened:
            self.assertEqual(reopened.read(), raw)

    def test_contention_batches_and_isolates_failure(self):
        import json
        import time
        first, release = threading.Event(), threading.Event()
        original = self.db._append
        def write(cx, row, raw):
            if row["at"] == 1:
                first.set()
                release.wait(timeout=5)
            original(cx, row, raw)
            if row["at"] == 5:
                raise ValueError("injected after insert")
        with patch.object(self.db, "_append", write), ThreadPoolExecutor(16) as executor:
            def submit(i):
                return executor.submit(self.db.append, json.dumps({"at":i,"total_tokens":7}).encode()+b"\n")
            futures = [submit(1)]
            self.assertTrue(first.wait(3))
            futures.extend(submit(i) for i in range(2,17))
            until = time.monotonic()+3
            while len(self.db._writers) < 15 and time.monotonic() < until:
                time.sleep(.01)
            release.set()
            for i, future in enumerate(futures, 1):
                if i==5:
                    with self.assertRaises(ValueError):
                        future.result(5)
                else:
                    self.assertGreater(future.result(5), 0)
        self.assertLess(self.db.write_batches, 16)
        self.assertEqual(self.db.write_rows, 15)
        with self.db.connect() as cx:
            rows = sorted(json.loads(r[0])["at"] for r in cx.execute("SELECT raw FROM events"))
            self.assertEqual(rows, [i for i in range(1,17) if i != 5])
            self.assertEqual(cx.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_group_commit_failure_wakes_all_waiters_and_next_write_succeeds(self):
        from contextlib import contextmanager
        import time
        entered, release = threading.Event(), threading.Event()
        connect = self.db.connect
        calls = []
        @contextmanager
        def failing_connect(write):
            with connect(write) as cx:
                calls.append(write)
                if len(calls) == 1:
                    entered.set()
                    release.wait(5)
                yield cx
                if len(calls) == 2:
                    raise sqlite3.OperationalError("simulated disk error at commit")

        line = b'{"at":1,"total_tokens":7}\n'
        with patch.object(self.db, "connect", failing_connect), ThreadPoolExecutor(12) as ex:
            leader = ex.submit(self.db.append, line)
            self.assertTrue(entered.wait(3))
            others = [ex.submit(self.db.append, line) for _ in range(11)]
            try:
                until = time.monotonic()+3
                while len(self.db._writers) < 11 and time.monotonic()<until:
                    time.sleep(.01)
                self.assertEqual(len(self.db._writers), 11)
            finally:
                release.set()
            self.assertEqual(leader.result(5), len(line))
            for pending in others:
                with self.assertRaisesRegex(sqlite3.OperationalError,"simulated disk"):
                    pending.result(5)
        self.assertEqual(self.db.append(line), len(line))
        self.assertEqual(self.db.write_rows, 2)
        with connect() as cx:
            self.assertEqual(cx.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)

    def test_interrupted_waiter_cannot_strand_the_next_writer(self):
        line = b'{"at":1,"total_tokens":7}\n'
        db = self.db
        gate = db._append_gate
        original = gate.wait_for

        def interrupted(predicate):
            if db._writers:
                raise InterruptedError("interrupted while waiting")
            return original(predicate)

        db._flushing = True
        try:
            with patch.object(gate, "wait_for", interrupted), self.assertRaises(InterruptedError):
                db.append(line)
            self.assertEqual(db._writers, [])
        finally:
            db._flushing = False
        self.assertEqual(db.append(line), len(line))
        self.assertEqual(db.write_rows, 1)

    def test_failed_open_and_wrong_thread_close_release_slots(self):
        with patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("failed")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "failed"):
                self.db.connection()
        with closing(self.db.connection()) as cx, ThreadPoolExecutor(1) as pool:
            with self.assertRaises(sqlite3.ProgrammingError):
                pool.submit(cx.close).result()
            self.assertFalse(self.guard.active)
            self.assertEqual(cx.execute("PRAGMA trusted_schema").fetchone(), (0,))
        self.assertFalse(self.guard.active)


if __name__ == "__main__":
    unittest.main()
