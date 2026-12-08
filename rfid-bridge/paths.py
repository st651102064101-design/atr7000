"""Where the bridge keeps its files.

Run from source: everything lives next to the .py files (rfid-bridge/).
Run as the packaged ATR7000Bridge.exe: the writable data files (bridge_config.json,
reader.conf, reader_settings.json, page_state.json, raw_payloads.jsonl) sit next to the .exe,
and the bundled web page is read from the PyInstaller bundle.
"""
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
HERE = Path(__file__).resolve().parent
DATA_DIR = Path(sys.executable).resolve().parent if FROZEN else HERE
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", HERE.parent))
