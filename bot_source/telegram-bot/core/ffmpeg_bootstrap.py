"""Auto-instalación rootless de binarios y dependencias pesadas fuera de /tmp.

Descarga e instala en ./bin/ o .local/ (sin permisos root y redirigiendo TMPDIR,
TEMP, TMP, PIP_CACHE_DIR, XDG_CACHE_HOME y PLAYWRIGHT_BROWSERS_PATH al disco del
contenedor para evitar errores 'No space left on device' en /tmp tmpfs):
  - ffmpeg y ffprobe estáticos Linux (BtbN / johnvansickle)
  - yt-dlp (CLI o módulo Python)
  - 7zz (7-Zip estático Linux)
  - curl-cffi, libtorrent y playwright + chromium-headless-shell bajo demanda
"""

from __future__ import annotations

import importlib.util
import logging
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

logger = logging.getLogger("hydrocompress.bootstrap")


def _disk_base_dir(bin_dir: Path | None = None) -> Path:
    if Path("/home/container").exists():
        return Path("/home/container")
    if bin_dir is not None:
        return bin_dir.resolve().parent
    return Path(__file__).resolve().parent.parent


def build_disk_safe_env(bin_dir: Path | None = None) -> dict[str, str]:
    """Construye variables de entorno con temporales y cachés fuera de /tmp (tmpfs)."""
    base = _disk_base_dir(bin_dir)
    tmp_dir = Path(os.environ.get("HYDRO_DISK_TMP") or (base / "tmp")).resolve()
    cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or (base / ".cache")).resolve()
    pw_dir = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or (base / ".playwright")).resolve()
    pip_cache = cache_dir / "pip"
    xdg_config = cache_dir / "config"
    xdg_data = cache_dir / "data"
    npm_cache = cache_dir / "npm"

    # Si TMPDIR actual apunta a /tmp, forzar la ruta en disco real
    current_tmp = os.environ.get("TMPDIR", "").strip()
    if not current_tmp or current_tmp.startswith("/tmp") or current_tmp.startswith("/var/tmp"):
        selected_tmp = tmp_dir
    else:
        selected_tmp = Path(current_tmp).resolve()

    selected_tmp.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    pip_cache.mkdir(parents=True, exist_ok=True)
    xdg_config.mkdir(parents=True, exist_ok=True)
    xdg_data.mkdir(parents=True, exist_ok=True)
    npm_cache.mkdir(parents=True, exist_ok=True)
    pw_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["TMPDIR"] = str(selected_tmp)
    env["TEMP"] = str(selected_tmp)
    env["TMP"] = str(selected_tmp)
    env["XDG_CACHE_HOME"] = str(cache_dir)
    env["XDG_CONFIG_HOME"] = str(xdg_config)
    env["XDG_DATA_HOME"] = str(xdg_data)
    env["PIP_CACHE_DIR"] = str(pip_cache)
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(pw_dir)
    env["PLAYWRIGHT_SKIP_BROWSER_GC"] = "1"
    # Previene que Node.js (driver interno de Playwright) use /tmp
    env["npm_config_cache"] = str(npm_cache)
    return env


def _prepend_bin_to_path(bin_dir: Path) -> None:
    bin_str = str(bin_dir.resolve())
    current_path = os.environ.get("PATH", "")
    parts = [p for p in current_path.split(os.pathsep) if p]
    if bin_str not in parts:
        os.environ["PATH"] = os.pathsep.join([bin_str, *parts]) if parts else bin_str


def _make_executable(path: Path) -> None:
    if path.exists():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _download_file(url: str, dest: Path, timeout: int = 180) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "HydroCompress/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out, length=256 * 1024)


def _detect_ffmpeg_pair(bin_dir: Path) -> tuple[str | None, str | None]:
    _prepend_bin_to_path(bin_dir)
    local_ff = bin_dir / "ffmpeg"
    local_fp = bin_dir / "ffprobe"
    ff = str(local_ff) if local_ff.is_file() else shutil.which("ffmpeg")
    fp = str(local_fp) if local_fp.is_file() else shutil.which("ffprobe")
    return ff, fp


