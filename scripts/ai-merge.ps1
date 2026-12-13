# ============================================================
# 自动合并脚本 (ai-merge.ps1)
# 用途: 把 dev/<ai> 分支的改动自动开 PR 并合并进 master
# 前提:
#   1. 人已授权 AI 自动合并 (见 AGENTS.md 第 2 节)
#   2. master 已开启分支保护, 只能走 PR (直推会被 GH006 拒绝)
# 用法:
#   .\scripts\ai-merge.ps1 -Agent doubao -Title "fix(backend): 修正订单状态"
#   .\scripts\ai-merge.ps1 -Agent kimi -Title "..." -NoMerge    # 只开 PR 不合并
#   .\scripts\ai-merge.ps1 -Agent doubao -Title "..." -DryRun   # 只做检查
# 闸门(任一不过即拒绝):
#   工作区干净 / 不落后 master / 提交署名完整 / 不触碰禁区文件 / 只在 dev 分支
# ============================================================
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('trae', 'kimi', 'doubao')]
    [string]$Agent,

    [string]$Title,
    [string]$Body = '',

    [switch]$NoMerge,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

$MainDir = 'D:\网站架构设计'
$Sites = @{
    trae   = @{ Dir = $MainDir;                    Branch = 'dev/trae';   DirList = $null }
    kimi   = @{ Dir = 'D:\网站架构设计-kimi';       Branch = 'dev/kimi';   DirList = $null }
    doubao = @{ Dir = 'D:\网站架构设计-doubao';     Branch = 'dev/doubao'; DirList = $null }
}
$AllDirs = @($MainDir, 'D:\网站架构设计-kimi', 'D:\网站架构设计-doubao')
$Site = $Sites[$Agent]

function Fail($msg) {
    Write-Host ''
    Write-Host "[X] $msg" -ForegroundColor Red
    Write-Host '    已停止, 未做任何远端改动。' -ForegroundColor Red
    exit 1
}

function Step($msg) { Write-Host "  -> $msg" -ForegroundColor Cyan }
function Ok($msg)   { Write-Host "  [OK] $msg" -ForegroundColor Green }

$gitCommon = (& git -C $Site.Dir rev-parse --git-common-dir 2>$null)
if ($LASTEXITCODE -ne 0) { Fail "找不到 git 仓库: $($Site.Dir)" }
$gitCommon = $gitCommon.Trim()
if (-not [System.IO.Path]::IsPathRooted($gitCommon)) { $gitCommon = Join-Path $Site.Dir $gitCommon }
$logPath = Join-Path $gitCommon 'ai-merge.log'

Write-Host ''
Write-Host "=== 自动合并: $Agent ($($Site.Branch)) ===" -ForegroundColor Cyan

# ---------- 闸门 1: 分支 ----------
$cur = (& git -C $Site.Dir rev-parse --abbrev-ref HEAD).Trim()
if ($cur -ne $Site.Branch) { Fail "所在分支是 $cur, 应为 $($Site.Branch)" }
Ok "分支正确: $cur"

# ---------- 闸门 2: 工作区干净 ----------
$dirty = (& git -C $Site.Dir status --porcelain | Measure-Object).Count
if ($dirty -gt 0) {
    & git -C $Site.Dir status --short
    Fail "工作区有 $dirty 个未提交改动, 先提交再合并。"
}
Ok '工作区干净'

# ---------- 同步远端 ----------
Step 'fetch origin'
& git -C $Site.Dir fetch --all --prune -q 2>$null

$behind = [int](& git -C $Site.Dir rev-list --count "HEAD..origin/master")
if ($behind -gt 0) { Fail "落后 master $behind 个提交, 先执行 git pull --rebase origin master" }
Ok '不落后 master'

$ahead = [int](& git -C $Site.Dir rev-list --count "origin/master..HEAD")
if ($ahead -eq 0) {
    Write-Host '  [i] 没有待合并的提交, 无事可做。' -ForegroundColor Yellow
    exit 0
}
Ok "待合并 $ahead 个提交"

