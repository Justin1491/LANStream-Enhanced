@echo off
setlocal
cd /d "%~dp0.."
if not exist "artifacts" mkdir "artifacts"
"%SystemRoot%\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe /optimize+ /reference:System.Net.Http.dll /win32icon:static\lanstream.ico /out:"artifacts\LANStream Enhanced Tray.exe" scripts\LANStreamTray.cs
exit /b %errorlevel%
