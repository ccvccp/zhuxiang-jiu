# ============================================================
# 双 AI 工作区管理脚本 (Trae + Kimi)
# 用途: 为 Kimi 建立独立的 git worktree 工位, 避免与 Trae 抢同一份工作区
# 用法:
#   .\scripts\ai-worktree.ps1              # 查看两个工位状态
#   .\scripts\ai-worktree.ps1 -Init        # 创建 Kimi 工位并配置钩子
#   .\scripts\ai-worktree.ps1 -Remove      # 移除 Kimi 工位(有未提交改动会拒绝)
# 说明: worktree 共享同一个 .git 对象库, 不产生第二份仓库
#       详见 docs\AI协作开发规则.md
# ============================================================
param(
    [switch]$Init,
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$MainDir   = 'D:\网站架构设计'
$KimiDir   = 'D:\网站架构设计-kimi'
$KimiBranch = 'dev/kimi'
$TraeBranch = 'dev/trae'

function Write-Head($t) {
    Write-Host ''
    Write-Host "=== $t ===" -ForegroundColor Cyan
}

function Test-MainRepo {
    if (-not (Test-Path -LiteralPath (Join-Path $MainDir '.git'))) {
        Write-Host "找不到主仓库: $MainDir\.git" -ForegroundColor Red
        exit 1
    }
}

function Show-Status {
    Set-Location $MainDir
    Write-Head 'worktree 列表'
    git worktree list

    Write-Head '各工位分支与改动'
    $trees = @(
        @{ Path = $MainDir; Who = 'Trae' },
        @{ Path = $KimiDir; Who = 'Kimi' }
    )
    foreach ($t in $trees) {
        if (Test-Path -LiteralPath (Join-Path $t.Path '.git')) {
            $br = (git -C $t.Path rev-parse --abbrev-ref HEAD 2>$null)
            $dirty = (git -C $t.Path status --porcelain 2>$null | Measure-Object).Count
            $flag = if ($dirty -gt 0) { "有 $dirty 个未提交改动" } else { '干净' }
            $color = if ($dirty -gt 0) { 'Yellow' } else { 'Green' }
            Write-Host ("  {0,-6} {1,-28} 分支 {2,-14} {3}" -f $t.Who, $t.Path, $br, $flag) -ForegroundColor $color
        } else {
            Write-Host ("  {0,-6} {1,-28} (不存在)" -f $t.Who, $t.Path) -ForegroundColor DarkGray
        }
    }

    Write-Head '钩子配置'
    $hp = git config --get core.hooksPath 2>$null
    if ($hp) { Write-Host "  core.hooksPath = $hp" -ForegroundColor Green }
    else { Write-Host '  未配置 (AI 署名不会被校验), 执行 -Init 可自动配置' -ForegroundColor Yellow }
}

Test-MainRepo

# ---------------- 创建 ----------------
if ($Init) {
    Set-Location $MainDir

    # 1. 主仓库必须干净
    $mainDirty = (git status --porcelain | Measure-Object).Count
    if ($mainDirty -gt 0) {
        Write-Host "主仓库有 $mainDirty 个未提交改动, 请先提交或暂存后再建工位。" -ForegroundColor Red
        git status --short
        exit 1
    }

    # 2. Kimi 目录不能已存在
    if (Test-Path -LiteralPath $KimiDir) {
        $isWorktree = (git worktree list) -match [regex]::Escape($KimiDir)
        if ($isWorktree) {
            Write-Host "Kimi 工位已存在: $KimiDir, 无需重复创建。" -ForegroundColor Yellow
            Show-Status
            exit 0
        } else {
            Write-Host "目录 $KimiDir 已存在但不是 git worktree。" -ForegroundColor Red
            Write-Host '请先备份并移走该目录, 或手工确认后再重试。' -ForegroundColor Red
            exit 1
        }
    }

    # 3. 创建 worktree
    $branchExists = $false
    git rev-parse --verify $KimiBranch *> $null
    if ($LASTEXITCODE -eq 0) { $branchExists = $true }

    Write-Head '创建 Kimi 工位'
    if ($branchExists) {
        Write-Host "检出已存在分支 $KimiBranch"
        git worktree add $KimiDir $KimiBranch
    } else {
        Write-Host "新建分支 $KimiBranch 并检出"
        git worktree add $KimiDir -b $KimiBranch
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Host '创建失败, 请查看上面的报错。' -ForegroundColor Red
        exit 1
    }

    # 4. 配置钩子 (两个工位共享同一 .git, 设一次即可)
    Set-Location $MainDir
    git config core.hooksPath .githooks
    Write-Host '已配置 core.hooksPath = .githooks' -ForegroundColor Green

    # 5. 检查 dev/trae
    git rev-parse --verify $TraeBranch *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host ''
        Write-Host "提示: 分支 $TraeBranch 尚不存在, 建议现在创建并切换:" -ForegroundColor Yellow
        Write-Host "  git branch $TraeBranch" -ForegroundColor Gray
        Write-Host "  git checkout $TraeBranch" -ForegroundColor Gray
    }

    Write-Host ''
    Write-Host '完成。接下来需要在 Kimi 侧首次推送:' -ForegroundColor Green
    Write-Host "  cd $KimiDir" -ForegroundColor Gray
    Write-Host "  git push -u origin $KimiBranch" -ForegroundColor Gray

    Show-Status
    exit 0
}

# ---------------- 移除 ----------------
if ($Remove) {
    if (-not (Test-Path -LiteralPath $KimiDir)) {
        Write-Host "Kimi 工位不存在, 无需移除。" -ForegroundColor Yellow
        exit 0
    }
    Set-Location $MainDir
    $dirty = (git -C $KimiDir status --porcelain | Measure-Object).Count
    if ($dirty -gt 0) {
        Write-Host "Kimi 工位有 $dirty 个未提交改动, 已拒绝移除。" -ForegroundColor Red
        Write-Host '请先提交或备份这些改动。' -ForegroundColor Red
        git -C $KimiDir status --short
        exit 1
    }
    Write-Head '移除 Kimi 工位'
    git worktree remove $KimiDir
    if ($LASTEXITCODE -eq 0) {
        Write-Host "已移除 $KimiDir (分支 $KimiBranch 保留, 未被删除)" -ForegroundColor Green
    } else {
        Write-Host '移除失败, 请查看报错。' -ForegroundColor Red
    }
    exit 0
}

# ---------------- 默认: 状态 ----------------
Show-Status