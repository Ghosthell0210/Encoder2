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

import gzip
import importlib.util
import logging
import os
import platform
import re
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


def _pw_libs_dirs(base: Path) -> list[str]:
    """Descubre directorios con librerías compartidas .so extraídas en .pw_libs."""
    pw_libs = base / ".pw_libs"
    if not pw_libs.is_dir():
        return []
    dirs: list[str] = []
    seen: set[str] = set()
    preferred = (
        pw_libs / "usr" / "lib" / "x86_64-linux-gnu",
        pw_libs / "lib" / "x86_64-linux-gnu",
        pw_libs / "usr" / "lib" / "aarch64-linux-gnu",
        pw_libs / "lib" / "aarch64-linux-gnu",
        pw_libs / "usr" / "lib" / "x86_64-linux-gnu" / "nss",
        pw_libs / "usr" / "lib" / "aarch64-linux-gnu" / "nss",
        pw_libs / "usr" / "lib",
        pw_libs / "lib",
    )
    for cand in preferred:
        if cand.is_dir():
            s = str(cand.resolve())
            if s not in seen:
                seen.add(s)
                dirs.append(s)
    for so_file in pw_libs.rglob("*.so*"):
        if so_file.is_file() or so_file.is_symlink():
            p = str(so_file.parent.resolve())
            if p not in seen:
                seen.add(p)
                dirs.append(p)
                if len(dirs) >= 24:
                    break
    return dirs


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

    lib_dirs = _pw_libs_dirs(base)
    if lib_dirs:
        existing_ld = [p for p in env.get("LD_LIBRARY_PATH", "").split(os.pathsep) if p]
        merged_ld = [*lib_dirs, *[p for p in existing_ld if p not in lib_dirs]]
        env["LD_LIBRARY_PATH"] = os.pathsep.join(merged_ld)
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
            logger.warning("Error instalando yt-dlp con pip", exc_info=True)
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
            logger.warning("Error instalando curl-cffi con pip", exc_info=True)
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


def _resolve_7zz_urls(arch_suffix: str) -> list[str]:
    """Genera URLs actualizadas de 7zz/7zzs estático desde el repositorio oficial ip7z/7zip y 7-zip.org."""
    urls: list[str] = []
    try:
        req = urllib.request.Request(
            "https://github.com/ip7z/7zip/releases/latest",
            headers={"User-Agent": "Mozilla/5.0"},
            method="HEAD",
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            final_url = resp.geturl() or ""
        m_tag = re.search(r"/tag/([^/?#]+)$", final_url)
        if m_tag:
            tag = m_tag.group(1)
            compact = tag.replace(".", "")
            urls.append(f"https://github.com/ip7z/7zip/releases/download/{tag}/7z{compact}-linux-{arch_suffix}.tar.xz")
            urls.append(f"https://www.7-zip.org/a/7z{compact}-linux-{arch_suffix}.tar.xz")
    except Exception as exc:
        logger.debug("No se pudo consultar último tag de 7-Zip en GitHub: %s", exc)

    for fallback_tag in ("26.06", "25.01", "24.09"):
        compact = fallback_tag.replace(".", "")
        for cand in (
            f"https://github.com/ip7z/7zip/releases/download/{fallback_tag}/7z{compact}-linux-{arch_suffix}.tar.xz",
            f"https://www.7-zip.org/a/7z{compact}-linux-{arch_suffix}.tar.xz",
        ):
            if cand not in urls:
                urls.append(cand)
    return urls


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
        arch_suffix = "x64"
    elif arch in {"aarch64", "arm64"}:
        arch_suffix = "arm64"
    elif arch in {"armv7l", "armhf", "arm"}:
        arch_suffix = "arm"
    else:
        return None

    urls = _resolve_7zz_urls(arch_suffix)
    disk_tmp = Path(build_disk_safe_env(bin_dir)["TMPDIR"]) / "7zz_dl"
    disk_tmp.mkdir(parents=True, exist_ok=True)
    archive_path = disk_tmp / "7zz.tar.xz"
    try:
        for url in urls:
            try:
                _download_file(url, archive_path, timeout=120)
                with tarfile.open(archive_path, mode="r:xz") as tf:
                    members_by_name = {
                        Path(m.name).name: m
                        for m in tf.getmembers()
                        if m.isfile() and Path(m.name).name in {"7zzs", "7zz"}
                    }
                    # Preferir 7zzs (totalmente estático) frente a 7zz dinámico
                    chosen = members_by_name.get("7zzs") or members_by_name.get("7zz")
                    if chosen is not None:
                        src = tf.extractfile(chosen)
                        if src is not None:
                            target = bin_dir / "7zz"
                            with src, target.open("wb") as dst:
                                shutil.copyfileobj(src, dst)
                            _make_executable(target)
                            logger.info("7zz (%s) instalado correctamente en %s", Path(chosen.name).name, target)
                            return str(target)
            except Exception as exc:
                logger.warning("Fallo descargando 7zz desde %s: %s", url, exc)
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
            logger.warning("Error instalando libtorrent con pip", exc_info=True)
            continue
    return has_libtorrent()


def has_mega_crypto() -> bool:
    for mod_name in ("Cryptodome.Cipher.AES", "Crypto.Cipher.AES", "cryptography.hazmat.primitives.ciphers"):
        try:
            if importlib.util.find_spec(mod_name) is not None:
                return True
        except Exception:
            continue
    return False


def ensure_mega_crypto(bin_dir: Path | None = None) -> bool:
    """Garantiza pycryptodomex (o cryptography) fuera de /tmp para descifrar enlaces de Mega."""
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    if has_mega_crypto():
        return True
    env = build_disk_safe_env(bin_dir)
    for pkg_spec in ("pycryptodomex>=3.20", "cryptography>=42.0"):
        for extra in (["--prefix", str(base / ".local")], ["--user"], []):
            cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, pkg_spec]
            try:
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=240)
                if res.returncode == 0:
                    _register_local_site_packages(base)
                    if has_mega_crypto():
                        logger.info("Soporte criptográfico para Mega (%s) listo.", pkg_spec)
                        return True
            except Exception:
                logger.warning("Error instalando %s con pip", pkg_spec, exc_info=True)
                continue
    return has_mega_crypto()


