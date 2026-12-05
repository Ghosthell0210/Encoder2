"""Utilidades de interfaz Telegram: barras de progreso, formateadores y teclados inline."""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import time
from typing import TYPE_CHECKING, Any

from hydrogram.enums import ParseMode
from hydrogram.errors import BadRequest, FloodWait, MessageNotModified
from hydrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

if TYPE_CHECKING:
    from core.animeyt import AnimeYTSearchResult
    from core.archive_tools import WorkspaceEntry
    from core.compucalitv import CompucaliSearchResult
    from core.database import WatchedChannelRecord
    from core.ffmpeg_engine import CompressionOptions
    from core.host_extractors import HostFolder
    from core.resource_monitor import OwnerTelemetry
    from core.series_extractor import SeasonInfo, SeriesCatalog
    from core.unified_search import UnifiedSearchItem
    from core.uploader import AudioTrackOption, UrlQualityOption
    from core.web_sniffer import DetectedChapter

DIVIDER = "━━━━━━━━━━━━━━━━━━━━"


def safe_code(value: object, max_len: int = 80, fallback: str = "N/D") -> str:
    """Sanitiza texto dinámico antes de insertarlo dentro de spans Markdown (`...`)."""
    raw = str(value if value is not None else "")
    raw = raw.encode("utf-8", "ignore").decode("utf-8", "ignore")
    cleaned = "".join(ch if (ch >= " " and ch != "`") else ("'" if ch == "`" else " ") for ch in raw)
    collapsed = " ".join(cleaned.split()).strip()
    if not collapsed:
        return fallback
    return collapsed[:max(1, max_len)]


def strip_markdown(text: str) -> str:
    """Convierte un mensaje Markdown simple en texto plano seguro ante errores de entidad."""
    return (
        (text or "")
        .replace("**", "")
        .replace("__", "")
        .replace("```", "")
        .replace("`", "")
    )


async def safe_send_message(client: Any, chat_id: int, text: str, **kwargs: Any) -> Any:
    """Envía mensaje con respaldo automático en texto plano ante EntityBoundsInvalid."""
    try:
        return await client.send_message(chat_id, text[:4090], **kwargs)
    except BadRequest as exc:
        err_name = type(exc).__name__.lower()
        err_msg = str(exc).upper()
        if "entity" in err_name or "ENTITY_BOUNDS_INVALID" in err_msg or "PARSE" in err_msg or "TOO_LONG" in err_msg:
            retry_kwargs = dict(kwargs)
            retry_kwargs["parse_mode"] = ParseMode.DISABLED
            return await client.send_message(chat_id, strip_markdown(text)[:4000], **retry_kwargs)
        raise


async def safe_reply_text(message: Any, text: str, **kwargs: Any) -> Any:
    """Responde a un mensaje con respaldo automático en texto plano ante EntityBoundsInvalid."""
    try:
        return await message.reply_text(text[:4090], **kwargs)
    except BadRequest as exc:
        err_name = type(exc).__name__.lower()
        err_msg = str(exc).upper()
        if "entity" in err_name or "ENTITY_BOUNDS_INVALID" in err_msg or "PARSE" in err_msg or "TOO_LONG" in err_msg:
            retry_kwargs = dict(kwargs)
            retry_kwargs["parse_mode"] = ParseMode.DISABLED
            return await message.reply_text(strip_markdown(text)[:4000], **retry_kwargs)
        raise


async def safe_edit_text(message: Any, text: str, **kwargs: Any) -> Any:
    """Edita un mensaje ignorando MessageNotModified y cayendo a texto plano ante EntityBoundsInvalid."""
    try:
        return await message.edit_text(text[:4090], **kwargs)
    except MessageNotModified:
        return None
    except BadRequest as exc:
        err_name = type(exc).__name__.lower()
        err_msg = str(exc).upper()
        if "entity" in err_name or "ENTITY_BOUNDS_INVALID" in err_msg or "PARSE" in err_msg or "TOO_LONG" in err_msg:
            retry_kwargs = dict(kwargs)
            retry_kwargs["parse_mode"] = ParseMode.DISABLED
            return await message.edit_text(strip_markdown(text)[:4000], **retry_kwargs)
        raise


