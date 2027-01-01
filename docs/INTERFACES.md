# 三层接口与交互契约规范（`INTERFACES.md`）

> **版本**：`v4.1.0`（2027-01-02 同步：`layer1-v1.1`+`G0` 与 `layer2-v1.0` 已封板，补录 Stage 4a/4b 与本地干净 venv 口径）
>
> **配套文档**：`docs/DECISIONS.md` (`v4.1.0`)｜单 Repo 三子目录（`data_layer/`、`backtest_engine/`、`strategy_search/`）｜目标环境：**Windows 10/11（开发者模式已开启）、Python `>=3.12,<3.13`**。

## 一、仓库结构与跨层交互总览

### 1. 目录、Git 与物理隔离约定
- **Git 仓库内部（跟踪代码/脚本/文档/测试）**：
  - `.gitattributes`：锁定代码、文档、`requirements.lock`、YAML、JSONL 为 LF（防止 `core.autocrlf=true` 注入 `\r\n`）。
  - `data_layer/`：原始 `1m` 校验、`5m`/`1h` 聚合、TA-Lib 计算、4 门禁、`build-base`/`build-custom`、DuckDB 视图生成与 `catalog.yaml` 导出；日期常量模块（`DATA_START`、`TRAIN_START`、`BLIND_START`、`PERIODS`）仅存于此。
  - `backtest_engine/`：YAML 规则校验、向量化信号、纯 NumPy `asi8` 撮合、`report.yaml` 统计与固定 Runner。
  - `strategy_search/`：固定工作区，仅 `.py` 脚本与 `prompt.md`/`README.md` 入 Git。
  - `scripts/`：`oci_backup.py`（独立运维备份）、`canary/`（Git 内 1 条灾备验收 canary 策略与参考 JSON）、可选 `profile_check.py`；另注 `scripts/convert_csv_zip_to_raw_parquet.py` 为仓库外独立运维脚本（允许使用 `pyarrow`）。
  - `docs/`、`tests/`（`conftest.py`、`test_boundaries.py` 与三层单测）。
- **核心 4 项资产 `.gitignore` 规则（全部走 OCI，严禁入 Git，严禁目录级反包含如 `!strategy_search/directions/**`）**：
  - `strategy_search/_drafts/`（全局共享自定义特征草稿）
  - `strategy_search/custom_features/`（全局共享不可变自定义特征库）
  - `strategy_search/catalog.yaml`（全局共享只读特征目录）
  - `strategy_search/directions/`（多孤岛目录：`<direction>/<run_id>/{strategies/, reports/, trials.jsonl, notes.jsonl}`）
