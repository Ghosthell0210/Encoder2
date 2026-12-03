"""Tests para compresión por partes y subida inmediata a Telegram (ahorro de almacenamiento)."""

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

    h = sys.modules.get("hydrogram")
    if h is None:
        try:
            h = importlib.import_module("hydrogram")
        except ImportError:
            h = types.ModuleType("hydrogram")
            h.__path__ = []
            h.Client = object
            sys.modules["hydrogram"] = h

    if getattr(h, "Client", None) is None:
        h.Client = object

    class _FakeFilter:
        def __init__(self, commands=None, pattern: str = "", kind: str = "") -> None:
            self.commands = [commands] if isinstance(commands, str) else list(commands or [])
            self.pattern = pattern
            self.kind = kind

        def __and__(self, other):
            cmds = self.commands or getattr(other, "commands", [])
            return _FakeFilter(cmds, self.pattern or getattr(other, "pattern", ""), "command" if cmds else "")

        def __or__(self, other):
            cmds = self.commands or getattr(other, "commands", [])
            return _FakeFilter(cmds, self.pattern or getattr(other, "pattern", ""), "command" if cmds else "")

        def __invert__(self):
            return _FakeFilter(self.commands, self.pattern, self.kind)

    if "hydrogram.filters" not in sys.modules:
        h_filters = types.ModuleType("hydrogram.filters")
        h_filters.text = _FakeFilter(kind="text")
        h_filters.private = _FakeFilter(kind="private")
        h_filters.video = _FakeFilter(kind="video")
        h_filters.document = _FakeFilter(kind="document")
        h_filters.animation = _FakeFilter(kind="animation")
        h_filters.photo = _FakeFilter(kind="photo")
        h_filters.reply = _FakeFilter(kind="reply")
        h_filters.command = lambda cmd, *_a, **_kw: _FakeFilter(commands=cmd, kind="command")
        h_filters.regex = lambda pattern, *_a, **_kw: _FakeFilter(pattern=pattern, kind="regex")
        sys.modules["hydrogram.filters"] = h_filters
    else:
        h_filters = sys.modules["hydrogram.filters"]
        for attr in ("text", "private", "video", "document", "animation", "photo", "reply"):
            if not hasattr(h_filters, attr):
                setattr(h_filters, attr, _FakeFilter(kind=attr))
        if not hasattr(h_filters, "command"):
            h_filters.command = lambda cmd, *_a, **_kw: _FakeFilter(commands=cmd, kind="command")
        if not hasattr(h_filters, "regex"):
            h_filters.regex = lambda pattern, *_a, **_kw: _FakeFilter(pattern=pattern, kind="regex")
    if not hasattr(h, "filters"):
        h.filters = h_filters

    if "hydrogram.enums" not in sys.modules:
        h_enums = types.ModuleType("hydrogram.enums")
        h_enums.ParseMode = types.SimpleNamespace(MARKDOWN="markdown", HTML="html", DISABLED="disabled")
        h_enums.ChatType = types.SimpleNamespace(
            PRIVATE="private", BOT="bot", GROUP="group", SUPERGROUP="supergroup", CHANNEL="channel"
        )
        sys.modules["hydrogram.enums"] = h_enums

    h_err = sys.modules.get("hydrogram.errors")
    if h_err is None:
        h_err = types.ModuleType("hydrogram.errors")
        sys.modules["hydrogram.errors"] = h_err
    if not hasattr(h_err, "FloodWait"):
        class FloodWait(Exception):
            def __init__(self, value: int = 1) -> None:
                self.value = value
                super().__init__(f"FloodWait {value}s")

        h_err.FloodWait = FloodWait
    for err_name in (
        "BadRequest",
        "MessageNotModified",
        "PasswordHashInvalid",
        "PhoneCodeExpired",
        "PhoneCodeInvalid",
        "PhoneNumberInvalid",
        "SessionPasswordNeeded",
    ):
        if not hasattr(h_err, err_name):
            setattr(h_err, err_name, type(err_name, (Exception,), {}))

    h_types = sys.modules.get("hydrogram.types")
    if h_types is None:
        h_types = types.ModuleType("hydrogram.types")
        sys.modules["hydrogram.types"] = h_types
    if not hasattr(h_types, "InlineKeyboardButton"):
        h_types.InlineKeyboardButton = lambda *a, **kw: types.SimpleNamespace(
            text=a[0] if a else kw.get("text", ""),
            callback_data=kw.get("callback_data", ""),
        )
    if not hasattr(h_types, "InlineKeyboardMarkup"):
        h_types.InlineKeyboardMarkup = lambda rows, *a, **kw: types.SimpleNamespace(inline_keyboard=rows)
    if not hasattr(h_types, "Message"):
        h_types.Message = object
    if not hasattr(h_types, "CallbackQuery"):
        h_types.CallbackQuery = object

    if "hydrogram.file_id" not in sys.modules:
        h_fid = types.ModuleType("hydrogram.file_id")
        h_fid.FileId = object
        h_fid.FileType = object
        sys.modules["hydrogram.file_id"] = h_fid

    if "hydrogram.raw" not in sys.modules:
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

        sys.modules["hydrogram.raw"] = h_raw
        sys.modules["hydrogram.raw.functions"] = h_raw_fn
        sys.modules["hydrogram.raw.functions.upload"] = h_raw_up
        sys.modules["hydrogram.raw.types"] = h_raw_ty

    if "hydrogram.session" not in sys.modules:
        h_sess = types.ModuleType("hydrogram.session")
        h_sess.Session = object
        sys.modules["hydrogram.session"] = h_sess


