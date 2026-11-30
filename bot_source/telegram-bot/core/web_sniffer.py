"""Sniffer web Playwright Chromium para extraer transmisiones HLS/DASH/MP4 y capítulos."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import logging
import os
import re
import secrets
import shutil
import tempfile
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


def _get_domain_fallbacks(orig_url: str) -> list[str]:
    p = urlparse(orig_url)
    host = p.hostname or ""
    cands = [orig_url]
    if "seriesdonghua" in host.lower():
        for tld in (".net", ".gg", ".org", ".io", ".la"):
            alt_host = re.sub(r"\.[a-z]{2,6}$", tld, host, flags=re.IGNORECASE)
            if alt_host != host:
                alt_url = orig_url.replace(host, alt_host)
                if alt_url not in cands:
                    cands.append(alt_url)
    elif "donghualife" in host.lower():
        for tld in (".net", ".gg", ".org", ".la"):
            alt_host = re.sub(r"\.[a-z]{2,6}$", tld, host, flags=re.IGNORECASE)
            if alt_host != host:
                alt_url = orig_url.replace(host, alt_host)
                if alt_url not in cands:
                    cands.append(alt_url)
    return cands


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
            m_res = re.search(r"RESOLUTION=\d+x(\d+)", pending_inf)
            if m_res:
                height = int(m_res.group(1))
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
        num = int(m.group(1) or m.group(2))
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
    if any(low.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".css", ".svg", ".ico", ".woff2")):
        return False
    return True


def _rank_media_url(u: str) -> tuple[int, int]:
    low = u.lower()
    if ".m3u8" in low:
        return (0, 0 if "master" in low or "playlist" in low else 1)
    if ".mpd" in low:
        return (1, 0)
    if ".mp4" in low:
        return (2, 0)
    if ".webm" in low:
        return (3, 0)
    return (4, 0)


def _get_domain_fallbacks(orig_url: str) -> list[str]:
    p = urlparse(orig_url)
    host = p.hostname or ""
    cands = [orig_url]
    if "seriesdonghua" in host.lower():
        for tld in (".net", ".gg", ".org", ".io", ".la"):
            alt_host = re.sub(r"\.[a-z]{2,6}$", tld, host, flags=re.IGNORECASE)
            if alt_host != host:
                alt_url = orig_url.replace(host, alt_host)
                if alt_url not in cands:
                    cands.append(alt_url)
    elif "donghualife" in host.lower():
        for tld in (".net", ".gg", ".org", ".la"):
            alt_host = re.sub(r"\.[a-z]{2,6}$", tld, host, flags=re.IGNORECASE)
            if alt_host != host:
                alt_url = orig_url.replace(host, alt_host)
                if alt_url not in cands:
                    cands.append(alt_url)
    return cands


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
) -> WebSniffResult:
    """Abre una página web en Chromium headless (sin usar /tmp) y captura flujos de video, iframes y cookies."""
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
        if _is_video_embed_url(clean_u, url) and clean_u not in captured_embeds:
            captured_embeds.append(clean_u)

    async def _collect_dom_from_frames() -> None:
        for frame in page.frames:
            try:
                dom_sources = await frame.evaluate(
                    """() => {
                        const urls = [];
                        const embeds = [];
                        document.querySelectorAll('video, video source').forEach(el => {
                            const s = el.currentSrc || el.src || el.getAttribute('data-src');
                            if (s) urls.push(s);
                        });
                        document.querySelectorAll('iframe, [data-src], [data-video], [data-embed], [data-player], [data-url]').forEach(el => {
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
                        const anchors = Array.from(document.querySelectorAll('a[href]')).map(a => [a.href, (a.textContent || '').trim()]);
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
                continue

    try:
        async with async_playwright() as p:
            exe_path = find_playwright_chromium_executable(bin_dir)
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "env": safe_env,
                "downloads_path": str(downloads_dir),
                "user_agent": ua_str,
                "viewport": {"width": 1280, "height": 720},
                "extra_http_headers": {"Accept-Language": "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7"},
                "ignore_https_errors": True,
                "args": [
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
                    f"--disk-cache-dir={disk_cache_dir}",
                ],
            }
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
                await context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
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
                    if resp.status < 400 and any(k in ctype.lower() for k in ("json", "javascript", "text/html")):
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
                                pass

                page.on("request", _on_req)
                page.on("response", lambda resp: _track_task(_on_resp(resp)))

                nav_success = False
                last_nav_exc = None
                for cand_u in _get_domain_fallbacks(url):
                    try:
                        await page.goto(cand_u, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                        nav_success = True
                        break
                    except Exception as nav_exc:
                        last_nav_exc = nav_exc
                        if _is_dns_error(nav_exc):
                            logger.warning("Dominio no pudo resolverse (%s), probando espejo alternativo...", cand_u[:60])
                            continue
                        raise
                if not nav_success:
                    raise RuntimeError(f"No se pudo resolver el dominio de {url} (DNS ERR_NAME_NOT_RESOLVED). Es posible que la página esté caída o haya cambiado de dominio.") from last_nav_exc
                await asyncio.sleep(3.5)
                with contextlib.suppress(Exception):
                    cur_t = (await page.title() or "").lower()
                    if any(k in cur_t for k in ("just a moment", "un momento", "attention required", "cloudflare")):
                        await asyncio.sleep(5.0)
                await _collect_dom_from_frames()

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
                    if clicked_tabs >= 6 or captured_media:
                        break
                    try:
                        loc = page.locator(sel)
                        cnt = min(await loc.count(), 6)
                        if cnt == 0:
                            continue
                        for i in range(cnt):
                            if captured_media or clicked_tabs >= 6:
                                break
                            try:
                                await loc.nth(i).click(timeout=1500, force=True)
                                clicked_tabs += 1
                                await asyncio.sleep(1.8)
                                await _collect_dom_from_frames()
                            except Exception:
                                continue
                    except Exception:
                        continue

                # Pulsa controles de reproducción en la página principal e iframes incrustados (2 intentos por overlays)
                if not captured_media:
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
                        if captured_media:
                            break
                        for selector in selectors:
                            try:
                                loc = target_frame.locator(selector).first
                                if await loc.count() > 0:
                                    await loc.click(timeout=1500, force=True)
                                    await asyncio.sleep(1.5)
                                    if not captured_media:
                                        with contextlib.suppress(Exception):
                                            await loc.click(timeout=1200, force=True)
                                        await asyncio.sleep(1.5)
                                    if captured_media:
                                        break
                            except Exception:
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
                        continue

                if pending_tasks:
                    await asyncio.gather(*list(pending_tasks), return_exceptions=True)
                captured_cookies = await context.cookies()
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
    )