- **仓库外部隔离目录（由 `QUANT_CONFIG` 指向的 `config.yml` 指定，例如 `D:\quant_data\`）**：
  - `config.yml`、`raw_parquet\`、`wide_parquet\`（4 个 Parquet + 3 个 ID 文件 + `build.lock` + `duckdb_tmp\`）、`duckdb\`（`train.duckdb` / `blind.duckdb`）、`blind_reports\`。
- **Windows 路径与命名通则**：
  - 所有标识（`direction`、`run_id`、`strategy_id`、`feature_name`、`outputs`、文件名主干）满足 `re.fullmatch(r"[a-z][a-z0-9_]{0,63}", s)`，不在 PyYAML 保留词 `{on,off,yes,no,true,false,null}` 内，且不在 **Windows 保留设备名** `{con,prn,aux,nul,com1..com9,lpt1..lpt9}` 内。
  - 所有外部路径校验均同时检查 `not p.is_symlink()` 与 `not p.is_junction()`（含祖先目录），且 `p.resolve().is_relative_to(base.resolve())`。
  - 所有相对路径落盘（`trials.jsonl.report_path`、`manifest.sha256`）与 DuckDB SQL 路径字面量均用 `.as_posix()` 统一为 `/`。
  - 所有文本读写与 `subprocess.run(..., text=True)` 强制 `encoding="utf-8"`，写出强制 `newline="\n"`。
- **静态边界测试判据（`tests/test_boundaries.py` 强制执行）**：
  1. 仅 `data_layer/` 允许读取 Parquet / 出现 `read_parquet` / import `pyarrow`/`pq`；
  2. 仅 `backtest_engine/duckdb_util.py` 允许调 `duckdb.connect` 且显式字面量 `read_only=True`；禁 `import data_layer`；
  3. `strategy_search/` 禁 import `backtest_engine`/`data_layer`/`duckdb`/`pyarrow`；
  4. `strategy_search/**/*.py` 源码及注释禁含 `blind` 或 `--dump-trades` 子串；`pack_web.py`/`unpack_web.py`/`run_gemini.py` 禁含 `QUANT_CONFIG`、`config.yml`；
  5. 日期字面量 `'2020-07-01'` 与 `'2025-01-01'` 全仓仅允许出现在 `data_layer/constants.py`；
  6. `backtest_engine/metrics.py` 与 `runner.py` 禁出现禁用报告字段常量（`equity`/`margin`/`leverage`/`cash_pnl`/`commission`/`financing`）；
  7. `scripts/oci_backup.py` 源码禁含 `wide_parquet_dir`/`raw_parquet_dir`/`duckdb_dir`/`blind_reports_dir`/`.parquet`/`.duckdb`。

### 2. 跨层交互矩阵

| 编号 | 交互方向 | 交互内容 | 交互载体 / 入口 |
| :--- | :--- | :--- | :--- |
| **I-1** | `data_layer` → `backtest_engine` | 只读查询 `default LEFT JOIN custom` 合并视图与版本元数据 | `features_5m`、`features_1h`、`build_meta` |
| **I-2** | `data_layer` → `strategy_search` | `base_build_id`、`build_id`、标的、基础列、指标与 `hint` | 只读 `strategy_search/catalog.yaml` |
| **I-3** | `strategy_search` → `data_layer` | 全局 `_drafts/` 成对 `.md`+`.py` 校验入库与快/慢构建 | `check-feature` / `build-custom` / `build-base` |
| **I-4** | `strategy_search` → `backtest_engine` | 指定孤岛提交策略 YAML + `iter` + `hypothesis` | `run-train --direction --run --strategy --iter --hypothesis` |
| **I-5** | `backtest_engine` → `strategy_search` | 汇总报告、紧凑 stdout 与孤岛独立台账 | `directions/<dir>/<run>/reports/iter_0001.yaml` + `trials.jsonl` |

---

## 二、I-1：`data_layer` → `backtest_engine`（两层 Parquet、DuckDB 视图与聚合契约）

### 1. 连接辅助、4 个 Parquet、Views 与 3 个 ID 文件
- **独立 helper**：`data_layer/` 与 `backtest_engine/` 各自维护：
  - `open_duckdb(...)`（`SET TimeZone = 'UTC'`、`memory_limit`、`threads`、`temp_directory`、`_quote_ident`/`_quote_literal`，`with` 关闭）；
  - `file_lock(lock_path, *, non_blocking=False, timeout_s=30.0)`（基于 **`msvcrt.locking`** 对 `lock_path` 第 0 字节加排他锁，超时抛明确错误；无 `fcntl`）。
- **底层 4 个连续 Parquet（`2020-01-01` 起，全放 `wide_parquet_dir`）**：
  - `default_5m.parquet`（2 键 + 13 基础 + 1,027 TA-Lib 5m + 1,027 TA-Lib `_1h` = **2,069** 列）
  - `default_1h.parquet`（2 键 + 13 基础 + 1,027 TA-Lib 1h = **1,042** 列）
  - `custom_5m.parquet`（`symbol, ts` + 全部 `custom_5m` 列 + 已 `ASOF` 对齐并带 `_1h` 后缀的全部 `custom_1h` 列）
  - `custom_1h.parquet`（`symbol, ts` + 全部 `custom_1h` 裸名列；仅 `5m` 自定义特征时允许为 **0 行**）
- **3 个 12 位小写 hex ID 文件（无尾随 `\r`/`\n`，全放 `wide_parquet_dir`）**：
  - `BASE_BUILD_ID`：`SHA-256(raw_fingerprint_sha256（含每个 raw 文件流式 SHA-256） ‖ git_tree ‖ talib_ver ‖ req_lock_sha)[:12]`
  - `CUSTOM_BASE_BUILD_ID`：当前 `custom_*.parquet` 生成时所依赖的 `BASE_BUILD_ID`
  - `BUILD_ID`：`SHA-256(BASE_BUILD_ID ‖ custom_sha)[:12]`
- **DuckDB 视图 SQL（路径均 `.as_posix()` 并 `_quote_literal`）**：

```sql
-- train.duckdb: WHERE d.ts >= '2020-07-01' AND d.ts < '2025-01-01'
-- blind.duckdb: WHERE d.ts >= '2025-01-01'
CREATE OR REPLACE VIEW features_5m AS
SELECT d.*, c.* EXCLUDE (symbol, ts)
FROM read_parquet('<wide_dir>/default_5m.parquet') d
LEFT JOIN read_parquet('<wide_dir>/custom_5m.parquet') c
  ON d.symbol = c.symbol AND d.ts = c.ts
WHERE <date_clause>;

CREATE OR REPLACE VIEW features_1h AS
SELECT d.*, c.* EXCLUDE (symbol, ts)
FROM read_parquet('<wide_dir>/default_1h.parquet') d
LEFT JOIN read_parquet('<wide_dir>/custom_1h.parquet') c
  ON d.symbol = c.symbol AND d.ts = c.ts
WHERE <date_clause>;

