@echo off
setlocal
cd /d "%~dp0..\.." || (
    echo Cannot access the repository directory. Use a Windows local drive.
    pause
    exit /b 1
)

if exist .ukagaka (
    choice /C YN /M ".ukagaka already exists. Overwrite it with a sample?"
    if errorlevel 2 (
        echo Cancelled.
        pause
        exit /b 0
    )
)

choice /C 12 /N /M "Select a scene: [1] This PC only (sample-local)  [2] LAN (sample-lan): "
if errorlevel 2 goto lan
set "SRC=sample-local.ukagaka"
goto copied
:lan
set "SRC=sample-lan.ukagaka"

:copied
copy /Y "%SRC%" .ukagaka >nul
if errorlevel 1 (
    echo Could not create .ukagaka from %SRC%.
    pause
    exit /b 1
)
echo Created .ukagaka from %SRC%.

set /p NICK=Optional IRC nick (blank to keep the sample default):
if not defined NICK goto done

set "PATH=%USERPROFILE%\.local\bin;%PATH%"
where uv >nul 2>&1
if not errorlevel 1 goto uv_mode
call py -c "import sys; sys.exit(sys.version_info < (3, 11))"
if errorlevel 1 (
    echo Python 3.11 or newer is required to set the nick automatically. Edit the nick line in .ukagaka manually.
    goto done
)
for /f "delims=" %%P in ('py -c "import sys; print(sys.executable)"') do set "PYTHON=%%P"
if not defined PYTHON (
    echo Could not determine the Python executable. Edit the nick line in .ukagaka manually.
    goto done
)
set "RUNNER="%PYTHON%""
goto apply_nick

:uv_mode
set "RUNNER=uv run python"

:apply_nick
call %RUNNER% -c "import sys,pathlib; p=pathlib.Path('.ukagaka'); q=chr(34); nick=sys.argv[1]; ok=q not in nick and ' ' not in nick; lines=[('nick = '+q+nick+q) if line.startswith('# nick') and ok else line for line in p.read_text(encoding='utf-8').splitlines()]; p.write_text(chr(10).join(lines)+chr(10), encoding='utf-8')" "%NICK%"
if errorlevel 1 (
    echo Could not set the nick automatically. Edit the nick line in .ukagaka manually.
) else (
    echo Nick updated if it contained no spaces or quotes. Check the nick line in .ukagaka.
)

:done
echo Edit .ukagaka for your IRC server, SSTP target and speaker IDs before starting.
pause
exit /b 0