def human_size(num_bytes: float | int) -> str:
    val = max(0.0, float(num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def human_duration(seconds: float | int) -> str:
    total = max(0, int(round(float(seconds or 0))))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}h {m:02d}m {s:02d}s"
    if m > 0:
        return f"{m:d}m {s:02d}s"
    return f"{s:d}s"


def render_progress_bar(percent: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, float(percent)))
    filled = int(round((pct / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


class ProgressUpdater:
    """Actualiza un mensaje de estado en Telegram respetando FloodWait e intervalo mínimo."""

    def __init__(self, message: Any, min_interval_sec: float = 3.5) -> None:
        self.message = message
        self.min_interval_sec = max(2.0, float(min_interval_sec))
        self._last_edit_at = 0.0
        self._last_text = ""
        self._lock = asyncio.Lock()

    async def update(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        force: bool = False,
    ) -> None:
        if self.message is None:
            return
        async with self._lock:
            now = time.monotonic()
            if not force and (now - self._last_edit_at) < self.min_interval_sec:
                return
            if text == self._last_text and not force:
                return
            try:
                await safe_edit_text(
                    self.message,
                    text,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                self._last_edit_at = time.monotonic()
                self._last_text = text
            except FloodWait as fw:
                wait_s = min(float(getattr(fw, "value", 5) or 5) + 0.5, 25.0)
                self._last_edit_at = time.monotonic() + wait_s
            except Exception:
                with contextlib.suppress(Exception):
                    self._last_edit_at = time.monotonic()


class TransferProgressTracker:
    """Calcula velocidad sostenida sobre ventana deslizante y tiempo restante estimado (ETA)."""

    def __init__(self, window_sec: float = 6.0) -> None:
        now = time.monotonic()
        self._start_ts = now
        self._window_sec = max(2.0, float(window_sec))
        self._samples: deque[tuple[float, int]] = deque([(now, 0)])
        self._ema_bps = 0.0

    def update(
        self,
        done: int,
        total: int,
        reported_speed: float = 0.0,
    ) -> tuple[float, float]:
        now = time.monotonic()
        done_i = max(0, int(done))

        if self._samples and (now - self._samples[-1][0]) < 0.25:
            self._samples[-1] = (now, done_i)
        else:
            self._samples.append((now, done_i))

        cutoff = now - self._window_sec
        while len(self._samples) > 2 and self._samples[1][0] <= cutoff:
            self._samples.popleft()

        anchor_ts, anchor_bytes = self._samples[0]
        elapsed = now - self._start_ts

        if reported_speed > 0:
            inst_bps = float(reported_speed)
            self._ema_bps = inst_bps if self._ema_bps <= 0 else (0.35 * inst_bps + 0.65 * self._ema_bps)
        elif total > 0 and done_i >= total and elapsed > 0.05:
            avg_bps = done_i / max(0.2, elapsed)
            self._ema_bps = avg_bps if self._ema_bps <= 0 else (0.5 * avg_bps + 0.5 * self._ema_bps)
        elif elapsed < 1.2:
            # Evita inflar la velocidad con ráfagas iniciales del buffer TCP en el primer segundo.
            if elapsed >= 0.8 and done_i > 0:
                self._ema_bps = done_i / max(1.0, elapsed)
        else:
            span = max(0.5, now - anchor_ts)
            win_bps = max(0.0, (done_i - anchor_bytes) / span)
            self._ema_bps = win_bps if self._ema_bps <= 0 else (0.45 * win_bps + 0.55 * self._ema_bps)

        speed = self._ema_bps
        eta = 0.0
        if speed > 64.0 and total > done_i:
            eta = (total - done_i) / speed
        return speed, eta


def format_progress_card(
    *,
    title: str,
    filename: str = "",
    percent: float | None = None,
    done_bytes: int = 0,
    total_bytes: int = 0,
    speed_text: str = "",
    eta_sec: float = 0.0,
    resolution: str = "",
    extra_line: str = "",
    job_id: str = "",
    owner_telemetry: OwnerTelemetry | None = None,
) -> str:
    """Formatea una tarjeta de progreso clara para todos los usuarios + telemetría extra para el dueño."""
    lines: list[str] = [title, f"`{DIVIDER}`"]
    if filename:
        lines.append(f"├ **Archivo:** `{safe_code(filename, 46)}`")
    if percent is not None:
        pct = max(0.0, min(100.0, float(percent)))
        lines.append(f"├ `{render_progress_bar(pct)}` `{pct:.1f}%`")
    if total_bytes > 0 or done_bytes > 0:
        if total_bytes > 0:
            lines.append(f"├ **Datos:** `{human_size(done_bytes)} / {human_size(total_bytes)}`")
        else:
            lines.append(f"├ **Datos:** `{human_size(done_bytes)}`")

    spd_lbl = speed_text.strip() or "Calculando..."
    eta_lbl = human_duration(eta_sec) if eta_sec > 0.5 else "Calculando..."
    res_lbl = resolution.strip() or "Auto"
    lines.append(f"├ **Vel:** `{spd_lbl}` · **ETA:** `{eta_lbl}`")
    lines.append(f"├ **Resolución:** `{safe_code(res_lbl, 28)}`")
    if extra_line:
        lines.append(f"├ {extra_line}")

    if owner_telemetry is not None:
        ram_used = human_size(owner_telemetry.ram_used_bytes)
        ram_tot = human_size(owner_telemetry.ram_total_bytes)
        disk_free = human_size(owner_telemetry.disk_free_bytes)
        lines.append(
            f"├ **Sistema:** CPU `{owner_telemetry.cpu_pct:.1f}%` · RAM `{ram_used}/{ram_tot}`"
        )
        lines.append(
            f"├ **Disco Libre:** `{disk_free}` · **Hilos:** `{owner_telemetry.active_threads}`"
        )

    if job_id:
        lines.append(f"└ **Trabajo:** `{safe_code(job_id, 24)}`")
    elif len(lines) > 2 and lines[-1].startswith("├ "):
        lines[-1] = "└ " + lines[-1][2:]
    return "\n".join(lines)


def build_main_menu_keyboard(is_owner: bool, auto_mode: bool = False) -> InlineKeyboardMarkup:
    auto_lbl = "⚡ Modo Lotes: ON" if auto_mode else "⚡ Modo Lotes: OFF"
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("🔎 Buscador (Cine y Anime)", callback_data="menu:buscar"),
            InlineKeyboardButton("🌸 Buscar en AnimeYT", callback_data="menu:animet"),
        ],
        [
            InlineKeyboardButton("📊 Mis Estadísticas", callback_data="menu:stats"),
            InlineKeyboardButton("📋 Cola Activa", callback_data="menu:queue"),
        ],
        [
            InlineKeyboardButton(auto_lbl, callback_data="menu:toggle_auto"),
            InlineKeyboardButton("📁 Explorador /ls", callback_data="ls:open:"),
        ],
        [
            InlineKeyboardButton("📡 Canales en Vivo", callback_data="ch:list"),
            InlineKeyboardButton("❓ Guía y Comandos", callback_data="menu:help"),
        ],
    ]
    if is_owner:
        rows.append(
            [
                InlineKeyboardButton("🛠️ Panel Admin", callback_data="adm:refresh"),
                InlineKeyboardButton("📈 Monitor /live", callback_data="adm:live"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton("🧪 Auditoría /audit", callback_data="adm:audit"),
                InlineKeyboardButton("🔄 Actualizar GitHub", callback_data="adm:update"),
            ]
        )
    return InlineKeyboardMarkup(rows)


def build_job_cancel_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛑 Cancelar trabajo", callback_data=f"job:cancel:{job_id}")]]
    )


def build_live_recording_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⏹️ Finalizar y Procesar", callback_data=f"job:stop_dvr:{job_id}"),
                InlineKeyboardButton("🛑 Cancelar DVR", callback_data=f"job:cancel:{job_id}"),
            ]
        ]
    )


