# 系统架构与工程决策清单（含 Negative List）

> **版本**：`v4.1.0`（2027-01-01，对齐封板 `layer1-v1.1` 实现细节 + 冻结 Layer 2 契约空白 `C02`/`C03`/`C06`）
>
> **状态**：正式封板（`data_layer/` 已封板至 `layer1-v1.1` 且 `G0` 就绪；`backtest_engine/` 已封板至 `layer2-v1.0`；2027-01-02 同步 Stage 4a/4b 与 Stage 5 实施口径）
>
> **核心结构**：单 Repo 三子目录（`data_layer/` + `backtest_engine/` + `strategy_search/`）+ 仓库外运行时隔离目录（单 OS 账号、纯 Windows 10/11、21 品种、64GB RAM / 175G 项目专用 D 盘空间）

## 一、顶层架构与全局约束

1. **三层硬解耦与单向接口访问**

   系统采用**单 Repo 三子目录**组织，严格拆分为**数据基座（`data_layer/`）**、**回测引擎（`backtest_engine/`）**、**策略搜索引擎（`strategy_search/`）**三层，接口是层间唯一通道（子模块内部不设抽象基类/工厂接口）：

   * **Parquet 对回测层与搜索层严格不可见（读禁止）**：Parquet 是数据基座内部存储格式，回测层与搜索层严禁传 Parquet 路径、扫描数据目录或读取底层行情/特征 Parquet。（唯一例外：回测引擎仅在人工显式调用 `run-blind --dump-trades` 时导出单次逐笔明细 CSV，默认不落盘。）
   * **搜索层不直接连库读行情**：搜索层严禁直连 `train.duckdb` 或 `blind.duckdb`，只能调用固定 Runner `run-train` 提交策略并读取自身 `run` 目录下的 `report.yaml`、查阅全局只读 `catalog.yaml`，以及读取自身策略 YAML、`trials.jsonl`，并维护事后归因 `notes.jsonl`；搜索层严禁读取或触发导出逐笔明细。

