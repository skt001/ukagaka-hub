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
goto run

:uv_mode
set "RUNNER=uv run python"

:run
call %RUNNER% helper\stop-services.py
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" echo Some services could not be asked to stop. See the messages above.
pause
exit /b %RESULT%
