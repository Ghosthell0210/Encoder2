"""SiteHandler modular para AnimeYT (búsqueda y consulta de opciones)."""

from __future__ import annotations

from pathlib import Path

from core.animeyt import (
    AnimeYTSearchResult,
    fetch_animeyt_post,
    is_animeyt_url,
    rank_animeyt_sources,
    search_animeyt,
)
from sites.base import SiteHandler, SiteOption


class AnimeYTHandler(SiteHandler):
    """Expone AnimeYT dentro del registro unificado `sites/`."""

    name = "animeyt"
    supports_search = True
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_animeyt_url(url)

    async def search(self, query: str, limit: int = 12) -> list[AnimeYTSearchResult]:
        return await search_animeyt(query, limit=limit)

    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        post = await fetch_animeyt_post(url)
        if post is None:
            return []
        embeds, host_urls = rank_animeyt_sources(post)
        options: list[SiteOption] = []
        for hu in host_urls:
            options.append(
                SiteOption(
                    url=hu,
                    height=720,
                    label="Host directo",
                    is_direct_file=True,
                    title=post.title,
                )
            )
        for eu in embeds:
            options.append(
                SiteOption(
                    url=eu,
                    height=720,
                    label="Embed",
                    is_direct_file=False,
                    title=post.title,
                )
            )
        return options
