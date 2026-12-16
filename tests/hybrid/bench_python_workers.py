"""Run against loopback mock only. Check every ledger row, not just HTTP status."""
import argparse
import concurrent.futures
import json
from pathlib import Path
import statistics
import tempfile
import time
import urllib.request

from _harness import GatewayProcess, build_synthetic_env
from mock_upstream import MockUpstreamServer
from reconcile import inspect_and_reconcile_ledger
from run_matrix import _send_case


def run(count, n, size, concurrency):
    with tempfile.TemporaryDirectory() as tmp, MockUpstreamServer() as mock:
        accounts, usage, env = build_synthetic_env(tmp, mock.base_url, extra_settings={"python_workers": count})
        with GatewayProcess(accounts, usage, env, log_path=str(Path(tmp)/"gateway.log")) as gw:
            headers = {"X-Panel-Token": gw._panel_login()}

            def get(path):
                req = urllib.request.Request(gw.base_url+path, headers=headers)
                with gw._opener.open(req, timeout=5) as response:
                    return json.load(response)

            assert get("/health/live")["ok"]
            assert get("/usage/live")["python_pool"]["count"] == count

            def request(i):
                text = "[mock:short:delay_ms=5,bytes=32,text=hi] %d " % i + ("message " * size)
                case = dict(id=str(i), route="/v1/chat/completions", stream=bool(i%2),
                            body=dict(model="deepseek-v4.1-flash", stream=bool(i%2),
                                      messages=[dict(role="user", content=text)]))
                start = time.perf_counter()
                result = _send_case(gw.base_url, case, "wb-test-key-01")
                assert result["status"] == 200, str(result)[:250]
                return 1000*(time.perf_counter()-start)

            with concurrent.futures.ThreadPoolExecutor(concurrency) as executor:
                list(executor.map(request, range(-8, 0)))
                start = time.perf_counter()
                times = sorted(executor.map(request, range(n)))
                elapsed = time.perf_counter()-start
            pool = get("/usage/live")["python_pool"]
            slots = pool["workers"]
            assert len(slots) == (count if count > 1 else 0)
            assert all(s["pid"] and s["completed"] and not s["errors"] for s in slots), pool
            # A full queue can route pure computation back to the parent.
            local = pool["parent"]["tasks"].get("prepare", 0)
            assert local + sum(s["tasks"].get("prepare", 0) for s in slots) == n+8, pool
        truth = mock.state.snapshot()
        assert len(truth["calls"]) == n+8
        for i, call in enumerate(truth["calls"]):
            call.update(case_id=str(i), key="k_test_1", realm="cn")
        path = Path(tmp)/"truth.json"
        path.write_text(json.dumps(truth), encoding="utf8")
        report = inspect_and_reconcile_ledger(str(Path(usage)/"ledger.sqlite3"), str(path), strict=True)
        assert report["ok"], str(report)[:700]
        return dict(workers=count, checked=n+8, rps=round(n/elapsed, 2),
                    p50_ms=round(statistics.median(times), 2),
                    p95_ms=round(times[(95*n+99)//100-1], 2),
                    rss_mib=round(sum(s["rss"] or 0 for s in slots+[pool["parent"]])/1048576, 1),
                    parent_prepare=local, completed=[s["completed"] for s in slots])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=120)
    parser.add_argument("--size", type=int, default=64)
    parser.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args()
    for workers in (1, 2, 4, 8):
        print(json.dumps(run(workers, args.requests, args.size, args.concurrency)), flush=True)
