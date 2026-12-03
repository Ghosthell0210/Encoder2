"""Sniffer web Playwright Chromium para extraer transmisiones HLS/DASH/MP4 y capítulos."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import ssl
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from core.ffmpeg_bootstrap import (
    _disk_base_dir,
    _register_local_site_packages,
    build_disk_safe_env,
    ensure_playwright_chromium,
    find_missing_shared_libs,
    find_playwright_chromium_executable,
)
from core import net_guard

logger = logging.getLogger("hydrocompress.sniffer")


@dataclass(slots=True)
class SniffedStreamVariant:
    url: str
    height: int = 0
    bandwidth: int = 0
    label: str = ""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class DetectedChapter:
    index: int
    number: int
    title: str
    url: str


@dataclass(slots=True)
class WebSniffResult:
    page_url: str
    title: str
    media_urls: list[str] = field(default_factory=list)
    embed_urls: list[str] = field(default_factory=list)
    variants: list[SniffedStreamVariant] = field(default_factory=list)
    chapters: list[DetectedChapter] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    cookies: list[dict[str, Any]] = field(default_factory=list)
    cookies_header: str = ""
    page_html: str = ""
    raw_links: list[tuple[str, str]] = field(default_factory=list)


def write_netscape_cookies(cookies: list[dict[str, Any]], dest: Path) -> Path | None:
    """Exporta cookies capturadas por Playwright al formato Netscape cookies.txt para yt-dlp."""
    if not cookies:
        return None
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        domain = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "")
        if not domain or not name:
            continue
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = int(float(c.get("expires") or 0))
        if exp < 0:
            exp = 0
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{exp}\t{name}\t{val}")
    if len(lines) <= 1:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest


def is_playwright_available() -> bool:
    _register_local_site_packages(_disk_base_dir(None))
    return importlib.util.find_spec("playwright") is not None

_DIM_RE = re.compile(r"(?:^|[^\d])(\d{3,4})x(\d{3,4})(?:[^\d]|$)", re.IGNORECASE)
_P_RE = re.compile(r"(?:^|[^\d])(2160|1440|1080|720|540|480|360|240)p(?:[^\w]|$)", re.IGNORECASE)
_QUAL_PARAM_RE = re.compile(r"(?:quality|res|height|h|q|name)[=/_-]?(2160|1440|1080|720|540|480|360|240)\b", re.IGNORECASE)
_PATH_NUM_RE = re.compile(r"/(2160|1440|1080|720|540|480|360|240)(?:/|[._-])", re.IGNORECASE)


def extract_media_resolution_hint(u: str) -> int:
    """Extrae una estimación de altura de video (ej. 1080, 720, 592, 392, 216) desde la URL."""
    low = (u or "").lower()
    # 1. Patrón WIDTHxHEIGHT (ej. 1280x592 -> 592, 848x392 -> 392, 512x216 -> 216)
    m_dim = _DIM_RE.search(low)
    if m_dim:
        w, h = int(m_dim.group(1)), int(m_dim.group(2))
        res = min(w, h)
        if 140 <= res <= 4320:
            return res
    # 2. Patrón 1080p, 720p, etc.
    m_p = _P_RE.search(low)
    if m_p:
        return int(m_p.group(1))
    # 3. Parámetro tipo quality=720, res=720, name=720
    m_param = _QUAL_PARAM_RE.search(low)
    if m_param:
        return int(m_param.group(1))
    # 4. Segmentos en la ruta /720/ o /720.mp4
    m_path = _PATH_NUM_RE.search(low)
    if m_path:
        return int(m_path.group(1))
    return 0


def parse_hls_master_text(master_text: str, base_url: str) -> list[SniffedStreamVariant]:
    """Analiza un manifiesto HLS #EXTM3U maestro y extrae calidades ordenadas."""
    lines = [ln.strip() for ln in (master_text or "").splitlines() if ln.strip()]
    variants: list[SniffedStreamVariant] = []
    pending_inf: str | None = None

    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending_inf = line
            continue
        if line.startswith("#"):
            continue
        if pending_inf is not None:
            bw = 0
            height = 0
            m_bw = re.search(r"BANDWIDTH=(\d+)", pending_inf)
            if m_bw:
                bw = int(m_bw.group(1))
            m_res = re.search(r"RESOLUTION=(\d+)x(\d+)", pending_inf, re.IGNORECASE)
            if m_res:
                w, h = int(m_res.group(1)), int(m_res.group(2))
                # En videos panorámicos (1280x592, 848x392, 512x216), la altura efectiva es min(w, h)
                height = min(w, h) if w > h else h
            if height == 0:
                m_name = re.search(r'NAME="?(\d{3,4})p?"?', pending_inf, re.IGNORECASE)
                if m_name:
                    height = int(m_name.group(1))
            if height == 0:
                height = extract_media_resolution_hint(line)

            abs_url = urljoin(base_url, line)
            lbl = f"{height}p" if height > 0 else f"{max(1, bw // 1000)} kbps"
            variants.append(SniffedStreamVariant(url=abs_url, height=height, bandwidth=bw, label=lbl))
            pending_inf = None

    variants.sort(key=lambda v: (v.height, v.bandwidth), reverse=True)
    return variants


