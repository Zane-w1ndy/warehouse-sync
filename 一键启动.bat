@echo off
chcp 936 >nul
cd /d "%~dp0"
title 仓库同步系统 - 一键启动（关闭服务窗口即停止）
echo ==================================================
echo.
echo    仓库同步系统 v4 正在启动，请稍等 3 秒...
echo    浏览器会自动打开操作页面（没打开就手动点链接）
echo.
echo    手机使用：连同一个 WiFi，用手机扫页面里的二维码，
echo    或打开 http://本机局域网IP:8765  （服务窗口会打印地址）
echo.
echo    会弹出一个“服务窗口”，不要关掉它，关了就停止同步。
echo    想加管理员口令：给 WarehouseSync.exe 加 --password 你的口令
echo ==================================================
set "EXE=%~dp0release\WarehouseSync.exe"
if exist "%EXE%" (
  start "仓库同步服务" "%EXE%"
) else (
  start "仓库同步服务" python "%~dp0server.py"
)
timeout /t 3 /nobreak >nul
start "" http://127.0.0.1:8765/
exit /b 0
