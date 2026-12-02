"""Tests para _host_resolves_dns (reintentos y caché <=45s/no-caché host original), error_classify y log/UI de motivos."""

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

    if "aiosqlite" not in sys.modules:
        try:
            importlib.import_module("aiosqlite")
        except ImportError:
            asql = types.ModuleType("aiosqlite")
            asql.Connection = object
            asql.Row = object
            sys.modules["aiosqlite"] = asql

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
                text=a[0] if a else kw.get("text", ""),
                callback_data=kw.get("callback_data", ""),
            )
            h_types.InlineKeyboardMarkup = lambda rows, *a, **kw: types.SimpleNamespace(inline_keyboard=rows)
            h_types.Message = object
            h_types.CallbackQuery = object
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

    h_err_mod = sys.modules.get("hydrogram.errors")
    if h_err_mod is not None:
        for err_cls in (
            "PasswordHashInvalid",
            "PhoneCodeExpired",
            "PhoneCodeInvalid",
            "PhoneNumberInvalid",
            "SessionPasswordNeeded",
        ):
            if not hasattr(h_err_mod, err_cls):
                setattr(h_err_mod, err_cls, type(err_cls, (Exception,), {}))
    h_fid_mod = sys.modules.get("hydrogram.file_id")
    if h_fid_mod is None:
        h_fid_mod = types.ModuleType("hydrogram.file_id")
        h_fid_mod.FileId = object
        h_fid_mod.FileType = object
        sys.modules["hydrogram.file_id"] = h_fid_mod
    for submod_name, attrs in (
        ("hydrogram.raw", {"__path__": []}),
        ("hydrogram.raw.functions", {"__path__": []}),
        ("hydrogram.session", {"Session": object}),
    ):
        if submod_name not in sys.modules:
            m = types.ModuleType(submod_name)
            for k, v in attrs.items():
                setattr(m, k, v)
            sys.modules[submod_name] = m
    if "hydrogram.raw.functions.upload" not in sys.modules:
        h_raw_up = types.ModuleType("hydrogram.raw.functions.upload")
        for cls_name in ("GetFile", "SaveBigFilePart", "SaveFilePart"):
            setattr(h_raw_up, cls_name, type(cls_name, (), {"__init__": lambda self, **kw: self.__dict__.update(kw)}))
        sys.modules["hydrogram.raw.functions.upload"] = h_raw_up
    if "hydrogram.raw.types" not in sys.modules:
        h_raw_ty = types.ModuleType("hydrogram.raw.types")
        class _InputFileBase2:
            def __init__(self, **kw) -> None:
                self.__dict__.update(kw)
        h_raw_ty.InputDocumentFileLocation = _InputFileBase2
        h_raw_ty.InputFileBig = type("InputFileBig", (_InputFileBase2,), {})
        h_raw_ty.InputFile = type("InputFile", (_InputFileBase2,), {})
        sys.modules["hydrogram.raw.types"] = h_raw_ty


_ensure_external_stubs()

from core import net_guard, queue_manager, series_extractor, uploader, web_sniffer  # noqa: E402
from core.error_classify import classify_download_error  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from sites import base as sites_base  # noqa: E402


