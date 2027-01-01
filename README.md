# Quant Platform — Windows 操作手册与命令行闭环速查

> **版本**：`v4.1.0`（2027-01-01）｜**对齐规范**：`docs/DECISIONS.md` / `docs/INTERFACES.md` / `docs/BUILD_PLAN.md` / `docs/LAYER_ACCEPTANCE.md` / `AGENTS.md`（全员 `v4.1.0`）
>
> **运行原则**：仅支持 **Windows 10/11（已开开发者模式）、Python `>=3.12,<3.13`**；终端默认 **PowerShell**；严禁 `pip install -e .`，统一 `Set-Location <repo>; python -m ...`；严禁持久设置 `$env:QUANT_CONFIG`（CLI 一律单命令 `try/finally` 传参，跑测试先移除 `QUANT_CONFIG`）。

> **核心升级（v4.1.0）**：① 对齐已封板的 `layer1-v1.1` 数据底座（`EMPTY_EXCLUDE_SUPPORTED=True`、顶层白名单 AST 门禁、单份快照+独占晋升、受控最小环境子进程、`BASE_BUILD_ID` 含每个 raw 文件流式 SHA-256、`build-base` 保留 `BASE_BUILD_ID` 防死锁、原子发布）；② 冻结 Layer 2 契约空白 `C02`/`C03`/`C06`（统计公式、撮合优先级、Runner 崩溃恢复）。

---

## 一、全局 5 环操作流总览

```mermaid
flowchart TB
    %% ========== 环 1：冷启动与两层数据底座 ==========
    subgraph L1["环 1：冷启动与两层数据底座（人工 · 低频/快路径）"]
        INIT["D:\quant_data\config.yml + Win Py3.12 venv"]
        RAW["D:\quant_data\raw_parquet\<br/>（UTC 原始 mid_*，~2-5 GiB）"]
        BBASE["data_layer.cli build-base<br/>（低频：删旧直写保 175G 盘；自动衔接 custom）"]
        DEF_P["default_5m / default_1h.parquet<br/>（~90 GiB + ~5 GiB；BASE_BUILD_ID）"]
        BCUS["data_layer.cli build-custom<br/>（高频快路径：零重算 TA-Lib；.tmp + os.replace）"]
        CUS_P["custom_5m / custom_1h.parquet<br/>（~1-3 GiB；CUSTOM_BASE_BUILD_ID）"]
        BID["BUILD_ID（复合 12 位小写 hex）"]
        TRAIN_DB[("train.duckdb<br/>（default LEFT JOIN custom，2020-07～2024-12）")]
        BLIND_DB[("blind.duckdb<br/>（仅首次冷启动创建，2025-01 起）")]
        CAT["strategy_search/catalog.yaml<br/>（含 base_build_id + build_id）"]

        INIT --> BBASE
        RAW --> BBASE
        BBASE -->|"预检通过后删旧直写"| DEF_P
        DEF_P -->|"列投影读取 depends_on"| BCUS
        BCUS -->|"custom_1h 预对齐 _1h 写入 custom_5m"| CUS_P
        BBASE -->|"自动衔接"| BCUS
        BCUS -->|"最后一步写入"| BID
        DEF_P --> TRAIN_DB
        CUS_P --> TRAIN_DB
        DEF_P --> BLIND_DB
        CUS_P --> BLIND_DB
        BCUS --> CAT
    end

    %% ========== 环 2：多孤岛快循环策略搜索 ==========
    subgraph L2["环 2：快循环 · 多孤岛策略搜索（高频 · 零锁竞争）"]
        SEED["本孤岛上下文<br/>（全局 catalog + 本 run reports/trials/notes）"]
        PROMPT["prompt.md"]
        AI_S["AI（CLI / Web / Gemini API）"]
        YAML["directions/&lt;dir&gt;/&lt;run&gt;/strategies/*.yaml"]
        RUN_TRAIN["backtest_engine.runner run-train<br/>（--direction --run --strategy --iter）"]
        REPORT["directions/&lt;dir&gt;/&lt;run&gt;/reports/iter_0001.yaml<br/>+ 孤岛 trials.jsonl（msvcrt 锁）"]
        NOTES["directions/&lt;dir&gt;/&lt;run&gt;/notes.jsonl"]

        PROMPT --> AI_S
        SEED --> AI_S
        AI_S --> YAML
        AI_S -.->|"顺手记 feature_ideas"| NOTES
        YAML --> RUN_TRAIN
        RUN_TRAIN --> REPORT
        REPORT --> NOTES
        NOTES --> SEED
    end

    %% ========== 环 3：慢循环攒批造自定义特征 ==========
    subgraph L3["环 3：慢循环 · 全局特征攒批（免重算 default）"]
        DRAFTS["_drafts/&lt;name&gt;.{md,py}（全局）"]
        GATE["data_layer.cli check-feature &lt;name&gt;<br/>（Gate 1-4，Win subprocess timeout=30）"]
        CUSTOM["custom_features/（全局不可变）"]
        DRAFTS --> GATE
        GATE -->|"PASS 自动 mv"| CUSTOM
        CUSTOM -->|"攒齐一批且无回测并行 -> 人工跑 build-custom"| BCUS
    end

    %% ========== 环 4：人工终极盲测 ==========
    subgraph L4["环 4：终极盲测（仅人工 · 单向隔离）"]
        RUN_BLIND["backtest_engine.runner run-blind<br/>（--direction --run --strategy）"]
        BLIND_OUT["D:\quant_data\blind_reports\<br/>（YAML + 可选 CSV）"]
        YAML --> RUN_BLIND
        BLIND_DB -.-> RUN_BLIND
        RUN_BLIND -->|"永不写 trials.jsonl"| BLIND_OUT
    end

    %% ========== 环 5：OCI 4 项核心资产备份与恢复 ==========
    subgraph L5["环 5：OCI 备份恢复（仅 4 项核心资产）"]
        CORE4["4 项核心资产（.gitignore）：<br/>_drafts / custom_features / catalog.yaml / directions"]
        BACKUP["scripts/oci_backup.py backup"]
        OCI[("OCI 对象存储（redact 脱敏）")]
        RESTORE["scripts/oci_backup.py restore --to &lt;dir&gt;"]
        CANARY["scripts/canary/ 1e-12 验活"]

        CORE4 -->|"跳过 *.lock；锁各 trials.jsonl.lock"| BACKUP
        BACKUP -->|"严禁碰 parquet/duckdb"| OCI
        OCI -->|".partial -> testzip() -> manifest.sha256"| RESTORE
        RESTORE --> CANARY
    end

    CAT --> SEED
    TRAIN_DB -.->|"只读单连接投影查询"| RUN_TRAIN
```

