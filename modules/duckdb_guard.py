"""Open a DuckDB file so an unclean exit cannot cost its indexes.

DuckDB 1.4-1.5 drops WAL-replayed rows from ART indexes at the first later checkpoint unless
one runs straight after the replay (duckdb#26106, #26828). Files with indexes or keys open
through connect(); the telemetry family never does, a forced checkpoint there can turn
dormant damage fatal. docs/telemetry_database.md, "Crash-safe indexes".

Call from a worker thread: the replay and checkpoint can take seconds.
"""
import logging
import os
from pathlib import Path
from typing import Dict, Union

import duckdb

logger = logging.getLogger("modules.duckdb_guard")


def connect(path: Union[str, Path]) -> "duckdb.DuckDBPyConnection":
    """duckdb.connect(path), then one CHECKPOINT if a WAL was left to replay.

    A failed checkpoint is logged and the connection returned as it is.
    """
    path = str(path)
    wal = path + ".wal"
    replayed = os.path.exists(wal) and os.path.getsize(wal) > 0
    con = duckdb.connect(path)
    if replayed:
        try:
            con.execute("CHECKPOINT")
            logger.info(f"{os.path.basename(path)}: checkpointed after WAL replay")
        except Exception as e:                          # noqa: BLE001
            logger.error(f"{os.path.basename(path)}: checkpoint after WAL replay failed: {e}")
    return con


def heal_indexes(con, table: str, indexes: Dict[str, str], samples: int = 5) -> bool:
    """Rebuild `indexes` ({name: text column}) on `table` if a lookup through one misses
    rows a scan finds. Repairs a file damaged before connect() guarded it. True if rebuilt.
    """
    for name, col in indexes.items():
        values = con.execute(f"SELECT v FROM (SELECT {col} AS v FROM {table} WHERE {col} IS NOT NULL) "
                             f"USING SAMPLE {int(samples)} ROWS").fetchall()
        for (v,) in values:
            via_index = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", [v]).fetchone()[0]
            # Concatenation hides the column from the index, so this one scans.
            via_scan = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} || '' = ?", [v]).fetchone()[0]
            if via_index != via_scan:
                logger.warning(f"{table}.{name} misses rows ({via_index} of {via_scan} for one key); "
                               f"rebuilding {', '.join(indexes)}")
                for n, c in indexes.items():
                    con.execute(f"DROP INDEX IF EXISTS {n}")
                    con.execute(f"CREATE INDEX {n} ON {table} ({c})")
                con.execute("CHECKPOINT")
                return True
    return False
