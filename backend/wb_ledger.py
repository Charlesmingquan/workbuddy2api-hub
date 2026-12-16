"""SQLite primary usage storage. Legacy readers see a seekable, read-only view."""
import gzip
import hashlib
import io
import json
import math
import os
import secrets
import shutil
import stat as filemode
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from collections import namedtuple

_HybridOwner = namedtuple("_HybridOwner", "epoch")
_FileStat = namedtuple("_FileStat", "st_size st_mtime_ns st_ino st_dev")

NAME = "ledger.sqlite3"
APP = 0x57424C31
AUX = ("pricing-policies.jsonl", "pricing-timeline.jsonl", "limit-events.jsonl",
       "activity_history.jsonl", "external-api.jsonl", "estimate-daily.json",
       "task-progress.json")
RUNTIME = ("model_windows.json", "quota_scan.json", "output_probes.json", "model.json")
MEDIA = ("tasks.json", "video-prices.json", "image-prices.json")
CURRENT = None


def store(path):
    db = CURRENT
    if db is not None and os.path.abspath(os.fspath(path)) == db.path:
        return db
    return None


def auxiliary(path):
    db = CURRENT
    if db and os.path.basename(path) in RUNTIME and os.path.abspath(os.path.dirname(path)) == db.accounts_dir:
        return db
    if db and os.path.basename(path) in MEDIA and os.path.abspath(os.path.dirname(path)) == db.media_dir:
        return db
    if db and os.path.basename(path) in AUX and os.path.abspath(os.path.dirname(path)) == db.directory:
        return db
    return None


def stat(path):
    db = auxiliary(path)
    if not db:
        return os.stat(path)
    with db.connect() as cx:
        size, stamp = cx.execute("SELECT sum(length(data)),max(stamp) FROM extra WHERE name=?",
                                 (os.path.basename(path),)).fetchone()
    if size is None:
        raise FileNotFoundError(path)
    return _FileStat(st_size=size, st_mtime_ns=stamp, st_ino=1, st_dev=0)


@contextmanager
def data_file(path, mode="r", encoding=None, **kwargs):
    db = auxiliary(path)
    if not db:
        with open(path, mode, encoding=encoding, **kwargs) as f:
            yield f
        return
    name = os.path.basename(path)
    if "w" in mode:
        with rewrite(path, None) as f:
            yield f
        return
    if "a" in mode:
        buf = io.StringIO()
        yield buf
        with db.connect(True) as cx:
            cx.execute("INSERT INTO extra(name,data,stamp) VALUES(?,?,?)",
                       (name, buf.getvalue().encode(), time.time_ns()))
        return
    with db.connect() as cx:
        rows = cx.execute("SELECT data FROM extra WHERE name=? ORDER BY id", (name,))
        raw = b"".join(r[0] for r in rows)
    if not raw:
        raise FileNotFoundError(path)
    with io.BytesIO(raw) as f:
        yield f if "b" in mode else io.TextIOWrapper(f, encoding=encoding or "utf8", **kwargs)


@contextmanager
def rewrite(path, tmp, **kwargs):
    db = auxiliary(path)
    if not db:
        with open(tmp, "w", encoding="utf-8", **kwargs) as fh:
            yield fh
        if os.path.basename(path) == "external-api.jsonl":
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return
    buf = io.StringIO()
    yield buf
    name = os.path.basename(path)
    with db.connect(True) as cx:
        cx.execute("DELETE FROM extra WHERE name=?", (name,))
        cx.execute("INSERT INTO extra(name,data,stamp) VALUES(?,?,?)",
                   (name, buf.getvalue().encode(), time.time_ns()))


def _meta(cx):
    state = cx.execute("SELECT state FROM metadata WHERE id=1").fetchone()
    if not state:
        raise ValueError("missing ledger metadata")
    return json.loads(state[0])


def _write_one(cx, sql, params):
    # A trigger can silently skip a statement with RAISE(IGNORE). Never
    # acknowledge a transaction with only part of the required writes.
    if cx.execute(sql, params).rowcount != 1:
        raise sqlite3.IntegrityError("required ledger write was skipped")


def _save(cx, state):
    _write_one(cx, "INSERT OR REPLACE INTO metadata VALUES(1,?)", (json.dumps(state),))


def _blank():
    return dict(offset=0, rows=0, requests=0, tokens=0, credit=0.0, legacy=False,
                skipped=0, generation=secrets.randbits(60), archived=0)


