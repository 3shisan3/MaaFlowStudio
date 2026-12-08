@echo off
chcp 65001 >nul
title MaaFlowStudio - 通用游戏示教录制与自动化工作台
cd /d "%~dp0"
python run_studio.py %*
if errorlevel 1 (
    echo.
    echo [错误] 启动失败，请确认已安装 Python 3.10+ 且已加入 PATH。
    pause
)
