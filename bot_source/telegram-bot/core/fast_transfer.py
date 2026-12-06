"""Pool paralelo de transferencias MTProto para acelerar descargas y subidas grandes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import mimetypes
import os
import secrets
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from hydrogram import Client
from hydrogram.enums import ParseMode
from hydrogram.errors import BadRequest, FloodWait
from hydrogram.file_id import FileId, FileType
from hydrogram.raw.functions.upload import GetFile, SaveBigFilePart, SaveFilePart
from hydrogram.raw.types import InputDocumentFileLocation, InputFile, InputFileBig
from hydrogram.session import Session

try:
    from hydrogram.raw.functions.messages import SendMedia
    from hydrogram.raw.types import (
        DocumentAttributeFilename,
        DocumentAttributeVideo,
        InputMediaUploadedDocument,
    )

    _HAS_RAW_SEND_MEDIA = True
except Exception:
    SendMedia = None  # type: ignore[assignment]
    DocumentAttributeFilename = None  # type: ignore[assignment]
    DocumentAttributeVideo = None  # type: ignore[assignment]
    InputMediaUploadedDocument = None  # type: ignore[assignment]
    _HAS_RAW_SEND_MEDIA = False

logger = logging.getLogger("hydrocompress.fast_transfer")

TransferProgressCb = Callable[[int, int], Awaitable[None]]

DOWNLOAD_PART_SIZE = 1024 * 1024        # 1 MiB por bloque GetFile
UPLOAD_PART_SIZE = 512 * 1024           # 512 KiB por bloque SaveBigFilePart
_BIG_FILE_THRESHOLD = 50 * 1024 * 1024  # Umbral SaveFilePart vs SaveBigFilePart (50 MiB)
_PROGRESS_MIN_INTERVAL_SEC = 0.5
_UPLOAD_PART_TIMEOUT_SEC = 25.0


class _SocketSlot:
    """Estado de salud y latencia por socket MTProto dentro del pool."""

    __slots__ = ("invoker", "is_primary", "in_flight", "ewma_rtt", "cooldown_until", "consecutive_errors", "dead")

    def __init__(self, invoker: Any, is_primary: bool = True) -> None:
        self.invoker = invoker
        self.is_primary = is_primary
        self.in_flight = 0
        self.ewma_rtt = 0.25
        self.cooldown_until = 0.0
        self.consecutive_errors = 0
        self.dead = False


def _is_session_alive(sess: Any) -> bool:
    if sess is None:
        return False
    if getattr(sess, "is_connected", True) is False:
        return False
    if getattr(sess, "is_started", True) is False:
        return False
    return True


def _format_mbps(byte_count: int, elapsed_sec: float) -> str:
    mbps = (max(0, byte_count) / (1024 * 1024)) / max(0.1, elapsed_sec)
    return f"{mbps:.2f} MB/s"


class FastTransferPool:
    """Gestiona sesiones auxiliares en el DC de medios para transferencias paralelas."""

    def __init__(self, client: Client, workers: int = 10, max_sockets: int | None = None) -> None:
        self.client = client
        self.workers = max(2, min(24, int(workers)))
        if max_sockets is not None:
            self.max_sockets = max(1, min(5, int(max_sockets)))
        else:
            self.max_sockets = min(5, max(2, self.workers // 2))
        self._media_sessions: dict[tuple[int, int], list[Session]] = {}
        self._extra_sessions: list[Session] = []
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        """Cierra las sesiones MTProto auxiliares creadas por el pool."""
        async with self._lock:
            for sess in self._extra_sessions:
                if hasattr(sess, "stop"):
                    with contextlib.suppress(Exception):
                        await sess.stop()
            self._extra_sessions.clear()
            self._media_sessions.clear()

    async def _retire_dead_sessions(self, dead_invokers: list[Any]) -> None:
        if not dead_invokers:
            return
        dead_ids = {id(s) for s in dead_invokers}
        async with self._lock:
            for key, sess_list in list(self._media_sessions.items()):
                filtered = [s for s in sess_list if id(s) not in dead_ids]
                if filtered:
                    self._media_sessions[key] = filtered
                else:
                    self._media_sessions.pop(key, None)
            kept_extra: list[Session] = []
            for sess in self._extra_sessions:
                if id(sess) in dead_ids:
                    if hasattr(sess, "stop"):
                        with contextlib.suppress(Exception):
                            await sess.stop()
                else:
                    kept_extra.append(sess)
            self._extra_sessions = kept_extra

    async def _acquire_sessions(self, dc_id: int, client: Client | None = None) -> list[Session]:
        target_client = client or self.client
        key = (id(target_client), int(dc_id))
        desired_sockets = self.max_sockets
        async with self._lock:
            existing = list(self._media_sessions.get(key) or [])
            live_existing = [s for s in existing if _is_session_alive(s)]
            dead_existing = [s for s in existing if not _is_session_alive(s)]
            if dead_existing:
                for ds in dead_existing:
                    if ds in self._extra_sessions:
                        self._extra_sessions.remove(ds)
                    if hasattr(ds, "stop"):
                        with contextlib.suppress(Exception):
                            await ds.stop()

            if len(live_existing) >= desired_sockets:
                self._media_sessions[key] = live_existing
                return live_existing

            sessions: list[Session] = list(live_existing)
            base_session: Any = live_existing[0] if live_existing else None
            if base_session is None:
                try:
                    if hasattr(target_client, "get_media_session"):
                        base_session = await target_client.get_media_session(dc_id)
                except Exception as exc:
                    logger.warning("No se pudo obtener media_session en DC %s: %s", dc_id, exc)
                    base_session = None
                if _is_session_alive(base_session):
                    sessions.append(base_session)

            if base_session is not None:
                # Abre múltiples sockets TCP MTProto independientes hacia el DC de medios
                # para multiplicar la velocidad frente a un único socket compartido.
                auth_key = getattr(base_session, "auth_key", None)
                if (
                    isinstance(auth_key, (bytes, bytearray))
                    and len(auth_key) > 0
                    and callable(getattr(Session, "start", None))
                    and callable(getattr(Session, "invoke", None))
                    and type(base_session) is Session
                ):
                    test_mode = getattr(base_session, "test_mode", None)
                    if test_mode is None and hasattr(target_client, "storage"):
                        with contextlib.suppress(Exception):
                            test_mode = await target_client.storage.test_mode()
                    test_mode_b = bool(test_mode)
                    missing = max(0, desired_sockets - len(sessions))
                    for _ in range(missing):
                        try:
                            extra_sess = Session(
                                target_client,
                                int(dc_id),
                                bytes(auth_key),
                                test_mode_b,
                                is_media=True,
                            )
                            await asyncio.wait_for(extra_sess.start(), timeout=15)
                            sessions.append(extra_sess)
                            self._extra_sessions.append(extra_sess)
                        except Exception as exc:
                            logger.warning("No se pudo abrir socket MTProto auxiliar en DC %s: %s", dc_id, exc)
                            break
            if sessions:
                self._media_sessions[key] = sessions
                if len(sessions) != len(existing):
                    logger.info(
                        "Pool MTProto en DC %s listo: %d/%d socket(s) dedicados.",
                        dc_id,
                        len(sessions),
                        desired_sockets,
                    )
            else:
                self._media_sessions.pop(key, None)
            return sessions

    async def download_media_fast(
        self,
        message: Any,
        dest_path: Path,
        cancel_event: asyncio.Event | None = None,
        on_progress: TransferProgressCb | None = None,
    ) -> Path:
        """Descarga un archivo de Telegram en paralelo (o respaldo nativo Hydrogram)."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        media = message.video or message.document or message.audio or message.animation
        if media is None or not getattr(media, "file_id", None):
            raise ValueError("El mensaje no contiene un archivo multimedia descargable.")

        total_size = int(getattr(media, "file_size", 0) or 0)
        file_id_obj = FileId.decode(media.file_id)

        if total_size <= 4 * 1024 * 1024 or file_id_obj.file_type not in {
            FileType.VIDEO,
            FileType.DOCUMENT,
            FileType.AUDIO,
            FileType.ANIMATION,
        }:
            return Path(
                await self.client.download_media(
                    message,
                    file_name=str(dest_path),
                    progress=_wrap_hydro_cb(on_progress, cancel_event),
                )
            )

        location = InputDocumentFileLocation(
            id=file_id_obj.media_id,
            access_hash=file_id_obj.access_hash,
            file_reference=file_id_obj.file_reference,
            thumb_size="",
        )

        dc_id = int(file_id_obj.dc_id)
        try:
            sessions = await self._acquire_sessions(dc_id, self.client)
            dl_slots: list[_SocketSlot] = [
                _SocketSlot(sess, is_primary=True) for sess in sessions if _is_session_alive(sess)
            ]
            if not dl_slots and getattr(self.client, "session", None):
                dl_slots = [_SocketSlot(self.client.session, is_primary=True)]
            if not dl_slots:
                raise RuntimeError("Sesión MTProto no disponible.")

            part_count = math.ceil(total_size / DOWNLOAD_PART_SIZE)
            sem = asyncio.Semaphore(self.workers)
            downloaded = 0
            last_prog_ts = 0.0
            prog_lock = asyncio.Lock()
            io_lock = threading.Lock()
            slot_lock = asyncio.Lock()
            rr_cursor = 0
            has_pwrite = hasattr(os, "pwrite")

            with dest_path.open("wb") as fp_init:
                fp_init.truncate(total_size)

            fp = dest_path.open("r+b")
            fd = fp.fileno()

            def _write_chunk(offset: int, payload: bytes) -> None:
                if has_pwrite:
                    os.pwrite(fd, payload, offset)
                else:
                    with io_lock:
                        fp.seek(offset)
                        fp.write(payload)

            def _pick_dl_slot(tried_ids: set[int]) -> _SocketSlot:
                nonlocal rr_cursor
                now = time.monotonic()
                candidates = [s for s in dl_slots if not s.dead] or list(dl_slots)
                fresh = [s for s in candidates if id(s) not in tried_ids]
                pool = fresh or candidates
                start_idx = rr_cursor % len(pool)
                rr_cursor += 1
                best_idx = 0
                best_key: tuple[int, int, float, int, int] | None = None
                for offset_i in range(len(pool)):
                    idx = (start_idx + offset_i) % len(pool)
                    slot = pool[idx]
                    in_cd = 1 if slot.cooldown_until > now else 0
                    rtt_tier = int(slot.ewma_rtt / 0.25)
                    key = (in_cd, slot.in_flight, rtt_tier, slot.consecutive_errors, offset_i)
                    if best_key is None or key < best_key:
                        best_key = key
                        best_idx = idx
                return pool[best_idx]

            async def _fetch_part(idx: int) -> None:
                nonlocal downloaded, last_prog_ts
                offset = idx * DOWNLOAD_PART_SIZE
                limit = min(DOWNLOAD_PART_SIZE, total_size - offset)
                if limit <= 0:
                    return
                async with sem:
                    if cancel_event and cancel_event.is_set():
                        raise asyncio.CancelledError()
                    tried_ids: set[int] = set()
                    for attempt in range(4):
                        async with slot_lock:
                            slot = _pick_dl_slot(tried_ids)
                            tried_ids.add(id(slot))
                            slot.in_flight += 1
                        req_t0 = time.monotonic()
                        try:
                            res = await asyncio.wait_for(
                                slot.invoker.invoke(
                                    GetFile(location=location, offset=offset, limit=limit),
                                    sleep_threshold=30,
                                ),
                                timeout=_UPLOAD_PART_TIMEOUT_SEC,
                            )
                            rtt = max(0.02, time.monotonic() - req_t0)
                            async with slot_lock:
                                slot.in_flight = max(0, slot.in_flight - 1)
                                slot.consecutive_errors = 0
                                slot.ewma_rtt = 0.35 * rtt + 0.65 * slot.ewma_rtt
                            data = bytes(getattr(res, "bytes", b""))
                            if has_pwrite:
                                _write_chunk(offset, data)
                            else:
                                await asyncio.to_thread(_write_chunk, offset, data)
                            async with prog_lock:
                                downloaded += len(data)
                                now = time.monotonic()
                                if on_progress and (
                                    (now - last_prog_ts) >= _PROGRESS_MIN_INTERVAL_SEC
                                    or downloaded >= total_size
                                ):
                                    last_prog_ts = now
                                    await on_progress(downloaded, total_size)
                            return
                        except FloodWait as fw:
                            wait_s = min(float(getattr(fw, "value", 5) or 5) + 1.0, 35.0)
                            async with slot_lock:
                                slot.in_flight = max(0, slot.in_flight - 1)
                                slot.cooldown_until = time.monotonic() + wait_s
                            await asyncio.sleep(min(wait_s, 8.0))
                        except asyncio.CancelledError:
                            async with slot_lock:
                                slot.in_flight = max(0, slot.in_flight - 1)
                            raise
                        except Exception:
                            async with slot_lock:
                                slot.in_flight = max(0, slot.in_flight - 1)
                                slot.consecutive_errors += 1
                                slot.cooldown_until = time.monotonic() + 1.5 * (attempt + 1)
                                if slot.consecutive_errors >= 4 and sum(1 for s in dl_slots if not s.dead) > 1:
                                    slot.dead = True
                            if attempt == 3:
                                raise
                            await asyncio.sleep(0.5 * (attempt + 1))

            try:
                await asyncio.gather(*(_fetch_part(i) for i in range(part_count)))
                return dest_path
            finally:
                dead_dl = [s.invoker for s in dl_slots if s.dead and s.invoker is not self.client]
                if dead_dl:
                    with contextlib.suppress(Exception):
                        await self._retire_dead_sessions(dead_dl)
                with contextlib.suppress(OSError):
                    fp.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Fallback a download_media estándar (%s): %s", type(exc).__name__, exc)
            return Path(
                await self.client.download_media(
                    message,
                    file_name=str(dest_path),
                    progress=_wrap_hydro_cb(on_progress, cancel_event),
                )
            )

    async def upload_file_fast(
        self,
        file_path: Path,
        cancel_event: asyncio.Event | None = None,
        on_progress: TransferProgressCb | None = None,
        client: Client | None = None,
    ) -> InputFileBig | InputFile:
        """Sube un archivo al servidor MTProto en partes paralelas de 512 KiB (Bot o Premium)."""
        active_client = client or self.client
        total_size = file_path.stat().st_size
        is_big = total_size > _BIG_FILE_THRESHOLD
        part_size = UPLOAD_PART_SIZE
        part_count = max(1, math.ceil(total_size / part_size))
        file_id = int.from_bytes(secrets.token_bytes(8), "big", signed=True)

        worker_count = 1 if part_count == 1 else max(2, min(24, int(self.workers), part_count))
        uploaded = 0
        last_prog_ts = 0.0
        last_reported_bytes = -1
        prog_task: asyncio.Task[None] | None = None
        io_lock = threading.Lock()
        has_pread = hasattr(os, "pread")

        # Sesiones dedicadas al DC de medios para no bloquear mensajes/progreso en la sesión principal
        media_sessions: list[Any] = []
        sess_dc = getattr(getattr(active_client, "session", None), "dc_id", None)
        if isinstance(sess_dc, int) and sess_dc > 0:
            media_sessions = await self._acquire_sessions(sess_dc, active_client)

        slots: list[_SocketSlot] = [
            _SocketSlot(sess, is_primary=True) for sess in media_sessions if _is_session_alive(sess)
        ]
        if not slots:
            slots = [_SocketSlot(active_client, is_primary=True)]
        elif active_client not in media_sessions:
            slots.append(_SocketSlot(active_client, is_primary=False))

        primary_count = sum(1 for s in slots if s.is_primary)
        max_window = worker_count if primary_count > 1 else min(worker_count, 4)
        min_window = min(max_window, max(2, primary_count))
        cur_window = max_window
        active_in_flight = 0
        clean_streak = 0
        flood_hits = 0
        retry_hits = 0
        window_cond = asyncio.Condition()
        rr_cursor = 0

        if total_size >= 4 * 1024 * 1024:
            logger.info(
                "Iniciando subida MTProto '%s' (%.1f MiB, %d partes) | %d socket(s) DC, ventana %d-%d",
                file_path.name[:48],
                total_size / (1024 * 1024),
                part_count,
                primary_count,
                min_window,
                max_window,
            )

        fp = file_path.open("rb")
        fd = fp.fileno()
        t_start = time.monotonic()

        def _read_chunk(offset: int) -> bytes:
            if has_pread:
                return os.pread(fd, part_size, offset)
            with io_lock:
                fp.seek(offset)
                return fp.read(part_size)

        def _schedule_progress(force: bool = False) -> None:
            nonlocal last_prog_ts, last_reported_bytes, prog_task
            if not on_progress:
                return
            now = time.monotonic()
            if not force and (now - last_prog_ts) < _PROGRESS_MIN_INTERVAL_SEC and uploaded < total_size:
                return
            if uploaded <= last_reported_bytes and not force:
                return
            if prog_task is not None and not prog_task.done():
                if not force:
                    return
            last_prog_ts = now
            last_reported_bytes = uploaded
            cur_up = min(uploaded, total_size)
            prog_task = asyncio.create_task(on_progress(cur_up, total_size))

        def _pick_slot(allow_fallback: bool, tried_ids: set[int]) -> _SocketSlot:
            nonlocal rr_cursor
            now = time.monotonic()
            candidates = [
                s for s in slots
                if (not s.dead or allow_fallback) and (s.is_primary or allow_fallback)
            ]
            if not candidates:
                candidates = list(slots)
            fresh = [s for s in candidates if id(s) not in tried_ids]
            pool = fresh or candidates
            # Prioriza sockets fuera de cooldown, libres (in_flight más bajo), menor latencia y reparto rotativo
            start_idx = rr_cursor % len(pool)
            rr_cursor += 1
            best_idx = 0
            best_key: tuple[int, int, float, int, int] | None = None
            for offset_i in range(len(pool)):
                idx = (start_idx + offset_i) % len(pool)
                slot = pool[idx]
                in_cooldown = 1 if slot.cooldown_until > now else 0
                rtt_tier = int(slot.ewma_rtt / 0.25)
                key = (
                    in_cooldown,
                    slot.in_flight,
                    rtt_tier,
                    slot.consecutive_errors,
                    offset_i,
                )
                if best_key is None or key < best_key:
                    best_key = key
                    best_idx = idx
            return pool[best_idx]

        async def _send_part(part_idx: int) -> None:
            nonlocal uploaded, cur_window, clean_streak, flood_hits, retry_hits, active_in_flight
            offset = part_idx * part_size
            if cancel_event and cancel_event.is_set():
                raise asyncio.CancelledError()
            chunk = os.pread(fd, part_size, offset) if has_pread else await asyncio.to_thread(_read_chunk, offset)
            if not chunk:
                return
            if is_big:
                req: Any = SaveBigFilePart(
                    file_id=file_id,
                    file_part=part_idx,
                    file_total_parts=part_count,
                    bytes=chunk,
                )
            else:
                req = SaveFilePart(
                    file_id=file_id,
                    file_part=part_idx,
                    bytes=chunk,
                )

            tried_ids: set[int] = set()
            for attempt in range(4):
                allow_fb = attempt >= 2
                async with window_cond:
                    while active_in_flight >= cur_window:
                        if cancel_event and cancel_event.is_set():
                            raise asyncio.CancelledError()
                        await window_cond.wait()
                    slot = _pick_slot(allow_fb, tried_ids)
                    tried_ids.add(id(slot))
                    slot.in_flight += 1
                    active_in_flight += 1

                req_t0 = time.monotonic()
                try:
                    await asyncio.wait_for(
                        slot.invoker.invoke(req, sleep_threshold=30),
                        timeout=_UPLOAD_PART_TIMEOUT_SEC,
                    )
                    rtt = max(0.02, time.monotonic() - req_t0)
                    async with window_cond:
                        slot.in_flight = max(0, slot.in_flight - 1)
                        active_in_flight = max(0, active_in_flight - 1)
                        slot.consecutive_errors = 0
                        slot.ewma_rtt = 0.35 * rtt + 0.65 * slot.ewma_rtt
                        if rtt < 4.5:
                            clean_streak += 1
                            if cur_window < max_window and clean_streak >= max(3, cur_window):
                                cur_window += 1
                                clean_streak = 0
                        else:
                            clean_streak = 0
                        window_cond.notify_all()
                    uploaded += len(chunk)
                    _schedule_progress()
                    return
                except FloodWait as fw:
                    wait_s = min(float(getattr(fw, "value", 5) or 5) + 1.0, 35.0)
                    async with window_cond:
                        slot.in_flight = max(0, slot.in_flight - 1)
                        active_in_flight = max(0, active_in_flight - 1)
                        slot.cooldown_until = time.monotonic() + wait_s
                        clean_streak = 0
                        cur_window = max(min_window, cur_window // 2)
                        flood_hits += 1
                        window_cond.notify_all()
                    logger.warning(
                        "FloodWait subiendo parte %d (intento %d/4, ventana->%d) [%s]: %s",
                        part_idx,
                        attempt + 1,
                        cur_window,
                        type(fw).__name__,
                        fw,
                    )
                    if attempt == 3:
                        raise
                    await asyncio.sleep(min(wait_s, 8.0))
                except asyncio.CancelledError:
                    async with window_cond:
                        slot.in_flight = max(0, slot.in_flight - 1)
                        active_in_flight = max(0, active_in_flight - 1)
                        window_cond.notify_all()
                    raise
                except Exception as exc:
                    is_last = attempt == 3
                    async with window_cond:
                        slot.in_flight = max(0, slot.in_flight - 1)
                        active_in_flight = max(0, active_in_flight - 1)
                        slot.consecutive_errors += 1
                        slot.cooldown_until = time.monotonic() + 2.0 * (attempt + 1)
                        if slot.is_primary and slot.consecutive_errors >= 4 and sum(1 for s in slots if s.is_primary and not s.dead) > 1:
                            slot.dead = True
                        clean_streak = 0
                        if slot.consecutive_errors >= 2:
                            cur_window = max(min_window, cur_window - 1)
                        retry_hits += 1
                        window_cond.notify_all()
                    logger.warning(
                        "Error subiendo parte %d (intento %d/4, ventana->%d) [%s]: %s",
                        part_idx,
                        attempt + 1,
                        cur_window,
                        type(exc).__name__,
                        exc,
                    )
                    if is_last:
                        raise
                    await asyncio.sleep(0.5 * (attempt + 1))

        next_part = 0

        async def _worker_loop() -> None:
            nonlocal next_part
            while True:
                if cancel_event and cancel_event.is_set():
                    raise asyncio.CancelledError()
                if next_part >= part_count:
                    return
                idx = next_part
                next_part += 1
                await _send_part(idx)

        try:
            await asyncio.gather(*(_worker_loop() for _ in range(worker_count)))
            if prog_task is not None and not prog_task.done():
                with contextlib.suppress(Exception):
                    await prog_task
            if on_progress and last_reported_bytes < total_size:
                with contextlib.suppress(Exception):
                    await on_progress(total_size, total_size)
            if total_size >= 4 * 1024 * 1024:
                elapsed = time.monotonic() - t_start
                logger.info(
                    "Subida MTProto completada '%s' en %.1fs (%s) | reintentos=%d, flood=%d",
                    file_path.name[:48],
                    elapsed,
                    _format_mbps(total_size, elapsed),
                    retry_hits,
                    flood_hits,
                )
            if is_big:
                return InputFileBig(id=file_id, parts=part_count, name=file_path.name)
            return InputFile(id=file_id, parts=part_count, name=file_path.name, md5_checksum="")
        except asyncio.CancelledError:
            if prog_task is not None and not prog_task.done():
                prog_task.cancel()
            raise
        except Exception as exc:
            logger.warning(
                "Pool paralelo falló [%s]: %s; usando subida estándar.",
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            if prog_task is not None and not prog_task.done():
                prog_task.cancel()
            if hasattr(active_client, "save_file"):
                return await active_client.save_file(
                    str(file_path),
                    progress=_wrap_hydro_cb(on_progress, cancel_event),
                )
            raise
        finally:
            dead_extras = [
                s.invoker for s in slots
                if s.dead and s.is_primary and s.invoker is not active_client
            ]
            if dead_extras:
                with contextlib.suppress(Exception):
                    await self._retire_dead_sessions(dead_extras)
            with contextlib.suppress(OSError):
                fp.close()

    async def send_media_fast(
        self,
        *,
        send_client: Client,
        chat_id: int,
        file_path: Path,
        caption: str = "",
        parse_mode: Any = None,
        as_document: bool = False,
        duration_sec: int = 0,
        width: int = 0,
        height: int = 0,
        thumb_path: Path | None = None,
        cancel_event: asyncio.Event | None = None,
        on_progress: TransferProgressCb | None = None,
    ) -> Any:
        """Sube archivo + miniatura en paralelo y los entrega mediante messages.SendMedia."""
        if (
            not _HAS_RAW_SEND_MEDIA
            or SendMedia is None
            or InputMediaUploadedDocument is None
            or DocumentAttributeFilename is None
            or DocumentAttributeVideo is None
            or not hasattr(send_client, "resolve_peer")
            or not hasattr(send_client, "invoke")
        ):
            raise NotImplementedError("El cliente actual no expone SendMedia MTProto completo.")

        try:
            peer = await send_client.resolve_peer(chat_id)
        except (KeyError, ValueError, BadRequest):
            if hasattr(send_client, "get_chat"):
                await send_client.get_chat(chat_id)
                peer = await send_client.resolve_peer(chat_id)
            else:
                raise

        uploaded_file = await self.upload_file_fast(
            file_path,
            cancel_event=cancel_event,
            on_progress=on_progress,
            client=send_client,
        )
        uploaded_thumb = None
        if thumb_path is not None and thumb_path.is_file():
            with contextlib.suppress(Exception):
                uploaded_thumb = await self.upload_file_fast(
                    thumb_path,
                    cancel_event=cancel_event,
                    client=send_client,
                )

        msg_text = caption or ""
        entities: list[Any] = []
        if msg_text and parse_mode != ParseMode.DISABLED and hasattr(send_client, "parser"):
            parsed = await send_client.parser.parse(msg_text, parse_mode)
            msg_text = str(parsed.get("message") or msg_text)
            entities = list(parsed.get("entities") or [])

        attributes: list[Any] = [DocumentAttributeFilename(file_name=file_path.name)]
        if not as_document:
            attributes.append(
                DocumentAttributeVideo(
                    duration=max(0, int(duration_sec)),
                    w=max(0, int(width)),
                    h=max(0, int(height)),
                    supports_streaming=True,
                )
            )

        guessed_mime, _ = mimetypes.guess_type(file_path.name)
        mime_type = guessed_mime or ("application/octet-stream" if as_document else "video/mp4")

        media_kw: dict[str, Any] = {
            "file": uploaded_file,
            "mime_type": mime_type,
            "attributes": attributes,
        }
        if uploaded_thumb is not None:
            media_kw["thumb"] = uploaded_thumb
        media = InputMediaUploadedDocument(**media_kw)

        return await send_client.invoke(
            SendMedia(
                peer=peer,
                media=media,
                message=msg_text,
                entities=entities,
                random_id=secrets.randbits(63),
            ),
            sleep_threshold=30,
        )


def _wrap_hydro_cb(
    cb: TransferProgressCb | None,
    cancel_event: asyncio.Event | None,
):
    loop = asyncio.get_running_loop()

    async def _progress(current: int, total: int) -> None:
        if cancel_event and cancel_event.is_set():
            raise asyncio.CancelledError()
        if cb:
            await cb(int(current), int(total))

    def _sync_bridge(current: int, total: int) -> None:
        if cancel_event and cancel_event.is_set():
            raise asyncio.CancelledError()
        if cb:
            asyncio.run_coroutine_threadsafe(_progress(current, total), loop)

    return _sync_bridge
