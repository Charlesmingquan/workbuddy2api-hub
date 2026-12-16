"""Measure RSS of the gateway against a disposable loopback upstream."""
import argparse
import concurrent.futures
import json
from pathlib import Path
import tempfile
import time
import urllib.request

from _harness import GatewayProcess, build_synthetic_env
from mock_upstream import MockUpstreamServer
from run_matrix import _send_case


def soak(seconds, count):
    import sqlite3
    from contextlib import closing
    with tempfile.TemporaryDirectory() as tmp, MockUpstreamServer() as mock:
        # Do not retain millions of upstream payloads in long runs.
        import threading
        counter = threading.Lock()
        calls = 0
        def record_call(rec):
            nonlocal calls
            with counter:
                calls += 1
        mock.state.record_call = record_call
        accounts, usage, env = build_synthetic_env(tmp, mock.base_url, extra_settings={"python_workers": count})
        cases = json.loads((Path(__file__).parent/"fixtures/golden_cases.json").read_text(encoding="utf8"))["cases"]
        selected = [c for c in cases if c.get("expect_status")==200 and c.get("expect_calls")==1
                    and c["route"] in ("/v1/messages", "/v1/responses", "/v1/chat/completions")]
        assert selected
        with GatewayProcess(accounts, usage, env, log_path=str(Path(tmp)/"gateway.log")) as gw:
            headers = {"X-Panel-Token": gw._panel_login()}
            def measure(n):
                req = urllib.request.Request(gw.base_url+"/usage/live", headers=headers)
                with gw._opener.open(req,timeout=5) as res:
                    pool = json.load(res)["python_pool"]
                rss = [round(item["rss"]/1048576, 1) for item in [pool["parent"]]+pool["workers"]]
                print(json.dumps(dict(seconds=round(time.monotonic()-start,1), requests=n,
                    rss_mib=rss, errors=sum(w["errors"] for w in pool["workers"]),
                    recycled=pool["recycled"], tasks=[w["tasks"] for w in pool["workers"]])),flush=True)
            def send(index):
                case = selected[index%len(selected)]
                res = _send_case(gw.base_url, case, "wb-test-key-01")
                assert res["status"]==200, (case["id"], res["status"])
            n = 0
            start = time.monotonic()
            sample = start
            with concurrent.futures.ThreadPoolExecutor(6) as executor:
                while time.monotonic()-start < seconds:
                    list(executor.map(send, range(n,n+6)))
                    n += 6
                    if time.monotonic() >= sample:
                        measure(n)
                        sample += 30
                    time.sleep(.12)
            time.sleep(2)
            measure(n)
        with closing(sqlite3.connect(str(Path(usage)/"ledger.sqlite3"))) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
            rows = db.execute("SELECT count(*) FROM events").fetchone()[0]
        assert rows == n == calls, (rows,n,calls)
        print("verified", rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    soak(args.seconds, args.workers)
