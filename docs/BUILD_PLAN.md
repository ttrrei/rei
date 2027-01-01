# 开工步骤与项目骨架（`BUILD_PLAN.md`）

> **版本**：`v4.1.0`（2027-01-02 同步：`layer1-v1.1`+`G0` 与 `layer2-v1.0` 已封板，Stage 4 拆为 4a/4b，Stage 4.5 增 `.ps1` 短命令）
>
> **基准规范**：`docs/DECISIONS.md` (`v4.1.0`)、`docs/INTERFACES.md` (`v4.1.0`)。三层封板（`layer3-v1.0`）后本文件归档。

---

## 一、完整目录骨架

### 1. Git 仓库内部（Monorepo，禁 `pip install -e .`，统一 `cd <repo>; python -m ...`）

```text
quant_platform/
├── .gitattributes                     # 锁定代码/文档/lock/YAML/JSONL 为 LF
├── .gitignore                         # 顶格、无 *.lock、含 .env；核心 4 项资产全走 OCI
├── pyproject.toml                     # Python >=3.12,<3.13 + dev 依赖 + ruff/mypy（三层 override）
├── requirements.lock                  # Stage -1 Windows Py3.12 venv freeze（仅运行时精确 pin）
├── README.md                          # v4.1.0 Windows 操作手册与 PowerShell 速查
├── AGENTS.md                          # v4.1.0 Coding Agent 执行守则
├── docs/
│   ├── DECISIONS.md                   # v4.1.0
│   ├── INTERFACES.md                  # v4.1.0
│   ├── BUILD_PLAN.md                  # v4.1.0（本文档）
│   └── LAYER_ACCEPTANCE.md            # v4.1.0
│
├── data_layer/
│   ├── __init__.py
│   ├── constants.py                   # DATA_START / TRAIN_START / BLIND_START / PERIODS
│   ├── config.py                      # 6 键 schema + 拒重复键 SafeLoader + redact() + file_digest
│   ├── duckdb_util.py                 # ~10 行 open_duckdb() + ~15 行 file_lock() (msvcrt) + _quote_*
│   ├── talib_registry.py              # 静态常量字典（217 函数 / 827 组合 / 1,027 列 / 33 排除）
│   ├── validate_raw.py                # 逐文件 schema、file_row_number、min_ts 递增、vol NaN->NULL
│   ├── aggregate.py                   # 逐标的 arg_min/arg_max、直聚原始 mid_*、裁末尾未满桶
│   ├── features.py                    # 拆分为 build_default_features() 与 build_custom_features()
│   ├── gates.py                       # Gate 1/2/3/4（纯 Windows subprocess timeout=30，无 resource）
│   ├── build.py                       # run_build_base() + run_build_custom() + 两级 ID
│   └── cli.py                         # build-base / build-custom / check-feature
│
├── backtest_engine/
│   ├── __init__.py
│   ├── config.py                      # 独立 6 键 schema + SafeLoader + redact()
│   ├── duckdb_util.py                 # 独立 open_duckdb(read_only=True) + file_lock() (msvcrt)
│   ├── yaml_rules.py                  # 注入 valid_columns、SafeLoader、投影列、did-you-mean
│   ├── signals.py                     # 向量化二值求值（t=0 防绕回）+ signal_warnings
│   ├── matcher.py                     # 前置断言 + DatetimeIndex.as_unit("us").asi8 游标
│   ├── metrics.py                     # 有限性断言、-0.0 归零、overall/by_direction/by_year/by_symbol
│   └── runner.py                      # run-train / run-blind（--direction --run --strategy）
│
├── strategy_search/
│   ├── README.md
│   ├── prompt.md                      # 固定返回格式 + 禁词/CoW/PyYAML + 多孤岛约定
│   ├── pack_web.py                    # --direction --run [--last] [--out]
│   ├── unpack_web.py                  # --direction --run --input（绝不执行 .py，禁被禁词）
│   ├── run_gemini.py                  # --direction --run --iter [--model]（env 读 key）
│   ├── _drafts/.gitkeep               # [.gitignore + OCI] 全局共享
│   ├── custom_features/.gitkeep       # [.gitignore + OCI] 全局共享
│   ├── directions/.gitkeep            # [.gitignore + OCI] <direction>/<run_id>/{strategies,reports,trials.jsonl,notes.jsonl}
│   └── catalog.yaml                   # [.gitignore + OCI] 全局共享（build 生成）
│
├── scripts/
│   ├── oci_backup.py                  # 【Stage 4.5 必做】仅 4 项核心资产备份恢复（跳过 *.lock）
│   ├── profile_check.py               # 【可选】薄封装只读诊断
│   └── canary/                        # Git 内灾备验收 canary 策略与参考 JSON（1e-12）
│       ├── canary_eurusd.yaml
│       └── canary_expected.json
│
└── tests/
    ├── conftest.py                    # RealHomeInTests + 4 项核心资产元数据快照 + make_raw_1m()
    ├── test_boundaries.py             # 6+1 条静态边界断言（tmp_path 自检变红）
    ├── test_data_layer.py             # Layer 1 契约与单测（含 INV-L1、build-base/build-custom）
    ├── test_backtest_engine.py        # Layer 2 契约与单测（含 INV-L2、PERIODS 跨层断言）
    └── test_strategy_search.py        # Layer 3 契约与单测（含 INV-L3、多孤岛隔离）
```