def ensure_ffmpeg(bin_dir: Path) -> tuple[str | None, str | None]:
    """Garantiza ffmpeg y ffprobe en ./bin/ sin usar /tmp."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    ff, fp = _detect_ffmpeg_pair(bin_dir)
    if ff and fp:
        return ff, fp

    if sys.platform != "linux":
        logger.warning("Auto-descarga de FFmpeg solo disponible en Linux; instala ffmpeg manualmente.")
        return ff, fp

    arch = platform.machine().lower()
    if arch in {"x86_64", "amd64"}:
        urls = [
            "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
            "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz",
        ]
    elif arch in {"aarch64", "arm64"}:
        urls = [
            "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linuxarm64-gpl.tar.xz",
            "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz",
        ]
    else:
        logger.warning("Arquitectura no soportada para descarga automática de FFmpeg: %s", arch)
        return ff, fp

    disk_tmp = Path(build_disk_safe_env(bin_dir)["TMPDIR"]) / "ffmpeg_dl"
    disk_tmp.mkdir(parents=True, exist_ok=True)
    archive_path = disk_tmp / "ffmpeg.tar.xz"

    try:
        for url in urls:
            try:
                logger.info("Descargando FFmpeg estático en disco (%s)...", url)
                _download_file(url, archive_path, timeout=240)
                with tarfile.open(archive_path, mode="r:xz") as tf:
                    for member in tf.getmembers():
                        if not member.isfile():
                            continue
                        base = Path(member.name).name
                        if base in {"ffmpeg", "ffprobe"}:
                            target = bin_dir / base
                            src = tf.extractfile(member)
                            if src is not None:
                                with src, target.open("wb") as dst:
                                    shutil.copyfileobj(src, dst)
                                _make_executable(target)
                ff, fp = _detect_ffmpeg_pair(bin_dir)
                if ff and fp:
                    logger.info("FFmpeg y FFprobe instalados correctamente en %s", bin_dir)
                    return ff, fp
            except Exception as exc:
                logger.warning("Fallo descargando FFmpeg desde %s: %s", url, exc)
    finally:
        shutil.rmtree(disk_tmp, ignore_errors=True)

    return _detect_ffmpeg_pair(bin_dir)


def _register_local_site_packages(base: Path) -> None:
    """Registra .local/lib/pythonX.Y/site-packages en sys.path e invalida caché de imports."""
    import importlib
    import site

    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    candidates = [
        base / ".local" / "lib" / py_ver / "site-packages",
        Path("/home/container/.local/lib") / py_ver / "site-packages",
    ]
    for cand in candidates:
        if cand.is_dir() and str(cand) not in sys.path:
            site.addsitedir(str(cand))
    importlib.invalidate_caches()


def _detect_ytdlp(bin_dir: Path) -> str | None:
    _prepend_bin_to_path(bin_dir)
    local_bin = bin_dir / "yt-dlp"
    if local_bin.is_file():
        return str(local_bin)
    found = shutil.which("yt-dlp")
    if found:
        return found
    if importlib.util.find_spec("yt_dlp") is not None:
        return f"{sys.executable} -m yt_dlp"
    return None


def ensure_ytdlp(bin_dir: Path) -> str | None:
    """Devuelve comando yt-dlp disponible o descarga el binario standalone en ./bin/."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    existing = _detect_ytdlp(bin_dir)
    if existing:
        return existing

    if sys.platform == "linux":
        arch = platform.machine().lower()
        asset = "yt-dlp_linux_aarch64" if arch in {"aarch64", "arm64"} else "yt-dlp_linux"
        url = f"https://github.com/yt-dlp/yt-dlp/releases/latest/download/{asset}"
        dest = bin_dir / "yt-dlp"
        try:
            _download_file(url, dest, timeout=120)
            _make_executable(dest)
            return str(dest)
        except Exception as exc:
            logger.warning("No se pudo descargar binario yt-dlp: %s", exc)

    env = build_disk_safe_env(bin_dir)
    base = _disk_base_dir(bin_dir)
    for extra in (["--prefix", str(base / ".local")], ["--user"], []):
        cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, "yt-dlp"]
        try:
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
            if res.returncode == 0:
                _register_local_site_packages(base)
                return _detect_ytdlp(bin_dir)
        except Exception:
            continue
    return _detect_ytdlp(bin_dir)


def has_curl_cffi() -> bool:
    return importlib.util.find_spec("curl_cffi") is not None


def ensure_curl_cffi(bin_dir: Path | None = None) -> bool:
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    if has_curl_cffi():
        return True
    env = build_disk_safe_env(bin_dir)
    for extra in (["--prefix", str(base / ".local")], ["--user"], []):
        cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, "curl-cffi>=0.7.0"]
        try:
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=240)
            if res.returncode == 0:
                _register_local_site_packages(base)
                if has_curl_cffi():
                    return True
        except Exception:
            continue
    return has_curl_cffi()


def _detect_7zz(bin_dir: Path) -> str | None:
    _prepend_bin_to_path(bin_dir)
    for candidate in (bin_dir / "7zz", bin_dir / "7z"):
        if candidate.is_file():
            return str(candidate)
    for name in ("7zz", "7z", "7za", "unrar"):
        found = shutil.which(name)
        if found:
            return found
    return None


