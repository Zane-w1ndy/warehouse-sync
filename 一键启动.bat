@echo off
chcp 936 >nul
cd /d "%~dp0"
title �ֿ�ͬ��ϵͳ - һ��������رշ��񴰿ڼ�ֹͣ��
echo ==================================================
echo.
echo    �ֿ�ͬ��ϵͳ v5.0.0 ������������Ե� 3 ��...
echo    ��������Զ��򿪲���ҳ�棨û�򿪾��ֶ������ӣ�
echo.
echo    �ֻ�ʹ�ã���ͬһ�� WiFi�����ֻ�ɨҳ����Ķ�ά�룬
echo    ��� http://����������IP:8765  �����񴰿ڻ��ӡ��ַ��
echo.
echo    �ᵯ��һ�������񴰿ڡ�����Ҫ�ص��������˾�ֹͣͬ����
echo    ��ӹ���Ա����� WarehouseSync.exe �� --password ��Ŀ���
echo ==================================================
set "EXE=%~dp0release\WarehouseSync.exe"
if exist "%EXE%" (
  start "�ֿ�ͬ������" "%EXE%"
) else (
  start "�ֿ�ͬ������" python "%~dp0server.py"
)
timeout /t 3 /nobreak >nul
start "" http://127.0.0.1:8765/
exit /b 0