def has_tgcrypto() -> bool:
    return importlib.util.find_spec("tgcrypto") is not None


def ensure_tgcrypto(bin_dir: Path | None = None) -> bool:
    """Garantiza extensión C tgcrypto (o tgcrypto-c en Python >=3.12) para acelerar cifrado MTProto."""
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    if has_tgcrypto():
        return True
    env = build_disk_safe_env(bin_dir)
    pkg_candidates = ("tgcrypto-c>=1.2.5", "tgcrypto>=1.2.5") if sys.version_info >= (3, 12) else ("tgcrypto>=1.2.5", "tgcrypto-c>=1.2.5")
    for pkg_spec in pkg_candidates:
        for extra in (["--prefix", str(base / ".local")], ["--user"], []):
            cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, pkg_spec]
            try:
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
                if res.returncode == 0:
                    _register_local_site_packages(base)
                    if has_tgcrypto():
                        logger.info("Extensión MTProto C (%s) instalada y activa.", pkg_spec)
                        return True
            except Exception:
                logger.debug("No se pudo instalar %s con pip", pkg_spec, exc_info=True)
                continue
    return has_tgcrypto()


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


_SO_TO_DEB_CANDIDATES: dict[str, tuple[str, ...]] = {
    "libnss3.so": ("libnss3",),
    "libnssutil3.so": ("libnss3",),
    "libsmime3.so": ("libnss3",),
    "libnspr4.so": ("libnspr4",),
    "libplc4.so": ("libnspr4",),
    "libplds4.so": ("libnspr4",),
    "libatk-1.0.so.0": ("libatk1.0-0",),
    "libatk-bridge-2.0.so.0": ("libatk-bridge2.0-0", "libatk-bridge2.0-0t64"),
    "libatspi.so.0": ("libatspi2.0-0", "libatspi2.0-0t64"),
    "libcups.so.2": ("libcups2", "libcups2t64"),
    "libdrm.so.2": ("libdrm2",),
    "libgbm.so.1": ("libgbm1",),
    "libxkbcommon.so.0": ("libxkbcommon0",),
    "libxcomposite.so.1": ("libxcomposite1",),
    "libxdamage.so.1": ("libxdamage1",),
    "libxfixes.so.3": ("libxfixes3",),
    "libxrandr.so.2": ("libxrandr2",),
    "libxshmfence.so.1": ("libxshmfence1",),
    "libasound.so.2": ("libasound2", "libasound2t64"),
    "libpango-1.0.so.0": ("libpango-1.0-0",),
    "libpangocairo-1.0.so.0": ("libpangocairo-1.0-0",),
    "libcairo.so.2": ("libcairo2",),
    "libdbus-1.so.3": ("libdbus-1-3",),
    "libexpat.so.1": ("libexpat1",),
    "libglib-2.0.so.0": ("libglib2.0-0", "libglib2.0-0t64"),
    "libgobject-2.0.so.0": ("libglib2.0-0", "libglib2.0-0t64"),
    "libgio-2.0.so.0": ("libglib2.0-0", "libglib2.0-0t64"),
    "libxcb.so.1": ("libxcb1",),
    "libx11.so.6": ("libx11-6",),
    "libxext.so.6": ("libxext6",),
    "libxi.so.6": ("libxi6",),
    "libxtst.so.6": ("libxtst6",),
    "libxrender.so.1": ("libxrender1",),
    "libfontconfig.so.1": ("libfontconfig1",),
    "libfreetype.so.6": ("libfreetype6",),
    "libwayland-server.so.0": ("libwayland-server0",),
    "libwayland-client.so.0": ("libwayland-client0",),
    "libgl.so.1": ("libgl1",),
    "libegl.so.1": ("libegl1",),
    "libpciaccess.so.0": ("libpciaccess0",),
    "libudev.so.1": ("libudev1",),
}

