# 三层独立黑盒验收与封板卡（`LAYER_ACCEPTANCE.md`）

> **版本**：`v4.1.0`（2027-01-01，对齐封板 `layer1-v1.1` 实现细节 + 冻结 Layer 2 契约空白 `C02`/`C03`/`C06`）
>
> **基准规范**：`docs/DECISIONS.md` (`v4.1.0`)、`docs/INTERFACES.md` (`v4.1.0`)。三层封板（`layer3-v1.0`）后归档。

---

## 一、封板模型与防无限修复铁律

### 1. 代码封板 ≠ 数据世代
- **代码封板（`git tag`）**：`data_layer/` 已封板至 **`layer1-v1.1`**（`4c7d568`，`G0` 已建），`backtest_engine/` 已封板至 **`layer2-v1.0`**（`29b3661`），L3 规划为 `layer3-v1.0`（与契约文档版本 `v4.1.0` 各自独立）；封板后默认只读。
- **数据世代（外部产物）**：`BASE_BUILD_ID`、`CUSTOM_BASE_BUILD_ID`、`BUILD_ID`、`default_*.parquet`、`custom_*.parquet`、`catalog.yaml` 属外部产物。L3 新增特征后调用已封板 L1 的 `build-custom` 生成新 `BUILD_ID`（`BASE_BUILD_ID` 不变）属于正常使用。
- **历史产物纪律**：已落盘的 `directions/<dir>/<run>/reports/*.yaml` 与 `trials.jsonl` 不可变、不重算、不跨 `build_id` 归一化。

### 2. 三条分钟级不变量（合入现有 `pytest`）
- **`INV-L1`**（`test_data_layer.py`）：新增 1 `5m` + 1 `1h` 自定义特征并仅运行 `build-custom` 后，**`default_5m.parquet` 与 `default_1h.parquet`（`st_ino`/`st_mtime_ns`/`st_size` + `BASE_BUILD_ID`）完全不变**，视图中全部旧列逐列 bit-equal，`CUSTOM_BASE_BUILD_ID == BASE_BUILD_ID`，复合 `BUILD_ID` 必变。
- **`INV-L2`**（`test_backtest_engine.py`）：黄金策略 YAML + 固定夹具重复运行，`report.yaml` 除时间戳字段外逐字段 bit 一致。
- **`INV-L3`**（`test_strategy_search.py`）：`unpack_web.py` 非法路径/保留名/symlink/junction 全拒，合法输入写入幂等且绝不执行 `.py`。

### 3. 缺陷四级分级与审计纪律
- 分级：`BLOCK`（违 `[I]`/`[D]` 明写条款 + 条款号 + 最小复现）、`SPEC-GAP`（交人工裁决）、`DATA`（记录不改代码）、`NOTE`（记 backlog 永不阻塞）。
- 审计纪律：干净只读新会话、禁喂开发聊天记录、禁连 `blind.duckdb` 取行、每轮最多 10 条、最多 2 轮（第 2 轮只核原 `BLOCK`）、双硬熔断（同根因 ≥2 次 / 回溯上层 ≥2 次）。
- 机械冻结检查（封板后每次 commit 前结果须为空）：
  ```powershell
  git diff --name-only layer1-v1.1..HEAD -- data_layer/ tests/test_data_layer.py
  git diff --name-only layer2-v1.0..HEAD -- backtest_engine/ tests/test_backtest_engine.py
  ```

---

## 二、`§L1`：`data_layer/` 验收卡（已封板至 `layer1-v1.1`）

> **喂料**：`INTERFACES.md §一–§四、§六`、`DECISIONS.md §二、§五、§六`、本卡 `§一/§二`、`data_layer/`、`tests/test_data_layer.py`、`tests/test_boundaries.py`。

