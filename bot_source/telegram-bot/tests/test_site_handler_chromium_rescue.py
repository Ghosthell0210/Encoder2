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
        cmds: list[list[str]] = []

        class _FakeStdout:
            async def readline(self) -> bytes:
                return b""

        class _FakeProc:
            returncode = 1
            stdout = _FakeStdout()

            async def wait(self) -> int:
                return 1

        async def _fake_exec(*cmd, **_kwargs):
            cmds.append([str(c) for c in cmd])
            return _FakeProc()

        async def _run() -> None:
            with (
                mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                mock.patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_exec),
                tempfile.TemporaryDirectory() as td,
            ):
                await uploader._run_ytdlp_download(
                    "yt-dlp",
                    "https://cdn.example/video.mp4",
                    Path(td),
                    asyncio.Event(),
                    1080,
                    {},
                )
                await uploader._run_ytdlp_download(
                    "yt-dlp",
                    "https://cdn.example/video.m3u8",
                    Path(td),
                    asyncio.Event(),
                    1080,
                    {},
                )

        asyncio.run(_run())
        self.assertEqual(len(cmds), 2)
        mp4_cmd, m3u8_cmd = cmds
        self.assertIn("--concurrent-fragments", mp4_cmd)
        self.assertEqual(mp4_cmd[mp4_cmd.index("--concurrent-fragments") + 1], "8")
        self.assertIn("--http-chunk-size", mp4_cmd)
        self.assertEqual(mp4_cmd[mp4_cmd.index("--http-chunk-size") + 1], "10M")

        self.assertIn("--concurrent-fragments", m3u8_cmd)
        self.assertEqual(m3u8_cmd[m3u8_cmd.index("--concurrent-fragments") + 1], "8")
        self.assertNotIn("--http-chunk-size", m3u8_cmd)

    def test_ytdlp_retries_compatible_mode_on_fragment_failure_and_skips_meta_403(self) -> None:
        seen_cmds: list[list[str]] = []

        class _FakeStdout:
            def __init__(self, lines: list[bytes]) -> None:
                self._lines = list(lines)

            async def readline(self) -> bytes:
                return self._lines.pop(0) if self._lines else b""

        class _FakeProc:
            def __init__(self, rc: int, lines: list[bytes]) -> None:
                self._rc = rc
                self.returncode = rc
                self.stdout = _FakeStdout(lines)

            async def wait(self) -> int:
                return self._rc

        async def _run() -> None:
            with (
                mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                tempfile.TemporaryDirectory() as td,
            ):
                td_path = Path(td)
                calls_frag = 0

                async def _exec_frag(*cmd, **_kwargs):
                    nonlocal calls_frag
                    calls_frag += 1
                    seen_cmds.append([str(c) for c in cmd])
                    if calls_frag == 1:
                        return _FakeProc(1, [b"ERROR: fragment 3 not found HTTP Error 503\n"])
                    (td_path / "Episode_1080p.mp4").write_bytes(b"MP4DATA")
                    return _FakeProc(0, [b"[download] 100% of 10.0MiB\n"])

                with mock.patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_exec_frag):
                    rc, out_f, _ = await uploader._run_ytdlp_download(
                        "yt-dlp",
                        "https://cdn.example/master.m3u8",
                        td_path,
                        asyncio.Event(),
                        1080,
                        {},
                    )
                self.assertEqual(rc, 0)
                self.assertIsNotNone(out_f)
                self.assertEqual(len(seen_cmds), 2)
                self.assertIn("--concurrent-fragments", seen_cmds[0])
                self.assertNotIn("--concurrent-fragments", seen_cmds[1])
                self.assertNotIn("--http-chunk-size", seen_cmds[1])

                # Metadata 403 with impersonate=False must NOT run a slow internal retry
                meta_cmds: list[list[str]] = []

                async def _exec_meta_403(*cmd, **_kwargs):
                    meta_cmds.append([str(c) for c in cmd])
                    return _FakeProc(1, [b"ERROR: [RumbleEmbed] v7e64l8: Unable to download JSON metadata: HTTP Error 403: Forbidden\n"])

                with mock.patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_exec_meta_403):
                    rc2, out_f2, _ = await uploader._run_ytdlp_download(
                        "yt-dlp",
                        "https://rumble.com/embed/v7e64l8/",
                        td_path,
                        asyncio.Event(),
                        1080,
                        {},
                        impersonate=False,
                    )
                self.assertNotEqual(rc2, 0)
                self.assertIsNone(out_f2)
                self.assertEqual(len(meta_cmds), 1)

        asyncio.run(_run())

    def test_ffmpeg_stream_copy_adds_hls_flags_for_tar_and_not_mp4(self) -> None:
        cmds: list[list[str]] = []

        class _FakeProc:
            def __init__(self, rc: int, err: bytes = b"") -> None:
                self.returncode = rc
                self._err = err

            async def communicate(self):
                return b"", self._err

            async def wait(self) -> int:
                return self.returncode

        async def _run() -> None:
            with (
                mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                tempfile.TemporaryDirectory() as td,
            ):
                td_path = Path(td)
                out_tar = td_path / "out_tar.mp4"
                out_mp4 = td_path / "out_mp4.mp4"
                step = 0

                async def _fake_exec(*cmd, **_kwargs):
                    nonlocal step
                    step += 1
                    c_list = [str(c) for c in cmd]
                    cmds.append(c_list)
                    # Call 1: Rumble .haa.tar?r_file=ch fails once with common multimedia extension -> retries with -extension_picky 0
                    if step == 1:
                        return _FakeProc(1, b"Filename extension of 'Y-w3A.haa.tar' is not a common multimedia extension")
                    if step == 2:
                        out_tar.write_bytes(b"OK_TAR_1080P")
                        return _FakeProc(0, b"")
                    # Call 3: plain .mp4 succeeds without -allowed_extensions
                    out_mp4.write_bytes(b"OK_MP4")
                    return _FakeProc(0, b"")

                with mock.patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_exec):
                    res_tar = await uploader._ffmpeg_stream_copy_download(
                        "https://hugh.cdn.rumble.cloud/video/fwe2/df/s8/2/Y/-/w/3/Y-w3A.haa.tar?r_file=ch",
                        out_tar,
                        {"Referer": "https://rumble.com/"},
                        asyncio.Event(),
                    )
                    res_mp4 = await uploader._ffmpeg_stream_copy_download(
                        "https://cdn.example/video.mp4",
                        out_mp4,
                        {},
                        asyncio.Event(),
                    )

                self.assertEqual(res_tar, out_tar)
                self.assertEqual(res_mp4, out_mp4)

        asyncio.run(_run())
        self.assertEqual(len(cmds), 3)
        self.assertIn("-f", cmds[0])
        self.assertEqual(cmds[0][cmds[0].index("-f") + 1], "hls")
        self.assertIn("-allowed_extensions", cmds[0])
        self.assertEqual(cmds[0][cmds[0].index("-allowed_extensions") + 1], "ALL")

        self.assertIn("-extension_picky", cmds[1])
        self.assertEqual(cmds[1][cmds[1].index("-extension_picky") + 1], "0")

        self.assertNotIn("-allowed_extensions", cmds[2])
        self.assertNotIn("-f", cmds[2])

    def test_sort_candidates_prioritizes_master_hd_and_largest_size(self) -> None:
        sizes = {
            "https://cdn.example/video.baa.mp4": 25_000_000,   # 240p sin tag
            "https://cdn.example/video.haa.mp4": 180_000_000,  # 1080p sin tag
        }

        async def _fake_head(url: str, _headers=None):
            return (True, sizes.get(url, 0), "")

        async def _run() -> list[str]:
            cands = [
                "https://cdn.example/timeline.jpg",
                "https://cdn.example/video.baa.mp4",
                "https://cdn.example/stream_360p.m3u8",
                "https://cdn.example/hls_variant.m3u8",
                "https://cdn.example/video.haa.mp4",
                "https://cdn.example/master.m3u8",
            ]
            with mock.patch.object(uploader, "_head_direct_url", side_effect=_fake_head):
                return await uploader._sort_candidates_by_resolution_and_size(cands, None, {})

        ordered = asyncio.run(_run())
        self.assertEqual(ordered[0], "https://cdn.example/master.m3u8")
        self.assertEqual(ordered[1], "https://cdn.example/hls_variant.m3u8")
        self.assertEqual(ordered[2], "https://cdn.example/video.haa.mp4")
        self.assertEqual(ordered[3], "https://cdn.example/video.baa.mp4")
        self.assertEqual(ordered[4], "https://cdn.example/stream_360p.m3u8")
        self.assertEqual(ordered[5], "https://cdn.example/timeline.jpg")

    def test_head_direct_url_falls_back_to_curl_cffi_on_http_403(self) -> None:
        class _FakeAioResp:
            def __init__(self, status: int, headers: dict[str, str]) -> None:
                self.status = status
                self.headers = headers

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

        class _FakeAioSess:
            def __init__(self, status: int, headers: dict[str, str], **_kw) -> None:
                self._status = status
                self._headers = headers

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            def head(self, *_args, **_kw):
                return _FakeAioResp(self._status, self._headers)

            def get(self, *_args, **_kw):
                return _FakeAioResp(self._status, self._headers)

        curl_calls = 0

        class _FakeCurlSess:
            def __init__(self, **_kw) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def head(self, *_args, **_kw):
                nonlocal curl_calls
                curl_calls += 1
                return types.SimpleNamespace(
                    status_code=200,
                    headers={"Content-Type": "video/mp4", "Content-Length": "180000000"},
                )

        fake_curl_mod = types.ModuleType("curl_cffi")
        fake_curl_req = types.ModuleType("curl_cffi.requests")
        fake_curl_req.AsyncSession = _FakeCurlSess

        async def _run() -> tuple[tuple[bool, int, str], int]:
            with (
                mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                mock.patch.object(uploader, "has_curl_cffi", return_value=True),
                mock.patch.object(uploader.aiohttp, "ClientSession", side_effect=lambda **_kw: _FakeAioSess(403, {})),
                mock.patch.dict(sys.modules, {"curl_cffi": fake_curl_mod, "curl_cffi.requests": fake_curl_req}),
            ):
                res = await uploader._head_direct_url("https://hugh.cdn.rumble.cloud/video/haa.mp4")

            curl_calls_after_403 = curl_calls
            with (
                mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                mock.patch.object(uploader, "has_curl_cffi", return_value=True),
                mock.patch.object(
                    uploader.aiohttp,
                    "ClientSession",
                    side_effect=lambda **_kw: _FakeAioSess(200, {"Content-Type": "text/html"}),
                ),
                mock.patch.dict(sys.modules, {"curl_cffi": fake_curl_mod, "curl_cffi.requests": fake_curl_req}),
            ):
                res_html = await uploader._head_direct_url("https://example.com/page")
            self.assertEqual(res_html, (False, 0, "page"))
            return res, curl_calls - curl_calls_after_403

        res_403, extra_curl_for_html = asyncio.run(_run())
        self.assertEqual(res_403, (True, 180000000, "haa.mp4"))
        self.assertEqual(extra_curl_for_html, 0)


if __name__ == "__main__":
    unittest.main()
