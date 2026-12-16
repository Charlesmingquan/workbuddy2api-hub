"""Optional SQLite read index. JSONL is the durable append and recovery journal."""
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import time
import threading
import zipfile
from contextlib import closing
from pathlib import Path

import wb_usage_io as journal

TOKENS = ("prompt_tokens", "completion_tokens", "reasoning_tokens",
          "cached_tokens", "total_tokens")
# Keep the uncommitted suffix bounded on each HTTP thread.
_MAX_GAP_BYTES = 256 * 1024
_MAX_GAP_ROWS = 512
_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_checkpoint (id INTEGER PRIMARY KEY, state TEXT);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, at NUMERIC, realm TEXT, account TEXT, model TEXT,
 key TEXT, outcome TEXT, n INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER,
 reasoning_tokens INTEGER, cached_tokens INTEGER, total_tokens INTEGER,
 credit REAL, raw BLOB);
CREATE INDEX IF NOT EXISTS event_time ON events(at);
CREATE INDEX IF NOT EXISTS event_credit ON events(at DESC,id ASC) WHERE credit>0 AND id>0;
CREATE TABLE IF NOT EXISTS account_totals (
 account TEXT, model TEXT, first_id INTEGER, n INTEGER,
 prompt_tokens INTEGER, completion_tokens INTEGER, reasoning_tokens INTEGER,
 cached_tokens INTEGER, total_tokens INTEGER, PRIMARY KEY(account,model));