| # | 来源 | 验收项 | 合格标准 |
| :-: | :--- | :--- | :--- |
| L1-1 | `[I-§一.1]` | 边界合规 | 卸载 `QUANT_CONFIG` 后 `pytest tests\test_boundaries.py` 全绿；`tmp_path` 自检能变红；全层无 `fcntl`/`O_NOFOLLOW`/`resource`/`/proc` |
| L1-2 | `[I-§二.1]` | 视图、两表 JOIN 与 UTC | 三视图齐（`features_5m`/`features_1h`/`build_meta`）；`features_5m` 无 1h 基础列、含 TA-Lib 与 custom `_1h`；`features_1h` 裸名；`train` 严格 `>=TRAIN_START` 且 `<BLIND_START`；`TIMESTAMP[us]` 无时区；`SET TimeZone='UTC'` 且 UTC tz-aware `2020-06-30T23:55Z` 不漂移 |
| L1-3 | `[I-§二.2]` | `float64`、`NULL` 与 `0 inf` | 4 个 Parquet 数值列全 `DOUBLE`（含 `CDL*`）；全表 `0 inf`；预热行 `IS NULL = TRUE` 且 `>0` 不误命中；raw 覆盖足标的 `train` 首根 `ema_240`/`adx_120_1h` 非 NULL |
| L1-4 | `[I-§二.2]` | `ASOF` 无未来函数 | 默认层与自定义层 `1h -> 5m` 均通过 epoch oracle（`00:50` 看 `23:00` 或 `NULL`；`00:55`/`01:00`/`01:05` 同看 `00:00`）；物理行序升序 |
| L1-5 | `[I-§二.2]` | `volume` 与原始 `mid_*` | 乱序 1m + `threads=4` bit-equal；直聚原始 `mid_*`；裁末尾未满桶；`volume` `NaN`→`NULL`→`0.0`；`-1`/`inf` 阻断不回显值 |
| L1-6 | `[I-§二.2]` | 物理顺序与禁 `union_by_name` | 第二文件缺列 fail；文件内倒序/重复 `(symbol, ts)` fail；非零填充文件名按 `min_ts` 排定不误报 |
| L1-7 | `[I-§二.1/§四.2]` | 双命令、失败态、`msvcrt` 锁与 3 ID | `build-base` 预检失败保旧产物（含删旧前预检）、写入阶段去双副本且 `BASE_BUILD_ID` 写入后失败仅删复合 `BUILD_ID`（保留 `BASE_BUILD_ID`）；`build-custom` **零重算默认 TA-Lib 注册表（允许已批准自定义特征显式调用 TA-Lib）**、写 `.tmp` 失败保旧 `custom_*` 与旧 `BUILD_ID`、提交失败必无 `BUILD_ID`、元数据不匹配提示重跑 `build-base`；3 ID 文件均 12 小写 hex 无尾 `\r`/`\n`；`msvcrt.locking` 并发快退；2025+ 不回显值 |
| L1-8 | `[I-§二.1]` | `blind.duckdb` 分支 A 与热改校验 | 新增自定义特征跑 `build-custom`：`blind.duckdb` `inode` 与 `mtime` 均不变（`EMPTY_EXCLUDE_SUPPORTED=True`，统一两表 `LEFT JOIN`）；支持原子 `.tmp`+`os.replace` 修复半残 `blind.duckdb`；两库元数据列名一致；改 `BUILD_ID` 即被 `build_meta` 读到且非法尾空白/空/13 位/大写全拦 |
| L1-9 | `[I-§四]` | `check-feature` 四门禁（纯 Windows） | 单份 `md_bytes`/`py_bytes` 快照 + 独占 `open("xb")`（持 `wide_parquet_dir\custom_promote.lock`）；`python -I -B -X utf8` 零 `__pycache__`；8 个正例全 PASS；Gate 1 顶层模块属性白名单/禁子模块/禁 `print`/循环/帧逃逸/`META` 引用、Gate 2 模块形状/显式周期；常数/bool/warmup 后 `NaN`/`inf`/前视/`insufficient_sample`/`blind` 注释/同名/坏名/symlink/junction 全拒（`skipped=0`）；stdout 严格 4 键 JSON `ensure_ascii=True, allow_nan=False` |
| L1-10 | `[I-§三]` | `catalog.yaml` schema | 含 `base_build_id` & `build_id`；`base_columns` 恰 13 列；`talib` 键集 == registry（不含 33 排除项、`warmup_bars >= lookback`、无 `.`）；`custom` 键集 == `custom_features/`（1h 带 `_1h`）；无资金字段 |
| **L1-11** | `[I-§三]` | **`INV-L1`（两层独立只增不改）** | 新增 1 `5m` + 1 `1h` 跑 `build-custom` 后：`default_*.parquet` 与 `BASE_BUILD_ID` 完全不变、旧列逐列 bit-equal（打印列数/行数 >0）、复合 `BUILD_ID` 必变 |
| L1-12 | `[I-§四.2]` | `build-custom` 仅重跑 Gate 1/2 | `custom_features/` 放 Gate 1 违规文件必败；放仅 Gate 3 违规（常数列）不因它失败；未抽样标的 `0 inf` 定位 `feature_name + symbol` |

- **L1-b 生产基线运行（打 tag 后执行）**：21 品种 `build-base` `exit 0`、7 键 JSON、21 symbol 齐、`warnings` 已人工记录、无 `.tmp` 残留、登记基线 `G0` 与 D 盘剩余空间。

