"""Tests para selección múltiple (1,3,7,9), re-escaneo Playwright y subida ordenada en lote."""

from __future__ import annotations

import asyncio
import importlib
import re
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

    # Configurar stubs de hydrogram incondicionalmente
    h = types.ModuleType("hydrogram")
    h.__path__ = []
    h.Client = object

    class _FakeFilter:
        def __and__(self, _other):
            return self

        def __or__(self, _other):
            return self

        def __invert__(self):
            return self

    h_filters = types.ModuleType("hydrogram.filters")
    h_filters.text = _FakeFilter()
    h_filters.private = _FakeFilter()
    h_filters.video = _FakeFilter()
    h_filters.document = _FakeFilter()
    h_filters.animation = _FakeFilter()
    h_filters.photo = _FakeFilter()
    h_filters.reply = _FakeFilter()
    h_filters.command = lambda *_a, **_kw: _FakeFilter()
    h_filters.regex = lambda pattern, *_a, **_kw: (lambda f: setattr(f, "pattern", pattern) or f)(_FakeFilter())

    h.filters = h_filters
    sys.modules["hydrogram"] = h
    sys.modules["hydrogram.filters"] = h_filters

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
    h_err.PasswordHashInvalid = type("PasswordHashInvalid", (Exception,), {})
    h_err.PhoneCodeExpired = type("PhoneCodeExpired", (Exception,), {})
    h_err.PhoneCodeInvalid = type("PhoneCodeInvalid", (Exception,), {})
    h_err.PhoneNumberInvalid = type("PhoneNumberInvalid", (Exception,), {})
    h_err.SessionPasswordNeeded = type("SessionPasswordNeeded", (Exception,), {})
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


_ensure_external_stubs()

from core import queue_manager, series_extractor, ui_helpers  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.media_probe import MediaInfo  # noqa: E402
from handlers import user_handlers  # noqa: E402


class _FakeMsg:
    def __init__(self, text: str = "", uid: int = 100, chat_id: int = 100) -> None:
        self.text = text
        self.from_user = types.SimpleNamespace(id=uid, username="tester", first_name="Tester")
        self.chat = types.SimpleNamespace(id=chat_id, type="private")
        self.edits: list[tuple[str, object]] = []
        self.replies: list[_FakeMsg] = []
        self.deleted = False
        self.reply_markup = None

    async def edit_text(self, text: str, reply_markup=None, **_kw):
        self.edits.append((text, reply_markup))
        self.text = text
        self.reply_markup = reply_markup
        return self

    async def reply_text(self, text: str, reply_markup=None, **_kw):
        m = _FakeMsg(text=text, uid=self.from_user.id, chat_id=self.chat.id)
        m.reply_markup = reply_markup
        self.replies.append(m)
        return m

    async def delete(self):
        self.deleted = True


class _FakeDB:
    async def is_authorized(self, *_a) -> bool:
        return True

    async def get_user(self, _uid: int):
        return types.SimpleNamespace(
            auto_mode=False,
            watermark_text="",
            watermark_pos="br",
            send_as_document=False,
        )

    async def get_default_options(self, _uid: int) -> dict:
        return {}

    async def get_setting(self, _k: str, default: str = "") -> str:
        return default

    async def get_output_channel(self, _uid: int):
        return None, ""

    async def get_custom_thumb(self, _uid: int):
        return None

    async def record_job_completion(self, *_a, **_kw) -> None:
        return None

    async def record_job_metrics(self, *_a, **_kw) -> None:
        return None

    async def record_processed_item(self, *_a, **_kw) -> None:
        return None


def _make_episodes(count: int, season: int = 1) -> list[series_extractor.SeriesEpisode]:
    return [
        series_extractor.SeriesEpisode(
            series_title="Donghua Test",
            season=season,
            episode=i,
            episode_label=f"E{i:02d}",
            title=f"Episodio {i}",
            url=f"https://example.org/donghua-test-episodio-{i}",
        )
        for i in range(1, count + 1)
    ]


