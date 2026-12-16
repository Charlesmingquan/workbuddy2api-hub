"""Recent request index and filtered replies. See wb_proxy for runtime composition."""

from collections import OrderedDict, deque
import hashlib
import json
import os
import threading
import time
import wb_ledger
import wb_pricing
import wb_settings
import wb_usage_io
import wb_usage_sqlite


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # recent 的行偏移索引（页 = 日志尾部的第 N 页）
    # ---------------------------------------------------------------------------
    #
    # recent_usage 的每一页都要从日志尾部往回数到第 N×limit 条记录才定位得到：
    # 第 1 页至少要读回一个 256KB 块，realm 过滤命中率低时要读回整个文件，页深
    # 越大代价越大。这里给日志建一份行偏移索引——每 64KB 记一条「行边界字节偏移
    # + 到该处的累计记录数」，页 N 直接 seek 到起点附近再顺序读回页大小量级的
    # 数据，读取量与页深无关。
    #
    # 索引落在数据目录的独立文件里（不并进 checkpoint：checkpoint 是五份聚合
    # 状态的落盘，这份索引的对象只有日志本身，校验与写盘策略都跟着日志走）：
    #
    #   * 位置校验复用聚合那套现成机制（_usage_log_key + _log_offset_holds +
    #     _log_tail_signature，P:2504-2573）：日志被截断、被替换、同尺寸重写都会
    #     让索引作废，从零重扫一遍——宁多扫一次，也不给出一页错的记录；
    #   * 两个口径都在同一次扫描里现算，不复制第二份实现：页数标签走
    #     _count_usage_line（D5：总数含坏 JSON 的非空行），行定位走 recent 自己的
    #     row_matches_realm 归属；
    #   * 「没带 realm 字段的行」的归属要查活账号池（row_realm），跨进程不一定
    #     复现得了：有这类行时，realm 相关的数字只在「活池 == 磁盘归属」且 uid→
    #     realm 与折进来时一致时才用索引（_realm_fold_reproducible），否则退回
    #     老路——老路永远用活池，永远是当前该有的数字。
    app._RECENT_INDEX_SCHEMA = 1
    # 索引粒度：每 64KB 记一条行边界。4 万行的日志（约 23MB）只有 350 条上下，
    # 页读取的起点最多偏一段，读取量是「一段 + 页本身」。
    app._RECENT_INDEX_SEGMENT = 65536
    # realm 表容量。真实日志只有 intl/cn（外加没带字段的老行归属），超过这个数
    # 说明 realm 字段被人乱写了，索引直接不用（老路照常给出正确结果）。
    app._RECENT_INDEX_REALM_CAP = 6
    # realm 值长度上限：手改过的行可以带出很长的值，那只会把索引撑大。
    app._RECENT_INDEX_REALM_MAX = 128
    app._recent_index_lock = threading.Lock()
    # 索引状态（由 _recent_index_lock 保护）。字段：
    #   stamp          —— 上次读到/写下的索引文件戳（外部改动靠它发现）；
    #   usable         —— 位置校验通过、可以服务查询；
    #   giveup         —— 扫描撞上索引处理不了的行，本进程不再重试（日志换掉才重来）；
    #   key/size/tail  —— 与聚合同款的位置信息：索引覆盖到 size（行边界）；
    #   realm_map      —— 折进来时的磁盘 uid→realm（realm 数字的指纹）；
    #   legacy         —— 日志里有归属要查活池的行；
    #   realms/counts/row_counts —— realm 表与两个口径的计数（count 口径只有总数，
    #                      recent 口径按段存，供定位）；
    #   segs           —— [offset, rows, <row_counts 各列>]，累计值；
    #   wrote_size/at  —— 写盘节流（记「尝试」而非成功，失败也退避）。
    app._recent_index_state = {
        "stamp": None, "usable": False, "giveup": False, "giveup_key": None,
        "key": None, "size": 0, "tail": b"", "realm_map": None, "legacy": False,
        "realms": [], "counts": {}, "row_counts": {}, "lines": 0, "rows": 0,
        "segs": [], "wrote_size": 0, "wrote_at": 0.0,
    }
    # 「请求列表」带过滤条件时，从尾部往回最多检查多少行（可用 WB_RECENT_FILTER_SCAN
    # 覆盖）。给个上限是为了让下拉框点下去永远有回应：命中率极低的组合（例如某个早已
    # 删掉的账号）也不会把整个 1GB 的日志读一遍。
    app.RECENT_FILTER_SCAN_ROWS = int(os.environ.get("WB_RECENT_FILTER_SCAN", "20000") or 20000)
    app._recent_reply_lock = threading.Lock()
    app._recent_replies = OrderedDict()
    app._RECENT_CACHE_SLOTS = 32
    app.POOL = None


def _recent_index_enabled():
    """索引总开关，默认开；WB_RECENT_INDEX=0 关（现场应急 / 测试切换）。

    与 WB_USAGE_CACHE 同款：每次调用读环境变量，不在导入时定死。
    """
    if wb_ledger.store(app.USAGE_LOG):
        return False
    return os.environ.get("WB_RECENT_INDEX", "0").strip().lower() in (
        "1", "true", "yes", "on")


