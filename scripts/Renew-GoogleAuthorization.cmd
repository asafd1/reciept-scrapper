@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Renew-GoogleAuthorization.ps1" %*
set "utilityExitCode=%ERRORLEVEL%"
echo.
pause
exit /b %utilityExitCode%
