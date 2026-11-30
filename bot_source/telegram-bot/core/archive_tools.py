"""Explorador seguro de archivos /ls y extractor rootless ZIP/TAR/7z/RAR."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from core.ffmpeg_bootstrap import ensure_7zz

logger = logging.getLogger("hydrocompress.archives")

ARCHIVE_EXTENSIONS = {
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".tgz",
    ".bz2",
    ".xz",
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".z01",
    ".r00",
    ".001",
}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".ts", ".m4v", ".3gp"}

_MULTIPART_RAR_RE = re.compile(r"^(.+)\.part0*(\d+)\.rar$", re.IGNORECASE)
_MULTIPART_SEQ_RE = re.compile(r"^(.+\.(?:zip|7z|rar|tar))\.(0*\d{2,3})$", re.IGNORECASE)
_MULTIPART_GENERIC_001_RE = re.compile(r"^(.+)\.(0*\d{3})$", re.IGNORECASE)
_MULTIPART_Z_RE = re.compile(r"^(.+)\.z(\d{2})$", re.IGNORECASE)
_MULTIPART_R_RE = re.compile(r"^(.+)\.r(\d{2})$", re.IGNORECASE)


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
    if any(low.endswith(ext) for ext in ARCHIVE_EXTENSIONS):
        return True
    return bool(
        _MULTIPART_RAR_RE.match(low)
        or _MULTIPART_Z_RE.match(low)
        or _MULTIPART_R_RE.match(low)
        or _MULTIPART_SEQ_RE.match(low)
    )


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
            if item.is_symlink():
                continue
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


def _max_extract_bytes(max_extract_gb: float | None = None) -> tuple[int, float]:
    gb = max_extract_gb
    if gb is None:
        raw = os.getenv("MAX_EXTRACT_GB", "20").strip()
        try:
            gb = float(raw) if raw else 20.0
        except ValueError:
            gb = 20.0
    gb = max(1e-6, float(gb))
    return int(gb * (1024**3)), gb


def _detect_multipart_archive(archive_path: Path) -> tuple[bool, Path]:
    """Detecta archivos divididos (.part1.rar, .z01, .r00, .001) y resuelve su volumen inicial."""
    name = archive_path.name
    parent = archive_path.parent

    m_rar = _MULTIPART_RAR_RE.match(name)
    if m_rar:
        stem, num_str = m_rar.group(1), m_rar.group(2)
        if int(num_str) == 1:
            return True, archive_path
        for cand_num in ("1", "01", "001"):
            cand = parent / f"{stem}.part{cand_num}.rar"
            if cand.is_file():
                return True, cand
        raise RuntimeError(f"Archivo dividido detectado ({name}), pero falta el volumen inicial (.part1.rar).")

    m_z = _MULTIPART_Z_RE.match(name)
    if m_z:
        stem = m_z.group(1)
        cand = parent / f"{stem}.zip"
        if cand.is_file():
            return True, cand
        raise RuntimeError(f"Archivo ZIP dividido detectado ({name}), pero falta el volumen principal {stem}.zip.")

    m_r = _MULTIPART_R_RE.match(name)
    if m_r:
        stem = m_r.group(1)
        cand = parent / f"{stem}.rar"
        if cand.is_file():
            return True, cand
        raise RuntimeError(f"Archivo RAR dividido detectado ({name}), pero falta el volumen principal {stem}.rar.")

    m_seq = _MULTIPART_SEQ_RE.match(name) or _MULTIPART_GENERIC_001_RE.match(name)
    if m_seq:
        stem, num_str = m_seq.group(1), m_seq.group(2)
        if int(num_str) == 1:
            return True, archive_path
        cand = parent / f"{stem}.001"
        if cand.is_file():
            return True, cand
        raise RuntimeError(f"Archivo dividido detectado ({name}), pero falta la primera parte ({stem}.001).")

    # Comprobar si un .zip o .rar tiene partes compañeras (.z01 / .r00)
    low = name.lower()
    if low.endswith(".zip") and (parent / f"{archive_path.stem}.z01").is_file():
        return True, archive_path
    if low.endswith(".rar") and (parent / f"{archive_path.stem}.r00").is_file():
        return True, archive_path

    return False, archive_path


def _cleanup_symlinks(dest_dir: Path) -> int:
    """Elimina cualquier enlace simbólico o ruta fuera de dest_dir creada durante la extracción."""
    removed = 0
    dest_root = dest_dir.resolve()
    for root, dirs, files in os.walk(dest_root, topdown=False, followlinks=False):
        root_p = Path(root)
        for fn in files:
            p = root_p / fn
            try:
                if p.is_symlink():
                    p.unlink(missing_ok=True)
                    removed += 1
                    continue
                p.resolve().relative_to(dest_root)
            except (OSError, ValueError):
                with contextlib.suppress(OSError):
                    p.unlink(missing_ok=True)
                removed += 1
        for dn in dirs:
            p = root_p / dn
            if p.is_symlink():
                with contextlib.suppress(OSError):
                    p.unlink(missing_ok=True)
                removed += 1
    return removed


def _dir_size_bytes(dest_dir: Path) -> int:
    total = 0
    for root, _, files in os.walk(dest_dir, followlinks=False):
        for fn in files:
            p = Path(root) / fn
            if p.is_symlink():
                continue
            with contextlib.suppress(OSError):
                total += p.stat(follow_symlinks=False).st_size
    return total


def _is_password_error_text(text: str) -> bool:
    low = (text or "").lower()
    return any(
        k in low
        for k in (
            "wrong password",
            "encrypted",
            "password",
            "contraseña",
            "data error in encrypted",
            "headers error",
            "crc failed in encrypted",
        )
    )


def _safe_extract_zip(
    archive_path: Path,
    dest_dir: Path,
    password: str | None = None,
    max_bytes: int = 20 * (1024**3),
    max_gb: float = 20.0,
) -> list[Path]:
    extracted: list[Path] = []
    dest_root = dest_dir.resolve()
    total_written = 0
    pwd_bytes = password.encode("utf-8") if password else None

    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Ignorar enlaces simbólicos POSIX dentro de ZIP
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                continue
            if info.file_size > 0 and (total_written + info.file_size) > max_bytes:
                raise RuntimeError(
                    f"El contenido descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                )
            target = (dest_root / info.filename).resolve()
            target.relative_to(dest_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with zf.open(info, "r", pwd=pwd_bytes) as src, target.open("wb") as dst:
                    while True:
                        chunk = src.read(256 * 1024)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > max_bytes:
                            raise RuntimeError(
                                f"El contenido descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                            )
                        dst.write(chunk)
            except RuntimeError as exc:
                if _is_password_error_text(str(exc)):
                    if password:
                        raise RuntimeError("Contraseña incorrecta para el archivo ZIP.") from exc
                    raise RuntimeError("El archivo ZIP exige contraseña. Indica una contraseña para extraerlo.") from exc
                raise
            extracted.append(target)
    return extracted


def _safe_extract_tar(
    archive_path: Path,
    dest_dir: Path,
    max_bytes: int = 20 * (1024**3),
    max_gb: float = 20.0,
) -> list[Path]:
    extracted: list[Path] = []
    dest_root = dest_dir.resolve()
    total_written = 0
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            if member.size > 0 and (total_written + member.size) > max_bytes:
                raise RuntimeError(
                    f"El contenido descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                )
            target = (dest_root / member.name).resolve()
            target.relative_to(dest_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is not None:
                with src, target.open("wb") as dst:
                    while True:
                        chunk = src.read(256 * 1024)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > max_bytes:
                            raise RuntimeError(
                                f"El contenido descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                            )
                        dst.write(chunk)
                extracted.append(target)
    return extracted


async def extract_archive(
    archive_path: Path,
    dest_dir: Path,
    bin_dir: Path,
    password: str | None = None,
    max_extract_gb: float | None = None,
    timeout_sec: float = 300.0,
) -> list[Path]:
    """Descomprime .zip, .tar.*, .7z o .rar (incluyendo multiparte y contraseña) con límite MAX_EXTRACT_GB y sin symlinks."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    max_bytes, max_gb = _max_extract_bytes(max_extract_gb)
    is_multipart, target_archive = _detect_multipart_archive(archive_path)
    low = target_archive.name.lower()

    if not is_multipart and low.endswith(".zip"):
        try:
            return await asyncio.to_thread(
                _safe_extract_zip, target_archive, dest_dir, password, max_bytes, max_gb
            )
        except NotImplementedError:
            # ZIP con cifrado AES/Deflate64 no soportado por zipfile stdlib: usar 7zz
            pass

    if not is_multipart and any(low.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
        return await asyncio.to_thread(_safe_extract_tar, target_archive, dest_dir, max_bytes, max_gb)

    exe = await asyncio.to_thread(ensure_7zz, bin_dir)
    if not exe:
        raise RuntimeError("No hay herramienta 7zz o unrar disponible para este formato.")

    exe_name = Path(exe).name.lower()
    if exe_name == "unrar":
        pwd_arg = f"-p{password}" if password else "-p-"
        cmd = [exe, "x", "-o+", "-y", pwd_arg, str(target_archive), str(dest_dir)]
    else:
        pwd_arg = f"-p{password}" if password else "-p"
        cmd = [exe, "x", "-y", pwd_arg, f"-o{dest_dir}", str(target_archive)]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def _watch_size() -> str | None:
        while proc.returncode is None:
            await asyncio.sleep(0.5)
            cur_bytes = await asyncio.to_thread(_dir_size_bytes, dest_dir)
            if cur_bytes > max_bytes:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                return (
                    f"El tamaño descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                )
        return None

    watcher = asyncio.create_task(_watch_size())
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        watcher.cancel()
        if not password:
            raise RuntimeError(
                f"Tiempo límite ({int(timeout_sec)}s) agotado: el archivo puede exigir contraseña y no se proporcionó ninguna."
            ) from exc
        raise RuntimeError(f"Tiempo límite ({int(timeout_sec)}s) agotado extrayendo {target_archive.name}.") from exc

    size_err = await watcher if watcher.done() else None
    if not watcher.done():
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher

    _cleanup_symlinks(dest_dir)

    if size_err:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise RuntimeError(size_err)

    if proc.returncode != 0:
        combined = (err_b or b"").decode("utf-8", errors="replace") + "\n" + (out_b or b"").decode("utf-8", errors="replace")
        if _is_password_error_text(combined):
            if password:
                raise RuntimeError("La contraseña proporcionada es incorrecta o el archivo está dañado.")
            raise RuntimeError(
                f"El archivo {target_archive.name} exige contraseña y no se proporcionó ninguna."
            )
        detail = (err_b or out_b).decode("utf-8", errors="replace").strip()[:240]
        raise RuntimeError(f"Error descomprimiendo {target_archive.name}: {detail}")

    total_after = _dir_size_bytes(dest_dir)
    if total_after > max_bytes:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise RuntimeError(
            f"El tamaño descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
        )

    extracted: list[Path] = []
    for root, _, files in os.walk(dest_dir, followlinks=False):
        for fn in files:
            p = Path(root) / fn
            if not p.is_symlink():
                extracted.append(p)
    return sorted(extracted)
