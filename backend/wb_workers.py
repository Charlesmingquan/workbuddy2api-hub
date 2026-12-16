"""Classic CPU workers. The parent alone owns admission, upstream I/O and accounting."""
import atexit
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from collections import deque

COUNTS = (1, 2, 4, 8)
_LIMIT = 16 << 20


def prepare(api, messages, model, backfill, thinking, system):
    messages = api.sanitize_messages(messages)
    if backfill:
        messages = api.backfill_reasoning_content(messages, model, thinking_enabled=thinking)
    if not messages or messages[0].get("role") != "system":
        messages = [{"role": "system", "content": system}] + messages
    for transform in (api.merge_adjacent_tool_calls, api.reorder_early_tool_results,
                      api.repack_tool_result_blocks, api.cleanup_orphan_tool_calls):
        messages, _ = transform(messages)
    messages = api.strip_replay_boundaries(api.guard_empty_text_parts(messages))
    return api.mirror_upstream_reasoning(messages, model)


def credit_days(days):
    output = []
    for day, entries in days:
        daily = {}
        for model, tokens, credits, count in entries:
            t, c, n = daily.get(model, (0, 0, 0))
            daily[model] = t+tokens, c+credits, n+count
        for model, (tokens, credits, count) in daily.items():
            output.append([model, dict(date=day, tokens=tokens, credits=credits, samples=count,
                                      credits_per_100m_tokens=credits/tokens*100_000_000)])
    return output


def account_models(items):
    return [sorted(item.items(), key=lambda kv: -kv[1])[:5] for item in items]


def rank_models(rows):
    # The watchdog can retire the last child while this query is running.
    width = min(4, len(_slots))
    if len(rows) < 64 or width == 0:
        return account_models(rows)
    from concurrent.futures import ThreadPoolExecutor
    size = (len(rows)+width-1)//width
    with ThreadPoolExecutor(max_workers=width) as executor:
        parts = executor.map(lambda chunk: task("usage", account_models, chunk),
                             (rows[i:i+size] for i in range(0, len(rows), size)))
        return [[tuple(pair) for pair in row] for part in parts for row in part]


def _execute(op, args, content):
    if op == "usage":
        return account_models(args[0])
    if op == "messages":
        import wb_classic_messages as m
        m.initialize(m)
        return m._convert_message_items(*args)
    if op == "responses":
        import wb_classic_response_input as r
        if not hasattr(r, "app"):
            r.initialize(r)
            r.log = lambda *args, **kwargs: None
            r._merge_assistant_content = content._merge_assistant_content
            r._merge_reasoning_content = content._merge_reasoning_content
        return r._responses_input_to_messages(*args)
    if op == "sse":
        return json.loads(args[0])
    if op == "tokens":
        import wb_classic_sse as s
        if not hasattr(s, "app"):
            s.initialize(s)
        return s._estimate_local(args[0])
    if op == "credits":
        return credit_days(args[0])
    if op == "prepare":
        return prepare(content, *args)
    raise ValueError("unknown worker task")


def _child():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import wb_classic_content as content
    content.initialize(content)
    for line in sys.stdin.buffer:
        try:
            op, args = json.loads(line)
            result = _execute(op, args, content)
            encoded = json.dumps([True, result], ensure_ascii=False, separators=(",", ":")).encode()
        except Exception:
            # Validation and error messages belong to the parent. Bad input
            # must not kill a healthy worker or leak request details.
            encoded = b"[false,null]"
        finally:
            args = result = None
        sys.stdout.buffer.write(encoded + b"\n")
        sys.stdout.buffer.flush()
        del encoded, line


