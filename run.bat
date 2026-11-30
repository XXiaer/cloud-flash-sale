@echo off
chcp 65001 >nul
cd /d F:\ai-projects\cloud-flash-sale
python service.py >> service.log 2>&1