### 给独立审计 AI 的启动提示词（L1）
```text
你是独立黑盒审计员（未参与编码，只读不改任何文件，纯 Windows v4.1.0 契约）。
仅对照 docs/INTERFACES.md (§一–§四、§六)、docs/DECISIONS.md (§二、§五、§六) 与 docs/LAYER_ACCEPTANCE.md (§一、§二)，
审查 data_layer/ 与 tests/test_data_layer.py 并运行 pytest（严禁连接 blind.duckdb 取数据行，仅核对元数据）。
硬规则：违反 [I]/[D] 明写条款且附条款号 + 最小复现才判 BLOCK；每轮最多 10 条。
重点核查：未来函数、default/custom 两层错代或 LEFT JOIN 扇出、msvcrt 锁/symlink+junction/保留名、build-base 删旧与 BASE_BUILD_ID 保留、build-custom 零重算默认 TA-Lib 注册表、INV-L1。无 BLOCK 输出 "L1-a PASS"。
```

---

## 三、`§L2`：`backtest_engine/` 验收卡（已封板至 `layer2-v1.0`）

> **喂料**：`INTERFACES.md §一、§二.1、§五、§六`、`DECISIONS.md §三、§五、§六`、本卡 `§一/§三`、`backtest_engine/`、`tests/test_backtest_engine.py`、`tests/test_boundaries.py`。

| # | 来源 | 验收项 | 合格标准 |
| :-: | :--- | :--- | :--- |
| L2-1 | `[I-§一.1]` | 边界与只读单连接 | `test_boundaries.py` 全绿；仅 `duckdb_util.py` 调 `duckdb.connect` 且字面量 `read_only=True`；单轮仅 1 次连接 |
| L2-2 | `[I-§六]` | 配置与脱敏对拍 | 与 L1 `config.py`/`redact()` 对拍一致；缺键/重复键/Windows 相对路径必报；无明文 URL |
| L2-3 | `[I-§五.1]` | YAML 规则树严校 | 重复键/anchor/alias/merge `<<`/未知键/保留词/Windows 保留设备名/`>16KB`/`>8` 节点/`>3` 层/重复 symbol/`bool`/NaN/Inf/未注册特征（`did-you-mean` ≤3）全拒；`PERIODS` 与 `max_hold_bars` 一致 |
| L2-4 | `[I-§五.3]` | 撮合与统计数学 | Golden slice + 镜像对称 + 极端 `r` 数组全绿（含 `system_stop`/`stop_loss`/`hold_bars==1`/抑制重入/末根 `eod_close`/4 种 `exit_ts`/`-0.0`/`-1.0`/`>709`/PF/Sharpe/`by_year` 重置 `C_0=0`） |
| L2-5 | `[I-§二.1]` | 三 ID + `build_meta` 严校 | `BUILD_ID`/`BASE_BUILD_ID`/`CUSTOM_BASE_BUILD_ID` 缺失/空/尾 `\r/\n/\t`/13 位/大写/错代（`CUSTOM_BASE_BUILD_ID != BASE_BUILD_ID`）及 `build_meta` 不一致/0 行全报 `dataset_unavailable`；任一 symbol `0` 行必 `exit 1` |
| L2-6 | `[I-§五.2]` | 多孤岛 Runner 与 train/blind 隔离 | `run-train` 强制 `--direction --run --strategy --iter --hypothesis`、拒 `--track-id`/`--out-report`/`--attribution`/`--dump-trades`/`--par-url`/`--token`、报告写 `iter_{iter:04d}.yaml`（`open('x')`）、`msvcrt.locking` 锁 `trials.jsonl.lock`、双孤岛并发零冲突、路径拒穿越/盘符/symlink/junction/保留名；`run-blind` 定位策略并锁死输出在 `blind_reports_dir`、永不写任何 `trials.jsonl` |
| L2-7 | `[I-§五.4/§五.5]` | 瘦身输出与禁字段 | `report.yaml`（含 `direction`/`run_id`/`iter`/`base_build_id`/`build_id`）与 `trials.jsonl`（POSIX `/` `report_path`）全键正确、递归无禁用资金字段、无 `.nan`/`.inf`/`!!python/`、stdout `<1KB` `allow_nan=False` |
| **L2-8** | `[I-§五.4]` | **`INV-L2`（确定性）** | 黄金策略重复运行，`report.yaml` 逐字段 bit 一致（时间戳除外） |
| **L2-9** | `[I-§二.2]` | **投影列集合精确性** | 实际 SQL 投影列 == `{ts, symbol, 8 quotes} ∪ {引用列}`，绝无 `SELECT *` |
| L2-10 | `[P]` | 真机冒烟（scratch clone） | `G0` 就绪后在一次性 `--direction smoke_dir --run smoke_01` 跑 `5m`、`1h`、引 `*_1h` 的 `5m` 与裸引 `1h` 报错，不污染真实孤岛资产 |