_ensure_external_stubs()

from core import queue_manager, ui_helpers  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.media_probe import MediaInfo  # noqa: E402
from core.uploader import UrlQualityOption  # noqa: E402
from handlers import user_handlers  # noqa: E402


class _FakeMsg:
    def __init__(self, text: str = "", uid: int = 100, chat_id: int = 100) -> None:
        self.text = text
        self.from_user = types.SimpleNamespace(id=uid, username="tester", first_name="Tester")
        self.chat = types.SimpleNamespace(id=chat_id, type="private")
        self.edits: list[tuple[str, object]] = []
        self.deleted = False
        self.reply_markup = None

    async def edit_text(self, text: str, reply_markup=None, **_kw):
        self.edits.append((text, reply_markup))
        self.text = text
        if reply_markup is not None:
            self.reply_markup = reply_markup
        return self

    async def edit_reply_markup(self, reply_markup=None):
        self.reply_markup = reply_markup
        return self

    async def reply_text(self, text: str, reply_markup=None, **_kw):
        m = _FakeMsg(text=text, uid=self.from_user.id, chat_id=self.chat.id)
        m.reply_markup = reply_markup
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


class TestIncrementalPartsCompressionAndUpload(unittest.TestCase):
    def test_compression_options_split_parts_persistence_and_keyboards(self) -> None:
        opts = CompressionOptions(split_parts_mb=500)
        restored = CompressionOptions.from_saved_dict(opts.to_dict())
        self.assertEqual(restored.split_parts_mb, 500)
        self.assertIn("Partes 500MB", restored.summary_tag())

        kb_comp = ui_helpers.build_compress_options_keyboard("j1", restored)
        comp_cbs = [getattr(b, "callback_data", "") for row in kb_comp.inline_keyboard for b in row]
        comp_texts = [getattr(b, "text", "") for row in kb_comp.inline_keyboard for b in row]
        self.assertIn("opt:parts:j1", comp_cbs)
        self.assertTrue(any("500 MB" in t for t in comp_texts))

        kb_url = ui_helpers.build_url_quality_keyboard(
            "j2",
            [UrlQualityOption(format_id="best", height=1080, label="1080p")],
            split_parts_mb=-1,
        )
        url_cbs = [getattr(b, "callback_data", "") for row in kb_url.inline_keyboard for b in row]
        url_texts = [getattr(b, "text", "") for row in kb_url.inline_keyboard for b in row]
        self.assertIn("urlq:parts:j2", url_cbs)
        self.assertTrue(any("Auto (TG/Disco)" in t for t in url_texts))

    def test_download_compress_parts_and_delete_each_part_before_next(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = types.SimpleNamespace(
                work_dir=root,
                links_dir=root / "links",
                data_dir=root / "data",
                bin_dir=root / "bin",
                max_concurrent_jobs=1,
                max_cpu_threads=2,
                progress_interval_sec=0.1,
                large_file_uploader="split",
                gofile_token="",
                disk_reserve_gb=0.0,
                fast_transfer_workers=2,
                owner_id=0,
            )
            qm = queue_manager.QueueManager(
                client=types.SimpleNamespace(),
                config=cfg,
                db=_FakeDB(),
                direct_store=types.SimpleNamespace(enabled=False, cleanup_expired=lambda: 0),
                user_session=types.SimpleNamespace(is_connected=False, is_premium=False, client=None),
            )

            events: list[str] = []
            prev_parts_on_disk_during_compress: list[int] = []

            async def _fake_dl(_url: str, job_dir: Path, *_a, **_kw) -> Path:
                events.append("download")
                p = job_dir / "big_movie.mp4"
                p.write_bytes(b"X" * 1024)
                return p

            async def _fake_probe(p: Path) -> MediaInfo:
                # 600 MB simulados, 120s de duración
                return MediaInfo(path=p, file_size=600 * 1024 * 1024, duration=120.0, width=1920, height=1080)

            async def _fake_compress_video(*, output_path: Path, segment_start=None, segment_duration=None, **_kw) -> Path:
                # Comprueba cuántas partes anteriores siguen en disco al empezar a comprimir esta parte
                existing_parts = [f for f in output_path.parent.glob("*_part*.mp4") if f != output_path]
                prev_parts_on_disk_during_compress.append(len(existing_parts))
                events.append(f"compress:{output_path.name}")
                self.assertIsNotNone(segment_start)
                self.assertIsNotNone(segment_duration)
                output_path.write_bytes(b"compressed-part")
                return output_path

            async def _fake_verify(p: Path) -> tuple[bool, str]:
                events.append(f"verify:{p.name}")
                return True, ""

            async def _fake_deliver(*, files_to_send, part_index_override=None, total_parts_override=None, **_kw) -> bool:
                events.append(f"upload:{part_index_override}/{total_parts_override}:{files_to_send[0].name}")
                self.assertTrue(files_to_send[0].is_file())
                return False

            async def _run() -> None:
                await qm.start()
                try:
                    await qm.enqueue(
                        queue_manager.CompressionJob(
                            job_id="inc1",
                            user_id=1,
                            user_label="@u",
                            chat_id=1,
                            status_message=_FakeMsg(),
                            filename="Pelicula.mp4",
                            options=CompressionOptions(split_parts_mb=250),
                            source_url="https://example.org/movie.mp4",
                            action_kind="compress",
                        )
                    )
                    await asyncio.wait_for(qm._queue.join(), timeout=15.0)
                finally:
                    await qm.stop()

            with (
                mock.patch.object(qm, "_free_disk_bytes", return_value=20 * 1024**3),
                mock.patch.object(queue_manager, "download_from_url", side_effect=_fake_dl),
                mock.patch.object(queue_manager, "probe_media", side_effect=_fake_probe),
                mock.patch.object(queue_manager, "compress_video", side_effect=_fake_compress_video),
                mock.patch.object(queue_manager, "verify_video_segment", side_effect=_fake_verify),
                mock.patch.object(queue_manager, "generate_thumbnail_frame", return_value=None),
                mock.patch.object(qm, "_deliver_raw_stream_parts", side_effect=_fake_deliver),
            ):
                asyncio.run(_run())

            # Nunca debe haber partes anteriores acumuladas en disco al comprimir la siguiente
            self.assertEqual(prev_parts_on_disk_during_compress, [0, 0])
            self.assertEqual(
                events,
                [
                    "download",
                    "compress:big_movie_part001.mp4",
                    "verify:big_movie_part001.mp4",
                    "upload:1/2:big_movie_part001.mp4",
                    "compress:big_movie_part002.mp4",
                    "verify:big_movie_part002.mp4",
                    "upload:2/2:big_movie_part002.mp4",
                ],
            )
            self.assertFalse((root / "job_inc1").exists())

    def test_url_quality_parts_toggle_cycles_and_enqueues(self) -> None:
        callbacks: list[tuple[str, object]] = []

        class _FakeApp:
            def on_message(self, *_a, **_kw):
                return lambda fn: fn

            def on_callback_query(self, flt=None, **_kw):
                def _dec(fn):
                    callbacks.append((getattr(flt, "pattern", ""), fn))
                    return fn

                return _dec

        class _FakeQueueMgr:
            def __init__(self) -> None:
                self.enqueued: list[queue_manager.CompressionJob] = []
                self.concurrency_limit = 1

            def threads_per_job(self) -> int:
                return 2

            def get_queue_snapshot(self):
                return [], []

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
            fake_app = _FakeApp()
            fake_qm = _FakeQueueMgr()
            user_handlers.register_user_handlers(
                fake_app,  # type: ignore[arg-type]
                cfg,  # type: ignore[arg-type]
                _FakeDB(),  # type: ignore[arg-type]
                fake_qm,  # type: ignore[arg-type]
                types.SimpleNamespace(status_label=lambda: "No"),  # type: ignore[arg-type]
            )
            cb_urlq = next(fn for pat, fn in callbacks if "^urlq:" in str(pat))

            opts = CompressionOptions()
            kb = ui_helpers.build_url_quality_keyboard(
                "u123",
                [UrlQualityOption(format_id="best", height=720, label="720p")],
                split_parts_mb=opts.split_parts_mb,
            )
            msg = _FakeMsg()
            msg.reply_markup = kb

            # Simular pending_urls poblado inyectándolo vía closure de register_user_handlers
            pending_urls = cb_urlq.__closure__[next(
                i for i, c in enumerate(cb_urlq.__code__.co_freevars) if c == "pending_urls"
            )].cell_contents
            pending_urls["u123"] = {
                "user_id": 100,
                "user_label": "@tester",
                "chat_id": 100,
                "url": "https://example.org/video.mp4",
                "page_url": "https://example.org/video.mp4",
                "title": "Video Largo",
                "filename": "Video Largo.mp4",
                "is_non_video": False,
                "duration": 3600.0,
                "is_live": False,
                "headers": {},
                "cookies": [],
                "chapters": [],
                "audio_tracks": [],
                "audio_lang": "",
                "options": opts,
                "dedup_key": "url:https://example.org/video.mp4",
            }

            async def _run_cb() -> None:
                answers: list[str] = []

                async def _ans(text: str = "", **_kw):
                    answers.append(text)

                q_toggle = types.SimpleNamespace(
                    data="urlq:parts:u123",
                    from_user=types.SimpleNamespace(id=100, username="tester", first_name="Tester"),
                    message=msg,
                    answer=_ans,
                )
                # 0 -> -1 (Auto) -> 250 -> 500
                await cb_urlq(fake_app, q_toggle)
                await cb_urlq(fake_app, q_toggle)
                await cb_urlq(fake_app, q_toggle)

                texts_now = [getattr(b, "text", "") for row in msg.reply_markup.inline_keyboard for b in row]
                self.assertTrue(any("500 MB" in t for t in texts_now))

                q_comp = types.SimpleNamespace(
                    data="urlq:comp:u123:720",
                    from_user=types.SimpleNamespace(id=100, username="tester", first_name="Tester"),
                    message=msg,
                    answer=_ans,
                )
                await cb_urlq(fake_app, q_comp)

            asyncio.run(_run_cb())

            self.assertEqual(len(fake_qm.enqueued), 1)
            self.assertEqual(fake_qm.enqueued[0].options.split_parts_mb, 500)
            self.assertEqual(fake_qm.enqueued[0].action_kind, "compress")


if __name__ == "__main__":
    unittest.main()
