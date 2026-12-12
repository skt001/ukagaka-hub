@echo off
setlocal
set "FOUND="
for %%F in ("%~dp0..\*.html") do if not defined FOUND set "FOUND=%%~fF"
if not defined FOUND (
    echo The overall admin page was not found in the parent folder of this BAT file.
    pause
    exit /b 1
)
if not exist "%FOUND%" (
    echo The overall admin page was not found: %FOUND%
    pause
    exit /b 1
)
start "" "%FOUND%"
exit /b 0
