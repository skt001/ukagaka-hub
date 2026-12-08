@echo off

cd /d "%~dp0..\.." || exit /b 1

:: Add personal utilities to PATH.
set "PATH=%USERPROFILE%\.local\bin;%PATH%"

uv run python helper\start-engine.py --check
if errorlevel 1 (
    echo VOICEVOX ENGINE is not available. Start it first; see helper\README.md.
    pause
    exit /b 1
)

start "ukagaka-hub IRC"     /B uv run python irc.py --replace
start "ukagaka-hub HUB"     /B uv run python hub.py --replace
start "ukagaka-hub SSTP"    /B uv run python sstp.py --replace
start "ukagaka-hub VOICEVOX" /B uv run python voicevox.py --replace

echo Services started. Closing this window may stop them; see helper\README.md.
pause
exit /b