"""Extractores directos nativos para servidores de archivos populares.

Soporta MediaFire, Pixeldrain, GoFile, Buzzheavier, Google Drive, Dropbox,
Krakenfiles, 1Fichier, Qiwi y Bunkr usando curl-cffi (TLS Chrome) o aiohttp.
Mega se descarga con core/mega_dl.py (contenido cifrado, no es un enlace directo).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import aiohttp

from core import net_guard
from core.error_classify import HostLinkError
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
    item_id: str = ""
    rel_path: str = ""


@dataclass(slots=True)
class HostFolderItem:
    """Un archivo de una carpeta remota, listo para encolarse como trabajo independiente."""

    name: str
    size: int
    url: str
    rel_path: str = ""


@dataclass(slots=True)
class HostFolder:
    host: str
    title: str
    items: list[HostFolderItem] = field(default_factory=list)
    skipped: int = 0

    @property
    def total_size(self) -> int:
        return sum(i.size for i in self.items)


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
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=20) as sess:
                req_kw: dict = {"headers": hdrs}
                if active_proxy:
                    req_kw["proxy"] = active_proxy
                resp = await sess.post(url, **req_kw)
                return json.loads(resp.text or "{}")
        except Exception as exc:
            logger.debug("curl_cffi POST fallback a aiohttp en %s: %s", url[:60], exc)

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


class GofileError(HostLinkError):
    """Fallo controlado al resolver un enlace de GoFile."""


class GofileSaltError(GofileError):
    """Ninguna sal conocida produce un X-Website-Token válido (GoFile la rotó)."""


_GOFILE_API = "https://api.gofile.io"
_GOFILE_LANG = "en-US"
# Token web estático histórico (dist/js/config.js); hoy suele ser un señuelo, se prueba el último.
_GOFILE_STATIC_WT = "4fd6sg89d7s6"
# Sales conocidas del token web (wt.obf.js). GoFile las rota: se prueban en orden y se recuerda la
# que funcione. Se puede fijar una nueva sin tocar el código con GOFILE_WT_SALT="salA,salB".
_GOFILE_DEFAULT_SALTS = ("12af056dacea0b", "gf2026x", "9844d94d963d30")
_GOFILE_TOKEN_TTL_SEC = 6 * 3600
_GOFILE_LISTING_TTL_SEC = 90
_GOFILE_SALT_COOLDOWN_SEC = 600
_GOFILE_MAX_FOLDER_CALLS = 15
_GOFILE_MAX_DEPTH = 4


class _GofileState:
    """Estado compartido: el token de invitado debe ser el mismo en el listado y en la descarga."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.token = ""
        self.token_ts = 0.0
        self.good_salt = ""
        self.dead_until = 0.0
        self.listings: dict[str, tuple[float, str, list[ExtractedHostLink]]] = {}


_gofile = _GofileState()


def reset_gofile_state() -> None:
    _gofile.reset()


def invalidate_gofile_cache(url_or_id: str = "") -> None:
    """Invalida sesión y listado cacheado de GoFile para forzar nueva autorización en /contents."""
    target = (url_or_id or "").strip()
    m = re.search(r"/d/([A-Za-z0-9_-]+)", target)
    if m:
        _gofile.listings.pop(m.group(1), None)
    elif target and re.fullmatch(r"[A-Za-z0-9_-]+", target):
        _gofile.listings.pop(target, None)
    else:
        _gofile.listings.clear()
    _gofile.token = ""
    _gofile.token_ts = 0.0


