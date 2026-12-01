"""Handler de sitio para extraer opciones de reproducción de episodios en seriesdonghua.com."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp

from core import net_guard, series_extractor
from core.ffmpeg_bootstrap import has_curl_cffi
from sites.base import SiteHandler, SiteOption

logger = logging.getLogger("hydrocompress.sites.seriesdonghua")

_ALLOWED_HOSTS = frozenset({"seriesdonghua.com", "www.seriesdonghua.com"})
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_QUALITY_RE = re.compile(r"(\d{3,4})\s*p\b", re.IGNORECASE)
_SERVER_PRIORITY: dict[str, int] = {
    "rumble": 0,
    "dailymotion": 1,
    "ok.ru": 2,
    "okru": 2,
    "voe": 3,
}


@dataclass(slots=True)
class _ServerTab:
    video_id: int
    server_index: int
    server_name: str
    quality_label: str
    height: int


class _EpisodePlayerParser(HTMLParser):
    """Extrae token CSRF, título y pestañas de servidores del HTML de un episodio."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.csrf_token: str = ""
        self.h1_title: str = ""
        self.doc_title: str = ""
        self.has_html_tag: bool = False
        self.has_body_tag: bool = False
        self.closed_html: bool = False
        self.closed_body: bool = False
        self.has_player_markup: bool = False
        self.servers: list[_ServerTab] = []

        self._in_h1: bool = False
        self._h1_parts: list[str] = []
        self._in_title: bool = False
        self._title_parts: list[str] = []

        self._in_server_btn: bool = False
        self._cur_video_id: int | None = None
        self._cur_server_index: int | None = None
        self._in_span: bool = False
        self._cur_span_classes: set[str] = set()
        self._cur_span_parts: list[str] = []
        self._btn_spans: list[tuple[set[str], str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls_tokens = set(attr_map.get("class", "").lower().split())
        elem_id = attr_map.get("id", "").lower()

        if t == "html":
            self.has_html_tag = True
        elif t == "body":
            self.has_body_tag = True
        elif t == "meta" and attr_map.get("name", "").strip().lower() == "csrf-token":
            token = attr_map.get("content", "").strip()
            if token:
                self.csrf_token = token
        elif t == "h1":
            self._in_h1 = True
            self._h1_parts.clear()
        elif t == "title":
            self._in_title = True
            self._title_parts.clear()

        if elem_id in {"player-container", "player-poster", "player-target"} or (
            "player-frame-wrap" in cls_tokens or "server-tab-btn" in cls_tokens
        ):
            self.has_player_markup = True

        if t == "button" and "server-tab-btn" in cls_tokens:
            raw_vid = attr_map.get("data-video-id", "").strip()
            raw_idx = attr_map.get("data-server-index", "").strip()
            if raw_vid.isdigit() and raw_idx.isdigit():
                self._in_server_btn = True
                self._cur_video_id = int(raw_vid)
                self._cur_server_index = int(raw_idx)
                self._btn_spans.clear()
        elif t == "span" and self._in_server_btn:
            self._in_span = True
            self._cur_span_classes = cls_tokens
            self._cur_span_parts.clear()

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self._h1_parts.append(data)
        if self._in_title:
            self._title_parts.append(data)
        if self._in_span and self._in_server_btn:
            self._cur_span_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "html":
            self.closed_html = True
        elif t == "body":
            self.closed_body = True
        elif t == "h1" and self._in_h1:
            self._in_h1 = False
            txt = " ".join("".join(self._h1_parts).split())
            if txt and not self.h1_title:
                self.h1_title = txt
        elif t == "title" and self._in_title:
            self._in_title = False
            txt = " ".join("".join(self._title_parts).split())
            if txt and not self.doc_title:
                self.doc_title = txt
        elif t == "span" and self._in_span:
            self._in_span = False
            txt = " ".join("".join(self._cur_span_parts).split())
            if txt:
                self._btn_spans.append((set(self._cur_span_classes), txt))
        elif t == "button" and self._in_server_btn:
            self._in_server_btn = False
            if self._cur_video_id is not None and self._cur_server_index is not None:
                server_name = ""
                quality_label = ""
                height = 0
                for span_cls, span_txt in self._btn_spans:
                    if "server-badge" not in span_cls and not server_name:
                        server_name = span_txt
                    elif "badge-quality" in span_cls:
                        quality_label = span_txt
                    m_q = _QUALITY_RE.search(span_txt)
                    if m_q and height == 0:
                        height = int(m_q.group(1))
                        if not quality_label:
                            quality_label = f"{height}p"
                self.servers.append(
                    _ServerTab(
                        video_id=self._cur_video_id,
                        server_index=self._cur_server_index,
                        server_name=server_name or f"Servidor {self._cur_server_index}",
                        quality_label=quality_label,
                        height=height,
                    )
                )
            self._cur_video_id = None
            self._cur_server_index = None
            self._btn_spans.clear()


def _is_broken_html(raw_html: str, parsed: _EpisodePlayerParser) -> bool:
    """Detecta respuestas vacías, truncadas o sin estructura HTML válida."""
    if not raw_html or not raw_html.strip():
        return True
    if not (parsed.has_html_tag and parsed.has_body_tag):
        return True
    if not (parsed.closed_html and parsed.closed_body):
        return True
    return False


class SeriesDonghuaHandler(SiteHandler):
    """Handler de seriesdonghua.com basado en /api/player/get-server."""

    name = "seriesdonghua"

    def matches(self, url: str) -> bool:
        clean_url = (url or "").strip()
        if not clean_url:
            return False
        parsed = urlparse(clean_url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme.lower() in {"http", "https"} and host in _ALLOWED_HOSTS

    async def _post_player_server(
        self,
        api_url: str,
        page_url: str,
        csrf_token: str,
        user_agent: str,
        cookies: dict[str, str],
        video_id: int,
        server_index: int,
    ) -> str:
        """Consulta POST /api/player/get-server reutilizando curl_cffi o aiohttp del proyecto."""
        parsed_page = urlparse(page_url)
        origin = f"{parsed_page.scheme}://{parsed_page.netloc}"
        req_headers = {
            "User-Agent": user_agent,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/json",
            "X-CSRF-TOKEN": csrf_token,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": page_url,
            "Origin": origin,
        }
        payload = {"video_id": video_id, "server_index": server_index}

        raw_data: Any = None
        proxies_total = max(1, len(net_guard.get_net_guard().list_proxies()))
        for attempt in range(min(2, proxies_total)):
            merged_cookies = {**net_guard.get_cookies_for_url(page_url), **(cookies or {})}
            active_proxy = net_guard.get_active_proxy(api_url)
            await net_guard.acquire_domain_slot(page_url, min_delay_override=0.6)
            should_retry = False

            if has_curl_cffi():
                try:
                    from curl_cffi.requests import AsyncSession

                    async with AsyncSession(impersonate="chrome", timeout=15) as sess:
                        post_kw: dict[str, Any] = {
                            "headers": req_headers,
                            "cookies": merged_cookies or None,
                            "json": payload,
                        }
                        if active_proxy:
                            post_kw["proxy"] = active_proxy
                        resp = await sess.post(api_url, **post_kw)
                        if resp.status_code in {403, 429, 503}:
                            net_guard.report_domain_block(
                                page_url,
                                status_code=resp.status_code,
                                reason="get-server bloqueado",
                            )
                            if active_proxy and attempt == 0:
                                net_guard.rotate_proxy(active_proxy, reason=f"HTTP {resp.status_code}")
                                should_retry = True
                            else:
                                return ""
                        elif resp.status_code >= 400:
                            logger.warning(
                                "SeriesDonghua API /api/player/get-server devolvió HTTP %s (video_id=%s, server=%s).",
                                resp.status_code,
                                video_id,
                                server_index,
                            )
                            return ""
                        else:
                            if resp.cookies:
                                net_guard.update_cookies(page_url, dict(resp.cookies.items()))
                            raw_data = resp.json()
                            net_guard.report_domain_success(page_url)
                except Exception as exc:
                    logger.warning(
                        "SeriesDonghua POST curl_cffi falló (video_id=%s, server=%s): %s",
                        video_id,
                        server_index,
                        exc,
                    )
                    if active_proxy and attempt == 0:
                        net_guard.rotate_proxy(active_proxy, reason=str(exc))
                        continue
                    return ""
            else:
                aiohttp_proxy = (
                    active_proxy
                    if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
                    else None
                )
                try:
                    timeout = aiohttp.ClientTimeout(total=15)
                    async with aiohttp.ClientSession(
                        timeout=timeout,
                        cookies=merged_cookies or None,
                    ) as sess:
                        post_kw_aio: dict[str, Any] = {"headers": req_headers, "json": payload}
                        if aiohttp_proxy:
                            post_kw_aio["proxy"] = aiohttp_proxy
                        async with sess.post(api_url, **post_kw_aio) as resp:
                            if resp.status in {403, 429, 503}:
                                net_guard.report_domain_block(
                                    page_url,
                                    status_code=resp.status,
                                    reason="get-server bloqueado",
                                )
                                if active_proxy and attempt == 0:
                                    net_guard.rotate_proxy(active_proxy, reason=f"HTTP {resp.status}")
                                    should_retry = True
                                else:
                                    return ""
                            elif resp.status >= 400:
                                logger.warning(
                                    "SeriesDonghua API /api/player/get-server devolvió HTTP %s (video_id=%s, server=%s).",
                                    resp.status,
                                    video_id,
                                    server_index,
                                )
                                return ""
                            else:
                                raw_text = await resp.text(errors="replace")
                                raw_data = json.loads(raw_text)
                                net_guard.report_domain_success(page_url)
                except Exception as exc:
                    logger.warning(
                        "SeriesDonghua POST aiohttp falló (video_id=%s, server=%s): %s",
                        video_id,
                        server_index,
                        exc,
                    )
                    if active_proxy and attempt == 0:
                        net_guard.rotate_proxy(active_proxy, reason=str(exc))
                        continue
                    return ""

            if not should_retry:
                break

        if not isinstance(raw_data, dict) or not raw_data.get("success"):
            logger.warning(
                "SeriesDonghua API no devolvió éxito (video_id=%s, server=%s).",
                video_id,
                server_index,
            )
            return ""

        raw_embed = str(raw_data.get("embed_url") or "").strip()
        if not raw_embed:
            logger.warning(
                "SeriesDonghua API devolvió embed_url vacía (video_id=%s, server=%s).",
                video_id,
                server_index,
            )
            return ""

        embed_url = urljoin(page_url, raw_embed)
        parsed_embed = urlparse(embed_url)
        if parsed_embed.scheme.lower() not in {"http", "https"} or not parsed_embed.hostname:
            logger.warning(
                "SeriesDonghua API devolvió embed_url inválida (%s).",
                embed_url[:80],
            )
            return ""
        return embed_url

    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        clean_url = (url or "").strip()
        if not self.matches(clean_url):
            logger.warning("URL no corresponde a seriesdonghua.com: %s", clean_url[:80])
            return []

        try:
            html_text, page_headers, raw_cookies = await series_extractor._fetch_page_html(
                clean_url,
                bin_dir=bin_dir,
            )
        except Exception as exc:
            logger.warning("Error descargando HTML de seriesdonghua (%s): %s", clean_url[:80], exc)
            return []

        if not html_text:
            logger.warning("No se obtuvo HTML válido de seriesdonghua para %s", clean_url[:80])
            return []

        parser = _EpisodePlayerParser()
        try:
            parser.feed(html_text)
            parser.close()
        except Exception as exc:
            logger.warning("HTML malformado en seriesdonghua (%s): %s", clean_url[:80], exc)
            return []

        if _is_broken_html(html_text, parser):
            logger.warning("HTML roto o truncado en seriesdonghua (%s).", clean_url[:80])
            return []

        if not parser.servers:
            if parser.has_player_markup:
                logger.warning("Contenedor de reproductor sin servidores en %s.", clean_url[:80])
            else:
                logger.warning("Página de seriesdonghua sin reproductor/episodio (%s).", clean_url[:80])
            return []

        if not parser.csrf_token:
            logger.warning("Falta meta csrf-token en episodio de seriesdonghua (%s).", clean_url[:80])
            return []

        page_url = str((page_headers or {}).get("Referer") or clean_url).strip() or clean_url
        user_agent = str((page_headers or {}).get("User-Agent") or _DEFAULT_UA).strip() or _DEFAULT_UA
        cookie_jar = {
            str(c["name"]): str(c["value"])
            for c in (raw_cookies or [])
            if isinstance(c, dict) and c.get("name")
        }
        api_url = urljoin(page_url, "/api/player/get-server")
        episode_title = parser.h1_title or parser.doc_title or "SeriesDonghua"

        ordered_tabs = sorted(
            parser.servers,
            key=lambda tab: (_SERVER_PRIORITY.get(tab.server_name.lower(), 10), tab.server_index),
        )

        options: list[SiteOption] = []
        seen_embeds: set[str] = set()
        for tab in ordered_tabs:
            embed_url = await self._post_player_server(
                api_url=api_url,
                page_url=page_url,
                csrf_token=parser.csrf_token,
                user_agent=user_agent,
                cookies=cookie_jar,
                video_id=tab.video_id,
                server_index=tab.server_index,
            )
            if not embed_url or embed_url in seen_embeds:
                continue
            seen_embeds.add(embed_url)
            label = f"{tab.server_name} {tab.quality_label}".strip() if tab.quality_label else tab.server_name
            options.append(
                SiteOption(
                    url=embed_url,
                    height=tab.height,
                    headers={
                        "Referer": page_url,
                        "User-Agent": user_agent,
                    },
                    label=label,
                    format_id=embed_url,
                    is_direct_file=False,
                    title=episode_title,
                    filename="",
                )
            )

        if not options:
            logger.warning("Ningún servidor de seriesdonghua devolvió embed_url válida (%s).", clean_url[:80])
        return options