def _recent_index_min_bytes():
    """写盘节流：推进不足这么多字节就不写。默认 256KB。

    这个阈值就是「重启后最多回放多少」：索引加载回来后要把没索引的尾部重新
    折一遍（每行一次 json.loads），真机 1MB ≈ 0.14s、256KB ≈ 35ms。索引本身
    只有几 KB，写盘很便宜（日志每天涨 6MB 上下 → 一天几十次写、几百 KB），
    所以阈值取得比 checkpoint 的 1MB 小一档，把重启后的第一页压在几十毫秒。
    """
    try:
        return max(0, int(os.environ.get("WB_RECENT_INDEX_MIN_BYTES", 256 * 1024)))
    except (TypeError, ValueError):
        return 256 * 1024


def _recent_index_min_seconds():
    """写盘节流：距上次尝试不足这么多秒就不写。默认 900s。"""
    try:
        return max(0.0, float(os.environ.get("WB_RECENT_INDEX_MIN_SECONDS", 900)))
    except (TypeError, ValueError):
        return 900.0


def _recent_index_stamp():
    """索引文件的 (路径, mtime_ns, size)；文件不在时后两项为 None。

    路径也在戳里（同 estimate-daily）：换目录后不会被旧目录的戳骗过去。
    """
    try:
        st = os.stat(app.RECENT_INDEX_FILE)
        return (app.RECENT_INDEX_FILE, st.st_mtime_ns, st.st_size)
    except OSError:
        return (app.RECENT_INDEX_FILE, None, None)


def _recent_index_realm_map_json(disk):
    """磁盘那份 uid→realm 的 JSON 形态（与索引文件里的比）。"""
    if disk is None:
        return None
    return [[uid, realm] for uid, realm in disk]


def _recent_index_realm_name(value):
    """realm 表里的键：只收能出现在查询里的短字符串，其余让索引作废。

    row_realm 对带字段的行原样返回字段值，手改过的行可以带出数字或超长的
    值：它们既进不了 JSON 键、也不会等于任何字符串查询，但会把表撑大，索性
    让整份索引不可用（老路照常给出正确结果）。
    """
    if isinstance(value, str) and len(value) <= app._RECENT_INDEX_REALM_MAX:
        return value
    return None


def _recent_index_realm_ok(state):
    """realm 相关的数字能不能信这份索引。

    只有「没带 realm 字段、带 account 的行」会查到活池（row_realm），别的行
    归属只由行内字段决定，任何进程、任何时刻算出来都一样。有这类行时要求：
    折进来时的 uid→realm（磁盘那份）与现在一致，且活池与磁盘一致
    （_realm_fold_reproducible）——两者合起来把归属钉死，索引算出的每个
    realm 计数与现在这台机器上会算出来的那份逐字相同。
    """
    if not state["legacy"]:
        return True
    realm_map = state["realm_map"]
    if realm_map is None:
        return False
    disk = app._account_realm_map()
    if app._recent_index_realm_map_json(disk) != realm_map:
        return False
    return app._realm_fold_reproducible(disk)


def _recent_index_blank():
    """一份空索引的核心字段（写盘形态与内存形态共用）。"""
    return {"key": None, "size": 0, "tail": b"", "realm_map": None,
            "legacy": False, "realms": [], "counts": {}, "row_counts": {},
            "lines": 0, "rows": 0, "segs": []}


def _recent_index_restart(state, realm_map):
    """清回零重新折（保留文件戳与写盘节流）：位置或归属口径变了才走这里。"""
    state.update(app._recent_index_blank())
    state.update({"usable": False, "giveup": False, "giveup_key": None,
                  "realm_map": realm_map})


def _recent_index_add_realm(state, name):
    """把一个新 realm 值加进表，段数组同步补一列零。

    表就是段数组的列序：某一段里没出现过的值，计数本来就是 0，补零不改变
    任何累计值。
    """
    if name in state["realms"]:
        return True
    if len(state["realms"]) >= app._RECENT_INDEX_REALM_CAP:
        return False
    state["realms"].append(name)
    for seg in state["segs"]:
        seg.append(0)
    state["counts"].setdefault(name, 0)
    state["row_counts"].setdefault(name, 0)
    return True


def _recent_index_dirty(state):
    """扫描撞上索引处理不了的行：这份状态不能用了，本进程不再重试。

    与「干净停下」的区别：_count_usage_line 可能已经把半个计数写进状态，
    续读会得到错的累计值，所以整份丢掉、记住日志位置——日志被换掉（key 变）
    才再试一次，否则每次调用都重扫一遍比老路还贵。
    """
    state.update(app._recent_index_blank())
    state.update({"usable": False, "giveup": True,
                  "giveup_key": app._usage_log_key()})
    return False


