"""Tests para fallbacks de dominio, precheck DNS con caché 1h, límite 20s y respuestas 3xx en sniffer."""

from __future__ import annotations

import asyncio
import importlib
import socket
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_external_stubs() -> None:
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
            sys.modules["hydrogram.enums"] = types.SimpleNamespace(
                ParseMode=types.SimpleNamespace(MARKDOWN="markdown", HTML="html", DISABLED="disabled"),
                ChatType=types.SimpleNamespace(
                    PRIVATE="private", BOT="bot", GROUP="group", SUPERGROUP="supergroup", CHANNEL="channel"
                ),
            )
            sys.modules["hydrogram.errors"] = types.SimpleNamespace(
                FloodWait=Exception, BadRequest=Exception, MessageNotModified=Exception
            )


_ensure_external_stubs()

from core import series_extractor, web_sniffer  # noqa: E402


class TestDnsAndFallbacks(unittest.TestCase):
    def setUp(self) -> None:
        web_sniffer._FAILED_DNS_CACHE.clear()

    def tearDown(self) -> None:
        web_sniffer._FAILED_DNS_CACHE.clear()

    def test_domain_fallbacks_no_www_on_subdomains_and_no_invented_donghualife_mirrors(self) -> None:
        self.assertIs(series_extractor._get_domain_fallbacks, web_sniffer._get_domain_fallbacks)

        old_dl = "https://old.donghualife.com/episode/alquimia-suprema-2-episodio-x1"
        cands_old = web_sniffer._get_domain_fallbacks(old_dl)
        self.assertEqual(cands_old, [old_dl])

        sub_cands = web_sniffer._get_domain_fallbacks("https://m.example.org/ver/1")
        self.assertEqual(sub_cands, ["https://m.example.org/ver/1"])

        apex_dl = "https://donghualife.com/episode/alquimia-suprema-2-episodio-x1"
        cands_apex = web_sniffer._get_domain_fallbacks(apex_dl)
        self.assertEqual(
            cands_apex,
            [
                apex_dl,
                "https://www.donghualife.com/episode/alquimia-suprema-2-episodio-x1",
            ],
        )
        for bad_tld in (".net", ".gg", ".org", ".la", ".top", ".site"):
            self.assertFalse(any(bad_tld in u for u in cands_apex))

    def test_seriesdonghua_domain_fallbacks_pruned_to_seriesdonghua_com_only(self) -> None:
        for url in (
            "https://seriesdonghua.com/",
            "https://seriesdonghua.com/doupo-cangqiong-7/",
            "https://seriesdonghua.com/doupo-cangqiong-7-episodio-114/",
        ):
            self.assertEqual(web_sniffer._get_domain_fallbacks(url), [url])

        mirror_cands = web_sniffer._get_domain_fallbacks("https://seriesdonghua.top/doupo-cangqiong-7/")
        self.assertEqual(
            mirror_cands,
            [
                "https://seriesdonghua.top/doupo-cangqiong-7/",
                "https://seriesdonghua.com/doupo-cangqiong-7/",
            ],
        )
        www_cands = web_sniffer._get_domain_fallbacks("https://www.seriesdonghua.com/doupo-cangqiong-7/")
        self.assertEqual(
            www_cands,
            [
                "https://www.seriesdonghua.com/doupo-cangqiong-7/",
                "https://seriesdonghua.com/doupo-cangqiong-7/",
            ],
        )

    def test_non_resolving_host_is_skipped_under_1s_and_cached_1h(self) -> None:
        self.assertEqual(web_sniffer._DNS_CACHE_TTL_SEC, 45.0)
        self.assertEqual(web_sniffer._DNS_CHECK_TIMEOUT_SEC, 2.0)

        calls = 0

        async def _run() -> None:
            nonlocal calls
            loop = asyncio.get_running_loop()

            async def _fake_getaddrinfo(host, port, **kwargs):
                nonlocal calls
                calls += 1
                raise socket.gaierror(-2, "Name or service not known")

            async def _fake_sleep(_sec: float) -> None:
                return None

            with (
                mock.patch.object(loop, "getaddrinfo", side_effect=_fake_getaddrinfo),
                mock.patch.object(web_sniffer.asyncio, "sleep", side_effect=_fake_sleep),
                mock.patch.object(series_extractor, "has_curl_cffi", return_value=False),
                mock.patch.object(
                    series_extractor.aiohttp,
                    "ClientSession",
                    side_effect=AssertionError("No debe abrir aiohttp si DNS falla"),
                ),
                mock.patch.object(
                    series_extractor,
                    "sniff_web_media",
                    side_effect=AssertionError("No debe lanzar Playwright si DNS falla"),
                ),
            ):
                t0 = time.monotonic()
                html_res, _, _ = await series_extractor._fetch_page_html(
                    "https://old.no-existe-este-host.invalid/episode/1"
                )
                elapsed = time.monotonic() - t0
                self.assertEqual(html_res, "")
                self.assertLess(elapsed, 1.0)
                self.assertEqual(calls, 3)

                # Con original_host=None (no original): 1 intento y cachea 45s
                ok_uncached = await web_sniffer._host_resolves_dns(
                    "https://old.no-existe-este-host.invalid/episode/2"
                )
                self.assertFalse(ok_uncached)
                self.assertEqual(calls, 4)

                # Siguiente llamada dentro de 45s: usa caché sin invocar getaddrinfo
                ok_cached = await web_sniffer._host_resolves_dns(
                    "https://old.no-existe-este-host.invalid/episode/3"
                )
                self.assertFalse(ok_cached)
                self.assertEqual(calls, 4)

        asyncio.run(_run())

    def test_extract_series_catalog_20s_limit_with_fake_sleep_returns_partial(self) -> None:
        self.assertEqual(series_extractor._EXTRACT_CATALOG_TIMEOUT_SEC, 20.0)

        ep_url = "https://old.donghualife.com/episode/alquimia-suprema-2-episodio-x1"
        ep_html = (
            "<html><head><title>Alquimia Suprema</title></head><body>"
            "<h1>Alquimia Suprema</h1>"
            "<a href='https://old.donghualife.com/series/alquimia-suprema'>Serie</a>"
            "</body></html>"
        )

        async def _fake_fetch(target_url: str, bin_dir=None):
            if target_url.rstrip("/") == ep_url.rstrip("/"):
                return ep_html, {"Referer": ep_url}, []
            # Simula un bloqueo lento >20s en la página padre
            await asyncio.sleep(25.0)
            return "", {}, []

        seen_timeouts: list[float] = []
        real_wait_for = asyncio.wait_for

        async def _fake_wait_for(coro, timeout=None):
            seen_timeouts.append(timeout)
            # Fuerza timeout corto usando el mecanismo real de asyncio.wait_for tras verificar 20.0 s
            return await real_wait_for(coro, timeout=0.05)

        t0 = time.monotonic()
        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch),
            mock.patch.object(series_extractor.asyncio, "wait_for", side_effect=_fake_wait_for),
        ):
            catalog = asyncio.run(series_extractor.extract_series_catalog(ep_url))
        elapsed = time.monotonic() - t0

        self.assertEqual(seen_timeouts, [20.0])
        self.assertLess(elapsed, 1.0)
        assert catalog is not None
        self.assertEqual(catalog.total_episodes, 1)
        self.assertIsNotNone(catalog.current_episode)
        self.assertEqual(catalog.current_episode.episode, 1)

    def test_web_sniffer_skips_3xx_body_and_logs_body_errors_at_debug(self) -> None:
        resp_302_text_called = False

        class _FakeResp302:
            url = "https://example.org/redirect"
            status = 302
            headers = {"content-type": "text/html", "content-length": "120"}
            request = types.SimpleNamespace(headers={})

            async def text(self) -> str:
                nonlocal resp_302_text_called
                resp_302_text_called = True
                return "redirect"

        class _FakeResp200Broken:
            url = "https://example.org/broken-body"
            status = 200
            headers = {"content-type": "text/html", "content-length": "120"}
            request = types.SimpleNamespace(headers={})

            async def text(self) -> str:
                raise RuntimeError("ProtocolError body unavailable")

        handlers: dict[str, object] = {}

        class _FakePage:
            frames: list = []
            main_frame = types.SimpleNamespace(locator=lambda s: types.SimpleNamespace(first=types.SimpleNamespace(count=lambda: asyncio.sleep(0, result=0))))

            def on(self, ev: str, fn) -> None:
                handlers[ev] = fn

            async def goto(self, *a, **kw) -> None:
                return None

            async def title(self) -> str:
                return "Test"

            async def content(self) -> str:
                return "<html></html>"

            def locator(self, sel: str):
                async def _cnt() -> int:
                    return 0
                return types.SimpleNamespace(count=_cnt)

        fake_page = _FakePage()

        class _FakeContext:
            pages = [fake_page]

            def on(self, *a, **kw) -> None:
                pass

            async def route(self, *a, **kw) -> None:
                pass

            async def add_init_script(self, *a, **kw) -> None:
                pass

            async def cookies(self) -> list:
                return []

            async def close(self) -> None:
                pass

        async def _launch_ctx(*a, **kw):
            return _FakeContext()

        class _FakePlaywrightCM:
            async def __aenter__(self):
                return types.SimpleNamespace(
                    chromium=types.SimpleNamespace(
                        launch_persistent_context=_launch_ctx
                    )
                )

            async def __aexit__(self, *a) -> None:
                return None

        fake_pw_mod = types.ModuleType("playwright.async_api")
        fake_pw_mod.async_playwright = lambda: _FakePlaywrightCM()
        fake_pw_pkg = types.ModuleType("playwright")
        fake_pw_pkg.async_api = fake_pw_mod

        async def _run() -> None:
            orig_tempdir = tempfile.tempdir
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                try:
                    with (
                        mock.patch.dict(web_sniffer.os.environ, {}, clear=False),
                        mock.patch.dict(sys.modules, {"playwright": fake_pw_pkg, "playwright.async_api": fake_pw_mod}),
                        mock.patch.object(web_sniffer, "is_playwright_available", return_value=True),
                        mock.patch.object(web_sniffer, "find_playwright_chromium_executable", return_value=td_path / "chrome"),
                        mock.patch.object(web_sniffer, "find_missing_shared_libs", return_value=[]),
                        mock.patch.object(web_sniffer, "build_disk_safe_env", return_value={"TMPDIR": td, "TEMP": td, "TMP": td, "XDG_CACHE_HOME": td, "XDG_CONFIG_HOME": td, "XDG_DATA_HOME": td, "PIP_CACHE_DIR": td, "PLAYWRIGHT_BROWSERS_PATH": td, "PLAYWRIGHT_SKIP_BROWSER_GC": "1", "npm_config_cache": td}),
                        mock.patch.object(web_sniffer, "_validate_external_url", side_effect=lambda u: u),
                        mock.patch.object(web_sniffer, "resolve_host_doh", return_value=[]),
                        mock.patch.object(web_sniffer, "_host_resolves_dns", return_value=True),
                        mock.patch.object(web_sniffer.asyncio, "sleep", return_value=None),
                    ):
                        (td_path / "chrome").write_text("", encoding="utf-8")
                        orig_goto = fake_page.goto

                        async def _goto_with_resps(*a, **kw):
                            on_resp = handlers["response"]
                            on_resp(_FakeResp302())
                            on_resp(_FakeResp200Broken())
                            return await orig_goto(*a, **kw)

                        fake_page.goto = _goto_with_resps
                        with self.assertLogs("hydrocompress.sniffer", level="DEBUG") as cm:
                            await web_sniffer.sniff_web_media("https://example.org/ep1", bin_dir=td_path)

                        self.assertFalse(resp_302_text_called)
                        debug_logs = [m for m in cm.output if "Error leyendo cuerpo de respuesta en sniffer" in m]
                        self.assertTrue(debug_logs)
                        self.assertTrue(all(m.startswith("DEBUG:") for m in debug_logs))

                    # Verifica también que el bucle de navegación de web_sniffer salta hosts que no resuelven
                    loop = asyncio.get_running_loop()

                    async def _fail_dns(*a, **kw):
                        raise socket.gaierror(-2, "Name or service not known")

                    async def _fake_sleep(_sec: float) -> None:
                        return None

                    fake_page.goto = mock.AsyncMock(side_effect=AssertionError("No debe llamar page.goto si DNS falla"))
                    with (
                        mock.patch.dict(web_sniffer.os.environ, {}, clear=False),
                        mock.patch.dict(sys.modules, {"playwright": fake_pw_pkg, "playwright.async_api": fake_pw_mod}),
                        mock.patch.object(web_sniffer, "is_playwright_available", return_value=True),
                        mock.patch.object(web_sniffer, "find_playwright_chromium_executable", return_value=td_path / "chrome"),
                        mock.patch.object(web_sniffer, "find_missing_shared_libs", return_value=[]),
                        mock.patch.object(web_sniffer, "build_disk_safe_env", return_value={"TMPDIR": td, "TEMP": td, "TMP": td, "XDG_CACHE_HOME": td, "XDG_CONFIG_HOME": td, "XDG_DATA_HOME": td, "PIP_CACHE_DIR": td, "PLAYWRIGHT_BROWSERS_PATH": td, "PLAYWRIGHT_SKIP_BROWSER_GC": "1", "npm_config_cache": td}),
                        mock.patch.object(web_sniffer, "_validate_external_url", side_effect=lambda u: u),
                        mock.patch.object(web_sniffer, "resolve_host_doh", return_value=[]),
                        mock.patch.object(web_sniffer.asyncio, "sleep", side_effect=_fake_sleep),
                        mock.patch.object(loop, "getaddrinfo", side_effect=_fail_dns),
                    ):
                        t0 = time.monotonic()
                        with self.assertRaises(RuntimeError):
                            await web_sniffer.sniff_web_media("https://old.no-dns-sniffer.invalid/ep1", bin_dir=td_path)
                        self.assertLess(time.monotonic() - t0, 1.0)
                        fake_page.goto.assert_not_called()
                finally:
                    tempfile.tempdir = orig_tempdir

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
