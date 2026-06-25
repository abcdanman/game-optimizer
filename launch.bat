@echo off
title Game Optimizer

:: Check Python is available
python --version >nul 2>&1
if errorlevel 1 (
    echo Python not found. Please install Python 3.10+ from https://python.org
    pause
    exit /b 1
)

:: Install / upgrade dependencies silently
echo Checking dependencies...
pip install -q -r "%~dp0requirements.txt"

:: Run the app
echo Starting Game Optimizer...
python "%~dp0game_optimizer.py"