def gofile_website_token(account_token: str, salt: str, now: float | None = None) -> str:
    """X-Website-Token = sha256(UA::idioma::accountToken::ventana_4h::sal)."""
    slot = int((time.time() if now is None else now) // 14400)
    raw = f"{_UA}::{_GOFILE_LANG}::{account_token}::{slot}::{salt}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _gofile_salts() -> list[str]:
    env = [s.strip() for s in os.getenv("GOFILE_WT_SALT", "").split(",") if s.strip()]
    ordered = [*env, *([_gofile.good_salt] if _gofile.good_salt else []), *_GOFILE_DEFAULT_SALTS]
    return list(dict.fromkeys(ordered))


def _gofile_base_headers(account_token: str = "") -> dict[str, str]:
    hdrs = {"X-BL": _GOFILE_LANG, "Origin": "https://gofile.io", "Referer": "https://gofile.io/"}
    if account_token:
        hdrs["Authorization"] = f"Bearer {account_token}"
    return hdrs


def _gofile_download_headers(token: str) -> dict[str, str]:
    return {
        "Cookie": f"accountToken={token}",
        "Referer": "https://gofile.io/",
        "Origin": "https://gofile.io",
    }


async def _get_gofile_token(force_new: bool = False) -> str:
    """Token de invitado (o GOFILE_TOKEN del usuario); se cachea y se reutiliza entre llamadas."""
    env_tok = os.getenv("GOFILE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if not force_new and _gofile.token and (time.time() - _gofile.token_ts) < _GOFILE_TOKEN_TTL_SEC:
        return _gofile.token

    last = ""
    for salt in (*_gofile_salts(), ""):
        hdrs = _gofile_base_headers()
        if salt:
            hdrs["X-Website-Token"] = gofile_website_token("", salt)
        try:
            acc = await _http_post_json(f"{_GOFILE_API}/accounts", headers=hdrs)
        except Exception as exc:  # noqa: BLE001
            last = str(exc)[:80] or type(exc).__name__
            continue
        data = acc.get("data") if isinstance(acc, dict) else None
        token = str((data or {}).get("token") or "") if isinstance(data, dict) else ""
        if token:
            _gofile.token, _gofile.token_ts = token, time.time()
            return token
        last = str((acc or {}).get("status") or "sin token") if isinstance(acc, dict) else "respuesta inválida"
        if "ratelimit" in last.lower():
            await asyncio.sleep(2.0)
    raise GofileError(f"No se pudo crear la sesión de invitado en GoFile ({last}).")


async def _gofile_contents_api(content_id: str, token: str, password: str = "") -> dict:
    """GET /contents/<id> firmando con el token web calculado; prueba sales y recuerda la válida.

    Si todas las sales fallan se renueva el token de invitado una vez (puede haber caducado) y se
    reintenta con la mejor sal; solo entonces se declara la sal obsoleta y se entra en cooldown
    (varios 401 seguidos pueden acabar en un baneo temporal de la IP).
    """
    if _gofile.dead_until > time.time():
        raise GofileSaltError("Las sales conocidas de GoFile no funcionan (en cooldown).")
    query = "contentFilter=&page=1&pageSize=1000&sortField=name&sortDirection=1"
    if password:
        query += "&password=" + hashlib.sha256(password.encode("utf-8")).hexdigest()
    url = f"{_GOFILE_API}/contents/{content_id}?{query}"

    async def _one(salt: str, tok: str) -> tuple[int, str, dict]:
        """Una petición (con reintentos por rate limit) -> (código HTTP, status de GoFile, payload)."""
        code, status_name, payload = 0, "", {}
        for rl_try in range(3):
            hdrs = _gofile_base_headers(tok)
            hdrs["X-Website-Token"] = gofile_website_token(tok, salt) if salt else _GOFILE_STATIC_WT
            code, text, _, _ = await _http_get_text(url, hdrs)
            try:
                payload = json.loads(text)
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            status_name = str(payload.get("status") or "")
            if status_name == "error-rateLimit" or code == 429:
                await asyncio.sleep(2.0 * (rl_try + 1))
                continue
            break
        return code, status_name, payload

    def _check_terminal(code: int, status_name: str) -> None:
        if status_name in {"error-passwordRequired", "error-passwordWrong"}:
            raise GofileError("La carpeta de GoFile está protegida con contraseña (no soportado).")
        if status_name == "error-notFound":
            raise GofileError("El enlace de GoFile no existe o fue eliminado.")
        if status_name == "error-rateLimit" or code == 429:
            raise GofileError("GoFile limitó las peticiones (rate limit); reintenta en unos minutos.")

    salts = [*_gofile_salts(), ""]
    for round_idx in range(2):
        candidates = salts if round_idx == 0 else salts[:1]
        for salt in candidates:
            code, status_name, payload = await _one(salt, token)
            if status_name == "ok":
                if salt:
                    _gofile.good_salt = salt
                data = payload.get("data")
                return data if isinstance(data, dict) else {}
            _check_terminal(code, status_name)
            if status_name == "error-notPremium" or code == 401:
                continue  # sal o sesión incorrectas: probar la siguiente
            raise GofileError(f"GoFile devolvió «{status_name or f'HTTP {code}'}».")
        if round_idx == 0 and not os.getenv("GOFILE_TOKEN", "").strip():
            token = await _get_gofile_token(force_new=True)  # la sesión de invitado pudo caducar
    _gofile.dead_until = time.time() + _GOFILE_SALT_COOLDOWN_SEC
    raise GofileSaltError("GoFile rechazó el token web con todas las sales conocidas.")


def _gofile_items_from_children(
    content_id: str, data: dict, token: str, prefix: str, out: list[ExtractedHostLink]
) -> list[tuple[str, str]]:
    """Añade los archivos de `data` a `out`; devuelve las subcarpetas [(id, ruta)] pendientes."""
    subfolders: list[tuple[str, str]] = []
    children = data.get("children") or {}
    for child in children.values() if isinstance(children, dict) else []:
        if not isinstance(child, dict):
            continue
        name = str(child.get("name") or "gofile_file")
        if child.get("type") == "folder":
            if child.get("id"):
                subfolders.append((str(child["id"]), f"{prefix}{name}/"))
            continue
        link = str(child.get("link") or "")
        if not link:
            continue
        out.append(
            ExtractedHostLink(
                host="gofile",
                direct_url=link,
                filename=name,
                headers=_gofile_download_headers(token),
                size_bytes=int(child.get("size") or 0),
                item_id=str(child.get("id") or ""),
                rel_path=f"{prefix}{name}",
            )
        )
    return subfolders


async def _gofile_list(content_id: str) -> tuple[str, list[ExtractedHostLink]]:
    """Lista todos los archivos (recursivo) de un contenido de GoFile con caché de corta duración."""
    cached = _gofile.listings.get(content_id)
    if cached and (time.time() - cached[0]) < _GOFILE_LISTING_TTL_SEC:
        cached_items = list(cached[2])
        if not _gofile.token or not cached_items or cached_items[0].headers.get("Cookie") == f"accountToken={_gofile.token}":
            return cached[1], cached_items

    token = await _get_gofile_token()
    out: list[ExtractedHostLink] = []
    try:
        top = await _gofile_contents_api(content_id, token)
    except GofileSaltError:
        logger.warning("GoFile: sales caducadas; usando Chromium para leer %s.", content_id)
        from core.gofile_browser import fetch_gofile_contents_via_browser

        top, token = await fetch_gofile_contents_via_browser(
            content_id, Path(__file__).resolve().parent.parent / "bin"
        )
        _gofile.token, _gofile.token_ts = token, time.time()
        pending: list[tuple[str, str]] = []  # el navegador solo da el primer nivel
        _gofile_items_from_children(content_id, top, token, "", out)
    else:
        pending = _gofile_items_from_children(content_id, top, token, "", out)
        calls = 0
        depth = 0
        while pending and calls < _GOFILE_MAX_FOLDER_CALLS and depth < _GOFILE_MAX_DEPTH:
            depth += 1
            nxt: list[tuple[str, str]] = []
            for sub_id, prefix in pending:
                if calls >= _GOFILE_MAX_FOLDER_CALLS:
                    break
                calls += 1
                sub = await _gofile_contents_api(sub_id, token)
                nxt.extend(_gofile_items_from_children(sub_id, sub, token, prefix, out))
            pending = nxt

    if not out:
        raise GofileError("La carpeta de GoFile está vacía o protegida.")
    title = str(top.get("name") or content_id)
    _gofile.listings[content_id] = (time.time(), title, list(out))
    return title, out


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
            headers=_gofile_download_headers(token),
        )

    # 2) Enlace estándar de carpeta/contenido (https://gofile.io/d/<content_id>[#<id_archivo>])
    m = re.search(r"/d/([A-Za-z0-9_-]+)", path)
    if not m:
        raise GofileError("URL de GoFile no válida.")
    content_id = m.group(1)
    _, items = await _gofile_list(content_id)

    wanted = unquote(parsed.fragment or "").strip()
    if wanted:
        for it in items:
            if it.item_id == wanted:
                return it
        raise GofileError("El archivo indicado ya no está en la carpeta de GoFile.")
    if len(items) > 1:
        logger.warning("GoFile %s contiene %d archivos; se usa el primero.", content_id, len(items))
    return items[0]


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
    # Solo metadatos: el contenido de Mega está cifrado y se descarga con core/mega_dl.download_mega_url.
    fname = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or "mega_file"
    return ExtractedHostLink(host="mega", direct_url=url, filename=fname)


async def expand_host_folder(url: str, bin_dir: Path | None = None) -> HostFolder | None:
    """Lista los archivos de un enlace de carpeta (GoFile /d/..., Mega /folder/...).

    Devuelve None si el enlace no es una carpeta de un host con soporte. Cada item trae una URL
    que se puede encolar como trabajo independiente y que se re-resuelve al descargar.
    """
    host = identify_file_host(url)
    if host == "gofile":
        parsed = urlparse(url)
        m = re.search(r"/d/([A-Za-z0-9_-]+)", parsed.path or "")
        if not m or parsed.fragment:
            return None
        content_id = m.group(1)
        title, items = await _gofile_list(content_id)
        return HostFolder(
            host="gofile",
            title=title,
            items=[
                HostFolderItem(
                    name=it.filename,
                    size=it.size_bytes,
                    url=f"https://gofile.io/d/{content_id}#{it.item_id}" if it.item_id else it.direct_url,
                    rel_path=it.rel_path,
                )
                for it in items
            ],
        )
    if host == "mega":
        from core.mega_dl import parse_mega_url, probe_mega

        if parse_mega_url(url).kind != "folder":
            return None
        listing = await probe_mega(url, bin_dir)
        return HostFolder(
            host="mega",
            title=listing.name,
            items=[HostFolderItem(name=n.name, size=n.size, url=n.url, rel_path=n.rel_path) for n in listing.nodes],
            skipped=listing.skipped,
        )
    return None


_HOST_COOLDOWN_SEC: float = 90.0
_HOST_FAIL_THRESHOLD: int = 3
_HOST_HEALTH: dict[str, dict[str, Any]] = {}


def record_host_result(host: str, ok: bool, reason: str = "") -> None:
    """Registra éxito o fallo consecutivo de un servidor para enfriamiento adaptativo."""
    key = (host or "").strip().lower()
    if not key:
        return
    now = time.monotonic()
    entry = _HOST_HEALTH.setdefault(
        key,
        {"failures": 0, "cooldown_until": 0.0, "last_error": "", "successes": 0},
    )
    if ok:
        entry["failures"] = 0
        entry["cooldown_until"] = 0.0
        entry["last_error"] = ""
        entry["successes"] = int(entry.get("successes", 0)) + 1
    else:
        fails = int(entry.get("failures", 0)) + 1
        entry["failures"] = fails
        entry["last_error"] = (reason or "")[:120]
        if fails >= _HOST_FAIL_THRESHOLD:
            entry["cooldown_until"] = now + _HOST_COOLDOWN_SEC


def is_host_cooling_down(host: str) -> tuple[bool, float]:
    key = (host or "").strip().lower()
    entry = _HOST_HEALTH.get(key)
    if not entry:
        return False, 0.0
    rem = float(entry.get("cooldown_until", 0.0)) - time.monotonic()
    if rem <= 0.0:
        return False, 0.0
    return True, rem


def sort_urls_by_host_health(urls: list[str]) -> list[str]:
    """Mueve URLs de hosts en cooldown temporal al final manteniendo el orden de prioridad."""
    healthy: list[str] = []
    cooling: list[str] = []
    for u in urls:
        fhost = identify_file_host(u) or ""
        if fhost and is_host_cooling_down(fhost)[0]:
            cooling.append(u)
        else:
            healthy.append(u)
    return healthy + cooling


def get_host_health_snapshot() -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    snap: dict[str, dict[str, Any]] = {}
    for host, info in sorted(_HOST_HEALTH.items()):
        rem = max(0.0, float(info.get("cooldown_until", 0.0)) - now)
        snap[host] = {
            "failures": int(info.get("failures", 0)),
            "successes": int(info.get("successes", 0)),
            "cooldown_remaining_sec": round(rem, 1),
            "last_error": str(info.get("last_error", "")),
        }
    return snap


async def resolve_host_link(url: str) -> ExtractedHostLink | None:
    """Resuelve un enlace de host soportado a su URL directa de descarga."""
    host = identify_file_host(url)
    if not host:
        return None
    try:
        if host == "mediafire":
            res = await _extract_mediafire(url)
        elif host == "pixeldrain":
            res = await _extract_pixeldrain(url)
        elif host == "gofile":
            res = await _extract_gofile(url)
        elif host == "buzzheavier":
            res = await _extract_buzzheavier(url)
        elif host == "gdrive":
            res = await _extract_gdrive(url)
        elif host == "dropbox":
            res = await _extract_dropbox(url)
        elif host == "krakenfiles":
            res = await _extract_krakenfiles(url)
        elif host == "1fichier":
            res = await _extract_1fichier(url)
        elif host == "bunkr":
            res = await _extract_bunkr(url)
        elif host == "mega":
            res = await _extract_mega(url)
        else:
            res = await _extract_generic_host(url, host)
        record_host_result(host, True)
        return res
    except Exception as exc:
        record_host_result(host, False, str(exc))
        raise

