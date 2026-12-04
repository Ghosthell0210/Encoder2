"""Extractor inteligente de series, temporadas y capítulos para sitios de donghua y streaming web."""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import aiohttp

from core import net_guard
from core.ffmpeg_bootstrap import has_curl_cffi
from core.web_sniffer import (
    _get_domain_fallbacks,
    _host_resolves_dns,
    clear_failed_dns_cache,
    sniff_web_media,
)

logger = logging.getLogger("hydrocompress.series")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

KNOWN_SERIES_HOSTS = (
    "donghualife.com",
    "seriesdonghua.com",
    "xiansear.net",
    "donghuastream",
    "animeflv",
    "jkanime",
    "tioanime",
    "monoschinos",
    "animedao",
    "luciferdonghua",
    "myanime",
)

_EPISODE_PATH_RE = re.compile(
    r"(?:[-_/]|^)(?:episodio|episode|capitulo|cap|ep)[-_]?x?0*(\d{1,4})(?:[./_-]|$)",
    re.IGNORECASE,
)

_EP_TITLE_SUFFIX_RE = re.compile(
    r"[-_\s]+(?:episodio|episode|capitulo|cap|ep)[-_\s]*x?0*(\d{1,4})(?:[-_\s].*)?$",
    re.IGNORECASE,
)

_NXM_SLUG_RE = re.compile(
    r"^(.*?)[-_]+(\d{1,2})x0*(\d{1,4})(?:[-_].*)?$",
    re.IGNORECASE,
)

_SEASON_IN_SLUG_RE = re.compile(
    r"^(.*?)[-_]+(?:temporada[-_]*|season[-_]*|temp[-_]*|t|s)?(\d{1,2})$",
    re.IGNORECASE,
)

_SEASON_WORD_RE = re.compile(
    r"(?:temporada|season|temp)\s*0*(\d{1,2})\b|\bT\s*0*(\d{1,2})\b|\bS0*(\d{1,2})\b",
    re.IGNORECASE,
)

_EXPLICIT_SEASON_HEADING_RE = re.compile(
    r"^(?:temporada|season|temp|t|s)\s*0*(\d{1,2})(?:\s*[:\-–].*)?$",
    re.IGNORECASE,
)

_PAGINATION_RE = re.compile(
    r"(?:/page/|/pagina/|[?&](?:page|paged|pag|p)=)0*(\d{1,3})\b",
    re.IGNORECASE,
)

_CLEAN_SITE_SUFFIX_RE = re.compile(
    r"(?:\s*(?:\||–|—|-|·)\s*(?:seriesdonghua|donghualife|xiansear|ver\s+online|ver\s+donghua|sub\s+espa[ñn]ol|sub\s+esp|hd|online|anime|donghua).*$"
    r"|\s+(?:sub\s+espa[ñn]ol|sub\s+esp)\s*$)",
    re.IGNORECASE,
)

_GENERIC_HEADINGS = {
    "temporada",
    "temporadas",
    "season",
    "seasons",
    "episodio",
    "episodios",
    "episode",
    "episodes",
    "capitulo",
    "capitulos",
    "capítulo",
    "capítulos",
    "lista de capitulos",
    "lista de capítulos",
    "lista de episodios",
    "ver online",
    "comentarios",
    "relacionados",
    "recomendados",
    "inicio",
    "home",
    "menu",
    "menú",
    "buscar",
    "search",
    "donghualife",
    "seriesdonghua",
    "xiansear",
    "serie",
    "series",
    "anime",
    "animes",
    "donghua",
    "donghuas",
    "opciones",
    "servidores",
    "reproductor",
    "player",
    "pagina no encontrada",
    "página no encontrada",
    "page not found",
    "not found",
    "error 404",
    "404",
    "nothing found",
    "no encontrado",
    "no encontrada",
    "no se encontro",
    "no se encontró",
    "error",
    "just a moment",
    "attention required",
    "access denied",
    "cloudflare",
}

_ERROR_PAGE_MARKERS = (
    "página no encontrada",
    "pagina no encontrada",
    "page not found",
    "error 404",
    "nothing found",
    "no se encontró",
    "no se encontro",
    "access denied",
    "403 forbidden",
    "just a moment",
    "attention required",
)

_STOP_SLUGS = {
    "",
    "anime",
    "animes",
    "serie",
    "series",
    "episode",
    "episodio",
    "episodios",
    "genre",
    "genero",
    "generos",
    "category",
    "categoria",
    "tag",
    "page",
    "wp-content",
    "wp-admin",
    "feed",
    "search",
    "buscar",
    "calendario",
    "directorio",
    "peliculas",
    "estrenos",
    "populares",
    "login",
    "register",
}


@dataclass(slots=True)
class SeriesEpisode:
    series_title: str
    season: int
    episode: int
    episode_label: str
    title: str
    url: str

    def formatted_filename(self, ext: str = "mp4") -> str:
        clean_series = (
            "".join(c if c.isalnum() or c in " -_.()[]" else " " for c in self.series_title)
        )
        clean_series = " ".join(clean_series.split()).strip(" .-_") or "Serie"
        clean_ext = ext.lstrip(".") or "mp4"
        ep_tag = f"{self.episode:02d}"
        return f"{clean_series[:64]} - T{self.season:02d}E{ep_tag}.{clean_ext}"


@dataclass(slots=True)
class SeasonInfo:
    season_number: int
    label: str
    season_url: str = ""
    episodes: list[SeriesEpisode] = field(default_factory=list)


@dataclass(slots=True)
class SeriesCatalog:
    series_title: str
    series_url: str
    seasons: list[SeasonInfo] = field(default_factory=list)
    current_episode: SeriesEpisode | None = None
    headers: dict[str, str] = field(default_factory=dict)
    cookies: list[dict[str, Any]] = field(default_factory=list)
    available_resolutions: list[str] = field(default_factory=list)
    sample_episode_bytes: int = 0
    estimated_total_bytes: int = 0
    quality_notes: list[str] = field(default_factory=list)
    poster_url: str = ""
    overview: str = ""
    year: str = ""
    rating: str = ""

    @property
    def total_episodes(self) -> int:
        return sum(len(s.episodes) for s in self.seasons)


