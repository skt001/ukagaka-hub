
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

start "IRC" cmd /k "uv run python irc.py --replace"
start "HUB" cmd /k "uv run python hub.py --replace"
start "SSTP" cmd /k "uv run python sstp.py --replace"
start "VOICEVOX" cmd /k "uv run python voicevox.py --replace"
exit /b