CREATE OR REPLACE VIEW build_meta AS
SELECT trim(t.content) AS build_id
FROM read_text('<wide_dir>/BUILD_ID') AS t
WHERE (SELECT count(*) FROM glob('<wide_dir>/BUILD_ID')) > 0
  AND trim(t.content) <> '';
```
  - **0 自定义特征定论（`EMPTY_EXCLUDE_SUPPORTED=True`）**：DuckDB 2.0.1 原生支持 `custom_*.parquet` 仅含 `(symbol, ts)` 2 列（0 行）时的 `c.* EXCLUDE (symbol, ts)` 统一两表 `LEFT JOIN` 视图，无须兜底分支。`train.duckdb`/`blind.duckdb`/`catalog.yaml`/`base_meta.json` 均经同目录 `.tmp` + `os.replace` 原子发布（支持半残 `blind.duckdb` 修复）。
  - **无条件三文件 + 视图校验**：`run-train` / `run-blind` 打开库前先断言 `db_path.exists()`；Python 读 `BUILD_ID`、`BASE_BUILD_ID`、`CUSTOM_BASE_BUILD_ID` **均不做 `.strip()`**，直接 `re.fullmatch(r"[0-9a-f]{12}", raw)`，并断言 **`build_meta.build_id == BUILD_ID` 且 `CUSTOM_BASE_BUILD_ID == BASE_BUILD_ID`**，任一失败即报 `error_kind: dataset_unavailable`。
  - **并发禁止**：Windows 下打开文件不可被替换/删除；`build-base` / `build-custom` **严禁与 `run-train` / `run-blind` 并行**。

### 2. `1m` 校验、聚合、两层对齐与 Parquet 落盘契约
- **原始 `1m` 逐文件校验**：禁 `union_by_name=true`；`ts` 剥离 UTC tz 转 naive `TIMESTAMP[us]`（拒非 UTC、非时间类型、含亚微秒余数 `ns`）；文件内按 `file_row_number` 每 `symbol` 严格递增；跨文件按各文件 `min_ts` 排定查重叠与 `(symbol, ts)` 全局唯一；`symbol` 满足 `[A-Za-z0-9_.-]{1,64}`；质检 SQL `NOT (valid_expr)`（规避 DuckDB 2.0.1 `isnan` 折叠，统一写 `NOT isfinite(...) AND NOT isinf(...)`；全正数有限、`ask_open >= bid_open`、`ask_close >= bid_close`、三侧各自同侧 OHLC）；报错统一标识 `raw_file[{idx}]`（不回显含月份文件名）；`volume` `NaN` 规范化为 SQL `NULL`，非空须 `>= 0` 且有限。
- **非阻断诊断告警（stdout JSON `warnings`）**：`volume IS NULL` 或 `volume == 0` 且 4 条件任一价格变动时追加 `{"symbol": "...", "code": "volume_null_or_zero_with_move", "count": <int>}`（零价格/时间戳）；另有 `custom_all_null` 与 `DATA_START` 非阻断 warning。
- **聚合规则（逐标的、禁 `ARRAY_AGG`）**：UTC floor 分桶；桶内 $\ge 1$ 根即成 bar；原始 `mid_*` 与 `bid_*`/`ask_*` 强制 `arg_min(col, ts)`/`arg_max(col, ts)`/`max`/`min`；先按 `(symbol, ts)` 升序再 `COALESCE(SUM(volume ORDER BY ts), 0.0)`；每标的裁末尾未满桶（`ts + 周期 <= max_symbol(1m_ts) + 1min`）。
- **`ASOF LEFT JOIN`（内存执行、SQL 末尾强制 `ORDER BY m.ts`）**：
  - `build-base`：在内存中把 `default_1h` 的 1,027 个 TA-Lib 列按 `col AS col_1h` 对齐至 `default_5m`（`(m.ts + INTERVAL '5 minutes') >= (h.ts + INTERVAL '1 hour')`）。
  - `build-custom`：按投影从 `default_1h`/`default_5m` 仅读取 `(symbol, ts)` + `depends_on` 并集；算完 `custom_1h` 后直接在内存中按同一 `ASOF` 规则对齐到 `5m`（`col AS col_1h`），与 `custom_5m` 合并写入 `custom_5m.parquet.tmp`（保证键集合与 `default_5m` 1:1 严格一致且无重复 `(symbol, ts)`，杜绝 `LEFT JOIN` 扇出放大行数）。
- **Parquet 落盘强规范**：逐列 `pa.array(arr, type=pa.float64(), mask=np.isnan(arr))`（严禁掩码 `inf`！）；时间列 `TIMESTAMP[us]` 无时区、无 pandas schema metadata；全 `float64`、`snappy`、`row_group_size` 32k–64k、`0 inf`；断言 `symbols(raw_1m) == symbols(default_5m) == symbols(default_1h)`；非空自定义特征时断言 `(symbol, ts)` 集合 `custom_5m == default_5m` 且 `custom_1h == default_1h` 且 `symbols` 一致（仅 `5m` 自定义特征时允许 `custom_1h.parquet` 为 0 行）。
- **失败态统一口径**：
  - `build-base`：预检全过前不动任何旧文件（含删旧前预检：与 `raw_files` 零交集、`disk_usage`、`>=1` 完整 `1h` bar）；进入写入阶段后先删 3 个 ID 文件与旧 `default_*`，直写新 `default_*` → `merge` 通过写入 `BASE_BUILD_ID`（原子 `base_meta.json`）。若后续 `custom`/视图/`catalog` 阶段失败，**仅删复合 `BUILD_ID`，保留 `BASE_BUILD_ID`**（解决撤回通道死锁）；失败清理严格在持锁作用域内且不掩盖原报错。
  - `build-custom`：写 `.tmp` 并校验全过后才删 `BUILD_ID` → `os.replace` 替换 `custom_*` → 写 `CUSTOM_BASE_BUILD_ID` → 原子写 `catalog.yaml` → 写新 `BUILD_ID`（提交前失败删 `.tmp` 并完整保留旧产物；提交中失败保证 `BUILD_ID` 不存在）。
- **基础 15 列**：`symbol`（`VARCHAR`）、`ts`（`TIMESTAMP[us]` UTC naive）+ 13 数值列（`bid_{open,high,low,close}`、`ask_{open,high,low,close}`、`mid_{open,high,low,close}`、`volume`）。
- **回测单连接投影约束**：每轮只开 1 次只读 DuckDB 连接，按 `symbol` 执行 `SELECT <投影列> FROM <view> WHERE symbol = ? ORDER BY ts`（严禁 `SELECT *`）。

### 3. 全量 TA-Lib 注册表约定（沿用已签字冻结 33 项）
- **排除名单（全仓唯一事实源，33 项冻结，禁 `inf -> NaN` 掩码）**：
  - 基线（5）：`MAXINDEX`、`MININDEX`、`MINMAXINDEX`、`MAVP`、`ZIGZAG`
  - 累加器（9）：`AD`、`ASI`、`CUMSUM`、`NVI`、`OBV`、`PVI`、`PVT`、`VWAP`、`WAD`
  - `±inf`/溢出/巨值（6）：`SORTINO`、`RVOL`、`SHARPE`、`COSH`、`EXP`、`SINH`
  - 双输入算子（6）：`ADD`、`SUB`、`MULT`、`DIV`、`BETA`、`CORREL`
  - 非衰减/Hilbert（6）：`HT_DCPERIOD`、`HT_DCPHASE`、`HT_PHASOR`、`HT_SINE`、`HT_TRENDLINE`、`MAMA`
  - 慢收敛（1）：`KVO`
- 剔除后保留 **217** 函数、**827** 组合、`N_5m = N_1h = 1,027`（最终 `features_5m` 默认 2,069 列、`features_1h` 默认 1,042 列）。
- 周期白名单：`PERIODS = [6, 12, 24, 48, 60, 120, 240]`；`MACD` 12 组、`STOCH` 12 组、`ULTOSC` 2 组；非周期参数固定原厂默认且严禁拼入列名（禁 `.`）；`warmup_bars >= 实测 lookback`（`t3_240` 为 `1434`）；全部输出强转连续 `float64`（含 `CDL*`、`SUPERTREND` direction、`FRACTAL`）；`talib.__ta_version__` 防御式 `decode`。

---

## 三、I-2：`data_layer` → `strategy_search`（只读 `catalog.yaml`）

- 全局共享（`.gitignore` + OCI 备份）；`base_columns` 仅列 13 个数值列；`talib` 扁平基名映射（含 `hint`）；`custom` 键名为 `features_5m` 视图最终列名（`1h` 带 `_1h`）。

```yaml
build_id: "a1b2c3d4e5f6"           # 复合 ID（BASE_BUILD_ID + custom_sha）
base_build_id: "112233445566"      # 默认层 ID（4 要素）
git_tree: "<40hex>"
talib_version: "0.8.4 (C 0.8.4)"
raw_fingerprint_sha256: "<64hex>"
requirements_lock_sha256: "<64hex>"
symbols: ["AUD_USD", "EUR_USD"]
timeframes: ["5m", "1h"]
periods: [6, 12, 24, 48, 60, 120, 240]
base_columns:
  - bid_open
  - bid_high
  - bid_low
  - bid_close
  - ask_open
  - ask_high
  - ask_low
  - ask_close
  - mid_open
  - mid_high
  - mid_low
  - mid_close
  - volume