def _sample(pid):
    """Cumulative CPU seconds and current RSS, without a psutil dependency."""
    if sys.platform.startswith("linux"):
        with open("/proc/%d/stat" % pid, "rb") as stream:
            fields = stream.read().rsplit(b") ", 1)[1].split()
        return ((int(fields[11])+int(fields[12])) / os.sysconf("SC_CLK_TCK"),
                int(fields[21])*os.sysconf("SC_PAGE_SIZE"))
    if os.name == "nt":
        import ctypes as ct
        kernel = ct.WinDLL("kernel32")
        kernel.OpenProcess.restype = ct.c_void_p
        handle = ct.c_void_p(kernel.OpenProcess(0x410, False, pid))
        if not handle:
            raise OSError()
        try:
            times = [ct.c_uint64() for _ in range(4)]
            # PROCESS_MEMORY_COUNTERS starts with two DWORDs then eight SIZE_Ts.
            mem = (ct.c_size_t * 10)()
            if not kernel.GetProcessTimes(handle, *(ct.byref(t) for t in times)):
                raise OSError()
            if not ct.WinDLL("psapi").GetProcessMemoryInfo(handle, mem, ct.sizeof(mem)):
                raise OSError()
            return ((times[2].value+times[3].value)/1e7, mem[8//ct.sizeof(ct.c_size_t)+1])
        finally:
            kernel.CloseHandle(handle)
    raise OSError()


class Slot:
    def __init__(self):
        self.proc = self.last = None
        self.retired = False
        self.tasks = {}
        self.recycles = 0
        self.busy = self.done = self.errors = 0
        self.retry = self.deadline = self.started = 0

    def start(self):
        # No inherited account settings, API keys or listening sockets.
        env = {k: v for k, v in os.environ.items() if k.upper() in (
            "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "WB_SANITIZE_LOOSE_BILLING", "WB_PRESERVE_REQUEST_CONTRACT")}
        self.last = None
        self.started = time.monotonic()
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-u", os.path.abspath(__file__)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def close(self):
        p, self.proc = self.proc, None
        if p:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=3)
            for pipe in (p.stdin, p.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass

    def compute(self, raw):
        # Serialize replacement with stop(), never hold the pool lock for I/O.
        with _lock:
            if self.retired:
                raise OSError("worker retired")
            if not self.proc or self.proc.poll() is not None:
                self.close()
                self.start()
            p = self.proc
            self.deadline = time.monotonic() + 30
        try:
            p.stdin.write(raw)
            p.stdin.flush()
            line = p.stdout.readline(_LIMIT + 1)
            if not line.endswith(b"\n"):
                raise OSError("worker framing")
            value = json.loads(line)
            if not isinstance(value, list):
                raise ValueError("unsupported input")
            return value
        finally:
            self.deadline = 0

    def stats(self, parent=False):
        p = self.proc
        pid = os.getpid() if parent else (p.pid if p and p.poll() is None else None)
        cpu = rss = None
        if pid:
            try:
                seconds, rss = _sample(pid)
                now = time.monotonic()
                if self.last and self.last[0] == pid:
                    _, stamp, prev, cpu = self.last
                    if now-stamp >= .25:
                        cpu = round(max(0, seconds-prev)*100/(now-stamp), 1)
                        self.last = pid, now, seconds, cpu
                else:
                    self.last = pid, now, seconds, None
            except (OSError, ValueError, IndexError):
                pass
        return dict(pid=pid, active=self.busy, completed=self.done, errors=self.errors,
                    cpu=cpu, rss=rss, tasks=dict(self.tasks), recycles=self.recycles)


_lock = threading.Condition()
_parent = Slot()
_slots = []
_count = 1
_running = False
_waiting = 0
_watch_stop = threading.Event()


# One minute per sample, process totals only. Never retain request data.
_history = deque(maxlen=1440)


def _remember(now, parent, children):
    if parent is None or any(rss is None for rss in children):
        return
    if _history and now - _history[-1][0] < 60:
        return
    while _history and now - _history[0][0] >= 86400:
        _history.popleft()
    _history.append((now, parent, parent + sum(children), len(children)))


def _memory_report():
    if not _history:
        return None
    first, last = _history[0], _history[-1]
    return dict(minutes=int((last[0]-first[0])/60), samples=len(_history),
                peak=max(x[2] for x in _history), parent_delta=last[1]-first[1],
                total_delta=last[2]-first[2], count_changed=any(x[3]!=last[3] for x in _history))


_auto = False
_pressure = _recycled = _local = 0
_last_work = _last_shrink = 0.
_mode = "manual"
_limit = 0
_net_limit = 1
_net_active = {"credits": 0, "refresh": 0}
_cpu_limit = 1


def valid_config(value):
    if isinstance(value, str):
        return value in ("auto", "eco", "performance")
    if type(value) is int:
        return value in COUNTS
    return (isinstance(value, dict) and set(value) == {"processes", "threads"}
            and type(value["processes"]) is int and value["processes"] in COUNTS
            and type(value["threads"]) is int and 1 <= value["threads"] <= 4)



def _resources():
    cores, free = os.cpu_count() or 1, 0
    if os.name == "nt":
        import ctypes as ct
        mem = (ct.c_uint64 * 8)()
        mem[0] = ct.sizeof(mem)
        if ct.windll.kernel32.GlobalMemoryStatusEx(mem):
            free = mem[2]
    elif sys.platform.startswith("linux"):
        cores = len(os.sched_getaffinity(0))
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                free = int(line.split()[1])*1024
        root = Path("/sys/fs/cgroup")
        try:
            quota, period = (root/"cpu.max").read_text().split()
            if quota != "max":
                cores = min(cores, int(quota)//int(period))
        except (OSError, ValueError, ZeroDivisionError):
            pass
        try:
            limit = int((root/"memory.max").read_text())
            free = min(free, limit-int((root/"memory.current").read_text()))
        except (ValueError, OSError):
            pass
    return max(1, cores), max(0, free//1048576)


def _limits():
    try:
        cpu, mib = _resources()
    except (OSError, ValueError, AttributeError):
        return 1, 0, 1
    compute = max(0, min(8, cpu-1, (mib-256)//128))
    io = 1 if mib < 256 else (2 if cpu < 2 or mib < 512 else 4)
    return cpu, compute, io


def _capacity():
    return max(1, _limits()[1])


def _rss_limit():
    try:
        return max(64, int(os.environ.get("WB_WORKER_RSS_MB", "256")))*1048576
    except ValueError:
        return 256*1048576


def _resize(cap, cpu_seconds, now):
    """Caller holds _lock. Only consecutive, still-active contention can grow."""
    global _pressure, _count, _last_shrink
    active = _local + _waiting + sum(s.busy for s in _slots)
    contended = (_waiting > 0 or _local > 0) and active > max(1, len(_slots))
    hot = contended and (bool(_slots) or cpu_seconds >= .60)
    _pressure = _pressure + 1 if hot else 0
    idle = 0 if active else now-_last_work
    target = min(cap, len(_slots))
    if idle >= 180:
        target = 0
    elif idle >= 60 and now-_last_shrink >= 30:
        target = max(0, target-1)
    elif _pressure >= 2 and len(_slots) < cap:
        _slots.append(Slot())
        target = len(_slots)
        _pressure = 0
    for slot in reversed(_slots[:]):
        if len(_slots) <= target:
            break
        if not slot.busy:
            slot.close()
            _slots.remove(slot)
            _last_shrink = now
    _count = max(1, len(_slots))


def _watch(stop):
    global _recycled, _cpu_limit, _limit, _net_limit
    tick = 0
    prev = time.process_time()
    while not stop.wait(1 if _slots or _auto or not tick else 60):
        tick += 1
        limits = _limits() if _auto and tick % 5 == 0 else None
        current = time.process_time()
        with _lock:
            if stop.is_set():
                return
            if not _history or time.monotonic()-_history[-1][0] >= 60:
                try:
                    _remember(time.monotonic(), _sample(os.getpid())[1],
                              [_sample(s.proc.pid)[1] if s.proc else None for s in _slots])
                except (OSError, ValueError, IndexError, AttributeError):
                    pass
            if limits:
                _cpu_limit, _limit, _net_limit = limits
                _lock.notify_all()
            if _auto:
                _resize(_limit, current-prev, time.monotonic())
            prev = current
            for slot in _slots:
                p = slot.proc
                if p and not slot.busy and p.poll() is None:
                    try:
                        if _sample(p.pid)[1] > _rss_limit():
                            slot.close()
                            slot.recycles += 1
                            _recycled += 1
                            p = None
                    except (OSError, ValueError, IndexError):
                        pass
                if p and slot.deadline and time.monotonic() >= slot.deadline:
                    try:
                        p.kill()
                    except OSError:
                        pass
                elif not slot.busy and (not p or p.poll() is not None) and slot.retry <= time.monotonic():
                    try:
                        slot.close()
                        if p:
                            slot.errors += 1
                            if time.monotonic() - slot.started < 1:
                                slot.retry = time.monotonic()+5
                                continue
                        slot.start()
                        slot.retry = 0
                    except (OSError, subprocess.SubprocessError):
                        slot.errors += 1
                        slot.retry = time.monotonic()+5



def configure(count):
    global _count, _slots, _running, _watch_stop, _auto, _pressure, _recycled
    global _last_work, _last_shrink, _mode, _cpu_limit, _limit, _net_limit
    with _lock:
        if _running:
            return
        if not valid_config(count):
            count = 1
        _mode = count if isinstance(count, str) else "manual"
        _auto = _mode == "auto"
        _pressure = _recycled = 0
        _last_work = _last_shrink = time.monotonic()
        _cpu_limit, _limit, _net_limit = _limits()
        children = 0
        if _mode == "manual":
            processes = count if type(count) is int else count["processes"]
            _net_limit = min(4, processes) if type(count) is int else count["threads"]
            children = processes if processes > 1 else 0
            _limit = children
        elif _mode == "eco":
            _limit, _net_limit = 0, 1
        elif _mode == "performance":
            children = _limit = min(4, _limit)
        _running = True
        _count = max(1, children)
        _slots = [Slot() for _ in range(children)]
        _history.clear()
        _watch_stop = threading.Event()
        threading.Thread(target=_watch, args=(_watch_stop,), name="worker-watch", daemon=True).start()
        for slot in _slots:
            try:
                slot.start()
            except OSError:
                slot.errors += 1
                slot.retry = time.monotonic()+5


def stop():
    global _running, _slots, _count, _auto, _net_limit
    with _lock:
        _running = _auto = False
        _net_limit = 1
        _watch_stop.set()
        old, _slots, _count = _slots, [], 1
        _lock.notify_all()
        for slot in old:
            slot.retired = True
            proc = slot.proc  # The task can concurrently clear slot.proc on an I/O error.
            if not slot.busy:
                slot.close()
            elif proc is not None:
                # The watchdog has stopped. Unblock a stalled pipe now.
                # The task owner closes the pipes and reaps the child.
                try:
                    proc.kill()
                except OSError:
                    pass


def snapshot(active):
    with _lock:
        _parent.busy = active
        return dict(count=_count, running=_running, waiting=_waiting, auto=_auto, recycled=_recycled,
                    mode=_mode, capacity=_limit, cores=_cpu_limit,
                    io=dict(_net_active, limit=_net_limit), local_tasks=_local,
                    memory=_memory_report(), parent=_parent.stats(True),
                    workers=[s.stats() for s in _slots])


def _acquire(immediate=False):
    global _waiting
    with _lock:
        deadline = time.monotonic()+2
        while _slots:
            ready = [s for s in _slots if not s.busy and s.retry <= time.monotonic()]
            if ready:
                slot = min(ready, key=lambda s: s.done)
                slot.busy = 1
                return slot
            left = deadline-time.monotonic()
            if immediate or left <= 0 or _waiting >= 2*len(_slots) or not any(s.busy for s in _slots):
                break
            _waiting += 1
            try:
                _lock.wait(left)
            finally:
                _waiting -= 1


def task(op, local, *args):
    global _local, _last_work
    slot = _acquire(op == "sse") if _slots or _auto else None
    if slot:
        try:
            raw = json.dumps([op, args], ensure_ascii=False, separators=(",", ":")).encode()+b"\n"
            if len(raw) <= _LIMIT:
                ok, result = slot.compute(raw)
                if ok:
                    slot.done += 1
                    slot.tasks[op] = slot.tasks.get(op, 0) + 1
                    return result
            del raw
        except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
            slot.errors += 1
            slot.retry = time.monotonic()+5
            slot.close()
        finally:
            with _lock:
                slot.busy = 0
                _last_work = time.monotonic()
                if slot not in _slots:
                    slot.close()
                _lock.notify_all()
    # This fallback never replays a request or touches a reservation.
    with _lock:
        _local += 1
    try:
        result = local(*args)
    except Exception:
        with _lock:
            _parent.errors += 1
        raise
    else:
        with _lock:
            _parent.done += 1
            _parent.tasks[op] = _parent.tasks.get(op, 0) + 1
        return result
    finally:
        with _lock:
            _local -= 1
            _last_work = time.monotonic()


def transform(api, *args):
    if api is None:
        return task("credits", credit_days, *args)
    return task("prepare", lambda *a: prepare(api, *a), *args)


def decode_event(data):
    # Never buffer small deltas to form a batch or queue behind slow work.
    if _slots and len(data) >= 4096:
        return task("sse", json.loads, data)
    return json.loads(data)


def fold_days(days):
    width = min(len(_slots), len(days))
    if width < 2 or sum(len(entries) for _, entries in days) < 256:
        return credit_days(days)
    chunk = (len(days)+width-1)//width
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=width) as executor:
        pieces = executor.map(lambda part: transform(None, part),
                              (days[i:i+chunk] for i in range(0, len(days), chunk)))
        return [point for piece in pieces for point in piece]


def network_width():
    return _net_limit


def network_call(fn, *args, kind="credits"):
    with _lock:
        _lock.wait_for(lambda: sum(_net_active.values()) < _net_limit)
        _net_active[kind] += 1
    try:
        return fn(*args)
    finally:
        with _lock:
            _net_active[kind] -= 1
            _lock.notify_all()


def paced_map(fn, items, pause, size=None, kind="credits"):
    """Preserve start spacing, result order and the global I/O concurrency cap."""
    width = min(network_width(), len(items) if size is None else size)
    if width <= 1:
        results = []
        for item in items:
            if results:
                pause()
            results.append(network_call(fn, item, kind=kind))
        return results
    from concurrent.futures import ThreadPoolExecutor
    results, batch = [], deque()

    def begin(started, item):
        # The next delay starts only after obtaining a shared network permit.
        # Merely spacing submissions lets queued tasks start simultaneously.
        started.set()
        return fn(item)

    with ThreadPoolExecutor(max_workers=width) as executor:
        iterator = iter(items)
        for index in range(len(items) if size is None else size):
            if len(batch) == width:
                results.append(batch.popleft().result())
            if index:
                pause()
            started = threading.Event()
            future = executor.submit(network_call, begin, started, next(iterator), kind=kind)
            batch.append(future)
            while not started.wait(.25):
                if future.done():
                    future.result()
                    break
        results.extend(job.result() for job in batch)
    return results


if __name__ == "__main__":
    _child()
else:
    atexit.register(stop)
