"""Sniffer web Playwright Chromium para extraer transmisiones HLS/DASH/MP4 y capítulos."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

from core.ffmpeg_bootstrap import (
    _disk_base_dir,
    _register_local_site_packages,
    build_disk_safe_env,
    ensure_playwright_chromium,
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
    variants: list[SniffedStreamVariant] = field(default_factory=list)
    chapters: list[DetectedChapter] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)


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


async def sniff_web_media(
    url: str,
    bin_dir: Path | None = None,
    timeout_sec: float = 28.0,
) -> WebSniffResult:
    """Abre una página web en Chromium headless (sin usar /tmp) y captura flujos de video."""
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
    tempfile.tempdir = safe_env["TMPDIR"]
    _register_local_site_packages(_disk_base_dir(bin_dir))

    if not is_playwright_available() or find_playwright_chromium_executable(bin_dir) is None:
        ok, msg = await asyncio.to_thread(ensure_playwright_chromium, bin_dir)
        if not ok:
            raise RuntimeError(f"Playwright/Chromium no disponible: {msg}")

    from playwright.async_api import async_playwright

    disk_tmp_root = Path(safe_env["TMPDIR"])
    user_data_dir = disk_tmp_root / f"pw_profile_{os.getpid()}"
    disk_cache_dir = user_data_dir / "cache"
    downloads_dir = user_data_dir / "downloads"
    user_data_dir.mkdir(parents=True, exist_ok=True)
    disk_cache_dir.mkdir(parents=True, exist_ok=True)
    downloads_dir.mkdir(parents=True, exist_ok=True)

    captured_media: list[str] = []
    captured_headers: dict[str, str] = {"Referer": url}
    title = ""
    raw_links: list[tuple[str, str]] = []

    try:
        async with async_playwright() as p:
            exe_path = find_playwright_chromium_executable(bin_dir)
            launch_kwargs: dict = {
                "headless": True,
                "env": safe_env,
                "downloads_path": str(downloads_dir),
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-crash-reporter",
                    "--no-first-run",
                    "--disable-extensions",
                    f"--user-data-dir={user_data_dir}",
                    f"--disk-cache-dir={disk_cache_dir}",
                ],
            }
            if exe_path is not None and os.path.exists(exe_path):
                launch_kwargs["executable_path"] = str(exe_path)

            browser = await p.chromium.launch(**launch_kwargs)
            try:
                context = await browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                    ignore_https_errors=True,
                )
                page = await context.new_page()

                def _on_req(req) -> None:
                    r_url = str(req.url)
                    low = r_url.lower()
                    if any(ext in low for ext in (".m3u8", ".mpd", ".mp4", ".webm", "master.txt", "playlist")):
                        if r_url not in captured_media:
                            captured_media.append(r_url)
                            hdrs = req.headers or {}
                            if hdrs.get("user-agent"):
                                captured_headers["User-Agent"] = hdrs["user-agent"]
                            if hdrs.get("referer"):
                                captured_headers["Referer"] = hdrs["referer"]

                page.on("request", _on_req)
                await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                await asyncio.sleep(3.5)

                # Intenta pulsar botones de reproducción comunes si aún no apareció ningún stream
                if not captured_media:
                    for selector in ("video", ".play", "#play", "button[aria-label*='Play' i]", ".vjs-big-play-button"):
                        try:
                            loc = page.locator(selector).first
                            if await loc.count() > 0:
                                await loc.click(timeout=1500)
                                await asyncio.sleep(2.0)
                                if captured_media:
                                    break
                        except Exception:
                            continue

                title = (await page.title()) or ""
                dom_sources = await page.evaluate(
                    """() => {
                        const urls = [];
                        document.querySelectorAll('video, video source, iframe').forEach(el => {
                            const s = el.currentSrc || el.src;
                            if (s && s.startsWith('http')) urls.push(s);
                        });
                        const anchors = Array.from(document.querySelectorAll('a[href]')).map(a => [a.href, (a.textContent || '').trim()]);
                        return { urls, anchors };
                    }"""
                )
                for u in dom_sources.get("urls") or []:
                    if any(ext in u.lower() for ext in (".m3u8", ".mpd", ".mp4", ".webm")) and u not in captured_media:
                        captured_media.append(u)
                for href, txt in dom_sources.get("anchors") or []:
                    raw_links.append((str(href), str(txt)))
            finally:
                await browser.close()
    finally:
        shutil.rmtree(user_data_dir, ignore_errors=True)

    chapters = detect_chapters_from_candidates(url, title, raw_links)
    return WebSniffResult(
        page_url=url,
        title=title.strip(),
        media_urls=captured_media,
        chapters=chapters,
        headers=captured_headers,
    )
