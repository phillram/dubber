"""Where Dubber keeps things, whether run from source or as Dubber.exe."""

from __future__ import annotations

import os
import sys
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)

# From source: the project root. Built: the folder holding Dubber.exe.
APP_DIR = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent.parent

# Read-only files shipped with the app
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR / "assets"))
ICON = RESOURCE_DIR / "dubber.ico"
VOICEMAIL = RESOURCE_DIR / "voicemail.png"

DATA_DIR = Path(os.environ.get("APPDATA", Path.home())) / "Dubber"
SETTINGS_FILE = DATA_DIR / "settings.json"