"""
_FIELDS = ("n",) + TOKENS
_ADD = ("INSERT INTO account_totals VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(account,model) DO UPDATE SET " +
        ",".join(f"{k}={k}+excluded.{k}" for k in _FIELDS))


def upgrade_history_bytes(path):
    """Identify pre-index journals on the first launch, including manual upgrades.

    A fresh install must stay fresh after the first requests and a restart.
    Only mark an empty directory. An existing operator can defer the decision
    indefinitely without writing a choice or modifying the journal.
    """
    marker = os.path.join(os.path.dirname(path), "usage-index-fresh.json")
    if os.path.exists(marker):
        return 0
    pruned = journal.pruned_stamp(path)
    size = journal.log_key(path)[0] + (pruned[2] if pruned else 0)
    if not size:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        try:
            with open(marker, "x", encoding="utf-8") as handle:
                handle.write('{"version":1}\n')
        except FileExistsError:
            pass
    return size


def _stamp(path):
    # Derive logical length and active length from one stat. Two independent
    # size samples can disagree when a writer appends between them.
    before = journal.active_stamp(path)
    entries = journal.sealed_segments(path)
    active = journal.active_stamp(path)
    if (before and before[:2]) != (active and active[:2]):
        raise OSError("usage rotated during snapshot")
    segments = [[entry[0], entry[1], journal.archive_stamp(entry[-1])]
                for entry in entries]
    size = (entries[-1][0] + entries[-1][1] if entries else 0) + (active[2] if active else 0)
    identity = entries[0][2:4] if entries else (active or (0, 0))[:2]
    return json.loads(json.dumps([[size, *identity], active, journal.pruned_stamp(path), segments]))


def _can_extend(old, new):
    if old == new:
        return True
    return (old[2:] == new[2:] and old[0][1:] == new[0][1:]
            and new[0][0] > old[0][0] and old[1] and new[1]
            and old[1][:2] == new[1][:2]
            and new[1][2] - old[1][2] == new[0][0] - old[0][0])


def _tail(handle, offset):
    begin = max(0, offset - 4096)
    handle.seek(begin)
    return hashlib.sha256(handle.read(offset - begin)).hexdigest()


def _new_rows(src, size):
    """Consume only complete records, up to the length captured before the read."""
    while src.tell() < size:
        raw = src.readline(size - src.tell())
        if not raw.endswith(b"\n"):
            return
        try:
            row = json.loads(raw)
        except ValueError:
            row = None
        yield src.tell(), row if isinstance(row, dict) else None, raw


def _event(idx, row, raw, outcome):
    return (idx, row.get("at") or 0, row.get("realm"), row.get("account"),
            row.get("model"), row.get("key"), outcome, int(row.get("_agg_count") or 1),
            *(int(row.get(k) or 0) for k in TOKENS), float(row.get("credit") or 0), raw)


def _checkpoint(db):
    row = db.execute("SELECT state FROM usage_checkpoint WHERE id=1").fetchone()
    return json.loads(row[0]) if row else None


class UsageIndex:
    def __init__(self, path, realm_for, outcome_for, log):
        self.path = path
        self.directory = os.path.dirname(path) or "."
        self.file = os.path.join(self.directory, "usage.sqlite3")
        self.backup = path + ".bak-pre-sqlite.zip"
        self.realm_for = realm_for
        self.outcome_for = outcome_for
        self.log = log
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="usage-sqlite")
        self.state = "syncing"
        self.snapshot = None
        self.progress = None
        self.conversion = None
        self.last_sync = None
        self.problem = None

    def begin_conversion(self):
        # Publish immutable snapshots. A reader never sees counts from a
        # different phase, and ordinary appends cannot reopen a finished job.
        self.conversion = {"id": str(time.time_ns()), "phase": "prepare"}

    def _report(self, phase, done=0, size=0, state=None):
        if phase not in ("retry", "complete"):
            self.progress = (phase, done, size)
        job = self.conversion
        if job and job["phase"] != "complete":
            self.conversion = dict(id=job["id"], phase=phase, done=done, size=size,
                                   rows=state["rows"] if state else 0,
                                   skipped=state["skipped"] if state else 0,
                                   requests=state["requests"] if state else 0)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.thread.join(timeout=3)

    def _run(self):
        # Keep the WAL connection on the worker thread across bursts. Release
        # it while idle, so the last close can checkpoint and release file locks.
        while not self.stop.is_set():
            try:
                self._serve_burst()
            except Exception as exc:
                if self.stop.is_set():
                    return
                if self.state != "fallback":
                    self.log("usage SQLite unavailable (%s), using JSONL" % type(exc).__name__)
                self.snapshot = self.progress = None
                self.problem = type(exc).__name__
                self.state = "fallback"
                self._report("retry")
                self.stop.wait(10)

    def _serve_burst(self):
        self.wake.clear()
        if self.snapshot and self.snapshot["stamp"] == _stamp(self.path) and os.path.isfile(self.file):
            self.wake.wait(5)
            return
        os.makedirs(self.directory, exist_ok=True)
        with closing(sqlite3.connect(self.file, timeout=2)) as db:
            self._prepare(db)
            while not self.stop.is_set():
                self.wake.clear()
                self._sync(db)
                if not self.wake.wait(5) or self.stop.wait(0.15):
                    return
                if not os.path.isfile(self.file):
                    return

    def _backup(self, stamp):
        size = stamp[0][0]
        if os.path.exists(self.backup) or not (size or stamp[2]):
            return
        self._report("backup", 0, size)
        fd, tmp = tempfile.mkstemp(dir=self.directory, suffix=".tmp")
        os.close(fd)
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
                if size:
                    with journal.open_log(self.path) as src, z.open(
                            "usage.jsonl", "w", force_zip64=True) as dst:
                        while size:
                            chunk = src.read(min(size, 1024 * 1024))
                            if not chunk or self.stop.is_set():
                                raise InterruptedError()
                            dst.write(chunk)
                            size -= len(chunk)
                            self._report("backup", stamp[0][0] - size, stamp[0][0])
                if stamp[2]:
                    self._report("backup")
                    z.write(journal.pruned_path(self.path), "usage.jsonl.pruned.gz")
            self._report("check_backup")
            with zipfile.ZipFile(tmp) as z:
                if z.testzip() or not _can_extend(stamp, _stamp(self.path)):
                    raise IOError("inconsistent usage snapshot")
            os.replace(tmp, self.backup)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def sync(self):
        os.makedirs(self.directory, exist_ok=True)
        with closing(sqlite3.connect(self.file, timeout=2)) as db:
            self._prepare(db)
            self._sync(db)

    @staticmethod
    def _prepare(db):
        app = db.execute("PRAGMA application_id").fetchone()[0]
        if app != 0x57425531:
            if app or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                raise ValueError("unknown database")
            db.execute("PRAGMA application_id=0x57425531")
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise IOError("WAL unavailable")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(_SCHEMA)
        for field in ("realm", "account", "model", "key", "outcome"):
            db.execute(f"CREATE INDEX IF NOT EXISTS event_{field} ON events({field},id)")

    def _sync(self, db):
        if self.snapshot is None:
            self.state = "syncing"
        db.execute("BEGIN IMMEDIATE")
        stamp = _stamp(self.path)
        old = _checkpoint(db)
        if old and old["stamp"] == stamp:
            state = old
        else:
            if not old:
                if not self.conversion and (stamp[0][0] or stamp[2]):
                    self.begin_conversion()
                self._backup(stamp)
            state = self._update(db, old, stamp)
            if not _can_extend(stamp, _stamp(self.path)):
                raise IOError("usage changed during import")
            db.execute("INSERT OR REPLACE INTO usage_checkpoint VALUES(1,?)",
                       (json.dumps(state),))
        db.commit()
        self.progress = self.problem = None
        self.last_sync = time.time()
        self.snapshot = state
        self.state = "ready"
        # Only a successful commit can produce the completion notification.
        self._report("complete", state=state)
        if stamp != _stamp(self.path):
            self.wake.set()

    def _update(self, db, old, stamp):
        size = stamp[0][0]
        if old and _can_extend(old["stamp"], stamp):
            with journal.open_log(self.path) as src:
                if old["tail"] != _tail(src, old["offset"]):
                    old = None
        else:
            old = None
        if not old:
            self._report("archive" if stamp[2] else "index", 0, size)
            self.state = "syncing"
            db.execute("DELETE FROM events")
            db.execute("DELETE FROM account_totals")
        state = dict(old or dict(offset=0, rows=0, skipped=0, requests=0, tokens=0,
                                 credit=0.0, legacy=False, tail=""))
        state["stamp"] = stamp
        events, totals = [], []

        def flush():
            if self.stop.is_set():
                raise InterruptedError()
            db.executemany("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", events)
            db.executemany(_ADD, totals)
            if not old:
                self._report("index" if state["offset"] else "archive",
                             state["offset"], size, state)
            events.clear()
            totals.clear()

        def add(idx, row, raw):
            event = _event(idx, row, raw, self.outcome_for(row))
            events.append(event)
            _, _, realm, account, model, _, _, n, *tokens, credit, _ = event
            state["legacy"] |= not bool(realm)
            if not row.get("error"):
                totals.append((account or "(unattributed)", model or "?", idx, n, *tokens))
            state["requests"] += n
            state["tokens"] += tokens[-1]
            state["credit"] += credit
            if len(events) >= 1000:
                flush()

        if not old:
            for i, row in enumerate(journal.iter_pruned_rows(self.path)):
                add(i - 2**62, row, None)
            if size:
                self._report("index", 0, size, state)
        if size:
            with journal.open_log(self.path) as src:
                src.seek(state["offset"])
                for offset, row, raw in _new_rows(src, size):
                    state["offset"] = offset
                    if row is None:
                        state["skipped"] += 1
                        continue
                    state["rows"] += 1
                    add(state["offset"], row, raw)
                state["tail"] = _tail(src, state["offset"])
        flush()
        if not old:
            self._report("verify", size, size, state)
            rows, n, tokens, credit = db.execute(
                "SELECT sum(id>0),sum(n),sum(total_tokens),sum(credit) FROM events"
            ).fetchone()
            if ((rows or 0, n or 0, tokens or 0) !=
                    (state["rows"], state["requests"], state["tokens"])
                    or not math.isclose(credit or 0, state["credit"], abs_tol=1e-8)):
                raise ValueError("usage reconciliation failed")
        return state

    def cache_key(self):
        snapshot = self.snapshot
        if snapshot and snapshot["stamp"] == _stamp(self.path):
            return snapshot["offset"]
        return None

    def status(self):
        snapshot = self.snapshot or {}
        result = dict(state=self.state, rows=snapshot.get("rows", 0),
                      skipped=snapshot.get("skipped", 0), last_sync=self.last_sync,
                      problem=self.problem, db_bytes=0, backup_bytes=0, pending_bytes=0)
        for key, name in (("db_bytes", self.file), ("db_bytes", self.file + "-wal"),
                          ("backup_bytes", self.backup)):
            try:
                result[key] += os.path.getsize(name)
            except OSError:
                pass
        if self.conversion:
            result["conversion"] = self.conversion
        progress = self.progress
        if progress:
            result["phase"], result["done"], result["size"] = progress
        if snapshot and self.state == "ready":
            try:
                stamp = _stamp(self.path)
                if stamp != snapshot["stamp"] or not os.path.isfile(self.file):
                    result["state"] = "syncing"
                    result["pending_bytes"] = max(0, stamp[0][0] - snapshot["offset"])
                    self.wake.set()
            except OSError:
                result["state"] = "syncing"
        return result

    def _append_view(self, db, state, stamp):
        """Combine an indexed prefix with a small append in connection-local RAM.

        Never write the persistent database from a panel request. For a rewrite,
        large import or changed seam, let the caller use its original JSONL path.
        """
        old = state["stamp"]
        size = stamp[0][0]
        if not _can_extend(old, stamp) or size - state["offset"] > _MAX_GAP_BYTES:
            return False
        batch = []
        with journal.open_log(self.path) as src:
            if state["tail"] != _tail(src, state["offset"]):
                return False
            for i, (idx, row, raw) in enumerate(_new_rows(src, size)):
                if i >= _MAX_GAP_ROWS:
                    return False
                if row is not None:
                    batch.append(_event(idx, row, raw, self.outcome_for(row)))
                    state["legacy"] |= not bool(row.get("realm"))
        if not _can_extend(stamp, _stamp(self.path)):
            return False
        if batch:
            db.execute("CREATE TEMP TABLE pending AS SELECT * FROM main.events LIMIT 0")
            db.executemany("INSERT INTO pending VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", batch)
            state["rows"] += len(batch)
            state["pending"] = True
        return True

    def read(self, query, *args):
        """Pin checkpoint and data to the same WAL snapshot or let JSONL serve."""
        if not self.snapshot:
            return None
        try:
            with closing(sqlite3.connect(Path(self.file).resolve().as_uri() + "?mode=ro",
                                         uri=True, timeout=0.05)) as db:
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("BEGIN")
                state = _checkpoint(db)
                if not state:
                    return None
                stamp = _stamp(self.path)
                if state["stamp"] != stamp:
                    self.wake.set()
                    if query not in (recent, series) or not self._append_view(db, state, stamp):
                        return None
                if state["legacy"]:
                    db.create_function("legacy_realm", 2, lambda a, m: self.realm_for(
                        {"account": a, "model": m}))
                return query(db, state, *args)
        except sqlite3.OperationalError as exc:
            # A competing checkpoint may briefly hold the file. Don't discard
            # a healthy snapshot or force a rebuild on ordinary contention.
            if "locked" not in str(exc) and "busy" not in str(exc):
                self.snapshot = None
            self.wake.set()
            return None
        except Exception:
            self.snapshot = None
            self.wake.set()
            return None


def _select(state, columns, where, params, index=""):
    # Put predicates inside both arms so SQLite can seek directly into the
    # large table. Only the bounded in-memory suffix needs a linear scan.
    clause = " WHERE " + " AND ".join(where)
    sql = "SELECT " + columns + " FROM events" + index + clause
    if state.get("pending"):
        sql += " UNION ALL SELECT " + columns + " FROM pending" + clause
        params = params + params
    return sql, params


def _realm(state, realm, where, params):
    if realm and realm != "all":
        where.append("coalesce(nullif(realm,''),legacy_realm(account,model))=?"
                     if state["legacy"] else "realm=?")
        params.append(realm)


def derived_rates(row):
    """Use stored values first. A missing counter is distinct from zero."""
    speed, hit = row.get("tokens_per_sec"), row.get("cache_hit_pct")
    if row.get("usage_missing"):
        return speed, hit

    def valid(n):
        return type(n) in (float, int) and 0 <= n < 1e30

    if speed is None:
        ms, output = row.get("gen_ms"), row.get("completion_tokens")
        if valid(ms) and ms >= 1 and valid(output) and output:
            speed = round(output / (ms / 1000.0), 2)
    if hit is None:
        prompt, cached = row.get("prompt_tokens"), row.get("cached_tokens")
        if valid(prompt) and prompt >= 1 and valid(cached):
            hit = round(cached * 100.0 / prompt, 1)
    return speed, hit


def fill_rates(row):
    speed, hit = derived_rates(row)
    if speed is not None:
        row["tokens_per_sec"] = speed
    if hit is not None:
        row["cache_hit_pct"] = hit


def recent(db, state, realm, filters, cap, page, limit):
    where, params = ["id>0"], []
    _realm(state, realm, where, params)
    for field in ("account", "model", "key"):
        if field in filters:
            where.append(field + "=?")
            params.append(filters[field])
    if filters.get("outcome") == "failed":
        where.append("outcome!='completed'")
    elif filters.get("outcome") == "completed":
        where.append("outcome='completed'")
    if len(where) == 1:
        count = state["rows"]
    else:
        sql, bindings = _select(state, "count(*)", where, params)
        count = sum(item[0] for item in db.execute(sql, bindings))
    total = min(cap, count) if cap else count
    pages = max(1, (total + limit - 1) // limit)
    page = min(page, pages)
    offset = (page - 1) * limit
    sql, bindings = _select(state, "raw,id", where, params)
    rows = db.execute(sql + " ORDER BY id DESC LIMIT ? OFFSET ?",
                      bindings + [min(total - offset, limit), offset])
    page_rows = []
    has_extra = None
    for raw, _ in rows:
        row = json.loads(raw)
        fill_rates(row)
        if row.get("realm") in ("codearts", "raccoon") and not row.get("credit"):
            from wb_credit_sync import estimate_key
            if has_extra is None:
                has_extra = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='extra'").fetchone()
            if has_extra:
                estimate = db.execute("SELECT data FROM extra WHERE name=? LIMIT 1", (estimate_key(raw),)).fetchone()
                if estimate:
                    try:
                        value = float(estimate[0])
                        if 0 < value < 5000:
                            row["credit_estimate"] = value
                    except (ValueError, TypeError, OverflowError):
                        pass
        page_rows.append(row)
    return None if filters else count, total < count, total, pages, page, page_rows


def accounts(db, state, fold):
    buckets = {}
    for account, model, _, n, *values in db.execute(
            "SELECT * FROM account_totals ORDER BY first_id"):
        fold(dict(zip(TOKENS, values), account=account, model=model, _agg_count=n), buckets)
    return buckets, state["offset"]


def series(db, state, realm, lo, hi, step, origin, entry, keep):
    where, params = ["at BETWEEN ? AND ?"], [lo, hi]
    _realm(state, realm, where, params)
    # A realm usually covers much of the journal. Seek by time first even
    # when the planner has no statistics about the realm distribution.
    columns = "at,outcome,credit," + ",".join(_FIELDS)
    source, bindings = _select(state, columns, where, params, " INDEXED BY event_time")
    success = ["sum(CASE WHEN outcome='completed' THEN " + k + " ELSE 0 END)"
               for k in _FIELDS]
    sql = ("SELECT CAST((at-?)/? AS INTEGER)," + ",".join(success) +
           ",sum(CASE WHEN outcome!='completed' THEN n ELSE 0 END),"
           "total(CASE WHEN outcome!='client_aborted' THEN credit ELSE 0 END)" +
           " FROM (" + source + ") GROUP BY 1 ORDER BY 1")
    buckets = []
    for key, n, *values in db.execute(sql, [origin, float(step)] + bindings):
        bucket = dict(at=origin + key * step, requests=n, errors=values[-2])
        bucket.update(zip(TOKENS, values))
        bucket["credit"] = values[-1]
        buckets.append(bucket)
    sql, bindings = _select(state, "at,raw,id", where + ["credit>0", "id>0"],
                            params, " INDEXED BY event_credit")
    rows = db.execute(sql + " ORDER BY at DESC,id ASC LIMIT ?", bindings + [keep])
    return dict(ok=True, realm=realm or "all", bucket_seconds=step, since=lo, until=hi,
                series=buckets, credits=[entry(at, json.loads(raw)) for at, raw, _ in rows])