class TestSeriesEpisodeSelectionAndExtractor(unittest.TestCase):
    def test_parse_series_episode_selection_sparse_ranges_and_errors(self) -> None:
        eps = _make_episodes(12)
        idxs, invalid = series_extractor.parse_series_episode_selection("1,3,7,9", eps)
        self.assertEqual(idxs, [0, 2, 6, 8])
        self.assertEqual(invalid, [])

        idxs2, invalid2 = series_extractor.parse_series_episode_selection("1, 3, 5-8", eps)
        self.assertEqual(idxs2, [0, 2, 4, 5, 6, 7])
        self.assertEqual(invalid2, [])

        idxs3, invalid3 = series_extractor.parse_series_episode_selection("E02 4 99 foo", eps)
        self.assertEqual(idxs3, [1, 3])
        self.assertEqual(invalid3, ["99", "foo"])

        idxs_all, inv_all = series_extractor.parse_series_episode_selection("todos", eps)
        self.assertEqual(idxs_all, list(range(12)))
        self.assertEqual(inv_all, [])

    def test_extractor_dedups_www_mirrors_and_rescues_js_page_with_playwright(self) -> None:
        shell_html = "<html><body><div id='app'>Cargando capítulos...</div></body></html>"
        pw_html = """
        <html><head><title>Mi Serie</title></head><body>
          <div class='episodes'>
            <a href='https://www.ejemplo.com/mi-serie-episodio-1/'>Episodio 1</a>
            <a href='https://ejemplo.com/mi-serie-episodio-1'>Episodio 1 Mirror</a>
            <a href='https://ejemplo.com/mi-serie-episodio-2/'>Episodio 2</a>
          </div>
          <a href='https://ejemplo.com/mi-serie/page/10/'>10</a>
        </body></html>
        """
        pw_calls: list[str] = []

        async def _fake_static_fetch(_u: str, bin_dir=None):
            return shell_html, {}, []

        async def _fake_pw_fetch(target_u: str, bin_dir=None):
            pw_calls.append(target_u)
            if "/page/10" in target_u:
                return (
                    "<a href='https://ejemplo.com/mi-serie-episodio-11'>Episodio 11</a>",
                    {},
                    [],
                )
            return pw_html, {"Referer": target_u}, []

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_static_fetch),
            mock.patch.object(series_extractor, "_fetch_page_html_playwright", side_effect=_fake_pw_fetch),
        ):
            cat = asyncio.run(series_extractor.extract_series_catalog("https://ejemplo.com/mi-serie/"))
            assert cat is not None
            # Auto-rescate detectó la lista cuando el estático devolvió 0 eps, deduplicando www/no-www
            self.assertEqual([e.episode for e in cat.seasons[0].episodes], [1, 2])
            self.assertEqual(len(pw_calls), 1)

            pw_calls.clear()
            cat_pw = asyncio.run(
                series_extractor.extract_series_catalog(
                    "https://ejemplo.com/mi-serie/",
                    force_playwright=True,
                )
            )
            assert cat_pw is not None
            # En force_playwright también explora /page/10 (> 8 páginas)
            self.assertEqual([e.episode for e in cat_pw.seasons[0].episodes], [1, 2, 11])
            self.assertGreaterEqual(len(pw_calls), 2)

    def test_series_keyboards_show_checkmarks_across_pages_and_batch_toggle(self) -> None:
        eps = _make_episodes(20)
        season = series_extractor.SeasonInfo(season_number=1, label="Temporada 1", episodes=eps)
        cat = series_extractor.SeriesCatalog(series_title="Donghua Test", series_url="https://example.org", seasons=[season])

        kb_home = ui_helpers.build_series_seasons_keyboard("j1", cat, defer_upload=True)
        cbs_home = [getattr(b, "callback_data", "") for row in kb_home.inline_keyboard for b in row]
        self.assertIn("ser:batch:j1", cbs_home)
        self.assertIn("ser:rescan:j1", cbs_home)

        kb_p0 = ui_helpers.build_series_episodes_keyboard(
            "j1",
            season,
            page=0,
            select_mode=True,
            selected_indices={0, 2, 6, 8, 17},
            defer_upload=True,
        )
        texts_p0 = [getattr(b, "text", "") for row in kb_p0.inline_keyboard for b in row]
        cbs_p0 = [getattr(b, "callback_data", "") for row in kb_p0.inline_keyboard for b in row]
        self.assertIn("✅ E01", texts_p0)
        self.assertIn("▫️ E02", texts_p0)
        self.assertIn("✅ E03", texts_p0)
        self.assertIn("✅ E07", texts_p0)
        self.assertIn("✅ E09", texts_p0)
        self.assertIn("ser:selgo:j1:1", cbs_p0)
        self.assertIn("ser:txt:j1:1:0", cbs_p0)
        self.assertTrue(any("Descargar elegidos (5)" in t for t in texts_p0))