def _recent_index_fold_line(state, line):
    """一行折进两个口径；返回 False 表示这行让索引不能用了（见上）。"""
    counts = state["counts"]
    before = len(counts)
    shim = {"n": state["lines"], "n_realm": counts}
    try:
        app._count_usage_line(shim, line)
    except Exception:
        return app._recent_index_dirty(state)
    state["lines"] = shim["n"]
    if len(counts) != before:
        for name in list(counts):
            if name in state["realms"]:
                continue
            good = app._recent_index_realm_name(name)
            if good is None or not app._recent_index_add_realm(state, good):
                return app._recent_index_dirty(state)
    try:
        row = json.loads(line)
    except Exception:
        return True                     # 坏 JSON：算行数、不算记录（D5 同款）
    if not isinstance(row, dict):
        # 老实现会把 null / 数组这类行原样放进 matching（随后计价时炸掉）：
        # 这种日志不用索引，让老路照旧处理。
        return app._recent_index_dirty(state)
    if not row.get("realm") and row.get("account"):
        state["legacy"] = True          # 这一行的归属要查活池
    try:
        name = app.row_realm(row)
    except Exception:
        return app._recent_index_dirty(state)
    name = app._recent_index_realm_name(name)
    if name is None or not app._recent_index_add_realm(state, name):
        return app._recent_index_dirty(state)
    state["rows"] += 1
    state["row_counts"][name] = state["row_counts"].get(name, 0) + 1
    return True


def _recent_index_extend(state):
    """把索引推进到日志尾部；返回是否可用。

    与 _count_usage_scan 同一套字节纪律：整行推进、半行留给下一趟、解码失败
    即停。停下的位置就是 size（最后一条完整行的末尾），下一趟从那里接着读，
    所以半行与坏字节只让索引暂时不可用，不会让每次调用都重扫整份日志。
    """
    if state["giveup"]:
        return False
    offset = state["size"]
    try:
        with app._open_usage_or_file() as fh:
            fh.seek(offset)
            while True:
                raw = fh.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    state["size"] = offset      # 半行（写入中/掉电碎片）
                    return False
                end = offset + len(raw)
                try:
                    line = raw.decode("utf-8").strip()
                except UnicodeDecodeError:
                    state["size"] = offset      # 解码失败：索引停在这行之前
                    return False
                if line and not app._recent_index_fold_line(state, line):
                    if not state["giveup"]:
                        state["size"] = offset
                    return False
                offset = end
                last = state["segs"][-1][0] if state["segs"] else 0
                if offset - last >= app._RECENT_INDEX_SEGMENT:
                    state["segs"].append(
                        [offset, state["rows"]]
                        + [state["row_counts"].get(r, 0)
                           for r in state["realms"]])
    except OSError:
        state["size"] = offset
        return False
    except Exception:
        state["size"] = offset
        return False
    state["size"] = offset
    state["key"] = app._usage_log_key()
    state["tail"] = app._log_tail_signature(offset)
    if state["tail"] is None:
        return False                        # 签名读不回来：位置校验立不住
    state["usable"] = True
    return True


def _recent_index_payload(state):
    """索引的 JSON 形态：段用增量写（offset 差 + 各列计数差）。

    增量写出来的数字都小（offset 差就是段宽，计数差是段内的记录数），4 万行
    的日志整份不到 10KB；累计值在加载时一次加回去。不排序键：段数组是位置
    敏感的，形状固定，无需靠键序表达什么。
    """
    segs = []
    prev_off = 0
    prev = [0] * (2 + len(state["realms"]))
    for seg in state["segs"]:
        row = [seg[0] - prev_off]
        for i in range(1, len(seg)):
            row.append(seg[i] - prev[i])
        segs.append(row)
        prev_off = seg[0]
        prev = seg
    return {
        "schema": app._RECENT_INDEX_SCHEMA,
        "seg": app._RECENT_INDEX_SEGMENT,
        "key": list(state["key"] or (0, 0, 0)),
        "tail": state["tail"].hex(),
        "realm_map": state["realm_map"],
        "legacy": bool(state["legacy"]),
        "realms": list(state["realms"]),
        "totals": {"lines": state["lines"], "rows": state["rows"],
                   "counts": dict(state["counts"]),
                   "row_counts": dict(state["row_counts"])},
        "segs": segs,
    }