talib:
  rsi_12: { tf: "5m|1h", warmup_bars: 12 }
  roc_24: { tf: "5m|1h", warmup_bars: 24, hint: "pct x100 (0.5 = 50 bps)" }
  max_24: { tf: "5m|1h", warmup_bars: 24, hint: "includes current bar; use shift(1) for breakout" }
  sarext: { tf: "5m|1h", warmup_bars: 1, hint: "negative value encodes short-side SAR level" }
  acos: { tf: "5m|1h", warmup_bars: 0, hint: "domain [-1, 1]; NaN when |mid| > 1" }
  fractal_up_2_2: { tf: "5m|1h", warmup_bars: 0, hint: "0.0 = none, 100.0 = fractal detected (not +-1)" }
custom:
  zscore_close_24: { tf: "5m", warmup_bars: 24, desc: "mid_close 24周期Z分数; 0/0填0.0" }
```

---

## 四、I-3：`strategy_search` → `data_layer`（`_drafts/`、门禁与双构建 CLI）

### 1. `.md` / `.py` 契约
- 模板不变：`.md` 顶部为 \`\`\`yaml 围栏块（6 键 `name`/`timeframe`/`periods`/`depends_on`/`outputs`/`warmup_bars` + `degenerate_fill` 含非空 `note`）；`.py` 仅暴露同名 6 键 `META` 与纯函数 `compute(df)`（只接收 `depends_on` 切片，`RangeIndex`，前导填回 `NaN`；输出对齐、全 `float64`、禁 `bool`；禁套娃；禁 `np.empty`；多输出协同掩码）。

### 2. CLI 命令、JSON 返回与退出码

1. **`python -m data_layer.cli check-feature <feature_name>`**（作用于全局 `strategy_search/_drafts/`）：
   - 以**单份 `md_bytes`/`py_bytes` 快照**贯穿校验、执行、哈希；Gate 1（顶层模块属性白名单、禁子模块导入/链式访问、禁 `print`/`for`/`while`/帧与生成器逃逸属性/`format_map`/`backfill`/`np.diff` 的 `prepend`/`append`/模块别名重绑定/`compute` 内引用 `META`）→ Gate 2（仅导入 + 唯一字面量 `META` + 唯一单参 `def compute(df):`、`ewm` 仅允 `span`+`adjust=False`、`talib` 周期显式传入、命名/保留词/Windows 保留设备名/依赖）→ Gate 3（纯 Windows `python -I -B -X utf8` + `compile`/`exec` 零 `__pycache__`、`subprocess.run(timeout=30)` + 最小 env 白名单 + 单线程 BLAS，无 `RLIMIT_AS`；`train` 视图双标的采样 ≤5,000 行，`int(n*0.3) <= warmup_bars` 报 `insufficient_sample`；全 `float64`、`0 inf`、`warmup_bars` 后 `0 NaN`、`nunique > 8`）→ Gate 4（固定切点 + 小扰动/×10/截断，`cut > warmup_bars` 有限重叠 `> 0`；**有限切点检验 ≠ 数学证明**）。
   - PASS 后持 `wide_parquet_dir\custom_promote.lock`（不放 `custom_features/`）以独占 `open("xb")` 晋升至全局 `strategy_search/custom_features/`（同名拒绝）；exit `0`=pass，`1`=门禁失败，`2`=用法/样本不足/IO/symlink/junction/保留名错误。
   - stdout 严格 **4 键 JSON**（`ensure_ascii=True, allow_nan=False`）：
     `{"status": "pass|fail", "feature": "...", "failed_gate": "md_schema|meta_mismatch|gate_1|gate_2|gate_3|gate_4|insufficient_sample|internal_error|null", "reason": "..."}`

2. **`python -m data_layer.cli build-base`**（全量重建默认层，并自动衔接自定义层）：
   - 持 `build.lock`（`msvcrt.locking` 非阻塞）→ `git` 干净 check（同时覆盖 `data_layer` 与 `requirements.lock`）+ `HEAD:data_layer` → 删旧前预检（与 `raw_files` 零交集、`disk_usage`、`>=1` 完整 `1h` bar）+ 全量 `raw_validate` 非空校验 + `custom_features` Gate 1/2 → 删除 3 个 ID 文件与旧 `default_*` → 直写新 `default_1h`/`default_5m`（`symbols` 一致、`0 inf`）→ `merge` 通过写 `BASE_BUILD_ID`（原子 `base_meta.json`）→ 受控最小环境子进程（无 `QUANT_CONFIG`、`timeout=60s`、`print` 不破单行 JSON、每次调用全新 `ns` 并 `pop("META")`、专用 `_SchemaValidationError` 通道严禁回显用户异常原文、全长奇偶截断复验）执行 `custom` 层构建（`.tmp` → `os.replace` → `CUSTOM_BASE_BUILD_ID`）→ 原子发布 `train.duckdb`（首次建/修复半残 `blind.duckdb`）→ 原子写 `catalog.yaml` → **最后写复合 `BUILD_ID`**（`BASE_BUILD_ID` 写入后失败仅删复合 `BUILD_ID`，保留 `BASE_BUILD_ID`）。
   - stdout 严格 **7 键 JSON**（`ensure_ascii=True, allow_nan=False`；exit `0`=ok，`1`=阶段失败，`2`=配置/锁/git/IO 错）：
     `{"status": "ok|error", "base_build_id": "...", "build_id": "...", "catalog_path": "...", "stage": "raw_validate|aggregate|features|merge|asof|custom|view|null", "warnings": [], "reason": null}`

3. **`python -m data_layer.cli build-custom`**（日常快路径：仅重算自定义层，**零重算默认 TA-Lib 注册表，允许已批准自定义特征显式调用 TA-Lib**）：
   - 持 `build.lock` → `git` 干净 check（同时覆盖 `data_layer` 与 `requirements.lock`）+ `HEAD:data_layer` → 校验 `BASE_BUILD_ID`（12 小写 hex）且 `catalog.yaml` 中 `git_tree`/`requirements_lock_sha256`/`talib_version` 与当前一致（不一致直接提示先跑 `build-base`）→ `custom_features` Gate 1/2 → 投影读取 `default_1h`/`default_5m` → 在受控最小环境子进程（同 `build-base`：`timeout=60s`、无 `QUANT_CONFIG`、零 `__pycache__`、`_SchemaValidationError`、全长奇偶截断复验）写 `custom_1h.parquet.tmp` / `custom_5m.parquet.tmp`（含 `custom_1h` 内存 `ASOF` 对齐 + `symbols`/键集一致 + `0 inf`；仅 `5m` 自定义特征时允许 `custom_1h.parquet` 为 0 行）→ 提交阶段先删 `BUILD_ID` → `os.replace` 替换 `custom_*` → 写 `CUSTOM_BASE_BUILD_ID` → 原子覆写 `catalog.yaml` → **最后写新复合 `BUILD_ID`**。
   - stdout 与 `build-base` 同构 **7 键 JSON**（`ensure_ascii=True, allow_nan=False`）。

---

## 五、I-4 & I-5：`strategy_search` ↔ `backtest_engine`（多孤岛策略、Runner 与报告）

### 1. 策略 YAML Schema（单文件 $\le 16\text{KB}$，禁重复键/anchor/alias/merge `<<`/未知字段/未引号保留词）
- `strategy_id`（`[a-z][a-z0-9_]{0,63}`，禁保留词与 Windows 保留设备名）、`timeframe`（默认 `"5m"`）、`symbols`（非空唯一）、`long`/`short`（至少启用其一；启用方向 `entry`、`exit` 必填）、风控白名单 `stop_loss_pct` / `take_profit_pct` / `max_hold_bars`、节点 $\le 8$、深度 $\le 3$。
- 特征名不存在时报 `error_kind: feature_not_registered`（`difflib.get_close_matches` 最多 3 列 `did-you-mean`）。

### 2. 固定 Runner CLI（多孤岛路径定位，`--direction` + `--run` 取代旧 `--track-id`）
- **AI 唯一入口（锁死 `train.duckdb`，硬拒 `--dump-trades`/`--out-report`/`--attribution`/`--track-id`/`--par-url`/`--token`）**：
  ```powershell
  python -m backtest_engine.runner run-train `
    --direction <direction> `
    --run <run_id> `
    --strategy <filename.yaml> `
    --iter <n> `
    --hypothesis "<text>"
  ```
  - `direction`、`run_id` 与 `filename.yaml` 主干均须满足 `[a-z][a-z0-9_]{0,63}` + 禁 PyYAML 保留词 + 禁 Windows 保留设备名；`filename.yaml` 仅基名（禁 `/`、`\`、`..`、盘符 `C:`、ADS `:`）；`iter` 为非负整数（拒 `bool`）。
  - 策略读取路径：`strategy_search/directions/<direction>/<run_id>/strategies/<filename.yaml>`。
  - 报告输出路径（自动派生，禁覆写）：`strategy_search/directions/<direction>/<run_id>/reports/iter_{iter:04d}.yaml`（`open(..., "x", encoding="utf-8", newline="\n")`；父目录 `mkdir(parents=True, exist_ok=True)`）。
  - 台账追加路径与崩溃恢复（`C06`）：持同目录 `trials.jsonl.lock` 的 `msvcrt.locking` 排他锁后追加 `strategy_search/directions/<direction>/<run_id>/trials.jsonl`；报告 `open('x')` 独占创建后，若追加 `trials.jsonl` 前崩溃则该 `iter` 视作孤儿报告（另开新 `iter`，禁静默覆写）；追加前检查 `trials.jsonl` 非空时末字节必须为 `\n`，若发现半行/非法 JSON 直接拒写报 `internal` 交人工修复。
  - 全部目录与目标文件均经 `is_symlink()` + `is_junction()` + `is_relative_to()` 校验；stdout `< 1KB` 单行 JSON（`allow_nan=False`）；exit `0`=ok，`1`=error（仍写 `report.yaml` 与错误行 `trials.jsonl`）。
- **人工盲测入口（绝不写任何 `trials.jsonl`）**：
  ```powershell
  python -m backtest_engine.runner run-blind `
    --direction <direction> `
    --run <run_id> `
    --strategy <filename.yaml> `
    --out-report <path> `
    [--dump-trades <path>]
  ```
  - `--strategy` 按 `directions/<direction>/<run_id>/strategies/<filename.yaml>` 定位；`--out-report` 与 `--dump-trades`（stdlib `csv`，固定 9 列）锁死在 `blind_reports_dir` 内（均做 symlink/junction/`is_relative_to` 校验）。