def _canonical_series_url(url: str) -> str:
    """Normaliza URL para deduplicar espejos www/no-www y barras finales."""
    clean = (url or "").split("#", 1)[0].strip()
    p = urlparse(clean)
    if not p.scheme or not p.hostname:
        return clean.rstrip("/")
    host = p.hostname.lower().removeprefix("www.")
    port = f":{p.port}" if p.port else ""
    path = p.path.rstrip("/") or "/"
    q = f"?{p.query}" if p.query else ""
    return f"{p.scheme.lower()}://{host}{port}{path}{q}"


def parse_series_episode_selection(
    raw_text: str,
    episodes: list[SeriesEpisode],
) -> tuple[list[int], list[str]]:
    """Convierte texto tipo '1,3,7,9' o '1,3,5-8' en índices válidos de SeasonInfo.episodes."""
    clean = (raw_text or "").strip()
    if not clean or not episodes:
        return [], ([clean] if clean else [])

    low_all = clean.lower()
    if low_all in {"all", "todos", "todo", "*"}:
        return list(range(len(episodes))), []

    ep_num_to_indices: dict[int, list[int]] = {}
    for idx, ep in enumerate(episodes):
        ep_num_to_indices.setdefault(int(ep.episode), []).append(idx)

    # Normaliza separadores coma, punto y coma y espacios manteniendo rangos con guion
    normalized = re.sub(r"\s*[-–—]\s*", "-", clean)
    raw_tokens = [tok.strip() for tok in re.split(r"[,;\s]+", normalized) if tok.strip()]

    matched_indices: set[int] = set()
    invalid_tokens: list[str] = []

    for tok in raw_tokens:
        stripped = re.sub(r"^(?:episodio|episode|cap[ií]tulo|cap\.?|ep\.?|e)\s*", "", tok, flags=re.IGNORECASE).strip()
        if not stripped:
            invalid_tokens.append(tok)
            continue

        m_range = re.fullmatch(r"0*(\d{1,4})-0*(\d{1,4})", stripped)
        if m_range:
            a, b = int(m_range.group(1)), int(m_range.group(2))
            lo, hi = (a, b) if a <= b else (b, a)
            if (hi - lo) > 1000:
                invalid_tokens.append(tok)
                continue
            range_hits = 0
            for num in range(lo, hi + 1):
                for idx in ep_num_to_indices.get(num, ()):
                    matched_indices.add(idx)
                    range_hits += 1
            if range_hits == 0:
                invalid_tokens.append(tok)
            continue

        if re.fullmatch(r"0*\d{1,4}", stripped):
            num = int(stripped)
            hits = ep_num_to_indices.get(num)
            if hits:
                matched_indices.update(hits)
            else:
                invalid_tokens.append(tok)
            continue

        invalid_tokens.append(tok)

    return sorted(matched_indices), invalid_tokens


def is_likely_series_url(url: str) -> bool:
    """Detecta rápidamente URLs de portales de donghua/anime o páginas con capítulos/temporadas."""
    from core.compucalitv import is_compucalitv_series_url, is_compucalitv_url

    if is_compucalitv_url(url):
        return is_compucalitv_series_url(url)

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    low = url.lower()
    if any(k in host for k in KNOWN_SERIES_HOSTS):
        return True
    if any(
        tok in low
        for tok in ("-episodio-", "-capitulo-", "/episode/", "/anime/", "/serie/", "/temporada-")
    ):
        if not any(ext in low for ext in (".mp4", ".m3u8", ".mpd", ".mkv", ".webm", ".torrent")):
            return True
    return False


def _slug_to_title(slug: str) -> str:
    words = [w for w in re.split(r"[-_+\s]+", slug.strip()) if w]
    out: list[str] = []
    small = {"de", "del", "la", "las", "el", "los", "y", "e", "en", "a", "al", "of", "the", "and", "to"}
    for idx, w in enumerate(words):
        lw = w.lower()
        if idx > 0 and lw in small:
            out.append(lw)
        else:
            out.append(lw.capitalize())
    return " ".join(out)


def _is_error_page_title(txt: str) -> bool:
    low = " ".join((txt or "").lower().split())
    if not low:
        return False
    if re.fullmatch(r"(?:error\s*)?(?:403|404|500|502|503)", low):
        return True
    return any(m in low for m in _ERROR_PAGE_MARKERS)


def _is_error_page_html(html_text: str, page_title: str = "") -> bool:
    if _is_error_page_title(page_title):
        return True
    head_snip = (html_text or "")[:6000].lower()
    if any(m in head_snip for m in ("<title>página no encontrada", "<title>pagina no encontrada", "<title>page not found", "<title>404", "error404", "error-404")):
        return True
    return False


def _is_generic_heading(txt: str) -> bool:
    if _is_error_page_title(txt):
        return True
    low = re.sub(r"[^a-z0-9áéíóúñü\s]", " ", (txt or "").lower()).strip()
    low = " ".join(low.split())
    if not low or len(low) < 2:
        return True
    if low in _GENERIC_HEADINGS:
        return True
    if re.fullmatch(
        r"(?:temporadas?|episodios?|cap[ií]tulos?|seasons?|opciones?|servidores?|reproductor)(?:\s+\d+)?",
        low,
    ):
        return True
    return False


def _clean_series_display_title(
    raw_title: str,
    fallback_slug: str = "",
    allow_empty: bool = False,
) -> str:
    txt = html_lib.unescape((raw_title or "").strip())
    txt = re.sub(r"^(?:ver\s+(?:online\s+)?|descargar\s+|watch\s+)", "", txt, flags=re.IGNORECASE).strip()
    txt = _CLEAN_SITE_SUFFIX_RE.sub("", txt).strip()
    txt = _EP_TITLE_SUFFIX_RE.sub("", txt).strip()
    txt = _CLEAN_SITE_SUFFIX_RE.sub("", txt).strip()
    txt = re.sub(
        r"\s*(?:\d{1,2}[ªao°]\s*(?:temporada|season)|(?:temporada|season|temp)\s*0*\d{1,2})\s*$",
        "",
        txt,
        flags=re.IGNORECASE,
    ).strip(" -|:")
    txt = re.sub(r"\s+\d{1,2}$", "", txt).strip()
    if txt and len(txt) >= 2 and not _is_generic_heading(txt) and not _is_error_page_title(txt):
        return txt[:80]
    if fallback_slug:
        return _slug_to_title(fallback_slug)[:80]
    return "" if allow_empty else "Serie"


