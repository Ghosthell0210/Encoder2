"""Descargas URL (HTTP Range, curl-cffi, yt-dlp, DVR) y subidas >2GB (GoFile, Buzzheavier, HTTP)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import aiohttp
from aiohttp import web

from config import BotConfig
from core.ffmpeg_bootstrap import ensure_ytdlp, has_curl_cffi
from core.ffmpeg_engine import JobCancelledError
from core.host_extractors import identify_file_host, resolve_host_link

logger = logging.getLogger("hydrocompress.uploader")

DownloadProgressCb = Callable[[int, int, float], Awaitable[None]]

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(slots=True)
class UrlQualityOption:
    format_id: str
    height: int
    label: str
    estimated_bytes: int = 0
    is_audio_only: bool = False


@dataclass(slots=True)
class UrlProbeResult:
    url: str
    title: str
    duration: float = 0.0
    is_live: bool = False
    is_direct_file: bool = False
    direct_size: int = 0
    filename: str = ""
    extractor_key: str = ""
    media_id: str = ""
    qualities: list[UrlQualityOption] = field(default_factory=list)


def _estimate_stream_bytes(fmt: dict[str, Any], duration_sec: float, height: int) -> int:
    """Estima tamaño seguro en bytes sin permitir picos HLS irreales (ej. 720p > 1080p)."""
    exact = int(fmt.get("filesize") or 0)
    if exact > 0:
        return exact
    approx = int(fmt.get("filesize_approx") or 0)
    dur = max(0.0, float(duration_sec or 0.0))

    # Tope de bitrate razonable según resolución para evitar manifiestos HLS con tbr inflado
    max_sane_kbps_by_h = {
        2160: 28_000.0,
        1440: 16_000.0,
        1080: 9_500.0,
        720: 5_500.0,
        480: 2_800.0,
        360: 1_500.0,
    }
    sane_cap_kbps = 9_500.0
    for h_thr, cap in sorted(max_sane_kbps_by_h.items()):
        if height <= h_thr:
            sane_cap_kbps = cap
            break
    if height > 2160:
        sane_cap_kbps = 35_000.0

    tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0.0)
    if dur > 0 and tbr > 0:
        capped_tbr = min(tbr, sane_cap_kbps)
        est = int((capped_tbr * 1000.0 / 8.0) * dur)
        if approx > 0:
            return min(approx, est * 2) if approx > est * 3 else approx
        return est
    if approx > 0 and dur > 0:
        max_sane_bytes = int((sane_cap_kbps * 1000.0 / 8.0) * dur)
        return min(approx, max_sane_bytes)
    return approx


async def _head_direct_url(url: str, headers: dict[str, str] | None = None) -> tuple[bool, int, str]:
    hdrs = {"User-Agent": _UA, **(headers or {})}
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
            async with sess.head(url, allow_redirects=True) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                clen = int(resp.headers.get("Content-Length") or 0)
                disp = resp.headers.get("Content-Disposition") or ""
                fname = ""
                m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\n]+)', disp, re.IGNORECASE)
                if m:
                    fname = unquote(m.group(1).strip())
                if not fname:
                    fname = unquote(urlparse(str(resp.url)).path.rsplit("/", 1)[-1])
                is_media = (
                    ctype.startswith(("video/", "audio/", "application/octet-stream"))
                    or any(fname.lower().endswith(ext) for ext in (".mp4", ".mkv", ".webm", ".avi", ".mov", ".zip", ".rar", ".7z"))
                )
                return is_media and resp.status < 400, clen, fname
    except Exception:
        return False, 0, ""


def _split_ytdlp_cmd(ytdlp_cmd: str) -> list[str]:
    return shlex.split(ytdlp_cmd)


async def probe_url_info(url: str, bin_dir: Path) -> UrlProbeResult:
    """Inspecciona un enlace (host directo, archivo HTTP o extractor yt-dlp)."""
    host = identify_file_host(url)
    if host:
        try:
            ext_res = await resolve_host_link(url)
            if ext_res:
                return UrlProbeResult(
                    url=ext_res.direct_url,
                    title=ext_res.filename or host,
                    is_direct_file=True,
                    direct_size=ext_res.size_bytes,
                    filename=ext_res.filename,
                    extractor_key=host,
                )
        except Exception as exc:
            logger.debug("Extractor %s falló, probando yt-dlp/HEAD (%s)", host, exc)

    is_direct, size_b, fname = await _head_direct_url(url)
    if is_direct:
        return UrlProbeResult(
            url=url,
            title=fname or "archivo_directo.mp4",
            is_direct_file=True,
            direct_size=size_b,
            filename=fname or "archivo_directo.mp4",
            extractor_key="http",
        )

    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    if not ytdlp:
        return UrlProbeResult(url=url, title="video_url.mp4")

    cmd = [
        *_split_ytdlp_cmd(ytdlp),
        "--dump-single-json",
        "--no-playlist",
        "--no-warnings",
        "--socket-timeout",
        "20",
        url,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=45)
    if proc.returncode != 0:
        err_txt = err.decode("utf-8", errors="replace").strip()
        if err_txt:
            logger.warning("yt-dlp probe avisos: %s", err_txt[:220])
        return UrlProbeResult(url=url, title="video_url.mp4")

    try:
        data = json.loads(out.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return UrlProbeResult(url=url, title="video_url.mp4")

    title = str(data.get("title") or "video_url").strip()
    duration = float(data.get("duration") or 0.0)
    is_live = bool(data.get("is_live"))
    extractor_key = str(data.get("extractor_key") or "").lower()
    media_id = str(data.get("id") or "")

    by_height: dict[int, UrlQualityOption] = {}
    for fmt in data.get("formats") or []:
        if fmt.get("vcodec") in (None, "none"):
            continue
        h = int(fmt.get("height") or 0)
        if h <= 0:
            continue
        est = _estimate_stream_bytes(fmt, duration, h)
        prev = by_height.get(h)
        if prev is None or (est > 0 and (prev.estimated_bytes == 0 or est < prev.estimated_bytes)):
            by_height[h] = UrlQualityOption(
                format_id=f"bv*[height<={h}]+ba/b[height<={h}]/best",
                height=h,
                label=f"{h}p",
                estimated_bytes=est,
            )

    qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)
    # Garantiza monotonicidad visual en estimaciones aproximadas (720p no > 1080p)
    for i in range(1, len(qualities)):
        if qualities[i - 1].estimated_bytes > 0 and qualities[i].estimated_bytes > qualities[i - 1].estimated_bytes:
            qualities[i].estimated_bytes = int(qualities[i - 1].estimated_bytes * 0.72)

    return UrlProbeResult(
        url=url,
        title=title,
        duration=duration,
        is_live=is_live,
        extractor_key=extractor_key,
        media_id=media_id,
        qualities=qualities[:6],
    )


async def probe_channel_live_status(channel_url: str, bin_dir: Path | None = None) -> dict[str, Any]:
    """Comprueba si un canal (Twitch/YouTube/Kick) está emitiendo en directo."""
    base_dir = Path(__file__).resolve().parent.parent
    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir or (base_dir / "bin"))
    if not ytdlp:
        return {"is_live": False}

    target = channel_url.strip()
    if "youtube.com/" in target.lower() and not target.rstrip("/").endswith("/live"):
        target = target.rstrip("/") + "/live"

    cmd = [
        *_split_ytdlp_cmd(ytdlp),
        "--dump-single-json",
        "--no-warnings",
        "--socket-timeout",
        "18",
        target,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=35)
        if proc.returncode != 0:
            return {"is_live": False}
        data = json.loads(out.decode("utf-8", errors="replace"))
        return {
            "is_live": bool(data.get("is_live")),
            "live_id": str(data.get("id") or ""),
            "live_url": str(data.get("webpage_url") or target),
            "title": str(data.get("title") or "Directo en vivo"),
            "channel_name": str(data.get("channel") or data.get("uploader") or ""),
            "extractor_key": str(data.get("extractor_key") or ""),
        }
    except Exception:
        return {"is_live": False}


async def download_from_url(
    url: str,
    dest_dir: Path,
    bin_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None = None,
    filename_hint: str = "",
    headers: dict[str, str] | None = None,
    on_progress: DownloadProgressCb | None = None,
) -> Path:
    """Descarga archivo directo por HTTP streaming o medio vía yt-dlp."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    host = identify_file_host(url)
    extra_headers = {"User-Agent": _UA, **(headers or {})}

    if host:
        ext_res = await resolve_host_link(url)
        if ext_res:
            url = ext_res.direct_url
            filename_hint = ext_res.filename or filename_hint
            extra_headers.update(ext_res.headers)

    is_direct, expected_size, head_name = await _head_direct_url(url, extra_headers)
    if is_direct:
        safe_name = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in (filename_hint or head_name or "download.mp4")).strip(" .")
        out_path = dest_dir / (safe_name or "download.mp4")
        timeout = aiohttp.ClientTimeout(total=None, sock_read=120)
        done = 0
        t0 = time.monotonic()
        last_cb = 0.0
        async with aiohttp.ClientSession(timeout=timeout, headers=extra_headers) as sess:
            async with sess.get(url, allow_redirects=True) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"Error HTTP {resp.status} al descargar enlace.")
                total = int(resp.headers.get("Content-Length") or expected_size or 0)
                with out_path.open("wb") as fp:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        if cancel_event.is_set():
                            raise JobCancelledError("Descarga cancelada por el usuario.")
                        fp.write(chunk)
                        done += len(chunk)
                        now = time.monotonic()
                        if on_progress and (now - last_cb >= 1.5 or (total > 0 and done >= total)):
                            last_cb = now
                            speed = done / max(0.2, now - t0)
                            await on_progress(done, total, speed)
        return out_path

    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    if not ytdlp:
        raise RuntimeError("yt-dlp no disponible para descargar esta URL.")

    fmt_arg = (
        f"bv*[height<={max_height}]+ba/b[height<={max_height}]/best"
        if max_height
        else "bv*+ba/best"
    )
    out_tpl = str(dest_dir / "%(title).80s.%(ext)s")
    cmd = [
        *_split_ytdlp_cmd(ytdlp),
        "-f", fmt_arg,
        "--merge-output-format", "mp4",
        "--newline",
        "--no-playlist",
        "-o", out_tpl,
    ]
    for hk, hv in extra_headers.items():
        cmd.extend(["--add-header", f"{hk}:{hv}"])
    cmd.append(url)

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    last_cb = 0.0
    assert proc.stdout is not None
    while True:
        if cancel_event.is_set():
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            await proc.wait()
            raise JobCancelledError("Descarga cancelada por el usuario.")
        raw = await proc.stdout.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").strip()
        m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%\s+of\s+~?\s*([\d.]+)([KMG]i?B)", line, re.IGNORECASE)
        if m and on_progress:
            now = time.monotonic()
            if now - last_cb >= 1.5:
                last_cb = now
                pct = float(m.group(1))
                val = float(m.group(2))
                unit = m.group(3).upper()
                mult = {"KIB": 1024, "KB": 1000, "MIB": 1024**2, "MB": 1000**2, "GIB": 1024**3, "GB": 1000**3}.get(unit, 1024**2)
                tot = int(val * mult)
                await on_progress(int(tot * pct / 100.0), tot, 0.0)

    rc = await proc.wait()
    if rc != 0:
        raise RuntimeError(f"yt-dlp falló con código {rc}.")
    files = sorted((p for p in dest_dir.iterdir() if p.is_file()), key=lambda p: p.stat().st_size, reverse=True)
    if not files:
        raise RuntimeError("yt-dlp no dejó ningún archivo descargado.")
    return files[0]