# ---------- 闸门 3: 署名完整 ----------
$unsigned = @()
foreach ($h in (& git -C $Site.Dir log --no-merges --format='%H' "origin/master..HEAD")) {
    $msg = ((& git -C $Site.Dir log -1 --format='%B' $h) -join "`n")
    if ($msg -notmatch '\[ai:(trae|kimi|doubao|human)\]') { $unsigned += $h.Substring(0, 8) }
}
if ($unsigned.Count -gt 0) { Fail ("以下提交缺少 AI 署名: " + ($unsigned -join ', ')) }
Ok "全部提交署名完整"

# ---------- 闸门 4: 禁区文件 ----------
$patterns = @(
    '(^|/)\.env($|\.)', 'sshd_config', '\.pem$', '\.key$', '\.pfx$', '\.p12$',
    '\.tar$', '\.tgz$', '\.gz$', '\.dump$', '\.sql\.gz$', '(^|/)data/', '(^|/)logs?/'
)
$changed = & git -C $Site.Dir diff --name-only "origin/master...HEAD"
$hits = @()
foreach ($f in $changed) {
    foreach ($p in $patterns) {
        if ($f -match $p) { $hits += $f; break }
    }
}
if ($hits.Count -gt 0) {
    Write-Host '  命中禁区文件:' -ForegroundColor Yellow
    $hits | ForEach-Object { Write-Host "    $_" -ForegroundColor Yellow }
    Fail '改动包含敏感/大文件, 自动合并已拒绝, 请人工确认后走 PR。'
}
Ok "未触碰禁区文件 ($($changed.Count) 个文件)"

if ($DryRun) {
    Write-Host ''
    Write-Host '[DryRun] 全部闸门通过, 未推送、未开 PR、未合并。' -ForegroundColor Yellow
    exit 0
}

# ---------- 推送 ----------
if (-not $Title) { $Title = (& git -C $Site.Dir log -1 --format='%s') }
if (-not $Body)  { $Body  = "自动合并: $Agent 工位 $($Site.Branch) 的 $ahead 个提交。`n`n[ai:$Agent]" }

Step "push origin $($Site.Branch)"
& git -C $Site.Dir push origin $Site.Branch 2>&1 | Select-Object -Last 1
if ($LASTEXITCODE -ne 0) { Fail '推送失败' }

# ---------- 开 PR (已有则复用) ----------
$prNum = (& gh pr list --repo ccvccp/zhuxiang-jiu --head $Site.Branch --base master --state open --json number --jq '.[0].number' 2>$null)
if (-not $prNum) {
    Step '创建 PR'
    $prNum = (& gh pr create --repo ccvccp/zhuxiang-jiu --base master --head $Site.Branch --title $Title --body $Body 2>&1 | Select-Object -Last 1)
    $prNum = ($prNum -replace '.*/pull/', '').Trim()
} else {
    Ok "复用已有 PR #$prNum"
}

if ($NoMerge) {
    Write-Host ''
    Write-Host "  [i] 已开 PR #$prNum, 按 -NoMerge 要求不自动合并。" -ForegroundColor Yellow
    Write-Host "      https://github.com/ccvccp/zhuxiang-jiu/pull/$prNum" -ForegroundColor Gray
    exit 0
}

# ---------- 合并 ----------
Step "合并 PR #$prNum"
& gh pr merge $prNum --repo ccvccp/zhuxiang-jiu --merge 2>&1 | Select-Object -Last 3
if ($LASTEXITCODE -ne 0) { Fail "PR #$prNum 合并失败, 请到页面查看原因" }

$newMaster = (& git -C $MainDir rev-parse --short origin/master 2>$null)
Step '同步并推送三个工位'
foreach ($d in $AllDirs) {
    & git -C $d fetch -q origin 2>$null
    & git -C $d rebase origin/master 2>&1 | Out-Null
    $br = (& git -C $d rev-parse --abbrev-ref HEAD).Trim()
    & git -C $d push origin $br 2>&1 | Out-Null
}

$final = (& git -C $MainDir rev-parse --short origin/master)
Write-Host ''
Write-Host "=== 完成: PR #$prNum 已合并, master = $final ===" -ForegroundColor Green
"$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')`t$Agent`tPR#$prNum`tmaster=$final`t$ahead commits`t$Title" |
    Out-File -FilePath $logPath -Append -Encoding utf8
Write-Host "  合并记录: $logPath" -ForegroundColor Gray