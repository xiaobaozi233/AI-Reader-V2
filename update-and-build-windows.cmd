@echo off
setlocal
where pwsh.exe >nul 2>&1
if errorlevel 1 (
    echo PowerShell 7 is required. Install it with: winget install --id Microsoft.PowerShell --exact
    pause
    exit /b 1
)
rem Read the whole block before Git can update this launcher on disk.
(
    pwsh.exe -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0scripts\update-and-build-windows.ps1"
    if errorlevel 1 (
        echo Build failed. See the error above.
        pause
        exit /b 1
    )
    pause
    exit /b 0
)