def _insert(cx, state, row, raw, archived=False):
    import wb_usage_sqlite as sql
    if archived:
        idx = state["archived"] - 2**62
        state["archived"] += 1
    else:
        state["offset"] += len(raw)
        state["rows"] += 1
        idx = state["offset"]
    outcome = row.get("outcome") or ("failed" if row.get("error") else "completed")
    event = sql._event(idx, row, raw, outcome)
    _write_one(cx, "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", event)
    if not row.get("error"):
        _write_one(cx, sql._ADD, (event[3] or "(unattributed)", event[4] or "?", idx, *event[7:13]))
    state["legacy"] |= not bool(event[2])
    _add_totals(state, event)


def _add_totals(state, event):
    state["requests"] += event[7]
    state["tokens"] += event[12]
    state["credit"] += event[13]


def _verify(cx):
    if cx.execute("PRAGMA application_id").fetchone()[0] != APP:
        raise ValueError("not a WorkBuddy ledger")
    if cx.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise ValueError("unsupported ledger schema")
    if cx.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("ledger integrity check failed")
    state = _meta(cx)
    counts = cx.execute("""SELECT count(*),coalesce(sum(id>0),0),coalesce(sum(n),0),
        coalesce(sum(total_tokens),0),total(credit),coalesce(sum(CASE WHEN id>0 THEN length(raw) END),0)
        FROM events""").fetchone()
    if (counts[:4] != (state["rows"] + state["archived"], state["rows"],
                       state["requests"], state["tokens"]) or counts[5] != state["offset"]
            or not math.isclose(counts[4], state["credit"], abs_tol=1e-7)):
        raise ValueError("ledger reconciliation failed")
    return state


def _create(cx):
    import wb_usage_sqlite as sql
    cx.executescript(sql._SCHEMA + """
        CREATE TABLE metadata(id INTEGER PRIMARY KEY,state TEXT NOT NULL);
        CREATE TABLE extra(id INTEGER PRIMARY KEY,name TEXT,data BLOB,stamp INTEGER);
        CREATE INDEX extra_name ON extra(name,id);
        PRAGMA user_version=1;""")
    cx.execute("PRAGMA application_id=%d" % APP)
    for field in ("realm", "account", "model", "key", "outcome"):
        cx.execute(f"CREATE INDEX event_{field} ON events({field},id)")


def validate(file):
    with closing(sqlite3.connect(Path(file).resolve().as_uri() + "?mode=ro&immutable=1",
                                 uri=True)) as cx:
        cx.execute("PRAGMA trusted_schema=OFF")
        schema = "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
        with closing(sqlite3.connect(":memory:")) as expected:
            _create(expected)
            if cx.execute(schema).fetchall() != expected.execute(schema).fetchall():
                raise ValueError("unexpected ledger schema")
        state = _verify(cx)
        end = 0
        for idx, raw in cx.execute("SELECT id,raw FROM events ORDER BY id"):
            if not isinstance(raw, bytes) or not isinstance(json.loads(raw), dict):
                raise ValueError("invalid event")
            if idx > 0:
                end += len(raw)
                if end != idx or not raw.endswith(b"\n"):
                    raise ValueError("invalid event offset")
        return state


def runtime_files(accounts):
    if accounts:
        for name in RUNTIME:
            file = Path(accounts) / name
            if file.is_file() and not file.is_symlink():
                # Some older builds also allowed arbitrary UID-based filenames.
                payload = json.loads(file.read_bytes())
                if isinstance(payload, dict) and not any(isinstance(payload.get(k), str)
                        for k in ("uid", "access_token", "refresh_token")):
                    yield file


def _parse_legacy_line(raw):
    """Parse a legacy JSONL line, stripping leading NULs and skipping corrupt entries."""
    clean = raw.lstrip(b"\x00")
    if not clean.strip():
        return None
    try:
        row = json.loads(clean)
    except ValueError:
        return None
    if not isinstance(row, dict):
        return None
    return row, clean


def _legacy_records(path, stamp, stats=None):
    """Read the same physical records in the same order for preview and import."""
    import wb_usage_io as journal
    def read_records(src, archived):
        valid = skipped = 0
        for raw in src:
            parsed = _parse_legacy_line(raw)
            if parsed is None:
                if raw.strip():
                    # An incomplete tail may still be in flight. Do not publish
                    # a snapshot that drops the last write or an entire source.
                    if not raw.endswith(b"\n"):
                        raise ValueError("incomplete legacy ledger tail")
                    skipped += 1
                continue
            valid += 1
            row, clean = parsed
            yield archived, row, clean if clean.endswith(b"\n") else clean + b"\n"
        if skipped and not valid:
            raise ValueError("legacy ledger contains no valid records")
        if stats is not None:
            stats["skipped"] += skipped

    if stamp[2]:
        with gzip.open(journal.pruned_path(path), "rb") as archived:
            yield from read_records(archived, True)
    if stamp[0][0]:
        with journal.open_log(path) as src:
            yield from read_records(src, False)