class TestDeferredOrderedBatchQueue(unittest.TestCase):
    def _make_config(self, work_dir: Path) -> object:
        return types.SimpleNamespace(
            work_dir=work_dir,
            links_dir=work_dir / "links",
            data_dir=work_dir / "data",
            bin_dir=work_dir / "bin",
            max_concurrent_jobs=1,
            max_cpu_threads=2,
            progress_interval_sec=0.1,
            large_file_uploader="split",
            gofile_token="",
            disk_reserve_gb=0.0,
            fast_transfer_workers=2,
            owner_id=0,
        )

    def test_single_worker_downloads_all_before_uploading_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            qm = queue_manager.QueueManager(
                client=types.SimpleNamespace(),
                config=self._make_config(root),
                db=_FakeDB(),
                direct_store=types.SimpleNamespace(enabled=False, cleanup_expired=lambda: 0),
                user_session=types.SimpleNamespace(is_connected=False, is_premium=False, client=None),
            )
            events: list[str] = []
            summary_msg = _FakeMsg()

            async def _fake_dl(source_url: str, job_dir: Path, *_a, **_kw) -> Path:
                ep_tag = source_url.rsplit("/", 1)[-1]
                events.append(f"dl:{ep_tag}")
                out = job_dir / f"{ep_tag}.mp4"
                out.write_bytes(b"video-bytes")
                return out

            async def _fake_deliver(*, job, files_to_send, **_kw) -> bool:
                events.append(f"up:{job.batch_index}")
                self.assertTrue(files_to_send[0].is_file())
                return False

            async def _fake_probe(p: Path) -> MediaInfo:
                return MediaInfo(path=p, file_size=p.stat().st_size, duration=60.0, width=1280, height=720)

            async def _run() -> None:
                await qm.start()
                try:
                    batch_id = "batch_ok"
                    qm.register_batch(
                        batch_id,
                        user_id=1,
                        chat_id=1,
                        title="Serie Lote",
                        total_count=3,
                        summary_message=summary_msg,
                    )
                    for idx in range(3):
                        await qm.enqueue(
                            queue_manager.CompressionJob(
                                job_id=f"j{idx}",
                                user_id=1,
                                user_label="@u",
                                chat_id=1,
                                status_message=_FakeMsg(),
                                filename=f"Serie - T01E0{idx + 1}.mp4",
                                options=CompressionOptions(),
                                source_url=f"https://example.org/ep{idx + 1}",
                                action_kind="leech",
                                batch_id=batch_id,
                                batch_index=idx,
                            )
                        )
                    await asyncio.wait_for(qm._queue.join(), timeout=15.0)
                finally:
                    await qm.stop()

            with (
                mock.patch.object(queue_manager, "download_from_url", side_effect=_fake_dl),
                mock.patch.object(queue_manager, "probe_media", side_effect=_fake_probe),
                mock.patch.object(queue_manager, "generate_thumbnail_frame", return_value=None),
                mock.patch.object(qm, "_deliver_raw_stream_parts", side_effect=_fake_deliver),
            ):
                asyncio.run(_run())

            self.assertEqual(
                events,
                ["dl:ep1", "dl:ep2", "dl:ep3", "up:0", "up:1", "up:2"],
            )
            self.assertEqual(qm._batches, {})
            for idx in range(3):
                self.assertFalse((root / f"job_j{idx}").exists())
            self.assertTrue(any("Lote Completado en Orden" in txt and "3/3" in txt for txt, _ in summary_msg.edits))

    def test_partial_failure_does_not_deadlock_remaining_uploads(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            qm = queue_manager.QueueManager(
                client=types.SimpleNamespace(),
                config=self._make_config(root),
                db=_FakeDB(),
                direct_store=types.SimpleNamespace(enabled=False, cleanup_expired=lambda: 0),
                user_session=types.SimpleNamespace(is_connected=False, is_premium=False, client=None),
            )
            uploaded_indices: list[int] = []
            summary_msg = _FakeMsg()

            async def _fake_dl(source_url: str, job_dir: Path, *_a, **_kw) -> Path:
                if source_url.endswith("/ep2"):
                    raise RuntimeError("HTTP Error 404: Not Found")
                out = job_dir / "ep.mp4"
                out.write_bytes(b"ok")
                return out

            async def _fake_deliver(*, job, **_kw) -> bool:
                uploaded_indices.append(job.batch_index)
                return False

            async def _fake_probe(p: Path) -> MediaInfo:
                return MediaInfo(path=p, file_size=p.stat().st_size, duration=60.0, width=1280, height=720)

            async def _run() -> None:
                await qm.start()
                try:
                    batch_id = "batch_partial"
                    qm.register_batch(
                        batch_id,
                        user_id=1,
                        chat_id=1,
                        title="Serie Parcial",
                        total_count=3,
                        summary_message=summary_msg,
                    )
                    for idx in range(3):
                        await qm.enqueue(
                            queue_manager.CompressionJob(
                                job_id=f"p{idx}",
                                user_id=1,
                                user_label="@u",
                                chat_id=1,
                                status_message=_FakeMsg(),
                                filename=f"Serie - T01E0{idx + 1}.mp4",
                                options=CompressionOptions(),
                                source_url=f"https://example.org/ep{idx + 1}",
                                action_kind="leech",
                                batch_id=batch_id,
                                batch_index=idx,
                            )
                        )
                    await asyncio.wait_for(qm._queue.join(), timeout=15.0)
                finally:
                    await qm.stop()

            with (
                mock.patch.object(queue_manager, "download_from_url", side_effect=_fake_dl),
                mock.patch.object(queue_manager, "probe_media", side_effect=_fake_probe),
                mock.patch.object(queue_manager, "generate_thumbnail_frame", return_value=None),
                mock.patch.object(qm, "_deliver_raw_stream_parts", side_effect=_fake_deliver),
            ):
                asyncio.run(_run())

            self.assertEqual(uploaded_indices, [0, 2])
            self.assertEqual(qm._batches, {})
            self.assertTrue(any("2/3" in txt and "1 fallidos" in txt for txt, _ in summary_msg.edits))


class TestSeriesUserHandlersFlow(unittest.TestCase):
    def test_rescan_text_selection_1_3_7_9_and_batch_enqueue(self) -> None:
        callbacks: list[tuple[str, object]] = []
        message_handlers: list[object] = []

        class _FakeApp:
            def on_message(self, flt=None, **_kw):
                def _dec(fn):
                    message_handlers.append((flt, fn))
                    return fn
                return _dec

            def on_callback_query(self, flt=None, **_kw):
                def _dec(fn):
                    pat = getattr(flt, "pattern", "") if flt is not None else ""
                    callbacks.append((pat, fn))
                    return fn
                return _dec

        class _FakeQueueMgr:
            def __init__(self) -> None:
                self.enqueued: list[queue_manager.CompressionJob] = []
                self.batches: list[dict] = []
                self.concurrency_limit = 1

            def threads_per_job(self) -> int:
                return 2

            def get_queue_snapshot(self):
                return [], []

            def register_batch(self, batch_id: str, **kw) -> None:
                self.batches.append({"batch_id": batch_id, **kw})

            async def enqueue(self, job: queue_manager.CompressionJob) -> int:
                self.enqueued.append(job)
                return len(self.enqueued)

        with tempfile.TemporaryDirectory() as td:
            cfg = types.SimpleNamespace(
                owner_id=100,
                bin_dir=Path(td),
                work_dir=Path(td),
                workspace_dir=Path(td),
                max_extract_gb=5.0,
            )
            fake_qm = _FakeQueueMgr()
            fake_app = _FakeApp()
            user_handlers.register_user_handlers(
                fake_app,  # type: ignore[arg-type]
                cfg,  # type: ignore[arg-type]
                _FakeDB(),  # type: ignore[arg-type]
                fake_qm,  # type: ignore[arg-type]
                types.SimpleNamespace(status_label=lambda: "No"),  # type: ignore[arg-type]
            )

            cb_ser = next(fn for pat, fn in callbacks if "^ser:" in str(pat))
            on_text = message_handlers[-1][1]

            cat_initial = series_extractor.SeriesCatalog(
                series_title="Donghua Test",
                series_url="https://ejemplo.org/donghua-test/",
                seasons=[
                    series_extractor.SeasonInfo(
                        season_number=1,
                        label="Temporada 1",
                        episodes=_make_episodes(4),
                    )
                ],
            )
            cat_rescanned = series_extractor.SeriesCatalog(
                series_title="Donghua Test",
                series_url="https://ejemplo.org/donghua-test/",
                seasons=[
                    series_extractor.SeasonInfo(
                        season_number=1,
                        label="Temporada 1",
                        episodes=_make_episodes(12),
                    )
                ],
            )

            async def _fake_extract(url: str, bin_dir=None, *, force_playwright: bool = False):
                return cat_rescanned if force_playwright else cat_initial

            async def _make_cb(data: str, msg: _FakeMsg) -> tuple[object, list[str]]:
                answers: list[str] = []

                async def _ans(text: str = "", **_kw):
                    answers.append(text)

                q = types.SimpleNamespace(
                    data=data,
                    from_user=types.SimpleNamespace(id=100, username="tester", first_name="Tester"),
                    message=msg,
                    answer=_ans,
                )
                return q, answers

            async def _run_flow() -> None:
                # 1) Usuario envía URL de serie (inicialmente lee 4 capítulos)
                url_msg = _FakeMsg("https://ejemplo.org/donghua-test/")
                await on_text(fake_app, url_msg)
                panel_msg = url_msg.replies[0]
                btn_cbs = [
                    getattr(b, "callback_data", "")
                    for row in panel_msg.reply_markup.inline_keyboard
                    for b in row
                ]
                m_rescan = next(cb for cb in btn_cbs if cb.startswith("ser:rescan:"))
                s_job_id = m_rescan.split(":")[2]

                # 2) Usuario pulsa Re-escanear (Playwright) -> ahora detecta 12 capítulos
                q_rescan, _ = await _make_cb(f"ser:rescan:{s_job_id}", panel_msg)
                await cb_ser(fake_app, q_rescan)
                self.assertIn("12", panel_msg.text)

                # 3) Abre Temporada 1 -> pulsa Escribir lista -> envía "1,3,7,9"
                q_s1, _ = await _make_cb(f"ser:s:{s_job_id}:1", panel_msg)
                await cb_ser(fake_app, q_s1)
                q_txt, _ = await _make_cb(f"ser:txt:{s_job_id}:1:0", panel_msg)
                await cb_ser(fake_app, q_txt)

                list_msg = _FakeMsg("1,3,7,9")
                await on_text(fake_app, list_msg)
                updated_panel = list_msg.replies[0]
                upd_texts = [
                    getattr(b, "text", "")
                    for row in updated_panel.reply_markup.inline_keyboard
                    for b in row
                ]
                self.assertTrue(any("Descargar elegidos (4)" in t for t in upd_texts))

                # 4) Activa "Esperar lote" y pulsa "Descargar elegidos"
                q_batch, _ = await _make_cb(f"ser:batch:{s_job_id}:1:0", updated_panel)
                await cb_ser(fake_app, q_batch)
                q_go, _ = await _make_cb(f"ser:selgo:{s_job_id}:1", updated_panel)
                await cb_ser(fake_app, q_go)

            with (
                mock.patch.object(user_handlers, "is_likely_series_url", return_value=True),
                mock.patch.object(user_handlers, "extract_series_catalog", side_effect=_fake_extract),
            ):
                asyncio.run(_run_flow())

            self.assertEqual(len(fake_qm.batches), 1)
            self.assertEqual(fake_qm.batches[0]["total_count"], 4)
            self.assertEqual(
                [j.filename for j in fake_qm.enqueued],
                [
                    "Donghua Test - T01E01.mp4",
                    "Donghua Test - T01E03.mp4",
                    "Donghua Test - T01E07.mp4",
                    "Donghua Test - T01E09.mp4",
                ],
            )
            self.assertEqual([j.batch_index for j in fake_qm.enqueued], [0, 1, 2, 3])
            self.assertTrue(all(j.batch_id == fake_qm.batches[0]["batch_id"] for j in fake_qm.enqueued))


if __name__ == "__main__":
    unittest.main()