### 2. 仓库外部隔离目录（Windows，项目总盘预算 D 盘 `175G`）

```text
D:\quant_data\
├── config.yml                         # oci + paths（全 6 键）
├── raw_parquet\                       # 历史 1m Parquet（~2–5 GiB）
├── wide_parquet\
│   ├── default_5m.parquet             # 7y snappy ~90 GiB（build-base 预检后删旧直写）
│   ├── default_1h.parquet             # 7y snappy ~4–6 GiB
│   ├── custom_5m.parquet              # 仅 custom_5m + 已对齐 custom_1h_1h（~1–3 GiB，.tmp 替换）
│   ├── custom_1h.parquet              # 仅 custom_1h 裸名
│   ├── BASE_BUILD_ID                  # 12 位小写 hex，无尾空白
│   ├── CUSTOM_BASE_BUILD_ID           # custom_* 依赖的 BASE_BUILD_ID
│   ├── BUILD_ID                       # 复合 12 位小写 hex，无尾空白
│   ├── build.lock                     # msvcrt.locking companion 锁文件
│   ├── custom_promote.lock            # check-feature 晋升独占锁（不放 custom_features/）
│   └── duckdb_tmp\
├── duckdb\                            # train.duckdb、blind.duckdb（只存 VIEW）
├── blind_reports\                     # 人工盲测报告与 --dump-trades CSV
└── _probes\                           # Stage -1 Windows 专项探针记录
```

### 3. `.gitattributes` 与 `.gitignore` 定稿模板

```gitattributes
* text=auto eol=lf
*.py text eol=lf
*.md text eol=lf
*.yaml text eol=lf
*.yml text eol=lf
*.jsonl text eol=lf
*.json text eol=lf
*.toml text eol=lf
requirements.lock text eol=lf
*.ps1 text eol=crlf
```

```gitignore
# Python / tooling
__pycache__/
*.py[cod]
.venv/
.pytest_cache/
.ruff_cache/
.mypy_cache/

# Local secrets & data
.env
config.yml
*.parquet
*.duckdb
*.duckdb.wal

# strategy_search 4 core assets (ALL backed up to OCI, never committed to Git)
strategy_search/_drafts/*
!strategy_search/_drafts/.gitkeep
strategy_search/custom_features/*
!strategy_search/custom_features/.gitkeep
strategy_search/directions/*
!strategy_search/directions/.gitkeep
strategy_search/catalog.yaml
```

