param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("init", "pack", "step", "list")]
    [string]$Cmd,

    [Parameter(Mandatory = $true, Position = 1)]
    [string]$Direction,

    [Parameter(Mandatory = $true, Position = 2)]
    [string]$Run,

    [int]$Last = -1,

    [ValidateSet("compact", "full", "none")]
    [string]$Catalog = "compact",

    [string]$Feedback = "",

    [string[]]$Draft = @(),

    [switch]$OverwriteDraft,

    [switch]$OverwriteStrategy,

    [switch]$NoAutoPack,

    [string]$ConfigPath = "D:\quant_data\config.yml",

    [string]$Workspace = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$TempWeb = Join-Path $env:TEMP "rei_web"
$PromptFile = Join-Path $TempWeb "prompt_in.txt"
$ReplyFile = Join-Path $TempWeb "reply.txt"

if ([string]::IsNullOrWhiteSpace($Workspace)) {
    $Workspace = Join-Path $RepoRoot "strategy_search"
}
if (-not (Test-Path -LiteralPath $Py)) {
    [Console]::Error.WriteLine("ERROR: venv python not found: $Py")
    exit 1
}

$OrigDir = (Get-Location).Path
$OrigOutEnc = [Console]::OutputEncoding
$OrigPyUtf8 = $env:PYTHONUTF8
$ExitCode = 0

function Invoke-ValidateIdent {
    param([string]$DirName, [string]$RunName)
    $code = "import sys; from strategy_search import pack_web; pack_web._validate_ident(sys.argv[1], 'direction'); pack_web._validate_ident(sys.argv[2], 'run_id')"
    & $Py -c $code $DirName $RunName
    if ($LASTEXITCODE -ne 0) {
        return $false
    }
    return $true
}

function Invoke-Pack {
    param([int]$PackLast)
    $packArgs = @(
        "-m", "strategy_search.pack_web",
        "--workspace", $Workspace,
        "--direction", $Direction,
        "--run", $Run,
        "--last", "$PackLast",
        "--catalog", $Catalog,
        "--out", $PromptFile
    )
    if ($Feedback -ne "") {
        $packArgs += @("--feedback", $Feedback)
    }
    foreach ($d in @($Draft)) {
        if ($d -ne "") {
            $packArgs += @("--draft", $d)
        }
    }
    & $Py @packArgs
    if ($LASTEXITCODE -ne 0) {
        return $false
    }
    $text = [System.IO.File]::ReadAllText($PromptFile, $Utf8NoBom)
    Set-Clipboard -Value $text
    $byteCount = $Utf8NoBom.GetByteCount($text)
    Write-Host "Copied prompt ($byteCount bytes) to clipboard from $PromptFile"
    return $true
}

function Invoke-List {
    param([int]$ListLast)
    $code = @"
import math
import sys
from pathlib import Path
from strategy_search import pack_web

ws = Path(sys.argv[1])
direction = pack_web._validate_ident(sys.argv[2], "direction")
run_id = pack_web._validate_ident(sys.argv[3], "run_id")
last = int(sys.argv[4])

island = ws / "directions" / direction / run_id
if not island.is_dir():
    print(f"ERROR: island not found: {direction}/{run_id}", file=sys.stderr)
    sys.exit(1)

trials = pack_web._load_trials(island)
notes = pack_web._load_notes(island)
reports = pack_web._scan_reports(island)

note_map = {}
for n in notes:
    if type(n.get("iter")) is int:
        note_map[n["iter"]] = n.get("attribution", "")

trial_iters = set()
rows = []
for t in trials:
    it = pack_web._strict_iter(t, "trials.jsonl")
    trial_iters.add(it)
    wr = t.get("win_rate")
    wr_s = f"{wr*100:.1f}%" if isinstance(wr, (int, float)) and not isinstance(wr, bool) and math.isfinite(wr) else "-"
    sm = t.get("total_return_sum")
    sm_s = f"{sm:.4f}" if isinstance(sm, (int, float)) and not isinstance(sm, bool) and math.isfinite(sm) else "-"
    pf = t.get("profit_factor")
    pf_s = f"{pf:.2f}" if isinstance(pf, (int, float)) and not isinstance(pf, bool) and math.isfinite(pf) else "-"
    dd = t.get("max_drawdown_ledger")
    dd_s = f"{dd:.4f}" if isinstance(dd, (int, float)) and not isinstance(dd, bool) and math.isfinite(dd) else "-"
    nt = t.get("trade_count")
    nt_s = str(nt) if isinstance(nt, int) and not isinstance(nt, bool) else "-"
    dirs_raw = t.get("directions")
    dirs_s = ",".join(str(x) for x in dirs_raw) if isinstance(dirs_raw, list) and dirs_raw else "-"
    bid = str(t.get("build_id", "-"))[:12]
    hyp = str(t.get("hypothesis", "")).replace("\n", " ").replace("\r", " ")[:40]
    row = (
        it,
        f"{it:>4} | {str(t.get('status','-')):<8} | {dirs_s:<10} | "
        f"{str(t.get('strategy_id','-')):<18} | {nt_s:>4} | {wr_s:>5} | "
        f"{sm_s:>8} | {pf_s:>5} | {dd_s:>7} | {bid:<12} | {hyp}"
    )
    rows.append(row)

rows.sort(key=lambda r: r[0])
if last > 0:
    rows = rows[-last:]

print("iter | status   | dirs       | strategy_id        |    n |  win% |      sum |    pf |      dd | build_id     | hypothesis")
for it, line in rows:
    print(line)
    if it in note_map and note_map[it]:
        print(f"     attr: {str(note_map[it]).replace(chr(10), ' ')}")

orphans = [it for it, _ in reports if it not in trial_iters]
if orphans:
    print("orphan_reports (not in trials.jsonl): " + ", ".join(f"iter_{i:04d}.yaml" for i in orphans))
"@
    $code | & $Py - $Workspace $Direction $Run "$ListLast"
}

