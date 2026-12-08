@echo off
rem ดับเบิลคลิกไฟล์นี้เพื่อเปิด ATR7000 Bridge (Windows)
rem ถ้าต้องการเปิดพอร์ต firewall อัตโนมัติ ให้คลิกขวาแล้วเลือก "Run as administrator" ครั้งแรกครั้งเดียว
cd /d "%~dp0"

where py >nul 2>nul && (set PY=py -3) || (set PY=python)
%PY% --version >nul 2>nul || (echo ยังไม่มี Python 3 ติดตั้งจาก https://www.python.org/downloads/ แล้วเปิดไฟล์นี้ใหม่ & pause & exit /b 1)

netsh advfirewall firewall add rule name="ATR7000 bridge 18080" dir=in action=allow protocol=TCP localport=18080 >nul 2>nul

echo หน้าตั้งค่า: http://localhost:18080/config
echo หน้าทดสอบ:   http://localhost:18080/
start "" cmd /c "timeout /t 3 >nul & start http://localhost:18080/config"
%PY% bridge.py
pause