### 3. 撮合前置断言与游标契约
- 单连接只读 UTC；前置报价/单调/1D `bool` 断言；`pd.DatetimeIndex(ts).as_unit("us").asi8` 去装箱；`assert not (exited and pending_entry)`；统计 `np.all(np.isfinite(r))`、`-0.0 -> 0.0`、未舍入比较、`sum(exit_reasons) == trade_count`；YAML 落盘前递归转原生标量、非有限转 `None`、孤立代理项转安全 UTF-8，并以 `yaml.safe_load` 往返核对无非有限 float 与非原生标签（不在裸文本搜 `.nan`/`!!python/` 以免误伤字符串）；`matcher.py` 持仓跨 bar 开盘统一 4 步判定（跳空 SL → 跳空 TP → `pending_exit_sig` → 否则 `hold_bars += 1` 进盘中）。

### 4. `report.yaml` Schema（`run-train` 与 `run-blind` 同构）

```yaml
status: "ok"                     # "ok" | "error"
error_kind: null                 # "yaml_schema" | "feature_not_registered" | "dataset_unavailable" | "internal" | null
error_message: null
direction: "failed_breakout"
run_id: "r1_gemini"
iter: 3                          # run-blind 为 null
strategy_id: "strat_eurusd_001"  # YAML 解析前失败为 null
dataset: "train"                 # "train" | "blind"
base_build_id: "112233445566"
build_id: "a1b2c3d4e5f6"
cost_model: "spread_only"
actual_start_ts: "2020-07-01T00:00:00"
actual_end_ts: "2024-12-31T23:55:00"
signal_warnings: []

overall:                         # 0 笔时依赖样本字段为 null
  trade_count: 142
  win_rate: 0.5211
  total_return_sum: 0.1704
  total_return_compound: 0.1773
  avg_return: 0.0012
  geo_mean_return: 0.00115       # 任一笔 1+r<=0 或 Σlog1p(r)>709 -> null; 否则 expm1(mean(log1p(r))) (C02)
  profit_factor: 1.48            # 0/平盘->null; 无亏有盈->999.0; 无盈有亏->0.0
  sharpe: 0.1135                 # ddof=1 不年化 mean(r)/std(r, ddof=1); n<2/全等/std==0->null (C02)
  max_drawdown_ledger: 0.0412    # 加法累计 C_0=0, C_k=Σr_1..r_k, max(max(0,C_1..C_k)-C_k) (C02)
  max_drawdown_combined: 0.0412  # 按 (exit_ts, symbol, direction) 确定性合并后同一加法台账 (C02)
  avg_hold_bars: 18.4
  reentry_signal_count: 27       # 含 SL/TP/exit_sig/max_hold_bars 触发退出抑制重入事件; 末根 eod_close 不计 (C02)
  exit_reasons:
    system_stop: 0
    stop_loss: 21
    take_profit: 34
    max_hold_bars: 19
    exit_sig: 67
    eod_close: 1

by_direction:
  long: { ... }
  short: null

by_year:                         # 按 exit_ts 所在 UTC 年份归属，每年重置 C_0=0 (C02)
  "2020": { trade_count: 31, win_rate: 0.5161, total_return_sum: 0.042, profit_factor: 1.41, sharpe: 0.102, max_drawdown_ledger: 0.025 }

by_symbol:                       # stop_hit_rate = (stop_loss+system_stop)/trade_count, 0笔->null (C02)
  EUR_USD: { trade_count: 142, win_rate: 0.5211, total_return_sum: 0.1704, profit_factor: 1.48, sharpe: 0.1135, max_drawdown_ledger: 0.0412, stop_hit_rate: 0.1479 }
```

