# `strategy_search/` 手动 Web AI 操作卡（Stage 4a）

本目录用于在不直连数据库、不触碰仓库外配置的前提下，完成多孤岛策略搜索闭环。默认临时交换文件位于 `$env:TEMP\rei_web\`（`prompt_in.txt` 与 `reply.txt`），零仓库污染。

## 1. 窗口级 PowerShell 快捷函数（复制粘贴到当前终端即可）

```powershell
function Run-Train {
    param([string]$Direction, [string]$Run, [string]$Strategy, [int]$Iter, [string]$Hypothesis)
    try {
        $env:QUANT_CONFIG = "D:\quant_data\config.yml"
        python -m backtest_engine.runner run-train --direction $Direction --run $Run --strategy $Strategy --iter $Iter --hypothesis $Hypothesis
    } finally {
        Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
    }
}

function Check-Feature {
    param([string]$Name)
    try {
        $env:QUANT_CONFIG = "D:\quant_data\config.yml"
        python -m data_layer.cli check-feature $Name
    } finally {
        Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
    }
}

function Build-Custom {
    try {
        $env:QUANT_CONFIG = "D:\quant_data\config.yml"
        python -m data_layer.cli build-custom
    } finally {
        Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
    }
}
```

## 2. 策略快循环（5 步）

1. **打包上下文**（新开 Web AI 对话用默认 `--catalog compact`）：
   ```powershell
   python -m strategy_search.pack_web --direction <dir> --run <run>
   ```
   可选把 `$env:TEMP\rei_web\prompt_in.txt` 内容复制到剪贴板：
   ```powershell
   Get-Content "$env:TEMP\rei_web\prompt_in.txt" -Raw -Encoding UTF8 | Set-Clipboard
   ```
2. **粘贴给 Web AI**，让它严格按 `===META=== ... ===END===` 行级哨兵格式回复。
3. **保存回复**到 `$env:TEMP\rei_web\reply.txt`（UTF-8）。
4. **预校验并解包落盘**（1 处报错则 0 写入；若存在 `===NOTE===` 会自动加锁追加 `notes.jsonl`）：
   ```powershell
   python -m strategy_search.unpack_web --direction <dir> --run <run>
   ```
5. **复制终端打印的 `Run-Train ...` 命令执行回测**，回到第 1 步。

## 3. 特征慢循环（遇到新自定义特征草稿时）

1. 解包后会打印 `Check-Feature -Name '<name>'`（若同轮策略引用了新特征，**不会**打印 `Run-Train`）。
2. 执行 `Check-Feature -Name '<name>'`：
   - 若 **FAIL**：把失败原因写入 `$env:TEMP\rei_web\fb.txt`，用 `--catalog none --feedback ... --draft <name>` 续聊修复：
     ```powershell
     python -m strategy_search.pack_web --direction <dir> --run <run> --catalog none --feedback "$env:TEMP\rei_web\fb.txt" --draft <name>
     python -m strategy_search.unpack_web --direction <dir> --run <run> --overwrite-draft
     ```
   - 若 **PASS**：草稿自动晋升至 `custom_features/`。
3. 统一执行 `Build-Custom` 物化新列并更新 `catalog.yaml` 与复合 `BUILD_ID`。
4. 下一轮 `pack_web` 会自动带上新列，再生成并回测策略。
