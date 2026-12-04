"""SiteHandler modular para CompucaliTV (búsqueda y consulta de opciones)."""

from __future__ import annotations

from pathlib import Path

from core.compucalitv import (
    CompucaliSearchResult,
    fetch_compucalitv_post,
    is_compucalitv_url,
    rank_compucalitv_sources,
    search_compucalitv,
)
from sites.base import SiteHandler, SiteOption


class CompucaliTVHandler(SiteHandler):
    """Expone CompucaliTV dentro del registro unificado `sites/`."""

    name = "compucalitv"
    supports_search = True
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_compucalitv_url(url)

    async def search(self, query: str, limit: int = 12) -> list[CompucaliSearchResult]:
        return await search_compucalitv(query, limit=limit)

    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        post = await fetch_compucalitv_post(url)
        if post is None:
            return []
        embeds, host_urls, _ = rank_compucalitv_sources(post)
        options: list[SiteOption] = []
        for hu in host_urls:
            options.append(
                SiteOption(
                    url=hu,
                    height=1080,
                    label="Host directo",
                    is_direct_file=True,
                    title=post.title,
                    duration=float(post.runtime_min * 60) if post.runtime_min > 0 else 0.0,
                )
            )
        for eu in embeds:
            options.append(
                SiteOption(
                    url=eu,
                    height=1080,
                    label="Embed",
                    is_direct_file=False,
                    title=post.title,
                    duration=float(post.runtime_min * 60) if post.runtime_min > 0 else 0.0,
                )
            )
        return options