def _recent_index_write(state):
    """原子写索引（同目录 .tmp + os.replace，同 checkpoint / estimate-daily）。"""
    os.makedirs(app.USAGE_DIR, exist_ok=True)
    tmp = app.RECENT_INDEX_FILE + ".tmp"
    text = json.dumps(app._recent_index_payload(state), ensure_ascii=False,
                      separators=(",", ":"))
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, app.RECENT_INDEX_FILE)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _recent_index_parse(data):
    """磁盘上的索引 → 内存状态；任何一处不合形状都返回 None（当作没有索引）。"""
    if not isinstance(data, dict) or data.get("schema") != app._RECENT_INDEX_SCHEMA:
        return None
    if data.get("seg") != app._RECENT_INDEX_SEGMENT:
        return None
    realms = data.get("realms")
    if not isinstance(realms, list) or len(realms) > app._RECENT_INDEX_REALM_CAP:
        return None
    for name in realms:
        if app._recent_index_realm_name(name) is None:
            return None
    if len(set(realms)) != len(realms):
        return None
    totals = data.get("totals")
    if not isinstance(totals, dict):
        return None
    lines = totals.get("lines")
    rows = totals.get("rows")
    counts = totals.get("counts")
    row_counts = totals.get("row_counts")
    if (not app._usage_cache_int(lines) or lines < 0
            or not app._usage_cache_int(rows) or rows < 0):
        return None
    if not app._usage_cache_counts_ok(counts) or not app._usage_cache_counts_ok(row_counts):
        return None
    key = data.get("key")
    if (not isinstance(key, list) or len(key) != 3
            or not all(app._usage_cache_int(v) and v >= 0 for v in key)):
        return None
    tail = data.get("tail")
    if not isinstance(tail, str):
        return None
    try:
        tail_bytes = bytes.fromhex(tail)
    except ValueError:
        return None
    realm_map = data.get("realm_map")
    if realm_map is not None:
        if not isinstance(realm_map, list):
            return None
        for item in realm_map:
            if (not isinstance(item, list) or len(item) != 2
                    or not isinstance(item[0], str)
                    or not isinstance(item[1], str)):
                return None
    if not isinstance(data.get("legacy"), bool):
        # 老行归属要不要查池：这个标记决定 realm 数字信不信这份索引，写成
        # 别的一律当坏文件（宁可重扫）。
        return None
    segs_raw = data.get("segs")
    if not isinstance(segs_raw, list):
        return None
    width = 2 + len(realms)
    segs = []
    off = 0
    prev = [0] * width
    for raw in segs_raw:
        if (not isinstance(raw, list) or len(raw) != width
                or not all(app._usage_cache_int(v) and v >= 0 for v in raw)):
            return None
        off += raw[0]
        cur = [off]
        for i in range(1, width):
            cur.append(prev[i] + raw[i])
        segs.append(cur)
        prev = cur
    state = app._recent_index_blank()
    state.update({
        "key": tuple(key), "size": key[0], "tail": tail_bytes,
        "realm_map": realm_map, "legacy": data.get("legacy") is True,
        "realms": list(realms), "counts": dict(counts),
        "row_counts": dict(row_counts), "lines": lines, "rows": rows,
        "segs": segs,
    })
    return state


def _recent_index_adopt(state, stamp):
    """文件戳变了：把磁盘那份读进来。

    只接受「比内存这份更新」（同一份日志上更长的索引，或内存这份已经不成立）
    的文件——内存里那份是同一份日志的续读，回退到更短的磁盘版本等于白扫。
    读不出来或校验不过就当没有索引：下一趟从零重建（坏文件不报错）。
    """
    data = None
    if stamp[1] is not None:
        try:
            with open(app.RECENT_INDEX_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError, UnicodeDecodeError):
            data = None
    loaded = app._recent_index_parse(data) if data is not None else None
    if loaded is not None:
        log_key = app._usage_log_key()
        if (app._log_offset_holds(loaded["key"], log_key, loaded["size"])
                and app._log_tail_signature(loaded["size"]) == loaded["tail"]):
            if not state["usable"] or loaded["size"] > state["size"]:
                state.update(loaded)
                state.update({"usable": True, "giveup": False,
                              "giveup_key": None, "stamp": stamp,
                              "wrote_size": loaded["size"],
                              "wrote_at": time.time()})
                return
    state["stamp"] = stamp
    if not state["usable"]:
        app._recent_index_restart(
            state, app._recent_index_realm_map_json(app._account_realm_map()))


def _recent_index_maybe_write(state):
    """按节流阈值把索引落盘（默认 256KB / 900s）。

    第一次建起来立即写——那正是「重启后免重扫」的那一份；之后只在推进满
    256KB 或距上次尝试满 900s 时写（空闲不重写）。记「尝试」而非成功：只读
    文件系统上失败会一直成立，不退避的话每次刷新都去试写一遍。归属复现不了
    的索引不写：写下去别的进程也不敢用。
    """
    now = time.time()
    size = state["size"]
    if size <= state["wrote_size"]:
        return
    if (size - state["wrote_size"] < app._recent_index_min_bytes()
            and (now - state["wrote_at"]) < app._recent_index_min_seconds()):
        return
    if not app._recent_index_realm_ok(state):
        return
    state["wrote_at"] = now
    state["wrote_size"] = size
    try:
        app._recent_index_write(state)
    except Exception as exc:
        app.log("recent index write failed: %s" % exc)
        return
    state["stamp"] = app._recent_index_stamp()


def _recent_index_snapshot(state):
    """给调用方的只读拷贝（锁外读页时状态可能被别的线程推进）。"""
    return {
        "size": state["size"],
        "realms": list(state["realms"]),
        "counts": dict(state["counts"]),
        "row_counts": dict(state["row_counts"]),
        "lines": state["lines"],
        "rows": state["rows"],
        "segs": [list(seg) for seg in state["segs"]],
    }