class TestDnsRetryAndCachePolicy(unittest.TestCase):
    def setUp(self) -> None:
        net_guard.get_net_guard().reset_state()
        web_sniffer.clear_failed_dns_cache()

    def tearDown(self) -> None:
        net_guard.get_net_guard().reset_state()
        web_sniffer.clear_failed_dns_cache()

    def test_transient_dns_failure_retries_then_succeeds_without_blocking_domain(self) -> None:
        async def _run() -> None:
            loop = asyncio.get_running_loop()
            calls = 0
            sleeps: list[float] = []

            async def _fake_sleep(sec: float) -> None:
                sleeps.append(sec)

            async def _flaky_getaddrinfo(host, port, **kwargs):
                nonlocal calls
                calls += 1
                if calls < 3:
                    raise socket.gaierror(-3, "Temporary failure in name resolution")
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.21.10.20", port))]

            with (
                mock.patch.object(loop, "getaddrinfo", side_effect=_flaky_getaddrinfo),
                mock.patch.object(web_sniffer, "resolve_host_doh", return_value=[]),
                mock.patch.object(web_sniffer.asyncio, "sleep", side_effect=_fake_sleep),
            ):
                ok = await web_sniffer._host_resolves_dns(
                    "https://seriesdonghua.com/ep/114",
                    original_host="seriesdonghua.com",
                )

            self.assertTrue(ok)
            self.assertEqual(calls, 3)
            self.assertEqual(sleeps, [1.0, 1.0])
            self.assertNotIn("seriesdonghua.com", web_sniffer._FAILED_DNS_CACHE)

        asyncio.run(_run())

    def test_original_host_never_cached_and_other_hosts_max_45s_on_any_exception(self) -> None:
        async def _run() -> None:
            loop = asyncio.get_running_loop()
            sleeps: list[float] = []
            calls = 0

            async def _fake_sleep(sec: float) -> None:
                sleeps.append(sec)

            async def _always_fail(host, port, **kwargs):
                nonlocal calls
                calls += 1
                raise socket.gaierror(-2, "Name or service not known")

            with (
                mock.patch.object(loop, "getaddrinfo", side_effect=_always_fail),
                mock.patch.object(web_sniffer, "resolve_host_doh", return_value=[]),
                mock.patch.object(web_sniffer.asyncio, "sleep", side_effect=_fake_sleep),
            ):
                # 1) Host original pasado explícitamente: 1 + 2 reintentos (1s) y NO se cachea
                ok_orig = await web_sniffer._host_resolves_dns(
                    "https://seriesdonghua.com/ep/1",
                    original_host="seriesdonghua.com",
                )
                self.assertFalse(ok_orig)
                self.assertEqual(calls, 3)
                self.assertEqual(sleeps, [1.0, 1.0])
                self.assertNotIn("seriesdonghua.com", web_sniffer._FAILED_DNS_CACHE)

                # 2) Otro host distinto al original: único intento (sin sleep) y caché máx. 45s
                t_before = time.monotonic()
                ok_other = await web_sniffer._host_resolves_dns(
                    "https://www.seriesdonghua.com/ep/1",
                    original_host="seriesdonghua.com",
                )
                t_after = time.monotonic()
                self.assertFalse(ok_other)
                self.assertEqual(calls, 4)
                self.assertEqual(sleeps, [1.0, 1.0])
                self.assertIn("www.seriesdonghua.com", web_sniffer._FAILED_DNS_CACHE)
                ttl = web_sniffer._FAILED_DNS_CACHE["www.seriesdonghua.com"] - t_before
                self.assertLessEqual(ttl, 45.0 + (t_after - t_before))
                self.assertGreater(ttl, 0.0)

                # 3) original_host=None se trata como NO original: único intento (sin sleep) y caché 45s
                t_before_none = time.monotonic()
                ok_none = await web_sniffer._host_resolves_dns("https://mirror.example.invalid/ep/1")
                t_after_none = time.monotonic()
                self.assertFalse(ok_none)
                self.assertEqual(calls, 5)
                self.assertEqual(sleeps, [1.0, 1.0])
                self.assertIn("mirror.example.invalid", web_sniffer._FAILED_DNS_CACHE)
                ttl_none = web_sniffer._FAILED_DNS_CACHE["mirror.example.invalid"] - t_before_none
                self.assertLessEqual(ttl_none, 45.0 + (t_after_none - t_before_none))
                self.assertGreater(ttl_none, 0.0)

        asyncio.run(_run())

    def test_fetch_page_html_passes_original_host(self) -> None:
        async def _run() -> None:
            seen_calls: list[tuple[str, str | None]] = []

            async def _fake_dns(cand_url: str, timeout_sec: float = 2.0, *, original_host: str | None = None) -> bool:
                seen_calls.append((cand_url, original_host))
                return False

            with mock.patch.object(series_extractor, "_host_resolves_dns", side_effect=_fake_dns):
                html_txt, _hdrs, _cookies = await series_extractor._fetch_page_html(
                    "https://www.seriesdonghua.com/doupo-cangqiong-7/"
                )

            self.assertEqual(html_txt, "")
            self.assertEqual(
                seen_calls,
                [
                    ("https://www.seriesdonghua.com/doupo-cangqiong-7/", "www.seriesdonghua.com"),
                    ("https://seriesdonghua.com/doupo-cangqiong-7/", "www.seriesdonghua.com"),
                ],
            )

        asyncio.run(_run())


