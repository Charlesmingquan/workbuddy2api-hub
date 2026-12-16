"""Run against loopback mock only. Check every ledger row, not just HTTP status."""
from _harness import sample_process_tree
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


def compare(mode, trial, idle=False):
    with tempfile.TemporaryDirectory() as tmp, MockUpstreamServer() as mock:
        accounts, usage, env = build_synthetic_env(tmp, mock.base_url, extra_settings={"python_workers":mode})
        with GatewayProcess(accounts, usage, env, log_path=str(Path(tmp)/"gateway.log")) as gw:
            headers = {"X-Panel-Token": gw._panel_login()}
            def snapshot():
                req = urllib.request.Request(gw.base_url+"/usage/live", headers=headers)
                with gw._opener.open(req, timeout=10) as response:
                    pool = json.load(response)["python_pool"]
                assert pool["auto"] == (mode=="auto")
                processes = [pool["parent"]]+pool["workers"]
                assert not any(s["errors"] for s in processes)
                return [len(processes)-1,round(sum(s["rss"] or 0 for s in processes)/1048576,1)]

            def request(i):
                text = "[mock:short:delay_ms=5,bytes=32,text=hi] %d " % i + ("message " * size)
                case = dict(id=str(i), route="/v1/chat/completions", stream=bool(i%2),
                            body=dict(model="deepseek-v4.1-flash", stream=bool(i%2),
                                      messages=[dict(role="user", content=text)]))
                start = time.perf_counter()
                result = _send_case(gw.base_url, case, "wb-test-key-01")
                assert result["status"] == 200, str(result)[:250]
                return 1000*(time.perf_counter()-start)

            total = 0
            for label,size,concurrency,n in (("serial",64,1,48),("short",64,8,320),
                                             ("long",16384,8,240),("burst",128,24,480)):
                with concurrent.futures.ThreadPoolExecutor(concurrency) as executor:
                    list(executor.map(request,range(total,total+8)))
                    total += 8
                    start_pool=snapshot()
                    cpu=sample_process_tree(gw.proc.pid)["cpu_seconds"]
                    start=time.perf_counter()
                    times=sorted(executor.map(request,range(total,total+n)))
                    elapsed=time.perf_counter()-start
                    cpu=sample_process_tree(gw.proc.pid)["cpu_seconds"]-cpu
                    total+=n
                print(json.dumps(dict(mode=mode,trial=trial,case=label,n=n,rps=round(n/elapsed,2),
                        p95=round(times[(95*n+99)//100-1],2),cpu_ms=round(cpu*1000/n,2),
                        before=start_pool,after=snapshot())),flush=True)
            if idle:
                for sec in (10,60,15):
                    time.sleep(sec)
                    print(json.dumps(dict(mode=mode,trial=trial,idle=sec,after=snapshot())),flush=True)
        truth=mock.state.snapshot()
        assert len(truth["calls"]) == total
        for i,call in enumerate(truth["calls"]):
            call.update(case_id=str(i), key="k_test_1", realm="cn")
        path=Path(tmp)/"truth.json"
        path.write_text(json.dumps(truth),encoding="utf8")
        report=inspect_and_reconcile_ledger(str(Path(usage)/"ledger.sqlite3"),str(path),strict=True)
        assert report["ok"],str(report)[:500]
        print(json.dumps(dict(mode=mode,trial=trial,verified=total)),flush=True)


if __name__ == "__main__":
    for trial in (1,2,3):
        for mode in ((1,"auto") if trial%2 else ("auto",1)):
            compare(mode,trial,idle=(trial==3 and mode=="auto"))