---

## 二、全部 CLI 入口一览

| 模块 | 状态 | 命令（在仓库根目录 PowerShell 执行） | 作用 | 调用方 | 硬约束 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 数据底座 | **已实现**（`layer1-v1.1`） | `data_layer.cli check-feature <name>` | 全局 `_drafts/<name>.{md,py}` 跑 4 门禁，PASS 独占晋升 `custom_features/` | AI / 人工 | 4 键 JSON（`ensure_ascii=True`）；`custom_promote.lock` |
| 数据底座 | **已实现**（`layer1-v1.1`） | `data_layer.cli build-base` | 校验 raw、删旧直写 `default_5m/1h.parquet`、衔接 `custom`、原子建库、写 3 ID | **人工** | `msvcrt` 锁；禁与回测并行；保留 `BASE_BUILD_ID` |
| 数据底座 | **已实现**（`layer1-v1.1`） | `data_layer.cli build-custom` | **快路径**：零重算默认 TA-Lib 注册表（允许已批准自定义特征显式调用 TA-Lib），重建 `custom_*` | **人工** | `.tmp` + `os.replace`；不动 `default_*` 与 `blind.duckdb` |
| 回测引擎 | **已实现**（`layer2-v1.0`） | `backtest_engine.runner run-train --direction <dir> --run <run> --strategy <file.yaml> --iter <n> --hypothesis "<text>"` | 孤岛训练回测，写 `reports/iter_0001.yaml` 并追加孤岛 `trials.jsonl` | AI / 人工 | 拒 `--track-id`/`--dump-trades`/`--out-report` |
| 回测引擎 | **已实现**（`layer2-v1.0`） | `backtest_engine.runner run-blind --direction <dir> --run <run> --strategy <file.yaml> --out-report <path> [--dump-trades <path>]` | 终极盲测，可选导出 CSV | **仅人工** | 锁死 `blind_reports_dir`；永不写 `trials.jsonl` |
| 搜索辅助 | 规划中（Stage 4a） | `strategy_search.pack_web --direction <dir> --run <run> [--last <n>] [--catalog compact\|full\|none] [--feedback <path>] [--draft <name>] [--out <file>]` | 打包全局 `prompt.md` + `catalog.yaml` + 指定孤岛上下文 | 人工 | 零 `QUANT_CONFIG`/`config.yml` |
| 搜索辅助 | 规划中（Stage 4a） | `strategy_search.unpack_web --direction <dir> --run <run> [--input <file>] [--overwrite-draft] [--overwrite-strategy]` | 策略落本孤岛 `strategies/`，特征草稿落全局 `_drafts/` | 人工 | 拒穿越/盘符/保留名/symlink/junction；绝不执行 `.py` |
| 搜索辅助 | 规划中（Stage 4b） | `strategy_search.run_gemini --direction <dir> --run <run> --iter <n> [--model <name>]` | 单次调 Gemini API 落盘 | 人工 | 仅从 `$env:GEMINI_API_KEY` 读 key |
| 运维转换 | **已实现**（仓库外脚本） | `scripts/convert_*`、`scripts/oanda_backfill_m1.py` | 上游原始数据转换为 `raw_parquet/`（允许使用 `pyarrow`） | 人工 | 独立运维脚本，不入 `oci_backup.py` |
| 运维备份 | 规划中（Stage 4.5） | `scripts/oci_backup.py backup` / `list` / `restore --to <dir> [--archive <name>] [--force]` | 备份/查看/恢复 **4 项核心资产** | 人工 | 跳 `*.lock`、`__pycache__/`；禁碰 Parquet/DuckDB；脱敏 |

