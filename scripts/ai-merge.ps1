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
# 兼容性:
#   Windows PowerShell 5.1 与 PowerShell 7 均可运行; 脚本文件须为 UTF-8 BOM,
#   否则 5.1 会按 GBK 解码导致中文乱码。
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

# git / gh 会向 stderr 写进度信息, Windows PowerShell 5.1 在 Stop 模式下会把
# 这些内容当作 NativeCommandError 直接中止脚本。因此这里用 Continue, 每一步
# 都显式检查 $LASTEXITCODE, 失败一律走 Fail 退出, 不会静默继续。
$ErrorActionPreference = 'Continue'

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

# ---------- 定位 GitHub CLI ----------
# Kimi / Trae 客户端进程可能在 gh 安装之前就已启动, 其子进程继承的是旧 PATH,
# 单纯 Get-Command 会报"找不到"。这里回落到常见安装路径, 保证脚本自给自足。
$GhExe = $null
$ghCmd = Get-Command gh -CommandType Application -ErrorAction SilentlyContinue
if ($ghCmd) { $GhExe = $ghCmd.Source }
if (-not $GhExe) {
    $ghCandidates = @(
        'C:\Program Files\GitHub CLI\gh.exe',
        'C:\Program Files (x86)\GitHub CLI\gh.exe',
        (Join-Path $env:LOCALAPPDATA 'GitHubCLI\gh.exe'),
        'C:\ProgramData\chocolatey\bin\gh.exe',
        (Join-Path $env:USERPROFILE 'scoop\shims\gh.exe')
    )
    foreach ($c in $ghCandidates) {
        if (Test-Path -LiteralPath $c) { $GhExe = $c; break }
    }
}
if (-not $GhExe) {
    Fail '找不到 GitHub CLI (gh)。请执行 winget install --id GitHub.cli 后重新打开终端再试。'
}

# 日志统一写到主仓库的 .git 目录。worktree 下 .git 是"指针文件"而非目录,
# 往它下面写文件会报"找不到路径的一部分", 因此必须解析出公共 .git 目录:
#   1) 优先 --path-format=absolute (Git 2.31+), 直接给绝对路径
#   2) 老版本 git 回落 --git-common-dir, 若为相对路径则相对工位目录解析
#   3) 若拿到的仍是 worktree 指针文件, 顺着 gitdir 上溯两级
$gitCommon = (& git -C $Site.Dir rev-parse --path-format=absolute --git-common-dir 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $gitCommon) {
    $gitCommon = (& git -C $Site.Dir rev-parse --git-common-dir 2>$null)
}
if ($LASTEXITCODE -ne 0 -or -not $gitCommon) { Fail "找不到 git 仓库: $($Site.Dir)" }
$gitCommon = (($gitCommon | Select-Object -First 1) -as [string]).Trim()
if (-not [System.IO.Path]::IsPathRooted($gitCommon)) { $gitCommon = Join-Path $Site.Dir $gitCommon }
$gitCommon = [System.IO.Path]::GetFullPath($gitCommon)
if (Test-Path -LiteralPath $gitCommon -PathType Leaf) {
    # 指针文件是 UTF-8 无 BOM, Windows PowerShell 5.1 默认按 GBK 读取会把
    # 中文路径解码成乱码, 必须显式指定 -Encoding UTF8
    $pointer = (Get-Content -LiteralPath $gitCommon -TotalCount 1 -Encoding UTF8) -replace '^gitdir:\s*', ''
    if ($pointer) { $gitCommon = Split-Path (Split-Path $pointer.Trim() -Parent) -Parent }
}
if (-not (Test-Path -LiteralPath $gitCommon -PathType Container)) { Fail "无法定位 .git 目录: $gitCommon" }
$logPath = Join-Path $gitCommon 'ai-merge.log'

Write-Host ''
Write-Host "=== 自动合并: $Agent ($($Site.Branch)) ===" -ForegroundColor Cyan
Write-Host "  gh: $GhExe" -ForegroundColor DarkGray

