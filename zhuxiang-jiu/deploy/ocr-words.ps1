param([string]$Path = 'c:\Users\ccvcc\xwechat_files\wxid_rz59hvfsj7rs22_39e6\temp\RWTemp\2026-10\e61800f5b719ff7c14cd9f16525617b1\ac606fba38d982d4075644353458106b.jpg')
# word-level OCR -> JSON (visual_agent P1: PII region locate)
# structure copied from proven ocr-one.ps1; coords on 2x image, /2 back to source
$big = "$env:TEMP\ocr_words.png"
python -c "from PIL import Image; im=Image.open(r'$Path'); im.resize((im.width*2, im.height*2), Image.LANCZOS).save(r'$big')"
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]

Function Await($WinRtTask, $ResultType) {
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($big)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
$result = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])

$words = @()
foreach ($line in $result.Lines) {
    foreach ($w in $line.Words) {
        $r = $w.BoundingRect
        $words += @{ text = [string]$w.Text; x = [math]::Round($r.X/2,1); y = [math]::Round($r.Y/2,1); w = [math]::Round($r.Width/2,1); h = [math]::Round($r.Height/2,1) }
    }
}
ConvertTo-Json -InputObject $words -Compress
