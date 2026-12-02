"""Tests para reintentos en QueueManager, limpieza de parciales, pausa entre capítulos y categoría agregada."""

from __future__ import annotations

import asyncio
import importlib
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
            aio.ClientSession = object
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


_ensure_external_stubs()

from core import net_guard, queue_manager, uploader  # noqa: E402
from core.error_classify import classify_download_error  # noqa: E402
from core.ffmpeg_engine import CompressionOptions, JobCancelledError  # noqa: E402
from core.media_probe import MediaInfo  # noqa: E402
from sites import base as sites_base  # noqa: E402


class _FakeStatusMsg:
    def __init__(self) -> None:
        self.edits: list[str] = []
        self.deleted = False

    async def edit_text(self, text: str, **_kw):
        self.edits.append(text)
        return self

    async def delete(self) -> None:
        self.deleted = True


class _FakeDB:
    async def get_setting(self, _k: str, default: str = "") -> str:
        return default

    async def get_custom_thumb(self, _uid: int):
        return None

    async def record_job_completion(self, *_a, **_kw) -> None:
        return None

    async def record_job_metrics(self, *_a, **_kw) -> None:
        return None

    async def record_processed_item(self, *_a, **_kw) -> None:
        return None


def _make_manager(td_path: Path) -> queue_manager.QueueManager:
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
    return queue_manager.QueueManager(
        client=object(),
        config=cfg,
        db=_FakeDB(),
        direct_store=types.SimpleNamespace(),
        user_session=types.SimpleNamespace(is_connected=False, is_premium=False),
    )


def _make_job(job_id: str, url: str) -> queue_manager.CompressionJob:
    return queue_manager.CompressionJob(
        job_id=job_id,
        user_id=123,
        user_label="@test",
        chat_id=123,
        status_message=_FakeStatusMsg(),
        filename="Ep01.mp4",
        options=CompressionOptions(),
        source_url=url,
        action_kind="leech",
    )


