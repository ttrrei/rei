# AGENTS.md — 编码执行守则（仅约束 Coding Agent，不用于策略搜索）

> **版本**：`v4.1.0`（2027-01-02 状态同步：L1 `layer1-v1.1` + `G0` 与 L2 `layer2-v1.0` 均已封板，纯 Windows 10/11 + 两层 Parquet + 多孤岛 `directions/`）｜**适用对象**：按 `docs/BUILD_PLAN.md` 施工的 Coding Agent  
> 遇到任何细节，一律回查唯一事实源；严禁凭记忆猜测。

## 1. 唯一规范、优先级与章节路由

1. **`docs/DECISIONS.md` (`v4.1.0`) 与 `docs/INTERFACES.md` (`v4.1.0`)** — **冻结契约，jointly 最高效力，Coding Agent 严禁自行修改**。彼此冲突即 `SPEC-GAP`，停手报人工。
2. **`docs/BUILD_PLAN.md` (`v4.1.0`)** — Stage 施工顺序、验收判据与实物核验。
3. **`docs/LAYER_ACCEPTANCE.md` (`v4.1.0`)** — 封板判据、缺陷分级与审计纪律。
4. **本文档 `AGENTS.md` (`v4.1.0`)** — 执行纪律与升级协议。

- **版本核对**：开工前确认四份 `docs/*.md` 与本文头部均为 `v4.1.0`；发现真冲突或 `SPEC-GAP` 立即停手。
- **条款引用格式**：`INTERFACES` 用 `§章.节`；`DECISIONS` 用 `§章.节`（Negative List 为 `§五.1–35`）；`LAYER_ACCEPTANCE` 用 `§章` + 判据号（如 `L2-9`）。