async def record_livestream(
    url: str,
    dest_dir: Path,
    bin_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None = None,
    stop_event: asyncio.Event | None = None,
    on_progress: DownloadProgressCb | None = None,
) -> Path:
    """Graba una transmisión en directo (DVR) con yt-dlp/ffmpeg hasta finalizar o detenerse."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    if not ytdlp:
        raise RuntimeError("yt-dlp no disponible para grabación DVR.")

    out_path = dest_dir / f"live_{secrets.token_hex(3)}.mp4"
    fmt_arg = (
        f"bv*[height<={max_height}]+ba/b[height<={max_height}]/best"
        if max_height
        else "best"
    )
    cmd = [
        *_split_ytdlp_cmd(ytdlp),
        "-f", fmt_arg,
        "--hls-use-mpegts",
        "--no-part",
        "-o", str(out_path),
        url,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    t0 = time.monotonic()
    while proc.returncode is None:
        if cancel_event.is_set():
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            await proc.wait()
            raise JobCancelledError("Grabación DVR cancelada.")
        if stop_event is not None and stop_event.is_set():
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=15)
            break
        if on_progress and out_path.is_file():
            sz = out_path.stat().st_size
            elapsed = max(1.0, time.monotonic() - t0)
            await on_progress(sz, 0, sz / elapsed)
        await asyncio.sleep(2.0)

    if not out_path.is_file() or out_path.stat().st_size <= 0:
        raise RuntimeError("La grabación DVR terminó sin datos válidos.")
    return out_path


async def upload_to_gofile(file_path: Path, token: str = "") -> str:
    timeout = aiohttp.ClientTimeout(total=3600)
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async with sess.get("https://api.gofile.io/servers") as s_resp:
            s_data = await s_resp.json(content_type=None)
            servers = (s_data.get("data") or {}).get("servers") or []
            server_name = servers[0]["name"] if servers else "store1"

        upload_url = f"https://{server_name}.gofile.io/contents/uploadfile"
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        with file_path.open("rb") as fp:
            form = aiohttp.FormData()
            form.add_field("file", fp, filename=file_path.name)
            async with sess.post(upload_url, data=form, headers=headers) as u_resp:
                u_data = await u_resp.json(content_type=None)
                link = ((u_data.get("data") or {}).get("downloadPage") or "")
                if not link:
                    raise RuntimeError(f"GoFile no devolvió enlace: {u_data}")
                return str(link)


async def upload_to_buzzheavier(file_path: Path) -> str:
    timeout = aiohttp.ClientTimeout(total=3600)
    url = f"https://w.buzzheavier.com/{file_path.name}"
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        with file_path.open("rb") as fp:
            async with sess.put(url, data=fp) as resp:
                data = await resp.json(content_type=None)
                file_id = (data.get("data") or {}).get("id") or data.get("id")
                if not file_id:
                    raise RuntimeError(f"Buzzheavier falló: {data}")
                return f"https://buzzheavier.com/{file_id}"


class DirectLinkStore:
    """Servidor HTTP temporal para descargas >2 GB desde el puerto local del contenedor."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.enabled = config.large_file_uploader == "direct_http" and bool(config.public_download_base_url)
        self._items: dict[str, tuple[Path, float]] = {}
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    def is_healthy(self) -> bool:
        return (not self.enabled) or (self._runner is not None and self._site is not None)

    async def start(self) -> None:
        if not self.enabled:
            return
        app = web.Application()
        app.router.add_get("/dl/{token}/{filename}", self._handle_download)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(
            self._runner,
            host=self.config.direct_link_host,
            port=self.config.direct_link_port,
        )
        await self._site.start()
        logger.info(
            "Servidor DirectLinkStore activo en %s:%s",
            self.config.direct_link_host,
            self.config.direct_link_port,
        )

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def heal(self) -> str | None:
        if not self.enabled:
            return None
        await self.stop()
        await self.start()
        return "Servidor HTTP DirectLinkStore reiniciado"

    def register_file(self, src_path: Path) -> str:
        token = secrets.token_urlsafe(10)
        dest = self.config.links_dir / f"{token}_{src_path.name}"
        src_path.replace(dest)
        exp = time.time() + self.config.direct_link_ttl_hours * 3600
        self._items[token] = (dest, exp)
        base = self.config.public_download_base_url.rstrip("/")
        return f"{base}/dl/{token}/{src_path.name}"

    def cleanup_expired(self) -> int:
        now = time.time()
        removed = 0
        for tok, (path, exp) in list(self._items.items()):
            if now >= exp or not path.exists():
                self._items.pop(tok, None)
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    async def _handle_download(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info.get("token", "")
        entry = self._items.get(token)
        if not entry:
            return web.Response(status=404, text="Enlace expirado o inexistente.")
        path, exp = entry
        if time.time() >= exp or not path.is_file():
            self._items.pop(token, None)
            path.unlink(missing_ok=True)
            return web.Response(status=410, text="Enlace expirado.")
        return web.FileResponse(path)