_EPISODE_RE = re.compile(
    r"(?:cap(?:itulo)?|ep(?:isodio|isode)?|e|cap\.?)\s*0*(\d{1,4})\b|[-_/](\d{1,4})(?:[/?#.]|$)",
    re.IGNORECASE,
)


def detect_chapters_from_candidates(
    current_url: str,
    current_title: str,
    candidates: list[tuple[str, str]],
) -> list[DetectedChapter]:
    """Detecta enlaces de episodios/capítulos dentro de la misma serie."""
    cur_parsed = urlparse(current_url)
    cur_host = cur_parsed.netloc.lower()
    seen: set[str] = set()
    chapters: list[DetectedChapter] = []

    def _is_movie_only_path(path_str: str) -> bool:
        low_p = (path_str or "").lower()
        return any(seg in low_p for seg in ("/pelicula/", "/peliculas/", "/movie/", "/movies/", "/film/"))

    all_items = [(current_url, current_title), *candidates]
    for idx, (raw_url, raw_title) in enumerate(all_items, start=1):
        abs_url = urljoin(current_url, (raw_url or "").strip())
        parsed = urlparse(abs_url)
        if parsed.scheme not in {"http", "https"}:
            continue
        if parsed.netloc.lower() != cur_host:
            continue
        norm = abs_url.split("#", 1)[0]
        if norm in seen:
            continue

        hint_text = f"{raw_title} {parsed.path}"
        m = _EPISODE_RE.search(hint_text)
        if not m:
            continue
        explicit_num = m.group(1)
        trailing_num = m.group(2)
        num = int(explicit_num or trailing_num)
        # Evitar confundir años de estreno (-2026, -1999) o rutas /peliculas/ con capítulos
        if not explicit_num:
            if num >= 1900:
                continue
            if _is_movie_only_path(parsed.path) or _is_movie_only_path(cur_parsed.path):
                continue
        try:
            _validate_external_url(norm)
        except ValueError:
            continue
        seen.add(norm)
        title = (raw_title or f"Capítulo {num}").strip()[:80]
        chapters.append(DetectedChapter(index=len(chapters) + 1, number=num, title=title, url=norm))

    chapters.sort(key=lambda c: (c.number, c.index))
    for i, ch in enumerate(chapters, start=1):
        ch.index = i
    return chapters


def parse_episode_range(spec: str, chapters: list[DetectedChapter]) -> list[DetectedChapter]:
    """Convierte rangos como '1-3,5' o 'all' en la lista filtrada de capítulos."""
    clean = (spec or "").strip().lower()
    if not clean or clean in {"all", "todos", "*"}:
        return list(chapters)

    wanted_nums: set[int] = set()
    for part in clean.split(","):
        p = part.strip()
        if not p:
            continue
        if "-" in p:
            a, b = p.split("-", 1)
            if a.strip().isdigit() and b.strip().isdigit():
                lo, hi = sorted((int(a.strip()), int(b.strip())))
                for n in range(lo, min(hi, lo + 200) + 1):
                    wanted_nums.add(n)
        elif p.isdigit():
            wanted_nums.add(int(p))

    return [c for c in chapters if c.number in wanted_nums or c.index in wanted_nums]


_MEDIA_URL_IN_TEXT_RE = re.compile(
    r"""https?:\\?/\\?/[^\s"'<>\\]+?\.(?:m3u8|mpd|mp4|webm)(?:\?[^\s"'<>\\]*)?""",
    re.IGNORECASE,
)

_IFRAME_SRC_RE = re.compile(
    r"""<iframe[^>]+src\s*=\s*\\?['"](https?:\\?/\\?/[^'"\\]+(?:\\/[^'"\\]*)*)\\?['"]""",
    re.IGNORECASE,
)

_EMBED_SKIP_RE = re.compile(
    r"(?:recaptcha|hcaptcha|cloudflare|doubleclick|googlesyndication|googletagmanager|google-analytics|"
    r"facebook\.com/plugins|disqus\.com|chatango|twitter\.com|platform\.twitter|addthis|sharethis|histats|yandex)",
    re.IGNORECASE,
)

_ATOB_RE = re.compile(r"""atob\(\s*['"]([A-Za-z0-9+/=]{16,})['"]\s*\)""")


def _is_video_embed_url(u: str, page_url: str = "") -> bool:
    clean = (u or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    if _EMBED_SKIP_RE.search(clean):
        return False
    if page_url and clean.rstrip("/") == page_url.rstrip("/"):
        return False
    low = clean.lower()
    page_low = (page_url or "").lower()
    if (
        ("youtube.com/embed/" in low or "youtube-nocookie.com/embed/" in low)
        and "youtube.com" not in page_low
        and "youtu.be" not in page_low
    ):
        return False
    if any(low.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".css", ".svg", ".ico", ".woff2")):
        return False
    return True