2. **AI 作用域边界、单 OS 账号与物理隔离**

   AI 仅存在于**策略与特征生成侧**（生成 `strategy_search/_drafts/` 下的 `.md`/`.py`、`strategy_search/directions/<direction>/<run_id>/strategies/` 下的策略 YAML 及同目录 `notes.jsonl`）。**AI 不参与回测执行过程，不持有 `blind.duckdb` 连接**。`blind.duckdb`、盲测输出、`config.yml` 与原始 Parquet 一律放在仓库外部的隔离目录（如 `D:\quant_data\`）中；回测由固定 Runner 统一执行，且**仅 `run-train`** 由 Runner 独占追加写入对应 `run` 目录的 `trials.jsonl`。

   * **执行机制与权限边界说明**：**坚决不使用 OS 双账号隔离**；项目代码层依赖 Runner 与 `data_layer` 的路径白名单 + symlink/junction 校验 + Windows 保留设备名拦截、`tests/test_boundaries.py` 静态导入/边界测试、`tests/conftest.py` 禁碰真实目录护栏，以及一次性子进程执行自定义 `compute(df)`。单 OS 账号且具备终端权限时，仓库静态扫描**无法技术阻止** AI 会话直接从命令行打开外部文件，因此“AI 会话禁读 `blind.duckdb` 数据行”须同时依赖 **AI 工具授权配置 + 人工纪律**（`run-train` 硬锁 `train.duckdb`；`run-blind` 为人工入口）。

3. **复用 OCI PAR URL 数据，原始 `mid_*` 直用**

   历史 `1m` 原始行情（含 `bid_*`、`ask_*`、`mid_*` 与 `volume`）直接复用 OCI PAR URL 中的既有归档数据，不重新向交易接口拉取历史；`5m` / `1h` 统一由 `1m` 直接聚合生成（**直接使用原始 `mid_*`，不以 `(bid+ask)/2` 重算**）。v1 中 **`1m` 数据仅作为归档与重采样源**，不用于盘中撮合或 SL/TP 优先级判定。

4. **纯 Windows 单平台基线、配置收口、时区锁定与脱敏**

   * **纯 Windows 单平台**：仅支持 **Windows 10/11、Python `>=3.12,<3.13`**（开发者模式已开启，不维护 Linux/POSIX 兼容层；若配置 CI 则跑 `windows-latest`）。严禁使用 `fcntl`、`os.O_NOFOLLOW`、`resource`、`/proc`、`MALLOC_ARENA_MAX`。
   * **文件锁**：统一使用 Windows 标准库 **`msvcrt.locking`** 对独立 companion `.lock` 文件第 0 字节加内核级锁（进程崩溃自动释放，零第三方依赖）。
   * **编码、换行与路径安全**：仓库配 `.gitattributes` 锁定代码/文档/`requirements.lock`/YAML/JSONL 为 LF；所有文件读写与 `subprocess.run(..., text=True)` 强制 `encoding="utf-8"`，写出强制 `newline="\n"`；所有路径校验同时拒绝 `is_symlink()` 与 `is_junction()`（NTFS 联接）并 `resolve().is_relative_to(...)`；所有标识名（`direction`、`run_id`、`strategy_id`、`feature_name`、`outputs`、文件名主干）满足 `[a-z][a-z0-9_]{0,63}` 且排除 PyYAML 保留词与 **Windows 保留设备名**（`con`/`prn`/`aux`/`nul`/`com1–9`/`lpt1–9`）；写入 JSONL / `manifest.sha256` / DuckDB SQL 字符串的路径统一用 `.as_posix()` 规范为 `/` 分隔符。
   * **配置与脱敏**：OCI PAR URL 及仓库外路径配置**一律从仓库外 `config.yml` 读取**（拒绝未知键，四目录互不重叠/包含且与 `REPO_ROOT` 隔离，拒 UNC 路径，解析报错必须 `from None`；`OciConfig.par_url` 设 `repr=False`），程序统一通过环境变量 **`QUANT_CONFIG`** 定位该文件绝对路径（如 `D:\quant_data\config.yml`；**`config.yml` 不入 Git**）。仓库内 AI 工作区目录统一基于 `__file__`/仓库根解析（禁依赖 CWD）。**全仓所有 DuckDB 连接强制 `SET TimeZone = 'UTC'`**。所有异常堆栈、日志与报告输出必须经纯函数 `redact()`（大小写不敏感并拆分 `/p/...` 路径段）脱敏为 `<REDACTED_PAR_URL>`；`cli.py` JSON 输出强制 `ensure_ascii=True`。

5. **样本时间隔离（底层连续预热 + 4.5 年训练视图 + 终极盲测视图）**

   * **底层连续存储（`2020-01-01` 起）**：底层 `default`/`custom` Parquet 均从 `2020-01-01` 起连续计算落盘，其中 **H1 2020** 用于 `EMA_240`、`ADX_120` 等长窗口递归指标充分收敛预热。
   * **训练/搜索集（`2020-07-01` 至 `2024-12-31`，4.5 年）**：由 `train.duckdb` 主视图硬编码 `WHERE d.ts >= '2020-07-01' AND d.ts < '2025-01-01'` 暴露（`by_year["2020"]` 仅含下半年）。
   * **终极盲测集（`2025-01-01` 起）**：由 `blind.duckdb` 主视图硬编码 `WHERE d.ts >= '2025-01-01'` 暴露；不设次数上限 `K`，也不在 `config.yml` 硬设 `blind_end`，从 `2025-01-01` 起跑到最后一根完整 bar 尾盘强平（在 `report.yaml` 记录 `actual_start_ts` / `actual_end_ts`）。**结果只给人看，只作二元判断（1. 真实有效 / 2. 过拟合）**。

6. **核心资产 4 项全量走 OCI，一切生成数据既不入 Git 也不入 OCI 备份**

   **全部核心逻辑/研究资产（`strategy_search/` 下的 `_drafts/`、`custom_features/`、`catalog.yaml`、`directions/`，共 4 项；其中 `directions/` 含各方向与各 `run_id` 的 `strategies/`、`reports/`、`trials.jsonl`、`notes.jsonl`）全部 `.gitignore` 严禁入 Git，全部走 `scripts/oci_backup.py` 备份至 OCI**（跳过 `*.lock` 与 `.gitkeep`；细则见 `INTERFACES.md §七.4`）。**一切本地生成或转换的数据（`raw_parquet/`、`default_*.parquet`、`custom_*.parquet`、`train.duckdb`、`blind.duckdb`）全部 `.gitignore` 永不入 Git，且严禁进入 `oci_backup.py` 备份范围。** `raw_parquet/` 由 OCI 既有原始 CSV 归档独立重建（步骤记入 `README.md`）；`config.yml` 不入备份（新机手工引导）；默认表与自定义表由封板 `data_layer/` + 恢复的 `custom_features/` 确定性重算。灾备恢复验收依赖 Git 内 `scripts/canary/` 下的 1 条 canary 策略参考结果（`1e-12` 相对容差）；若 `BUILD_ID` 变更则历史 `trials.jsonl`/`reports/` 原样封存不归一，新搜索另开 `run_id`。

7. **无策略缓存原则、21 品种逐标的处理与 175G 磁盘预算**

   **一个 YAML = 一个策略，回测一次性执行，测过即结束**。系统覆盖 **21 个品种**（64GB RAM / 项目专用 **D 盘 175G**）。7 年期（2020–2026）`snappy` 压缩下稳态总占用约 **99–108 GiB**（`default_5m.parquet` 约 `90 GiB`、`default_1h.parquet` 约 `4–6 GiB`、`raw_parquet` 约 `2–5 GiB`、`custom_*.parquet` 约 `1–3 GiB`、仓库与 `.venv` 约 `2–4 GiB`，每年增长约 `14 GiB`）。为避免 `default_5m.parquet` 双副本在 175G 盘上爆盘，**`build-base` 预检通过后直接删除旧 `default_*` 再写新文件（峰值 ≈ 稳态 ≈ 105 GiB）；高频的 `build-custom` 仅占 1–3 GiB，保留同目录 `.tmp` + `os.replace` 原子替换**。

## 二、第一层：基于 DuckDB 的数据基座（`data_layer/`）

**职责**：收口所有数值计算、时间对齐与隔离访问，通过**固定两层 Parquet（默认层 + 自定义层）**与公开 DuckDB SQL 视图 + 只读 `catalog.yaml` 提供干净、无未来函数的特征数据。

### 1. 原始数据校验、`1m` 聚合、成交量诊断与防未来对齐

* **入库强校验（Fail-Fast，逐文件全量检查）**：逐一校验所有原始 `1m` Parquet 文件 schema（严禁 `union_by_name=true`）——
  * `tz-aware UTC` 剥离为 `tz-naive UTC datetime64[us]`；非 UTC、非时间戳类型、或含亚微秒余数的 `ns` 直接中断；
  * 每个 `symbol` 内按 `file_row_number` `ts` 严格递增；跨文件按各文件 `min_ts` 排定确定性顺序查重叠，`(symbol, ts)` 全局唯一；`symbol` 满足 `re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", symbol)`；
  * 质检 SQL 一律写 `NOT (valid_expr)` 并显式 `IS NOT NULL AND isfinite(...)`（规避 DuckDB 2.0.1 `isnan` 折叠，统一写 `NOT isfinite(...) AND NOT isinf(...)`）：`bid_*`、`ask_*`、`mid_*` 正数有限、仅校验 `ask_open >= bid_open` 与 `ask_close >= bid_close`、三侧各自满足同侧 OHLC；报错统一标识 `raw_file[{idx}]`（不回显含月份文件名）；
  * `volume` 允许 `NULL/NaN`（校验与聚合前将 `NaN` 规范化为 SQL `NULL`），非空值必须 `>= 0` 且有限（`float64`）。