class TestErrorClassifyAndQueueReason(unittest.TestCase):
    def test_classify_real_log_messages_and_markers(self) -> None:
        self.assertEqual(classify_download_error("DNS no resuelve"), ("dns", True))
        self.assertEqual(classify_download_error("HTTP Error 403: Forbidden"), ("antibot", True))
        self.assertEqual(classify_download_error("ERR_NAME_NOT_RESOLVED"), ("dns", True))
        self.assertEqual(classify_download_error("sin fuentes válidas"), ("other", True))
        self.assertEqual(
            classify_download_error("No se pudo descargar desde seriesdonghua: sin fuentes válidas."),
            ("other", True),
        )
        self.assertEqual(
            classify_download_error("ERROR: Unsupported URL: https://seriesdonghua.com/player/1"),
            ("no_players", False),
        )
        self.assertEqual(
            classify_download_error("No se pudo descargar tras yt-dlp y Playwright (HTTP Error 403: Forbidden)."),
            ("antibot", True),
        )
        self.assertEqual(classify_download_error("Cloudflare / Just a moment"), ("antibot", True))
        self.assertEqual(classify_download_error("HTTP Error 404: Not Found"), ("not_found", False))
        self.assertEqual(
            classify_download_error("HTTP Error 404: Not Found (cloudflare)"),
            ("not_found", False),
        )
        self.assertEqual(
            classify_download_error("Cloudflare devolvió HTTP 404"),
            ("not_found", False),
        )
        self.assertEqual(
            classify_download_error("Error 404 - Cloudflare"),
            ("not_found", False),
        )
        self.assertEqual(classify_download_error("No se encontró el subtítulo"), ("other", False))
        self.assertEqual(classify_download_error("Página no encontrada"), ("not_found", False))
        self.assertEqual(classify_download_error("El archivo solicitado no existe"), ("not_found", False))
        self.assertEqual(classify_download_error(asyncio.TimeoutError()), ("timeout", True))
        self.assertEqual(classify_download_error("Timeout 32000ms exceeded"), ("timeout", True))
        self.assertEqual(classify_download_error(socket.gaierror(-2, "fail")), ("dns", True))
        self.assertEqual(classify_download_error("Error inesperado de FFmpeg"), ("other", False))

    def test_queue_manager_logs_and_reports_reason_without_retrying(self) -> None:
        class _FakeStatusMsg:
            def __init__(self) -> None:
                self.edits: list[str] = []

            async def edit_text(self, text: str, **_kw):
                self.edits.append(text)
                return self

            async def delete(self) -> None:
                return None

        class _FakeDB:
            async def get_setting(self, _k: str, default: str = "") -> str:
                return default

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                cfg = types.SimpleNamespace(
                    work_dir=td_path / "work",
                    links_dir=td_path / "links",
                    data_dir=td_path / "data",
                    bin_dir=td_path / "bin",
                    max_concurrent_jobs=1,
                    fast_transfer_workers=1,
                    max_cpu_threads=2,
                    progress_interval_sec=0.0,
                    disk_reserve_gb=0.0,
                    owner_id=0,
                    large_file_uploader="split",
                )
                cfg.work_dir.mkdir(parents=True, exist_ok=True)
                cfg.data_dir.mkdir(parents=True, exist_ok=True)

                mgr = queue_manager.QueueManager(
                    client=object(),
                    config=cfg,
                    db=_FakeDB(),
                    direct_store=types.SimpleNamespace(),
                    user_session=types.SimpleNamespace(is_connected=False, is_premium=False),
                )
                st_msg = _FakeStatusMsg()
                job = queue_manager.CompressionJob(
                    job_id="ab12cd34",
                    user_id=123,
                    user_label="@test",
                    chat_id=123,
                    status_message=st_msg,
                    filename="Ep01.mp4",
                    options=CompressionOptions(),
                    source_url="https://seriesdonghua.com/ep/1",
                    action_kind="leech",
                )

                dl_mock = mock.AsyncMock(side_effect=RuntimeError("HTTP Error 404: Not Found"))
                with (
                    mock.patch.object(queue_manager, "download_from_url", dl_mock),
                    self.assertLogs("hydrocompress.queue", level="ERROR") as log_cm,
                ):
                    await mgr._execute_job(job)

                self.assertEqual(dl_mock.await_count, 1)
                self.assertTrue(any("[not_found" in line for line in log_cm.output))
                self.assertTrue(st_msg.edits)
                last_msg = st_msg.edits[-1]
                self.assertIn("Motivo:", last_msg)
                self.assertIn("not_found", last_msg)

        asyncio.run(_run())


