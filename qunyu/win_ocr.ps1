# Windows 自带 OCR（Windows.Media.Ocr）的批处理包装。
#
# 为什么用 PowerShell 而不是 winsdk：winsdk 要 pip 装，装完 exe 还得跟着打包；
# 而 WinRT 投影 Windows PowerShell 5.1 本来就带，零依赖、零体积。
# 一次进程处理整批文件，避免每张图重启进程——单次启动约 300ms，几百张就是
# 几分钟的纯开销。
#
# 为什么用「清单文件」传路径而不是命令行参数：Windows 路径带中文、空格、引号，
# 经 PowerShell 参数绑定会被合并或截断（试过，两个路径会并成一个）。
# 清单一行一个路径，UTF-8 读写，不经过 shell 解析。
#
# 用法：
#   powershell -File win_ocr.ps1 -List in.txt -Out out.jsonl
# 输出：每张图一行 JSON
#   {"path":"...","ok":true,"text":"...","lang":"zh-Hans-CN","ms":123,"err":""}

param(
    [Parameter(Mandatory = $true)][string]$List,
    [Parameter(Mandatory = $true)][string]$Out,
    # 识别前放大倍数。Windows OCR 对小字很吃力，放大 2~3 倍再识别明显更准；
    # 太大反而变慢且边缘发虚，实测 2 倍最稳。
    [double]$Scale = 2.0
)

$ErrorActionPreference = 'Stop'

$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]
Add-Type -AssemblyName System.Runtime.WindowsRuntime

# WinRT 的异步 API 在 PS 里不能 await，要手工转成 Task 再 Wait。
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

function Await($op, $type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    $task.Wait(-1) | Out-Null
    $task.Result
}

# 优先简体中文；系统没装中文包时退回用户配置语言，再不行取第一个可用语言。
$engine = $null
try { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('zh-Hans')) } catch { }
if ($null -eq $engine) {
    try { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() } catch { }
}
if ($null -eq $engine) {
    $langs = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
    if ($langs.Count -gt 0) { try { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langs[0]) } catch { } }
}

# 用 .NET 直接读，不用 Get-Content：管道会把行包成 PSObject，
# 传给 WinRT 的 GetFileFromPathAsync 就报「参数错误」，排查起来很费劲。
$paths = @([System.IO.File]::ReadAllLines($List, [System.Text.Encoding]::UTF8) | Where-Object { $_.Trim() -ne '' })
$writer = New-Object System.IO.StreamWriter($Out, $false, (New-Object System.Text.UTF8Encoding($false)))

try {
    if ($null -eq $engine) {
        foreach ($p in $paths) {
            $writer.WriteLine((@{ path = $p; ok = $false; text = ''; err = '系统没有可用的 OCR 语言包'; ms = 0 } | ConvertTo-Json -Compress))
        }
        $writer.Close()
        exit 0
    }

    $langTag = $engine.RecognizerLanguage.LanguageTag

    foreach ($p in $paths) {
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $line = $null
        try {
            if (-not (Test-Path -LiteralPath $p)) { throw '文件不在' }
            $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($p)) ([Windows.Storage.StorageFile])
            $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
            $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])

            # 放大交给解码器做（BitmapTransform），不引入任何图像库。
            # 长边封顶 4000px：再大收益很小，内存和耗时却成倍涨。
            $w = [double]$decoder.PixelWidth
            $h = [double]$decoder.PixelHeight
            $factor = $Scale
            $longest = [Math]::Max($w, $h)
            if ($longest -gt 0 -and ($longest * $factor) -gt 4000) { $factor = 4000.0 / $longest }
            if ($factor -lt 1.0) { $factor = 1.0 }

            $bmp = $null
            if ($factor -gt 1.01) {
                $tf = [Windows.Graphics.Imaging.BitmapTransform]::new()
                $tf.ScaledWidth = [uint32][Math]::Round($w * $factor)
                $tf.ScaledHeight = [uint32][Math]::Round($h * $factor)
                $tf.InterpolationMode = [Windows.Graphics.Imaging.BitmapInterpolationMode]::Fant
                $bmp = Await ($decoder.GetSoftwareBitmapAsync([Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8, [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied, $tf, [Windows.Graphics.Imaging.ExifOrientationMode]::IgnoreExifOrientation, [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)) ([Windows.Graphics.Imaging.SoftwareBitmap])
            }
            else {
                $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            }
            $result = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
            $text = ($result.Lines | ForEach-Object { $_.Text }) -join "`n"
            $stream.Dispose()
            $sw.Stop()
            $line = @{ path = $p; ok = [bool]$text; text = $text; lang = $langTag; ms = $sw.ElapsedMilliseconds; err = $(if ($text) { '' } else { '没识别出文字' }) }
        }
        catch {
            $sw.Stop()
            # AggregateException 的外层永远是"发生一个或多个错误"，真正原因在
            # InnerException 里（路径不合法、图片格式不支持、文件被占用）。
            $ex = $_.Exception
            while ($null -ne $ex.InnerException) { $ex = $ex.InnerException }
            $msg = $ex.Message
            if ($msg.Length -gt 160) { $msg = $msg.Substring(0, 160) }
            $line = @{ path = $p; ok = $false; text = ''; err = $msg; ms = $sw.ElapsedMilliseconds }
        }
        # 逐行 flush：Python 侧要能边跑边看进度，攒到最后一次写就看不到了
        $writer.WriteLine(($line | ConvertTo-Json -Compress))
        $writer.Flush()
    }
}
finally {
    $writer.Close()
}
