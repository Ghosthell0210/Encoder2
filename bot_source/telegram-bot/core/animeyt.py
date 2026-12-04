"""Cliente optimizado para AnimeYT (búsqueda, series, películas, multi-audio Mytsumi y descarga en animeyt.cc)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import logging
import re
import time
import unicodedata
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import aiohttp

from core.ffmpeg_bootstrap import has_curl_cffi
from core.host_extractors import identify_file_host
from core.web_sniffer import _validate_external_url

if TYPE_CHECKING:
    from core.series_extractor import SeriesCatalog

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

_AUDIO_LANG_ORDER: dict[str, int] = {
    "sub": 0,
    "lat": 1,
    "cast": 2,
}

_AUDIO_LANG_LABELS: dict[str, str] = {
    "sub": "Sub Español",
    "lat": "Latino",
    "cast": "Castellano",
}

_DIRECT_HOST_PRIO: dict[str, int] = {
    "pixeldrain": 0,
    "gofile": 1,
    "mega": 2,
    "mediafire": 3,
    "buzzheavier": 4,
    "gdrive": 5,
    "dropbox": 6,
    "krakenfiles": 7,
    "1fichier": 8,
}

_IGNORED_EXTERNAL_HOSTS = (
    "animeyt.cc",
    "linktr.ee",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "tiktok.com",
    "discord.gg",
    "discord.com",
    "t.me",
    "telegram.me",
    "youtube.com",
    "youtu.be",
    "google.com",
    "googletagmanager.com",
    "cloudflare.com",
    "disqus.com",
    "gravatar.com",
    "wordpress.org",
    "w3.org",
)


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
    post_type: str = ""


@dataclass(slots=True)
class AnimeYTPlayerSource:
    url: str
    quality: str = ""
    height: int = 0
    label: str = ""
    audio_lang: str = ""
    audio_label: str = ""


@dataclass(slots=True)
class AnimeYTDownloadSource:
    url: str
    quality: str = ""
    size_label: str = ""
    size_bytes: int = 0
    provider: str = ""
    height: int = 0
    audio_lang: str = ""
    audio_label: str = ""


@dataclass(slots=True)
class AnimeYTEpisodeInfo:
    title: str
    slug: str
    episode_number: int
    url: str
    season_number: int = 1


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
    post_type: str = ""
    audio_options: list[tuple[str, str]] = field(default_factory=list)
    resolved_from_url: str = ""
    poster_url: str = ""


def clear_animeyt_cache() -> None:
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()


def is_animeyt_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host == "animeyt.cc" or host.endswith(".animeyt.cc")


def is_mytsumi_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host == "mytsumi.com" or host.endswith(".mytsumi.com")


def parse_animeyt_url(url: str) -> tuple[str, str]:
    parsed = urlparse((url or "").strip())
    segs = [s.strip() for s in parsed.path.split("/") if s.strip()]
    if not segs:
        return "", ""
    if len(segs) >= 2 and segs[1].lower() in {"anime", "episodio", "capitulo", "series"}:
        return segs[1].lower(), segs[0]
    if len(segs) >= 2 and segs[0].lower() in {"tv", "pelicula", "anime"}:
        return segs[0].lower(), segs[1]
    return "", segs[-1]


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")


def _clean_url_attr(raw: str, base_url: str = ANIMEYT_BASE) -> str:
    clean = re.sub(r"[\r\n\t]+", "", (raw or "")).strip()
    if not clean:
        return ""
    low = clean.lower()
    if low in {"about:blank", "#"} or low.startswith(("javascript:", "data:", "mailto:")):
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    return urljoin(base_url, clean)


def _clean_animeyt_title(raw: str) -> str:
    txt = " ".join((raw or "").split()).strip()
    if not txt:
        return ""
    txt = re.sub(r"\s*[-–|·]\s*AnimeYT(?:\.[a-z]+)?\s*$", "", txt, flags=re.IGNORECASE).strip()
    txt = re.sub(r"\s+Pel[ií]cula\s+Completa\s*$", "", txt, flags=re.IGNORECASE).strip()
    txt = re.sub(r"\s+Sub\s+Espa[ñn]ol\s*$", "", txt, flags=re.IGNORECASE).strip()
    return txt.strip(" -–|·")


def _stable_post_id(url: str, segs: list[str]) -> str:
    if segs and segs[0].isdigit():
        return segs[0]
    norm = (url or "").strip().rstrip("/").lower()
    return hashlib.md5(norm.encode("utf-8")).hexdigest()[:10]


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
    m = re.search(r"(\d{3,4})\s*p", low)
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


def _normalize_audio_lang(raw: str) -> tuple[str, str]:
    low = _strip_accents(raw or "").lower().strip()
    if not low:
        return "", ""
    if "lat" in low:
        return "lat", _AUDIO_LANG_LABELS["lat"]
    if "cast" in low or "espana" in low:
        return "cast", _AUDIO_LANG_LABELS["cast"]
    if "sub" in low or "jap" in low:
        return "sub", _AUDIO_LANG_LABELS["sub"]
    return low[:12], (raw or "").strip()[:24]


async def _fetch_text_http(url: str, *, referer: str = f"{ANIMEYT_BASE}/", timeout_sec: float = 18.0) -> str:
    val_url = _validate_external_url(url)
    hdrs = {"User-Agent": _UA, "Referer": referer}

    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=timeout_sec) as sess:
                resp = await sess.get(val_url, headers=hdrs, allow_redirects=True)
                if resp.status_code < 400 and resp.text:
                    return resp.text
        except Exception as exc:
            logger.debug("curl_cffi GET falló (%s): %s", val_url[:80], exc)

    try:
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
            async with sess.get(val_url, allow_redirects=True) as resp:
                if resp.status < 400:
                    return await resp.text(errors="replace")
    except Exception as exc:
        logger.debug("aiohttp GET falló (%s): %s", val_url[:80], exc)
    return ""


class _AnimeYTSearchHTMLParser(HTMLParser):
    """Parser de tarjetas de búsqueda en AnimeYT con seguimiento real de anidamiento."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[AnimeYTSearchResult] = []
        self._card_tag = ""
        self._card_depth = 0

        self._card_url = ""
        self._heading_title = ""
        self._alt_title = ""
        self._fallback_link_title = ""
        self._poster_url = ""
        self._rating = ""
        self._meta_text = ""

        self._in_heading = False
        self._heading_parts: list[str] = []
        self._in_a = False
        self._a_parts: list[str] = []
        self._in_score = False
        self._score_parts: list[str] = []
        self._in_p = False
        self._p_parts: list[str] = []
        self._skip_span_depth = 0

    def _reset_card(self) -> None:
        self._card_url = ""
        self._heading_title = ""
        self._alt_title = ""
        self._fallback_link_title = ""
        self._poster_url = ""
        self._rating = ""
        self._meta_text = ""
        self._in_heading = False
        self._heading_parts.clear()
        self._in_a = False
        self._a_parts.clear()
        self._in_score = False
        self._score_parts.clear()
        self._in_p = False
        self._p_parts.clear()
        self._skip_span_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        cls_low = attr_map.get("class", "").lower()

        if self._card_depth == 0:
            is_card = (
                (t == "article" and any(c in cls_low for c in ("aniyt-anime-card", "post", "item", "anime", "box")))
                or (t == "div" and any(c in cls_low for c in ("aniyt-anime-card", "anime-card", "post-item")))
            )
            if is_card:
                self._card_tag = t
                self._card_depth = 1
                self._reset_card()
                return
            return

        if t == self._card_tag:
            self._card_depth += 1

        if t in {"h2", "h3", "h4"}:
            self._in_heading = True
            self._heading_parts.clear()
        elif t == "a":
            href = _clean_url_attr(attr_map.get("href", ""))
            if href and is_animeyt_url(href):
                if not self._card_url or self._in_heading:
                    self._card_url = href
            self._in_a = True
            self._a_parts.clear()
        elif t == "img":
            img = _clean_url_attr(attr_map.get("data-src") or attr_map.get("src") or "")
            if img and not self._poster_url:
                self._poster_url = img
            alt = " ".join((attr_map.get("alt") or "").split()).strip()
            if alt and not self._alt_title:
                self._alt_title = alt
        elif t == "span":
            if "aniyt-card-score" in cls_low:
                self._in_score = True
                self._score_parts.clear()
            elif any(x in cls_low for x in ("aniyt-anime-type", "aniyt-card-scan")):
                self._skip_span_depth += 1
            elif self._skip_span_depth > 0:
                self._skip_span_depth += 1
        elif t == "p":
            self._in_p = True
            self._p_parts.clear()

    def handle_endtag(self, tag: str) -> None:
        if self._card_depth <= 0:
            return
        t = tag.lower()

        if t == "a" and self._in_a:
            self._in_a = False
            txt = " ".join("".join(self._a_parts).split()).strip()
            if txt and self._in_heading:
                self._heading_title = txt
            elif txt and not self._fallback_link_title:
                self._fallback_link_title = txt
        elif t in {"h2", "h3", "h4"} and self._in_heading:
            self._in_heading = False
            txt = " ".join("".join(self._heading_parts).split()).strip()
            if txt and not self._heading_title:
                self._heading_title = txt
        elif t == "span":
            if self._in_score:
                self._in_score = False
                self._rating = " ".join("".join(self._score_parts).split()).lstrip("★ ").strip()
            elif self._skip_span_depth > 0:
                self._skip_span_depth -= 1
        elif t == "p" and self._in_p:
            self._in_p = False
            txt = " ".join("".join(self._p_parts).split()).strip()
            if txt:
                self._meta_text = txt

        if t == self._card_tag:
            self._card_depth -= 1
            if self._card_depth == 0:
                title = self._heading_title or self._alt_title or self._fallback_link_title
                if self._card_url and title:
                    parsed = urlparse(self._card_url)
                    segs = [s for s in parsed.path.split("/") if s]
                    slug = segs[-1] if segs else ""
                    ptype = segs[0].lower() if segs and segs[0].lower() in {"pelicula", "tv"} else (
                        "episode" if len(segs) >= 2 and segs[1].lower() == "anime" else ""
                    )
                    m_year = re.search(r"\b((?:19|20)\d{2})\b", f"{title} {self._meta_text}")
                    year = m_year.group(1) if m_year else ""
                    self.results.append(
                        AnimeYTSearchResult(
                            post_id=_stable_post_id(self._card_url, segs),
                            title=title,
                            slug=slug,
                            url=self._card_url,
                            year=year,
                            rating=self._rating,
                            poster_url=self._poster_url,
                            post_type=ptype,
                        )
                    )
                self._card_tag = ""

    def handle_data(self, data: str) -> None:
        if self._card_depth <= 0:
            return
        if self._in_score:
            self._score_parts.append(data)
            return
        if self._skip_span_depth > 0:
            return
        if self._in_heading:
            self._heading_parts.append(data)
        if self._in_a:
            self._a_parts.append(data)
        if self._in_p:
            self._p_parts.append(data)


