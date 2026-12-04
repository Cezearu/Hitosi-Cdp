param(
    [switch]$Desktop,
    [switch]$DebugMode
)

$ErrorActionPreference = "Stop"

$AppDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$MainPy = Join-Path $AppDir "main.py"
$IcoPath = Join-Path $AppDir "assets\app.ico"

$PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
if (-not $PythonW) {
    $Python = (Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
    if ($Python) {
        $Candidate = Join-Path (Split-Path $Python -Parent) "pythonw.exe"
        if (Test-Path $Candidate) { $PythonW = $Candidate }
    }
}
if (-not $PythonW) {
    throw "未找到 pythonw.exe，请确认 Python 3 已加入 PATH。"
}

$WshShell = New-Object -ComObject WScript.Shell

function New-AppShortcut {
    param(
        [string]$ShortcutPath,
        [string]$Args,
        [string]$Desc
    )
    $sc = $WshShell.CreateShortcut($ShortcutPath)
    $sc.TargetPath = $PythonW
    $sc.Arguments = $Args
    $sc.WorkingDirectory = $AppDir
    if (Test-Path $IcoPath) {
        $sc.IconLocation = "$IcoPath,0"
    }
    $sc.Description = $Desc
    $sc.WindowStyle = 1
    $sc.Save()
    Write-Host "已创建快捷方式: $ShortcutPath"
}

$MainArgs = if ($DebugMode) { "`"$MainPy`" --debug" } else { "`"$MainPy`"" }
$LocalLnk = Join-Path $AppDir "Hitosi CDP.lnk"
New-AppShortcut -ShortcutPath $LocalLnk -Args $MainArgs -Desc "Hitosi CDP · GBF 一体化桌面助手"

if ($Desktop) {
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    $DesktopLnk = Join-Path $DesktopDir "Hitosi CDP.lnk"
    New-AppShortcut -ShortcutPath $DesktopLnk -Args $MainArgs -Desc "Hitosi CDP · GBF 一体化桌面助手"
}