### 给独立审计 AI 的启动提示词（L2）
```text
你是独立黑盒审计员（未参与编码，只读不改任何文件，纯 Windows v4.1.0 契约）。
仅对照 docs/INTERFACES.md (§一、§二.1、§五、§六)、docs/DECISIONS.md (§三、§五、§六) 与 docs/LAYER_ACCEPTANCE.md (§一、§三)，
审查 backtest_engine/ 与 tests/test_backtest_engine.py 并运行 pytest（严禁连接 blind.duckdb 取数据行）。
硬规则：违反 [I]/[D] 明写条款且附条款号 + 最小复现才判 BLOCK；每轮最多 10 条。
重点核查：撮合/退出/重入/盈亏数学、三 ID 错代拦截、多孤岛路径穿越/保留名/symlink+junction/trials 误写、msvcrt 锁、投影无 SELECT *、INV-L2。无 BLOCK 输出 "L2 PASS"。
```

---

## 四、`§L3`：`strategy_search/` + 备份 + Windows CI 验收卡（→ `layer3-v1.0`）

> **喂料**：`DECISIONS.md §四–§六`、`INTERFACES.md §一、§四、§五、§七`、本卡 `§一/§四`、`strategy_search/`、`scripts/oci_backup.py`、`scripts/canary/`、`tests/test_strategy_search.py`、`tests/test_boundaries.py`。

| # | 来源 | 验收项 | 合格标准 |
| :-: | :--- | :--- | :--- |
| L3-1 | `[I-§一.1]` | 边界与凭据隔离 | `test_boundaries.py` 全绿；固定脚本零 `QUANT_CONFIG`/`config.yml`；`run_gemini.py` 仅 env 读 key；4 项核心资产与 `.env` 被 `.gitignore` 忽略 |
| **L3-2** | `[I-§四]` | **`INV-L3` 与 `unpack_web.py` 安全** | 含 `/`/`\`/`..`/盘符/ADS/symlink/junction/保留名/超长名全拒、绝不执行 `.py`、合法写入幂等、不含 `blind`/`--dump-trades` 子串 |
| L3-3 | `[D-§四.1]` | `pack_web.py` 与 `run_gemini.py` | 按 `--direction --run` 隔离打包不串读；缺 `catalog.yaml`/报告与 mock API 错误均显式报错；零抽象层 |
| L3-4 | `[D-§四]` | 端到端闭环（scratch clone） | 合成夹具跑通 `_drafts/` → `check-feature` → `build-custom` → `directions/demo/r1/strategies/` → `run-train` → `notes.jsonl` |
| L3-5 | `[D-§一.6]`+`[I-§七.4]` | OCI 4 项备份恢复与 canary | 仅备份/恢复 `_drafts/`、`custom_features/`、`catalog.yaml`、`directions/`（自动跳过 `*.lock`、拒 `.parquet`/`.duckdb`/symlink/junction）；每个 `trials.jsonl` 归档前持 `trials.jsonl.lock`；含 POSIX `/` `manifest.sha256`；恢复必传 `--to <dir>`、`.partial` → `testzip()` → 校验 → 白名单落盘、live 4 项 sha256 不变；`401/403` 快退；零 `objectstorage`；`scripts/canary/` `1e-12` 相对容差验活 |
| L3-6 | `[I-§七.3]` | 干净 Windows venv 全绿 | 新建干净 Windows Py3.12 venv（本机不跑 GitHub Actions CI）按 `requirements.lock` 安装 → `pip check` + `ruff` + `mypy data_layer backtest_engine strategy_search` + 卸载 `QUANT_CONFIG` 跑 `pytest`（`skipped=0`）；附 `requirements.lock` sha256 |

### 给独立审计 AI 的启动提示词（L3）
```text
你是独立黑盒审计员（未参与编码，只读不改任何文件，纯 Windows v4.1.0 契约）。
仅对照 docs/DECISIONS.md (§四–§六)、docs/INTERFACES.md (§一、§四、§五、§七) 与 docs/LAYER_ACCEPTANCE.md (§一、§四)，
审查 strategy_search/（含 prompt.md）、scripts/oci_backup.py、scripts/canary/ 与对应测试。
硬规则：违反 [I]/[D] 明写条款且附条款号 + 最小复现才判 BLOCK；每轮最多 10 条。
重点核查：多孤岛串读或越界、unpack 穿越/保留名/执行代码、偷读 config/Parquet/DB、backup 未锁 trials 或未跳过 *.lock、删前是否先 testzip()、是否引入多余抽象层、INV-L3。无 BLOCK 输出 "L3 PASS"。
```