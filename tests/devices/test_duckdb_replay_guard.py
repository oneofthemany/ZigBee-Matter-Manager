"""
A killed writer must not cost a DuckDB file its indexes.

DuckDB 1.4-1.5 replays the WAL after a kill, then the next checkpoint writes the
ART indexes without the replayed rows; a later DELETE of them is FATAL and
invalidates the file (duckdb#26106). modules/duckdb_guard checkpoints straight
after the replay, heal_indexes repairs a file damaged before that, and
zigbee_cache drops its history indexes. Writers are real processes killed with
SIGKILL; each probe runs in a fresh interpreter because zigbee_cache keeps
module state.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile

from harness import REPO, Checker

_ENV = {**os.environ, "PYTHONPATH": str(REPO)}

# argv: path, then the DDL run before the checkpoint, then the inserts left only in the WAL.
_WRITER = """
import sys, time, duckdb
con = duckdb.connect(sys.argv[1])
for stmt in sys.argv[2].split(';'):
    if stmt.strip():
        con.execute(stmt)
con.execute('CHECKPOINT')
for stmt in sys.argv[3].split(';'):
    if stmt.strip():
        con.execute(stmt)
print('ready', flush=True)
time.sleep(60)
"""

_PLAIN_REOPEN = "import sys, duckdb; duckdb.connect(sys.argv[1]).close()"
_GUARDED_REOPEN = "import sys; from modules.duckdb_guard import connect; connect(sys.argv[1]).close()"

_KEYED = ("CREATE TABLE h (ts TIMESTAMP, k VARCHAR); CREATE INDEX h_k ON h (k)",
          "INSERT INTO h SELECT now(), 'k' || (i % 7) FROM range(200) t(i)")


def _killed_writer(path: str, ddl: str, wal_rows: str) -> None:
    p = subprocess.Popen([sys.executable, "-c", _WRITER, path, ddl, wal_rows],
                         stdout=subprocess.PIPE, text=True, env=_ENV)
    assert p.stdout.readline().strip() == "ready"
    os.kill(p.pid, signal.SIGKILL)
    p.wait()


def _py(code: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True,
                          timeout=120, env=_ENV)


def _delete_ok(path: str, sql: str) -> bool:
    """Run sql on a throwaway copy: a missing index entry makes the DELETE FATAL."""
    import duckdb
    tmp = tempfile.mkdtemp(prefix="zmm_guard_v_")
    copy = os.path.join(tmp, "c.duckdb")
    shutil.copy(path, copy)
    if os.path.exists(path + ".wal"):
        shutil.copy(path + ".wal", copy + ".wal")
    con = duckdb.connect(copy)
    try:
        con.execute(sql)
        return True
    except Exception:                                   # noqa: BLE001
        return False
    finally:
        con.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _damaged(tmp: str, name: str, ddl: str, wal_rows: str) -> str:
    """A file as the hub's was: killed writer, then a plain reopen and close."""
    path = os.path.join(tmp, name)
    _killed_writer(path, ddl, wal_rows)
    _py(_PLAIN_REOPEN, path)
    return path


class _Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def _guard_checks(c: Checker, tmp: str) -> None:
    c.section("a checkpoint straight after the replay keeps the index whole")
    plain = os.path.join(tmp, "plain.duckdb")
    _killed_writer(plain, *_KEYED)
    _py(_PLAIN_REOPEN, plain)
    c.check("without the guard the replayed rows are lost from the index (the bug is live)",
            not _delete_ok(plain, "DELETE FROM h"))
    guarded = os.path.join(tmp, "guarded.duckdb")
    _killed_writer(guarded, *_KEYED)
    out = _py(_GUARDED_REOPEN, guarded)
    c.check("with the guard every row stays in the index", _delete_ok(guarded, "DELETE FROM h"),
            out.stderr[-300:])

    c.section("the guard checkpoints only after a replay, and never raises")
    from modules import duckdb_guard
    rec = _Records()
    logging.getLogger("modules.duckdb_guard").addHandler(rec)
    try:
        clean = os.path.join(tmp, "clean.duckdb")
        duckdb_guard.connect(clean).close()
        duckdb_guard.connect(clean).close()
        c.check("a cleanly closed file is opened without a checkpoint",
                not any("checkpoint" in m for m in rec.lines), rec.lines)

        class _Con:
            def execute(self, sql):
                raise RuntimeError("disk said no")

        class _Duck:
            @staticmethod
            def connect(path):
                return _Con()

        failing = os.path.join(tmp, "failing.duckdb")
        with open(failing + ".wal", "wb") as f:
            f.write(b"x")
        real, duckdb_guard.duckdb = duckdb_guard.duckdb, _Duck
        try:
            con = duckdb_guard.connect(failing)
            c.check("a failed checkpoint still returns the connection", isinstance(con, _Con))
        except Exception as e:                          # noqa: BLE001
            c.check("a failed checkpoint still returns the connection", False, e)
        finally:
            duckdb_guard.duckdb = real
        c.check("and logs the failure", any("failed: disk said no" in m for m in rec.lines),
                rec.lines)
    finally:
        logging.getLogger("modules.duckdb_guard").removeHandler(rec)