| Stage | 必读章节 | 关键产出 / 硬前置 |
| :--- | :--- | :--- |
| Stage -1 | `BUILD_PLAN` Stage -1 | Windows Py3.12 `requirements.lock` + DuckDB 空 `EXCLUDE`/路径探针 + `msvcrt` 与开发者模式探针 |
| Stage 0 | `I §一.1/§六`、`D §一.4/§五.35/§六.4` | `.gitattributes`、`.gitignore`、`pyproject.toml`、`conftest.py`（4 项快照）、`test_boundaries.py` |
| Stage 1 | `I §二.1/§二.2`、`D §二.1` | `duckdb_util`（含 `msvcrt` `file_lock`）/ `validate_raw` / `aggregate` + `make_raw_1m()` |
| Stage 2a | `I §二.3` | `talib_registry.py`（33 项排除已冻结，直接搬迁校验） |
| Stage 2b | `I §二.1/§二.2/§三/§四.2`、`D §二.2/§二.5` | Gate 1/2 + `features`（`default`/`custom` 拆分）+ `build`（`build-base`/`build-custom` + 3 ID）+ `cli` |
| Stage 2c | `I §四`、`D §二.6` | **[已完成]** Gate 3/4 + `check-feature` → `layer1-v1.1`（`4c7d568`）+ `G0`（`BASE=c0b3a6c56b8e`, `BUILD=f40e3d1d808e`） |
| Stage 3a | `I §五.1`、`D §三.1` | `yaml_rules` / `signals` |
| Stage 3b | `I §五.3/§五.4`、`D §三.2/§三.3` | `matcher` / `metrics` |
| Stage 3c | `I §二.1/§五.2/§五.5/§六`、`D §三.3` | **[已完成]** `config` / `duckdb_util` / `runner` + `L2-10` 冒烟 → `layer2-v1.0`（`29b3661`） |
| Stage 4a/4b | `I §四`、`D §四` | 4a（当前）：`prompt.md` / `pack_web`（紧凑 catalog + `$env:TEMP\rei_web\`）/ `unpack_web`（行哨兵 + 预校验 + `notes` 锁写 + 读 `prompt.md` 禁词）/ `README`；4b（紧接 4a、L3 封板前）：`run_gemini`（stdlib `urllib.request`） |
| Stage 4.5 | `I §七.4`、`D §一.6/§五.32` | `scripts/oci_backup.py`（4 项白名单、跳 `*.lock`）+ `scripts/canary/` + 日常 `.ps1` 短命令（`data`/`backtest`/`blind` 二次确认/`backup`/`check`） |
| Stage 5 | `I §七.3`、`D §六` | 干净 Windows Py3.12 venv 全量校验（不跑 GitHub Actions CI）→ **L3 → `layer3-v1.0`** |

## 2. 绝对红线（违反任一条即停）

- **盲测与真实凭据隔离**：
  - 严禁查询真实 `blind.duckdb` 任何数据行（含 `min`/`max`/`count`）；严禁读写真实 `blind_reports_dir`；严禁读真实 `D:\quant_data\config.yml` 或接触明文 PAR URL；严禁持久设置 `$env:QUANT_CONFIG`（仅单命令 `try/finally`）。
  - 真实 `run-blind`（含 `--dump-trades`）仅人工执行。
  - **允许且必做的夹具豁免**：`tmp_path` / scratch 临时四目录内合成生成的 `config.yml`、`blind_reports\`、`blind.duckdb` 不受上述禁令限制；含真实子集的 scratch 库仅允许元数据检查。
- **真实 `D:\quant_data\` 与 `strategy_search\` 核心 4 项资产权限**：
  - 默认严禁触碰真实 `D:\quant_data\` 与 `strategy_search\` **4 项核心资产**（`_drafts/`、`custom_features/`、`catalog.yaml`、`directions/`）；`strategy_search/` 下的 `.py`/`.md` 正常可写。
  - 人工执行项：① Stage -1 正式 `raw_parquet\` 体检与 `blind.duckdb` 兼容打开；② Stage 1 抽取 2 品种 `< '2025-01-01'` 片段；③ `L1-b` 21 品种正式 `build-base`（`G0`）。
  - **[已完成]** 唯一授权真机步骤（Stage 3c `L2-10`）：已在 scratch clone + 临时 config 只读真实 `train.duckdb` 跑通 `5m`(5.72s)/`1h`(1.81s)/`5m+_1h`(8.37s)/坏列(`rc=1`)，`ASSETS_UNCHANGED=True`。
- **纯 Windows 禁区与工程底线**：
  - 严禁引入 `fcntl`、`os.O_NOFOLLOW`、`resource`、`/proc`、`MALLOC_ARENA_MAX`、`ctypes` Job Object 或第三方锁库（`filelock`/`portalocker`）。
  - 所有文本读写与 `subprocess.run(..., text=True)` 强制 `encoding="utf-8"`（写出 `newline="\n"`）；路径校验同时拦 `is_symlink()` 与 `is_junction()`；标识名校验同时拦 PyYAML 保留词与 Windows 保留设备名；落盘相对路径与 SQL 路径统一 `.as_posix()`。
  - 严禁 `pip install -e .`，统一 `cd <repo>; python -m ...`；`build-base`/`build-custom` 严禁与 `run-train`/`run-blind` 并行（防 `WinError 32`）。
  - **`strategy_search/` 全目录 `.py` 源码及注释严禁含 `blind` 或 `--dump-trades` 子串**；固定三脚本零 `QUANT_CONFIG`/`config.yml`。
  - 两层各自维护 `open_duckdb()` / `file_lock()` / `config.py` / `redact()`（禁抽公共包）；禁 `np.empty` 初始化时序/标志数组、禁 `float32`、禁 `ARRAY_AGG`、回测禁 `SELECT *`、禁宽泛 `except Exception`、JSON 一律 `allow_nan=False`。
- **单向测试、护栏与 Negative List**：
  - 跑测试一律先卸载 `QUANT_CONFIG`（PowerShell：`Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue; pytest`）；CLI `build-*`/`check-feature(PASS)` 冒烟必须用 **scratch clone**（`build-*` 须先本地 WIP commit）。
  - 不得放松 AST/边界检查、绕过 dirty-tree/`msvcrt` 锁、改弱/删/skip 红灯测试（`skipped=0`）；禁用无理由 `# type: ignore`、`# noqa`、`pytest.mark.skip`/`xfail`。
  - `requirements.lock` 必须入 Git（`git check-ignore -v requirements.lock` exit 1）；`.gitignore` 严禁目录级反包含。
  - **TA-Lib 33 项排除表（`INTERFACES §二.3`）只读**，不得自行增删。
- **跨层、封板、`BUILD_ID` 与 tag 权属**：
  - 单次 commit 不混改两层；`data_layer/` 任何字节变动均会改变 `BASE_BUILD_ID` 与 `BUILD_ID` 并使 `G0` 作废；新增自定义特征跑 `build-custom` 属正常数据世代更新（`BASE_BUILD_ID` 不变）。
  - 封板后每次 commit 前必跑且结果为空：
    ```powershell
    git diff --name-only layer1-v1.1..HEAD -- data_layer/ tests/test_data_layer.py
    git diff --name-only layer2-v1.0..HEAD -- backtest_engine/ tests/test_backtest_engine.py
    ```
  - 打/改/删 tag 一律由**人工**执行，Agent 永不操作 tag。
- **输出脱敏**：一切输出禁现真实 2025+ 行情值/时间戳、真实 `objectstorage` 明文 URL、全局 `max_ts` 或含月份 raw 文件名。

## 3. 每 Stage 标准作业流