_SKIP_DEB_PACKAGES = {
    "libc6",
    "libc-bin",
    "libgcc-s1",
    "libstdc++6",
    "dpkg",
    "bash",
    "dash",
    "coreutils",
    "debconf",
    "perl",
    "perl-base",
    "systemd",
    "init-system-helpers",
    "ucf",
    "adduser",
    "passwd",
    "tzdata",
    "ca-certificates",
    "sensible-utils",
    "base-files",
}


def find_missing_shared_libs(exe_path: Path, env: dict[str, str] | None = None) -> list[str]:
    """Ejecuta `ldd` sobre Chromium y devuelve la lista de librerías .so faltantes."""
    if sys.platform != "linux" or not exe_path.is_file():
        return []
    ldd_bin = shutil.which("ldd")
    if not ldd_bin:
        return []
    try:
        res = subprocess.run(
            [ldd_bin, str(exe_path)],
            env=env or os.environ.copy(),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
        )
    except Exception:
        return []
    missing: list[str] = []
    for line in (res.stdout or "").splitlines():
        if "=> not found" in line:
            lib_name = line.strip().split("=>", 1)[0].strip()
            if lib_name and lib_name not in missing:
                missing.append(lib_name)
    return missing


def _detect_linux_distro_arch() -> tuple[str, str, str]:
    distro_id = "debian"
    codename = "bookworm"
    os_rel = Path("/etc/os-release")
    if os_rel.is_file():
        data: dict[str, str] = {}
        for ln in os_rel.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in ln:
                k, v = ln.split("=", 1)
                data[k.strip()] = v.strip().strip('"').lower()
        distro_id = data.get("ID") or distro_id
        codename = data.get("VERSION_CODENAME") or codename
    mach = platform.machine().lower()
    deb_arch = "arm64" if mach in {"aarch64", "arm64"} else "amd64"
    return distro_id, codename, deb_arch


def _extract_deb_to_dir(deb_path: Path, dest_dir: Path, bin_dir: Path | None = None) -> bool:
    dpkg_deb = shutil.which("dpkg-deb")
    if dpkg_deb:
        res = subprocess.run([dpkg_deb, "-x", str(deb_path), str(dest_dir)], capture_output=True, timeout=60)
        if res.returncode == 0:
            return True

    # Respaldo rootless con ar / 7zz si dpkg-deb no estuviera disponible
    seven_z = ensure_7zz(bin_dir or (dest_dir.parent / "telegram-bot" / "bin"))
    if seven_z:
        tmp_ex = deb_path.parent / f"ex_{deb_path.stem}"
        tmp_ex.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run([seven_z, "x", "-y", f"-o{tmp_ex}", str(deb_path)], capture_output=True, timeout=60)
            for inner in tmp_ex.glob("data.tar*"):
                if inner.suffix == ".tar" or str(inner).endswith((".tar.gz", ".tar.xz", ".tar.bz2")):
                    with tarfile.open(inner, mode="r:*") as tf:
                        tf.extractall(dest_dir)
                    return True
                subprocess.run([seven_z, "x", "-y", f"-o{dest_dir}", str(inner)], capture_output=True, timeout=60)
                return True
        finally:
            shutil.rmtree(tmp_ex, ignore_errors=True)
    return False