> `requirements.lock` 必须入 Git；`*.lock` 运行时锁文件均在仓库外 `wide_parquet\` 或已被 `strategy_search/directions/*` 忽略，无需全局 `*.lock`。

---

## 二、全局施工与隔离纪律

1. **红→绿→边界→提交**：新增关键测试先变红（`pytest.raises(..., match=...)`）→ 最小实现至绿 → `Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue; pytest` + `tests\test_boundaries.py` → 隔离冒烟 → **单层 `git commit`**。
2. **`QUANT_CONFIG` 与 `pytest` 解耦**：严禁全局持久设置 `QUANT_CONFIG`；跑 CLI 时用 PowerShell `try { $env:QUANT_CONFIG = "..."; python -m ... } finally { Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue }`。
3. **冒烟隔离**：触发 `build-base`/`build-custom`/`check-feature(PASS)` 的手工冒烟，必须用 **scratch clone + 临时 `QUANT_CONFIG` 四目录 + 合成数据或 2 品种 `< '2025-01-01'` 子集**（`build-*` 须先在 scratch 工作分支做本地 WIP commit）。严禁在 `config.yml` 加 `symbols` 键或向 CLI 暴露 `workspace_root`。
4. **Windows 防占用并发**：**`build-base` / `build-custom` 严禁与 `run-train` / `run-blind` 或 DBeaver/资源管理器预览并行**（`WinError 32`）；`subprocess.run(..., text=True)` 一律显式 `encoding="utf-8"`。
5. **脱敏纪律**：所有输出严禁打印真实 2025+ 行情值/时间戳、真实 `objectstorage` 明文 URL；构建进度走 `stderr`（仅 symbol 名与计数）。

---

## 三、分阶段施工顺序与验收判据

### Stage -1（精简 Windows 专项版，复用旧仓已签字 TA-Lib 结论）

> **无需重跑** 250 个 TA-Lib 函数行为探针（旧仓 `v2.5.5` 已完成 33 项排除表签字与 21 品种压测，详见下方已核定备忘）。本 Stage 仅补 4 项 Windows 必验项：

1. **纯净 Windows Python 3.12 `requirements.lock`**：新建 `.venv`（`py -3.12 -m venv .venv`）→ 只装运行时（`duckdb`、`pyarrow`、`numpy`、`pandas`、`pyyaml`、`TA-Lib`）→ `pip freeze` 产出 LF 编码 `requirements.lock`（禁 dev/`file://`/`-e`/`tulipy`/`pandas-ta-classic`/`truststore`/`filelock`）→ 再装 dev 工具（`pytest`、`ruff`、`mypy`）→ 记录 SHA-256。
2. **DuckDB 2.0.1 Windows 专项探针**（在 `D:\quant_data\_probes\` 独立临时库执行，禁开正式 `duckdb\`）：
   - 验证 `.as_posix()` 路径在 `read_parquet`、`read_text`、`glob` 下正常（含 `BUILD_ID` 缺失/0 字节/尾 `\n`/`\r`/`\t`/13 位/大写/多行全部拦截）；
   - **必测空 `EXCLUDE`**：当 `custom_5m.parquet` 仅含 `(symbol, ts)` 2 列（0 行）时，`SELECT d.*, c.* EXCLUDE (symbol, ts) FROM read_parquet(d) d LEFT JOIN read_parquet(c) c ON d.symbol = c.symbol AND d.ts = c.ts` 是否正常执行（记录结果，决定是否启用 `INTERFACES.md §二.1` 兜底规则）；
   - 核验 `LEFT JOIN` + `WHERE d.ts >= ... ORDER BY d.ts` 与 `con.execute(sql, [sym]).to_arrow_table()` 投影下推耗时与行序。
3. **`msvcrt.locking` 与开发者模式探针**：双进程实测 `file_lock()` 非阻塞快退、阻塞等待释放、进程强杀自动释放；确认 `Path.symlink_to()` 与 `_winapi.CreateJunction` 均无需提权可正常创建与识别（`is_symlink()` / `is_junction()`）。
4. **正式 `raw_parquet\` 体检 +（若存在）`blind.duckdb` 只读打开兼容性检查**（由人工执行，仅贴脱敏汇总与计数，禁查 `blind.duckdb` 数据行）。
- **已核定库行为备忘（沿用旧仓实测，避坑直查）**：
  - TA-Lib 0.8.4：无 `abstract`、`__ta_version__` 为 `bytes`、`CDL*`/`SUPERTREND`/`FRACTAL` 返回 `int32`、`FRACTAL` 值域 `[0.0, 100.0]`、33 项排除已冻结（217 函数 / 827 组合 / 1,027 列）、`t3_240` `lookback=1434`、21 品种 `h1_2020` 最短 `HK33_HKD`（2,041 根）。
  - DuckDB 2.0.1：`read_text()` 仅 `AS t`、无 `file_exists`（用 `glob()`）、`trim()` 不剥 `\r/\n/\t`、空文件返 `''`、`ASOF` 末尾必加 `ORDER BY m.ts`、`con.execute(sql, [p]).to_arrow_table()` 传 list、`SUM(double)` 对物理顺序敏感、`memory_limit='24GB'`（SI 24GB 显示为 `22.3 GiB`）。
  - pandas 3.1.2：`Series.as_unit` 不可用（用 `DatetimeIndex.as_unit("us").asi8`）、CoW 恒开勿引 `copy_on_write`、链式赋值静默失败。
  - pyarrow 27.0.0：逐列 `pa.array(..., mask=np.isnan(arr))`、`ns` 先查 `% 1000`、清 pandas metadata。
  - PyYAML 6.0.5：`<<` 按 `tag:yaml.org,2002:merge` 拦、`1e-5` 须写 `1.0e-5`、`12:30` 须加引号、列表内重复键必拦。
  - mypy 2.5.0：三层 override 并列 `ignore_missing_imports = true` 与 `disable_error_code = ["import-untyped"]`。
  - **Windows Stage -1 已收口（2026-12-30，Py 3.12.10，`requirements.lock` SHA-256：`fbb0fd6536f4795ceaa4c8c84e0d01ecd0ab6f2eae0e9adec10e79c2fd734aef`）**：
    - `EMPTY_EXCLUDE_SUPPORTED=True`：DuckDB 2.0.1 原生支持空 `custom_5m.parquet`（仅 `symbol`/`ts` 2 列 0 行）时的 `c.* EXCLUDE (symbol, ts)` 两表 `LEFT JOIN`，不触发 `INTERFACES.md §二.1` 兜底规则。
    - 宿主 DuckDB 默认 `TimeZone` 为 `'Australia/Sydney'`，`SET TimeZone='UTC'` 生效；`msvcrt.locking`（含强杀 `0.000s` 自动释放）与开发者模式 symlink / NTFS Junction（`is_symlink`/`is_junction` 互斥）均 PASS。
    - 读 3 个 ID 文件必须用 `path.read_bytes().decode("utf-8")`（Python 3.12 `Path.read_text()` 不支持 `newline=`，默认通用换行会吞 `\r`）。
    - DuckDB 2.0.1 `con.execute(sql, [sym]).to_arrow_table()` 会打印无害 extra-copy `UserWarning`；严禁为消 warning 退回字符串拼 `sym`（Stage 3c 可测 `con.sql(sql, params=[sym]).to_arrow_table()`，不行则保留参数化 `con.execute`）。

---

### Stage 0：骨架 + `.gitattributes` + 边界允许矩阵 + 护栏 + Config

- **新建**：`.gitattributes`、`.gitignore`、`pyproject.toml`、`README.md`、`data_layer/{__init__,constants,config}.py`、`backtest_engine/__init__.py`、`strategy_search/{_drafts,custom_features,directions}/.gitkeep`、`tests/{conftest,test_boundaries}.py`（验证 `requirements.lock` 不重建）。
- **边界允许矩阵**（`tests/test_boundaries.py` 7 条规则，同 `INTERFACES.md §一.1`；`tmp_path` 自检变红）。
- **验收判据**：`git check-ignore -v requirements.lock` exit 1；`requirements.lock` 无禁包/dev/`file://`/`-e`；`conftest.py` 护栏（假 `D:\quant_data\config.yml` 必 raise）+ 4 项核心资产元数据快照；`config.py` 测未知/缺失/重复键/anchor/alias/merge `<<`/保留词/`from None`/`redact()` JSON 往返/`is_symlink()`/`is_junction()`/Windows 盘符绝对路径；`pyproject.toml` mypy 规则仅限三层 override。
- **实物核验**：贴 `git check-ignore`、`requirements.lock` 禁包检查与 `sha256`、`redact()` 往返与 `pytest` 汇总。

---

### Stage 1：`data_layer/` 基础管道（含 `msvcrt` `file_lock`）+ `make_raw_1m()`

- **新建**：`data_layer/duckdb_util.py`（`open_duckdb` + `file_lock` + `_quote_*`）、`data_layer/validate_raw.py`、`data_layer/aggregate.py`；`tests/conftest.py` 增 `make_raw_1m()`（可从旧仓直接搬迁纯逻辑并适配 Windows 路径与 UTF-8）。
- **验收判据**：`volume` 判定矩阵、乱序 `1m` + `threads=4` bit-equal、第二文件缺列必 fail、重复/倒序/非零填充文件名按 `min_ts` 排定、非 UTC/脏 `ns`/非法 `symbol`/跨侧报价/真平盘/末尾未满桶/空表 schema、`_quote_literal` 反斜杠与 POSIX `/` 往返、**`SET TimeZone='UTC'` 独立验证 + tz-aware UTC `2020-06-30T23:55Z` 不漂移**（不再依赖 POSIX `TZ=` 环境变量）、`file_lock` 双进程非阻塞快退与阻塞释放/强杀自动释放、symlink 与 NTFS Junction 双拒绝、2 品种 `< '2025-01-01'` 冒烟。
- **实物核验**：`make_raw_1m()`（`mid` 偏离 `(bid+ask)/2`）+ 2 品种片段行数、连续 3 根 `5m` + 2 根 `1h` 对照及末尾裁剪差值。

---

### Stage 2a：`data_layer/talib_registry.py`（可直接从旧仓搬迁）

- **验收判据**：`EXCLUDED` 恰 33 项、保留 217 函数 / 827 组合 / 1,027 列；`MACD` 12 / `STOCH` 12 / `ULTOSC` 2；全列名 `[a-z][a-z0-9_]{0,63}` 无 `.` 非保留词非 Windows 保留设备名；32 多输出精确索引映射；`warmup_bars >= 实测 lookback`（`t3_240 >= 1434`）；全条目右端截断 + `×10` 因果测试；6 组对抗场景 `0 inf`；`FRACTAL` 触发 `100.0`。

---

### Stage 2b：静态 Gate 1/2 + `features.py`（两层拆分）+ `build.py`（双命令）+ `cli.py`

- **新建**：`data_layer/gates.py`（Gate 1/2，含 Windows 保留设备名与 `is_junction()`）、`data_layer/features.py`（`build_default_features()` + `build_custom_features()`，去掉 `import resource`，仅 `time.monotonic()` 计时 + 计数日志）、`data_layer/build.py`（`run_build_base()` + `run_build_custom()` + `BASE_BUILD_ID` / `CUSTOM_BASE_BUILD_ID` / `BUILD_ID`）、`data_layer/cli.py`（`build-base` / `build-custom`）。
- **验收判据**：
  - Gate 1/2 全部红例（含 `blind` 注释、`empty`、`memmap`、`MAXINDEX`、`cumsum`、`resample`、`shift(-1)`、`ewm(adjust=True)`、`0x1f`/`on`/`con`/`nul`/`com1`、symlink/junction）；
  - `build-base` 预检失败（`lock`/`git`/空 raw/坏 schema/Gate 1）保留全部旧产物；写入阶段失败删除 3 ID 文件且无假 `BUILD_ID`；成功后生成 4 Parquet（`default_5m`/`default_1h`/`custom_5m`/`custom_1h`）+ 3 ID 文件（无尾 `\r`/`\n`）+ `catalog.yaml`（含 `base_build_id` & `build_id`）；验证 `default_5m` **无** `.tmp` 残留（去双副本）；
  - `build-custom` 仅投影读取 `default_*`（monkeypatch `validate_raw`/`aggregate`/`talib` 断言**零调用**！）；预检/写 `.tmp` 失败保留旧 `custom_*` 与旧 `BUILD_ID`；提交失败确保 `BUILD_ID` 不存在；验证 `default_5m`/`default_1h` `st_ino`/`st_mtime_ns`/`st_size` **完全不变**且 `BASE_BUILD_ID` 不变、复合 `BUILD_ID` 必变；验证 `catalog.yaml` 元数据不一致时快退并提示重跑 `build-base`；
  - `ASOF` epoch oracle（`default_1h` 与 `custom_1h` 均验证 `00:50`/`00:55`/`01:00` 边界及物理 `ORDER BY ts`）；`NaN -> NULL`、`inf` 不掩码且定位 `feature_name + symbol`；`blind.duckdb` 分支 A 保留 `inode`/`mtime`；`build-base`/`build-custom` 严禁 `--par-url`/`--token`（exit 2 无 `objectstorage`），stdout 严格 7 键 JSON。
- **实物核验**（scratch clone 本地 WIP commit + 临时四目录，2 品种合成）：贴 `build-base` 与 `build-custom` 原始 7 键 JSON、`repr()` 三 ID 文件、`pyarrow` schema 与 `null_count > 0`、`00:50/00:55/01:00` 跨整点 3 行样例、`custom_5m` 无冗余基础列断言。

---

### Stage 2c：Gate 3/4（纯 Windows 子进程）+ `check-feature` + `L1-a` → `L1-b`（`G0`）

- **补充**：`data_layer/gates.py`（Gate 3/4：`subprocess.run(timeout=30)` + 最小 env 白名单 + 单线程 BLAS，无 `resource`/`RLIMIT_AS`/`/proc`/`MALLOC_ARENA_MAX`，`encoding="utf-8"`）、`data_layer/cli.py`（`check-feature` 4 键 JSON）。
- **验收判据**：8 个正例全 PASS 自动移入全局 `custom_features/`；常数列/bool/warmup 后 `NaN`/`inf`/前视 z-score/`insufficient_sample`/`blind` 注释/`resample`/CoW 陷阱/同名/坏名（含 `con`/`nul`）/symlink/junction 全拒；`print()` 污染不破 JSON；**`INV-L1`（新增 1 `5m` + 1 `1h` 后仅跑 `build-custom`）**：`default_*.parquet`、`BASE_BUILD_ID`、`blind.duckdb`（`inode`+`mtime`）全不变，旧列逐列 bit-equal，`CUSTOM_BASE_BUILD_ID == BASE_BUILD_ID`，`BUILD_ID` 必变；`build-custom` 对 `custom_features/` 仅重跑 Gate 1/2 + 未抽样标的 `0 inf` 定位。
- **→ 执行 `L1-a` 独立黑盒验收（`LAYER_ACCEPTANCE.md §二`），通过即由人工打 `layer1-v1.1`（最新封板 tag）。**
- **→ [已完成 `G0`] `layer1-v1.1` 21 品种 `build-base`（`build_base_20261231T233714Z.log`，耗时 ~3h26m，`TMP_COUNT=0`，D 盘剩 `355.51 GiB`）：`BASE_BUILD_ID=CUSTOM_BASE_BUILD_ID=c0b3a6c56b8e`、`BUILD_ID=f40e3d1d808e`、`default_5m=81.358 GiB`、`default_1h=6.405 GiB`、`train.duckdb` `6,561,835` / `551,067` 行且首根 `ema_240` 与 `adx_120_1h` 全 0 NULL。**

---

### Stage 3a / 3b / 3c：`backtest_engine/` → `layer2-v1.0`

- **Stage 3a**（`yaml_rules.py` + `signals.py`）：同旧规范（禁重复键/anchor/alias/merge `<<`/保留词/Windows 保留设备名/未注册特征 `did-you-mean`/投影列无 `SELECT *`/`PERIODS × max_hold_bars` 跨层测试/`t=0`/`NaN -> False`/`signal_warnings`）。
- **Stage 3b**（`matcher.py` + `metrics.py`）：同旧规范（golden slice、镜像对称、`system_stop` vs `stop_loss`、`hold_bars==1`、退出抑制重入、末根 `eod_close`、4 种 `exit_ts`、`-0.0`/`-1.0`/`>709`/PF/Sharpe/`by_year` 重置 `C_0=0`/`stop_hit_rate`）。
- **Stage 3c**（`config.py` + `duckdb_util.py` + `runner.py`）：
  - 独立 `config.py`/`redact()` 对拍；独立 `duckdb_util.py`（`read_only=True`、`UTC`、`file_lock()` `msvcrt.locking`）；
  - **三 ID + `build_meta` 严格无条件校验**（`BUILD_ID`/`BASE_BUILD_ID`/`CUSTOM_BASE_BUILD_ID` 均不做 `.strip()`，校验 `[0-9a-f]{12}`、`build_meta == BUILD_ID`、`CUSTOM_BASE_BUILD_ID == BASE_BUILD_ID`）；
  - **`--direction <dir> --run <run_id> --strategy <filename.yaml> --iter <n> --hypothesis "<text>"`**（硬拒 `--track-id`/`--out-report`/`--attribution`/`--dump-trades`/`--par-url`/`--token`）；报告落 `directions/<dir>/<run>/reports/iter_{iter:04d}.yaml`（`open('x')`）；`msvcrt.locking` 锁 `trials.jsonl.lock` 追加 `trials.jsonl`（POSIX `/` `report_path`）；**双孤岛并行互不碰撞**；
  - `run-blind` 接收 `--direction --run --strategy --out-report [--dump-trades]`（输出锁死 `blind_reports_dir`，绝不写任何 `trials.jsonl`）；
  - 真机冒烟（前置：`G0`）：scratch clone + 一次性 `--direction smoke_dir --run smoke_01` 只读真实 `train.duckdb` 跑 `5m`、`1h`、引 `*_1h` 的 `5m`、以及 `5m` 裸引 `1h` 列报错（另验 1 次自定义特征回测），确认真实资产未变。
- **→ [已完成] 多 AI 独立黑盒审计 + Round 1/2 修复 + `L2-10` 真机冒烟（`5m` 5.72s / `1h` 1.81s / `5m+_1h` 8.37s / 坏列 `rc=1`，`ASSETS_UNCHANGED=True`）+ 全量 `439 passed, 0 skipped` → 已打 `layer2-v1.0`（`29b3661`）。**

---

### Stage 4a（当前）/ Stage 4b：`strategy_search/` 多孤岛极简脚本与闭环

> **2027-01-02 拆分定稿**：**Stage 4a** 先完成手动 Web AI 闭环（`prompt.md` + `pack_web.py` + `unpack_web.py` + `strategy_search/README.md` + `tests/test_strategy_search.py`）：运行时现场无损压缩 54.5 KB `catalog.yaml` 为 ~6–7 KB 语法表（`--catalog compact|full|none`、`--feedback`、`--draft`）、临时文件落 `$env:TEMP\rei_web\`（不改 `.gitignore`）、行级哨兵协议（非围栏、非 JSON）、禁词表写在 `prompt.md` 由 `unpack_web.py` 运行时读取、孤儿安全 `next_iter = max(reports, trials) + 1`、`unpack_web` 预校验后以 `msvcrt` 锁代写事后归因 `notes.jsonl`（支持 `--overwrite-draft`/`--overwrite-strategy`）、仅打印不含禁词的 `Run-Train`/`Check-Feature` 安全单引号命令。**Stage 4b**（L3 封板前）：补 `run_gemini.py`（~100 行纯 stdlib `urllib.request`，key 走请求头 `x-goog-api-key` + mock 单测）。

- **新建**：`prompt.md`（固定 Web AI 返回格式、禁词/CoW/PyYAML、`directions/<direction>/<run_id>/` 多孤岛约定、人工统一跑 `build-custom`）、`pack_web.py`（`--direction --run [--last] [--out]`）、`unpack_web.py`（`--direction --run --input`，策略写该 run `strategies/`、特征草稿写全局 `_drafts/`，拒穿越/盘符/保留名/symlink/junction，绝不执行 `.py`，禁含被禁词）、`run_gemini.py`（`--direction --run --iter [--model]`，env 读 key，单测 mock）、`README.md`。
- **验收判据**：`INV-L3`（非法路径/保留名/symlink/junction 全拒、不执行 `.py`、合法写入幂等）；跨孤岛零串读（`pack_web.py --direction a --run r1` 不含 `b/r2` 报告）；缺 `catalog.yaml`/报告显式报错；三固定脚本零 `QUANT_CONFIG`/`config.yml`；在 scratch clone + 临时四目录跑通 `_drafts/` → `check-feature` → `build-custom` → `directions/demo/r1/strategies/` → `run-train` → `notes.jsonl` 闭环。

---

### Stage 4.5（必做）：`scripts/oci_backup.py` + `scripts/canary/` + 日常 `.ps1` 短命令（`data`/`backtest`/`blind` 二次确认/`backup`/`check`）

- **精确 4 项白名单**：`_drafts/`、`custom_features/`、`catalog.yaml`、`directions/`（`followlinks=False`，拒 symlink/junction/`.parquet`/`.duckdb`/`.duckdb.wal`，自动跳过 `*.lock`、`.gitkeep` 与 `__pycache__/`）；归档各 run `trials.jsonl` 前持同目录 `trials.jsonl.lock` 的短时 `msvcrt.locking` 排他锁；归档必含 POSIX `/` 相对路径 `manifest.sha256`；恢复必传 `--to <dir>`（非空拒覆除非 `--force`），按 `.partial` → `testzip()` → 验 `manifest.sha256` → 仅落盘 4 项白名单且默认不覆已有文件；`401/403` 快退；全输出经 `redact()` 脱敏（`objectstorage` 计数为 0）；`scripts/canary/` 放 1 条 canary 策略与参考 JSON（`1e-12` 相对容差）。

---

### Stage 5：干净 Windows Py3.12 venv 校验（替代 GitHub Actions CI）+ 可选 `profile_check.py` → `layer3-v1.0`

- **CI（`.github/workflows/ci.yml`，`runs-on: windows-latest`）**：干净 Windows Python 3.12 venv 按 `requirements.lock` 装运行时 → 装 dev 工具 → `pip check` + `ruff` + `mypy` + 卸载 `QUANT_CONFIG` 跑 `pytest -v -rsxX --junitxml=$env:TEMP\pytest.xml`（`if: always()`，`skipped=0`）。
- **→ CI 全绿后执行 `§L3` 独立黑盒验收（`LAYER_ACCEPTANCE.md §四`），通过即由人工打 `layer3-v1.0`。**

---

## 四、正式搜索启动前 4 条硬卡点

1. Windows Stage -1 四项探针完成（`requirements.lock` SHA-256 已登记、空 `EXCLUDE` 行为已实锤、`msvcrt.locking` 跨进程与开发者模式 symlink/junction 确认通过、正式 `raw_parquet\` 体检通过）；
2. **[已完成]** 21 品种 `build-base`（`L1-b` 基线 `G0`）跑通、`BASE_BUILD_ID=c0b3a6c56b8e` / `BUILD_ID=f40e3d1d808e`、D 盘剩余 **`355.51 GiB`**；
3. `layer1-v1.1` ✅、`layer2-v1.0` ✅、`layer3-v1.0`（含 Stage 4a/4b + OCI 4 项备份恢复 + canary 验活）待封板；
4. 干净 Windows Py3.12 venv（本机不跑 GitHub Actions CI）全绿通过 `pip check` + `ruff` + `mypy data_layer backtest_engine strategy_search` + `pytest`（`skipped=0`），且 L1/L2 封板 tag 路径限定 diff 为空。