class TestSiteHandlerDownloadDiagnostics(unittest.TestCase):
    def test_403_retries_once_with_impersonate_and_embed_skips_ffmpeg(self) -> None:
        class _DummyHandler(sites_base.SiteHandler):
            name = "seriesdonghua"

            def matches(self, url: str) -> bool:
                return True

            async def get_options(self, url: str, bin_dir: Path | None = None):
                return []

        embed_url = "https://rumble.com/embed/v75s1xa/?pub=4m2typ"

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                ok_file = td_path / "video.mp4"
                ok_file.write_bytes(b"mp4data")

                calls: list[tuple[str, bool]] = []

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
                    calls.append((url, impersonate))
                    if not impersonate:
                        return 1, None, "ERROR: unable to download webpage: HTTP Error 403: Forbidden\n"
                    return 0, ok_file, ""

                ff_mock = mock.AsyncMock(side_effect=AssertionError("No debe llamar ffmpeg para embed HTML"))
                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                    mock.patch.object(uploader, "_ffmpeg_stream_copy_download", ff_mock),
                    self.assertLogs("hydrocompress.uploader", level="WARNING") as log_cm,
                ):
                    out = await uploader._download_with_site_handler(
                        _DummyHandler(),
                        [sites_base.SiteOption(url=embed_url, height=1080, is_direct_file=False)],
                        td_path,
                        td_path,
                        asyncio.Event(),
                        1080,
                        "Ep01.mp4",
                        {},
                        None,
                        None,
                    )

                self.assertEqual(out, ok_file)
                self.assertEqual(calls, [(embed_url, False), (embed_url, True)])
                ff_mock.assert_not_called()
                embed_url_no_q = embed_url.split("?", 1)[0]
                self.assertTrue(
                    any(
                        embed_url_no_q in line and "antibot" in line and "HTTP Error 403: Forbidden" in line
                        for line in log_cm.output
                    )
                )
                self.assertFalse(any("?pub=4m2typ" in line for line in log_cm.output))

        asyncio.run(_run())

    def test_embed_failure_skips_ffmpeg_logs_last_3_lines_and_raises_reason(self) -> None:
        class _DummyHandler(sites_base.SiteHandler):
            name = "seriesdonghua"

            def matches(self, url: str) -> bool:
                return True

            async def get_options(self, url: str, bin_dir: Path | None = None):
                return []

        embed_url = "https://voe.sx/e/abcdef123?next=.m3u8"

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                calls: list[tuple[str, bool]] = []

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
                    calls.append((url, impersonate))
                    stderr_txt = (
                        "linea_antigua_descartada\n\n"
                        "[generic] Extrayendo embed\n"
                        "WARNING: retrying request\n"
                        "ERROR: HTTP Error 403: Forbidden\n"
                    )
                    return 1, None, stderr_txt

                ff_mock = mock.AsyncMock(side_effect=AssertionError("No debe llamar ffmpeg en embed HTML"))
                hls_mock = mock.AsyncMock(side_effect=AssertionError("No debe resolver HLS en embed HTML"))
                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                    mock.patch.object(uploader, "_ffmpeg_stream_copy_download", ff_mock),
                    mock.patch.object(uploader, "_resolve_hls_variant_for_height", hls_mock),
                    self.assertLogs("hydrocompress.uploader", level="WARNING") as log_cm,
                ):
                    with self.assertRaises(RuntimeError) as exc_ctx:
                        await uploader._download_with_site_handler(
                            _DummyHandler(),
                            [sites_base.SiteOption(url=embed_url, height=1080, is_direct_file=False)],
                            td_path,
                            td_path,
                            asyncio.Event(),
                            1080,
                            "Ep01.mp4",
                            {},
                            None,
                            None,
                        )

                self.assertEqual(calls, [(embed_url, False), (embed_url, True)])
                ff_mock.assert_not_called()
                hls_mock.assert_not_called()

                warn_joined = "\n".join(log_cm.output)
                self.assertIn(embed_url.split("?", 1)[0], warn_joined)
                self.assertNotIn("?next=.m3u8", warn_joined)
                self.assertIn("antibot", warn_joined)
                self.assertIn("[generic] Extrayendo embed", warn_joined)
                self.assertIn("WARNING: retrying request", warn_joined)
                self.assertIn("ERROR: HTTP Error 403: Forbidden", warn_joined)
                self.assertNotIn("linea_antigua_descartada", warn_joined)

                err_msg = str(exc_ctx.exception)
                self.assertIn("sin fuentes válidas", err_msg)
                self.assertIn("antibot", err_msg)
                self.assertIn("HTTP Error 403: Forbidden", err_msg)

        asyncio.run(_run())

    def test_stream_url_still_uses_ffmpeg_fallback_after_ytdlp_fails(self) -> None:
        class _DummyHandler(sites_base.SiteHandler):
            name = "dummy"

            def matches(self, url: str) -> bool:
                return True

            async def get_options(self, url: str, bin_dir: Path | None = None):
                return []

        stream_url = "https://cdn.example.com/hls/master.m3u8?token=abc"

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                ff_out = td_path / "Ep01.mp4"
                ff_out.write_bytes(b"tsdata")

                calls: list[tuple[str, bool]] = []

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
                    calls.append((url, impersonate))
                    return 1, None, "ERROR: Unsupported URL"

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                    mock.patch.object(uploader, "_resolve_hls_variant_for_height", return_value=stream_url),
                    mock.patch.object(uploader, "_ffmpeg_stream_copy_download", return_value=ff_out) as ff_mock,
                    self.assertLogs("hydrocompress.uploader", level="WARNING") as log_cm,
                ):
                    out = await uploader._download_with_site_handler(
                        _DummyHandler(),
                        [sites_base.SiteOption(url=stream_url, height=1080, is_direct_file=False)],
                        td_path,
                        td_path,
                        asyncio.Event(),
                        1080,
                        "Ep01.mp4",
                        {},
                        None,
                        None,
                    )

                self.assertEqual(out, ff_out)
                self.assertEqual(calls, [(stream_url, False)])
                ff_mock.assert_called_once()
                self.assertTrue(
                    any("no_players" in line and "Unsupported URL" in line for line in log_cm.output)
                )

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