def parse_series_season_episode(
    url: str,
    raw_title: str = "",
    hint_season: int | None = None,
) -> tuple[str, int, int | None, str]:
    """Extrae (series_slug, season_num, episode_num, clean_series_title) desde una URL/título."""
    parsed = urlparse(url)
    segs = [unquote(s).strip() for s in parsed.path.split("/") if s.strip()]
    slug = segs[-1] if segs else ""
    slug_low = slug.lower()
    slug_low = re.sub(r"\.(?:html?|php)$", "", slug_low)

    ep_num: int | None = None
    m_nxm = _NXM_SLUG_RE.match(slug_low)
    if m_nxm:
        base_slug = m_nxm.group(1).strip("-_")
        hint_season = int(m_nxm.group(2)) if hint_season is None else hint_season
        ep_num = int(m_nxm.group(3))
    else:
        m_ep = _EP_TITLE_SUFFIX_RE.search(slug_low)
        if m_ep:
            ep_num = int(m_ep.group(1))
            base_slug = slug_low[: m_ep.start()].strip("-_")
        else:
            m_ep2 = _EPISODE_PATH_RE.search(slug_low)
            if m_ep2:
                ep_num = int(m_ep2.group(1))
                base_slug = slug_low[: m_ep2.start()].strip("-_")
            else:
                base_slug = slug_low

    if ep_num is None and parsed.query:
        m_qep = re.search(r"(?:^|&)(?:ep|episode|capitulo|cap)=0*(\d{1,4})(?:&|$)", parsed.query, re.IGNORECASE)
        if m_qep:
            ep_num = int(m_qep.group(1))

    if not base_slug and len(segs) >= 2:
        cand_parent = segs[-2].lower()
        if cand_parent not in _STOP_SLUGS:
            base_slug = cand_parent

    if ep_num is None and raw_title:
        m_tep = re.search(
            r"(?:episodio|episode|cap[ií]tulo|cap\.?|ep\.?)\s*x?0*(\d{1,4})\b",
            raw_title,
            re.IGNORECASE,
        )
        if m_tep:
            ep_num = int(m_tep.group(1))
            if base_slug.isdigit() and len(segs) >= 2:
                cand_parent = segs[-2].lower()
                if cand_parent not in _STOP_SLUGS:
                    base_slug = cand_parent

    season_num = hint_season if (hint_season and hint_season > 0) else 1
    series_slug = base_slug

    m_pure_season = re.fullmatch(
        r"(?:temporada|season|temp|t|s)[-_]*0*(\d{1,2})",
        base_slug,
        re.IGNORECASE,
    )
    if m_pure_season:
        cand_num = int(m_pure_season.group(1))
        if 1 <= cand_num <= 30 and not hint_season:
            season_num = cand_num
        if len(segs) >= 2:
            cand_parent = segs[-2].lower()
            if cand_parent not in _STOP_SLUGS:
                base_slug = cand_parent
                series_slug = cand_parent
    else:
        m_sea = _SEASON_IN_SLUG_RE.match(base_slug)
        if m_sea:
            cand_base = m_sea.group(1).strip("-_")
            cand_num = int(m_sea.group(2))
            if cand_base and 1 <= cand_num <= 30:
                series_slug = cand_base
                if not hint_season:
                    season_num = cand_num

    if hint_season is None and raw_title:
        m_rt = _SEASON_WORD_RE.search(raw_title)
        if m_rt:
            val = int(m_rt.group(1) or m_rt.group(2) or m_rt.group(3))
            if 1 <= val <= 30:
                season_num = val

    clean_title = _clean_series_display_title(raw_title, fallback_slug=series_slug)
    return series_slug, season_num, ep_num, clean_title


_IGNORED_CONTAINER_TAGS = {"aside", "nav", "footer"}
_IGNORED_CONTAINER_CLASS_RE = re.compile(
    r"(?:related|recomend|similar|sidebar|widget|popular|estrenos|te-puede-gustar|carousel|slider)",
    re.IGNORECASE,
)