PART_SIZE_CYCLE: tuple[int, ...] = (0, -1, 250, 500, 950, 1500)


def format_parts_mode_label(split_parts_mb: int, *, short: bool = False) -> str:
    if split_parts_mb < 0:
        return "Auto" if short else "Auto (TG/Disco)"
    if split_parts_mb > 0:
        return f"{split_parts_mb} MB"
    return "OFF" if short else "OFF (Solo falta disco)"


def build_compress_options_keyboard(job_id: str, opts: CompressionOptions) -> InlineKeyboardMarkup:
    codec_lbl = {"x265": "H.265", "x264": "H.264", "av1": "AV1 10-bit"}.get(opts.codec, opts.codec)
    res_lbl = "Original" if opts.resolution == "original" else f"{opts.resolution}p"
    rate_lbl = f"{opts.target_mb} MB (2-Pass)" if opts.target_mb > 0 else f"CRF {opts.crf}"
    audio_lbl = {
        "aac_128": "AAC 128k",
        "aac_96": "AAC 96k",
        "opus_96": "Opus 96k",
        "copy": "Copiar",
        "mute": "Sin audio",
    }.get(opts.audio_mode, opts.audio_mode)
    fps_lbl = "Orig FPS" if opts.fps_limit == 0 else f"{opts.fps_limit} FPS"
    send_lbl = "📄 Documento" if opts.send_as_document else "🎬 Video"
    parts_lbl = format_parts_mode_label(getattr(opts, "split_parts_mb", 0))

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("▶️ COMPRIMIR AHORA", callback_data=f"opt:go:{job_id}"),
                InlineKeyboardButton("🎞️ Muestra 15s", callback_data=f"opt:sample:{job_id}"),
            ],
            [
                InlineKeyboardButton(f"Códec: {codec_lbl}", callback_data=f"opt:codec:{job_id}"),
                InlineKeyboardButton(f"Calidad: {rate_lbl}", callback_data=f"opt:crf:{job_id}"),
            ],
            [
                InlineKeyboardButton(f"Resolución: {res_lbl}", callback_data=f"opt:res:{job_id}"),
                InlineKeyboardButton(f"Preset: {opts.preset}", callback_data=f"opt:preset:{job_id}"),
            ],
            [
                InlineKeyboardButton(f"Audio: {audio_lbl}", callback_data=f"opt:audio:{job_id}"),
                InlineKeyboardButton(f"Contenedor: {opts.container.upper()}", callback_data=f"opt:cont:{job_id}"),
            ],
            [
                InlineKeyboardButton(f"FPS: {fps_lbl}", callback_data=f"opt:fps:{job_id}"),
                InlineKeyboardButton(f"Envío: {send_lbl}", callback_data=f"opt:doc:{job_id}"),
            ],
            [
                InlineKeyboardButton(
                    f"{'✅' if opts.hdr_to_sdr else '⬜'} HDR→SDR",
                    callback_data=f"opt:hdr:{job_id}",
                ),
                InlineKeyboardButton(
                    f"{'✅' if opts.auto_crop else '⬜'} AutoCrop",
                    callback_data=f"opt:crop:{job_id}",
                ),
                InlineKeyboardButton(
                    f"{'✅' if opts.burn_subtitles else '⬜'} Subs",
                    callback_data=f"opt:subs:{job_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"{'✅' if opts.loudnorm else '⬜'} Loudnorm",
                    callback_data=f"opt:loud:{job_id}",
                ),
                InlineKeyboardButton(
                    f"{'✅' if opts.deband else '⬜'} Deband",
                    callback_data=f"opt:deband:{job_id}",
                ),
                InlineKeyboardButton(
                    f"{'✅' if opts.anti_bloat else '⬜'} Anti-Engorde",
                    callback_data=f"opt:bloat:{job_id}",
                ),
            ],
            [
                InlineKeyboardButton(f"🧩 Partes al vuelo: {parts_lbl}", callback_data=f"opt:parts:{job_id}"),
            ],
            [
                InlineKeyboardButton("⚡ Solo Remux MP4", callback_data=f"opt:remux_mp4:{job_id}"),
                InlineKeyboardButton("🎵 Extraer Audio", callback_data=f"opt:audio_mp3:{job_id}"),
            ],
            [
                InlineKeyboardButton("💾 Guardar como Preset", callback_data=f"opt:save:{job_id}"),
                InlineKeyboardButton("❌ Cancelar", callback_data=f"opt:cancel:{job_id}"),
            ],
        ]
    )


