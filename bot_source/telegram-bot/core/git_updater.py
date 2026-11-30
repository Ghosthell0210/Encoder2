"""Actualizador seguro desde GitHub para Pelican / Pterodactyl."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

logger = logging.getLogger("hydrocompress.git_updater")

_SYNC_SKIP_DIRS = {
    ".git",
    "__pycache__",
    "data",
    "temp_work",
    "temp_links",
    "tmp",
    "bin",
    ".cache",
    ".playwright",
    ".local",
    "node_modules",
}


def _build_remote_url(repo_url: str, username: str, token: str) -> str:
    clean = repo_url.strip()
    if not clean.endswith(".git") and "github.com" in clean:
        clean = clean.rstrip("/") + ".git"
    if not token:
        return clean
    parsed = urlparse(clean)
    user = quote(username.strip() or "git", safe="")
    tok = quote(token.strip(), safe="")
    netloc = f"{user}:{tok}@{parsed.hostname}"
    if parsed.port:
        netloc += f":{parsed.port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))


async def _run_git(cwd: Path, *args: str) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return (
        proc.returncode or 0,
        out.decode("utf-8", errors="replace").strip(),
        err.decode("utf-8", errors="replace").strip(),
    )


def _find_bot_source_root(repo_root: Path, app_dir: Path) -> Path:
    """Localiza la carpeta del repositorio que contiene bot.py, core/ y handlers/."""
    candidates = [
        repo_root / "bot_source" / "telegram-bot",
        repo_root / "telegram-bot",
        repo_root,
    ]
    for cand in candidates:
        if (cand / "bot.py").is_file() and (cand / "core").is_dir() and (cand / "handlers").is_dir():
            return cand.resolve()
    for found in repo_root.rglob("bot.py"):
        if any(part in _SYNC_SKIP_DIRS for part in found.parts):
            continue
        parent = found.parent
        if (parent / "core").is_dir() and (parent / "handlers").is_dir():
            return parent.resolve()
    return app_dir.resolve()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sync_source_tree_to_app_dir(src_root: Path, app_dir: Path) -> int:
    """Sincroniza código fuente desde src_root hacia app_dir preservando .env y datos del usuario."""
    src_resolved = src_root.resolve()
    app_resolved = app_dir.resolve()
    if src_resolved == app_resolved:
        return 0

    updated_files = 0
    for root, dirs, files in os.walk(src_resolved):
        dirs[:] = [d for d in dirs if d not in _SYNC_SKIP_DIRS]
        rel_dir = Path(root).relative_to(src_resolved)
        dest_dir = app_resolved / rel_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        for fn in files:
            if fn == ".env" or fn.endswith((".pyc", ".pyo", ".db", ".session", ".session-journal")):
                continue
            src_file = Path(root) / fn
            dst_file = dest_dir / fn
            if dst_file.is_file() and _file_sha256(src_file) == _file_sha256(dst_file):
                continue
            shutil.copy2(src_file, dst_file)
            updated_files += 1
    return updated_files


def _clear_pycache(app_dir: Path) -> None:
    for root, dirs, _ in os.walk(app_dir):
        if "__pycache__" in dirs:
            shutil.rmtree(Path(root) / "__pycache__", ignore_errors=True)
            dirs.remove("__pycache__")


async def _sync_requirements(repo_root: Path) -> bool:
    req_file = repo_root / "requirements.txt"
    if not req_file.is_file():
        return True

    from core.ffmpeg_bootstrap import build_disk_safe_env

    env = build_disk_safe_env(repo_root / "bin")
    attempts = [
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--upgrade", "--quiet", "--prefix", ".local", "-r", str(req_file)],
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--upgrade", "--quiet", "-r", str(req_file)],
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--upgrade",
            "--quiet",
            "--break-system-packages",
            "-r",
            str(req_file),
        ],
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--upgrade",
            "--quiet",
            "--user",
            "-r",
            str(req_file),
        ],
    ]
    for cmd in attempts:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(repo_root),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await proc.communicate()
            if proc.returncode == 0:
                logger.info("Dependencias Python sincronizadas tras actualizar.")
                return True
            logger.debug("pip install falló (%s): %s", proc.returncode, err.decode("utf-8", errors="replace")[:200])
        except Exception as exc:
            logger.debug("Error ejecutando pip install: %s", exc)
    logger.warning("No se pudo ejecutar pip install -r requirements.txt automáticamente tras actualizar.")
    return False


async def pull_from_github(repo_root: Path, app_dir: Path | None = None) -> tuple[bool, str, bool]:
    """Sincroniza el código con GitHub y actualiza app_dir. Devuelve (exito, mensaje_limpio, hubo_cambios)."""
    if not shutil.which("git"):
        return False, "git no está instalado en este contenedor.", False

    target_app = (app_dir or repo_root).resolve()
    repo_url = (
        os.getenv("GIT_ADDRESS", "").strip()
        or os.getenv("GIT_REPO", "").strip()
        or os.getenv("GITHUB_REPO", "").strip()
    )
    branch = os.getenv("BRANCH", "").strip() or os.getenv("GIT_BRANCH", "").strip() or "main"
    username = os.getenv("USERNAME", "").strip()
    token = os.getenv("ACCESS_TOKEN", "").strip()

    # Buscar .git existente en repo_root, target_app o sus padres cercanos
    resolved_repo = repo_root.resolve()
    for cand in (target_app, resolved_repo, target_app.parent, resolved_repo.parent, target_app.parent.parent):
        if (cand / ".git").exists():
            resolved_repo = cand
            break

    git_dir = resolved_repo / ".git"
    if not git_dir.exists():
        if not repo_url:
            return (
                False,
                "No existe carpeta .git ni variable GIT_ADDRESS en Startup.",
                False,
            )
        remote_url = _build_remote_url(repo_url, username, token)
        code, _, err = await _run_git(resolved_repo, "init")
        if code != 0:
            return False, f"No se pudo inicializar git: {err[:160]}", False
        await _run_git(resolved_repo, "remote", "remove", "origin")
        code, _, err = await _run_git(resolved_repo, "remote", "add", "origin", remote_url)
        if code != 0:
            return False, f"No se pudo configurar origin: {err[:160]}", False
    elif repo_url and token:
        remote_url = _build_remote_url(repo_url, username, token)
        await _run_git(resolved_repo, "remote", "set-url", "origin", remote_url)

    _, before_sha, _ = await _run_git(resolved_repo, "rev-parse", "HEAD")

    code, _, err = await _run_git(resolved_repo, "fetch", "--depth", "1", "origin", branch)
    if code != 0 and branch == "main":
        code_m, _, _ = await _run_git(resolved_repo, "fetch", "--depth", "1", "origin", "master")
        if code_m == 0:
            code = 0
            branch = "master"
    if code != 0:
        safe_err = err.replace(token, "***") if token else err
        return False, f"Error descargando rama '{branch}' desde GitHub: {safe_err[:200]}", False

    code, _, err = await _run_git(resolved_repo, "checkout", "-B", branch, "FETCH_HEAD")
    if code != 0:
        code, _, err = await _run_git(resolved_repo, "reset", "--hard", "FETCH_HEAD")
        if code != 0:
            return False, f"Error aplicando actualización: {err[:200]}", False

    _, after_sha, _ = await _run_git(resolved_repo, "rev-parse", "HEAD")
    _, commit_msg, _ = await _run_git(resolved_repo, "log", "-1", "--pretty=%h %s")

    # Si el repositorio en GitHub tiene el bot en un subdirectorio (ej. bot_source/telegram-bot), copiarlo a target_app
    src_root = _find_bot_source_root(resolved_repo, target_app)
    copied_count = _sync_source_tree_to_app_dir(src_root, target_app)
    _clear_pycache(target_app)

    changed = bool((after_sha and after_sha != before_sha) or copied_count > 0)
    if changed:
        await _sync_requirements(target_app)
        extra = f" ({copied_count} archivos sincronizados)" if copied_count > 0 else ""
        return True, f"Actualizado a `{commit_msg}`{extra}.", True
    return True, f"Ya estabas en la última versión (`{commit_msg}`).", False


def restart_process() -> None:
    """Reinicia el proceso actual (bajo supervisor con código 42 o vía os.execv directo)."""
    if os.getenv("HYDROCOMPRESS_SUPERVISED", "").strip() == "1":
        raise SystemExit(42)
    os.execv(sys.executable, [sys.executable, *sys.argv])
