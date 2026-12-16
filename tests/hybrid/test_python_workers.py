import sys
import json
import time
from unittest.mock import patch
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/"backend"))
import wb_workers as workers
import wb_settings
import wb_classic_content as content
import wb_credit_sync


class Workers(unittest.TestCase):
    def setUp(self):
        workers.configure(2)
        self.addCleanup(workers.stop)

    def test_ledger_updates_stay_on_coordinator(self):
        sync = wb_credit_sync.CreditAutoSync.__new__(wb_credit_sync.CreditAutoSync)
        sync._stop = threading.Event()
        keys = [("cn", str(i)) for i in range(4)]
        sync._pending = dict.fromkeys(keys, True)
        barrier = threading.Barrier(2, timeout=5)
        sync._refresh_account = lambda *args: (True, barrier.wait())
        owner = threading.get_ident()
        calls = []
        sync._process_key = lambda k, when, value: calls.append((k, threading.get_ident()))
        sync._refresh_due(keys)
        self.assertEqual(calls, [(k, owner) for k in keys])

    def test_local_fallback_counted_once(self):
        with patch.object(workers, "_acquire", return_value=None):
            before = workers.snapshot(0)["parent"]["tasks"].get("prepare", 0)
            self.assertEqual(workers.task("prepare", lambda: 42), 42)
            self.assertEqual(workers.snapshot(0)["parent"]["tasks"]["prepare"], before + 1)

    def test_fold_parallel_equals_local(self):
        days = [(str(i), [("a", 5, 2.5, 1), ("b", 2, 1.2, 3)]*40) for i in range(8)]
        self.assertEqual(workers.credit_days(days), workers.fold_days(days))
        stats = workers.snapshot(0)
        self.assertEqual(sum(s["completed"] for s in stats["workers"]), 2)

    def test_dead_worker_replaced(self):
        slot = workers._slots[0]
        pid = slot.proc.pid
        slot.proc.kill()
        slot.proc.wait(timeout=3)
        args = ([{"role":"user","content":"hello"}], "model", False, None, "system")
        result = workers.transform(content, *args)
        self.assertEqual(result[1]["content"], "hello")
        self.assertNotEqual(pid, slot.proc.pid)
        self.assertTrue(slot.done)

    def test_stop_unblocks_stalled_child_and_allows_restart(self):
        import subprocess
        from concurrent.futures import ThreadPoolExecutor
        with workers._lock:
            slot = workers._slots[0]
            slot.close()
            proc = slot.proc = subprocess.Popen(
                [sys.executable, "-I", "-c",
                 "import sys,time;sys.stdin.buffer.readline();time.sleep(12)"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        with ThreadPoolExecutor(1) as ex:
            try:
                result = ex.submit(workers.task, "tokens", len, "abc")
                until = time.monotonic()+3
                while not slot.deadline and time.monotonic() < until:
                    time.sleep(.01)
                self.assertTrue(slot.deadline)
                workers.stop()
                self.assertEqual(result.result(4), 3)
                self.assertIsNotNone(proc.poll())
                with self.assertRaises(OSError):
                    slot.compute(b"[]\n")
                workers.configure("auto")
                self.assertEqual(workers.snapshot(0)["workers"], [])
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_network_order_and_width(self):
        barrier = threading.Barrier(2, timeout=4)
        def fetch(k):
            barrier.wait()
            return k
        self.assertEqual(workers.paced_map(fetch, [3, 1, 2, 4], lambda: None), [3, 1, 2, 4])

    def test_series_memory_bound(self):
        import wb_usage_series as series
        from unittest.mock import patch
        from types import SimpleNamespace
        state = SimpleNamespace(
            _STATS_TTL=10, _series_lock=threading.Lock(), _series_cache={},
            _usage_timeseries_scope=lambda r, win, a, z, step: (r, a, z, step, a),
            _usage_timeseries_uncached=lambda r, a, z, step: {"since": a})
        with patch.object(series, "app", state, create=True):
            for i in range(1000):
                self.assertEqual(series.usage_timeseries(since=i)["since"], i)
            self.assertEqual(len(state._series_cache), 16)
            self.assertEqual(series.usage_timeseries(since=2)["since"], 2)

    def test_protocol_and_statistics_offload(self):
        def no_fallback(*args):
            self.fail("unexpected local fallback")
        inputs = [{"role": "user", "content": [{"type": "text", "text": "world"}]}]
        self.assertEqual(workers.task("messages", no_fallback, inputs)[0]["role"], "user")
        self.assertEqual(workers.task("responses", no_fallback, {"input":"world"})[0]["content"], "world")
        chunk = {"delta": "界"*8192}
        self.assertEqual(workers.decode_event(json.dumps(chunk)), chunk)
        self.assertEqual(workers.task("tokens", no_fallback, "a"*9000), 2500)
        rows = [{"b": 3, "a": 3, "c": 10} for _ in range(100)]
        self.assertEqual(workers.rank_models(rows), workers.account_models(rows))
        self.assertEqual({op for s in workers.snapshot(0)["workers"] for op in s["tasks"]},
                         {"responses","messages","usage","tokens","sse"})
        with self.assertRaises(json.JSONDecodeError):
            workers.decode_event("x"*5000)
        self.assertEqual(sum(s.errors for s in workers._slots), 0)

    def test_rss_recycle_idle_only(self):
        with workers._lock:
            busy, idle = workers._slots
            busy.busy = 1
            before = [s.proc.pid for s in (busy, idle)]
        try:
            with patch.object(workers, "_rss_limit", return_value=1):
                until = time.monotonic()+4
                while idle.recycles == 0 and time.monotonic() < until:
                    time.sleep(.05)
                with workers._lock:
                    self.assertEqual(before[0], busy.proc.pid)
                    self.assertNotEqual(before[1], idle.proc.pid)
                    self.assertGreater(idle.recycles, 0)
        finally:
            with workers._lock:
                busy.busy = 0

    def test_auto_under_pressure_and_low_memory(self):
        workers.stop()
        with patch.object(workers, "_resources", return_value=(8, 2048)):
            workers.configure("auto")
            self.assertEqual(workers.snapshot(0)["workers"], [])
            self.assertEqual(workers.network_width(), 4)
            with workers._lock, patch.object(workers, "_local", 3):
                now = time.monotonic()
                workers._resize(7, .2, now)
                workers._resize(7, .2, now+1)
                self.assertEqual(len(workers._slots), 0)
                workers._resize(7, .9, now+2)
                workers._resize(7, .9, now+3)
                self.assertEqual(len(workers._slots), 1)
                workers._resize(0, .9, now+4)
                self.assertEqual(len(workers._slots), 0)
        for resource in ((16,128), (1,8192)):
            with patch.object(workers, "_resources", return_value=resource):
                self.assertEqual(workers._limits()[1], 0)

    def test_no_post_burst_growth_and_full_idle_release(self):
        workers.stop()
        workers.configure("auto")
        with workers._lock:
            workers._slots.extend(workers.Slot() for _ in range(4))
            workers._pressure = 100
            start = workers._last_work
            for idle, count in [(5,4), (61,3), (75,3), (95,2), (180,0)]:
                workers._resize(8, .99, start+idle)
                self.assertEqual(len(workers._slots), count)

    def test_modes_and_legacy(self):
        with patch.object(workers, "_resources", return_value=(8,2048)):
            for config, slots, net in [(1,0,1), (2,2,2), (4,4,4), (8,8,4),
                    ("eco",0,1), ("performance",4,4), ("auto",0,4),
                    ({"processes":1,"threads":3},0,3)]:
                workers.stop()
                workers.configure(config)
                self.assertEqual(len(workers.snapshot(0)["workers"]), slots)
                self.assertEqual(workers.network_width(), net)

    def test_shared_thread_limit_without_processes(self):
        from concurrent.futures import ThreadPoolExecutor
        workers.stop()
        workers.configure({"processes":1,"threads":2})
        release = threading.Event()
        seen = threading.Event()
        def hold():
            if sum(workers._net_active.values())==2:
                seen.set()
            release.wait(3)
        with ThreadPoolExecutor(4) as ex:
            jobs = [ex.submit(workers.network_call, hold, kind=k) for k in
                    ("credits","refresh","credits","refresh")]
            try:
                self.assertTrue(seen.wait(2))
                state = workers.snapshot(0)
                self.assertEqual(state["io"],dict(credits=1,refresh=1,limit=2))
                self.assertEqual(state["workers"],[])
            finally:
                release.set()
            for job in jobs:
                job.result()
        self.assertEqual(sum(workers._net_active.values()),0)

    def test_memory_window_bound(self):
        with workers._lock:
            workers._history.clear()
            for minute in range(60*48):
                workers._remember(minute*60, minute, [100,200])
            report = workers._memory_report()
            self.assertEqual(report["samples"], 1440)
            self.assertEqual(report["minutes"], 1439)
            self.assertEqual(report["parent_delta"], 1439)
            self.assertEqual(report["peak"], 60*48-1+300)

    def test_pacing_begins_after_shared_permit(self):
        from concurrent.futures import ThreadPoolExecutor
        occupied = threading.Barrier(3, timeout=4)
        release = threading.Event()
        queued, first, paused = threading.Event(), threading.Event(), threading.Event()
        def block():
            occupied.wait()
            release.wait(4)
        def fetch(index):
            if index == 0:
                first.set()
            return index
        def pause():
            paused.set()
            self.assertTrue(first.wait(.5))
        def items():
            queued.set()
            yield 0
            yield 1
        with ThreadPoolExecutor(3) as ex:
            background = [ex.submit(workers.network_call, block, kind="refresh") for _ in range(2)]
            occupied.wait()
            try:
                query = ex.submit(workers.paced_map, fetch, items(), pause, size=2)
                self.assertTrue(queued.wait(3))
                self.assertFalse(paused.wait(.15))
            finally:
                release.set()
            self.assertEqual(query.result(4), [0,1])
            self.assertTrue(paused.is_set())
            for job in background:
                job.result(4)

    def test_account_ranking_when_last_worker_retires(self):
        class RetiringPool:
            def __bool__(self):
                return True  # The pre-check saw a worker.
            def __len__(self):
                return 0     # The watchdog has since retired it.
        rows = [{"first": 3, "second": 7} for _ in range(64)]
        with workers._lock, patch.object(workers, "_slots", RetiringPool()):
            self.assertEqual(workers.rank_models(rows), workers.account_models(rows))

    def test_invalid_count(self):
        for bad in (True, -1, 3, 32, "2", 2.0, {}, {"processes":2,"threads":0},
                    {"processes":1,"threads":True}, {"processes":4,"threads":5}):
            with self.assertRaises(ValueError):
                wb_settings.set_python_workers(None, bad)


if __name__ == "__main__":
    unittest.main()