def _heal_checks(c: Checker, tmp: str) -> None:
    c.section("heal_indexes repairs an index damaged before the guard existed")
    import duckdb
    from modules.duckdb_guard import heal_indexes
    path = _damaged(tmp, "heal.duckdb", *_KEYED)
    con = duckdb.connect(path)
    before = con.execute("SELECT COUNT(*) FROM h WHERE k = 'k0'").fetchone()[0]
    c.check("lookups through the damaged index miss rows", before == 0, before)
    c.check("it rebuilds", heal_indexes(con, "h", {"h_k": "k"}) is True)
    after = con.execute("SELECT COUNT(*) FROM h WHERE k = 'k0'").fetchone()[0]
    c.check("lookups find every row again", after == 29, after)
    c.check("a healthy index is left alone", heal_indexes(con, "h", {"h_k": "k"}) is False)
    con.close()
    c.check("and the file deletes cleanly after reopening", _delete_ok(path, "DELETE FROM h"))


_HISTORY_DDL = (
    "CREATE TABLE attribute_history (ts TIMESTAMP NOT NULL DEFAULT now(), ieee VARCHAR NOT NULL, "
    "endpoint_id INTEGER NOT NULL, cluster_id INTEGER NOT NULL, attribute_id INTEGER NOT NULL, "
    "value_text VARCHAR, value_numeric DOUBLE);"
    "CREATE INDEX idx_attr_hist_device_ts ON attribute_history(ieee, ts);"
    "CREATE INDEX idx_attr_hist_lookup ON attribute_history(ieee, endpoint_id, cluster_id, attribute_id, ts)")
_HISTORY_ROWS = (
    "INSERT INTO attribute_history SELECT now() - INTERVAL 40 DAY + i * INTERVAL 1 MINUTE, "
    "'aa:bb', 1, 6, 0, '1', 1 FROM range(24) t(i);"
    "INSERT INTO attribute_history SELECT now() - i * INTERVAL 1 MINUTE, 'aa:bb', 1, 6, 0, '0', 0 "
    "FROM range(10) t(i)")

_CACHE_PROBE = """
import json, sys
import modules.zigbee_cache as zc
zc.DB_PATH = sys.argv[1]
own = {}
real = zc._safe_execute
def spy(sql, *a, **k):
    own.setdefault(k.get('context', ''), zc._cursor.get() is not None)
    return real(sql, *a, **k)
zc._safe_execute = spy
zc.warm()
zc.backfill_answered_facts()
pruned = zc.prune_history(30)
zc.record_value('aa:bb', 1, 6, 0, True)
db = zc._get_db()
print(json.dumps({
    'pruned': pruned,
    'left': db.execute('SELECT COUNT(*) FROM attribute_history').fetchone()[0],
    'indexes': db.execute("SELECT COUNT(*) FROM duckdb_indexes() WHERE table_name = 'attribute_history'").fetchone()[0],
    'history': len(zc.get_attribute_history('aa:bb', 1, 6, 0, 86400 * 60, 100)),
    'own': own,
}))
"""


