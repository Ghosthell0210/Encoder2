"""Extractores directos nativos para servidores de archivos populares.

Soporta MediaFire, Pixeldrain, GoFile, Buzzheavier, Google Drive, Dropbox,
Krakenfiles, 1Fichier, Qiwi y Bunkr usando curl-cffi (TLS Chrome) o aiohttp.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import aiohttp

from core.ffmpeg_bootstrap import has_curl_cffi

logger = logging.getLogger("hydrocompress.hosts")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(slots=True)
class ExtractedHostLink:
    host: str
    direct_url: str
    filename: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    size_bytes: int = 0


def identify_file_host(url: str) -> str | None:
    """Identifica si la URL pertenece a un servidor de archivos con extractor propio."""
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]

    mapping = {
        "gofile.io": "gofile",
        "pixeldrain.com": "pixeldrain",
        "pixeldrain.net": "pixeldrain",
        "mediafire.com": "mediafire",
        "buzzheavier.com": "buzzheavier",
        "bzzhr.co": "buzzheavier",
        "fuckingfast.net": "buzzheavier",
        "drive.google.com": "gdrive",
        "docs.google.com": "gdrive",
        "dropbox.com": "dropbox",
        "dl.dropboxusercontent.com": "dropbox",
        "krakenfiles.com": "krakenfiles",
        "1fichier.com": "1fichier",
        "qiwi.gg": "qiwi",
        "bunkr.si": "bunkr",
        "bunkr.cr": "bunkr",
        "bunkr.la": "bunkr",
        "bunkr.ru": "bunkr",
    }
    for domain, label in mapping.items():
        if host == domain or host.endswith(f".{domain}"):
            return label
    return None


async def _http_get_text(url: str, headers: dict[str, str] | None = None) -> tuple[int, str, dict[str, str], str]:
    hdrs = {"User-Agent": _UA, **(headers or {})}
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=25) as sess:
                resp = await sess.get(url, headers=hdrs, allow_redirects=True)
                return resp.status_code, resp.text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)
        except Exception as exc:
            logger.debug("curl_cffi fallback a aiohttp en %s: %s", url[:60], exc)

    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
        async with sess.get(url, allow_redirects=True) as resp:
            text = await resp.text(errors="replace")
            return resp.status, text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)


async def _http_post_json(url: str, headers: dict[str, str] | None = None) -> dict:
    hdrs = {"User-Agent": _UA, **(headers or {})}
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
        async with sess.post(url) as resp:
            return await resp.json(content_type=None)


async def _extract_mediafire(url: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status >= 400:
        raise RuntimeError(f"MediaFire devolvió HTTP {status}.")
    m = re.search(r'href="(https?://download\d+\.mediafire\.com/[^"]+)"', html)
    if not m:
        m = re.search(r'aria-label="Download file"\s+href="([^"]+)"', html)
    if not m:
        raise RuntimeError("No se encontró el enlace directo en la página de MediaFire.")
    direct = m.group(1)
    fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "mediafire_video.mp4"
    return ExtractedHostLink(host="mediafire", direct_url=direct, filename=fname, headers={"Referer": final_url})


async def _extract_pixeldrain(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    m = re.search(r"/(?:u|l)/([A-Za-z0-9]+)", parsed.path)
    if not m:
        raise RuntimeError("URL de Pixeldrain no válida.")
    file_id = m.group(1)
    direct = f"https://pixeldrain.com/api/file/{file_id}?download"
    fname = f"pixeldrain_{file_id}"
    try:
        _, info_txt, _, _ = await _http_get_text(f"https://pixeldrain.com/api/file/{file_id}/info")
        data = json.loads(info_txt)
        if data.get("name"):
            fname = str(data["name"])
        size = int(data.get("size") or 0)
    except Exception:
        size = 0
    return ExtractedHostLink(host="pixeldrain", direct_url=direct, filename=fname, size_bytes=size)


async def _extract_gofile(url: str) -> ExtractedHostLink:
    m = re.search(r"/d/([A-Za-z0-9_-]+)", urlparse(url).path)
    if not m:
        raise RuntimeError("URL de GoFile no válida.")
    content_id = m.group(1)
    acc = await _http_post_json("https://api.gofile.io/accounts")
    token = str((acc.get("data") or {}).get("token") or "")
    if not token:
        raise RuntimeError("No se pudo obtener token de invitado en GoFile.")

    _, txt, _, _ = await _http_get_text(
        f"https://api.gofile.io/contents/{content_id}?wt=4fd6sg89d7s6",
        headers={"Authorization": f"Bearer {token}"},
    )
    payload = json.loads(txt)
    children = ((payload.get("data") or {}).get("children") or {})
    if not children:
        raise RuntimeError("La carpeta de GoFile está vacía o protegida.")

    first = next(iter(children.values()))
    direct = str(first.get("link") or "")
    if not direct:
        raise RuntimeError("GoFile no devolvió enlace de descarga.")
    return ExtractedHostLink(
        host="gofile",
        direct_url=direct,
        filename=str(first.get("name") or "gofile_video.mp4"),
        headers={"Cookie": f"accountToken={token}", "Referer": "https://gofile.io/"},
        size_bytes=int(first.get("size") or 0),
    )


async def _extract_buzzheavier(url: str) -> ExtractedHostLink:
    clean = url.rstrip("/")
    dl_endpoint = clean if clean.endswith("/download") else f"{clean}/download"
    status, html, hdrs, final_url = await _http_get_text(dl_endpoint, headers={"Referer": clean, "HX-Request": "true"})
    hx_redirect = hdrs.get("hx-redirect") or hdrs.get("location")
    if hx_redirect:
        direct = urljoin(final_url, hx_redirect)
        fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "buzzheavier_video.mp4"
        return ExtractedHostLink(host="buzzheavier", direct_url=direct, filename=fname, headers={"Referer": clean})
    m = re.search(r'href="(https?://[^"]+/dl/[^"]+)"', html)
    if m:
        direct = m.group(1)
        fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "buzzheavier_video.mp4"
        return ExtractedHostLink(host="buzzheavier", direct_url=direct, filename=fname, headers={"Referer": clean})
    if status < 400:
        return ExtractedHostLink(host="buzzheavier", direct_url=final_url, filename="buzzheavier_video.mp4")
    raise RuntimeError(f"Buzzheavier devolvió HTTP {status}.")


async def _extract_gdrive(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    file_id = ""
    m = re.search(r"/file/d/([A-Za-z0-9_-]+)", parsed.path)
    if m:
        file_id = m.group(1)
    else:
        qs = parse_qs(parsed.query)
        if "id" in qs and qs["id"]:
            file_id = qs["id"][0]
    if not file_id:
        raise RuntimeError("No se encontró el ID del archivo en Google Drive.")
    direct = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    return ExtractedHostLink(host="gdrive", direct_url=direct, filename=f"gdrive_{file_id}.mp4")


async def _extract_dropbox(url: str) -> ExtractedHostLink:
    if "dl=0" in url:
        direct = url.replace("dl=0", "dl=1")
    elif "dl=1" in url:
        direct = url
    else:
        sep = "&" if "?" in url else "?"
        direct = f"{url}{sep}dl=1"
    fname = unquote(urlparse(url).path.rsplit("/", 1)[-1]) or "dropbox_file.mp4"
    return ExtractedHostLink(host="dropbox", direct_url=direct, filename=fname)


async def _extract_krakenfiles(url: str) -> ExtractedHostLink:
    _, html, _, final_url = await _http_get_text(url)
    m_token = re.search(r'name="token"\s+value="([^"]+)"', html)
    m_action = re.search(r'action="(https?://[^"]*krakenfiles\.com/download/[^"]+)"', html)
    if not m_token or not m_action:
        raise RuntimeError("No se pudo resolver el enlace de Krakenfiles.")
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": _UA, "Referer": final_url}) as sess:
        async with sess.post(m_action.group(1), data={"token": m_token.group(1)}) as resp:
            data = await resp.json(content_type=None)
            direct = str(data.get("url") or "")
            if not direct:
                raise RuntimeError("Krakenfiles no devolvió URL de descarga.")
            return ExtractedHostLink(host="krakenfiles", direct_url=direct, filename="kraken_video.mp4")


async def _extract_generic_host(url: str, host_name: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status >= 400:
        raise RuntimeError(f"{host_name} devolvió HTTP {status}.")
    m = re.search(r'(?:href|src)="(https?://[^"]+\.(?:mp4|mkv|webm|zip|rar|7z)[^"]*)"', html, re.IGNORECASE)
    if not m:
        raise RuntimeError(f"No se encontró enlace directo en {host_name}.")
    direct = m.group(1)
    fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or f"{host_name}_file"
    return ExtractedHostLink(host=host_name, direct_url=direct, filename=fname, headers={"Referer": final_url})


async def resolve_host_link(url: str) -> ExtractedHostLink | None:
    """Resuelve un enlace de host soportado a su URL directa de descarga."""
    host = identify_file_host(url)
    if not host:
        return None
    if host == "mediafire":
        return await _extract_mediafire(url)
    if host == "pixeldrain":
        return await _extract_pixeldrain(url)
    if host == "gofile":
        return await _extract_gofile(url)
    if host == "buzzheavier":
        return await _extract_buzzheavier(url)
    if host == "gdrive":
        return await _extract_gdrive(url)
    if host == "dropbox":
        return await _extract_dropbox(url)
    if host == "krakenfiles":
        return await _extract_krakenfiles(url)
    return await _extract_generic_host(url, host)
