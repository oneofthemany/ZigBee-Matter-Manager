"""
Every DuckDB store main.py stops on SIGTERM must leave its file closed, so a
stop that times out into SIGKILL has no WAL to replay (telemetry_database.md
"Crash-safe indexes"). The probe opens each store in a fresh interpreter on a
temp data dir, writes, runs the shutdown path in main.py's order, then kills
itself with SIGKILL.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

from harness import REPO, Checker

_STORES = {
    "telemetry": "telemetry.duckdb", "octopus": "octopus.duckdb",
    "system_metrics": "system_metrics.duckdb", "logbook": "logbook.duckdb",
    "journeys": "journeys.duckdb", "geocode": "geocode.duckdb",
    "fuel": "fuel_prices.duckdb", "messages": "messages.duckdb",
    "zigbee_cache": "zigbee_cache.duckdb",
}
# Logbook's start() prunes with a CHECKPOINT and its row is only queued, so it
# has no WAL until stop() flushes; the rest must show one to make the close count.
_NO_WAL_BEFORE = {"logbook"}

# Runs with cwd = the temp dir, so every store's ./data path lands there.
_PROBE = r"""
import asyncio, datetime, json, os, signal, time
from pathlib import Path

D = 'data/'

def wal(name):
    return os.path.exists(D + name + '.wal')

async def main():
    from modules import telemetry_db as tdb, zigbee_cache as zc
    from modules.logbook import Logbook
    from modules.journeys import JourneyManager
    from modules.geocode import Geocoder
    from modules.fuel.history import FuelHistoryManager
    from modules.messages_store import MessageStore

    tdb.write_device_state('aa:bb', 'temperature', 21.5)
    tdb.write_system_metrics({'cpu_percent': 1.0})
    tdb.write_octopus_telemetry([{'ts': datetime.datetime(2026, 1, 1), 'demand_w': 100.0}])
    lb = Logbook(db_path=Path(D + 'logbook.duckdb'))
    await lb.start()
    lb.record_log({'level': 'INFO', 'category': 'probe', 'message': 'queued, not flushed'})
    jm = JourneyManager(db_path=Path(D + 'journeys.duckdb'))
    await jm.start()
    await jm.record_fix('u1', 't1', 51.5, -0.1, time.time())
    geo = Geocoder(db_path=Path(D + 'geocode.duckdb'))
    geo.config_path = None
    await geo.start()
    await geo._run(lambda: geo._con.execute('CREATE TABLE probe AS SELECT 1 AS x'))
    fuel = FuelHistoryManager(db_path=Path(D + 'fuel_prices.duckdb'))
    await fuel.record_stations([{'site_id': 's1', 'prices': {'E10': 1.5}}])
    ms = MessageStore(db_path=Path(D + 'messages.duckdb'))
    await ms.send('alice', 'bob', 'hi')
    zc.record_value('aa:bb', 1, 6, 0, True)

    out = {'wal_before': {n: wal(f) for n, f in FILES.items()}}

    # main.py's order: telemetry, logbook, journeys, geocode, fuel, messages, zigbee_cache.
    await asyncio.to_thread(tdb.close)
    await lb.stop()
    await jm.stop()
    await geo.stop()
    await fuel.stop()
    await ms.stop()
    await zc.close()

    out['open'] = {
        'telemetry': tdb._db is not None, 'octopus': tdb._octopus_db is not None,
        'system_metrics': tdb._system_db is not None, 'logbook': lb._con is not None,
        'journeys': jm._con is not None, 'geocode': geo._con is not None,
        'fuel': fuel._con is not None, 'messages': ms._con is not None,
        'zigbee_cache': zc._db is not None,
    }
    out['wal_after'] = {n: wal(f) for n, f in FILES.items()}

    # zigbee_service still runs after telemetry closes; its writes must not reopen the file.
    late = {}
    for name, write in (('telemetry', lambda: tdb.write_device_state('aa:bb', 'temperature', 22.0)),
                        ('system_metrics', lambda: tdb.write_system_metrics({'cpu_percent': 2.0})),
                        ('octopus', lambda: tdb.write_octopus_telemetry(
                            [{'ts': datetime.datetime(2026, 1, 2), 'demand_w': 1.0}]))):
        try:
            write()
            late[name] = 'written'
        except RuntimeError:
            late[name] = 'refused'
    out['late'] = late
    out['reopened'] = [n for n, c in (('telemetry', tdb._db), ('octopus', tdb._octopus_db),
                                      ('system_metrics', tdb._system_db)) if c is not None]
    out['wal_after_late'] = {n: wal(FILES[n]) for n in late}
    return out

print(json.dumps(asyncio.run(main())), flush=True)
os.kill(os.getpid(), signal.SIGKILL)
"""

# Row counts after the kill prove each write made before close reached the file.
_COUNTS = {
    "telemetry": "SELECT count(*) FROM device_states",
    "octopus": "SELECT count(*) FROM octopus_telemetry",
    "system_metrics": "SELECT count(*) FROM system_metrics",
    "logbook": "SELECT count(*) FROM events",
    "journeys": "SELECT count(*) FROM trips",
    "geocode": "SELECT count(*) FROM probe",
    "fuel": "SELECT count(*) FROM price_history",
    "messages": "SELECT count(*) FROM messages",
    "zigbee_cache": "SELECT count(*) FROM attribute_history",
}


def run() -> Checker:
    c = Checker("store_close")
    tmp = tempfile.mkdtemp(prefix="zmm_close_")
    try:
        probe = f"FILES = {_STORES!r}\n" + _PROBE
        out = subprocess.run([sys.executable, "-c", probe], cwd=tmp, capture_output=True,
                             text=True, timeout=180,
                             env={**os.environ, "PYTHONPATH": str(REPO),
                                  "ZMM_TELEMETRY_BACKEND": "python"})
        try:
            got = json.loads(out.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError):
            c.check("the shutdown probe ran", False, out.stderr[-1200:])
            return c

        c.section("each store wrote through its WAL before shutdown")
        for name in _STORES:
            if name not in _NO_WAL_BEFORE:
                c.check(f"{name} had a WAL to close", got["wal_before"][name], got["wal_before"])

        c.section("shutdown closes every connection and leaves no WAL")
        for name in _STORES:
            c.check(f"{name} connection closed", got["open"][name] is False, got["open"])
            c.check(f"{name} left no .wal", got["wal_after"][name] is False, got["wal_after"])

        c.section("late writes do not reopen the closed telemetry files")
        for name, how in got["late"].items():
            c.check(f"late {name} write refused", how == "refused", got["late"])
        c.check("no telemetry file reopened", got["reopened"] == [], got["reopened"])
        c.check("still no .wal after the late writes", not any(got["wal_after_late"].values()),
                got["wal_after_late"])

        c.section("after SIGKILL every file holds what was written before close")
        import duckdb
        for name, sql in _COUNTS.items():
            path = os.path.join(tmp, "data", _STORES[name])
            c.check(f"{name} left no .wal after the kill", not os.path.exists(path + ".wal"))
            con = duckdb.connect(path, read_only=True)
            try:
                n = con.execute(sql).fetchone()[0]
            finally:
                con.close()
            c.check(f"{name} kept its row", n >= 1, n)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return c


if __name__ == "__main__":
    result = run()
    print(f"\n{result.passed} passed, {len(result.failures)} failed")
    sys.exit(1 if result.failures else 0)
