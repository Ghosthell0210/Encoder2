"""Pool paralelo de transferencias MTProto para acelerar descargas y subidas grandes."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from hydrogram import Client
from hydrogram.errors import FloodWait
from hydrogram.file_id import FileId, FileType
from hydrogram.raw.functions.upload import GetFile, SaveBigFilePart, SaveFilePart
from hydrogram.raw.types import InputDocumentFileLocation, InputFileBig, InputFile
from hydrogram.session import Session

logger = logging.getLogger("hydrocompress.fast_transfer")

TransferProgressCb = Callable[[int, int], Awaitable[None]]

DOWNLOAD_PART_SIZE = 1024 * 1024        # 1 MiB por bloque GetFile
UPLOAD_PART_SIZE = 512 * 1024           # 512 KiB por bloque SaveBigFilePart


class FastTransferPool:
    """Gestiona sesiones auxiliares en el DC de medios para transferencias paralelas."""

    def __init__(self, client: Client, workers: int = 6) -> None:
        self.client = client
        self.workers = max(2, min(10, int(workers)))
        self._media_sessions: dict[int, list[Session]] = {}
        self._lock = asyncio.Lock()

    async def _acquire_sessions(self, dc_id: int) -> list[Session]:
        async with self._lock:
            existing = self._media_sessions.get(dc_id)
            if existing:
                return existing

            sessions: list[Session] = []
            try:
                base_session = await self.client.get_media_session(dc_id) if hasattr(self.client, "get_media_session") else None
            except Exception:
                base_session = None

            if base_session is not None:
                sessions.append(base_session)
            self._media_sessions[dc_id] = sessions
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

        if total_size <= 16 * 1024 * 1024 or file_id_obj.file_type not in {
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
            sessions = await self._acquire_sessions(dc_id)
            session = sessions[0] if sessions else self.client.session
            if session is None:
                raise RuntimeError("Sesión MTProto no disponible.")

            part_count = math.ceil(total_size / DOWNLOAD_PART_SIZE)
            sem = asyncio.Semaphore(self.workers)
            downloaded = 0
            prog_lock = asyncio.Lock()

            with dest_path.open("wb") as fp:
                fp.truncate(total_size)

            async def _fetch_part(idx: int) -> None:
                nonlocal downloaded
                offset = idx * DOWNLOAD_PART_SIZE
                limit = min(DOWNLOAD_PART_SIZE, total_size - offset)
                if limit <= 0:
                    return
                async with sem:
                    if cancel_event and cancel_event.is_set():
                        raise asyncio.CancelledError()
                    for attempt in range(4):
                        try:
                            res = await session.invoke(
                                GetFile(location=location, offset=offset, limit=limit),
                                sleep_threshold=30,
                            )
                            data = bytes(getattr(res, "bytes", b""))
                            with dest_path.open("r+b") as fp:
                                fp.seek(offset)
                                fp.write(data)
                            async with prog_lock:
                                downloaded += len(data)
                                if on_progress:
                                    await on_progress(downloaded, total_size)
                            return
                        except FloodWait as fw:
                            await asyncio.sleep(min(float(fw.value) + 1.0, 35.0))
                        except Exception:
                            if attempt == 3:
                                raise
                            await asyncio.sleep(0.8 * (attempt + 1))

            await asyncio.gather(*(_fetch_part(i) for i in range(part_count)))
            return dest_path
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Fallback a download_media estándar (%s)", exc)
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
    ) -> InputFileBig | InputFile:
        """Sube un archivo al servidor MTProto en partes paralelas de 512 KiB."""
        total_size = file_path.stat().st_size
        is_big = total_size > 50 * 1024 * 1024
        part_size = UPLOAD_PART_SIZE
        part_count = max(1, math.ceil(total_size / part_size))
        file_id = int.from_bytes(secrets.token_bytes(8), "big", signed=True)

        self.workers = max(2, int(self.workers))
        sem = asyncio.Semaphore(self.workers)
        uploaded = 0
        prog_lock = asyncio.Lock()

        async def _send_part(part_idx: int) -> None:
            nonlocal uploaded
            offset = part_idx * part_size
            async with sem:
                if cancel_event and cancel_event.is_set():
                    raise asyncio.CancelledError()
                with file_path.open("rb") as fp:
                    fp.seek(offset)
                    chunk = fp.read(part_size)
                if not chunk:
                    return
                for attempt in range(4):
                    try:
                        if is_big:
                            req = SaveBigFilePart(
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
                        await asyncio.wait_for(self.client.invoke(req, sleep_threshold=30), timeout=60)
                        async with prog_lock:
                            uploaded += len(chunk)
                            if on_progress:
                                await on_progress(uploaded, total_size)
                        return
                    except FloodWait as fw:
                        logger.warning(
                            "FloodWait subiendo parte %d (intento %d/4) [%s]: %s",
                            part_idx, attempt + 1, type(fw).__name__, fw,
                        )
                        await asyncio.sleep(min(float(fw.value) + 1.0, 35.0))
                    except Exception as exc:
                        logger.warning(
                            "Error subiendo parte %d (intento %d/4) [%s]: %s",
                            part_idx, attempt + 1, type(exc).__name__, exc,
                        )
                        if attempt == 3:
                            raise
                        await asyncio.sleep(0.8 * (attempt + 1))

        try:
            await asyncio.gather(*(_send_part(i) for i in range(part_count)))
            if is_big:
                return InputFileBig(id=file_id, parts=part_count, name=file_path.name)
            return InputFile(id=file_id, parts=part_count, name=file_path.name, md5_checksum="")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Pool paralelo falló [%s]: %s; usando subida estándar.",
                type(exc).__name__, exc,
                exc_info=True,
            )
            self.workers = max(2, int(self.workers))
            if hasattr(self.client, "save_file"):
                return await self.client.save_file(
                    str(file_path),
                    progress=_wrap_hydro_cb(on_progress, cancel_event),
                )
            raise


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