def _ensure_chromium_shared_libs(exe_path: Path, bin_dir: Path | None = None) -> tuple[bool, str]:
    """Verifica con `ldd` e instala sin root los .deb/.so faltantes para Chromium en .pw_libs."""
    env = build_disk_safe_env(bin_dir)
    missing = find_missing_shared_libs(exe_path, env)
    if not missing:
        return True, "Librerías compartidas de Chromium listas"

    logger.info(
        "Detectadas %d librería(s) faltante(s) para Chromium (%s); instalando sin root en .pw_libs...",
        len(missing),
        ", ".join(missing[:8]),
    )
    base = _disk_base_dir(bin_dir)
    pw_libs = base / ".pw_libs"
    pw_libs.mkdir(parents=True, exist_ok=True)
    disk_tmp = Path(env["TMPDIR"]) / "pw_deb_tmp"
    disk_tmp.mkdir(parents=True, exist_ok=True)

    distro_id, codename, deb_arch = _detect_linux_distro_arch()
    if distro_id == "ubuntu":
        mirror_base = "http://archive.ubuntu.com/ubuntu"
        index_urls = [
            f"{mirror_base}/dists/{codename}/main/binary-{deb_arch}/Packages.gz",
            f"{mirror_base}/dists/{codename}/universe/binary-{deb_arch}/Packages.gz",
        ]
    else:
        mirror_base = "https://deb.debian.org/debian"
        index_urls = [f"{mirror_base}/dists/{codename}/main/binary-{deb_arch}/Packages.gz"]

    pkg_index: dict[str, tuple[str, str]] = {}
    try:
        for idx_url in index_urls:
            try:
                gz_path = disk_tmp / f"Packages_{len(pkg_index)}.gz"
                _download_file(idx_url, gz_path, timeout=90)
                with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as gz:
                    cur_pkg = ""
                    cur_file = ""
                    cur_deps = ""
                    for line in gz:
                        if line == "\n":
                            if cur_pkg and cur_file and cur_pkg not in pkg_index:
                                pkg_index[cur_pkg] = (cur_file, cur_deps)
                            cur_pkg = cur_file = cur_deps = ""
                        elif line.startswith("Package:"):
                            cur_pkg = line.split(":", 1)[1].strip()
                        elif line.startswith("Filename:"):
                            cur_file = line.split(":", 1)[1].strip()
                        elif line.startswith("Depends:"):
                            cur_deps = line.split(":", 1)[1].strip()
                    if cur_pkg and cur_file and cur_pkg not in pkg_index:
                        pkg_index[cur_pkg] = (cur_file, cur_deps)
            except Exception as exc:
                logger.warning("No se pudo descargar índice de paquetes %s: %s", idx_url, exc)

        if not pkg_index:
            return False, f"No se pudo obtener índice de dependencias para {distro_id}/{codename}/{deb_arch}"

        seeds: list[str] = [
            "libnss3", "libnspr4", "libatk1.0-0", "libatk-bridge2.0-0", "libcups2",
            "libdrm2", "libxkbcommon0", "libxcomposite1", "libxdamage1", "libxfixes3",
            "libxrandr2", "libgbm1", "libasound2", "libasound2t64", "libpango-1.0-0",
            "libpangocairo-1.0-0", "libcairo2", "libdbus-1-3", "libexpat1", "libglib2.0-0",
            "libxcb1", "libx11-6", "libxext6", "libxi6", "libxtst6", "libxshmfence1",
            "libfontconfig1", "libfreetype6", "libatspi2.0-0", "libwayland-server0",
        ]
        for lib in missing:
            low = lib.lower()
            if low in _SO_TO_DEB_CANDIDATES:
                seeds.extend(_SO_TO_DEB_CANDIDATES[low])
            else:
                stem = re.sub(r"\.so(?:\.\d+)*$", "", low)
                num_m = re.search(r"\.so\.(\d+)$", low)
                if num_m:
                    seeds.append(f"{stem}{num_m.group(1)}")
                    seeds.append(f"{stem}-{num_m.group(1)}")
                seeds.append(stem)

        queue: list[str] = []
        visited: set[str] = set()
        for s in seeds:
            if s in pkg_index and s not in visited and s not in _SKIP_DEB_PACKAGES:
                visited.add(s)
                queue.append(s)

        to_install: list[str] = []
        while queue and len(to_install) < 85:
            pkg = queue.pop(0)
            to_install.append(pkg)
            _, deps_raw = pkg_index[pkg]
            for alt_group in deps_raw.split(","):
                picked = None
                for opt in alt_group.split("|"):
                    dep_name = opt.strip().split(" ", 1)[0].split(":", 1)[0].strip()
                    if dep_name in _SKIP_DEB_PACKAGES:
                        picked = None
                        break
                    if dep_name in pkg_index:
                        picked = dep_name
                        break
                if picked and picked not in visited:
                    visited.add(picked)
                    queue.append(picked)

        logger.info("Extrayendo %d paquetes .deb de dependencias Chromium en %s...", len(to_install), pw_libs)
        for pkg in to_install:
            rel_deb, _ = pkg_index[pkg]
            deb_file = disk_tmp / f"{pkg}.deb"
            try:
                _download_file(f"{mirror_base}/{rel_deb.lstrip('/')}", deb_file, timeout=60)
                _extract_deb_to_dir(deb_file, pw_libs, bin_dir=bin_dir)
            except Exception as exc:
                logger.debug("Omitiendo paquete %s: %s", pkg, exc)
            finally:
                deb_file.unlink(missing_ok=True)
    finally:
        shutil.rmtree(disk_tmp, ignore_errors=True)

    refreshed_env = build_disk_safe_env(bin_dir)
    if refreshed_env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = refreshed_env["LD_LIBRARY_PATH"]
    remaining = find_missing_shared_libs(exe_path, refreshed_env)
    if remaining:
        return False, f"Aún faltan librerías tras instalar .pw_libs: {', '.join(remaining[:10])}"
    return True, f"Librerías Chromium instaladas sin root en {pw_libs}"