> 注：表中 `data_layer.cli` / `backtest_engine.runner` / `scripts/oci_backup.py` 均须通过下节的 PowerShell `try/finally` 单命令临时传入 `$env:QUANT_CONFIG`。

---

## 三、闭环 1：Windows 新机初始化与环境调优

### 1. Windows 必做 3 项环境检查
1. 确认已开启 **Windows 开发者模式**（支持测试 `symlink` 创建不触发 `WinError 1314`）。
2. 开启 Git 长路径与 LF：
   ```powershell
   git config --global core.longpaths true
   # 仓库根目录已含 .gitattributes，会自动锁死代码/文档/lock/YAML/JSONL 为 LF
   ```
3. **强烈建议**：在 Windows 安全中心将 **`D:\quant_data\`** 加入 **Microsoft Defender 排除列表**（防止实时扫描严重拖慢 90 GiB Parquet 读写并偶发 `WinError 32` 文件占用报错）。

### 2. Python 3.12 虚拟环境与依赖安装
```powershell
Set-Location D:\path\to\quant_platform
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1

pip install --no-deps -r requirements.lock
pip check
pip install pytest ruff mypy

# 记录锁文件 SHA-256 指纹
(Get-FileHash requirements.lock -Algorithm SHA256).Hash.ToLower()
```

### 3. 引导仓库外目录与 `D:\quant_data\config.yml`
```powershell
New-Item -ItemType Directory -Force D:\quant_data\raw_parquet, D:\quant_data\wide_parquet, D:\quant_data\duckdb, D:\quant_data\blind_reports, D:\quant_data\_probes
```
```yaml
# D:\quant_data\config.yml（不入 Git、不入 OCI 备份；建议用正斜杠）
oci:
  par_url: "https://objectstorage.<region>.oraclecloud.com/p/<REDACTED>/..."
  backup_prefix: "quant_v4_backup/"

paths:
  raw_parquet_dir: "D:/quant_data/raw_parquet"
  wide_parquet_dir: "D:/quant_data/wide_parquet"
  duckdb_dir: "D:/quant_data/duckdb"
  blind_reports_dir: "D:/quant_data/blind_reports"
