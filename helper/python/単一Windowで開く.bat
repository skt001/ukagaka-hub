@echo off
setlocal
set "PYTHON="

cd /d "%~dp0..\.." || exit /b 1

call py -c "import sys; sys.exit(sys.version_info < (3, 11))"
if errorlevel 1 (
    echo Python 3.11 or newer is required. Check the py command.
    pause
    exit /b 1
)
for /f "delims=" %%P in ('py -c "import sys; print(sys.executable)"') do set "PYTHON=%%P"
if not defined PYTHON (
    echo Could not determine the Python executable.
    pause
    exit /b 1
)
echo Using Python: %PYTHON%

"%PYTHON%" helper\start-engine.py --check
if errorlevel 1 (
    echo VOICEVOX ENGINE is not available. Start it first; see helper\README.md.
    pause
    exit /b 1
)

start "ukagaka-hub IRC" /B "%PYTHON%" irc.py --replace
start "ukagaka-hub HUB" /B "%PYTHON%" hub.py --replace
start "ukagaka-hub SSTP" /B "%PYTHON%" sstp.py --replace
start "ukagaka-hub VOICEVOX" /B "%PYTHON%" voicevox.py --replace
echo Services started. Closing this window may stop them; see helper\README.md.
pause
exit /b
