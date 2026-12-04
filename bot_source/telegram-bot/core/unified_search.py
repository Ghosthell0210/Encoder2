"""Buscador unificado multi-sitio (CompucaliTV + AnimeYT) con ranking y deduplicación."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import unicodedata

from core.animeyt import AnimeYTSearchResult, search_animeyt
from core.compucalitv import CompucaliSearchResult, search_compucalitv

logger = logging.getLogger("hydrocompress.unified_search")


@dataclass(slots=True)
class UnifiedSearchItem:
    source_site: str  # "compucalitv" | "animeyt"
    item_id: str
    title: str
    url: str
    post_type: str = ""  # movies | tvshows | animes | pelicula | tv
    year: str = ""
    rating: str = ""
    runtime_min: int = 0
    overview: str = ""
    poster_url: str = ""

    @property
    def site_badge(self) -> str:
        return "🌸" if self.source_site == "animeyt" else "🎬"

    @property
    def site_label(self) -> str:
        return "AnimeYT" if self.source_site == "animeyt" else "CompucaliTV"


def _norm_text(raw: str) -> str:
    norm = unicodedata.normalize("NFD", raw or "")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.lower().split())


def _relevance_score(query: str, title: str, source_site: str) -> int:
    q = _norm_text(query)
    t = _norm_text(title)
    if not q or not t:
        return 0
    score = 0
    if q in t:
        score += 40
    tokens = [tok for tok in q.split() if len(tok) >= 2]
    if tokens:
        hits = sum(1 for tok in tokens if tok in t)
        score += hits * 12
        if hits == len(tokens):
            score += 20
    if source_site == "compucalitv":
        score += 1
    return score


async def search_unified(
    query: str,
    *,
    source: str = "all",
    limit: int = 24,
) -> list[UnifiedSearchItem]:
    """Busca en CompucaliTV y AnimeYT en paralelo y devuelve resultados unificados."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []

    want_ccv = source in {"all", "compucalitv"}
    want_ayt = source in {"all", "animeyt"}

    ccv_task = search_compucalitv(clean_q, limit=18) if want_ccv else asyncio.sleep(0, result=[])
    ayt_task = search_animeyt(clean_q, limit=18) if want_ayt else asyncio.sleep(0, result=[])

    ccv_res, ayt_res = await asyncio.gather(ccv_task, ayt_task, return_exceptions=True)

    ccv_items: list[UnifiedSearchItem] = []
    if isinstance(ccv_res, list):
        for r in ccv_res:
            if not isinstance(r, CompucaliSearchResult):
                continue
            ccv_items.append(
                UnifiedSearchItem(
                    source_site="compucalitv",
                    item_id=f"c_{r.post_id}",
                    title=r.title,
                    url=r.url,
                    post_type=r.post_type,
                    year=r.year,
                    rating=r.rating,
                    runtime_min=r.runtime_min,
                    overview=r.overview,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(ccv_res, Exception):
        logger.debug("Error buscando en CompucaliTV (%s): %s", clean_q, ccv_res)

    ayt_items: list[UnifiedSearchItem] = []
    if isinstance(ayt_res, list):
        for r in ayt_res:
            if not isinstance(r, AnimeYTSearchResult):
                continue
            ayt_items.append(
                UnifiedSearchItem(
                    source_site="animeyt",
                    item_id=f"a_{r.post_id}",
                    title=r.title,
                    url=r.url,
                    post_type=r.post_type or "animes",
                    year=r.year,
                    rating=r.rating,
                    overview=r.overview,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(ayt_res, Exception):
        logger.debug("Error buscando en AnimeYT (%s): %s", clean_q, ayt_res)

    # Intercalar por relevancia y diversidad de fuente para que ambos catálogos brillen arriba
    ccv_items.sort(key=lambda it: _relevance_score(clean_q, it.title, it.source_site), reverse=True)
    ayt_items.sort(key=lambda it: _relevance_score(clean_q, it.title, it.source_site), reverse=True)

    merged: list[UnifiedSearchItem] = []
    seen_urls: set[str] = set()
    max_len = max(len(ccv_items), len(ayt_items))
    for i in range(max_len):
        for bucket in (ccv_items, ayt_items):
            if i < len(bucket):
                cand = bucket[i]
                norm_u = cand.url.rstrip("/").lower()
                if norm_u not in seen_urls:
                    seen_urls.add(norm_u)
                    merged.append(cand)

    merged.sort(key=lambda it: _relevance_score(clean_q, it.title, it.source_site), reverse=True)
    return merged[:limit]
