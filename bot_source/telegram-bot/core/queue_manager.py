"""Gestor de cola FIFO, workers concurrentes, métricas de recursos y entrega >2GB/4GB."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from hydrogram import Client
from hydrogram.enums import ParseMode
from hydrogram.errors import BadRequest, FloodWait

from config import (
    TELEGRAM_MAX_UPLOAD_BYTES,
    TELEGRAM_PREMIUM_MAX_UPLOAD_BYTES,
    BotConfig,
)
from core import net_guard
from core.database import Database
from core.error_classify import classify_download_error
from core.fast_transfer import FastTransferPool
from core.ffmpeg_engine import (
    CompressionBloatedError,
    CompressionOptions,
    JobCancelledError,
    compress_video,
)
from core.job_log_capture import start_job_capture, stop_job_capture
from core.media_probe import MediaInfo, probe_media
from core.media_tools import (
    extract_audio_track,
    generate_thumbnail_frame,
    remux_container,
    split_file_parts,
    split_video_parts,
    verify_video_segment,
)
from core.resource_monitor import JobResourceMonitor, OwnerTelemetry, quick_owner_telemetry
from core.torrent_downloader import download_torrent_or_magnet, is_magnet_link
from core.ui_helpers import (
    DIVIDER,
    ProgressUpdater,
    TransferProgressTracker,
    build_job_cancel_keyboard,
    build_live_recording_keyboard,
    format_progress_card,
    human_duration,
    human_size,
    safe_code,
    safe_edit_text,
    safe_send_message,
    strip_markdown,
)
from core.uploader import (
    DirectLinkStore,
    download_from_url,
    is_non_video_file,
    record_livestream,
    upload_to_buzzheavier,
    upload_to_gofile,
)
from core.user_session import UserSessionManager
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.queue")

_DOWNLOAD_RETRY_DELAYS_SEC: tuple[float, ...] = (8.0, 20.0)
_DOWNLOAD_RETRY_MAX_TOTAL_SEC: float = 300.0
_SAME_DOMAIN_COOLDOWN_WINDOW_SEC: float = 5.0
_SAME_DOMAIN_PAUSE_RANGE_SEC: tuple[float, float] = (4.0, 6.0)


async def _wait_cancelable(cancel_event: asyncio.Event, delay_sec: float) -> bool:
    """Espera delay_sec cancelable por cancel_event; devuelve False si se canceló."""
    if cancel_event.is_set():
        return False
    if delay_sec <= 0:
        return True
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=delay_sec)
        return False
    except asyncio.TimeoutError:
        return not cancel_event.is_set()


_TEMP_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp", ".frag", ".aria2")


def _clear_job_dir_partials(job_dir: Path, *, keep_resumable: bool = False) -> None:
    """Limpia la carpeta del trabajo entre reintentos.

    Con ``keep_resumable`` se conservan solo los archivos con datos que escribe la descarga directa
    (HTTP Range) o Mega con su nombre final: así un corte a mitad de un archivo grande se reanuda
    en vez de empezar de cero. Temporales de yt-dlp (.part, .ytdl), carpetas de fragmentos y
    ficheros vacíos se eliminan siempre. Sin ``keep_resumable`` se borra todo.
    """
    if not job_dir.exists():
        return
    for item in list(job_dir.iterdir()):
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
                continue
            resumable = (
                keep_resumable
                and item.stat().st_size > 0
                and item.suffix.lower() not in _TEMP_SUFFIXES
                and not item.name.lower().startswith("cookies")
            )
            if not resumable:
                item.unlink(missing_ok=True)
        except OSError:
            continue

ActionKind = Literal[
    "compress",
    "leech",
    "remux_mp4",
    "remux_mkv",
    "audio_opus",
    "audio_mp3",
    "record_live_raw",
    "record_live_compress",
]


def _sanitize_summary_for_user(summary: str) -> str:
    """Limpia líneas técnicas largas o rutas internas antes de mostrar errores al usuario."""
    return safe_code(summary, 320, fallback="Error desconocido.")


@dataclass(slots=True)
class CompressionJob:
    job_id: str
    user_id: int
    user_label: str
    chat_id: int
    status_message: Any
    filename: str
    options: CompressionOptions
    source_message: Any = None
    source_url: str = ""
    local_input_path: Path | None = None
    download_max_height: int | None = None
    download_headers: dict[str, str] = field(default_factory=dict)
    download_cookies: list[dict[str, Any]] = field(default_factory=list)
    download_audio_lang: str = ""
    preserve_filename: bool = False
    expected_size: int = 0
    action_kind: ActionKind = "compress"
    expect_video: bool = True
    try_dvr: bool = False
    dedup_key: str = ""
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    stop_dvr_event: asyncio.Event = field(default_factory=asyncio.Event)
    created_at: float = field(default_factory=time.time)
    stage: str = "En cola"
    ffmpeg_pid: int | None = None
    batch_id: str = ""
    batch_index: int = 0
    poster_url: str = ""
    media_meta: dict[str, Any] = field(default_factory=dict)
    source_chat_id: int = 0
    source_message_id: int = 0


_AUDIO_LABELS = {
    "sub": "Sub Español",
    "lat": "Latino",
    "cast": "Castellano",
}


async def _download_poster_thumb(poster_url: str, dest_path: Path) -> Path | None:
    """Descarga una carátula remota y la normaliza a JPEG <=320px compatible con Telegram."""
    clean_u = (poster_url or "").strip()
    if not clean_u.startswith(("http://", "https://")):
        return None
    try:
        import aiohttp

        safe_u = _validate_external_url(clean_u)
        raw_path = dest_path.with_suffix(".raw_img")
        timeout = aiohttp.ClientTimeout(total=12)
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            async with sess.get(
                safe_u,
                headers={"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"},
                allow_redirects=True,
            ) as resp:
                if resp.status >= 400:
                    return None
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if ctype and not ctype.startswith("image/"):
                    return None
                data = await resp.content.read(5 * 1024 * 1024)
                if not data or len(data) < 256:
                    return None
                raw_path.write_bytes(data)

        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(raw_path),
            "-vf",
            "scale='min(320,iw)':-2",
            "-frames:v",
            "1",
            "-q:v",
            "4",
            str(dest_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=15)
        raw_path.unlink(missing_ok=True)
        if proc.returncode == 0 and dest_path.is_file() and dest_path.stat().st_size > 0:
            return dest_path
        dest_path.unlink(missing_ok=True)
    except Exception as exc:
        logger.debug("No se pudo descargar/normalizar carátula %s: %s", clean_u[:80], exc)
    return None


def _build_delivery_caption(
    job: CompressionJob,
    *,
    action_label: str,
    res_lbl: str,
    in_size: int,
    out_size: int,
    elapsed: float,
    output_path: Path,
) -> str:
    """Construye caption enriquecido para canales/usuarios usando metadatos curados si existen."""
    saved_pct = ((in_size - out_size) / in_size * 100.0) if in_size > 0 and out_size <= in_size else 0.0
    is_doc = is_non_video_file(job.filename, str(output_path))
    meta = job.media_meta or {}

    title_raw = str(meta.get("title") or "").strip()
    season = int(meta.get("season") or 0) if str(meta.get("season") or "").isdigit() else 0
    episode = int(meta.get("episode") or 0) if str(meta.get("episode") or "").isdigit() else 0
    year = str(meta.get("year") or "").strip()
    rating = str(meta.get("rating") or "").strip()
    audio_code = str(meta.get("audio_lang") or job.download_audio_lang or "").strip().lower()
    audio_lbl = _AUDIO_LABELS.get(audio_code, audio_code.upper() if audio_code else "")
    overview = " ".join(str(meta.get("overview") or "").split()).strip()

    if title_raw:
        ep_tag = f" · S{season or 1:02d}E{episode:02d}" if episode > 0 else ""
        yr_tag = f" ({year})" if (year and year not in title_raw) else ""
        header = f"🎬 **{safe_code(title_raw, 56)}{yr_tag}{ep_tag}**"
    else:
        header = f"✅ **{safe_code(job.filename, 64)}**"

    lines: list[str] = [header]
    if title_raw and job.filename:
        lines.append(f"• **Archivo:** `{safe_code(job.filename, 58)}`")

    extra_tags: list[str] = []
    if audio_lbl:
        extra_tags.append(f"🔊 {audio_lbl}")
    if rating and rating != "0":
        extra_tags.append(f"⭐ {rating}")
    if extra_tags:
        lines.append(f"• **Ficha:** `{' · '.join(extra_tags)}`")

    lines.append(f"• **Acción:** `{safe_code(action_label, 80)}`")
    if is_doc:
        lines.append("• **Tipo:** `Documento / Archivo`")
    else:
        lines.append(f"• **Resolución:** `{safe_code(res_lbl, 28)}`")

    lines.append(
        f"• **Peso:** `{human_size(in_size)}` → `{human_size(out_size)}` (`-{saved_pct:.1f}%`)"
    )
    lines.append(f"• **Tiempo total:** `{human_duration(elapsed)}`")

    if overview:
        cand_cap = "\n".join(lines)
        rem = 980 - len(cand_cap)
        if rem > 48:
            lines.append(f"• **Sinopsis:** {safe_code(overview, min(220, rem - 16))}")

    return "\n".join(lines)[:1020]


@dataclass(slots=True)
class _PreparedBatchItem:
    batch_index: int
    job: CompressionJob
    status: Literal["pending", "ready", "failed", "cancelled", "uploaded"] = "pending"
    job_dir: Path | None = None
    files_to_send: list[Path] = field(default_factory=list)
    caption: str = ""
    thumb_path: Path | None = None
    duration_sec: int = 0
    width: int = 0
    height: int = 0
    in_size: int = 0
    out_size: int = 0
    elapsed_prep_sec: float = 0.0
    resolution_tag: str = ""
    codec_tag: str = ""
    peak_ram_bytes: int = 0
    avg_ram_bytes: int = 0
    peak_cpu_pct: float = 0.0
    avg_cpu_pct: float = 0.0
    peak_disk_bytes: int = 0
    error_summary: str = ""
    error_category: str = ""


@dataclass(slots=True)
class BatchState:
    batch_id: str
    user_id: int
    chat_id: int
    title: str
    total_count: int
    summary_message: Any = None
    items: dict[int, _PreparedBatchItem] = field(default_factory=dict)
    next_upload_idx: int = 0
    uploading_started: bool = False
    flush_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class QueueManager:
    """Cola FIFO con workers resilientes, límite de disco y auto-reparación."""

    def __init__(
        self,
        client: Client,
        config: BotConfig,
        db: Database,
        direct_store: DirectLinkStore,
        user_session: UserSessionManager,
    ) -> None:
        self.client = client
        self.config = config
        self.db = db
        self.direct_store = direct_store
        self.user_session = user_session
        self.fast_pool = FastTransferPool(
            client,
            workers=config.fast_transfer_workers,
            max_sockets=getattr(config, "fast_transfer_sockets", 4),
        )

        self.bot_start_time = time.time()
        self.concurrency_limit = 1
        self._queue: asyncio.Queue[CompressionJob] = asyncio.Queue()
        self._pending: dict[str, CompressionJob] = {}
        self._active: dict[str, CompressionJob] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._maint_task: asyncio.Task[None] = None  # type: ignore[assignment]
        self._running = False
        self._shutting_down = False
        self._domain_last_job_end: dict[str, float] = {}
        self._batches: dict[str, BatchState] = {}

    def register_batch(
        self,
        batch_id: str,
        *,
        user_id: int,
        chat_id: int,
        title: str,
        total_count: int,
        summary_message: Any = None,
    ) -> BatchState:
        """Registra un lote que esperará a completar todas sus descargas antes de subir en orden."""
        st = BatchState(
            batch_id=batch_id,
            user_id=user_id,
            chat_id=chat_id,
            title=title,
            total_count=max(1, int(total_count)),
            summary_message=summary_message,
        )
        self._batches[batch_id] = st
        return st

    def threads_per_job(self) -> int:
        return max(1, self.config.max_cpu_threads // max(1, self.concurrency_limit))

    def active_job_pids(self) -> dict[str, int]:
        return {
            jid: job.ffmpeg_pid
            for jid, job in self._active.items()
            if job.ffmpeg_pid is not None
        }

    def has_active_dedup_key(self, key: str) -> bool:
        if not key:
            return False
        return any(j.dedup_key == key for j in self._active.values()) or any(
            j.dedup_key == key for j in self._pending.values()
        )

    def get_queue_snapshot(self) -> tuple[list[CompressionJob], list[CompressionJob]]:
        return list(self._active.values()), list(self._pending.values())

    async def start(self) -> None:
        if self._running:
            return
        if callable(getattr(self.db, "set_setting", None)):
            await self.db.set_setting("max_concurrent_jobs", "1")
        self.concurrency_limit = 1
        self._running = True
        self._workers = [
            asyncio.create_task(self._worker_loop(idx))
            for idx in range(self.concurrency_limit)
        ]
        self._maint_task = asyncio.create_task(self._maintenance_loop())
        logger.debug("QueueManager iniciado con %d worker(s).", len(self._workers))

    async def stop(self) -> None:
        self._shutting_down = True
        self._running = False
        await self.cancel_all()
        for t in self._workers:
            t.cancel()
        if self._maint_task is not None:
            self._maint_task.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        if self._maint_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._maint_task
        self._workers.clear()
        self._maint_task = None  # type: ignore[assignment]
        for batch in list(self._batches.values()):
            for item in batch.items.values():
                if item.job_dir is not None:
                    shutil.rmtree(item.job_dir, ignore_errors=True)
        self._batches.clear()

    @staticmethod
    def _serialize_job(job: CompressionJob) -> dict[str, Any]:
        src_chat_id = job.source_chat_id
        src_msg_id = job.source_message_id
        if job.source_message is not None:
            if not src_chat_id and getattr(job.source_message, "chat", None) is not None:
                src_chat_id = int(getattr(job.source_message.chat, "id", 0) or 0)
            if not src_msg_id:
                src_msg_id = int(getattr(job.source_message, "id", 0) or 0)
        return {
            "job_id": job.job_id,
            "user_id": job.user_id,
            "user_label": job.user_label,
            "chat_id": job.chat_id,
            "filename": job.filename,
            "options": job.options.to_dict(),
            "source_url": job.source_url,
            "local_input_path": str(job.local_input_path) if job.local_input_path is not None else "",
            "download_max_height": job.download_max_height,
            "download_headers": dict(job.download_headers or {}),
            "download_audio_lang": job.download_audio_lang,
            "preserve_filename": bool(job.preserve_filename),
            "expected_size": int(job.expected_size or 0),
            "action_kind": job.action_kind,
            "expect_video": bool(job.expect_video),
            "try_dvr": bool(job.try_dvr),
            "dedup_key": job.dedup_key,
            "poster_url": job.poster_url,
            "media_meta": dict(job.media_meta or {}),
            "source_chat_id": int(src_chat_id or 0),
            "source_message_id": int(src_msg_id or 0),
            "created_at": float(job.created_at),
        }

    async def _persist_job(self, job: CompressionJob, status: str = "pending") -> None:
        if not hasattr(self.db, "upsert_queued_job"):
            return
        try:
            await self.db.upsert_queued_job(job.job_id, self._serialize_job(job), status=status)
        except Exception as exc:
            logger.debug("No se pudo persistir trabajo %s en SQLite: %s", job.job_id, exc)

    async def _delete_persisted_job(self, job_id: str) -> None:
        if not hasattr(self.db, "delete_queued_job"):
            return
        with contextlib.suppress(Exception):
            await self.db.delete_queued_job(job_id)

    async def restore_pending_jobs(self, *, notify_owner: bool = True) -> int:
        """Restaura trabajos pendientes o interrumpidos tras un reinicio del bot."""
        if not hasattr(self.db, "list_queued_jobs"):
            return 0
        saved = await self.db.list_queued_jobs()
        if not saved:
            return 0

        restored = 0
        for row in saved:
            jid = str(row.get("job_id") or "").strip()
            if not jid or jid in self._pending or jid in self._active:
                continue
            src_url = str(row.get("source_url") or "").strip()
            raw_local = str(row.get("local_input_path") or "").strip()
            local_p = Path(raw_local) if raw_local else None
            src_chat_id = int(row.get("source_chat_id") or 0)
            src_msg_id = int(row.get("source_message_id") or 0)

            if local_p is not None and not local_p.is_file():
                if not src_url and not (src_chat_id and src_msg_id):
                    await self._delete_persisted_job(jid)
                    continue
                local_p = None

            src_msg_obj = None
            if not src_url and local_p is None:
                if src_chat_id and src_msg_id and hasattr(self.client, "get_messages"):
                    try:
                        fetched = await self.client.get_messages(src_chat_id, src_msg_id)
                        if fetched and (fetched.video or fetched.document or fetched.animation):
                            src_msg_obj = fetched
                    except Exception:
                        src_msg_obj = None
                if src_msg_obj is None:
                    await self._delete_persisted_job(jid)
                    continue

            opts = CompressionOptions.from_saved_dict(
                row.get("options") if isinstance(row.get("options"), dict) else None
            )
            job = CompressionJob(
                job_id=jid,
                user_id=int(row.get("user_id") or self.config.owner_id),
                user_label=str(row.get("user_label") or "Usuario"),
                chat_id=int(row.get("chat_id") or self.config.owner_id),
                status_message=None,
                filename=str(row.get("filename") or "video.mp4"),
                options=opts,
                source_message=src_msg_obj,
                source_url=src_url,
                local_input_path=local_p,
                download_max_height=row.get("download_max_height"),
                download_headers=dict(row.get("download_headers") or {}),
                download_audio_lang=str(row.get("download_audio_lang") or ""),
                preserve_filename=bool(row.get("preserve_filename", False)),
                expected_size=int(row.get("expected_size") or 0),
                action_kind=row.get("action_kind") or "compress",
                expect_video=bool(row.get("expect_video", True)),
                try_dvr=bool(row.get("try_dvr", False)),
                dedup_key=str(row.get("dedup_key") or ""),
                poster_url=str(row.get("poster_url") or ""),
                media_meta=dict(row.get("media_meta") or {}),
                source_chat_id=src_chat_id,
                source_message_id=src_msg_id,
            )
            await self.enqueue(job)
            restored += 1

        if restored > 0 and notify_owner and self.config.owner_id:
            with contextlib.suppress(Exception):
                await safe_send_message(
                    self.client,
                    self.config.owner_id,
                    f"♻️ **Cola Restaurada Tras Reinicio**\n`{DIVIDER}`\n"
                    f"• Se reencolaron automáticamente `{restored}` trabajo(s) pendiente(s).",
                    disable_web_page_preview=True,
                )
        return restored

    async def check_and_heal_workers(self) -> list[str]:
        if not self._running:
            return []
        events: list[str] = []
        for idx in range(len(self._workers)):
            task = self._workers[idx]
            if task.done():
                reason = "worker terminado"
                if not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        reason = f"{type(exc).__name__}: {exc}"
                self._workers[idx] = asyncio.create_task(self._worker_loop(idx))
                events.append(f"Worker #{idx + 1} reiniciado ({reason[:80]})")

        if self._maint_task is None or self._maint_task.done():
            self._maint_task = asyncio.create_task(self._maintenance_loop())
            events.append("Tarea de mantenimiento de enlaces reiniciada")
        return events

    async def enqueue(self, job: CompressionJob) -> int:
        if job.source_message is not None:
            if not job.source_chat_id and getattr(job.source_message, "chat", None) is not None:
                job.source_chat_id = int(getattr(job.source_message.chat, "id", 0) or 0)
            if not job.source_message_id:
                job.source_message_id = int(getattr(job.source_message, "id", 0) or 0)
        self._pending[job.job_id] = job
        await self._persist_job(job, status="pending")
        await self._queue.put(job)
        return len(self._pending) + len(self._active)

    def cancel_job(self, job_id: str) -> bool:
        job = self._active.get(job_id) or self._pending.get(job_id)
        if job is not None:
            job.cancel_event.set()
            if not self._shutting_down:
                asyncio.create_task(self._delete_persisted_job(job_id))
            return True
        for batch in self._batches.values():
            for item in batch.items.values():
                if item.job.job_id == job_id and not item.job.cancel_event.is_set():
                    item.job.cancel_event.set()
                    return True
        return False

    def stop_dvr_job(self, job_id: str) -> bool:
        job = self._active.get(job_id)
        if job is None:
            return False
        job.stop_dvr_event.set()
        return True

    async def cancel_all(self) -> int:
        seen_ids: set[str] = set()
        count = 0
        for job in list(self._active.values()) + list(self._pending.values()):
            job.cancel_event.set()
            seen_ids.add(job.job_id)
            count += 1
        for batch in list(self._batches.values()):
            for item in list(batch.items.values()):
                if item.job.job_id not in seen_ids and not item.job.cancel_event.is_set():
                    item.job.cancel_event.set()
                    seen_ids.add(item.job.job_id)
                    count += 1
        if not self._shutting_down:
            for jid in seen_ids:
                await self._delete_persisted_job(jid)
        return count

    async def cancel_user_jobs(self, user_id: int) -> int:
        seen_ids: set[str] = set()
        count = 0
        for job in list(self._active.values()) + list(self._pending.values()):
            if job.user_id == user_id:
                job.cancel_event.set()
                seen_ids.add(job.job_id)
                count += 1
        for batch in list(self._batches.values()):
            if batch.user_id != user_id:
                continue
            for item in list(batch.items.values()):
                if item.job.job_id not in seen_ids and not item.job.cancel_event.is_set():
                    item.job.cancel_event.set()
                    seen_ids.add(item.job.job_id)
                    count += 1
        for jid in seen_ids:
            await self._delete_persisted_job(jid)
        return count

    def purge_temps(self) -> int:
        removed = self.direct_store.cleanup_expired()
        for sub in (self.config.work_dir, self.config.links_dir):
            if not sub.exists():
                continue
            for item in sub.iterdir():
                try:
                    if item.is_dir():
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        item.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
        return removed

    async def _maintenance_loop(self) -> None:
        try:
            while self._running:
                self.direct_store.cleanup_expired()
                await asyncio.sleep(300)
        except asyncio.CancelledError:
            return

    async def _worker_loop(self, worker_idx: int) -> None:
        while self._running:
            try:
                job = await self._queue.get()
            except asyncio.CancelledError:
                return

            self._pending.pop(job.job_id, None)
            if job.cancel_event.is_set():
                if not self._shutting_down:
                    await self._delete_persisted_job(job.job_id)
                if job.batch_id:
                    with contextlib.suppress(Exception):
                        await self._mark_batch_item_terminal(
                            job,
                            status="cancelled",
                            error_summary="Cancelado antes de iniciar.",
                        )
                self._queue.task_done()
                continue

            self._active[job.job_id] = job
            if hasattr(self.db, "mark_queued_job_status"):
                with contextlib.suppress(Exception):
                    await self.db.mark_queued_job_status(job.job_id, "active")
            try:
                await self._execute_job(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Fallo crítico en worker #%d (job %s): %s", worker_idx, job.job_id, exc, exc_info=True)
            finally:
                self._active.pop(job.job_id, None)
                if self._shutting_down:
                    if hasattr(self.db, "mark_queued_job_status"):
                        with contextlib.suppress(Exception):
                            await self.db.mark_queued_job_status(job.job_id, "pending")
                else:
                    await self._delete_persisted_job(job.job_id)
                self._queue.task_done()

    def _free_disk_bytes(self) -> int:
        usage = shutil.disk_usage(self.config.work_dir)
        reserve = int(self.config.disk_reserve_gb * (1024**3))
        return max(0, int(usage.free) - reserve)

    async def _resolve_destination_chat(self, job: CompressionJob) -> tuple[int, str]:
        default_cid = int(getattr(self.config, "default_output_channel_id", 0) or 0)
        if hasattr(self.db, "get_effective_output_channel"):
            out_cid, out_title = await self.db.get_effective_output_channel(
                job.user_id, default_channel_id=default_cid
            )
        else:
            out_cid, out_title = await self.db.get_output_channel(job.user_id)
            if not out_cid and default_cid:
                out_cid, out_title = default_cid, f"Grupo {default_cid}"
        if out_cid:
            return out_cid, out_title or str(out_cid)
        return job.chat_id, ""

    async def _send_text_safe(self, chat_id: int, text: str) -> None:
        with contextlib.suppress(Exception):
            await safe_send_message(self.client, chat_id, text, disable_web_page_preview=True)

    def _owner_telemetry(self, job: CompressionJob) -> OwnerTelemetry | None:
        if job.user_id != self.config.owner_id:
            return None
        return quick_owner_telemetry(self.config.work_dir, self.threads_per_job())

    def _job_res_label(self, job: CompressionJob, info: MediaInfo | None = None) -> str:
        if is_non_video_file(job.filename, job.source_url):
            return "Documento"
        if info is not None and info.width > 0 and info.height > 0:
            if (
                job.action_kind == "compress"
                and job.options.resolution != "original"
                and job.options.resolution.isdigit()
            ):
                return f"{info.width}×{info.height} → {job.options.resolution}p"
            return f"{info.width}×{info.height}"
        if job.download_max_height and job.download_max_height > 0:
            return f"{job.download_max_height}p"
        if job.options.resolution != "original":
            return f"{job.options.resolution}p"
        return "Máxima"

    async def _deliver_raw_stream_parts(
        self,
        job: CompressionJob,
        files_to_send: list[Path],
        caption: str,
        thumb_path: Path | None,
        duration_sec: int,
        width: int,
        height: int,
        updater: ProgressUpdater,
        part_index_override: int | None = None,
        total_parts_override: int | None = None,
        notify_dest_summary: bool = True,
    ) -> bool:
        """Entrega archivos resultantes vía Telegram Bot/Premium o enlaces externos."""
        dest_chat_id, dest_title = await self._resolve_destination_chat(job)
        max_tg_bytes = (
            TELEGRAM_PREMIUM_MAX_UPLOAD_BYTES
            if (self.user_session.is_connected and self.user_session.is_premium)
            else TELEGRAM_MAX_UPLOAD_BYTES
        )

        # Determinar destino preferido para archivos que superen 2GB/4GB
        uploader_pref = await self.db.get_setting("large_file_uploader", self.config.large_file_uploader)
        delivered_via_link = False
        res_txt = f"{width}×{height}" if width > 0 and height > 0 else self._job_res_label(job)

        if uploader_pref == "split":
            expanded_files: list[Path] = []
            for fp in files_to_send:
                if fp.is_file() and fp.stat().st_size > max_tg_bytes:
                    sub_dir = fp.parent / f"split_sub_{fp.stem}"
                    sub_parts = await split_file_parts(
                        fp, sub_dir, duration_sec=float(duration_sec), max_part_bytes=max_tg_bytes - 10 * 1024 * 1024
                    )
                    expanded_files.extend(sub_parts)
                else:
                    expanded_files.append(fp)
            files_to_send = expanded_files

        total_parts_cnt = total_parts_override or len(files_to_send)

        async def _fallback_to_origin(reason: str) -> None:
            nonlocal dest_chat_id, dest_title
            logger.warning("Destino %s rechazó entrega (%s); cayendo a chat origen %s.", dest_chat_id, reason, job.chat_id)
            dest_chat_id = job.chat_id
            dest_title = ""
            await self._send_text_safe(
                job.chat_id,
                "⚠️ **No pude enviar al destino configurado en `/canal`** "
                f"(`{safe_code(reason, 90)}`).\n"
                "En un grupo ejecuta `/canal aqui`, o indica el ID numérico negativo (`-100...`). "
                "Entregando el resultado aquí directamente:",
            )

        for idx, part_path in enumerate(files_to_send, start=1):
            if job.cancel_event.is_set():
                raise JobCancelledError("Entrega cancelada por el usuario.")

            part_num = part_index_override if (part_index_override is not None and len(files_to_send) == 1) else idx
            part_size = part_path.stat().st_size
            part_caption = caption if total_parts_cnt <= 1 else f"{caption}\n📦 **Parte:** `{part_num}/{total_parts_cnt}`"

            if part_size <= max_tg_bytes:
                send_client = (
                    self.user_session.client
                    if (part_size > TELEGRAM_MAX_UPLOAD_BYTES and self.user_session.is_connected and self.user_session.client)
                    else self.client
                )
                target_label = "Telegram"
                tracker = TransferProgressTracker()
                await updater.update(
                    format_progress_card(
                        title=f"📤 **Subiendo a {target_label}...**",
                        filename=part_path.name,
                        percent=0.0,
                        done_bytes=0,
                        total_bytes=part_size,
                        speed_text="Iniciando...",
                        eta_sec=0.0,
                        resolution=res_txt,
                        extra_line=f"**Parte:** `{part_num}/{total_parts_cnt}`" if total_parts_cnt > 1 else "",
                        job_id=job.job_id,
                        owner_telemetry=self._owner_telemetry(job),
                    ),
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    force=True,
                )

                async def _tg_prog(current: int, total: int) -> None:
                    if job.cancel_event.is_set():
                        raise JobCancelledError("Subida cancelada.")
                    pct = (current / total * 100.0) if total > 0 else 0.0
                    spd_bps, eta_s = tracker.update(current, total)
                    spd_lbl = f"{human_size(spd_bps)}/s" if spd_bps > 0 else "Calculando..."
                    await updater.update(
                        format_progress_card(
                            title=f"📤 **Subiendo a {target_label}...**",
                            filename=part_path.name,
                            percent=pct,
                            done_bytes=current,
                            total_bytes=total,
                            speed_text=spd_lbl,
                            eta_sec=eta_s,
                            resolution=res_txt,
                            extra_line=f"**Parte:** `{part_num}/{total_parts_cnt}`" if total_parts_cnt > 1 else "",
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                    )

                use_plain_caption = False
                is_doc = bool(
                    job.options.send_as_document
                    or part_path.suffix.lower() not in {".mp4", ".mkv", ".webm", ".mov"}
                )
                for attempt in range(4):
                    cap_to_send = strip_markdown(part_caption)[:1024] if use_plain_caption else part_caption[:1024]
                    extra_kw = {"parse_mode": ParseMode.DISABLED} if use_plain_caption else {}
                    try:
                        sent_fast = False
                        if part_size >= 4 * 1024 * 1024 and hasattr(self.fast_pool, "send_media_fast"):
                            try:
                                await self.fast_pool.send_media_fast(
                                    send_client=send_client,
                                    chat_id=dest_chat_id,
                                    file_path=part_path,
                                    caption=cap_to_send,
                                    parse_mode=ParseMode.DISABLED if use_plain_caption else ParseMode.MARKDOWN,
                                    as_document=is_doc,
                                    duration_sec=duration_sec,
                                    width=width,
                                    height=height,
                                    thumb_path=thumb_path,
                                    cancel_event=job.cancel_event,
                                    on_progress=_tg_prog,
                                )
                                sent_fast = True
                            except (JobCancelledError, FloodWait):
                                raise
                            except BadRequest as fast_br:
                                err_fast_up = str(fast_br).upper()
                                if any(
                                    k in err_fast_up
                                    for k in (
                                        "USER_IS_BOT",
                                        "PEER_ID_INVALID",
                                        "CHAT_WRITE_FORBIDDEN",
                                        "CHANNEL_PRIVATE",
                                        "CHAT_ID_INVALID",
                                        "ENTITY",
                                        "PARSE",
                                        "TOO_LONG",
                                    )
                                ):
                                    raise
                                logger.warning(
                                    "SendMedia MTProto devolvió %s; usando respaldo estándar.",
                                    fast_br,
                                )
                            except Exception as fast_exc:
                                logger.warning(
                                    "Subida paralela MTProto falló (%s): %s; usando respaldo estándar.",
                                    type(fast_exc).__name__,
                                    fast_exc,
                                )

                        if not sent_fast:
                            if is_doc:
                                await send_client.send_document(
                                    chat_id=dest_chat_id,
                                    document=str(part_path),
                                    caption=cap_to_send,
                                    thumb=str(thumb_path) if thumb_path and thumb_path.is_file() else None,
                                    progress=_tg_prog,
                                    **extra_kw,
                                )
                            else:
                                await send_client.send_video(
                                    chat_id=dest_chat_id,
                                    video=str(part_path),
                                    caption=cap_to_send,
                                    duration=max(0, int(duration_sec)),
                                    width=max(0, int(width)),
                                    height=max(0, int(height)),
                                    thumb=str(thumb_path) if thumb_path and thumb_path.is_file() else None,
                                    supports_streaming=True,
                                    progress=_tg_prog,
                                    **extra_kw,
                                )
                        break
                    except FloodWait as fw:
                        await asyncio.sleep(min(float(getattr(fw, "value", 5) or 5) + 1.0, 40.0))
                    except BadRequest as br:
                        err_up = str(br).upper()
                        if dest_chat_id != job.chat_id and any(
                            k in err_up
                            for k in ("USER_IS_BOT", "PEER_ID_INVALID", "CHAT_WRITE_FORBIDDEN", "CHANNEL_PRIVATE", "CHAT_ID_INVALID")
                        ):
                            await _fallback_to_origin(str(br))
                            continue
                        if not use_plain_caption and (
                            "ENTITY" in err_up or "PARSE" in err_up or "TOO_LONG" in err_up
                        ):
                            use_plain_caption = True
                            continue
                        if attempt >= 3:
                            raise
                        await asyncio.sleep(2.0)
                    except Exception:
                        if attempt >= 3:
                            raise
                        await asyncio.sleep(2.0)
            else:
                delivered_via_link = True
                await updater.update(
                    format_progress_card(
                        title=f"☁️ **Subiendo archivo >2GB vía `{uploader_pref}`...**",
                        filename=part_path.name,
                        done_bytes=0,
                        total_bytes=part_size,
                        speed_text="Subiendo...",
                        resolution=res_txt,
                        job_id=job.job_id,
                        owner_telemetry=self._owner_telemetry(job),
                    ),
                    force=True,
                )
                if uploader_pref == "direct_http" and self.direct_store.enabled:
                    link = self.direct_store.register_file(part_path)
                elif uploader_pref == "buzzheavier":
                    link = await upload_to_buzzheavier(part_path)
                else:
                    link = await upload_to_gofile(part_path, token=self.config.gofile_token)

                msg_txt = (
                    f"🔗 **Enlace de Descarga ({safe_code(uploader_pref, 24)})**\n"
                    f"`{DIVIDER}`\n"
                    f"{part_caption}\n\n"
                    f"🌐 **URL:** {link}"
                )
                try:
                    await safe_send_message(self.client, dest_chat_id, msg_txt, disable_web_page_preview=True)
                except BadRequest as br:
                    if dest_chat_id != job.chat_id and any(
                        k in str(br).upper()
                        for k in ("USER_IS_BOT", "PEER_ID_INVALID", "CHAT_WRITE_FORBIDDEN", "CHANNEL_PRIVATE", "CHAT_ID_INVALID")
                    ):
                        await _fallback_to_origin(str(br))
                        await safe_send_message(self.client, dest_chat_id, msg_txt, disable_web_page_preview=True)
                    else:
                        raise

        if notify_dest_summary and dest_chat_id != job.chat_id:
            await self._send_text_safe(
                job.chat_id,
                f"✅ **Entregado en canal destino:** `{safe_code(dest_title, 48)}` (`{safe_code(job.filename, 40)}`)",
            )
        return delivered_via_link

    async def _execute_job(self, job: CompressionJob) -> None:
        job_dir = self.config.work_dir / f"job_{job.job_id}"
        job_dir.mkdir(parents=True, exist_ok=True)
        if job.status_message is None:
            with contextlib.suppress(Exception):
                job.status_message = await safe_send_message(
                    self.client,
                    job.chat_id,
                    f"⏳ **Iniciando `{safe_code(job.filename, 52)}`...**\n`{DIVIDER}`\n└ Trabajo `{job.job_id}`",
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    disable_web_page_preview=True,
                )
        updater = ProgressUpdater(job.status_message, min_interval_sec=self.config.progress_interval_sec)

        collector, ctx_token = start_job_capture(job.job_id)
        monitor = JobResourceMonitor(watch_dirs=[job_dir])
        monitor.start()
        t_start = time.monotonic()

        input_path: Path | None = None
        output_path: Path | None = None
        thumb_path: Path | None = None
        delivered_via_link = False
        url_domain_key = ""
        defer_cleanup = False

        try:
            # 1) ADQUISICIÓN DEL ARCHIVO FUENTE
            if job.local_input_path is not None and job.local_input_path.is_file():
                input_path = job.local_input_path
                job.stage = "Preparando archivo local"
            elif job.source_message is not None:
                job.stage = "Descargando de Telegram"
                dl_tracker = TransferProgressTracker()
                res_lbl = self._job_res_label(job)
                await updater.update(
                    format_progress_card(
                        title="📥 **Descargando de Telegram...**",
                        filename=job.filename,
                        percent=0.0,
                        done_bytes=0,
                        total_bytes=job.expected_size,
                        speed_text="Conectando...",
                        eta_sec=0.0,
                        resolution=res_lbl,
                        job_id=job.job_id,
                        owner_telemetry=self._owner_telemetry(job),
                    ),
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    force=True,
                )
                dl_dest = job_dir / job.filename

                async def _dl_cb(done: int, total: int) -> None:
                    pct = (done / total * 100.0) if total > 0 else 0.0
                    spd_bps, eta_s = dl_tracker.update(done, total)
                    spd_txt = f"{human_size(spd_bps)}/s" if spd_bps > 0 else "Calculando..."
                    await updater.update(
                        format_progress_card(
                            title="📥 **Descargando de Telegram...**",
                            filename=job.filename,
                            percent=pct,
                            done_bytes=done,
                            total_bytes=total,
                            speed_text=spd_txt,
                            eta_sec=eta_s,
                            resolution=res_lbl,
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                    )

                input_path = await self.fast_pool.download_media_fast(
                    job.source_message,
                    dl_dest,
                    cancel_event=job.cancel_event,
                    on_progress=_dl_cb,
                )
            elif job.source_url:
                res_lbl = self._job_res_label(job)
                if job.try_dvr:
                    job.stage = "Grabando Directo (DVR)"
                    await updater.update(
                        format_progress_card(
                            title="🔴 **Grabando Transmisión en Vivo (DVR)...**",
                            filename=job.filename,
                            speed_text="En vivo...",
                            resolution=res_lbl,
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_live_recording_keyboard(job.job_id),
                        force=True,
                    )

                    async def _dvr_prog(done: int, _tot: int, spd: float) -> None:
                        spd_txt = f"{human_size(spd)}/s" if spd > 0 else "En vivo..."
                        await updater.update(
                            format_progress_card(
                                title="🔴 **Grabando Directo (DVR)...**",
                                filename=job.filename,
                                done_bytes=done,
                                speed_text=spd_txt,
                                resolution=res_lbl,
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_live_recording_keyboard(job.job_id),
                        )

                    input_path = await record_livestream(
                        job.source_url,
                        job_dir,
                        self.config.bin_dir,
                        cancel_event=job.cancel_event,
                        max_height=job.download_max_height,
                        stop_event=job.stop_dvr_event,
                        on_progress=_dvr_prog,
                    )
                elif is_magnet_link(job.source_url) or job.source_url.lower().endswith(".torrent"):
                    job.stage = "Descargando Torrent/Magnet"
                    tor_tracker = TransferProgressTracker()
                    await updater.update(
                        format_progress_card(
                            title="🧲 **Conectando a red BitTorrent...**",
                            filename=job.filename,
                            speed_text="Buscando peers...",
                            resolution=res_lbl,
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )

                    async def _tor_prog(done: int, total: int, rate: float, peers: int, seeds: int) -> None:
                        pct = (done / total * 100.0) if total > 0 else 0.0
                        spd_bps, eta_s = tor_tracker.update(done, total, reported_speed=rate)
                        spd_txt = f"{human_size(spd_bps)}/s" if spd_bps > 0 else "Calculando..."
                        await updater.update(
                            format_progress_card(
                                title="🧲 **Descargando Torrent...**",
                                filename=job.filename,
                                percent=pct,
                                done_bytes=done,
                                total_bytes=total,
                                speed_text=spd_txt,
                                eta_sec=eta_s,
                                resolution=res_lbl,
                                extra_line=f"**Seeds:** `{seeds}` · **Peers:** `{peers}`",
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                        )

                    tor_res = await download_torrent_or_magnet(
                        job.source_url,
                        job_dir / "torrent",
                        self._free_disk_bytes,
                        cancel_event=job.cancel_event,
                        on_progress=_tor_prog,
                    )
                    input_path = tor_res.files[0]
                    job.filename = input_path.name
                else:
                    job.stage = "Descargando desde URL"
                    url_tracker = TransferProgressTracker()
                    await updater.update(
                        format_progress_card(
                            title="🌐 **Descargando desde URL...**",
                            filename=job.filename,
                            percent=0.0,
                            done_bytes=0,
                            total_bytes=job.expected_size,
                            speed_text="Iniciando...",
                            eta_sec=0.0,
                            resolution=res_lbl,
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )

                    async def _url_prog(done: int, total: int, spd: float) -> None:
                        pct = (done / total * 100.0) if total > 0 else 0.0
                        spd_bps, eta_s = url_tracker.update(done, total, reported_speed=spd)
                        spd_txt = f"{human_size(spd_bps)}/s" if spd_bps > 0 else "Calculando..."
                        await updater.update(
                            format_progress_card(
                                title="🌐 **Descargando URL...**",
                                filename=job.filename,
                                percent=pct,
                                done_bytes=done,
                                total_bytes=total,
                                speed_text=spd_txt,
                                eta_sec=eta_s,
                                resolution=res_lbl,
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                        )

                    domain_key = net_guard.normalize_domain_key(job.source_url)
                    if domain_key:
                        last_end = self._domain_last_job_end.get(domain_key, 0.0)
                        if last_end > 0.0 and (time.monotonic() - last_end) < _SAME_DOMAIN_COOLDOWN_WINDOW_SEC:
                            pause_sec = random.uniform(*_SAME_DOMAIN_PAUSE_RANGE_SEC)
                            job.stage = "Pausa entre capítulos"
                            logger.info(
                                "Pausa entre capítulos para %s (%s): esperando %.2fs.",
                                domain_key,
                                job.job_id,
                                pause_sec,
                            )
                            if not await _wait_cancelable(job.cancel_event, pause_sec):
                                raise JobCancelledError("Trabajo cancelado durante pausa entre capítulos.")
                            job.stage = "Descargando desde URL"
                        url_domain_key = domain_key

                    retry_deadline = time.monotonic() + _DOWNLOAD_RETRY_MAX_TOTAL_SEC
                    for attempt_idx in range(len(_DOWNLOAD_RETRY_DELAYS_SEC) + 1):
                        if job.cancel_event.is_set():
                            raise JobCancelledError("Descarga cancelada.")
                        try:
                            input_path = await download_from_url(
                                job.source_url,
                                job_dir,
                                self.config.bin_dir,
                                cancel_event=job.cancel_event,
                                max_height=job.download_max_height,
                                filename_hint=job.filename,
                                headers=job.download_headers,
                                cookies=job.download_cookies,
                                on_progress=_url_prog,
                                audio_lang=job.download_audio_lang or None,
                            )
                            break
                        except JobCancelledError:
                            raise
                        except Exception as dl_exc:
                            err_cat, is_transient = classify_download_error(dl_exc)
                            if (not is_transient) or attempt_idx >= len(_DOWNLOAD_RETRY_DELAYS_SEC):
                                raise
                            remaining_sec = retry_deadline - time.monotonic()
                            if remaining_sec <= 0:
                                raise
                            wait_sec = min(_DOWNLOAD_RETRY_DELAYS_SEC[attempt_idx], remaining_sec)
                            logger.warning(
                                "Reintento %d/%d de descarga para %s [%s] en %.0fs: %s",
                                attempt_idx + 1,
                                len(_DOWNLOAD_RETRY_DELAYS_SEC),
                                job.job_id,
                                err_cat,
                                wait_sec,
                                dl_exc,
                            )
                            _clear_job_dir_partials(job_dir, keep_resumable=True)
                            job.stage = f"Reintentando descarga ({err_cat})"
                            if not await _wait_cancelable(job.cancel_event, wait_sec):
                                raise JobCancelledError("Descarga cancelada durante espera de reintento.")
                            if time.monotonic() > retry_deadline:
                                raise
                            job.stage = "Descargando desde URL"
                    if job.preserve_filename and job.filename:
                        orig_ext = Path(job.filename).suffix.lower()
                        real_ext = input_path.suffix.lower() or orig_ext
                        if not is_non_video_file(job.filename, str(input_path)):
                            if real_ext not in {".mp4", ".mkv", ".webm", ".mov"}:
                                real_ext = ".mp4"
                        elif not real_ext:
                            real_ext = orig_ext
                        target_name = f"{Path(job.filename).stem}{real_ext}"
                        target_path = job_dir / target_name
                        if input_path != target_path:
                            with contextlib.suppress(OSError):
                                input_path.replace(target_path)
                                input_path = target_path
                        job.filename = input_path.name
                    else:
                        job.filename = input_path.name
            else:
                raise RuntimeError("Trabajo sin archivo ni URL de origen.")

            assert input_path is not None and input_path.is_file()
            in_size = input_path.stat().st_size

            # 2) ANÁLISIS FFPROBE (omitido para archivos no multimedia)
            is_non_vid_input = is_non_video_file(job.filename, str(input_path))
            if is_non_vid_input:
                job.options.send_as_document = True
                if job.action_kind not in {"leech", "record_live_raw"}:
                    job.action_kind = "leech"
                info = MediaInfo(path=input_path, file_size=in_size)
                res_lbl = "Documento / Archivo"
            else:
                info = await probe_media(input_path)
                if info.file_size <= 0:
                    info.file_size = in_size
                res_lbl = self._job_res_label(job, info)
            max_tg = (
                TELEGRAM_PREMIUM_MAX_UPLOAD_BYTES
                if (self.user_session.is_connected and self.user_session.is_premium)
                else TELEGRAM_MAX_UPLOAD_BYTES
            )
            uploader_pref = await self.db.get_setting("large_file_uploader", self.config.large_file_uploader)

            # 3) PROCESAMIENTO SEGÚN ACTION_KIND
            stem = Path(job.filename).stem or input_path.stem or "video"
            incremental_done = False
            out_size = 0

            if job.action_kind in {"leech", "record_live_raw"}:
                output_path = input_path
                action_label = "Leech (Sin recodificar)"
            elif job.action_kind in {"remux_mp4", "remux_mkv"}:
                job.stage = "Remux sin recodificar"
                ext = ".mkv" if job.action_kind == "remux_mkv" else ".mp4"
                output_path = job_dir / f"{stem}_remux{ext}"
                await updater.update(
                    format_progress_card(
                        title="⚡ **Remux instantáneo (`-c copy`)...**",
                        filename=output_path.name,
                        total_bytes=in_size,
                        speed_text="Copia directa",
                        resolution=res_lbl,
                        job_id=job.job_id,
                        owner_telemetry=self._owner_telemetry(job),
                    ),
                    force=True,
                )
                output_path = await remux_container(input_path, output_path)
                action_label = f"Remux {ext.upper()}"
            elif job.action_kind in {"audio_opus", "audio_mp3"}:
                job.stage = "Extrayendo audio"
                codec = "mp3" if job.action_kind == "audio_mp3" else "opus"
                ext = ".mp3" if codec == "mp3" else ".opus"
                output_path = job_dir / f"{stem}{ext}"
                job.options.send_as_document = True
                output_path = await extract_audio_track(input_path, output_path, codec=codec)
                action_label = f"Audio {codec.upper()}"
            else:
                # Comprobar si el usuario activó modo por partes o si el disco libre requiere modo incremental
                usable_free = self._free_disk_bytes()
                user_wants_parts = getattr(job.options, "split_parts_mb", 0) != 0
                disk_low_for_full = usable_free < (int(in_size * 0.90) + 512 * 1024 * 1024)
                needs_incremental = (
                    job.action_kind == "compress"
                    and job.options.sample_sec == 0
                    and info.duration > 30.0
                    and (user_wants_parts or (job.options.target_mb == 0 and disk_low_for_full))
                )

                threads = self.threads_per_job()
                ext = f".{job.options.container}"

                def _on_pid(pid: int | None) -> None:
                    job.ffmpeg_pid = pid

                if needs_incremental:
                    incremental_done = True
                    job.stage = "Compresión incremental verificada"
                    if job.options.target_mb > 0:
                        est_total_out = max(64 * 1024 * 1024, int(job.options.target_mb) * 1024 * 1024)
                    else:
                        est_total_out = max(128 * 1024 * 1024, int(in_size * 0.55))
                    # Mantener cada segmento por debajo del límite elegido, del espacio libre seguro y del tope Telegram
                    safe_disk_cap = max(150 * 1024 * 1024, int(usable_free * 0.65))
                    tg_cap = int(max_tg * 0.85)
                    req_mb = int(getattr(job.options, "split_parts_mb", 0) or 0)
                    if req_mb > 0:
                        req_part_bytes = max(64 * 1024 * 1024, req_mb * 1024 * 1024)
                        part_budget = min(tg_cap, safe_disk_cap, req_part_bytes)
                    elif req_mb < 0:
                        part_budget = min(tg_cap, safe_disk_cap, 900 * 1024 * 1024)
                    else:
                        part_budget = min(tg_cap, safe_disk_cap)

                    num_chunks = max(
                        2,
                        min(max(2, int(info.duration // 20)), math.ceil(est_total_out / max(1, part_budget))),
                    )
                    chunk_dur = info.duration / num_chunks
                    seg_opts = job.options
                    if job.options.target_mb > 0:
                        seg_opts = CompressionOptions.from_saved_dict(
                            job.options.to_dict(),
                            watermark_text=job.options.watermark_text,
                            watermark_pos=job.options.watermark_pos,
                            send_as_document=job.options.send_as_document,
                        )
                        seg_opts.target_mb = max(20, round(job.options.target_mb / num_chunks))
                        seg_opts.sample_sec = 0

                    custom_thumb_id = await self.db.get_custom_thumb(job.user_id)
                    if custom_thumb_id:
                        with contextlib.suppress(Exception):
                            dl_thumb = await self.client.download_media(
                                custom_thumb_id, file_name=str(job_dir / "custom_thumb.jpg")
                            )
                            if dl_thumb:
                                thumb_path = Path(dl_thumb)
                    if thumb_path is None and job.poster_url:
                        thumb_path = await _download_poster_thumb(job.poster_url, job_dir / "poster_thumb.jpg")
                    if thumb_path is None:
                        thumb_path = await generate_thumbnail_frame(
                            input_path, job_dir / "auto_thumb.jpg", info.duration
                        )

                    action_label = f"Comprimido por Partes Verificadas ({job.options.summary_tag()})"
                    seg_out_total = 0

                    for part_idx in range(1, num_chunks + 1):
                        if job.cancel_event.is_set():
                            raise JobCancelledError("Compresión incremental cancelada.")

                        seg_start = (part_idx - 1) * chunk_dur
                        seg_len = (info.duration - seg_start) if part_idx == num_chunks else chunk_dur
                        seg_path = job_dir / f"{stem}_part{part_idx:03d}{ext}"

                        async def _seg_ff_prog(pct: float, speed_x: float, eta_sec: float, _frame: int) -> None:
                            overall_pct = ((part_idx - 1) + (pct / 100.0)) / num_chunks * 100.0
                            spd_txt = f"{speed_x:.2f}x" if speed_x > 0 else "Codificando..."
                            await updater.update(
                                format_progress_card(
                                    title=f"🎬 **Comprimiendo Parte {part_idx}/{num_chunks} ({job.options.summary_tag()})**",
                                    filename=job.filename,
                                    percent=overall_pct,
                                    speed_text=spd_txt,
                                    eta_sec=eta_sec,
                                    resolution=res_lbl,
                                    extra_line=f"**Tramo:** `{human_duration(seg_start)} → {human_duration(seg_start + seg_len)}`",
                                    job_id=job.job_id,
                                    owner_telemetry=self._owner_telemetry(job),
                                ),
                                reply_markup=build_job_cancel_keyboard(job.job_id),
                            )

                        await updater.update(
                            format_progress_card(
                                title=f"⚙️ **Comprimiendo Parte {part_idx}/{num_chunks}...**",
                                filename=job.filename,
                                percent=(part_idx - 1) / num_chunks * 100.0,
                                speed_text="Iniciando FFmpeg...",
                                resolution=res_lbl,
                                extra_line="**Modo:** `Ahorro de disco + subida por parte`",
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                            force=True,
                        )

                        verified = False
                        verify_err = ""
                        for _v_try in range(2):
                            seg_path.unlink(missing_ok=True)
                            await compress_video(
                                input_path=input_path,
                                output_path=seg_path,
                                info=info,
                                opts=seg_opts,
                                threads=threads,
                                cancel_event=job.cancel_event,
                                on_progress=_seg_ff_prog,
                                on_pid=_on_pid,
                                segment_start=seg_start,
                                segment_duration=seg_len,
                            )
                            verified, verify_err = await verify_video_segment(seg_path)
                            if verified:
                                break
                            logger.warning(
                                "Segmento %d/%d de %s falló verificación (%s), reintentando...",
                                part_idx, num_chunks, job.job_id, verify_err,
                            )

                        if not verified:
                            seg_path.unlink(missing_ok=True)
                            raise RuntimeError(f"Segmento {part_idx}/{num_chunks} corrupto: {verify_err}")

                        seg_size = seg_path.stat().st_size
                        seg_out_total += seg_size

                        seg_cap = (
                            f"✅ **{safe_code(job.filename, 56)}**\n"
                            f"• **Acción:** `{safe_code(action_label, 72)}`\n"
                            f"• **Tamaño parte:** `{human_size(seg_size)}` · **Integridad:** `Verificada ✓`"
                        )
                        subparts_dir = job_dir / f"subparts_{part_idx}"
                        seg_files = [seg_path]
                        if seg_size > max_tg and (uploader_pref == "split" or user_wants_parts):
                            seg_files = await split_video_parts(
                                seg_path, subparts_dir, seg_len, max_part_bytes=max_tg - 10 * 1024 * 1024
                            )

                        try:
                            via_link = await self._deliver_raw_stream_parts(
                                job=job,
                                files_to_send=seg_files,
                                caption=seg_cap,
                                thumb_path=thumb_path,
                                duration_sec=int(seg_len),
                                width=int(info.width),
                                height=int(info.height),
                                updater=updater,
                                part_index_override=part_idx,
                                total_parts_override=num_chunks,
                                notify_dest_summary=(part_idx == num_chunks),
                            )
                            delivered_via_link = delivered_via_link or via_link
                        finally:
                            for sp in seg_files:
                                if sp != input_path:
                                    sp.unlink(missing_ok=True)
                            seg_path.unlink(missing_ok=True)
                            shutil.rmtree(subparts_dir, ignore_errors=True)

                    if job.local_input_path is None:
                        with contextlib.suppress(OSError):
                            input_path.unlink(missing_ok=True)
                    out_size = seg_out_total
                    output_path = input_path
                else:
                    job.stage = "Comprimiendo con FFmpeg"
                    output_path = job_dir / f"{stem}_compressed{ext}"
                    await updater.update(
                        format_progress_card(
                            title=f"⚙️ **Iniciando compresión ({job.options.summary_tag()})**",
                            filename=job.filename,
                            percent=0.0,
                            total_bytes=in_size,
                            speed_text="Preparando...",
                            resolution=res_lbl,
                            extra_line=f"**Hilos:** `{threads}`",
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )

                    async def _ff_prog(pct: float, speed_x: float, eta_sec: float, _frame: int) -> None:
                        spd_txt = f"{speed_x:.2f}x" if speed_x > 0 else "Calculando..."
                        await updater.update(
                            format_progress_card(
                                title=f"🎬 **Comprimiendo Video (`{job.options.summary_tag()}`)**",
                                filename=job.filename,
                                percent=pct,
                                total_bytes=in_size,
                                speed_text=spd_txt,
                                eta_sec=eta_sec,
                                resolution=res_lbl,
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                        )

                    try:
                        output_path = await compress_video(
                            input_path=input_path,
                            output_path=output_path,
                            info=info,
                            opts=job.options,
                            threads=threads,
                            cancel_event=job.cancel_event,
                            on_progress=_ff_prog,
                            on_pid=_on_pid,
                        )
                        action_label = f"Comprimido ({job.options.summary_tag()})"
                    except CompressionBloatedError as bloat:
                        output_path = input_path
                        action_label = (
                            f"Original conservado (Anti-Engorde: comprimido pesaba {human_size(bloat.output_bytes)})"
                        )

            if not incremental_done:
                assert output_path is not None and output_path.is_file()
                out_size = output_path.stat().st_size

                # 4) MINIATURA PERSONALIZADA, CARÁTULA O EXTRAÍDA
                custom_thumb_id = await self.db.get_custom_thumb(job.user_id)
                if custom_thumb_id:
                    with contextlib.suppress(Exception):
                        dl_thumb = await self.client.download_media(
                            custom_thumb_id, file_name=str(job_dir / "custom_thumb.jpg")
                        )
                        if dl_thumb:
                            thumb_path = Path(dl_thumb)
                if thumb_path is None and job.poster_url:
                    thumb_path = await _download_poster_thumb(job.poster_url, job_dir / "poster_thumb.jpg")
                if thumb_path is None and output_path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}:
                    thumb_path = await generate_thumbnail_frame(
                        output_path, job_dir / "auto_thumb.jpg", info.duration
                    )

                # 5) DIVISIÓN SI EXCEDE LÍMITE Y NO SE USA SUBIDA EXTERNA
                files_to_send = [output_path]
                user_wants_parts = getattr(job.options, "split_parts_mb", 0) != 0
                if out_size > max_tg and (uploader_pref == "split" or user_wants_parts):
                    files_to_send = await split_file_parts(
                        output_path, job_dir / "parts", info.duration, max_part_bytes=max_tg - 10 * 1024 * 1024
                    )

                # 6) ENTREGA FINAL
                elapsed = time.monotonic() - t_start
                caption = _build_delivery_caption(
                    job,
                    action_label=action_label,
                    res_lbl=res_lbl,
                    in_size=in_size,
                    out_size=out_size,
                    elapsed=elapsed,
                    output_path=output_path,
                )

                active_batch = self._batches.get(job.batch_id) if job.batch_id else None
                if active_batch is not None:
                    defer_cleanup = True
                    metrics = await monitor.stop()
                    # Liberar archivo de entrada crudo si ya fue comprimido/remuxeado en otro archivo
                    kept_paths = {p for p in files_to_send}
                    if thumb_path is not None:
                        kept_paths.add(thumb_path)
                    if input_path is not None and input_path not in kept_paths:
                        with contextlib.suppress(OSError):
                            input_path.unlink(missing_ok=True)
                    if output_path is not None and output_path not in kept_paths:
                        with contextlib.suppress(OSError):
                            output_path.unlink(missing_ok=True)

                    job.stage = "Listo en lote (esperando subida)"
                    active_batch.items[job.batch_index] = _PreparedBatchItem(
                        batch_index=job.batch_index,
                        job=job,
                        status="ready",
                        job_dir=job_dir,
                        files_to_send=list(files_to_send),
                        caption=caption,
                        thumb_path=thumb_path,
                        duration_sec=int(info.duration),
                        width=int(info.width),
                        height=int(info.height),
                        in_size=in_size,
                        out_size=out_size,
                        elapsed_prep_sec=elapsed,
                        resolution_tag=f"{info.width}x{info.height}" if info.width else job.options.resolution,
                        codec_tag=job.options.codec,
                        peak_ram_bytes=metrics.peak_ram_bytes,
                        avg_ram_bytes=metrics.avg_ram_bytes,
                        peak_cpu_pct=metrics.peak_cpu_pct,
                        avg_cpu_pct=metrics.avg_cpu_pct,
                        peak_disk_bytes=metrics.peak_disk_bytes,
                    )
                    done_cnt = sum(1 for it in active_batch.items.values() if it.status != "pending")
                    await updater.update(
                        f"📦 **Listo en lote (`{done_cnt}/{active_batch.total_count}`)**\n"
                        f"`{DIVIDER}`\n"
                        f"├ **Archivo:** `{safe_code(job.filename, 52)}`\n"
                        f"└ Esperando a que terminen los demás capítulos para subir en orden.",
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )
                    await self._update_batch_summary(active_batch, final=False)
                    if self._free_disk_bytes() < 256 * 1024 * 1024:
                        logger.warning(
                            "Espacio libre bajo durante lote %s; adelantando subida ordenada de capítulos listos.",
                            active_batch.batch_id,
                        )
                        await self._flush_ready_batch_items(active_batch.batch_id, only_contiguous=True)
                    if self._is_batch_prep_complete(active_batch):
                        await self._flush_ready_batch_items(active_batch.batch_id, only_contiguous=False)
                    return

                job.stage = "Entregando resultado"
                delivered_via_link = await self._deliver_raw_stream_parts(
                    job=job,
                    files_to_send=files_to_send,
                    caption=caption,
                    thumb_path=thumb_path,
                    duration_sec=int(info.duration),
                    width=int(info.width),
                    height=int(info.height),
                    updater=updater,
                )
            else:
                elapsed = time.monotonic() - t_start

            # 7) MÉTRICAS, HISTORIAL Y AUTO-LOG
            metrics = await monitor.stop()
            await self.db.record_job_completion(in_size, out_size, delivered_via_link=delivered_via_link)
            await self.db.record_job_metrics(
                job_id=job.job_id,
                filename=job.filename,
                codec=job.options.codec,
                resolution=f"{info.width}x{info.height}" if info.width else job.options.resolution,
                input_bytes=in_size,
                output_bytes=out_size,
                duration_sec=info.duration,
                elapsed_sec=elapsed,
                peak_ram_bytes=metrics.peak_ram_bytes,
                avg_ram_bytes=metrics.avg_ram_bytes,
                peak_cpu_pct=metrics.peak_cpu_pct,
                avg_cpu_pct=metrics.avg_cpu_pct,
                peak_disk_bytes=metrics.peak_disk_bytes,
            )
            if job.dedup_key:
                await self.db.record_processed_item(
                    item_key=job.dedup_key,
                    title=job.filename,
                    source_url=job.source_url,
                    file_size=out_size,
                    action_kind=job.action_kind,
                )

            with contextlib.suppress(Exception):
                await job.status_message.delete()

            if job.batch_id and job.batch_id in self._batches:
                await self._mark_batch_item_terminal(
                    job,
                    status="uploaded",
                    in_size=in_size,
                    out_size=out_size,
                )

        except JobCancelledError:
            await monitor.stop()
            await updater.update(
                f"🛑 **Trabajo `{job.job_id}` cancelado.**\n"
                f"`{DIVIDER}`\n"
                "Se liberaron todos los archivos temporales.",
                force=True,
            )
            if job.batch_id and job.batch_id in self._batches:
                with contextlib.suppress(Exception):
                    await self._mark_batch_item_terminal(
                        job,
                        status="cancelled",
                        error_summary="Cancelado por el usuario.",
                    )
        except Exception as exc:
            await monitor.stop()
            err_clean = _sanitize_summary_for_user(str(exc))
            err_category, is_transient = classify_download_error(exc)
            logger.error(
                "Error en trabajo %s [%s | pasajero=%s]: %s",
                job.job_id,
                err_category,
                is_transient,
                exc,
                exc_info=True,
            )
            await updater.update(
                f"❌ **Error en el trabajo `{job.job_id}`**\n"
                f"`{DIVIDER}`\n"
                f"├ **Etapa:** `{safe_code(job.stage, 48)}`\n"
                f"├ **Motivo:** `{err_category}` (`{'pasajero' if is_transient else 'definitivo'}`)\n"
                f"└ **Detalle:** `{err_clean}`",
                force=True,
            )
            if collector.has_issues:
                report_path = collector.save_report(
                    self.config.data_dir / "job_logs",
                    {"Archivo": job.filename, "Etapa": job.stage, "Motivo": err_category, "Error": err_clean},
                )
                alerts_on = await self.db.get_setting("error_alerts", "1")
                if alerts_on == "1" and self.config.owner_id:
                    auto_cap = f"🚨 **Auto-Log Trabajo `{job.job_id}`**\n• `{safe_code(err_clean, 200)}`"
                    try:
                        await self.client.send_document(
                            self.config.owner_id,
                            document=str(report_path),
                            caption=auto_cap,
                        )
                    except BadRequest:
                        with contextlib.suppress(Exception):
                            await self.client.send_document(
                                self.config.owner_id,
                                document=str(report_path),
                                caption=strip_markdown(auto_cap)[:200],
                                parse_mode=ParseMode.DISABLED,
                            )
                    except Exception:
                        pass
            if job.batch_id and job.batch_id in self._batches:
                with contextlib.suppress(Exception):
                    await self._mark_batch_item_terminal(
                        job,
                        status="failed",
                        error_category=err_category,
                        error_summary=err_clean,
                    )
        finally:
            if url_domain_key:
                self._domain_last_job_end[url_domain_key] = time.monotonic()
            stop_job_capture(job.job_id, ctx_token)
            if not defer_cleanup:
                shutil.rmtree(job_dir, ignore_errors=True)

    @staticmethod
    def _is_batch_prep_complete(batch: BatchState) -> bool:
        if len(batch.items) < batch.total_count:
            return False
        return all(it.status != "pending" for it in batch.items.values())

    async def _update_batch_summary(self, batch: BatchState, *, final: bool = False) -> None:
        if batch.summary_message is None:
            return
        ready_cnt = sum(1 for it in batch.items.values() if it.status == "ready")
        uploaded_cnt = sum(1 for it in batch.items.values() if it.status == "uploaded")
        failed_items = [it for it in sorted(batch.items.values(), key=lambda x: x.batch_index) if it.status == "failed"]
        cancelled_cnt = sum(1 for it in batch.items.values() if it.status == "cancelled")
        done_prep = ready_cnt + uploaded_cnt + len(failed_items) + cancelled_cnt

        if final:
            lines = [
                f"✅ **Lote Completado en Orden**",
                f"`{DIVIDER}`",
                f"├ **Serie:** `{safe_code(batch.title, 52, fallback='Serie')}`",
                f"├ **Subidos en orden:** `{uploaded_cnt}/{batch.total_count}`",
            ]
            if failed_items or cancelled_cnt:
                lines.append(f"├ **Fallidos/Cancelados:** `{len(failed_items)} fallidos · {cancelled_cnt} cancelados`")
                for fit in failed_items[:6]:
                    cat_tag = f"[{fit.error_category}] " if fit.error_category else ""
                    lines.append(
                        f"• `{safe_code(fit.job.filename, 34)}`: `{cat_tag}{safe_code(fit.error_summary, 70)}`"
                    )
            else:
                lines.append("└ Todos los capítulos se descargaron y subieron en orden.")
        elif batch.uploading_started:
            total_to_send = uploaded_cnt + ready_cnt
            lines = [
                f"📤 **Subiendo Lote en Orden (`{uploaded_cnt}/{max(1, total_to_send)}`)**",
                f"`{DIVIDER}`",
                f"├ **Serie:** `{safe_code(batch.title, 52, fallback='Serie')}`",
                f"└ **Preparados:** `{done_prep}/{batch.total_count}` · **Fallidos:** `{len(failed_items)}`",
            ]
        else:
            lines = [
                f"📦 **Lote en Preparación (`{done_prep}/{batch.total_count}`)**",
                f"`{DIVIDER}`",
                f"├ **Serie:** `{safe_code(batch.title, 52, fallback='Serie')}`",
                f"├ **Listos esperando subida:** `{ready_cnt}` · **Fallidos:** `{len(failed_items)}`",
                "└ Cuando terminen todas las descargas se subirán en orden.",
            ]
        with contextlib.suppress(Exception):
            await safe_edit_text(
                batch.summary_message,
                "\n".join(lines),
                disable_web_page_preview=True,
            )

    async def _mark_batch_item_terminal(
        self,
        job: CompressionJob,
        *,
        status: Literal["failed", "cancelled", "uploaded"],
        error_category: str = "",
        error_summary: str = "",
        in_size: int = 0,
        out_size: int = 0,
    ) -> None:
        batch = self._batches.get(job.batch_id)
        if batch is None:
            return
        batch.items[job.batch_index] = _PreparedBatchItem(
            batch_index=job.batch_index,
            job=job,
            status=status,
            in_size=in_size,
            out_size=out_size,
            error_category=error_category,
            error_summary=error_summary,
        )
        await self._update_batch_summary(batch, final=False)
        if self._is_batch_prep_complete(batch):
            await self._flush_ready_batch_items(batch.batch_id, only_contiguous=False)

    async def _flush_ready_batch_items(self, batch_id: str, *, only_contiguous: bool = False) -> None:
        batch = self._batches.get(batch_id)
        if batch is None:
            return
        async with batch.flush_lock:
            all_prep_done = self._is_batch_prep_complete(batch)
            if not all_prep_done and not only_contiguous:
                return
            batch.uploading_started = True
            for idx in range(batch.next_upload_idx, batch.total_count):
                item = batch.items.get(idx)
                if item is None or item.status == "pending":
                    if not all_prep_done:
                        break
                    batch.next_upload_idx = idx + 1
                    continue

                if item.status == "ready":
                    await self._update_batch_summary(batch, final=False)
                    item_job = item.job
                    try:
                        if item_job.cancel_event.is_set():
                            item.status = "cancelled"
                            item.error_summary = "Cancelado antes de subir."
                        else:
                            item_job.stage = "Subiendo capítulo del lote"
                            item_updater = ProgressUpdater(
                                item_job.status_message,
                                min_interval_sec=self.config.progress_interval_sec,
                            )
                            via_link = await self._deliver_raw_stream_parts(
                                job=item_job,
                                files_to_send=item.files_to_send,
                                caption=item.caption,
                                thumb_path=item.thumb_path,
                                duration_sec=item.duration_sec,
                                width=item.width,
                                height=item.height,
                                updater=item_updater,
                            )
                            await self.db.record_job_completion(
                                item.in_size,
                                item.out_size,
                                delivered_via_link=via_link,
                            )
                            await self.db.record_job_metrics(
                                job_id=item_job.job_id,
                                filename=item_job.filename,
                                codec=item.codec_tag or item_job.options.codec,
                                resolution=item.resolution_tag or item_job.options.resolution,
                                input_bytes=item.in_size,
                                output_bytes=item.out_size,
                                duration_sec=float(item.duration_sec),
                                elapsed_sec=item.elapsed_prep_sec,
                                peak_ram_bytes=item.peak_ram_bytes,
                                avg_ram_bytes=item.avg_ram_bytes,
                                peak_cpu_pct=item.peak_cpu_pct,
                                avg_cpu_pct=item.avg_cpu_pct,
                                peak_disk_bytes=item.peak_disk_bytes,
                            )
                            if item_job.dedup_key:
                                await self.db.record_processed_item(
                                    item_key=item_job.dedup_key,
                                    title=item_job.filename,
                                    source_url=item_job.source_url,
                                    file_size=item.out_size,
                                    action_kind=item_job.action_kind,
                                )
                            with contextlib.suppress(Exception):
                                if item_job.status_message is not None:
                                    await item_job.status_message.delete()
                            item.status = "uploaded"
                    except JobCancelledError:
                        item.status = "cancelled"
                        item.error_summary = "Subida cancelada."
                    except Exception as up_exc:
                        err_cat, _ = classify_download_error(up_exc)
                        item.status = "failed"
                        item.error_category = err_cat
                        item.error_summary = _sanitize_summary_for_user(str(up_exc))
                        logger.error(
                            "Error subiendo elemento %d del lote %s [%s]: %s",
                            idx,
                            batch_id,
                            err_cat,
                            up_exc,
                            exc_info=True,
                        )
                    finally:
                        if item.job_dir is not None:
                            shutil.rmtree(item.job_dir, ignore_errors=True)
                        item.files_to_send.clear()

                batch.next_upload_idx = idx + 1

            if batch.next_upload_idx >= batch.total_count:
                await self._update_batch_summary(batch, final=True)
                self._batches.pop(batch_id, None)
            else:
                await self._update_batch_summary(batch, final=False)