try {
    [Console]::OutputEncoding = $Utf8NoBom
    $env:PYTHONUTF8 = "1"
    Set-Location -LiteralPath $RepoRoot

    if (-not (Invoke-ValidateIdent -DirName $Direction -RunName $Run)) {
        $ExitCode = 1
        return
    }

    $IslandDir = Join-Path (Join-Path (Join-Path $Workspace "directions") $Direction) $Run

    switch ($Cmd) {
        "init" {
            New-Item -ItemType Directory -Force -Path (Join-Path $IslandDir "strategies") | Out-Null
            New-Item -ItemType Directory -Force -Path (Join-Path $IslandDir "reports") | Out-Null
            New-Item -ItemType Directory -Force -Path $TempWeb | Out-Null
            Write-Host "Initialized island: $IslandDir"
            Write-Host "Temp dir: $TempWeb"
        }

        "pack" {
            $effLast = if ($Last -ge 0) { $Last } else { 5 }
            if (-not (Invoke-Pack -PackLast $effLast)) {
                $ExitCode = 1
            }
        }

        "step" {
            $clip = Get-Clipboard -Raw
            if ([string]::IsNullOrWhiteSpace($clip)) {
                [Console]::Error.WriteLine("ERROR: clipboard is empty")
                $ExitCode = 1
                break
            }
            New-Item -ItemType Directory -Force -Path $TempWeb | Out-Null
            [System.IO.File]::WriteAllText($ReplyFile, $clip, $Utf8NoBom)

            $unpackArgs = @(
                "-m", "strategy_search.unpack_web",
                "--workspace", $Workspace,
                "--direction", $Direction,
                "--run", $Run,
                "--input", $ReplyFile,
                "--json"
            )
            if ($OverwriteDraft) { $unpackArgs += "--overwrite-draft" }
            if ($OverwriteStrategy) { $unpackArgs += "--overwrite-strategy" }

            $rawJson = & $Py @unpackArgs
            if ($LASTEXITCODE -ne 0) {
                $ExitCode = 1
                break
            }

            $res = ($rawJson -join "`n") | ConvertFrom-Json
            $writtenList = @($res.written)
            $unchangedList = @($res.unchanged_identical)
            $warningsList = @($res.warnings)
            $draftNames = @($res.draft_names)
            $stratFiles = @($res.strategy_files)

            Write-Host ("written=[{0}] unchanged=[{1}] note={2}" -f ($writtenList -join ", "), ($unchangedList -join ", "), $res.note_status)
            foreach ($w in $warningsList) {
                Write-Host "WARNING: $w"
            }
            if ($draftNames.Count -gt 0) {
                Write-Host ("Draft(s) detected: {0}. Run Check-Feature and build-custom before backtesting." -f ($draftNames -join ", "))
            }

            if ($stratFiles.Count -eq 1 -and -not $res.blocked_by_new_draft) {
                $stratFile = [string]$stratFiles[0]
                if ($writtenList -notcontains $stratFile) {
                    Write-Host "WARNING: strategy $stratFile already exists unchanged; skipping run-train to avoid duplicate iter."
                    break
                }
                $hyp = [string]$res.hypothesis
                $runArgs = @(
                    "-m", "backtest_engine.runner",
                    "run-train",
                    "--direction", $Direction,
                    "--run", $Run,
                    "--strategy", $stratFile,
                    "--iter", "$($res.next_iter)",
                    "--hypothesis=$hyp"
                )
                try {
                    $env:QUANT_CONFIG = $ConfigPath
                    & $Py @runArgs
                    $rc = $LASTEXITCODE
                } finally {
                    Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
                }
                if ($rc -ne 0) {
                    Write-Host "run-train failed (exit $rc); clipboard preserved."
                    $ExitCode = 1
                    break
                }
                $listLast = if ($Last -ge 0) { $Last } else { 5 }
                Invoke-List -ListLast $listLast
                if (-not $NoAutoPack) {
                    if (-not (Invoke-Pack -PackLast 5)) {
                        $ExitCode = 1
                    }
                }
            }
        }

        "list" {
            $effLast = if ($Last -ge 0) { $Last } else { 20 }
            Invoke-List -ListLast $effLast
            if ($LASTEXITCODE -ne 0) {
                $ExitCode = 1
            }
        }
    }
} finally {
    Remove-Item Env:QUANT_CONFIG -ErrorAction SilentlyContinue
    if ($null -eq $OrigPyUtf8) {
        Remove-Item Env:PYTHONUTF8 -ErrorAction SilentlyContinue
    } else {
        $env:PYTHONUTF8 = $OrigPyUtf8
    }
    [Console]::OutputEncoding = $OrigOutEnc
    Set-Location -LiteralPath $OrigDir
}

exit $ExitCode
