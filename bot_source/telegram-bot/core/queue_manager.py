"""Gestor de cola FIFO, workers concurrentes, métricas de recursos y entrega >2GB/4GB."""

from __future__ import annotations

import asyncio
import contextlib
import logging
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
from core.database import Database
from core.fast_transfer import FastTransferPool
from core.ffmpeg_engine import (
    CompressionBloatedError,
    CompressionOptions,
    JobCancelledError,
    compress_video,
)
from core.job_log_capture import start_job_capture, stop_job_capture
from core.media_probe import probe_media
from core.media_tools import (
    extract_audio_track,
    generate_thumbnail_frame,
    remux_container,
    split_video_parts,
)
from core.resource_monitor import JobResourceMonitor
from core.torrent_downloader import download_torrent_or_magnet, is_magnet_link
from core.ui_helpers import (
    DIVIDER,
    ProgressUpdater,
    build_job_cancel_keyboard,
    build_live_recording_keyboard,
    human_duration,
    human_size,
    render_progress_bar,
    safe_code,
    safe_send_message,
    strip_markdown,
)
from core.uploader import (
    DirectLinkStore,
    download_from_url,
    record_livestream,
    upload_to_buzzheavier,
    upload_to_gofile,
)
from core.user_session import UserSessionManager

logger = logging.getLogger("hydrocompress.queue")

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
        self.fast_pool = FastTransferPool(client, workers=config.fast_transfer_workers)

        self.bot_start_time = time.time()
        self.concurrency_limit = max(1, min(2, config.max_concurrent_jobs))
        self._queue: asyncio.Queue[CompressionJob] = asyncio.Queue()
        self._pending: dict[str, CompressionJob] = {}
        self._active: dict[str, CompressionJob] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._maint_task: asyncio.Task[None] = None  # type: ignore[assignment]
        self._running = False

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
        db_jobs = int(await self.db.get_setting("max_concurrent_jobs", str(self.config.max_concurrent_jobs)))
        self.concurrency_limit = max(1, min(2, db_jobs))
        self._running = True
        self._workers = [
            asyncio.create_task(self._worker_loop(idx))
            for idx in range(self.concurrency_limit)
        ]
        self._maint_task = asyncio.create_task(self._maintenance_loop())
        logger.debug("QueueManager iniciado con %d worker(s).", len(self._workers))

    async def stop(self) -> None:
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
        self._pending[job.job_id] = job
        await self._queue.put(job)
        return len(self._pending) + len(self._active)

    def cancel_job(self, job_id: str) -> bool:
        job = self._active.get(job_id) or self._pending.get(job_id)
        if job is None:
            return False
        job.cancel_event.set()
        return True

    def stop_dvr_job(self, job_id: str) -> bool:
        job = self._active.get(job_id)
        if job is None:
            return False
        job.stop_dvr_event.set()
        return True

    async def cancel_all(self) -> int:
        count = 0
        for job in list(self._active.values()) + list(self._pending.values()):
            job.cancel_event.set()
            count += 1
        return count

    async def cancel_user_jobs(self, user_id: int) -> int:
        count = 0
        for job in list(self._active.values()) + list(self._pending.values()):
            if job.user_id == user_id:
                job.cancel_event.set()
                count += 1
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
                self._queue.task_done()
                continue

            self._active[job.job_id] = job
            try:
                await self._execute_job(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Fallo crítico en worker #%d (job %s): %s", worker_idx, job.job_id, exc, exc_info=True)
            finally:
                self._active.pop(job.job_id, None)
                self._queue.task_done()

    def _free_disk_bytes(self) -> int:
        usage = shutil.disk_usage(self.config.work_dir)
        reserve = int(self.config.disk_reserve_gb * (1024**3))
        return max(0, int(usage.free) - reserve)

    async def _resolve_destination_chat(self, job: CompressionJob) -> tuple[int, str]:
        out_cid, out_title = await self.db.get_output_channel(job.user_id)
        if out_cid:
            return out_cid, out_title or str(out_cid)
        return job.chat_id, ""

    async def _send_text_safe(self, chat_id: int, text: str) -> None:
        with contextlib.suppress(Exception):
            await safe_send_message(self.client, chat_id, text, disable_web_page_preview=True)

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

        for idx, part_path in enumerate(files_to_send, start=1):
            if job.cancel_event.is_set():
                raise JobCancelledError("Entrega cancelada por el usuario.")

            part_size = part_path.stat().st_size
            part_caption = caption if len(files_to_send) == 1 else f"{caption}\n📦 Parte `{idx}/{len(files_to_send)}`"

            if part_size <= max_tg_bytes:
                send_client = (
                    self.user_session.client
                    if (part_size > TELEGRAM_MAX_UPLOAD_BYTES and self.user_session.is_connected and self.user_session.client)
                    else self.client
                )
                target = "telegram"
                target_label = "GoFile" if target == "gofile" else "Telegram"
                await updater.update(
                    f"📤 **Subiendo a {target_label}...**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Archivo:** `{safe_code(part_path.name, 44)}`\n"
                    f"└ **Tamaño:** `{human_size(part_size)}`",
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    force=True,
                )

                async def _tg_prog(current: int, total: int) -> None:
                    if job.cancel_event.is_set():
                        raise JobCancelledError("Subida cancelada.")
                    pct = (current / total * 100.0) if total > 0 else 0.0
                    await updater.update(
                        f"📤 **Subiendo a {target_label}...**\n"
                        f"`{DIVIDER}`\n"
                        f"├ `{render_progress_bar(pct)}` `{pct:.1f}%`\n"
                        f"└ `{human_size(current)} / {human_size(total)}`",
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                    )

                use_plain_caption = False
                for attempt in range(3):
                    cap_to_send = strip_markdown(part_caption)[:1024] if use_plain_caption else part_caption[:1024]
                    extra_kw = {"parse_mode": ParseMode.DISABLED} if use_plain_caption else {}
                    try:
                        if job.options.send_as_document or part_path.suffix.lower() not in {".mp4", ".mkv", ".webm", ".mov"}:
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
                        if not use_plain_caption and (
                            "ENTITY" in err_up or "PARSE" in err_up or "TOO_LONG" in err_up
                        ):
                            use_plain_caption = True
                            continue
                        if attempt == 2:
                            raise
                        await asyncio.sleep(2.0)
                    except Exception:
                        if attempt == 2:
                            raise
                        await asyncio.sleep(2.0)
            else:
                delivered_via_link = True
                await updater.update(
                    f"☁️ **Subiendo archivo >2GB vía `{uploader_pref}`...**\n"
                    f"`{DIVIDER}`\n"
                    f"└ `{safe_code(part_path.name, 44)}` (`{human_size(part_size)}`)",
                    force=True,
                )
                if uploader_pref == "direct_http" and self.direct_store.enabled:
                    link = self.direct_store.register_file(part_path)
                elif uploader_pref == "buzzheavier":
                    link = await upload_to_buzzheavier(part_path)
                else:
                    link = await upload_to_gofile(part_path, token=self.config.gofile_token)

                await safe_send_message(
                    self.client,
                    dest_chat_id,
                    f"🔗 **Enlace de Descarga ({safe_code(uploader_pref, 24)})**\n"
                    f"`{DIVIDER}`\n"
                    f"{part_caption}\n\n"
                    f"🌐 **URL:** {link}",
                    disable_web_page_preview=True,
                )

        if dest_chat_id != job.chat_id:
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

        try:
            # 1) ADQUISICIÓN DEL ARCHIVO FUENTE
            if job.local_input_path is not None and job.local_input_path.is_file():
                input_path = job.local_input_path
                job.stage = "Preparando archivo local"
            elif job.source_message is not None:
                job.stage = "Descargando de Telegram"
                await updater.update(
                    f"📥 **Descargando archivo desde Telegram...**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Archivo:** `{safe_code(job.filename, 44)}`\n"
                    f"└ **Trabajo:** `{job.job_id}`",
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    force=True,
                )
                dl_dest = job_dir / job.filename

                async def _dl_cb(done: int, total: int) -> None:
                    pct = (done / total * 100.0) if total > 0 else 0.0
                    await updater.update(
                        f"📥 **Descargando de Telegram...**\n"
                        f"`{DIVIDER}`\n"
                        f"├ `{render_progress_bar(pct)}` `{pct:.1f}%`\n"
                        f"└ `{human_size(done)} / {human_size(total)}`",
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                    )

                input_path = await self.fast_pool.download_media_fast(
                    job.source_message,
                    dl_dest,
                    cancel_event=job.cancel_event,
                    on_progress=_dl_cb,
                )
            elif job.source_url:
                if job.try_dvr:
                    job.stage = "Grabando Directo (DVR)"
                    await updater.update(
                        f"🔴 **Grabando Transmisión en Vivo (DVR)...**\n"
                        f"`{DIVIDER}`\n"
                        f"├ **Archivo:** `{safe_code(job.filename, 44)}`\n"
                        f"└ **Trabajo:** `{job.job_id}`",
                        reply_markup=build_live_recording_keyboard(job.job_id),
                        force=True,
                    )

                    async def _dvr_prog(done: int, _tot: int, spd: float) -> None:
                        await updater.update(
                            f"🔴 **Grabando Directo (DVR)...**\n"
                            f"`{DIVIDER}`\n"
                            f"├ **Capturado:** `{human_size(done)}`\n"
                            f"└ **Tasa:** `{human_size(spd)}/s` · Trabajo `{job.job_id}`",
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
                    await updater.update(
                        f"🧲 **Conectando a red BitTorrent...**\n"
                        f"`{DIVIDER}`\n"
                        f"└ **Trabajo:** `{job.job_id}`",
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )

                    async def _tor_prog(done: int, total: int, rate: float, peers: int, seeds: int) -> None:
                        pct = (done / total * 100.0) if total > 0 else 0.0
                        await updater.update(
                            f"🧲 **Descargando Torrent...**\n"
                            f"`{DIVIDER}`\n"
                            f"├ `{render_progress_bar(pct)}` `{pct:.1f}%`\n"
                            f"├ `{human_size(done)} / {human_size(total)}` · `{human_size(rate)}/s`\n"
                            f"└ **Seeds:** `{seeds}` · **Peers:** `{peers}`",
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
                    await updater.update(
                        f"🌐 **Descargando desde URL...**\n"
                        f"`{DIVIDER}`\n"
                        f"├ **Archivo:** `{safe_code(job.filename, 44)}`\n"
                        f"└ **Trabajo:** `{job.job_id}`",
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )

                    async def _url_prog(done: int, total: int, spd: float) -> None:
                        pct = (done / total * 100.0) if total > 0 else 0.0
                        spd_txt = f" · `{human_size(spd)}/s`" if spd > 0 else ""
                        tot_txt = f" / {human_size(total)}" if total > 0 else ""
                        await updater.update(
                            f"🌐 **Descargando URL...**\n"
                            f"`{DIVIDER}`\n"
                            f"├ `{render_progress_bar(pct)}` `{pct:.1f}%`{spd_txt}\n"
                            f"└ `{human_size(done)}{tot_txt}`",
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                        )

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
                    )
                    if job.preserve_filename and job.filename:
                        real_ext = input_path.suffix.lower()
                        if real_ext not in {".mp4", ".mkv", ".webm", ".mov"}:
                            real_ext = ".mp4"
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

            # 2) ANÁLISIS FFPROBE
            info = await probe_media(input_path)
            if info.file_size <= 0:
                info.file_size = in_size

            # 3) PROCESAMIENTO SEGÚN ACTION_KIND
            stem = Path(job.filename).stem or input_path.stem or "video"
            if job.action_kind in {"leech", "record_live_raw"}:
                output_path = input_path
                action_label = "Leech (Sin recodificar)"
            elif job.action_kind in {"remux_mp4", "remux_mkv"}:
                job.stage = "Remux sin recodificar"
                ext = ".mkv" if job.action_kind == "remux_mkv" else ".mp4"
                output_path = job_dir / f"{stem}_remux{ext}"
                await updater.update(
                    f"⚡ **Remux instantáneo (`-c copy`)...**\n`{DIVIDER}`\n└ `{safe_code(output_path.name, 44)}`",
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
                job.stage = "Comprimiendo con FFmpeg"
                threads = self.threads_per_job()
                ext = f".{job.options.container}"
                output_path = job_dir / f"{stem}_compressed{ext}"
                await updater.update(
                    f"⚙️ **Iniciando compresión ({job.options.summary_tag()})...**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Original:** `{human_size(in_size)}` · **Hilos:** `{threads}`\n"
                    f"└ **Trabajo:** `{job.job_id}`",
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    force=True,
                )

                async def _ff_prog(pct: float, speed_x: float, eta_sec: float, _frame: int) -> None:
                    eta_txt = human_duration(eta_sec) if eta_sec > 0 else "Calculando..."
                    spd_txt = f"{speed_x:.2f}x" if speed_x > 0 else "..."
                    await updater.update(
                        f"🎬 **Comprimiendo Video (`{job.options.summary_tag()}`)**\n"
                        f"`{DIVIDER}`\n"
                        f"├ `{render_progress_bar(pct)}` `{pct:.1f}%`\n"
                        f"├ **Velocidad:** `{spd_txt}` · **ETA:** `{eta_txt}`\n"
                        f"└ **Trabajo:** `{job.job_id}`",
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                    )

                def _on_pid(pid: int | None) -> None:
                    job.ffmpeg_pid = pid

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

            assert output_path is not None and output_path.is_file()
            out_size = output_path.stat().st_size

            # 4) MINIATURA PERSONALIZADA O EXTRAÍDA
            custom_thumb_id = await self.db.get_custom_thumb(job.user_id)
            if custom_thumb_id:
                with contextlib.suppress(Exception):
                    dl_thumb = await self.client.download_media(
                        custom_thumb_id, file_name=str(job_dir / "custom_thumb.jpg")
                    )
                    if dl_thumb:
                        thumb_path = Path(dl_thumb)
            if thumb_path is None and output_path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}:
                thumb_path = await generate_thumbnail_frame(
                    output_path, job_dir / "auto_thumb.jpg", info.duration
                )

            # 5) DIVISIÓN SI EXCEDE LÍMITE Y NO SE USA SUBIDA EXTERNA
            max_tg = (
                TELEGRAM_PREMIUM_MAX_UPLOAD_BYTES
                if (self.user_session.is_connected and self.user_session.is_premium)
                else TELEGRAM_MAX_UPLOAD_BYTES
            )
            files_to_send = [output_path]
            uploader_pref = await self.db.get_setting("large_file_uploader", self.config.large_file_uploader)
            if out_size > max_tg and uploader_pref == "split":
                files_to_send = await split_video_parts(
                    output_path, job_dir / "parts", info.duration, max_part_bytes=max_tg - 10 * 1024 * 1024
                )

            # 6) ENTREGA FINAL
            elapsed = time.monotonic() - t_start
            saved_pct = ((in_size - out_size) / in_size * 100.0) if in_size > 0 and out_size <= in_size else 0.0
            caption = (
                f"✅ **{safe_code(job.filename, 64)}**\n"
                f"• **Acción:** `{safe_code(action_label, 80)}`\n"
                f"• **Peso:** `{human_size(in_size)}` → `{human_size(out_size)}` "
                f"(`-{saved_pct:.1f}%`)\n"
                f"• **Tiempo total:** `{human_duration(elapsed)}`"
            )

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

        except JobCancelledError:
            await monitor.stop()
            await updater.update(
                f"🛑 **Trabajo `{job.job_id}` cancelado.**\n"
                f"`{DIVIDER}`\n"
                "Se liberaron todos los archivos temporales.",
                force=True,
            )
        except Exception as exc:
            await monitor.stop()
            err_clean = _sanitize_summary_for_user(str(exc))
            logger.error("Error en trabajo %s: %s", job.job_id, exc, exc_info=True)
            await updater.update(
                f"❌ **Error en el trabajo `{job.job_id}`**\n"
                f"`{DIVIDER}`\n"
                f"├ **Etapa:** `{safe_code(job.stage, 48)}`\n"
                f"└ **Detalle:** `{err_clean}`",
                force=True,
            )
            if collector.has_issues:
                report_path = collector.save_report(
                    self.config.data_dir / "job_logs",
                    {"Archivo": job.filename, "Etapa": job.stage, "Error": err_clean},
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
        finally:
            stop_job_capture(job.job_id, ctx_token)
            shutil.rmtree(job_dir, ignore_errors=True)