def _rank_media_url(u: str) -> tuple[int, int, int]:
    low = u.lower()
    res = extract_media_resolution_hint(u)
    if ".m3u8" in low:
        # Master playlist primero (contiene todas las resoluciones), luego variantes de mayor a menor res
        is_master = 0 if ("master" in low or "playlist" in low) else 1
        return (0, is_master, -res)
    if ".mpd" in low:
        return (1, 0, -res)
    if ".mp4" in low:
        return (2, 0, -res)
    if ".webm" in low:
        return (3, 0, -res)
    return (4, 0, -res)


def _has_hd_or_master_media(media_urls: list[str]) -> bool:
    """Verifica si ya se capturó un flujo maestro HLS/DASH o un video de al menos 720p."""
    for u in media_urls:
        low = u.lower()
        if ".m3u8" in low or ".mpd" in low:
            return True
        if extract_media_resolution_hint(u) >= 720:
            return True
    return False


_FAILED_DNS_CACHE: dict[str, float] = {}
_DNS_CACHE_TTL_SEC = 45.0
_DNS_TRANSIENT_CACHE_TTL_SEC = 45.0
_DNS_CHECK_TIMEOUT_SEC = 2.0
_DNS_RETRY_COUNT = 2
_DNS_RETRY_DELAY_SEC = 1.0
_SKIP_DOH_TLDS = (".invalid", ".example", ".test", ".localhost", ".local")


def clear_failed_dns_cache(host: str | None = None) -> None:
    """Limpia toda la caché de fallos DNS o solo la de un host concreto."""
    if host is None:
        _FAILED_DNS_CACHE.clear()
        return
    clean = host.strip().rstrip(".").lower()
    if clean:
        _FAILED_DNS_CACHE.pop(clean, None)


def _has_subdomain(host: str) -> bool:
    clean = (host or "").strip().rstrip(".").lower()
    if not clean or clean.replace(".", "").isdigit():
        return True
    return clean.count(".") >= 2


async def _host_resolves_dns(
    url: str,
    timeout_sec: float = _DNS_CHECK_TIMEOUT_SEC,
    *,
    original_host: str | None = None,
) -> bool:
    """Comprueba DNS local (máx. 2 s) con 2 reintentos de 1 s, respaldo DoH y sin cachear el host original."""
    if net_guard.get_active_proxy(url):
        return True

    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return False

    orig_clean = (original_host or "").strip().rstrip(".").lower()
    is_original_host = bool(orig_clean) and (host == orig_clean)

    if not is_original_host:
        now = time.monotonic()
        failed_until = _FAILED_DNS_CACHE.get(host)
        if failed_until is not None:
            if now < failed_until:
                return False
            _FAILED_DNS_CACHE.pop(host, None)

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    loop = asyncio.get_running_loop()
    max_attempts = (1 + _DNS_RETRY_COUNT) if is_original_host else 1
    for attempt in range(max_attempts):
        try:
            await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
                timeout=timeout_sec,
            )
            _FAILED_DNS_CACHE.pop(host, None)
            return True
        except (asyncio.TimeoutError, Exception):
            if not host.endswith(_SKIP_DOH_TLDS):
                try:
                    doh_ips = await asyncio.wait_for(resolve_host_doh(host), timeout=2.5)
                    if doh_ips:
                        _FAILED_DNS_CACHE.pop(host, None)
                        return True
                except Exception:
                    pass
        if attempt + 1 < max_attempts:
            await asyncio.sleep(_DNS_RETRY_DELAY_SEC)

    if not is_original_host:
        cache_ttl = min(_DNS_CACHE_TTL_SEC, _DNS_TRANSIENT_CACHE_TTL_SEC, 45.0)
        _FAILED_DNS_CACHE[host] = time.monotonic() + cache_ttl
    return False


def _get_domain_fallbacks(orig_url: str) -> list[str]:
    """Genera URLs alternativas con espejos de dominio y variantes www/no-www para superar caídas y bloqueos de DNS."""
    p = urlparse(orig_url)
    host = p.hostname or ""
    cands = [orig_url]
    if not host:
        return cands

    # 1. Espejos y dominios alternativos específicos: para seriesdonghua solo seriesdonghua.com
    low_host = host.lower()
    if "seriesdonghua" in low_host:
        canonical = re.sub(
            r"://(?:[a-z0-9-]+\.)*seriesdonghuas?\.[a-z]{2,6}",
            "://seriesdonghua.com",
            orig_url,
            count=1,
            flags=re.IGNORECASE,
        )
        return [orig_url] if canonical == orig_url else [orig_url, canonical]

    # 2. Variantes con www. y sin www. (sin añadir www. si ya tiene subdominio como old., m., etc.)
    if low_host.startswith("www."):
        naked = host[4:]
        cands.append(orig_url.replace(f"//{host}", f"//{naked}", 1))
    elif not _has_subdomain(host):
        cands.append(orig_url.replace(f"//{host}", f"//www.{host}", 1))
    return cands


