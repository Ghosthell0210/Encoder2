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


def _sync_source_tree_with_files(src_root: Path, app_dir: Path) -> tuple[int, list[str]]:
    """Sincroniza código fuente desde src_root hacia app_dir preservando .env y devuelve (conteo, rutas)."""
    src_resolved = src_root.resolve()
    app_resolved = app_dir.resolve()
    updated_files = 0
    changed_paths: list[str] = []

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
                changed_paths.append((rel_dir / fn).as_posix().lstrip("./"))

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
                    changed_paths.append(root_fn)

    return updated_files, changed_paths


def _sync_source_tree_to_app_dir(src_root: Path, app_dir: Path) -> int:
    """Sincroniza código fuente desde src_root hacia app_dir preservando .env y datos del usuario."""
    updated_files, _ = _sync_source_tree_with_files(src_root, app_dir)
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


_CATEGORY_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("fast_transfer", "uploader", "subida", "upload", "descarga", "download", "velocidad", "mtproto", "mega", "gofile"),
        "⚡ Mejora en descargas y subidas",
    ),
    (
        ("sites/", "sniffer", "series", "animeyt", "compucali", "xiansear", "donghua", "buscar", "extractor"),
        "🎬 Nuevas mejoras en buscador y extractores de sitios/series",
    ),
    (
        ("torrent", "magnet", "libtorrent"),
        "🧲 Ajustes en descargas Torrent/Magnet",
    ),
    (
        ("ffmpeg", "media_probe", "media_tools", "compres", "codec", "subtitle", "subtit"),
        "🎞️ Mejoras en compresión y procesamiento de video",
    ),
    (
        ("handlers/", "ui_helpers", "live_monitor", "queue_manager", "canales", "comando"),
        "✨ Nuevas funciones y mejoras en comandos del bot",
    ),
    (
        ("bot.py", "config.py", "supervisor", "module_auditor", "net_guard", "antiflood", "self_healer", "doctor"),
        "🛡️ Mejoras de estabilidad, arranque y protección de red",
    ),
)


def summarize_update_changes(
    commit_subjects: list[str] | None = None,
    changed_files: list[str] | None = None,
    custom_note: str = "",
) -> str:
    """Construye un resumen breve y legible en español de lo que cambió en la actualización."""
    lines: list[str] = []
    seen_lines: set[str] = set()

    def _add_bullet(text: str) -> None:
        clean = " ".join(text.strip().split())
        if not clean:
            return
        bullet = clean if clean.startswith("•") else f"• {clean}"
        key = bullet.lower()
        if key not in seen_lines:
            seen_lines.add(key)
            lines.append(bullet)

    clean_custom = " ".join((custom_note or "").strip().split())
    if clean_custom:
        _add_bullet(clean_custom[:220])

    subjects = [
        " ".join(s.strip().split())
        for s in (commit_subjects or [])
        if s and s.strip()
    ]
    files = [f.strip().lower() for f in (changed_files or []) if f and f.strip()]
    haystack = "\n".join([*(s.lower() for s in subjects), *files])

    for keywords, label in _CATEGORY_HINTS:
        if any(kw in haystack for kw in keywords):
            _add_bullet(label)
            if len(lines) >= 4:
                break

    if subjects and len(lines) < 3:
        for subj in subjects[:2]:
            clean_s = subj.lstrip("-•* ").strip()
            if clean_s and not clean_s.lower().startswith(("merge pull request", "merge branch")):
                _add_bullet(f"📝 {clean_s[:140]}")

    if not lines:
        _add_bullet("🔧 Ajustes generales y mejoras de rendimiento")

    return "\n".join(lines[:4])


def format_update_channel_announcement(summary_text: str) -> str:
    """Da formato breve y claro al aviso de actualización para el canal de resultados."""
    body = (summary_text or "").strip() or "• 🔧 Ajustes generales y mejoras de rendimiento"
    return (
        "🆕 **Bot Actualizado**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{body}\n\n"
        "*(Bot reiniciado y operativo.)*"
    )


async def get_current_git_sha(repo_root: Path, app_dir: Path | None = None) -> str:
    """Devuelve el SHA actual del repositorio git asociado si existe."""
    if not shutil.which("git"):
        return ""
    target = (app_dir or repo_root).resolve()
    for cand in (target, repo_root.resolve(), target.parent, target.parent.parent):
        if (cand / ".git").exists():
            code, sha, _ = await _run_git(cand, "rev-parse", "HEAD")
            if code == 0 and sha:
                return sha.strip()
    return ""


