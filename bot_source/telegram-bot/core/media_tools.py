"""Herramientas multimedia rápidas: capturas 3x3, remux copy, audio, split y hashing."""

from __future__ import annotations

import asyncio
import hashlib
import math
from pathlib import Path


async def generate_screenshot_grid(
    video_path: Path,
    output_image: Path,
    duration_sec: float,
    cols: int = 3,
    rows: int = 3,
) -> Path:
    """Genera una cuadrícula 3x3 con marcas de tiempo sobre el video."""
    output_image.parent.mkdir(parents=True, exist_ok=True)
    total = max(1, cols * rows)
    dur = max(10.0, duration_sec)
    step = dur / (total + 1)
    temp_frames: list[Path] = []

    try:
        for i in range(1, total + 1):
            ts = step * i
            frame_path = output_image.parent / f"_ss_frame_{i}.jpg"
            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-ss",
                f"{ts:.2f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:-2",
                "-q:v",
                "3",
                str(frame_path),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            await proc.wait()
            if frame_path.is_file():
                temp_frames.append(frame_path)

        if not temp_frames:
            raise RuntimeError("No se pudieron extraer capturas del video.")

        pattern = str(output_image.parent / "_ss_frame_%d.jpg")
        tile_cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-i",
            pattern,
            "-filter_complex",
            f"tile={cols}x{rows}:padding=6:color=black",
            "-q:v",
            "2",
            str(output_image),
        ]
        proc = await asyncio.create_subprocess_exec(
            *tile_cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        _, err = await proc.communicate()
        if proc.returncode != 0 or not output_image.is_file():
            raise RuntimeError(f"Error creando mosaico 3×3: {err.decode('utf-8', errors='replace')[:200]}")
        return output_image
    finally:
        for fp in temp_frames:
            fp.unlink(missing_ok=True)


async def generate_hd_frames(
    video_path: Path,
    out_dir: Path,
    duration_sec: float,
    count: int = 4,
) -> list[Path]:
    """Extrae 4 capturas individuales en HD repartidas por el video."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dur = max(8.0, duration_sec)
    step = dur / (count + 1)
    results: list[Path] = []
    for i in range(1, count + 1):
        ts = step * i
        out_p = out_dir / f"hd_frame_{i}.jpg"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-ss", f"{ts:.2f}", "-i", str(video_path),
            "-frames:v", "1", "-q:v", "2", str(out_p),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()
        if out_p.is_file():
            results.append(out_p)
    return results


async def generate_thumbnail_frame(video_path: Path, thumb_path: Path, duration_sec: float) -> Path | None:
    seek_at = max(1.0, min(duration_sec * 0.25, 30.0)) if duration_sec > 4 else 0.0
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-ss", f"{seek_at:.2f}", "-i", str(video_path),
        "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "4", str(thumb_path),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await proc.wait()
    return thumb_path if thumb_path.is_file() else None


async def remux_container(input_path: Path, output_path: Path) -> Path:
    """Remux instantáneo sin recodificar (-c copy)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-i", str(input_path),
        "-map", "0:v:0?", "-map", "0:a?", "-c", "copy",
    ]
    if output_path.suffix.lower() == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    else:
        cmd.extend(["-map", "0:s?", "-c:s", "copy"])
    cmd.append(str(output_path))
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    if proc.returncode != 0 or not output_path.is_file():
        raise RuntimeError(f"Remux falló: {err.decode('utf-8', errors='replace')[:240]}")
    return output_path


async def extract_audio_track(input_path: Path, output_path: Path, codec: str = "opus") -> Path:
    """Extrae únicamente la pista de audio en Opus o MP3."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if codec == "mp3":
        a_args = ["-c:a", "libmp3lame", "-b:a", "192k"]
    else:
        a_args = ["-c:a", "libopus", "-b:a", "128k"]
    cmd = ["ffmpeg", "-y", "-hide_banner", "-i", str(input_path), "-vn", *a_args, str(output_path)]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    if proc.returncode != 0 or not output_path.is_file():
        raise RuntimeError(f"Extracción de audio falló: {err.decode('utf-8', errors='replace')[:240]}")
    return output_path


async def split_video_parts(
    input_path: Path,
    out_dir: Path,
    duration_sec: float,
    max_part_bytes: int = 1900 * 1024 * 1024,
) -> list[Path]:
    """Divide un video largo en segmentos sin recodificar (-c copy) por debajo del límite de Telegram."""
    out_dir.mkdir(parents=True, exist_ok=True)
    size = input_path.stat().st_size
    if size <= max_part_bytes or duration_sec <= 5:
        return [input_path]

    num_parts = max(2, math.ceil(size / max_part_bytes))
    seg_time = max(10, int(duration_sec / num_parts))
    ext = input_path.suffix or ".mp4"
    pattern = out_dir / f"{input_path.stem}.part%03d{ext}"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-i", str(input_path),
        "-c", "copy", "-map", "0", "-f", "segment",
        "-segment_time", str(seg_time), "-reset_timestamps", "1",
        str(pattern),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"Split FFmpeg falló: {err.decode('utf-8', errors='replace')[:240]}")
    parts = sorted(out_dir.glob(f"{input_path.stem}.part*{ext}"))
    return parts or [input_path]


def copy_file_slice(src_path: Path, dst_path: Path, offset: int, length: int) -> int:
    """Copia un segmento exacto de bytes desde src_path a dst_path."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    copied = 0
    buf_size = 1024 * 1024
    with src_path.open("rb") as src, dst_path.open("wb") as dst:
        src.seek(offset)
        remaining = length
        while remaining > 0:
            chunk = src.read(min(buf_size, remaining))
            if not chunk:
                break
            dst.write(chunk)
            copied += len(chunk)
            remaining -= len(chunk)
    return copied


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()