* **非阻断诊断告警（写入 stdout JSON `warnings`，不阻断 `exit 0`）**：统计 `volume IS NULL` 或 `volume == 0` 且价格有变动的行数（不含价格与时间戳）；以及 `custom_all_null` 与 `DATA_START` 边界告警。
* **`1m` → `5m` / `1h` 聚合规范（逐标的执行，禁 `ARRAY_AGG`）**：按 UTC floor 分桶，`ts` 为桶起点；桶内 $\ge 1$ 根 `1m` 即成 bar（禁补空日历 bar，无 `n_bars` 门禁）；`bid_*`/`ask_*`/原始 `mid_*` 强制用 `arg_min(col, ts)`/`arg_max(col, ts)`/`max`/`min` 聚合（先按 `(symbol, ts)` 升序规范化后再 `SUM(double)`）；`volume` 强制 `COALESCE(SUM(volume ORDER BY ts), 0.0)`；每标的各自裁剪末尾未满桶（`ts + 周期 <= max_symbol(1m_ts) + 1min`）。
* **跨周期物化对齐（逐标的内存执行，不设 staleness 上限）**：
  * **默认层（`build-base`）**：逐标的算 `1h` 基础+TA-Lib 帧直写 `default_1h.parquet`；算 `5m` 基础+TA-Lib 帧，在内存用 DuckDB `ASOF LEFT JOIN` 拼入带 `_1h` 后缀的闭合 `1h` TA-Lib 特征列（排除 `1h` 基础 13 列；条件 `(m.ts + INTERVAL '5 minutes') >= (h.ts + INTERVAL '1 hour')`；**SQL 末尾强制 `ORDER BY m.ts`**），逐列 `pa.array(arr, type=pa.float64(), mask=np.isnan(arr))` 后直写 `default_5m.parquet`。
  * **自定义层（`build-custom`）**：因禁止自定义套娃（§五.13），只按列投影读取 `default_1h.parquet` 与 `default_5m.parquet` 中所需的 `symbol, ts` 与 `depends_on` 并集。逐标的算 `custom_1h` 帧写入 `custom_1h.parquet.tmp`（裸名）；在内存中将 `custom_1h` 输出按同一 `ASOF LEFT JOIN`（`ORDER BY m.ts`）对齐到 `5m` 时间戳并加 `_1h` 后缀，连同 `custom_5m` 输出（运行于 `default_5m` 投影列上）一并写入 `custom_5m.parquet.tmp`。如此 **`features_5m` 视图永为轻量 2 表等值 `LEFT JOIN`，回测期间零实时 `ASOF` 开销**。

### 2. 两层 Parquet、VIEW 隔离、`open_duckdb` 与并发约束

* **4 个 Parquet 文件（同在 `wide_parquet_dir`，全 `TIMESTAMP[us]` 无时区、全 `float64`、`snappy`、`row_group_size` 32k–64k、`0 inf`、`NaN` 掩码为 SQL `NULL`）**：
  * 默认层：`default_5m.parquet`（2 键 + 13 基础 + 1,027 TA-Lib 5m + 1,027 TA-Lib `_1h` = **2,069** 列）、`default_1h.parquet`（2 键 + 13 基础 + 1,027 TA-Lib 1h = **1,042** 列）。
  * 自定义层：`custom_5m.parquet`（`symbol, ts` + 全部 `custom_5m` 列 + 已对齐的 `custom_1h` `_1h` 列）、`custom_1h.parquet`（`symbol, ts` + 全部 `custom_1h` 裸名列；仅 `5m` 自定义特征时允许 `custom_1h.parquet` 为 **0 行**）。
  * **0 自定义特征定论（`EMPTY_EXCLUDE_SUPPORTED=True`）**：DuckDB 2.0.1 原生支持空 `custom_*.parquet`（仅 `(symbol, ts)` 2 列 0 行）时的 `c.* EXCLUDE (symbol, ts)` 统一两表 `LEFT JOIN` 视图，无须兜底分支。
* **双独立 DuckDB 入口文件（只存 VIEW，近零体积）**：
  * `train.duckdb`：暴露 `features_5m`、`features_1h`（均 `WHERE d.ts >= '2020-07-01' AND d.ts < '2025-01-01'`）、`build_meta`。
  * `blind.duckdb`：暴露 `features_5m`、`features_1h`（均 `WHERE d.ts >= '2025-01-01'`）、`build_meta`（分支 A：仅首次不存在时创建，常规 `build-base` 与 `build-custom` **均不删除且不写打开**已存在的 `blind.duckdb`；`train.duckdb`/`blind.duckdb`/`catalog.yaml`/`base_meta.json` 均经同目录 `.tmp` + `os.replace` 原子发布，支持半残 `blind.duckdb` 修复；唯一逃生口为 DuckDB 跨主版本格式不兼容时人工删库冷启动重建）。
* **Windows 文件占用互斥**：Windows 下打开的文件不可被 `os.replace`/`unlink`（报 `WinError 32`）。**`build-base` / `build-custom` 严禁与 `run-train` / `run-blind` 或任何外部 DuckDB 查看器并行**；所有连接必须经独立 ~10 行 `open_duckdb()`（`SET TimeZone='UTC'`、资源上限、绝对 `temp_directory`、`_quote_ident`/`_quote_literal`）配合 `with` 关闭。

