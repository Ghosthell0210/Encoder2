"""Lanzador raíz para despliegues directos desde GitHub en Pelican / Pterodactyl."""

from __future__ import annotations

import os
import runpy
import site
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(line_buffering=True)
        except Exception:
            pass

ROOT_DIR = Path(__file__).resolve().parent
BOT_DIR = ROOT_DIR / "telegram-bot"
if not (BOT_DIR / "bot.py").is_file() and (ROOT_DIR / "core").is_dir():
    BOT_DIR = ROOT_DIR

# Redirige temporales y cachés al disco persistente antes de cargar cualquier módulo
_DISK_TMP = ROOT_DIR / "tmp"
_DISK_CACHE = ROOT_DIR / ".cache"
_DISK_PW = ROOT_DIR / ".playwright"
_DISK_TMP.mkdir(parents=True, exist_ok=True)
_DISK_CACHE.mkdir(parents=True, exist_ok=True)
(_DISK_CACHE / "config").mkdir(parents=True, exist_ok=True)
(_DISK_CACHE / "data").mkdir(parents=True, exist_ok=True)
_DISK_PW.mkdir(parents=True, exist_ok=True)

_cur_tmp = os.environ.get("TMPDIR", "").strip()
if not _cur_tmp or _cur_tmp.startswith(("/tmp", "/var/tmp")):
    os.environ["TMPDIR"] = str(_DISK_TMP)
os.environ["TEMP"] = os.environ["TMPDIR"]
os.environ["TMP"] = os.environ["TMPDIR"]
os.environ["XDG_CACHE_HOME"] = str(_DISK_CACHE)
os.environ["XDG_CONFIG_HOME"] = str(_DISK_CACHE / "config")
os.environ["XDG_DATA_HOME"] = str(_DISK_CACHE / "data")
os.environ["PIP_CACHE_DIR"] = str(_DISK_CACHE / "pip")
os.environ["npm_config_cache"] = str(_DISK_CACHE / "npm")
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_DISK_PW)

try:
    with open("/etc/resolv.conf", "r", encoding="utf-8") as _rf:
        _r_content = _rf.read()
    if "1.1.1.1" not in _r_content and "8.8.8.8" not in _r_content:
        with open("/etc/resolv.conf", "a", encoding="utf-8") as _wf:
            _wf.write("\nnameserver 1.1.1.1\nnameserver 8.8.8.8\n")
except Exception:
    pass

_LOCAL_SITE = ROOT_DIR / ".local" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if _LOCAL_SITE.is_dir():
    site.addsitedir(str(_LOCAL_SITE))

for _p in (str(BOT_DIR), str(ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("DATA_DIR", str(ROOT_DIR / "data"))
os.environ.setdefault("WORK_DIR", str(ROOT_DIR / "temp_work"))
os.environ.setdefault("LINKS_DIR", str(ROOT_DIR / "temp_links"))
os.environ.setdefault("WORKSPACE_DIR", str(ROOT_DIR / "data" / "workspace"))

if __name__ == "__main__":
    target = BOT_DIR / "bot.py"
    if not target.is_file():
        target = ROOT_DIR / "bot.py"
    runpy.run_path(str(target), run_name="__main__")
