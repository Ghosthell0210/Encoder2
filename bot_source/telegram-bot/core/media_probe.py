"""Inspección técnica de archivos multimedia vía ffprobe JSON y reporte MediaInfo."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path

from core.ui_helpers import DIVIDER, human_duration, human_size, safe_code


@dataclass(slots=True)
class MediaInfo:
    path: Path
    file_size: int = 0
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    video_codec: str = ""
    pix_fmt: str = ""
    bitrate_kbps: int = 0
    is_hdr: bool = False
    has_audio: bool = False
    audio_codec: str = ""
    audio_channels: int = 0
    audio_sample_rate: int = 0
    has_subtitles: bool = False
    subtitle_langs: list[str] = field(default_factory=list)
    format_name: str = ""


def _parse_fps(raw: str) -> float:
    if not raw or "/" not in raw:
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 0.0
    num, den = raw.split("/", 1)
    try:
        n = float(num)
        d = float(den)
        return round(n / d, 3) if d > 0 else 0.0
    except ValueError:
        return 0.0


async def probe_media(file_path: Path) -> MediaInfo:
    """Ejecuta ffprobe JSON y construye MediaInfo completo."""
    size = file_path.stat().st_size if file_path.is_file() else 0
    info = MediaInfo(path=file_path, file_size=size)

    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    if proc.returncode != 0:
        return info

    try:
        data = json.loads(out.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return info

    fmt = data.get("format") or {}
    info.format_name = str(fmt.get("format_name") or "")
    try:
        info.duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        info.duration = 0.0
    try:
        br = int(fmt.get("bit_rate") or 0)
        info.bitrate_kbps = br // 1000 if br > 0 else 0
    except (TypeError, ValueError):
        info.bitrate_kbps = 0

    for st in data.get("streams") or []:
        ctype = st.get("codec_type")
        if ctype == "video" and not info.video_codec:
            info.video_codec = str(st.get("codec_name") or "")
            info.width = int(st.get("width") or 0)
            info.height = int(st.get("height") or 0)
            info.pix_fmt = str(st.get("pix_fmt") or "")
            info.fps = _parse_fps(str(st.get("avg_frame_rate") or st.get("r_frame_rate") or ""))
            trc = str(st.get("color_transfer") or "").lower()
            prim = str(st.get("color_primaries") or "").lower()
            info.is_hdr = trc in {"smpte2084", "arib-std-b67"} or "2020" in prim
            if info.duration <= 0:
                try:
                    info.duration = float(st.get("duration") or 0.0)
                except (TypeError, ValueError):
                    pass
        elif ctype == "audio" and not info.has_audio:
            info.has_audio = True
            info.audio_codec = str(st.get("codec_name") or "")
            info.audio_channels = int(st.get("channels") or 0)
            info.audio_sample_rate = int(st.get("sample_rate") or 0)
        elif ctype == "subtitle":
            info.has_subtitles = True
            tags = st.get("tags") or {}
            lang = str(tags.get("language") or "und")
            if lang not in info.subtitle_langs:
                info.subtitle_langs.append(lang)

    return info


def format_mediainfo_report(info: MediaInfo, filename: str | None = None) -> str:
    name = safe_code(filename or info.path.name, 60, fallback="media")
    res = f"{info.width}×{info.height}" if info.width and info.height else "Desconocida"
    hdr_lbl = "Sí (HDR10/HLG)" if info.is_hdr else "No (SDR)"
    audio_lbl = (
        f"{safe_code(info.audio_codec.upper(), 16)} · {info.audio_channels}ch · {info.audio_sample_rate} Hz"
        if info.has_audio
        else "Sin pista de audio"
    )
    subs_lbl = (
        safe_code(", ".join(info.subtitle_langs), 48)
        if info.subtitle_langs
        else ("Sí" if info.has_subtitles else "Ninguno")
    )
    fmt_lbl = safe_code(info.format_name or "N/A", 32)
    vcodec_lbl = safe_code(info.video_codec.upper() or "N/A", 16)
    pix_lbl = safe_code(info.pix_fmt or "N/A", 24)
    return (
        f"📋 **MediaInfo · `{name}`**\n"
        f"`{DIVIDER}`\n"
        f"├ **Tamaño:** `{human_size(info.file_size)}` · **Duración:** `{human_duration(info.duration)}`\n"
        f"├ **Contenedor:** `{fmt_lbl}` · **Bitrate:** `{info.bitrate_kbps} kbps`\n"
        f"├ **Video:** `{vcodec_lbl}` · `{res}` · `{info.fps:.2f} fps`\n"
        f"├ **Color:** `{pix_lbl}` · **HDR:** `{hdr_lbl}`\n"
        f"├ **Audio:** `{audio_lbl}`\n"
        f"└ **Subtítulos:** `{subs_lbl}`"
    )
