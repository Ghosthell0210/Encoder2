"""Cliente optimizado para AnimeYT (búsqueda, animes, capítulos y extracción de embeds y descargas en animeyt.cc)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import re
import time
import unicodedata
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlencode, urlparse, urljoin

import aiohttp

from core.ffmpeg_bootstrap import has_curl_cffi
from core.host_extractors import identify_file_host
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.animeyt")

ANIMEYT_BASE = "https://animeyt.cc"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SEARCH_STOPWORDS = frozenset({
    "el", "la", "los", "las", "un", "una", "unos", "unas",
    "de", "del", "al", "en", "y", "o", "con", "por", "para", "sin",
    "the", "of", "and", "or", "in", "on", "to", "a", "an", "for",
    "anime", "capitulo", "cap", "episodio", "temporada",
})

_SEARCH_CACHE: dict[str, tuple[float, list[AnimeYTSearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, AnimeYTPost]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 600.0
_MAX_CACHE_ENTRIES = 64


@dataclass(slots=True)
class AnimeYTSearchResult:
    post_id: str
    title: str
    slug: str
    url: str
    year: str = ""
    rating: str = ""
    overview: str = ""
    poster_url: str = ""


@dataclass(slots=True)
class AnimeYTPlayerSource:
    url: str
    quality: str = ""
    height: int = 0


@dataclass(slots=True)
class AnimeYTDownloadSource:
    url: str
    quality: str = ""
    size_label: str = ""
    size_bytes: int = 0
    provider: str = ""
    height: int = 0


@dataclass(slots=True)
class AnimeYTEpisodeInfo:
    title: str
    slug: str
    episode_number: int
    url: str


@dataclass(slots=True)
class AnimeYTPost:
    post_id: str
    title: str
    slug: str
    url: str
    overview: str = ""
    rating: str = ""
    player_sources: list[AnimeYTPlayerSource] = field(default_factory=list)
    downloads: list[AnimeYTDownloadSource] = field(default_factory=list)
    episodes: list[AnimeYTEpisodeInfo] = field(default_factory=list)


def is_animeyt_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host == "animeyt.cc" or host.endswith(".animeyt.cc")


def parse_animeyt_url(url: str) -> tuple[str, str]:
    parsed = urlparse((url or "").strip())
    segs = [s.strip() for s in parsed.path.split("/") if s.strip()]
    if not segs:
        return "", ""
    if len(segs) >= 2 and segs[1].lower() in {"anime", "episodio", "capitulo", "series"}:
        return segs[1].lower(), segs[0]
    return "", segs[-1]


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")


def _parse_resolution_height(quality_lbl: str = "") -> int:
    low = (quality_lbl or "").lower()
    if "4k" in low or "2160" in low:
        return 2160
    if "1440" in low or "2k" in low:
        return 1440
    if "1080" in low or "fhd" in low:
        return 1080
    if "720" in low or "hd" in low:
        return 720
    if "480" in low or "sd" in low:
        return 480
    if "360" in low:
        return 360
    m = re.search(r"(\d{3,4})p", low)
    if m:
        return int(m.group(1))
    return 0


def _parse_size_bytes(size_str: str) -> int:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(tb|gb|mb|kb)\b", (size_str or "").lower())
    if not m:
        return 0
    val = float(m.group(1).replace(",", "."))
    mult = {"kb": 1024, "mb": 1024**2, "gb": 1024**3, "tb": 1024**4}.get(m.group(2), 1)
    return int(val * mult)


class _AnimeYTSearchHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[AnimeYTSearchResult] = []
        self._in_article = False
        self._current_url = ""
        self._current_title = ""
        self._current_img = ""
        self._current_text_parts: list[str] = []
        self._in_a_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t in {"article", "div"} and any(c in attr_map.get("class", "").lower() for c in ("post", "item", "anime", "box")):
            self._in_article = True
            self._current_url = ""
            self._current_title = ""
            self._current_img = ""
        elif t == "a" and self._in_article:
            href = attr_map.get("href", "")
            if href and ("animeyt.cc" in href or href.startswith("/")):
                self._current_url = urljoin(ANIMEYT_BASE, href)
                self._in_a_title = True
                self._current_text_parts.clear()
        elif t == "img" and self._in_article:
            img = attr_map.get("src") or attr_map.get("data-src") or ""
            if img:
                self._current_img = urljoin(ANIMEYT_BASE, img)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "a" and self._in_a_title:
            self._in_a_title = False
            txt = "".join(self._current_text_parts).strip()
            if txt and not self._current_title:
                self._current_title = txt
        elif t in {"article", "div"} and self._in_article:
            self._in_article = False
            if self._current_url and self._current_title:
                parsed = urlparse(self._current_url)
                segs = [s for s in parsed.path.split("/") if s]
                post_id = segs[0] if segs and segs[0].isdigit() else "0"
                slug = segs[-1] if segs else ""
                if post_id != "0" or slug:
                    self.results.append(
                        AnimeYTSearchResult(
                            post_id=post_id or slug,
                            title=self._current_title,
                            slug=slug,
                            url=self._current_url,
                            poster_url=self._current_img,
                        )
                    )

    def handle_data(self, data: str) -> None:
        if self._in_a_title:
            self._current_text_parts.append(data)


async def search_animeyt(query: str, limit: int = 12) -> list[AnimeYTSearchResult]:
    clean_q = " ".join(query.split()).strip()
    if not clean_q:
        return []
    cache_key = _strip_accents(clean_q).lower()
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _SEARCH_TTL_SEC:
        return cached[1][:limit]

    search_url = _validate_external_url(f"{ANIMEYT_BASE}/?{urlencode({'s': clean_q})}")
    hdrs = {"User-Agent": _UA, "Referer": f"{ANIMEYT_BASE}/"}

    html = ""
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession
            async with AsyncSession(impersonate="chrome", timeout=18) as sess:
                resp = await sess.get(search_url, headers=hdrs, allow_redirects=True)
                if resp.status_code < 400:
                    html = resp.text
        except Exception:
            pass

    if not html:
        try:
            timeout = aiohttp.ClientTimeout(total=18)
            async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
                async with sess.get(search_url, allow_redirects=True) as resp:
                    if resp.status < 400:
                        html = await resp.text(errors="replace")
        except Exception:
            pass

    if not html:
        return []

    parser = _AnimeYTSearchHTMLParser()
    parser.feed(html)
    results = parser.results
    seen = set()
    unique: list[AnimeYTSearchResult] = []
    for r in results:
        if r.url not in seen:
            seen.add(r.url)
            unique.append(r)

    if unique:
        if len(_SEARCH_CACHE) >= _MAX_CACHE_ENTRIES:
            _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))
        _SEARCH_CACHE[cache_key] = (time.monotonic(), unique)
    return unique[:limit]


class _AnimeYTPostHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.overview = ""
        self.player_sources: list[AnimeYTPlayerSource] = []
        self.downloads: list[AnimeYTDownloadSource] = []
        self.episodes: list[AnimeYTEpisodeInfo] = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t in {"h1", "title"}:
            self._in_title = True
        elif t == "iframe":
            src = attr_map.get("src") or attr_map.get("data-src") or ""
            if src.startswith(("http://", "https://")):
                self.player_sources.append(AnimeYTPlayerSource(url=src, quality="Embed"))
        elif t == "a":
            href = attr_map.get("href", "")
            if href:
                low_h = href.lower()
                if "capitulo" in low_h or "episodio" in low_h or "/anime/" in low_h:
                    full_u = urljoin(ANIMEYT_BASE, href)
                    m_ep = re.search(r"(?:capitulo|episodio)[-_]?0*(\d{1,4})", low_h)
                    ep_num = int(m_ep.group(1)) if m_ep else len(self.episodes) + 1
                    self.episodes.append(
                        AnimeYTEpisodeInfo(
                            title=attr_map.get("title", f"Episodio {ep_num}"),
                            slug=urlparse(full_u).path,
                            episode_number=ep_num,
                            url=full_u,
                        )
                    )
                elif any(h in low_h for h in ("gofile", "pixeldrain", "mediafire", "mega", "1fichier")):
                    self.downloads.append(
                        AnimeYTDownloadSource(
                            url=urljoin(ANIMEYT_BASE, href),
                            quality=attr_map.get("class", "HD"),
                            provider=identify_file_host(href) or "direct",
                        )
                    )

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"h1", "title"}:
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and not self.title:
            self.title = data.strip()


async def fetch_animeyt_post(url: str) -> AnimeYTPost | None:
    if not is_animeyt_url(url):
        return None
    cache_key = url.strip().lower()
    cached = _POST_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _POST_TTL_SEC:
        return cached[1]

    val_url = _validate_external_url(url)
    hdrs = {"User-Agent": _UA, "Referer": f"{ANIMEYT_BASE}/"}

    html = ""
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession
            async with AsyncSession(impersonate="chrome", timeout=18) as sess:
                resp = await sess.get(val_url, headers=hdrs, allow_redirects=True)
                if resp.status_code < 400:
                    html = resp.text
        except Exception:
            pass

    if not html:
        try:
            timeout = aiohttp.ClientTimeout(total=18)
            async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
                async with sess.get(val_url, allow_redirects=True) as resp:
                    if resp.status < 400:
                        html = await resp.text(errors="replace")
        except Exception:
            pass

    if not html:
        return None

    parser = _AnimeYTPostHTMLParser()
    parser.feed(html)

    parsed = urlparse(val_url)
    segs = [s for s in parsed.path.split("/") if s]
    post_id = segs[0] if segs and segs[0].isdigit() else "0"
    slug = segs[-1] if segs else "anime"
    title = parser.title or slug.replace("-", " ").title()

    post = AnimeYTPost(
        post_id=post_id or slug,
        title=title,
        slug=slug,
        url=val_url,
        player_sources=parser.player_sources,
        downloads=parser.downloads,
        episodes=parser.episodes,
    )

    if len(_POST_CACHE) >= _MAX_CACHE_ENTRIES:
        _POST_CACHE.pop(next(iter(_POST_CACHE)))
    _POST_CACHE[cache_key] = (time.monotonic(), post)
    return post


def rank_animeyt_sources(post: AnimeYTPost, max_height: int | None = None) -> tuple[list[str], list[str], list[str]]:
    embeds = [s.url for s in post.player_sources]
    direct_hosts = [d.url for d in post.downloads if identify_file_host(d.url)]
    magnets: list[str] = []
    return embeds, direct_hosts, magnets
