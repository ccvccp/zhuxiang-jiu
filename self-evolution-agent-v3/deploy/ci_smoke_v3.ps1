<#
.SYNOPSIS
V3.0 全场景冒烟测试脚本（Windows PowerShell 版）
.DESCRIPTION
覆盖：语法校验、功效检查、配置健康、模型场景兼容、网站场景全流程、
      门槛拦截、红线拦截。任一步与预期退出码不符即中断并输出日志。
#>

$ErrorActionPreference = "Stop"
$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ScriptRoot

$ConfigPath    = "..\config\acceptance_gate_config_v2.yaml"
$OverlayPath   = "..\config\website_overlay_v3.yaml"
$EnginePath    = "..\engine\gate_engine_v2.py"
$CalibratePath = "..\engine\gate_threshold_calibration_v2.py"
$FixtureDir    = "..\fixtures"
$LogFile       = "$env:TEMP\gate_smoke_step.log"

function Test-ExitCode {
    param([int]$ExpectedCode, [scriptblock]$Command)
    try {
        & $Command 2>&1 | Out-File -FilePath $LogFile -Encoding utf8
        $ActualCode = $LASTEXITCODE
    }
    catch {
        $ActualCode = 1
        $_ | Out-File -FilePath $LogFile -Encoding utf8
    }
    if ($ActualCode -ne $ExpectedCode) {
        Write-Host "[FAIL] 期望退出码=$ExpectedCode 实际=$ActualCode" -ForegroundColor Red
        Get-Content $LogFile -Tail 20
        exit 1
    }
    Write-Host "[OK]   退出码=$ActualCode" -ForegroundColor Green
}

Write-Host "====== V3.0 全场景冒烟测试开始 ======" -ForegroundColor Cyan

Write-Host "== 0. 引擎脚本语法校验 =="
Test-ExitCode -ExpectedCode 0 -Command {
    python -m py_compile $CalibratePath
    python -m py_compile $EnginePath
}

Write-Host "== 1. 模型场景：pass@1 重复 5 次功效不足，期望退出码 1 =="
Test-ExitCode -ExpectedCode 1 -Command {
    python $CalibratePath --config $ConfigPath --change-type inference_kernel `
        --noise "pass_at_1=0.012,5" --check
}

Write-Host "== 2. 模型场景：默认配置健康，期望退出码 0 =="
Test-ExitCode -ExpectedCode 0 -Command {
    python $CalibratePath --config $ConfigPath --change-type inference_kernel --check
}

Write-Host "== 3. 网站场景：生成标定叠加配置，期望退出码 0 =="
Test-ExitCode -ExpectedCode 0 -Command {
    python $CalibratePath --config $ConfigPath --overlay $OverlayPath `
        --change-type database_optimization `
        --out "..\config\resolved_website.yaml" --check
}

Write-Host "== 4. 模型场景：G1 代理门禁通过，期望退出码 0 =="
Test-ExitCode -ExpectedCode 0 -Command {
    python $EnginePath --config $ConfigPath `
        --manifest "$FixtureDir\ai_model\manifest_g1_pass.json" --gate G1_proxy
}

Write-Host "== 5. 模型场景：G2 全量门禁通过，期望退出码 0 =="
Test-ExitCode -ExpectedCode 0 -Command {
    python $EnginePath --config $ConfigPath `
        --manifest "$FixtureDir\ai_model\manifest_g2.json" --gate G2_full_offline
}

Write-Host "== 6. 网站场景：数据库优化 G2 通过，期望退出码 0 =="
Test-ExitCode -ExpectedCode 0 -Command {
    python $EnginePath --config $ConfigPath --overlay $OverlayPath `
        --manifest "$FixtureDir\website\manifest_g2_db_opt_pass.json" --gate G2_full_offline
}

Write-Host "== 7. 模型场景：显存越带拦截，期望退出码 1 =="
Test-ExitCode -ExpectedCode 1 -Command {
    python $EnginePath --config $ConfigPath `
        --manifest "$FixtureDir\ai_model\manifest_g2_guardrail_breach.json" --gate G2_full_offline
}

Write-Host "== 8. 网站场景：5xx 错误率越线拦截，期望退出码 1 =="
Test-ExitCode -ExpectedCode 1 -Command {
    python $EnginePath --config $ConfigPath --overlay $OverlayPath `
        --manifest "$FixtureDir\website\manifest_g2_error_breach.json" --gate G2_full_offline
}

Write-Host "== 9. 网站场景：修改 WAF 红线命中，期望退出码 1 =="
Test-ExitCode -ExpectedCode 1 -Command {
    python $EnginePath --config $ConfigPath --overlay $OverlayPath `
        --manifest "$FixtureDir\website\manifest_g2_redline_hit.json" --gate G0_static
}

Write-Host "== 10. 兼容性：纯 V2.0 配置正常运行，期望退出码 0 =="
Test-ExitCode -ExpectedCode 0 -Command {
    python $CalibratePath --config $ConfigPath --check
}

Write-Host "====== 全部冒烟测试通过 ======" -ForegroundColor Green
exit 0
