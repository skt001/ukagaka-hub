@echo off
setlocal
cd /d "%~dp0..\.." || (
    echo Cannot access the repository directory. Use a Windows local drive.
    pause
    exit /b 1
)
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
where uv >nul 2>&1
if not errorlevel 1 goto uv_mode
call py -c "import sys; sys.exit(sys.version_info < (3, 11))"
if errorlevel 1 (
    echo Python 3.11 or newer is required. Install uv ^(recommended^) or Python 3.11+ ^(py command^), then retry.
    pause
    exit /b 1
)
for /f "delims=" %%P in ('py -c "import sys; print(sys.executable)"') do set "PYTHON=%%P"
if not defined PYTHON (
    echo Could not determine the Python executable. Check the py command.
    pause
    exit /b 1
)
set "RUNNER="%PYTHON%""
goto engine_check

:uv_mode
set "RUNNER=uv run python"

:engine_check
call %RUNNER% helper\start-engine.py --check
if not errorlevel 1 goto start_services
choice /C YN /M "VOICEVOX ENGINE is not responding. Continue without ENGINE? (display only; VOICE synthesis will fail)"
if errorlevel 2 (
    echo Stopped. Start ENGINE first, or set UKAGAKA_SKIP_ENGINE=1 and rerun.
    pause
    exit /b 1
)
set "UKAGAKA_SKIP_ENGINE=1"
echo Continuing without ENGINE ^(display only^).

:start_services
start "ukagaka-hub IRC" /B %RUNNER% irc.py --replace
start "ukagaka-hub HUB" /B %RUNNER% hub.py --replace
start "ukagaka-hub SSTP" /B %RUNNER% sstp.py --replace
start "ukagaka-hub VOICE" /B %RUNNER% voice.py --replace
echo Services started. Closing this window may stop them; see helper\README.md.
cmd /k