def ensure_7zz(bin_dir: Path) -> str | None:
    """Garantiza 7zz estático en ./bin/ para descomprimir .rar, .7z, .zip y .tar sin root."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    found = _detect_7zz(bin_dir)
    if found:
        return found
    if sys.platform != "linux":
        return None

    arch = platform.machine().lower()
    if arch in {"x86_64", "amd64"}:
        url = "https://www.7-zip.org/a/7z2409-linux-x64.tar.xz"
    elif arch in {"aarch64", "arm64"}:
        url = "https://www.7-zip.org/a/7z2409-linux-arm64.tar.xz"
    else:
        return None

    disk_tmp = Path(build_disk_safe_env(bin_dir)["TMPDIR"]) / "7zz_dl"
    disk_tmp.mkdir(parents=True, exist_ok=True)
    archive_path = disk_tmp / "7zz.tar.xz"
    try:
        _download_file(url, archive_path, timeout=120)
        with tarfile.open(archive_path, mode="r:xz") as tf:
            for member in tf.getmembers():
                if member.isfile() and Path(member.name).name in {"7zz", "7zzs"}:
                    src = tf.extractfile(member)
                    if src is not None:
                        target = bin_dir / "7zz"
                        with src, target.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        _make_executable(target)
                        return str(target)
    except Exception as exc:
        logger.debug("No se pudo descargar 7zz estático: %s", exc)
    finally:
        shutil.rmtree(disk_tmp, ignore_errors=True)
    return _detect_7zz(bin_dir)


def has_libtorrent() -> bool:
    return importlib.util.find_spec("libtorrent") is not None


def ensure_libtorrent(bin_dir: Path | None = None) -> bool:
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    if has_libtorrent():
        return True
    env = build_disk_safe_env(bin_dir)
    for extra in (["--prefix", str(base / ".local")], ["--user"], []):
        cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, "libtorrent>=2.0.9"]
        try:
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=240)
            if res.returncode == 0:
                _register_local_site_packages(base)
                if has_libtorrent():
                    return True
        except Exception:
            continue
    return has_libtorrent()


def find_playwright_chromium_executable(bin_dir: Path | None = None) -> Path | None:
    """Localiza el ejecutable de Chromium o headless-shell en PLAYWRIGHT_BROWSERS_PATH."""
    env = build_disk_safe_env(bin_dir)
    pw_root = Path(env["PLAYWRIGHT_BROWSERS_PATH"])
    if not pw_root.exists():
        return None
    patterns = (
        "chromium_headless_shell-*/chrome-linux/headless_shell",
        "chromium_headless_shell-*/chrome-linux64/headless_shell",
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-headless-shell-linux-arm64/chrome-headless-shell",
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-linux64/chrome",
    )
    for pat in patterns:
        matches = sorted(pw_root.glob(pat), reverse=True)
        for cand in matches:
            if cand.is_file():
                return cand
    for binary_name in ("headless_shell", "chrome-headless-shell", "chrome"):
        for cand in sorted(pw_root.rglob(binary_name), reverse=True):
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
    return None


def verify_playwright_readiness(bin_dir: Path | None = None) -> tuple[bool, Path | None, Path, bool]:
    """Comprueba paquete playwright, ejecutable Chromium real y que no resida en /tmp."""
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    env = build_disk_safe_env(bin_dir)
    pw_root = Path(env["PLAYWRIGHT_BROWSERS_PATH"]).resolve()
    pkg_ok = importlib.util.find_spec("playwright") is not None
    exe_path = find_playwright_chromium_executable(bin_dir)
    outside_tmp = not str(pw_root).startswith(("/tmp", "/var/tmp"))
    return pkg_ok, exe_path, pw_root, outside_tmp


def _run_streamed_cmd(
    cmd: list[str],
    env: dict[str, str],
    label: str,
    timeout: int = 420,
) -> tuple[int, str]:
    """Ejecuta un subproceso transmitiendo progreso en vivo a la consola Pelican."""
    import time

    tail_lines: list[str] = []
    last_pct_log = 0.0
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
    )
    deadline = time.monotonic() + timeout
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.strip()
        if not line:
            continue
        tail_lines.append(line)
        if len(tail_lines) > 25:
            tail_lines.pop(0)
        now = time.monotonic()
        if now > deadline:
            proc.kill()
            return 124, "\n".join(tail_lines[-8:])
        is_progress = "%" in line or "MiB" in line or "MB" in line
        if not is_progress or (now - last_pct_log) >= 2.5 or "100%" in line:
            if is_progress:
                last_pct_log = now
            logger.info("[%s] %s", label, line[:180])

    rc = proc.wait(timeout=max(5, int(deadline - time.monotonic())))
    return rc, "\n".join(tail_lines[-10:])


def ensure_playwright_chromium(bin_dir: Path | None = None) -> tuple[bool, str]:
    """Instala playwright + chromium-headless-shell usando solo disco persistente (nunca /tmp).

    Evita 'No space left on device' en /tmp tmpfs usando:
      1) TMPDIR / TEMP / TMP / XDG_CACHE_HOME / XDG_CONFIG_HOME / PIP_CACHE_DIR en el disco del contenedor.
      2) `--no-cache-dir` al instalar el paquete `playwright`.
      3) `--only-shell` (chromium_headless_shell, mucho más ligero que el navegador completo).
      4) Limpieza inmediata de residuos de descarga en disco temporal.
    """
    import tempfile

    env = build_disk_safe_env(bin_dir)
    for key in (
        "TMPDIR",
        "TEMP",
        "TMP",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "PIP_CACHE_DIR",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PLAYWRIGHT_SKIP_BROWSER_GC",
        "npm_config_cache",
    ):
        os.environ[key] = env[key]
    tempfile.tempdir = env["TMPDIR"]

    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    disk_tmp = Path(env["TMPDIR"])

    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    local_site = str(base / ".local" / "lib" / py_ver / "site-packages")
    if env.get("PYTHONPATH"):
        if local_site not in env["PYTHONPATH"]:
            env["PYTHONPATH"] = f"{local_site}{os.pathsep}{env['PYTHONPATH']}"
    else:
        env["PYTHONPATH"] = local_site

    if importlib.util.find_spec("playwright") is None:
        installed_pkg = False
        last_pip_err = ""
        logger.info("Instalando paquete Python 'playwright' fuera de /tmp (TMPDIR=%s)...", env["TMPDIR"])
        for extra in (["--prefix", str(base / ".local")], ["--user"], []):
            cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--progress-bar", "off", *extra, "playwright>=1.48.0"]
            try:
                rc, tail = _run_streamed_cmd(cmd, env=env, label="pip-playwright", timeout=300)
                if rc == 0:
                    _register_local_site_packages(base)
                    installed_pkg = importlib.util.find_spec("playwright") is not None
                    if installed_pkg:
                        break
                last_pip_err = tail[-220:]
            except Exception as exc:
                last_pip_err = str(exc)
        if not installed_pkg and importlib.util.find_spec("playwright") is None:
            return False, f"No se pudo instalar 'playwright' (TMPDIR={env['TMPDIR']}): {last_pip_err}"

    existing = find_playwright_chromium_executable(bin_dir)
    if existing is not None:
        return True, f"Chromium listo en {existing}"

    # Limpia restos previos de descargas fallidas antes de bajar Chromium
    for stale in disk_tmp.glob("playwright*"):
        shutil.rmtree(stale, ignore_errors=True)
    for stale in disk_tmp.glob("pw_*"):
        shutil.rmtree(stale, ignore_errors=True)

    install_attempts = [
        [sys.executable, "-m", "playwright", "install", "chromium", "--only-shell"],
        [sys.executable, "-m", "playwright", "install", "chromium"],
    ]

    last_err = ""
    try:
        for cmd in install_attempts:
            try:
                logger.info(
                    "Instalando navegador Playwright fuera de /tmp (TMPDIR=%s, PLAYWRIGHT_BROWSERS_PATH=%s)...",
                    env["TMPDIR"],
                    env["PLAYWRIGHT_BROWSERS_PATH"],
                )
                rc, tail = _run_streamed_cmd(cmd, env=env, label="playwright-chromium", timeout=420)
                if rc == 0:
                    exe = find_playwright_chromium_executable(bin_dir)
                    if exe is not None:
                        return True, f"Chromium instalado en {exe}"
                    return True, f"Chromium instalado en {env['PLAYWRIGHT_BROWSERS_PATH']}"
                last_err = tail[-300:]
            except Exception as exc:
                last_err = str(exc)
    finally:
        for stale in disk_tmp.glob("playwright*"):
            shutil.rmtree(stale, ignore_errors=True)
        for stale in disk_tmp.glob("pw_*"):
            shutil.rmtree(stale, ignore_errors=True)
        for stale_zip in disk_tmp.glob("*.zip"):
            stale_zip.unlink(missing_ok=True)

    return False, f"Fallo instalando Chromium: {last_err or 'error desconocido'}"
