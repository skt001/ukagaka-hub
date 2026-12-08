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

"%PYTHON%" helper\start-engine.py
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" echo VOICEVOX ENGINE stopped with an error. See the messages above.
pause
exit /b %RESULT%
