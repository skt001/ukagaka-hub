@echo off

cd /d "%~dp0..\.." || exit /b 1

:: Add personal utilities to PATH.
set "PATH=%USERPROFILE%\.local\bin;%PATH%"

uv run python helper\start-engine.py
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" echo VOICEVOX ENGINE stopped with an error. See the messages above.
pause
exit /b %RESULT%
