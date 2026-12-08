@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYW=%LOCALAPPDATA%\Programs\Python\python312\pythonw.exe"
if not exist "%PYW%" set "PYW=pythonw"
start "" "%PYW%" "%~dp0main.py"
