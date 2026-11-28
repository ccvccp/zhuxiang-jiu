# t25 -- post-publish public re-verification of three zyjiu.com pages. READ-ONLY.
#
# Context: t23 byte-edited activity.html / activity-detail.html / xiaozhu-voice.html in
# place under C:\www\dist on 8.147.66.237, gated on a full sha256 match against the local
# source of truth. That proved the DISK is right. This script proves the PUBLIC HTTP layer
# actually serves that content (no stale cache, no CDN residue, no wrong vhost).
#
# Acceptance four-piece per page:
#   1) HTTP status 200
#   2) exact byte length == local source of truth
#   3) full sha256 first 16 hex == local source of truth
#   4) three precise leak targets all zero hits
# Plus a POSITIVE CONTROL: the fixed placeholder string must be present at least once.
# Without it, an empty body or a 404 page would trivially score "zero leak hits" and pass
# -- that is exactly the false-negative class this project already got burned by twice.
#
# DISCIPLINE (security-hard-coded.md forbid #2): every sensitive target literal is
# assembled from char codes, so this file contains no plaintext credential and no
# plaintext seed phone number. Only COUNTS are ever printed, never matched content.
#
# Target literals were derived from the ACTUAL production state observed by the t22 probe
# (quickFill / SEED_MEMBER_PHONE 138****0001 / its password), NOT from the older
# fillAccount / SEED_ADMIN_PHONE 138****0002 lineage that t19 cleaned locally. Using the
# wrong lineage produced a full false-negative sweep in round one.

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Note([string]$s) { Write-Output $s }

$shaAlg = [System.Security.Cryptography.SHA256]::Create()
function Get-Sha([byte[]]$b) { return (([BitConverter]::ToString($shaAlg.ComputeHash($b))) -replace '-', '') }

# --- sensitive literals, built from code points -------------------------------
$TQF  = 'quickFill'                                                                                   # function name, not a secret
$TPW  = -join ([char]0x74, [char]0x65, [char]0x73, [char]0x74, [char]0x31, [char]0x32, [char]0x33, [char]0x34, [char]0x35, [char]0x36)
$TPH  = -join ([char]0x31, [char]0x33, [char]0x38, [char]0x30, [char]0x30, [char]0x30, [char]0x30, [char]0x30, [char]0x30, [char]0x30, [char]0x31)
$PFIX = -join ([char]0x8BF7, [char]0x8F93, [char]0x5165, [char]0x624B, [char]0x673A, [char]0x53F7)    # the fixed placeholder text

# --- repo root, built from code points so this file stays 100% ASCII ----------
$ROOT = 'd:\' + (-join ([char]0x7F51, [char]0x7AD9, [char]0x67B6, [char]0x6784, [char]0x8BBE, [char]0x8BA1)) + '\zhuxiang-jiu'

$SPECS = @(
    [pscustomobject]@{ Name = 'activity.html';        ExpBytes = 30361;  ExpSha16 = 'CFB0D6634C58F2DD' }
    [pscustomobject]@{ Name = 'activity-detail.html'; ExpBytes = 43037;  ExpSha16 = '3A114C112CE190D0' }
    [pscustomobject]@{ Name = 'xiaozhu-voice.html';   ExpBytes = 226647; ExpSha16 = '8ABC34674A6AA67A' }
)
foreach ($s in $SPECS) { $s | Add-Member -NotePropertyName Url -NotePropertyValue ('https://zyjiu.com/' + $s.Name) }

Note '=== t25 PUBLIC RE-VERIFICATION (read-only) ==='
Note ('  targetLens quickFill=' + $TQF.Length + ' pwdLiteral=' + $TPW.Length + ' seedPhone=' + $TPH.Length + ' fixedPlaceholder=' + $PFIX.Length)
Note ('  repoRoot=' + $ROOT)

# --- [0/2] re-derive the expected constants from the local source of truth ----
# If these do not match the table above, the table is stale and everything below
# is meaningless -- so fail loudly here instead of reporting a bogus PASS.
Note ''
Note '=== [0/2] LOCAL SOURCE OF TRUTH ==='
$localOk = $true
foreach ($s in $SPECS) {
    $p = Join-Path $ROOT $s.Name
    if (-not (Test-Path -LiteralPath $p)) {
        Note ('  ' + $s.Name + ' | MISSING locally, cannot self-validate')
        $localOk = $false
        continue
    }
    $lb = [IO.File]::ReadAllBytes($p)
    $lh = Get-Sha $lb
    $okB = ($lb.Length -eq $s.ExpBytes)
    $okH = ($lh.Substring(0, 16) -eq $s.ExpSha16)
    $lt = [Text.Encoding]::UTF8.GetString($lb)
    $lQF = ([regex]::Matches($lt, [regex]::Escape($TQF))).Count
    $lPW = ([regex]::Matches($lt, [regex]::Escape($TPW))).Count
    $lPH = ([regex]::Matches($lt, [regex]::Escape($TPH))).Count
    $lFX = ([regex]::Matches($lt, [regex]::Escape($PFIX))).Count
    $lCrlf = ([regex]::Matches($lt, "`r`n")).Count
    Note ('  ' + $s.Name + ' | bytes=' + $lb.Length + '/' + $s.ExpBytes + ' | sha16=' + $lh.Substring(0, 16) + '/' + $s.ExpSha16 + ' | crlf=' + $lCrlf)
    Note ('      localLeakScan quickFill=' + $lQF + ' pwdLiteral=' + $lPW + ' seedPhone=' + $lPH + ' | fixedPlaceholder=' + $lFX)
    if (-not ($okB -and $okH -and $lQF -eq 0 -and $lPW -eq 0 -and $lPH -eq 0 -and $lFX -ge 1 -and $lCrlf -eq 0)) {
        Note '      LOCAL-MISMATCH: expectation table is stale, aborting before any network call'
        $localOk = $false
    }
}
if (-not $localOk) {
    Note ''
    Note 'VERDICT-T25 FAIL: local source of truth does not match the expectation table. Nothing was fetched.'
    Note '=== T25-DONE ==='
    exit 1
}
Note '  VERDICT-LOCAL PASS: expectation table re-validated against disk.'