async def build_git_range_summary(base_dir: Path, before_sha: str = "", after_sha: str = "HEAD") -> str:
    """Genera resumen de cambios leyendo commits y archivos tocados entre dos revisiones git."""
    if not shutil.which("git"):
        return summarize_update_changes()
    repo_dir: Path | None = None
    for cand in (base_dir.resolve(), base_dir.resolve().parent, base_dir.resolve().parent.parent):
        if (cand / ".git").exists():
            repo_dir = cand
            break
    if repo_dir is None:
        return summarize_update_changes()

    subjects: list[str] = []
    files: list[str] = []
    if before_sha and before_sha != after_sha:
        c1, out_s, _ = await _run_git(repo_dir, "log", "--no-merges", "--pretty=%s", "-n", "6", f"{before_sha}..{after_sha}")
        if c1 == 0 and out_s:
            subjects = [ln.strip() for ln in out_s.splitlines() if ln.strip()]
        c2, out_f, _ = await _run_git(repo_dir, "diff", "--name-only", before_sha, after_sha)
        if c2 == 0 and out_f:
            files = [ln.strip() for ln in out_f.splitlines() if ln.strip()]

    if not subjects:
        c_last, out_last, _ = await _run_git(repo_dir, "log", "-1", "--pretty=%s")
        if c_last == 0 and out_last:
            subjects = [out_last.strip()]
    if not files:
        c_df, out_df, _ = await _run_git(repo_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
        if c_df == 0 and out_df:
            files = [ln.strip() for ln in out_df.splitlines() if ln.strip()]

    return summarize_update_changes(commit_subjects=subjects, changed_files=files)


async def pull_from_github_detailed(
    repo_root: Path,
    app_dir: Path | None = None,
    custom_note: str = "",
) -> tuple[bool, str, bool, str]:
    """Sincroniza código con GitHub/ZIP y devuelve (exito, mensaje, hubo_cambios, resumen_canal)."""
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
            code, _, _err = await _run_git(resolved_repo, "checkout", "-B", used_branch, "FETCH_HEAD")
            if code != 0:
                await _run_git(resolved_repo, "reset", "--hard", "FETCH_HEAD")

            _, after_sha, _ = await _run_git(resolved_repo, "rev-parse", "HEAD")
            _, commit_msg, _ = await _run_git(resolved_repo, "log", "-1", "--pretty=%h %s")
            _, commit_subj, _ = await _run_git(resolved_repo, "log", "-1", "--pretty=%s")

            commit_subjects: list[str] = []
            git_changed_files: list[str] = []
            if before_sha and after_sha and before_sha != after_sha:
                c_log, out_log, _ = await _run_git(
                    resolved_repo, "log", "--no-merges", "--pretty=%s", "-n", "6", f"{before_sha}..{after_sha}"
                )
                if c_log == 0 and out_log:
                    commit_subjects = [ln.strip() for ln in out_log.splitlines() if ln.strip()]
                c_diff, out_diff, _ = await _run_git(resolved_repo, "diff", "--name-only", before_sha, after_sha)
                if c_diff == 0 and out_diff:
                    git_changed_files = [ln.strip() for ln in out_diff.splitlines() if ln.strip()]
            if not commit_subjects and commit_subj:
                commit_subjects = [commit_subj.strip()]

            src_root = _find_bot_source_root(resolved_repo, target_app)
            copied_count, synced_files = _sync_source_tree_with_files(src_root, target_app)
            _clear_pycache(target_app)

            changed = bool((after_sha and after_sha != before_sha) or copied_count > 0)
            if changed:
                await _sync_requirements(target_app)
                summary = summarize_update_changes(
                    commit_subjects=commit_subjects,
                    changed_files=[*git_changed_files, *synced_files],
                    custom_note=custom_note,
                )
                extra = f" ({copied_count} archivos sincronizados)" if copied_count > 0 else ""
                return True, f"Actualizado a `{commit_msg}`{extra}.", True, summary
            return True, f"Ya estabas en la última versión (`{commit_msg}`).", False, ""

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
                                return False, f"No se pudo descargar el ZIP de GitHub (HTTP {resp2.status}).", False, ""
                    elif resp.status < 400:
                        zip_path.write_bytes(await resp.read())
                    else:
                        return False, f"No se pudo descargar el ZIP de GitHub (HTTP {resp.status}).", False, ""

            import zipfile
            ext_dir = tmp_dir / "extracted"
            ext_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(ext_dir)

            sub_roots = list(ext_dir.iterdir())
            extracted_root = sub_roots[0] if len(sub_roots) == 1 and sub_roots[0].is_dir() else ext_dir
            src_root = _find_bot_source_root(extracted_root, target_app)
            copied_count, synced_files = _sync_source_tree_with_files(src_root, target_app)
            _clear_pycache(target_app)
            shutil.rmtree(tmp_dir, ignore_errors=True)

            if copied_count > 0:
                await _sync_requirements(target_app)
                summary = summarize_update_changes(
                    changed_files=synced_files,
                    custom_note=custom_note,
                )
                return True, f"Actualizado correctamente vía ZIP de GitHub ({copied_count} archivos sincronizados).", True, summary
            return True, "Ya estabas en la última versión.", False, ""
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return False, f"Error actualizando vía ZIP de GitHub: {str(exc)[:160]}", False, ""

    return False, "No se pudo actualizar (git no disponible y GIT_ADDRESS no es un repositorio GitHub válido).", False, ""


async def pull_from_github(repo_root: Path, app_dir: Path | None = None) -> tuple[bool, str, bool]:
    """Sincroniza el código con GitHub o ZIP de release y actualiza app_dir. Devuelve (exito, mensaje_limpio, hubo_cambios)."""
    ok, msg, changed, _summary = await pull_from_github_detailed(repo_root, app_dir=app_dir)
    return ok, msg, changed


def restart_process() -> None:
    """Reinicia el proceso actual (bajo supervisor con código 42 o vía os.execv directo)."""
    if os.getenv("HYDROCOMPRESS_SUPERVISED", "").strip() == "1":
        raise SystemExit(42)
    os.execv(sys.executable, [sys.executable, *sys.argv])
