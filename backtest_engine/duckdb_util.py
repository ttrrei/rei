"""Read-only DuckDB connection helper and Windows msvcrt file lock for Layer 2."""

from __future__ import annotations

import errno
import math
import msvcrt
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import duckdb

DEFAULT_MEMORY_LIMIT = "24GB"
DEFAULT_THREADS = 4
_LOCK_POLL_INTERVAL_S = 0.02
_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK})


def _reject_nul(value: str, label: str) -> str:
    if "\x00" in value:
        raise ValueError(f"{label} must not contain NUL byte")
    return value


def _quote_ident(name: str) -> str:
    """Safely double-quote a DuckDB SQL identifier."""
    _reject_nul(name, "SQL identifier")
    return '"' + name.replace('"', '""') + '"'


def _quote_literal(value: str) -> str:
    """Safely single-quote a DuckDB SQL string literal."""
    _reject_nul(value, "SQL literal")
    return "'" + value.replace("'", "''") + "'"


def _reject_symlink_or_junction(path: Path, label: str) -> None:
    """Reject symlinks and NTFS junctions on path or any existing ancestor directory."""
    abs_path = Path(os.path.abspath(str(path)))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise ValueError(f"{label} must not be or traverse a symlink")
        if candidate.is_junction():
            raise ValueError(f"{label} must not be or traverse an NTFS junction")


@contextmanager
def open_duckdb(
    database: str | Path,
    *,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
    temp_directory: Path | str | None = None,
) -> Iterator[duckdb.DuckDBPyConnection]:
    """Open a read-only DuckDB connection locked to UTC with explicit resource bounds."""
    if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1:
        raise ValueError(f"threads must be a positive int, got {threads!r}")
    _reject_nul(memory_limit, "memory_limit")

    db_target = str(database)
    _reject_nul(db_target, "database")
    if db_target.strip().lower() == ":memory:":
        raise ValueError("in-memory DuckDB connections are not allowed in backtest_engine")

    db_path = Path(os.path.abspath(db_target))
    _reject_symlink_or_junction(db_path, "database path")
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        con.execute("SET TimeZone = 'UTC'")
        con.execute("SET parquet_metadata_cache = true")
        con.execute(f"SET memory_limit = {_quote_literal(memory_limit)}")
        con.execute(f"SET threads = {threads}")
        if temp_directory is not None:
            raw_tmp_dir = Path(temp_directory)
            _reject_symlink_or_junction(raw_tmp_dir, "temp_directory")
            tmp_dir = raw_tmp_dir.resolve()
            tmp_dir.mkdir(parents=True, exist_ok=True)
            con.execute(f"SET temp_directory = {_quote_literal(tmp_dir.as_posix())}")
        yield con
    finally:
        con.close()


@contextmanager
def file_lock(
    lock_path: Path | str,
    *,
    non_blocking: bool = False,
    timeout_s: float = 30.0,
) -> Iterator[None]:
    """Acquire an exclusive OS byte-range lock on byte 0 via Windows msvcrt.locking."""
    path = Path(lock_path)
    _reject_symlink_or_junction(path, "lock path")
    path.parent.mkdir(parents=True, exist_ok=True)

    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or timeout_s < 0
    ):
        raise ValueError(f"timeout_s must be a finite non-negative number, got {timeout_s!r}")

    deadline = time.monotonic() + float(timeout_s)
    fh = path.open("a+b")
    locked = False
    try:
        while True:
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError as exc:
                if exc.errno not in _LOCK_CONTENTION_ERRNOS:
                    raise
                if non_blocking:
                    raise TimeoutError(f"could not acquire lock on {path.name} (non-blocking)") from None
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out acquiring lock on {path.name} after {timeout_s}s") from None
                time.sleep(_LOCK_POLL_INTERVAL_S)
        yield
    finally:
        try:
            if locked:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            fh.close()