async def search_animeyt(query: str, limit: int = 12) -> list[AnimeYTSearchResult]:
    clean_q = " ".join(query.split()).strip()
    if not clean_q:
        return []
    cache_key = _strip_accents(clean_q).lower()
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _SEARCH_TTL_SEC:
        return cached[1][:limit]

    search_url = f"{ANIMEYT_BASE}/?{urlencode({'s': clean_q})}"
    html = await _fetch_text_http(search_url, referer=f"{ANIMEYT_BASE}/")
    if not html:
        return []

    parser = _AnimeYTSearchHTMLParser()
    parser.feed(html)
    parser.close()

    seen: set[str] = set()
    unique: list[AnimeYTSearchResult] = []
    for r in parser.results:
        norm_u = r.url.rstrip("/").lower()
        if norm_u not in seen:
            seen.add(norm_u)
            unique.append(r)

    if unique:
        if len(_SEARCH_CACHE) >= _MAX_CACHE_ENTRIES:
            _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))
        _SEARCH_CACHE[cache_key] = (time.monotonic(), unique)
    return unique[:limit]


class _AnimeYTPostHTMLParser(HTMLParser):
    """Extrae título, iframes reales (con data-src), tarjetas de episodios y descargas directas."""

    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.h1_title = ""
        self.doc_title = ""
        self.overview = ""
        self.poster_url = ""
        self.player_sources: list[AnimeYTPlayerSource] = []
        self.downloads: list[AnimeYTDownloadSource] = []
        self.episodes: list[AnimeYTEpisodeInfo] = []
        self.block_values: list[str] = []

        self._seen_iframes: set[str] = set()
        self._seen_downloads: set[str] = set()
        self._seen_episodes: set[str] = set()

        self._in_h1 = False
        self._h1_parts: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._in_main = False
        self._in_aside_or_footer = 0

        self._in_ep_card = False
        self._ep_card_url = ""
        self._ep_card_title = ""
        self._ep_card_code = ""
        self._ep_card_search = ""
        self._in_ep_code = False
        self._ep_code_parts: list[str] = []
        self._in_ep_heading = False
        self._ep_heading_parts: list[str] = []

        self._in_block_select = False
        self._last_source_label = ""
        self._pending_iframe_label = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        cls_low = attr_map.get("class", "").lower()

        if t == "main":
            self._in_main = True
        elif t in {"aside", "footer", "nav"}:
            self._in_aside_or_footer += 1
        elif t == "h1" and not self.h1_title:
            self._in_h1 = True
            self._h1_parts.clear()
        elif t == "title" and not self.doc_title:
            self._in_title = True
            self._title_parts.clear()
        elif t == "meta":
            m_prop = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
            m_content = (attr_map.get("content") or "").strip()
            if m_content:
                if m_prop in {"og:image", "twitter:image"} and not self.poster_url:
                    img_u = _clean_url_attr(m_content, self.page_url)
                    if img_u.startswith(("http://", "https://")):
                        self.poster_url = img_u
                elif m_prop in {"og:description", "description"} and not self.overview:
                    self.overview = " ".join(m_content.split()).strip()[:320]
        elif t == "button":
            lbl = (attr_map.get("data-source-label") or "").strip()
            if lbl:
                self._pending_iframe_label = lbl
        elif t == "select" and attr_map.get("name", "").lower() == "ep_bloque":
            self._in_block_select = True
        elif t == "option" and self._in_block_select:
            val = (attr_map.get("value") or "").strip()
            if val and val not in self.block_values:
                self.block_values.append(val)
        elif t == "iframe":
            if "data-aniyt-trailer-frame" in attr_map:
                return
            cand_raw = ""
            for attr_name in ("data-src", "data-lazy-src", "src"):
                cleaned = _clean_url_attr(attr_map.get(attr_name, ""), self.page_url)
                if cleaned.startswith(("http://", "https://")):
                    cand_raw = cleaned
                    break
            if cand_raw and cand_raw not in self._seen_iframes:
                host = (urlparse(cand_raw).hostname or "").lower()
                if not any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_EXTERNAL_HOSTS):
                    self._seen_iframes.add(cand_raw)
                    lbl = self._pending_iframe_label or "Embed"
                    self._pending_iframe_label = ""
                    self.player_sources.append(
                        AnimeYTPlayerSource(url=cand_raw, quality="Embed", label=lbl)
                    )
        elif t == "article" and ("aniyt-episode-card" in cls_low or "data-aniyt-episode-card" in attr_map):
            self._in_ep_card = True
            self._ep_card_url = ""
            self._ep_card_title = ""
            self._ep_card_code = ""
            self._ep_card_search = " ".join((attr_map.get("data-episode-search") or "").split()).strip()
        elif self._in_ep_card:
            if t == "a":
                href = _clean_url_attr(attr_map.get("href", ""), self.page_url)
                if href and is_animeyt_url(href) and not self._ep_card_url:
                    self._ep_card_url = href
            elif t == "span" and "aniyt-card-code" in cls_low:
                self._in_ep_code = True
                self._ep_code_parts.clear()
            elif t in {"h2", "h3", "h4"}:
                self._in_ep_heading = True
                self._ep_heading_parts.clear()
        elif t == "a" and self._in_aside_or_footer == 0:
            href = _clean_url_attr(attr_map.get("href", ""), self.page_url)
            if not href.startswith(("http://", "https://")):
                return
            host = (urlparse(href).hostname or "").lower()
            if any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_EXTERNAL_HOSTS):
                if is_animeyt_url(href):
                    low_p = urlparse(href).path.lower()
                    if re.search(r"/\d+/anime/", low_p) or "capitulo" in low_p or "episodio" in low_p:
                        self._maybe_add_episode_link(
                            href,
                            title_hint=attr_map.get("title") or attr_map.get("aria-label") or "",
                        )
                return

            fhost = identify_file_host(href)
            if fhost and href not in self._seen_downloads:
                self._seen_downloads.add(href)
                self.downloads.append(
                    AnimeYTDownloadSource(
                        url=href,
                        quality=attr_map.get("class", "HD"),
                        provider=fhost,
                        height=_parse_resolution_height(attr_map.get("title", "") or href),
                    )
                )

    def _maybe_add_episode_link(self, href: str, title_hint: str = "", code_hint: str = "") -> None:
        norm_u = href.rstrip("/").lower()
        if norm_u in self._seen_episodes or norm_u == self.page_url.rstrip("/").lower():
            return
        parsed = urlparse(href)
        low_p = parsed.path.lower()
        m_ep = re.search(r"(?:capitulo|episodio|ep)[-_]?0*(\d{1,4})\b", low_p)
        if not m_ep and code_hint:
            m_ep = re.search(r"\b(?:ep|cap)?\s*0*(\d{1,4})\b", code_hint, re.IGNORECASE)
        if m_ep:
            ep_num = int(m_ep.group(1))
        elif "movie" in code_hint.lower() or "/pelicula/" in self.page_url.lower():
            ep_num = len(self.episodes) + 1
        else:
            ep_num = len(self.episodes) + 1

        self._seen_episodes.add(norm_u)
        clean_title = " ".join((title_hint or f"Episodio {ep_num}").split()).strip()
        self.episodes.append(
            AnimeYTEpisodeInfo(
                title=clean_title,
                slug=parsed.path,
                episode_number=ep_num,
                url=href,
            )
        )

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "main":
            self._in_main = False
        elif t in {"aside", "footer", "nav"} and self._in_aside_or_footer > 0:
            self._in_aside_or_footer -= 1
        elif t == "h1" and self._in_h1:
            self._in_h1 = False
            txt = " ".join("".join(self._h1_parts).split()).strip()
            if txt:
                self.h1_title = txt
        elif t == "title" and self._in_title:
            self._in_title = False
            txt = " ".join("".join(self._title_parts).split()).strip()
            if txt:
                self.doc_title = txt
        elif t == "select" and self._in_block_select:
            self._in_block_select = False
        elif self._in_ep_card:
            if t == "span" and self._in_ep_code:
                self._in_ep_code = False
                self._ep_card_code = " ".join("".join(self._ep_code_parts).split()).strip()
            elif t in {"h2", "h3", "h4"} and self._in_ep_heading:
                self._in_ep_heading = False
                self._ep_card_title = " ".join("".join(self._ep_heading_parts).split()).strip()
            elif t == "article":
                self._in_ep_card = False
                if self._ep_card_url:
                    self._maybe_add_episode_link(
                        self._ep_card_url,
                        title_hint=self._ep_card_title or self._ep_card_search,
                        code_hint=self._ep_card_code,
                    )

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self._h1_parts.append(data)
        if self._in_title:
            self._title_parts.append(data)
        if self._in_ep_code:
            self._ep_code_parts.append(data)
        if self._in_ep_heading:
            self._ep_heading_parts.append(data)


