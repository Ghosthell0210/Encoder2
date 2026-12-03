"""Handler de sitio para extraer opciones de reproducción de episodios en xiansear.net."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from core import series_extractor
from sites.base import SiteHandler, SiteOption

logger = logging.getLogger("hydrocompress.sites.xiansear")

_ALLOWED_HOSTS = frozenset({"xiansear.net", "www.xiansear.net"})
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_QUALITY_RE = re.compile(r"(\d{3,4})\s*p\b", re.IGNORECASE)
_ISO_DURATION_RE = re.compile(
    r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$",
    re.IGNORECASE,
)
_RUMBLE_EMBED_ID_RE = re.compile(r"/embed/([a-z0-9]+)", re.IGNORECASE)
_IGNORED_IFRAME_HOSTS = ("disqus.com", "google.com", "gstatic.com", "doubleclick.net", "googletagmanager.com")


@dataclass(slots=True)
class _RawPlayerSource:
    label: str
    url: str
    kind: str = ""
    height: int = 0


class _XiansearHTMLParser(HTMLParser):
    """Extrae título, bloques JSON-LD e iframes de una página de episodio de xiansear.net."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.h1_title: str = ""
        self.doc_title: str = ""
        self.has_html_tag: bool = False
        self.has_body_tag: bool = False
        self.closed_html: bool = False
        self.closed_body: bool = False
        self.ld_json_blocks: list[str] = []
        self.iframe_srcs: list[str] = []

        self._in_h1: bool = False
        self._h1_parts: list[str] = []
        self._in_title: bool = False
        self._title_parts: list[str] = []
        self._in_ld_json: bool = False
        self._ld_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "html":
            self.has_html_tag = True
        elif t == "body":
            self.has_body_tag = True
        elif t == "h1":
            self._in_h1 = True
            self._h1_parts.clear()
        elif t == "title":
            self._in_title = True
            self._title_parts.clear()
        elif t == "script" and "ld+json" in attr_map.get("type", "").lower():
            self._in_ld_json = True
            self._ld_parts.clear()
        elif t == "iframe":
            src = (attr_map.get("src") or attr_map.get("data-src") or "").strip()
            if src:
                self.iframe_srcs.append(src)

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self._h1_parts.append(data)
        if self._in_title:
            self._title_parts.append(data)
        if self._in_ld_json:
            self._ld_parts.append(data)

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
        elif t == "script" and self._in_ld_json:
            self._in_ld_json = False
            raw = "".join(self._ld_parts).strip()
            if raw:
                self.ld_json_blocks.append(raw)


def _is_broken_html(raw_html: str, parsed: _XiansearHTMLParser) -> bool:
    """Detecta respuestas vacías, truncadas o sin estructura HTML válida."""
    if not raw_html or not raw_html.strip():
        return True
    if not (parsed.has_html_tag and parsed.has_body_tag):
        return True
    if not (parsed.closed_html and parsed.closed_body):
        return True
    return False


def _parse_iso_duration(raw: str) -> float:
    m = _ISO_DURATION_RE.match((raw or "").strip())
    if not m:
        return 0.0
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = float(m.group(3) or 0.0)
    return float(hours * 3600 + minutes * 60) + seconds


def _normalize_embed_url(raw_url: str, page_url: str) -> str:
    clean = (raw_url or "").strip()
    if not clean:
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    abs_url = urljoin(page_url, clean)
    p = urlparse(abs_url)
    if p.scheme.lower() not in {"http", "https"} or not p.hostname:
        return ""
    host = p.hostname.lower()
    if any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_IFRAME_HOSTS):
        return ""
    # Normaliza reproductor geo.dailymotion.com/player/...?video=<id> para yt-dlp
    if host.endswith("dailymotion.com"):
        qs = parse_qs(p.query)
        vid = (qs.get("video") or [""])[0].strip()
        if vid and re.fullmatch(r"[A-Za-z0-9]+", vid):
            return f"https://www.dailymotion.com/video/{vid}"
    return abs_url