def _recent_index_resume_ok(state, log_key):
    """位置校验：索引覆盖的字节还是这份日志的前缀。

    与聚合折叠同款判据（_log_offset_holds + _log_tail_signature）：size/inode
    挡住截断与换文件，size 前的 64B 签名挡住同尺寸重写。
    """
    return (app._log_offset_holds(state["key"], log_key, state["size"])
            and app._log_tail_signature(state["size"]) == state["tail"])


def _recent_index_ready(realm_filtered=False):
    """扩到文件尾的索引快照；None 表示这次查询走老路（count + 反向读）。

    顺序固定：先看文件戳（外部改动）→ 位置校验（截断/替换/同尺寸重写）→
    归属口径（realm_map 变了整份重折）→ 续读到尾 → realm 查询再验一次归属。
    """
    if not app._recent_index_enabled():
        return None
    with app._recent_index_lock:
        state = app._recent_index_state
        stamp = app._recent_index_stamp()
        if state["stamp"] != stamp:
            app._recent_index_adopt(state, stamp)
        log_key = app._usage_log_key()
        if state["giveup"]:
            if state["giveup_key"] == log_key:
                return None
            state["giveup"] = False             # 日志被换掉了：再给一次机会
        if state["size"] > 0:
            if not app._recent_index_resume_ok(state, log_key):
                # 位置对不上（截断/换文件/同尺寸重写）：整份重折
                app._recent_index_restart(
                    state, app._recent_index_realm_map_json(app._account_realm_map()))
            elif state["legacy"]:
                realm_map = app._recent_index_realm_map_json(app._account_realm_map())
                if state["realm_map"] != realm_map:
                    # 归属口径变了（uid→realm 改过）：整份重折
                    # ——与聚合折叠同款政策。
                    app._recent_index_restart(state, realm_map)
        if not state["usable"] and not state["segs"] and not state["lines"]:
            # 从零开始：把这次的归属口径记下来（后面续读都按它校验）
            state["realm_map"] = app._recent_index_realm_map_json(
                app._account_realm_map())
        # 每次都续读到文件尾：日志只会追加，续读的代价就是新字节（没有新
        # 字节时只是一次 seek 到底的空读）。
        if not app._recent_index_extend(state):
            return None
        if realm_filtered and not app._recent_index_realm_ok(state):
            return None
        app._recent_index_maybe_write(state)
        return app._recent_index_snapshot(state)


def _recent_index_total(snap, realm):
    """页数标签：口径与 count_usage_rows 完全一致（总数含坏 JSON 的非空行）。"""
    if not realm:
        return snap["lines"]
    return snap["counts"].get(realm, 0)


def _recent_index_page(snap, realm, page, limit):
    """第 page 页的记录（新的在前）；None 表示索引答不了，调用方走老路。

    老实现的页 = 从尾部往回数第 (page-1)*limit+1 .. page*limit 条记录，切片
    两端都夹在「真的存在这么多条」上（页数标签含坏行、记录数不含，最后几页
    因此可能短、甚至为空）。这里把同一件事换算成从头数的序号：第 k 条匹配
    记录在两套里是同一行，于是页的字节区间就是 [第 K_lo 条起点, 第 K_hi 条
    终点]，从 K_lo 所在段的起点顺序读过去即可。
    """
    if realm:
        if realm not in snap["realms"]:
            return []                        # 一条也不匹配：老路也是空页
        col = 2 + snap["realms"].index(realm)
        total_rows = snap["row_counts"].get(realm, 0)
    else:
        col = 1
        total_rows = snap["rows"]
    target = page * limit
    k_hi = total_rows - (page - 1) * limit
    if k_hi < 1:
        return []                            # 页落在记录总数之外：老路是空切片
    k_lo = max(1, total_rows - target + 1)
    segs = snap["segs"]
    # 二分：第一个「到该段起点为止的记录数 >= K_lo」的段；它前一段就是起点
    lo, hi = 0, len(segs)
    while lo < hi:
        mid = (lo + hi) // 2
        if segs[mid][col] < k_lo:
            lo = mid + 1
        else:
            hi = mid
    start = segs[lo - 1][0] if lo > 0 else 0
    have = segs[lo - 1][col] if lo > 0 else 0
    # 段起点之前的记录数是 have，段里第一条就是第 have+1 条：跳过
    # k_lo-have-1 条，下一条正好是第 k_lo 条（K_lo > have 由二分保证）。
    rows = app._recent_index_read(start, realm, k_lo - have - 1, k_hi - k_lo + 1)
    if rows is None:
        return None
    rows.reverse()
    return rows


