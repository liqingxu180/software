@echo off
rem ---------------------------------------------------------------------------
rem StudyFlow backend one-click start (for demo recording)
rem   Usage: double-click, or run from repo root:  run_backend.cmd
rem   Optional env before running:
rem     set STUDYFLOW_BAILIAN_KEY=...   (pay-as-you-go key)
rem     set STUDYFLOW_TOKENPLAN_KEY=... (Token Plan key, sk-sp-)
rem     set PORT=8123                   (change port)
rem NOTE: keep this file ASCII-only - non-ASCII text in .cmd breaks parsing
rem       under the default OEM codepage on Chinese Windows.
rem ---------------------------------------------------------------------------
setlocal
cd /d "%~dp0"

if "%PORT%"=="" set PORT=8000
if "%HOST%"=="" set HOST=0.0.0.0

echo ============================================================
echo  StudyFlow backend starting ...
echo ============================================================
echo.
echo    Local URL  : http://127.0.0.1:%PORT%
echo    Health     : http://127.0.0.1:%PORT%/health
echo.
echo    LAN IPs (for Android device/emulator):
for /f "tokens=2 delims=:" %%a in ('ipconfig ^| findstr /c:"IPv4"') do (
  for /f "tokens=1" %%b in ("%%a") do echo      http://%%b:%PORT%
)
echo.
echo    Key check:
if not "%STUDYFLOW_TOKENPLAN_KEY%"=="" echo      STUDYFLOW_TOKENPLAN_KEY is set
if not "%STUDYFLOW_BAILIAN_KEY%"=="" echo      STUDYFLOW_BAILIAN_KEY is set
if not "%DASHSCOPE_API_KEY%"=="" echo      DASHSCOPE_API_KEY is set
if "%STUDYFLOW_TOKENPLAN_KEY%%STUDYFLOW_BAILIAN_KEY%%DASHSCOPE_API_KEY%"=="" echo      NO KEY - local/degraded mode: /structure is local; /ocr /asr /formula degrade only when no media is sent (never 500)
echo.
echo    Press Ctrl+C to stop.
echo ============================================================
echo.

python "%~dp0backend\server.py"
if errorlevel 1 goto :failed
goto :eof

:failed
echo.
echo [ERROR] Backend failed to start. Common causes:
echo    1. no python on PATH (need Python 3.9+, stdlib only, no pip)
echo    2. port %PORT% already in use  -^>  set PORT=8123 and retry
endlocal