def _smoke_test_chromium(exe_path: Path, env: dict[str, str]) -> tuple[bool, str]:
    """Comprueba que el binario Chromium realmente arranca en el contenedor."""
    try:
        res = subprocess.run(
            [
                str(exe_path),
                "--headless",
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--no-zygote",
                "--dump-dom",
                "about:blank",
            ],
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=18,
        )
        if res.returncode == 0 or "<html>" in (res.stdout or "").lower():
            return True, "Chromium smoke-test OK"
        err_tail = (res.stderr or res.stdout or "").strip().splitlines()
        return False, " | ".join(err_tail[-3:])[:240]
    except Exception as exc:
        return False, str(exc)[:200]


def ensure_playwright_chromium(bin_dir: Path | None = None) -> tuple[bool, str]:
    """Instala playwright + chromium-headless-shell usando solo disco persistente (nunca /tmp)."""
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
    if env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH"]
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
    if existing is None:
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
                        existing = find_playwright_chromium_executable(bin_dir)
                        if existing is not None:
                            break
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

        if existing is None:
            return False, f"Fallo instalando Chromium: {last_err or 'error desconocido'}"

    libs_ok, libs_msg = _ensure_chromium_shared_libs(existing, bin_dir=bin_dir)
    refreshed_env = build_disk_safe_env(bin_dir)
    if not libs_ok:
        return False, f"Chromium en {existing}, pero faltan librerías del sistema: {libs_msg}"

    smoke_ok, smoke_msg = _smoke_test_chromium(existing, refreshed_env)
    if not smoke_ok:
        return False, f"Chromium en {existing} falló al arrancar: {smoke_msg}"

    return True, f"Chromium listo en {existing} ({libs_msg})"
