@echo off
setlocal
"%~dp0runtime\python.exe" -X utf8 "%~dp0setup.py" %*
exit /b %errorlevel%
