"""Tests de caracterización para congelar el comportamiento actual y validar sites/base + sites/registry."""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_external_stubs() -> None:
    """Provee stubs mínimos si no están instaladas dependencias externas en el entorno de tests."""
    if "aiohttp" not in sys.modules:
        try:
            importlib.import_module("aiohttp")
        except ImportError:
            aio = types.ModuleType("aiohttp")
            aio.web = types.SimpleNamespace()
            aio.ClientTimeout = lambda **kw: types.SimpleNamespace(**kw)
            aio.TCPConnector = lambda **kw: types.SimpleNamespace(**kw)

            class _StubClientSession:
                def __init__(self, *a, **kw) -> None:
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a) -> None:
                    return None

            aio.ClientSession = _StubClientSession
            sys.modules["aiohttp"] = aio

    if "dotenv" not in sys.modules:
        try:
            importlib.import_module("dotenv")
        except ImportError:
            d = types.ModuleType("dotenv")
            d.load_dotenv = lambda *a, **kw: None
            sys.modules["dotenv"] = d

    if "psutil" not in sys.modules:
        try:
            importlib.import_module("psutil")
        except ImportError:
            ps = types.ModuleType("psutil")
            ps.Error = Exception
            ps.NoSuchProcess = Exception
            ps.AccessDenied = Exception
            ps.ZombieProcess = Exception
            ps.cpu_percent = lambda interval=None: 12.5
            ps.virtual_memory = lambda: types.SimpleNamespace(used=2 * 1024**3, total=8 * 1024**3)
            ps.Process = lambda: types.SimpleNamespace(
                pid=1,
                memory_info=lambda: types.SimpleNamespace(rss=128 * 1024**2),
                children=lambda recursive=True: [],
                cpu_percent=lambda interval=None: 5.0,
            )
            sys.modules["psutil"] = ps

    if "hydrogram" not in sys.modules:
        try:
            importlib.import_module("hydrogram")
        except ImportError:
            h = types.ModuleType("hydrogram")
            h.__path__ = []
            h.Client = object
            sys.modules["hydrogram"] = h

            h_enums = types.ModuleType("hydrogram.enums")
            h_enums.ParseMode = types.SimpleNamespace(MARKDOWN="markdown", HTML="html", DISABLED="disabled")
            h_enums.ChatType = types.SimpleNamespace(
                PRIVATE="private", BOT="bot", GROUP="group", SUPERGROUP="supergroup", CHANNEL="channel"
            )
            sys.modules["hydrogram.enums"] = h_enums

            h_err = types.ModuleType("hydrogram.errors")

            class FloodWait(Exception):
                def __init__(self, value: int = 1) -> None:
                    self.value = value
                    super().__init__(f"FloodWait {value}s")

            h_err.FloodWait = FloodWait
            h_err.BadRequest = type("BadRequest", (Exception,), {})
            h_err.MessageNotModified = type("MessageNotModified", (Exception,), {})
            sys.modules["hydrogram.errors"] = h_err

            h_types = types.ModuleType("hydrogram.types")
            h_types.InlineKeyboardButton = lambda *a, **kw: types.SimpleNamespace(
                text=a[0] if a else kw.get("text", ""), callback_data=kw.get("callback_data", "")
            )
            h_types.InlineKeyboardMarkup = lambda rows, *a, **kw: types.SimpleNamespace(inline_keyboard=rows)
            sys.modules["hydrogram.types"] = h_types

            h_fid = types.ModuleType("hydrogram.file_id")
            h_fid.FileId = object
            h_fid.FileType = object
            sys.modules["hydrogram.file_id"] = h_fid

            h_raw = types.ModuleType("hydrogram.raw")
            h_raw.__path__ = []
            h_raw_fn = types.ModuleType("hydrogram.raw.functions")
            h_raw_fn.__path__ = []
            h_raw_up = types.ModuleType("hydrogram.raw.functions.upload")
            for cls_name in ("GetFile", "SaveBigFilePart", "SaveFilePart"):
                setattr(
                    h_raw_up,
                    cls_name,
                    type(cls_name, (), {"__init__": lambda self, **kw: self.__dict__.update(kw)}),
                )
            h_raw_ty = types.ModuleType("hydrogram.raw.types")

            class _InputFileBase:
                def __init__(self, **kw) -> None:
                    self.__dict__.update(kw)

            h_raw_ty.InputDocumentFileLocation = _InputFileBase
            h_raw_ty.InputFileBig = type("InputFileBig", (_InputFileBase,), {})
            h_raw_ty.InputFile = type("InputFile", (_InputFileBase,), {})

            h_sess = types.ModuleType("hydrogram.session")
            h_sess.Session = object

            sys.modules["hydrogram.raw"] = h_raw
            sys.modules["hydrogram.raw.functions"] = h_raw_fn
            sys.modules["hydrogram.raw.functions.upload"] = h_raw_up
            sys.modules["hydrogram.raw.types"] = h_raw_ty
            sys.modules["hydrogram.session"] = h_sess


