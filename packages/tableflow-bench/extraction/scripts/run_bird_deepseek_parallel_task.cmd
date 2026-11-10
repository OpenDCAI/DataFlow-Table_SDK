@echo off
setlocal

rem Task Scheduler launcher: %1 and %2 are the inclusive task range.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run_bird_deepseek_parallel_resumable.ps1" -StartAt %1 -EndAt %2 -SkipPreflight >> "%TEMP%\dataflow-table-bird-deepseek-task.log" 2>&1
exit /b %ERRORLEVEL%
