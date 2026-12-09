@echo off
setlocal
cd /d "%~dp0..\.." || (
    echo Cannot access the repository directory. Use a Windows local drive.
    pause
    exit /b 1
)
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
where uv >nul 2>&1
if errorlevel 1 goto python
echo Using uv.
call uv run --no-project --python ">=3.11" python helper\delete-voice.py
goto finished

:python
echo Using Python.
call py -c "import sys; sys.exit(sys.version_info < (3, 11))"
if errorlevel 1 (
    echo Python 3.11 or newer is required. Check the py command.
    pause
    exit /b 1
)
call py helper\delete-voice.py

:finished
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" echo Voice deletion failed. See the messages above.
pause
exit /b %RESULT%
