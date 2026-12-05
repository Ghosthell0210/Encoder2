"""Tests unitarios para _download_with_site_handler: rescate Chromium antibot, deduplicación, Chromium ausente y tope 3 min."""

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
    if "aiohttp" not in sys.modules:
        try:
            importlib.import_module("aiohttp")
        except ImportError:
            aio = types.ModuleType("aiohttp")
            aio.web = types.SimpleNamespace()
            aio.ClientTimeout = lambda **kw: types.SimpleNamespace(**kw)
            aio.TCPConnector = lambda **kw: types.SimpleNamespace(**kw)
            aio.ClientSession = object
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
            ps.cpu_percent = lambda interval=None: 10.0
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
            h_err.FloodWait = type("FloodWait", (Exception,), {})
            h_err.BadRequest = type("BadRequest", (Exception,), {})
            h_err.MessageNotModified = type("MessageNotModified", (Exception,), {})
            sys.modules["hydrogram.errors"] = h_err

            h_types = types.ModuleType("hydrogram.types")
            h_types.InlineKeyboardButton = lambda *a, **kw: types.SimpleNamespace(
                text=a[0] if a else kw.get("text", ""),
                callback_data=kw.get("callback_data", ""),
            )
            h_types.InlineKeyboardMarkup = lambda rows, *a, **kw: types.SimpleNamespace(inline_keyboard=rows)
            h_types.Message = object
            h_types.CallbackQuery = object
            sys.modules["hydrogram.types"] = h_types


_ensure_external_stubs()

from core import uploader  # noqa: E402
from sites import base as sites_base  # noqa: E402


class _DummyHandler(sites_base.SiteHandler):
    name = "xiansear"

    def matches(self, url: str) -> bool:
        return True

    async def get_options(self, url: str, bin_dir: Path | None = None):
        return []