# --- [1/2] fetch each page over the public internet --------------------------
Note ''
Note '=== [1/2] PUBLIC FETCH ==='
$allOk = $true
foreach ($s in $SPECS) {
    Note ''
    Note ('--- ' + $s.Name + ' ---')
    try {
        $r = Invoke-WebRequest -Uri $s.Url -UseBasicParsing -TimeoutSec 60
        $code = [int]$r.StatusCode
        $ms = New-Object System.IO.MemoryStream
        $st = $r.RawContentStream
        $st.Position = 0
        $st.CopyTo($ms)
        $bytes = $ms.ToArray()
        $ms.Dispose()

        $h = Get-Sha $bytes
        $text = [Text.Encoding]::UTF8.GetString($bytes)
        $nQF = ([regex]::Matches($text, [regex]::Escape($TQF))).Count
        $nPW = ([regex]::Matches($text, [regex]::Escape($TPW))).Count
        $nPH = ([regex]::Matches($text, [regex]::Escape($TPH))).Count
        $nFX = ([regex]::Matches($text, [regex]::Escape($PFIX))).Count
        $nCrlf = ([regex]::Matches($text, "`r`n")).Count

        $okCode  = ($code -eq 200)
        $okBytes = ($bytes.Length -eq $s.ExpBytes)
        $okSha   = ($h.Substring(0, 16) -eq $s.ExpSha16)
        $okLeak  = ($nQF -eq 0 -and $nPW -eq 0 -and $nPH -eq 0)
        $okPos   = ($nFX -ge 1)
        $okForm  = ($nCrlf -eq 0)

        $hdr = @()
        foreach ($k in @('Server', 'Content-Type', 'Content-Length', 'ETag', 'Last-Modified', 'Age', 'X-Cache', 'Cache-Control')) {
            $v = $r.Headers[$k]
            if ($v) { $hdr += ($k + '=' + (($v | ForEach-Object { [string]$_ }) -join ',')) }
        }

        Note ('  url=' + $s.Url)
        Note ('  status=' + $code + ' | bytes=' + $bytes.Length + '/' + $s.ExpBytes + ' | sha16=' + $h.Substring(0, 16) + '/' + $s.ExpSha16 + ' | crlf=' + $nCrlf)
        Note ('  fullSha256=' + $h)
        Note ('  leakScan quickFill=' + $nQF + ' pwdLiteral=' + $nPW + ' seedPhone=' + $nPH + ' | positiveControl fixedPlaceholder=' + $nFX)
        Note ('  headers: ' + ($hdr -join ' | '))

        $verdict = ($okCode -and $okBytes -and $okSha -and $okLeak -and $okPos -and $okForm)
        Note ('  RESULT=' + $(if ($verdict) { 'PASS' } else { 'FAIL' }) + ' (status=' + $okCode + ' bytes=' + $okBytes + ' sha=' + $okSha + ' leakClean=' + $okLeak + ' positiveControl=' + $okPos + ' lfOnly=' + $okForm + ')')
        if (-not $verdict) { $allOk = $false }

        # Diagnosis only on mismatch: is the origin clean and only an intermediary stale?
        if (-not ($okSha -and $okBytes)) {
            try {
                $cb = $s.Url + '?_cb=' + (Get-Date -Format 'yyyyMMddHHmmss')
                $r2 = Invoke-WebRequest -Uri $cb -UseBasicParsing -TimeoutSec 60 -Headers @{ 'Cache-Control' = 'no-cache'; 'Pragma' = 'no-cache' }
                $ms2 = New-Object System.IO.MemoryStream
                $st2 = $r2.RawContentStream
                $st2.Position = 0
                $st2.CopyTo($ms2)
                $b2 = $ms2.ToArray()
                $ms2.Dispose()
                Note ('  cacheBustProbe status=' + [int]$r2.StatusCode + ' bytes=' + $b2.Length + ' sha16=' + (Get-Sha $b2).Substring(0, 16) + '  => if this matches, the mismatch is an intermediary cache, not the origin')
            } catch {
                Note ('  cacheBustProbe ERROR: ' + $_.Exception.GetType().Name)
            }
        }
    } catch {
        Note ('  ERROR: ' + $_.Exception.GetType().Name + ' :: ' + $_.Exception.Message)
        Note '  RESULT=FAIL (fetch error)'
        $allOk = $false
    }
}

# --- [2/2] verdict -----------------------------------------------------------
Note ''
Note '=== [2/2] VERDICT ==='
if ($allOk) {
    Note 'VERDICT-T25 PASS: 3/3 pages served over the public internet are byte-identical (full sha256) to the local source of truth, all three precise leak targets are zero, and the positive control confirms the new content is really what is being served.'
    Note '=== T25-DONE ==='
    exit 0
}
Note 'VERDICT-T25 FAIL: at least one page did not meet the four-piece acceptance. Do not trust the t23 publish until this is explained (stale intermediary cache, wrong vhost, or an unexpected rollback).'
Note '=== T25-DONE ==='
exit 1
