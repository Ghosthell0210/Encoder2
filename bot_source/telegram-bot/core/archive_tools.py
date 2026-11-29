"""Explorador seguro de archivos /ls y extractor rootless ZIP/TAR/7z/RAR."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from core.ffmpeg_bootstrap import ensure_7zz

logger = logging.getLogger("hydrocompress.archives")

ARCHIVE_EXTENSIONS = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".tar.gz", ".tar.xz"}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".ts", ".m4v", ".3gp"}


@dataclass(slots=True)
class WorkspaceEntry:
    name: str
    rel_path: str
    is_dir: bool
    size: int
    is_archive: bool
    is_video: bool


def resolve_workspace_path(workspace_root: Path, rel_path: str) -> Path:
    """Resuelve una ruta relativa dentro de workspace_root bloqueando path traversal."""
    root = workspace_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    clean_rel = (rel_path or "").strip().lstrip("/\\")
    candidate = (root / clean_rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise PermissionError("Ruta fuera del espacio de trabajo permitido.") from exc
    return candidate


def is_archive_file(path: Path) -> bool:
    low = path.name.lower()
    return any(low.endswith(ext) for ext in ARCHIVE_EXTENSIONS)


def is_video_file(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS


def list_workspace_dir(workspace_root: Path, rel_path: str = "") -> list[WorkspaceEntry]:
    target = resolve_workspace_path(workspace_root, rel_path)
    if not target.exists() or not target.is_dir():
        return []
    root = workspace_root.resolve()
    entries: list[WorkspaceEntry] = []
    with os.scandir(target) as it:
        for item in it:
            p = Path(item.path)
            is_dir = item.is_dir(follow_symlinks=False)
            size = 0 if is_dir else item.stat(follow_symlinks=False).st_size
            rel = str(p.relative_to(root))
            entries.append(
                WorkspaceEntry(
                    name=item.name,
                    rel_path=rel,
                    is_dir=is_dir,
                    size=size,
                    is_archive=(not is_dir and is_archive_file(p)),
                    is_video=(not is_dir and is_video_file(p)),
                )
            )
    entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
    return entries


def _safe_extract_zip(archive_path: Path, dest_dir: Path) -> list[Path]:
    extracted: list[Path] = []
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            target = (dest_root / info.filename).resolve()
            target.relative_to(dest_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(target)
    return extracted


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> list[Path]:
    extracted: list[Path] = []
    dest_root = dest_dir.resolve()
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            target = (dest_root / member.name).resolve()
            target.relative_to(dest_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is not None:
                with src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                extracted.append(target)
    return extracted


async def extract_archive(
    archive_path: Path,
    dest_dir: Path,
    bin_dir: Path,
) -> list[Path]:
    """Descomprime .zip, .tar.*, .7z o .rar de forma segura sin salir de dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    low = archive_path.name.lower()

    if low.endswith(".zip"):
        return await asyncio.to_thread(_safe_extract_zip, archive_path, dest_dir)
    if any(low.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
        return await asyncio.to_thread(_safe_extract_tar, archive_path, dest_dir)

    exe = await asyncio.to_thread(ensure_7zz, bin_dir)
    if not exe:
        raise RuntimeError("No hay herramienta 7zz o unrar disponible para este formato.")

    if Path(exe).name == "unrar":
        cmd = [exe, "x", "-o+", "-y", str(archive_path), str(dest_dir)]
    else:
        cmd = [exe, "x", "-y", f"-o{dest_dir}", str(archive_path)]

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, err = await asyncio.wait_for(proc.communicate(), timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"Error descomprimiendo {archive_path.name}: {err.decode('utf-8', errors='replace')[:240]}")

    extracted: list[Path] = []
    for root, _, files in os.walk(dest_dir):
        for fn in files:
            extracted.append(Path(root) / fn)
    return sorted(extracted)
