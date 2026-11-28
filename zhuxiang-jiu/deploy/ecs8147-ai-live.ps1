# ECS: LLM 自动抽取真实联调(key 只在服务器进程内使用, 不回显不落盘)
$ErrorActionPreference = 'Stop'
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/aipkg-20261019.tgz' -OutFile C:\tmp8147\aipkg.tgz -UseBasicParsing
New-Item -ItemType Directory -Force -Path C:\tmp8147\ai2 | Out-Null
cmd /c "tar -xzf C:\tmp8147\aipkg.tgz -C C:\tmp8147\ai2 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Host '!! 解压失败'; exit 1 }
# 从 backend .env 提取 LLM 配置注入进程 env(仅本进程)
Get-Content C:\backend\.env | Where-Object { $_ -match '^(XIAOZHU_LLM_BASE_URL|XIAOZHU_LLM_API_KEY|DASHSCOPE_API_KEY|LLM_MODEL_PROMO)=' } | ForEach-Object {
    $kv = $_ -split '=', 2
    [Environment]::SetEnvironmentVariable($kv[0], $kv[1], 'Process')
}
Write-Host ("LLM 配置已注入: BASE_URL=" + ($null -ne $env:XIAOZHU_LLM_BASE_URL) + " KEY=" + ($null -ne $env:XIAOZHU_LLM_API_KEY -or $null -ne $env:DASHSCOPE_API_KEY) + " MODEL=" + $env:LLM_MODEL_PROMO)
$py = @'
import json, sys, traceback
sys.path.insert(0, r"C:\tmp8147\ai2")
out = []
try:
    from triple_extractor import TripleExtractor
    from triple_extractor.extractor import EnvLLMClient
    c = EnvLLMClient()
    out.append("client available: %s (model=%s)" % (c.available, c.model))
    ex = TripleExtractor(llm=c if c.available else None)
    samples = [
        "修复订单结算页 totalQty 未定义导致支付中断, 根因是 bundle 内使用未声明变量, 全局预置兜底",
        "新增部署铁律: 改 js/css 必须全站 v= 升位, 源自 immutable 缓存 30 天不回源事故",
        "商品图片改为相对路径, 解决 zxjiu.com 未备案 HTTPS 证书无效导致外链图被拦",
    ]
    for s in samples:
        r = ex.extract(s, timestamp="2026-10-19T20:00:00")
        out.append("--- mode=%s err=%s" % (r.mode, r.error))
        for cd in r.candidates:
            out.append("    %s -%s-> %s (conf=%.2f)" % (cd.subject, cd.predicate, cd.object, cd.confidence))
except Exception:
    out.append("CRASH: " + traceback.format_exc())
open(r"C:\tmp8147\ai2\result.txt", "w", encoding="utf-8").write("\n".join(out))
'@
[IO.File]::WriteAllText('C:\tmp8147\ai2\run.py', $py, [Text.UTF8Encoding]::new($false))
& C:\Python312\python.exe C:\tmp8147\ai2\run.py
Get-Content C:\tmp8147\ai2\result.txt -Encoding UTF8 | ForEach-Object { Write-Host $_ }
Write-Host 'AI-LIVE-DONE'
