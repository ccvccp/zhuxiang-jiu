# ============================================================
# 三方 AI 工作区管理脚本 (Trae + Kimi + 豆包)
# 用途: 为每个 AI 建立独立的 git worktree 工位, 避免互相覆盖工作区
# 用法:
#   .\scripts\ai-worktree.ps1                       # 查看三个工位状态
#   .\scripts\ai-worktree.ps1 -Agent kimi  -Init    # 创建 Kimi 工位
#   .\scripts\ai-worktree.ps1 -Agent doubao -Init   # 创建豆包工位
#   .\scripts\ai-worktree.ps1 -Agent all   -Init    # 一次性建好 kimi + doubao
#   .\scripts\ai-worktree.ps1 -Agent doubao -Remove # 移除豆包工位(有未提交改动会拒绝)
# 说明: worktree 共享同一个 .git 对象库, 不产生第二份仓库
#       主工位 D:\网站架构设计 (dev/trae) 不可移除
#       详见 docs\AI协作开发规则.md
# ============================================================
param(
    [ValidateSet('all', 'trae', 'kimi', 'doubao')]
    [string]$Agent = 'all',
    [switch]$Init,
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'

$MainDir = 'D:\网站架构设计'

# 工位注册表: 主工位 trae 固定, 其余按目录约定推导
$Sites = [ordered]@{
    trae   = @{ Who = 'Trae';  Dir = $MainDir;                     Branch = 'dev/trae';   Primary = $true  }
    kimi   = @{ Who = 'Kimi';  Dir = 'D:\网站架构设计-kimi';        Branch = 'dev/kimi';   Primary = $false }
    doubao = @{ Who = '豆包';  Dir = 'D:\网站架构设计-doubao';      Branch = 'dev/doubao'; Primary = $false }
}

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

function Get-Targets {
    if ($Agent -eq 'all') { return @('trae', 'kimi', 'doubao') }
    return @($Agent)
}

function Show-Status {
    Set-Location $MainDir

    Write-Head 'worktree 列表'
    git worktree list

    Write-Head '各工位分支与改动'
    foreach ($key in $Sites.Keys) {
        $s = $Sites[$key]
        if (Test-Path -LiteralPath (Join-Path $s.Dir '.git')) {
            $br = (git -C $s.Dir rev-parse --abbrev-ref HEAD 2>$null)
            $dirty = (git -C $s.Dir status --porcelain 2>$null | Measure-Object).Count
            $behind = (git -C $s.Dir rev-list --count "HEAD..master" 2>$null)
            $flag = if ($dirty -gt 0) { "有 $dirty 个未提交改动" } else { '干净' }
            $color = if ($dirty -gt 0) { 'Yellow' } else { 'Green' }
            $drift = if ($s.Branch -and $br -ne $s.Branch) { "  [偏离应为 $($s.Branch)]" } else { '' }
            Write-Host ("  {0,-4} {1,-30} 分支 {2,-12} {3}, 落后 master {4} 个提交{5}" -f $s.Who, $s.Dir, $br, $flag, $behind, $drift) -ForegroundColor $color
        } else {
            Write-Host ("  {0,-4} {1,-30} (工位不存在)" -f $s.Who, $s.Dir) -ForegroundColor DarkGray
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

    $mainDirty = (git status --porcelain | Measure-Object).Count
    if ($mainDirty -gt 0) {
        Write-Host "提示: 主工位有 $mainDirty 个未提交改动 (不影响创建 worktree, 但请注意不要与正在工作的 AI 冲突)" -ForegroundColor Yellow
    }

    foreach ($key in (Get-Targets)) {
        $s = $Sites[$key]

        # 主工位只校验, 不创建
        if ($s.Primary) {
            $cur = git branch --show-current
            if ($cur -ne $s.Branch) {
                Write-Host "主工位当前在 $cur, 应为 $($s.Branch)。请执行: git checkout $($s.Branch)" -ForegroundColor Yellow
            } else {
                Write-Host "主工位正常: $($s.Dir) 位于 $($s.Branch)" -ForegroundColor Green
            }
            continue
        }

        if (Test-Path -LiteralPath $s.Dir) {
            $isWorktree = (git worktree list) -match [regex]::Escape($s.Dir)
            if ($isWorktree) {
                Write-Host "$($s.Who) 工位已存在: $($s.Dir), 无需重复创建。" -ForegroundColor Yellow
            } else {
                Write-Host "目录 $($s.Dir) 已存在但不是 git worktree, 已跳过。" -ForegroundColor Red
                Write-Host '请先备份并移走该目录, 或手工确认后再重试。' -ForegroundColor Red
            }
            continue
        }

        $branchExists = $false
        git rev-parse --verify $s.Branch *> $null
        if ($LASTEXITCODE -eq 0) { $branchExists = $true }

        Write-Head "创建 $($s.Who) 工位"
        if ($branchExists) {
            Write-Host "检出已存在分支 $($s.Branch)"
            git worktree add $s.Dir $s.Branch
        } else {
            Write-Host "新建分支 $($s.Branch) (基于 master) 并检出"
            git worktree add $s.Dir -b $s.Branch master
        }
        if ($LASTEXITCODE -ne 0) {
            Write-Host "创建 $($s.Who) 工位失败, 请查看上面的报错。" -ForegroundColor Red
            continue
        }

        # 钩子只需在共享仓库配置一次
        git config core.hooksPath .githooks

        $remoteExists = (git ls-remote --heads origin $s.Branch 2>$null)
        if (-not $remoteExists) {
            Write-Host "首次推送: cd $($s.Dir); git push -u origin $($s.Branch)" -ForegroundColor Gray
        }
    }

    Write-Host ''
    Write-Host '已配置 core.hooksPath = .githooks (三个工位共享)' -ForegroundColor Green
    Show-Status
    exit 0
}

# ---------------- 移除 ----------------
if ($Remove) {
    if ($Agent -eq 'all') {
        Write-Host '拒绝: -Remove 必须明确指定一个 AI (-Agent trae|kimi|doubao)，不支持 all。' -ForegroundColor Red
        exit 1
    }

    $s = $Sites[$Agent]
    if ($s.Primary) {
        Write-Host "拒绝: $($s.Who) 是主工位 ($($s.Dir))，不可移除。" -ForegroundColor Red
        Write-Host '主工位就是权威副本本身，ECS 只挂载它。' -ForegroundColor Gray
        exit 1
    }

    if (-not (Test-Path -LiteralPath $s.Dir)) {
        Write-Host "$($s.Who) 工位不存在, 无需移除。" -ForegroundColor Yellow
        exit 0
    }

    Set-Location $MainDir
    $dirty = (git -C $s.Dir status --porcelain | Measure-Object).Count
    if ($dirty -gt 0) {
        Write-Host "$($s.Who) 工位有 $dirty 个未提交改动, 已拒绝移除。" -ForegroundColor Red
        Write-Host '请先提交或备份这些改动。' -ForegroundColor Red
        git -C $s.Dir status --short
        exit 1
    }

    Write-Head "移除 $($s.Who) 工位"
    git worktree remove $s.Dir
    if ($LASTEXITCODE -eq 0) {
        Write-Host "已移除 $($s.Dir) (分支 $($s.Branch) 保留, 未被删除)" -ForegroundColor Green
    } else {
        Write-Host '移除失败, 请查看报错。' -ForegroundColor Red
    }
    exit 0
}

# ---------------- 默认: 状态 ----------------
Show-Status