# gh 登录态检查: token 过期时宁可提前退出, 不要等到 PR 阶段才报错
$authOut = @(& $GhExe auth status 2>&1 | ForEach-Object { "$_" })
if ($LASTEXITCODE -ne 0) {
    Fail ("gh 未登录或 token 失效, 请先执行 gh auth login。`n    " + (($authOut | Select-Object -First 2) -join "`n    "))
}

# ---------- 闸门 1: 分支 ----------
$cur = (& git -C $Site.Dir rev-parse --abbrev-ref HEAD 2>$null).Trim()
if ($cur -ne $Site.Branch) { Fail "所在分支是 $cur, 应为 $($Site.Branch)" }
Ok "分支正确: $cur"

# ---------- 闸门 2: 工作区干净 ----------
$dirty = (& git -C $Site.Dir status --porcelain 2>$null | Measure-Object).Count
if ($LASTEXITCODE -ne 0) { Fail '读取工作区状态失败' }
if ($dirty -gt 0) {
    & git -C $Site.Dir status --short
    Fail "工作区有 $dirty 个未提交改动, 先提交再合并。"
}
Ok '工作区干净'

# ---------- 同步远端 ----------
Step 'fetch origin'
& git -C $Site.Dir fetch --all --prune -q 2>$null
if ($LASTEXITCODE -ne 0) { Fail 'fetch 失败, 检查网络或远程仓库地址' }

$behind = [int](& git -C $Site.Dir rev-list --count "HEAD..origin/master" 2>$null)
if ($behind -gt 0) { Fail "落后 master $behind 个提交, 先执行 git pull --rebase origin master" }
Ok '不落后 master'

$ahead = [int](& git -C $Site.Dir rev-list --count "origin/master..HEAD" 2>$null)
if ($ahead -eq 0) {
    Write-Host '  [i] 没有待合并的提交, 无事可做。' -ForegroundColor Yellow
    exit 0
}
Ok "待合并 $ahead 个提交"

# ---------- 闸门 3: 署名完整 ----------
$unsigned = @()
foreach ($h in (& git -C $Site.Dir log --no-merges --format='%H' "origin/master..HEAD" 2>$null)) {
    if (-not $h) { continue }
    $msg = ((& git -C $Site.Dir log -1 --format='%B' $h 2>$null) -join "`n")
    if ($msg -notmatch '\[ai:(trae|kimi|doubao|human)\]') { $unsigned += $h.Substring(0, 8) }
}
if ($unsigned.Count -gt 0) { Fail ("以下提交缺少 AI 署名: " + ($unsigned -join ', ')) }
Ok "全部提交署名完整"

# ---------- 闸门 4: 禁区文件 ----------
$patterns = @(
    '(^|/)\.env($|\.)', 'sshd_config', '\.pem$', '\.key$', '\.pfx$', '\.p12$',
    '\.tar$', '\.tgz$', '\.gz$', '\.dump$', '\.sql\.gz$', '(^|/)data/', '(^|/)logs?/'
)
$changed = @(& git -C $Site.Dir diff --name-only "origin/master...HEAD" 2>$null | Where-Object { $_ })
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
if (-not $Title) { $Title = (& git -C $Site.Dir log -1 --format='%s' 2>$null) }
if (-not $Body)  { $Body  = "自动合并: $Agent 工位 $($Site.Branch) 的 $ahead 个提交。`n`n[ai:$Agent]" }

Step "push origin $($Site.Branch)"
$pushOut = @(& git -C $Site.Dir push origin $Site.Branch 2>&1 | ForEach-Object { "$_" })
$pushOut | Select-Object -Last 2
if ($LASTEXITCODE -ne 0) { Fail ('推送失败。' + (($pushOut | Select-Object -Last 3) -join ' | ')) }
Ok '推送完成'