def build_url_quality_keyboard(
    job_id: str,
    qualities: list[UrlQualityOption],
    has_chapters: bool = False,
    audio_tracks: list[AudioTrackOption] | None = None,
    selected_audio_lang: str = "",
    is_non_video: bool = False,
    split_parts_mb: int = 0,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if is_non_video:
        rows.append([InlineKeyboardButton("📥 Descargar (Leech · Documento)", callback_data=f"urlq:raw:{job_id}:0")])
        rows.append([InlineKeyboardButton("❌ Cancelar", callback_data=f"urlq:cancel:{job_id}")])
        return InlineKeyboardMarkup(rows)

    if audio_tracks and len(audio_tracks) > 1:
        audio_row: list[InlineKeyboardButton] = []
        for tr in audio_tracks[:6]:
            is_sel = (selected_audio_lang == tr.lang_code) or (not selected_audio_lang and tr == audio_tracks[0])
            prefix = "✅" if is_sel else "🔊"
            audio_row.append(
                InlineKeyboardButton(
                    f"{prefix} {tr.label[:14]}",
                    callback_data=f"urlq:alang:{job_id}:{tr.lang_code[:12]}",
                )
            )
            if len(audio_row) == 3:
                rows.append(audio_row)
                audio_row = []
        if audio_row:
            rows.append(audio_row)

    for q in qualities[:6]:
        size_txt = f" (~{human_size(q.estimated_bytes)})" if q.estimated_bytes > 0 else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"🎬 {q.label}{size_txt} → Comprimir",
                    callback_data=f"urlq:comp:{job_id}:{q.height}",
                ),
                InlineKeyboardButton(
                    f"📥 {q.label} Leech",
                    callback_data=f"urlq:raw:{job_id}:{q.height}",
                ),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton("🎬 Mejor → Comprimir", callback_data=f"urlq:comp:{job_id}:0"),
            InlineKeyboardButton("📥 Mejor → Leech", callback_data=f"urlq:raw:{job_id}:0"),
        ]
    )
    parts_lbl = format_parts_mode_label(split_parts_mb)
    rows.append(
        [
            InlineKeyboardButton(
                f"🧩 Comprimir en partes: {parts_lbl}",
                callback_data=f"urlq:parts:{job_id}",
            )
        ]
    )
    if has_chapters:
        rows.append([InlineKeyboardButton("📚 Ver Capítulos Detectados", callback_data=f"chap:list:{job_id}")])
    rows.append([InlineKeyboardButton("❌ Cancelar", callback_data=f"urlq:cancel:{job_id}")])
    return InlineKeyboardMarkup(rows)