def _upgrade_sqlite(file):
    # Even mode=ro can create -wal/-shm. immutable avoids this for a standalone
    # database, but ignores committed WAL frames, so replay those on a copy.
    files = (file, file.with_name(NAME + "-wal"), file.with_name(NAME + "-journal"))

    def stamps():
        result = {}
        for source in files:
            try:
                st = source.lstat()
            except FileNotFoundError:
                continue
            if not filemode.S_ISREG(st.st_mode):
                raise ValueError("unsafe ledger file")
            result[source] = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns
        return result

    before = stamps()
    if len(before) == 1 and file in before:
        uri = file.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as cx:
            cx.execute("PRAGMA trusted_schema=OFF")
            state = _verify(cx)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            for source in before:
                shutil.copyfile(source, Path(tmp) / source.name)
            if before != stamps():
                raise ValueError("ledger changed during snapshot")
            with closing(sqlite3.connect((Path(tmp) / NAME).as_uri() + "?mode=rw", uri=True)) as cx:
                cx.execute("PRAGMA trusted_schema=OFF")
                return _verify(cx)
    if before != stamps():
        raise ValueError("ledger changed during snapshot")
    return state


def measure_upgrade(directory):
    """Preview logical ledger totals and physical conversion work without writes."""
    import wb_usage_sqlite as sql
    base = Path(directory)
    if os.path.lexists(base / NAME):
        state = _upgrade_sqlite(base / NAME)
    else:
        if any(os.path.lexists(base / (NAME + suffix)) for suffix in ("-wal", "-journal", "-shm")):
            raise ValueError("orphaned ledger sidecar")
        path = str(base / "usage.jsonl")
        stamp = sql._stamp(path)
        state = _blank()
        for archived, row, raw in _legacy_records(path, stamp):
            state["archived" if archived else "rows"] += 1
            _add_totals(state, sql._event(0, row, raw, row.get("outcome")))
        if stamp != sql._stamp(path) or (base / NAME).exists():
            raise ValueError("source changed during measurement")
    if not math.isfinite(state["credit"]):
        raise ValueError("invalid ledger credit")
    return dict(requests=state["requests"], tokens=state["tokens"], credit=state["credit"],
                total=state["rows"] + state["archived"])


_PROGRESS_BATCH = 1000


