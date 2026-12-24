@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -File "%~dp0Collect.ps1"
if errorlevel 1 echo Collection failed. Check the Windows PowerShell message above.
pause
