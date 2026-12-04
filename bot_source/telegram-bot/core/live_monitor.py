"""Monitor en segundo plano de canales en vivo y series/animes en emisión (/canales, /seguir)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from pathlib import Path
from typing import Any

from hydrogram import Client

from config import BotConfig
from core.animeyt import (
    build_animeyt_series_catalog,
    fetch_animeyt_post,
    is_animeyt_url,
)
from core.compucalitv import is_compucalitv_series_url, is_compucalitv_url
from core.database import Database, WatchedChannelRecord, make_canonical_item_key
from core.ffmpeg_engine import CompressionOptions
from core.queue_manager import ActionKind, CompressionJob, QueueManager
from core.series_extractor import (
    SeriesCatalog,
    SeriesEpisode,
    extract_series_catalog,
    is_likely_series_url,
)
from core.ui_helpers import (
    DIVIDER,
    build_job_cancel_keyboard,
    build_live_recording_keyboard,
    safe_code,
    safe_send_message,
)
from core.uploader import probe_channel_live_status

logger = logging.getLogger(__name__)


def is_series_watch_url(url: str) -> bool:
    """Detecta si una URL seguida corresponde a una serie o anime (no a un canal en vivo)."""
    clean = (url or "").strip()
    if not clean:
        return False
    return bool(
        is_animeyt_url(clean)
        or is_compucalitv_series_url(clean)
        or is_likely_series_url(clean)
    )


class LiveChannelMonitor:
    """Sondea canales en vivo y series en emisión periódicamente sin intervención."""

    def __init__(
        self,
        client: Client,
        config: BotConfig,
        db: Database,
        queue_mgr: QueueManager,
    ) -> None:
        self.client = client
        self.config = config
        self.db = db
        self.queue_mgr = queue_mgr
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._check_lock = asyncio.Lock()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._poll_loop())
        logger.debug(
            "Monitor de canales y series iniciado (intervalo=%ss).",
            self.config.live_monitor_interval_sec,
        )

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def heal_task(self) -> str | None:
        if not self._running:
            return None
        if self._task is not None and not self._task.done():
            return None
        reason = "tarea detenida inesperadamente"
        if self._task is not None and not self._task.cancelled():
            exc = self._task.exception()
            if exc is not None:
                reason = f"{type(exc).__name__}: {exc}"
        self._task = asyncio.create_task(self._poll_loop())
        logger.warning("Auto-reparación: reiniciado LiveChannelMonitor (%s).", reason)
        return f"Monitor /canales reiniciado ({reason[:120]})"

    async def _poll_loop(self) -> None:
        try:
            await asyncio.sleep(20)
            while self._running:
                try:
                    await self.check_all_channels()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("Error durante sondeo de canales y series", exc_info=True)
                await asyncio.sleep(self.config.live_monitor_interval_sec)
        except asyncio.CancelledError:
            return

    async def check_all_channels(self) -> int:
        async with self._check_lock:
            channels = await self.db.list_watched_channels(only_enabled=True)
            started = 0
            for ch in channels:
                if not self._running:
                    break
                try:
                    ok, _ = await self._check_single_channel(ch)
                    if ok:
                        started += 1
                except Exception as exc:
                    logger.warning("Fallo comprobando vigilancia %s (%s): %s", ch.id, ch.channel_url, exc)
                await asyncio.sleep(1.5)
            return started

    async def check_channel_now(self, channel_id: int) -> tuple[bool, str]:
        ch = await self.db.get_watched_channel(channel_id)
        if ch is None:
            return False, "Ese canal o serie seguido no existe."
        async with self._check_lock:
            return await self._check_single_channel(ch)

    async def _load_user_opts(self, user_id: int) -> CompressionOptions:
        user_rec = await self.db.get_user(user_id)
        saved_dict = await self.db.get_default_options(user_id)
        return CompressionOptions.from_saved_dict(
            saved_dict,
            watermark_text=user_rec.watermark_text if user_rec else "",
            watermark_pos=user_rec.watermark_pos if user_rec else "br",
            send_as_document=user_rec.send_as_document if user_rec else False,
        )

    @staticmethod
    def _safe_filename(title: str, ch_name: str) -> str:
        raw = title or ch_name or "directo"
        clean = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in raw).strip(" .")
        stem = (clean or "directo")[:84]
        if Path(stem).suffix.lower() not in {".mp4", ".mkv", ".ts"}:
            return f"{stem}.mp4"
        return stem

    @staticmethod
    def _episode_ordinal(ep: SeriesEpisode) -> int:
        return max(0, int(ep.season or 1)) * 10000 + max(0, int(ep.episode or 0))

    async def _fetch_series_catalog_for_watch(
        self, url: str
    ) -> tuple[SeriesCatalog | None, str, str]:
        """Devuelve (SeriesCatalog, poster_url, overview) para cualquier URL de serie."""
        poster_url = ""
        overview = ""
        if is_animeyt_url(url):
            ayt_post = await fetch_animeyt_post(url, follow_single_movie=False)
            if ayt_post is not None:
                poster_url = getattr(ayt_post, "poster_url", "") or ""
                overview = getattr(ayt_post, "overview", "") or ""
                cat = build_animeyt_series_catalog(ayt_post)
                return cat, poster_url, overview
        cat = await extract_series_catalog(url, bin_dir=self.config.bin_dir)
        if cat is not None:
            poster_url = poster_url or getattr(cat, "poster_url", "") or ""
            overview = overview or getattr(cat, "overview", "") or ""
        return cat, poster_url, overview

    async def _check_single_series(self, ch: WatchedChannelRecord) -> tuple[bool, str]:
        catalog, poster_url, overview = await self._fetch_series_catalog_for_watch(ch.channel_url)
        if catalog is None or not catalog.seasons:
            await self.db.update_channel_check_state(ch.id)
            return False, "No se encontraron capítulos disponibles todavía en esa serie."

        all_eps: list[SeriesEpisode] = [
            ep for sea in catalog.seasons for ep in sea.episodes
        ]
        if not all_eps:
            await self.db.update_channel_check_state(ch.id, channel_name=catalog.series_title)
            return False, "La serie no tiene episodios listados aún."

        all_eps.sort(key=lambda e: (self._episode_ordinal(e), e.url))
        series_name = (catalog.series_title or ch.channel_name or "Serie").strip()
        latest_ep = all_eps[-1]
        latest_ord = self._episode_ordinal(latest_ep)
        latest_tag = f"T{latest_ep.season:02d}E{latest_ep.episode:02d}"

        if ch.last_episode_num == 0 and not ch.last_live_id:
            await self.db.update_channel_check_state(
                ch.id,
                last_live_id=latest_tag,
                channel_name=series_name,
                last_episode_num=latest_ord,
            )
            return (
                False,
                f"📺 Seguimiento inicializado para `{safe_code(series_name, 48)}` en `{latest_tag}`. "
                "Te avisaré y descargaré automáticamente desde el próximo capítulo.",
            )

        candidates: list[tuple[SeriesEpisode, str]] = []
        for ep in all_eps:
            if self._episode_ordinal(ep) <= ch.last_episode_num:
                continue
            dkey = make_canonical_item_key(ep.url)
            if await self.db.is_item_processed(dkey) is not None:
                continue
            if self.queue_mgr.has_active_dedup_key(dkey):
                continue
            candidates.append((ep, dkey))

        if not candidates:
            await self.db.update_channel_check_state(
                ch.id,
                last_live_id=latest_tag,
                channel_name=series_name,
                last_episode_num=max(ch.last_episode_num, latest_ord),
            )
            return False, f"📺 `{safe_code(series_name, 44)}` sigue al día (`{latest_tag}`)."

        # Limitar ráfaga por sondeo a 3 capítulos nuevos en orden cronológico
        to_enqueue = candidates[:3]
        opts = await self._load_user_opts(ch.user_id)
        if ch.audio_lang:
            opts.preferred_audio_lang = ch.audio_lang
        action_kind: ActionKind = "compress" if ch.post_action == "compress" else "leech"
        post_label = "🎬 Comprimir" if action_kind == "compress" else "⚡ Leech"
        res_label = f"{ch.max_height}p" if ch.max_height else "Máxima"

        queued_tags: list[str] = []
        highest_ord = ch.last_episode_num
        highest_tag = ch.last_live_id

        for ep, dkey in to_enqueue:
            ep_ord = self._episode_ordinal(ep)
            ep_tag = f"T{ep.season:02d}E{ep.episode:02d}"
            job_id = secrets.token_hex(4)
            target_name = ep.formatted_filename("mp4")

            status_msg = await safe_send_message(
                self.client,
                ch.chat_id,
                f"📺 **Nuevo Estreno Detectado**\n"
                f"`{DIVIDER}`\n"
                f"├ **Serie:** `{safe_code(series_name, 48)}`\n"
                f"├ **Capítulo:** `{ep_tag}`\n"
                f"├ **Calidad:** `{res_label}` · **Acción:** `{post_label}`\n"
                f"└ **Trabajo:** `{job_id}` · Añadido a la cola...",
                reply_markup=build_job_cancel_keyboard(job_id),
                disable_web_page_preview=True,
            )

            media_meta: dict[str, Any] = {
                "title": series_name,
                "season": int(ep.season or 1),
                "episode": int(ep.episode or 0),
                "audio_lang": ch.audio_lang or "",
                "overview": overview,
                "source_site": (
                    "animeyt"
                    if is_animeyt_url(ch.channel_url)
                    else ("compucalitv" if is_compucalitv_url(ch.channel_url) else "series")
                ),
            }
            job = CompressionJob(
                job_id=job_id,
                user_id=ch.user_id,
                user_label=series_name[:28],
                chat_id=ch.chat_id,
                status_message=status_msg,
                filename=target_name,
                preserve_filename=True,
                options=opts,
                source_url=ep.url,
                download_max_height=ch.max_height,
                download_headers=dict(catalog.headers),
                download_cookies=list(catalog.cookies),
                download_audio_lang=ch.audio_lang or "",
                action_kind=action_kind,
                expect_video=True,
                dedup_key=dkey,
                poster_url=poster_url,
                media_meta=media_meta,
            )
            await self.queue_mgr.enqueue(job)
            queued_tags.append(ep_tag)
            if ep_ord > highest_ord:
                highest_ord = ep_ord
                highest_tag = ep_tag

        await self.db.update_channel_check_state(
            ch.id,
            last_live_id=highest_tag,
            channel_name=series_name,
            last_episode_num=highest_ord,
        )
        return True, (
            f"📺 Estreno(s) detectado(s) en `{safe_code(series_name, 40)}`: "
            f"`{', '.join(queued_tags)}` encolado(s)."
        )

    async def _check_single_channel(self, ch: WatchedChannelRecord) -> tuple[bool, str]:
        if ch.watch_kind == "series":
            return await self._check_single_series(ch)

        info = await probe_channel_live_status(ch.channel_url)
        detected_name = str(info.get("channel_name") or "").strip()

        if not info.get("is_live"):
            await self.db.update_channel_check_state(
                ch.id,
                channel_name=detected_name or None,
            )
            return False, "El canal no está emitiendo en directo en este momento."

        live_id = str(info.get("live_id") or "").strip()
        live_url = str(info.get("live_url") or ch.channel_url).strip()
        title = str(info.get("title") or "Directo en vivo").strip()
        extractor_key = str(info.get("extractor_key") or "").strip()
        ch_name = detected_name or ch.channel_name or "Canal"

        dedup_key = make_canonical_item_key(live_url, media_id=live_id, extractor=extractor_key)

        already_same_id = bool(live_id and ch.last_live_id and ch.last_live_id == live_id)
        already_history = await self.db.is_item_processed(dedup_key)
        already_active = self.queue_mgr.has_active_dedup_key(dedup_key)

        await self.db.update_channel_check_state(
            ch.id,
            last_live_id=live_id or None,
            channel_name=ch_name,
        )

        safe_ch_short = safe_code(ch_name, 32, fallback="Canal")
        safe_ch_lbl = safe_code(ch_name, 48, fallback="Canal")
        safe_title_lbl = safe_code(title, 60, fallback="Directo en vivo")
        safe_live_id = safe_code(live_id or "activo", 32)

        if already_same_id or already_history is not None or already_active:
            return (
                False,
                f"Directo de `{safe_ch_short}` ya fue grabado o está en cola (`{safe_live_id}`).",
            )

        opts = await self._load_user_opts(ch.user_id)
        action_kind: ActionKind = (
            "record_live_compress" if ch.post_action == "compress" else "record_live_raw"
        )
        post_label = "🎬 Comprimir al acabar" if ch.post_action == "compress" else "📤 Subir tal cual"
        res_label = f"{ch.max_height}p" if ch.max_height else "Mejor calidad"
        job_id = secrets.token_hex(4)

        status_msg = await safe_send_message(
            self.client,
            ch.chat_id,
            f"🔴 **Directo Detectado Automáticamente**\n"
            f"`{DIVIDER}`\n"
            f"├ **Canal:** `{safe_ch_lbl}`\n"
            f"├ **Título:** `{safe_title_lbl}`\n"
            f"├ **Calidad:** `{res_label}` · **Al terminar:** `{post_label}`\n"
            f"└ **Trabajo:** `{job_id}` · Iniciando captura DVR...",
            reply_markup=build_live_recording_keyboard(job_id),
            disable_web_page_preview=True,
        )

        job = CompressionJob(
            job_id=job_id,
            user_id=ch.user_id,
            user_label=ch_name[:28],
            chat_id=ch.chat_id,
            status_message=status_msg,
            filename=self._safe_filename(title, ch_name),
            options=opts,
            source_url=live_url,
            download_max_height=ch.max_height,
            expected_size=1500 * 1024 * 1024,
            action_kind=action_kind,
            expect_video=True,
            try_dvr=True,
            dedup_key=dedup_key,
        )
        pos = await self.queue_mgr.enqueue(job)
        logger.info(
            "Directo detectado en %s (%s) -> job %s (#%d, dedup=%s)",
            ch_name,
            live_url[:60],
            job_id,
            pos,
            dedup_key,
        )
        return True, f"🔴 Directo detectado en `{safe_ch_short}` · Grabación `{job_id}` (#{pos})."