class TestQueueRetriesAndDomainPause(unittest.TestCase):
    def setUp(self) -> None:
        net_guard.get_net_guard().reset_state()

    def tearDown(self) -> None:
        net_guard.get_net_guard().reset_state()

    def test_transient_error_retries_clears_partials_and_succeeds_on_second_attempt(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                mgr = _make_manager(td_path)
                job = _make_job("retry_ok", "https://seriesdonghua.com/ep/1")

                attempts = 0
                waits: list[float] = []
                partials_left_on_retry: list[list[str]] = []

                async def _fake_dl(url, dest_dir: Path, *_a, **_kw):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        (dest_dir / "ep.mp4.part").write_bytes(b"partial")
                        (dest_dir / "frag_dir").mkdir(exist_ok=True)
                        (dest_dir / "frag_dir" / "seg1.ts").write_bytes(b"seg")
                        raise RuntimeError("HTTP Error 403: Forbidden")
                    partials_left_on_retry.append([p.name for p in dest_dir.iterdir()])
                    out_file = dest_dir / "Ep01.mp4"
                    out_file.write_bytes(b"full_video_bytes")
                    return out_file

                async def _fake_wait(cancel_event: asyncio.Event, delay_sec: float) -> bool:
                    waits.append(delay_sec)
                    return not cancel_event.is_set()

                fake_info = MediaInfo(path=td_path / "x.mp4", file_size=16, duration=12.0, width=1280, height=720)
                with (
                    mock.patch.object(queue_manager, "download_from_url", side_effect=_fake_dl),
                    mock.patch.object(queue_manager, "_wait_cancelable", side_effect=_fake_wait),
                    mock.patch.object(queue_manager, "probe_media", return_value=fake_info),
                    mock.patch.object(queue_manager, "generate_thumbnail_frame", return_value=None),
                    mock.patch.object(mgr, "_deliver_raw_stream_parts", return_value=False) as deliv_mock,
                    self.assertLogs("hydrocompress.queue", level="WARNING") as log_cm,
                ):
                    await mgr._execute_job(job)

                self.assertEqual(attempts, 2)
                self.assertEqual(waits, [8.0])
                self.assertEqual(partials_left_on_retry, [[]])
                self.assertTrue(any("Reintento 1/2" in ln and "[antibot]" in ln for ln in log_cm.output))
                deliv_mock.assert_awaited_once()
                self.assertTrue(job.status_message.deleted)

        asyncio.run(_run())

    def test_transient_error_uses_8s_then_20s_max_2_retries_and_5min_cap(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                mgr = _make_manager(td_path)
                job = _make_job("retry_max", "https://seriesdonghua.com/ep/2")
                waits: list[float] = []

                async def _fake_wait(cancel_event: asyncio.Event, delay_sec: float) -> bool:
                    waits.append(delay_sec)
                    return not cancel_event.is_set()

                dl_mock = mock.AsyncMock(side_effect=RuntimeError("Timeout 32000ms exceeded"))
                with (
                    mock.patch.object(queue_manager, "download_from_url", dl_mock),
                    mock.patch.object(queue_manager, "_wait_cancelable", side_effect=_fake_wait),
                    self.assertLogs("hydrocompress.queue", level="WARNING") as log_cm,
                ):
                    await mgr._execute_job(job)

                self.assertEqual(dl_mock.await_count, 3)
                self.assertEqual(waits, [8.0, 20.0])
                self.assertTrue(any("Reintento 1/2" in ln and "[timeout]" in ln for ln in log_cm.output))
                self.assertTrue(any("Reintento 2/2" in ln and "[timeout]" in ln for ln in log_cm.output))
                self.assertIn("Motivo:", job.status_message.edits[-1])
                self.assertIn("timeout", job.status_message.edits[-1])

                # Tope total de 5 minutos: si ya pasaron >300s en el intento 1, no reintenta
                mgr2 = _make_manager(td_path)
                job2 = _make_job("retry_cap", "https://other-site.example/ep/1")
                waits2: list[float] = []

                async def _fake_wait2(cancel_event: asyncio.Event, delay_sec: float) -> bool:
                    waits2.append(delay_sec)
                    return True

                fake_now = [100.0]

                async def _dl_slow_fail(*_a, **_kw):
                    fake_now[0] += 305.0
                    raise RuntimeError("Timeout 32000ms exceeded")

                dl_mock2 = mock.AsyncMock(side_effect=_dl_slow_fail)
                with (
                    mock.patch.object(queue_manager, "download_from_url", dl_mock2),
                    mock.patch.object(queue_manager, "_wait_cancelable", side_effect=_fake_wait2),
                    mock.patch.object(queue_manager.time, "monotonic", side_effect=lambda: fake_now[0]),
                ):
                    await mgr2._execute_job(job2)

                self.assertEqual(dl_mock2.await_count, 1)
                self.assertEqual(waits2, [])

        asyncio.run(_run())

    def test_definitive_error_and_job_cancelled_never_retry(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                mgr = _make_manager(td_path)

                job_def = _make_job("def_err", "https://seriesdonghua.com/ep/3")
                dl_def = mock.AsyncMock(side_effect=RuntimeError("ERROR: Unsupported URL"))
                wait_mock = mock.AsyncMock(side_effect=AssertionError("No debe esperar en error definitivo"))
                with (
                    mock.patch.object(queue_manager, "download_from_url", dl_def),
                    mock.patch.object(queue_manager, "_wait_cancelable", wait_mock),
                ):
                    await mgr._execute_job(job_def)

                self.assertEqual(dl_def.await_count, 1)
                wait_mock.assert_not_called()
                self.assertIn("no_players", job_def.status_message.edits[-1])

                mgr2 = _make_manager(td_path)
                job_can = _make_job("can_err", "https://seriesdonghua.com/ep/4")
                dl_can = mock.AsyncMock(side_effect=JobCancelledError("cancelado por usuario"))
                with (
                    mock.patch.object(queue_manager, "download_from_url", dl_can),
                    mock.patch.object(queue_manager, "_wait_cancelable", wait_mock),
                ):
                    await mgr2._execute_job(job_can)

                self.assertEqual(dl_can.await_count, 1)
                self.assertIn("cancelado", job_can.status_message.edits[-1].lower())

        asyncio.run(_run())

    def test_cancel_during_retry_wait_aborts_immediately(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                mgr = _make_manager(td_path)
                job = _make_job("cancel_wait", "https://seriesdonghua.com/ep/5")

                dl_mock = mock.AsyncMock(side_effect=RuntimeError("HTTP Error 403: Forbidden"))

                async def _cancel_soon() -> None:
                    await asyncio.sleep(0.03)
                    job.cancel_event.set()

                t0 = time.monotonic()
                canceler = asyncio.create_task(_cancel_soon())
                try:
                    with mock.patch.object(queue_manager, "download_from_url", dl_mock):
                        await mgr._execute_job(job)
                finally:
                    await canceler
                elapsed = time.monotonic() - t0

                self.assertLess(elapsed, 1.0)
                self.assertEqual(dl_mock.await_count, 1)
                self.assertIn("cancelado", job.status_message.edits[-1].lower())

        asyncio.run(_run())

    def test_same_domain_pause_4_to_6s_when_recent_and_cancelable(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                mgr = _make_manager(td_path)
                waits: list[float] = []

                async def _fake_wait(cancel_event: asyncio.Event, delay_sec: float) -> bool:
                    waits.append(delay_sec)
                    return not cancel_event.is_set()

                # Trabajo 1 sobre seriesdonghua.com
                j1 = _make_job("dom1", "https://seriesdonghua.com/ep/10")
                dl1 = mock.AsyncMock(side_effect=RuntimeError("HTTP Error 404: Not Found"))
                with (
                    mock.patch.object(queue_manager, "download_from_url", dl1),
                    mock.patch.object(queue_manager, "_wait_cancelable", side_effect=_fake_wait),
                ):
                    await mgr._execute_job(j1)
                self.assertEqual(waits, [])

                # Trabajo 2 sobre mismo dominio (subdominio www) <5s después: pausa 4-6s
                j2 = _make_job("dom2", "https://www.seriesdonghua.com/ep/11")
                dl2 = mock.AsyncMock(side_effect=RuntimeError("HTTP Error 404: Not Found"))
                with (
                    mock.patch.object(queue_manager, "download_from_url", dl2),
                    mock.patch.object(queue_manager, "_wait_cancelable", side_effect=_fake_wait),
                ):
                    await mgr._execute_job(j2)
                self.assertEqual(len(waits), 1)
                self.assertGreaterEqual(waits[0], 4.0)
                self.assertLessEqual(waits[0], 6.0)

                # Trabajo 3 sobre dominio distinto: sin pausa
                j3 = _make_job("dom3", "https://animeyt.cc/ep/1")
                dl3 = mock.AsyncMock(side_effect=RuntimeError("HTTP Error 404: Not Found"))
                with (
                    mock.patch.object(queue_manager, "download_from_url", dl3),
                    mock.patch.object(queue_manager, "_wait_cancelable", side_effect=_fake_wait),
                ):
                    await mgr._execute_job(j3)
                self.assertEqual(len(waits), 1)

                # Trabajo 4 sobre mismo dominio cancelado durante la pausa real de 4-6s
                j4 = _make_job("dom4", "https://seriesdonghua.com/ep/12")
                dl4 = mock.AsyncMock(side_effect=AssertionError("No debe iniciar descarga si se canceló en pausa"))

                async def _cancel_soon() -> None:
                    await asyncio.sleep(0.03)
                    j4.cancel_event.set()

                t0 = time.monotonic()
                canceler = asyncio.create_task(_cancel_soon())
                try:
                    with mock.patch.object(queue_manager, "download_from_url", dl4):
                        await mgr._execute_job(j4)
                finally:
                    await canceler
                self.assertLess(time.monotonic() - t0, 1.0)
                dl4.assert_not_called()
                self.assertIn("cancelado", j4.status_message.edits[-1].lower())

        asyncio.run(_run())

    def test_site_handler_aggregated_transient_category_summary_and_no_query_logs(self) -> None:
        class _DummyHandler(sites_base.SiteHandler):
            name = "seriesdonghua"

            def matches(self, url: str) -> bool:
                return True

            async def get_options(self, url: str, bin_dir: Path | None = None):
                return []

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)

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
                    if "voe.sx" in url:
                        return 1, None, "ERROR: Unsupported URL"
                    if "rumble.com" in url:
                        return 1, None, "ERROR: HTTP Error 403: Forbidden"
                    return 1, None, "ERROR: HTTP Error 404: Not Found"

                opts = [
                    sites_base.SiteOption(url="https://voe.sx/e/abc?token=secret1", height=1080, is_direct_file=False),
                    sites_base.SiteOption(url="https://rumble.com/embed/v123/?pub=secret2", height=720, is_direct_file=False),
                    sites_base.SiteOption(url="https://ok.ru/videoembed/999?sig=secret3", height=480, is_direct_file=False),
                ]
                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                    self.assertLogs("hydrocompress.uploader", level="WARNING") as log_cm,
                ):
                    with self.assertRaises(RuntimeError) as exc_ctx:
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

                err_msg = str(exc_ctx.exception)
                self.assertIn("sin fuentes válidas", err_msg)
                self.assertIn("voe.sx: no_players | rumble.com: antibot | ok.ru: not_found", err_msg)
                self.assertEqual(classify_download_error(err_msg), ("antibot", True))

                warn_joined = "\n".join(log_cm.output)
                self.assertIn("https://voe.sx/e/abc", warn_joined)
                self.assertIn("https://rumble.com/embed/v123/", warn_joined)
                self.assertIn("https://ok.ru/videoembed/999", warn_joined)
                self.assertNotIn("token=secret1", warn_joined)
                self.assertNotIn("pub=secret2", warn_joined)
                self.assertNotIn("sig=secret3", warn_joined)

                # Si ningún candidato es pasajero (dns/antibot/timeout), gana el último
                opts_def = [
                    sites_base.SiteOption(url="https://ok.ru/videoembed/999?sig=s", height=1080, is_direct_file=False),
                    sites_base.SiteOption(url="https://voe.sx/e/abc?token=t", height=720, is_direct_file=False),
                ]
                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                ):
                    with self.assertRaises(RuntimeError) as exc_def:
                        await uploader._download_with_site_handler(
                            _DummyHandler(),
                            opts_def,
                            td_path,
                            td_path,
                            asyncio.Event(),
                            1080,
                            "Ep01.mp4",
                            {},
                            None,
                            None,
                        )
                self.assertIn("ok.ru: not_found | voe.sx: no_players", str(exc_def.exception))
                self.assertEqual(classify_download_error(str(exc_def.exception)), ("no_players", False))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
