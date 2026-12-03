"""Motor FFmpeg para compresión avanzada (AV1 10-bit, HEVC, H.264, 2-Pass y Anti-Engorde)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from core.job_log_capture import record_current_job_ffmpeg_line
from core.media_probe import MediaInfo

logger = logging.getLogger("hydrocompress.ffmpeg")


class JobCancelledError(Exception):
    """Se lanza cuando el usuario o administrador cancela un trabajo en curso."""


class CompressionBloatedError(Exception):
    """Se lanza cuando el archivo comprimido supera o iguala al original (Anti-Engorde)."""

    def __init__(self, output_bytes: int, input_bytes: int) -> None:
        self.output_bytes = output_bytes
        self.input_bytes = input_bytes
        super().__init__(
            f"Resultado ({output_bytes}) >= entrada ({input_bytes}); activada protección Anti-Engorde."
        )


ProgressCallback = Callable[[float, float, float, int], Awaitable[None]]


@dataclass(slots=True)
class CompressionOptions:
    codec: str = "x265"          # "x265" | "x264" | "av1"
    crf: int = 26
    preset: str = "medium"
    resolution: str = "original"  # "original" | "1080" | "720" | "480" | "360"
    audio_mode: str = "aac_128"   # "aac_128" | "aac_96" | "opus_96" | "copy" | "mute"
    container: str = "mp4"        # "mp4" | "mkv"
    fps_limit: int = 0            # 0 = original | 30 | 24
    hdr_to_sdr: bool = False
    auto_crop: bool = False
    deband: bool = False
    deinterlace: bool = False
    loudnorm: bool = False
    burn_subtitles: bool = False
    target_mb: int = 0            # >0 activa modo 2-Pass a tamaño exacto
    sample_sec: int = 0           # >0 genera muestra de N segundos
    watermark_text: str = ""
    watermark_pos: str = "br"     # tl | tr | bl | br
    send_as_document: bool = False
    anti_bloat: bool = True
    preferred_audio_lang: str = ""
    split_parts_mb: int = 0       # 0=Auto solo si falta disco | -1=Siempre en partes (Auto) | >0=Máx MB por parte

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_saved_dict(
        cls,
        raw: dict[str, Any] | None,
        watermark_text: str = "",
        watermark_pos: str = "br",
        send_as_document: bool = False,
    ) -> CompressionOptions:
        opts = cls(
            watermark_text=watermark_text,
            watermark_pos=watermark_pos if watermark_pos in {"tl", "tr", "bl", "br"} else "br",
            send_as_document=send_as_document,
        )
        if not raw:
            return opts
        for key in (
            "codec",
            "crf",
            "preset",
            "resolution",
            "audio_mode",
            "container",
            "fps_limit",
            "hdr_to_sdr",
            "auto_crop",
            "deband",
            "deinterlace",
            "loudnorm",
            "burn_subtitles",
            "target_mb",
            "anti_bloat",
            "preferred_audio_lang",
            "split_parts_mb",
        ):
            if key in raw and raw[key] is not None:
                setattr(opts, key, raw[key])
        with contextlib.suppress(TypeError, ValueError):
            opts.split_parts_mb = int(opts.split_parts_mb)
        if watermark_text:
            opts.watermark_text = watermark_text
        if watermark_pos in {"tl", "tr", "bl", "br"}:
            opts.watermark_pos = watermark_pos
        opts.send_as_document = send_as_document
        return opts

    def summary_tag(self) -> str:
        codec_lbl = {"x265": "H.265", "x264": "H.264", "av1": "AV1"}.get(self.codec, self.codec)
        res_lbl = "Original" if self.resolution == "original" else f"{self.resolution}p"
        rate_lbl = f"{self.target_mb}MB (2-Pass)" if self.target_mb > 0 else f"CRF {self.crf}"
        parts_lbl = ""
        if self.split_parts_mb < 0:
            parts_lbl = " · Partes Auto"
        elif self.split_parts_mb > 0:
            parts_lbl = f" · Partes {self.split_parts_mb}MB"
        return f"{codec_lbl} · {res_lbl} · {rate_lbl} · {self.container.upper()}{parts_lbl}"


_ENCODER_CACHE: dict[str, bool] = {}


async def is_encoder_available(encoder_name: str) -> bool:
    if encoder_name in _ENCODER_CACHE:
        return _ENCODER_CACHE[encoder_name]
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-encoders",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        ok = encoder_name in out.decode("utf-8", errors="replace")
    except Exception:
        ok = False
    _ENCODER_CACHE[encoder_name] = ok
    return ok


async def detect_crop_filter(input_path: Path, duration_sec: float) -> str | None:
    """Ejecuta cropdetect en un punto medio del video para recortar bandas negras."""
    seek_at = max(2.0, min(duration_sec * 0.35, 120.0)) if duration_sec > 10 else 0.0
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-ss",
        f"{seek_at:.2f}",
        "-i",
        str(input_path),
        "-t",
        "4",
        "-vf",
        "cropdetect=24:16:0",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=25)
        crops = re.findall(r"crop=(\d+:\d+:\d+:\d+)", err.decode("utf-8", errors="replace"))
        if crops:
            return f"crop={crops[-1]}"
    except Exception:
        logger.warning("Error detectando bordes negros con cropdetect", exc_info=True)
    return None


def _escape_drawtext(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def _escape_subtitles_path(path: Path) -> str:
    raw = str(path.resolve())
    return raw.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _build_video_filters(
    opts: CompressionOptions,
    info: MediaInfo,
    crop_filter: str | None = None,
    subtitle_file: Path | None = None,
) -> list[str]:
    vf: list[str] = []

    if opts.deinterlace:
        vf.append("bwdif=mode=send_frame:parity=auto:deint=all")

    if crop_filter:
        vf.append(crop_filter)

    if opts.resolution != "original" and opts.resolution.isdigit():
        target_h = int(opts.resolution)
        if info.height == 0 or target_h < info.height:
            vf.append(f"scale=-2:{target_h}:flags=lanczos")

    if opts.fps_limit > 0 and (info.fps <= 0 or info.fps > opts.fps_limit + 0.5):
        vf.append(f"fps={opts.fps_limit}")

    if opts.hdr_to_sdr or info.is_hdr:
        if opts.hdr_to_sdr:
            vf.append("zscale=t=linear:npl=100,format=gbrpf32le,tonemap=hable,zscale=t=bt709:m=bt709:r=tv,format=yuv420p")

    if opts.deband:
        vf.append("gradfun=strength=1.2:radius=16")

    if opts.burn_subtitles and subtitle_file is not None and subtitle_file.exists():
        vf.append(f"subtitles='{_escape_subtitles_path(subtitle_file)}'")

    if opts.watermark_text.strip():
        escaped = _escape_drawtext(opts.watermark_text.strip())
        pos_map = {
            "tl": "x=20:y=20",
            "tr": "x=w-tw-20:y=20",
            "bl": "x=20:y=h-th-20",
            "br": "x=w-tw-20:y=h-th-20",
        }
        xy = pos_map.get(opts.watermark_pos, "x=w-tw-20:y=h-th-20")
        vf.append(
            f"drawtext=text='{escaped}':fontcolor=white@0.78:fontsize=20:"
            f"box=1:boxcolor=black@0.35:boxborderw=6:{xy}"
        )

    return vf


def _audio_bitrate_bps(audio_mode: str) -> int:
    return {
        "aac_128": 128_000,
        "aac_96": 96_000,
        "opus_96": 96_000,
        "copy": 160_000,
        "mute": 0,
    }.get(audio_mode, 128_000)


def _build_audio_args(opts: CompressionOptions, info: MediaInfo) -> list[str]:
    if not info.has_audio or opts.audio_mode == "mute":
        return ["-an"]
    if opts.audio_mode == "copy":
        return ["-c:a", "copy"]
    if opts.audio_mode == "opus_96":
        base = ["-c:a", "libopus", "-b:a", "96k"]
    elif opts.audio_mode == "aac_96":
        base = ["-c:a", "aac", "-b:a", "96k", "-ac", "2"]
    else:
        base = ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]

    if opts.loudnorm:
        base.extend(["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"])
    return base


async def _find_preferred_audio_rel_index(input_path: Path, preferred_lang: str) -> int | None:
    """Devuelve el índice relativo de pista de audio (0:a:N) que coincide con preferred_lang."""
    target = re.sub(r"[^a-zA-Z0-9_-]", "", preferred_lang or "").lower()
    if not target:
        return None
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-select_streams", "a",
        "-show_entries", "stream=index:stream_tags=language",
        str(input_path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=12)
        if proc.returncode != 0:
            return None
        data = json.loads(out.decode("utf-8", errors="replace"))
        streams = data.get("streams") or []
        for idx, st in enumerate(streams):
            tags = st.get("tags") or {}
            lang = str(tags.get("language") or "").strip().lower()
            if lang == target or (len(target) >= 2 and lang.startswith(target[:2])):
                return idx
    except Exception:
        logger.debug("No se pudo inspeccionar idioma de audio preferido (%s)", target)
    return None


async def _run_ffmpeg_process(
    cmd: list[str],
    total_duration: float,
    cancel_event: asyncio.Event,
    on_progress: ProgressCallback | None = None,
    on_pid: Callable[[int | None], None] | None = None,
    pass_offset: float = 0.0,
    pass_weight: float = 1.0,
) -> None:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    if on_pid:
        on_pid(proc.pid)

    stderr_tail: list[str] = []
    out_time_us = 0
    speed_x = 0.0
    last_cb = 0.0

    async def _read_stdout() -> None:
        nonlocal out_time_us, speed_x, last_cb
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k == "out_time_us":
                with contextlib.suppress(ValueError):
                    out_time_us = max(0, int(v))
            elif k == "speed":
                clean = v.rstrip("x").strip()
                with contextlib.suppress(ValueError):
                    speed_x = float(clean)
            elif k == "progress":
                now = time.monotonic()
                if on_progress and total_duration > 0 and (now - last_cb >= 1.0 or v == "end"):
                    last_cb = now
                    raw_pct = min(100.0, max(0.0, (out_time_us / 1_000_000.0) / total_duration * 100.0))
                    scaled_pct = min(100.0, pass_offset + raw_pct * pass_weight)
                    eta = 0.0
                    if speed_x > 0.05 and raw_pct < 99.5:
                        rem_media = max(0.0, total_duration - (out_time_us / 1_000_000.0))
                        eta = (rem_media / speed_x) / max(0.1, pass_weight)
                    await on_progress(scaled_pct, speed_x, eta, 0)

    async def _read_stderr() -> None:
        assert proc.stderr is not None
        while True:
            raw = await proc.stderr.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                stderr_tail.append(line)
                if len(stderr_tail) > 40:
                    stderr_tail.pop(0)
                record_current_job_ffmpeg_line(line)

    async def _watch_cancel() -> None:
        while proc.returncode is None:
            if cancel_event.is_set():
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=4.0)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                return
            await asyncio.sleep(0.35)

    t_out = asyncio.create_task(_read_stdout())
    t_err = asyncio.create_task(_read_stderr())
    t_can = asyncio.create_task(_watch_cancel())

    try:
        rc = await proc.wait()
    finally:
        if on_pid:
            on_pid(None)
        t_can.cancel()
        await asyncio.gather(t_out, t_err, return_exceptions=True)

    if cancel_event.is_set():
        raise JobCancelledError("Compresión cancelada por el usuario.")
    if rc != 0:
        err_msg = " | ".join(stderr_tail[-5:]) or f"FFmpeg salió con código {rc}"
        raise RuntimeError(f"FFmpeg falló ({rc}): {err_msg[:360]}")


async def compress_video(
    input_path: Path,
    output_path: Path,
    info: MediaInfo,
    opts: CompressionOptions,
    threads: int,
    cancel_event: asyncio.Event,
    on_progress: ProgressCallback | None = None,
    on_pid: Callable[[int | None], None] | None = None,
    segment_start: float | None = None,
    segment_duration: float | None = None,
) -> Path:
    """Comprime el video según CompressionOptions y aplica protección Anti-Engorde."""
    if cancel_event.is_set():
        raise JobCancelledError("Trabajo cancelado antes de iniciar FFmpeg.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    is_slice = segment_start is not None and segment_duration is not None and segment_duration > 0
    if is_slice:
        effective_duration = max(1.0, float(segment_duration or 1.0))
    else:
        effective_duration = float(opts.sample_sec) if opts.sample_sec > 0 else max(1.0, info.duration)

    crop_filter = None
    if opts.auto_crop and info.duration > 5:
        crop_filter = await detect_crop_filter(input_path, info.duration)

    subtitle_src = input_path if (opts.burn_subtitles and info.has_subtitles) else None
    vf_filters = _build_video_filters(opts, info, crop_filter=crop_filter, subtitle_file=subtitle_src)

    codec_choice = opts.codec
    if codec_choice == "av1" and not await is_encoder_available("libsvtav1"):
        logger.warning("libsvtav1 no disponible; cambiando automáticamente a libx265.")
        codec_choice = "x265"

    threads = max(1, min(16, int(threads)))
    audio_args = _build_audio_args(opts, info)
    movflags = ["-movflags", "+faststart"] if opts.container == "mp4" else []

    def _codec_args(pass_num: int = 0, passlog: Path | None = None, video_bitrate_k: int = 0) -> list[str]:
        if codec_choice == "av1":
            svt_preset = {"ultrafast": "10", "veryfast": "8", "fast": "7", "medium": "6", "slow": "4"}.get(opts.preset, "6")
            args = ["-c:v", "libsvtav1", "-preset", svt_preset, "-pix_fmt", "yuv420p10le", "-svtav1-params", f"lp={threads}"]
            if video_bitrate_k > 0:
                args.extend(["-b:v", f"{video_bitrate_k}k"])
            else:
                args.extend(["-crf", str(max(18, min(48, opts.crf + 4)))])
            return args

        if codec_choice == "x264":
            args = ["-c:v", "libx264", "-preset", opts.preset, "-threads", str(threads), "-pix_fmt", "yuv420p"]
            if video_bitrate_k > 0:
                args.extend(["-b:v", f"{video_bitrate_k}k"])
                if pass_num in {1, 2} and passlog is not None:
                    args.extend(["-pass", str(pass_num), "-passlogfile", str(passlog)])
            else:
                args.extend(["-crf", str(max(14, min(38, opts.crf)))])
            return args

        # x265 (por defecto)
        args = ["-c:v", "libx265", "-preset", opts.preset, "-x265-params", f"pools={threads}:log-level=error", "-tag:v", "hvc1"]
        if video_bitrate_k > 0:
            args.extend(["-b:v", f"{video_bitrate_k}k"])
            if pass_num in {1, 2} and passlog is not None:
                args.extend(["-x265-params", f"pools={threads}:log-level=error:pass={pass_num}:stats={passlog}.log"])
        else:
            args.extend(["-crf", str(max(14, min(40, opts.crf)))])
        return args

    common_in = ["ffmpeg", "-y", "-hide_banner", "-nostdin"]
    if is_slice:
        common_in.extend([
            "-ss", f"{max(0.0, float(segment_start or 0.0)):.3f}",
            "-i", str(input_path),
            "-t", f"{float(segment_duration or 1.0):.3f}",
            "-avoid_negative_ts", "make_zero",
        ])
    elif opts.sample_sec > 0:
        seek_start = max(0.0, min(info.duration * 0.25, 90.0)) if info.duration > opts.sample_sec + 10 else 0.0
        common_in.extend(["-ss", f"{seek_start:.2f}", "-i", str(input_path), "-t", str(opts.sample_sec)])
    else:
        common_in.extend(["-i", str(input_path)])

    audio_rel_idx = (
        await _find_preferred_audio_rel_index(input_path, opts.preferred_audio_lang)
        if opts.preferred_audio_lang and info.has_audio and opts.audio_mode != "mute"
        else None
    )
    audio_map_spec = f"0:a:{audio_rel_idx}?" if audio_rel_idx is not None else "0:a:0?"

    vf_args = ["-vf", ",".join(vf_filters)] if vf_filters else []

    if opts.target_mb > 0 and opts.sample_sec == 0:
        target_bits = int(opts.target_mb * 0.96 * 1024 * 1024 * 8)
        total_kbps = max(250, int(target_bits / max(1.0, effective_duration) / 1000))
        audio_kbps = _audio_bitrate_bps(opts.audio_mode) // 1000 if info.has_audio else 0
        video_kbps = max(140, total_kbps - audio_kbps)
        passlog = output_path.parent / f"pass2_{output_path.stem}"

        cmd_p1 = [
            *common_in,
            "-map", "0:v:0",
            *vf_args,
            *_codec_args(pass_num=1, passlog=passlog, video_bitrate_k=video_kbps),
            "-an",
            "-progress", "pipe:1",
            "-f", "null",
            os.devnull,
        ]
        try:
            await _run_ffmpeg_process(
                cmd_p1,
                total_duration=effective_duration,
                cancel_event=cancel_event,
                on_progress=on_progress,
                on_pid=on_pid,
                pass_offset=0.0,
                pass_weight=0.45,
            )

            map_args = ["-map", "0:v:0", "-map", audio_map_spec]
            if not opts.burn_subtitles and opts.container == "mkv" and info.has_subtitles:
                map_args.extend(["-map", "0:s?", "-c:s", "copy"])

            cmd_p2 = [
                *common_in,
                *map_args,
                *vf_args,
                *_codec_args(pass_num=2, passlog=passlog, video_bitrate_k=video_kbps),
                *audio_args,
                *movflags,
                "-progress", "pipe:1",
                str(output_path),
            ]
            await _run_ffmpeg_process(
                cmd_p2,
                total_duration=effective_duration,
                cancel_event=cancel_event,
                on_progress=on_progress,
                on_pid=on_pid,
                pass_offset=45.0,
                pass_weight=0.55,
            )
        finally:
            for log_f in output_path.parent.glob(f"{passlog.name}*"):
                with contextlib.suppress(OSError):
                    log_f.unlink(missing_ok=True)
    else:
        map_args = ["-map", "0:v:0", "-map", audio_map_spec]
        if not opts.burn_subtitles and opts.container == "mkv" and info.has_subtitles:
            map_args.extend(["-map", "0:s?", "-c:s", "copy"])

        cmd = [
            *common_in,
            *map_args,
            *vf_args,
            *_codec_args(),
            *audio_args,
            *movflags,
            "-progress", "pipe:1",
            str(output_path),
        ]
        await _run_ffmpeg_process(
            cmd,
            total_duration=effective_duration,
            cancel_event=cancel_event,
            on_progress=on_progress,
            on_pid=on_pid,
        )

    if not output_path.is_file() or output_path.stat().st_size <= 0:
        raise RuntimeError("FFmpeg terminó sin generar archivo de salida válido.")

    out_bytes = output_path.stat().st_size
    in_bytes = info.file_size
    if opts.anti_bloat and opts.sample_sec == 0 and not is_slice and opts.target_mb == 0 and in_bytes > 0 and out_bytes >= in_bytes:
        raise CompressionBloatedError(output_bytes=out_bytes, input_bytes=in_bytes)

    return output_path
