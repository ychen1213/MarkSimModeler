@echo off
where uv >nul 2>&1
if errorlevel 1 (
    echo uv was not found. Install it with: winget install --id astral-sh.uv -e
    pause
    exit /b 1
)
uv run --project "%~dp0." --python 3.12 tem-gds gui %*
if errorlevel 1 pause