def _extract_rsc_sources(html_text: str) -> list[_RawPlayerSource]:
    """Extrae el arreglo JSON `"sources": [...]` incrustado en el payload Next.js RSC."""
    out: list[_RawPlayerSource] = []
    decoder = json.JSONDecoder()
    # Next.js RSC suele escapar las comillas dentro de self.__next_f.push([...,"...\"sources\":[...]..."])
    candidates = [html_text]
    if '\\"' in html_text:
        candidates.append(html_text.replace('\\"', '"'))

    for blob in candidates:
        pos = 0
        while True:
            idx = blob.find('"sources":', pos)
            if idx < 0:
                break
            arr_start = blob.find("[", idx + len('"sources":'))
            pos = idx + len('"sources":')
            if arr_start < 0 or (arr_start - pos) > 8:
                continue
            try:
                parsed_arr, _ = decoder.raw_decode(blob, arr_start)
            except ValueError:
                continue
            if not isinstance(parsed_arr, list):
                continue
            for entry in parsed_arr:
                if not isinstance(entry, dict):
                    continue
                raw_url = str(entry.get("url") or "").strip()
                label = str(entry.get("label") or entry.get("teamName") or entry.get("kind") or "").strip()
                kind = str(entry.get("kind") or "").strip().lower()
                if raw_url:
                    out.append(_RawPlayerSource(label=label, url=raw_url, kind=kind))
        if out:
            break
    return out


def _extract_ld_json_info(blocks: list[str]) -> tuple[list[_RawPlayerSource], float, str]:
    sources: list[_RawPlayerSource] = []
    duration_sec = 0.0
    title = ""

    def _walk(node: Any) -> None:
        nonlocal duration_sec, title
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        node_type = str(node.get("@type") or "").lower()
        if node_type == "videoobject":
            if not title and node.get("name"):
                title = str(node["name"]).strip()
            if duration_sec <= 0 and node.get("duration"):
                duration_sec = _parse_iso_duration(str(node["duration"]))
            embed = str(node.get("embedUrl") or node.get("contentUrl") or "").strip()
            if embed:
                sources.append(_RawPlayerSource(label="Video", url=embed, kind="ldjson"))
        elif node_type == "tvepisode" and not title and node.get("name"):
            title = str(node["name"]).strip()
        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk(v)

    for raw in blocks:
        try:
            _walk(json.loads(raw))
        except ValueError:
            continue
    return sources, duration_sec, title


def _server_rank(url: str, label: str, kind: str, seen_rumble_ids: set[str]) -> int:
    """Prioridad aprobada: Rumble (0) -> Dailymotion (1) -> otros (2) -> espejos Rumble duplicados (3)."""
    host = (urlparse(url).hostname or "").lower()
    low_lbl = (label or "").lower()
    low_kind = (kind or "").lower()
    if "rumble.com" in host or "rumble" in low_lbl or low_kind == "pegasus":
        m_id = _RUMBLE_EMBED_ID_RE.search(urlparse(url).path or "")
        rumble_id = m_id.group(1).lower() if m_id else ""
        if rumble_id and rumble_id in seen_rumble_ids:
            return 3
        if rumble_id:
            seen_rumble_ids.add(rumble_id)
        return 0
    if "dailymotion.com" in host or "dmcdn" in host or "dailymotion" in low_lbl:
        return 1
    return 2


def _friendly_server_label(label: str, embed_url: str, height: int) -> str:
    host = (urlparse(embed_url).hostname or "").lower().removeprefix("www.")
    base = " ".join((label or "").split()).strip()
    if not base or base.lower() in {"video", "iframe"}:
        if "rumble" in host:
            base = "Rumble"
        elif "dailymotion" in host:
            base = "Dailymotion"
        else:
            base = host or "Servidor"
    elif "rumble" in host and "rumble" not in base.lower():
        base = f"{base} (Rumble)"
    elif "dailymotion" in host and "dailymotion" not in base.lower():
        base = f"{base} (Dailymotion)"
    if height > 0 and not _QUALITY_RE.search(base):
        return f"{base} {height}p"
    return base


