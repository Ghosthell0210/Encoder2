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
    updated_files = 0

    if src_resolved != app_resolved:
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

    # También sincronizar los lanzadores raíz (bot.py, login_account.py, requirements.txt) si src_root tiene un padre con ellos
    parent_src = src_resolved.parent
    parent_app = app_resolved.parent
    if parent_src != parent_app and parent_app.is_dir():
        for root_fn in ("bot.py", "login_account.py", "requirements.txt"):
            s_fn = parent_src / root_fn
            d_fn = parent_app / root_fn
            if s_fn.is_file():
                if not d_fn.is_file() or _file_sha256(s_fn) != _file_sha256(d_fn):
                    shutil.copy2(s_fn, d_fn)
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
    """Sincroniza el código con GitHub o ZIP de release y actualiza app_dir. Devuelve (exito, mensaje_limpio, hubo_cambios)."""
    target_app = (app_dir or repo_root).resolve()
    repo_url = (
        os.getenv("GIT_ADDRESS", "").strip()
        or os.getenv("GIT_REPO", "").strip()
        or os.getenv("GITHUB_REPO", "").strip()
    )
    branch = os.getenv("BRANCH", "").strip() or os.getenv("GIT_BRANCH", "").strip() or "main"
    username = os.getenv("USERNAME", "").strip()
    token = os.getenv("ACCESS_TOKEN", "").strip()

    git_bin = shutil.which("git")
    resolved_repo = repo_root.resolve()

    if git_bin:
        for cand in (target_app, resolved_repo, target_app.parent, resolved_repo.parent, target_app.parent.parent):
            if (cand / ".git").exists():
                resolved_repo = cand
                break

        git_dir = resolved_repo / ".git"
        if not git_dir.exists() and repo_url:
            remote_url = _build_remote_url(repo_url, username, token)
            await _run_git(resolved_repo, "init")
            await _run_git(resolved_repo, "remote", "remove", "origin")
            await _run_git(resolved_repo, "remote", "add", "origin", remote_url)
        elif repo_url and token and git_dir.exists():
            remote_url = _build_remote_url(repo_url, username, token)
            await _run_git(resolved_repo, "remote", "set-url", "origin", remote_url)

        _, before_sha, _ = await _run_git(resolved_repo, "rev-parse", "HEAD")

        branches_to_try = [branch, "main", "master"]
        fetched_ok = False
        used_branch = branch
        for b in branches_to_try:
            code, _, _ = await _run_git(resolved_repo, "fetch", "--depth", "1", "origin", b)
            if code == 0:
                fetched_ok = True
                used_branch = b
                break

        if fetched_ok:
            code, _, err = await _run_git(resolved_repo, "checkout", "-B", used_branch, "FETCH_HEAD")
            if code != 0:
                await _run_git(resolved_repo, "reset", "--hard", "FETCH_HEAD")

            _, after_sha, _ = await _run_git(resolved_repo, "rev-parse", "HEAD")
            _, commit_msg, _ = await _run_git(resolved_repo, "log", "-1", "--pretty=%h %s")

            src_root = _find_bot_source_root(resolved_repo, target_app)
            copied_count = _sync_source_tree_to_app_dir(src_root, target_app)
            _clear_pycache(target_app)

            changed = bool((after_sha and after_sha != before_sha) or copied_count > 0)
            if changed:
                await _sync_requirements(target_app)
                extra = f" ({copied_count} archivos sincronizados)" if copied_count > 0 else ""
                return True, f"Actualizado a `{commit_msg}`{extra}.", True
            return True, f"Ya estabas en la última versión (`{commit_msg}`).", False

    # Fallback: Descargar ZIP oficial de GitHub (simulando actualización manual por ZIP) si git no está disponible o falló
    if repo_url and "github.com" in repo_url.lower():
        clean_repo = repo_url.rstrip("/").removesuffix(".git")
        zip_url = f"{clean_repo}/archive/refs/heads/{branch}.zip"
        tmp_dir = target_app / "temp_git_zip"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        zip_path = tmp_dir / "source.zip"
        try:
            import aiohttp
            hdrs = {"User-Agent": "Mozilla/5.0"}
            if token:
                hdrs["Authorization"] = f"token {token}"
            async with aiohttp.ClientSession() as sess:
                async with sess.get(zip_url, headers=hdrs) as resp:
                    if resp.status == 404 and branch == "main":
                        zip_url = f"{clean_repo}/archive/refs/heads/master.zip"
                        async with sess.get(zip_url, headers=hdrs) as resp2:
                            if resp2.status < 400:
                                zip_path.write_bytes(await resp2.read())
                            else:
                                return False, f"No se pudo descargar el ZIP de GitHub (HTTP {resp2.status}).", False
                    elif resp.status < 400:
                        zip_path.write_bytes(await resp.read())
                    else:
                        return False, f"No se pudo descargar el ZIP de GitHub (HTTP {resp.status}).", False

            import zipfile
            ext_dir = tmp_dir / "extracted"
            ext_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(ext_dir)

            sub_roots = list(ext_dir.iterdir())
            extracted_root = sub_roots[0] if len(sub_roots) == 1 and sub_roots[0].is_dir() else ext_dir
            src_root = _find_bot_source_root(extracted_root, target_app)
            copied_count = _sync_source_tree_to_app_dir(src_root, target_app)
            _clear_pycache(target_app)
            shutil.rmtree(tmp_dir, ignore_errors=True)

            if copied_count > 0:
                await _sync_requirements(target_app)
                return True, f"Actualizado correctamente vía ZIP de GitHub ({copied_count} archivos sincronizados).", True
            return True, "Ya estabas en la última versión.", False
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return False, f"Error actualizando vía ZIP de GitHub: {str(exc)[:160]}", False

    return False, "No se pudo actualizar (git no disponible y GIT_ADDRESS no es un repositorio GitHub válido).", False


def restart_process() -> None:
    """Reinicia el proceso actual (bajo supervisor con código 42 o vía os.execv directo)."""
    if os.getenv("HYDROCOMPRESS_SUPERVISED", "").strip() == "1":
        raise SystemExit(42)
    os.execv(sys.executable, [sys.executable, *sys.argv])