def build_sniffer_chapters_keyboard(
    job_id: str,
    chapters: list[DetectedChapter],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    chunk: list[InlineKeyboardButton] = []
    for ch in chapters[:16]:
        chunk.append(
            InlineKeyboardButton(
                f"Cap {ch.number}",
                callback_data=f"chap:one:{job_id}:{ch.index}",
            )
        )
        if len(chunk) == 4:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)

    rows.append(
        [
            InlineKeyboardButton("📥 Todos (Leech)", callback_data=f"chap:all_raw:{job_id}"),
            InlineKeyboardButton("🎬 Todos (Comprimir)", callback_data=f"chap:all_comp:{job_id}"),
        ]
    )
    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"chap:cancel:{job_id}")])
    return InlineKeyboardMarkup(rows)


SERIES_RESOLUTION_CYCLE: tuple[int, ...] = (0, 1080, 720, 480, 360)


def format_series_res_label(max_height: int, short: bool = False) -> str:
    if max_height and max_height > 0:
        return f"{max_height}p"
    return "Máx" if short else "Máxima"


def build_series_seasons_keyboard(
    job_id: str,
    catalog: SeriesCatalog,
    max_height: int = 0,
    action_kind: str = "leech",
    *,
    defer_upload: bool = False,
    can_watch: bool = True,
) -> InlineKeyboardMarkup:
    res_lbl = format_series_res_label(max_height, short=False)
    res_short = format_series_res_label(max_height, short=True)
    mode_lbl = "🎬 Comprimir" if action_kind == "compress" else "⚡ Leech"
    batch_lbl = "📦 Esperar lote → En orden" if defer_upload else "⚡ Subir al instante"
    rows: list[list[InlineKeyboardButton]] = []
    if catalog.current_episode is not None:
        cur = catalog.current_episode
        cur_tag = f"T{cur.season:02d}{cur.episode_label}"
        rows.append(
            [
                InlineKeyboardButton(
                    f"📥 Cap {cur_tag} ({res_short} · Leech)",
                    callback_data=f"ser:cur_raw:{job_id}",
                ),
                InlineKeyboardButton(
                    f"🎬 Comprimir {cur_tag} ({res_short})",
                    callback_data=f"ser:cur_comp:{job_id}",
                ),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(f"🎞️ Res: {res_lbl}", callback_data=f"ser:res:{job_id}"),
            InlineKeyboardButton(f"⚙️ Modo: {mode_lbl}", callback_data=f"ser:act:{job_id}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(f"📦 Entrega: {batch_lbl}", callback_data=f"ser:batch:{job_id}"),
        ]
    )

    chunk: list[InlineKeyboardButton] = []
    for sea in catalog.seasons[:20]:
        cnt = len(sea.episodes)
        chunk.append(
            InlineKeyboardButton(
                f"📂 T{sea.season_number} ({cnt} caps)",
                callback_data=f"ser:s:{job_id}:{sea.season_number}",
            )
        )
        if len(chunk) == 2:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)

    if can_watch and (catalog.series_url or "").startswith(("http://", "https://")):
        rows.append(
            [
                InlineKeyboardButton("🔔 Seguir estrenos", callback_data=f"ser:watch:{job_id}"),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton("🔄 Re-escanear (Playwright)", callback_data=f"ser:rescan:{job_id}"),
            InlineKeyboardButton("❌ Cancelar", callback_data=f"ser:cancel:{job_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_series_episodes_keyboard(
    job_id: str,
    season: SeasonInfo,
    page: int = 0,
    per_page: int = 16,
    max_height: int = 0,
    action_kind: str = "leech",
    *,
    select_mode: bool = False,
    selected_indices: set[int] | None = None,
    defer_upload: bool = False,
) -> InlineKeyboardMarkup:
    eps = season.episodes
    total = len(eps)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_eps = eps[start : start + per_page]

    res_lbl = format_series_res_label(max_height, short=False)
    res_short = format_series_res_label(max_height, short=True)
    is_comp = action_kind == "compress"
    mode_lbl = "🎬 Comprimir" if is_comp else "⚡ Leech"
    act_emoji = "🎬" if is_comp else "📥"
    act_word = "Comprimir" if is_comp else "Leech"
    sel_verb = "Comprimir" if is_comp else "Descargar"
    batch_lbl = "📦 Esperar lote → En orden" if defer_upload else "⚡ Subir al instante"

    sel_set = {i for i in (selected_indices or set()) if 0 <= i < total}
    sel_count = len(sel_set)
    show_checks = bool(select_mode or sel_count > 0)
    msel_lbl = "☑️ Selección: ON" if select_mode else "☑️ Modo Selección"

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"🎞️ Res: {res_lbl}",
                callback_data=f"ser:res:{job_id}:{season.season_number}:{page}",
            ),
            InlineKeyboardButton(
                f"⚙️ Modo: {mode_lbl}",
                callback_data=f"ser:act:{job_id}:{season.season_number}:{page}",
            ),
        ],
        [
            InlineKeyboardButton(
                f"📦 Entrega: {batch_lbl}",
                callback_data=f"ser:batch:{job_id}:{season.season_number}:{page}",
            ),
        ],
        [
            InlineKeyboardButton(
                msel_lbl,
                callback_data=f"ser:msel:{job_id}:{season.season_number}:{page}",
            ),
            InlineKeyboardButton(
                "⌨️ Escribir ej. 1,3,7,9",
                callback_data=f"ser:txt:{job_id}:{season.season_number}:{page}",
            ),
        ],
    ]

    chunk: list[InlineKeyboardButton] = []
    for offset, ep in enumerate(slice_eps):
        abs_idx = start + offset
        if show_checks:
            mark = "✅" if abs_idx in sel_set else "▫️"
            btn_lbl = f"{mark} E{ep.episode:02d}"
        else:
            btn_lbl = f"T{ep.season:02d}{ep.episode_label}"
        chunk.append(
            InlineKeyboardButton(
                btn_lbl,
                callback_data=f"ser:ep:{job_id}:{season.season_number}:{abs_idx}:{page}",
            )
        )
        if len(chunk) == 4:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"ser:p:{job_id}:{season.season_number}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"ser:noop:{job_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"ser:p:{job_id}:{season.season_number}:{page + 1}"))
        rows.append(nav)

    if sel_count > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    f"{act_emoji} {sel_verb} elegidos ({sel_count})",
                    callback_data=f"ser:selgo:{job_id}:{season.season_number}",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "☑️ Marcar todos",
                    callback_data=f"ser:selall:{job_id}:{season.season_number}:{page}",
                ),
                InlineKeyboardButton(
                    "🧹 Limpiar",
                    callback_data=f"ser:clear:{job_id}:{season.season_number}:{page}",
                ),
            ]
        )
    elif select_mode:
        rows.append(
            [
                InlineKeyboardButton(
                    f"☑️ Marcar todos ({total})",
                    callback_data=f"ser:selall:{job_id}:{season.season_number}:{page}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                f"{act_emoji} Toda la T{season.season_number} ({total} caps · {act_word} · {res_short})",
                callback_data=f"ser:all:{job_id}:{season.season_number}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🔙 Temporadas", callback_data=f"ser:back:{job_id}"),
            InlineKeyboardButton("🔄 Re-escanear", callback_data=f"ser:rescan:{job_id}:{season.season_number}:{page}"),
            InlineKeyboardButton("❌ Cerrar", callback_data=f"ser:cancel:{job_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_admin_keyboard(
    access_mode: str,
    max_jobs: int,
    threads: int,
    uploader: str,
    error_alerts: bool,
) -> InlineKeyboardMarkup:
    mode_lbl = "🔓 Público" if access_mode == "public" else "🔒 Privado"
    alert_lbl = "🔔 Alertas: ON" if error_alerts else "🔕 Alertas: OFF"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"Acceso: {mode_lbl}", callback_data="adm:access"),
                InlineKeyboardButton(f"Concurrencia: {max_jobs}", callback_data="adm:jobs"),
            ],
            [
                InlineKeyboardButton(f"Hilos FFmpeg: {threads}", callback_data="adm:threads"),
                InlineKeyboardButton(f"Subida >2GB: {uploader}", callback_data="adm:uploader"),
            ],
            [
                InlineKeyboardButton(alert_lbl, callback_data="adm:alerts"),
                InlineKeyboardButton("🧪 Auditar Módulos", callback_data="adm:audit"),
            ],
            [
                InlineKeyboardButton("🌐 Instalar Playwright", callback_data="adm:pw_install"),
                InlineKeyboardButton("🧹 Purgar Temps", callback_data="adm:purge"),
            ],
            [
                InlineKeyboardButton("🔄 Actualizar GitHub", callback_data="adm:update"),
                InlineKeyboardButton("♻️ Reiniciar Bot", callback_data="adm:restart"),
            ],
            [
                InlineKeyboardButton("🔁 Refrescar", callback_data="adm:refresh"),
            ],
        ]
    )