def _decode_js_assignment(html_text: str, var_name: str, expected_type: type) -> Any:
    """Extrae un literal JSON asignado a una variable JS (ej. `const videoTabs = [...]`)."""
    m = re.search(rf"\b{re.escape(var_name)}\s*=\s*", html_text)
    if not m:
        return None
    start = m.end()
    while start < len(html_text) and html_text[start].isspace():
        start += 1
    if start >= len(html_text):
        return None
    try:
        parsed, _ = json.JSONDecoder().raw_decode(html_text, start)
    except ValueError:
        return None
    return parsed if isinstance(parsed, expected_type) else None


def parse_mytsumi_multi_links(html_text: str, multi_url: str) -> list[tuple[str, str, str]]:
    """Devuelve lista ordenada de (audio_lang, audio_label, contenedor_url) desde multi.php."""
    found: dict[str, tuple[str, str, str]] = {}

    for m in re.finditer(
        r'<a[^>]+href=["\']([^"\']*contenedor\.php[^"\']*)["\'][^>]*>(.*?)</a>',
        html_text or "",
        re.IGNORECASE | re.DOTALL,
    ):
        c_url = _clean_url_attr(m.group(1), multi_url)
        inner_txt = re.sub(r"<[^>]+>", " ", m.group(2))
        lang_code, lang_lbl = _normalize_audio_lang(inner_txt)
        if c_url and lang_code and lang_code not in found:
            found[lang_code] = (lang_code, lang_lbl, c_url)

    qs = parse_qs(urlparse(multi_url).query)
    for key in ("sub", "lat", "cast"):
        cid = (qs.get(key) or [""])[0].strip()
        if cid and key not in found and re.fullmatch(r"[A-Za-z0-9_-]{4,40}", cid):
            c_url = urljoin(multi_url, f"contenedor.php?id={cid}")
            found[key] = (key, _AUDIO_LANG_LABELS[key], c_url)

    return sorted(found.values(), key=lambda item: _AUDIO_LANG_ORDER.get(item[0], 99))


