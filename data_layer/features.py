"""Per-symbol streaming default/custom feature computation and Parquet writers (Windows)."""

from __future__ import annotations

import gc
import importlib.util
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, cast

import duckdb
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from data_layer.aggregate import aggregate
from data_layer.duckdb_util import DEFAULT_MEMORY_LIMIT, DEFAULT_THREADS, _quote_ident, _quote_literal, open_duckdb
from data_layer.talib_registry import all_column_names, compute_entry, iter_entries
from data_layer.validate_raw import BASE_NUMERIC_COLUMNS

PARQUET_COMPRESSION = "snappy"
PARQUET_ROW_GROUP_SIZE = 49152  # inside 32k-64k contract window

_CUSTOM_EXEC_ERRS = (
    ArithmeticError,
    AttributeError,
    IndexError,
    KeyError,
    LookupError,
    NameError,
    NotImplementedError,
    RuntimeError,
    TypeError,
    ValueError,
)


class FeatureError(ValueError):
    """Raised when feature computation, custom output validation, or ASOF alignment fails."""

    def __init__(
        self,
        message: str,
        *,
        stage: str = "features",
        feature_name: str | None = None,
        symbol: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.feature_name = feature_name
        self.symbol = symbol


@dataclass(frozen=True)
class CustomFeatureSpec:
    """Validated custom feature metadata and source path passed from gates.py."""

    name: str
    timeframe: str
    periods: tuple[int, ...]
    depends_on: tuple[str, ...]
    outputs: tuple[str, ...]
    warmup_bars: int
    note: str
    py_path: Path
    md_path: Path


@dataclass(frozen=True)
class DefaultFeaturesResult:
    """Summary of streamed default_5m.parquet and default_1h.parquet outputs."""

    symbols_5m: list[str]
    symbols_1h: list[str]
    rows_5m: int
    rows_1h: int
    cols_5m: int
    cols_1h: int
    default_5m_path: Path
    default_1h_path: Path


@dataclass(frozen=True)
class CustomFeaturesResult:
    """Summary of streamed custom_5m.parquet.tmp and custom_1h.parquet.tmp outputs."""

    symbols_5m: list[str]
    symbols_1h: list[str]
    rows_5m: int
    rows_1h: int
    cols_5m: int
    cols_1h: int
    custom_5m_path: Path
    custom_1h_path: Path


def _reject_symlink_or_junction(path: Path, label: str, *, stage: str = "features") -> None:
    abs_path = Path(os.path.abspath(str(path)))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise FeatureError(f"{label} must not be or traverse a symlink", stage=stage)
        if candidate.is_junction():
            raise FeatureError(f"{label} must not be or traverse an NTFS junction", stage=stage)


def _build_schema(numeric_cols: Sequence[str]) -> pa.Schema:
    return pa.schema(
        [
            pa.field("symbol", pa.string()),
            pa.field("ts", pa.timestamp("us")),
            *(pa.field(col, pa.float64()) for col in numeric_cols),
        ]
    )


def _float64_nullable_array(
    values: np.ndarray,
    *,
    col_name: str,
    symbol: str,
    feature_name: str | None = None,
    stage: str = "features",
) -> pa.Array:
    """Validate float64/non-bool/0-inf and convert NaN (never inf) to SQL NULL."""
    if values.dtype == np.bool_:
        tag = f"custom feature '{feature_name}'" if feature_name else f"column '{col_name}'"
        raise FeatureError(
            f"{tag} returned bool dtype for symbol={symbol}",
            stage=stage,
            feature_name=feature_name,
            symbol=symbol,
        )
    if values.dtype != np.float64:
        tag = f"custom feature '{feature_name}'" if feature_name else f"column '{col_name}'"
        raise FeatureError(
            f"{tag} returned non-float64 dtype {values.dtype} for symbol={symbol}",
            stage=stage,
            feature_name=feature_name,
            symbol=symbol,
        )
    arr = np.ascontiguousarray(values, dtype=np.float64)
    if arr.size > 0 and np.isinf(arr).any():
        tag = f"custom feature '{feature_name}' column '{col_name}'" if feature_name else f"column '{col_name}'"
        raise FeatureError(
            f"{tag} produced inf for symbol={symbol}",
            stage=stage,
            feature_name=feature_name,
            symbol=symbol,
        )
    return pa.array(arr, type=pa.float64(), mask=np.isnan(arr))


def _load_custom_callable(spec: CustomFeatureSpec) -> Callable[[pd.DataFrame], pd.DataFrame]:
    """Load compute(df) from a Gate-1/2-validated custom feature .py file."""
    mod_name = f"_custom_feat_{spec.name}"
    loader = importlib.util.spec_from_file_location(mod_name, spec.py_path)
    if loader is None or loader.loader is None:
        raise FeatureError(
            f"failed to load custom feature '{spec.name}'",
            stage="custom",
            feature_name=spec.name,
        )
    module = importlib.util.module_from_spec(loader)
    try:
        loader.loader.exec_module(module)
    except _CUSTOM_EXEC_ERRS as exc:
        raise FeatureError(
            f"custom feature '{spec.name}' load failed: {type(exc).__name__}",
            stage="custom",
            feature_name=spec.name,
        ) from None
    fn = getattr(module, "compute", None)
    if not callable(fn):
        raise FeatureError(
            f"custom feature '{spec.name}' does not define callable compute(df)",
            stage="custom",
            feature_name=spec.name,
        )
    return cast(Callable[[pd.DataFrame], pd.DataFrame], fn)


def _run_custom_feature(
    spec: CustomFeatureSpec,
    fn: Callable[[pd.DataFrame], pd.DataFrame],
    col_arrays: dict[str, np.ndarray],
    n_rows: int,
    symbol: str,
) -> dict[str, np.ndarray]:
    """Execute one custom feature on its declared depends_on slice and validate output."""
    if n_rows == 0:
        return {out_col: np.array([], dtype=np.float64) for out_col in spec.outputs}
    valid_mask = np.ones(n_rows, dtype=bool)
    for dep in spec.depends_on:
        dep_arr = np.ascontiguousarray(col_arrays[dep], dtype=np.float64)
        valid_mask &= ~np.isnan(dep_arr)
    if not valid_mask.any():
        return {out_col: np.full(n_rows, np.nan, dtype=np.float64) for out_col in spec.outputs}
    start = int(np.flatnonzero(valid_mask)[0])
    m = n_rows - start
    idx = pd.RangeIndex(m)
    inp_data = {dep: np.ascontiguousarray(col_arrays[dep][start:], dtype=np.float64).copy() for dep in spec.depends_on}
    inp_df = pd.DataFrame(inp_data, index=idx)
    try:
        out = fn(inp_df)
    except _CUSTOM_EXEC_ERRS as exc:
        raise FeatureError(
            f"custom feature '{spec.name}' raised {type(exc).__name__} for symbol={symbol}",
            stage="custom",
            feature_name=spec.name,
            symbol=symbol,
        ) from None
    if not isinstance(out, pd.DataFrame):
        raise FeatureError(
            f"custom feature '{spec.name}' must return a DataFrame for symbol={symbol}",
            stage="custom",
            feature_name=spec.name,
            symbol=symbol,
        )
    if list(out.columns) != list(spec.outputs):
        raise FeatureError(
            f"custom feature '{spec.name}' output columns mismatch for symbol={symbol}",
            stage="custom",
            feature_name=spec.name,
            symbol=symbol,
        )
    if len(out) != m or not out.index.equals(idx):
        raise FeatureError(
            f"custom feature '{spec.name}' output index misaligned for symbol={symbol}",
            stage="custom",
            feature_name=spec.name,
            symbol=symbol,
        )
    result: dict[str, np.ndarray] = {}
    for out_col in spec.outputs:
        series = out[out_col]
        if pd.api.types.is_bool_dtype(series.dtype):
            raise FeatureError(
                f"custom feature '{spec.name}' column '{out_col}' returned bool dtype for symbol={symbol}",
                stage="custom",
                feature_name=spec.name,
                symbol=symbol,
            )
        if series.dtype != np.float64:
            raise FeatureError(
                f"custom feature '{spec.name}' column '{out_col}' returned {series.dtype} (expected float64) "
                f"for symbol={symbol}",
                stage="custom",
                feature_name=spec.name,
                symbol=symbol,
            )
        arr = np.ascontiguousarray(series.to_numpy(dtype=np.float64), dtype=np.float64)
        if np.isinf(arr).any():
            raise FeatureError(
                f"custom feature '{spec.name}' column '{out_col}' produced inf for symbol={symbol}",
                stage="custom",
                feature_name=spec.name,
                symbol=symbol,
            )
        full_arr = np.full(n_rows, np.nan, dtype=np.float64)
        full_arr[start:] = arr
        result[out_col] = full_arr
    return result


def _compute_base_and_talib(
    base_table: pa.Table,
    symbol: str,
) -> tuple[pa.Array, pa.Array, dict[str, np.ndarray]]:
    """Extract aligned symbol/ts arrays and compute all registered TA-Lib columns."""
    n = base_table.num_rows
    sym_arr = pa.array([symbol] * n, type=pa.string())
    ts_arr = base_table.column("ts").combine_chunks().cast(pa.timestamp("us"))
    cols: dict[str, np.ndarray] = {}
    for col in BASE_NUMERIC_COLUMNS:
        raw = base_table.column(col).combine_chunks().to_numpy(zero_copy_only=False)
        cols[col] = np.ascontiguousarray(raw, dtype=np.float64)

    ta_inputs = {
        "open": cols["mid_open"],
        "high": cols["mid_high"],
        "low": cols["mid_low"],
        "close": cols["mid_close"],
        "real": cols["mid_close"],
        "volume": cols["volume"],
    }
    for entry in iter_entries():
        out_map = compute_entry(entry, ta_inputs)
        for col_name, arr in out_map.items():
            if arr.dtype != np.float64:
                raise FeatureError(
                    f"column '{col_name}' returned {arr.dtype} for symbol={symbol}",
                    stage="features",
                    symbol=symbol,
                )
            if arr.size > 0 and np.isinf(arr).any():
                raise FeatureError(
                    f"column '{col_name}' produced inf for symbol={symbol}",
                    stage="features",
                    symbol=symbol,
                )
            cols[col_name] = np.ascontiguousarray(arr, dtype=np.float64)
    return sym_arr, ts_arr, cols


def _build_aligned_table(
    sym_arr: pa.Array,
    ts_arr: pa.Array,
    numeric_cols: Sequence[str],
    col_arrays: dict[str, np.ndarray],
    schema: pa.Schema,
    symbol: str,
    custom_owner: dict[str, str] | None = None,
    stage: str = "features",
) -> pa.Table:
    """Build schema-aligned Arrow table with explicit NaN -> SQL NULL masking and metadata=None."""
    n = len(sym_arr)
    if n == 0:
        return pa.Table.from_pylist([], schema=schema)
    owner = custom_owner or {}
    arrays: list[pa.Array] = [sym_arr, ts_arr]
    for col in numeric_cols:
        arrays.append(
            _float64_nullable_array(
                col_arrays[col],
                col_name=col,
                symbol=symbol,
                feature_name=owner.get(col),
                stage=stage,
            )
        )
    return pa.Table.from_arrays(arrays, schema=schema)


def _asof_join_symbol(
    mem_5m: pa.Table,
    mem_1h_feats: pa.Table,
    h1_feat_cols: Sequence[str],
    *,
    memory_limit: str,
    threads: int,
    temp_directory: Path | str | None,
) -> pa.Table:
    """Join one symbol's 5m frame with closed 1h feature columns in memory (ORDER BY m.ts)."""
    if h1_feat_cols:
        select_h = ", ".join(
            f"h.{_quote_ident(col)} AS {_quote_ident(f'{col}_1h')}" for col in h1_feat_cols
        )
        select_clause = f"m.*, {select_h}"
    else:
        select_clause = "m.*"
    sql = (
        f"SELECT {select_clause} "
        "FROM mem_5m m "
        "ASOF LEFT JOIN mem_1h_feats h "
        "ON m.symbol = h.symbol "
        "AND (m.ts + INTERVAL '5 minutes') >= (h.ts + INTERVAL '1 hour') "
        "ORDER BY m.ts"
    )
    try:
        with open_duckdb(memory_limit=memory_limit, threads=threads, temp_directory=temp_directory) as con:
            con.register("mem_5m", mem_5m)
            con.register("mem_1h_feats", mem_1h_feats)
            joined: pa.Table = con.sql(sql).to_arrow_table()
    except duckdb.Error as exc:
        raise FeatureError(f"ASOF LEFT JOIN failed: {exc}", stage="asof") from None
    return joined


def _log_progress(stream: TextIO | None, tag: str, symbol: str, rows_5m: int, rows_1h: int, elapsed: float) -> None:
    if stream is None:
        return
    stream.write(f"[{tag}] symbol={symbol} rows_5m={rows_5m} rows_1h={rows_1h} elapsed={elapsed:.2f}s\n")
    stream.flush()


def build_default_features(
    raw_files: Sequence[Path | str],
    symbols: Sequence[str],
    *,
    wide_parquet_dir: Path | str,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
    temp_directory: Path | str | None = None,
    progress_stream: TextIO | None = None,
) -> DefaultFeaturesResult:
    """Stream per-symbol default 1h/5m TA-Lib features directly to default_*.parquet (no .tmp double copy)."""
    out_dir = Path(wide_parquet_dir)
    _reject_symlink_or_junction(out_dir, "wide_parquet_dir")
    out_dir.mkdir(parents=True, exist_ok=True)
    default_5m_path = out_dir / "default_5m.parquet"
    default_1h_path = out_dir / "default_1h.parquet"
    for p in (default_5m_path, default_1h_path):
        _reject_symlink_or_junction(p, p.name)

    talib_cols = all_column_names()
    h1_numeric_cols = [*BASE_NUMERIC_COLUMNS, *talib_cols]
    m5_base_talib_cols = [*BASE_NUMERIC_COLUMNS, *talib_cols]
    h1_suffix_cols = [f"{col}_1h" for col in talib_cols]
    m5_numeric_cols = [*m5_base_talib_cols, *h1_suffix_cols]

    schema_1h = _build_schema(h1_numeric_cols)
    schema_5m = _build_schema(m5_numeric_cols)
    schema_5m_base_talib = _build_schema(m5_base_talib_cols)
    schema_1h_feats = _build_schema(talib_cols)

    symbols_5m: list[str] = []
    symbols_1h: list[str] = []
    total_rows_5m = 0
    total_rows_1h = 0

    writer_1h: pq.ParquetWriter | None = None
    writer_5m: pq.ParquetWriter | None = None
    try:
        writer_1h = pq.ParquetWriter(default_1h_path, schema_1h, compression=PARQUET_COMPRESSION)
        writer_5m = pq.ParquetWriter(default_5m_path, schema_5m, compression=PARQUET_COMPRESSION)
        for sym in sorted(symbols):
            t0 = time.monotonic()
            base_1h = aggregate(
                raw_files,
                "1h",
                symbol=sym,
                memory_limit=memory_limit,
                threads=threads,
                temp_directory=temp_directory,
            )
            sym_1h, ts_1h, cols_1h = _compute_base_and_talib(base_1h, sym)
            n_1h = len(sym_1h)
            del base_1h

            table_1h = _build_aligned_table(sym_1h, ts_1h, h1_numeric_cols, cols_1h, schema_1h, sym)
            if table_1h.num_rows > 0:
                writer_1h.write_table(table_1h, row_group_size=PARQUET_ROW_GROUP_SIZE)
                symbols_1h.append(sym)
                total_rows_1h += table_1h.num_rows
            del table_1h

            mem_1h_feats = _build_aligned_table(sym_1h, ts_1h, talib_cols, cols_1h, schema_1h_feats, sym)
            del sym_1h, ts_1h, cols_1h

            base_5m = aggregate(
                raw_files,
                "5m",
                symbol=sym,
                memory_limit=memory_limit,
                threads=threads,
                temp_directory=temp_directory,
            )
            sym_5m, ts_5m, cols_5m = _compute_base_and_talib(base_5m, sym)
            n_5m = len(sym_5m)
            del base_5m

            mem_5m = _build_aligned_table(sym_5m, ts_5m, m5_base_talib_cols, cols_5m, schema_5m_base_talib, sym)
            del cols_5m

            joined = _asof_join_symbol(
                mem_5m,
                mem_1h_feats,
                talib_cols,
                memory_limit=memory_limit,
                threads=threads,
                temp_directory=temp_directory,
            )
            del mem_5m, mem_1h_feats

            joined_sym = joined.column("symbol").combine_chunks().cast(pa.string())
            joined_ts = joined.column("ts").combine_chunks().cast(pa.timestamp("us"))
            joined_cols: dict[str, np.ndarray] = {}
            for col in m5_numeric_cols:
                arr = joined.column(col).combine_chunks().to_numpy(zero_copy_only=False)
                joined_cols[col] = np.ascontiguousarray(arr, dtype=np.float64)
            del joined

            table_5m = _build_aligned_table(
                joined_sym,
                joined_ts,
                m5_numeric_cols,
                joined_cols,
                schema_5m,
                sym,
                stage="asof",
            )
            if table_5m.num_rows > 0:
                writer_5m.write_table(table_5m, row_group_size=PARQUET_ROW_GROUP_SIZE)
                symbols_5m.append(sym)
                total_rows_5m += table_5m.num_rows

            del joined_sym, joined_ts, joined_cols, sym_5m, ts_5m, table_5m
            gc.collect()
            _log_progress(progress_stream, "default_features", sym, n_5m, n_1h, time.monotonic() - t0)
    finally:
        if writer_1h is not None:
            writer_1h.close()
        if writer_5m is not None:
            writer_5m.close()

    return DefaultFeaturesResult(
        symbols_5m=symbols_5m,
        symbols_1h=symbols_1h,
        rows_5m=total_rows_5m,
        rows_1h=total_rows_1h,
        cols_5m=len(schema_5m.names),
        cols_1h=len(schema_1h.names),
        default_5m_path=default_5m_path,
        default_1h_path=default_1h_path,
    )


def _read_projected_symbol(
    parquet_path: Path,
    symbol: str,
    dep_cols: Sequence[str],
    *,
    memory_limit: str,
    threads: int,
    temp_directory: Path | str | None,
) -> pa.Table:
    """Read (symbol, ts) plus declared dependency columns for one symbol via DuckDB projection."""
    select_parts = ["symbol", "ts", *(_quote_ident(c) for c in dep_cols)]
    q_path = _quote_literal(parquet_path.resolve().as_posix())
    q_symbol = _quote_literal(symbol)
    sql = f"SELECT {', '.join(select_parts)} FROM read_parquet({q_path}) WHERE symbol = {q_symbol} ORDER BY ts"
    with open_duckdb(memory_limit=memory_limit, threads=threads, temp_directory=temp_directory) as con:
        tbl: pa.Table = con.sql(sql).to_arrow_table()
    return tbl


def _extract_projected_cols(tbl: pa.Table, dep_cols: Sequence[str]) -> tuple[pa.Array, pa.Array, dict[str, np.ndarray]]:
    sym_arr = tbl.column("symbol").combine_chunks().cast(pa.string())
    ts_arr = tbl.column("ts").combine_chunks().cast(pa.timestamp("us"))
    cols: dict[str, np.ndarray] = {}
    for col in dep_cols:
        arr = tbl.column(col).combine_chunks().to_numpy(zero_copy_only=False)
        cols[col] = np.ascontiguousarray(arr, dtype=np.float64)
    return sym_arr, ts_arr, cols


def _assert_keyset_exact(
    default_path: Path,
    custom_path: Path,
    label: str,
    *,
    memory_limit: str,
    threads: int,
    temp_directory: Path | str | None,
) -> None:
    """Assert custom_*.parquet has no duplicate (symbol, ts) and matches default_* 1:1."""
    q_def = _quote_literal(default_path.resolve().as_posix())
    q_cus = _quote_literal(custom_path.resolve().as_posix())
    with open_duckdb(memory_limit=memory_limit, threads=threads, temp_directory=temp_directory) as con:
        dup_row = con.execute(
            f"SELECT COUNT(*) FROM ("
            f"SELECT symbol, ts FROM read_parquet({q_cus}) GROUP BY symbol, ts HAVING COUNT(*) > 1"
            f") t"
        ).fetchone()
        dup_cnt = int(dup_row[0]) if dup_row is not None else 0
        if dup_cnt > 0:
            raise FeatureError(f"{label}: duplicate (symbol, ts) keys detected (count={dup_cnt})", stage="custom")

        def_row = con.execute(f"SELECT COUNT(*) FROM read_parquet({q_def})").fetchone()
        cus_row = con.execute(f"SELECT COUNT(*) FROM read_parquet({q_cus})").fetchone()
        def_cnt = int(def_row[0]) if def_row is not None else 0
        cus_cnt = int(cus_row[0]) if cus_row is not None else 0
        if def_cnt != cus_cnt:
            raise FeatureError(
                f"{label}: row count mismatch vs default (custom={cus_cnt}, default={def_cnt})",
                stage="custom",
            )

        miss_row = con.execute(
            f"SELECT COUNT(*) FROM ("
            f"SELECT symbol, ts FROM read_parquet({q_def}) "
            f"EXCEPT SELECT symbol, ts FROM read_parquet({q_cus})"
            f") t"
        ).fetchone()
        miss_cnt = int(miss_row[0]) if miss_row is not None else 0
        if miss_cnt > 0:
            raise FeatureError(
                f"{label}: keyset mismatch vs default (missing={miss_cnt})",
                stage="custom",
            )


def build_custom_features(
    default_5m_path: Path | str,
    default_1h_path: Path | str,
    symbols: Sequence[str],
    custom_features: Sequence[CustomFeatureSpec],
    *,
    wide_parquet_dir: Path | str,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
    temp_directory: Path | str | None = None,
    progress_stream: TextIO | None = None,
) -> CustomFeaturesResult:
    """Compute custom features by projection-only reads from default_*.parquet into custom_*.parquet.tmp."""
    out_dir = Path(wide_parquet_dir)
    d5_path = Path(default_5m_path)
    d1_path = Path(default_1h_path)
    _reject_symlink_or_junction(out_dir, "wide_parquet_dir", stage="custom")
    _reject_symlink_or_junction(d5_path, "default_5m.parquet", stage="custom")
    _reject_symlink_or_junction(d1_path, "default_1h.parquet", stage="custom")
    out_dir.mkdir(parents=True, exist_ok=True)

    c1_tmp = out_dir / "custom_1h.parquet.tmp"
    c5_tmp = out_dir / "custom_5m.parquet.tmp"
    for p in (c1_tmp, c5_tmp):
        _reject_symlink_or_junction(p, p.name, stage="custom")

    custom_1h = [cf for cf in custom_features if cf.timeframe == "1h"]
    custom_5m = [cf for cf in custom_features if cf.timeframe == "5m"]
    custom_1h_cols = [out for cf in custom_1h for out in cf.outputs]
    custom_1h_suffix_cols = [f"{out}_1h" for out in custom_1h_cols]
    custom_5m_cols = [out for cf in custom_5m for out in cf.outputs]
    owner_1h = {out: cf.name for cf in custom_1h for out in cf.outputs}
    owner_1h_suffix = {f"{out}_1h": cf.name for cf in custom_1h for out in cf.outputs}
    owner_5m = {out: cf.name for cf in custom_5m for out in cf.outputs}
    owner_c5 = {**owner_1h_suffix, **owner_5m}

    schema_c1 = _build_schema(custom_1h_cols)
    schema_c5 = _build_schema([*custom_5m_cols, *custom_1h_suffix_cols])
    empty_key_schema = _build_schema([])

    # Case 1: 0 custom features -> both files 0 rows (symbol, ts), metadata=None, skip keyset check
    if not custom_1h and not custom_5m:
        pq.write_table(pa.Table.from_pylist([], schema=empty_key_schema), c1_tmp, compression=PARQUET_COMPRESSION)
        pq.write_table(pa.Table.from_pylist([], schema=empty_key_schema), c5_tmp, compression=PARQUET_COMPRESSION)
        return CustomFeaturesResult(
            symbols_5m=[],
            symbols_1h=[],
            rows_5m=0,
            rows_1h=0,
            cols_5m=2,
            cols_1h=2,
            custom_5m_path=c5_tmp,
            custom_1h_path=c1_tmp,
        )

    deps_1h = sorted({d for cf in custom_1h for d in cf.depends_on})
    deps_5m = sorted({d for cf in custom_5m for d in cf.depends_on})
    callables_1h = {cf.name: _load_custom_callable(cf) for cf in custom_1h}
    callables_5m = {cf.name: _load_custom_callable(cf) for cf in custom_5m}

    symbols_1h: list[str] = []
    symbols_5m: list[str] = []
    total_rows_1h = 0
    total_rows_5m = 0

    writer_1h: pq.ParquetWriter | None = None
    writer_5m: pq.ParquetWriter | None = None
    succeeded = False
    try:
        writer_1h = pq.ParquetWriter(c1_tmp, schema_c1, compression=PARQUET_COMPRESSION)
        writer_5m = pq.ParquetWriter(c5_tmp, schema_c5, compression=PARQUET_COMPRESSION)

        for sym in sorted(symbols):
            t0 = time.monotonic()
            mem_1h_out: pa.Table | None = None
            n_1h = 0

            if custom_1h:
                proj_1h = _read_projected_symbol(
                    d1_path, sym, deps_1h, memory_limit=memory_limit, threads=threads, temp_directory=temp_directory
                )
                sym_1h, ts_1h, cols_1h_in = _extract_projected_cols(proj_1h, deps_1h)
                n_1h = len(sym_1h)
                del proj_1h
                cols_1h_out: dict[str, np.ndarray] = {}
                for cf in custom_1h:
                    cols_1h_out.update(_run_custom_feature(cf, callables_1h[cf.name], cols_1h_in, n_1h, sym))
                del cols_1h_in
                tbl_1h = _build_aligned_table(
                    sym_1h, ts_1h, custom_1h_cols, cols_1h_out, schema_c1, sym, owner_1h, stage="custom"
                )
                if tbl_1h.num_rows > 0:
                    writer_1h.write_table(tbl_1h, row_group_size=PARQUET_ROW_GROUP_SIZE)
                    symbols_1h.append(sym)
                    total_rows_1h += tbl_1h.num_rows
                mem_1h_out = tbl_1h
                del sym_1h, ts_1h, cols_1h_out

            proj_5m = _read_projected_symbol(
                d5_path, sym, deps_5m, memory_limit=memory_limit, threads=threads, temp_directory=temp_directory
            )
            sym_5m, ts_5m, cols_5m_in = _extract_projected_cols(proj_5m, deps_5m)
            n_5m = len(sym_5m)
            del proj_5m

            c5_arrays: dict[str, np.ndarray] = {}
            for cf in custom_5m:
                c5_arrays.update(_run_custom_feature(cf, callables_5m[cf.name], cols_5m_in, n_5m, sym))
            del cols_5m_in

            if custom_1h and mem_1h_out is not None:
                key_5m = pa.Table.from_arrays([sym_5m, ts_5m], schema=empty_key_schema)
                joined_h1 = _asof_join_symbol(
                    key_5m,
                    mem_1h_out,
                    custom_1h_cols,
                    memory_limit=memory_limit,
                    threads=threads,
                    temp_directory=temp_directory,
                )
                for suf_col in custom_1h_suffix_cols:
                    arr = joined_h1.column(suf_col).combine_chunks().to_numpy(zero_copy_only=False)
                    c5_arrays[suf_col] = np.ascontiguousarray(arr, dtype=np.float64)
                del key_5m, joined_h1, mem_1h_out

            tbl_5m = _build_aligned_table(
                sym_5m,
                ts_5m,
                [*custom_5m_cols, *custom_1h_suffix_cols],
                c5_arrays,
                schema_c5,
                sym,
                owner_c5,
                stage="custom",
            )
            if tbl_5m.num_rows > 0:
                writer_5m.write_table(tbl_5m, row_group_size=PARQUET_ROW_GROUP_SIZE)
                symbols_5m.append(sym)
                total_rows_5m += tbl_5m.num_rows

            del sym_5m, ts_5m, c5_arrays, tbl_5m
            gc.collect()
            _log_progress(progress_stream, "custom_features", sym, n_5m, n_1h, time.monotonic() - t0)

        writer_1h.close()
        writer_1h = None
        writer_5m.close()
        writer_5m = None

        if custom_1h:
            _assert_keyset_exact(
                d1_path,
                c1_tmp,
                "custom_1h.parquet.tmp",
                memory_limit=memory_limit,
                threads=threads,
                temp_directory=temp_directory,
            )
        _assert_keyset_exact(
            d5_path,
            c5_tmp,
            "custom_5m.parquet.tmp",
            memory_limit=memory_limit,
            threads=threads,
            temp_directory=temp_directory,
        )
        succeeded = True
    finally:
        if writer_1h is not None:
            writer_1h.close()
        if writer_5m is not None:
            writer_5m.close()
        if not succeeded:
            for tmp_p in (c1_tmp, c5_tmp):
                if not tmp_p.is_symlink() and not tmp_p.is_junction():
                    tmp_p.unlink(missing_ok=True)

    return CustomFeaturesResult(
        symbols_5m=symbols_5m,
        symbols_1h=symbols_1h,
        rows_5m=total_rows_5m,
        rows_1h=total_rows_1h,
        cols_5m=len(schema_c5.names),
        cols_1h=len(schema_c1.names),
        custom_5m_path=c5_tmp,
        custom_1h_path=c1_tmp,
    )