### 3. 全量 TA-Lib 特征计算与固定参数白名单

* **全量开放与维持原厂口径**：基于原始 `mid_*` 与 `volume` 计算 TA-Lib 指标（`1h` 镜像同集）。**显式排除表以 `INTERFACES.md §二.3` 为唯一事实源**（沿用已签字冻结 33 项：保留 **217** 函数、**827** 组合、`N_5m = N_1h = 1,027`）。不做 `STOCH`/`MFI` 源头掩码，不做 `inf -> NaN` 静默掩码；已知特性写入 `catalog.yaml` 的纯信息性 `hint`。全部数值输出统一强转连续 `float64`（含 `CDL*`、`SUPERTREND` direction、`FRACTAL`）；`CDL*` 离散列 `{-100, 0, 100}` 不受自定义特征 `nunique > 8` 约束。
* **固定离散参数白名单**：周期锁死 **`[6, 12, 24, 48, 60, 120, 240]`**，非周期参数保持原厂默认并固定，以 `data_layer/talib_registry.py`（模块级静态常量字典）为唯一机读来源；展开列名严禁含小数点 `.`。

### 4. 自定义特征接口（`md to py`，全局共享，走 OCI）

* **草稿区防死锁与撤回逃生通道**：AI 只能写入全局 `strategy_search/_drafts/`；`check-feature` 以**单份 `md_bytes`/`py_bytes` 快照**贯穿校验、执行、哈希，过 4 门禁后以独占 `open("xb")` 晋升至全局不可变的 `strategy_search/custom_features/`（持 `wide_parquet_dir\custom_promote.lock`，不放 `custom_features/`；同名拒绝，symlink/junction 拒绝）。**唯一撤回通道**：全量 `build-custom` 在未抽样标的上触发 `0 inf` 失败、运行时异常或全 `NULL`/退化时，经**人工显式签字**后删除问题 `.md/.py`，重跑 `build-custom` 并记入 Git tag message。
* **`META` + 纯向量化单函数契约**：`.py` 只暴露 6 键 `META` 与纯函数 `compute(df)`；`.md` 头部 \`\`\`yaml 围栏块（6 键 + `degenerate_fill` 含非空 `note`）同名 6 键与 `META` 严格相等；**严禁自定义特征套娃依赖自定义特征**（仅允许依赖基础 13 列与内置 TA-Lib 列；`5m` 允许 `*_1h` TA-Lib 列）。

### 5. 双命令构建、并发锁与两级 `BUILD_ID`

* **并发锁**：`build-base` 与 `build-custom` 全程持 `wide_parquet_dir\build.lock` 的 **`msvcrt.locking` 非阻塞排他锁**（遇并发快退）。
* **两级 12 位小写 hex 指纹（写入均无尾随 `\r`/`\n`）**：
  * **`BASE_BUILD_ID`（4 要素）**：`SHA-256(raw_fingerprint_sha256（含每个 raw 文件流式 SHA-256） ‖ git rev-parse HEAD:data_layer ‖ TA-Lib Python 与防御式 C 版本 ‖ requirements.lock sha256)[:12]`；
  * **`BUILD_ID`（2 要素复合）**：`SHA-256(BASE_BUILD_ID ‖ 自定义 .md/.py 文件流式哈希)[:12]`；
  * **`CUSTOM_BASE_BUILD_ID`**：`build-custom` 成功提交时写入，值为其读取的 `BASE_BUILD_ID`，供 `runner.py` 与 `build-custom` 检测两层是否同代。
* **失败语义与落盘顺序（按 175G 盘约束定稿）**：
  * **`build-base`（全量重建，去双副本）**：预检阶段（锁 / `git` 干净检查同时覆盖 `data_layer` 与 `requirements.lock` / `config` / symlink+junction / 删旧前预检：与 `raw_files` 零交集、`disk_usage`、`>=1` 完整 `1h` bar / 全量 `raw_validate` 非空 / `custom_features` Gate 1-2）任一失败时，**保留全部原有产物不动**；预检全过后进入写入阶段，**先删 `BUILD_ID`、`BASE_BUILD_ID`、`CUSTOM_BASE_BUILD_ID`、旧 `default_1h.parquet`、旧 `default_5m.parquet`**，直写新 `default_*` → `merge` 通过后写新 `BASE_BUILD_ID`（原子写入 `base_meta.json`）→ 自动衔接执行 `custom` 构建（`custom_*.tmp` → `os.replace` → `CUSTOM_BASE_BUILD_ID`）→ 原子发布 `train.duckdb`（仅首次创建或修复半残 `blind.duckdb`）→ 原子写 `catalog.yaml` → **最后写复合 `BUILD_ID`**（**若 `BASE_BUILD_ID` 写入后 `custom`/视图/`catalog` 阶段失败，仅删复合 `BUILD_ID`，保留 `BASE_BUILD_ID`** 以解撤回通道死锁；失败清理严格在持锁作用域内且不掩盖原报错）。
  * **`build-custom`（日常快路径，两阶段 `.tmp`）**：预检阶段（锁 / `git` 干净检查覆盖 `data_layer` 与 `requirements.lock` / `config` / symlink+junction / 校验 `BASE_BUILD_ID` 合法且 `git_tree`/`requirements.lock`/`talib_version` 与 `catalog.yaml` 一致 / `custom_features` Gate 1-2）失败时，保留原有产物；仅按投影读 `default_*`（**零重算默认 TA-Lib 注册表，允许已批准自定义特征显式调用 TA-Lib**）并在受控最小环境子进程中执行自定义特征，写出 `custom_1h.parquet.tmp` / `custom_5m.parquet.tmp`、校验 `(symbol, ts)` 与 `default` 严格一致及 `0 inf`（失败删 `.tmp` 并保留原有一致产物）；提交阶段先删 `BUILD_ID` → `os.replace` 替换 `custom_*` → 写 `CUSTOM_BASE_BUILD_ID` →（仅视图需切换时原子发布 `train.duckdb`/首次建 `blind.duckdb`）→ 原子覆写 `catalog.yaml` → **最后写新复合 `BUILD_ID`**。
* **零泄漏报错**：全阶段报错严禁回显真实 2025+ 行情数值或时间戳；`custom_features/` 新列失败精确报 `feature_name + symbol`；`catalog.yaml` 记录 `base_build_id`、`build_id` 及全部元信息（列只增不改）。

### 6. 入库前 4 道强制检查门禁

* **职责总则**：`warmup_bars` 后 `0 NaN` 仅在 `check-feature` 训练样本（Gate 3）中校验；`build-custom` 仅重跑 Gate 1/2 并对全时间段新列断言 `0 inf`。
  1. **Gate 1（单一 `ast.NodeVisitor` + 并列文本预扫描，节点 ≤300）**：拦截源码及注释中 `blind`/`--dump-trades`；采用**顶层模块属性白名单**（`numpy`/`pandas`/`math`/`talib` 复用 `TALIB_REGISTRY`），禁止子模块导入/链式访问（如 `np.ma`/`pd.core`/`numpy.f2py`/`talib.func`/`talib.stream`）、禁止 `import *`/`scipy.signal`；同步查 `visit_ImportFrom` 符号与别名、禁止模块别名重绑定；禁止 `print`/`for`/`while`/帧与生成器逃逸属性/`format_map`/`backfill`/`np.diff` 的 `prepend`/`append`/在 `compute` 内引用 `META`；封禁排除 TA-Lib 函数、危险内置函数、`attr.startswith("_")`、`talib.abstract`/`set_*`、`empty`/`empty_like`/`bfill`/`ffill`/`interpolate`/`roll`/`eval`/`query`/`rank`/`sort_*`/`flip*`/`gradient`/`convolve`/`cum*`/`expanding`/`resample`/`groupby`/`asfreq`/`aggregate`/`random`/`default_rng`/`RandomState`/`seed`/`time`/`now`/`today`/`uuid`/`fromfile`/`io`/`tofile`/`memmap`/`DataSource`/`npyio`/`ctypes*`/`compat`/`sys`/`modules`/`format`/`open_memmap`/`write_array`、`read_*`/`to_*`（豁免 `.to_numpy`/`.to_frame`/`.to_dict`/`.to_list`）、无前缀 NumPy I/O、`fillna(method=...)`、`rolling(center=True)`、`[::-1]`、负数或变量参数 `shift`/`diff`/`pct_change`（位置+关键字+`**kwargs`）。
  2. **Gate 2（契约/模块形状/依赖/参数）**：严格限定 `.py` 模块形状（**仅导入 + 唯一字面量 `META` + 唯一单参 `def compute(df):`**）；`.md` 头部 YAML 用拒重复键/alias/merge `SafeLoader`，6 键与 `META` 严格相等 + `degenerate_fill.note` 非空；`name`/`outputs` 满足 `[a-z][a-z0-9_]{0,63}`、禁 PyYAML 保留词与 Windows 保留设备名、`outputs` 禁 `_1h` 结尾与撞名；`depends_on` 禁套娃与 `ts`/`symbol`；`talib` 周期须显式传入且校验 `PERIODS` 整数字面量（`talib.*` 禁非周期 kwargs）；`ewm` 仅允 `span=<PERIODS>` + `adjust=False`；`shift(k)` 正整数且 `k <= warmup_bars <= 720`。
  3. **Gate 3（纯 Windows 一次性子进程沙箱）**：使用 `python -I -B -X utf8` 隔离模式 + `compile`/`exec`（零 `__pycache__`）、`subprocess.run(timeout=30)`（`build-base`/`build-custom` 执行自定义特征时为受控最小环境子进程、无 `QUANT_CONFIG`、`timeout=60s`、`print` 不破单行 JSON、每次调用 `compute` 均全新 `ns` 并 `pop("META")`、专用 `_SchemaValidationError` 通道严禁回显用户异常原文）+ **最小环境变量白名单** + `OPENBLAS_NUM_THREADS=1`/`OMP_NUM_THREADS=1`/`MKL_NUM_THREADS=1`（**不设 `RLIMIT_AS`、无 `resource` 与 `/proc`**）；`numpy.load(..., allow_pickle=False)` 只读传数；**双标的采样**（`train` 视图内「字母序首标的 + 有效 train bar 最多标的」，去重），自各自 `depends_on` 首次全非 `NULL` 行起取至多 `5000` 行（若 `int(n * 0.3) <= warmup_bars` 报 `insufficient_sample`）；校验索引对齐、全 `float64`（禁 `bool`）、`0 inf`、`warmup_bars` 后 `0 NaN`、每列 `nunique > 8`。
  4. **Gate 4（确定性因果性自检；注：有限切点检验 ≠ 数学证明）**：同一子进程内切点 `[max(1, warmup_bars // 2), int(n*0.3), int(n*0.6), int(n*0.9)]` 去重，执行 `default_rng(20250101)` 小扰动、`× 10.0` 大扰动、`cut > warmup_bars` 截断对比（`build-base`/`build-custom` 含全长奇偶截断复验）；所有切点均须 `NaN` 掩码一致且重叠有限行 `max|Δ| == 0`，`cut > warmup_bars` 强制有限重叠行 `> 0`。

### 7. 特征库清理（v1 关闭）
* v1 关闭自动清理，保证历史策略 100% 可复现。

## 三、第二层：基于 YAML 的回测引擎（`backtest_engine/`）

**职责**：每轮仅开 **1 次**只读 DuckDB 连接（强制 `SET TimeZone = 'UTC'`、`with` 关闭），启动前校验 `BUILD_ID` + `BASE_BUILD_ID` + `CUSTOM_BASE_BUILD_ID` + `build_meta`，按 `symbol` 逐个投影查询引用列（**禁 `SELECT *`**、`WHERE symbol = ? ORDER BY ts`），执行规则解析、零未来撮合与交易统计。

### 1. 完备且极简的紧凑 YAML 规则树
* 可选 `timeframe: "5m" | "1h"`（默认 `"5m"`），`long:` / `short:` 至少启用其一，启用方向 `entry` 与 `exit` 均必填；`symbols` 非空唯一。
* 逻辑仅 `and`/`or`（$\ge 2$ 子节点，无 `not`）；比较仅 `equal`/`greater`/`greater_equal`/`less`/`less_equal`/`cross_above`/`cross_below`；第一操作数必为列，第二操作数可为列或 `int`/`float`（转 `float64`，禁 `bool`/`str`/`None`/`NaN`/`inf`）。
* `cross_above(A, B)`：`A[t-1] <= B[t-1]` 且 `A[t] > B[t]`（`t=0` 或任一含 `NaN` 判 `False`）；`cross_below` 对称；无 Kleene；拒重复键、anchor/alias/merge `<<`、未知字段、历史别名与未注册特征（附 `did-you-mean` ≤3 列）。
* 离散风控白名单：`stop_loss_pct ∈ [0.002, 0.005, 0.01, 0.015, 0.02]`（省略=`0.02` 记 `system_stop`）；`take_profit_pct ∈ [0.002, 0.005, 0.01, 0.015, 0.02, 0.03, 0.05]`；`max_hold_bars ∈ [6, 12, 24, 48, 60, 120, 240]`。
* 复杂度上限：单方向 `entry + exit` 节点 $\le 8$，深度 $\le 3$，单文件 $\le 16\text{KB}$。

### 2. 信号确认、确定性撮合公式与前置断言
* 向量化信号 + 单函数整数时钟游标（`pd.DatetimeIndex(ts).as_unit("us").asi8`，禁对 `Series` 调 `.as_unit`；禁 `Order`/`Position`/`Account` 类、禁 Numba/Cython）。
* 入口断言：`symbol` 非 `None`、`ts` 严格递增唯一、8 报价列正数有限且 `ask_open >= bid_open`、`ask_close >= bid_close` 及同侧 OHLC 合法、`entry_sig`/`exit_sig` 为 1D `bool`。
* 多标的 × 多空独立两态机，成本锁定 **`spread_only`**；当根 close 确认信号 → 下一根开盘成交（`hold_bars = 1` 并立即判 SL/TP）；多头 `ask_open` 入、`bid_*` 出，空头 `bid_open` 入、`ask_*` 出；SL 滑点取 `min(bid_open, P_sl)` / `max(ask_open, P_sl)`，TP 固定 `P_tp`；退出当 bar 抑制重入（`reentry_signal_count` 统计所有触发退出且当根抑制重入的事件，含盘中 SL/TP、`exit_sig`、`max_hold_bars`；仅末根 `eod_close` 不计）。
* **撮合事件优先级（`C03` 冻结）**：① 上根 close `exit_sig` 与下根 open 跳空穿 SL 同刻 → 按 open 成交，**记 `stop_loss`/`system_stop` 优先于 `exit_sig`**；② 盘中 SL 与 TP 同 bar 触发 → **SL 优先于 TP**；③ 末根 bar 同时达到 `max_hold_bars` → **优先记 `max_hold_bars`**（先于 `eod_close`）；④ 显式 `stop_loss_pct: 0.02` 记 `stop_loss`，完全省略止损默认 `0.02` 记 `system_stop`。⑤ 开盘统一 4 步判定（无论是否存在 `exit_sig`，`SPEC-GAP-1A/2B/3B`）：跳空穿 SL → 跳空穿 TP（固定 `P_tp` 记 `take_profit`）→ `pending_exit_sig`（记 `exit_sig`），以上开盘离场均**不加 `hold_bars`**；均未触发才 `hold_bars += 1` 进入盘中 SL→TP→收盘判定。
* `exit_ts` 语义：开盘平仓（`exit_sig`）与盘中触发（SL/TP）记开盘 `ts`；收盘平仓（`max_hold_bars`/`eod_close`）记 `ts + timeframe`。

### 3. 评估输出、精确公式（`C02` 冻结）与 Runner 崩溃恢复（`C06` 冻结）
* 多头 `(P_exit - P_entry) / P_entry`，空头 `(P_entry - P_exit) / P_entry`；统计入口断言 `np.all(np.isfinite(r))`，`-0.0` 归 `0.0`，未舍入 `float64` 比较。
* `total_return_sum`、`total_return_compound`（`1+r<=0` 钳 `-1.0`，`Σlog1p>709` 记 `null`）、`geo_mean_return`（任一笔 `1+r<=0` 或 `Σlog1p(r)>709` → `null`，否则 `expm1(mean(log1p(r)))`）、`win_rate`、`profit_factor`（0/平盘→`null`，无亏有盈→`999.0`，无盈有亏→`0.0`）、`sharpe`（逐笔收益样本标准差 **`ddof=1`**、**不年化**：`mean(r) / std(r, ddof=1)`；`n<2`/全等/`std==0`→`null`）、`max_drawdown_ledger`（与 §五.15 禁复利自洽，基于**加法累计曲线** `C_0 = 0, C_k = Σr_1..r_k`，`DD_k = max(0, C_1..C_k) - C_k`，取最大值）、`max_drawdown_combined`（多标的按 `(exit_ts, symbol, direction)` 确定性合并——`symbol` 升序、`long` 先于 `short`，按同一 `C_0 = 0` 加法台账计算）、`stop_hit_rate`（`(stop_loss + system_stop) / trade_count`，`trade_count == 0` → `null`）；`overall`/`by_direction` 含 `sum(exit_reasons) == trade_count`；`by_year`（按 **`exit_ts` 所在 UTC 年份**归属，每年重置 `C_0=0`）输出 6 核心字段；`by_symbol` 输出 6 核心字段 + `stop_hit_rate`；根节点附非阻断 `signal_warnings`。
* **Runner 多孤岛路径与崩溃恢复（`C06`）**：`run-train` 强制接收 `--direction <dir> --run <run_id> --strategy <filename.yaml> --iter <n> --hypothesis "<text>"`（取代旧 `--track-id`），报告固定写 `strategy_search/directions/<direction>/<run_id>/reports/iter_{iter:04d}.yaml`（`open('x')` 防覆写），再用 **`msvcrt.locking`** 锁同目录 `trials.jsonl.lock` 后追加 `trials.jsonl`（真实 UTC `...Z`，`allow_nan=False`）；stdout `<1KB`。报告 `open('x')` 独占创建后，若追加 `trials.jsonl` 前崩溃则该 `iter` 视作孤儿报告（另开新 `iter`，禁静默覆写）；追加前检查 `trials.jsonl` 非空时末字节必须为 `\n`，若发现半行/非法 JSON 直接拒写报 `internal` 交人工修复。`run-blind` 同样传 `--direction <dir> --run <run_id> --strategy <filename.yaml>` 定位策略，但输出锁死 `blind_reports_dir`，绝不写任何 `trials.jsonl`。
* **不吞异常**：禁宽泛 `except Exception`（受控边界例外见 §五.34）；任一 `symbol` 0 行或全标的失败必须 `exit 1`。

## 四、第三层：多孤岛 AI 策略搜索引擎（`strategy_search/`）

**职责**：采用类似**多孤岛进化计算**的隔离目录组织（`directions/<direction>/<run_id>/`），每个孤岛各自维护 `strategies/`、`reports/`、`trials.jsonl`、`notes.jsonl`，互不干扰、零锁竞争；`_drafts/`、`custom_features/`、`catalog.yaml` 保持全局共享。

1. **三种极简接入方式（零抽象层、平铺脚本）**：Web AI `pack_web.py`/`unpack_web.py`（**Stage 4a** 优先：行级哨兵协议、运行时无损紧凑 catalog、临时交换落 `$env:TEMP\rei_web\`、`unpack_web` 预校验后以 `msvcrt` 锁代写事后归因 `notes.jsonl`）、独立 `run_gemini.py`（**Stage 4b**，纯 stdlib `urllib.request`，在 `layer3-v1.0` 封板前完成）、CLI 工具（模式 c 暂缓，无需专用胶水脚本）。
2. **数据阅读与评估纪律**：直接读结构化 `report.yaml`/`trials.jsonl`/`catalog.yaml`；按 `by_symbol` 覆盖率、`trade_count`、`stop_hit_rate` 综合研判，禁单标的最大值或零交易补 0 等权平均。
3. **追踪机制**：`direction` + `run_id` + `iter` + `directions`（多空启用列表）；事前假设由 Runner 写入本 run `trials.jsonl`，事后归因由 AI 单行追加本 run `notes.jsonl`。
4. **严格边界**：核心 4 项资产全 `.gitignore` 走 OCI；严禁直连数据库、读 `config.yml`/Parquet/逐笔明细；`.py` 源码及注释严禁含 `blind` 或 `--dump-trades` 子串。

## 五、Negative List（共 35 条，严禁擅自触犯）

 1. **禁止跨层读取 Parquet**：回测层与搜索层禁读 Parquet 或调用 `pyarrow`/`read_parquet`（仅 `run-blind --dump-trades` 导出 CSV）。
 2. **禁止 AI 直连数据库、接触回测执行与盲测**：禁直连 DB、禁反喂盲测结果、禁读 `config.yml`/raw、禁 `run-blind` 写 `trials.jsonl`、禁 OS 双账号隔离。
 3. **禁止默认落盘与搜索层读取逐笔明细**：`run-train` 硬拒 `--dump-trades`。
 4. **禁止策略缓存**：禁策略编译/回测结果/LRU 缓存。
 5. **禁止多版本目录、逐指标增量调度与 >2 表动态 JOIN**：禁 `build_<id>/` 切换、禁按单指标增量调度、禁超过两层表的动态 JOIN 扩列。**仅允许**固定两层 Parquet 拆分（`default_*.parquet` + `custom_*.parquet`），由 DuckDB 视图执行固定两表 `LEFT JOIN`；`build-base` 预检通过后删旧直写（适配 175G 盘），`build-custom` 使用同目录 `.tmp` + `os.replace`。
 6. **禁止手写 `meta`、软删除与删 `.py`**：禁 `META` 混入 `direction`、禁软删除或清理时删 `.py`。
 7. **禁止独立密钥系统与代码硬编码密钥**：PAR URL 必须经 `redact()` 脱敏为 `<REDACTED_PAR_URL>`。
 8. **禁止投机性抽象层**：禁 `LLMProvider`/Agent Adapter、抽象基类或工厂接口。
 9. **禁止未来价格宽表**：禁预存未来 N 根 bar 价格变化 Array。
10. **禁止使用低精度 `float32`**：全库报价与特征列统一 `float64`。
11. **禁止参数微调与魔法周期**：周期锁死 `[6, 12, 24, 48, 60, 120, 240]`。
12. **禁止魔改 TA-Lib 默认输出尺度**：不做 `STOCH`/`MFI` 源头掩码；排除名单唯一见 `INTERFACES.md §二.3`（33 项冻结）。
13. **禁止自定义特征套娃**：禁止自定义特征 `.py` 依赖任何自定义特征列（保持两层无 DAG）。
14. **禁止未经声明的 NaN 填充与不完整 bar 状态机**：禁 `n_bars` 门禁、禁 staleness 上限、禁用 `(bid+ask)/2` 重算 `mid_*`。
15. **禁止任何账户、资金与仓位模型**：无本金/保证金/杠杆/仓位/资金加权回撤/绝对金额盈亏/单仓互斥。
16. **禁止 `not`、Kleene 与通道专用配置**。
17. **禁止隐式额外止损与引擎内置裁决**：仅系统级 `2%` 强平，无内置晋级阈值。
18. **禁止额外交易成本与 `1m` 盘中撮合**：锁定 `spread_only`。
19. **禁止自然日历补齐、非 `shift` 未来函数、起点依赖累加与 `scipy.signal`**：禁 pandas 3.x CoW 链式赋值与 Gate 1 全部黑名单调用。
20. **禁止自定义特征输出布尔/低基数信号与原地修改已入库 `.py`**（唯一撤回通道见 §二.4）。
21. **禁止省略 `exit`、空逻辑列表、重复 `symbols` 与未授权风控标量**。
22. **禁止原地修改已入库特征列口径**：`catalog.yaml` 列只增不改。
23. **禁止回测引擎 `SELECT *` 与 `run-train` 接受 `--out-report`/`--attribution`/`--track-id`**。
24. **禁止 PID 文件锁或 `O_CREAT|O_EXCL` `.reserved` 残留锁文件**：Windows 并发互斥（`build` 与各 run `trials.jsonl`）只允许内核级 **`msvcrt.locking`**（companion `.lock` 文件第 0 字节，进程崩溃自动释放）。
25. **禁止运行期 `inspect.getsource` 拼签名，禁止全局可变回调注入**。
26. **禁止一次性代码生成器家族与「一策略一 `.py` 包装脚本」**。
27. **禁止用 Markdown 充当数据库或手搓 `_mini_yaml` 解析器**。
28. **禁止设计 OOS 令牌 / void 状态机 / 多级审批流水线**。
29. **禁止热路径反复开关 DuckDB 连接、禁止 `ARRAY_AGG`、禁止一次将 21 品种×全列宽表全加载进内存**。
30. **禁止 `np.empty` 初始化时序/标志数组，禁止过零指标用相对误差断言，禁止先 `round()` 再比较大小**。
31. **禁止策略 YAML 保留历史别名（一概念一键名：`direction` + `run_id` 取代 `track_id`），禁止第二套统计口径或双语镜像文档**。
32. **禁止凭字节 `size` 跳过 OCI 校验、禁止解压前删旧目录（须先 `testzip()`）、禁止多套 OCI 布局**。
33. **禁止将可选对照库（`tulipy`、`pandas-ta-classic`、`truststore`）或第三方锁库混入 `requirements.lock`，禁止预埋未实现 CLI 参数（如 `--par-url`/`--token`）**。
34. **禁止宽泛 `except Exception`/`except SystemExit` 吞错、禁止未脱敏堆栈透传或输出非法 JSON `NaN`/`Infinity`**（受控边界兜底例外：仅限自定义特征执行边界与 CLI 顶层，且必须按约定协议结构化上报、严禁静默吞错或回显用户异常原文）。
35. **禁止将核心 4 项资产提交进 Git 或使用 `!strategy_search/directions/**` 反包含规则；禁止单标的最大值或零交易补 0 筛选策略，禁止 AI 靠自由文本猜数字**。

## 六、Coding AI 反过度工程硬约束（开工铁律）

1. **沙箱**：纯 Windows 标准库 `subprocess.run(timeout=30)` + 最小环境变量白名单 + 单线程 BLAS（`OPENBLAS_NUM_THREADS=1`/`OMP_NUM_THREADS=1`/`MKL_NUM_THREADS=1`），**不设 `RLIMIT_AS`、禁引入 `ctypes` Job Object/Docker/`RestrictedPython`/常驻进程池**。
2. **TA-Lib 注册表**：`talib_registry.py` 仅允许模块级静态常量字典。
3. **Gate 1**：单一 `≤120 行` `ast.NodeVisitor` + 并列 `≤10 行` 文本预扫描（合计 `≤130 行`）。
4. **静态边界测试**：仅单个 `tests/test_boundaries.py` 直接用 `ast`/`re` 断言。
5. **PAR URL 脱敏与文件哈希**：纯函数 `redact(text, par_url)` + 流式 `hashlib.file_digest()`。
6. **git tree hash**：单行 `subprocess.check_output(["git", "rev-parse", "HEAD:data_layer"], cwd=repo_root, encoding="utf-8")`。
7. **并发文件锁与 DuckDB helper**：`data_layer/`、`backtest_engine/` 各自维护极简 ~15 行 `file_lock()`（`msvcrt.locking`）与 ~10 行 `open_duckdb()`（`SET TimeZone='UTC'` 与资源上限），允许少量重复，禁抽公共包或第三方锁库。
8. **AI 脚本与撮合游标**：三种 AI 接入脚本各自独立平铺（禁基类/模板引擎）；撮合游标单函数遍历 `pd.DatetimeIndex(ts).as_unit("us").asi8` 与报价 NumPy 数组，禁建 `Order`/`Position`/`Account` 类或 Numba/Cython。