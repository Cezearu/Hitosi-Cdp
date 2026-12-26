@echo off
chcp 65001 >nul
setlocal
set "APP_DIR=%~dp0.."
set "CSC=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC%" set "CSC=%WINDIR%\Microsoft.NET\Framework\v4.0.30319\csc.exe"
if not exist "%CSC%" (
    echo 未找到 Windows 内置 .NET Framework csc.exe
    exit /b 1
)
set "ICON_OPT="
if exist "%APP_DIR%\assets\app.ico" set "ICON_OPT=/win32icon:"%APP_DIR%\assets\app.ico""
"%CSC%" /nologo /target:winexe /optimize+ /platform:anycpu %ICON_OPT% /out:"%APP_DIR%\HitosiCDP.exe" "%APP_DIR%\tools\launcher_win.cs"
if errorlevel 1 (
    echo 编译 HitosiCDP.exe 失败！
    exit /b 1
)
echo 已生成: %APP_DIR%\HitosiCDP.exe
endlocal
