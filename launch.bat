@echo off
title Game Optimizer
cd /d "%~dp0"
set "PYTHON=%LOCALAPPDATA%\Python\bin\python.exe"
set "PYTHONW=%LOCALAPPDATA%\Python\bin\pythonw.exe"
if not exist "%PYTHON%" set "PYTHON=python"
if not exist "%PYTHONW%" set "PYTHONW=pythonw"
"%PYTHON%" -c "import customtkinter,psutil,wmi" >nul 2>&1
if errorlevel 1 "%PYTHON%" -m pip install -r requirements.txt
start "" "%PYTHONW%" game_optimizer.py