1. **一 Stage 一新会话**：上下文变脏主动提醒新开会话。
2. **开工前 6 行计划（等人工回复 `go` 再改文件）**：① 本次白名单文件；② 要先变红的测试；③ 对应 `[I]/[D]` 条款与 Negative List（`§五.1–35`）/`§六`；④ 本次明确**不做**什么；⑤ 疑点/`SPEC-GAP`；⑥ 本轮主线 commit 由谁执行。
3. **库行为先探针**：不确定 API/dtype/DuckDB 行为时先跑 5 行 `python -c` 实测（优先查 `BUILD_PLAN.md` Stage -1 已核定备忘）。
4. **红 → 绿 → 边界 → 核验 → 单层提交**：先确认红灯（`pytest.raises(..., match=...)`），禁改断言迎合代码；开发者模式已开，symlink/junction 测试均须真实运行且 `skipped=0`；收口 grep 命中实际 pytest 语义（`skip`/`xfail`/`importorskip`/`addopts`/`deselect`）一律不合格。
5. **不在脏树叠补丁**：未经人工明确同意，严禁 `git reset --hard`、`git checkout -- .`、`git clean -fd`。
6. **封板层回溯**：疑似上游封板层问题时，停手输出 Level 2 决策包交人工裁决。

## 4. 防循环升级协议（2-Strike Rule）与审计整改

- **Level 0（自主修，同根因最多 2 次）**：当前 Stage 未提交代码的语法/ruff/mypy/局部 bug；共享文件变动须单独 commit 并重跑受影响层。
- **Level 1（阻塞工单）**：同根因 2 次代码修复仍未过 → 禁第 3 次盲改，输出工单（`Stage/条款`、`最小复现`、`脱敏报错 ≤20 行`、`2 种方案及失败原因`、`待裁决 A/B`）。
- **Level 2（脱敏决策包 → 停手 → 人工转发会审）**：遇契约冲突/`SPEC-GAP`/需改前序绿测或封板代码/泄露或资产破坏风险/Level 1 未定位/回溯上层 ≥2 次/想绕过护栏 → 立即停手出决策包（`[契约原文]` + `[最小复现]` + `[A/B 取舍]` + `[固定指令]`）。
- **审计整改**：只修附条款号 + 最小复现的 `BLOCK`（先补红灯回归测试）；最多 2 轮；两条硬熔断（同根因 ≥2 次 / 回溯上层 ≥2 次）即停手。

## 5. Stage 收口交付包（PowerShell 版，缺一项不算完成）

> **`Stage -1` 例外**：产出 ① Windows Py3.12 `requirements.lock`（禁包检查 + `git check-ignore` exit 1 + SHA-256）；② 4 项 Windows 探针脱敏汇总（含空 `EXCLUDE` 实测结果）；③ 正式 `raw_parquet\` 脱敏汇总与人工拍板结论。

**Stage 0 ～ Stage 5 交付清单**（终端输出原样粘贴）：
1. `Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue; pytest -v -rsxX --junitxml="$env:TEMP\pytest.xml"`（附 XML `skipped=0` 校验及 `conftest.py` 末 4 项核心资产元数据核对）
2. `Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue; pytest --collect-only -q | Select-Object -Last 1`（用例数不降）
3. `Select-String -Path tests\*.py, pyproject.toml -Pattern "skip|xfail|importorskip|addopts|deselect"`（默认须为空；非语义命中须逐行说明待豁免）
4. `ruff check .` 与 `mypy` 结果（仅三层 override 含 `ignore_missing_imports` + `disable_error_code = ["import-untyped"]`）
5. `git diff --name-status <prev>..HEAD -- tests/ docs/ pyproject.toml requirements.lock` + `git status --porcelain` + `git diff --numstat <prev>..HEAD -- tests/` 中删行逐行解释 + 封板后两行 tag 限定 diff 为空
6. 当前 Stage 在 `BUILD_PLAN.md` 要求的**实物打印输出**（Stage 4.5 必附上传清单/哨兵排除/live 4 项 sha256 不变/坏包 `testzip()`/`401-403` 零 `objectstorage`/canary `1e-12`；Stage 5 必附干净 venv `pip check` + `requirements.lock` sha256）
7. **封板点专属（Stage 2c → L1-a、Stage 3c → L2、Stage 5 → L3）**：用 `LAYER_ACCEPTANCE.md` 对应提示词开全新只读会话独立验收，无 `BLOCK` 后由人工打 tag。

> **收口尾注（据实二选一）**：  
> - 常规 Stage：「本轮未修改 `docs/DECISIONS.md` / `docs/INTERFACES.md`，未触碰真实 `D:\quant_data\` 与真实 `strategy_search\` 核心 4 项资产，未读取 `blind.duckdb` 数据行。」  
> - 授权真机步骤：「本轮未修改两份契约；实际触碰真实资产范围：<路径、只读/写入、对应条款>；未查询 `blind.duckdb` 数据行，未写真实孤岛 `trials.jsonl`。」