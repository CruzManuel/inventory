@echo off
cd /d "%~dp0"
set HOST=127.0.0.1
if exist cert.pem set HOST=0.0.0.0
python server.py
pause
