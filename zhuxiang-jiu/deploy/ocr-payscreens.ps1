# OCR: 5 张支付流程截图批量核对
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]

$dir = 'c:\Users\ccvcc\xwechat_files\wxid_rz59hvfsj7rs22_39e6\temp\RWTemp\2026-10\e61800f5b719ff7c14cd9f16525617b1'
$files = @('ac606fba38d982d4075644353458106b','040d3a8d65d937171eab22e3b54e45fa','72c3ee531728e57e442da917aeb280f0','f963e9fc201d7acb01a296d4eebfad69','8a3ac266d22ad1f25520909bfc24ce99')

Function Await($WinRtTask, $ResultType) {
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
$i = 0
foreach ($f in $files) {
    $i++
    $src = Join-Path $dir "$f.jpg"
    $big = "$env:TEMP\pay_$i.png"
    python -c "from PIL import Image; im=Image.open(r'$src'); im.resize((im.width*2, im.height*2), Image.LANCZOS).save(r'$big')"
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($big)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $result = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    Write-Host "===== 截图 $i ====="
    Write-Host $result.Text
    Write-Host ''
}