```

### 4. 上游 `raw_parquet\` 独立重建（与 `oci_backup.py` 解耦）
由 OCI 既有原始 CSV 归档独立转换生成：UTC 月分片或按 symbol 分文件、`time -> ts`（tz-naive UTC `TIMESTAMP[us]`）、保留原始 `mid_*` 与 `volume`（`float64`）、丢弃恒为 `'True'` 的 `is_complete`、每文件内按 `symbol` 物理行序 `ts` 严格递增、`(symbol, ts)` 全局唯一。

### 5. 首次全量 `build-base`（生成 4 个 Parquet、视图、`catalog.yaml` 与 3 个 ID）
```powershell
Set-Location D:\path\to\quant_platform
$ts = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
try {
    $env:QUANT_CONFIG = "D:\quant_data\config.yml"
    python -m data_layer.cli build-base 2> "D:\quant_data\build_base_$ts.log"
} finally {
    Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
}
```
- **验收要点**：`exit 0`、7 键 JSON（`status: "ok"`、含 `base_build_id` & `build_id` & `warnings`）、`BASE_BUILD_ID`/`CUSTOM_BASE_BUILD_ID`/`BUILD_ID` 均为 12 位小写 hex 且无 `\r`/`\n`、人工查看 `warnings` 并记录。
- **175G 盘空间参考**：7 年期稳态约 `99–108 GiB`（`default_5m` ~90 GiB）；因为 `build-base` 预检后删旧直写、不留 `default_5m.tmp`，峰值同样 `~105 GiB`，剩余约 `60–70 GiB`（每年增长约 `14 GiB`）。

---

## 四、闭环 2：快循环 · 多孤岛策略搜索

推荐按方向与轮次/AI 划分孤岛，例如：
- `strategy_search\directions\failed_breakout\r1_gemini\`
- `strategy_search\directions\pullback_reentry\r1_codex\`
- `strategy_search\directions\regime_transition\r1_web\`

### 1. 提交训练回测（`run-train`）
策略写入 `strategy_search\directions\failed_breakout\r1_gemini\strategies\s01_rsi_rev.yaml` 后执行：
```powershell
Set-Location D:\path\to\quant_platform
try {
    $env:QUANT_CONFIG = "D:\quant_data\config.yml"
    python -m backtest_engine.runner run-train `
      --direction failed_breakout `
      --run r1_gemini `
      --strategy s01_rsi_rev.yaml `
      --iter 1 `
      --hypothesis "EUR_USD 5m RSI(12) 上穿 30 且顺 1h EMA(24) 做多"
} finally {
    Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
}
```
- 自动生成：
  - `strategy_search\directions\failed_breakout\r1_gemini\reports\iter_0001.yaml`
  - 追加 `strategy_search\directions\failed_breakout\r1_gemini\trials.jsonl`（自动维护同目录 `trials.jsonl.lock`）

### 2. 追加孤岛归因（`notes.jsonl`，强制 UTF-8 + LF）
```powershell
$note = '{"direction":"failed_breakout","run_id":"r1_gemini","iter":1,"attribution":"negative: 2022 震荡止损过密","feature_ideas":["atr_norm_zscore"]}' + "`n"
[System.IO.File]::AppendAllText("strategy_search\directions\failed_breakout\r1_gemini\notes.jsonl", $note, [System.Text.UTF8Encoding]::new($false))
```

### 3. Web AI / Gemini API
```powershell
# Web AI
python -m strategy_search.pack_web --direction failed_breakout --run r1_gemini --last 5 --out "$env:TEMP\web_prompt.txt"
python -m strategy_search.unpack_web --direction failed_breakout --run r1_gemini --input "$env:TEMP\web_reply.txt"

# Gemini API
try {
    $env:GEMINI_API_KEY = "<your_key>"
    python -m strategy_search.run_gemini --direction failed_breakout --run r1_gemini --iter 2
} finally {
    Remove-Item Env:GEMINI_API_KEY -ErrorAction SilentlyContinue
}
```

---

## 五、闭环 3：慢循环 · 攒批造特征（只跑 `build-custom`，不碰 90 GiB 默认表）

```powershell
Set-Location D:\path\to\quant_platform
# 1) 成对草稿放入全局 strategy_search\_drafts\<name>.{md,py}
# 2) 逐个过 4 门禁（PASS 自动移入全局 custom_features\）
try {
    $env:QUANT_CONFIG = "D:\quant_data\config.yml"
    python -m data_layer.cli check-feature <feature_name>
} finally {
    Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
}

# 3) 确认无回测/DBeaver 占用后，合并跑 1 次快路径 build-custom
try {
    $env:QUANT_CONFIG = "D:\quant_data\config.yml"
    python -m data_layer.cli build-custom
} finally {
    Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
}
```
- **注**：仅在新增原始行情月份、升级 `data_layer/` 或变更 `requirements.lock`/TA-Lib 时，才需要重新跑低频 `build-base`。

---

## 六、闭环 4：终极盲测（仅人工，严禁反喂 AI）

确认**无 `build-base`/`build-custom` 在运行**后执行：
```powershell
Set-Location D:\path\to\quant_platform
try {
    $env:QUANT_CONFIG = "D:\quant_data\config.yml"
    python -m backtest_engine.runner run-blind `
      --direction failed_breakout `
      --run r1_gemini `
      --strategy s01_rsi_rev.yaml `
      --out-report D:\quant_data\blind_reports\fb_r1_s01_blind.yaml `
      --dump-trades D:\quant_data\blind_reports\fb_r1_s01_trades.csv
} finally {
    Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
}
```

---

## 七、闭环 5：OCI 备份恢复（4 项核心资产）

> 仅备份/恢复 `strategy_search\` 下的 **4 项**：`_drafts\`、`custom_features\`、`catalog.yaml`、`directions\`（自动跳过 `*.lock` 与 `.gitkeep`，严禁含任何 `.parquet`/`.duckdb`/symlink/junction）。

```powershell
Set-Location D:\path\to\quant_platform
try {
    $env:QUANT_CONFIG = "D:\quant_data\config.yml"
    python scripts\oci_backup.py backup
    python scripts\oci_backup.py list
    New-Item -ItemType Directory -Force "$env:TEMP\oci_restore_test"
    python scripts\oci_backup.py restore --to "$env:TEMP\oci_restore_test"
} finally {
    Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
}
```
新机灾备流程：恢复 4 项核心资产 → 手工重建 `D:\quant_data\config.yml` 与 `raw_parquet\` → 跑 `build-base` → 用 Git 内 `scripts\canary\` 策略跑 `run-train` 按 `1e-12` 相对容差验活。

---

## 八、日常自检命令（PowerShell 速查）

```powershell
Set-Location D:\path\to\quant_platform

# 全量测试（先卸载 QUANT_CONFIG，禁止 skipped）
Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
pytest -v -rsxX --junitxml="$env:TEMP\pytest.xml"
pytest --collect-only -q | Select-Object -Last 1
Select-String -Path tests\*.py, pyproject.toml -Pattern "skip|xfail|importorskip|addopts|deselect"

# 静态检查（Stage 4a 落地 strategy_search/*.py 后加 strategy_search）
ruff check .
mypy data_layer backtest_engine

# 封板防越界检查（应输出为空）
git diff --name-only layer1-v1.1..HEAD -- data_layer/ tests/test_data_layer.py
git diff --name-only layer2-v1.0..HEAD -- backtest_engine/ tests/test_backtest_engine.py
```

---

## 九、高频避坑提醒

- **严禁并发占用**：Windows 下任何进程（回测、DBeaver、甚至预览窗口）打开 Parquet/DuckDB 都会导致 `build-base`/`build-custom` 报 `WinError 32`。
- **命名规则**：`direction`、`run_id`、`strategy_id`、`feature_name`、`outputs` 与策略文件名主干均须 `[a-z][a-z0-9_]{0,63}`，禁 PyYAML 保留词，**禁 Windows 保留设备名**（`con`/`prn`/`aux`/`nul`/`com1–9`/`lpt1–9`）。
- **YAML 写法**：科学计数写 `1.0e-5`（勿写 `1e-5`）；`12:30` 等时间串必须加引号；键或值含 `on`/`off`/`yes`/`no`/`true`/`false`/`null` 必须加引号。
- **禁词扫描**：`strategy_search\` 所有 `.py` 源码及注释严禁出现 `blind` 或 `--dump-trades` 子串。
- **脱敏**：所有日志与报告若含 OCI 地址须经 `redact()` 脱敏为 `<REDACTED_PAR_URL>`（`Select-String objectstorage` 计数为 `0`）。