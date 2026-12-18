@echo off
cd /d "c:\Users\KATANA 17 B13V\Documents\projects\Obsidianorganizer"
if not exist "lightsail_bot\logs" mkdir "lightsail_bot\logs"
py lightsail_bot\feed_sampler.py --sync-lightsail >> "lightsail_bot\logs\feed_sampler_local.log" 2>&1
