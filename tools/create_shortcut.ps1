param(
    [switch]$Desktop,
    [switch]$DebugMode
)

$ErrorActionPreference = "Stop"

$AppDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ExePath = Join-Path $AppDir "HitosiCDP.exe"
$MainPy = Join-Path $AppDir "main.py"
$IcoPath = Join-Path $AppDir "assets\app.ico"

$UseNativeExe = Test-Path $ExePath
$TargetExe = $ExePath
$ShortcutArgs = if ($DebugMode) { "--debug" } else { "" }

if (-not $UseNativeExe) {
    $PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
    if (-not $PythonW) {
        $Python = (Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
        if ($Python) {
            $Candidate = Join-Path (Split-Path $Python -Parent) "pythonw.exe"
            if (Test-Path $Candidate) { $PythonW = $Candidate }
        }
    }
    if (-not $PythonW) {
        throw "未找到 HitosiCDP.exe 或 pythonw.exe，请先编译启动器或确认 Python 3 已加入 PATH。"
    }
    $TargetExe = $PythonW
    $ShortcutArgs = if ($DebugMode) { "`"$MainPy`" --debug" } else { "`"$MainPy`"" }
}

$WshShell = New-Object -ComObject WScript.Shell

function New-AppShortcut {
    param(
        [string]$ShortcutPath,
        [string]$Target,
        [string]$Arguments,
        [string]$Desc
    )
    $sc = $WshShell.CreateShortcut($ShortcutPath)
    $sc.TargetPath = $Target
    $sc.Arguments = $Arguments
    $sc.WorkingDirectory = $AppDir
    if (Test-Path $IcoPath) {
        $sc.IconLocation = "$IcoPath,0"
    }
    $sc.Description = $Desc
    $sc.WindowStyle = 1
    $sc.Save()
    Write-Host "已创建快捷方式: $ShortcutPath -> $Target $Arguments"
}

$LocalLnk = Join-Path $AppDir "Hitosi CDP.lnk"
New-AppShortcut -ShortcutPath $LocalLnk -Target $TargetExe -Arguments $ShortcutArgs -Desc "Hitosi CDP · GBF 一体化桌面助手"

if ($Desktop) {
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    if ($DesktopDir) {
        $DesktopLnk = Join-Path $DesktopDir "Hitosi CDP.lnk"
        New-AppShortcut -ShortcutPath $DesktopLnk -Target $TargetExe -Arguments $ShortcutArgs -Desc "Hitosi CDP · GBF 一体化桌面助手"
    }
}