def parse_mytsumi_container_html(
    html_text: str,
    *,
    audio_lang: str = "",
    audio_label: str = "",
) -> tuple[list[AnimeYTPlayerSource], list[AnimeYTDownloadSource]]:
    """Extrae `videoTabs` y `downloadsByQuality` embebidos en mytsumi contenedor.php."""
    players: list[AnimeYTPlayerSource] = []
    downloads: list[AnimeYTDownloadSource] = []

    tabs = _decode_js_assignment(html_text or "", "videoTabs", list) or []
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        if str(tab.get("status") or "active").lower() not in {"active", "1", "true", ""}:
            continue
        if bool(tab.get("is_fake_player")):
            continue
        raw_u = _clean_url_attr(str(tab.get("url") or ""))
        if not raw_u.startswith(("http://", "https://")):
            continue
        tab_name = str(tab.get("tab_name") or tab.get("server") or "Embed").strip()
        players.append(
            AnimeYTPlayerSource(
                url=raw_u,
                quality="HD",
                height=720,
                label=tab_name,
                audio_lang=audio_lang,
                audio_label=audio_label,
            )
        )

    dl_map = _decode_js_assignment(html_text or "", "downloadsByQuality", dict) or {}
    for q_lbl, items in dl_map.items():
        if not isinstance(items, list):
            continue
        h = _parse_resolution_height(str(q_lbl)) or 720
        for item in items:
            if not isinstance(item, dict):
                continue
            dl_u = _clean_url_attr(str(item.get("download_url") or item.get("url") or ""))
            if not dl_u.startswith(("http://", "https://")):
                continue
            fhost = identify_file_host(dl_u)
            if not fhost:
                continue
            downloads.append(
                AnimeYTDownloadSource(
                    url=dl_u,
                    quality=str(q_lbl).strip(),
                    provider=fhost,
                    height=h,
                    audio_lang=audio_lang,
                    audio_label=audio_label,
                )
            )

    return players, downloads


