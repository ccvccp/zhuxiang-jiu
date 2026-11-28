$ErrorActionPreference = 'Stop'
$T = 'C:\Users\ccvcc\AppData\Local\Temp\trae_pub3x8147.ps1'
$lines = [IO.File]::ReadAllLines($T)
for ($i = 0; $i -lt $lines.Count; $i++) {
    $l = $lines[$i]
    $bad = @()
    foreach ($ch in $l.ToCharArray()) {
        if ([int][char]$ch -gt 127) { $bad += ('U+' + ('{0:X4}' -f [int][char]$ch)) }
    }
    if ($bad.Count -gt 0) {
        Write-Output ('L' + ($i + 1) + ' count=' + $bad.Count + ' cps=' + ($bad -join ','))
        Write-Output ('   asciiOnly=' + ($l -replace '[^\x20-\x7E]', '?'))
    }
}
Write-Output '=== LOCATE-DONE ==='