def convert(directory, progress=None, accounts=None, row_progress=None, expected=None):
    """Publish only a verified database. row_progress counts imported records
    including pruned history, before verification and atomic publication.
    """
    import wb_usage_sqlite as sql
    base = Path(directory)
    base.mkdir(parents=True, exist_ok=True)
    target = base / NAME
    if target.exists():
        raise ValueError("ledger exists")
    path = str(base / "usage.jsonl")
    stamp = sql._stamp(path)
    state = _blank()
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        staging = Path(tmp) / NAME
        with closing(sqlite3.connect(str(staging))) as cx:
            _create(cx)
            cx.execute("BEGIN IMMEDIATE")
            next_percent = 10
            processed = 0
            stats = {"skipped": 0}
            for archived, row, raw in _legacy_records(path, stamp, stats):
                _insert(cx, state, row, raw, archived)
                processed += 1
                if row_progress is not None and processed % _PROGRESS_BATCH == 0:
                    row_progress(processed)
                if not archived and progress and state["offset"] * 100 >= next_percent * stamp[0][0]:
                    percent = state["offset"] * 100 // stamp[0][0]
                    progress("SQLite import %d%%" % min(99, percent))
                    next_percent = (percent // 10 + 1) * 10
            if row_progress is not None and (not processed or processed % _PROGRESS_BATCH):
                row_progress(processed)
            for file in [*(base / key for key in AUX), *runtime_files(accounts)]:
                name = file.name
                if file.is_file():
                    with file.open("rb") as src:
                        cx.executemany("INSERT INTO extra(name,data,stamp) VALUES(?,?,?)",
                                       ((name, data, time.time_ns()) for data in
                                        iter(lambda: src.read(1024*1024), b"")))
            if stamp[0][0] or stamp[2]:
                state["conversion"] = dict(id=secrets.token_hex(12), phase="complete",
                                           requests=state["requests"], skipped=stats["skipped"])
            _save(cx, state)
            cx.commit()
            if progress:
                progress("SQLite verifying %d rows" % state["rows"])
            verified = _verify(cx)
            if expected is not None and (
                    verified["rows"] + verified["archived"] != expected["total"]
                    or any(verified[k] != expected[k] for k in ("requests", "tokens"))
                    or not math.isclose(verified["credit"], expected["credit"],
                                        rel_tol=1e-12, abs_tol=1e-7)):
                raise ValueError("upgrade totals changed before publication")
        if stamp != sql._stamp(path) or target.exists():
            raise ValueError("source changed during conversion")
        os.chmod(staging, 0o600)
        os.replace(staging, target)
        if progress:
            if stats["skipped"]:
                progress("SQLite skipped %d malformed records" % stats["skipped"])
            progress("SQLite conversion complete: %d rows" % state["rows"])
    return state


def retire_legacy(directory, accounts=None):
    """Keep a private rollback copy outside the active data and export paths."""
    base = Path(directory)
    for source in runtime_files(accounts):
        previous = source.parent / ".wb-data-backup" / "before-sqlite"
        previous.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not (previous / source.name).exists():
            os.replace(source, previous / source.name)
    for name in (*AUX, "usage.jsonl", "usage.jsonl.segments", "usage.jsonl.pruned.gz",
                 "usage.sqlite3", "usage.sqlite3-wal", "usage.sqlite3-shm",
                 "usage-index-fresh.json", "usage-recent-index.json", "usage-summary.json",
                 *(p.name for p in base.glob("usage-aggregate-cache*.json"))):
        source = base / name
        if source.exists():
            previous = base / ".wb-data-backup" / "before-sqlite"
            previous.mkdir(mode=0o700, parents=True, exist_ok=True)
            if (previous / name).exists():
                raise ValueError("legacy data conflicts with existing rollback copy")
            os.replace(source, previous / name)


# SQLite's busy timeout cannot interrupt a native VFS mutex wait (#129).
# Track only open/close calls, never the lifetime of a WAL snapshot or a
# transaction. All runtime ledgers in this process may share the same VFS.
class _ConnectionGuard:
    limit = 32
    stall_seconds = 15

    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.next_warning = 0

    @contextmanager
    def track(self, phase):
        token = object()
        with self.lock:
            now = time.monotonic()
            count = len(self.active)
            oldest, operation = next(iter(self.active.values()), (now, phase))
            age = now - oldest
            # Cleanup must always run, even when we refuse new connections.
            reject = phase == "open" and (count >= self.limit or age >= self.stall_seconds)
            if reject:
                warn = now >= self.next_warning
                if warn:
                    self.next_warning = now + 60
            else:
                self.active[token] = (now, phase)
        if reject:
            if warn:
                try:
                    print("Ledger SQLite open refused: active=%d oldest=%s %.1fs SQLite=%s; "
                          "check VFS waits and cloud sync (OneDrive/iCloud); "
                          "restart if stuck" % (count, operation, age, sqlite3.sqlite_version),
                          file=sys.stderr)
                except (OSError, ValueError):
                    pass
            raise sqlite3.OperationalError("ledger SQLite connection busy or stalled")
        try:
            yield
        finally:
            with self.lock:
                del self.active[token]


_connections = _ConnectionGuard()


class _LedgerConnection(sqlite3.Connection):
    def close(self):
        with _connections.track("close"):
            super().close()


class Reader(io.RawIOBase):
    """Byte offsets are event end positions. Hold one consistent WAL read view."""
    def __init__(self, ledger):
        self.cx = ledger.connection()
        self.cx.execute("BEGIN")
        self.size = _meta(self.cx)["offset"]
        self.pos = 0
        self.cursor = None
        self.block = b""

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        pos = (0, self.pos, self.size)[whence] + offset
        if pos < 0:
            raise ValueError("negative position")
        if pos != self.pos:
            self.cursor = None
            self.block = b""
            self.pos = pos
        return pos

    def readinto(self, buffer):
        n = 0
        while n < len(buffer) and self.pos < self.size:
            if not self.block:
                if self.cursor is None:
                    self.cursor = self.cx.execute(
                        "SELECT id,raw FROM events WHERE id>? ORDER BY id", (self.pos,))
                item = self.cursor.fetchone()
                if not item:
                    raise OSError("missing ledger event")
                end, raw = item
                self.block = memoryview(raw)[-(end-self.pos):]
                if not self.block:
                    raise OSError("invalid ledger offset")
            count = min(len(self.block), len(buffer)-n)
            buffer[n:n+count] = self.block[:count]
            self.block = self.block[count:]
            self.pos += count
            n += count
        return n

    def close(self):
        if hasattr(self, "cx"):
            self.cx.close()
        super().close()


def _hybrid_entry(cx, request_id):
    # Restore validates the exact v1 schema. Use the existing extra primary key
    # for indexed lookup even after prune has folded away individual events.
    # Never mistake a hash collision (or unrelated extra row) for a replay.
    key = hashlib.sha256(request_id.encode()).digest()[:8]
    idx = -1 - (int.from_bytes(key, "big") >> 1)
    item = cx.execute("SELECT name,data FROM extra WHERE id=?", (idx,)).fetchone()
    if item is None:
        return idx, None, None
    name, raw = item
    if name in ("hybrid_intent", "hybrid_unresolved", "hybrid_settled"):
        data = json.loads(raw)
        if data["request_id"] == request_id:
            return idx, name, data
    raise sqlite3.IntegrityError("hybrid settlement ID collision")


def _hybrid_replay(data, digest):
    return "already_committed" if data["digest"] == digest else "conflict"


class Ledger:
    primary = True

    def __init__(self, directory, realm_for, accounts=None):
        self.directory = os.path.abspath(directory)
        self.path = os.path.join(self.directory, "usage.jsonl")
        self.file = os.path.join(self.directory, NAME)
        self.realm_for = realm_for
        self.accounts_dir = os.path.abspath(accounts) if accounts else None
        self.media_dir = None
        self.anchor = None
        self._append_gate = threading.Condition()
        self._writers = []
        self._flushing = False
        self.write_batches = self.write_rows = 0
        self._hybrid_lock = threading.Lock()
        self._admission_fault = None
        self._hybrid_writer = None
        self._hybrid_owner = None
        self._hybrid_identity = self._file_identity()
        with closing(self.connection()) as cx:
            if cx.execute("PRAGMA application_id").fetchone()[0] != APP:
                raise ValueError("invalid ledger")
            if cx.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ValueError("unsupported ledger schema")
            _meta(cx)
            cx.execute("PRAGMA journal_mode=WAL")

    def bind_media(self, directory):
        self.media_dir = os.path.abspath(directory)
        with self.connect(True) as cx:
            state = _meta(cx)
            if state.get("media_imported"):
                return
            for name in MEDIA:
                path = Path(directory) / name
                if path.is_file() and not path.is_symlink():
                    cx.execute("INSERT INTO extra(name,data,stamp) VALUES(?,?,?)",
                               (name, path.read_bytes(), time.time_ns()))
            state["media_imported"] = True
            _save(cx, state)

    def connection(self, *, check_same_thread=True):
        with _connections.track("open"):
            cx = sqlite3.connect(Path(self.file).as_uri()+"?mode=rw", uri=True, timeout=10,
                                 check_same_thread=check_same_thread, factory=_LedgerConnection)
        try:
            cx.execute("PRAGMA trusted_schema=OFF")
            return cx
        except BaseException:
            cx.close()
            raise

    @contextmanager
    def connect(self, write=False):
        with closing(self.connection()) as cx, cx:
            cx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield cx

    @staticmethod
    def _append(cx, row, raw):
        state = _meta(cx)
        _insert(cx, state, row, raw)
        _save(cx, state)

    def append(self, raw):
        row = json.loads(raw)
        # Cooperative group commit. No background queue survives a return.
        # The first caller writes immediately. Contending calls share the next
        # transaction, with backpressure instead of dropping usage on overload.
        ticket = [row, raw, False, None]
        gate = self._append_gate
        with gate:
            gate.wait_for(lambda: len(self._writers) < 128)
            self._writers.append(ticket)
            try:
                gate.wait_for(lambda: ticket[2] or
                              (not self._flushing and self._writers[0] is ticket))
            except BaseException:
                # An abandoned head cannot lead the next batch. Remove by
                # identity: identical usage rows are independent submissions.
                # A ticket already taken by a writer belongs to its transaction.
                for index, pending in enumerate(self._writers):
                    if pending is ticket:
                        del self._writers[index]
                        gate.notify_all()
                        break
                raise
            if not ticket[2]:
                self._flushing = True
                batch = self._writers[:32]
                del self._writers[:len(batch)]
            else:
                batch = None
        if batch:
            failure = None
            try:
                with self.connect(True) as cx:
                    for item in batch:
                        if len(batch) == 1:
                            self._append(cx, item[0], item[1])
                            continue
                        cx.execute("SAVEPOINT usage_row")
                        try:
                            self._append(cx, item[0], item[1])
                        except Exception as exc:
                            cx.execute("ROLLBACK TO usage_row")
                            item[3] = exc
                        cx.execute("RELEASE usage_row")
            except BaseException as exc:
                # A commit error must reach every waiter. Never blindly replay.
                failure = exc
            finally:
                with gate:
                    for item in batch:
                        item[2] = True
                        if failure is not None:
                            item[3] = failure
                    self.write_batches += 1
                    self.write_rows += sum(item[3] is None for item in batch)
                    self._flushing = False
                    gate.notify_all()
        if ticket[3] is not None:
            raise ticket[3]
        return len(raw)

    def _file_identity(self):
        info = os.stat(self.file)
        return info.st_dev, info.st_ino

    def _drop_hybrid_writer(self):
        # Caller holds _hybrid_lock. Never retain a failed transaction.
        cx, self._hybrid_writer = self._hybrid_writer, None
        if cx is not None:
            cx.close()

    def hybrid_current(self, owner):
        return self._hybrid_owner is owner and self._hybrid_identity is not None

    def hybrid_close(self, owner=None):
        """Fence the retiring supervisor and quarantine its orphaned intents.

        A later recovery may already own this same Ledger. Plain storage
        shutdown (no owner) only closes handles, preserving recovery data.
        """
        with self._hybrid_lock:
            if owner is not None and owner is not self._hybrid_owner:
                return 0
            identity = self._hybrid_identity
            self._hybrid_identity = None
            self._drop_hybrid_writer()
            if owner is None or identity is None:
                return 0
            if self._file_identity() != identity:
                raise sqlite3.OperationalError("ledger replaced during shutdown")
            with self.connect(True) as cx:
                # Quarantine in one transaction, including intents which no
                # longer have a live lease after a failed cancellation.
                count = self._quarantine(cx, only_epoch=owner.epoch)
                if self._file_identity() != identity:
                    raise sqlite3.OperationalError("ledger replaced during shutdown")
            self._hybrid_owner = None
            return count

    @contextmanager
    def _hybrid_write(self, *, admission=False):
        # SQLite serializes writers anyway. Hold the mutex through COMMIT or
        # ROLLBACK, including when a different request thread owns the handle.
        if not self._hybrid_lock.acquire(timeout=10):
            raise sqlite3.OperationalError("hybrid writer locked")
        alert = None
        try:
            identity = self._hybrid_identity
            if identity is None or self._file_identity() != identity:
                raise sqlite3.OperationalError("ledger closed or replaced; recovery required")
            if self._hybrid_writer is None:
                self._hybrid_writer = self.connection(check_same_thread=False)
            with self._hybrid_writer as cx:
                cx.execute("BEGIN IMMEDIATE")
                yield cx
                # Also catch a swap while waiting for SQLite's writer lock.
                if self._file_identity() != identity:
                    raise sqlite3.OperationalError("ledger replaced during settlement")
        except BaseException as exc:
            self._drop_hybrid_writer()
            # Admission converts storage failures to a generic 503. Report
            # each fault once, with no SQL, path, request ID or payload.
            if admission and isinstance(exc, (sqlite3.Error, OSError)):
                reason = getattr(exc, "sqlite_errorname", None) or type(exc).__name__
                if self._admission_fault != reason:
                    alert = self._admission_fault = reason
            raise
        else:
            if admission:
                self._admission_fault = None
        finally:
            self._hybrid_lock.release()
            if alert:
                # Older OpenWrt installations may lack the split stdlib package.
                # Reporting a failure must never hide the SQLite exception.
                try:
                    import logging
                except ImportError:
                    try:
                        print("Hybrid ledger admission failed (%s)" % alert, file=sys.stderr)
                    except (OSError, ValueError):
                        pass
                else:
                    logging.getLogger(__name__).error("Hybrid ledger admission failed (%s)", alert)

    def hybrid_begin(self, request_id, epoch):
        with self._hybrid_write(admission=True) as cx:
            idx, name, _ = _hybrid_entry(cx, request_id)
            if name is not None:
                return False
            active = cx.execute("SELECT data FROM extra WHERE name='hybrid_epoch'").fetchone()
            if active and json.loads(active[0]) != epoch:
                return False
            now = time.time_ns()
            data = dict(request_id=request_id, epoch=epoch, ts_ms=now // 1_000_000)
            _write_one(cx, "INSERT INTO extra(id,name,data,stamp) VALUES(?,'hybrid_intent',?,?)",
                       (idx, json.dumps(data).encode(), now))
        return True

    def hybrid_check(self, request_id, digest):
        with self.connect() as cx:
            _, name, data = _hybrid_entry(cx, request_id)
            if name == "hybrid_settled":
                return _hybrid_replay(data, digest)
            return None

    def hybrid_commit(self, request_id, epoch, digest, row):
        # Recheck under the writer lock even if the caller already checked.
        with self._hybrid_write() as cx:
            idx, name, data = _hybrid_entry(cx, request_id)
            if name == "hybrid_settled":
                return _hybrid_replay(data, digest)
            if name != "hybrid_intent" or data["epoch"] != epoch:
                return "conflict"
            # Unknown work belongs in hybrid_unresolved, never in events.
            # The legacy insert path treats a missing outcome as completed
            # and uses the error flag to exclude failures from account_totals.
            outcome = row.get("outcome")
            if outcome not in ("completed", "failed", "client_aborted", "upstream_aborted"):
                return "conflict"
            event = dict(row, request_id=request_id, gateway_event_id=request_id + ":0")
            if outcome == "completed":
                status = row.get("status", 200)
                if row.get("error") or type(status) is not int or not 200 <= status < 300:
                    return "conflict"
            else:
                event["error"] = True
            raw = (json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n").encode()
            self._append(cx, event, raw)
            data["digest"] = digest
            _write_one(cx, "UPDATE extra SET name='hybrid_settled',data=?,stamp=? WHERE id=?",
                       (json.dumps(data).encode(), time.time_ns(), idx))
        return "committed"

    def hybrid_unresolved(self, request_id, epoch):
        with self._hybrid_write() as cx:
            idx, name, data = _hybrid_entry(cx, request_id)
            if name == "hybrid_intent" and data["epoch"] == epoch:
                _write_one(cx, "UPDATE extra SET name='hybrid_unresolved',stamp=? WHERE id=?",
                           (time.time_ns(), idx))

    @staticmethod
    def _quarantine(cx, *, only_epoch=None, keep_epoch=None):
        now = time.time_ns()
        intents = cx.execute("SELECT id,data FROM extra WHERE name='hybrid_intent'").fetchall()
        count = 0
        for idx, data in intents:
            epoch = json.loads(data)["epoch"]
            if epoch == keep_epoch or (only_epoch is not None and epoch != only_epoch):
                continue
            _write_one(cx, "UPDATE extra SET name='hybrid_unresolved',stamp=? WHERE id=?",
                       (now, idx))
            count += 1
        return count

    def hybrid_recover(self, epoch, *, restart=False):
        """Return a per-controller ownership token. A fresh Native has no live leases."""
        with self._hybrid_lock:
            self._hybrid_identity = None
            self._drop_hybrid_writer()
            identity = self._file_identity()
            with self.connect(True) as cx:
                now = time.time_ns()
                cx.execute("DELETE FROM extra WHERE name='hybrid_epoch'")
                _write_one(cx, "INSERT INTO extra(name,data,stamp) VALUES('hybrid_epoch',?,?)",
                           (json.dumps(epoch).encode(), now))
                self._quarantine(cx, keep_epoch=None if restart else epoch)
                if self._file_identity() != identity:
                    raise sqlite3.OperationalError("ledger replaced during recovery")
            self._hybrid_identity = identity
            self._hybrid_owner = _HybridOwner(epoch)
            return self._hybrid_owner

    def go_usage_review_count(self):
        # Holds for missing usage are distinct from unsettled intents.
        with self.connect() as cx:
            return cx.execute("SELECT count(*) FROM extra WHERE name='go_usage_review'").fetchone()[0]

    def clear_hybrid_unresolved(self):
        if self._hybrid_identity is not None:
            with self._hybrid_write() as cx:
                cur = cx.execute("DELETE FROM extra WHERE name='hybrid_unresolved'")
                return int(cur.rowcount or 0)
        with self._hybrid_lock:
            self._drop_hybrid_writer()
            with self.connect(True) as cx:
                cur = cx.execute("DELETE FROM extra WHERE name='hybrid_unresolved'")
                return int(cur.rowcount or 0)

    def hybrid_counts(self):
        with self.connect() as cx:
            counts = dict(cx.execute("SELECT name,count(*) FROM extra WHERE name IN "
                                     "('hybrid_intent','hybrid_unresolved') GROUP BY name"))
        return dict(pending=counts.get("hybrid_intent", 0), unresolved=counts.get("hybrid_unresolved", 0))

    def key(self):
        with self.connect() as cx:
            state = _meta(cx)
            return state["offset"], APP, state["generation"]

    def pruned_stamp(self):
        with self.connect() as cx:
            state = _meta(cx)
            return (APP, state["generation"], state["archived"], 0, 0) if state["archived"] else None

    def archived(self):
        with self.connect() as cx:
            for raw, in cx.execute("SELECT raw FROM events WHERE id<0 ORDER BY id"):
                yield json.loads(raw)

    def open(self, mode, encoding):
        binary = io.BufferedReader(Reader(self), buffer_size=65536)
        return binary if mode == "rb" else io.TextIOWrapper(binary, encoding=encoding or "utf8")

    def cache_key(self):
        return self.key()

    def read(self, query, *args):
        with self.connect() as cx:
            state = _meta(cx)
            if state["legacy"]:
                cx.create_function("legacy_realm", 2, lambda a, m: self.realm_for(
                    {"account": a, "model": m}))
            return query(cx, state, *args)

    def status(self):
        with self.connect() as cx:
            state = _meta(cx)
        return dict(state="ready", primary=True, conversion=state.get("conversion"), rows=state["rows"], skipped=0,
                    last_sync=os.stat(self.file).st_mtime, db_bytes=self.disk()["total_bytes"])

    def disk(self):
        size = os.path.getsize(self.file)
        try:
            size += os.path.getsize(self.file+"-wal")
        except FileNotFoundError:
            pass
        return dict(active_bytes=size, segments_bytes=0, pruned_bytes=0, total_bytes=size)

    def keep_open(self):
        # Avoid checkpointing and reopening WAL files after every short request.
        if self.anchor is None:
            self.anchor = self.connection()

    def close(self):
        self.hybrid_close()
        if self.anchor is not None:
            self.anchor.close()
            self.anchor = None

    def prune(self, keep_days, keep_rows, now, aggregator):
        before = self.disk()["total_bytes"]
        cutoff = (time.time() if now is None else now) - keep_days * 86400
        with self.connect(True) as cx:
            state = _meta(cx)
            conditions, params = [], []
            if keep_days:
                conditions.append("at<?")
                params.append(cutoff)
            if keep_rows:
                # Apply the row cap to survivors. An absent cutoff must not
                # turn NOT (expired OR NULL) into NULL for every fresh row.
                query = "SELECT id FROM events WHERE id>0"
                if keep_days:
                    query += " AND at>=?"
                boundary = cx.execute(query + " ORDER BY id DESC LIMIT 1 OFFSET ?",
                                      (*params, keep_rows-1)).fetchone()
                if boundary:
                    conditions.append("id<?")
                    params.append(boundary[0])
            where = " OR ".join(conditions) or "0"
            for raw, in cx.execute("SELECT raw FROM events WHERE id<0 ORDER BY id"):
                aggregator.add(json.loads(raw))
            dropped = 0
            for raw, in cx.execute("SELECT raw FROM events WHERE id>0 AND ("+where+")", params):
                aggregator.add(json.loads(raw))
                dropped += 1
            if dropped:
                original = state
                cx.execute("CREATE TEMP TABLE kept AS SELECT id,raw FROM events WHERE id>0 AND NOT ("+where+")", params)
                cx.execute("DELETE FROM events")
                cx.execute("DELETE FROM account_totals")
                state = _blank()
                for row in aggregator.rows():
                    _insert(cx, state, row, json.dumps(row).encode(), True)
                for raw, in cx.execute("SELECT raw FROM kept ORDER BY id"):
                    _insert(cx, state, json.loads(raw), raw)
                if (state["rows"] + dropped != original["rows"]
                        or state["requests"] != original["requests"]
                        or state["tokens"] != original["tokens"]
                        or not math.isclose(state["credit"], original["credit"],
                                            rel_tol=1e-12, abs_tol=1e-7)):
                    raise ValueError("prune reconciliation failed")
                _save(cx, state)
                _verify(cx)
        after = self.disk()["total_bytes"]
        return dict(ok=True, skipped=not conditions, pruned_rows=dropped, kept_rows=state["rows"],
                    before_bytes=before, after_bytes=after, freed_bytes=max(0,before-after))