async def _resolve_mytsumi_embed(embed_url: str, referer_url: str) -> tuple[
    list[AnimeYTPlayerSource],
    list[AnimeYTDownloadSource],
    list[tuple[str, str]],
]:
    """Desempaqueta un iframe mytsumi (`multi.php` o `contenedor.php`) en sus pistas, descargas y reproductores."""
    parsed = urlparse(embed_url)
    path_low = parsed.path.lower()

    if "contenedor.php" in path_low:
        c_html = await _fetch_text_http(embed_url, referer=referer_url, timeout_sec=16.0)
        if not c_html:
            return [], [], []
        p_list, d_list = parse_mytsumi_container_html(c_html)
        return p_list, d_list, []

    multi_html = await _fetch_text_http(embed_url, referer=referer_url, timeout_sec=16.0)
    lang_entries = parse_mytsumi_multi_links(multi_html, embed_url)
    if not lang_entries:
        return [], [], []

    async def _fetch_lang(code: str, lbl: str, c_url: str) -> tuple[str, str, list[AnimeYTPlayerSource], list[AnimeYTDownloadSource]]:
        c_html = await _fetch_text_http(c_url, referer=embed_url, timeout_sec=16.0)
        if not c_html:
            return code, lbl, [], []
        ps, ds = parse_mytsumi_container_html(c_html, audio_lang=code, audio_label=lbl)
        return code, lbl, ps, ds

    resolved_langs = await asyncio.gather(
        *(_fetch_lang(code, lbl, c_url) for code, lbl, c_url in lang_entries[:4]),
        return_exceptions=True,
    )

    all_players: list[AnimeYTPlayerSource] = []
    all_downloads: list[AnimeYTDownloadSource] = []
    audio_options: list[tuple[str, str]] = []
    for res in resolved_langs:
        if not isinstance(res, tuple):
            continue
        code, lbl, ps, ds = res
        if ps or ds:
            audio_options.append((code, lbl))
            all_players.extend(ps)
            all_downloads.extend(ds)

    return all_players, all_downloads, audio_options


