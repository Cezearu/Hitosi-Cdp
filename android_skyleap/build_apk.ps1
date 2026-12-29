#requires -Version 5.1
<#
.SYNOPSIS
    Build hitosi-skyleap-module.apk and repack SkyLeap with BOTH GBF Accelerator
    cache module (xposed-release.apk) and HitosiSkyLeap CDP recorder module via LSPatch.
#>
param(
    [string]$OriginalApks = 'C:\Users\chrono\Desktop\GBF_Accelerator_v1.8.1_GUI\backups\com.dena.skyleap_v1.64.0_20261226_224944_original.apks',
    [string]$GbfAccModuleApk = 'C:\Users\chrono\Desktop\GBF_Accelerator_v1.8.1_GUI\tools\android\xposed-release.apk',
    [string]$LspatchJar = 'C:\Users\chrono\Desktop\GBF_Accelerator_v1.8.1_GUI\tools\android\lspatch.jar',
    [string]$OutDir = 'e:\DSH\default_workplace\app\hitosi_cdp\android_skyleap\dist',
    [switch]$IncludeGbfAcc = $true
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$projDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$tc = Join-Path $projDir '.toolchain'
$aapt2 = Join-Path $tc 'aapt2\aapt2.exe'
$r8Jar = Join-Path $tc 'r8.jar'
$androidJar = Join-Path $tc 'android.jar'

foreach ($req in @($aapt2, $r8Jar, $androidJar, $LspatchJar, $OriginalApks)) {
    if (-not (Test-Path -LiteralPath $req)) {
        throw "Required build file missing: $req"
    }
}

$buildDir = Join-Path $projDir 'build'
if (Test-Path -LiteralPath $buildDir) { Remove-Item -LiteralPath $buildDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $buildDir, $OutDir | Out-Null

$stubClasses = Join-Path $buildDir 'stub_classes'
$appClasses  = Join-Path $buildDir 'app_classes'
$dexDir      = Join-Path $buildDir 'dex'
$origSplits  = Join-Path $buildDir 'orig_splits'
$patchedDir  = Join-Path $buildDir 'patched_splits'
New-Item -ItemType Directory -Force -Path $stubClasses, $appClasses, $dexDir, $origSplits, $patchedDir | Out-Null

Write-Host '[1/6] Compiling compileOnly Xposed API stubs...'
$stubSources = Get-ChildItem -LiteralPath (Join-Path $projDir 'compileOnly') -Recurse -Filter '*.java' | Select-Object -ExpandProperty FullName
& javac --release 11 -encoding UTF-8 -cp $androidJar -d $stubClasses $stubSources
if ($LASTEXITCODE -ne 0) { throw 'javac compileOnly stubs failed' }

Write-Host '[2/6] Compiling HitosiSkyLeap runtime sources (Java 11)...'
$appSources = Get-ChildItem -LiteralPath (Join-Path $projDir 'src') -Recurse -Filter '*.java' | Select-Object -ExpandProperty FullName
& javac --release 11 -encoding UTF-8 -cp "$androidJar;$stubClasses" -d $appClasses $appSources
if ($LASTEXITCODE -ne 0) { throw 'javac runtime sources failed' }

Write-Host '[3/6] Converting .class -> classes.dex with Google D8...'
$classFiles = Get-ChildItem -LiteralPath $appClasses -Recurse -Filter '*.class' | Select-Object -ExpandProperty FullName
& java -cp $r8Jar com.android.tools.r8.D8 `
    --release `
    --min-api 24 `
    --lib $androidJar `
    --classpath $stubClasses `
    --output $dexDir `
    $classFiles
if ($LASTEXITCODE -ne 0) { throw 'D8 dex conversion failed' }
$classesDex = Join-Path $dexDir 'classes.dex'
if (-not (Test-Path -LiteralPath $classesDex)) { throw 'classes.dex not produced' }

Write-Host '[4/6] Linking AndroidManifest.xml with aapt2 & assembling hitosi-skyleap-module.apk...'
$moduleApk = Join-Path $OutDir 'hitosi-skyleap-module.apk'
$rawApk = Join-Path $buildDir 'module-raw.apk'
& $aapt2 link `
    -I $androidJar `
    --manifest (Join-Path $projDir 'AndroidManifest.xml') `
    -o $rawApk `
    --min-sdk-version 24 `
    --target-sdk-version 34
if ($LASTEXITCODE -ne 0) { throw 'aapt2 link failed' }

# Inject classes.dex + assets/xposed_init into module APK
Copy-Item -LiteralPath $rawApk -Destination $moduleApk -Force
$zip = [System.IO.Compression.ZipFile]::Open($moduleApk, [System.IO.Compression.ZipArchiveMode]::Update)
try {
    [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $classesDex, 'classes.dex', [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
    [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, (Join-Path $projDir 'assets\xposed_init'), 'assets/xposed_init', [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
} finally {
    $zip.Dispose()
}
Write-Host "    Module APK ready: $moduleApk ($((Get-Item $moduleApk).Length) bytes)"

Write-Host '[5/6] Extracting original SkyLeap APKS & running LSPatch...'
[System.IO.Compression.ZipFile]::ExtractToDirectory($OriginalApks, $origSplits)
$apkInputs = Get-ChildItem -LiteralPath $origSplits -Filter '*.apk' | Sort-Object Name | Select-Object -ExpandProperty FullName
if ($apkInputs.Count -eq 0) { throw "No .apk files found in $OriginalApks" }

# Note: --target-sdk 28 is REQUIRED by GBF Accelerator's embedded libgbfcore.so
# (Android 10+ W^X blocks executing binaries from app data dir when targetSdkVersion >= 29).
$lspArgs = @('-jar', $LspatchJar, '-f', '-d', '--documents-provider', '--target-sdk', '28', '-l', '0', '-o', $patchedDir)
if ($IncludeGbfAcc -and (Test-Path -LiteralPath $GbfAccModuleApk)) {
    Write-Host "    Embedding GBF Accelerator module: $GbfAccModuleApk"
    $lspArgs += @('-m', $GbfAccModuleApk)
}
Write-Host "    Embedding HitosiSkyLeap module:   $moduleApk"
$lspArgs += @('-m', $moduleApk)
$lspArgs += $apkInputs

& java @lspArgs
if ($LASTEXITCODE -ne 0) { throw "lspatch.jar failed with exit code $LASTEXITCODE" }

Write-Host '[6/6] Packaging final splits folder + .apks bundle + ADB installer...'
$finalSplitsDir = Join-Path $OutDir 'HitosiSkyLeap_v1.64.0_splits'
if (Test-Path -LiteralPath $finalSplitsDir) { Remove-Item -LiteralPath $finalSplitsDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $finalSplitsDir | Out-Null

$patchedApks = Get-ChildItem -LiteralPath $patchedDir -Filter '*.apk' | Sort-Object Name
if ($patchedApks.Count -eq 0) { throw 'LSPatch produced no output APKs' }

foreach ($f in $patchedApks) {
    Copy-Item -LiteralPath $f.FullName -Destination (Join-Path $finalSplitsDir $f.Name) -Force
}

$finalApksBundle = Join-Path $OutDir 'HitosiSkyLeap_v1.64.0_patched.apks'
if (Test-Path -LiteralPath $finalApksBundle) { Remove-Item -LiteralPath $finalApksBundle -Force }
$bundleZip = [System.IO.Compression.ZipFile]::Open($finalApksBundle, [System.IO.Compression.ZipArchiveMode]::Create)
try {
    foreach ($f in $patchedApks) {
        # Match SAI / MT Manager / GBF Accelerator .apks layout (stored uncompressed for fast install)
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($bundleZip, $f.FullName, $f.Name, [System.IO.Compression.CompressionLevel]::NoCompression) | Out-Null
    }
} finally {
    $bundleZip.Dispose()
}

# Generate 1-click ADB install script
$adbExe = 'C:\Users\chrono\Desktop\GBF_Accelerator_v1.8.1_GUI\tools\android\platform-tools\adb.exe'
$splitArgsLine = ($patchedApks | ForEach-Object { "`"%~dp0HitosiSkyLeap_v1.64.0_splits\$($_.Name)`"" }) -join ' '
$installCmd = @"
@echo off
chcp 65001 >nul
set "ADB=$adbExe"
if not exist "%ADB%" set "ADB=adb"
echo === Checking connected Android device ===
"%ADB%" devices
echo.
echo === Installing HitosiSkyLeap (keeps existing SkyLeap data/cookies if same LSPatch keystore) ===
"%ADB%" install-multiple -r $splitArgsLine
echo.
pause
"@
Set-Content -LiteralPath (Join-Path $OutDir 'install_via_adb.cmd') -Value $installCmd -Encoding ASCII

# Generate 1-click ADB CDP forward script (for optional USB/Wireless ADB -> PC HitosiCDP mode)
$fwdCmd = @'
@echo off
chcp 65001 >nul
set "ADB=C:\Users\chrono\Desktop\GBF_Accelerator_v1.8.1_GUI\tools\android\platform-tools\adb.exe"
if not exist "%ADB%" set "ADB=adb"
for /f "tokens=1" %%p in ('"%ADB%" shell pidof com.dena.skyleap') do set "PID=%%p"
if "%PID%"=="" (
    echo [ERR] 请先在手机上打开 SkyLeap 再运行本脚本！
    pause
    exit /b 1
)
echo [OK] SkyLeap PID=%PID% -> 转发到 127.0.0.1:9222
"%ADB%" forward tcp:9222 localabstract:webview_devtools_remote_%PID%
echo 现在可以在电脑端 HitosiCDP 直接连 127.0.0.1:9222 录制手机 SkyLeap！
pause
'@
Set-Content -LiteralPath (Join-Path $OutDir 'adb_forward_cdp.cmd') -Value $fwdCmd -Encoding UTF8

Write-Host ''
Write-Host '=== BUILD COMPLETE ==='
Write-Host "Module APK : $moduleApk"
Write-Host "APKS Bundle: $finalApksBundle ($((Get-Item $finalApksBundle).Length) bytes)"
Write-Host "Splits Dir : $finalSplitsDir ($($patchedApks.Count) APKs)"