def _recent_index_read(start, realm, skip, take):
    """从 start 顺序读到第 take 条匹配记录；对不上就返回 None（走老路）。

    读取量 = 一段（64KB）+ 页本身的字节，与页深无关——这正是老实现最贵的
    地方（第 1 页也要读满一个 256KB 块，realm 过滤的页要读回整个文件）。
    读到的行与老实现逐字一致：同一套 strip/解码（"replace"）与 json.loads，
    realm 过滤走同一个 row_matches_realm。
    """
    rows = []
    seen = 0
    try:
        with app._open_usage_or_file() as fh:
            fh.seek(start)
            buf = b""
            while len(rows) < take:
                # 64KB 一读：正好一段的量级，页读完就停手（读取量 = 一段 +
                # 页本身的字节，与页深无关）。
                chunk = fh.read(64 * 1024)
                if not chunk:
                    break
                buf += chunk
                parts = buf.split(b"\n")
                buf = parts.pop()
                for raw in parts:
                    st = raw.strip()
                    if not st:
                        continue
                    try:
                        item = json.loads(st.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    if not isinstance(item, dict):
                        return None     # 索引覆盖的字节里不该有这种行
                    if realm and not app.row_matches_realm(item, realm):
                        continue
                    if seen < skip:
                        seen += 1
                        continue
                    rows.append(item)
                    if len(rows) >= take:
                        break
    except Exception as exc:
        app.log("recent index read failed: %s" % exc)
        return None
    if len(rows) < take:
        return None
    return rows


def _recent_backward_page(realm, page, limit):
    """老路：从尾部按 256KB 块往回读，凑够 page*limit 条再切片。

    页深越大读得越多（realm 过滤命中率低时要读回整个文件），所以索引可用时
    不走这里；索引答不了（半行、坏字节、池没就绪……）时它是唯一的正确答案，
    逐字保留原实现的行为。
    """
    target_count = page * limit
    matching = []
    chunk = 256 * 1024
    try:
        with app._open_usage_or_file() as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            buf = b""
            while pos > 0 and len(matching) < target_count:
                step = min(chunk, pos)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + buf
                parts = buf.split(b"\n")
                buf = parts[0]
                for raw in reversed(parts[1:]):
                    st = raw.strip()
                    if not st:
                        continue
                    try:
                        item = json.loads(st.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    if realm and not app.row_matches_realm(item, realm):
                        continue
                    matching.append(item)
                    if len(matching) >= target_count:
                        break
            if len(matching) < target_count and buf.strip():
                try:
                    item = json.loads(buf.strip().decode("utf-8", "replace"))
                    if not realm or app.row_matches_realm(item, realm):
                        matching.append(item)
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    except Exception as exc:
        app.log("recent_usage read failed: %s" % exc)
    start_idx = (page - 1) * limit
    end_idx = start_idx + limit
    return matching[start_idx:end_idx]


def _recent_scan_filtered(realm, need, filters, scan_cap=None):
    """从尾部往回读，收集至多 need 条命中行（按需过滤）。

    返回 (rows, scanned, truncated)：
      * rows 与不带过滤时的顺序一致（新的在前）；
      * scanned 是真正检查过的行数；
      * truncated 表示「还没读到文件头就停了」——要么凑够了 need 条，要么撞到
        scan_cap。此时 rows 与页数都是下界，调用方要如实告诉用户。

    为什么不做全量扫描：usage.jsonl 能有上百万行，任何一次「按账号筛一下」都要
    把整个文件读一遍的话，这个下拉就没人敢点。按页取数的语义本来就是「看一眼最
    近发生了什么」，所以从新往旧读到够用为止，正确性与可直接读到的部分一致。
    """
    if need < 1:
        need = 1
    if scan_cap is None:
        scan_cap = app.RECENT_FILTER_SCAN_ROWS
    matching = []
    scanned = 0
    truncated = False
    chunk = 256 * 1024
    try:
        with app._open_usage_or_file() as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            buf = b""
            stop = False
            while pos > 0 and not stop:
                step = min(chunk, pos)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + buf
                parts = buf.split(b"\n")
                buf = parts[0]
                for raw in reversed(parts[1:]):
                    st = raw.strip()
                    if not st:
                        continue
                    try:
                        item = json.loads(st.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    if scanned >= scan_cap:
                        truncated = True
                        stop = True
                        break
                    scanned += 1
                    if realm and not app.row_matches_realm(item, realm):
                        continue
                    if app.recent_filter_match(item, **filters):
                        matching.append(item)
                        if len(matching) >= need:
                            truncated = True
                            stop = True
                            break
            if not stop and buf.strip():
                try:
                    item = json.loads(buf.strip().decode("utf-8", "replace"))
                except Exception:
                    item = None
                if item is not None and scanned < scan_cap:
                    scanned += 1
                    if ((not realm or app.row_matches_realm(item, realm))
                            and app.recent_filter_match(item, **filters)):
                        matching.append(item)
    except FileNotFoundError:
        pass
    except Exception as exc:
        app.log("recent filtered read failed: %s" % exc)
    return matching, scanned, truncated


def recent_filter_match(item, account=None, model=None, key=None, outcome=None):
    """一条 usage 行是否命中「最近请求」的过滤条件。

    outcome 里的 failed 是一个桶：failed / upstream_aborted / client_aborted 都算
    「这次没成功」。面板上的「失败」下拉就是这个口径——按字面值筛的话，上游中断和
    客户端取消会被漏掉，而它们恰恰是排查时最想看的两种。
    """
    if account and item.get("account") != account:
        return False
    if model and item.get("model") != model:
        return False
    if key and (item.get("key") or "") != key:
        return False
    if outcome:
        o = app.row_outcome(item)
        if outcome == "failed":
            if o == "completed":
                return False
        elif outcome == "completed":
            if o != "completed":
                return False
        elif o != outcome:
            return False
    return True


def _recent_reply_stamp():
    pricing = app._pricing_inputs()
    return (app.USAGE_LOG, wb_usage_io.log_key(app.USAGE_LOG), wb_usage_io.active_stamp(app.USAGE_LOG),
            app._realm_inputs(), wb_usage_io.active_stamp(wb_settings.settings_path(app.ACCOUNTS_DIR)),
            tuple(app._object_digest(item) for item in pricing) if pricing else None,
            wb_pricing.usd_cny(),
            wb_pricing._file_key(wb_pricing.overrides_path()),
            wb_pricing._file_key(wb_pricing.markup_path()),
            app._recent_index_enabled(), app.RECENT_FILTER_SCAN_ROWS,
            app.USAGE_DB.cache_key() if app.USAGE_DB is not None else None)


def _recent_cached_entry(query_key):
    """Cached recent_usage payload + pre-serialized plain/versioned bytes.

    Cache entries stay valid as long as `_recent_reply_stamp()` is unchanged (log file,
    realm/settings, pricing policies/overrides/markup, index flags). No artificial 15s
    expiry when nothing has changed.
    """
    try:
        stamp = app._recent_reply_stamp()
    except OSError:
        stamp = None
    with app._recent_reply_lock:
        cached = app._recent_replies.get(query_key)
        if stamp is not None and cached is not None and stamp == cached[0]:
            app._recent_replies.move_to_end(query_key)
            return cached[1]
    raw_payload = app._redact_account_names(app.recent_usage(*query_key))
    raw_bytes_plain = json.dumps(
        raw_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    version = hashlib.sha256(raw_bytes_plain).hexdigest()[:32]
    versioned_payload = dict(raw_payload)
    versioned_payload["revision"] = version
    if raw_bytes_plain.endswith(b"}"):
        raw_bytes_versioned = (
            raw_bytes_plain[:-1] + (',"revision":"%s"}' % version).encode("ascii"))
    else:
        raw_bytes_versioned = json.dumps(
            versioned_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    entry = {
        "payload": versioned_payload,
        "plain_payload": raw_payload,
        "revision": version,
        "raw_plain": raw_bytes_plain,
        "gz_plain": None,
        "raw_versioned": raw_bytes_versioned,
        "gz_versioned": None,
    }
    with app._recent_reply_lock:
        app._recent_replies[query_key] = (stamp, entry)
        app._recent_replies.move_to_end(query_key)
        while len(app._recent_replies) > app._RECENT_CACHE_SLOTS:
            app._recent_replies.popitem(last=False)
    return entry


def _versioned_recent_reply(query_key, revision):
    entry = app._recent_cached_entry(query_key)
    version = entry["revision"]
    return {"revision": version, "unchanged": True} if revision == version else entry["payload"]


def recent_usage(limit=100, realm=None, page=1, account=None, model=None, key=None,
                 outcome=None, max_rows=None):
    """Paginated rows from the tail of the log (page 1 is latest).

    Reading backward in chunks keeps this in the millisecond range while
    accurately fetching any requested page without missing rows across realms.

    索引可用时页从索引直接定位（见上面那一节）：页数标签与页内容都来自同一次
    扫描，读取量是页大小量级；索引答不了就整段退回 _recent_backward_page()，
    两条路的输出逐字相同。

    account / model / key / outcome 是面板「请求列表」的四个过滤下拉。带任一条件
    时走 _recent_scan_filtered()：从尾部边读边匹配，读够 page*limit 条命中就停。
    响应里额外给出 scanned（检查过多少行）与 total_exact（total 是不是下界），
    面板据此把「共 N 条」写成「已扫描 M 行 · 命中 N 条」，不假装自己知道全量。

    max_rows（None 或 <=0 表示不限）限制「请求列表」最多展示最近多少条记录：
    不影响聚合统计或日志写入，仅把分页上限与读取边界封顶在最近 N 条内。
    """
    try:
        limit = max(1, int(limit))
    except Exception:
        limit = 100
    try:
        page = max(1, int(page))
    except Exception:
        page = 1
    try:
        cap_rows = max(0, int(max_rows)) if max_rows is not None else 0
    except Exception:
        cap_rows = 0
    realm = app.realm_scope(realm)
    filters = {}
    if account:
        filters["account"] = str(account)
    if model:
        filters["model"] = str(model)
    if key:
        filters["key"] = str(key)
    if outcome:
        filters["outcome"] = str(outcome)
    scanned = None
    total_exact = True
    capped = False
    raw_total = None
    indexed = app.USAGE_DB.read(wb_usage_sqlite.recent, realm, filters, cap_rows,
                            page, limit) if app.USAGE_DB is not None else None
    if indexed is not None:
        raw_total, capped, total, total_pages, page, page_rows = indexed
    elif filters:
        want = min(page * limit, cap_rows) if cap_rows > 0 else page * limit
        matches, scanned, truncated = app._recent_scan_filtered(realm, want, filters)
        if cap_rows > 0 and len(matches) >= cap_rows:
            matches = matches[:cap_rows]
            capped = True
        total = len(matches)
        total_exact = not truncated
        total_pages = max(1, (total + limit - 1) // limit)
        # 截断时最后一条命中的行后面可能还藏着更多：多给一页，让「下一页」把
        # 剩下的读出来；已触及 max_rows 上限或读不满一页时则到头。
        if truncated and not capped and total and total % limit == 0:
            total_pages += 1
        page = min(page, total_pages)
        start_idx = (page - 1) * limit
        page_rows = matches[start_idx:start_idx + limit]
    else:
        index = app._recent_index_ready(realm_filtered=bool(realm))
        page_rows = None
        if index is not None:
            raw_total = app._recent_index_total(index, realm)
            capped = cap_rows > 0 and raw_total > cap_rows
            total = cap_rows if capped else raw_total
            total_pages = max(1, (total + limit - 1) // limit) if total > 0 else 1
            page = min(page, total_pages)
            page_rows = app._recent_index_page(index, realm, page, limit)
            if page_rows is None:
                index = None
        if index is None:
            raw_total = app.count_usage_rows(realm)
            capped = cap_rows > 0 and raw_total > cap_rows
            total = cap_rows if capped else raw_total
            total_pages = max(1, (total + limit - 1) // limit) if total > 0 else 1
            page = min(page, total_pages)
            page_rows = app._recent_backward_page(realm, page, limit)
        if capped:
            remain = max(0, cap_rows - (page - 1) * limit)
            if len(page_rows) > remain:
                page_rows = page_rows[:remain]
    # Equivalent-token cost per row at OpenRouter list prices, computed here
    # so every consumer of /usage/recent gets the same number. Each row is
    # priced against the version that was in force when it happened, and says
    # where that price came from. cost_cny stays None for models the version
    # cannot price; cost_band is the index of the conditional band the row
    # landed in (None when the model has one flat price, or none matched).
    # cost_rates / cost_unit / cost_currency / cost_usd_cny / cost_or_id /
    # cost_via / cost_inherited_from / cost_override_from / cost_band_note /
    # cost_via_derived are the same figure taken apart for the panel's hover
    # card: which band's three unit prices, at which rate, matched how. They
    # are all None when the row is unpriced - the panel must say so rather
    # than show a made-up 0.
    for r in page_rows:
        if indexed is None:
            wb_usage_sqlite.fill_rates(r)
        # 面板「最近请求」要显示发起方，而 usage.jsonl 里存的是 key 的 id；
        # 这里补一个可读的显示名（见 key_label），前端直接渲染成列。
        r["key_name"] = app.key_label(r.get("key"))
        cost = wb_pricing.cost_for_row(r)
        r["cost_cny"] = round(cost["cny"], 6) if cost["known"] else None
        r["cost_band"] = cost["band"] if cost["known"] else None
        # cost_policy stays as the row recorded it; cost_source is what the
        # lookup actually resolved to (the same id, or "builtin").
        r["cost_source"] = cost["source"] if cost["known"] else None
        r["cost_source_at"] = cost["source_at"] if cost["known"] else None
        r["cost_backfilled"] = bool(cost["backfilled"]) if cost["known"] else False
        r["cost_rates"] = cost["rates"] if cost["known"] else None
        r["cost_unit"] = cost["unit"] if cost["known"] else None
        r["cost_currency"] = cost["currency"] if cost["known"] else None
        r["cost_usd_cny"] = cost["usd_cny"] if cost["known"] else None
        r["cost_or_id"] = cost["or_id"] if cost["known"] else None
        r["cost_via"] = cost["via"] if cost["known"] else None
        r["cost_inherited_from"] = (cost["inherited_from"] if cost["known"]
                                    else None)
        r["cost_override_from"] = (cost["override_from"] if cost["known"]
                                   else None)
        r["cost_band_note"] = cost["band_note"] if cost["known"] else None
        r["cost_via_derived"] = (bool(cost["via_derived"]) if cost["known"]
                                 else None)
    return {
        "total": total,
        "raw_total": raw_total,
        "max_rows": cap_rows,
        "capped": capped,
        "page": page,
        "limit": limit,
        "total_pages": total_pages,
        "usd_cny": wb_pricing.usd_cny(),
        "rows": page_rows,
        # 过滤口径回显：面板据此写「已扫描 M 行 · 命中 N 条」，total_exact=False
        # 时 total 只是下界（还没读到文件头就停下来了）。
        "filters": filters or None,
        "scanned": scanned,
        "total_exact": total_exact,
    }