async def fetch_animeyt_post(
    url: str,
    *,
    follow_single_movie: bool = True,
    _hop: int = 0,
) -> AnimeYTPost | None:
    if not is_animeyt_url(url):
        return None

    cache_key = f"{url.strip().lower()}|m={int(follow_single_movie)}"
    cached = _POST_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _POST_TTL_SEC:
        return cached[1]

    val_url = _validate_external_url(url)
    html = await _fetch_text_http(val_url, referer=f"{ANIMEYT_BASE}/")
    if not html:
        return None

    parser = _AnimeYTPostHTMLParser(val_url)
    parser.feed(html)
    parser.close()

    parsed = urlparse(val_url)
    segs = [s for s in parsed.path.split("/") if s]
    post_id = _stable_post_id(val_url, segs)
    slug = segs[-1] if segs else "anime"
    url_kind, _ = parse_animeyt_url(val_url)
    raw_title = parser.h1_title or parser.doc_title or slug.replace("-", " ").title()
    title = _clean_animeyt_title(raw_title) or slug.replace("-", " ").title()

    episodes = list(parser.episodes)

    # Series largas (>50 capítulos): cargar bloques adicionales `ep_bloque` si existen
    if url_kind in {"tv", "pelicula"} and len(parser.block_values) > 1:
        extra_blocks = [b for b in parser.block_values if b != "0"][:15]
        if extra_blocks:
            base_clean = val_url.split("#", 1)[0].split("?", 1)[0]

            async def _fetch_block(blk: str) -> list[AnimeYTEpisodeInfo]:
                blk_url = f"{base_clean}?{urlencode({'ep_bloque': blk, 'ep_orden': 'ASC'})}"
                blk_html = await _fetch_text_http(blk_url, referer=val_url)
                if not blk_html:
                    return []
                bp = _AnimeYTPostHTMLParser(blk_url)
                bp.feed(blk_html)
                bp.close()
                return bp.episodes

            blk_results = await asyncio.gather(
                *(_fetch_block(b) for b in extra_blocks),
                return_exceptions=True,
            )
            seen_ep_urls = {ep.url.rstrip("/").lower() for ep in episodes}
            for res in blk_results:
                if not isinstance(res, list):
                    continue
                for ep in res:
                    nu = ep.url.rstrip("/").lower()
                    if nu not in seen_ep_urls:
                        seen_ep_urls.add(nu)
                        episodes.append(ep)

    episodes.sort(key=lambda e: (e.episode_number, e.url))

    # Película de entrega única (/pelicula/... -> 1 capítulo /<id>/anime/...)
    if (
        follow_single_movie
        and _hop == 0
        and url_kind == "pelicula"
        and not parser.player_sources
        and not parser.downloads
        and len(episodes) == 1
    ):
        watch_post = await fetch_animeyt_post(
            episodes[0].url,
            follow_single_movie=False,
            _hop=1,
        )
        if watch_post is not None:
            if title and (not watch_post.title or len(title) >= len(watch_post.title) * 0.7):
                watch_post.title = title
            watch_post.resolved_from_url = val_url
            if parser.poster_url and not watch_post.poster_url:
                watch_post.poster_url = parser.poster_url
            if parser.overview and not watch_post.overview:
                watch_post.overview = parser.overview
            if len(_POST_CACHE) >= _MAX_CACHE_ENTRIES:
                _POST_CACHE.pop(next(iter(_POST_CACHE)))
            _POST_CACHE[cache_key] = (time.monotonic(), watch_post)
            return watch_post

    # Desempaquetar contenedores Mytsumi (Sub / Latino / Castellano + descargas directas)
    final_players: list[AnimeYTPlayerSource] = []
    final_downloads: list[AnimeYTDownloadSource] = list(parser.downloads)
    audio_options: list[tuple[str, str]] = []
    seen_audio: set[str] = set()
    seen_player_urls: set[str] = set()
    seen_dl_urls: set[str] = {d.url for d in final_downloads}

    for src in parser.player_sources:
        if is_mytsumi_url(src.url):
            m_players, m_dls, m_audios = await _resolve_mytsumi_embed(src.url, val_url)
            for code, lbl in m_audios:
                if code not in seen_audio:
                    seen_audio.add(code)
                    audio_options.append((code, lbl))
            for mp in m_players:
                key_p = f"{mp.audio_lang}|{mp.url}"
                if key_p not in seen_player_urls:
                    seen_player_urls.add(key_p)
                    final_players.append(mp)
            for md in m_dls:
                key_d = f"{md.audio_lang}|{md.url}"
                if key_d not in seen_dl_urls:
                    seen_dl_urls.add(key_d)
                    final_downloads.append(md)
            if not m_players and not m_dls and src.url not in seen_player_urls:
                seen_player_urls.add(src.url)
                final_players.append(src)
        else:
            if src.url not in seen_player_urls:
                seen_player_urls.add(src.url)
                final_players.append(src)

    audio_options.sort(key=lambda item: _AUDIO_LANG_ORDER.get(item[0], 99))

    post = AnimeYTPost(
        post_id=post_id,
        title=title,
        slug=slug,
        url=val_url,
        overview=parser.overview,
        player_sources=final_players,
        downloads=final_downloads,
        episodes=episodes,
        post_type=url_kind or ("episode" if final_players or final_downloads else ""),
        audio_options=audio_options,
        poster_url=parser.poster_url,
    )

    if len(_POST_CACHE) >= _MAX_CACHE_ENTRIES:
        _POST_CACHE.pop(next(iter(_POST_CACHE)))
    _POST_CACHE[cache_key] = (time.monotonic(), post)
    return post


