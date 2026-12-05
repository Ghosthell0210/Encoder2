"""Descargas URL (HTTP Range, curl-cffi, yt-dlp, DVR) y subidas >2GB (GoFile, Buzzheavier, HTTP)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re
import secrets
import shlex
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import aiohttp
from aiohttp import web

from config import BotConfig
try:
    from core.compucalitv import (
        fetch_compucalitv_post,
        is_compucalitv_url,
        rank_compucalitv_sources,
    )
except ImportError:
    fetch_compucalitv_post = None  # type: ignore
    def is_compucalitv_url(url: str) -> bool:  # type: ignore
        return False
    def rank_compucalitv_sources(*args: Any, **kwargs: Any) -> tuple[list[str], list[str], list[str]]:  # type: ignore
        return [], [], []

try:
    from core.animeyt import (
        fetch_animeyt_post,
        is_animeyt_url,
        rank_animeyt_sources,
    )
except ImportError:
    fetch_animeyt_post = None  # type: ignore
    def is_animeyt_url(url: str) -> bool:  # type: ignore
        return False
    def rank_animeyt_sources(*args: Any, **kwargs: Any) -> tuple[list[str], list[str], list[str]]:  # type: ignore
        return [], [], []
from core import net_guard
from core.error_classify import HostLinkError, classify_download_error
from core.ffmpeg_bootstrap import (
    build_disk_safe_env,
    ensure_curl_cffi,
    ensure_ytdlp,
    find_playwright_chromium_executable,
    has_curl_cffi,
)
from core.ffmpeg_engine import JobCancelledError
from core.host_extractors import (
    HostFolder,
    expand_host_folder,
    identify_file_host,
    invalidate_gofile_cache,
    resolve_host_link,
    sort_urls_by_host_health,
)
from core.mega_dl import (
    MegaClient,
    download_mega_url,
    is_mega_url,
    parse_mega_url,
    probe_mega,
)
from core.torrent_downloader import download_torrent_or_magnet
from core.web_sniffer import (
    _validate_external_url,
    extract_media_resolution_hint,
    is_playwright_available,
    parse_hls_master_text,
    sniff_web_media,
    write_netscape_cookies,
)
from sites.base import SiteHandler, SiteOption
from sites.registry import get_site_handler

logger = logging.getLogger("hydrocompress.uploader")

DownloadProgressCb = Callable[[int, int, float], Awaitable[None]]

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


_NON_VIDEO_EXTS = frozenset({
    ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst",
    ".iso", ".img", ".bin", ".apk", ".xapk", ".exe", ".msi", ".deb", ".rpm",
    ".dmg", ".pkg", ".pdf", ".epub", ".doc", ".docx", ".xls", ".xlsx",
    ".ppt", ".pptx", ".txt", ".csv", ".json", ".xml", ".rom", ".sha256", ".md5",
})

_VIDEO_OR_AUDIO_EXTS = frozenset({
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".ts", ".m4v",
    ".m3u8", ".mpd", ".mp3", ".opus", ".ogg", ".flac", ".wav", ".aac", ".m4a",
})

_HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})

# Nombre provisional que usa /leech cuando aún no se conoce el archivo real: nunca debe
# imponerse sobre el nombre que informa el servidor (Content-Disposition / URL).
LEECH_PLACEHOLDER_NAME = "descarga_leech.mp4"


class HtmlInsteadOfFileError(RuntimeError):
    """Se lanza cuando un enlace de descarga directa devuelve una página HTML en vez del archivo."""


def is_non_video_file(filename: str = "", url: str = "", content_type: str = "") -> bool:
    """Indica si el recurso corresponde a un archivo comprimido o documento (no video/audio)."""
    for candidate in (filename, unquote(urlparse(url).path.rsplit("/", 1)[-1]) if url else ""):
        clean = (candidate or "").strip().lower()
        if not clean:
            continue
        suffix = Path(clean.split("?", 1)[0]).suffix.lower()
        if suffix in _VIDEO_OR_AUDIO_EXTS:
            return False
        if suffix in _NON_VIDEO_EXTS:
            return True
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype.startswith(("video/", "audio/")):
        return False
    if ctype in {
        "application/zip",
        "application/x-zip-compressed",
        "application/x-rar-compressed",
        "application/vnd.rar",
        "application/x-7z-compressed",
        "application/x-tar",
        "application/gzip",
        "application/x-gzip",
        "application/x-bzip2",
        "application/x-xz",
        "application/x-iso9660-image",
        "application/vnd.android.package-archive",
        "application/pdf",
        "application/epub+zip",
        "text/plain",
    }:
        return True
    return False


def _looks_like_html_bytes(chunk: bytes) -> bool:
    head = chunk.lstrip()[:96].lower()
    if not head:
        return False
    return head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml", b'{"status":"error'))


def _html_error_message(url: str) -> str:
    if "gofile.io" in (url or "").lower():
        return (
            "GoFile devolvió una página HTML en lugar del archivo real "
            "(el enlace directo /download/web/ caducó o requiere la sesión original; usa el enlace gofile.io/d/...)."
        )
    return "El servidor devolvió una página HTML en lugar del archivo binario."


@dataclass(slots=True)
class UrlQualityOption:
    format_id: str
    height: int
    label: str
    estimated_bytes: int = 0
    is_audio_only: bool = False


@dataclass(slots=True)
class AudioTrackOption:
    lang_code: str
    label: str
    format_selector: str = ""


@dataclass(slots=True)
class UrlProbeResult:
    url: str
    title: str
    duration: float = 0.0
    is_live: bool = False
    is_direct_file: bool = False
    is_non_video: bool = False
    direct_size: int = 0
    filename: str = ""
    extractor_key: str = ""
    media_id: str = ""
    qualities: list[UrlQualityOption] = field(default_factory=list)
    audio_tracks: list[AudioTrackOption] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    cookies: list[dict[str, Any]] = field(default_factory=list)
    rescued_by_playwright: bool = False
    # Carpeta remota (GoFile /d/..., Mega /folder/...) con varios archivos: se encolan por separado.
    folder: HostFolder | None = None
    poster_url: str = ""
    overview: str = ""
    year: str = ""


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


_DIRECT_FILE_CONTENT_TYPES = frozenset({
    "application/zip",
    "application/x-zip-compressed",
    "application/x-rar-compressed",
    "application/x-rar",
    "application/vnd.rar",
    "application/x-7z-compressed",
    "application/x-tar",
    "application/gzip",
    "application/x-gzip",
    "application/x-bzip2",
    "application/x-xz",
    "application/zstd",
    "application/x-iso9660-image",
    "application/vnd.android.package-archive",
    "application/pdf",
    "application/epub+zip",
    "application/x-msdownload",
    "application/x-msi",
    "application/x-bittorrent",
    "application/force-download",
    "application/download",
    "application/x-download",
    "binary/octet-stream",
})

# Algunos servidores/CDN rechazan HEAD (o lo tratan distinto a GET): se reintenta con un GET de 1 byte.
_HEAD_UNSUPPORTED_STATUSES = frozenset({400, 403, 405, 501})


def _safe_int(value: Any) -> int:
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _classify_direct_response(status: int, headers: Any, cur_url: str) -> tuple[bool, int, str]:
    """(es_archivo_directo, tamaño_total, nombre) a partir de las cabeceras de HEAD o GET parcial."""
    ctype = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    clen = _safe_int(headers.get("Content-Length"))
    m_range = re.search(r"/(\d+)\s*$", str(headers.get("Content-Range") or ""))
    if m_range:
        clen = int(m_range.group(1))
    disp = headers.get("Content-Disposition") or ""
    fname = ""
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\n]+)', disp, re.IGNORECASE)
    if m:
        fname = unquote(m.group(1).strip())
    if not fname:
        fname = unquote(urlparse(cur_url).path.rsplit("/", 1)[-1])
    if ctype in _HTML_CONTENT_TYPES:
        return False, 0, fname
    is_media = (
        ctype.startswith(("video/", "audio/", "application/octet-stream"))
        or ctype in _DIRECT_FILE_CONTENT_TYPES
        or any(fname.lower().endswith(ext) for ext in (*_VIDEO_OR_AUDIO_EXTS, *_NON_VIDEO_EXTS))
    )
    return is_media and status < 400, clen, fname


async def _head_direct_url(url: str, headers: dict[str, str] | None = None) -> tuple[bool, int, str]:
    url = _validate_external_url(url)
    hdrs = {"User-Agent": _UA, **(headers or {})}
    timeout = aiohttp.ClientTimeout(total=15)
    active_proxy = net_guard.get_active_proxy(url)
    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    redirect_codes = {301, 302, 303, 307, 308}
    saw_non_media_200 = False
    last_err_res: tuple[bool, int, str] | None = None
    try:
        cur_url = url
        async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
            for _hop in range(8):
                cur_url = _validate_external_url(cur_url)
                req_kw: dict[str, Any] = {"allow_redirects": False}
                if aiohttp_proxy:
                    req_kw["proxy"] = aiohttp_proxy
                next_url = ""
                head_unsupported = False
                async with sess.head(cur_url, **req_kw) as resp:
                    if resp.status in redirect_codes:
                        loc = resp.headers.get("Location")
                        if not loc:
                            break
                        next_url = urljoin(cur_url, loc)
                    elif resp.status in _HEAD_UNSUPPORTED_STATUSES:
                        head_unsupported = True
                    elif resp.status < 400:
                        res = _classify_direct_response(resp.status, resp.headers, cur_url)
                        if not res[0]:
                            saw_non_media_200 = True
                        return res
                    else:
                        last_err_res = _classify_direct_response(resp.status, resp.headers, cur_url)
                        break
                if next_url:
                    cur_url = _validate_external_url(next_url)
                    continue
                if head_unsupported:
                    get_kw = {**req_kw, "headers": {"Range": "bytes=0-0"}}
                    async with sess.get(cur_url, **get_kw) as resp:
                        if resp.status in redirect_codes:
                            loc = resp.headers.get("Location")
                            if not loc:
                                break
                            next_url = urljoin(cur_url, loc)
                        elif resp.status < 400:
                            res = _classify_direct_response(resp.status, resp.headers, cur_url)
                            if not res[0]:
                                saw_non_media_200 = True
                            return res
                        else:
                            last_err_res = _classify_direct_response(resp.status, resp.headers, cur_url)
                            break
                    if next_url:
                        cur_url = _validate_external_url(next_url)
                        continue
                break
    except ValueError:
        raise
    except Exception:
        pass

    if not saw_non_media_200 and has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            cur_url = url
            async with AsyncSession(impersonate="chrome", timeout=12) as sess:
                for _hop in range(8):
                    cur_url = _validate_external_url(cur_url)
                    req_kw_c: dict[str, Any] = {"headers": hdrs, "allow_redirects": False}
                    if active_proxy:
                        req_kw_c["proxy"] = active_proxy
                    next_url = ""
                    head_unsupported = False
                    resp_c = await sess.head(cur_url, **req_kw_c)
                    if resp_c.status_code in redirect_codes:
                        loc = resp_c.headers.get("Location") or resp_c.headers.get("location")
                        if not loc:
                            break
                        next_url = urljoin(cur_url, str(loc))
                    elif resp_c.status_code in _HEAD_UNSUPPORTED_STATUSES:
                        head_unsupported = True
                    else:
                        return _classify_direct_response(resp_c.status_code, resp_c.headers, cur_url)
                    if next_url:
                        cur_url = _validate_external_url(next_url)
                        continue
                    if head_unsupported:
                        get_kw_c = {**req_kw_c, "headers": {**hdrs, "Range": "bytes=0-0"}}
                        resp_g = await sess.get(cur_url, **get_kw_c)
                        if resp_g.status_code in redirect_codes:
                            loc = resp_g.headers.get("Location") or resp_g.headers.get("location")
                            if not loc:
                                break
                            next_url = urljoin(cur_url, str(loc))
                        else:
                            return _classify_direct_response(resp_g.status_code, resp_g.headers, cur_url)
                        if next_url:
                            cur_url = _validate_external_url(next_url)
                            continue
                    break
        except ValueError:
            raise
        except Exception:
            return last_err_res or (False, 0, "")
    return last_err_res or (False, 0, "")


def _split_ytdlp_cmd(ytdlp_cmd: str) -> list[str]:
    return shlex.split(ytdlp_cmd)


async def _fetch_text_resilient(url: str, headers: dict[str, str] | None = None) -> str:
    url = _validate_external_url(url)
    hdrs = {"User-Agent": _UA, **(headers or {})}
    active_proxy = net_guard.get_active_proxy(url)
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            cur_url = url
            async with AsyncSession(impersonate="chrome", timeout=20) as sess:
                for _hop in range(8):
                    cur_url = _validate_external_url(cur_url)
                    req_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": False}
                    if active_proxy:
                        req_kw["proxy"] = active_proxy
                    resp = await sess.get(cur_url, **req_kw)
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        loc = resp.headers.get("location") or resp.headers.get("Location")
                        if not loc:
                            break
                        cur_url = _validate_external_url(urljoin(cur_url, loc))
                        continue
                    if resp.status_code < 400:
                        return resp.text
                    break
        except ValueError:
            raise
        except Exception:
            logger.warning("Error en _fetch_text_resilient con curl_cffi", exc_info=True)
    try:
        cur_url = url
        aiohttp_proxy = (
            active_proxy
            if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
            else None
        )
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), headers=hdrs) as sess:
            for _hop in range(8):
                cur_url = _validate_external_url(cur_url)
                get_kw: dict[str, Any] = {"allow_redirects": False}
                if aiohttp_proxy:
                    get_kw["proxy"] = aiohttp_proxy
                async with sess.get(cur_url, **get_kw) as resp:
                    if resp.status in {301, 302, 303, 307, 308}:
                        loc = resp.headers.get("Location")
                        if not loc:
                            break
                        cur_url = _validate_external_url(urljoin(cur_url, loc))
                        continue
                    if resp.status < 400:
                        return await resp.text(errors="replace")
                    break
    except ValueError:
        raise
    except Exception:
        logger.warning("Error en _fetch_text_resilient con aiohttp", exc_info=True)
    return ""


async def _run_ytdlp_json_probe(
    ytdlp: str,
    url: str,
    impersonate: bool = False,
    headers: dict[str, str] | None = None,
    cookies_file: Path | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    cmd = [
        *_split_ytdlp_cmd(ytdlp),
        "--dump-single-json",
        "--no-playlist",
        "--no-warnings",
        "--socket-timeout",
        "20",
    ]
    if impersonate:
        cmd.extend(["--impersonate", "chrome"])
    if cookies_file and cookies_file.is_file():
        cmd.extend(["--cookies", str(cookies_file)])
    active_proxy = net_guard.get_active_proxy(url)
    if active_proxy:
        cmd.extend(["--proxy", active_proxy])
    for hk, hv in (headers or {}).items():
        if hk.lower() != "cookie":
            cmd.extend(["--add-header", f"{hk}:{hv}"])
    cmd.append(url)

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=45)
    err_txt = err.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return proc.returncode or 1, None, err_txt
    try:
        return 0, json.loads(out.decode("utf-8", errors="replace")), err_txt
    except json.JSONDecodeError:
        return 1, None, err_txt


_AUDIO_LANG_LABELS: dict[str, str] = {
    "es": "Español",
    "spa": "Español",
    "en": "Inglés",
    "eng": "Inglés",
    "ja": "Japonés",
    "jpn": "Japonés",
    "pt": "Portugués",
    "por": "Portugués",
    "fr": "Francés",
    "fra": "Francés",
    "fre": "Francés",
    "de": "Alemán",
    "deu": "Alemán",
    "ger": "Alemán",
    "it": "Italiano",
    "ita": "Italiano",
    "zh": "Chino",
    "zho": "Chino",
    "chi": "Chino",
    "ko": "Coreano",
    "kor": "Coreano",
    "ru": "Ruso",
    "rus": "Ruso",
}


def _extract_audio_tracks_from_formats(formats: list[dict[str, Any]]) -> list[AudioTrackOption]:
    by_lang: dict[str, AudioTrackOption] = {}
    for fmt in formats:
        acodec = fmt.get("acodec")
        if acodec in (None, "none"):
            continue
        raw_lang = str(fmt.get("language") or "").strip()
        if not raw_lang or raw_lang.lower() in {"und", "unknown", "none"}:
            continue
        clean_code = re.sub(r"[^a-zA-Z0-9_-]", "", raw_lang.lower())[:12]
        if not clean_code or clean_code in by_lang:
            continue
        base_code = clean_code.split("-", 1)[0].split("_", 1)[0]
        label = _AUDIO_LANG_LABELS.get(clean_code) or _AUDIO_LANG_LABELS.get(base_code) or clean_code.upper()
        by_lang[clean_code] = AudioTrackOption(
            lang_code=clean_code,
            label=label,
            format_selector=f"ba[language^={clean_code}]",
        )
    tracks = list(by_lang.values())
    return tracks if len(tracks) > 1 else []


def _extract_audio_tracks_from_hls(master_text: str) -> list[AudioTrackOption]:
    by_lang: dict[str, AudioTrackOption] = {}
    for line in (master_text or "").splitlines():
        if "TYPE=AUDIO" not in line.upper():
            continue
        m_lang = re.search(r'LANGUAGE="([^"]+)"', line, re.IGNORECASE)
        m_name = re.search(r'NAME="([^"]+)"', line, re.IGNORECASE)
        raw_lang = (m_lang.group(1) if m_lang else "").strip()
        if not raw_lang or raw_lang.lower() in {"und", "unknown"}:
            continue
        clean_code = re.sub(r"[^a-zA-Z0-9_-]", "", raw_lang.lower())[:12]
        if not clean_code or clean_code in by_lang:
            continue
        base_code = clean_code.split("-", 1)[0].split("_", 1)[0]
        label = (
            _AUDIO_LANG_LABELS.get(clean_code)
            or _AUDIO_LANG_LABELS.get(base_code)
            or (m_name.group(1).strip()[:16] if m_name else clean_code.upper())
        )
        by_lang[clean_code] = AudioTrackOption(
            lang_code=clean_code,
            label=label,
            format_selector=f"ba[language^={clean_code}]",
        )
    tracks = list(by_lang.values())
    return tracks if len(tracks) > 1 else []


def _probe_from_ytdlp_json(
    url: str,
    data: dict[str, Any],
    headers: dict[str, str] | None = None,
    cookies: list[dict[str, Any]] | None = None,
    rescued_by_playwright: bool = False,
) -> UrlProbeResult:
    title = str(data.get("title") or "video_url").strip()
    duration = float(data.get("duration") or 0.0)
    is_live = bool(data.get("is_live"))
    extractor_key = str(data.get("extractor_key") or "").lower()
    media_id = str(data.get("id") or "")

    formats = list(data.get("formats") or [])
    by_height: dict[int, UrlQualityOption] = {}
    for fmt in formats:
        if fmt.get("vcodec") == "none":
            continue
        fmt_id = str(fmt.get("format_id") or "").strip().lower()
        fmt_note = str(fmt.get("format_note") or "").strip().lower()
        fmt_ext = str(fmt.get("ext") or "").strip().lower()
        if fmt_note == "timeline" or fmt_id.startswith("timeline"):
            continue
        if fmt_ext in {"jpg", "jpeg", "png", "webp", "mhtml", "vtt"}:
            continue
        h = int(fmt.get("height") or 0)
        if h <= 0:
            continue
        est = _estimate_stream_bytes(fmt, duration, h)
        prev = by_height.get(h)
        if prev is None or (est > 0 and (prev.estimated_bytes == 0 or est < prev.estimated_bytes)):
            by_height[h] = UrlQualityOption(
                format_id=(
                    f"bv*[format_id!^=?timeline][format_note!=?Timeline][height<={h}]+ba/"
                    f"b[format_id!^=?timeline][format_note!=?Timeline][height<={h}]/"
                    "best[format_id!^=?timeline][format_note!=?Timeline]"
                ),
                height=h,
                label=f"{h}p",
                estimated_bytes=est,
            )

    qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)
    # Garantiza monotonicidad visual en estimaciones aproximadas (720p no > 1080p)
    for i in range(1, len(qualities)):
        if qualities[i - 1].estimated_bytes > 0 and qualities[i].estimated_bytes > qualities[i - 1].estimated_bytes:
            qualities[i].estimated_bytes = int(qualities[i - 1].estimated_bytes * 0.72)

    audio_tracks = _extract_audio_tracks_from_formats(formats)

    return UrlProbeResult(
        url=url,
        title=title,
        duration=duration,
        is_live=is_live,
        extractor_key=extractor_key,
        media_id=media_id,
        qualities=qualities[:6],
        audio_tracks=audio_tracks,
        headers=dict(headers or {}),
        cookies=list(cookies or []),
        rescued_by_playwright=rescued_by_playwright,
    )


def _site_options_to_probe_result(
    url: str,
    site_handler: SiteHandler,
    site_opts: list[SiteOption],
) -> UrlProbeResult:
    """Convierte la lista de SiteOption en un UrlProbeResult estándar."""
    by_height: dict[int, UrlQualityOption] = {}
    best_headers: dict[str, str] = {}
    probe_title = ""
    probe_dur = 0.0
    probe_url = url
    is_direct = False
    direct_sz = 0
    fname = ""
    for idx, opt in enumerate(site_opts):
        if idx == 0:
            probe_title = opt.title or probe_title
            probe_dur = opt.duration or probe_dur
            best_headers = dict(opt.headers)
            if opt.is_direct_file:
                is_direct = True
                direct_sz = int(opt.estimated_bytes or 0)
                fname = opt.filename
                probe_url = _validate_external_url(opt.url)
        h = int(opt.height or 0)
        if h > 0 and h not in by_height:
            by_height[h] = UrlQualityOption(
                format_id=opt.format_id or opt.url,
                height=h,
                label=opt.label or f"{h}p",
                estimated_bytes=int(opt.estimated_bytes or 0),
            )
    qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)[:6]
    return UrlProbeResult(
        url=probe_url,
        title=probe_title or (site_handler.name or "video_url"),
        duration=probe_dur,
        is_direct_file=is_direct,
        direct_size=direct_sz,
        filename=fname,
        extractor_key=site_handler.name or type(site_handler).__name__.lower(),
        qualities=qualities,
        headers=best_headers,
        rescued_by_playwright=False,
    )


_SITE_HANDLER_TOTAL_TIMEOUT_SEC = 180.0
_SITE_HANDLER_ACTIVE_MAX_TIMEOUT_SEC = 1800.0
_MULTIRANGE_MIN_BYTES = 16 * 1024 * 1024
_MULTIRANGE_WORKERS = 6
_MULTIRANGE_CHUNK_BYTES = 4 * 1024 * 1024
_REAL_SNIFF_WEB_MEDIA = sniff_web_media
_REAL_IS_PLAYWRIGHT_AVAILABLE = is_playwright_available
_REAL_FIND_CHROMIUM_EXE = find_playwright_chromium_executable

_RUMBLE_EMBED_ID_RE = re.compile(r"/embed/([A-Za-z0-9_-]+)", re.IGNORECASE)
_DM_VIDEO_ID_RE = re.compile(r"/(?:embed/)?video/([A-Za-z0-9_-]+)", re.IGNORECASE)
_OK_VIDEO_ID_RE = re.compile(r"/video(?:embed)?/([A-Za-z0-9_-]+)", re.IGNORECASE)
_YT_VIDEO_ID_RE = re.compile(r"/(?:embed|shorts|live)/([A-Za-z0-9_-]+)", re.IGNORECASE)
_GENERIC_EMBED_ID_RE = re.compile(r"/(?:embed|videoembed|e|v)/([A-Za-z0-9_-]+)", re.IGNORECASE)


def _site_option_dedup_key(opt: SiteOption, cand_url: str) -> tuple[str, ...]:
    """Clave canónica para deduplicar embeds por ID de video (ignora ?pub= y mirrors redundantes)."""
    parsed = urlparse(cand_url)
    cand_path = parsed.path or ""
    low_path = cand_path.lower()
    if opt.is_direct_file or any(ext in low_path for ext in (".m3u8", ".mp4", ".webm", ".mkv", ".mpd")):
        return ("direct", cand_url)

    host = (parsed.hostname or "").lower().removeprefix("www.")
    qs = parse_qs(parsed.query)

    if host == "rumble.com" or host.endswith(".rumble.com"):
        m = _RUMBLE_EMBED_ID_RE.search(cand_path)
        if m:
            return ("embed", "rumble.com", m.group(1))
    if host == "dailymotion.com" or host.endswith(".dailymotion.com"):
        vid = (qs.get("video") or [""])[0].strip()
        if not vid:
            m = _DM_VIDEO_ID_RE.search(cand_path)
            vid = m.group(1) if m else ""
        if vid:
            return ("embed", "dailymotion.com", vid)
    if host == "dai.ly" and cand_path.strip("/"):
        return ("embed", "dailymotion.com", cand_path.strip("/").split("/", 1)[0])
    if host in {"ok.ru", "odnoklassniki.ru"} or host.endswith((".ok.ru", ".odnoklassniki.ru")):
        m = _OK_VIDEO_ID_RE.search(cand_path)
        if m:
            return ("embed", "ok.ru", m.group(1))
    if host in {"youtube.com", "youtube-nocookie.com", "m.youtube.com"}:
        vid = (qs.get("v") or [""])[0].strip()
        if not vid:
            m = _YT_VIDEO_ID_RE.search(cand_path)
            vid = m.group(1) if m else ""
        if vid:
            return ("embed", "youtube.com", vid)
    if host == "youtu.be" and cand_path.strip("/"):
        return ("embed", "youtube.com", cand_path.strip("/").split("/", 1)[0])

    m_gen = _GENERIC_EMBED_ID_RE.search(cand_path)
    if m_gen:
        return ("embed", host, m_gen.group(1))
    return ("embed_url", cand_url)


async def _download_with_site_handler(
    site_handler: SiteHandler,
    site_opts: list[SiteOption],
    dest_dir: Path,
    bin_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None,
    filename_hint: str,
    extra_headers: dict[str, str],
    on_progress: DownloadProgressCb | None,
    audio_lang: str | None,
    *,
    total_timeout_sec: float | None = None,
) -> Path:
    """Ejecuta la cascada de descarga (directa -> yt-dlp -> rescate Chromium -> ffmpeg) con tope de tiempo configurable."""
    sorted_opts = sorted(
        site_opts,
        key=lambda o: (
            0 if (not max_height or (0 < o.height <= max_height)) else 1,
            -(o.height or 0),
            -(o.estimated_bytes or 0),
        ),
    )
    deduped_opts: list[tuple[SiteOption, str]] = []
    seen_keys: set[tuple[str, ...]] = set()
    for opt in sorted_opts:
        cand_url = _validate_external_url(opt.url)
        dkey = _site_option_dedup_key(opt, cand_url)
        if dkey in seen_keys:
            continue
        seen_keys.add(dkey)
        deduped_opts.append((opt, cand_url))

    stall_cap = float(total_timeout_sec) if total_timeout_sec is not None and total_timeout_sec > 0 else _SITE_HANDLER_TOTAL_TIMEOUT_SEC
    explicit_cap = total_timeout_sec is not None and total_timeout_sec > 0
    started_at = time.monotonic()
    hard_max_deadline = started_at + (stall_cap if explicit_cap else max(stall_cap, _SITE_HANDLER_ACTIVE_MAX_TIMEOUT_SEC))
    stall_deadline = started_at + stall_cap
    last_disk_bytes = sum(
        p.stat().st_size for p in dest_dir.iterdir() if p.is_file()
    ) if dest_dir.exists() else 0
    last_prog_bytes = -1

    def _remaining() -> float:
        return min(stall_deadline, hard_max_deadline) - time.monotonic()

    def _touch_activity() -> None:
        nonlocal stall_deadline
        if explicit_cap:
            return
        stall_deadline = min(hard_max_deadline, time.monotonic() + stall_cap)

    async def _tracked_progress(done: int, total: int, speed: float) -> None:
        nonlocal last_prog_bytes
        if done > last_prog_bytes:
            last_prog_bytes = done
            _touch_activity()
        elif done > 0 and speed > 0:
            _touch_activity()
        if on_progress is not None:
            await on_progress(done, total, speed)

    def _refresh_disk_activity() -> None:
        nonlocal last_disk_bytes
        if not dest_dir.exists():
            return
        cur_bytes = 0
        with contextlib.suppress(OSError):
            for p in dest_dir.iterdir():
                if p.is_file():
                    cur_bytes += p.stat().st_size
        if cur_bytes > last_disk_bytes:
            last_disk_bytes = cur_bytes
            _touch_activity()

    async def _await_with_watchdog(coro: Any) -> Any:
        task = asyncio.ensure_future(coro)
        try:
            while not task.done():
                if cancel_event.is_set():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                    raise JobCancelledError("Descarga cancelada por el usuario.")
                _refresh_disk_activity()
                rem_now = _remaining()
                if rem_now <= 0:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                    reason_msg = (
                        "límite máximo de 30 minutos alcanzado"
                        if time.monotonic() >= hard_max_deadline and not explicit_cap
                        else "inactividad de 3 minutos sin progreso"
                    )
                    raise asyncio.TimeoutError(reason_msg)
                step = min(4.0, max(0.05, rem_now))
                await asyncio.wait({task}, timeout=step)
            return await task
        except BaseException:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            raise

    ytdlp_site = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    cand_failures: list[tuple[str, str, bool, str]] = []
    for opt, cand_url in deduped_opts:
        if cancel_event.is_set():
            raise JobCancelledError("Descarga cancelada por el usuario.")
        _refresh_disk_activity()
        rem = _remaining()
        if rem <= 0:
            logger.warning(
                "SiteHandler (%s) alcanzó el tope total de %.0fs sin progreso; deteniendo candidatos restantes.",
                site_handler.name or "sitio",
                stall_cap,
            )
            if not cand_failures:
                cand_failures.append((site_handler.name or "sitio", "timeout", True, "inactividad de 3 minutos sin progreso"))
            break

        cand_url_log = cand_url.split("?", 1)[0].split("#", 1)[0]
        cand_host = (urlparse(cand_url).hostname or cand_url_log).lower()
        cand_hdrs = {**extra_headers, **opt.headers}
        cand_name = (
            "".join(
                c if c.isalnum() or c in " -_.()[]" else "_"
                for c in (filename_hint or opt.filename or opt.title or "download.mp4")
            ).strip(" .")
            or "download.mp4"
        )
        cand_path = (urlparse(cand_url).path or "").lower()
        is_direct_cand = opt.is_direct_file or (
            any(ext in cand_url.lower() for ext in (".mp4", ".webm", ".mkv"))
            and ".m3u8" not in cand_url.lower()
        )
        is_stream_path = any(ext in cand_path for ext in (".m3u8", ".mp4", ".webm", ".mpd"))
        is_embed = (not opt.is_direct_file) and (not is_stream_path)
        cand_cat = "other"
        cand_transient = False
        cand_reason = ""
        timed_out = False

        if is_direct_cand:
            rem = _remaining()
            if rem <= 0:
                timed_out = True
            else:
                try:
                    return await _await_with_watchdog(
                        _stream_direct_http_or_curl(
                            cand_url,
                            dest_dir / cand_name,
                            cand_hdrs,
                            cancel_event,
                            opt.estimated_bytes,
                            _tracked_progress,
                        )
                    )
                except (JobCancelledError, ValueError):
                    raise
                except asyncio.TimeoutError as to_exc:
                    reason_txt = str(to_exc) or "inactividad de 3 minutos sin progreso"
                    cand_cat, cand_transient, cand_reason = "timeout", True, reason_txt
                    timed_out = True
                    logger.warning("SiteHandler descarga directa agotó espera (%s: %s).", reason_txt, cand_url_log)
                except Exception as exc:
                    cand_cat, cand_transient = classify_download_error(exc)
                    cand_reason = str(exc) or type(exc).__name__
                    logger.warning("SiteHandler descarga directa falló (%s): %s", cand_url_log, exc)

        if not timed_out and ytdlp_site:
            rem = _remaining()
            if rem <= 0:
                timed_out = True
            else:
                try:
                    rc_s, f_s, err_s = await _await_with_watchdog(
                        _run_ytdlp_download(
                            ytdlp_site,
                            cand_url,
                            dest_dir,
                            cancel_event,
                            max_height,
                            cand_hdrs,
                            on_progress=_tracked_progress,
                            audio_lang=audio_lang,
                        )
                    )
                    if rc_s == 0 and f_s is not None:
                        return f_s
                    err_lines = [ln.strip() for ln in (err_s or "").splitlines() if ln.strip()]
                    err_tail = " | ".join(err_lines[-3:]) if err_lines else f"rc={rc_s}"
                    cat_s, trans_s = classify_download_error(err_s or f"rc={rc_s}")
                    cand_cat, cand_transient, cand_reason = cat_s, trans_s, err_tail
                    logger.warning(
                        "SiteHandler yt-dlp falló (%s) [%s]: %s",
                        cand_url_log,
                        cat_s,
                        err_tail,
                    )
                    if cat_s == "antibot":
                        rem_imp = _remaining()
                        if rem_imp <= 0:
                            timed_out = True
                        else:
                            rc_imp, f_imp, err_imp = await _await_with_watchdog(
                                _run_ytdlp_download(
                                    ytdlp_site,
                                    cand_url,
                                    dest_dir,
                                    cancel_event,
                                    max_height,
                                    cand_hdrs,
                                    impersonate=True,
                                    on_progress=_tracked_progress,
                                    audio_lang=audio_lang,
                                )
                            )
                            if rc_imp == 0 and f_imp is not None:
                                return f_imp
                            imp_lines = [ln.strip() for ln in (err_imp or "").splitlines() if ln.strip()]
                            imp_tail = " | ".join(imp_lines[-3:]) if imp_lines else f"rc={rc_imp}"
                            imp_cat, imp_trans = classify_download_error(err_imp or f"rc={rc_imp}")
                            cand_cat, cand_transient, cand_reason = imp_cat, imp_trans, imp_tail
                            if cat_s == "antibot" and "no such option" in (err_imp or "").lower():
                                cand_cat, cand_transient = "antibot", True
                            logger.warning(
                                "SiteHandler yt-dlp impersonate falló (%s) [%s]: %s",
                                cand_url_log,
                                imp_cat,
                                imp_tail,
                            )
                except (JobCancelledError, ValueError):
                    raise
                except asyncio.TimeoutError as to_exc:
                    reason_txt = str(to_exc) or "inactividad de 3 minutos sin progreso"
                    cand_cat, cand_transient, cand_reason = "timeout", True, reason_txt
                    timed_out = True
                    logger.warning("SiteHandler yt-dlp agotó espera (%s: %s).", reason_txt, cand_url_log)
                except Exception as exc:
                    cand_cat, cand_transient = classify_download_error(exc)
                    cand_reason = str(exc) or type(exc).__name__
                    logger.warning("SiteHandler yt-dlp lanzó excepción (%s) [%s]: %s", cand_url_log, cand_cat, exc)

        if not timed_out and is_embed and cand_cat == "antibot":
            rem_pw = _remaining()
            if rem_pw <= 0:
                timed_out = True
            else:
                pw_explicit_off = (
                    (is_playwright_available is not _REAL_IS_PLAYWRIGHT_AVAILABLE and not is_playwright_available())
                    or (
                        find_playwright_chromium_executable is not _REAL_FIND_CHROMIUM_EXE
                        and find_playwright_chromium_executable(bin_dir) is None
                    )
                )
                pw_missing_real = (
                    sniff_web_media is _REAL_SNIFF_WEB_MEDIA
                    and (not is_playwright_available() or find_playwright_chromium_executable(bin_dir) is None)
                )
                if pw_explicit_off or pw_missing_real:
                    logger.warning(
                        "Rescate con Chromium no disponible para %s (Playwright/Chromium no instalado); continuando con siguiente candidato.",
                        cand_url_log,
                    )
                else:
                    ep_referer = str(cand_hdrs.get("Referer") or extra_headers.get("Referer") or cand_url)
                    logger.info(
                        "SiteHandler activando rescate Chromium para embed antibot (%s, Referer=%s)...",
                        cand_url_log,
                        ep_referer.split("?", 1)[0],
                    )
                    try:
                        sniff_kw: dict[str, Any] = {"bin_dir": bin_dir}
                        try:
                            sig = inspect.signature(sniff_web_media)
                            if "timeout_sec" in sig.parameters or any(
                                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                            ):
                                sniff_kw["timeout_sec"] = min(26.0, max(1.0, rem_pw))
                            if "referer" in sig.parameters:
                                sniff_kw["referer"] = ep_referer
                        except (TypeError, ValueError):
                            pass

                        sniff_res = await asyncio.wait_for(
                            sniff_web_media(cand_url, **sniff_kw),
                            timeout=rem_pw,
                        )
                        sniff_media = list(getattr(sniff_res, "media_urls", None) or [])
                        if sniff_media:
                            sniff_hdrs = dict(getattr(sniff_res, "headers", None) or {})
                            inner_hdrs = {**cand_hdrs, **sniff_hdrs}
                            if not inner_hdrs.get("Referer"):
                                inner_hdrs["Referer"] = ep_referer
                            inner_cookies = write_netscape_cookies(
                                list(getattr(sniff_res, "cookies", None) or []),
                                dest_dir / "cookies.txt",
                            )
                            sorted_media = await asyncio.wait_for(
                                _sort_candidates_by_resolution_and_size(
                                    sniff_media,
                                    max_height=max_height,
                                    headers=inner_hdrs,
                                ),
                                timeout=max(0.1, _remaining()),
                            )
                            for m_u in sorted_media[:4]:
                                if cancel_event.is_set():
                                    raise JobCancelledError("Descarga cancelada por el usuario.")
                                rem_m = _remaining()
                                if rem_m <= 0:
                                    raise asyncio.TimeoutError("inactividad de 3 minutos sin progreso")
                                m_u = _validate_external_url(m_u)
                                low_m = m_u.lower()
                                if any(ext in low_m for ext in (".mp4", ".webm")) and ".m3u8" not in low_m:
                                    try:
                                        m_name = (
                                            cand_name
                                            if cand_name.endswith((".mp4", ".webm"))
                                            else f"{Path(cand_name).stem or 'video'}.mp4"
                                        )
                                        res_dir = await _await_with_watchdog(
                                            _stream_direct_http_or_curl(
                                                m_u,
                                                dest_dir / m_name,
                                                inner_hdrs,
                                                cancel_event,
                                                0,
                                                _tracked_progress,
                                            )
                                        )
                                        if res_dir is not None:
                                            return res_dir
                                    except (JobCancelledError, ValueError, asyncio.TimeoutError):
                                        raise
                                    except Exception as exc_m:
                                        logger.debug(
                                            "SiteHandler rescate descarga directa falló (%s): %s",
                                            cand_url_log,
                                            exc_m,
                                        )
                                rem_m = _remaining()
                                if rem_m <= 0:
                                    raise asyncio.TimeoutError("inactividad de 3 minutos sin progreso")
                                if ytdlp_site:
                                    rc_m, f_m, err_m = await _await_with_watchdog(
                                        _run_ytdlp_download(
                                            ytdlp_site,
                                            m_u,
                                            dest_dir,
                                            cancel_event,
                                            max_height,
                                            inner_hdrs,
                                            cookies_file=inner_cookies,
                                            impersonate=False,
                                            on_progress=_tracked_progress,
                                            audio_lang=audio_lang,
                                        )
                                    )
                                    if rc_m == 0 and f_m is not None:
                                        return f_m
                                    if err_m:
                                        m_lines = [ln.strip() for ln in err_m.splitlines() if ln.strip()]
                                        m_tail = " | ".join(m_lines[-2:]) if m_lines else f"rc={rc_m}"
                                        m_cat, _ = classify_download_error(err_m)
                                        logger.warning(
                                            "SiteHandler yt-dlp rescate falló (%s) [%s]: %s",
                                            m_u.split("?", 1)[0],
                                            m_cat,
                                            m_tail,
                                        )
                                        if m_cat == "antibot" and _remaining() > 0:
                                            rc_m2, f_m2, err_m2 = await _await_with_watchdog(
                                                _run_ytdlp_download(
                                                    ytdlp_site,
                                                    m_u,
                                                    dest_dir,
                                                    cancel_event,
                                                    max_height,
                                                    inner_hdrs,
                                                    cookies_file=inner_cookies,
                                                    impersonate=True,
                                                    on_progress=_tracked_progress,
                                                    audio_lang=audio_lang,
                                                )
                                            )
                                            if rc_m2 == 0 and f_m2 is not None:
                                                return f_m2
                                            if err_m2:
                                                m2_lines = [ln.strip() for ln in err_m2.splitlines() if ln.strip()]
                                                logger.warning(
                                                    "SiteHandler yt-dlp rescate impersonate falló (%s): %s",
                                                    m_u.split("?", 1)[0],
                                                    " | ".join(m2_lines[-2:]) if m2_lines else f"rc={rc_m2}",
                                                )
                                rem_m = _remaining()
                                if rem_m <= 0:
                                    raise asyncio.TimeoutError("inactividad de 3 minutos sin progreso")
                                m_path = (urlparse(m_u).path or "").lower()
                                if any(
                                    ext in m_path or ext in low_m
                                    for ext in (".m3u8", ".mpd", ".mp4", ".webm", ".tar", "r_file=", "master.txt", "playlist")
                                ):
                                    resolved_m = _validate_external_url(
                                        await asyncio.wait_for(
                                            _resolve_hls_variant_for_height(m_u, inner_hdrs, max_height),
                                            timeout=rem_m,
                                        )
                                    )
                                    rem_ff = _remaining()
                                    if rem_ff <= 0:
                                        raise asyncio.TimeoutError("inactividad de 3 minutos sin progreso")
                                    ff_m = await _await_with_watchdog(
                                        _ffmpeg_stream_copy_download(
                                            resolved_m,
                                            dest_dir / f"{Path(cand_name).stem or 'video'}.mp4",
                                            inner_hdrs,
                                            cancel_event,
                                        )
                                    )
                                    if ff_m is not None:
                                        return ff_m
                        else:
                            logger.warning(
                                "Rescate Chromium no capturó URLs de media para %s; pasando al siguiente candidato.",
                                cand_url_log,
                            )
                    except (JobCancelledError, ValueError):
                        raise
                    except asyncio.TimeoutError as to_exc:
                        reason_txt = str(to_exc) or "inactividad de 3 minutos sin progreso"
                        cand_cat, cand_transient, cand_reason = "timeout", True, reason_txt
                        timed_out = True
                        logger.warning("SiteHandler rescate Chromium agotó espera (%s: %s).", reason_txt, cand_url_log)
                    except Exception as sniff_exc:
                        low_sniff = str(sniff_exc).lower()
                        if any(tok in low_sniff for tok in ("chromium", "playwright", "no disponible", "not available")):
                            logger.warning("Rescate con Chromium no disponible para %s: %s", cand_url_log, sniff_exc)
                        else:
                            logger.warning("SiteHandler rescate Chromium falló (%s): %s", cand_url_log, sniff_exc)

        if not timed_out and is_stream_path:
            rem = _remaining()
            if rem <= 0:
                timed_out = True
            else:
                try:
                    resolved_s = _validate_external_url(
                        await asyncio.wait_for(
                            _resolve_hls_variant_for_height(cand_url, cand_hdrs, max_height),
                            timeout=rem,
                        )
                    )
                    rem_ff = _remaining()
                    if rem_ff <= 0:
                        timed_out = True
                    else:
                        ff_s = await _await_with_watchdog(
                            _ffmpeg_stream_copy_download(
                                resolved_s,
                                dest_dir / f"{Path(cand_name).stem or 'video'}.mp4",
                                cand_hdrs,
                                cancel_event,
                            )
                        )
                        if ff_s is not None:
                            return ff_s
                        if not cand_reason:
                            cand_reason = "ffmpeg falló"
                        logger.warning("SiteHandler ffmpeg falló (%s)", cand_url_log)
                except (JobCancelledError, ValueError):
                    raise
                except asyncio.TimeoutError as to_exc:
                    reason_txt = str(to_exc) or "inactividad de 3 minutos sin progreso"
                    cand_cat, cand_transient, cand_reason = "timeout", True, reason_txt
                    timed_out = True
                    logger.warning("SiteHandler ffmpeg agotó espera (%s: %s).", reason_txt, cand_url_log)
                except Exception as exc:
                    cand_cat, cand_transient = classify_download_error(exc)
                    cand_reason = str(exc) or type(exc).__name__
                    logger.warning("SiteHandler ffmpeg lanzó excepción (%s): %s", cand_url_log, exc)

        cand_failures.append((cand_host, cand_cat, cand_transient, cand_reason))
        _refresh_disk_activity()
        if timed_out or _remaining() <= 0:
            logger.warning(
                "SiteHandler (%s) alcanzó el tope total de %.0fs sin progreso; deteniendo candidatos restantes.",
                site_handler.name or "sitio",
                stall_cap,
            )
            break

    transient_hits = [
        item for item in cand_failures if item[2] and item[1] in {"dns", "antibot", "timeout"}
    ]
    if transient_hits:
        final_cat = transient_hits[0][1]
        final_reason = transient_hits[0][3]
    elif cand_failures:
        final_cat = cand_failures[-1][1]
        final_reason = cand_failures[-1][3]
    else:
        final_cat = "other"
        final_reason = ""
    cand_summary = " | ".join(f"{h}: {c}" for h, c, _tr, _rs in cand_failures)
    if cand_summary and final_reason:
        detail = f" [{final_cat}: {cand_summary}] ({final_reason})"
    elif cand_summary:
        detail = f" [{final_cat}: {cand_summary}]"
    elif final_reason:
        detail = f" [{final_cat}: {final_reason}]"
    else:
        detail = f" [{final_cat}]"
    raise RuntimeError(
        f"No se pudo descargar desde {site_handler.name or 'el sitio'}: sin fuentes válidas{detail}."
    )


async def _probe_host_folder(url: str, host: str, bin_dir: Path) -> UrlProbeResult | None:
    """Mega (archivo o carpeta) y carpetas de GoFile: devuelve el resultado listo, o None para seguir.

    - Mega siempre se resuelve aquí (no hay enlace directo: el contenido va cifrado).
    - GoFile solo si es una carpeta /d/<id> con más de un archivo; un archivo suelto sigue
      el camino normal de enlace directo.
    """
    if host == "mega":
        folder = await expand_host_folder(url, bin_dir)
        if folder is None:
            from core.mega_dl import probe_mega

            listing = await probe_mega(url, bin_dir)
            if not listing.nodes:
                raise HostLinkError("El enlace de Mega no contiene archivos.")
            node = listing.nodes[0]
            return UrlProbeResult(
                url=node.url or url,
                title=node.name,
                is_direct_file=True,
                is_non_video=is_non_video_file(node.name, node.name),
                direct_size=node.size,
                filename=node.name,
                extractor_key="mega",
            )
    else:
        try:
            folder = await expand_host_folder(url, bin_dir)
        except HostLinkError as exc:
            logger.debug("GoFile: no se pudo listar la carpeta (%s): %s", url[:80], exc)
            return None
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("GoFile: listado de carpeta falló (%s): %s", url[:80], exc)
            return None
        if folder is None or len(folder.items) <= 1:
            return None

    if not folder.items:
        raise HostLinkError("La carpeta no contiene archivos.")
    if len(folder.items) == 1:
        only = folder.items[0]
        return UrlProbeResult(
            url=only.url,
            title=only.name,
            is_direct_file=True,
            is_non_video=is_non_video_file(only.name, only.name),
            direct_size=only.size,
            filename=only.name,
            extractor_key=host,
        )
    return UrlProbeResult(
        url=url,
        title=folder.title or "Carpeta",
        is_direct_file=True,
        is_non_video=True,
        direct_size=folder.total_size,
        filename=folder.title or "Carpeta",
        extractor_key=host,
        folder=folder,
    )


async def probe_url_info(url: str, bin_dir: Path) -> UrlProbeResult:
    """Inspecciona enlace vía extractores, HTTP HEAD, yt-dlp (+curl-cffi) y rescate Playwright Chromium."""
    url = _validate_external_url(url)
    site_handler = get_site_handler(url)
    if site_handler is not None and getattr(site_handler, "handles_download", True):
        try:
            site_opts = await site_handler.get_options(url, bin_dir=bin_dir)
        except Exception as exc:
            logger.warning(
                "SiteHandler %s falló en probe (%s): %s",
                site_handler.name or type(site_handler).__name__,
                url[:80],
                exc,
            )
            site_opts = []
        if site_opts:
            return _site_options_to_probe_result(url, site_handler, site_opts)

    if is_compucalitv_url(url):
        try:
            ccv_post = await fetch_compucalitv_post(url)
            if ccv_post is not None:
                by_height: dict[int, UrlQualityOption] = {}
                untagged_size = 0
                for dl in ccv_post.downloads:
                    if dl.height <= 0:
                        if dl.size_bytes > 0 and (untagged_size == 0 or dl.size_bytes < untagged_size):
                            untagged_size = dl.size_bytes
                        continue
                    prev = by_height.get(dl.height)
                    if prev is None or (dl.size_bytes > 0 and (prev.estimated_bytes == 0 or dl.size_bytes < prev.estimated_bytes)):
                        by_height[dl.height] = UrlQualityOption(
                            format_id=dl.url,
                            height=dl.height,
                            label=f"{dl.height}p",
                            estimated_bytes=dl.size_bytes,
                        )
                for ps in ccv_post.player_sources:
                    h = ps.height or 1080
                    if h > 0 and h not in by_height:
                        by_height[h] = UrlQualityOption(
                            format_id=ps.url,
                            height=h,
                            label=f"{h}p",
                        )
                if not by_height and untagged_size > 0:
                    by_height[480] = UrlQualityOption(
                        format_id=ccv_post.url,
                        height=480,
                        label="SD",
                        estimated_bytes=untagged_size,
                    )
                qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)[:6]
                return UrlProbeResult(
                    url=ccv_post.url,
                    title=ccv_post.title or "CompucaliTV",
                    duration=float(ccv_post.runtime_min * 60) if ccv_post.runtime_min > 0 else 0.0,
                    extractor_key="compucalitv",
                    media_id=str(ccv_post.post_id),
                    qualities=qualities,
                    direct_size=untagged_size if not qualities else 0,
                    rescued_by_playwright=bool(qualities),
                    poster_url=getattr(ccv_post, "poster_url", "") or "",
                    overview=getattr(ccv_post, "overview", "") or "",
                    year=getattr(ccv_post, "year", "") or "",
                )
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("Probe dedicado CompucaliTV falló (%s): %s", url[:60], exc)

    if is_animeyt_url(url):
        try:
            ayt_post = await fetch_animeyt_post(url)
            if ayt_post is not None:
                by_height: dict[int, UrlQualityOption] = {}
                for dl in ayt_post.downloads:
                    if not identify_file_host(dl.url):
                        continue
                    h = dl.height or 720
                    if h not in by_height:
                        by_height[h] = UrlQualityOption(
                            format_id=dl.url,
                            height=h,
                            label=f"{h}p",
                            estimated_bytes=dl.size_bytes,
                        )
                for ps in ayt_post.player_sources:
                    h = ps.height or 720
                    if h not in by_height:
                        by_height[h] = UrlQualityOption(
                            format_id=ps.url,
                            height=h,
                            label=f"{h}p",
                        )
                qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)[:6]
                audio_opts = [
                    AudioTrackOption(lang_code=code, label=lbl)
                    for code, lbl in (getattr(ayt_post, "audio_options", None) or [])
                ]
                return UrlProbeResult(
                    url=ayt_post.url,
                    title=ayt_post.title or "AnimeYT",
                    extractor_key="animeyt",
                    media_id=str(ayt_post.post_id),
                    qualities=qualities,
                    audio_tracks=audio_opts,
                    rescued_by_playwright=bool(qualities),
                    poster_url=getattr(ayt_post, "poster_url", "") or "",
                    overview=getattr(ayt_post, "overview", "") or "",
                )
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("Probe dedicado AnimeYT falló (%s): %s", url[:60], exc)

    host = identify_file_host(url)
    if host in {"mega", "gofile"}:
        folder_res = await _probe_host_folder(url, host, bin_dir)
        if folder_res is not None:
            return folder_res
    if host:
        try:
            ext_res = await resolve_host_link(url)
            if ext_res:
                ext_direct = _validate_external_url(ext_res.direct_url)
                ext_fname = ext_res.filename or unquote(urlparse(ext_direct).path.rsplit("/", 1)[-1]) or host
                ext_is_non_video = is_non_video_file(ext_fname, ext_direct)
                return UrlProbeResult(
                    url=ext_direct,
                    title=ext_fname,
                    is_direct_file=True,
                    is_non_video=ext_is_non_video,
                    direct_size=ext_res.size_bytes,
                    filename=ext_fname,
                    extractor_key=host,
                    headers=ext_res.headers,
                )
        except (ValueError, HostLinkError):
            raise
        except Exception as exc:
            if host == "gofile":
                logger.warning("Extractor gofile falló (%s): %s", url[:80], exc)
                fallback_name = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or "gofile_file"
                return UrlProbeResult(
                    url=url,
                    title=fallback_name,
                    is_direct_file=True,
                    is_non_video=is_non_video_file(fallback_name, url),
                    filename=fallback_name,
                    extractor_key="gofile",
                )
            logger.debug("Extractor %s falló, probando yt-dlp/HEAD (%s)", host, exc)

    is_direct, size_b, fname = await _head_direct_url(url)
    if is_direct or is_non_video_file(fname, url):
        resolved_name = fname or unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or "archivo_directo.mp4"
        non_vid = is_non_video_file(resolved_name, url)
        return UrlProbeResult(
            url=url,
            title=resolved_name,
            is_direct_file=True,
            is_non_video=non_vid,
            direct_size=size_b,
            filename=resolved_name,
            extractor_key="http",
        )

    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    if ytdlp:
        rc, data, err_txt = await _run_ytdlp_json_probe(ytdlp, url, impersonate=False)
        if rc == 0 and data is not None:
            return _probe_from_ytdlp_json(url, data)

        if err_txt:
            logger.warning("yt-dlp probe avisos: %s", err_txt[:220])

        # Reintento con impersonación TLS de Chrome vía curl-cffi ante HTTP 403 / Cloudflare
        if await asyncio.to_thread(ensure_curl_cffi, bin_dir):
            rc_imp, data_imp, err_imp = await _run_ytdlp_json_probe(ytdlp, url, impersonate=True)
            if rc_imp == 0 and data_imp is not None:
                logger.info("Enlace resuelto mediante yt-dlp --impersonate chrome.")
                return _probe_from_ytdlp_json(url, data_imp)
            if err_imp and "no such option" not in err_imp.lower():
                logger.debug("yt-dlp --impersonate avisos: %s", err_imp[:180])

    # Rescate automático con Playwright Chromium (iframes, MIME, cookies, headers)
    try:
        sniff = await sniff_web_media(url, bin_dir=bin_dir)
        if sniff.media_urls:
            stream_url = _validate_external_url(sniff.media_urls[0])
            qualities: list[UrlQualityOption] = []
            audio_tracks: list[AudioTrackOption] = []
            if ".m3u8" in stream_url.lower():
                m3u8_txt = await _fetch_text_resilient(stream_url, sniff.headers)
                audio_tracks = _extract_audio_tracks_from_hls(m3u8_txt)
                for v in parse_hls_master_text(m3u8_txt, stream_url)[:6]:
                    if v.height > 0:
                        qualities.append(
                            UrlQualityOption(
                                format_id=f"bv*[height<={v.height}]+ba/b[height<={v.height}]/best",
                                height=v.height,
                                label=v.label,
                            )
                        )
            if not qualities and len(sniff.media_urls) > 1:
                by_h: dict[int, UrlQualityOption] = {}
                for m_u in sniff.media_urls:
                    h = extract_media_resolution_hint(m_u)
                    if h > 0 and h not in by_h:
                        by_h[h] = UrlQualityOption(
                            format_id=m_u,
                            height=h,
                            label=f"{h}p",
                        )
                if by_h:
                    qualities = sorted(by_h.values(), key=lambda q: q.height, reverse=True)[:6]

            return UrlProbeResult(
                url=stream_url,
                title=sniff.title or "video_url",
                qualities=qualities,
                audio_tracks=audio_tracks,
                headers=sniff.headers,
                cookies=sniff.cookies,
                rescued_by_playwright=True,
            )
        if sniff.headers or sniff.cookies:
            return UrlProbeResult(
                url=url,
                title=sniff.title or "video_url.mp4",
                headers=sniff.headers,
                cookies=sniff.cookies,
                rescued_by_playwright=True,
            )
    except ValueError:
        raise
    except Exception as exc:
        logger.debug("Rescate Playwright en probe falló: %s", exc)

    return UrlProbeResult(url=url, title="video_url.mp4")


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


async def _try_multirange_aiohttp(
    url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
    expected_size: int = 0,
    on_progress: DownloadProgressCb | None = None,
    workers: int = _MULTIRANGE_WORKERS,
) -> Path | None:
    """Descarga HTTP en múltiples conexiones Range paralelas para acelerar CDN con tope por socket."""
    if out_path.suffix.lower() in {".html", ".htm", ".txt", ".json", ".xml", ".svg"}:
        return None
    if out_path.is_file() and out_path.stat().st_size > 0:
        return None

    active_proxy = net_guard.get_active_proxy(url)
    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=90)
    connector_kw: dict[str, Any] = {}
    if hasattr(aiohttp, "TCPConnector"):
        with contextlib.suppress(Exception):
            connector_kw["connector"] = aiohttp.TCPConnector(limit=max(8, workers + 2))

    async with aiohttp.ClientSession(timeout=timeout, headers=headers, **connector_kw) as sess:
        if not callable(getattr(sess, "head", None)):
            return None
        cur_url = _validate_external_url(url)
        total = int(expected_size or 0)
        accepts_ranges = False
        for _hop in range(8):
            head_kw: dict[str, Any] = {"headers": headers, "allow_redirects": False}
            if aiohttp_proxy:
                head_kw["proxy"] = aiohttp_proxy
            try:
                async with sess.head(cur_url, **head_kw) as hresp:
                    if hresp.status in (301, 302, 303, 307, 308):
                        loc = hresp.headers.get("Location") or hresp.headers.get("location")
                        if not loc:
                            return None
                        cur_url = _validate_external_url(urljoin(cur_url, str(loc)))
                        continue
                    if hresp.status >= 400:
                        return None
                    ctype = (
                        hresp.headers.get("Content-Type") or hresp.headers.get("content-type") or ""
                    ).split(";", 1)[0].strip().lower()
                    if ctype in _HTML_CONTENT_TYPES:
                        return None
                    ar = str(hresp.headers.get("Accept-Ranges") or hresp.headers.get("accept-ranges") or "").lower()
                    clen_raw = hresp.headers.get("Content-Length") or hresp.headers.get("content-length") or 0
                    clen = int(clen_raw) if str(clen_raw).isdigit() else 0
                    total = clen or total
                    accepts_ranges = "bytes" in ar
                    break
            except (JobCancelledError, ValueError):
                raise
            except Exception:
                return None

        if not accepts_ranges or total < _MULTIRANGE_MIN_BYTES:
            return None

        ranges: list[tuple[int, int]] = []
        offset = 0
        while offset < total:
            end = min(total - 1, offset + _MULTIRANGE_CHUNK_BYTES - 1)
            ranges.append((offset, end))
            offset = end + 1

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("wb") as fp_init:
            fp_init.truncate(total)

        queue: asyncio.Queue[tuple[int, int] | None] = asyncio.Queue()
        for rng in ranges:
            queue.put_nowait(rng)
        worker_cnt = max(2, min(workers, len(ranges)))
        for _ in range(worker_cnt):
            queue.put_nowait(None)

        done_bytes = 0
        t0 = time.monotonic()
        last_cb = 0.0
        abort_reason: list[Exception] = []

        fp = out_path.open("r+b")
        try:
            async def _range_worker() -> None:
                nonlocal done_bytes, last_cb
                while True:
                    item = await queue.get()
                    if item is None:
                        return
                    start_b, end_b = item
                    if cancel_event.is_set():
                        raise JobCancelledError("Descarga cancelada por el usuario.")
                    for attempt in range(3):
                        if abort_reason:
                            return
                        cur_pos = start_b
                        try:
                            req_hdrs = {**headers, "Range": f"bytes={start_b}-{end_b}"}
                            get_kw: dict[str, Any] = {"headers": req_hdrs, "allow_redirects": False}
                            if aiohttp_proxy:
                                get_kw["proxy"] = aiohttp_proxy
                            async with sess.get(cur_url, **get_kw) as resp:
                                if resp.status != 206:
                                    raise RuntimeError(f"HTTP {resp.status} sin Range 206")
                                first_piece = start_b == 0
                                async for chunk in resp.content.iter_chunked(256 * 1024):
                                    if cancel_event.is_set():
                                        raise JobCancelledError("Descarga cancelada por el usuario.")
                                    if not chunk:
                                        continue
                                    if first_piece:
                                        first_piece = False
                                        if _looks_like_html_bytes(chunk):
                                            raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                                    fp.seek(cur_pos)
                                    fp.write(chunk)
                                    cur_pos += len(chunk)
                                    done_bytes += len(chunk)
                                    now = time.monotonic()
                                    if on_progress and (now - last_cb >= 1.2 or done_bytes >= total):
                                        last_cb = now
                                        await on_progress(min(done_bytes, total), total, done_bytes / max(0.2, now - t0))
                            if cur_pos <= end_b:
                                raise RuntimeError(f"rango incompleto {cur_pos}/{end_b + 1}")
                            break
                        except (JobCancelledError, HtmlInsteadOfFileError) as fatal_exc:
                            abort_reason.append(fatal_exc)
                            raise
                        except Exception as exc:
                            if cur_pos > start_b:
                                done_bytes -= (cur_pos - start_b)
                                start_b = cur_pos
                            if attempt == 2:
                                abort_reason.append(exc)
                                return
                            await asyncio.sleep(0.5 * (attempt + 1))

            await asyncio.gather(*(_range_worker() for _ in range(worker_cnt)))
        finally:
            with contextlib.suppress(OSError):
                fp.close()

        if abort_reason:
            out_path.unlink(missing_ok=True)
            for exc in abort_reason:
                if isinstance(exc, (JobCancelledError, HtmlInsteadOfFileError)):
                    raise exc
            return None
        if out_path.is_file() and out_path.stat().st_size == total:
            if on_progress:
                await on_progress(total, total, total / max(0.2, time.monotonic() - t0))
            return out_path
        out_path.unlink(missing_ok=True)
        return None


async def _stream_direct_http_or_curl(
    url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
    expected_size: int = 0,
    on_progress: DownloadProgressCb | None = None,
) -> Path:
    url = _validate_external_url(url)

    try:
        mr_path = await _try_multirange_aiohttp(
            url, out_path, headers, cancel_event, expected_size, on_progress
        )
        if mr_path is not None:
            return mr_path
    except (JobCancelledError, ValueError, HtmlInsteadOfFileError):
        raise
    except Exception as mr_exc:
        logger.debug("Descarga multirango cayó a flujo continuo (%s)", mr_exc)

    def _parse_total(hdrs: Any, status_code: int, resume_offset: int) -> int:
        cr = str(hdrs.get("Content-Range") or hdrs.get("content-range") or "")
        m_cr = re.search(r"/(\d+)\s*$", cr)
        if m_cr:
            return int(m_cr.group(1))
        raw_clen = hdrs.get("Content-Length") or hdrs.get("content-length") or 0
        clen = int(raw_clen) if str(raw_clen).isdigit() else 0
        if status_code == 206 and resume_offset > 0 and clen > 0:
            return resume_offset + clen
        return clen or expected_size or 0

    active_proxy = net_guard.get_active_proxy(url)
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            sess_kw: dict[str, Any] = {"impersonate": "chrome", "timeout": 0}
            try:
                from curl_cffi.curl import CurlOpt

                sess_kw["curl_options"] = {
                    CurlOpt.CONNECTTIMEOUT: 20,
                    CurlOpt.LOW_SPEED_LIMIT: 1024,
                    CurlOpt.LOW_SPEED_TIME: 120,
                }
            except Exception:
                pass
            async with AsyncSession(**sess_kw) as sess:
                for attempt in range(4):
                    resume_from = out_path.stat().st_size if out_path.is_file() else 0
                    req_headers = dict(headers)
                    if resume_from > 0:
                        req_headers["Range"] = f"bytes={resume_from}-"
                    cur_url = _validate_external_url(url)
                    for _hop in range(8):
                        stream_kw: dict[str, Any] = {"headers": req_headers, "allow_redirects": False}
                        if active_proxy:
                            stream_kw["proxy"] = active_proxy
                        async with sess.stream("GET", cur_url, **stream_kw) as resp:
                            if resp.status_code in (301, 302, 303, 307, 308):
                                loc = resp.headers.get("Location") or resp.headers.get("location")
                                if not loc:
                                    break
                                cur_url = _validate_external_url(urljoin(cur_url, str(loc)))
                                continue
                            if resp.status_code == 416 and resume_from > 0:
                                # Rango fuera del archivo: el parcial ya estaba completo o no es válido.
                                if expected_size and resume_from == expected_size:
                                    return out_path
                                out_path.unlink(missing_ok=True)
                                cur_url = "__RETRY__"
                                break
                            if resp.status_code >= 400:
                                cur_url = ""
                                break
                            resp_ctype = (
                                resp.headers.get("Content-Type") or resp.headers.get("content-type") or ""
                            ).split(";", 1)[0].strip().lower()
                            check_magic = out_path.suffix.lower() not in {".html", ".htm", ".txt", ".json", ".xml", ".svg"}
                            if resp_ctype in _HTML_CONTENT_TYPES and out_path.suffix.lower() not in {".html", ".htm"}:
                                raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                            if resp.status_code == 200:
                                mode = "wb"
                                done = 0
                            else:
                                mode = "ab" if resume_from > 0 else "wb"
                                done = resume_from if mode == "ab" else 0
                            total = _parse_total(resp.headers, resp.status_code, done)
                            t0 = time.monotonic()
                            last_cb = 0.0
                            first_chunk = done == 0
                            with out_path.open(mode) as fp:
                                async for chunk in resp.aiter_content(chunk_size=256 * 1024):
                                    if cancel_event.is_set():
                                        raise JobCancelledError("Descarga cancelada por el usuario.")
                                    if not chunk:
                                        continue
                                    if first_chunk:
                                        first_chunk = False
                                        if check_magic and _looks_like_html_bytes(chunk):
                                            fp.close()
                                            out_path.unlink(missing_ok=True)
                                            raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                                    fp.write(chunk)
                                    done += len(chunk)
                                    now = time.monotonic()
                                    if on_progress and (now - last_cb >= 1.5 or (total > 0 and done >= total)):
                                        last_cb = now
                                        await on_progress(done, total, done / max(0.2, now - t0))
                            if total > 0 and done < total:
                                if attempt < 3:
                                    logger.warning(
                                        "Descarga curl_cffi incompleta (%d de %d), reintentando (%d/3)...",
                                        done, total, attempt + 1,
                                    )
                                    cur_url = "__RETRY__"
                                    break
                                raise RuntimeError(f"descarga incompleta: {done} de {total}")
                            if out_path.is_file() and out_path.stat().st_size > 0:
                                return out_path
                            cur_url = ""
                            break
                    if cur_url == "__RETRY__":
                        continue
                    if not cur_url:
                        break
        except (JobCancelledError, ValueError, HtmlInsteadOfFileError):
            raise
        except Exception as exc:
            logger.debug("curl_cffi stream fallback a aiohttp (%s)", exc)

    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=120)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as sess:
        for attempt in range(4):
            resume_from = out_path.stat().st_size if out_path.is_file() else 0
            req_headers = dict(headers)
            if resume_from > 0:
                req_headers["Range"] = f"bytes={resume_from}-"
            cur_url = _validate_external_url(url)
            retry_attempt = False
            for _hop in range(8):
                get_kw: dict[str, Any] = {"headers": req_headers, "allow_redirects": False}
                if aiohttp_proxy:
                    get_kw["proxy"] = aiohttp_proxy
                async with sess.get(cur_url, **get_kw) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location") or resp.headers.get("location")
                        if not loc:
                            raise RuntimeError("Redirección HTTP sin cabecera Location.")
                        cur_url = _validate_external_url(urljoin(cur_url, str(loc)))
                        continue
                    if resp.status == 416 and resume_from > 0:
                        if expected_size and resume_from == expected_size:
                            return out_path
                        out_path.unlink(missing_ok=True)
                        retry_attempt = True
                        break
                    if resp.status >= 400:
                        raise RuntimeError(f"Error HTTP {resp.status} al descargar enlace.")
                    resp_ctype = (
                        resp.headers.get("Content-Type") or resp.headers.get("content-type") or ""
                    ).split(";", 1)[0].strip().lower()
                    check_magic = out_path.suffix.lower() not in {".html", ".htm", ".txt", ".json", ".xml", ".svg"}
                    if resp_ctype in _HTML_CONTENT_TYPES and out_path.suffix.lower() not in {".html", ".htm"}:
                        raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                    if resp.status == 200:
                        mode = "wb"
                        done = 0
                    elif resp.status == 206:
                        mode = "ab" if resume_from > 0 else "wb"
                        done = resume_from if mode == "ab" else 0
                    else:
                        mode = "wb"
                        done = 0
                    total = _parse_total(resp.headers, resp.status, done)
                    t0 = time.monotonic()
                    last_cb = 0.0
                    first_chunk = done == 0
                    with out_path.open(mode) as fp:
                        async for chunk in resp.content.iter_chunked(256 * 1024):
                            if cancel_event.is_set():
                                raise JobCancelledError("Descarga cancelada por el usuario.")
                            if not chunk:
                                continue
                            if first_chunk:
                                first_chunk = False
                                if check_magic and _looks_like_html_bytes(chunk):
                                    fp.close()
                                    out_path.unlink(missing_ok=True)
                                    raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                            fp.write(chunk)
                            done += len(chunk)
                            now = time.monotonic()
                            if on_progress and (now - last_cb >= 1.5 or (total > 0 and done >= total)):
                                last_cb = now
                                speed = done / max(0.2, now - t0)
                                await on_progress(done, total, speed)
                    if total > 0 and done < total:
                        if attempt < 3:
                            logger.warning(
                                "Descarga HTTP incompleta (%d de %d), reintentando con Range (%d/3)...",
                                done, total, attempt + 1,
                            )
                            retry_attempt = True
                            break
                        raise RuntimeError(f"descarga incompleta: {done} de {total}")
                    return out_path
            if retry_attempt:
                continue
            raise RuntimeError("Demasiadas redirecciones HTTP al descargar enlace.")
    return out_path


async def _run_ytdlp_download(
    ytdlp: str,
    url: str,
    dest_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None,
    extra_headers: dict[str, str],
    cookies_file: Path | None = None,
    impersonate: bool = False,
    on_progress: DownloadProgressCb | None = None,
    audio_lang: str | None = None,
) -> tuple[int, Path | None, str]:
    url = _validate_external_url(url)
    safe_lang = re.sub(r"[^a-zA-Z0-9_-]", "", audio_lang or "")
    h_filt = f"[height<={max_height}]" if max_height else ""
    base_filt = f"[format_id!^=?timeline][format_note!=?Timeline]{h_filt}"
    if safe_lang:
        fmt_arg = (
            f"bv*{base_filt}+ba[language^={safe_lang}]/"
            f"bv*{base_filt}+ba/"
            f"b{base_filt}/"
            "best[format_id!^=?timeline][format_note!=?Timeline]"
        )
    else:
        fmt_arg = (
            f"bv*{base_filt}+ba/"
            f"b{base_filt}/"
            "best[format_id!^=?timeline][format_note!=?Timeline]"
        )
    out_tpl = str(dest_dir / "%(title).80s.%(ext)s")
    low_u = url.lower()
    is_segmented = any(tok in low_u for tok in (".m3u8", ".mpd"))
    active_proxy = net_guard.get_active_proxy(url)

    def _build_cmd(use_fast_flags: bool) -> list[str]:
        cmd = [
            *_split_ytdlp_cmd(ytdlp),
            "-f", fmt_arg,
            "-S", "res,fps,vcodec:vp9",
            "--merge-output-format", "webm/mp4",
        ]
        if use_fast_flags:
            cmd.extend(["--concurrent-fragments", "8"])
            if not is_segmented:
                cmd.extend(["--http-chunk-size", "10M"])
        cmd.extend([
            "--retries", "5",
            "--fragment-retries", "8",
            "--socket-timeout", "25",
            "--buffer-size", "64K",
            "--newline",
            "--no-playlist",
            "-o", out_tpl,
        ])
        if impersonate:
            cmd.extend(["--impersonate", "chrome"])
        if cookies_file and cookies_file.is_file():
            cmd.extend(["--cookies", str(cookies_file)])
        if active_proxy:
            cmd.extend(["--proxy", active_proxy])
        for hk, hv in extra_headers.items():
            if hk.lower() != "cookie":
                cmd.extend(["--add-header", f"{hk}:{hv}"])
        cmd.append(url)
        return cmd

    async def _exec_ytdlp(use_fast_flags: bool) -> tuple[int, Path | None, list[str]]:
        cmd = _build_cmd(use_fast_flags)
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        last_cb = 0.0
        tail_lines: list[str] = []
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
            if line:
                tail_lines.append(line)
                if len(tail_lines) > 20:
                    tail_lines.pop(0)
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
        if rc == 0:
            files = sorted(
                (p for p in dest_dir.iterdir() if p.is_file() and p.name != "cookies.txt"),
                key=lambda p: p.stat().st_size,
                reverse=True,
            )
            if files and files[0].stat().st_size > 0:
                return 0, files[0], tail_lines
        return rc or 1, None, tail_lines

    rc, file_out, tail_lines = await _exec_ytdlp(use_fast_flags=True)
    if rc == 0 and file_out is not None:
        return 0, file_out, "\n".join(tail_lines[-5:])

    err_txt = "\n".join(tail_lines[-6:])
    low_err = err_txt.lower()
    is_meta_403 = (not impersonate) and ("403" in low_err) and any(
        tok in low_err
        for tok in (
            "downloading webpage",
            "downloading json metadata",
            "unable to download webpage",
            "unable to download json metadata",
        )
    )
    skip_compat_retry = (
        not tail_lines
        or is_meta_403
        or any(tok in low_err for tok in ("unsupported url", "no such option", "http error 404"))
    )
    if not skip_compat_retry:
        logger.info(
            "yt-dlp falló en modo acelerado (%s); reintentando en modo compatible...",
            url.split("?", 1)[0][:80],
        )
        with contextlib.suppress(OSError):
            for tmp_f in dest_dir.iterdir():
                if tmp_f.is_file() and tmp_f.suffix.lower() in {".part", ".ytdl", ".frag"}:
                    tmp_f.unlink(missing_ok=True)
        rc2, file_out2, tail2 = await _exec_ytdlp(use_fast_flags=False)
        if rc2 == 0 and file_out2 is not None:
            return 0, file_out2, "\n".join(tail2[-5:])
        if tail2:
            return rc2, None, "\n".join(tail2[-6:])

    return rc, None, err_txt


async def _resolve_hls_variant_for_height(
    stream_url: str,
    headers: dict[str, str],
    max_height: int | None,
) -> str:
    """Selecciona la variante HLS nativa <= max_height o la mejor nativa disponible sin recodificar."""
    if ".m3u8" not in stream_url.lower():
        return stream_url
    try:
        m3u8_txt = await _fetch_text_resilient(stream_url, headers)
        variants = parse_hls_master_text(m3u8_txt, stream_url)
        with_height = [v for v in variants if v.height > 0]
        if not with_height:
            if variants:
                best_bw = max(variants, key=lambda v: v.bandwidth)
                logger.info("Variante HLS sin etiqueta de altura, seleccionada por ancho de banda (%d kbps): %s", best_bw.bandwidth // 1000, best_bw.url[:80])
                return best_bw.url
            return stream_url

        if max_height and max_height > 0:
            fitting = [v for v in with_height if v.height <= max_height]
            if fitting:
                chosen = max(fitting, key=lambda v: (v.height, v.bandwidth))
                logger.info("Variante HLS seleccionada (%dp para tope %dp): %s", chosen.height, max_height, chosen.url[:80])
                return chosen.url
            best_native = max(with_height, key=lambda v: (v.height, v.bandwidth))
            logger.info("Sin variante <=%dp en HLS; usando mejor nativa (%dp) sin recodificar.", max_height, best_native.height)
            return best_native.url
        else:
            # max_height <= 0 o None -> Selección de MÁXIMA resolución nativa
            best_native = max(with_height, key=lambda v: (v.height, v.bandwidth))
            logger.info("Máxima resolución HLS seleccionada (%dp, %d kbps): %s", best_native.height, best_native.bandwidth // 1000, best_native.url[:80])
            return best_native.url
    except Exception as exc:
        logger.debug("No se pudo seleccionar variante HLS para %s: %s", max_height, exc)
        return stream_url


async def _ffmpeg_stream_copy_download(
    stream_url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
) -> Path | None:
    header_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if v)
    parsed_u = urlparse(stream_url)
    low_u = stream_url.lower()
    low_path = (parsed_u.path or "").lower()
    is_m3u8 = ".m3u8" in low_u or ".m3u8" in low_path
    is_hls_like = is_m3u8 or ".tar" in low_path or "r_file=" in low_u or "master.txt" in low_u or "playlist" in low_path

    async def _run_ff(*, allow_picky_off: bool = False, use_aac_bsf: bool = True) -> tuple[int, str]:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        if header_lines:
            cmd.extend(["-headers", header_lines])
        if is_hls_like:
            if not is_m3u8:
                cmd.extend(["-f", "hls"])
            cmd.extend(["-allowed_extensions", "ALL"])
            if allow_picky_off:
                cmd.extend(["-extension_picky", "0"])
        cmd.extend(["-i", stream_url, "-c", "copy"])
        if use_aac_bsf:
            cmd.extend(["-bsf:a", "aac_adtstoasc"])
        cmd.append(str(out_path))

        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        comm_task = asyncio.ensure_future(proc.communicate())
        try:
            while not comm_task.done():
                if cancel_event.is_set():
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    comm_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await comm_task
                    await proc.wait()
                    raise JobCancelledError("Descarga cancelada por el usuario.")
                await asyncio.wait({comm_task}, timeout=1.5)
            _out_b, err_b = await comm_task
            err_s = (err_b or b"").decode("utf-8", errors="replace").strip()
            return int(proc.returncode or 0), err_s
        except BaseException:
            if not comm_task.done():
                comm_task.cancel()
            raise

    rc, err_txt = await _run_ff(allow_picky_off=False, use_aac_bsf=True)
    if rc != 0:
        low_err = err_txt.lower()
        if is_hls_like and ("extension_picky" in low_err or "allowed_extensions" in low_err or "common multimedia extension" in low_err):
            out_path.unlink(missing_ok=True)
            rc, err_txt = await _run_ff(allow_picky_off=True, use_aac_bsf=True)
        if rc != 0 and ("aac_adtstoasc" in err_txt.lower() or "bitstream" in err_txt.lower()):
            out_path.unlink(missing_ok=True)
            rc, err_txt = await _run_ff(allow_picky_off=is_hls_like, use_aac_bsf=False)

    if rc == 0 and out_path.is_file() and out_path.stat().st_size > 0:
        return out_path
    out_path.unlink(missing_ok=True)
    if err_txt:
        err_tail = " | ".join(ln.strip() for ln in err_txt.splitlines() if ln.strip())[-240:]
        logger.warning("ffmpeg stream copy falló (%s): %s", stream_url.split("?", 1)[0][:80], err_tail)
    return None


async def _sort_candidates_by_resolution_and_size(
    candidates: list[str],
    max_height: int | None,
    headers: dict[str, str],
) -> list[str]:
    """Ordena los candidatos multimedia priorizando la mayor resolución permitida (o máxima nativa) y mayor bitrate/tamaño."""
    if not candidates:
        return []
    if len(candidates) == 1:
        return list(candidates)

    meta: list[dict[str, Any]] = []
    head_tasks = []

    async def _probe_len(cand_url: str, idx: int) -> tuple[int, int]:
        low = cand_url.lower()
        if any(ext in low for ext in (".mp4", ".webm", ".mkv", ".mov")):
            try:
                ok, clen, _ = await asyncio.wait_for(_head_direct_url(cand_url, headers), timeout=4.5)
                if ok and clen > 0:
                    return (idx, clen)
            except Exception:
                pass
        return (idx, 0)

    for i, c in enumerate(candidates):
        low = c.lower()
        is_m3u8 = ".m3u8" in low
        is_master = is_m3u8 and ("master" in low or "playlist" in low)
        is_preview = any(tok in low for tok in ("timeline", "storyboard", "sprite", "/preview"))
        h_hint = extract_media_resolution_hint(c)
        meta.append({
            "url": c,
            "is_m3u8": is_m3u8,
            "is_master": is_master,
            "is_preview": is_preview,
            "height": h_hint,
            "size": 0,
        })
        head_tasks.append(_probe_len(c, i))

    try:
        results = await asyncio.gather(*head_tasks, return_exceptions=True)
        for res in results:
            if isinstance(res, tuple):
                idx, clen = res
                meta[idx]["size"] = clen
    except Exception:
        pass

    def _sort_key(item: dict[str, Any]) -> tuple[int, int, int]:
        if item["is_preview"]:
            return (9, 0, 0)
        is_master = item["is_master"]
        is_m3u8 = item["is_m3u8"]
        h = item["height"]
        sz = item["size"]

        if not max_height or max_height <= 0:
            if is_master:
                return (0, 0, 0)
            if h >= 720:
                return (1, -h, -sz)
            if is_m3u8 and h == 0:
                return (2, 0, 0)
            if h == 0:
                return (3, 0, -sz)
            return (4, -h, -sz)
        else:
            if is_master:
                return (0, 0, 0)
            hd_floor = min(720, max_height)
            if hd_floor <= h <= max_height:
                return (1, -h, -sz)
            if is_m3u8 and h == 0:
                return (2, 0, 0)
            if h == 0:
                return (3, 0, -sz)
            if 0 < h <= max_height:
                return (4, -h, -sz)
            return (5, h, -sz)

    meta.sort(key=_sort_key)
    return [m["url"] for m in meta]


async def download_from_url(
    url: str,
    dest_dir: Path,
    bin_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None = None,
    filename_hint: str = "",
    headers: dict[str, str] | None = None,
    cookies: list[dict[str, Any]] | None = None,
    on_progress: DownloadProgressCb | None = None,
    audio_lang: str | None = None,
) -> Path:
    """Descarga archivo directo o vía yt-dlp con rescate automático curl-cffi + Playwright Chromium."""
    url = _validate_external_url(url)
    dest_dir.mkdir(parents=True, exist_ok=True)
    extra_headers = {"User-Agent": _UA, **(headers or {})}
    if filename_hint == LEECH_PLACEHOLDER_NAME:
        filename_hint = ""

    if is_mega_url(url):
        # Mega entrega contenido cifrado: se descifra en streaming (con reanudación) en mega_dl.
        return await download_mega_url(url, dest_dir, cancel_event, on_progress, bin_dir)

    site_handler = get_site_handler(url)
    if site_handler is not None and getattr(site_handler, "handles_download", True):
        try:
            site_opts = await site_handler.get_options(url, bin_dir=bin_dir)
        except Exception as exc:
            logger.warning(
                "SiteHandler %s falló en descarga (%s): %s",
                site_handler.name or type(site_handler).__name__,
                url[:80],
                exc,
            )
            site_opts = []
        if site_opts:
            return await _download_with_site_handler(
                site_handler=site_handler,
                site_opts=site_opts,
                dest_dir=dest_dir,
                bin_dir=bin_dir,
                cancel_event=cancel_event,
                max_height=max_height,
                filename_hint=filename_hint,
                extra_headers=extra_headers,
                on_progress=on_progress,
                audio_lang=audio_lang,
            )

    def _apply_curated_filename(downloaded: Path, post_title: str, hint: str = "") -> Path:
        raw_pref = hint if (hint and hint != LEECH_PLACEHOLDER_NAME) else post_title
        if not raw_pref:
            return downloaded
        pref_stem = Path(raw_pref).stem if Path(raw_pref).suffix.lower() in (_VIDEO_OR_AUDIO_EXTS | _NON_VIDEO_EXTS) else raw_pref
        norm_stem = pref_stem.replace(": ", " - ").replace(":", " -")
        clean_stem = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in norm_stem).strip(" .")[:110].strip(" .")
        if not clean_stem:
            return downloaded
        real_ext = downloaded.suffix.lower() or ".mp4"
        target_p = dest_dir / f"{clean_stem}{real_ext}"
        if downloaded == target_p:
            return downloaded
        try:
            downloaded.replace(target_p)
            return target_p
        except OSError:
            return downloaded

    def _match_ccv_folder_node(nodes: list[Any], post_obj: Any, hint: str) -> Any | None:
        if not nodes:
            return None
        if len(nodes) == 1:
            return nodes[0]
        s_num = int(getattr(post_obj, "season_number", 0) or 0)
        e_num = int(getattr(post_obj, "episode_number", 0) or 0)
        if e_num <= 0:
            m_hint = re.search(r"[sStT]\s*0*(\d{1,2})\s*[eE]\s*0*(\d{1,3})", f"{hint} {getattr(post_obj, 'slug', '')}")
            if m_hint:
                s_num = int(m_hint.group(1))
                e_num = int(m_hint.group(2))
        if e_num <= 0:
            return None

        vid_exts = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm"}
        scored: list[tuple[int, Any]] = []
        for nd in nodes:
            name = str(getattr(nd, "name", "") or "")
            rel = str(getattr(nd, "rel_path", "") or name)
            low_name = name.lower()
            low_rel = rel.lower()
            if any(bad in low_name for bad in ("sample", "trailer")) or low_name.endswith((".txt", ".nfo", ".url", ".srt")):
                continue
            sc = 0
            if s_num > 0 and (
                re.search(rf"[sStT]\s*0*{s_num}\s*[eE]\s*0*{e_num}(?:\D|$)", low_rel)
                or re.search(rf"(?:^|\D)0*{s_num}\s*[xX×]\s*0*{e_num}(?:\D|$)", low_rel)
            ):
                sc = 100
            elif re.search(rf"(?:^|\D)(?:cap|capitulo|capítulo|ep|episodio|episode|e)[\s._-]*0*{e_num}(?:\D|$)", low_name):
                sc = 60
            elif re.search(rf"(?:^|[\s._-])0*{e_num}(?:[\s._-]|$)", Path(low_name).stem):
                sc = 45
            if sc <= 0:
                continue
            if Path(low_name).suffix in vid_exts:
                sc += 15
            scored.append((sc, nd))
        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            # Empate exacto entre varios archivos para el mismo episodio -> evitar bajar el equivocado
            return None
        return scored[0][1]

    if is_compucalitv_url(url):
        ccv_post = await fetch_compucalitv_post(url)
        if ccv_post is not None:
            if (
                ccv_post.post_type in {"tvshows", "animes"}
                and ccv_post.episodes
                and not ccv_post.downloads
                and not ccv_post.player_sources
            ):
                raise RuntimeError(
                    f"'{ccv_post.title}' es una serie con {len(ccv_post.episodes)} capítulo(s). "
                    "Envía el enlace en el chat o ábrela desde /buscar para elegir temporada y episodios."
                )
            filename_hint = filename_hint or f"{ccv_post.title}.mp4"
            embeds, host_urls, magnet_urls = rank_compucalitv_sources(ccv_post, max_height=max_height)
            host_urls = sort_urls_by_host_health(host_urls)
            ytdlp_ccv = await asyncio.to_thread(ensure_ytdlp, bin_dir)
            ccv_errs: list[str] = []

            async def _try_ccv_embed(embed_u: str) -> Path | None:
                emb_hdrs = {**extra_headers, "Referer": ccv_post.url}
                if ytdlp_ccv:
                    for imp in (False, True) if has_curl_cffi() else (False,):
                        rc_e, f_e, err_e = await _run_ytdlp_download(
                            ytdlp_ccv,
                            embed_u,
                            dest_dir,
                            cancel_event,
                            max_height,
                            emb_hdrs,
                            impersonate=imp,
                            on_progress=on_progress,
                            audio_lang=audio_lang,
                        )
                        if rc_e == 0 and f_e is not None:
                            return f_e
                        if err_e:
                            ccv_errs.append(err_e.splitlines()[-1][:120])
                try:
                    inner = await sniff_web_media(embed_u, bin_dir=bin_dir, timeout_sec=26.0)
                    inner_hdrs = {**emb_hdrs, **inner.headers, "Referer": embed_u}
                    inner_ck = write_netscape_cookies(inner.cookies, dest_dir / "cookies_ccv.txt")
                    sorted_inner = await _sort_candidates_by_resolution_and_size(
                        inner.media_urls, max_height=max_height, headers=inner_hdrs
                    )
                    for m_u in sorted_inner[:4]:
                        m_u = _validate_external_url(m_u)
                        if ytdlp_ccv:
                            rc_m, f_m, _ = await _run_ytdlp_download(
                                ytdlp_ccv,
                                m_u,
                                dest_dir,
                                cancel_event,
                                max_height,
                                inner_hdrs,
                                cookies_file=inner_ck,
                                on_progress=on_progress,
                                audio_lang=audio_lang,
                            )
                            if rc_m == 0 and f_m is not None:
                                return f_m
                        resolved_m = _validate_external_url(
                            await _resolve_hls_variant_for_height(m_u, inner_hdrs, max_height)
                        )
                        ff_m = await _ffmpeg_stream_copy_download(
                            resolved_m,
                            dest_dir / f"{Path(filename_hint).stem or 'pelicula'}.mp4",
                            inner_hdrs,
                            cancel_event,
                        )
                        if ff_m is not None:
                            return ff_m
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    ccv_errs.append(str(exc)[:120])
                return None

            async def _try_ccv_host(host_u: str) -> Path | None:
                try:
                    if is_mega_url(host_u):
                        safe_mega_u = _validate_external_url(host_u)
                        parsed_m = parse_mega_url(safe_mega_u)
                        if parsed_m.kind == "folder" and not parsed_m.sub_id:
                            listing = await probe_mega(safe_mega_u, bin_dir)
                            matched_node = _match_ccv_folder_node(listing.nodes, ccv_post, filename_hint)
                            if matched_node is None:
                                return None
                            clean_nd_name = "".join(
                                c if c.isalnum() or c in " -_.()[]" else "_" for c in (matched_node.name or "episodio.mkv")
                            ).strip(" .") or "episodio.mkv"
                            async with MegaClient(bin_dir=bin_dir) as cli:
                                return await cli.download_node(
                                    matched_node, dest_dir / clean_nd_name, cancel_event, on_progress
                                )
                        return await download_mega_url(
                            safe_mega_u, dest_dir, cancel_event, on_progress, bin_dir
                        )
                    resolved = await resolve_host_link(_validate_external_url(host_u))
                    if not resolved:
                        return None
                    direct = _validate_external_url(resolved.direct_url)
                    h_hdrs = {**extra_headers, **resolved.headers}
                    out_fn = resolved.filename or filename_hint or "compucalitv.mkv"
                    out_fn = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in out_fn).strip(" .") or "compucalitv.mkv"
                    return await _stream_direct_http_or_curl(
                        direct, dest_dir / out_fn, h_hdrs, cancel_event, resolved.size_bytes, on_progress
                    )
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    ccv_errs.append(str(exc)[:120])
                    return None

            async def _try_ccv_magnet(mag_u: str) -> Path | None:
                try:
                    def _free_b() -> int:
                        return max(0, int(shutil.disk_usage(dest_dir).free) - 512 * 1024 * 1024)

                    tor_res = await download_torrent_or_magnet(
                        mag_u,
                        dest_dir / "torrent_ccv",
                        _free_b,
                        cancel_event=cancel_event,
                    )
                    if tor_res.files:
                        return tor_res.files[0]
                except JobCancelledError:
                    raise
                except Exception as exc:
                    ccv_errs.append(str(exc)[:120])
                return None

            prefer_high_dl = bool((max_height and max_height >= 1440) or not embeds)
            if prefer_high_dl:
                for h_u in host_urls[:4]:
                    res = await _try_ccv_host(h_u)
                    if res is not None:
                        return _apply_curated_filename(res, ccv_post.title, filename_hint)
                for e_u in embeds[:4]:
                    res = await _try_ccv_embed(e_u)
                    if res is not None:
                        return _apply_curated_filename(res, ccv_post.title, filename_hint)
            else:
                for e_u in embeds[:4]:
                    res = await _try_ccv_embed(e_u)
                    if res is not None:
                        return _apply_curated_filename(res, ccv_post.title, filename_hint)
                for h_u in host_urls[:4]:
                    res = await _try_ccv_host(h_u)
                    if res is not None:
                        return _apply_curated_filename(res, ccv_post.title, filename_hint)

            for mag_u in magnet_urls[:2]:
                res = await _try_ccv_magnet(mag_u)
                if res is not None:
                    return _apply_curated_filename(res, ccv_post.title, filename_hint)

            tail_ccv = ccv_errs[-1] if ccv_errs else "sin fuentes disponibles"
            raise RuntimeError(f"No se pudo descargar '{ccv_post.title}' desde CompucaliTV ({tail_ccv}).")

    if is_animeyt_url(url):
        ayt_post = await fetch_animeyt_post(url)
        if ayt_post is not None:
            filename_hint = filename_hint or f"{ayt_post.title}.mp4"
            embeds, host_urls, _ = rank_animeyt_sources(
                ayt_post,
                max_height=max_height,
                audio_lang=audio_lang,
            )
            host_urls = sort_urls_by_host_health(host_urls)
            ytdlp_ayt = await asyncio.to_thread(ensure_ytdlp, bin_dir)
            ayt_errs: list[str] = []

            async def _try_ayt_sniff_target(target_u: str, referer_u: str) -> Path | None:
                try:
                    inner = await sniff_web_media(target_u, bin_dir=bin_dir, timeout_sec=28.0)
                    inner_hdrs = {**extra_headers, **inner.headers, "Referer": referer_u}
                    inner_ck = write_netscape_cookies(inner.cookies, dest_dir / "cookies_ayt.txt") if inner.cookies else None
                    sorted_inner = await _sort_candidates_by_resolution_and_size(
                        inner.media_urls, max_height=max_height, headers=inner_hdrs
                    )
                    for m_u in sorted_inner[:4]:
                        m_u = _validate_external_url(m_u)
                        if ytdlp_ayt:
                            rc_m, f_m, err_m = await _run_ytdlp_download(
                                ytdlp_ayt,
                                m_u,
                                dest_dir,
                                cancel_event,
                                max_height,
                                inner_hdrs,
                                cookies_file=inner_ck,
                                on_progress=on_progress,
                                audio_lang=audio_lang,
                            )
                            if rc_m == 0 and f_m is not None:
                                return f_m
                            if err_m:
                                ayt_errs.append(err_m.splitlines()[-1][:120])
                        resolved_m = _validate_external_url(
                            await _resolve_hls_variant_for_height(m_u, inner_hdrs, max_height)
                        )
                        ff_m = await _ffmpeg_stream_copy_download(
                            resolved_m,
                            dest_dir / f"{Path(filename_hint).stem or 'anime'}.mp4",
                            inner_hdrs,
                            cancel_event,
                        )
                        if ff_m is not None:
                            return ff_m
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    ayt_errs.append(str(exc)[:120])
                return None

            async def _try_ayt_embed(embed_u: str) -> Path | None:
                if is_mega_url(embed_u):
                    mega_u = re.sub(r"/embed/", "/file/", embed_u, count=1)
                    try:
                        return await download_mega_url(
                            _validate_external_url(mega_u), dest_dir, cancel_event, on_progress, bin_dir
                        )
                    except (JobCancelledError, ValueError):
                        raise
                    except Exception as exc:
                        ayt_errs.append(str(exc)[:120])
                        return None
                emb_hdrs = {**extra_headers, "Referer": ayt_post.url}
                if ytdlp_ayt:
                    for imp in (False, True) if has_curl_cffi() else (False,):
                        rc_e, f_e, err_e = await _run_ytdlp_download(
                            ytdlp_ayt,
                            embed_u,
                            dest_dir,
                            cancel_event,
                            max_height,
                            emb_hdrs,
                            impersonate=imp,
                            on_progress=on_progress,
                            audio_lang=audio_lang,
                        )
                        if rc_e == 0 and f_e is not None:
                            return f_e
                        if err_e:
                            ayt_errs.append(err_e.splitlines()[-1][:120])
                return await _try_ayt_sniff_target(embed_u, embed_u)

            async def _try_ayt_host(host_u: str) -> Path | None:
                try:
                    if is_mega_url(host_u):
                        return await download_mega_url(
                            _validate_external_url(host_u), dest_dir, cancel_event, on_progress, bin_dir
                        )
                    resolved = await resolve_host_link(_validate_external_url(host_u))
                    if not resolved:
                        return None
                    direct = _validate_external_url(resolved.direct_url)
                    h_hdrs = {**extra_headers, **resolved.headers}
                    out_fn = resolved.filename or filename_hint or "animeyt.mkv"
                    out_fn = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in out_fn).strip(" .") or "animeyt.mkv"
                    return await _stream_direct_http_or_curl(
                        direct, dest_dir / out_fn, h_hdrs, cancel_event, resolved.size_bytes, on_progress
                    )
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    ayt_errs.append(str(exc)[:120])
                    return None

            for h_u in host_urls[:6]:
                res = await _try_ayt_host(h_u)
                if res is not None:
                    return _apply_curated_filename(res, ayt_post.title, filename_hint)
            for e_u in embeds[:6]:
                res = await _try_ayt_embed(e_u)
                if res is not None:
                    return _apply_curated_filename(res, ayt_post.title, filename_hint)

            # Rescate con Chromium directo sobre la página de AnimeYT si no hubo fuentes previas o todas fallaron
            page_sniff_res = await _try_ayt_sniff_target(ayt_post.url, ayt_post.url)
            if page_sniff_res is not None:
                return _apply_curated_filename(page_sniff_res, ayt_post.title, filename_hint)

            tail_ayt = ayt_errs[-1] if ayt_errs else "sin fuentes disponibles"
            raise RuntimeError(f"No se pudo descargar '{ayt_post.title}' desde AnimeYT ({tail_ayt}).")

    orig_url = url
    host = identify_file_host(url)
    host_expected_size = 0
    caller_cookie = str((headers or {}).get("Cookie") or "")
    if host:
        ext_res = await resolve_host_link(url)
        if ext_res:
            url = _validate_external_url(ext_res.direct_url)
            filename_hint = ext_res.filename or filename_hint
            host_expected_size = int(ext_res.size_bytes or 0)
            if (
                host == "gofile"
                and url == orig_url
                and "accounttoken=" in caller_cookie.lower()
            ):
                for hk, hv in ext_res.headers.items():
                    if hk.lower() != "cookie":
                        extra_headers[hk] = hv
            else:
                extra_headers.update(ext_res.headers)

    safe_name = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in (filename_hint or "download.mp4")).strip(" .") or "download.mp4"
    cookies_file = write_netscape_cookies(cookies or [], dest_dir / "cookies.txt") if cookies else None

    is_direct, expected_size, head_name = await _head_direct_url(url, extra_headers)
    if is_direct or host or is_non_video_file(filename_hint or head_name, url):
        fallback_url_name = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1])
        final_name = "".join(
            c if c.isalnum() or c in " -_.()[]" else "_"
            for c in (filename_hint or head_name or fallback_url_name or "download.mp4")
        ).strip(" .") or "download.mp4"
        out_file = dest_dir / final_name
        try:
            return await _stream_direct_http_or_curl(
                url, out_file, extra_headers, cancel_event, expected_size or host_expected_size, on_progress
            )
        except (HtmlInsteadOfFileError, RuntimeError) as gf_exc:
            low_err = str(gf_exc).lower()
            is_gofile_html_or_auth = (
                host == "gofile"
                and (
                    isinstance(gf_exc, HtmlInsteadOfFileError)
                    or "error http 401" in low_err
                    or "error http 403" in low_err
                )
            )
            if not is_gofile_html_or_auth:
                raise
            logger.warning("GoFile devolvió HTML/auth en descarga directa; renovando sesión y reintentando (%s)...", orig_url[:80])
            out_file.unlink(missing_ok=True)
            invalidate_gofile_cache(orig_url)
            try:
                refreshed = await resolve_host_link(orig_url)
                if refreshed:
                    ref_url = _validate_external_url(refreshed.direct_url)
                    ref_headers = {**extra_headers, **refreshed.headers}
                    ref_size = int(refreshed.size_bytes or expected_size or host_expected_size or 0)
                    return await _stream_direct_http_or_curl(
                        ref_url, out_file, ref_headers, cancel_event, ref_size, on_progress
                    )
            except (JobCancelledError, ValueError):
                raise
            except Exception as retry_exc:
                logger.warning("GoFile reintento tras renovar token falló (%s): %s", orig_url[:80], retry_exc)
                gf_exc = retry_exc
            if "/d/" in orig_url.lower():
                out_file.unlink(missing_ok=True)
                from core.gofile_browser import download_gofile_via_browser

                return await download_gofile_via_browser(
                    orig_url,
                    out_file,
                    bin_dir=bin_dir,
                    cancel_event=cancel_event,
                )
            raise gf_exc

    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    last_err = ""
    if ytdlp:
        rc, file_out, err_log = await _run_ytdlp_download(
            ytdlp,
            url,
            dest_dir,
            cancel_event,
            max_height,
            extra_headers,
            cookies_file=cookies_file,
            impersonate=False,
            on_progress=on_progress,
            audio_lang=audio_lang,
        )
        if rc == 0 and file_out is not None:
            return file_out
        last_err = err_log

        # Reintento 2: yt-dlp con TLS browser impersonation (curl-cffi) ante HTTP 403
        if await asyncio.to_thread(ensure_curl_cffi, bin_dir):
            logger.info("Reintentando descarga yt-dlp con --impersonate chrome para %s...", url[:80])
            rc_imp, file_imp, err_imp = await _run_ytdlp_download(
                ytdlp,
                url,
                dest_dir,
                cancel_event,
                max_height,
                extra_headers,
                cookies_file=cookies_file,
                impersonate=True,
                on_progress=on_progress,
                audio_lang=audio_lang,
            )
            if rc_imp == 0 and file_imp is not None:
                return file_imp
            if err_imp and "no such option" not in err_imp.lower():
                last_err = err_imp

    # Reintento 3: Rescate obligatorio con Playwright Chromium + Multi-Embed + Cookies + FFmpeg fallback
    logger.info("Activando rescate Playwright Chromium para %s...", url[:80])
    sniff = await sniff_web_media(url, bin_dir=bin_dir)
    merged_headers = {**extra_headers, **sniff.headers}
    rescued_cookies = write_netscape_cookies(sniff.cookies, dest_dir / "cookies.txt") or cookies_file

    async def _try_download_candidate(
        cand: str,
        cand_headers: dict[str, str],
        cand_cookies: Path | None,
        allow_ffmpeg_any: bool = False,
    ) -> Path | None:
        nonlocal last_err
        cand = _validate_external_url(cand)
        low = cand.lower()
        if any(ext in low for ext in (".mp4", ".webm")) and ".m3u8" not in low:
            try:
                cand_name = safe_name if safe_name.endswith((".mp4", ".webm")) else f"{Path(safe_name).stem}.mp4"
                return await _stream_direct_http_or_curl(
                    cand, dest_dir / cand_name, cand_headers, cancel_event, 0, on_progress
                )
            except (JobCancelledError, ValueError):
                raise
            except Exception as exc:
                logger.debug("Descarga directa Playwright falló en %s: %s", cand[:60], exc)

        if ytdlp:
            rc_pw, file_pw, err_pw = await _run_ytdlp_download(
                ytdlp,
                cand,
                dest_dir,
                cancel_event,
                max_height,
                cand_headers,
                cookies_file=cand_cookies,
                impersonate=False,
                on_progress=on_progress,
                audio_lang=audio_lang,
            )
            if rc_pw == 0 and file_pw is not None:
                return file_pw
            last_err = err_pw or last_err

            if has_curl_cffi():
                rc_pw2, file_pw2, err_pw2 = await _run_ytdlp_download(
                    ytdlp,
                    cand,
                    dest_dir,
                    cancel_event,
                    max_height,
                    cand_headers,
                    cookies_file=cand_cookies,
                    impersonate=True,
                    on_progress=on_progress,
                    audio_lang=audio_lang,
                )
                if rc_pw2 == 0 and file_pw2 is not None:
                    return file_pw2
                if err_pw2 and "no such option" not in err_pw2.lower():
                    last_err = err_pw2

        if allow_ffmpeg_any or any(ext in low for ext in (".m3u8", ".mpd", ".mp4", ".webm", "master.txt", "playlist")):
            resolved_stream = _validate_external_url(
                await _resolve_hls_variant_for_height(cand, cand_headers, max_height)
            )
            ff_out = await _ffmpeg_stream_copy_download(
                resolved_stream, dest_dir / f"{Path(safe_name).stem}.mp4", cand_headers, cancel_event
            )
            if ff_out is not None:
                return ff_out
        return None

    sorted_media = await _sort_candidates_by_resolution_and_size(
        sniff.media_urls,
        max_height=max_height,
        headers=merged_headers,
    )
    for cand in sorted_media[:6]:
        res = await _try_download_candidate(cand, merged_headers, rescued_cookies, allow_ffmpeg_any=True)
        if res is not None:
            return res

    # Si no hubo stream directo o fallaron, probar cada iframe/embed de servidor (con 2o salto si hace falta)
    for idx, embed_u in enumerate(sniff.embed_urls[:5], start=1):
        logger.info("Probando servidor embed #%d (%s)...", idx, embed_u[:80])
        emb_headers = {**merged_headers, "Referer": url}
        res = await _try_download_candidate(embed_u, emb_headers, rescued_cookies)
        if res is not None:
            return res

        try:
            inner = await sniff_web_media(embed_u, bin_dir=bin_dir, timeout_sec=24.0)
            inner_hdrs = {**emb_headers, **inner.headers, "Referer": embed_u}
            inner_cookies = write_netscape_cookies(inner.cookies, dest_dir / f"cookies_emb_{idx}.txt") or rescued_cookies
            sorted_inner = await _sort_candidates_by_resolution_and_size(
                inner.media_urls,
                max_height=max_height,
                headers=inner_hdrs,
            )
            for inner_cand in sorted_inner[:4]:
                res_inner = await _try_download_candidate(inner_cand, inner_hdrs, inner_cookies, allow_ffmpeg_any=True)
                if res_inner is not None:
                    return res_inner
        except JobCancelledError:
            raise
        except Exception as exc:
            logger.debug("Segundo salto en embed #%d falló: %s", idx, exc)

    if not sniff.media_urls and not sniff.embed_urls:
        res_self = await _try_download_candidate(url, merged_headers, rescued_cookies)
        if res_self is not None:
            return res_self

    detail_tail = last_err.splitlines()[-1][:160] if last_err else "sin streams ni embeds válidos"
    raise RuntimeError(f"No se pudo descargar tras yt-dlp y Playwright ({detail_tail}).")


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
