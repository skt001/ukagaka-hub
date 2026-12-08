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

start "IRC" cmd /k ""%PYTHON%" irc.py --replace"
start "HUB" cmd /k ""%PYTHON%" hub.py --replace"
start "SSTP" cmd /k ""%PYTHON%" sstp.py --replace"
start "VOICEVOX" cmd /k ""%PYTHON%" voicevox.py --replace"
exit /b
