@echo off
cd /d "c:\Users\KATANA 17 B13V\Documents\projects\Obsidianorganizer"
if not exist "lightsail_bot\logs" mkdir "lightsail_bot\logs"
py scripts\douyin_card_local.py >> "lightsail_bot\logs\douyin_card_local.log" 2>&1