class TestSiteHandlerChromiumRescue(unittest.TestCase):
    def test_embed_403_uses_chromium_rescue_returning_m3u8_before_next_candidate(self) -> None:
        episode_url = "https://www.xiansear.net/ver/donghua/i-will-eternal/temporada-4-episodio-22"
        embed_1 = "https://rumble.com/embed/v6tbg0x/?pub=111"
        embed_2 = "https://ok.ru/videoembed/99887766"
        rescued_m3u8 = "https://cdn.rumble.example/hls/v6tbg0x/master.m3u8"

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                out_mp4 = td_path / "Ep22.mp4"
                out_mp4.write_bytes(b"rescued_hls_bytes")

                ytdlp_calls: list[tuple[str, bool, str]] = []
                sniff_calls: list[str] = []

                async def _fake_ytdlp(
                    _ytdlp,
                    url,
                    _dest_dir,
                    _cancel,
                    _max_h,
                    hdrs,
                    cookies_file=None,
                    impersonate=False,
                    on_progress=None,
                    audio_lang=None,
                ):
                    ytdlp_calls.append((url, impersonate, hdrs.get("Referer", "")))
                    if url == embed_1:
                        return 1, None, "ERROR: HTTP Error 403: Forbidden\n"
                    if url == rescued_m3u8:
                        return 0, out_mp4, ""
                    raise AssertionError(f"No debería pasar a otro candidato si el rescate tuvo éxito: {url}")

                async def _fake_sniff(url: str, bin_dir=None, **_kw):
                    sniff_calls.append(url)
                    return types.SimpleNamespace(
                        page_url=url,
                        title="Ep 22",
                        media_urls=[rescued_m3u8],
                        headers={},
                        cookies=[],
                    )

                opts = [
                    sites_base.SiteOption(
                        url=embed_1,
                        height=1080,
                        headers={"Referer": episode_url, "User-Agent": "TestUA/1.0"},
                        is_direct_file=False,
                    ),
                    sites_base.SiteOption(
                        url=embed_2,
                        height=720,
                        headers={"Referer": episode_url, "User-Agent": "TestUA/1.0"},
                        is_direct_file=False,
                    ),
                ]

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                    mock.patch.object(uploader, "sniff_web_media", side_effect=_fake_sniff),
                ):
                    res = await uploader._download_with_site_handler(
                        _DummyHandler(),
                        opts,
                        td_path,
                        td_path,
                        asyncio.Event(),
                        1080,
                        "Ep22.mp4",
                        {},
                        None,
                        None,
                    )

                self.assertEqual(res, out_mp4)
                self.assertEqual(sniff_calls, [embed_1])
                self.assertEqual(
                    ytdlp_calls,
                    [
                        (embed_1, False, episode_url),
                        (embed_1, True, episode_url),
                        (rescued_m3u8, False, episode_url),
                    ],
                )

        asyncio.run(_run())

    def test_duplicate_embed_by_video_id_is_tried_only_once(self) -> None:
        embed_a = "https://rumble.com/embed/v6tbg0x/"
        embed_b = "https://rumble.com/embed/v6tbg0x/?pub=3ukcvp"
        embed_c = "https://rumble.com/embed/v6tbg0x/?pub=999xyz"
        embed_ok = "https://ok.ru/videoembed/123456"

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                attempted_urls: list[str] = []

                async def _fake_ytdlp(
                    _ytdlp,
                    url,
                    _dest_dir,
                    _cancel,
                    _max_h,
                    _hdrs,
                    cookies_file=None,
                    impersonate=False,
                    on_progress=None,
                    audio_lang=None,
                ):
                    attempted_urls.append(url)
                    return 1, None, "ERROR: HTTP Error 404: Not Found\n"

                opts = [
                    sites_base.SiteOption(url=embed_a, height=1080, is_direct_file=False),
                    sites_base.SiteOption(url=embed_b, height=1080, is_direct_file=False),
                    sites_base.SiteOption(url=embed_c, height=720, is_direct_file=False),
                    sites_base.SiteOption(url=embed_ok, height=720, is_direct_file=False),
                ]

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                ):
                    with self.assertRaises(RuntimeError):
                        await uploader._download_with_site_handler(
                            _DummyHandler(),
                            opts,
                            td_path,
                            td_path,
                            asyncio.Event(),
                            1080,
                            "Ep01.mp4",
                            {},
                            None,
                            None,
                        )

                self.assertEqual(attempted_urls, [embed_a, embed_ok])

        asyncio.run(_run())

    def test_chromium_unavailable_logs_clear_warning_and_continues_to_next_candidate(self) -> None:
        embed_1 = "https://rumble.com/embed/v6tbg0x/?pub=111"
        embed_2 = "https://ok.ru/videoembed/555666"

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                ok_file = td_path / "Ep01.mp4"
                ok_file.write_bytes(b"okru_bytes")

                async def _fake_ytdlp(
                    _ytdlp,
                    url,
                    _dest_dir,
                    _cancel,
                    _max_h,
                    _hdrs,
                    cookies_file=None,
                    impersonate=False,
                    on_progress=None,
                    audio_lang=None,
                ):
                    if url == embed_1:
                        return 1, None, "ERROR: HTTP Error 403: Forbidden\n"
                    return 0, ok_file, ""

                opts = [
                    sites_base.SiteOption(url=embed_1, height=1080, is_direct_file=False),
                    sites_base.SiteOption(url=embed_2, height=720, is_direct_file=False),
                ]

                # Caso A: sniff_web_media falla indicando que Chromium no está disponible
                async def _unavailable_sniff(*_a, **_kw):
                    raise RuntimeError("Playwright/Chromium no disponible: falta binario")

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                    mock.patch.object(uploader, "sniff_web_media", side_effect=_unavailable_sniff),
                    self.assertLogs("hydrocompress.uploader", level="WARNING") as log_a,
                ):
                    out_a = await uploader._download_with_site_handler(
                        _DummyHandler(),
                        opts,
                        td_path,
                        td_path,
                        asyncio.Event(),
                        1080,
                        "Ep01.mp4",
                        {},
                        None,
                        None,
                    )

                self.assertEqual(out_a, ok_file)
                self.assertTrue(any("chromium no disponible" in ln.lower() for ln in log_a.output))

                # Caso B: Playwright/Chromium no disponible directamente -> warning claro y sigue
                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                    mock.patch.object(uploader, "is_playwright_available", return_value=False),
                    self.assertLogs("hydrocompress.uploader", level="WARNING") as log_b,
                ):
                    out_b = await uploader._download_with_site_handler(
                        _DummyHandler(),
                        opts,
                        td_path,
                        td_path,
                        asyncio.Event(),
                        1080,
                        "Ep01.mp4",
                        {},
                        None,
                        None,
                    )

                self.assertEqual(out_b, ok_file)
                self.assertTrue(any("chromium no disponible" in ln.lower() for ln in log_b.output))

        asyncio.run(_run())

    def test_total_3_minute_timeout_stops_remaining_candidates(self) -> None:
        embed_1 = "https://rumble.com/embed/v6tbg0x/"
        embed_2 = "https://ok.ru/videoembed/777888"

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_now = [1000.0]
                attempted: list[str] = []

                async def _slow_ytdlp(
                    _ytdlp,
                    url,
                    _dest_dir,
                    _cancel,
                    _max_h,
                    _hdrs,
                    cookies_file=None,
                    impersonate=False,
                    on_progress=None,
                    audio_lang=None,
                ):
                    attempted.append(url)
                    fake_now[0] += 190.0
                    return 1, None, "ERROR: HTTP Error 404: Not Found\n"

                opts = [
                    sites_base.SiteOption(url=embed_1, height=1080, is_direct_file=False),
                    sites_base.SiteOption(url=embed_2, height=720, is_direct_file=False),
                ]

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_slow_ytdlp),
                    mock.patch.object(uploader.time, "monotonic", side_effect=lambda: fake_now[0]),
                    self.assertLogs("hydrocompress.uploader", level="WARNING") as log_cm,
                ):
                    with self.assertRaises(RuntimeError):
                        await uploader._download_with_site_handler(
                            _DummyHandler(),
                            opts,
                            td_path,
                            td_path,
                            asyncio.Event(),
                            1080,
                            "Ep01.mp4",
                            {},
                            None,
                            None,
                        )

                self.assertEqual(attempted, [embed_1])
                self.assertTrue(any("tope total" in ln.lower() or "180" in ln for ln in log_cm.output))

        asyncio.run(_run())

    def test_active_progress_exceeding_3_minutes_does_not_timeout(self) -> None:
        embed_1 = "https://rumble.com/embed/v6tbg0x/"

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                out_mp4 = td_path / "SlowActive.mp4"
                out_mp4.write_bytes(b"slow_active_video")
                fake_now = [1000.0]
                progress_events: list[tuple[int, int]] = []

                async def _user_progress(done: int, total: int, _speed: float) -> None:
                    progress_events.append((done, total))

                async def _slow_but_active_ytdlp(
                    _ytdlp,
                    _url,
                    _dest_dir,
                    _cancel,
                    _max_h,
                    _hdrs,
                    cookies_file=None,
                    impersonate=False,
                    on_progress=None,
                    audio_lang=None,
                ):
                    total = 500 * 1024 * 1024
                    # Simula 250s (> 3 min) de descarga con progreso continuo cada 50s
                    for step in range(1, 6):
                        fake_now[0] += 50.0
                        if on_progress is not None:
                            await on_progress(step * 100 * 1024 * 1024, total, 2 * 1024 * 1024)
                    return 0, out_mp4, ""

                opts = [
                    sites_base.SiteOption(url=embed_1, height=1080, is_direct_file=False),
                ]

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_slow_but_active_ytdlp),
                    mock.patch.object(uploader.time, "monotonic", side_effect=lambda: fake_now[0]),
                ):
                    res = await uploader._download_with_site_handler(
                        _DummyHandler(),
                        opts,
                        td_path,
                        td_path,
                        asyncio.Event(),
                        1080,
                        "SlowActive.mp4",
                        {},
                        _user_progress,
                        None,
                    )

                self.assertEqual(res, out_mp4)
                self.assertGreater(fake_now[0] - 1000.0, 240.0)
                self.assertEqual(len(progress_events), 5)

        asyncio.run(_run())

    def test_ytdlp_uses_concurrent_fragments_and_chunk_size(self) -> None:
        captured_cmd: list[str] = []

        class _FakeStdout:
            async def readline(self) -> bytes:
                return b""

        class _FakeProc:
            stdout = _FakeStdout()

            async def wait(self) -> int:
                return 1

        async def _fake_exec(*cmd, **_kwargs):
            captured_cmd.extend(str(c) for c in cmd)
            return _FakeProc()

        async def _run() -> None:
            with (
                mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                mock.patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_exec),
                tempfile.TemporaryDirectory() as td,
            ):
                await uploader._run_ytdlp_download(
                    "yt-dlp",
                    "https://cdn.example/video.m3u8",
                    Path(td),
                    asyncio.Event(),
                    1080,
                    {},
                )

        asyncio.run(_run())
        self.assertIn("--concurrent-fragments", captured_cmd)
        self.assertEqual(captured_cmd[captured_cmd.index("--concurrent-fragments") + 1], "8")
        self.assertIn("--http-chunk-size", captured_cmd)
        self.assertEqual(captured_cmd[captured_cmd.index("--http-chunk-size") + 1], "10M")


if __name__ == "__main__":
    unittest.main()
