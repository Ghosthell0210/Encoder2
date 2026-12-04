"""Handlers principales para usuarios autorizados: videos, URLs, torrents, /ls, /canales y opciones."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

from hydrogram import Client, filters
from hydrogram.enums import ChatType
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import BotConfig
from core.archive_tools import (
    WorkspaceEntry,
    extract_archive,
    is_archive_file,
    list_workspace_dir,
    resolve_workspace_path,
)
try:
    from core.compucalitv import (
        CompucaliSearchResult,
        fetch_compucalitv_post,
        is_compucalitv_series_url,
        is_compucalitv_url,
        parse_compucalitv_url,
        search_compucalitv,
    )
except ImportError:
    CompucaliSearchResult = Any  # type: ignore
    fetch_compucalitv_post = None  # type: ignore
    search_compucalitv = None  # type: ignore
    def is_compucalitv_url(url: str) -> bool:  # type: ignore
        return False
    def is_compucalitv_series_url(url: str) -> bool:  # type: ignore
        return False
    def parse_compucalitv_url(url: str) -> tuple[str, str]:  # type: ignore
        return "", ""

try:
    from core.animeyt import (
        AnimeYTSearchResult,
        build_animeyt_series_catalog,
        fetch_animeyt_post,
        is_animeyt_url,
        search_animeyt,
    )
except ImportError:
    AnimeYTSearchResult = Any  # type: ignore
    build_animeyt_series_catalog = None  # type: ignore
    fetch_animeyt_post = None  # type: ignore
    search_animeyt = None  # type: ignore
    def is_animeyt_url(url: str) -> bool:  # type: ignore
        return False
from core.database import Database, make_canonical_item_key
from core.error_classify import HostLinkError
from core.ffmpeg_engine import CompressionOptions
from core.host_extractors import (
    HostFolder,
    HostFolderItem,
    expand_host_folder,
    identify_file_host,
)
from core.live_monitor import is_series_watch_url
from core.media_probe import format_mediainfo_report, probe_media
from core.media_tools import generate_hd_frames, generate_screenshot_grid
from core.queue_manager import ActionKind, CompressionJob, QueueManager
from core.resource_monitor import quick_owner_telemetry
from core.series_extractor import (
    SeriesCatalog,
    SeriesEpisode,
    extract_series_catalog,
    is_likely_series_url,
    parse_series_episode_selection,
)
from core.torrent_downloader import is_magnet_link, is_torrent_url
from core.ui_helpers import (
    DIVIDER,
    PART_SIZE_CYCLE,
    SERIES_RESOLUTION_CYCLE,
    build_channels_keyboard,
    build_animeyt_search_keyboard,
    build_compucali_search_keyboard,
    build_compress_options_keyboard,
    build_host_folder_keyboard,
    build_ls_keyboard,
    build_main_menu_keyboard,
    build_series_episodes_keyboard,
    build_series_seasons_keyboard,
    build_sniffer_chapters_keyboard,
    build_unified_search_keyboard,
    build_url_quality_keyboard,
    format_parts_mode_label,
    format_series_res_label,
    human_duration,
    human_size,
    safe_code,
    safe_edit_text,
    safe_reply_text,
)
from core.unified_search import UnifiedSearchItem, search_unified
from core.uploader import UrlProbeResult, download_from_url, is_non_video_file, probe_url_info
from core.user_session import UserSessionManager
from core.web_sniffer import DetectedChapter, parse_episode_range, sniff_web_media

if TYPE_CHECKING:
    from core.live_monitor import LiveChannelMonitor

logger = logging.getLogger("hydrocompress.user_handlers")

URL_REGEX = re.compile(r"https?://(?:(?!https?://)[^\s<>\"'])+", re.IGNORECASE)
MAGNET_IN_TEXT_RE = re.compile(r"magnet:\?xt=urn:[^\s<>\"']+", re.IGNORECASE)


def register_user_handlers(
    app: Client,
    config: BotConfig,
    db: Database,
    queue_mgr: QueueManager,
    user_session: UserSessionManager,
    live_monitor: LiveChannelMonitor | None = None,
) -> None:
    """Registra comandos de usuario, callbacks interactivos y recepción de multimedia/enlaces."""

    pending_compress: dict[str, dict[str, Any]] = {}
    pending_urls: dict[str, dict[str, Any]] = {}
    pending_folders: dict[str, dict[str, Any]] = {}
    pending_series: dict[str, dict[str, Any]] = {}
    pending_searches: dict[str, dict[str, Any]] = {}
    pending_unified_searches: dict[str, dict[str, Any]] = {}
    awaiting_search_users: set[int] = set()
    pending_anime_searches: dict[str, dict[str, Any]] = {}
    awaiting_anime_search_users: set[int] = set()
    awaiting_series_selection: dict[int, tuple[str, int, int]] = {}
    pending_ls_state: dict[int, tuple[str, list[WorkspaceEntry]]] = {}

    async def _authorized(msg_or_cb: Message | CallbackQuery) -> bool:
        user = msg_or_cb.from_user
        if not user:
            return False
        return await db.is_authorized(user.id, config.owner_id)

    async def _load_user_opts(user_id: int) -> CompressionOptions:
        u = await db.get_user(user_id)
        saved = await db.get_default_options(user_id)
        return CompressionOptions.from_saved_dict(
            saved,
            watermark_text=u.watermark_text if u else "",
            watermark_pos=u.watermark_pos if u else "br",
            send_as_document=u.send_as_document if u else False,
        )

    def _user_label(msg: Message) -> str:
        u = msg.from_user
        if not u:
            return "usuario"
        return f"@{u.username}" if u.username else (u.first_name or str(u.id))

    @app.on_message(filters.command("start"))
    async def cmd_start(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            await message.reply_text("🔒 Bot privado. Pide acceso al administrador con tu ID (`/id`).")
            return
        user = message.from_user
        assert user is not None
        await db.ensure_user_profile(user.id, user.username or "")
        u_rec = await db.get_user(user.id)
        is_owner = user.id == config.owner_id
        auto_on = bool(u_rec and u_rec.auto_mode)
        active_jobs, pending_jobs = queue_mgr.get_queue_snapshot()
        default_cid = int(getattr(config, "default_output_channel_id", 0) or 0)
        if hasattr(db, "get_effective_output_channel"):
            out_cid, out_title = await db.get_effective_output_channel(
                user.id, default_channel_id=default_cid
            )
        else:
            out_cid, out_title = await db.get_output_channel(user.id)
        canal_lbl = safe_code(out_title or str(out_cid), 28) if out_cid else "Este chat"

        if is_owner:
            telem = quick_owner_telemetry(config.work_dir, queue_mgr.threads_per_job())
            await message.reply_text(
                f"👑 **HydroCompress Pro · Panel del Dueño**\n"
                f"`{DIVIDER}`\n"
                "Control total de compresión H.265/AV1, extracción web multi-pista, "
                "torrents, `/unzip` y compresión incremental verificada en disco.\n\n"
                f"├ **CPU Host:** `{telem.cpu_pct:.1f}%` · **Hilos FFmpeg:** `{queue_mgr.threads_per_job()}`\n"
                f"├ **RAM:** `{human_size(telem.ram_used_bytes)} / {human_size(telem.ram_total_bytes)}` "
                f"(Bot `{human_size(telem.bot_ram_bytes)}`)\n"
                f"├ **Disco Libre:** `{human_size(telem.disk_free_bytes)}` · **Límite `/unzip`:** `{config.max_extract_gb:.0f} GB`\n"
                f"├ **Cola:** `{len(active_jobs)}/{queue_mgr.concurrency_limit}` activos · `{len(pending_jobs)}` en espera\n"
                f"├ **Cuenta 4 GB:** `{user_session.status_label()}` · **Destino:** `{canal_lbl}`\n"
                f"└ **Modo Lotes (/auto):** `{'Activado' if auto_on else 'Desactivado'}`",
                reply_markup=build_main_menu_keyboard(is_owner=True, auto_mode=auto_on),
            )
            return

        await message.reply_text(
            f"🎬 **HydroCompress Bot**\n"
            f"`{DIVIDER}`\n"
            "Envíame **videos**, **archivos comprimidos**, **enlaces directos/yt-dlp**, "
            "**páginas web con video** o **enlaces `magnet:?` / `.torrent`**.\n\n"
            f"├ **Modo Lotes (/auto):** `{'Activado' if auto_on else 'Desactivado'}`\n"
            f"├ **Cuenta 4 GB:** `{user_session.status_label()}`\n"
            f"├ **Destino (`/canal`):** `{canal_lbl}`\n"
            f"└ **Cola en curso:** `{len(active_jobs)}` activos · `{len(pending_jobs)}` en espera",
            reply_markup=build_main_menu_keyboard(is_owner=False, auto_mode=auto_on),
        )

    @app.on_message(filters.command("help"))
    async def cmd_help(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        await message.reply_text(
            "📖 **Guía Rápida de Comandos**\n"
            f"`{DIVIDER}`\n"
            "• Envía un **video** → Panel de compresión (H.265 / AV1 / H.264 / 2-Pass / Sample)\n"
            "• Envía un **enlace o magnet** → Elegir resolución, idioma de audio, comprimir o Leech\n"
            "• `/buscar <nombre>` → Buscador unificado **CompucaliTV + AnimeYT**\n"
            "• `/anime <nombre>` → Buscar directo en **AnimeYT**\n"
            "• Envía el **enlace de una serie/donghua** → Temporadas, capítulos y botón 🔔 Seguir estrenos\n"
            "• `/leech <url>` → Descargar enlace directo sin recomprimir\n"
            "• `/unzip <ruta|url> [clave]` o `/extract` → Descomprimir `.zip/.rar/.7z` (multiparte y contraseña)\n"
            "• `/ls` → Explorar workspace del servidor y gestionar archivos\n"
            "• `/auto` → Modo Lotes automático con tu preset guardado\n"
            "• `/canal <id|@canal|aqui>` → Enviar resultados directo a un grupo o canal\n"
            "• `/canales [url]` y `/seguir <url>` → Seguir canales en vivo o series en emisión\n"
            "• `/mediainfo` y `/ss [hd]` → Ficha técnica y capturas (responde a un video)\n"
            "• `/setthumb` / `/delthumb` · `/setwatermark` / `/delwatermark`\n"
            "• `/queue` · `/stats` · `/id`"
        )

    @app.on_message(filters.command("id"))
    async def cmd_id(_client: Client, message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        await message.reply_text(f"🆔 Tu ID de Telegram es: `{uid}`\n💬 Chat ID: `{message.chat.id}`")

    @app.on_message(filters.command("stats"))
    async def cmd_stats(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        st = await db.get_stats()
        saved_pct = (st.total_saved_bytes / st.total_input_bytes * 100.0) if st.total_input_bytes > 0 else 0.0
        await message.reply_text(
            "📊 **Estadísticas Globales**\n"
            f"`{DIVIDER}`\n"
            f"├ **Trabajos completados:** `{st.total_jobs}`\n"
            f"├ **Entregas vía enlace (>2GB):** `{st.total_link_deliveries}`\n"
            f"├ **Volumen original:** `{human_size(st.total_input_bytes)}`\n"
            f"├ **Volumen final:** `{human_size(st.total_output_bytes)}`\n"
            f"└ **Espacio ahorrado:** `{human_size(st.total_saved_bytes)}` (`{saved_pct:.1f}%`)"
        )

    @app.on_message(filters.command("queue"))
    async def cmd_queue(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        active, pending = queue_mgr.get_queue_snapshot()
        if not active and not pending:
            await message.reply_text("📭 La cola está vacía en este momento.")
            return
        lines = [
            f"📋 **Estado de la Cola ({len(active)}/{queue_mgr.concurrency_limit} activos, {len(pending)} en espera)**",
            f"`{DIVIDER}`",
        ]
        for j in active:
            lines.append(f"⚙️ `{j.job_id}` · `{safe_code(j.filename, 36)}` — `{safe_code(j.stage, 36)}`")
        for idx, j in enumerate(pending, start=1):
            lines.append(f"⏳ `#{idx}` `{j.job_id}` · `{safe_code(j.filename, 36)}`")
        await safe_reply_text(message, "\n".join(lines))

    @app.on_message(filters.command(["cancel", "cancelar"]))
    async def cmd_cancel(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        was_waiting_search = message.from_user.id in awaiting_search_users
        was_waiting_series = awaiting_series_selection.pop(message.from_user.id, None) is not None
        awaiting_search_users.discard(message.from_user.id)
        awaiting_anime_search_users.discard(message.from_user.id)
        cnt = await queue_mgr.cancel_user_jobs(message.from_user.id)
        if cnt > 0:
            await message.reply_text(f"🛑 Se han cancelado `{cnt}` de tus trabajos activos o en cola.")
        elif was_waiting_search or was_waiting_series:
            await message.reply_text("❌ Operación cancelada.")
        else:
            await message.reply_text("ℹ️ No tienes ningún trabajo activo o en cola para cancelar.")

    @app.on_message(filters.command("auto"))
    async def cmd_auto(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        u = await db.get_user(message.from_user.id)
        new_val = not (u.auto_mode if u else False)
        await db.set_auto_mode(message.from_user.id, new_val)
        await message.reply_text(
            f"⚡ **Modo Lotes:** `{'ACTIVADO' if new_val else 'DESACTIVADO'}`\n"
            + (
                "Los próximos videos que envíes se encolarán automáticamente con tu preset guardado."
                if new_val
                else "Volveré a mostrarte el menú de opciones antes de cada compresión."
            )
        )

    @app.on_message(filters.command("setthumb"))
    async def cmd_setthumb(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        rep = message.reply_to_message
        if not rep or not rep.photo:
            await message.reply_text("Responde con `/setthumb` a una **foto** para usarla como miniatura.")
            return
        await db.set_custom_thumb(message.from_user.id, rep.photo.file_id)
        await message.reply_text("✅ Miniatura personalizada guardada para tus próximos videos.")

    @app.on_message(filters.command("delthumb"))
    async def cmd_delthumb(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        await db.set_custom_thumb(message.from_user.id, None)
        await message.reply_text("🗑️ Miniatura personalizada eliminada (se extraerá automáticamente del video).")

    @app.on_message(filters.command("setwatermark"))
    async def cmd_setwatermark(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        raw = (message.text or "").split(maxsplit=1)
        if len(raw) < 2 or not raw[1].strip():
            await message.reply_text("Uso: `/setwatermark @TuCanal` o `/setwatermark tl @TuCanal` (`tl|tr|bl|br`).")
            return
        body = raw[1].strip()
        parts = body.split(maxsplit=1)
        pos = None
        txt = body
        if len(parts) == 2 and parts[0].lower() in {"tl", "tr", "bl", "br"}:
            pos = parts[0].lower()
            txt = parts[1].strip()
        await db.set_watermark(message.from_user.id, txt, pos=pos)
        await safe_reply_text(message, f"✅ Marca de agua guardada: `{safe_code(txt, 48)}`")

    @app.on_message(filters.command("delwatermark"))
    async def cmd_delwatermark(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        await db.set_watermark(message.from_user.id, "")
        await message.reply_text("🗑️ Marca de agua eliminada.")

    @app.on_message(filters.command("canal"))
    async def cmd_canal(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        in_group = getattr(message.chat, "type", None) in {ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL}

        if len(parts) < 2:
            if in_group:
                arg = "aqui"
            else:
                default_cid = int(getattr(config, "default_output_channel_id", 0) or 0)
                if hasattr(db, "get_effective_output_channel"):
                    cid, ctitle = await db.get_effective_output_channel(
                        message.from_user.id, default_channel_id=default_cid
                    )
                else:
                    cid, ctitle = await db.get_output_channel(message.from_user.id)
                if cid:
                    await safe_reply_text(
                        message,
                        f"📡 Canal/Grupo de salida actual: `{safe_code(ctitle, 48)}` (`{cid}`).\n"
                        "Usa `/canal off` para volver a recibirlos en este chat.",
                    )
                else:
                    await message.reply_text(
                        "Uso:\n"
                        "• Dentro del grupo: envía `/canal` o `/canal aqui`\n"
                        "• Por ID: `/canal -1001234567890` o `/canal @nombre_canal` (el bot debe ser miembro/admin)"
                    )
                return
        else:
            arg = parts[1].strip()

        if arg.lower() in {"off", "0", "none", "quitar"}:
            await db.set_output_channel(message.from_user.id, None)
            await message.reply_text("🔌 Canal de salida desactivado; los resultados llegarán a este chat.")
            return

        try:
            chat = None
            if arg.lower() in {"aqui", "aquí", "here", "este"}:
                if not in_group:
                    await message.reply_text("⚠️ Usa `/canal aqui` dentro del grupo donde quieres recibir los archivos.")
                    return
                chat = await app.get_chat(message.chat.id)
            else:
                # Extraer ID desde enlace tipo https://t.me/c/1234567890/15
                m_link = re.search(r"(?:https?://)?t\.me/c/(\d+)", arg, re.IGNORECASE)
                if m_link:
                    chat = await app.get_chat(int(f"-100{m_link.group(1)}"))
                elif arg.isdigit():
                    # Un entero positivo suele confundir un grupo/canal con ID de usuario o bot (USER_IS_BOT)
                    for cand_id in (int(f"-100{arg}"), -int(arg), int(arg)):
                        try:
                            chat = await app.get_chat(cand_id)
                            break
                        except Exception:
                            continue
                    if chat is None:
                        raise RuntimeError("No se encontró ningún grupo/canal accesible con ese ID numérico.")
                else:
                    target: int | str = int(arg) if arg.lstrip("-").isdigit() else arg
                    chat = await app.get_chat(target)

            ctype = getattr(chat, "type", None)
            is_bot_peer = bool(getattr(chat, "is_bot", False)) or ctype == ChatType.BOT
            if is_bot_peer:
                await safe_reply_text(
                    message,
                    "⚠️ Ese ID o `@usuario` corresponde a otro **bot** (`USER_IS_BOT`). "
                    "Telegram no permite que un bot envíe archivos a otro bot.\n\n"
                    "Para usar tu grupo o canal, envía `/canal aqui` **dentro del grupo** o usa su ID negativo `-100...`.",
                )
                return

            if ctype == ChatType.PRIVATE and chat.id != message.from_user.id:
                await safe_reply_text(
                    message,
                    "⚠️ Solo puedes configurar tu propio chat privado, un **grupo** o un **canal** (no otros usuarios).",
                )
                return

            title = getattr(chat, "title", None) or getattr(chat, "username", None) or str(chat.id)
            await db.set_output_channel(message.from_user.id, chat.id, title)
            await safe_reply_text(
                message,
                f"✅ Resultados configurados para enviarse a **{safe_code(title, 64)}** (`{chat.id}`).",
            )
        except Exception as exc:
            await safe_reply_text(
                message,
                f"⚠️ No pude configurar ese destino (verifica que el bot esté dentro del grupo/canal y tenga permiso de envío): `{safe_code(exc, 160)}`",
            )

    @app.on_message(filters.command("canales"))
    async def cmd_canales(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split()[1:]
        if parts and parts[0].startswith(("http://", "https://")):
            url = parts[0].strip()
            post_action = "compress" if any(p.lower() in {"comp", "compress", "comprimir"} for p in parts[1:]) else "raw"
            max_h = None
            for p in parts[1:]:
                clean = p.lower().rstrip("p")
                if clean.isdigit() and int(clean) in {360, 480, 720, 1080, 1440, 2160}:
                    max_h = int(clean)
            watch_kind = "series" if is_series_watch_url(url) else "live"
            rec = await db.add_watched_channel(
                user_id=message.from_user.id,
                chat_id=message.chat.id,
                channel_url=url,
                post_action=post_action,
                max_height=max_h,
                watch_kind=watch_kind,
            )
            init_note = ""
            if watch_kind == "series" and live_monitor is not None:
                with contextlib.suppress(Exception):
                    _, init_msg = await live_monitor.check_channel_now(rec.id)
                    init_note = f"\n{init_msg}"
            kind_lbl = "📺 **Serie añadida a vigilancia de estrenos:**" if watch_kind == "series" else "📡 **Canal añadido a vigilancia en vivo:**"
            await safe_reply_text(
                message,
                f"{kind_lbl} `{safe_code(rec.channel_url, 120)}`\n"
                f"• **Acción al detectar:** `{'Comprimir' if rec.post_action == 'compress' else 'Leech (tal cual)'}`{init_note}",
                disable_web_page_preview=True,
            )

        channels = await db.list_watched_channels(user_id=message.from_user.id)
        if not channels:
            await message.reply_text(
                "📡 **Canales y Series Seguidos (/canales · /seguir)**\n"
                f"`{DIVIDER}`\n"
                "No sigues ningún canal o serie todavía.\n"
                "• En vivo: `/canales https://twitch.tv/usuario [compress] [720p]`\n"
                "• Series/Anime: `/seguir https://... [compress] [720p]`"
            )
            return

        await safe_reply_text(
            message,
            f"📡 **Canales y Series Seguidos ({len(channels)})**\n`{DIVIDER}`\n"
            "🔴 En vivo · 📺 Serie/Anime — Toca para pausar/activar, cambiar acción o comprobar ahora:",
            reply_markup=build_channels_keyboard(channels),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command("seguir"))
    async def cmd_seguir(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split()[1:]
        if not parts or not parts[0].startswith(("http://", "https://")):
            channels = await db.list_watched_channels(user_id=message.from_user.id, watch_kind="series")
            if not channels:
                await message.reply_text(
                    "📺 **Seguimiento Automático de Series y Anime (/seguir)**\n"
                    f"`{DIVIDER}`\n"
                    "Envía el enlace de la página de capítulos y te enviaré automáticamente cada estreno nuevo.\n\n"
                    "Uso: `/seguir <url_serie> [compress] [720p]`"
                )
                return
            await safe_reply_text(
                message,
                f"📺 **Series y Animes Seguidos ({len(channels)})**\n`{DIVIDER}`\n"
                "Usa `/seguir <url> [compress] [720p]` para añadir otra o toca abajo para gestionar:",
                reply_markup=build_channels_keyboard(channels),
                disable_web_page_preview=True,
            )
            return

        url = parts[0].strip()
        post_action = "compress" if any(p.lower() in {"comp", "compress", "comprimir"} for p in parts[1:]) else "raw"
        max_h = None
        for p in parts[1:]:
            clean = p.lower().rstrip("p")
            if clean.isdigit() and int(clean) in {360, 480, 720, 1080, 1440, 2160}:
                max_h = int(clean)

        rec = await db.add_watched_channel(
            user_id=message.from_user.id,
            chat_id=message.chat.id,
            channel_url=url,
            post_action=post_action,
            max_height=max_h,
            watch_kind="series",
        )
        init_note = ""
        if live_monitor is not None:
            with contextlib.suppress(Exception):
                _, init_msg = await live_monitor.check_channel_now(rec.id)
                init_note = f"\n{init_msg}"
        await safe_reply_text(
            message,
            f"🔔 **Serie añadida a estrenos automáticos**\n"
            f"`{DIVIDER}`\n"
            f"├ **URL:** `{safe_code(rec.channel_url, 110)}`\n"
            f"└ **Acción:** `{'🎬 Comprimir' if rec.post_action == 'compress' else '⚡ Leech'}`"
            + (f" · `{rec.max_height}p`" if rec.max_height else "")
            + init_note,
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command("mediainfo"))
    async def cmd_mediainfo(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        rep = message.reply_to_message
        media = rep and (rep.video or rep.document or rep.audio or rep.animation)
        if not rep or not media:
            await message.reply_text("Responde con `/mediainfo` a un video o archivo multimedia.")
            return
        wait = await message.reply_text("🔍 **Descargando muestra para analizar MediaInfo...**")
        tmp_dir = config.work_dir / f"mi_{secrets.token_hex(3)}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            fname = getattr(media, "file_name", None) or "media.mp4"
            dl = await app.download_media(rep, file_name=str(tmp_dir / fname))
            info = await probe_media(Path(dl))
            await safe_edit_text(wait, format_mediainfo_report(info, filename=fname))
        except Exception as exc:
            await safe_edit_text(wait, f"❌ Error inspeccionando MediaInfo: `{safe_code(exc, 200)}`")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @app.on_message(filters.command("ss"))
    async def cmd_ss(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        rep = message.reply_to_message
        media = rep and (rep.video or rep.document or rep.animation)
        if not rep or not media:
            await message.reply_text("Responde con `/ss` (o `/ss hd`) a un video.")
            return
        hd_mode = "hd" in (message.text or "").lower().split()[1:]
        wait = await message.reply_text("📸 **Generando capturas del video...**")
        tmp_dir = config.work_dir / f"ss_{secrets.token_hex(3)}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            fname = getattr(media, "file_name", None) or "video.mp4"
            dl = Path(await app.download_media(rep, file_name=str(tmp_dir / fname)))
            info = await probe_media(dl)
            if hd_mode:
                frames = await generate_hd_frames(dl, tmp_dir / "hd", info.duration, count=4)
                for i, fr in enumerate(frames, start=1):
                    await message.reply_photo(str(fr), caption=f"🖼️ Captura HD `{i}/{len(frames)}`")
            else:
                grid = await generate_screenshot_grid(dl, tmp_dir / "grid_3x3.jpg", info.duration)
                await message.reply_photo(str(grid), caption=f"🖼️ Cuadrícula 3×3 · `{safe_code(fname, 48)}`")
            await wait.delete()
        except Exception as exc:
            await safe_edit_text(wait, f"❌ Error generando capturas: `{safe_code(exc, 200)}`")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    async def _show_ls(chat_target: Message, user_id: int, rel_path: str = "", edit: bool = False) -> None:
        entries = list_workspace_dir(config.workspace_dir, rel_path)
        pending_ls_state[user_id] = (rel_path, entries)
        loc = f"/{rel_path}" if rel_path else "/"
        text = (
            f"📁 **Explorador Workspace (`/ls`)**\n"
            f"`{DIVIDER}`\n"
            f"• **Ruta actual:** `{safe_code(loc, 96)}`\n"
            f"• **Elementos:** `{len(entries)}`"
        )
        kb = build_ls_keyboard(entries, rel_path)
        if edit:
            with contextlib.suppress(Exception):
                await safe_edit_text(chat_target, text, reply_markup=kb)
        else:
            await safe_reply_text(chat_target, text, reply_markup=kb)

    @app.on_message(filters.command("ls"))
    async def cmd_ls(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        rel = parts[1].strip() if len(parts) > 1 else ""
        try:
            await _show_ls(message, message.from_user.id, rel_path=rel, edit=False)
        except PermissionError as exc:
            await safe_reply_text(message, f"⛔ {safe_code(exc, 180)}")

    @app.on_message(filters.command(["unzip", "extract"]))
    async def cmd_extract(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=2)
        arg = parts[1].strip() if len(parts) > 1 else ""
        password = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
        if not arg:
            await message.reply_text(
                "Uso: `/unzip <ruta_en_ls | url_zip_rar_7z> [contraseña]`\n"
                f"*(Límite de extracción configurado: `{config.max_extract_gb:.1f} GB`)*"
            )
            return
        wait = await message.reply_text("🗜️ **Preparando extracción...**")
        tmp_dl = config.work_dir / f"ext_{secrets.token_hex(3)}"
        try:
            if arg.startswith(("http://", "https://")):
                cancel_ev = asyncio.Event()
                archive_path = await download_from_url(arg, tmp_dl, config.bin_dir, cancel_ev)
            else:
                archive_path = resolve_workspace_path(config.workspace_dir, arg)
            if not archive_path.is_file():
                await safe_edit_text(wait, "⚠️ Archivo no encontrado en `/ls`.")
                return
            dest = config.workspace_dir / archive_path.stem
            extracted = await extract_archive(
                archive_path,
                dest,
                config.bin_dir,
                password=password,
                max_extract_gb=config.max_extract_gb,
            )
            await safe_edit_text(
                wait,
                f"✅ **Extraídos `{len(extracted)}` archivos en `/ls`:** `{safe_code(dest.name, 48)}`\n"
                "Usa `/ls` para verlos, comprimirlos o enviarlos.",
            )
        except Exception as exc:
            await safe_edit_text(wait, f"❌ Error extrayendo archivo: `{safe_code(exc, 240)}`")
        finally:
            shutil.rmtree(tmp_dl, ignore_errors=True)

    @app.on_message(filters.command("leech"))
    async def cmd_leech(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text("Uso: `/leech <url o magnet:?>`")
            return
        url = parts[1].strip()
        opts = await _load_user_opts(message.from_user.id)
        host = identify_file_host(url)
        if host in {"mega", "gofile"}:
            try:
                folder = await expand_host_folder(url, config.bin_dir)
            except HostLinkError as exc:
                await safe_reply_text(message, f"⚠️ {safe_code(exc, 240)}")
                return
            except Exception:
                folder = None
            if folder and len(folder.items) > 1:
                wait_fld = await message.reply_text("📂 **Carpeta detectada; cargando selección...**")
                await _present_host_folder(
                    wait_fld,
                    message.from_user.id,
                    _user_label(message),
                    message.chat.id,
                    opts,
                    url,
                    folder,
                )
                return
            if folder and len(folder.items) == 1:
                only = folder.items[0]
                url = only.url
                url_fname = only.name
                is_doc_url = is_non_video_file(only.name, only.url)
                preserve = True
            else:
                is_doc_url = is_non_video_file("", url)
                url_fname = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]).strip() if is_doc_url else ""
                preserve = False
        else:
            is_doc_url = is_non_video_file("", url)
            url_fname = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]).strip() if is_doc_url else ""
            preserve = False
        if is_doc_url:
            opts.send_as_document = True
        job_id = secrets.token_hex(4)
        status_msg = await message.reply_text(f"⏳ **Encolando Leech (`{job_id}`)...**")
        job = CompressionJob(
            job_id=job_id,
            user_id=message.from_user.id,
            user_label=_user_label(message),
            chat_id=message.chat.id,
            status_message=status_msg,
            filename=url_fname or "descarga_leech.mp4",
            preserve_filename=preserve,
            options=opts,
            source_url=url,
            action_kind="leech",
            dedup_key=make_canonical_item_key(url),
        )
        pos = await queue_mgr.enqueue(job)
        await status_msg.edit_text(f"📥 **Leech en cola (`#{pos}`)** · Trabajo `{job_id}`")

    async def _present_video_menu(message: Message, media: Any, fname: str, fsize: int) -> None:
        assert message.from_user is not None
        opts = await _load_user_opts(message.from_user.id)
        u = await db.get_user(message.from_user.id)

        if u and u.auto_mode:
            job_id = secrets.token_hex(4)
            st_msg = await safe_reply_text(message, f"⚡ **Modo Lotes:** encolando `{safe_code(fname, 40)}`...")
            job = CompressionJob(
                job_id=job_id,
                user_id=message.from_user.id,
                user_label=_user_label(message),
                chat_id=message.chat.id,
                status_message=st_msg,
                filename=fname,
                options=opts,
                source_message=message,
                expected_size=fsize,
                action_kind="compress",
            )
            pos = await queue_mgr.enqueue(job)
            await safe_edit_text(
                st_msg,
                f"⚡ **Encolado en Modo Lotes (`#{pos}`)**\n• `{safe_code(fname, 44)}` (`{human_size(fsize)}`)\n• Preset: `{opts.summary_tag()}`",
            )
            return

        job_id = secrets.token_hex(4)
        pending_compress[job_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "source_message": message,
            "local_input_path": None,
            "filename": fname,
            "expected_size": fsize,
            "options": opts,
        }
        await safe_reply_text(
            message,
            f"🎛️ **Opciones de Compresión**\n"
            f"`{DIVIDER}`\n"
            f"├ **Archivo:** `{safe_code(fname, 48)}`\n"
            f"├ **Tamaño:** `{human_size(fsize)}`\n"
            f"└ **Config:** `{opts.summary_tag()}`",
            reply_markup=build_compress_options_keyboard(job_id, opts),
        )

    @app.on_message(filters.video | filters.document | filters.animation)
    async def on_media_message(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        media = message.video or message.document or message.animation
        if not media:
            return
        fname = getattr(media, "file_name", None) or "video.mp4"
        fsize = int(getattr(media, "file_size", 0) or 0)

        if message.document and fname.lower().endswith(".torrent"):
            assert message.from_user is not None
            dl_dir = config.work_dir / f"tor_{secrets.token_hex(3)}"
            dl_dir.mkdir(parents=True, exist_ok=True)
            tor_path = Path(await app.download_media(message, file_name=str(dl_dir / fname)))
            opts = await _load_user_opts(message.from_user.id)
            job_id = secrets.token_hex(4)
            st_msg = await message.reply_text(f"🧲 **Torrent recibido (`{job_id}`)** · Encolando...")
            job = CompressionJob(
                job_id=job_id,
                user_id=message.from_user.id,
                user_label=_user_label(message),
                chat_id=message.chat.id,
                status_message=st_msg,
                filename=fname,
                options=opts,
                source_url=str(tor_path),
                action_kind="leech",
            )
            await queue_mgr.enqueue(job)
            return

        if message.document and is_archive_file(Path(fname)):
            assert message.from_user is not None
            wait = await safe_reply_text(message, f"🗜️ **Guardando y extrayendo `{safe_code(fname, 40)}` en `/ls`...**")
            dest_arc = config.workspace_dir / fname
            await app.download_media(message, file_name=str(dest_arc))
            try:
                extracted = await extract_archive(
                    dest_arc,
                    config.workspace_dir / Path(fname).stem,
                    config.bin_dir,
                    max_extract_gb=config.max_extract_gb,
                )
                await safe_edit_text(
                    wait,
                    f"✅ **Archivo descomprimido en `/ls`:** `{len(extracted)}` elementos.\nUsa `/ls` para gestionarlos.",
                )
            except Exception as exc:
                await safe_edit_text(wait, f"❌ Error descomprimiendo `{safe_code(fname, 40)}`: `{safe_code(exc, 220)}`")
            return

        await _present_video_menu(message, media, fname, fsize)

    def _series_home_payload(s_job_id: str, ctx: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
        catalog: SeriesCatalog = ctx["catalog"]
        cur_height = int(ctx.get("max_height") or 0)
        cur_action: ActionKind = "compress" if ctx.get("action_kind") == "compress" else "leech"
        defer_upload = bool(ctx.get("defer_upload"))
        season_summary = ", ".join(
            f"T{s.season_number} ({len(s.episodes)})" for s in catalog.seasons[:8]
        )
        if len(catalog.seasons) > 8:
            season_summary += f" (+{len(catalog.seasons) - 8} más)"
        res_lbl = format_series_res_label(cur_height)
        batch_line = (
            "📦 Esperar lote completo → Subir en orden"
            if defer_upload
            else "⚡ Subir cada capítulo al instante"
        )
        year_val = str(ctx.get("year") or getattr(catalog, "year", "") or "").strip()
        rating_val = str(ctx.get("rating") or getattr(catalog, "rating", "") or "").strip()
        meta_bits: list[str] = []
        if year_val:
            meta_bits.append(year_val)
        if rating_val and rating_val != "0":
            meta_bits.append(f"⭐ {rating_val}")
        meta_line = f"├ **Ficha:** `{' · '.join(meta_bits)}`\n" if meta_bits else ""

        q_notes = list(getattr(catalog, "quality_notes", None) or [])
        avail_res = list(getattr(catalog, "available_resolutions", None) or [])
        avail_txt = ", ".join(q_notes[:4]) if q_notes else ", ".join(avail_res[:4])
        avail_line = f"├ **Calidades:** `{safe_code(avail_txt, 68)}`\n" if avail_txt else ""

        sample_b = int(getattr(catalog, "sample_episode_bytes", 0) or 0)
        total_b = int(getattr(catalog, "estimated_total_bytes", 0) or 0)
        if sample_b > 0:
            tot_part = f" · ~{human_size(total_b)} total" if total_b > 0 else ""
            weight_line = f"├ **Peso aprox.:** `~{human_size(sample_b)}/cap{tot_part}`\n"
        else:
            weight_line = ""

        txt = (
            f"📺 **Serie Detectada**\n"
            f"`{DIVIDER}`\n"
            f"├ **Serie:** `{safe_code(catalog.series_title, 56, fallback='Serie')}`\n"
            f"{meta_line}"
            f"├ **Temporadas:** `{len(catalog.seasons)}` (`{safe_code(season_summary, 72)}`)\n"
            f"├ **Capítulos:** `{catalog.total_episodes}` · **Descarga:** `{res_lbl}`\n"
            f"{avail_line}"
            f"{weight_line}"
            f"├ **Entrega:** `{batch_line}`\n"
            f"└ **Ajusta opciones, re-escanea o elige temporada:**"
        )
        kb = build_series_seasons_keyboard(
            s_job_id,
            catalog,
            max_height=cur_height,
            action_kind=cur_action,
            defer_upload=defer_upload,
        )
        return txt, kb

    def _series_season_payload(
        s_job_id: str,
        ctx: dict[str, Any],
        season_num: int,
        page: int = 0,
    ) -> tuple[str, InlineKeyboardMarkup] | None:
        catalog: SeriesCatalog = ctx["catalog"]
        season = next((s for s in catalog.seasons if s.season_number == season_num), None)
        if not season:
            return None
        cur_height = int(ctx.get("max_height") or 0)
        cur_action: ActionKind = "compress" if ctx.get("action_kind") == "compress" else "leech"
        defer_upload = bool(ctx.get("defer_upload"))
        select_mode = bool(ctx.get("select_mode"))
        selected_map: dict[int, set[int]] = ctx.setdefault("selected_by_season", {})
        sel_indices = {i for i in selected_map.get(season_num, set()) if 0 <= i < len(season.episodes)}
        selected_map[season_num] = sel_indices
        res_lbl = format_series_res_label(cur_height)
        mode_lbl = "Comprimir" if cur_action == "compress" else "Leech (Sin recodificar)"
        batch_lbl = "Esperar lote → Subir en orden" if defer_upload else "Subir al instante"
        sel_summary = ""
        if sel_indices:
            tags = ", ".join(season.episodes[i].episode_label for i in sorted(sel_indices)[:12])
            if len(sel_indices) > 12:
                tags += f" (+{len(sel_indices) - 12})"
            sel_summary = f"├ **Elegidos ({len(sel_indices)}):** `{tags}`\n"
        fmt_sample = season.episodes[0].formatted_filename("mp4") if season.episodes else "Serie.mp4"
        txt = (
            f"📂 **{safe_code(catalog.series_title, 48, fallback='Serie')} · Temporada {season.season_number}**\n"
            f"`{DIVIDER}`\n"
            f"├ **Capítulos disponibles:** `{len(season.episodes)}`\n"
            f"{sel_summary}"
            f"├ **Resolución:** `{res_lbl}` · **Modo:** `{mode_lbl}`\n"
            f"├ **Entrega:** `{batch_lbl}`\n"
            f"└ **Formato:** `{safe_code(fmt_sample, 54)}`"
        )
        kb = build_series_episodes_keyboard(
            s_job_id,
            season,
            page=page,
            max_height=cur_height,
            action_kind=cur_action,
            select_mode=select_mode,
            selected_indices=sel_indices,
            defer_upload=defer_upload,
        )
        return txt, kb

    async def _enqueue_series_episodes(
        summary_msg: Message,
        ctx: dict[str, Any],
        episodes: list[SeriesEpisode],
        *,
        title_label: str,
    ) -> list[int]:
        catalog: SeriesCatalog = ctx["catalog"]
        cur_height = int(ctx.get("max_height") or 0)
        cur_action: ActionKind = "compress" if ctx.get("action_kind") == "compress" else "leech"
        defer_upload = bool(ctx.get("defer_upload")) and len(episodes) > 1
        max_h_arg = cur_height if cur_height > 0 else None
        res_tag = f" · `{cur_height}p`" if max_h_arg else ""
        mode_lbl = "Comprimir" if cur_action == "compress" else "Leech"

        batch_id = f"b_{secrets.token_hex(4)}" if defer_upload else ""
        if batch_id:
            queue_mgr.register_batch(
                batch_id,
                user_id=ctx["user_id"],
                chat_id=ctx["chat_id"],
                title=catalog.series_title,
                total_count=len(episodes),
                summary_message=summary_msg,
            )

        queued_positions: list[int] = []
        poster_url = str(ctx.get("poster_url") or "")
        overview = str(ctx.get("overview") or "")
        year = str(ctx.get("year") or "")
        rating = str(ctx.get("rating") or "")
        source_site = str(ctx.get("source_site") or "")
        for idx, ep in enumerate(episodes):
            sub_id = secrets.token_hex(4)
            target_name = ep.formatted_filename("mp4")
            ep_meta = {
                "title": catalog.series_title,
                "season": int(ep.season or 1),
                "episode": int(ep.episode or 0),
                "year": year,
                "rating": rating,
                "overview": overview,
                "source_site": source_site,
            }
            pos = await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=None,
                    filename=target_name,
                    preserve_filename=True,
                    options=ctx["options"],
                    source_url=ep.url,
                    download_max_height=max_h_arg,
                    download_headers=dict(catalog.headers),
                    download_cookies=list(catalog.cookies),
                    action_kind=cur_action,
                    dedup_key=make_canonical_item_key(ep.url),
                    batch_id=batch_id,
                    batch_index=idx,
                    poster_url=poster_url,
                    media_meta=ep_meta,
                )
            )
            queued_positions.append(pos)

        first_name = episodes[0].formatted_filename("mp4")
        last_name = episodes[-1].formatted_filename("mp4")
        if batch_id:
            await safe_edit_text(
                summary_msg,
                f"📦 **{title_label} en Lote Ordenado ({mode_lbl})**\n"
                f"`{DIVIDER}`\n"
                f"├ **Serie:** `{safe_code(catalog.series_title, 48, fallback='Serie')}`\n"
                f"├ **Capítulos en lote:** `{len(queued_positions)}`{res_tag}\n"
                f"├ **Primero:** `{safe_code(first_name, 52)}`\n"
                f"└ **Último:** `{safe_code(last_name, 52)}`\n\n"
                "⏳ Descargando todos los capítulos primero; al terminar se subirán en orden.",
                disable_web_page_preview=True,
            )
        else:
            await safe_edit_text(
                summary_msg,
                f"📥 **{title_label} Encolados ({mode_lbl})**\n"
                f"`{DIVIDER}`\n"
                f"├ **Serie:** `{safe_code(catalog.series_title, 48, fallback='Serie')}`\n"
                f"├ **Capítulos en cola:** `{len(queued_positions)}`{res_tag}\n"
                f"├ **Desde:** `{safe_code(first_name, 52)}`\n"
                f"└ **Hasta:** `{safe_code(last_name, 52)}`\n\n"
                "⏳ Iré publicando el progreso conforme inicie cada capítulo.",
                disable_web_page_preview=True,
            )
        return queued_positions

    async def _present_series_catalog(
        wait_msg: Message,
        user_id: int,
        user_label: str,
        chat_id: int,
        opts: CompressionOptions,
        catalog: SeriesCatalog,
        source_url: str = "",
        *,
        poster_url: str = "",
        overview: str = "",
        year: str = "",
        rating: str = "",
        source_site: str = "",
    ) -> None:
        s_job_id = secrets.token_hex(4)
        pending_series[s_job_id] = {
            "user_id": user_id,
            "user_label": user_label,
            "chat_id": chat_id,
            "source_url": source_url or catalog.series_url,
            "panel_message": wait_msg,
            "options": opts,
            "catalog": catalog,
            "max_height": 0,
            "action_kind": "leech",
            "select_mode": False,
            "selected_by_season": {},
            "defer_upload": False,
            "poster_url": poster_url,
            "overview": overview,
            "year": year,
            "rating": rating,
            "source_site": source_site,
        }
        txt, kb = _series_home_payload(s_job_id, pending_series[s_job_id])
        await safe_edit_text(
            wait_msg,
            txt,
            reply_markup=kb,
            disable_web_page_preview=True,
        )

    def _folder_has_videos(folder: HostFolder) -> bool:
        return any(not is_non_video_file(it.name, it.url) for it in folder.items)

    def _folder_payload(f_job_id: str, ctx: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
        folder: HostFolder = ctx["folder"]
        page = int(ctx.get("page") or 0)
        selected: set[int] = ctx.setdefault("selected", set())
        selected = {i for i in selected if 0 <= i < len(folder.items)}
        ctx["selected"] = selected
        has_videos = bool(ctx.get("has_videos"))
        cur_action = "compress" if (has_videos and ctx.get("action_kind") == "compress") else "leech"
        defer_upload = bool(ctx.get("defer_upload"))
        split_mb = int(getattr(ctx["options"], "split_parts_mb", 0) or 0)
        host_lbl = folder.host.upper()
        sel_bytes = sum(folder.items[i].size for i in selected)
        sel_line = (
            f"├ **Elegidos:** `{len(selected)}` (`{human_size(sel_bytes)}`)\n"
            if selected
            else ""
        )
        skip_line = (
            f"├ **Omitidos/Anidados:** `{folder.skipped}`\n"
            if folder.skipped > 0
            else ""
        )
        mode_lbl = "Comprimir videos (otros en Leech)" if cur_action == "compress" else "Leech directo"
        batch_lbl = "Esperar lote → En orden" if defer_upload else "Subir cada archivo al instante"
        parts_line = (
            f"├ **Partes al vuelo:** `{format_parts_mode_label(split_mb)}`\n"
            if (has_videos and cur_action == "compress")
            else ""
        )
        txt = (
            f"📂 **Carpeta {host_lbl} Detectada**\n"
            f"`{DIVIDER}`\n"
            f"├ **Carpeta:** `{safe_code(folder.title, 48, fallback='Carpeta')}`\n"
            f"├ **Archivos:** `{len(folder.items)}` · **Total:** `{human_size(folder.total_size)}`\n"
            f"{skip_line}"
            f"{sel_line}"
            f"├ **Modo:** `{mode_lbl}`\n"
            f"{parts_line}"
            f"├ **Entrega:** `{batch_lbl}`\n"
            f"└ **Marca archivos específicos o encola todos:**"
        )
        kb = build_host_folder_keyboard(
            f_job_id,
            folder,
            page=page,
            selected_indices=selected,
            action_kind=cur_action,
            split_parts_mb=split_mb,
            defer_upload=defer_upload,
            has_videos=has_videos,
        )
        return txt, kb

    async def _present_host_folder(
        wait_msg: Message,
        user_id: int,
        user_label: str,
        chat_id: int,
        opts: CompressionOptions,
        source_url: str,
        folder: HostFolder,
    ) -> None:
        if len(pending_folders) > 80:
            for old_k in list(pending_folders.keys())[:20]:
                pending_folders.pop(old_k, None)
        f_job_id = secrets.token_hex(4)
        pending_folders[f_job_id] = {
            "user_id": user_id,
            "user_label": user_label,
            "chat_id": chat_id,
            "url": source_url,
            "folder": folder,
            "options": opts,
            "page": 0,
            "selected": set(),
            "action_kind": "leech",
            "defer_upload": False,
            "has_videos": _folder_has_videos(folder),
        }
        txt, kb = _folder_payload(f_job_id, pending_folders[f_job_id])
        await safe_edit_text(
            wait_msg,
            txt,
            reply_markup=kb,
            disable_web_page_preview=True,
        )

    async def _enqueue_folder_items(
        summary_msg: Message,
        ctx: dict[str, Any],
        items: list[HostFolderItem],
    ) -> list[int]:
        folder: HostFolder = ctx["folder"]
        has_videos = bool(ctx.get("has_videos"))
        want_compress = has_videos and ctx.get("action_kind") == "compress"
        defer_upload = bool(ctx.get("defer_upload")) and len(items) > 1
        base_opts: CompressionOptions = ctx["options"]

        batch_id = f"b_{secrets.token_hex(4)}" if defer_upload else ""
        if batch_id:
            queue_mgr.register_batch(
                batch_id,
                user_id=ctx["user_id"],
                chat_id=ctx["chat_id"],
                title=folder.title or folder.host.upper(),
                total_count=len(items),
                summary_message=summary_msg,
            )

        positions: list[int] = []
        for idx, item in enumerate(items):
            sub_id = secrets.token_hex(4)
            is_doc = is_non_video_file(item.name, item.url)
            item_action: ActionKind = "compress" if (want_compress and not is_doc) else "leech"
            item_opts = CompressionOptions.from_saved_dict(
                base_opts.to_dict(),
                watermark_text=base_opts.watermark_text,
                watermark_pos=base_opts.watermark_pos,
                send_as_document=True if is_doc else base_opts.send_as_document,
            )
            clean_name = "".join(
                c if c.isalnum() or c in " -_.()[]" else "_" for c in (item.name or f"archivo_{idx + 1}")
            ).strip(" .") or f"archivo_{idx + 1}"
            pos = await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=None,
                    filename=clean_name[:120],
                    preserve_filename=True,
                    options=item_opts,
                    source_url=item.url,
                    expected_size=max(0, int(item.size or 0)),
                    action_kind=item_action,
                    expect_video=not is_doc,
                    dedup_key=make_canonical_item_key(item.url),
                    batch_id=batch_id,
                    batch_index=idx,
                )
            )
            positions.append(pos)

        total_sz = sum(max(0, int(i.size or 0)) for i in items)
        mode_lbl = "Comprimir + Leech" if want_compress else "Leech"
        first_nm = items[0].name if items else "archivo"
        last_nm = items[-1].name if items else "archivo"
        if batch_id:
            await safe_edit_text(
                summary_msg,
                f"📦 **Carpeta {folder.host.upper()} en Lote Ordenado ({mode_lbl})**\n"
                f"`{DIVIDER}`\n"
                f"├ **Carpeta:** `{safe_code(folder.title, 48, fallback='Carpeta')}`\n"
                f"├ **Archivos en lote:** `{len(positions)}` (`{human_size(total_sz)}`)\n"
                f"├ **Primero:** `{safe_code(first_nm, 52)}`\n"
                f"└ **Último:** `{safe_code(last_nm, 52)}`\n\n"
                "⏳ Descargando todos los archivos primero; al terminar se entregarán en orden.",
                disable_web_page_preview=True,
            )
        else:
            await safe_edit_text(
                summary_msg,
                f"📥 **Carpeta {folder.host.upper()} Encolada ({mode_lbl})**\n"
                f"`{DIVIDER}`\n"
                f"├ **Carpeta:** `{safe_code(folder.title, 48, fallback='Carpeta')}`\n"
                f"├ **Archivos en cola:** `{len(positions)}` (`{human_size(total_sz)}`)\n"
                f"├ **Primero:** `{safe_code(first_nm, 52)}`\n"
                f"└ **Último:** `{safe_code(last_nm, 52)}`\n\n"
                "⏳ Iré publicando el progreso conforme inicie cada archivo.",
                disable_web_page_preview=True,
            )
        return positions

    async def _analyze_and_present_url(
        anchor_msg: Message,
        url: str,
        user_id: int,
        user_label: str,
        chat_id: int,
        opts: CompressionOptions,
        wait_msg: Message | None = None,
        hint_meta: dict[str, Any] | None = None,
    ) -> None:
        meta_hint = dict(hint_meta or {})
        likely_series = (
            (is_likely_series_url(url) or is_compucalitv_series_url(url))
            and not is_torrent_url(url)
            and not is_animeyt_url(url)
            and not is_non_video_file("", url)
        )
        if wait_msg is None:
            wait = await anchor_msg.reply_text(
                "🔎 **Analizando serie, temporadas y capítulos...**"
                if likely_series
                else "🔎 **Analizando enlace...**"
            )
        else:
            wait = wait_msg
            await safe_edit_text(
                wait,
                "🔎 **Analizando serie, temporadas y capítulos...**"
                if likely_series
                else "🔎 **Analizando enlace...**",
            )

        if likely_series:
            with contextlib.suppress(Exception):
                catalog = await extract_series_catalog(url, bin_dir=config.bin_dir)
                if catalog and catalog.seasons:
                    await _present_series_catalog(
                        wait,
                        user_id,
                        user_label,
                        chat_id,
                        opts,
                        catalog,
                        source_url=url,
                        poster_url=str(meta_hint.get("poster_url") or getattr(catalog, "poster_url", "") or ""),
                        overview=str(meta_hint.get("overview") or getattr(catalog, "overview", "") or ""),
                        year=str(meta_hint.get("year") or getattr(catalog, "year", "") or ""),
                        rating=str(meta_hint.get("rating") or getattr(catalog, "rating", "") or ""),
                        source_site=str(
                            meta_hint.get("source_site")
                            or ("compucalitv" if is_compucalitv_url(url) else "")
                        ),
                    )
                    return

        if is_compucalitv_url(url) and fetch_compucalitv_post is not None:
            pt_ccv, _ = parse_compucalitv_url(url)
            if pt_ccv not in {"movies", "episodes"}:
                ccv_post = None
                with contextlib.suppress(Exception):
                    ccv_post = await fetch_compucalitv_post(url)
                if ccv_post is None:
                    await safe_edit_text(
                        wait,
                        "⚠️ **No se pudo obtener la ficha desde CompucaliTV.**\n"
                        "La entrada puede no existir o el sitio devolvió un error temporal.",
                        disable_web_page_preview=True,
                    )
                    return
                if not meta_hint.get("poster_url") and getattr(ccv_post, "poster_url", ""):
                    meta_hint["poster_url"] = ccv_post.poster_url
                if not meta_hint.get("overview") and getattr(ccv_post, "overview", ""):
                    meta_hint["overview"] = ccv_post.overview
                if not meta_hint.get("year") and getattr(ccv_post, "year", ""):
                    meta_hint["year"] = ccv_post.year
                if not meta_hint.get("rating") and getattr(ccv_post, "rating", ""):
                    meta_hint["rating"] = ccv_post.rating
                meta_hint.setdefault("source_site", "compucalitv")

                if ccv_post.episodes:
                    with contextlib.suppress(Exception):
                        ccv_catalog = await extract_series_catalog(ccv_post.url, bin_dir=config.bin_dir)
                        if ccv_catalog and ccv_catalog.seasons:
                            await _present_series_catalog(
                                wait,
                                user_id,
                                user_label,
                                chat_id,
                                opts,
                                ccv_catalog,
                                source_url=url,
                                poster_url=str(meta_hint.get("poster_url") or ""),
                                overview=str(meta_hint.get("overview") or ""),
                                year=str(meta_hint.get("year") or ""),
                                rating=str(meta_hint.get("rating") or ""),
                                source_site="compucalitv",
                            )
                            return

                if (
                    ccv_post.post_type in {"tvshows", "animes"}
                    and not ccv_post.downloads
                    and not ccv_post.player_sources
                ):
                    meta_bits: list[str] = []
                    if meta_hint.get("year"):
                        meta_bits.append(str(meta_hint["year"]))
                    if meta_hint.get("rating") and str(meta_hint["rating"]) != "0":
                        meta_bits.append(f"⭐ {meta_hint['rating']}")
                    meta_line = f"├ **Ficha:** `{' · '.join(meta_bits)}`\n" if meta_bits else ""
                    await safe_edit_text(
                        wait,
                        f"📺 **Serie sin capítulos ni enlaces en CompucaliTV**\n"
                        f"`{DIVIDER}`\n"
                        f"├ **Título:** `{safe_code(ccv_post.title, 56, fallback='Serie')}`\n"
                        f"{meta_line}"
                        f"├ **Estado:** `CompucaliTV aún no tiene episodios ni enlaces indexados para esta serie.`\n"
                        f"└ Prueba buscarla en **AnimeYT** (`/anime`) o inténtalo más tarde.",
                        disable_web_page_preview=True,
                    )
                    return

        if is_animeyt_url(url) and fetch_animeyt_post is not None:
            with contextlib.suppress(Exception):
                ayt_post = await fetch_animeyt_post(url, follow_single_movie=True)
                if ayt_post is not None:
                    if not meta_hint.get("poster_url") and getattr(ayt_post, "poster_url", ""):
                        meta_hint["poster_url"] = ayt_post.poster_url
                    if not meta_hint.get("overview") and getattr(ayt_post, "overview", ""):
                        meta_hint["overview"] = ayt_post.overview
                    if not meta_hint.get("year") and getattr(ayt_post, "year", ""):
                        meta_hint["year"] = ayt_post.year
                    meta_hint.setdefault("source_site", "animeyt")
                if (
                    ayt_post is not None
                    and ayt_post.episodes
                    and not ayt_post.player_sources
                    and not ayt_post.downloads
                    and build_animeyt_series_catalog is not None
                ):
                    ayt_catalog = build_animeyt_series_catalog(ayt_post)
                    if ayt_catalog and ayt_catalog.seasons:
                        await _present_series_catalog(
                            wait,
                            user_id,
                            user_label,
                            chat_id,
                            opts,
                            ayt_catalog,
                            source_url=url,
                            poster_url=str(meta_hint.get("poster_url") or ""),
                            overview=str(meta_hint.get("overview") or ""),
                            year=str(meta_hint.get("year") or ""),
                            rating=str(meta_hint.get("rating") or ""),
                            source_site="animeyt",
                        )
                        return

        try:
            probe: UrlProbeResult = await probe_url_info(url, config.bin_dir)
        except HostLinkError as exc:
            await safe_edit_text(wait, f"⚠️ {safe_code(exc, 240)}")
            return
        except ValueError as exc:
            await safe_edit_text(wait, f"⚠️ Enlace inválido: `{safe_code(exc, 200)}`")
            return

        if getattr(probe, "folder", None) is not None and probe.folder.items:
            await _present_host_folder(
                wait,
                user_id,
                user_label,
                chat_id,
                opts,
                url,
                probe.folder,
            )
            return

        chapters: list[DetectedChapter] = []
        headers: dict[str, str] = dict(probe.headers)
        cookies: list[dict[str, Any]] = list(probe.cookies)
        chosen_url = probe.url
        is_non_video = bool(
            probe.is_non_video or is_non_video_file(probe.filename or probe.title, chosen_url or url)
        )

        if (
            not probe.is_direct_file
            and not is_non_video
            and not probe.qualities
            and not probe.rescued_by_playwright
            and not is_torrent_url(url)
        ):
            if not likely_series:
                with contextlib.suppress(Exception):
                    catalog = await extract_series_catalog(url, bin_dir=config.bin_dir)
                    if catalog and catalog.total_episodes > 1:
                        await _present_series_catalog(
                            wait, user_id, user_label, chat_id, opts, catalog, source_url=url
                        )
                        return

            with contextlib.suppress(Exception):
                sniff = await sniff_web_media(url, bin_dir=config.bin_dir)
                headers = sniff.headers or headers
                cookies = sniff.cookies or cookies
                chapters = sniff.chapters
                if sniff.media_urls:
                    chosen_url = sniff.media_urls[0]
                    re_probe = await probe_url_info(chosen_url, config.bin_dir)
                    if re_probe.qualities or re_probe.is_direct_file or re_probe.duration > 0:
                        re_probe.title = sniff.title or re_probe.title or probe.title
                        probe = re_probe
                    else:
                        probe.url = chosen_url
                        probe.title = sniff.title or probe.title
                    headers = headers or dict(probe.headers)
                    cookies = cookies or list(probe.cookies)
                    is_non_video = bool(
                        probe.is_non_video or is_non_video_file(probe.filename or probe.title, chosen_url or url)
                    )

        job_id = secrets.token_hex(4)
        audio_tracks = list(getattr(probe, "audio_tracks", []) or [])
        default_audio_lang = audio_tracks[0].lang_code if len(audio_tracks) > 1 else ""
        resolved_fname = probe.filename or probe.title or "video_url"
        pending_urls[job_id] = {
            "user_id": user_id,
            "user_label": user_label,
            "chat_id": chat_id,
            "url": chosen_url,
            "page_url": url,
            "title": probe.title or resolved_fname,
            "filename": resolved_fname,
            "is_non_video": is_non_video,
            "is_direct_file": bool(probe.is_direct_file),
            "extractor_key": probe.extractor_key,
            "duration": probe.duration,
            "is_live": probe.is_live,
            "headers": headers,
            "cookies": cookies,
            "chapters": chapters,
            "audio_tracks": audio_tracks,
            "audio_lang": default_audio_lang,
            "options": opts,
            "dedup_key": make_canonical_item_key(url, probe.media_id, probe.extractor_key),
            "poster_url": str(getattr(probe, "poster_url", "") or meta_hint.get("poster_url") or ""),
            "overview": str(getattr(probe, "overview", "") or meta_hint.get("overview") or ""),
            "year": str(getattr(probe, "year", "") or meta_hint.get("year") or ""),
            "rating": str(meta_hint.get("rating") or ""),
            "source_site": str(meta_hint.get("source_site") or probe.extractor_key or ""),
        }

        if is_non_video:
            size_only_txt = human_size(probe.direct_size) if probe.direct_size > 0 else "N/D"
            await safe_edit_text(
                wait,
                f"📦 **Archivo Detectado**\n"
                f"`{DIVIDER}`\n"
                f"├ **Archivo:** `{safe_code(resolved_fname, 64, fallback='archivo')}`\n"
                f"├ **Peso:** `{size_only_txt}` · **Envío:** `Documento`\n"
                f"└ **Confirma la descarga directa (Leech):**",
                reply_markup=build_url_quality_keyboard(
                    job_id,
                    [],
                    is_non_video=True,
                ),
                disable_web_page_preview=True,
            )
            return

        dur_txt = human_duration(probe.duration) if probe.duration > 0 else ("EN DIRECTO 🔴" if probe.is_live else "N/D")
        size_txt = f" · `{human_size(probe.direct_size)}`" if probe.direct_size > 0 else ""
        audio_line = (
            f"├ **Pistas de audio:** `{', '.join(t.label for t in audio_tracks[:6])}`\n"
            if len(audio_tracks) > 1
            else ""
        )
        await safe_edit_text(
            wait,
            f"🌐 **Enlace Detectado**\n"
            f"`{DIVIDER}`\n"
            f"├ **Título:** `{safe_code(probe.title, 52, fallback='video_url')}`\n"
            f"├ **Duración:** `{dur_txt}`{size_txt}\n"
            f"{audio_line}"
            f"└ **Elige calidad y acción:**",
            reply_markup=build_url_quality_keyboard(
                job_id,
                probe.qualities,
                has_chapters=bool(chapters),
                audio_tracks=audio_tracks,
                selected_audio_lang=default_audio_lang,
                split_parts_mb=getattr(opts, "split_parts_mb", 0),
            ),
            disable_web_page_preview=True,
        )

    def _format_search_summary(
        query_text: str,
        results: list[CompucaliSearchResult],
        active_filter: str,
        page: int = 0,
        per_page: int = 6,
    ) -> str:
        filtered = results if active_filter == "all" else [r for r in results if r.post_type == active_filter]
        total = len(filtered)
        total_pages = max(1, (total + per_page - 1) // per_page)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * per_page
        page_items = filtered[start : start + per_page]
        type_lbl = {"all": "Todo", "movies": "Películas", "tvshows": "Series", "animes": "Animes"}.get(active_filter, "Todo")
        lines = [
            f"🔎 **Buscador CompucaliTV**",
            f"`{DIVIDER}`",
            f"├ **Consulta:** `{safe_code(query_text, 48)}`",
            f"├ **Filtro:** `{type_lbl}` · **Resultados:** `{total}`",
            "└ **Selecciona un título para ver calidades y descargar:**",
        ]
        for idx, item in enumerate(page_items, start=start + 1):
            meta_parts = []
            if item.rating and item.rating != "0":
                meta_parts.append(f"⭐ {item.rating}")
            if item.runtime_min > 0:
                meta_parts.append(f"{item.runtime_min}m")
            meta_s = f" ({' · '.join(meta_parts)})" if meta_parts else ""
            lines.append(f"`{idx}.` `{safe_code(item.title, 52)}`{meta_s}")
        return "\n".join(lines)

    async def _run_compucali_search(message: Message, query_text: str) -> None:
        assert message.from_user is not None
        clean_q = " ".join(query_text.split()).strip()
        if len(clean_q) < 2:
            await safe_reply_text(message, "⚠️ Escribe al menos 2 caracteres para buscar en CompucaliTV.")
            return
        wait = await safe_reply_text(message, f"🔎 **Buscando `{safe_code(clean_q, 48)}` en CompucaliTV...**")
        results = await search_compucalitv(clean_q, limit=18)
        if not results:
            await safe_edit_text(
                wait,
                f"❌ No encontré resultados en CompucaliTV para `{safe_code(clean_q, 48)}`.\n"
                "Prueba con una palabra clave más corta o el título original.",
            )
            return
        if len(pending_searches) > 80:
            for old_k in list(pending_searches.keys())[:20]:
                pending_searches.pop(old_k, None)
        search_id = secrets.token_hex(4)
        pending_searches[search_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "query": clean_q,
            "results": results,
            "filter": "all",
            "page": 0,
        }
        await safe_edit_text(
            wait,
            _format_search_summary(clean_q, results, "all"),
            reply_markup=build_compucali_search_keyboard(search_id, results, active_filter="all", page=0),
            disable_web_page_preview=True,
        )

    def _format_unified_search_summary(
        query_text: str,
        items: list[UnifiedSearchItem],
        active_source: str = "all",
        page: int = 0,
        per_page: int = 6,
    ) -> str:
        filtered = items if active_source == "all" else [it for it in items if it.source_site == active_source]
        total = len(filtered)
        total_pages = max(1, (total + per_page - 1) // per_page)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * per_page
        page_items = filtered[start : start + per_page]
        src_lbl = {"all": "Todo (Cine y Anime)", "compucalitv": "CompucaliTV", "animeyt": "AnimeYT"}.get(active_source, "Todo")
        lines = [
            "🔎 **Buscador Unificado**",
            f"`{DIVIDER}`",
            f"├ **Consulta:** `{safe_code(query_text, 48)}`",
            f"├ **Fuente:** `{src_lbl}` · **Resultados:** `{total}`",
            "└ **Selecciona un título para ver calidades o capítulos:**",
        ]
        for idx, item in enumerate(page_items, start=start + 1):
            meta_parts: list[str] = [item.site_label]
            if item.year:
                meta_parts.append(item.year)
            if item.rating and item.rating != "0":
                meta_parts.append(f"⭐ {item.rating}")
            lines.append(f"`{idx}.` {item.site_badge} `{safe_code(item.title, 48)}` ({' · '.join(meta_parts)})")
        return "\n".join(lines)

    async def _run_unified_search(message: Message, query_text: str) -> None:
        assert message.from_user is not None
        clean_q = " ".join(query_text.split()).strip()
        if len(clean_q) < 2:
            await safe_reply_text(message, "⚠️ Escribe al menos 2 caracteres para buscar.")
            return
        wait = await safe_reply_text(
            message,
            f"🔎 **Buscando `{safe_code(clean_q, 48)}` en CompucaliTV y AnimeYT...**",
        )
        items = await search_unified(clean_q, source="all", limit=24)
        if not items:
            await safe_edit_text(
                wait,
                f"❌ No encontré resultados para `{safe_code(clean_q, 48)}` en CompucaliTV ni AnimeYT.\n"
                "Prueba con una palabra clave más corta o el título original.",
            )
            return
        if len(pending_unified_searches) > 80:
            for old_k in list(pending_unified_searches.keys())[:20]:
                pending_unified_searches.pop(old_k, None)
        search_id = secrets.token_hex(4)
        pending_unified_searches[search_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "query": clean_q,
            "items": items,
            "source": "all",
            "page": 0,
        }
        await safe_edit_text(
            wait,
            _format_unified_search_summary(clean_q, items, "all", page=0),
            reply_markup=build_unified_search_keyboard(search_id, items, active_source="all", page=0),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command(["buscar", "search", "compucali", "pelicula"]))
    async def cmd_buscar(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            awaiting_search_users.add(message.from_user.id)
            await safe_reply_text(
                message,
                "🔎 **Buscador Unificado (CompucaliTV + AnimeYT)**\n"
                f"`{DIVIDER}`\n"
                "Envíame ahora el **nombre de la película, serie o anime** que quieres buscar "
                "(o usa `/buscar nombre`, `/cancel` para cancelar).",
            )
            return
        awaiting_search_users.discard(message.from_user.id)
        await _run_unified_search(message, parts[1].strip())

    def _format_anime_search_summary(
        query_text: str,
        results: list[AnimeYTSearchResult],
        page: int = 0,
        per_page: int = 6,
    ) -> str:
        total = len(results)
        total_pages = max(1, (total + per_page - 1) // per_page)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * per_page
        page_items = results[start : start + per_page]
        lines = [
            f"🌸 **Buscador AnimeYT**",
            f"`{DIVIDER}`",
            f"├ **Consulta:** `{safe_code(query_text, 48)}`",
            f"├ **Resultados:** `{total}`",
            "└ **Selecciona un anime para ver episodios y descargar:**",
        ]
        for idx, item in enumerate(page_items, start=start + 1):
            meta_parts: list[str] = []
            if getattr(item, "post_type", "") == "pelicula":
                meta_parts.append("Película")
            elif getattr(item, "post_type", "") == "tv":
                meta_parts.append("Serie")
            if getattr(item, "year", ""):
                meta_parts.append(str(item.year))
            meta_s = f" ({' · '.join(meta_parts)})" if meta_parts else ""
            lines.append(f"`{idx}.` `{safe_code(item.title, 52)}`{meta_s}")
        return "\n".join(lines)

    async def _run_anime_search(message: Message, query_text: str) -> None:
        assert message.from_user is not None
        clean_q = " ".join(query_text.split()).strip()
        if len(clean_q) < 2:
            await safe_reply_text(message, "⚠️ Escribe al menos 2 caracteres para buscar en AnimeYT.")
            return
        wait = await safe_reply_text(message, f"🌸 **Buscando `{safe_code(clean_q, 48)}` en AnimeYT...**")
        results = await search_animeyt(clean_q, limit=18)
        if not results:
            await safe_edit_text(
                wait,
                f"❌ No encontré resultados en AnimeYT para `{safe_code(clean_q, 48)}`.\n"
                "Prueba con otra palabra clave o el título original.",
            )
            return
        if len(pending_anime_searches) > 80:
            for old_k in list(pending_anime_searches.keys())[:20]:
                pending_anime_searches.pop(old_k, None)
        search_id = secrets.token_hex(4)
        pending_anime_searches[search_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "query": clean_q,
            "results": results,
            "page": 0,
        }
        await safe_edit_text(
            wait,
            _format_anime_search_summary(clean_q, results, page=0),
            reply_markup=build_animeyt_search_keyboard(search_id, results, page=0),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command(["anime", "animet", "animeyt"]))
    async def cmd_anime(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            awaiting_anime_search_users.add(message.from_user.id)
            await safe_reply_text(
                message,
                "🌸 **Buscador AnimeYT**\n"
                f"`{DIVIDER}`\n"
                "Envíame ahora el **nombre del anime** que quieres buscar "
                "(o usa `/anime nombre`, `/cancel` para cancelar).",
            )
            return
        awaiting_anime_search_users.discard(message.from_user.id)
        await _run_anime_search(message, parts[1].strip())

    @app.on_message(
        filters.text
        & ~filters.command(
            [
                "start", "help", "id", "stats", "queue", "auto", "canal", "canales", "seguir",
                "buscar", "search", "compucali", "pelicula", "anime", "animet", "animeyt",
                "mediainfo", "ss", "setthumb", "delthumb", "setwatermark", "delwatermark",
                "ls", "unzip", "extract", "leech", "live", "admin", "usage", "logs", "update",
                "audit", "users", "adduser", "deluser", "purge", "cancelall",
                "login", "cancellogin", "logout", "setdump", "restart", "reiniciar", "proxy",
            ]
        )
    )
    async def on_text_message(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        text = (message.text or "").strip()

        m_mag = MAGNET_IN_TEXT_RE.search(text)
        if m_mag and is_magnet_link(m_mag.group(0)):
            awaiting_search_users.discard(message.from_user.id)
            awaiting_anime_search_users.discard(message.from_user.id)
            awaiting_series_selection.pop(message.from_user.id, None)
            magnet = m_mag.group(0)
            opts = await _load_user_opts(message.from_user.id)
            job_id = secrets.token_hex(4)
            st_msg = await message.reply_text(f"🧲 **Magnet encolado (`{job_id}`)**")
            job = CompressionJob(
                job_id=job_id,
                user_id=message.from_user.id,
                user_label=_user_label(message),
                chat_id=message.chat.id,
                status_message=st_msg,
                filename="magnet_descarga.mp4",
                options=opts,
                source_url=magnet,
                action_kind="leech",
                dedup_key=make_canonical_item_key(magnet),
            )
            await queue_mgr.enqueue(job)
            return

        m_url = URL_REGEX.search(text)
        if not m_url:
            uid = message.from_user.id
            if uid in awaiting_series_selection:
                s_job_id, season_num, page = awaiting_series_selection[uid]
                if text.lower() in {"cancel", "cancelar", "salir"}:
                    awaiting_series_selection.pop(uid, None)
                    await safe_reply_text(message, "❌ Selección por texto cancelada.")
                    return
                ctx = pending_series.get(s_job_id)
                if not ctx:
                    awaiting_series_selection.pop(uid, None)
                    await safe_reply_text(message, "⚠️ El panel de serie expiró. Envía el enlace nuevamente.")
                    return
                catalog_obj: SeriesCatalog = ctx["catalog"]
                season_obj = next((s for s in catalog_obj.seasons if s.season_number == season_num), None)
                if not season_obj or not season_obj.episodes:
                    awaiting_series_selection.pop(uid, None)
                    await safe_reply_text(message, "⚠️ Temporada no disponible.")
                    return
                matched_indices, invalid_tokens = parse_series_episode_selection(text, season_obj.episodes)
                if not matched_indices:
                    await safe_reply_text(
                        message,
                        "⚠️ No encontré capítulos válidos en esa lista.\n"
                        "Escribe números o rangos existentes (ej: `1,3,7,9` o `1,3,5-8`, o `cancelar`).",
                    )
                    return
                awaiting_series_selection.pop(uid, None)
                sel_map: dict[int, set[int]] = ctx.setdefault("selected_by_season", {})
                sel_map[season_num] = set(matched_indices)
                ctx["select_mode"] = True
                target_page = matched_indices[0] // 16 if matched_indices else page
                rendered = _series_season_payload(s_job_id, ctx, season_num, page=target_page)
                if rendered is not None:
                    panel_txt, panel_kb = rendered
                    old_panel = ctx.get("panel_message")
                    if old_panel is not None:
                        with contextlib.suppress(Exception):
                            await safe_edit_text(
                                old_panel,
                                panel_txt,
                                reply_markup=panel_kb,
                                disable_web_page_preview=True,
                            )
                    new_panel = await safe_reply_text(
                        message,
                        panel_txt,
                        reply_markup=panel_kb,
                        disable_web_page_preview=True,
                    )
                    ctx["panel_message"] = new_panel
                if invalid_tokens:
                    inv_lbl = ", ".join(invalid_tokens[:8])
                    await safe_reply_text(
                        message,
                        f"✅ Marcados `{len(matched_indices)}` capítulos. Ignorados (no existen): `{safe_code(inv_lbl, 80)}`.",
                    )
                return

            if uid in awaiting_anime_search_users:
                awaiting_anime_search_users.discard(uid)
                await _run_anime_search(message, text)
                return
            if uid in awaiting_search_users:
                awaiting_search_users.discard(uid)
                await _run_unified_search(message, text)
                return
            if (
                getattr(message.chat, "type", None) == ChatType.PRIVATE
                and 2 <= len(text) <= 80
                and not text.startswith("/")
                and text.lower() not in {"hola", "ok", "vale", "si", "sí", "no", "gracias", "buenas"}
            ):
                await _run_unified_search(message, text)
            return

        awaiting_search_users.discard(message.from_user.id)
        awaiting_anime_search_users.discard(message.from_user.id)
        awaiting_series_selection.pop(message.from_user.id, None)
        url = m_url.group(0)
        opts = await _load_user_opts(message.from_user.id)
        await _analyze_and_present_url(
            message,
            url,
            message.from_user.id,
            _user_label(message),
            message.chat.id,
            opts,
        )

    # ──────────────────────── CALLBACKS ────────────────────────

    @app.on_callback_query(filters.regex(r"^ccv:"))
    async def cb_compucali_search(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, search_id = parts[1], parts[2]
        ctx = pending_searches.get(search_id)
        if not ctx:
            await query.answer("Búsqueda expirada. Usa /buscar de nuevo.", show_alert=True)
            return
        if action == "noop":
            await query.answer()
            return
        if action == "cancel":
            pending_searches.pop(search_id, None)
            await safe_edit_text(query.message, "❌ Búsqueda cerrada.")
            await query.answer()
            return
        results: list[CompucaliSearchResult] = ctx["results"]
        if action == "flt" and len(parts) > 3:
            ctx["filter"] = parts[3]
            ctx["page"] = 0
            await safe_edit_text(
                query.message,
                _format_search_summary(ctx["query"], results, ctx["filter"], page=0),
                reply_markup=build_compucali_search_keyboard(
                    search_id, results, active_filter=ctx["filter"], page=0
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pg" and len(parts) > 3 and parts[3].isdigit():
            ctx["page"] = int(parts[3])
            await safe_edit_text(
                query.message,
                _format_search_summary(ctx["query"], results, ctx["filter"], page=ctx["page"]),
                reply_markup=build_compucali_search_keyboard(
                    search_id, results, active_filter=ctx["filter"], page=ctx["page"]
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pick" and len(parts) > 3 and parts[3].isdigit():
            pid = int(parts[3])
            chosen = next((r for r in results if r.post_id == pid), None)
            if chosen is None:
                await query.answer("Resultado no encontrado.", show_alert=True)
                return
            pending_searches.pop(search_id, None)
            await query.answer(f"Abriendo {chosen.title[:32]}...")
            opts = await _load_user_opts(ctx["user_id"])
            await _analyze_and_present_url(
                query.message,
                chosen.url,
                ctx["user_id"],
                ctx["user_label"],
                ctx["chat_id"],
                opts,
                wait_msg=query.message,
                hint_meta={
                    "poster_url": getattr(chosen, "poster_url", ""),
                    "overview": getattr(chosen, "overview", ""),
                    "year": getattr(chosen, "year", ""),
                    "rating": getattr(chosen, "rating", ""),
                    "source_site": "compucalitv",
                },
            )
            return

    @app.on_callback_query(filters.regex(r"^uni:"))
    async def cb_unified_search(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, search_id = parts[1], parts[2]
        ctx = pending_unified_searches.get(search_id)
        if not ctx:
            await query.answer("Búsqueda expirada. Usa /buscar de nuevo.", show_alert=True)
            return
        if action == "noop":
            await query.answer()
            return
        if action == "cancel":
            pending_unified_searches.pop(search_id, None)
            await safe_edit_text(query.message, "❌ Búsqueda cerrada.")
            await query.answer()
            return
        items: list[UnifiedSearchItem] = ctx["items"]
        if action == "flt" and len(parts) > 3:
            ctx["source"] = parts[3]
            ctx["page"] = 0
            await safe_edit_text(
                query.message,
                _format_unified_search_summary(ctx["query"], items, ctx["source"], page=0),
                reply_markup=build_unified_search_keyboard(
                    search_id, items, active_source=ctx["source"], page=0
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pg" and len(parts) > 3 and parts[3].isdigit():
            ctx["page"] = int(parts[3])
            await safe_edit_text(
                query.message,
                _format_unified_search_summary(ctx["query"], items, ctx["source"], page=ctx["page"]),
                reply_markup=build_unified_search_keyboard(
                    search_id, items, active_source=ctx["source"], page=ctx["page"]
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pick" and len(parts) > 3:
            item_id = parts[3]
            chosen = next((it for it in items if it.item_id == item_id), None)
            if chosen is None:
                await query.answer("Resultado no encontrado.", show_alert=True)
                return
            pending_unified_searches.pop(search_id, None)
            await query.answer(f"Abriendo {chosen.title[:32]}...")
            opts = await _load_user_opts(ctx["user_id"])
            await _analyze_and_present_url(
                query.message,
                chosen.url,
                ctx["user_id"],
                ctx["user_label"],
                ctx["chat_id"],
                opts,
                wait_msg=query.message,
                hint_meta={
                    "poster_url": chosen.poster_url,
                    "overview": chosen.overview,
                    "year": chosen.year,
                    "rating": chosen.rating,
                    "source_site": chosen.source_site,
                },
            )
            return

    @app.on_callback_query(filters.regex(r"^ayt:"))
    async def cb_animeyt_search(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, search_id = parts[1], parts[2]
        ctx = pending_anime_searches.get(search_id)
        if not ctx:
            await query.answer("Búsqueda expirada. Usa /anime de nuevo.", show_alert=True)
            return
        if action == "noop":
            await query.answer()
            return
        if action == "cancel":
            pending_anime_searches.pop(search_id, None)
            await safe_edit_text(query.message, "❌ Búsqueda cerrada.")
            await query.answer()
            return
        results: list[AnimeYTSearchResult] = ctx["results"]
        if action == "pg" and len(parts) > 3 and parts[3].isdigit():
            ctx["page"] = int(parts[3])
            await safe_edit_text(
                query.message,
                _format_anime_search_summary(ctx["query"], results, page=ctx["page"]),
                reply_markup=build_animeyt_search_keyboard(
                    search_id, results, page=ctx["page"]
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pick" and len(parts) > 3:
            pid = parts[3]
            chosen = next((r for r in results if r.post_id == pid or r.slug == pid), None)
            if chosen is None:
                await query.answer("Resultado no encontrado.", show_alert=True)
                return
            pending_anime_searches.pop(search_id, None)
            await query.answer(f"Abriendo {chosen.title[:32]}...")
            opts = await _load_user_opts(ctx["user_id"])
            await _analyze_and_present_url(
                query.message,
                chosen.url,
                ctx["user_id"],
                ctx["user_label"],
                ctx["chat_id"],
                opts,
                wait_msg=query.message,
            )
            return

    @app.on_callback_query(filters.regex(r"^menu:"))
    async def cb_menu(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        act = (query.data or "").split(":", 1)[1]
        if act == "buscar":
            awaiting_search_users.add(query.from_user.id)
            await safe_reply_text(
                query.message,
                "🔎 **Buscador Unificado (CompucaliTV + AnimeYT)**\n"
                f"`{DIVIDER}`\n"
                "Envíame ahora el **nombre de la película, serie o anime** que quieres buscar "
                "(o usa `/buscar nombre`, `/cancel` para cancelar).",
            )
            await query.answer("Escribe el nombre a buscar.")
            return
        if act == "animet":
            awaiting_anime_search_users.add(query.from_user.id)
            await safe_reply_text(
                query.message,
                "🌸 **Buscador AnimeYT**\n"
                f"`{DIVIDER}`\n"
                "Envíame ahora el **nombre del anime** que quieres buscar "
                "(o usa `/anime nombre`, `/cancel` para cancelar).",
            )
            await query.answer("Escribe el nombre del anime a buscar.")
            return
        if act == "toggle_auto":
            u = await db.get_user(query.from_user.id)
            nxt = not (u.auto_mode if u else False)
            await db.set_auto_mode(query.from_user.id, nxt)
            await query.message.edit_reply_markup(
                build_main_menu_keyboard(query.from_user.id == config.owner_id, auto_mode=nxt)
            )
            await query.answer(f"Modo Lotes {'ON' if nxt else 'OFF'}")
        elif act == "stats":
            await cmd_stats(_client, query.message)
            await query.answer()
        elif act == "queue":
            await cmd_queue(_client, query.message)
            await query.answer()
        elif act == "help":
            await cmd_help(_client, query.message)
            await query.answer()

    @app.on_callback_query(filters.regex(r"^opt:"))
    async def cb_compress_opt(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            return
        parts = (query.data or "").split(":")
        if len(parts) != 3:
            return
        _, action, job_id = parts
        ctx = pending_compress.get(job_id)
        if not ctx:
            await query.answer("Esta sesión de opciones expiró.", show_alert=True)
            return

        opts: CompressionOptions = ctx["options"]
        if action == "cancel":
            pending_compress.pop(job_id, None)
            await query.message.edit_text("❌ Compresión cancelada.")
            await query.answer()
            return

        if action == "codec":
            order = ["x265", "x264", "av1"]
            opts.codec = order[(order.index(opts.codec) + 1) % len(order)] if opts.codec in order else "x265"
        elif action == "crf":
            order = [22, 24, 26, 28, 30, 32]
            opts.target_mb = 0
            opts.crf = order[(order.index(opts.crf) + 1) % len(order)] if opts.crf in order else 26
        elif action == "res":
            order = ["original", "1080", "720", "480", "360"]
            opts.resolution = order[(order.index(opts.resolution) + 1) % len(order)] if opts.resolution in order else "original"
        elif action == "preset":
            order = ["ultrafast", "veryfast", "fast", "medium", "slow"]
            opts.preset = order[(order.index(opts.preset) + 1) % len(order)] if opts.preset in order else "medium"
        elif action == "audio":
            order = ["aac_128", "aac_96", "opus_96", "copy", "mute"]
            opts.audio_mode = order[(order.index(opts.audio_mode) + 1) % len(order)] if opts.audio_mode in order else "aac_128"
        elif action == "cont":
            opts.container = "mkv" if opts.container == "mp4" else "mp4"
        elif action == "fps":
            order = [0, 30, 24]
            opts.fps_limit = order[(order.index(opts.fps_limit) + 1) % len(order)] if opts.fps_limit in order else 0
        elif action == "doc":
            opts.send_as_document = not opts.send_as_document
            await db.set_send_as_document(ctx["user_id"], opts.send_as_document)
        elif action == "hdr":
            opts.hdr_to_sdr = not opts.hdr_to_sdr
        elif action == "crop":
            opts.auto_crop = not opts.auto_crop
        elif action == "subs":
            opts.burn_subtitles = not opts.burn_subtitles
        elif action == "loud":
            opts.loudnorm = not opts.loudnorm
        elif action == "deband":
            opts.deband = not opts.deband
        elif action == "bloat":
            opts.anti_bloat = not opts.anti_bloat
        elif action == "parts":
            cur_p = int(getattr(opts, "split_parts_mb", 0) or 0)
            opts.split_parts_mb = (
                PART_SIZE_CYCLE[(PART_SIZE_CYCLE.index(cur_p) + 1) % len(PART_SIZE_CYCLE)]
                if cur_p in PART_SIZE_CYCLE
                else -1
            )
        elif action == "save":
            await db.save_default_options(ctx["user_id"], opts.to_dict())
            await query.answer("✅ Preset guardado como predeterminado.", show_alert=True)
            return
        elif action in {"go", "sample", "remux_mp4", "audio_mp3"}:
            pending_compress.pop(job_id, None)
            if action == "sample":
                opts.sample_sec = 15
            akind: ActionKind = (
                "remux_mp4" if action == "remux_mp4" else ("audio_mp3" if action == "audio_mp3" else "compress")
            )
            job = CompressionJob(
                job_id=job_id,
                user_id=ctx["user_id"],
                user_label=ctx["user_label"],
                chat_id=ctx["chat_id"],
                status_message=query.message,
                filename=ctx["filename"],
                options=opts,
                source_message=ctx["source_message"],
                local_input_path=ctx["local_input_path"],
                expected_size=ctx["expected_size"],
                action_kind=akind,
            )
            pos = await queue_mgr.enqueue(job)
            await safe_edit_text(
                query.message,
                f"⏳ **Encolado (`#{pos}`)** · `{safe_code(ctx['filename'], 44)}`\n• Trabajo `{job_id}`",
            )
            await query.answer("Trabajo añadido a la cola.")
            return

        with contextlib.suppress(Exception):
            await query.message.edit_reply_markup(build_compress_options_keyboard(job_id, opts))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^urlq:"))
    async def cb_url_quality(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action = parts[1]
        job_id = parts[2]
        ctx = pending_urls.get(job_id)
        if not ctx:
            await query.answer("Enlace expirado.", show_alert=True)
            return
        if action == "cancel":
            pending_urls.pop(job_id, None)
            await query.message.edit_text("❌ Descarga cancelada.")
            await query.answer()
            return

        if action == "alang":
            chosen_lang = parts[3].strip() if len(parts) > 3 else ""
            ctx["audio_lang"] = chosen_lang
            audio_tracks = ctx.get("audio_tracks") or []
            # Reconstruir teclado preservando las calidades originales no hace falta si modificamos solo la fila de audio,
            # pero si no guardamos qualities, actualizamos los botones de audio in-place desde reply_markup actual:
            old_kb = getattr(query.message, "reply_markup", None)
            if old_kb and getattr(old_kb, "inline_keyboard", None) and audio_tracks:
                new_rows = []
                for row in old_kb.inline_keyboard:
                    new_row = []
                    for btn in row:
                        cb = getattr(btn, "callback_data", "") or ""
                        if cb.startswith(f"urlq:alang:{job_id}:"):
                            b_lang = cb.split(":")[-1]
                            clean_lbl = btn.text.lstrip("✅🔊 ").strip()
                            mark = "✅" if b_lang == chosen_lang else "🔊"
                            new_row.append(InlineKeyboardButton(f"{mark} {clean_lbl}", callback_data=cb))
                        else:
                            new_row.append(btn)
                    new_rows.append(new_row)
                with contextlib.suppress(Exception):
                    await query.message.edit_reply_markup(InlineKeyboardMarkup(new_rows))
            await query.answer(f"Idioma de audio: {chosen_lang or 'Predeterminado'}")
            return

        if action == "parts":
            u_opts: CompressionOptions = ctx["options"]
            cur_p = int(getattr(u_opts, "split_parts_mb", 0) or 0)
            next_p = (
                PART_SIZE_CYCLE[(PART_SIZE_CYCLE.index(cur_p) + 1) % len(PART_SIZE_CYCLE)]
                if cur_p in PART_SIZE_CYCLE
                else -1
            )
            u_opts.split_parts_mb = next_p
            parts_lbl = format_parts_mode_label(next_p)
            old_kb = getattr(query.message, "reply_markup", None)
            if old_kb and getattr(old_kb, "inline_keyboard", None):
                new_rows = []
                for row in old_kb.inline_keyboard:
                    new_row = []
                    for btn in row:
                        cb = getattr(btn, "callback_data", "") or ""
                        if cb == f"urlq:parts:{job_id}":
                            new_row.append(
                                InlineKeyboardButton(
                                    f"🧩 Comprimir en partes: {parts_lbl}",
                                    callback_data=cb,
                                )
                            )
                        else:
                            new_row.append(btn)
                    new_rows.append(new_row)
                with contextlib.suppress(Exception):
                    await query.message.edit_reply_markup(InlineKeyboardMarkup(new_rows))
            await query.answer(f"Partes al vuelo: {parts_lbl}")
            return

        max_h = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() and int(parts[3]) > 0 else None
        pending_urls.pop(job_id, None)
        is_non_video = bool(
            ctx.get("is_non_video")
            or is_non_video_file(ctx.get("filename") or ctx.get("title", ""), ctx.get("url", ""))
        )
        is_live = bool(ctx["is_live"]) and not is_non_video
        akind: ActionKind = (
            "leech"
            if is_non_video
            else (
                ("record_live_compress" if action == "comp" else "record_live_raw")
                if is_live
                else ("compress" if action == "comp" else "leech")
            )
        )
        raw_name = str(ctx.get("filename") or ctx.get("title") or ("archivo" if is_non_video else "video"))
        norm_raw_name = raw_name.replace(": ", " - ").replace(":", " -")
        safe_title = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in norm_raw_name).strip(" .") or (
            "archivo" if is_non_video else "video"
        )
        base_opts: CompressionOptions = ctx["options"]
        job_opts = CompressionOptions.from_saved_dict(
            base_opts.to_dict(),
            watermark_text=base_opts.watermark_text,
            watermark_pos=base_opts.watermark_pos,
            send_as_document=True if is_non_video else base_opts.send_as_document,
        )
        selected_alang = "" if is_non_video else str(ctx.get("audio_lang") or "")
        if selected_alang:
            job_opts.preferred_audio_lang = selected_alang
        direct_vid_exts = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".ts", ".m4v"}
        safe_ext = Path(safe_title).suffix.lower()
        is_curated_site = str(ctx.get("extractor_key") or "").lower() in {"compucalitv", "animeyt"}
        preserve_name = is_non_video or is_curated_site
        if is_non_video:
            max_h = None
            job_filename = safe_title[:120]
        elif action == "raw" and ctx.get("is_direct_file") and safe_ext in direct_vid_exts:
            job_filename = safe_title[:120]
            preserve_name = True
        else:
            base_stem = Path(safe_title).stem if safe_ext in direct_vid_exts else safe_title
            max_stem_len = 110 if is_curated_site else 64
            job_filename = f"{(base_stem or safe_title)[:max_stem_len]}.mp4"
        job_source_url = ctx["url"]
        if ctx.get("extractor_key") == "gofile" and "/d/" in str(ctx.get("page_url") or "").lower():
            job_source_url = str(ctx["page_url"])
        job = CompressionJob(
            job_id=job_id,
            user_id=ctx["user_id"],
            user_label=ctx["user_label"],
            chat_id=ctx["chat_id"],
            status_message=query.message,
            filename=job_filename,
            preserve_filename=preserve_name,
            options=job_opts,
            source_url=job_source_url,
            download_max_height=max_h,
            download_headers=ctx.get("headers") or {},
            download_cookies=ctx.get("cookies") or [],
            download_audio_lang=selected_alang,
            action_kind=akind,
            try_dvr=is_live,
            dedup_key=ctx["dedup_key"],
            poster_url=str(ctx.get("poster_url") or ""),
            media_meta={
                "title": str(ctx.get("title") or safe_title),
                "year": str(ctx.get("year") or ""),
                "rating": str(ctx.get("rating") or ""),
                "overview": str(ctx.get("overview") or ""),
                "audio_lang": selected_alang,
                "source_site": str(ctx.get("source_site") or ctx.get("extractor_key") or ""),
            },
        )
        pos = await queue_mgr.enqueue(job)
        clean_title_lbl = safe_code(job_filename if is_non_video else safe_title, 44, fallback="archivo")
        audio_tag = f" · 🔊 {selected_alang}" if selected_alang else ""
        doc_tag = " (Documento)" if is_non_video else ""
        await safe_edit_text(
            query.message,
            f"⏳ **Encolado (`#{pos}`)** · `{clean_title_lbl}` (`{max_h}p`{audio_tag})"
            if max_h
            else f"⏳ **Encolado (`#{pos}`)** · `{clean_title_lbl}`{doc_tag}{audio_tag}",
        )
        await query.answer("Enlace añadido a la cola.")

    @app.on_callback_query(filters.regex(r"^chap:"))
    async def cb_chapters(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            return
        parts = (query.data or "").split(":")
        action, job_id = parts[1], parts[2]
        ctx = pending_urls.get(job_id)
        if not ctx:
            await query.answer("Lista de capítulos expirada.", show_alert=True)
            return
        chapters: list[DetectedChapter] = ctx.get("chapters") or []
        if action == "list":
            await safe_edit_text(
                query.message,
                f"📚 **Capítulos Detectados ({len(chapters)})**\n`{DIVIDER}`\nElige uno o descarga todos:",
                reply_markup=build_sniffer_chapters_keyboard(job_id, chapters),
            )
            await query.answer()
            return
        if action == "cancel":
            pending_urls.pop(job_id, None)
            await safe_edit_text(query.message, "❌ Cancelado.")
            await query.answer()
            return

        selected: list[DetectedChapter] = []
        akind: ActionKind = "leech"
        if action == "one" and len(parts) > 3 and parts[3].isdigit():
            idx = int(parts[3])
            selected = [c for c in chapters if c.index == idx]
        elif action == "all_raw":
            selected = parse_episode_range("all", chapters)
            akind = "leech"
        elif action == "all_comp":
            selected = parse_episode_range("all", chapters)
            akind = "compress"

        pending_urls.pop(job_id, None)
        if not selected:
            await query.answer("No se seleccionó ningún capítulo.", show_alert=True)
            return

        for ch in selected[:25]:
            sub_id = secrets.token_hex(4)
            st_msg = await safe_reply_text(query.message, f"⏳ **Cap {ch.number}** (`{sub_id}`) en cola...")
            await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=st_msg,
                    filename=f"Cap_{ch.number:02d}.mp4",
                    options=ctx["options"],
                    source_url=ch.url,
                    download_headers=ctx.get("headers") or {},
                    download_cookies=ctx.get("cookies") or [],
                    action_kind=akind,
                    dedup_key=make_canonical_item_key(ch.url),
                )
            )
        await query.answer(f"Encolados {len(selected[:25])} capítulo(s).")

    @app.on_callback_query(filters.regex(r"^ser:"))
    async def cb_series(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action = parts[1]
        job_id = parts[2]
        ctx = pending_series.get(job_id)
        if not ctx:
            await query.answer("Catálogo de serie expirado. Envía el enlace nuevamente.", show_alert=True)
            return
        ctx["panel_message"] = query.message
        catalog: SeriesCatalog = ctx["catalog"]

        cur_height = int(ctx.get("max_height") or 0)
        cur_action: ActionKind = "compress" if ctx.get("action_kind") == "compress" else "leech"

        async def _render_series_home() -> None:
            txt, kb = _series_home_payload(job_id, ctx)
            await safe_edit_text(
                query.message,
                txt,
                reply_markup=kb,
                disable_web_page_preview=True,
            )

        async def _render_season_view(season_num: int, page: int = 0) -> bool:
            rendered = _series_season_payload(job_id, ctx, season_num, page=page)
            if rendered is None:
                await query.answer("Temporada no encontrada.", show_alert=True)
                return False
            txt, kb = rendered
            await safe_edit_text(
                query.message,
                txt,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return True

        if action == "noop":
            await query.answer()
            return

        if action == "cancel":
            pending_series.pop(job_id, None)
            awaiting_series_selection.pop(query.from_user.id, None)
            await safe_edit_text(query.message, "❌ Selección de serie cancelada.")
            await query.answer()
            return

        if action == "back":
            awaiting_series_selection.pop(query.from_user.id, None)
            await _render_series_home()
            await query.answer()
            return

        if action == "watch":
            watch_url = str(ctx.get("source_url") or catalog.series_url or "").strip()
            if not watch_url.startswith(("http://", "https://")):
                await query.answer("URL no válida para seguimiento.", show_alert=True)
                return
            all_eps = sorted(
                [ep for sea in catalog.seasons for ep in sea.episodes],
                key=lambda e: (int(e.season or 1) * 10000 + int(e.episode or 0), e.url),
            )
            latest_ord = 0
            latest_tag = ""
            if all_eps:
                top_ep = all_eps[-1]
                latest_ord = max(0, int(top_ep.season or 1)) * 10000 + max(0, int(top_ep.episode or 0))
                latest_tag = f"T{top_ep.season:02d}E{top_ep.episode:02d}"
            rec = await db.add_watched_channel(
                user_id=ctx["user_id"],
                chat_id=ctx["chat_id"],
                channel_url=watch_url,
                channel_name=catalog.series_title,
                post_action=cur_action,
                max_height=cur_height if cur_height > 0 else None,
                watch_kind="series",
                last_episode_num=latest_ord,
                last_live_id=latest_tag,
            )
            await safe_reply_text(
                query.message,
                f"🔔 **Siguiendo estrenos de `{safe_code(rec.channel_name or catalog.series_title, 48)}`**\n"
                f"`{DIVIDER}`\n"
                f"├ **Último capítulo registrado:** `{latest_tag or 'Pendiente'}`\n"
                f"├ **Acción automática:** `{'🎬 Comprimir' if rec.post_action == 'compress' else '⚡ Leech'}`\n"
                f"└ Te avisaré y encolaré cada nuevo capítulo apenas salga (gestiona con `/seguir` o `/canales`).",
                disable_web_page_preview=True,
            )
            await query.answer("🔔 Serie añadida a estrenos automáticos.")
            return

        if action == "rescan":
            awaiting_series_selection.pop(query.from_user.id, None)
            rescan_url = str(catalog.series_url or ctx.get("source_url") or "").strip()
            if not rescan_url:
                await query.answer("No hay URL disponible para re-escanear.", show_alert=True)
                return
            await query.answer("Re-escaneando con Playwright...")
            await safe_edit_text(
                query.message,
                "🔄 **Re-escaneando serie con Playwright...**\n"
                f"`{DIVIDER}`\n"
                "Expandiendo pestañas y listas dinámicas; espera un momento.",
                disable_web_page_preview=True,
            )
            old_selected_ep_nums: dict[int, set[int]] = {}
            for sn, idx_set in (ctx.get("selected_by_season") or {}).items():
                old_sea = next((s for s in catalog.seasons if s.season_number == sn), None)
                if old_sea:
                    old_selected_ep_nums[sn] = {
                        old_sea.episodes[i].episode
                        for i in idx_set
                        if 0 <= i < len(old_sea.episodes)
                    }

            new_catalog = None
            with contextlib.suppress(Exception):
                new_catalog = await extract_series_catalog(
                    rescan_url,
                    bin_dir=config.bin_dir,
                    force_playwright=True,
                )
            if new_catalog and new_catalog.seasons:
                ctx["catalog"] = new_catalog
                catalog = new_catalog
                remapped: dict[int, set[int]] = {}
                for new_sea in new_catalog.seasons:
                    wanted_nums = old_selected_ep_nums.get(new_sea.season_number)
                    if wanted_nums:
                        remapped[new_sea.season_number] = {
                            i for i, ep in enumerate(new_sea.episodes) if ep.episode in wanted_nums
                        }
                ctx["selected_by_season"] = remapped

            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if next((s for s in catalog.seasons if s.season_number == s_num), None) is not None:
                    await _render_season_view(s_num, pg)
                    return
            await _render_series_home()
            return

        if action == "res":
            idx = SERIES_RESOLUTION_CYCLE.index(cur_height) if cur_height in SERIES_RESOLUTION_CYCLE else 0
            cur_height = SERIES_RESOLUTION_CYCLE[(idx + 1) % len(SERIES_RESOLUTION_CYCLE)]
            ctx["max_height"] = cur_height
            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if not await _render_season_view(s_num, pg):
                    return
            else:
                await _render_series_home()
            await query.answer(f"Resolución: {format_series_res_label(cur_height)}")
            return

        if action == "act":
            cur_action = "compress" if cur_action == "leech" else "leech"
            ctx["action_kind"] = cur_action
            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if not await _render_season_view(s_num, pg):
                    return
            else:
                await _render_series_home()
            await query.answer(f"Modo: {'Comprimir' if cur_action == 'compress' else 'Leech'}")
            return

        if action == "batch":
            new_defer = not bool(ctx.get("defer_upload"))
            ctx["defer_upload"] = new_defer
            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if not await _render_season_view(s_num, pg):
                    return
            else:
                await _render_series_home()
            await query.answer(
                "Entrega: Esperar lote y subir en orden" if new_defer else "Entrega: Subir cada capítulo al instante"
            )
            return

        if action == "msel" and len(parts) > 3 and parts[3].isdigit():
            s_num = int(parts[3])
            pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            new_msel = not bool(ctx.get("select_mode"))
            ctx["select_mode"] = new_msel
            if await _render_season_view(s_num, pg):
                await query.answer("Modo selección múltiple ACTIVADO" if new_msel else "Modo selección múltiple DESACTIVADO")
            return

        if action == "txt" and len(parts) > 3 and parts[3].isdigit():
            s_num = int(parts[3])
            pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            season = next((s for s in catalog.seasons if s.season_number == s_num), None)
            if not season:
                await query.answer("Temporada no encontrada.", show_alert=True)
                return
            awaiting_series_selection[query.from_user.id] = (job_id, s_num, pg)
            await safe_reply_text(
                query.message,
                f"⌨️ **Selección manual · Temporada {s_num}**\n"
                f"`{DIVIDER}`\n"
                "Envía los capítulos exactos que quieres bajar separados por coma o rango.\n"
                "• Ejemplos: `1,3,7,9` · `1,3,5-8` · `todos`\n"
                "• Escribe `cancelar` para salir sin cambios.",
            )
            await query.answer("Escribe los números en el chat.")
            return

        if action == "selall" and len(parts) > 3 and parts[3].isdigit():
            s_num = int(parts[3])
            pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            season = next((s for s in catalog.seasons if s.season_number == s_num), None)
            if not season:
                await query.answer("Temporada no encontrada.", show_alert=True)
                return
            ctx.setdefault("selected_by_season", {})[s_num] = set(range(len(season.episodes)))
            ctx["select_mode"] = True
            if await _render_season_view(s_num, pg):
                await query.answer(f"Marcados {len(season.episodes)} capítulos.")
            return

        if action == "clear" and len(parts) > 3 and parts[3].isdigit():
            s_num = int(parts[3])
            pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            ctx.setdefault("selected_by_season", {})[s_num] = set()
            if await _render_season_view(s_num, pg):
                await query.answer("Selección limpiada.")
            return

        if action in {"s", "p"} and len(parts) > 3 and parts[3].isdigit():
            season_num = int(parts[3])
            page = int(parts[4]) if action == "p" and len(parts) > 4 and parts[4].isdigit() else 0
            if await _render_season_view(season_num, page):
                await query.answer()
            return

        max_h_arg = cur_height if cur_height > 0 else None
        res_tag = f" · `{cur_height}p`" if max_h_arg else ""

        if action == "selgo" and len(parts) > 3 and parts[3].isdigit():
            season_num = int(parts[3])
            season = next((s for s in catalog.seasons if s.season_number == season_num), None)
            if not season or not season.episodes:
                await query.answer("No hay capítulos en esta temporada.", show_alert=True)
                return
            sel_indices = sorted(
                i for i in (ctx.get("selected_by_season") or {}).get(season_num, set())
                if 0 <= i < len(season.episodes)
            )
            if not sel_indices:
                await query.answer("Selecciona al menos un capítulo primero.", show_alert=True)
                return
            pending_series.pop(job_id, None)
            awaiting_series_selection.pop(query.from_user.id, None)
            chosen_eps = [season.episodes[i] for i in sel_indices]
            queued_positions = await _enqueue_series_episodes(
                query.message,
                ctx,
                chosen_eps,
                title_label=f"Selección T{season.season_number} ({len(chosen_eps)} caps)",
            )
            mode_lbl = "Comprimir" if cur_action == "compress" else "Leech"
            await query.answer(f"Encolados {len(queued_positions)} capítulos ({mode_lbl}).")
            return

        if action == "all" and len(parts) > 3 and parts[3].isdigit():
            season_num = int(parts[3])
            season = next((s for s in catalog.seasons if s.season_number == season_num), None)
            if not season or not season.episodes:
                await query.answer("No hay capítulos en esta temporada.", show_alert=True)
                return
            pending_series.pop(job_id, None)
            awaiting_series_selection.pop(query.from_user.id, None)
            queued_positions = await _enqueue_series_episodes(
                query.message,
                ctx,
                season.episodes,
                title_label=f"Temporada {season.season_number}",
            )
            mode_lbl = "Comprimir" if cur_action == "compress" else "Leech"
            await query.answer(f"Encolados {len(queued_positions)} capítulos ({mode_lbl}).")
            return

        if action == "ep" and len(parts) > 4 and parts[3].isdigit() and parts[4].isdigit():
            season_num = int(parts[3])
            abs_idx = int(parts[4])
            season = next((s for s in catalog.seasons if s.season_number == season_num), None)
            if not season or abs_idx < 0 or abs_idx >= len(season.episodes):
                await query.answer("Capítulo no encontrado.", show_alert=True)
                return
            ep = season.episodes[abs_idx]
            if ctx.get("select_mode"):
                sel_set = ctx.setdefault("selected_by_season", {}).setdefault(season_num, set())
                if abs_idx in sel_set:
                    sel_set.remove(abs_idx)
                    ans_txt = f"▫️ Desmarcado {ep.episode_label}"
                else:
                    sel_set.add(abs_idx)
                    ans_txt = f"✅ Marcado {ep.episode_label} ({len(sel_set)} elegidos)"
                pg = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else (abs_idx // 16)
                await _render_season_view(season_num, pg)
                await query.answer(ans_txt)
                return

            sub_id = secrets.token_hex(4)
            target_name = ep.formatted_filename("mp4")
            mode_lbl = "Comprimir" if cur_action == "compress" else "Leech"
            st_msg = await safe_reply_text(
                query.message,
                f"⏳ **Encolando** `{safe_code(target_name, 52)}` (`{sub_id}`)...",
            )
            pos = await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=st_msg,
                    filename=target_name,
                    preserve_filename=True,
                    options=ctx["options"],
                    source_url=ep.url,
                    download_max_height=max_h_arg,
                    download_headers=dict(catalog.headers),
                    download_cookies=list(catalog.cookies),
                    action_kind=cur_action,
                    dedup_key=make_canonical_item_key(ep.url),
                    poster_url=str(ctx.get("poster_url") or ""),
                    media_meta={
                        "title": catalog.series_title,
                        "season": int(ep.season or 1),
                        "episode": int(ep.episode or 0),
                        "year": str(ctx.get("year") or ""),
                        "rating": str(ctx.get("rating") or ""),
                        "overview": str(ctx.get("overview") or ""),
                        "source_site": str(ctx.get("source_site") or ""),
                    },
                )
            )
            await safe_edit_text(
                st_msg,
                f"📥 **Encolado (`#{pos}`)** · `{safe_code(target_name, 52)}` ({mode_lbl}{res_tag})",
            )
            await query.answer(f"Cap {ep.episode_label} añadido ({mode_lbl}).")
            return

        if action in {"cur_raw", "cur_comp"}:
            cur_ep = catalog.current_episode
            if cur_ep is None:
                await query.answer("No hay capítulo directo activo.", show_alert=True)
                return
            pending_series.pop(job_id, None)
            awaiting_series_selection.pop(query.from_user.id, None)
            sub_id = secrets.token_hex(4)
            target_name = cur_ep.formatted_filename("mp4")
            akind: ActionKind = "compress" if action == "cur_comp" else "leech"
            pos = await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=query.message,
                    filename=target_name,
                    preserve_filename=True,
                    options=ctx["options"],
                    source_url=cur_ep.url,
                    download_max_height=max_h_arg,
                    download_headers=dict(catalog.headers),
                    download_cookies=list(catalog.cookies),
                    action_kind=akind,
                    dedup_key=make_canonical_item_key(cur_ep.url),
                    poster_url=str(ctx.get("poster_url") or ""),
                    media_meta={
                        "title": catalog.series_title,
                        "season": int(cur_ep.season or 1),
                        "episode": int(cur_ep.episode or 0),
                        "year": str(ctx.get("year") or ""),
                        "rating": str(ctx.get("rating") or ""),
                        "overview": str(ctx.get("overview") or ""),
                        "source_site": str(ctx.get("source_site") or ""),
                    },
                )
            )
            mode_lbl = "Comprimir" if akind == "compress" else "Leech"
            await safe_edit_text(
                query.message,
                f"⏳ **Encolado (`#{pos}`)** · `{safe_code(target_name, 52)}` ({mode_lbl}{res_tag})",
            )
            await query.answer("Capítulo añadido a la cola.")

    @app.on_callback_query(filters.regex(r"^ch:"))
    async def cb_channels(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            return
        parts = (query.data or "").split(":")
        act = parts[1]
        uid = query.from_user.id

        if act == "tog" and len(parts) > 2:
            await db.toggle_watched_channel(int(parts[2]))
        elif act == "act" and len(parts) > 2:
            await db.toggle_watched_channel_action(int(parts[2]))
        elif act == "del" and len(parts) > 2:
            await db.delete_watched_channel(int(parts[2]))
        elif act == "chk" and len(parts) > 2 and live_monitor is not None:
            await query.answer("Comprobando canal...")
            _, msg = await live_monitor.check_channel_now(int(parts[2]))
            await safe_reply_text(query.message, msg, disable_web_page_preview=True)
            return
        elif act == "check_all" and live_monitor is not None:
            await query.answer("Comprobando todos...")
            started = await live_monitor.check_all_channels()
            await query.message.reply_text(f"🔎 Revisión completada: `{started}` directo(s) nuevo(s) iniciado(s).")
            return
        elif act == "clear_hist":
            cleared = await db.clear_processed_history()
            await query.answer(f"Historial limpiado ({cleared} registros).", show_alert=True)

        channels = await db.list_watched_channels(user_id=uid)
        with contextlib.suppress(Exception):
            await query.message.edit_reply_markup(build_channels_keyboard(channels))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^ls:"))
    async def cb_ls(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            return
        parts = (query.data or "").split(":", 2)
        act = parts[1]
        arg = parts[2] if len(parts) > 2 else ""
        uid = query.from_user.id

        if act == "open":
            await _show_ls(query.message, uid, rel_path=arg, edit=True)
            await query.answer()
            return

        rel_path, entries = pending_ls_state.get(uid, ("", list_workspace_dir(config.workspace_dir, "")))
        idx = int(arg) if arg.isdigit() else -1
        if idx < 0 or idx >= len(entries):
            await query.answer("Elemento desactualizado; refrescando /ls...", show_alert=False)
            await _show_ls(query.message, uid, rel_path=rel_path, edit=True)
            return

        entry = entries[idx]
        target = resolve_workspace_path(config.workspace_dir, entry.rel_path)

        if act == "del":
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink(missing_ok=True)
            await _show_ls(query.message, uid, rel_path=rel_path, edit=True)
            await query.answer("Eliminado.")
        elif act == "extract":
            dest = target.parent / target.stem
            try:
                extracted = await extract_archive(
                    target,
                    dest,
                    config.bin_dir,
                    max_extract_gb=config.max_extract_gb,
                )
                await query.answer(f"Extraídos {len(extracted)} archivos.", show_alert=True)
            except Exception as exc:
                await query.answer(f"Error: {safe_code(exc, 150)}", show_alert=True)
            await _show_ls(query.message, uid, rel_path=rel_path, edit=True)
        elif act in {"comp", "send"}:
            opts = await _load_user_opts(uid)
            job_id = secrets.token_hex(4)
            st_msg = await safe_reply_text(query.message, f"⏳ Encolando `{safe_code(entry.name, 40)}`...")
            await queue_mgr.enqueue(
                CompressionJob(
                    job_id=job_id,
                    user_id=uid,
                    user_label=query.from_user.first_name or str(uid),
                    chat_id=query.message.chat.id,
                    status_message=st_msg,
                    filename=entry.name,
                    options=opts,
                    local_input_path=target,
                    expected_size=entry.size,
                    action_kind="compress" if act == "comp" else "leech",
                )
            )
            await query.answer("Añadido a la cola.")

    @app.on_callback_query(filters.regex(r"^fld:"))
    async def cb_host_folder(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, job_id = parts[1], parts[2]
        ctx = pending_folders.get(job_id)
        if not ctx:
            await query.answer("Carpeta expirada. Envía el enlace nuevamente.", show_alert=True)
            return

        folder: HostFolder = ctx["folder"]

        async def _render_folder() -> None:
            txt, kb = _folder_payload(job_id, ctx)
            await safe_edit_text(
                query.message,
                txt,
                reply_markup=kb,
                disable_web_page_preview=True,
            )

        if action == "noop":
            await query.answer()
            return

        if action == "cancel":
            pending_folders.pop(job_id, None)
            await safe_edit_text(query.message, "❌ Selección de carpeta cancelada.")
            await query.answer()
            return

        if action == "pg" and len(parts) > 3 and parts[3].isdigit():
            ctx["page"] = int(parts[3])
            await _render_folder()
            await query.answer()
            return

        if action == "tog" and len(parts) > 3 and parts[3].isdigit():
            idx = int(parts[3])
            if 0 <= idx < len(folder.items):
                sel: set[int] = ctx.setdefault("selected", set())
                if idx in sel:
                    sel.remove(idx)
                    ans = f"⬜ Desmarcado {folder.items[idx].name[:26]}"
                else:
                    sel.add(idx)
                    ans = f"✅ Marcado ({len(sel)} elegidos)"
                if len(parts) > 4 and parts[4].isdigit():
                    ctx["page"] = int(parts[4])
                await _render_folder()
                await query.answer(ans)
            else:
                await query.answer("Archivo no encontrado.", show_alert=True)
            return

        if action == "selall":
            ctx["selected"] = set(range(len(folder.items)))
            if len(parts) > 3 and parts[3].isdigit():
                ctx["page"] = int(parts[3])
            await _render_folder()
            await query.answer(f"Marcados {len(folder.items)} archivos.")
            return

        if action == "clear":
            ctx["selected"] = set()
            if len(parts) > 3 and parts[3].isdigit():
                ctx["page"] = int(parts[3])
            await _render_folder()
            await query.answer("Selección limpiada.")
            return

        if action == "act":
            if ctx.get("has_videos"):
                ctx["action_kind"] = "compress" if ctx.get("action_kind") != "compress" else "leech"
                await _render_folder()
                await query.answer(f"Modo: {'Comprimir' if ctx['action_kind'] == 'compress' else 'Leech'}")
            else:
                await query.answer("Esta carpeta solo contiene documentos (Leech).", show_alert=True)
            return

        if action == "batch":
            ctx["defer_upload"] = not bool(ctx.get("defer_upload"))
            await _render_folder()
            await query.answer(
                "Entrega: Esperar lote y subir en orden"
                if ctx["defer_upload"]
                else "Entrega: Subir al instante"
            )
            return

        if action == "parts":
            f_opts: CompressionOptions = ctx["options"]
            cur_p = int(getattr(f_opts, "split_parts_mb", 0) or 0)
            f_opts.split_parts_mb = (
                PART_SIZE_CYCLE[(PART_SIZE_CYCLE.index(cur_p) + 1) % len(PART_SIZE_CYCLE)]
                if cur_p in PART_SIZE_CYCLE
                else -1
            )
            await _render_folder()
            await query.answer(f"Partes al vuelo: {format_parts_mode_label(f_opts.split_parts_mb)}")
            return

        if action == "selgo":
            sel_indices = sorted(i for i in ctx.get("selected", set()) if 0 <= i < len(folder.items))
            if not sel_indices:
                await query.answer("Marca al menos un archivo primero.", show_alert=True)
                return
            pending_folders.pop(job_id, None)
            chosen = [folder.items[i] for i in sel_indices]
            positions = await _enqueue_folder_items(query.message, ctx, chosen)
            await query.answer(f"Encolados {len(positions)} archivo(s).")
            return

        if action == "all":
            pending_folders.pop(job_id, None)
            positions = await _enqueue_folder_items(query.message, ctx, list(folder.items))
            await query.answer(f"Encolados {len(positions)} archivo(s).")
            return

    @app.on_callback_query(filters.regex(r"^job:"))
    async def cb_job(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            return
        parts = (query.data or "").split(":", 2)
        if len(parts) != 3:
            return
        _, act, job_id = parts
        if act == "cancel":
            ok = queue_mgr.cancel_job(job_id)
            await query.answer("Cancelando trabajo..." if ok else "El trabajo ya terminó.")
        elif act == "stop_dvr":
            ok = queue_mgr.stop_dvr_job(job_id)
            await query.answer("Deteniendo grabación DVR y procesando..." if ok else "DVR no activo.")