def build_restart_confirm_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("♻️ Confirmar y forzar reinicio", callback_data=f"adm:restart_confirm:{token}"),
            ],
            [
                InlineKeyboardButton("❌ Cancelar", callback_data=f"adm:restart_cancel:{token}"),
            ],
        ]
    )


def build_channels_keyboard(channels: list[WatchedChannelRecord]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for ch in channels[:12]:
        state_icon = "🟢" if ch.enabled else "⏸️"
        kind_icon = "📺" if getattr(ch, "watch_kind", "live") == "series" else "🔴"
        act_icon = "🎬" if ch.post_action == "compress" else "📤"
        ep_hint = f" ({ch.last_live_id})" if getattr(ch, "watch_kind", "live") == "series" and ch.last_live_id else ""
        name = f"{(ch.channel_name or ch.channel_url)[:18]}{ep_hint}"[:24]
        rows.append(
            [
                InlineKeyboardButton(f"{state_icon}{kind_icon} {name}", callback_data=f"ch:tog:{ch.id}"),
                InlineKeyboardButton(f"{act_icon} Acción", callback_data=f"ch:act:{ch.id}"),
                InlineKeyboardButton("🔎 Probar", callback_data=f"ch:chk:{ch.id}"),
                InlineKeyboardButton("🗑️", callback_data=f"ch:del:{ch.id}"),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("🔄 Comprobar Todos Ahora", callback_data="ch:check_all"),
            InlineKeyboardButton("🧹 Limpiar Historial", callback_data="ch:clear_hist"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_ls_keyboard(entries: list[WorkspaceEntry], rel_path: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if rel_path:
        parent = str(rel_path).rsplit("/", 1)[0] if "/" in rel_path else ""
        rows.append([InlineKeyboardButton("⬆️ Subir nivel", callback_data=f"ls:open:{parent}")])

    for idx, entry in enumerate(entries[:18]):
        if entry.is_dir:
            rows.append(
                [
                    InlineKeyboardButton(f"📁 {entry.name[:32]}", callback_data=f"ls:open:{entry.rel_path}"),
                ]
            )
        elif entry.is_archive:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🗜️ {entry.name[:24]} ({human_size(entry.size)})",
                        callback_data=f"ls:extract:{idx}",
                    ),
                    InlineKeyboardButton("🗑️", callback_data=f"ls:del:{idx}"),
                ]
            )
        elif entry.is_video:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🎬 Comprimir {entry.name[:18]}",
                        callback_data=f"ls:comp:{idx}",
                    ),
                    InlineKeyboardButton(
                        f"📤 Enviar ({human_size(entry.size)})",
                        callback_data=f"ls:send:{idx}",
                    ),
                    InlineKeyboardButton("🗑️", callback_data=f"ls:del:{idx}"),
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"📄 Enviar {entry.name[:22]} ({human_size(entry.size)})",
                        callback_data=f"ls:send:{idx}",
                    ),
                    InlineKeyboardButton("🗑️", callback_data=f"ls:del:{idx}"),
                ]
            )

    rows.append([InlineKeyboardButton("🔄 Refrescar /ls", callback_data=f"ls:open:{rel_path}")])
    return InlineKeyboardMarkup(rows)