# ---------- 开 PR (已有则复用) ----------
$prNum = $null
$existOut = @(& $GhExe pr list --repo ccvccp/zhuxiang-jiu --head $Site.Branch --base master --state open --json number --jq '.[0].number' 2>&1 | ForEach-Object { "$_" })
if ($LASTEXITCODE -eq 0 -and $existOut) {
    $cand = ($existOut | Select-Object -First 1).Trim()
    if ($cand -match '^\d+$') { $prNum = $cand }
}
if ($prNum) {
    Ok "复用已有 PR #$prNum"
} else {
    Step '创建 PR'
    $createOut = @(& $GhExe pr create --repo ccvccp/zhuxiang-jiu --base master --head $Site.Branch --title $Title --body $Body 2>&1 | ForEach-Object { "$_" })
    if ($LASTEXITCODE -ne 0) {
        Fail ('创建 PR 失败: ' + (($createOut | Select-Object -Last 3) -join ' | '))
    }
    $prUrl = (($createOut | Where-Object { "$_" -match '/pull/\d+' }) | Select-Object -Last 1)
    $prNum = ($prUrl -replace '.*/pull/', '').Trim()
    if ($prNum -notmatch '^\d+$') { Fail "无法解析 PR 编号, 原始输出: $prUrl" }
    Ok "已创建 PR #$prNum"
}

if ($NoMerge) {
    Write-Host ''
    Write-Host "  [i] 已开 PR #$prNum, 按 -NoMerge 要求不自动合并。" -ForegroundColor Yellow
    Write-Host "      https://github.com/ccvccp/zhuxiang-jiu/pull/$prNum" -ForegroundColor Gray
    exit 0
}

# ---------- 合并 ----------
Step "合并 PR #$prNum"
$mergeOut = @(& $GhExe pr merge $prNum --repo ccvccp/zhuxiang-jiu --merge 2>&1 | ForEach-Object { "$_" })
$mergeOut | Select-Object -Last 3
if ($LASTEXITCODE -ne 0) { Fail "PR #$prNum 合并失败, 请到页面查看原因" }
Ok 'PR 已合并'

# ---------- 同步三个工位 ----------
Step '同步并推送三个工位'
$syncFail = @()
foreach ($d in $AllDirs) {
    if (-not (Test-Path -LiteralPath $d)) { $syncFail += "$d (目录不存在)"; continue }
    & git -C $d fetch -q origin 2>$null
    $rbOut = @(& git -C $d rebase origin/master 2>&1 | ForEach-Object { "$_" })
    if ($LASTEXITCODE -ne 0) {
        $syncFail += "$d (rebase 失败)"
        $rbOut | Select-Object -Last 3 | ForEach-Object { Write-Host "      $_" -ForegroundColor Yellow }
        continue
    }
    $br = (& git -C $d rev-parse --abbrev-ref HEAD 2>$null).Trim()
    $pushSync = @(& git -C $d push origin $br 2>&1 | ForEach-Object { "$_" })
    if ($LASTEXITCODE -ne 0) {
        $syncFail += "$d (push $br 失败)"
        $pushSync | Select-Object -Last 2 | ForEach-Object { Write-Host "      $_" -ForegroundColor Yellow }
    }
}

$final = (& git -C $MainDir rev-parse --short origin/master 2>$null)
Write-Host ''
if ($syncFail.Count -gt 0) {
    Write-Host "=== PR #$prNum 已合并, master = $final, 但工位同步有失败 ===" -ForegroundColor Yellow
    $syncFail | ForEach-Object { Write-Host "    $_" -ForegroundColor Yellow }
} else {
    Write-Host "=== 完成: PR #$prNum 已合并, master = $final ===" -ForegroundColor Green
}

# 合并已经成功, 日志写失败不应影响退出码, 只提示
$logLine = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')`t$Agent`tPR#$prNum`tmaster=$final`t$ahead commits`t$Title`r`n"
try {
    [System.IO.File]::AppendAllText($logPath, $logLine, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "  合并记录: $logPath" -ForegroundColor Gray
} catch {
    Write-Host "  [!] 合并已完成, 但写入日志失败: $($_.Exception.Message)" -ForegroundColor Yellow
}

if ($syncFail.Count -gt 0) { exit 2 }
exit 0