def _cache_checks(c: Checker, tmp: str) -> None:
    c.section("zigbee_cache recovers a file damaged like the hub's")
    path = _damaged(tmp, "cache.duckdb", _HISTORY_DDL, _HISTORY_ROWS)
    c.check("the prune's DELETE is FATAL on the damaged file (precondition)",
            not _delete_ok(path, "DELETE FROM attribute_history WHERE ts < now() - INTERVAL 30 DAY"))
    out = _py(_CACHE_PROBE, path)
    try:
        got = json.loads(out.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        c.check("the cache probe ran", False, out.stderr[-600:])
        return
    c.check("opening it drops both history indexes", got["indexes"] == 0, got)
    c.check("the prune removes the 24 expired rows", got["pruned"] == 24, got)
    c.check("the database stays usable: recent rows kept, a new one written",
            got["left"] == 11 and got["history"] == 11, got)
    c.check("no statement failed", "FATAL" not in out.stderr and "SQL failed" not in out.stderr,
            out.stderr[-400:])
    c.section("worker-thread entry points use their own cursor")
    for ctx in ("create attribute_history", "backfill answered facts", "count prunable history",
                "prune history"):
        c.check(f"{ctx}: own cursor", got["own"].get(ctx) is True, got["own"])
    c.check("a loop-thread write uses the shared connection",
            got["own"].get("insert attribute_history") is False, got["own"])


# Writes through every path, closes mid worker-thread call, then dies by
# SIGKILL: whatever close() left behind is what a forced stop would replay.
_CLOSE_PROBE = """
import asyncio, json, os, signal, sys, time
import modules.zigbee_cache as zc
zc.DB_PATH = sys.argv[1]

@zc._on_own_cursor
def slow():
    time.sleep(0.3)
    zc._cursor.get().execute('SELECT 1')
    return 'done'

def queued(cur):
    cur.execute(\"INSERT INTO attribute_history (ieee, endpoint_id, cluster_id, attribute_id, value_text) \"
                \"VALUES ('aa:bb', 1, 6, 0, 'queued')\")

async def main():
    zc.warm()
    zc.record_value('aa:bb', 1, 6, 0, True)
    zc.submit(queued)
    worker = asyncio.create_task(asyncio.to_thread(slow))
    await asyncio.sleep(0.05)
    await zc.close()
    out = {'worker': await worker, 'wal': os.path.exists(sys.argv[1] + '.wal')}
    zc.record_value('aa:bb', 1, 6, 0, False)
    zc.submit(queued)
    try:
        zc.warm()
        out['reopened'] = True
    except RuntimeError:
        out['reopened'] = False
    out['wal_after_late_writes'] = os.path.exists(sys.argv[1] + '.wal')
    return out

print(json.dumps(asyncio.run(main())), flush=True)
os.kill(os.getpid(), signal.SIGKILL)
"""


def _close_checks(c: Checker, tmp: str) -> None:
    c.section("zigbee_cache.close leaves nothing for a forced stop to replay")
    path = os.path.join(tmp, "closed.duckdb")
    out = _py(_CLOSE_PROBE, path)
    try:
        got = json.loads(out.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        c.check("the close probe ran", False, out.stderr[-600:])
        return
    c.check("close waits for a running worker-thread call", got["worker"] == "done", got)
    c.check("no WAL is left after close", got["wal"] is False, got)
    c.check("late writes are dropped, not reopening the file",
            got["reopened"] is False and got["wal_after_late_writes"] is False, got)
    c.check("no statement failed", "SQL failed" not in out.stderr and "failed:" not in out.stderr,
            out.stderr[-400:])
    import duckdb
    con = duckdb.connect(path)
    try:
        rows = con.execute("SELECT value_text FROM attribute_history ORDER BY value_text").fetchall()
    finally:
        con.close()
    c.check("after SIGKILL the file holds every write made before close", len(rows) == 2, rows)


def run() -> Checker:
    c = Checker("duckdb_replay_guard")
    tmp = tempfile.mkdtemp(prefix="zmm_guard_")
    try:
        _guard_checks(c, tmp)
        _heal_checks(c, tmp)
        _cache_checks(c, tmp)
        _close_checks(c, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return c


if __name__ == "__main__":
    result = run()
    print(f"\n{result.passed} passed, {len(result.failures)} failed")
    sys.exit(1 if result.failures else 0)
