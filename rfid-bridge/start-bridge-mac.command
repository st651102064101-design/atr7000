#!/bin/bash
# ดับเบิลคลิกไฟล์นี้เพื่อเปิด ATR7000 Bridge (macOS)
# ครั้งแรกอาจต้องอนุญาตใน System Settings > Privacy & Security
cd "$(dirname "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "ยังไม่มี Python 3 ติดตั้งจาก https://www.python.org/downloads/ แล้วเปิดไฟล์นี้ใหม่"
  read -n 1 -r -p "กดปุ่มใดก็ได้เพื่อปิด"
  exit 1
fi

PORT=$(python3 -c "import json;print(json.load(open('bridge_config.json')).get('http_port',18080))" 2>/dev/null || echo 18080)
echo "หน้าตั้งค่า: http://localhost:${PORT}/config"
echo "หน้าทดสอบ:   http://localhost:${PORT}/"
( sleep 3; open "http://localhost:${PORT}/config" ) &
python3 bridge.py
read -n 1 -r -p "bridge หยุดทำงานแล้ว กดปุ่มใดก็ได้เพื่อปิด"