def build_animeyt_series_catalog(post: AnimeYTPost) -> SeriesCatalog | None:
    """Convierte un AnimeYTPost de serie (/tv/... o multi-episodio) en un SeriesCatalog interactivo."""
    if not post.episodes:
        return None
    from core.series_extractor import SeasonInfo, SeriesCatalog, SeriesEpisode

    ep_objs = [
        SeriesEpisode(
            series_title=post.title,
            season=ep.season_number or 1,
            episode=ep.episode_number,
            episode_label=f"E{ep.episode_number:02d}",
            title=f"{post.title} - E{ep.episode_number:02d}",
            url=ep.url,
        )
        for ep in post.episodes
    ]
    return SeriesCatalog(
        series_title=post.title,
        series_url=post.url,
        seasons=[
            SeasonInfo(
                season_number=1,
                label="Episodios",
                season_url=post.url,
                episodes=ep_objs,
            )
        ],
    )


def rank_animeyt_sources(
    post: AnimeYTPost,
    max_height: int | None = None,
    audio_lang: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Ordena (embed_urls, direct_host_urls, magnets) priorizando idioma pedido, calidad y fiabilidad."""
    preferred_lang = (audio_lang or "").strip().lower()
    if not preferred_lang and post.audio_options:
        preferred_lang = post.audio_options[0][0]

    def _lang_bucket(item_lang: str) -> int:
        low = (item_lang or "").strip().lower()
        if not preferred_lang or not low:
            return 0
        if low == preferred_lang:
            return 0
        return 1 + _AUDIO_LANG_ORDER.get(low, 10)

    def _dl_priority(src: AnimeYTDownloadSource) -> tuple[int, int, int, int]:
        lb = _lang_bucket(src.audio_lang)
        h = src.height or 0
        fhost = identify_file_host(src.url) or src.provider.lower()
        h_prio = _DIRECT_HOST_PRIO.get(fhost, 20)
        if max_height and max_height > 0:
            fit = 0 if 0 < h <= max_height else (1 if h == 0 else 2)
            return (lb, fit, -h if fit == 0 else h, h_prio)
        return (lb, 0, -h, h_prio)

    direct_hosts: list[str] = []
    seen_dl: set[str] = set()
    for dl in sorted(post.downloads, key=_dl_priority):
        fhost = identify_file_host(dl.url)
        if not fhost:
            continue
        if dl.url not in seen_dl:
            seen_dl.add(dl.url)
            direct_hosts.append(dl.url)

    def _embed_priority(src: AnimeYTPlayerSource) -> tuple[int, int, int]:
        lb = _lang_bucket(src.audio_lang)
        low = src.url.lower()
        lbl = (src.label or "").lower()
        if "ok.ru" in low:
            host_prio = 0
        elif "filemoon" in low or "bysesukior" in low or "moon" in lbl:
            host_prio = 1
        elif "my.mail.ru" in low or "streamtape" in low:
            host_prio = 2
        elif "mega.nz/embed" in low:
            host_prio = 3
        elif "rpmvid" in low or "abyss" in low:
            host_prio = 5
        else:
            host_prio = 4
        h = src.height or 720
        return (lb, host_prio, -h)

    embeds: list[str] = []
    seen_emb: set[str] = set()
    for ps in sorted(post.player_sources, key=_embed_priority):
        if ps.url not in seen_emb:
            seen_emb.add(ps.url)
            embeds.append(ps.url)

    return embeds, direct_hosts, []
