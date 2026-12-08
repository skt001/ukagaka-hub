@echo off

:: Install uv for Windows with WinGet.
:: The WSL uv is a separate installation; in WSL use helper/uv-install.sh.

where uv >nul 2>nul
if "%ERRORLEVEL%"=="0" (
    echo uv is already installed:
    uv --version
    echo To update the WinGet installation, run: winget upgrade --id=astral-sh.uv -e
    pause
    exit /b 0
)

where winget >nul 2>nul
if not "%ERRORLEVEL%"=="0" (
    echo WinGet was not found.
    echo Use the official standalone installer instead:
    echo https://docs.astral.sh/uv/getting-started/installation/
    pause
    exit /b 1
)

winget install --id=astral-sh.uv -e
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" echo uv installation failed. See the messages above.
if "%RESULT%"=="0" echo uv was installed. Open a new terminal and run: uv --version
pause
exit /b %RESULT%
