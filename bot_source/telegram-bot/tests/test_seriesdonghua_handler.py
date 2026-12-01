"""Tests unitarios para sites/seriesdonghua usando los HTML reales guardados (sin red)."""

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

from core import series_extractor, uploader  # noqa: E402
from sites import registry as sites_registry  # noqa: E402
from sites.seriesdonghua import SeriesDonghuaHandler  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
EP114_FIXTURE = FIXTURES_DIR / "seriesdonghua_episodio_114.html"
SERIE_FIXTURE = FIXTURES_DIR / "seriesdonghua_serie.html"
EP114_URL = "https://seriesdonghua.com/doupo-cangqiong-7-episodio-114/"
SERIE_URL = "https://seriesdonghua.com/doupo-cangqiong-7/"


class TestSeriesDonghuaHandler(unittest.TestCase):
    def setUp(self) -> None:
        sites_registry.clear_site_handlers()
        self.handler = SeriesDonghuaHandler()
        sites_registry.register_site_handler(self.handler)

    def tearDown(self) -> None:
        sites_registry.clear_site_handlers()

    def test_matches_only_seriesdonghua_and_www_hosts(self) -> None:
        self.assertTrue(self.handler.matches(EP114_URL))
        self.assertTrue(self.handler.matches("https://www.seriesdonghua.com/doupo-cangqiong-7/"))
        self.assertTrue(self.handler.matches("http://seriesdonghua.com/ver/1"))

        self.assertFalse(self.handler.matches("https://old.seriesdonghua.com/doupo-cangqiong-7/"))
        self.assertFalse(self.handler.matches("https://seriesdonghua.net/doupo-cangqiong-7/"))
        self.assertFalse(self.handler.matches("https://evilseriesdonghua.com/doupo-cangqiong-7/"))
        self.assertFalse(self.handler.matches("https://old.donghualife.com/episode/x1"))
        self.assertFalse(self.handler.matches(""))

    def _run_episode_probe_via_registry(self) -> uploader.UrlProbeResult:
        ep_html = EP114_FIXTURE.read_text(encoding="utf-8")
        page_hdrs = {
            "User-Agent": "TestUA/1.0",
            "Referer": EP114_URL,
        }
        page_cookies = [{"name": "laravel_session", "value": "cookie123"}]
        api_calls: list[tuple[str, int, int, str]] = []

        async def _fake_fetch(target_url: str, bin_dir=None):
            self.assertEqual(target_url, EP114_URL)
            return ep_html, page_hdrs, page_cookies

        async def _fake_post_server(
            api_url: str,
            page_url: str,
            csrf_token: str,
            user_agent: str,
            cookies: dict[str, str],
            video_id: int,
            server_index: int,
        ) -> str:
            api_calls.append((api_url, video_id, server_index, csrf_token))
            self.assertEqual(api_url, "https://seriesdonghua.com/api/player/get-server")
            self.assertEqual(page_url, EP114_URL)
            self.assertEqual(csrf_token, "o07VuvBBvX241Q7zGirSBwqCNNwGUExD34IKAaLm")
            self.assertEqual(user_agent, "TestUA/1.0")
            self.assertEqual(cookies, {"laravel_session": "cookie123"})
            embeds = {
                0: "https://www.dailymotion.com/embed/video/x9demo0",
                1: "https://ok.ru/videoembed/9990001",
                2: "https://rumble.com/embed/v7demo2/",
                3: "https://voe.sx/e/demo3",
            }
            return embeds[server_index]

        async def _fake_head(_u: str):
            return False, 0, ""

        async def _fake_sniff(_u: str, bin_dir=None, **_kw):
            return types.SimpleNamespace(media_urls=[], headers={}, cookies=[], title="")

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch),
            mock.patch.object(self.handler, "_post_player_server", side_effect=_fake_post_server),
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "is_compucalitv_url", return_value=False),
            mock.patch.object(uploader, "is_animeyt_url", return_value=False),
            mock.patch.object(uploader, "identify_file_host", return_value=None),
            mock.patch.object(uploader, "_head_direct_url", side_effect=_fake_head),
            mock.patch.object(uploader, "ensure_ytdlp", return_value=None),
            mock.patch.object(uploader, "sniff_web_media", side_effect=_fake_sniff),
            tempfile.TemporaryDirectory() as td,
        ):
            probe = asyncio.run(uploader.probe_url_info(EP114_URL, Path(td)))

        self.assertEqual(probe.extractor_key, "seriesdonghua")
        self.assertGreaterEqual(len(probe.qualities), 1)
        self.assertEqual(probe.qualities[0].format_id, "https://rumble.com/embed/v7demo2/")
        self.assertEqual(probe.qualities[0].height, 1080)
        self.assertEqual(probe.headers.get("Referer"), EP114_URL)
        self.assertEqual(probe.filename, "")
        self.assertEqual([idx for _, _, idx, _ in api_calls], [2, 0, 1, 3])
        self.assertTrue(all(vid == 15754 for _, vid, _, _ in api_calls))
        return probe

    def test_episode_114_returns_options_with_url_and_headers(self) -> None:
        probe = self._run_episode_probe_via_registry()
        self.assertIn("Doupo Cangqiong 7 Episodio 114", probe.title)

    def test_series_page_without_player_returns_empty_list(self) -> None:
        serie_html = SERIE_FIXTURE.read_text(encoding="utf-8")

        async def _fake_fetch(_target_url: str, bin_dir=None):
            return serie_html, {"User-Agent": "TestUA/1.0", "Referer": SERIE_URL}, []

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch),
            mock.patch.object(self.handler, "_post_player_server") as post_mock,
            tempfile.TemporaryDirectory() as td,
        ):
            options = asyncio.run(self.handler.get_options(SERIE_URL, bin_dir=Path(td)))

        self.assertEqual(options, [])
        post_mock.assert_not_called()

    def test_broken_html_returns_empty_list_and_logs_warning(self) -> None:
        broken_html = "<html><body><div class='player-frame-wrap'>roto sin cierre"

        async def _fake_fetch(_target_url: str, bin_dir=None):
            return broken_html, {"User-Agent": "TestUA/1.0", "Referer": EP114_URL}, []

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch),
            self.assertLogs("hydrocompress.sites.seriesdonghua", level="WARNING") as cm,
            tempfile.TemporaryDirectory() as td,
        ):
            options = asyncio.run(self.handler.get_options(EP114_URL, bin_dir=Path(td)))

        self.assertEqual(options, [])
        self.assertTrue(any("roto" in msg.lower() for msg in cm.output))

    def test_mutation_unregistered_handler_fails_episode_test(self) -> None:
        sites_registry.unregister_site_handler(self.handler)
        self.assertIsNone(sites_registry.get_site_handler(EP114_URL))
        with self.assertRaises(AssertionError):
            self._run_episode_probe_via_registry()


if __name__ == "__main__":
    unittest.main()