class XiansearHandler(SiteHandler):
    """Handler de xiansear.net basado en fuentes Next.js RSC y JSON-LD VideoObject."""

    name = "xiansear"

    def matches(self, url: str) -> bool:
        clean_url = (url or "").strip()
        if not clean_url:
            return False
        parsed = urlparse(clean_url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme.lower() in {"http", "https"} and host in _ALLOWED_HOSTS

    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        clean_url = (url or "").strip()
        if not self.matches(clean_url):
            logger.warning("URL no corresponde a xiansear.net: %s", clean_url[:80])
            return []

        try:
            html_text, page_headers, _raw_cookies = await series_extractor._fetch_page_html(
                clean_url,
                bin_dir=bin_dir,
            )
        except Exception as exc:
            logger.warning("Error descargando HTML de xiansear (%s): %s", clean_url[:80], exc)
            return []

        if not html_text:
            logger.warning("No se obtuvo HTML válido de xiansear para %s", clean_url[:80])
            return []

        parser = _XiansearHTMLParser()
        try:
            parser.feed(html_text)
            parser.close()
        except Exception as exc:
            logger.warning("HTML malformado en xiansear (%s): %s", clean_url[:80], exc)
            return []

        if _is_broken_html(html_text, parser):
            logger.warning("HTML roto o truncado en xiansear (%s).", clean_url[:80])
            return []

        page_url = str((page_headers or {}).get("Referer") or clean_url).strip() or clean_url
        user_agent = str((page_headers or {}).get("User-Agent") or _DEFAULT_UA).strip() or _DEFAULT_UA

        rsc_sources = _extract_rsc_sources(html_text)
        ld_sources, duration_sec, ld_title = _extract_ld_json_info(parser.ld_json_blocks)
        iframe_sources = [_RawPlayerSource(label="Iframe", url=s, kind="iframe") for s in parser.iframe_srcs]

        combined_raw = [*rsc_sources, *ld_sources, *iframe_sources]
        seen_urls: set[str] = set()
        seen_rumble_ids: set[str] = set()
        ranked_entries: list[tuple[int, int, str, str, int]] = []

        for idx, raw_src in enumerate(combined_raw):
            norm_url = _normalize_embed_url(raw_src.url, page_url)
            if not norm_url or norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)
            m_q = _QUALITY_RE.search(raw_src.label)
            height = int(m_q.group(1)) if m_q else 0
            rank = _server_rank(norm_url, raw_src.label, raw_src.kind, seen_rumble_ids)
            ranked_entries.append((rank, idx, norm_url, raw_src.label, height))

        if not ranked_entries:
            logger.warning("Página de xiansear sin reproductor/episodio (%s).", clean_url[:80])
            return []

        ranked_entries.sort(key=lambda item: (item[0], item[1]))
        raw_ep_title = parser.h1_title or ld_title or parser.doc_title or "Xiansear"
        episode_title = re.sub(r"\s*·\s*Xiansear\s*$", "", raw_ep_title, flags=re.IGNORECASE).strip() or "Xiansear"

        options: list[SiteOption] = []
        for _rank, _idx, embed_url, raw_label, parsed_height in ranked_entries:
            eff_height = parsed_height if parsed_height > 0 else 1080
            options.append(
                SiteOption(
                    url=embed_url,
                    height=eff_height,
                    headers={
                        "Referer": page_url,
                        "User-Agent": user_agent,
                    },
                    label=_friendly_server_label(raw_label, embed_url, parsed_height),
                    format_id=embed_url,
                    is_direct_file=False,
                    title=episode_title,
                    duration=duration_sec,
                    filename="",
                )
            )
        return options
