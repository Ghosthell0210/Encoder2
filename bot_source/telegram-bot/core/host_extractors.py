"""Extractores directos nativos para servidores de archivos populares.

Soporta MediaFire, Pixeldrain, GoFile, Buzzheavier, Google Drive, Dropbox,
Krakenfiles, 1Fichier, Qiwi y Bunkr usando curl-cffi (TLS Chrome) o aiohttp.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import aiohttp

from core import net_guard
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
        "bunkr.ac": "bunkr",
        "bunkr.black": "bunkr",
        "bunkr.cat": "bunkr",
        "bunkr.media": "bunkr",
        "bunkr.red": "bunkr",
        "bunkr.site": "bunkr",
        "bunkr.ws": "bunkr",
        "bunkr.fi": "bunkr",
        "bunkr.sk": "bunkr",
        "bunkr.pk": "bunkr",
        "bunkr.is": "bunkr",
        "bunkr.to": "bunkr",
        "bunkr.ax": "bunkr",
        "bunkr.ci": "bunkr",
        "bunkr.ph": "bunkr",
        "bunkr.se": "bunkr",
        "bunkr.su": "bunkr",
        "bunkr.org": "bunkr",
        "bunkrr.su": "bunkr",
        "bunkrr.ru": "bunkr",
        "mega.nz": "mega",
        "mega.co.nz": "mega",
    }
    for domain, label in mapping.items():
        if host == domain or host.endswith(f".{domain}"):
            return label
    return None


async def _http_get_text(url: str, headers: dict[str, str] | None = None) -> tuple[int, str, dict[str, str], str]:
    hdrs = {"User-Agent": _UA, **(headers or {})}
    active_proxy = net_guard.get_active_proxy(url)
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=25) as sess:
                req_kw: dict = {"headers": hdrs, "allow_redirects": True}
                if active_proxy:
                    req_kw["proxy"] = active_proxy
                resp = await sess.get(url, **req_kw)
                return resp.status_code, resp.text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)
        except Exception as exc:
            logger.debug("curl_cffi fallback a aiohttp en %s: %s", url[:60], exc)

    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
        get_kw: dict = {"allow_redirects": True}
        if aiohttp_proxy:
            get_kw["proxy"] = aiohttp_proxy
        async with sess.get(url, **get_kw) as resp:
            text = await resp.text(errors="replace")
            return resp.status, text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)


async def _http_post_json(url: str, headers: dict[str, str] | None = None) -> dict:
    hdrs = {"User-Agent": _UA, **(headers or {})}
    active_proxy = net_guard.get_active_proxy(url)
    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
        post_kw: dict = {}
        if aiohttp_proxy:
            post_kw["proxy"] = aiohttp_proxy
        async with sess.post(url, **post_kw) as resp:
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


async def _get_gofile_token() -> str:
    env_tok = os.getenv("GOFILE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    acc = await _http_post_json("https://api.gofile.io/accounts")
    token = str((acc.get("data") or {}).get("token") or "")
    if not token:
        raise RuntimeError("No se pudo obtener token de invitado en GoFile.")
    return token


async def _extract_gofile(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    path = parsed.path or ""

    # 1) Enlace directo CDN de GoFile (ej. https://store1.gofile.io/download/web/<uuid>/<archivo>)
    if re.search(r"/download/(?:web/|direct/)?[A-Za-z0-9_-]+/.+", path):
        token = await _get_gofile_token()
        raw_name = unquote(path.rstrip("/").rsplit("/", 1)[-1]).strip() or "gofile_file"
        return ExtractedHostLink(
            host="gofile",
            direct_url=url,
            filename=raw_name,
            headers={
                "Cookie": f"accountToken={token}",
                "Referer": "https://gofile.io/",
                "Origin": "https://gofile.io",
            },
        )

    # 2) Enlace estándar de carpeta/contenido (https://gofile.io/d/<content_id>)
    m = re.search(r"/d/([A-Za-z0-9_-]+)", path)
    if not m:
        raise RuntimeError("URL de GoFile no válida.")
    content_id = m.group(1)
    token = await _get_gofile_token()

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
        filename=str(first.get("name") or "gofile_file"),
        headers={
            "Cookie": f"accountToken={token}",
            "Referer": "https://gofile.io/",
            "Origin": "https://gofile.io",
        },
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


async def _extract_1fichier(url: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status >= 400:
        raise RuntimeError(f"1Fichier devolvió HTTP {status}.")
    low = html.lower()
    if "the requested file could not be found" in low or "le fichier demandé n'existe pas" in low:
        raise RuntimeError("El archivo solicitado no existe en 1Fichier.")
    if "password" in low and 'name="pass"' in low:
        raise RuntimeError("El enlace de 1Fichier está protegido con contraseña.")

    direct_re = re.compile(r'href="(https?://[a-z0-9-]+\.1fichier\.com/[^"]+)"', re.IGNORECASE)
    m_direct = direct_re.search(html)
    fname = ""
    m_name = re.search(r'<td[^>]*class="normal"[^>]*>([^<]{2,180})</td>', html)
    if m_name:
        fname = m_name.group(1).strip()

    if m_direct:
        direct = m_direct.group(1)
        fname = fname or unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "1fichier_file"
        return ExtractedHostLink(host="1fichier", direct_url=direct, filename=fname, headers={"Referer": final_url})

    m_form = re.search(r'<form[^>]+method="post"[^>]*>(.*?)</form>', html, re.IGNORECASE | re.DOTALL)
    form_data: dict[str, str] = {}
    if m_form:
        for inp in re.finditer(r'<input[^>]+name="([^"]+)"[^>]*value="([^"]*)"', m_form.group(1), re.IGNORECASE):
            form_data[inp.group(1)] = inp.group(2)
    form_data.setdefault("dl_no_ssl", "on")
    form_data.setdefault("dlinline", "on")

    m_action = re.search(r'<form[^>]+action="([^"]+)"', html, re.IGNORECASE)
    post_url = urljoin(final_url, m_action.group(1)) if m_action else final_url
    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": _UA, "Referer": final_url}) as sess:
        async with sess.post(post_url, data=form_data, allow_redirects=False) as resp:
            loc = resp.headers.get("Location")
            if loc and "1fichier.com" in loc:
                direct = urljoin(final_url, loc)
                fname = fname or unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "1fichier_file"
                return ExtractedHostLink(host="1fichier", direct_url=direct, filename=fname, headers={"Referer": final_url})
            post_html = await resp.text(errors="replace")
            m_post = direct_re.search(post_html) or re.search(
                r'class="ok\s+btn-general[^"]*"[^>]+href="([^"]+)"', post_html, re.IGNORECASE
            )
            if m_post:
                direct = urljoin(final_url, m_post.group(1))
                fname = fname or unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "1fichier_file"
                return ExtractedHostLink(host="1fichier", direct_url=direct, filename=fname, headers={"Referer": final_url})

    raise RuntimeError("No se encontró el enlace directo en 1Fichier (puede requerir espera o captcha).")


def _decode_bunkr_xor_url(enc_b64: str, timestamp: int) -> str:
    import base64

    raw = base64.b64decode(enc_b64)
    key = f"SECRET_KEY_{int(timestamp) // 3600}".encode("utf-8")
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(raw)).decode("utf-8", errors="replace")


async def _extract_bunkr(url: str, _depth: int = 0) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status >= 400:
        raise RuntimeError(f"Bunkr devolvió HTTP {status}.")

    parsed = urlparse(final_url)
    base_origin = f"{parsed.scheme}://{parsed.netloc}"

    # Si es un álbum (/a/...), resolver el primer elemento multimedia encontrado
    if "/a/" in parsed.path and _depth == 0:
        m_item = re.search(r'href="(/(?:f|v|d|i)/[A-Za-z0-9_-]+)"', html)
        if m_item:
            return await _extract_bunkr(urljoin(base_origin, m_item.group(1)), _depth=1)

    # 1. Endpoint API /api/vs para enlaces con slug (/f/<slug>, /v/<slug>, /d/<slug>)
    m_slug = re.search(r"/(?:f|v|d|i)/([A-Za-z0-9_-]+)", parsed.path)
    if m_slug:
        slug = m_slug.group(1)
        try:
            timeout = aiohttp.ClientTimeout(total=20)
            async with aiohttp.ClientSession(
                timeout=timeout,
                headers={"User-Agent": _UA, "Referer": final_url, "Content-Type": "application/json"},
            ) as sess:
                async with sess.post(f"{base_origin}/api/vs", json={"slug": slug}) as resp:
                    if resp.status < 400:
                        data = await resp.json(content_type=None)
                        raw_u = str(data.get("url") or "")
                        if raw_u:
                            if data.get("encrypted") and data.get("timestamp"):
                                direct = _decode_bunkr_xor_url(raw_u, int(data["timestamp"]))
                            else:
                                direct = raw_u
                            if direct.startswith(("http://", "https://")):
                                fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or f"bunkr_{slug}.mp4"
                                return ExtractedHostLink(
                                    host="bunkr",
                                    direct_url=direct,
                                    filename=fname,
                                    headers={"Referer": final_url},
                                )
        except Exception as exc:
            logger.debug("Bunkr /api/vs fallback a HTML para %s: %s", slug, exc)

    # 2. Enlace directo en etiqueta <video>, <source> o botón de descarga CDN
    for pat in (
        r'<source[^>]+src="(https?://[^"]+)"',
        r'<video[^>]+src="(https?://[^"]+)"',
        r'href="(https?://(?:get|cdn\d*|media-files\d*|taurus|burger|pizza|milkshake)[^"]*\.bunkr[^"]+)"',
        r'href="(https?://[^"]+\.(?:mp4|mkv|webm|mov|zip|rar|7z)[^"]*)"',
    ):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            direct = m.group(1)
            fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "bunkr_video.mp4"
            return ExtractedHostLink(host="bunkr", direct_url=direct, filename=fname, headers={"Referer": final_url})

    raise RuntimeError("No se encontró el enlace directo en la página de Bunkr.")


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


async def _extract_mega(url: str) -> ExtractedHostLink:
    fname = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or "mega_file"
    return ExtractedHostLink(host="mega", direct_url=url, filename=fname)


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
    if host == "1fichier":
        return await _extract_1fichier(url)
    if host == "bunkr":
        return await _extract_bunkr(url)
    if host == "mega":
        return await _extract_mega(url)
    return await _extract_generic_host(url, host)
