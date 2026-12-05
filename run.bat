@echo off
title NEXTSTEP DataCollect
cd /d "%~dp0"
python -m pip install -q -r requirements.txt
start "" http://127.0.0.1:8080
python app.py
pause