### 5. 孤岛 `trials.jsonl`（Runner 独占）与 `notes.jsonl`（AI 追加）
- 路径：`strategy_search/directions/<direction>/<run_id>/trials.jsonl`（配套 `trials.jsonl.lock`）与 `notes.jsonl`。
- `trials.jsonl` 行格式（`report_path` 强制 POSIX `/` 相对路径）：
```json
{"ts": "2026-12-30T01:00:00Z", "direction": "failed_breakout", "run_id": "r1_gemini", "iter": 3, "directions": ["long"], "strategy_id": "strat_eurusd_001", "strategy_sha256": "9f86d081884c", "base_build_id": "112233445566", "build_id": "a1b2c3d4e5f6", "status": "ok", "trade_count": 142, "total_return_sum": 0.1704, "win_rate": 0.5211, "profit_factor": 1.48, "max_drawdown_ledger": 0.0412, "hypothesis": "...", "report_path": "strategy_search/directions/failed_breakout/r1_gemini/reports/iter_0003.yaml"}
```
- `notes.jsonl` 行格式（AI 单行追加，禁整文件读改写；`feature_ideas` 可选）：
```json
{"direction": "failed_breakout", "run_id": "r1_gemini", "iter": 3, "attribution": "negative: 2022 震荡止损过密，增加 1h EMA 过滤", "feature_ideas": ["atr_norm_zscore"]}
```