class _SeriesHTMLParser(HTMLParser):
    """Parser ligero HTML para extraer título, enlaces, opciones de temporada y encabezados."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_text = ""
        self.og_title = ""
        self.h1_list: list[str] = []
        self.links: list[tuple[str, str, int | None]] = []
        self.options: list[tuple[str, str]] = []
        self._in_title = False
        self._in_h1 = False
        self._cur_h1_parts: list[str] = []
        self._in_a = False
        self._cur_href = ""
        self._cur_a_parts: list[str] = []
        self._in_option = False
        self._cur_opt_val = ""
        self._cur_opt_parts: list[str] = []
        self._current_season_ctx: int | None = None
        self._in_heading = False
        self._heading_parts: list[str] = []
        self._tag_stack: list[tuple[str, bool]] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        cls_id = f"{attr_map.get('class', '')} {attr_map.get('id', '')}".lower()
        is_ignored_tag = t in _IGNORED_CONTAINER_TAGS or (
            t in {"section", "div", "ul"} and bool(_IGNORED_CONTAINER_CLASS_RE.search(cls_id))
        )
        if t not in {"br", "hr", "img", "input", "meta", "link", "source"}:
            self._tag_stack.append((t, is_ignored_tag))
            if is_ignored_tag:
                self._ignored_depth += 1

        if t == "title":
            self._in_title = True
        elif t == "h1":
            self._in_h1 = True
            self._cur_h1_parts.clear()
        elif t == "meta":
            if attr_map.get("property", "").lower() == "og:title" and attr_map.get("content"):
                self.og_title = attr_map["content"].strip()

        if self._ignored_depth > 0:
            return

        if t in {"h2", "h3", "h4", "summary", "span", "div", "li", "tr", "button"}:
            cls = cls_id
            for attr_k in ("data-season", "data-temporada", "data-se"):
                raw_s = attr_map.get(attr_k, "").strip()
                if raw_s.isdigit() and 1 <= int(raw_s) <= 30:
                    self._current_season_ctx = int(raw_s)
            for data_url_k in ("data-href", "data-url", "data-link"):
                du = attr_map.get(data_url_k, "").strip()
                if du and not du.startswith(("#", "javascript:")):
                    self.links.append((du, "", self._current_season_ctx))
            onclick_raw = attr_map.get("onclick", "")
            if onclick_raw:
                m_oc = re.search(r"""['"](https?://[^'"]+|/[^'"]+)['"]""", onclick_raw)
                if m_oc:
                    self.links.append((m_oc.group(1), "", self._current_season_ctx))
            if t in {"h2", "h3", "h4"} or any(k in cls for k in ("season", "temporada", "se-t", "se-q")):
                self._in_heading = True
                self._heading_parts.clear()
        elif t == "a":
            href = attr_map.get("href", "").strip() or attr_map.get("data-href", "").strip()
            if href and not href.startswith(("#", "javascript:")):
                self._in_a = True
                self._cur_href = href
                self._cur_a_parts.clear()
        elif t == "option":
            val = attr_map.get("value", "").strip()
            if val:
                self._in_option = True
                self._cur_opt_val = val
                self._cur_opt_parts.clear()

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_text += data
        if self._in_h1:
            self._cur_h1_parts.append(data)
        if self._ignored_depth > 0:
            return
        if self._in_a:
            self._cur_a_parts.append(data)
        if self._in_option:
            self._cur_opt_parts.append(data)
        if self._in_heading:
            self._heading_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "h1":
            self._in_h1 = False
            h1_val = " ".join("".join(self._cur_h1_parts).split())
            if h1_val:
                self.h1_list.append(h1_val)
        elif t in {"h2", "h3", "h4", "summary", "span", "div", "li", "tr", "button"} and self._in_heading:
            self._in_heading = False
            htext = " ".join("".join(self._heading_parts).split())
            # Solo actualizar contexto de temporada ante encabezados explícitos ("Temporada 2", "Season 1"), nunca títulos ajenos de barra lateral
            if htext and len(htext) <= 45:
                m_s = _EXPLICIT_SEASON_HEADING_RE.match(htext)
                if m_s:
                    val = int(m_s.group(1))
                    if 1 <= val <= 30:
                        self._current_season_ctx = val
        elif t == "a" and self._in_a:
            self._in_a = False
            txt = " ".join("".join(self._cur_a_parts).split())
            if self._ignored_depth == 0:
                self.links.append((self._cur_href, txt, self._current_season_ctx))
        elif t == "option" and self._in_option:
            self._in_option = False
            txt = " ".join("".join(self._cur_opt_parts).split())
            if self._ignored_depth == 0:
                self.options.append((self._cur_opt_val, txt))

        for i in range(len(self._tag_stack) - 1, -1, -1):
            st_tag, st_ign = self._tag_stack[i]
            if st_tag == t:
                popped = self._tag_stack[i:]
                del self._tag_stack[i:]
                for _, was_ign in popped:
                    if was_ign and self._ignored_depth > 0:
                        self._ignored_depth -= 1
                break


_CF_BLOCK_MARKERS = (
    "cf-browser-verification",
    "just a moment",
    "_cf_chl_opt",
    "challenge-platform",
    "attention required",
    "verify you are human",
)


def _parse_retry_after(raw_val: str | None) -> float | None:
    clean = str(raw_val or "").strip()
    if clean.isdigit():
        return float(clean)
    return None


async def _fetch_page_html(
    url: str,
    bin_dir: Path | None = None,
) -> tuple[str, dict[str, str], list[dict[str, Any]]]:
    """Obtiene HTML con pacing por dominio, cookies de sesión, proxy opcional y rescate Playwright."""
    hdrs = {
        "User-Agent": _UA,
        "Accept-Language": "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    orig_host = (urlparse(url).hostname or "").strip().rstrip(".").lower()
    for cand_url in _get_domain_fallbacks(url):
        if not await _host_resolves_dns(cand_url, original_host=orig_host):
            logger.debug("Saltando %s: DNS no resuelve.", cand_url[:60])
            continue

        proxies_total = max(1, len(net_guard.get_net_guard().list_proxies()))
        max_proxy_hops = min(3, proxies_total)
        blocked_or_challenged = False

        for _hop in range(max_proxy_hops):
            active_proxy = net_guard.get_active_proxy(cand_url)
            jar_cookies = net_guard.get_cookies_for_url(cand_url)
            await net_guard.acquire_domain_slot(cand_url)
            blocked_or_challenged = False

            if has_curl_cffi():
                try:
                    from curl_cffi.requests import AsyncSession

                    async with AsyncSession(impersonate="chrome", timeout=22) as sess:
                        req_kw: dict[str, Any] = {
                            "headers": hdrs,
                            "cookies": jar_cookies or None,
                            "allow_redirects": True,
                        }
                        if active_proxy:
                            req_kw["proxy"] = active_proxy
                        resp = await sess.get(cand_url, **req_kw)
                        txt = resp.text or ""
                        low_txt = txt.lower()
                        is_cf = any(m in low_txt for m in _CF_BLOCK_MARKERS)
                        if resp.status_code in {403, 429, 503} or is_cf:
                            ra_sec = _parse_retry_after(resp.headers.get("Retry-After"))
                            net_guard.report_domain_block(
                                cand_url,
                                status_code=resp.status_code,
                                reason="Cloudflare/Rate-Limit",
                                retry_after_sec=ra_sec,
                            )
                            blocked_or_challenged = True
                            if active_proxy:
                                net_guard.rotate_proxy(active_proxy, reason=f"HTTP {resp.status_code}")
                                clear_failed_dns_cache(urlparse(cand_url).hostname or "")
                                continue
                        elif resp.status_code < 400 and len(txt) > 500 and not _is_error_page_html(txt):
                            cookies = [
                                {"name": k, "value": v, "domain": urlparse(cand_url).hostname or "", "path": "/"}
                                for k, v in resp.cookies.items()
                            ]
                            if cookies:
                                net_guard.update_cookies(cand_url, cookies)
                            net_guard.report_domain_success(cand_url)
                            return txt, {**hdrs, "Referer": str(resp.url)}, cookies
                except Exception as exc:
                    logger.debug("curl_cffi fetch series falló en %s: %s", cand_url[:60], exc)
                    if active_proxy:
                        net_guard.rotate_proxy(active_proxy, reason=str(exc))
                        clear_failed_dns_cache(urlparse(cand_url).hostname or "")
                        continue

            if not blocked_or_challenged:
                aiohttp_proxy = (
                    active_proxy
                    if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
                    else None
                )
                try:
                    timeout = aiohttp.ClientTimeout(total=20)
                    async with aiohttp.ClientSession(
                        timeout=timeout,
                        headers=hdrs,
                        cookies=jar_cookies or None,
                    ) as sess:
                        get_kw: dict[str, Any] = {"allow_redirects": True}
                        if aiohttp_proxy:
                            get_kw["proxy"] = aiohttp_proxy
                        async with sess.get(cand_url, **get_kw) as resp:
                            txt = await resp.text(errors="replace")
                            low_txt = txt.lower()
                            is_cf = any(m in low_txt for m in _CF_BLOCK_MARKERS)
                            if resp.status in {403, 429, 503} or is_cf:
                                ra_sec = _parse_retry_after(resp.headers.get("Retry-After"))
                                net_guard.report_domain_block(
                                    cand_url,
                                    status_code=resp.status,
                                    reason="Cloudflare/Rate-Limit",
                                    retry_after_sec=ra_sec,
                                )
                                blocked_or_challenged = True
                                if active_proxy:
                                    net_guard.rotate_proxy(active_proxy, reason=f"HTTP {resp.status}")
                                    clear_failed_dns_cache(urlparse(cand_url).hostname or "")
                                    continue
                            elif resp.status < 400 and len(txt) > 500 and not _is_error_page_html(txt):
                                resp_cookies = [
                                    {"name": k, "value": v.value, "domain": urlparse(cand_url).hostname or "", "path": "/"}
                                    for k, v in resp.cookies.items()
                                ]
                                if resp_cookies:
                                    net_guard.update_cookies(cand_url, resp_cookies)
                                net_guard.report_domain_success(cand_url)
                                return txt, {**hdrs, "Referer": str(resp.url)}, resp_cookies
                except Exception as exc:
                    logger.debug("aiohttp fetch series falló en %s: %s", cand_url[:60], exc)
                    if active_proxy:
                        net_guard.rotate_proxy(active_proxy, reason=str(exc))
                        clear_failed_dns_cache(urlparse(cand_url).hostname or "")
                        continue
            break

        # Respaldo Playwright Chromium (Cloudflare / JS dinámico)
        try:
            sniff = await sniff_web_media(cand_url, bin_dir=bin_dir, timeout_sec=28.0)
            if sniff.page_html and not _is_error_page_html(sniff.page_html, sniff.title):
                if sniff.cookies:
                    net_guard.update_cookies(cand_url, sniff.cookies)
                net_guard.report_domain_success(cand_url)
                return sniff.page_html, sniff.headers or hdrs, sniff.cookies
        except Exception as exc:
            logger.debug("Playwright fetch series falló en %s: %s", cand_url[:60], exc)

    return "", hdrs, []


async def _fetch_page_html_playwright(
    url: str,
    bin_dir: Path | None = None,
) -> tuple[str, dict[str, str], list[dict[str, Any]]]:
    """Renderiza la página de serie en Playwright expandiendo listas/pestañas dinámicas."""
    hdrs = {
        "User-Agent": _UA,
        "Accept-Language": "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    orig_host = (urlparse(url).hostname or "").strip().rstrip(".").lower()
    for cand_url in _get_domain_fallbacks(url):
        if not await _host_resolves_dns(cand_url, original_host=orig_host):
            continue
        try:
            sniff = await sniff_web_media(
                cand_url,
                bin_dir=bin_dir,
                timeout_sec=32.0,
                expand_series_dom=True,
            )
            page_html = sniff.page_html or ""
            if sniff.raw_links:
                extra_links = []
                for href, txt in sniff.raw_links:
                    if href and href not in page_html:
                        extra_links.append(
                            f'<a href="{html_lib.escape(href, quote=True)}">{html_lib.escape(txt or "")}</a>'
                        )
                if extra_links:
                    page_html = f"{page_html}\n<div id='pw-dom-links'>{''.join(extra_links)}</div>"
            if page_html and not _is_error_page_html(page_html, sniff.title):
                if sniff.cookies:
                    net_guard.update_cookies(cand_url, sniff.cookies)
                net_guard.report_domain_success(cand_url)
                return page_html, sniff.headers or hdrs, sniff.cookies
        except Exception as exc:
            logger.debug("Playwright re-scan series falló en %s: %s", cand_url[:60], exc)
    return "", hdrs, []


def _same_site(a_host: str, b_host: str) -> bool:
    a = a_host.lower().removeprefix("www.")
    b = b_host.lower().removeprefix("www.")
    return bool(a and b and (a == b or a.endswith(f".{b}") or b.endswith(f".{a}")))


def _slug_similarity_match(series_slug: str, cand_slug: str) -> bool:
    if not series_slug or not cand_slug:
        return False
    if cand_slug == series_slug:
        return True
    if cand_slug.startswith(f"{series_slug}-"):
        return True
    # Compara prefijo base (p.ej. alquimia-suprema vs alquimia-suprema-2)
    base_a = re.sub(r"-\d{1,2}$", "", series_slug)
    base_b = re.sub(r"-\d{1,2}$", "", cand_slug)
    if base_a and len(base_a) >= 5 and base_a == base_b:
        return True
    return False


def _pick_best_series_title(
    parser: _SeriesHTMLParser,
    base_series_slug: str,
    base_series_title: str,
) -> str:
    slug_tokens = {w for w in re.split(r"[-_]+", base_series_slug.lower()) if len(w) >= 3}
    candidates = [*parser.h1_list, parser.og_title, parser.title_text]
    best_title = ""
    best_score = -1
    for idx, raw_cand in enumerate(candidates):
        if not raw_cand or not raw_cand.strip():
            continue
        cleaned = _clean_series_display_title(raw_cand, fallback_slug="", allow_empty=True)
        if not cleaned or _is_generic_heading(cleaned) or _is_error_page_title(cleaned):
            continue
        low_clean = cleaned.lower()
        has_slug_match = bool(slug_tokens and any(tok in low_clean for tok in slug_tokens))
        if slug_tokens and not has_slug_match:
            continue
        score = 10 if has_slug_match else 1
        if idx < len(parser.h1_list):
            score += 2
        if score > best_score:
            best_score = score
            best_title = cleaned

    if best_title:
        return best_title
    if base_series_title and not _is_generic_heading(base_series_title) and not _is_error_page_title(base_series_title):
        return base_series_title
    return _slug_to_title(base_series_slug) or "Serie"


def _parse_catalog_links_from_html(
    page_url: str,
    html_text: str,
    base_series_slug: str,
    base_series_title: str,
    fallback_season: int,
) -> tuple[str, list[tuple[int, str]], list[SeriesEpisode]]:
    """Extrae título de serie, enlaces a otras temporadas y lista de episodios del HTML."""
    parser = _SeriesHTMLParser()
    parser.feed(html_text)

    display_title = _pick_best_series_title(parser, base_series_slug, base_series_title)

    cur_host = urlparse(page_url).hostname or ""
    norm_page_url = _canonical_series_url(page_url)

    episodes: list[SeriesEpisode] = []
    seen_ep_urls: set[str] = set()
    season_pages: list[tuple[int, str]] = []
    seen_season_urls: set[str] = set()

    all_anchors: list[tuple[str, str, int | None]] = list(parser.links)
    for opt_val, opt_txt in parser.options:
        if opt_val.startswith(("http://", "https://", "/")):
            all_anchors.append((opt_val, opt_txt, None))

    for href, anchor_txt, ctx_season in all_anchors:
        abs_u = urljoin(page_url, href).split("#", 1)[0]
        p = urlparse(abs_u)
        if p.scheme not in {"http", "https"} or not _same_site(cur_host, p.hostname or ""):
            continue
        segs = [unquote(s).strip() for s in p.path.split("/") if s.strip()]
        if not segs:
            continue
        last_seg = re.sub(r"\.(?:html?|php)$", "", segs[-1].lower())
        if last_seg in _STOP_SLUGS:
            continue

        c_slug, c_season, c_ep, _ = parse_series_season_episode(
            abs_u,
            raw_title=anchor_txt,
            hint_season=ctx_season,
        )

        # Detectar si es episodio perteneciente a esta serie
        if c_ep is not None and _slug_similarity_match(base_series_slug, c_slug):
            norm_u = _canonical_series_url(abs_u)
            if norm_u not in seen_ep_urls:
                seen_ep_urls.add(norm_u)
                # Si el slug/título no trae temporada explícita ni contexto HTML, hereda la de la página
                explicit_s = bool(
                    _NXM_SLUG_RE.match(last_seg)
                    or _SEASON_WORD_RE.search(f"{abs_u} {anchor_txt}")
                    or re.search(r"(?:^|[-_/])(?:temporada|season|temp)[-_]*0*\d{1,2}\b", abs_u, re.IGNORECASE)
                )
                eff_season = c_season if (c_season != 1 or ctx_season or explicit_s) else fallback_season
                episodes.append(
                    SeriesEpisode(
                        series_title=display_title,
                        season=eff_season,
                        episode=c_ep,
                        episode_label=f"E{c_ep:02d}",
                        title=anchor_txt or f"Episodio {c_ep}",
                        url=abs_u,
                    )
                )
            continue

        # Detectar si es enlace a página padre o a otra temporada de la misma serie
        low_u = abs_u.lower()
        if (
            c_ep is None
            and _slug_similarity_match(base_series_slug, c_slug)
            and not any(tok in low_u for tok in ("/episode/", "-episodio-", "-capitulo-"))
        ):
            norm_s = _canonical_series_url(abs_u)
            if norm_s not in seen_season_urls and norm_s != norm_page_url:
                seen_season_urls.add(norm_s)
                season_pages.append((c_season, abs_u))

    # Next.js RSC de xiansear.net (/serie/<slug>) incluye todas las temporadas/episodios como tuplas [uuid, season, ep, ...]
    if "xiansear" in cur_host.lower() and base_series_slug:
        parsed_page = urlparse(page_url)
        page_origin = f"{parsed_page.scheme}://{parsed_page.netloc}"
        cat_match = re.search(
            rf"/ver/([a-z0-9_-]+)/{re.escape(base_series_slug)}/",
            html_text,
            re.IGNORECASE,
        )
        ver_category = cat_match.group(1) if cat_match else "donghua"
        for m_rsc in re.finditer(r'\[\\?"[0-9a-f-]{36}\\?",\s*(\d{1,2}),\s*(\d{1,4}),', html_text, re.IGNORECASE):
            s_num = int(m_rsc.group(1))
            ep_num = int(m_rsc.group(2))
            if not (1 <= s_num <= 30 and 1 <= ep_num <= 2000):
                continue
            ep_u = f"{page_origin}/ver/{ver_category}/{base_series_slug}/temporada-{s_num}-episodio-{ep_num}"
            norm_u = _canonical_series_url(ep_u)
            if norm_u not in seen_ep_urls:
                seen_ep_urls.add(norm_u)
                episodes.append(
                    SeriesEpisode(
                        series_title=display_title,
                        season=s_num,
                        episode=ep_num,
                        episode_label=f"E{ep_num:02d}",
                        title=f"Temporada {s_num} Episodio {ep_num}",
                        url=ep_u,
                    )
                )

    return display_title, season_pages, episodes


def _collect_pagination_urls(page_url: str, html_text: str) -> list[str]:
    """Detecta enlaces de paginación (/page/2/, ?page=2) pertenecientes a la misma serie."""
    parser = _SeriesHTMLParser()
    parser.feed(html_text)
    cur_p = urlparse(page_url)
    cur_host = cur_p.hostname or ""
    base_path = re.sub(r"/page/\d+/?$", "", cur_p.path.rstrip("/"))
    norm_cur = _canonical_series_url(page_url)
    out: list[str] = []
    seen: set[str] = set()
    for href, _, _ in parser.links:
        abs_u = urljoin(page_url, href).split("#", 1)[0]
        p = urlparse(abs_u)
        if p.scheme not in {"http", "https"} or not _same_site(cur_host, p.hostname or ""):
            continue
        m_pg = _PAGINATION_RE.search(abs_u)
        if not m_pg or int(m_pg.group(1)) <= 1:
            continue
        if base_path and not p.path.rstrip("/").startswith(base_path):
            continue
        norm = _canonical_series_url(abs_u)
        if norm != norm_cur and norm not in seen:
            seen.add(norm)
            out.append(abs_u)
    return out[:20]


def _guess_parent_series_urls(
    ep_url: str,
    base_slug: str,
    season_num: int,
) -> list[str]:
    """Genera rutas padre habituales cuando la página de capítulo no enlaza explícitamente a la serie."""
    p = urlparse(ep_url)
    origin = f"{p.scheme}://{p.netloc}"
    slug_with_season = f"{base_slug}-{season_num}" if season_num > 1 else base_slug
    cands: list[str] = []
    host_low = (p.hostname or "").lower()
    if "donghualife" in host_low:
        cands.extend(
            [
                f"{origin}/anime/{slug_with_season}/",
                f"{origin}/anime/{base_slug}/",
                f"{origin}/{slug_with_season}/",
            ]
        )
    elif "xiansear" in host_low:
        cands.extend(
            [
                f"{origin}/serie/{base_slug}",
                f"{origin}/serie/{slug_with_season}",
            ]
        )
    else:
        cands.extend(
            [
                f"{origin}/{slug_with_season}/",
                f"{origin}/{base_slug}/",
                f"{origin}/anime/{slug_with_season}/",
                f"{origin}/serie/{slug_with_season}/",
            ]
        )
    dedup: list[str] = []
    seen = {ep_url.rstrip("/")}
    for c in cands:
        nc = c.rstrip("/")
        if nc not in seen:
            seen.add(nc)
            dedup.append(c)
    return dedup[:4]


_EXTRACT_CATALOG_TIMEOUT_SEC = 20.0
_EXTRACT_CATALOG_PW_TIMEOUT_SEC = 45.0


async def extract_series_catalog(
    url: str,
    bin_dir: Path | None = None,
    *,
    force_playwright: bool = False,
) -> SeriesCatalog | None:
    """Analiza una URL de serie o capítulo y devuelve todas las temporadas y episodios disponibles."""
    from core.compucalitv import (
        fetch_compucalitv_post,
        is_compucalitv_url,
        parse_compucalitv_url,
        probe_compucalitv_series_stats,
    )

    if is_compucalitv_url(url):
        pt, _ = parse_compucalitv_url(url)
        if pt in {"movies", "episodes"}:
            return None
        try:
            post = await asyncio.wait_for(
                fetch_compucalitv_post(url, force_refresh=force_playwright),
                timeout=_EXTRACT_CATALOG_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "extract_series_catalog agotó %.1fs en CompucaliTV (%s).",
                _EXTRACT_CATALOG_TIMEOUT_SEC,
                url[:60],
            )
            return None
        if not post or not post.episodes:
            return None
        by_season: dict[int, list[SeriesEpisode]] = {}
        for ep in post.episodes:
            by_season.setdefault(ep.season_number, []).append(
                SeriesEpisode(
                    series_title=post.title,
                    season=ep.season_number,
                    episode=ep.episode_number,
                    episode_label=f"E{ep.episode_number:02d}",
                    title=ep.title,
                    url=ep.url,
                )
            )
        seasons_ccv: list[SeasonInfo] = []
        for s_num in sorted(by_season.keys()):
            eps_sorted = sorted(by_season[s_num], key=lambda e: (e.episode, e.url))
            seasons_ccv.append(
                SeasonInfo(
                    season_number=s_num,
                    label=f"Temporada {s_num}",
                    season_url=post.url,
                    episodes=eps_sorted,
                )
            )
        if not seasons_ccv:
            return None
        stats: dict[str, Any] = {}
        try:
            stats = await asyncio.wait_for(
                probe_compucalitv_series_stats(post, max_samples=2),
                timeout=6.0,
            )
        except Exception as exc:
            logger.debug("Estadísticas de serie CompucaliTV omitidas (%s): %s", url[:60], exc)
        return SeriesCatalog(
            series_title=post.title,
            series_url=post.url,
            seasons=seasons_ccv,
            available_resolutions=list(stats.get("resolutions") or []),
            sample_episode_bytes=int(stats.get("sample_episode_bytes") or 0),
            estimated_total_bytes=int(stats.get("estimated_total_bytes") or 0),
            quality_notes=list(stats.get("quality_notes") or []),
            poster_url=getattr(post, "poster_url", "") or "",
            overview=getattr(post, "overview", "") or "",
            year=getattr(post, "year", "") or "",
            rating=getattr(post, "rating", "") or "",
        )

    state: dict[str, Any] = {
        "disp_title": "",
        "series_url": url,
        "headers": {},
        "cookies": [],
        "current_episode": None,
        "direct_eps": [],
        "candidate_season_pages": [],
    }

    async def _fetch_series_doc(target_url: str, *, use_pw: bool = False) -> tuple[str, dict[str, str], list[dict[str, Any]]]:
        if use_pw:
            return await _fetch_page_html_playwright(target_url, bin_dir=bin_dir)
        return await _fetch_page_html(target_url, bin_dir=bin_dir)

    async def _collect() -> None:
        html_text, headers, cookies = await _fetch_series_doc(url, use_pw=force_playwright)
        if not html_text:
            return

        state["headers"] = headers
        state["cookies"] = cookies

        in_slug, in_season, in_ep, in_title = parse_series_season_episode(url)
        # Normaliza slug base quitando número final para emparejar Temporada 1 / 2 / 7
        base_slug = re.sub(r"-\d{1,2}$", "", in_slug) if len(in_slug) > 4 else in_slug
        if len(base_slug) < 3:
            base_slug = in_slug

        disp_title, candidate_season_pages, direct_eps = _parse_catalog_links_from_html(
            url,
            html_text,
            base_series_slug=base_slug,
            base_series_title=in_title,
            fallback_season=in_season,
        )

        # Rescate automático con Playwright cuando una página de serie HTTP 200 carga capítulos por JS
        if not force_playwright and in_ep is None and not direct_eps and not candidate_season_pages:
            pw_html, pw_hdrs, pw_cookies = await _fetch_page_html_playwright(url, bin_dir=bin_dir)
            if pw_html:
                pw_title, pw_seasons, pw_eps = _parse_catalog_links_from_html(
                    url,
                    pw_html,
                    base_series_slug=base_slug,
                    base_series_title=in_title,
                    fallback_season=in_season,
                )
                if pw_eps or pw_seasons:
                    html_text = pw_html
                    state["headers"] = pw_hdrs or state["headers"]
                    state["cookies"] = pw_cookies or state["cookies"]
                    disp_title, candidate_season_pages, direct_eps = pw_title, pw_seasons, pw_eps

        state["disp_title"] = disp_title
        state["candidate_season_pages"] = candidate_season_pages
        state["direct_eps"] = direct_eps

        if in_ep is not None:
            current_episode = SeriesEpisode(
                series_title=disp_title,
                season=in_season,
                episode=in_ep,
                episode_label=f"E{in_ep:02d}",
                title=f"{disp_title} - T{in_season:02d}E{in_ep:02d}",
                url=url,
            )
            state["current_episode"] = current_episode
            # Si estamos en una página de episodio y descubrimos el enlace raíz de la serie/temporada, lo exploramos
            same_season_parent = next((u for s, u in candidate_season_pages if s == in_season), None)
            parent_candidates: list[str] = []
            if same_season_parent:
                parent_candidates.append(same_season_parent)
            elif candidate_season_pages:
                parent_candidates.append(candidate_season_pages[0][1])
            if len(direct_eps) <= 4 or not parent_candidates:
                for g_u in _guess_parent_series_urls(url, base_slug, in_season):
                    if _canonical_series_url(g_u) not in {_canonical_series_url(u) for u in parent_candidates}:
                        parent_candidates.append(g_u)

            for cand_parent in parent_candidates[:3]:
                p_html, p_hdrs, p_cookies = await _fetch_series_doc(cand_parent, use_pw=force_playwright)
                if not p_html:
                    continue
                p_title, p_seasons, p_eps = _parse_catalog_links_from_html(
                    cand_parent,
                    p_html,
                    base_series_slug=base_slug,
                    base_series_title=state["disp_title"],
                    fallback_season=in_season,
                )
                if p_eps or p_seasons:
                    state["series_url"] = cand_parent
                    state["headers"] = state["headers"] or p_hdrs
                    state["cookies"] = state["cookies"] or p_cookies
                    if p_title and not _is_generic_heading(p_title) and not _is_error_page_title(p_title):
                        state["disp_title"] = p_title
                    for ep in p_eps:
                        if all(_canonical_series_url(e.url) != _canonical_series_url(ep.url) for e in direct_eps):
                            direct_eps.append(ep)
                    for s_num, s_u in p_seasons:
                        if all(_canonical_series_url(u) != _canonical_series_url(s_u) for _, u in candidate_season_pages):
                            candidate_season_pages.append((s_num, s_u))
                    # Explorar paginación de la página de serie (/page/2/, etc.)
                    for pg_u in _collect_pagination_urls(cand_parent, p_html):
                        pg_html, _, _ = await _fetch_series_doc(pg_u, use_pw=force_playwright)
                        if pg_html:
                            _, _, pg_eps = _parse_catalog_links_from_html(
                                pg_u,
                                pg_html,
                                base_series_slug=base_slug,
                                base_series_title=state["disp_title"],
                                fallback_season=in_season,
                            )
                            for ep in pg_eps:
                                if all(_canonical_series_url(e.url) != _canonical_series_url(ep.url) for e in direct_eps):
                                    direct_eps.append(ep)
                    if len(p_eps) > 1:
                        break
        else:
            # Página de serie directa: revisar también paginación (/page/2/, etc.)
            for pg_u in _collect_pagination_urls(url, html_text):
                pg_html, _, _ = await _fetch_series_doc(pg_u, use_pw=force_playwright)
                if pg_html:
                    _, _, pg_eps = _parse_catalog_links_from_html(
                        pg_u,
                        pg_html,
                        base_series_slug=base_slug,
                        base_series_title=state["disp_title"],
                        fallback_season=in_season,
                    )
                    for ep in pg_eps:
                        if all(_canonical_series_url(e.url) != _canonical_series_url(ep.url) for e in direct_eps):
                            direct_eps.append(ep)

        # Consultar páginas hermanas de otras temporadas (ej. Temporada 1, 2, ... 7) en paralelo controlado
        sem = asyncio.Semaphore(3)
        extra_season_pages = [
            (s_num, s_u)
            for s_num, s_u in candidate_season_pages[:12]
            if (
                _canonical_series_url(s_u) != _canonical_series_url(state["series_url"])
                and _canonical_series_url(s_u) != _canonical_series_url(url)
            )
        ]

        async def _fetch_sibling_season(s_num: int, s_url: str) -> None:
            async with sem:
                s_html, _, _ = await _fetch_series_doc(s_url, use_pw=force_playwright)
                if not s_html:
                    return
                _, _, s_eps = _parse_catalog_links_from_html(
                    s_url,
                    s_html,
                    base_series_slug=base_slug,
                    base_series_title=state["disp_title"],
                    fallback_season=s_num,
                )
                direct_eps.extend(s_eps)
                for pg_u in _collect_pagination_urls(s_url, s_html)[:10]:
                    pg_html, _, _ = await _fetch_series_doc(pg_u, use_pw=force_playwright)
                    if pg_html:
                        _, _, pg_eps = _parse_catalog_links_from_html(
                            pg_u,
                            pg_html,
                            base_series_slug=base_slug,
                            base_series_title=state["disp_title"],
                            fallback_season=s_num,
                        )
                        direct_eps.extend(pg_eps)

        if extra_season_pages:
            await asyncio.gather(
                *(_fetch_sibling_season(sn, su) for sn, su in extra_season_pages),
                return_exceptions=True,
            )

    timeout_lim = _EXTRACT_CATALOG_PW_TIMEOUT_SEC if force_playwright else _EXTRACT_CATALOG_TIMEOUT_SEC
    try:
        await asyncio.wait_for(_collect(), timeout=timeout_lim)
    except asyncio.TimeoutError:
        logger.warning(
            "extract_series_catalog agotó el límite de %.1fs (%s); devolviendo resultados parciales.",
            timeout_lim,
            url[:60],
        )

    disp_title = state["disp_title"]
    series_url = state["series_url"]
    headers = state["headers"]
    cookies = state["cookies"]
    current_episode: SeriesEpisode | None = state["current_episode"]
    direct_eps: list[SeriesEpisode] = state["direct_eps"]
    candidate_season_pages: list[tuple[int, str]] = state["candidate_season_pages"]

    if current_episode is not None:
        current_episode.series_title = disp_title
        if all(_canonical_series_url(e.url) != _canonical_series_url(current_episode.url) for e in direct_eps):
            direct_eps.append(current_episode)

    if not direct_eps:
        return None

    # Agrupar por temporada y deduplicar episodios conservando orden natural
    by_season: dict[int, dict[str, SeriesEpisode]] = {}
    for ep in direct_eps:
        ep.series_title = disp_title
        norm_u = _canonical_series_url(ep.url)
        bucket = by_season.setdefault(ep.season, {})
        if norm_u not in bucket:
            bucket[norm_u] = ep

    seasons_list: list[SeasonInfo] = []
    season_url_map = {sn: su for sn, su in candidate_season_pages}
    for s_num in sorted(by_season.keys()):
        eps = sorted(by_season[s_num].values(), key=lambda e: (e.episode, e.url))
        seasons_list.append(
            SeasonInfo(
                season_number=s_num,
                label=f"Temporada {s_num}",
                season_url=season_url_map.get(s_num, series_url),
                episodes=eps,
            )
        )

    if not seasons_list:
        return None

    return SeriesCatalog(
        series_title=disp_title,
        series_url=series_url,
        seasons=seasons_list,
        current_episode=current_episode,
        headers=headers,
        cookies=cookies,
    )
