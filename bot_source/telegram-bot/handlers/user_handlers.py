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

from hydrogram import Client, filters
from hydrogram.types import CallbackQuery, Message

from config import BotConfig
from core.archive_tools import (
    WorkspaceEntry,
    extract_archive,
    is_archive_file,
    list_workspace_dir,
    resolve_workspace_path,
)
from core.database import Database, make_canonical_item_key
from core.ffmpeg_engine import CompressionOptions
from core.media_probe import format_mediainfo_report, probe_media
from core.media_tools import generate_hd_frames, generate_screenshot_grid
from core.queue_manager import ActionKind, CompressionJob, QueueManager
from core.series_extractor import SeriesCatalog, extract_series_catalog, is_likely_series_url
from core.torrent_downloader import is_magnet_link, is_torrent_url
from core.ui_helpers import (
    DIVIDER,
    SERIES_RESOLUTION_CYCLE,
    build_channels_keyboard,
    build_compress_options_keyboard,
    build_ls_keyboard,
    build_main_menu_keyboard,
    build_series_episodes_keyboard,
    build_series_seasons_keyboard,
    build_sniffer_chapters_keyboard,
    build_url_quality_keyboard,
    format_series_res_label,
    human_duration,
    human_size,
    safe_code,
    safe_edit_text,
    safe_reply_text,
)
from core.uploader import UrlProbeResult, download_from_url, probe_url_info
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
    pending_series: dict[str, dict[str, Any]] = {}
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

        await message.reply_text(
            f"🎬 **HydroCompress Bot**\n"
            f"`{DIVIDER}`\n"
            "Envíame **videos**, **archivos**, **enlaces directos/yt-dlp**, **páginas web con video** "
            "o **enlaces `magnet:?` / `.torrent`**.\n\n"
            f"• **Modo Lotes (/auto):** `{'Activado' if auto_on else 'Desactivado'}`\n"
            f"• **Cuenta 4 GB:** `{user_session.status_label()}`\n"
            f"• **Hilos FFmpeg:** `{queue_mgr.threads_per_job()}` · **Cola:** `{queue_mgr.concurrency_limit}`",
            reply_markup=build_main_menu_keyboard(is_owner=is_owner, auto_mode=auto_on),
        )

    @app.on_message(filters.command("help"))
    async def cmd_help(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        await message.reply_text(
            "📖 **Guía Rápida de Comandos**\n"
            f"`{DIVIDER}`\n"
            "• Envía un **video** → Panel de compresión (H.265 / AV1 / H.264 / 2-Pass / Sample)\n"
            "• Envía un **enlace o magnet** → Elegir calidad, comprimir o bajar sin recodificar\n"
            "• Envía el **enlace de una serie/donghua** → Elegir temporada, capítulo o bajar temporada completa (`Serie - T02E14.mp4`)\n"
            "• `/leech <url>` → Descargar enlace directo sin recomprimir\n"
            "• `/ls` y `/extract <url|ruta>` → Explorar workspace y descomprimir `.zip/.rar/.7z`\n"
            "• `/auto` → Modo Lotes automático con tu preset guardado\n"
            "• `/canal <id|@canal>` → Enviar resultados directo a un canal\n"
            "• `/canales [url]` → Seguir canales en vivo con DVR automático\n"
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
        cnt = await queue_mgr.cancel_user_jobs(message.from_user.id)
        if cnt > 0:
            await message.reply_text(f"🛑 Se han cancelado `{cnt}` de tus trabajos activos o en cola.")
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
        if len(parts) < 2:
            cid, ctitle = await db.get_output_channel(message.from_user.id)
            if cid:
                await safe_reply_text(
                    message,
                    f"📡 Canal de salida actual: `{safe_code(ctitle, 48)}` (`{cid}`).\n"
                    "Usa `/canal off` para volver a recibirlos en este chat.",
                )
            else:
                await message.reply_text("Uso: `/canal -1001234567890` o `/canal @nombre_canal` (el bot debe ser admin allí).")
            return

        arg = parts[1].strip()
        if arg.lower() in {"off", "0", "none", "quitar"}:
            await db.set_output_channel(message.from_user.id, None)
            await message.reply_text("🔌 Canal de salida desactivado; los resultados llegarán a este chat.")
            return

        try:
            chat = await app.get_chat(int(arg) if arg.lstrip("-").isdigit() else arg)
            title = getattr(chat, "title", None) or getattr(chat, "username", None) or str(chat.id)
            await db.set_output_channel(message.from_user.id, chat.id, title)
            await safe_reply_text(
                message,
                f"✅ Resultados configurados para enviarse a **{safe_code(title, 64)}** (`{chat.id}`).",
            )
        except Exception as exc:
            await safe_reply_text(
                message,
                f"⚠️ No pude acceder a ese canal (verifica que el bot sea administrador): `{safe_code(exc, 160)}`",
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
            rec = await db.add_watched_channel(
                user_id=message.from_user.id,
                chat_id=message.chat.id,
                channel_url=url,
                post_action=post_action,
                max_height=max_h,
            )
            await safe_reply_text(
                message,
                f"📡 **Canal añadido a vigilancia en vivo:** `{safe_code(rec.channel_url, 120)}`\n"
                f"• **Acción al terminar:** `{'Comprimir' if rec.post_action == 'compress' else 'Subir tal cual'}`",
            )

        channels = await db.list_watched_channels(user_id=message.from_user.id)
        if not channels:
            await message.reply_text(
                "📡 **Canales en Vivo (/canales)**\n"
                f"`{DIVIDER}`\n"
                "No sigues ningún canal todavía.\n"
                "Uso: `/canales https://twitch.tv/usuario [compress] [720p]`"
            )
            return

        await safe_reply_text(
            message,
            f"📡 **Canales Seguidos ({len(channels)})**\n`{DIVIDER}`\n"
            "Toca un canal para pausar/activar, cambiar acción o comprobar ahora:",
            reply_markup=build_channels_keyboard(channels),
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

    @app.on_message(filters.command("extract"))
    async def cmd_extract(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg:
            await message.reply_text("Uso: `/extract <ruta_en_ls | url_zip_rar_7z>`")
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
                await safe_edit_text(wait, "⚠️ Archivo no encontrado.")
                return
            dest = config.workspace_dir / archive_path.stem
            extracted = await extract_archive(archive_path, dest, config.bin_dir)
            await safe_edit_text(
                wait,
                f"✅ **Extraídos `{len(extracted)}` archivos en `/ls`:** `{safe_code(dest.name, 48)}`\n"
                "Usa `/ls` para verlos, comprimirlos o enviarlos.",
            )
        except Exception as exc:
            await safe_edit_text(wait, f"❌ Error extrayendo archivo: `{safe_code(exc, 200)}`")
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
        job_id = secrets.token_hex(4)
        status_msg = await message.reply_text(f"⏳ **Encolando Leech (`{job_id}`)...**")
        job = CompressionJob(
            job_id=job_id,
            user_id=message.from_user.id,
            user_label=_user_label(message),
            chat_id=message.chat.id,
            status_message=status_msg,
            filename="descarga_leech.mp4",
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
            extracted = await extract_archive(dest_arc, config.workspace_dir / Path(fname).stem, config.bin_dir)
            await safe_edit_text(
                wait,
                f"✅ **Archivo descomprimido en `/ls`:** `{len(extracted)}` elementos.\nUsa `/ls` para gestionarlos.",
            )
            return

        await _present_video_menu(message, media, fname, fsize)

    @app.on_message(
        filters.text
        & ~filters.command(
            [
                "start", "help", "id", "stats", "queue", "auto", "canal", "canales",
                "mediainfo", "ss", "setthumb", "delthumb", "setwatermark", "delwatermark",
                "ls", "extract", "leech", "live", "admin", "usage", "logs", "update",
                "audit", "users", "adduser", "deluser", "purge", "cancelall",
                "login", "cancellogin", "logout", "setdump",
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
            return
        url = m_url.group(0)
        opts = await _load_user_opts(message.from_user.id)
        async def _present_series_catalog(
            wait_msg: Message,
            catalog: SeriesCatalog,
        ) -> None:
            assert message.from_user is not None
            s_job_id = secrets.token_hex(4)
            ctx_series: dict[str, Any] = {
                "user_id": message.from_user.id,
                "user_label": _user_label(message),
                "chat_id": message.chat.id,
                "options": opts,
                "catalog": catalog,
                "max_height": 0,
                "action_kind": "leech",
            }
            pending_series[s_job_id] = ctx_series
            season_summary = ", ".join(
                f"T{s.season_number} ({len(s.episodes)})" for s in catalog.seasons[:8]
            )
            if len(catalog.seasons) > 8:
                season_summary += f" (+{len(catalog.seasons) - 8} más)"
            res_lbl = format_series_res_label(0)
            await safe_edit_text(
                wait_msg,
                f"📺 **Serie Detectada**\n"
                f"`{DIVIDER}`\n"
                f"├ **Serie:** `{safe_code(catalog.series_title, 56, fallback='Serie')}`\n"
                f"├ **Temporadas:** `{len(catalog.seasons)}` (`{safe_code(season_summary, 72)}`)\n"
                f"├ **Capítulos:** `{catalog.total_episodes}` · **Resolución:** `{res_lbl}`\n"
                f"└ **Ajusta resolución/modo o elige una temporada:**",
                reply_markup=build_series_seasons_keyboard(
                    s_job_id,
                    catalog,
                    max_height=0,
                    action_kind="leech",
                ),
                disable_web_page_preview=True,
            )

        likely_series = is_likely_series_url(url) and not is_torrent_url(url)
        wait = await message.reply_text(
            "🔎 **Analizando serie, temporadas y capítulos...**"
            if likely_series
            else "🔎 **Analizando enlace multimedia...**"
        )

        if likely_series:
            with contextlib.suppress(Exception):
                catalog = await extract_series_catalog(url, bin_dir=config.bin_dir)
                if catalog and catalog.seasons:
                    await _present_series_catalog(wait, catalog)
                    return

        probe: UrlProbeResult = await probe_url_info(url, config.bin_dir)
        chapters: list[DetectedChapter] = []
        headers: dict[str, str] = dict(probe.headers)
        cookies: list[dict[str, Any]] = list(probe.cookies)
        chosen_url = probe.url

        if (
            not probe.is_direct_file
            and not probe.qualities
            and not probe.rescued_by_playwright
            and not is_torrent_url(url)
        ):
            if not likely_series:
                with contextlib.suppress(Exception):
                    catalog = await extract_series_catalog(url, bin_dir=config.bin_dir)
                    if catalog and catalog.total_episodes > 1:
                        await _present_series_catalog(wait, catalog)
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

        job_id = secrets.token_hex(4)
        pending_urls[job_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "url": chosen_url,
            "page_url": url,
            "title": probe.title or "video_url",
            "duration": probe.duration,
            "is_live": probe.is_live,
            "headers": headers,
            "cookies": cookies,
            "chapters": chapters,
            "options": opts,
            "dedup_key": make_canonical_item_key(url, probe.media_id, probe.extractor_key),
        }

        dur_txt = human_duration(probe.duration) if probe.duration > 0 else ("EN DIRECTO 🔴" if probe.is_live else "N/D")
        size_txt = f" · `{human_size(probe.direct_size)}`" if probe.direct_size > 0 else ""
        await safe_edit_text(
            wait,
            f"🌐 **Enlace Detectado**\n"
            f"`{DIVIDER}`\n"
            f"├ **Título:** `{safe_code(probe.title, 52, fallback='video_url')}`\n"
            f"├ **Duración:** `{dur_txt}`{size_txt}\n"
            f"└ **Elige calidad y acción:**",
            reply_markup=build_url_quality_keyboard(job_id, probe.qualities, has_chapters=bool(chapters)),
            disable_web_page_preview=True,
        )

    # ──────────────────────── CALLBACKS ────────────────────────

    @app.on_callback_query(filters.regex(r"^menu:"))
    async def cb_menu(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        act = (query.data or "").split(":", 1)[1]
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

        max_h = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() and int(parts[3]) > 0 else None
        pending_urls.pop(job_id, None)
        is_live = bool(ctx["is_live"])
        akind: ActionKind = (
            ("record_live_compress" if action == "comp" else "record_live_raw")
            if is_live
            else ("compress" if action == "comp" else "leech")
        )
        safe_title = "".join(c if c.isalnum() or c in " -_." else "_" for c in ctx["title"]).strip() or "video"
        job = CompressionJob(
            job_id=job_id,
            user_id=ctx["user_id"],
            user_label=ctx["user_label"],
            chat_id=ctx["chat_id"],
            status_message=query.message,
            filename=f"{safe_title[:64]}.mp4",
            options=ctx["options"],
            source_url=ctx["url"],
            download_max_height=max_h,
            download_headers=ctx.get("headers") or {},
            download_cookies=ctx.get("cookies") or [],
            action_kind=akind,
            try_dvr=is_live,
            dedup_key=ctx["dedup_key"],
        )
        pos = await queue_mgr.enqueue(job)
        clean_title_lbl = safe_code(safe_title, 44, fallback="video")
        await safe_edit_text(
            query.message,
            f"⏳ **Encolado (`#{pos}`)** · `{clean_title_lbl}` (`{max_h}p`)" if max_h else f"⏳ **Encolado (`#{pos}`)** · `{clean_title_lbl}`",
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
        catalog: SeriesCatalog = ctx["catalog"]

        cur_height = int(ctx.get("max_height") or 0)
        cur_action: ActionKind = "compress" if ctx.get("action_kind") == "compress" else "leech"

        async def _render_series_home() -> None:
            season_summary = ", ".join(
                f"T{s.season_number} ({len(s.episodes)})" for s in catalog.seasons[:8]
            )
            if len(catalog.seasons) > 8:
                season_summary += f" (+{len(catalog.seasons) - 8} más)"
            res_lbl = format_series_res_label(cur_height)
            await safe_edit_text(
                query.message,
                f"📺 **Serie Detectada**\n"
                f"`{DIVIDER}`\n"
                f"├ **Serie:** `{safe_code(catalog.series_title, 56, fallback='Serie')}`\n"
                f"├ **Temporadas:** `{len(catalog.seasons)}` (`{safe_code(season_summary, 72)}`)\n"
                f"├ **Capítulos:** `{catalog.total_episodes}` · **Resolución:** `{res_lbl}`\n"
                f"└ **Ajusta resolución/modo o elige una temporada:**",
                reply_markup=build_series_seasons_keyboard(
                    job_id,
                    catalog,
                    max_height=cur_height,
                    action_kind=cur_action,
                ),
                disable_web_page_preview=True,
            )

        async def _render_season_view(season_num: int, page: int = 0) -> bool:
            season = next((s for s in catalog.seasons if s.season_number == season_num), None)
            if not season:
                await query.answer("Temporada no encontrada.", show_alert=True)
                return False
            res_lbl = format_series_res_label(cur_height)
            mode_lbl = "Comprimir" if cur_action == "compress" else "Leech (Sin recodificar)"
            await safe_edit_text(
                query.message,
                f"📂 **{safe_code(catalog.series_title, 48, fallback='Serie')} · Temporada {season.season_number}**\n"
                f"`{DIVIDER}`\n"
                f"├ **Capítulos disponibles:** `{len(season.episodes)}`\n"
                f"├ **Resolución:** `{res_lbl}` · **Modo:** `{mode_lbl}`\n"
                f"└ **Formato:** `{safe_code(season.episodes[0].formatted_filename('mp4'), 54)}`",
                reply_markup=build_series_episodes_keyboard(
                    job_id,
                    season,
                    page=page,
                    max_height=cur_height,
                    action_kind=cur_action,
                ),
                disable_web_page_preview=True,
            )
            return True

        if action == "noop":
            await query.answer()
            return

        if action == "cancel":
            pending_series.pop(job_id, None)
            await safe_edit_text(query.message, "❌ Selección de serie cancelada.")
            await query.answer()
            return

        if action == "back":
            await _render_series_home()
            await query.answer()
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

        if action in {"s", "p"} and len(parts) > 3 and parts[3].isdigit():
            season_num = int(parts[3])
            page = int(parts[4]) if action == "p" and len(parts) > 4 and parts[4].isdigit() else 0
            if await _render_season_view(season_num, page):
                await query.answer()
            return

        max_h_arg = cur_height if cur_height > 0 else None
        res_tag = f" · `{cur_height}p`" if max_h_arg else ""

        if action == "all" and len(parts) > 3 and parts[3].isdigit():
            season_num = int(parts[3])
            season = next((s for s in catalog.seasons if s.season_number == season_num), None)
            if not season or not season.episodes:
                await query.answer("No hay capítulos en esta temporada.", show_alert=True)
                return
            pending_series.pop(job_id, None)
            queued_positions: list[int] = []
            for ep in season.episodes:
                sub_id = secrets.token_hex(4)
                target_name = ep.formatted_filename("mp4")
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
                    )
                )
                queued_positions.append(pos)
            first_name = season.episodes[0].formatted_filename("mp4")
            last_name = season.episodes[-1].formatted_filename("mp4")
            mode_lbl = "Comprimir" if cur_action == "compress" else "Leech"
            await safe_edit_text(
                query.message,
                f"📥 **Temporada {season.season_number} Encolada ({mode_lbl})**\n"
                f"`{DIVIDER}`\n"
                f"├ **Serie:** `{safe_code(catalog.series_title, 48, fallback='Serie')}`\n"
                f"├ **Capítulos en cola:** `{len(queued_positions)}`{res_tag}\n"
                f"├ **Desde:** `{safe_code(first_name, 52)}`\n"
                f"└ **Hasta:** `{safe_code(last_name, 52)}`\n\n"
                "⏳ Iré publicando el progreso conforme inicie cada capítulo.",
            )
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
            extracted = await extract_archive(target, dest, config.bin_dir)
            await query.answer(f"Extraídos {len(extracted)} archivos.", show_alert=True)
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