def build_compucali_search_keyboard(
    search_id: str,
    results: list[CompucaliSearchResult],
    active_filter: str = "all",
    page: int = 0,
    per_page: int = 6,
) -> InlineKeyboardMarkup:
    """Construye teclado interactivo para resultados de búsqueda en CompucaliTV."""
    filtered = (
        results
        if active_filter == "all"
        else [r for r in results if r.post_type == active_filter]
    )
    total = len(filtered)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = filtered[start : start + per_page]

    def _flt_lbl(code: str, lbl: str) -> str:
        return f"✅ {lbl}" if active_filter == code else lbl

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(_flt_lbl("all", "Todo"), callback_data=f"ccv:flt:{search_id}:all"),
            InlineKeyboardButton(_flt_lbl("movies", "Pelis"), callback_data=f"ccv:flt:{search_id}:movies"),
            InlineKeyboardButton(_flt_lbl("tvshows", "Series"), callback_data=f"ccv:flt:{search_id}:tvshows"),
            InlineKeyboardButton(_flt_lbl("animes", "Animes"), callback_data=f"ccv:flt:{search_id}:animes"),
        ]
    ]

    icon_map = {"movies": "🎬", "tvshows": "📺", "animes": "🌸"}
    for item in slice_items:
        icon = icon_map.get(item.post_type, "🎬")
        lbl = f"{icon} {item.title}"
        if item.year and item.year not in item.title:
            lbl = f"{lbl} ({item.year})"
        rows.append(
            [
                InlineKeyboardButton(
                    lbl[:52],
                    callback_data=f"ccv:pick:{search_id}:{item.post_id}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"ccv:pg:{search_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"ccv:noop:{search_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"ccv:pg:{search_id}:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"ccv:cancel:{search_id}")])
    return InlineKeyboardMarkup(rows)


def build_animeyt_search_keyboard(
    search_id: str,
    results: list[AnimeYTSearchResult],
    page: int = 0,
    per_page: int = 6,
) -> InlineKeyboardMarkup:
    """Construye teclado interactivo para resultados de búsqueda en AnimeYT."""
    total = len(results)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = results[start : start + per_page]

    rows: list[list[InlineKeyboardButton]] = []
    for item in slice_items:
        lbl = f"🌸 {item.title}"
        rows.append(
            [
                InlineKeyboardButton(
                    lbl[:52],
                    callback_data=f"ayt:pick:{search_id}:{item.post_id}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"ayt:pg:{search_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"ayt:noop:{search_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"ayt:pg:{search_id}:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"ayt:cancel:{search_id}")])
    return InlineKeyboardMarkup(rows)


def build_unified_search_keyboard(
    search_id: str,
    items: list[UnifiedSearchItem],
    active_source: str = "all",
    page: int = 0,
    per_page: int = 6,
) -> InlineKeyboardMarkup:
    """Construye teclado interactivo para el buscador unificado CompucaliTV + AnimeYT."""
    filtered = (
        items
        if active_source == "all"
        else [it for it in items if it.source_site == active_source]
    )
    total = len(filtered)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = filtered[start : start + per_page]

    def _src_lbl(code: str, lbl: str) -> str:
        return f"✅ {lbl}" if active_source == code else lbl

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(_src_lbl("all", "Todo"), callback_data=f"uni:flt:{search_id}:all"),
            InlineKeyboardButton(_src_lbl("compucalitv", "CompucaliTV"), callback_data=f"uni:flt:{search_id}:compucalitv"),
            InlineKeyboardButton(_src_lbl("animeyt", "AnimeYT"), callback_data=f"uni:flt:{search_id}:animeyt"),
        ]
    ]

    for item in slice_items:
        lbl = f"{item.site_badge} {item.title}"
        if item.year and item.year not in item.title:
            lbl = f"{lbl} ({item.year})"
        rows.append(
            [
                InlineKeyboardButton(
                    lbl[:52],
                    callback_data=f"uni:pick:{search_id}:{item.item_id}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"uni:pg:{search_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"uni:noop:{search_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"uni:pg:{search_id}:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"uni:cancel:{search_id}")])
    return InlineKeyboardMarkup(rows)


def build_host_folder_keyboard(
    job_id: str,
    folder: HostFolder,
    *,
    page: int = 0,
    per_page: int = 8,
    selected_indices: set[int] | None = None,
    action_kind: str = "leech",
    split_parts_mb: int = 0,
    defer_upload: bool = False,
    has_videos: bool = False,
) -> InlineKeyboardMarkup:
    """Teclado paginado con selección múltiple para carpetas de Mega y GoFile."""
    items = folder.items
    total = len(items)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = items[start : start + per_page]

    sel_set = {i for i in (selected_indices or set()) if 0 <= i < total}
    sel_count = len(sel_set)
    sel_bytes = sum(items[i].size for i in sel_set)
    is_comp = has_videos and action_kind == "compress"
    mode_lbl = "🎬 Comprimir" if is_comp else "⚡ Leech"
    batch_lbl = "📦 Esperar lote" if defer_upload else "⚡ Al instante"

    rows: list[list[InlineKeyboardButton]] = []
    if has_videos:
        rows.append(
            [
                InlineKeyboardButton(f"⚙️ Modo: {mode_lbl}", callback_data=f"fld:act:{job_id}"),
                InlineKeyboardButton(f"Entrega: {batch_lbl}", callback_data=f"fld:batch:{job_id}"),
            ]
        )
        if is_comp:
            parts_lbl = format_parts_mode_label(split_parts_mb)
            rows.append(
                [
                    InlineKeyboardButton(f"🧩 Partes al vuelo: {parts_lbl}", callback_data=f"fld:parts:{job_id}"),
                ]
            )
    else:
        rows.append(
            [
                InlineKeyboardButton(f"Entrega: {batch_lbl}", callback_data=f"fld:batch:{job_id}"),
            ]
        )

    for offset, item in enumerate(slice_items):
        abs_idx = start + offset
        mark = "✅" if abs_idx in sel_set else "⬜"
        sz_txt = f" ({human_size(item.size)})" if item.size > 0 else ""
        disp = (item.rel_path or item.name or f"archivo_{abs_idx + 1}").strip()
        if len(disp) > 34:
            disp = f"…{disp[-33:]}"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark} {disp}{sz_txt}",
                    callback_data=f"fld:tog:{job_id}:{abs_idx}:{page}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"fld:pg:{job_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"fld:noop:{job_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"fld:pg:{job_id}:{page + 1}"))
        rows.append(nav)

    sel_controls = [
        InlineKeyboardButton(
            f"☑️ Marcar todos ({total})",
            callback_data=f"fld:selall:{job_id}:{page}",
        )
    ]
    if sel_count > 0:
        sel_controls.append(
            InlineKeyboardButton("🧹 Limpiar", callback_data=f"fld:clear:{job_id}:{page}")
        )
    rows.append(sel_controls)

    if sel_count > 0:
        sel_sz = f" · {human_size(sel_bytes)}" if sel_bytes > 0 else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"🚀 Encolar elegidos ({sel_count}{sel_sz})",
                    callback_data=f"fld:selgo:{job_id}",
                )
            ]
        )

    tot_sz = f" · {human_size(folder.total_size)}" if folder.total_size > 0 else ""
    rows.append(
        [
            InlineKeyboardButton(
                f"📥 Encolar TODOS ({total}{tot_sz})",
                callback_data=f"fld:all:{job_id}",
            )
        ]
    )
    rows.append([InlineKeyboardButton("❌ Cancelar", callback_data=f"fld:cancel:{job_id}")])
    return InlineKeyboardMarkup(rows)