def _is_blocked_ip(ip_str: str) -> bool:
    clean_ip = (ip_str or "").strip().split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(clean_ip)
    except ValueError:
        return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def _validate_external_url(url: str) -> str:
    """Valida esquema http/https y bloquea direcciones privadas, loopback, link-local y reservadas."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("URL vacía no permitida.")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Esquema de URL no permitido ({scheme or 'vacío'}).")
    hostname = (parsed.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        raise ValueError("URL sin nombre de host válido.")
    if hostname in {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"} or hostname.endswith(
        (".local", ".localhost", ".internal")
    ):
        raise ValueError(f"Host interno bloqueado por seguridad ({hostname}).")

    try:
        ipaddress.ip_address(hostname)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        if _is_blocked_ip(hostname):
            raise ValueError(f"IP privada o reservada bloqueada por seguridad ({hostname}).")
        return raw

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return raw

    for ai in addr_infos:
        resolved_ip = str(ai[4][0])
        if _is_blocked_ip(resolved_ip):
            raise ValueError(
                f"Host {hostname} resuelve a una IP interna o reservada ({resolved_ip})."
            )
    return raw


def resolve_host_doh_sync(hostname: str) -> list[str]:
    """Resuelve la IP de un dominio usando DNS-over-HTTPS (Cloudflare 1.1.1.1 / Google 8.8.8.8) directamente por IP numérica."""
    clean_host = (hostname or "").strip().lower()
    if not clean_host or clean_host.replace(".", "").isdigit():
        return [clean_host] if clean_host else []

    try:
        ais = socket.getaddrinfo(clean_host, 80, family=socket.AF_INET)
        local_ips = [ai[4][0] for ai in ais if ai[4][0] and not _is_blocked_ip(ai[4][0])]
        if local_ips:
            return local_ips
    except Exception:
        pass

    ips: list[str] = []
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    providers = (
        (f"https://1.1.1.1/dns-query?name={clean_host}&type=A", {"Accept": "application/dns-json", "Host": "cloudflare-dns.com"}),
        (f"https://8.8.8.8/resolve?name={clean_host}&type=A", {"Accept": "application/json", "Host": "dns.google"}),
        (f"https://1.0.0.1/dns-query?name={clean_host}&type=A", {"Accept": "application/dns-json", "Host": "cloudflare-dns.com"}),
    )

    for doh_url, hdrs in providers:
        try:
            req = urllib.request.Request(doh_url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=3.5, context=ctx) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                for ans in data.get("Answer") or []:
                    if ans.get("type") == 1 and ans.get("data"):
                        ip_val = str(ans["data"]).strip()
                        if ip_val and ip_val not in ips and not _is_blocked_ip(ip_val):
                            ips.append(ip_val)
            if ips:
                logger.info("Host %s resuelto con éxito vía DoH (IPs: %s)", clean_host, ips)
                return ips
        except Exception as exc:
            logger.debug("DoH query en %s falló para %s: %s", doh_url, clean_host, exc)
            continue
    return ips


async def resolve_host_doh(hostname: str) -> list[str]:
    return await asyncio.to_thread(resolve_host_doh_sync, hostname)


def _is_dns_error(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(k in low for k in ("err_name_not_resolved", "unknown host", "temporary failure", "gaierror", "nodename nor servname"))


def _is_candidate_media_url(u: str, content_type: str = "") -> bool:
    low = u.lower()
    if any(skip in low for skip in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".css", ".js?", ".woff", "doubleclick", "googlesyndication")):
        return False
    ct = (content_type or "").lower()
    if any(m in ct for m in ("mpegurl", "dash+xml", "video/mp4", "video/webm", "application/x-mpegurl")):
        return True
    return any(ext in low for ext in (".m3u8", ".mpd", ".mp4", ".webm", "master.txt", "playlist.m3u8"))


async def sniff_web_media(
    url: str,
    bin_dir: Path | None = None,
    timeout_sec: float = 32.0,
    *,
    expand_series_dom: bool = False,
) -> WebSniffResult:
    """Abre una página web en Chromium headless (sin usar /tmp) y captura flujos de video, iframes y cookies."""
    url = _validate_external_url(url)
    safe_env = build_disk_safe_env(bin_dir)
    for k in (
        "TMPDIR",
        "TEMP",
        "TMP",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "PIP_CACHE_DIR",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PLAYWRIGHT_SKIP_BROWSER_GC",
        "npm_config_cache",
    ):
        os.environ[k] = safe_env[k]
    if safe_env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = safe_env["LD_LIBRARY_PATH"]
    tempfile.tempdir = safe_env["TMPDIR"]
    _register_local_site_packages(_disk_base_dir(bin_dir))

    exe_check = find_playwright_chromium_executable(bin_dir)
    if (
        not is_playwright_available()
        or exe_check is None
        or bool(find_missing_shared_libs(exe_check, safe_env))
    ):
        ok, msg = await asyncio.to_thread(ensure_playwright_chromium, bin_dir)
        if not ok:
            raise RuntimeError(f"Playwright/Chromium no disponible: {msg}")
        safe_env = build_disk_safe_env(bin_dir)
        if safe_env.get("LD_LIBRARY_PATH"):
            os.environ["LD_LIBRARY_PATH"] = safe_env["LD_LIBRARY_PATH"]

    from playwright.async_api import async_playwright

    disk_tmp_root = Path(safe_env["TMPDIR"])
    user_data_dir = disk_tmp_root / f"pw_profile_{os.getpid()}_{secrets.token_hex(3)}"
    disk_cache_dir = user_data_dir / "cache"
    downloads_dir = user_data_dir / "downloads"
    user_data_dir.mkdir(parents=True, exist_ok=True)
    disk_cache_dir.mkdir(parents=True, exist_ok=True)
    downloads_dir.mkdir(parents=True, exist_ok=True)

    ua_str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    parsed_origin = urlparse(url)
    origin_url = f"{parsed_origin.scheme}://{parsed_origin.netloc}" if parsed_origin.scheme and parsed_origin.netloc else url

    captured_media: list[str] = []
    captured_embeds: list[str] = []
    captured_headers: dict[str, str] = {"Referer": url, "Origin": origin_url, "User-Agent": ua_str}
    captured_cookies: list[dict[str, Any]] = []
    title = ""
    page_html = ""
    raw_links: list[tuple[str, str]] = []

    def _add_media(cand_url: str, hdrs: dict[str, str] | None = None) -> None:
        clean_u = (cand_url or "").strip()
        if not clean_u.startswith(("http://", "https://")):
            return
        try:
            clean_u = _validate_external_url(clean_u)
        except ValueError:
            return
        if clean_u not in captured_media:
            captured_media.append(clean_u)
        if hdrs:
            if hdrs.get("user-agent"):
                captured_headers["User-Agent"] = hdrs["user-agent"]
            if hdrs.get("referer"):
                captured_headers["Referer"] = hdrs["referer"]
            if hdrs.get("origin"):
                captured_headers["Origin"] = hdrs["origin"]

    def _add_embed(cand_url: str) -> None:
        clean_u = (cand_url or "").strip()
        if clean_u.startswith("//"):
            clean_u = f"https:{clean_u}"
        try:
            clean_u = _validate_external_url(clean_u)
        except ValueError:
            return
        if _is_video_embed_url(clean_u, url) and clean_u not in captured_embeds:
            captured_embeds.append(clean_u)

    async def _collect_dom_from_frames() -> None:
        for frame in page.frames:
            try:
                dom_sources = await frame.evaluate(
                    """() => {
                        const ignoreSel = "section.related, aside, nav, footer, ins, .sidebar, #sidebar, [class*='related' i], [class*='recomend' i], [class*='similar' i], [class*='trailer' i], .--t";
                        const isIgnored = (el) => {
                            try { return Boolean(el.closest(ignoreSel)); } catch { return false; }
                        };
                        const urls = [];
                        const embeds = [];
                        document.querySelectorAll('video, video source').forEach(el => {
                            if (isIgnored(el)) return;
                            const s = el.currentSrc || el.src || el.getAttribute('data-src');
                            if (s) urls.push(s);
                        });
                        document.querySelectorAll('iframe, [data-src], [data-video], [data-embed], [data-player], [data-url]').forEach(el => {
                            if (isIgnored(el)) return;
                            const tag = (el.tagName || '').toLowerCase();
                            const cands = [
                                tag === 'iframe' ? el.src : '',
                                el.getAttribute('data-src'),
                                el.getAttribute('data-video'),
                                el.getAttribute('data-embed'),
                                el.getAttribute('data-player'),
                                el.getAttribute('data-url'),
                            ];
                            cands.forEach(c => {
                                if (c && (c.startsWith('http') || c.startsWith('//'))) {
                                    embeds.push(c);
                                }
                            });
                        });
                        const anchors = Array.from(document.querySelectorAll('a[href], [data-href], [data-url]'))
                            .filter(el => !isIgnored(el))
                            .map(el => [
                                el.href || el.getAttribute('href') || el.getAttribute('data-href') || el.getAttribute('data-url') || '',
                                (el.textContent || el.getAttribute('title') || '').trim(),
                            ])
                            .filter(([u]) => Boolean(u));
                        document.querySelectorAll('option[value]').forEach(opt => {
                            if (isIgnored(opt)) return;
                            const v = (opt.value || '').trim();
                            if (v && (v.startsWith('http') || v.startsWith('/'))) {
                                anchors.push([v, (opt.textContent || '').trim()]);
                            }
                        });
                        return { urls, embeds, anchors };
                    }"""
                )
                for u in dom_sources.get("urls") or []:
                    if _is_candidate_media_url(str(u)):
                        _add_media(str(u))
                for eu in dom_sources.get("embeds") or []:
                    su = str(eu)
                    if _is_candidate_media_url(su):
                        _add_media(su)
                    else:
                        _add_embed(su)
                for href, txt in dom_sources.get("anchors") or []:
                    raw_links.append((str(href), str(txt)))
            except Exception:
                logger.warning("Error recolectando fuentes DOM en frame", exc_info=True)
                continue

    try:
        async with async_playwright() as p:
            exe_path = find_playwright_chromium_executable(bin_dir)
            target_host = urlparse(url).hostname or ""
            doh_rules: list[str] = []
            if target_host:
                doh_ips = await resolve_host_doh(target_host)
                if doh_ips:
                    for ip in doh_ips[:2]:
                        doh_rules.append(f"MAP {target_host} {ip}")
                        if not target_host.startswith("www."):
                            doh_rules.append(f"MAP www.{target_host} {ip}")
                        else:
                            doh_rules.append(f"MAP {target_host.removeprefix('www.')} {ip}")
                        if "seriesdonghua" in target_host.lower():
                            doh_rules.append(f"MAP seriesdonghua.com {ip}")
                            doh_rules.append(f"MAP www.seriesdonghua.com {ip}")

            pw_args = [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--no-zygote",
                "--mute-audio",
                "--disable-crash-reporter",
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--disable-extensions",
                "--dns-result-order=ipv4first",
                "--enable-features=DnsOverHttps",
                "--dns-over-https-mode=automatic",
                "--dns-over-https-templates=https://1.1.1.1/dns-query{?dns} https://8.8.8.8/dns-query{?dns}",
                f"--disk-cache-dir={disk_cache_dir}",
            ]
            if doh_rules:
                uniq_rules = list(dict.fromkeys(doh_rules))
                pw_args.append(f"--host-resolver-rules={','.join(uniq_rules)}")

            active_proxy = net_guard.get_active_proxy(url)
            pw_proxy = net_guard.playwright_proxy_config(active_proxy)
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "env": safe_env,
                "downloads_path": str(downloads_dir),
                "user_agent": ua_str,
                "viewport": {"width": 1280, "height": 720},
                "extra_http_headers": {"Accept-Language": "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7"},
                "ignore_https_errors": True,
                "args": pw_args,
            }
            if pw_proxy is not None:
                launch_kwargs["proxy"] = pw_proxy
            if exe_path is not None and os.path.exists(exe_path):
                launch_kwargs["executable_path"] = str(exe_path)

            try:
                context = await p.chromium.launch_persistent_context(
                    str(user_data_dir),
                    **launch_kwargs,
                )
            except Exception as launch_exc:
                err_lines = [
                    ln.strip()
                    for ln in str(launch_exc).splitlines()
                    if ln.strip() and not ln.strip().startswith("<launching>")
                ]
                missing_libs = find_missing_shared_libs(exe_path, safe_env) if exe_path else []
                diag = " | ".join(err_lines[-4:]) or str(launch_exc)[-320:]
                if missing_libs:
                    diag = f"{diag} | libs_faltantes={','.join(missing_libs[:8])}"
                raise RuntimeError(f"Error lanzando Chromium: {diag[:420]}") from launch_exc
            try:
                async def _ssrf_route_guard(route: Any) -> None:
                    req_url = str(route.request.url or "")
                    if req_url.startswith(("http://", "https://")):
                        try:
                            _validate_external_url(req_url)
                        except ValueError:
                            await route.abort()
                            return
                    await route.continue_()

                await context.route("**/*", _ssrf_route_guard)
                await context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                saved_pw_cookies = net_guard.get_cookie_list_for_url(url)
                if saved_pw_cookies:
                    with contextlib.suppress(Exception):
                        await context.add_cookies(saved_pw_cookies)
                page = context.pages[0] if context.pages else await context.new_page()
                pending_tasks: set[asyncio.Task[Any]] = set()

                def _track_task(coro: Any) -> None:
                    t = asyncio.create_task(coro)
                    pending_tasks.add(t)
                    t.add_done_callback(pending_tasks.discard)

                context.on("page", lambda np: _track_task(np.close()) if np != page else None)

                def _scan_text_for_sources(body: str) -> None:
                    for match in _MEDIA_URL_IN_TEXT_RE.findall(body):
                        unescaped = match.replace("\\/", "/")
                        if _is_candidate_media_url(unescaped):
                            _add_media(unescaped)
                    for imatch in _IFRAME_SRC_RE.findall(body):
                        unescaped = imatch.replace("\\/", "/")
                        if _is_candidate_media_url(unescaped):
                            _add_media(unescaped)
                        else:
                            _add_embed(unescaped)

                def _on_req(req: Any) -> None:
                    r_url = str(req.url)
                    if _is_candidate_media_url(r_url):
                        _add_media(r_url, req.headers or {})

                async def _on_resp(resp: Any) -> None:
                    r_url = str(resp.url)
                    hdrs = resp.headers or {}
                    ctype = hdrs.get("content-type", "")
                    if resp.status < 400 and _is_candidate_media_url(r_url, ctype):
                        req_hdrs = getattr(resp.request, "headers", None) or {}
                        _add_media(r_url, req_hdrs)
                        return
                    if 200 <= resp.status < 300 and any(k in ctype.lower() for k in ("json", "javascript", "text/html")):
                        try:
                            clen = int(hdrs.get("content-length") or 0)
                        except ValueError:
                            clen = 0
                        if clen <= 300_000:
                            try:
                                body = await resp.text()
                                if len(body) <= 300_000:
                                    _scan_text_for_sources(body)
                            except Exception:
                                logger.debug("Error leyendo cuerpo de respuesta en sniffer", exc_info=True)

                page.on("request", _on_req)
                page.on("response", lambda resp: _track_task(_on_resp(resp)))

                nav_success = False
                last_nav_exc = None
                orig_host = (urlparse(url).hostname or "").strip().rstrip(".").lower()
                for cand_u in _get_domain_fallbacks(url):
                    if not await _host_resolves_dns(cand_u, original_host=orig_host):
                        logger.debug("Saltando %s: DNS no resuelve.", cand_u[:60])
                        last_nav_exc = RuntimeError(f"DNS no resuelve para {urlparse(cand_u).hostname or cand_u}")
                        continue
                    try:
                        cand_u = _validate_external_url(cand_u)
                        await net_guard.acquire_domain_slot(cand_u)
                        await page.goto(cand_u, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                        net_guard.report_domain_success(cand_u)
                        nav_success = True
                        break
                    except ValueError as ssrf_exc:
                        last_nav_exc = ssrf_exc
                        continue
                    except Exception as nav_exc:
                        last_nav_exc = nav_exc
                        err_str = str(nav_exc).lower()
                        if _is_dns_error(nav_exc) or "net::err_" in err_str or "timeout" in err_str:
                            net_guard.report_domain_block(cand_u, reason=str(nav_exc))
                            if active_proxy:
                                net_guard.rotate_proxy(active_proxy, reason=str(nav_exc))
                            logger.warning("Fallo al navegar a %s (%s), probando espejo alternativo...", cand_u[:60], nav_exc)
                            continue
                        raise
                if not nav_success:
                    err_detail = str(last_nav_exc) if last_nav_exc else "sin respuesta"
                    raise RuntimeError(
                        f"No se pudo acceder a {url} tras probar espejos alternativos ({err_detail}). "
                        f"Es posible que la página esté temporalmente caída o requiera DNS alternativo."
                    ) from last_nav_exc
                await asyncio.sleep(3.5)
                with contextlib.suppress(Exception):
                    cur_t = (await page.title() or "").lower()
                    if any(k in cur_t for k in ("just a moment", "un momento", "attention required", "cloudflare")):
                        await asyncio.sleep(5.0)
                await _collect_dom_from_frames()

                if expand_series_dom:
                    # Esperar hidratación JS y expandir pestañas/acordeones/listas lazy de capítulos sin navegar fuera
                    with contextlib.suppress(Exception):
                        await page.wait_for_load_state("networkidle", timeout=4000)
                    for frac in (0.35, 0.70, 1.0):
                        with contextlib.suppress(Exception):
                            await page.evaluate(
                                f"() => window.scrollTo(0, Math.floor((document.body?.scrollHeight || 0) * {frac}))"
                            )
                            await asyncio.sleep(0.45)

                    series_expand_selectors = (
                        ".se-q",
                        ".se-t",
                        "[data-season]",
                        "[data-temporada]",
                        "[role='tab']",
                        "summary",
                        "button[class*='load' i]",
                        "button[class*='more' i]",
                        "button[class*='ver' i]",
                        "button[class*='all' i]",
                        "[class*='season' i] button",
                        "[class*='temporada' i] button",
                        "[class*='load-more' i]",
                        "[class*='ver-mas' i]",
                        "[class*='show-all' i]",
                    )
                    clicked_expand = 0
                    for sel in series_expand_selectors:
                        if clicked_expand >= 18:
                            break
                        try:
                            loc = page.locator(sel)
                            cnt = min(await loc.count(), 12)
                            for i in range(cnt):
                                if clicked_expand >= 18:
                                    break
                                try:
                                    el = loc.nth(i)
                                    should_skip = await el.evaluate(
                                        """el => {
                                            const ign = "section.related, aside, nav, footer, header, [class*='related' i], [class*='recomend' i], [class*='sidebar' i]";
                                            if (el.closest(ign)) return true;
                                            const a = el.tagName === 'A' ? el : el.closest('a');
                                            if (a) {
                                                const href = (a.getAttribute('href') || '').trim();
                                                if (href && !href.startsWith('#') && !href.startsWith('javascript:')) return true;
                                            }
                                            return false;
                                        }"""
                                    )
                                    if should_skip:
                                        continue
                                    await el.click(timeout=1200, force=True)
                                    clicked_expand += 1
                                    await asyncio.sleep(0.35)
                                except Exception:
                                    continue
                        except Exception:
                            continue
                    if clicked_expand > 0:
                        await asyncio.sleep(0.8)
                    await _collect_dom_from_frames()
                else:
                    # Si hay pestañas/servidores de video (Opción 1, 2, Server...), recorrerlos para capturar iframes y streams
                    server_selectors = (
                        ".TPlayerNv li",
                        ".player-tabs li",
                        ".player-tabs button",
                        ".server-list li",
                        ".server-list button",
                        "[data-tplayernv]",
                        "[class*='server' i] a",
                        "[class*='server' i] button",
                        "[class*='option' i]",
                        "[class*='opcion' i]",
                        ".aa-tbs a",
                        ".tabs-video li",
                    )
                    clicked_tabs = 0
                    for sel in server_selectors:
                        if clicked_tabs >= 6 or _has_hd_or_master_media(captured_media):
                            break
                        try:
                            loc = page.locator(sel)
                            cnt = min(await loc.count(), 6)
                            if cnt == 0:
                                continue
                            for i in range(cnt):
                                if _has_hd_or_master_media(captured_media) or clicked_tabs >= 6:
                                    break
                                try:
                                    tab_el = loc.nth(i)
                                    in_ignored = await tab_el.evaluate(
                                        "el => Boolean(el.closest(\"section.related, aside, nav, footer, header, .card, [class*='related' i], [class*='recomend' i], [class*='sidebar' i]\"))"
                                    )
                                    if in_ignored:
                                        continue
                                    await tab_el.click(timeout=1500, force=True)
                                    clicked_tabs += 1
                                    await asyncio.sleep(1.8)
                                    await _collect_dom_from_frames()
                                except Exception:
                                    logger.warning("Error pulsando pestaña de servidor en sniffer", exc_info=True)
                                    continue
                        except Exception:
                            logger.warning("Error localizando pestañas de servidor en sniffer", exc_info=True)
                            continue

                    # Pulsa controles de reproducción en la página principal e iframes incrustados si aún no hay stream HD o maestro
                    if not _has_hd_or_master_media(captured_media):
                        selectors = (
                            "video",
                            ".play",
                            "#play",
                            ".bigPlay",
                            "button[aria-label*='Play' i]",
                            ".vjs-big-play-button",
                            "[class*='play' i]",
                        )
                        for target_frame in [page.main_frame, *page.frames]:
                            if _has_hd_or_master_media(captured_media):
                                break
                            for selector in selectors:
                                try:
                                    loc = target_frame.locator(selector).first
                                    if await loc.count() > 0:
                                        in_ignored = await loc.evaluate(
                                            "el => Boolean(el.closest(\"section.related, aside, nav, footer, header, .card, [class*='related' i], [class*='recomend' i], [class*='sidebar' i], [class*='trailer' i], .--t\"))"
                                        )
                                        if in_ignored:
                                            continue
                                        await loc.click(timeout=1500, force=True)
                                        await asyncio.sleep(1.5)
                                        if not _has_hd_or_master_media(captured_media):
                                            with contextlib.suppress(Exception):
                                                await loc.click(timeout=1200, force=True)
                                            await asyncio.sleep(1.5)
                                        if _has_hd_or_master_media(captured_media):
                                            break
                                except Exception:
                                    logger.warning("Error pulsando control de reproducción en sniffer", exc_info=True)
                                    continue

                title = (await page.title()) or ""
                try:
                    page_html = await page.content()
                except Exception:
                    page_html = ""
                if page_html:
                    _scan_text_for_sources(page_html[:350_000])
                await _collect_dom_from_frames()

                # Decodificar embeds ofuscados con base64 (atob(...)) presentes en el HTML
                for b64_blob in _ATOB_RE.findall(page_html)[:20]:
                    try:
                        decoded = base64.b64decode(b64_blob).decode("utf-8", errors="ignore")
                        if decoded.startswith(("http://", "https://", "//")):
                            if _is_candidate_media_url(decoded):
                                _add_media(decoded)
                            else:
                                _add_embed(decoded)
                        for m_inner in re.findall(r"""(?:src|href)=['"](https?://[^'"]+)['"]""", decoded):
                            if _is_candidate_media_url(m_inner):
                                _add_media(m_inner)
                            else:
                                _add_embed(m_inner)
                    except Exception:
                        logger.warning("Error decodificando embed base64 en sniffer", exc_info=True)
                        continue

                if pending_tasks:
                    await asyncio.gather(*list(pending_tasks), return_exceptions=True)
                captured_cookies = await context.cookies()
                if captured_cookies:
                    net_guard.update_cookies(url, captured_cookies)
            finally:
                await context.close()
    finally:
        shutil.rmtree(user_data_dir, ignore_errors=True)

    captured_media.sort(key=_rank_media_url)
    cookie_pairs = [
        f"{c['name']}={c['value']}"
        for c in captured_cookies
        if c.get("name") and c.get("value") is not None
    ]
    cookies_hdr = "; ".join(cookie_pairs)
    if cookies_hdr:
        captured_headers["Cookie"] = cookies_hdr

    chapters = detect_chapters_from_candidates(url, title, raw_links)
    return WebSniffResult(
        page_url=url,
        title=title.strip(),
        media_urls=captured_media,
        embed_urls=captured_embeds,
        chapters=chapters,
        headers=captured_headers,
        cookies=captured_cookies,
        cookies_header=cookies_hdr,
        page_html=page_html,
        raw_links=list(dict.fromkeys(raw_links)),
    )