_ensure_external_stubs()

from core import series_extractor, uploader, web_sniffer  # noqa: E402
from sites import base as sites_base  # noqa: E402
from sites import registry as sites_registry  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
DONGHUALIFE_EPISODE_FIXTURE = FIXTURES_DIR / "donghualife_episode.html"
DONGHUALIFE_EPISODE_URL = "https://old.donghualife.com/episode/alquimia-suprema-2-episodio-x1"


class TestCharacterization(unittest.TestCase):
    def setUp(self) -> None:
        sites_registry.clear_site_handlers()

    def tearDown(self) -> None:
        sites_registry.clear_site_handlers()

    def test_registry_returns_none_by_default_preserving_current_flow(self) -> None:
        self.assertEqual(sites_registry.list_site_handlers(), ())
        for url in (
            DONGHUALIFE_EPISODE_URL,
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://compucalitv.tv/peliculas/el-corazon-de-la-bestia-2026",
            "https://animeyt.cc/47683/anime/kusuriya-no-hitorigoto-capitulo-1/",
            "",
        ):
            self.assertIsNone(sites_registry.get_site_handler(url))

    def test_donghualife_episode_fixture_characterization(self) -> None:
        self.assertTrue(
            DONGHUALIFE_EPISODE_FIXTURE.is_file(),
            f"Falta fixture HTML en {DONGHUALIFE_EPISODE_FIXTURE}",
        )
        html_text = DONGHUALIFE_EPISODE_FIXTURE.read_text(encoding="utf-8")
        self.assertIn("rumble", html_text.lower())
        self.assertIn("v75s1xa", html_text.lower())

        # 1) Detección actual de URL y parsing de temporada/episodio
        self.assertTrue(series_extractor.is_likely_series_url(DONGHUALIFE_EPISODE_URL))
        slug, season_num, ep_num, clean_title = series_extractor.parse_series_season_episode(
            DONGHUALIFE_EPISODE_URL
        )
        self.assertEqual(slug, "alquimia-suprema")
        self.assertEqual(season_num, 2)
        self.assertEqual(ep_num, 1)
        self.assertEqual(clean_title, "Alquimia Suprema")

        # 2) Parsing HTML actual de _parse_catalog_links_from_html
        disp_title, season_pages, episodes = series_extractor._parse_catalog_links_from_html(
            DONGHUALIFE_EPISODE_URL,
            html_text,
            base_series_slug=slug,
            base_series_title=clean_title,
            fallback_season=season_num,
        )
        self.assertEqual(disp_title, "Alquimia Suprema -")
        self.assertEqual(
            [su for _, su in season_pages],
            ["https://old.donghualife.com/series/alquimia-suprema"],
        )
        ep_urls = [ep.url for ep in episodes]
        self.assertEqual(
            ep_urls,
            [
                "https://old.donghualife.com/episode/alquimia-suprema-2-episodio-x2",
                "https://old.donghualife.com/episode/alquimia-suprema-2-episodio-x1",
            ],
        )

        # 3) Flujo completo extract_series_catalog con _fetch_page_html sirviendo el fixture local
        orig_fetch = series_extractor._fetch_page_html

        async def _fake_fetch(target_url: str, bin_dir=None):
            if target_url.rstrip("/") == DONGHUALIFE_EPISODE_URL.rstrip("/"):
                return html_text, {"Referer": DONGHUALIFE_EPISODE_URL}, []
            return "", {}, []

        series_extractor._fetch_page_html = _fake_fetch
        try:
            catalog = asyncio.run(series_extractor.extract_series_catalog(DONGHUALIFE_EPISODE_URL))
        finally:
            series_extractor._fetch_page_html = orig_fetch

        assert catalog is not None
        self.assertEqual(catalog.series_title, "Alquimia Suprema -")
        self.assertEqual(len(catalog.seasons), 1)
        self.assertEqual(catalog.seasons[0].season_number, 2)
        self.assertEqual([e.episode for e in catalog.seasons[0].episodes], [1, 2])
        assert catalog.current_episode is not None
        self.assertEqual(
            catalog.current_episode.formatted_filename("mp4"),
            "Alquimia Suprema - T02E01.mp4",
        )

        # 4) Caracterización actual de extracción de embeds/media en web_sniffer sobre el HTML real
        iframes = [
            u for u in web_sniffer._IFRAME_SRC_RE.findall(html_text)
            if web_sniffer._is_video_embed_url(u, DONGHUALIFE_EPISODE_URL)
        ]
        media_hits = sorted(
            set(web_sniffer._MEDIA_URL_IN_TEXT_RE.findall(html_text)),
            key=web_sniffer._rank_media_url,
        )
        self.assertEqual(iframes, ["https://rumble.com/embed/v75s1xa/?pub=4m2typ"])
        self.assertEqual(media_hits, [])

    def test_uploader_uses_site_handler_only_when_registered(self) -> None:
        class _DummySiteHandler(sites_base.SiteHandler):
            name = "dummy"

            def matches(self, url: str) -> bool:
                return "dummy-stream.example" in url

            async def get_options(self, url: str, bin_dir: Path | None = None) -> list[sites_base.SiteOption]:
                return [
                    sites_base.SiteOption(
                        url="https://cdn.dummy-stream.example/master.m3u8",
                        height=1080,
                        headers={"Referer": url},
                        estimated_bytes=150_000_000,
                        label="1080p",
                        is_direct_file=False,
                        title="Video Dummy",
                        duration=120.0,
                        filename="dummy_1080.mp4",
                    )
                ]

        handler = _DummySiteHandler()
        sites_registry.register_site_handler(handler)

        orig_probe_validate = uploader._validate_external_url
        uploader._validate_external_url = lambda u: u
        try:
            with tempfile.TemporaryDirectory() as td:
                probe = asyncio.run(uploader.probe_url_info("https://dummy-stream.example/watch/1", Path(td)))
                self.assertEqual(probe.title, "Video Dummy")
                self.assertEqual(probe.extractor_key, "dummy")
                self.assertFalse(probe.is_direct_file)
                self.assertFalse(probe.rescued_by_playwright)
                self.assertEqual([q.height for q in probe.qualities], [1080])
                self.assertEqual(probe.headers, {"Referer": "https://dummy-stream.example/watch/1"})
        finally:
            uploader._validate_external_url = orig_probe_validate

    def test_uploader_logs_warning_and_falls_back_when_site_handler_fails(self) -> None:
        class _BrokenSiteHandler(sites_base.SiteHandler):
            name = "broken"

            def matches(self, url: str) -> bool:
                return "broken-stream.example" in url

            async def get_options(self, url: str, bin_dir: Path | None = None) -> list[sites_base.SiteOption]:
                raise RuntimeError("fallo simulado")

        sites_registry.register_site_handler(_BrokenSiteHandler())

        async def _fake_head(_u: str):
            return True, 42_000_000, "fallback.mp4"

        with (
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "is_compucalitv_url", return_value=False),
            mock.patch.object(uploader, "is_animeyt_url", return_value=False),
            mock.patch.object(uploader, "identify_file_host", return_value=None),
            mock.patch.object(uploader, "_head_direct_url", side_effect=_fake_head),
            tempfile.TemporaryDirectory() as td,
        ):
            with self.assertLogs("hydrocompress.uploader", level="WARNING") as cm:
                probe = asyncio.run(uploader.probe_url_info("https://broken-stream.example/watch/1", Path(td)))
            self.assertTrue(any("fallo simulado" in msg for msg in cm.output))
            self.assertTrue(probe.is_direct_file)
            self.assertEqual(probe.filename, "fallback.mp4")
            self.assertEqual(probe.direct_size, 42_000_000)


if __name__ == "__main__":
    unittest.main()
