@echo off
REM ============================================================
REM   Signal Copier Bot - auto-restart startup + logs
REM
REM   USAGE: double-click this .bat
REM
REM   To STOP the bot: close the cmd window directly
REM   (the X in the corner). Ctrl+C restarts the loop.
REM
REM   Logs: logs\bot_runtime.log
REM ============================================================

chcp 65001 > nul
title Signal Copier Bot - %date% %time%
cd /d "%~dp0"

if not exist logs mkdir logs

:restart
echo.
echo ====================================================
echo   Starting bot: %date% %time%
echo ====================================================
echo.

echo. >> logs\bot_runtime.log
echo [%date% %time%] === START === >> logs\bot_runtime.log

REM Tee: shows output LIVE on screen AND saves to logs\bot_runtime.log at the same
REM time. Details of each flag:
REM   • python -u                : unbuffered (each print appears immediately,
REM                                not in blocks when the buffer fills up)
REM   • 2>&1                     : stderr (errors) also goes to the pipe, not
REM                                just stdout
REM   • Tee-Object -Append       : copies to the file AND outputs again to stdout,
REM                                which is the visible console
REM   • exit $LASTEXITCODE       : returns the REAL Python exit code
REM                                (without this we would get PS's code, which
REM                                is always 0 if the pipe did not break)
REM   • [Console]::OutputEncoding=UTF8 : prevents accented characters and emojis
REM                                from showing as ? in the console via PS
REM
REM CHANGE: we launch tools\run_bot_watch.py instead of main.py directly. The
REM watcher automatically pulls when it detects new commits on origin/main
REM and restarts main.py — so we never end up stuck with old code again
REM as happened on 2026-05-06 (115min frozen by an already-patched bug that
REM had not been applied). The watcher also git-pushes data every time it
REM restarts main.py, so we no longer need the git block below.
powershell -NoProfile -Command "[Console]::OutputEncoding = [Text.Encoding]::UTF8; python -u tools\run_bot_watch.py 2>&1 | Tee-Object -FilePath logs\bot_runtime.log -Append; exit $LASTEXITCODE"
set EXITCODE=%errorlevel%

echo.
echo [%date% %time%] Watcher finished. Exit code: %EXITCODE%
echo [%date% %time%] === EXIT code=%EXITCODE% === >> logs\bot_runtime.log

REM The watcher already uploads data on every restart. Here we only make a
REM "last backup" in case it died before it could upload.
git add -f data\trade_events.jsonl data\trade_events_TEST.jsonl 2>nul
git add -f data\trade_journal.csv data\trade_journal_TEST.csv 2>nul
git diff --cached --quiet
if errorlevel 1 (
    git commit -m "data: session %date% %time% (watcher exit)" 2>nul
    git pull --rebase origin main 2>nul
    git push origin main 2>nul
)

echo.
echo Restarting in 10 seconds...
echo (close the window to stop permanently)
timeout /t 10 /nobreak > nul

goto restart
