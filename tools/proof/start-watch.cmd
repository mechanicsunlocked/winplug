@echo off
title Winplug proof watcher
echo Winplug proof: this window records which USB devices Windows sees.
echo Keep it open during the test. Close it to stop.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0win-usb-watch.ps1"
pause