---

## 六、仓库外 `config.yml` Schema（Windows 示例，由 `QUANT_CONFIG` 唯一定位）

- 严格拒绝未知键/缺失键/重复键/anchor/alias/merge `<<`/未引号保留词；YAML 解析错 `raise ... from None`；四目录互不重叠/包含且与 `REPO_ROOT` 隔离、拒 UNC 路径；`OciConfig.par_url` 设 `repr=False`；`redact()` 大小写不敏感并拆分 `/p/...` 脱敏为 `<REDACTED_PAR_URL>`；文件哈希用流式 `hashlib.file_digest()`；`Path(raw).is_absolute()` 在 Windows 要求带盘符（如 `D:\...` 或 `D:/...`）。

```yaml
oci:
  par_url: "https://objectstorage...."      # 经 redact() 脱敏
  backup_prefix: "quant_v4_backup/"         # 仅 scripts/oci_backup.py 消费

paths:
  raw_parquet_dir: "D:/quant_data/raw_parquet"
  wide_parquet_dir: "D:/quant_data/wide_parquet"
  duckdb_dir: "D:/quant_data/duckdb"
  blind_reports_dir: "D:/quant_data/blind_reports"
```

---

## 七、测试、CI 与独立运维脚本约定

1. **测试隔离（`tests/conftest.py`）**：启动检查 `QUANT_CONFIG` 落入 `tmp_path` 外即报错拒跑；会话末只读核对 `strategy_search/` **4 项核心资产**（`_drafts/`、`custom_features/`、`catalog.yaml`、`directions/`）元数据未变。
2. **防假通过硬规则**：所有 `pytest.raises` 必带 `match=`；真平盘；覆盖 `len=0/1/2`、`t=0`、镜像对称、golden slice、边界时间戳、空表/非空表一致、**开发者模式已开故 symlink + NTFS junction 双测试均不 skip（`skipped=0`）**。
3. **CI / 干净环境验证**：原规划 `windows-latest` CI（本机当前不跑 GitHub Actions CI，以新建干净 Windows Python 3.12 venv 等价执行）：按 `requirements.lock` 装运行时 → 装 dev 工具 → `pip check` + `ruff` + `mypy data_layer backtest_engine strategy_search` + 卸载 `QUANT_CONFIG` 全量跑 `pytest`（`skipped=0`）。
4. **`scripts/oci_backup.py` 备份契约（4 项白名单）**：
   - **仅**备份/恢复 `strategy_search/` 下 **4 项核心资产**：`_drafts/`、`custom_features/`、`catalog.yaml`、`directions/`（`os.walk(..., followlinks=False)`，拒 symlink 与 junction，拒 `.parquet`/`.duckdb`/`.duckdb.wal`，自动跳过 `*.lock`、`.gitkeep` 与 `__pycache__/`）；
   - 备份归档 `directions/` 下每个 `trials.jsonl` 前，持同目录 `trials.jsonl.lock` 的短时 `msvcrt.locking` 排他锁；归档内必含 **`manifest.sha256`**（POSIX `/` 相对路径 + sha256）；
   - 恢复**必传 `--to <dir>`**（非空拒覆除非 `--force`），严格按 **`.partial` → `testzip()` → 验 `manifest.sha256` → 仅落盘 4 项白名单且默认不覆盖已存在文件** 顺序执行；
   - 禁凭字节 `size` 判同跳过；OCI 返回 `401/403` 立即失败；全输出经 `redact()` 脱敏（零 `objectstorage`）；
   - Git 内 `scripts/canary/canary_eurusd.yaml` + `canary_expected.json` 用于灾备恢复后 `1e-12` 相对容差验活（`raw_parquet\` 独立重建与 `config.yml` 手工引导见 `README.md`）。