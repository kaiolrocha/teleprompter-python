@echo off
cd /d "%~dp0"
where pyw >nul 2>nul
if not errorlevel 1 (
    start "" pyw -3 "%~dp0Teleprompter.pyw"
    exit /b
)
where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "%~dp0Teleprompter.pyw"
    exit /b
)
echo Python 3 nao encontrado. Instale o Python com Tkinter ou abra Teleprompter.pyw no VS Code.
pause
