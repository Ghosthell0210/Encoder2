"""Cliente optimizado para CompucaliTV (búsqueda, películas, series y extracción directa sin recomendados)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import re
import time
import unicodedata
from typing import Any
from urllib.parse import urlencode, urlparse

import aiohttp

from core.ffmpeg_bootstrap import has_curl_cffi
from core.host_extractors import identify_file_host
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.compucalitv")

COMPUCALI_BASE = "https://compucalitv.tv"
COMPUCALI_API_BASE = f"{COMPUCALI_BASE}/api/rest"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SEARCH_STOPWORDS = frozenset({
    "el", "la", "los", "las", "un", "una", "unos", "unas",
    "de", "del", "al", "en", "y", "o", "con", "por", "para", "sin",
    "the", "of", "and", "or", "in", "on", "to", "a", "an", "for",
})

_POST_CACHE: dict[str, tuple[float, CompucaliPost]] = {}
_SEARCH_CACHE: dict[str, tuple[float, list[CompucaliSearchResult]]] = {}
_POST_TTL_SEC = 600.0
_SEARCH_TTL_SEC = 180.0
_MAX_CACHE_ENTRIES = 64


@dataclass(slots=True)
class CompucaliSearchResult:
    post_id: int
    title: str
    original_title: str
    slug: str
    post_type: str
    url: str
    year: str = ""
    rating: str = ""
    runtime_min: int = 0
    overview: str = ""
    poster_url: str = ""


@dataclass(slots=True)
class CompucaliPlayerSource:
    url: str
    lang: str = ""
    quality: str = ""
    height: int = 0


@dataclass(slots=True)
class CompucaliDownloadSource:
    url: str
    quality: str = ""
    resolution: str = ""
    size_label: str = ""
    size_bytes: int = 0
    format_name: str = ""
    provider: str = ""
    lang: str = ""
    height: int = 0


@dataclass(slots=True)
class CompucaliEpisodeInfo:
    post_id: int
    title: str
    slug: str
    season_number: int
    episode_number: int
    url: str


@dataclass(slots=True)
class CompucaliPost:
    post_id: int
    title: str
    original_title: str
    slug: str
    post_type: str
    url: str
    runtime_min: int = 0
    rating: str = ""
    overview: str = ""
    year: str = ""
    poster_url: str = ""
    season_number: int = 0
    episode_number: int = 0
    series_title: str = ""
    player_sources: list[CompucaliPlayerSource] = field(default_factory=list)
    downloads: list[CompucaliDownloadSource] = field(default_factory=list)
    episodes: list[CompucaliEpisodeInfo] = field(default_factory=list)


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _extract_compucali_poster(raw: dict[str, Any]) -> str:
    """Extrae la URL de carátula/póster desde las variantes del REST API de CompucaliTV."""
    candidates: list[str] = []
    images = raw.get("images")
    if isinstance(images, dict):
        for k in ("poster", "thumbnail", "thumb", "backdrop", "cover"):
            val = images.get(k)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
    for k in ("poster_url", "poster", "poster_path", "image", "thumbnail", "thumb", "backdrop_path"):
        val = raw.get(k)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    for cand in candidates:
        if cand.startswith(("http://", "https://")):
            return cand
        if cand.startswith("//"):
            return f"https:{cand}"
        if cand.startswith("/"):
            if re.match(r"^/[A-Za-z0-9]{15,}\.(?:jpg|jpeg|png|webp)", cand, re.IGNORECASE):
                return f"https://image.tmdb.org/t/p/w500{cand}"
            return f"{COMPUCALI_BASE}{cand}"
    return ""


def is_compucalitv_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host == "compucalitv.tv" or host.endswith(".compucalitv.tv")


def parse_compucalitv_url(url: str) -> tuple[str, str]:
    """Devuelve (post_type, slug) para una URL de CompucaliTV."""
    parsed = urlparse((url or "").strip())
    segs = [s.strip() for s in parsed.path.split("/") if s.strip()]
    if not segs:
        return "", ""
    type_map = {
        "peliculas": "movies",
        "pelicula": "movies",
        "series": "tvshows",
        "serie": "tvshows",
        "animes": "animes",
        "anime": "animes",
        "episodio": "episodes",
        "episodios": "episodes",
    }
    if len(segs) >= 2 and segs[0].lower() in type_map:
        return type_map[segs[0].lower()], segs[1]
    return "", segs[-1]


def is_compucalitv_series_url(url: str) -> bool:
    if not is_compucalitv_url(url):
        return False
    pt, slug = parse_compucalitv_url(url)
    return bool(slug and pt in {"tvshows", "animes"})


def build_compucalitv_url(post_type: str, slug: str) -> str:
    prefix_map = {
        "movies": "peliculas",
        "tvshows": "series",
        "animes": "animes",
        "episodes": "episodio",
    }
    prefix = prefix_map.get(post_type, "peliculas")
    return f"{COMPUCALI_BASE}/{prefix}/{slug.strip('/')}"


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")


def _parse_resolution_height(quality_lbl: str = "", resolution_str: str = "") -> int:
    combined = f"{quality_lbl} {resolution_str}".lower()
    m_dim = re.search(r"(\d{3,4})\s*[x×]\s*(\d{3,4})", combined)
    if m_dim:
        w, h = int(m_dim.group(1)), int(m_dim.group(2))
        if w >= 3800 or h >= 2000:
            return 2160
        if w >= 2500 or h >= 1400:
            return 1440
        if w >= 1900 or h >= 1000:
            return 1080
        if w >= 1200 or h >= 700:
            return 720
        if h >= 300:
            return h
    if "4k" in combined or "2160" in combined or "uhd" in combined:
        return 2160
    if "1440" in combined or "2k" in combined:
        return 1440
    if "1080" in combined or "full hd" in combined or "fhd" in combined:
        return 1080
    if "720" in combined or "hd" in combined:
        return 720
    if "480" in combined or "dvdrip" in combined:
        return 480
    if "360" in combined:
        return 360
    return 0


def _parse_size_bytes(size_str: str) -> int:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(tb|gb|mb|kb)\b", (size_str or "").lower())
    if not m:
        return 0
    val = float(m.group(1).replace(",", "."))
    mult = {
        "kb": 1024,
        "mb": 1024**2,
        "gb": 1024**3,
        "tb": 1024**4,
    }.get(m.group(2), 1)
    return int(val * mult)


def _prune_cache(cache: dict[str, tuple[float, Any]], ttl: float) -> None:
    now = time.monotonic()
    expired = [k for k, (ts, _) in cache.items() if (now - ts) > ttl]
    for k in expired:
        cache.pop(k, None)
    while len(cache) >= _MAX_CACHE_ENTRIES:
        oldest = next(iter(cache), None)
        if oldest is None:
            break
        cache.pop(oldest, None)


def clear_compucalitv_cache() -> None:
    _POST_CACHE.clear()
    _SEARCH_CACHE.clear()


async def _fetch_api_json(
    path: str,
    params: dict[str, Any] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any] | None:
    qs = f"?{urlencode(params)}" if params else ""
    url = _validate_external_url(f"{COMPUCALI_API_BASE}{path}{qs}")
    hdrs = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{COMPUCALI_BASE}/",
    }

    if session is not None:
        try:
            async with session.get(url, headers=hdrs, allow_redirects=True) as resp:
                if resp.status < 400:
                    return await resp.json(content_type=None)
        except Exception as exc:
            logger.debug("aiohttp pool compucalitv error en %s: %s", path, exc)

    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=18) as sess:
                resp = await sess.get(url, headers=hdrs, allow_redirects=True)
                if resp.status_code < 400:
                    return resp.json()
        except Exception as exc:
            logger.debug("curl_cffi compucalitv fallback en %s: %s", path, exc)

    if session is None:
        try:
            timeout = aiohttp.ClientTimeout(total=18)
            async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
                async with sess.get(url, allow_redirects=True) as resp:
                    if resp.status >= 400:
                        return None
                    return await resp.json(content_type=None)
        except Exception as exc:
            logger.debug("aiohttp compucalitv error en %s: %s", path, exc)
    return None


def _build_search_terms(query: str) -> list[str]:
    """Genera términos <= 15 caracteres porque la API /search de CompucaliTV ignora consultas >= 16."""
    cleaned = " ".join(re.sub(r"[^\w\sáéíóúüñÁÉÍÓÚÜÑ-]", " ", (query or "")).split())
    if not cleaned:
        return []

    terms: list[str] = []

    def _add(t: str) -> None:
        s = t.strip()
        if 3 <= len(s) <= 15 and s.lower() not in {x.lower() for x in terms}:
            terms.append(s)

    if len(cleaned) <= 15:
        _add(cleaned)
        if " " in cleaned and "-" not in cleaned:
            _add(cleaned.replace(" ", "-"))

    raw_words = [w for w in re.split(r"[\s]+", cleaned) if w]
    distinctive = [
        w for w in raw_words
        if len(w) >= 3 and _strip_accents(w).lower() not in _SEARCH_STOPWORDS and not re.fullmatch(r"(?:19|20)\d{2}", w)
    ]
    distinctive.sort(key=len, reverse=True)
    for w in distinctive[:3]:
        _add(w[:15])

    if not terms:
        _add(cleaned[:15])
    return terms[:3]


def _score_search_match(user_query: str, raw_post: dict[str, Any]) -> int:
    q_norm = _strip_accents(user_query).lower()
    q_tokens = [
        t for t in re.split(r"[^a-z0-9]+", q_norm)
        if len(t) >= 2 and (t not in _SEARCH_STOPWORDS or len(q_norm) <= 12)
    ]
    if not q_tokens:
        q_tokens = [t for t in re.split(r"[^a-z0-9]+", q_norm) if t]

    title_norm = _strip_accents(str(raw_post.get("title") or "")).lower()
    orig_norm = _strip_accents(str(raw_post.get("original_title") or "")).lower()
    slug_norm = _strip_accents(str(raw_post.get("slug") or "")).lower()
    haystack = f"{title_norm} {orig_norm} {slug_norm.replace('-', ' ')}"

    matched = sum(1 for tok in q_tokens if tok in haystack)
    if matched == 0:
        return 0

    score = matched * 10
    if q_norm.strip() and (q_norm.strip() in title_norm or q_norm.strip() in orig_norm):
        score += 25
    if matched == len(q_tokens):
        score += 15
    return score


async def search_compucalitv(
    query: str,
    post_types: tuple[str, ...] = ("movies", "tvshows", "animes"),
    limit: int = 12,
) -> list[CompucaliSearchResult]:
    """Busca películas, series o animes en CompucaliTV reutilizando conexión TLS y caché TTL."""
    terms = _build_search_terms(query)
    if not terms:
        return []

    cache_key = f"{_strip_accents(query).lower().strip()}|{','.join(post_types)}"
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _SEARCH_TTL_SEC:
        return cached[1][:limit]

    by_id: dict[int, tuple[int, CompucaliSearchResult]] = {}

    def _collect_responses(responses: list[Any]) -> None:
        for resp in responses:
            if not isinstance(resp, dict) or resp.get("error"):
                continue
            posts = ((resp.get("data") or {}).get("posts") or [])
            for raw in posts:
                if not isinstance(raw, dict):
                    continue
                try:
                    pid = int(raw.get("_id") or raw.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                slug = str(raw.get("slug") or "").strip()
                title = str(raw.get("title") or "").strip()
                ptype = str(raw.get("type") or "movies").strip()
                if pid <= 0 or not slug or not title:
                    continue

                score = _score_search_match(query, raw)
                if score <= 0:
                    continue

                rel_date = str(raw.get("release_date") or "")
                m_year = re.search(r"((?:19|20)\d{2})", f"{title} {rel_date}")
                year = m_year.group(1) if m_year else ""
                try:
                    rt = int(float(raw.get("runtime") or 0))
                except (TypeError, ValueError):
                    rt = 0

                cand = CompucaliSearchResult(
                    post_id=pid,
                    title=title,
                    original_title=str(raw.get("original_title") or "").strip(),
                    slug=slug,
                    post_type=ptype,
                    url=build_compucalitv_url(ptype, slug),
                    year=year,
                    rating=str(raw.get("rating") or "").strip(),
                    runtime_min=rt,
                    overview=str(raw.get("overview") or "").strip(),
                    poster_url=_extract_compucali_poster(raw),
                )
                prev = by_id.get(pid)
                if prev is None or score > prev[0]:
                    by_id[pid] = (score, cand)

    timeout = aiohttp.ClientTimeout(total=18)
    connector = aiohttp.TCPConnector(limit=6)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as sess:
        # Primera pasada con el término principal; solo consulta término alternativo si no hubo coincidencias
        first_tasks = [_fetch_api_json("/search", {"post_type": pt, "query": terms[0]}, session=sess) for pt in post_types]
        _collect_responses(await asyncio.gather(*first_tasks, return_exceptions=True))
        if not by_id and len(terms) > 1:
            second_tasks = [_fetch_api_json("/search", {"post_type": pt, "query": terms[1]}, session=sess) for pt in post_types]
            _collect_responses(await asyncio.gather(*second_tasks, return_exceptions=True))

    ranked = sorted(
        by_id.values(),
        key=lambda item: (item[0], item[1].year, item[1].post_id),
        reverse=True,
    )
    results = [item[1] for item in ranked]
    if results:
        _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
        _SEARCH_CACHE[cache_key] = (time.monotonic(), results)
    return results[:limit]


def _parse_player_items(raw_items: Any) -> list[CompucaliPlayerSource]:
    out: list[CompucaliPlayerSource] = []
    if not isinstance(raw_items, list):
        return out
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        q_lbl = str(item.get("quality") or "").strip()
        out.append(
            CompucaliPlayerSource(
                url=u,
                lang=str(item.get("lang") or "").strip(),
                quality=q_lbl,
                height=_parse_resolution_height(q_lbl, ""),
            )
        )
    return out


def _parse_download_items(raw_items: Any) -> list[CompucaliDownloadSource]:
    out: list[CompucaliDownloadSource] = []
    if not isinstance(raw_items, list):
        return out
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "").strip()
        if not u:
            continue
        q_lbl = str(item.get("quality") or "").strip()
        res_lbl = str(item.get("resolution") or "").strip()
        sz_lbl = str(item.get("size") or "").strip()
        out.append(
            CompucaliDownloadSource(
                url=u,
                quality=q_lbl,
                resolution=res_lbl,
                size_label=sz_lbl,
                size_bytes=_parse_size_bytes(sz_lbl),
                format_name=str(item.get("format") or "").strip(),
                provider=str(item.get("provider") or item.get("server") or "").strip().lower(),
                lang=str(item.get("language") or item.get("lang") or "").strip(),
                height=_parse_resolution_height(q_lbl, res_lbl),
            )
        )
    return out


async def fetch_compucalitv_post(url: str, *, force_refresh: bool = False) -> CompucaliPost | None:
    """Obtiene ficha exacta, embeds, descargas y episodios de CompucaliTV con conexión TLS única y caché TTL."""
    if not is_compucalitv_url(url):
        return None
    pt_hint, slug = parse_compucalitv_url(url)
    if not slug:
        return None

    cache_key = f"{pt_hint or '*'}:{slug.lower()}"
    if not force_refresh:
        cached = _POST_CACHE.get(cache_key)
        if cached and (time.monotonic() - cached[0]) <= _POST_TTL_SEC:
            return cached[1]

    type_candidates = [pt_hint] if pt_hint else ["movies", "tvshows", "animes", "episodes"]
    raw_single: dict[str, Any] | None = None
    resolved_type = pt_hint or "movies"

    timeout = aiohttp.ClientTimeout(total=18)
    connector = aiohttp.TCPConnector(limit=4)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as sess:
        for pt in type_candidates:
            resp = await _fetch_api_json("/single", {"post_name": slug, "post_type": pt}, session=sess)
            if resp and not resp.get("error") and isinstance(resp.get("data"), dict):
                raw_single = resp["data"]
                resolved_type = pt
                break

        if not raw_single:
            return None

        # /single para post_type=episodes devuelve {"episode": {...}, "serie": {...}}
        serie_data: dict[str, Any] = {}
        if isinstance(raw_single.get("episode"), dict):
            single_data = raw_single["episode"]
            if isinstance(raw_single.get("serie"), dict):
                serie_data = raw_single["serie"]
            resolved_type = str(single_data.get("type") or resolved_type or "episodes")
        else:
            single_data = raw_single
            resolved_type = str(single_data.get("type") or resolved_type)

        post_id = _safe_int(single_data.get("_id") or single_data.get("id"))
        if post_id <= 0:
            return None

        is_series_container = resolved_type in {"tvshows", "animes"}
        if is_series_container:
            # En series/animes, /player y /downloads en el ID padre devuelven "Wrong post type";
            # solo consultamos /episodes y preservamos /downloads por si algún especial los trajera.
            episodes_task = _fetch_api_json("/episodes", {"post_id": post_id}, session=sess)
            downloads_task = _fetch_api_json("/downloads", {"post_id": post_id}, session=sess)
            player_task = asyncio.sleep(0, result=None)
        else:
            player_task = _fetch_api_json("/player", {"post_id": post_id}, session=sess)
            downloads_task = _fetch_api_json("/downloads", {"post_id": post_id}, session=sess)
            episodes_task = asyncio.sleep(0, result=None)

        player_resp, dl_resp, ep_resp = await asyncio.gather(
            player_task, downloads_task, episodes_task, return_exceptions=True
        )

    title = str(single_data.get("title") or single_data.get("name") or slug).strip()
    runtime_min = _safe_int(single_data.get("runtime"))

    player_sources = (
        _parse_player_items(player_resp.get("data"))
        if isinstance(player_resp, dict) and not player_resp.get("error")
        else []
    )
    downloads = (
        _parse_download_items(dl_resp.get("data"))
        if isinstance(dl_resp, dict) and not dl_resp.get("error")
        else []
    )

    episodes: list[CompucaliEpisodeInfo] = []
    if isinstance(ep_resp, dict) and not ep_resp.get("error"):
        raw_ep_data = ep_resp.get("data")
        ep_items: list[dict[str, Any]] = []
        if isinstance(raw_ep_data, list):
            ep_items = [x for x in raw_ep_data if isinstance(x, dict)]
        elif isinstance(raw_ep_data, dict):
            if isinstance(raw_ep_data.get("episodes"), list):
                ep_items = [x for x in raw_ep_data["episodes"] if isinstance(x, dict)]
            elif isinstance(raw_ep_data.get("seasons"), list):
                for sea in raw_ep_data["seasons"]:
                    if isinstance(sea, dict) and isinstance(sea.get("episodes"), list):
                        s_hint = _safe_int(sea.get("season_number") or sea.get("season"), 1)
                        for e_obj in sea["episodes"]:
                            if isinstance(e_obj, dict):
                                copy_e = dict(e_obj)
                                copy_e.setdefault("season_number", s_hint)
                                ep_items.append(copy_e)

        for item in ep_items:
            ep_slug = str(item.get("slug") or item.get("post_name") or "").strip()
            if not ep_slug:
                continue
            ep_id = _safe_int(item.get("_id") or item.get("id"))
            s_num = max(1, _safe_int(item.get("season_number") or item.get("season"), 1))
            e_num = max(1, _safe_int(item.get("episode_number") or item.get("episode"), 1))
            ep_title = str(item.get("title") or item.get("name") or f"Episodio {e_num}").strip()
            episodes.append(
                CompucaliEpisodeInfo(
                    post_id=ep_id,
                    title=ep_title,
                    slug=ep_slug,
                    season_number=s_num,
                    episode_number=e_num,
                    url=build_compucalitv_url("episodes", ep_slug),
                )
            )

    rel_single = str(single_data.get("release_date") or serie_data.get("release_date") or "")
    m_single_year = re.search(
        r"((?:19|20)\d{2})",
        f"{title} {serie_data.get('title') or ''} {rel_single}",
    )
    single_year = m_single_year.group(1) if m_single_year else ""
    poster_url = _extract_compucali_poster(serie_data) if serie_data else ""
    if not poster_url:
        poster_url = _extract_compucali_poster(single_data)
    if not poster_url and single_data.get("still_path"):
        poster_url = _extract_compucali_poster({"poster_path": single_data.get("still_path")})

    overview = str(single_data.get("overview") or serie_data.get("overview") or "").strip()
    rating = str(single_data.get("rating") or serie_data.get("rating") or single_data.get("vote_average") or "").strip()
    orig_title = str(single_data.get("original_title") or serie_data.get("original_title") or "").strip()
    resolved_slug = str(single_data.get("slug") or slug)

    post = CompucaliPost(
        post_id=post_id,
        title=title,
        original_title=orig_title,
        slug=resolved_slug,
        post_type=resolved_type,
        url=build_compucalitv_url(resolved_type, resolved_slug),
        runtime_min=runtime_min,
        rating=rating,
        overview=overview,
        year=single_year,
        poster_url=poster_url,
        season_number=_safe_int(single_data.get("season_number")),
        episode_number=_safe_int(single_data.get("episode_number")),
        series_title=str(serie_data.get("title") or "").strip(),
        player_sources=player_sources,
        downloads=downloads,
        episodes=episodes,
    )
    _prune_cache(_POST_CACHE, _POST_TTL_SEC)
    _POST_CACHE[cache_key] = (time.monotonic(), post)
    return post


async def probe_compucalitv_series_stats(
    post: CompucaliPost,
    max_samples: int = 2,
) -> dict[str, Any]:
    """Muestrea 1-2 episodios de una serie CompucaliTV para estimar resoluciones y peso."""
    with_ids = [ep for ep in post.episodes if ep.post_id > 0]
    if not with_ids:
        return {}
    samples: list[CompucaliEpisodeInfo] = [with_ids[0]]
    if len(with_ids) > 1 and max_samples > 1 and with_ids[-1].post_id != with_ids[0].post_id:
        samples.append(with_ids[-1])

    timeout = aiohttp.ClientTimeout(total=8)
    connector = aiohttp.TCPConnector(limit=4)
    all_players: list[CompucaliPlayerSource] = []
    all_downloads: list[CompucaliDownloadSource] = []

    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as sess:
        tasks: list[Any] = []
        for ep in samples[:max_samples]:
            tasks.append(_fetch_api_json("/downloads", {"post_id": ep.post_id}, session=sess))
            tasks.append(_fetch_api_json("/player", {"post_id": ep.post_id}, session=sess))
        responses = await asyncio.gather(*tasks, return_exceptions=True)

    for idx in range(0, len(responses), 2):
        dl_r = responses[idx]
        pl_r = responses[idx + 1] if (idx + 1) < len(responses) else None
        if isinstance(dl_r, dict) and not dl_r.get("error"):
            all_downloads.extend(_parse_download_items(dl_r.get("data")))
        if isinstance(pl_r, dict) and not pl_r.get("error"):
            all_players.extend(_parse_player_items(pl_r.get("data")))

    size_by_height: dict[int, list[int]] = {}
    untagged_sizes: list[int] = []
    heights_seen: set[int] = set()

    for dl in all_downloads:
        if dl.height > 0:
            heights_seen.add(dl.height)
            if dl.size_bytes > 0:
                size_by_height.setdefault(dl.height, []).append(dl.size_bytes)
        elif dl.size_bytes > 0:
            untagged_sizes.append(dl.size_bytes)

    for ps in all_players:
        h = ps.height or 1080
        if h > 0:
            heights_seen.add(h)

    sorted_heights = sorted(heights_seen, reverse=True)
    resolutions = [f"{h}p" for h in sorted_heights]

    def _fmt_gb_mb(num_bytes: int) -> str:
        if num_bytes >= 1024**3:
            return f"{num_bytes / (1024**3):.2f} GB"
        return f"{max(1, round(num_bytes / (1024**2)))} MB"

    quality_notes: list[str] = []
    for h in sorted_heights[:4]:
        szs = sorted(size_by_height.get(h, []))
        if szs:
            typ_sz = szs[len(szs) // 2]
            quality_notes.append(f"{h}p (~{_fmt_gb_mb(typ_sz)}/cap)")
        else:
            quality_notes.append(f"{h}p")

    sample_episode_bytes = 0
    for h in sorted_heights:
        szs = sorted(size_by_height.get(h, []))
        if szs:
            sample_episode_bytes = szs[len(szs) // 2]
            break
    if sample_episode_bytes <= 0 and untagged_sizes:
        untagged_sizes.sort()
        sample_episode_bytes = untagged_sizes[len(untagged_sizes) // 2]

    estimated_total_bytes = (
        sample_episode_bytes * len(post.episodes) if sample_episode_bytes > 0 else 0
    )
    return {
        "resolutions": resolutions,
        "quality_notes": quality_notes,
        "sample_episode_bytes": sample_episode_bytes,
        "estimated_total_bytes": estimated_total_bytes,
    }


def rank_compucalitv_sources(
    post: CompucaliPost,
    max_height: int | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Ordena (embed_urls, direct_host_urls, magnet_urls) según la resolución solicitada."""
    def _embed_priority(src: CompucaliPlayerSource) -> tuple[int, int]:
        low = src.url.lower()
        host_prio = 0 if "vimeos" in low else (1 if "videoapp" in low else 2)
        h = src.height or 1080
        if max_height and max_height > 0:
            fit = 0 if h <= max_height else 1
            return (fit, host_prio)
        return (host_prio, -h)

    embeds = [s.url for s in sorted(post.player_sources, key=_embed_priority)]

    def _dl_priority(src: CompucaliDownloadSource) -> tuple[int, int, int]:
        h = src.height or 0
        if max_height and max_height > 0:
            if 0 < h <= max_height:
                return (0, -h, src.size_bytes)
            return (1, h, src.size_bytes)
        return (0, -h, -src.size_bytes)

    sorted_dls = sorted(post.downloads, key=_dl_priority)
    host_prio_order = {
        "pixeldrain": 0,
        "gofile": 1,
        "mediafire": 2,
        "buzzheavier": 3,
        "gdrive": 4,
        "dropbox": 5,
        "krakenfiles": 6,
        "1fichier": 7,
        "mega": 8,
    }
    direct_hosts: list[tuple[int, int, int, str]] = []
    magnets: list[str] = []

    for dl in sorted_dls:
        u = dl.url.strip()
        if u.lower().startswith("magnet:?"):
            if u not in magnets:
                magnets.append(u)
            continue
        if not u.startswith(("http://", "https://")):
            continue
        fhost = identify_file_host(u)
        if fhost:
            prio = host_prio_order.get(fhost, 10)
            low_u = u.lower()
            is_folder_link = 1 if ("/folder/" in low_u or "/dir/" in low_u) else 0
            h_bucket = 0 if (not max_height or (0 < dl.height <= max_height)) else 1
            direct_hosts.append((h_bucket, is_folder_link, prio, u))

    direct_hosts.sort(key=lambda t: (t[0], t[1], t[2]))
    seen_hosts: list[str] = []
    for _, _, _, u in direct_hosts:
        if u not in seen_hosts:
            seen_hosts.append(u)

    return embeds, seen_hosts, magnets
